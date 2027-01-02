"""T4 lifecycle, recovery, and retry with isolated real Home Assistant stores."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from custom_components import tessera
from custom_components.tessera import controller, mode_manager
from custom_components.tessera.auth_adapter import (
    AuthRecoverySnapshot,
    UserGroupSnapshot,
)
from custom_components.tessera.config_flow import (
    add_area_grant,
    add_role,
    set_user_membership,
)
from custom_components.tessera.const import DOMAIN
from custom_components.tessera.native_writer import NativeWriter
from custom_components.tessera.runtime_state import default_runtime_data
from custom_components.tessera.schema import (
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
)
from custom_components.tessera.state import default_state_data
from custom_components.tessera.store import TesseraStore, mutation_lock
from custom_components.tessera.targets import read_markers
from custom_components.tessera.write_plan import Bind, RemoveGroup, SetPolicy
from homeassistant.auth.auth_store import AuthStore
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_HOMEASSISTANT_STARTED,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Use a temporary directory, including for HA's auth store."""
    return str(tmp_path)


@pytest.fixture
def hass_storage() -> dict:
    """Enable HA's real disk storage in these tests."""
    return {}


@pytest.fixture
def isolated_hass(hass: HomeAssistant, tmp_path: Path) -> HomeAssistant:
    """Check that native auth writes are isolated to the temporary directory."""
    assert (
        Path(hass.config.config_dir).resolve() == tmp_path.resolve()
    ), "FAIL_TARGET_ISOLATION"
    return hass


@pytest.fixture
async def site(isolated_hass: HomeAssistant):
    """Create an owner, a regular user, and an isolated entity model."""
    hass = isolated_hass
    owner = await hass.auth.async_create_user("owner", group_ids=["system-admin"])
    assert owner.is_owner
    user = await hass.auth.async_create_user("member", group_ids=["system-users"])
    registry = er.async_get(hass)
    kitchen = ar.async_get(hass).async_create("Kitchen")
    hall = ar.async_get(hass).async_create("Hall")
    light = registry.async_get_or_create("light", "test", "lamp")
    registry.async_update_entity(light.entity_id, area_id=kitchen.id)
    config = add_role(default_config_data(), "resident", name="Resident")
    config = set_user_membership(config, user.id, ["resident"])
    policy = add_area_grant(
        config,
        default_policy_data(),
        area_id=kitchen.id,
        role_id="resident",
        read=True,
        control=True,
        markers=read_markers(hass),
    )
    store = TesseraStore(hass)
    await store.async_save_config(config)
    await store.async_save_policy(policy)
    entry = MockConfigEntry(domain=DOMAIN, title="Tessera")
    entry.add_to_hass(hass)
    yield hass, entry, store, user, registry, light.entity_id, hall.id
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if data:
        await data["controller"].shutdown()
    await entry._async_process_on_unload(hass)


async def _setup(hass, entry):
    assert await tessera.async_setup_entry(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]


async def _mode(hass, entry, mode):
    await hass.services.async_call(
        DOMAIN, tessera.SERVICE_SET_MODE, {"mode": mode}, blocking=True
    )
    return hass.data[DOMAIN][entry.entry_id]["status"]


async def _unload(hass, entry):
    assert await tessera.async_unload_entry(hass, entry)
    await entry._async_process_on_unload(hass)


async def _tick(hass, at):
    async_fire_time_changed(hass, at)
    await hass.async_block_till_done()


def _groups(user):
    return {group.id for group in user.groups}


async def _admin_role(store, enabled):
    config = await store.async_load_config()
    config["roles"]["resident"]["is_admin"] = enabled
    await store.async_save_config(config)


async def _recompile(hass, entry):
    await hass.services.async_call(DOMAIN, tessera.SERVICE_RECOMPILE, blocking=True)
    return hass.data[DOMAIN][entry.entry_id]["status"]


async def _persisted_groups(hass, user):
    fresh = AuthStore(hass)
    await fresh.async_load()
    return _groups(await fresh.async_get_user(user.id))


async def _legacy_admin(site, *, role):
    hass, _entry, store, user, *_rest = site
    writer = NativeWriter(hass)
    await writer.execute(
        SetPolicy("tessera:resident", {"entities": {"entity_ids": {}}})
    )
    await hass.auth.async_update_user(
        user, group_ids=["system-admin", "tessera:resident"]
    )
    assert await writer.flush_confirmed()
    assert await store.async_save_state_confirmed(
        {
            **default_state_data(),
            "pre_install_snapshot": {
                "users": [{"user_id": user.id, "group_ids": ["system-users"]}]
            },
        }
    )
    await _admin_role(store, role)
    assert await store.async_set_mode_confirmed("enforce")


async def test_bus_changes_reach_native_permissions_and_new_user_snapshot(site):
    """Registry and user events run through the debounce and confirmed apply."""
    hass, entry, store, user, registry, light, hall = site
    owner = next(
        account for account in await hass.auth.async_get_users() if account.is_owner
    )
    system = await hass.auth.async_create_system_user(
        "system account", group_ids=["system-read-only"]
    )
    data = await _setup(hass, entry)
    assert (await _mode(hass, entry, "enforce"))["effective"] == "enforced"
    assert user.permissions.check_entity(light, "control")
    assert not user.permissions.check_entity("light.unrelated", "read")
    late = await hass.auth.async_create_user("late", group_ids=["system-users"])
    registry.async_update_entity(light, area_id=hall)
    await hass.async_block_till_done()
    await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))

    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light, "read")
    assert _groups(late) == {"tessera:__default__"}
    assert not late.permissions.check_entity(light, "read")
    snapshot = (await store.async_load_state())["pre_install_snapshot"]
    assert {item["user_id"]: item["group_ids"] for item in snapshot["users"]} == {
        user.id: ["system-users"],
        late.id: ["system-users"],
    }
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert _groups(late) == _groups(user) == {"system-users"}
    assert await _persisted_groups(hass, late) == {"system-users"}
    assert _groups(owner) == {"system-admin"}
    assert _groups(system) == {"system-read-only"}


async def test_repeated_apply_failure_recovers_on_timer_without_another_event(
    site, monkeypatch
):
    """A failed plan retries at 5 and 15 minutes despite its own auth events."""
    hass, entry, store, old_user, _registry, light, _hall = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    base = dt_util.utcnow()
    clock = [base]
    monkeypatch.setattr(controller.dt_util, "utcnow", lambda: clock[0])
    execute = NativeWriter.execute
    attempted = 0
    broken = True

    async def execute_with_failure(writer, step, **kwargs):
        nonlocal attempted
        if isinstance(step, Bind) and "tessera:resident" in step.group_ids:
            attempted += 1
            if broken:
                raise RuntimeError("fixture cannot apply the new membership")
        await execute(writer, step, **kwargs)

    monkeypatch.setattr(NativeWriter, "execute", execute_with_failure)
    user = await hass.auth.async_create_user("new member", group_ids=["system-users"])
    config = set_user_membership(await store.async_load_config(), user.id, ["resident"])
    await store.async_save_config(config)
    await hass.async_block_till_done()

    async def advance(at: datetime) -> None:
        clock[0] = at
        await _tick(hass, at)

    await advance(base + timedelta(seconds=3))
    assert attempted == 1
    assert data["status"]["effective"] == "stale"
    assert _groups(user) == {"tessera:__default__"}
    assert not user.permissions.check_entity(light, "control")
    assert old_user.permissions.check_entity(light, "control")
    for minute in (1, 2, 3, 4):
        await advance(base + timedelta(minutes=minute))
        assert attempted == 1
    await advance(base + timedelta(minutes=5, seconds=4))
    assert attempted == 2
    for minute in (6, 8, 10):
        await advance(base + timedelta(minutes=minute))
        assert attempted == 2
    assert (
        data["status"]["retry_at"]
        == (base + timedelta(minutes=15, seconds=4)).isoformat()
    )

    broken = False
    await advance(base + timedelta(minutes=15, seconds=5))
    assert attempted == 3
    assert data["status"]["effective"] == "enforced"
    assert data["status"]["retry_at"] is None
    assert (await store.async_load_runtime())["failed"] is None
    assert user.permissions.check_entity(light, "control")


def _write_d9_fixture(hass):
    component = Path(hass.config.path("custom_components", "fixture"))
    component.mkdir(parents=True)
    (component / "manifest.json").write_text(
        json.dumps(
            {
                "domain": "fixture",
                "name": "Fixture",
                "version": "1.0.0",
            }
        )
    )
    (component / "fixture.so").write_bytes(b"opaque fixture")


async def test_d9_block_and_reload_keep_rights_until_ack(site):
    """A real D9 veto keeps the last native state across reload and auto apply."""
    hass, entry, store, user, registry, light, hall = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.async_add_executor_job(_write_d9_fixture, hass)
    registry.async_update_entity(light, area_id=hall)
    await hass.async_block_till_done()
    await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
    assert hass.data[DOMAIN][entry.entry_id]["status"]["effective"] == "stale"

    await _unload(hass, entry)
    auth_file = Path(hass.config.path(".storage", "auth"))
    before = await hass.async_add_executor_job(auth_file.read_bytes)
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "stale"
    assert data["status"]["reason"] == "blocked:d9"
    assert (await store.async_load_config())["mode"] == "enforce"
    assert user.permissions.check_entity(light, "control")
    assert not user.permissions.check_entity("light.unrelated", "read")
    assert await hass.async_add_executor_job(auth_file.read_bytes) == before

    await hass.services.async_call(
        DOMAIN, tessera.SERVICE_ACK_COMPONENT, {"domain": "fixture"}, blocking=True
    )
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light, "read")


@pytest.mark.parametrize("operation", ["disable", "remove"])
async def test_lifecycle_restore_is_confirmed_on_disk(site, operation):
    """Disable and removal restore both memory and the reloaded auth file."""
    hass, entry, store, user, _registry, light, _hall = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    assert not user.permissions.check_entity("light.unrelated", "read")

    if operation == "disable":
        entry.disabled_by = ConfigEntryDisabler.USER
        await _unload(hass, entry)
    else:
        await _unload(hass, entry)
        assert _groups(user) == {"tessera:resident"}
        await tessera.async_remove_entry(hass, entry)

    fresh = AuthStore(hass)
    await fresh.async_load()
    reloaded = await fresh.async_get_user(user.id)
    assert _groups(user) == _groups(reloaded) == {"system-users"}
    assert reloaded.permissions.check_entity(light, "control")
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_runtime())["journal"] is None
    assert (await store.async_load_config())["mode"] == (
        "monitor" if operation == "disable" else "off"
    )


async def test_remove_failure_survives_reinstallation(site, monkeypatch):
    """Removal reports a failed write and the next setup finishes the restore."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    execute = NativeWriter.execute

    async def fail_remove(writer, step, **kwargs):
        if isinstance(step, RemoveGroup):
            raise RuntimeError("fixture removal failure")
        await execute(writer, step, **kwargs)

    monkeypatch.setattr(NativeWriter, "execute", fail_remove)
    with pytest.raises(HomeAssistantError, match="auth_unconfirmed") as error:
        await tessera.async_remove_entry(hass, entry)
    assert error.value.translation_key == "mode_not_reached"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore")
    assert issue is not None and issue.is_persistent
    assert (await store.async_load_runtime())["journal"]["kind"] == "restore"
    assert (await store.async_load_config())["mode"] == "off"

    monkeypatch.setattr(NativeWriter, "execute", execute)
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "off"
    assert _groups(user) == {"system-users"}
    assert (await store.async_load_runtime())["journal"] is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore") is None


async def test_unvalidated_restore_needs_restart_not_reload(site, monkeypatch):
    """The public restore stays pending until another process reads the disk."""
    hass, entry, store, user, _registry, light, _hall = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)

    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    trap = AsyncMock(side_effect=AssertionError("private writer called"))
    with monkeypatch.context() as patch:
        patch.setattr(NativeWriter, "read", trap)
        patch.setattr(NativeWriter, "execute", trap)
        patch.setattr(NativeWriter, "flush_confirmed", trap)
        data = await _setup(hass, entry)
        assert data["status"]["effective"] == "stale"
        assert _groups(user) == {"tessera:resident"}
        assert user.permissions.check_entity(light, "control")

        with pytest.raises(HomeAssistantError, match="restart_required"):
            await _mode(hass, entry, "off")
        assert data["status"]["effective"] == "restore_pending"
        assert _groups(user) == {"system-users"}
        assert (await store.async_load_runtime())["journal"]["phase"] == "verify"

        await _unload(hass, entry)
        data = await _setup(hass, entry)
        assert data["status"]["effective"] == "restore_pending"
        assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
        await _unload(hass, entry)
        trap.assert_not_awaited()

    # Emulate HA's public update's delayed save, then restart from its Store file.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    fresh = AuthStore(hass)
    await fresh.async_load()
    restored = await fresh.async_get_user(user.id)
    assert _groups(restored) == {"system-users"}
    assert await fresh.async_get_group("tessera:resident") is not None
    monkeypatch.setattr(hass.auth, "_store", fresh)
    hass.data.pop(controller._UNCONFIRMED_RESTORE)
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "off"
    assert (await store.async_load_runtime())["journal"] is None
    assert await store.async_load_state() == default_state_data()


async def test_lost_runtime_holds_all_writes_until_explicit_off(site, monkeypatch):
    """A deleted seen runtime is damage, and an admin can still restore."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    assert (await store.async_load_policy())["staging"]["runtime_seen"] is True
    runtime_file = Path(hass.config.path(".storage", "tessera.runtime"))
    await hass.async_add_executor_job(runtime_file.unlink)
    save = Store.async_save
    writes = []

    async def spy(store, data):
        writes.append(store.key)
        return await save(store, data)

    monkeypatch.setattr(Store, "async_save", spy)
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "unknown"
    assert data["status"]["reason"] == "runtime_invalid"
    assert _groups(user) == {"tessera:resident"}
    assert not set(writes) & {
        "auth",
        "tessera.runtime",
        "tessera.state",
        "tessera.config",
        "tessera.policy",
    }
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert _groups(user) == {"system-users"}


@pytest.mark.parametrize(
    ("key", "contents"),
    [
        ("tessera.runtime", {"version": 99, "data": {}}),
        ("tessera.runtime", {"unexpected": True}),
        ("tessera.runtime", []),
        ("tessera.state", {"version": 99, "data": {}}),
        ("tessera.state", {"version": 1, "data": {"pre_install_snapshot": None}}),
    ],
    ids=[
        "future-runtime",
        "wrong-envelope",
        "list-envelope",
        "future-state",
        "bad-state",
    ],
)
async def test_off_recovers_after_unreadable_storage(site, key, contents):
    """Explicit off removes bindings using only provenance that can still be read."""
    hass, entry, store, user, *_rest = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    path = Path(hass.config.path(".storage", key))
    payload = {**contents, "key": key} if isinstance(contents, dict) else contents
    await hass.async_add_executor_job(path.write_text, json.dumps(payload))

    intact_snapshot = key == "tessera.runtime"
    if intact_snapshot:
        assert await store.async_load_runtime() == "invalid"
    else:
        await hass.auth.async_update_user(
            user, group_ids=["system-admin", "tessera:resident"]
        )
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_runtime())["journal"] is None
    fresh = AuthStore(hass)
    await fresh.async_load()
    restored = await fresh.async_get_user(user.id)
    assert _groups(restored) == ({"system-users"} if intact_snapshot else set())
    assert data["status"]["users_without_group"] == int(not intact_snapshot)
    if not intact_snapshot:
        assert not restored.permissions.check_entity("light.unrelated", "control")


async def test_startup_resumes_journal_with_unreadable_snapshot(site, monkeypatch):
    """After restore intent is saved, the journal can recover its target alone."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    save = Store.async_save

    async def delay_mode(storage, contents):
        if storage.key != "tessera.config":
            await save(storage, contents)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_save", delay_mode)
        with pytest.raises(HomeAssistantError, match="mode_unconfirmed"):
            await _mode(hass, entry, "off")
    assert hass.data[DOMAIN][entry.entry_id]["status"]["retry_at"] is not None
    journal = (await store.async_load_runtime())["journal"]
    assert journal["target"]["bindings"][user.id] == ["system-users"]
    assert _groups(user) == {"tessera:resident"}
    await _unload(hass, entry)
    path = Path(hass.config.path(".storage", "tessera.state"))
    await hass.async_add_executor_job(path.write_text, "[]")

    data = await _setup(hass, entry)

    assert data["status"]["effective"] == "off"
    assert _groups(user) == {"system-users"}
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_runtime())["journal"] is None


async def test_first_apply_after_rollback_replaces_stale_snapshot(site, monkeypatch):
    """A later restore must respect a native restriction made after failed setup."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    execute = NativeWriter.execute
    save = Store.async_save

    async def fail_apply_binding(writer, step, **kwargs):
        if isinstance(step, Bind):
            raise OSError("test failure before binding")
        await execute(writer, step, **kwargs)

    async def lose_snapshot_cleanup(storage, contents):
        if storage.key == "tessera.state" and contents == default_state_data():
            return
        await save(storage, contents)

    with monkeypatch.context() as patch:
        patch.setattr(NativeWriter, "execute", fail_apply_binding)
        patch.setattr(Store, "async_save", lose_snapshot_cleanup)
        with pytest.raises(HomeAssistantError, match="state_unconfirmed"):
            await _mode(hass, entry, "enforce")
    assert hass.data[DOMAIN][entry.entry_id]["status"]["retry_at"] is not None
    assert (await store.async_load_runtime())["journal"] is None
    assert _groups(user) == {"system-users"}
    assert (await store.async_load_state())["pre_install_snapshot"]["users"] == [
        {"user_id": user.id, "group_ids": ["system-users"]}
    ]
    await hass.auth.async_update_user(user, group_ids=["system-read-only"])

    assert (await _mode(hass, entry, "enforce"))["effective"] == "enforced"
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert _groups(user) == {"system-read-only"}
    assert not user.permissions.check_entity("light.unrelated", "control")


async def test_explicit_enforce_confirms_legacy_marker_clear_before_apply(
    site, monkeypatch
):
    """A failed marker clear blocks activation and a retry allows normal startup."""
    hass, entry, store, user, *_rest = site
    assert await store.async_save_runtime_confirmed(default_runtime_data())
    await store.async_mark_apply_in_progress(
        AuthRecoverySnapshot((UserGroupSnapshot(user.id, ("system-users",)),))
    )
    data = await _setup(hass, entry)
    assert data["status"]["reason"] == "legacy_after_runtime"
    await hass.async_block_till_done()
    save = Store.async_save

    async def lose_marker_clear(storage, contents):
        if storage.key != "tessera.state":
            await save(storage, contents)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_save", lose_marker_clear)
        with pytest.raises(HomeAssistantError, match="state_unconfirmed"):
            await _mode(hass, entry, "enforce")
    assert (await store.async_load_config())["mode"] == "monitor"
    assert (await store.async_load_state())["apply_in_progress"] is True
    assert _groups(user) == {"system-users"}

    assert (await _mode(hass, entry, "enforce"))["effective"] == "enforced"
    assert (await store.async_load_state())["apply_in_progress"] is False
    await _unload(hass, entry)
    assert (await _setup(hass, entry))["status"]["effective"] == "enforced"
    assert _groups(user) == {"tessera:resident"}


@pytest.mark.parametrize(
    "kind", ["legacy_live", "legacy_journal", "legacy_enforce", "old_snapshot"]
)
async def test_legacy_startup_paths(site, kind):
    """Legacy recovery is distinguished from saved-mode mismatch and stale data."""
    hass, entry, store, user, *_rest = site
    snapshot = AuthRecoverySnapshot((UserGroupSnapshot(user.id, ("system-users",)),))
    writer = NativeWriter(hass)
    if kind in ("legacy_journal", "legacy_enforce"):
        await store.async_mark_apply_in_progress(snapshot)
    else:
        await store.async_set_pre_install_snapshot(snapshot)
    if kind != "old_snapshot":
        await writer.execute(
            SetPolicy("tessera:resident", {"entities": {"entity_ids": {}}})
        )
        await hass.auth.async_update_user(user, group_ids=["tessera:resident"])
    else:
        await hass.auth.async_update_user(user, group_ids=["system-read-only"])
    if kind in ("legacy_enforce", "old_snapshot"):
        assert await store.async_set_mode_confirmed("enforce")
    assert await writer.flush_confirmed()
    data = await _setup(hass, entry)
    if kind == "legacy_live":
        assert data["status"]["effective"] == "legacy_live"
        assert _groups(user) == {"tessera:resident"}
        assert "preview" in data
    elif kind == "legacy_journal":
        assert data["status"]["effective"] == "monitor"
        assert _groups(user) == {"system-users"}
        assert await store.async_load_state() == default_state_data()
        assert (await store.async_load_runtime())["journal"] is None
    else:
        assert data["status"]["effective"] == "enforced"
        assert (await _mode(hass, entry, "off"))["effective"] == "off"
        expected = "system-users" if kind == "legacy_enforce" else "system-read-only"
        assert _groups(user) == {expected}
        assert (await store.async_load_state())["apply_in_progress"] is False


async def test_rebind_recaptures_detached_account_after_external_revocation(
    site, monkeypatch
):
    """A race after capture cannot make restore replay a revoked native group."""
    hass, entry, store, _user, *_rest = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    late = await hass.auth.async_create_user("late", group_ids=["system-users"])
    persist = store.async_save_state_confirmed
    injected = False

    async def revoke_after_capture(state):
        nonlocal injected
        result = await persist(state)
        if not injected:
            injected = True
            await hass.auth.async_update_user(late, group_ids=["system-read-only"])
        return result

    # Setup uses its own TesseraStore against the same real files.
    monkeypatch.setattr(
        data["store"], "async_save_state_confirmed", revoke_after_capture
    )
    async with mutation_lock(hass):
        result = await data["controller"].run("change")
        assert result["reason"] == "native_changed"
        assert result["retry_at"] is not None
        assert _groups(late) == {"system-read-only"}
        assert (await data["controller"].run("change"))["effective"] == "enforced"
    assert "tessera:__default__" in _groups(late)
    await _mode(hass, entry, "off")
    assert _groups(late) == {"system-read-only"}
    assert not late.permissions.check_entity("light.unrelated", "control")


@pytest.mark.parametrize("raises", [False, True], ids=["swallowed", "raised"])
@pytest.mark.parametrize("file", ["tessera.state", "auth"])
async def test_unconfirmed_store_write_prevents_effective_apply(
    site, monkeypatch, file, raises
):
    """A failed snapshot or auth write cannot report confirmed enforce.

    HA logs the write error up to 2026.12 and raises it from 2027.1.
    """
    hass, entry, store, user, *_rest = site
    data = await _setup(hass, entry)
    assert await NativeWriter(hass).flush_confirmed()
    save = Store.async_save
    attempts = []

    async def swallow(storage, contents):
        if storage.key == file:
            attempts.append(file)
            if raises:
                raise WriteError("simulated write failure")
            return
        await save(storage, contents)

    monkeypatch.setattr(Store, "async_save", swallow)
    with pytest.raises(HomeAssistantError, match="unconfirmed"):
        await _mode(hass, entry, "enforce")
    assert attempts
    fresh = AuthStore(hass)
    await fresh.async_load()
    assert _groups(await fresh.async_get_user(user.id)) == {"system-users"}
    if file == "tessera.state":
        assert _groups(user) == {"system-users"}
        assert data["status"]["effective"] == "unknown"
        assert data["status"]["desired_mode"] == "enforce"
        assert data["status"]["retry_at"] is not None
        assert data["status"]["reason"] == "snapshot_unconfirmed"
        assert await store.async_load_runtime() == "missing"
    else:
        assert _groups(user) == {"tessera:resident"}
        assert data["status"]["effective"] == "unknown"
        assert data["status"]["reason"] == "auth_unconfirmed"
        assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
        monkeypatch.setattr(Store, "async_save", save)
        await hass.services.async_call(DOMAIN, tessera.SERVICE_RECOMPILE, blocking=True)
        assert data["status"]["effective"] == "enforced"
        assert (await store.async_load_runtime())["journal"] is None


@pytest.mark.parametrize("phase", ["open", "verify"])
async def test_failed_journal_readback_recovers_the_record_on_disk(
    site, monkeypatch, phase
):
    """Reconcile a durable journal after a transient error reading it back."""
    hass, entry, store, user, *_rest = site
    data = await _setup(hass, entry)
    save, load = Store.async_save, Store.async_load
    execute = NativeWriter.execute
    steps = []
    fail_read = False
    failed = False

    async def arm_after_journal_save(storage, contents):
        nonlocal fail_read
        await save(storage, contents)
        if storage.key == "tessera.runtime" and (journal := contents["journal"]):
            fail_read = not failed and journal["phase"] == phase

    async def fail_one_read(storage):
        nonlocal fail_read, failed
        if storage.key == "tessera.runtime" and fail_read:
            fail_read = False
            failed = True
            raise OSError("test readback failure")
        return await load(storage)

    async def track_step(writer, step, **kwargs):
        steps.append(step)
        await execute(writer, step, **kwargs)

    monkeypatch.setattr(Store, "async_save", arm_after_journal_save)
    monkeypatch.setattr(Store, "async_load", fail_one_read)
    monkeypatch.setattr(NativeWriter, "execute", track_step)

    if phase == "open":
        with pytest.raises(HomeAssistantError, match="interrupted"):
            await _mode(hass, entry, "enforce")
        assert data["status"]["effective"] == "monitor"
        assert steps == []
        expected = {"system-users"}
    else:
        assert (await _mode(hass, entry, "enforce"))["effective"] == "enforced"
        assert sum(isinstance(step, Bind) for step in steps) == 1
        expected = {"tessera:resident"}
    assert failed
    assert (await store.async_load_runtime())["journal"] is None
    fresh = AuthStore(hass)
    await fresh.async_load()
    assert _groups(await fresh.async_get_user(user.id)) == expected


@pytest.mark.parametrize("step_number", [1, 2, 3])
async def test_shutdown_mid_apply_recovers_from_final_auth_write(
    site, monkeypatch, step_number
):
    """HA's final save can contain a partial apply that startup must roll back."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    assert await NativeWriter(hass).flush_confirmed()
    execute = NativeWriter.execute
    seen = 0

    async def stop_during_step(writer, step, **kwargs):
        nonlocal seen
        await execute(writer, step, **kwargs)
        seen += 1
        if seen == step_number:
            hass.set_state(CoreState.stopping)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(NativeWriter, "execute", stop_during_step)
            with pytest.raises(HomeAssistantError, match="journal_unconfirmed"):
                await _mode(hass, entry, "enforce")
        assert seen >= step_number
        assert (await store.async_load_runtime())["journal"]["phase"] == "open"
        hass.set_state(CoreState.final_write)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
    finally:
        hass.set_state(CoreState.running)

    await _unload(hass, entry)
    fresh = AuthStore(hass)
    await fresh.async_load()
    assert _groups(await fresh.async_get_user(user.id)) == {"tessera:resident"}
    monkeypatch.setattr(hass.auth, "_store", fresh)
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "monitor"
    assert (await store.async_load_runtime())["journal"] is None
    confirmed = AuthStore(hass)
    await confirmed.async_load()
    assert _groups(await confirmed.async_get_user(user.id)) == {"system-users"}


async def test_external_restriction_during_auth_save_survives_rollback(
    site, monkeypatch
):
    """The apply cannot commit a native image invalidated by a concurrent HA edit."""
    hass, entry, store, user, *_rest = site
    data = await _setup(hass, entry)
    auth_file = hass.auth._store._store
    write = auth_file._async_write_data
    edited = False

    async def edit_after_write(contents):
        nonlocal edited
        await write(contents)
        if not edited:
            edited = True
            await hass.auth.async_update_user(user, group_ids=["system-read-only"])

    monkeypatch.setattr(auth_file, "_async_write_data", edit_after_write)
    with pytest.raises(HomeAssistantError, match="auth_unconfirmed"):
        await _mode(hass, entry, "enforce")
    assert edited
    assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
    with pytest.raises(HomeAssistantError, match="interrupted") as error:
        await hass.services.async_call(DOMAIN, tessera.SERVICE_RECOMPILE, blocking=True)
    assert error.value.translation_key == "saved_not_applied"

    status = data["status"]
    assert (status["desired_mode"], status["effective"], status["reason"]) == (
        "monitor",
        "monitor",
        "interrupted",
    )
    assert status["global_read_users"] == 1
    assert (await store.async_load_runtime())["journal"] is None
    confirmed = AuthStore(hass)
    await confirmed.async_load()
    restricted = await confirmed.async_get_user(user.id)
    assert _groups(restricted) == {"system-read-only"}
    assert restricted.permissions.check_entity("light.unrelated", "read")
    assert not restricted.permissions.check_entity("light.unrelated", "control")


async def test_admin_handover_repair_guides_safe_restore(site, monkeypatch):
    """Restore preserves the only active admin and describes how to proceed."""
    hass, entry, store, user, *_rest = site
    await _admin_role(store, True)
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}
    owner = next(
        account for account in await hass.auth.async_get_users() if account.is_owner
    )
    with monkeypatch.context() as patch:
        patch.setattr(owner, "is_active", False)
        with pytest.raises(HomeAssistantError, match="admin_handover"):
            await _mode(hass, entry, "off")
        assert (await store.async_load_config())["mode"] == "enforce"
        assert (await store.async_load_runtime())["journal"] is None
        assert _groups(user) == {"system-admin", "tessera:resident"}

    issue_id = f"{entry.entry_id}_{controller.REPAIR_RESTORE_FAIL_SAFE}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue.translation_key == "admin_handover"
    for path in ("strings.json", "translations/en.json"):
        translation = Path(tessera.__file__).parent / path
        description = json.loads(translation.read_text())["issues"][
            issue.translation_key
        ]["description"]
        assert "second active administrator or owner in Home Assistant" in description
        assert "Then try again" in description
    assert data["status"]["reason"] == "admin_handover"
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert _groups(user) == {"system-users"}
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("native_admin", [False, True])
@pytest.mark.parametrize("revoke_before_off", [False, True])
async def test_admin_role_provenance_controls_revocation_and_off(
    site, native_admin, revoke_before_off
):
    """Tessera promotions end on role revocation or on switching directly to off."""
    hass, entry, store, user, *_rest = site
    if native_admin:
        await hass.auth.async_update_user(user, group_ids=["system-admin"])
    await _admin_role(store, True)
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    assert await _persisted_groups(hass, user) == {"system-admin", "tessera:resident"}
    assert user.permissions.check_entity("light.unrelated", "control")
    assert (await store.async_load_runtime())["admin"] == (
        {} if native_admin else {user.id: "confirmed"}
    )

    expected = {"system-admin"} if native_admin else set()
    if revoke_before_off:
        await hass.services.async_call(
            DOMAIN,
            tessera.SERVICE_SET_MEMBERSHIP,
            {"user_id": user.id, "role_ids": []},
            blocking=True,
        )
        assert hass.data[DOMAIN][entry.entry_id]["status"]["effective"] == "enforced"
        assert await _persisted_groups(hass, user) == expected | {"tessera:__default__"}
        assert (
            user.permissions.check_entity("light.unrelated", "control") is native_admin
        )
        assert (await store.async_load_runtime())["admin"] == {}

    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == (expected or {"system-users"})


async def _rename_tessera_admin(site):
    hass, entry, store, user, *_ = site
    await _admin_role(store, True)
    await _setup(hass, entry)
    assert (await _mode(hass, entry, "enforce"))["effective"] == "enforced"
    assert _groups(user) == {"system-admin", "tessera:resident"}
    await hass.auth.async_update_user(user, name="Renamed", group_ids=["system-admin"])
    assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}


@pytest.mark.parametrize(
    ("provenance", "snapshot_groups", "target"),
    [
        ("confirmed", ["system-users"], "system-users"),
        ("pending", None, "system-users"),
        ("unclear", ["system-admin", "system-read-only"], "system-read-only"),
    ],
)
async def test_off_revokes_renamed_tessera_admin_and_preserves_native_admin(
    site, provenance, snapshot_groups, target
):
    """Going off immediately after a native rename revokes the Tessera grant."""
    hass, entry, store, user, *_ = site
    native = await hass.auth.async_create_user("native", group_ids=["system-admin"])
    await _rename_tessera_admin(site)
    await hass.auth.async_update_user(native, name="Native", group_ids=["system-admin"])
    if provenance != "confirmed":
        runtime = await store.async_load_runtime()
        runtime["admin"][user.id] = provenance
        assert await store.async_save_runtime_confirmed(runtime)
        state = await store.async_load_state()
        if snapshot_groups is None:
            state["pre_install_snapshot"] = None
        else:
            state["pre_install_snapshot"]["users"] = [
                {"user_id": user.id, "group_ids": snapshot_groups}
            ]
        assert await store.async_save_state_confirmed(state)

    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == {target}
    assert await _persisted_groups(hass, native) == {"system-admin"}


async def test_off_refuses_to_demote_last_active_renamed_admin(site, monkeypatch):
    """The survivor check refuses before writing auth, runtime, or mode."""
    hass, entry, store, user, *_ = site
    await _rename_tessera_admin(site)
    owner = next(
        account for account in await hass.auth.async_get_users() if account.is_owner
    )
    monkeypatch.setattr(owner, "is_active", False)
    save = AsyncMock(side_effect=AssertionError("handover must not write"))
    update = AsyncMock(side_effect=AssertionError("handover must not mutate auth"))
    execute = AsyncMock(side_effect=AssertionError("handover must not mutate groups"))
    monkeypatch.setattr(Store, "async_save", save)
    monkeypatch.setattr(hass.auth, "async_update_user", update)
    monkeypatch.setattr(NativeWriter, "execute", execute)

    with pytest.raises(HomeAssistantError, match="admin_handover"):
        await _mode(hass, entry, "off")

    save.assert_not_awaited()
    update.assert_not_awaited()
    execute.assert_not_awaited()
    assert (await store.async_load_config())["mode"] == "enforce"
    assert (await store.async_load_runtime())["journal"] is None
    assert _groups(user) == {"system-admin"}


@pytest.mark.parametrize("runtime", ["missing", "invalid"])
async def test_off_preserves_detached_admin_without_trusted_provenance(site, runtime):
    """Loss of runtime leaves detached native groups alone."""
    hass, entry, _store, user, *_ = site
    await _rename_tessera_admin(site)
    path = Path(hass.config.path(".storage", "tessera.runtime"))
    if runtime == "missing":
        await hass.async_add_executor_job(path.unlink)
    else:
        await hass.async_add_executor_job(path.write_text, "{}")

    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == {"system-admin"}


@pytest.mark.parametrize(
    ("after_bind", "auth_saved"), [(False, False), (True, False), (True, True)]
)
async def test_startup_recovers_interrupted_restore_of_renamed_admin(
    site, monkeypatch, after_bind, auth_saved
):
    """A fresh auth store selects resume or commit around the public update."""
    hass, entry, store, user, *_ = site
    await _rename_tessera_admin(site)
    assert await NativeWriter(hass).flush_confirmed()
    assert await _persisted_groups(hass, user) == {"system-admin"}

    class PowerLoss(BaseException):
        """Interrupt the restore before its next journal operation."""

    async def interrupt(account, *, group_ids):
        assert account is user
        assert group_ids == ["system-users"]
        if after_bind:
            await update(account, group_ids=group_ids)
            if auth_saved:
                assert await NativeWriter(hass).flush_confirmed()
        raise PowerLoss

    with monkeypatch.context() as patch:
        update = hass.auth.async_update_user
        patch.setattr(hass.auth, "async_update_user", interrupt)
        if not auth_saved:
            # A crash can discard HA's delayed save. Keep this disk state
            # independent of test scheduling.
            patch.setattr(AuthStore, "_async_schedule_save", lambda *_a, **_kw: None)
        data = hass.data[DOMAIN][entry.entry_id]
        async with mutation_lock(hass):
            with pytest.raises(PowerLoss):
                await data["controller"].set_mode("off")

    journal = (await store.async_load_runtime())["journal"]
    assert journal["phase"] == "open"
    assert journal["target"]["bindings"] == {user.id: ["system-users"]}
    assert (await store.async_load_config())["mode"] == "off"
    await _unload(hass, entry)
    fresh = AuthStore(hass)
    await fresh.async_load()
    monkeypatch.setattr(hass.auth, "_store", fresh)
    assert _groups(await fresh.async_get_user(user.id)) == {
        "system-users" if auth_saved else "system-admin"
    }
    decide = controller.decide_startup
    actions = []

    def record_decision(*args):
        decision = decide(*args)
        actions.append(decision["action"])
        return decision

    monkeypatch.setattr(controller, "decide_startup", record_decision)
    data = await _setup(hass, entry)
    assert actions[0] == ("commit" if auth_saved else "continue_restore")
    assert data["status"]["effective"] == "off"
    assert await _persisted_groups(hass, user) == {"system-users"}
    assert await store.async_load_runtime() == default_runtime_data()


@pytest.mark.parametrize(
    ("line", "operation"),
    [("validated", "remove"), ("future", "off"), ("future", "remove")],
)
async def test_renamed_tessera_admin_lifecycle_restore(
    site, monkeypatch, line, operation
):
    """Off and removal revoke a detached grant on both HA lines."""
    hass, entry, store, user, *_ = site
    await _rename_tessera_admin(site)
    if line == "future":
        await _unload(hass, entry)
        monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
        for operation_name in ("read", "execute", "flush_confirmed"):
            monkeypatch.setattr(
                NativeWriter,
                operation_name,
                AsyncMock(side_effect=AssertionError("private auth API used")),
            )
        await _setup(hass, entry)

    async def restore():
        if operation == "off":
            assert (await _mode(hass, entry, "off"))["effective"] == "off"
        else:
            await tessera.async_remove_entry(hass, entry)

    if line == "validated":
        await restore()
    else:
        if operation == "off":
            with pytest.raises(HomeAssistantError, match="restart_required"):
                await restore()
        else:
            await restore()
        assert _groups(user) == {"system-users"}
        assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        if operation == "off":
            await _unload(hass, entry)
        fresh = AuthStore(hass)
        await fresh.async_load()
        monkeypatch.setattr(hass.auth, "_store", fresh)
        hass.data.pop(controller._UNCONFIRMED_RESTORE)
        if operation == "off":
            assert (await _setup(hass, entry))["status"]["effective"] == "off"
        else:
            await restore()

    assert await _persisted_groups(hass, user) == {"system-users"}
    assert await store.async_load_runtime() == default_runtime_data()
    assert await store.async_load_state() == default_state_data()


async def test_last_tessera_admin_revocation_refuses_before_writes(site, monkeypatch):
    """A surviving active owner or existing admin is required before writes."""
    hass, entry, store, user, *_rest = site
    await _admin_role(store, True)
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    owner = next(
        account for account in await hass.auth.async_get_users() if account.is_owner
    )
    monkeypatch.setattr(owner, "is_active", False)
    await _admin_role(store, False)
    save = AsyncMock(side_effect=AssertionError("handover must not write"))
    monkeypatch.setattr(Store, "async_save", save)
    execute = AsyncMock(side_effect=AssertionError("handover must not mutate auth"))
    monkeypatch.setattr(NativeWriter, "execute", execute)
    with pytest.raises(HomeAssistantError, match="admin_handover") as error:
        await _recompile(hass, entry)
    assert error.value.translation_key == "saved_not_applied"
    status = hass.data[DOMAIN][entry.entry_id]["status"]
    assert (status["effective"], status["reason"]) == ("stale", "admin_handover")
    save.assert_not_awaited()
    execute.assert_not_awaited()
    assert "system-admin" in _groups(user)
    assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}


@pytest.mark.parametrize("role", [False, True])
@pytest.mark.parametrize("runtime", ["missing", "damaged", "t4"])
async def test_live_legacy_admin_migration_and_repair(site, role, runtime):
    """Migration records ambiguity before computing role-based revocations."""
    hass, entry, store, user, *_rest = site
    await _legacy_admin(site, role=role)
    if runtime == "damaged":
        policy = await store.async_load_policy()
        policy["staging"]["runtime_seen"] = True
        await store.async_save_policy(policy)
    if runtime == "t4":
        assert await store.async_save_runtime_confirmed(default_runtime_data())
    data = await _setup(hass, entry)
    if runtime == "damaged":
        assert data["status"]["reason"] == "runtime_invalid"
        await _mode(hass, entry, "enforce")
    assert data["status"]["effective"] == "enforced"
    assert data["status"]["admin_unclear"] == 1
    assert (await store.async_load_runtime())["admin"] == {user.id: "unclear"}
    assert await _persisted_groups(hass, user) == {"system-admin", "tessera:resident"}
    repairs = ir.async_get(hass)
    issue = repairs.async_get_issue(DOMAIN, controller.REPAIR_ADMIN_UNCLEAR)
    assert issue.translation_key == "admin_unclear"
    assert issue.translation_placeholders["reason"] == "1"
    assert (await _mode(hass, entry, "off"))["admin_unclear"] == 0
    assert await _persisted_groups(hass, user) == {"system-users"}
    assert repairs.async_get_issue(DOMAIN, controller.REPAIR_ADMIN_UNCLEAR) is None


async def test_off_does_not_trust_missing_provenance_from_t4(site):
    """Direct restore stays available before a valid T4 runtime is migrated."""
    hass, entry, store, user, *_rest = site
    await _legacy_admin(site, role=True)
    assert await store.async_save_runtime_confirmed(default_runtime_data())
    assert await store.async_set_mode_confirmed("monitor")
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "legacy_live"
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == {"system-users"}


async def test_unconfirmed_admin_marker_keeps_live_auth_unchanged(site, monkeypatch):
    """An acknowledged runtime alone cannot complete the T4 migration."""
    hass, entry, store, user, *_rest = site
    await _legacy_admin(site, role=False)
    assert await store.async_save_runtime_confirmed(default_runtime_data())
    save = Store.async_save

    async def drop_marker(storage, payload):
        if storage.key == "tessera.policy" and payload["staging"].get(
            controller.ADMIN_PROVENANCE_MARKER
        ):
            return
        await save(storage, payload)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_save", drop_marker)
        writer = AsyncMock(
            side_effect=AssertionError("unconfirmed migration changed auth")
        )
        patch.setattr(NativeWriter, "execute", writer)
        data = await _setup(hass, entry)
        assert (data["status"]["effective"], data["status"]["reason"]) == (
            "stale",
            "runtime_unconfirmed",
        )
        writer.assert_not_awaited()
    assert data["status"]["retry_at"] is not None
    assert await _persisted_groups(hass, user) == {"tessera:resident", "system-admin"}
    assert (await _recompile(hass, entry))["admin_unclear"] == 1
    assert (await store.async_load_policy())["staging"][
        controller.ADMIN_PROVENANCE_MARKER
    ]


@pytest.mark.parametrize("resolution", ["tessera", "remove", "native"])
async def test_unclear_admin_resolution(site, resolution):
    """Exercise all three repair paths with HA's native group replacement."""
    hass, entry, store, user, *_rest = site
    await _legacy_admin(site, role=True)
    data = await _setup(hass, entry)
    assert data["status"]["admin_unclear"] == 1
    if resolution != "tessera":
        await _admin_role(store, False)
        assert (await _recompile(hass, entry))["admin_unclear"] == 1
        assert user.is_admin
    await hass.auth.async_update_user(user, group_ids=["system-users"])
    assert (await _recompile(hass, entry))["admin_unclear"] == 0
    assert user.is_admin is (resolution == "tessera")
    assert (await store.async_load_runtime())["admin"] == (
        {user.id: "confirmed"} if resolution == "tessera" else {}
    )
    if resolution == "native":
        await hass.auth.async_update_user(user, group_ids=["system-admin"])
        await _recompile(hass, entry)
        assert (await store.async_load_runtime())["admin"] == {}
        assert user.is_admin
    await _admin_role(store, False)
    await _recompile(hass, entry)
    assert user.is_admin is (resolution == "native")
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == {
        "system-admin" if resolution == "native" else "system-users"
    }


@pytest.mark.parametrize("edit", ["rename", "unobserved", "observed"])
async def test_native_admin_edit_supersedes_detached_tessera_provenance(site, edit):
    """Only a run that sees an account without admin ends Tessera provenance."""
    hass, entry, store, user, *_rest = site
    await _admin_role(store, True)
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}

    await _admin_role(store, False)
    if edit != "rename":
        await hass.auth.async_update_user(user, group_ids=["system-users"])
        if edit == "observed":
            await _recompile(hass, entry)
            assert (await store.async_load_runtime())["admin"] == {}
    await hass.auth.async_update_user(user, name="Renamed", group_ids=["system-admin"])

    if edit != "observed":
        # Rebinding while the role remains must also retain proven origin.
        await _admin_role(store, True)
        await _recompile(hass, entry)
        assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}
        await hass.auth.async_update_user(user, group_ids=["system-admin"])
        await _admin_role(store, False)
    await _recompile(hass, entry)
    assert (await store.async_load_runtime())["admin"] == {}
    groups = {"tessera:resident"}
    if edit == "observed":
        groups.add("system-admin")
    assert await _persisted_groups(hass, user) == groups
    assert user.permissions.check_entity("light.unrelated", "control") is (
        edit == "observed"
    )


@pytest.mark.parametrize("revoke_first", [False, True])
async def test_regrant_after_native_demotion_does_not_restore_snapshot_admin(
    site, revoke_first
):
    """The old admin baseline cannot outlive a demotion followed by a Tessera grant."""
    hass, entry, store, user, *_rest = site
    await hass.auth.async_update_user(user, group_ids=["system-admin"])
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.auth.async_update_user(
        user, group_ids=["system-read-only", "tessera:resident"]
    )
    await _admin_role(store, True)
    await _recompile(hass, entry)
    assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}
    assert user.is_admin
    if revoke_first:
        await _admin_role(store, False)
        await _recompile(hass, entry)
        assert not user.is_admin
    await _mode(hass, entry, "off")
    assert await _persisted_groups(hass, user) == {"system-read-only"}
    assert not user.permissions.check_entity("light.unrelated", "control")


async def test_enforce_with_bindings_and_missing_snapshot_writes_nothing(
    site, monkeypatch
):
    """Missing recovery state blocks enforce and still allows explicit off."""
    hass, entry, store, user, *_rest = site
    await _legacy_admin(site, role=True)
    assert await store.async_clear_recovery_state_confirmed()
    with monkeypatch.context() as patch:
        save = AsyncMock(side_effect=AssertionError("missing snapshot must not write"))
        patch.setattr(Store, "async_save", save)
        execute = AsyncMock(
            side_effect=AssertionError("missing snapshot must not mutate auth")
        )
        patch.setattr(NativeWriter, "execute", execute)
        data = await _setup(hass, entry)
        assert (data["status"]["effective"], data["status"]["reason"]) == (
            "unknown",
            "snapshot_missing",
        )
        with pytest.raises(HomeAssistantError, match="snapshot_missing"):
            await _mode(hass, entry, "enforce")
        save.assert_not_awaited()
        execute.assert_not_awaited()
        assert user.is_admin
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == set()


async def test_restore_with_no_proven_group_reports_ungrouped_user(site):
    """Recovery reports an account that has no proven native fallback group."""
    hass, entry, store, user, *_rest = site
    writer = NativeWriter(hass)
    await writer.execute(
        SetPolicy("tessera:resident", {"entities": {"entity_ids": {}}})
    )
    await hass.auth.async_update_user(user, group_ids=["tessera:resident"])
    assert await writer.flush_confirmed()
    await _setup(hass, entry)

    status = await _mode(hass, entry, "off")
    assert status["effective"] == "off"
    assert status["users_without_group"] == 1
    assert _groups(user) == set()
    assert not user.permissions.check_entity("light.unrelated", "control")
    assert (await store.async_load_runtime())["journal"] is None


async def test_existing_tessera_holder_is_not_captured_as_preinstall_admin(site):
    """An old binding cannot pass off an unknown admin grant as pre-install."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    older = await hass.auth.async_create_user(
        "older member", group_ids=["system-users"]
    )
    await hass.auth.async_update_user(
        older, group_ids=["system-admin", "tessera:resident"]
    )

    await hass.services.async_call(DOMAIN, tessera.SERVICE_RECOMPILE, blocking=True)
    snapshot = (await store.async_load_state())["pre_install_snapshot"]
    assert older.id not in {record["user_id"] for record in snapshot["users"]}
    assert "system-admin" in _groups(older)

    result = await _mode(hass, entry, "off")
    assert result["effective"] == "off"
    assert result["users_without_group"] == 1
    assert _groups(user) == {"system-users"}
    assert _groups(older) == set()
    assert not older.is_admin


@pytest.mark.parametrize("after_bind", [False, True])
async def test_admin_grant_crash_recovers_then_role_revocation_works(
    site, monkeypatch, after_bind
):
    """The promotion stays pending through a crash and has to be confirmed again."""
    hass, entry, store, user, *_rest = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _admin_role(store, True)
    execute = NativeWriter.execute

    class Interrupted(BaseException):
        pass

    async def crash(writer, step, **kwargs):
        if isinstance(step, Bind) and "system-admin" in step.group_ids:
            opened = await store.async_load_runtime()
            assert opened["journal"]["phase"] == "open"
            assert opened["admin"] == {user.id: "pending"}
            if after_bind:
                await execute(writer, step, **kwargs)
                assert await writer.flush_confirmed()
            raise Interrupted
        await execute(writer, step, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(NativeWriter, "execute", crash)
        async with mutation_lock(hass):
            with pytest.raises(Interrupted):
                await data["controller"].run("change")
    assert ("system-admin" in (await _persisted_groups(hass, user))) is after_bind
    await _unload(hass, entry)
    fresh = AuthStore(hass)
    await fresh.async_load()
    monkeypatch.setattr(hass.auth, "_store", fresh)
    data = await _setup(hass, entry)
    assert (data["status"]["effective"], data["status"]["reason"]) == (
        "stale",
        "interrupted",
    )
    assert (await store.async_load_runtime())["admin"] == {}
    assert await _persisted_groups(hass, user) == {"tessera:resident"}

    assert (await _recompile(hass, entry))["effective"] == "enforced"
    assert (await store.async_load_runtime())["admin"] == {user.id: "confirmed"}
    await _admin_role(store, False)
    await _recompile(hass, entry)
    assert await _persisted_groups(hass, user) == {"tessera:resident"}
    assert (await store.async_load_runtime())["admin"] == {}


@pytest.mark.parametrize("operation", ["disable", "remove"])
async def test_unvalidated_lifecycle_restore_explains_restart(
    site, monkeypatch, operation
):
    """Both lifecycle paths restore access and leave a persistent restart hint."""
    hass, entry, store, user, *_rest = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    data = await _setup(hass, entry)
    if operation == "disable":
        entry.disabled_by = ConfigEntryDisabler.USER
        assert await tessera.async_unload_entry(hass, entry)
    else:
        await _unload(hass, entry)
        await tessera.async_remove_entry(hass, entry)

    assert _groups(user) == {"system-users"}
    assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
    if operation == "disable":
        assert (data["status"]["effective"], data["status"]["reason"]) == (
            "restore_pending",
            "restart_required",
        )
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore")
    assert issue is not None and issue.is_persistent
    assert issue.translation_key == "restart_required"
    assert issue.translation_placeholders["reason"] == "restart_required"
    translation = Path(tessera.__file__).parent / "translations/de.json"
    assert json.loads(translation.read_text())["issues"][issue.translation_key][
        "description"
    ] == (
        "Die Rechte sind zurückgesetzt. Prüfe sie nach dem nächsten HA-Neustart "
        "kurz in Home Assistant. Danach kannst du diesen Hinweis ignorieren. ({reason})"
    )


async def test_matrix_save_and_preflight_report_current_status_and_suspended_targets(
    site, monkeypatch
):
    """A stored cell succeeds over WS while the previous HA rights still apply."""
    hass, entry, store, user, registry, light, _hall = site
    area_id = registry.async_get(light).area_id
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    data = await _setup(hass, entry)

    policy = await store.async_load_policy()
    policy["area_grants"]["missing_area"] = {"resident": {"read": True}}
    policy["floor_grants"]["missing_floor"] = {"resident": {"read": True}}
    policy["label_grants"]["missing_label"] = {"resident": {"read": True}}
    policy["entity_overrides"]["light.missing"] = {"resident": {"read": True}}
    policy["staging"]["targets"].update(
        {
            "entity": {"light.missing": "missing-registry-id"},
            "floor": {"missing_floor": "missing"},
            "label": {"missing_label": "missing"},
        }
    )
    policy["staging"]["targets"]["area"]["missing_area"] = "missing"
    await store.async_save_policy(policy)

    matrix = await tessera.tessera_websocket.async_set_matrix_grant(
        hass, area_id=area_id, role_id="resident", read=True, control=False
    )
    saved = await store.async_load_policy()
    assert saved["area_grants"][area_id]["resident"] == {"read": True}
    assert matrix["grants"][area_id]["resident"] == {"read": True, "control": False}
    assert user.permissions.check_entity(light, "control")
    assert matrix["status"] == data["status"]
    assert matrix["status"]["effective"] == "stale"
    assert matrix["status"]["reason"] == "line_unvalidated"
    assert matrix["status"]["suspended"] == 4
    assert matrix["suspended"] == {
        "area": ["missing_area"],
        "floor": ["missing_floor"],
        "label": ["missing_label"],
        "entity": ["light.missing"],
    }
    assert not matrix["admin_unclear_users"]
    assert not matrix["users_without_group"]
    assert await tessera.tessera_websocket.async_get_matrix(hass) == matrix

    write = AsyncMock(side_effect=AssertionError("preflight is read-only"))
    monkeypatch.setattr(Store, "async_save", write)
    result = await hass.services.async_call(
        DOMAIN, tessera.SERVICE_PREFLIGHT, blocking=True, return_response=True
    )
    assert result["status"] == matrix["status"]
    assert result["suspended"] == matrix["suspended"]
    assert "admin_unclear_users" not in result
    assert "users_without_group" not in result
    assert user.permissions.check_entity(light, "control")
    write.assert_not_awaited()


async def test_matrix_reports_names_for_unclear_and_ungrouped_users(site):
    """The admin matrix resolves the affected accounts to ID and name pairs."""
    hass, entry, store, user, *_rest = site
    await _legacy_admin(site, role=False)
    await _setup(hass, entry)
    matrix = await tessera.tessera_websocket.async_get_matrix(hass)
    assert matrix["status"]["admin_unclear"] == 1
    assert matrix["admin_unclear_users"] == [{"id": user.id, "name": user.name}]
    assert matrix["users_without_group"] == []

    # No snapshot or provenance can justify a broad fallback for the new user.
    ungrouped = await hass.auth.async_create_user("guest", group_ids=["system-users"])
    await hass.auth.async_update_user(ungrouped, group_ids=["tessera:resident"])
    await _mode(hass, entry, "off")
    assert _groups(ungrouped) == set()
    assert (await store.async_load_runtime())["journal"] is None
    matrix = await tessera.tessera_websocket.async_get_matrix(hass)
    assert matrix["status"]["users_without_group"] == 1
    assert matrix["users_without_group"] == [
        {"id": ungrouped.id, "name": ungrouped.name}
    ]
    assert matrix["admin_unclear_users"] == []


@pytest.mark.parametrize("provenance", ["pending", "confirmed", "unclear"])
async def test_detached_admin_snapshot_preserves_proven_native_groups(site, provenance):
    """Rebinding a detached admin neither records admin nor loses the baseline."""
    hass, entry, store, user, *_ = site
    await hass.auth.async_update_user(user, group_ids=["system-read-only"])
    await _admin_role(store, True)
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    runtime = await store.async_load_runtime()
    runtime["admin"][user.id] = provenance
    assert await store.async_save_runtime_confirmed(runtime)

    await hass.auth.async_update_user(user, name="Renamed", group_ids=["system-admin"])
    await _recompile(hass, entry)

    assert (await store.async_load_runtime())["admin"] == {user.id: provenance}
    snapshot = (await store.async_load_state())["pre_install_snapshot"]
    assert snapshot["users"] == [
        {"user_id": user.id, "group_ids": ["system-read-only"]}
    ]
    await _mode(hass, entry, "off")
    assert await _persisted_groups(hass, user) == {"system-read-only"}
    assert not user.permissions.check_entity("light.unrelated", "control")


@pytest.mark.parametrize(
    "baseline", [None, ["system-admin"], ["system-admin", "system-read-only"]]
)
async def test_snapshot_filters_existing_admin_without_guessing_groups(site, baseline):
    """Sanitize legacy records, including for a member still holding Tessera."""
    hass, entry, store, user, *_ = site
    await _admin_role(store, True)
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    state = await store.async_load_state()
    state["pre_install_snapshot"]["users"] = (
        [] if baseline is None else [{"user_id": user.id, "group_ids": baseline}]
    )
    assert await store.async_save_state_confirmed(state)

    if baseline is None:
        await hass.auth.async_update_user(user, group_ids=["system-admin"])
    await _recompile(hass, entry)

    expected = set(baseline or ()) - {"system-admin"}
    assert (await store.async_load_state())["pre_install_snapshot"]["users"] == (
        [{"user_id": user.id, "group_ids": sorted(expected)}] if expected else []
    )
    status = await _mode(hass, entry, "off")
    assert await _persisted_groups(hass, user) == expected
    assert status["users_without_group"] == int(not expected)
    assert not user.permissions.check_entity("light.unrelated", "control")


@pytest.mark.parametrize("window", ["compile", "confirmed_apply", "new_user"])
async def test_startup_recompile_processes_changes_during_startup(
    site, monkeypatch, window
):
    """Startup catches changes after compilation and retries stale native input."""
    hass, entry, _store, user, registry, light, hall = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.async_block_till_done()
    await _unload(hass, entry)
    late = None
    fired = False

    async def change():
        nonlocal fired, late
        if fired:
            return
        fired = True
        if window == "new_user":
            late = await hass.auth.async_create_user("late", group_ids=["system-users"])
        else:
            registry.async_update_entity(light, area_id=hall)

    gate = mode_manager.evaluate_d9_gate
    apply = controller.TransactionRunner.apply

    async def during_gate(*args, **kwargs):
        await change()
        return await gate(*args, **kwargs)

    async def after_apply(*args, **kwargs):
        result = await apply(*args, **kwargs)
        await change()
        return result

    if window == "confirmed_apply":
        monkeypatch.setattr(controller.TransactionRunner, "apply", after_apply)
    else:
        monkeypatch.setattr(mode_manager, "evaluate_d9_gate", during_gate)

    data = await _setup(hass, entry)
    await hass.async_block_till_done()
    await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))

    assert fired
    assert data["status"]["effective"] == "enforced"
    if window == "new_user":
        assert await _persisted_groups(hass, late) == {"tessera:__default__"}
        assert not late.permissions.check_entity(light, "control")
    else:
        assert not user.permissions.check_entity(light, "read")


async def test_snapshot_failure_retries_without_another_event(site, monkeypatch):
    """A swallowed snapshot save schedules a five-minute reconciliation."""
    hass, entry, _store, user, *_ = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.async_block_till_done()
    await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"], "async_save_state_confirmed", AsyncMock(return_value=False)
        )
        with pytest.raises(HomeAssistantError, match="snapshot_unconfirmed"):
            await hass.services.async_call(
                DOMAIN,
                tessera.SERVICE_SET_MEMBERSHIP,
                {"user_id": user.id, "role_ids": []},
                blocking=True,
            )
    status = data["status"]
    assert (status["effective"], status["reason"]) == ("stale", "snapshot_unconfirmed")
    retry = datetime.fromisoformat(status["retry_at"])
    assert timedelta(seconds=299) <= retry - dt_util.utcnow() <= timedelta(minutes=5)
    assert user.permissions.check_entity(site[5], "control")
    await _tick(hass, retry + timedelta(seconds=1))
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(site[5], "control")


@pytest.mark.parametrize("line", ["validated", "future"])
async def test_detached_enforce_with_committed_snapshot_stays_stale(
    site, monkeypatch, line
):
    """The last confirmed apply prevents fallback when HA replaces all bindings."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    _write_d9_fixture(hass)
    await hass.auth.async_update_user(user, name="Renamed", group_ids=["system-users"])
    await _unload(hass, entry)
    if line == "future":
        monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    data = await _setup(hass, entry)

    assert data["status"]["effective"] == "stale"
    assert data["status"]["reason"] == (
        "blocked:d9" if line == "validated" else "line_unvalidated"
    )
    assert (await store.async_load_config())["mode"] == "enforce"
    assert _groups(user) == {"system-users"}


@pytest.mark.parametrize("operation", ["disable", "remove"])
async def test_remove_confirms_public_restore_after_fresh_auth_load(
    site, monkeypatch, operation
):
    """Removal confirms durable public restore once a new HA process sees it."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    if operation == "disable":
        await _setup(hass, entry)
        entry.disabled_by = ConfigEntryDisabler.USER
        assert await tessera.async_unload_entry(hass, entry)
    else:
        await tessera.async_remove_entry(hass, entry)
    await tessera.async_remove_entry(hass, entry)
    assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore").is_persistent

    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    fresh = AuthStore(hass)
    await fresh.async_load()
    monkeypatch.setattr(hass.auth, "_store", fresh)
    hass.data.pop(controller._UNCONFIRMED_RESTORE)
    assert _groups(await fresh.async_get_user(user.id)) == {"system-users"}

    await tessera.async_remove_entry(hass, entry)
    assert (await store.async_load_runtime())["journal"] is None
    assert (await store.async_load_config())["mode"] == "off"
    assert await store.async_load_state() == default_state_data()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore") is None


@pytest.mark.parametrize("damage", ["missing", "damaged"])
@pytest.mark.parametrize("recovery", ["off", "replacement"])
async def test_lost_policy_holds_auth_until_explicit_recovery(
    site, monkeypatch, damage, recovery
):
    """An empty default must never replace a lost policy after a confirmed apply."""
    hass, entry, store, user, _, light, _ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    saved = await store.async_load_policy()
    await _unload(hass, entry)
    path = Path(hass.config.path(".storage", "tessera.policy"))
    if damage == "missing":
        await hass.async_add_executor_job(path.unlink)
    else:
        await hass.async_add_executor_job(path.write_text, "{broken")
    with monkeypatch.context() as patch:
        save = AsyncMock(side_effect=AssertionError("policy loss must not write"))
        execute = AsyncMock(
            side_effect=AssertionError("policy loss must not change auth")
        )
        patch.setattr(Store, "async_save", save)
        patch.setattr(NativeWriter, "execute", execute)
        data = await _setup(hass, entry)
        assert (data["status"]["effective"], data["status"]["reason"]) == (
            "unknown",
            "policy_missing",
        )
        with pytest.raises(HomeAssistantError, match="policy_missing"):
            await _mode(hass, entry, "enforce")
        save.assert_not_awaited()
        execute.assert_not_awaited()
    assert not await hass.async_add_executor_job(path.exists)
    assert user.permissions.check_entity(light, "control")
    if recovery == "replacement":
        await store.async_save_policy(saved)
        assert (await _recompile(hass, entry))["effective"] == "enforced"
        assert user.permissions.check_entity(light, "control")
    else:
        assert (await _mode(hass, entry, "off"))["effective"] == "off"
        assert await _persisted_groups(hass, user) == {"system-users"}


async def test_fired_ha_start_listener_unloads_without_second_removal(site, caplog):
    """Unloading after the one-shot listener ran must not remove it again."""
    hass, entry, *_ = site
    hass.set_state(CoreState.starting)
    await _setup(hass, entry)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await _unload(hass, entry)
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


async def test_startup_hold_does_not_count_unmigrated_targets_as_suspended(
    site, monkeypatch
):
    """Unknown identities are unverified until the migration stamps them."""
    hass, entry, store, *_ = site
    policy = await store.async_load_policy()
    policy["staging"] = {}
    await store.async_save_policy(policy)
    await store.async_set_mode_confirmed("enforce")
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")

    data = await _setup(hass, entry)
    assert data["status"]["reason"] == "line_unvalidated"
    assert data["status"]["suspended"] == 0
    matrix = await tessera.tessera_websocket.async_get_matrix(hass)
    assert matrix["status"]["suspended"] == 0
    assert not any(matrix["suspended"].values())
    assert all(
        cell == {"read": False, "control": False}
        for row in matrix["grants"].values()
        for cell in row.values()
    )


async def test_global_read_only_binding_is_preserved_and_reported(site):
    """Report HA's global read access in enforce and read-only preflight."""
    hass, entry, _, user, *_ = site
    await hass.auth.async_update_user(user, group_ids=["system-read-only"])
    await hass.auth.async_create_system_user("system", group_ids=["system-read-only"])
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")

    assert await _persisted_groups(hass, user) == {
        "system-read-only",
        "tessera:resident",
    }
    assert user.permissions.check_entity("light.unrelated", "read")
    assert not user.permissions.check_entity("light.unrelated", "control")
    assert data["status"]["global_read_users"] == 1
    response = await hass.services.async_call(
        DOMAIN, tessera.SERVICE_PREFLIGHT, blocking=True, return_response=True
    )
    assert response["global_read_users"] == response["status"]["global_read_users"] == 1
    await _mode(hass, entry, "off")
    assert await _persisted_groups(hass, user) == {"system-read-only"}


async def test_unconfirmed_enforce_mode_retries_saved_intent(site, monkeypatch):
    """Retry the explicit mode when its first save never reached disk."""
    hass, entry, store, user, *_ = site
    data = await _setup(hass, entry)
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"], "async_set_mode_confirmed", AsyncMock(return_value=False)
        )
        with pytest.raises(HomeAssistantError, match="mode_unconfirmed"):
            await _mode(hass, entry, "enforce")
    assert (await store.async_load_config())["mode"] == "monitor"
    assert _groups(user) == {"system-users"}
    retry = datetime.fromisoformat(data["status"]["retry_at"])
    assert timedelta(seconds=299) <= retry - dt_util.utcnow() <= timedelta(minutes=5)
    await _tick(hass, retry + timedelta(seconds=1))
    assert data["status"]["effective"] == "enforced"
    assert await _persisted_groups(hass, user) == {"tessera:resident"}


async def test_snapshot_keeps_an_observed_empty_native_binding(site):
    """Only HA's actual lack of groups is stored as an empty binding."""
    hass, entry, store, user, *_ = site
    await hass.auth.async_update_user(
        user, group_ids=["system-admin", "system-read-only"]
    )
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.auth.async_update_user(user, group_ids=[])
    assert not _groups(user)
    await _recompile(hass, entry)
    assert (await store.async_load_state())["pre_install_snapshot"]["users"] == [
        {"user_id": user.id, "group_ids": []}
    ]
    assert (await _mode(hass, entry, "off"))["users_without_group"] == 1
    assert await _persisted_groups(hass, user) == set()


@pytest.mark.parametrize("auth_write_fails", [False, True])
async def test_restore_keeps_read_only_added_by_ha(site, monkeypatch, auth_write_fails):
    """Turning Tessera off must preserve a newer native read-only restriction."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.auth.async_update_user(
        user, group_ids=["system-read-only", "tessera:resident"]
    )

    if auth_write_fails:
        with monkeypatch.context() as patch:
            patch.setattr(
                NativeWriter, "flush_confirmed", AsyncMock(return_value=False)
            )
            with pytest.raises(HomeAssistantError, match="auth_unconfirmed"):
                await _mode(hass, entry, "off")
            assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
            assert _groups(user) == {"system-read-only"}
            assert not user.permissions.check_entity("light.unrelated", "control")
        assert (await _recompile(hass, entry))["effective"] == "off"
    else:
        assert (await _mode(hass, entry, "off"))["effective"] == "off"

    assert await _persisted_groups(hass, user) == {"system-read-only"}
    assert user.permissions.check_entity("light.unrelated", "read")
    assert not user.permissions.check_entity("light.unrelated", "control")
    assert (await store.async_load_runtime())["journal"] is None


@pytest.mark.parametrize("restart", [False, True])
async def test_public_restore_preserves_admin_assigned_after_completed_binding(
    site, monkeypatch, restart
):
    """A completed revocation leaves later native promotion alone."""
    hass, entry, store, user, *_ = site
    await _rename_tessera_admin(site)
    await _unload(hass, entry)
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    await _setup(hass, entry)
    with pytest.raises(HomeAssistantError, match="restart_required"):
        await _mode(hass, entry, "off")
    assert _groups(user) == {"system-users"}
    await hass.auth.async_update_user(user, group_ids=["system-admin"])
    if restart:
        await _unload(hass, entry)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        fresh = AuthStore(hass)
        await fresh.async_load()
        monkeypatch.setattr(hass.auth, "_store", fresh)
        hass.data.pop(controller._UNCONFIRMED_RESTORE)
        data = await _setup(hass, entry)
        assert data["status"]["effective"] == "off"
        assert (await store.async_load_runtime())["journal"] is None
        user = await hass.auth.async_get_user(user.id)
    else:
        await _tick(hass, dt_util.utcnow() + timedelta(minutes=6))
    assert _groups(user) == {"system-admin"}


@pytest.mark.parametrize("key", ["config", "policy"])
@pytest.mark.parametrize("operation", ["off", "remove"])
async def test_restore_with_corrupt_model_preserves_storage_copy(site, key, operation):
    """Restore is independent of model parsing and keeps the failed payload."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    path = Path(hass.config.path(".storage", f"tessera.{key}"))
    raw = json.loads(await hass.async_add_executor_job(path.read_text))
    raw["data"]["version"] = 99
    await hass.async_add_executor_job(path.write_text, json.dumps(raw))
    if operation == "off":
        assert (await _mode(hass, entry, "off"))["effective"] == "off"
    else:
        await _unload(hass, entry)
        await tessera.async_remove_entry(hass, entry)
    backup = Store(hass, 1, f"tessera.{key}.corrupt")
    assert await backup.async_load() == raw["data"]
    assert (await store.async_load_config())["mode"] == "off"
    assert await _persisted_groups(hass, user) == {"system-users"}


@pytest.mark.parametrize("read_only", [False, True])
async def test_apply_preserves_fallback_for_demoted_admin_only_snapshot(
    site, read_only
):
    """A historical admin-only record still permits the regular native group."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    state = await store.async_load_state()
    state["pre_install_snapshot"]["users"] = [
        {"user_id": user.id, "group_ids": ["system-admin"]}
    ]
    assert await store.async_save_state_confirmed(state)
    if read_only:
        await hass.auth.async_update_user(
            user, group_ids=["system-read-only", "tessera:resident"]
        )
    expected = "system-read-only" if read_only else "system-users"
    await _recompile(hass, entry)
    assert (await store.async_load_state())["pre_install_snapshot"]["users"] == [
        {"user_id": user.id, "group_ids": [expected]}
    ]
    await _mode(hass, entry, "off")
    assert await _persisted_groups(hass, user) == {expected}


async def test_lost_policy_rejects_grant_edits_and_role_add_leaves_file_absent(site):
    """Only explicit import may replace a lost grant model."""
    from custom_components.tessera.config_flow import TesseraOptionsFlow
    from homeassistant.helpers import floor_registry as fr
    from homeassistant.helpers import label_registry as lr

    hass, entry, store, user, registry, light, _hall = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    path = Path(hass.config.path(".storage", "tessera.policy"))
    await hass.async_add_executor_job(path.unlink)
    flow = TesseraOptionsFlow(entry)
    flow.hass = hass
    area_id = registry.async_get(light).area_id
    grant = {"area_id": area_id, "role_id": "resident", "read": True, "control": False}
    with pytest.raises(HomeAssistantError, match="policy_missing"):
        await tessera.tessera_websocket.async_set_matrix_grant(hass, **grant)
    floor = fr.async_get(hass).async_create("Ground")
    label = lr.async_get(hass).async_create("Shared")
    flags = {"role_id": "resident", "read": True, "control": False}
    for service, payload in (
        ("set_floor_grant", {"floor_id": floor.floor_id, **flags}),
        ("set_label_grant", {"label_id": label.label_id, **flags}),
        ("clear_suspended_grants", {}),
    ):
        with pytest.raises(HomeAssistantError, match="policy_missing"):
            await hass.services.async_call(DOMAIN, service, payload, blocking=True)
    result = await flow.async_step_add_area_grant(grant)
    assert result["reason"] == "policy_missing"
    result = await flow.async_step_add_role({"role_id": "guest", "name": "Guest"})
    assert result["reason"] == "saved_not_applied"
    assert "guest" in (await store.async_load_config())["roles"]
    with pytest.raises(HomeAssistantError, match="policy_missing"):
        await hass.services.async_call(
            DOMAIN,
            "set_membership",
            {"user_id": user.id, "role_ids": ["guest"]},
            blocking=True,
        )
    assert not await hass.async_add_executor_job(path.exists)
    assert user.permissions.check_entity(light, "control")
    await hass.services.async_call(
        DOMAIN,
        "import",
        {"area_grants": {area_id: {"guest": {"read": True}}}},
        blocking=True,
    )
    assert await hass.async_add_executor_job(path.exists)
    assert user.permissions.check_entity(light, "read")
    assert not user.permissions.check_entity(light, "control")


@pytest.mark.parametrize(
    ("point", "reason"),
    [
        ("native", "native_unreadable"),
        ("state", "recovery_unreadable"),
        ("marker", "runtime_marker_unconfirmed"),
        ("unexpected", "unexpected_error"),
    ],
)
async def test_enforce_transient_failure_retries_without_another_event(
    site, monkeypatch, point, reason
):
    """An auto failure preserves the native model and schedules recovery."""
    hass, entry, _, user, registry, light, hall = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await hass.async_block_till_done()
    await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
    with monkeypatch.context() as patch:
        failure = AsyncMock(side_effect=OSError)
        if point == "native":
            patch.setattr(NativeWriter, "read", failure)
        elif point == "state":
            patch.setattr(data["store"], "async_load_state", failure)
        elif point == "marker":
            patch.setattr(
                data["store"],
                "async_confirm_runtime_seen",
                AsyncMock(return_value=False),
            )
        else:
            patch.setattr(controller, "compute_enforce_plan", failure)
        registry.async_update_entity(light, area_id=hall)
        await hass.async_block_till_done()
        await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
        assert data["status"]["reason"] == reason
        deadline = datetime.fromisoformat(data["status"]["retry_at"])
        assert user.permissions.check_entity(light, "control")
    await _tick(hass, deadline + timedelta(seconds=1))
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light, "control")


async def test_refused_off_keeps_scheduled_enforce_retry(site, monkeypatch):
    """An unconfirmed off journal does not cancel an already scheduled apply."""
    hass, entry, _, user, registry, light, hall = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"], "async_save_state_confirmed", AsyncMock(return_value=False)
        )
        registry.async_update_entity(light, area_id=hall)
        with pytest.raises(HomeAssistantError, match="snapshot_unconfirmed"):
            await _recompile(hass, entry)
        retry = data["status"]["retry_at"]
        assert retry
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"], "async_save_runtime_confirmed", AsyncMock(return_value=False)
        )
        with pytest.raises(HomeAssistantError, match="journal_unconfirmed"):
            await _mode(hass, entry, "off")
    assert data["status"]["retry_at"] == retry
    await _tick(hass, datetime.fromisoformat(retry) + timedelta(seconds=1))
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light, "control")


@pytest.mark.parametrize("reason", ["policy_missing", "admin_handover"])
async def test_preflight_reports_model_and_binding_refusals(site, monkeypatch, reason):
    """Read-only preflight agrees with the apply gate on the actual blocker."""
    hass, entry, store, user, *_ = site
    if reason == "admin_handover":
        await _admin_role(store, True)
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    if reason == "policy_missing":
        path = Path(hass.config.path(".storage", "tessera.policy"))
        await hass.async_add_executor_job(path.unlink)
    else:
        owner = next(
            account for account in await hass.auth.async_get_users() if account.is_owner
        )
        monkeypatch.setattr(owner, "is_active", False)
        await _admin_role(store, False)
    result = await hass.services.async_call(
        DOMAIN, "preflight", {}, blocking=True, return_response=True
    )
    assert result["would_enforce_succeed"] is False
    assert result["blocked_reason"] == reason
    assert user.is_admin is (reason == "admin_handover")


async def test_successful_apply_and_remove_clear_obsolete_repairs(site):
    """Lifecycle completion clears the repairs attached to the original entry."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    await hass.auth.async_update_user(user, group_ids=["system-users"])
    await hass.async_add_executor_job(_write_d9_fixture, hass)
    data = await _setup(hass, entry)
    assert data["status"]["effective"] == "stale"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"{entry.entry_id}_native_drift")
    await hass.services.async_call(
        DOMAIN, tessera.SERVICE_ACK_COMPONENT, {"domain": "fixture"}, blocking=True
    )
    assert data["status"]["effective"] == "enforced"
    assert issues.async_get_issue(DOMAIN, f"{entry.entry_id}_native_drift") is None
    await store.async_set_mode_confirmed("monitor")
    with pytest.raises(HomeAssistantError, match="mode_mismatch"):
        await _recompile(hass, entry)
    assert issues.async_get_issue(DOMAIN, f"{entry.entry_id}_restore_fail_safe")
    await _unload(hass, entry)
    await tessera.async_remove_entry(hass, entry)
    assert issues.async_get_issue(DOMAIN, f"{entry.entry_id}_restore_fail_safe") is None
    assert await _persisted_groups(hass, user) == {"system-users"}


@pytest.mark.parametrize("line", ["validated", "future"])
async def test_open_restore_keeps_promotion_after_observed_manual_demotion(
    site, monkeypatch, line
):
    """Manual completion counts even when the restore cannot finish yet."""
    hass, entry, store, user, *_ = site
    await _rename_tessera_admin(site)
    data = hass.data[DOMAIN][entry.entry_id]
    if line == "future":
        await _unload(hass, entry)
        monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
        data = await _setup(hass, entry)
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"], "async_set_mode_confirmed", AsyncMock(return_value=False)
        )
        with pytest.raises(HomeAssistantError, match="mode_unconfirmed"):
            await _mode(hass, entry, "off")
    await hass.auth.async_update_user(user, group_ids=["system-users"])
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"],
            "async_clear_recovery_state_confirmed",
            AsyncMock(return_value=False),
        )
        reason = "state_unconfirmed" if line == "validated" else "restart_required"
        with pytest.raises(HomeAssistantError, match=reason):
            await _mode(hass, entry, "off")
    journal = (await store.async_load_runtime())["journal"]
    assert journal["before"]["bindings"][user.id] == ["system-admin"]
    assert journal["restore_done"] == [user.id]
    await hass.auth.async_update_user(user, group_ids=["system-admin"])
    await _unload(hass, entry)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    fresh = AuthStore(hass)
    await fresh.async_load()
    monkeypatch.setattr(hass.auth, "_store", fresh)
    hass.data.pop(controller._UNCONFIRMED_RESTORE, None)
    new_entry = MockConfigEntry(domain=DOMAIN, title="Tessera")
    new_entry.add_to_hass(hass)
    try:
        reinstalled = await _setup(hass, new_entry)
        assert reinstalled["status"]["effective"] == "off"
        assert await _persisted_groups(hass, user) == {"system-admin"}
        assert (await store.async_load_runtime())["journal"] is None
    finally:
        await _unload(hass, new_entry)


async def test_ha_removal_with_public_restore_leaves_persistent_notice(
    site, monkeypatch
):
    """The actual HA removal finishes while public auth durability is pending."""
    from types import SimpleNamespace

    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")

    async def component():
        return tessera

    object.__setattr__(
        entry,
        "_integration_for_domain",
        SimpleNamespace(domain=DOMAIN, async_get_component=component),
    )
    result = await hass.config_entries.async_remove(entry.entry_id)
    assert result["require_restart"] is False
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert _groups(user) == {"system-users"}
    assert (await store.async_load_runtime())["journal"]["phase"] == "verify"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore")
    assert issue is not None and issue.is_persistent
    assert issue.translation_key == "restart_required"


@pytest.mark.parametrize("key", ["config", "policy"])
async def test_restore_copies_ha_quarantined_json_and_ignores_policy_marker(
    site, monkeypatch, key
):
    """The restore copies invalid JSON even when HA quarantines it on read."""
    hass, entry, store, user, *_ = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    path = Path(hass.config.path(".storage", f"tessera.{key}"))
    broken = b'{"version":'
    await hass.async_add_executor_job(path.write_bytes, broken)
    marker = AsyncMock(side_effect=AssertionError("restore requires no policy marker"))
    monkeypatch.setattr(data["store"], "async_confirm_runtime_seen", marker)
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    marker.assert_not_awaited()
    backup = Store(hass, 1, f"tessera.{key}.corrupt")
    assert await backup.async_load() == {"raw": broken.hex()}
    assert (await store.async_load_config())["mode"] == "off"
    assert await _persisted_groups(hass, user) == {"system-users"}


async def test_open_restore_keeps_native_promotion_for_previous_non_admin(
    site, monkeypatch
):
    """Removing a retained Tessera binding respects a new native promotion."""
    hass, entry, store, user, *_ = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    with monkeypatch.context() as patch:
        patch.setattr(
            data["store"], "async_set_mode_confirmed", AsyncMock(return_value=False)
        )
        with pytest.raises(HomeAssistantError, match="mode_unconfirmed"):
            await _mode(hass, entry, "off")
    journal = (await store.async_load_runtime())["journal"]
    assert journal["before"]["bindings"][user.id] == ["tessera:resident"]
    await hass.auth.async_update_user(
        user, group_ids=["system-admin", "tessera:resident"]
    )
    assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await _persisted_groups(hass, user) == {"system-admin"}


async def _invalidate_model_schema(hass, key):
    storage = Store(hass, 1, f"tessera.{key}")
    payload = await storage.async_load()
    payload["version"] = 99
    await storage.async_save(payload)
    return payload


@pytest.mark.parametrize(
    ("key", "after_off"), [("config", False), ("policy", False), ("policy", True)]
)
async def test_import_replaces_schema_invalid_model_with_backup(site, key, after_off):
    """Import can rebuild a damaged model before or after a completed restore."""
    hass, entry, store, user, _, light, _ = site
    config = await store.async_load_config()
    policy = await store.async_load_policy()
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    damaged = await _invalidate_model_schema(hass, key)
    if after_off:
        await _mode(hass, entry, "off")
        await _unload(hass, entry)
        await tessera.async_remove_entry(hass, entry)
        await _setup(hass, entry)

    outcome = (
        pytest.raises(HomeAssistantError, match="mode_mismatch")
        if key == "config"
        else nullcontext()
    )
    with outcome:
        await hass.services.async_call(
            DOMAIN,
            "import",
            {
                "roles": config["roles"],
                "memberships": config["membership"]["by_user"],
                "area_grants": policy["area_grants"],
            },
            blocking=True,
        )
    assert await Store(hass, 1, f"tessera.{key}.corrupt").async_load() == damaged
    expected_mode = "monitor" if key == "config" else "off" if after_off else "enforce"
    assert (await store.async_load_config())["mode"] == expected_mode
    assert (await _mode(hass, entry, "enforce"))["effective"] == "enforced"
    assert user.permissions.check_entity(light, "control")
    assert not user.permissions.check_entity("light.unrelated", "control")


@pytest.mark.parametrize("key", ["config", "policy"])
async def test_import_read_error_leaves_storage_and_bindings_untouched(
    site, monkeypatch, key
):
    """A read failure cannot be treated as permission to replace a model."""
    hass, entry, _, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    load = Store.async_load

    async def fail_read(self):
        if self.key == f"tessera.{key}":
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_read)
        save = AsyncMock()
        patch.setattr(Store, "async_save", save)
        with pytest.raises(HomeAssistantError, match="test read error"):
            await hass.services.async_call(
                DOMAIN, "import", {"area_grants": {}}, blocking=True
            )
        save.assert_not_awaited()
    assert await _persisted_groups(hass, user) == {"tessera:resident"}


async def test_policy_io_error_retries_without_changing_native_rights(
    site, monkeypatch
):
    """The controller distinguishes a temporary read error from policy loss."""
    hass, entry, _, user, registry, light, hall = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    load = Store.async_load

    async def fail_policy(self):
        if self.key == "tessera.policy":
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_policy)
        registry.async_update_entity(light, area_id=hall)
        await hass.async_block_till_done()
        await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
        status = data["status"]
        assert (status["effective"], status["reason"]) == (
            "unknown",
            "unexpected_error",
        )
        deadline = datetime.fromisoformat(status["retry_at"])
        assert user.permissions.check_entity(light, "control")
    await _tick(hass, deadline + timedelta(seconds=1))
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light, "control")


async def test_matrix_read_keeps_published_status_and_does_not_log_preview(
    site, monkeypatch, caplog
):
    """Polling can report missing policy without publishing or logging a preview."""
    hass, entry, _, _, *_ = site
    data = await _setup(hass, entry)
    status = await _mode(hass, entry, "enforce")
    load = Store.async_load

    async def fail_policy(self):
        if self.key == "tessera.policy":
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_policy)
        with pytest.raises(HomeAssistantError, match="test read error"):
            await tessera.tessera_websocket.async_get_matrix(hass)
        assert data["status"] is status

    await _invalidate_model_schema(hass, "policy")
    caplog.clear()
    response = await tessera.tessera_websocket.async_get_matrix(hass)
    assert response["status"]["reason"] == "policy_missing"
    assert data["status"] is status
    assert not any(" preview: roles=" in record.message for record in caplog.records)


@pytest.mark.parametrize("mode", ["off", "monitor"])
async def test_restore_retries_mode_after_config_io_error_without_replacing_config(
    site, monkeypatch, mode
):
    """An explicit restore can finish bindings while the mode save is pending."""
    hass, entry, store, user, *_ = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    config = await store.async_load_config()
    load = Store.async_load

    async def fail_config(self):
        if self.key == "tessera.config":
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_config)
        with pytest.raises(HomeAssistantError, match="mode_unconfirmed"):
            await _mode(hass, entry, mode)
        assert data["status"]["effective"] == "restore_pending"
        deadline = datetime.fromisoformat(data["status"]["retry_at"])
        assert _groups(user) == {"system-users"}
        assert (await store.async_load_runtime())["journal"]["requested_mode"] == mode
    assert await store.async_load_config() == config
    assert await Store(hass, 1, "tessera.config.corrupt").async_load() is None

    await _tick(hass, deadline + timedelta(seconds=1))
    assert data["status"]["effective"] == mode
    assert await store.async_load_config() == {**config, "mode": mode}
    assert (await store.async_load_runtime())["journal"] is None
    assert await _persisted_groups(hass, user) == {"system-users"}


async def test_restore_rechecks_config_schema_before_replacement(site, monkeypatch):
    """A second valid read preserves roles and membership."""
    hass, entry, store, _, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    config = await store.async_load_config()
    load = Store.async_load
    failed = False

    async def first_bad_config(self):
        nonlocal failed
        loaded = await load(self)
        if self.key == "tessera.config" and not failed:
            failed = True
            return {**loaded, "version": 99}
        return loaded

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", first_bad_config)
        assert (await _mode(hass, entry, "off"))["effective"] == "off"
    assert await store.async_load_config() == {**config, "mode": "off"}
    assert await Store(hass, 1, "tessera.config.corrupt").async_load() is None


@pytest.mark.parametrize("quarantined", [False, True])
async def test_restore_reports_config_replacement_until_successful_import(
    site, quarantined
):
    """Repair shows the confirmed copy and survives entry reinstallation."""
    hass, entry, store, _, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    if quarantined:
        path = Path(hass.config.path(".storage", "tessera.config"))
        invalid_json = "{broken"
        await hass.async_add_executor_job(path.write_text, invalid_json)
        backup = {"raw": invalid_json.encode().hex()}
    else:
        backup = await _invalidate_model_schema(hass, "config")
    await _mode(hass, entry, "off")
    assert (await store.async_load_config())["mode"] == "off"
    assert await Store(hass, 1, "tessera.config.corrupt").async_load() == backup

    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, "storage_replaced")
    assert issue.is_persistent
    assert issue.translation_placeholders == {"backup": "tessera.config.corrupt"}
    await _unload(hass, entry)
    await tessera.async_remove_entry(hass, entry)
    await _setup(hass, entry)
    assert issues.async_get_issue(DOMAIN, "storage_replaced")
    with pytest.raises(TesseraSchemaError, match="references unknown roles"):
        await hass.services.async_call(DOMAIN, "import", {}, blocking=True)
    assert issues.async_get_issue(DOMAIN, "storage_replaced")
    await hass.services.async_call(
        DOMAIN, "import", {"roles": {"resident": {"name": "Resident"}}}, blocking=True
    )
    assert issues.async_get_issue(DOMAIN, "storage_replaced") is None


@pytest.mark.parametrize("retry_trigger", ["registry", "timer"])
async def test_unread_mode_at_reload_retries_and_accepts_auto_changes(
    site, monkeypatch, retry_trigger
):
    """A failed reload still reconciles enforce via events and its retry timer."""
    hass, entry, _, user, registry, light, hall = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    load = Store.async_load

    async def fail_config(self):
        if self.key == "tessera.config":
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_config)
        data = await _setup(hass, entry)
        assert data["status"]["reason"] == "unexpected_error"
        deadline = datetime.fromisoformat(data["status"]["retry_at"])
        assert user.permissions.check_entity(light, "control")
    if retry_trigger == "registry":
        registry.async_update_entity(light, area_id=hall)
        await hass.async_block_till_done()
        await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
        assert not user.permissions.check_entity(light, "control")
    else:
        await _tick(hass, deadline + timedelta(seconds=1))
    assert data["status"]["effective"] == "enforced"


async def test_remove_reconfirms_public_restore_after_adopting_durable_manual_change(
    site, monkeypatch
):
    """Removal accepts a confirmed native restriction after journal reconciliation."""
    hass, entry, store, user, *_ = site
    await _setup(hass, entry)
    await _mode(hass, entry, "enforce")
    await _unload(hass, entry)
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2099.1")
    await tessera.async_remove_entry(hass, entry)
    assert (await store.async_load_runtime())["journal"]["phase"] == "verify"

    await hass.auth.async_update_user(user, group_ids=["system-read-only"])
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    fresh = AuthStore(hass)
    await fresh.async_load()
    monkeypatch.setattr(hass.auth, "_store", fresh)
    hass.data.pop(controller._UNCONFIRMED_RESTORE)

    await tessera.async_remove_entry(hass, entry)
    assert (await store.async_load_runtime())["journal"] is None
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_config())["mode"] == "off"
    assert await _persisted_groups(hass, user) == {"system-read-only"}
    assert ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore") is None


async def test_auto_recompile_recovers_when_cached_off_mode_could_not_be_reread(
    site, monkeypatch
):
    """The last known off state cannot suppress events after a failed mode read."""
    hass, entry, store, user, registry, light, hall = site
    data = await _setup(hass, entry)
    await _mode(hass, entry, "off")
    await store.async_set_mode_confirmed("enforce")
    load = Store.async_load

    async def fail_config(self):
        if self.key == "tessera.config":
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_config)
        with pytest.raises(HomeAssistantError, match="unexpected_error"):
            await _recompile(hass, entry)
        assert data["status"]["retry_at"]

    registry.async_update_entity(light, area_id=hall)
    await hass.async_block_till_done()
    await _tick(hass, dt_util.utcnow() + timedelta(seconds=3))
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light, "control")


@pytest.mark.parametrize("mode", ["off", "monitor", "enforce"])
async def test_policy_io_error_before_first_commit_is_retryable(
    site, monkeypatch, mode
):
    """Policy I/O remains retryable before a runtime has ever been committed."""
    hass, entry, store, user, *_ = site
    config = await store.async_load_config()
    await store.async_save_config({**config, "mode": mode})
    load = Store.async_load
    failed = False

    async def fail_policy(self):
        nonlocal failed
        if self.key == "tessera.policy" and not failed:
            failed = True
            raise HomeAssistantError("test read error")
        return await load(self)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "async_load", fail_policy)
        data = await _setup(hass, entry)
        assert data["status"]["reason"] == "unexpected_error"
        deadline = datetime.fromisoformat(data["status"]["retry_at"])
        assert _groups(user) == {"system-users"}

    await _tick(hass, deadline + timedelta(seconds=1))
    assert data["status"]["effective"] == ("enforced" if mode == "enforce" else mode)
