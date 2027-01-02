"""Guarded native mutations against Home Assistant's auth and disk stores."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from custom_components.tessera.auth_adapter import (
    SUPPORTED_HA_AUTH_VERSION,
    AllowOnlyPolicyViolation,
    LockoutRisk,
    UnsafeAuthTarget,
    UnsupportedAuthVersion,
)
from custom_components.tessera.native_writer import NativeWriter, StaleBinding
from custom_components.tessera.store import TesseraStore, mutation_lock
from custom_components.tessera.transaction import TransactionRunner
from custom_components.tessera.write_plan import Bind, RemoveGroup, SetPolicy
from homeassistant.auth.auth_store import AuthStore
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError

_ADMIN = frozenset({"system-admin"})
_USERS = frozenset({"system-users"})
_READ_ONLY = frozenset({"system-read-only"})
_ROLE = frozenset({"tessera:role"})
_EMPTY = {"entities": {"entity_ids": {}}}
_READ = {"entities": {"entity_ids": {"light.prior": {"read": True}}}}
_NEW = {"entities": {"entity_ids": {"light.later": {"read": True}}}}


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Give the Home Assistant fixture an isolated, temporary config directory."""
    return str(tmp_path)


@pytest.fixture
def hass_storage() -> dict:
    """Use HA's real disk storage in the temporary config directory."""
    return {}


@pytest.fixture
def isolated_hass(hass: HomeAssistant, tmp_path: Path) -> HomeAssistant:
    """Require the isolated fixture before changing any auth data."""
    assert (
        Path(hass.config.config_dir).resolve() == tmp_path.resolve()
    ), "FAIL_TARGET_ISOLATION"
    return hass


@pytest.fixture
def writer(isolated_hass: HomeAssistant) -> NativeWriter:
    """Wrap the test auth store using the validated line."""
    return NativeWriter(isolated_hass, ha_version=SUPPORTED_HA_AUTH_VERSION)


@pytest.mark.parametrize("was_live", [False, True])
async def test_real_store_roundtrip_apply_and_rollback(
    isolated_hass: HomeAssistant,
    writer: NativeWriter,
    monkeypatch: pytest.MonkeyPatch,
    was_live: bool,
) -> None:
    """Apply and rollback update effective permissions in memory and on disk."""
    hass = isolated_hass
    owner = await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    assert owner.is_owner
    user = await hass.auth.async_create_user("user", group_ids=sorted(_USERS))
    runtime = TesseraStore(hass)
    runner = TransactionRunner(
        runtime,
        writer,
        ha_version=SUPPORTED_HA_AUTH_VERSION,
        now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
        new_id=lambda: "operation",
    )
    before_target = {
        "groups": {"tessera:__default__": _EMPTY, "tessera:role": _READ},
        "bindings": {user.id: sorted(_ROLE)},
    }
    target = {
        "groups": {"tessera:__default__": _EMPTY, "tessera:role": _NEW},
        "bindings": {user.id: sorted(_ROLE)},
    }

    def check(account, *, prior: bool, later: bool, outside: bool) -> None:
        assert account.permissions.check_entity("light.prior", "read") == prior
        assert account.permissions.check_entity("light.later", "read") == later
        assert account.permissions.check_entity("light.outside", "read") == outside

    async def from_disk():
        fresh = AuthStore(hass)
        await fresh.async_load()
        reloaded = await fresh.async_get_user(user.id)
        assert reloaded is not None
        return reloaded

    async with mutation_lock(hass):
        check(user, prior=True, later=True, outside=True)
        if was_live:
            first = await runner.apply(
                before_target, admin_revocations=frozenset(), was_live=False
            )
            assert first.status == "committed"
            for account in (user, await from_disk()):
                check(account, prior=True, later=False, outside=False)
            unchanged = await runner.apply(
                before_target, admin_revocations=frozenset(), was_live=True
            )
            assert unchanged.status == "unchanged"
            check(user, prior=True, later=False, outside=False)

        execute = writer.execute
        injected = False

        async def fail_after_write(step, *, allow_system_users=False):
            nonlocal injected
            await execute(step, allow_system_users=allow_system_users)
            if not injected and isinstance(step, Bind if not was_live else SetPolicy):
                injected = True
                raise RuntimeError("local test failure")

        with monkeypatch.context() as patch:
            patch.setattr(writer, "execute", fail_after_write)
            result = await runner.apply(
                target, admin_revocations=frozenset(), was_live=was_live
            )
        assert injected
        assert result.status == "rolled_back"
        for account in (user, await from_disk()):
            check(account, prior=True, later=not was_live, outside=not was_live)

        result = await runner.apply(
            target, admin_revocations=frozenset(), was_live=was_live
        )
        assert result.status == "committed"
        for account in (user, await from_disk()):
            check(account, prior=False, later=True, outside=False)
        again = await runner.apply(target, admin_revocations=frozenset(), was_live=True)
        assert again.status == "unchanged"

    persisted = await runtime.async_load_runtime()
    assert isinstance(persisted, dict)
    assert persisted["journal"] is None
    assert persisted["failed"] is None


async def test_live_rollback_restricts_new_user_recorded_with_system_users(
    isolated_hass: HomeAssistant,
    writer: NativeWriter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed live apply must not restore broad access to a newly bound user."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    runtime = TesseraStore(hass)
    runner = TransactionRunner(
        runtime,
        writer,
        ha_version=SUPPORTED_HA_AUTH_VERSION,
        now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
        new_id=lambda: "operation",
    )
    groups = {"tessera:__default__": _EMPTY, "tessera:role": _READ}
    async with mutation_lock(hass):
        live = await runner.apply(
            {"groups": groups, "bindings": {}},
            admin_revocations=frozenset(),
            was_live=False,
        )
    assert live.status == "committed"
    user = await hass.auth.async_create_user("new user", group_ids=sorted(_USERS))
    target = {
        "groups": groups,
        "bindings": {user.id: sorted(_ROLE)},
    }
    execute = writer.execute
    injected = False

    async def fail_after_binding(step, *, allow_system_users=False):
        nonlocal injected
        await execute(step, allow_system_users=allow_system_users)
        if isinstance(step, Bind) and step.group_ids == _ROLE:
            opened = await runtime.async_load_runtime()
            assert isinstance(opened, dict)
            journal = opened["journal"]
            assert journal is not None and journal["was_live"]
            assert journal["before"]["bindings"][user.id] == sorted(_USERS)
            assert not user.permissions.check_entity("light.outside", "read")
            injected = True
            raise RuntimeError("local test failure")

    async with mutation_lock(hass):
        assert user.permissions.check_entity("light.outside", "read")
        monkeypatch.setattr(writer, "execute", fail_after_binding)
        result = await runner.apply(
            target, admin_revocations=frozenset(), was_live=True
        )

    assert injected
    assert (result.status, result.reason) == ("rolled_back", "write_failed")
    fresh = AuthStore(hass)
    await fresh.async_load()
    reloaded = await fresh.async_get_user(user.id)
    assert reloaded is not None
    for account in (user, reloaded):
        assert {group.id for group in account.groups} == {"tessera:__default__"}
        assert not account.permissions.check_entity("light.prior", "read")
        assert not account.permissions.check_entity("light.outside", "read")
    persisted = await runtime.async_load_runtime()
    assert isinstance(persisted, dict)
    assert persisted["journal"] is None


@pytest.mark.parametrize("change", ["policy", "binding", "active", "owner"])
async def test_native_change_during_yield_is_detected_before_the_next_write(
    isolated_hass: HomeAssistant,
    writer: NativeWriter,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """The live-state guard catches a foreign edit to an unrelated role or user."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    user = await hass.auth.async_create_user("user", group_ids=sorted(_USERS))
    role = "tessera:role"
    await writer.execute(SetPolicy(role, _READ))
    target = {
        "groups": {"tessera:__default__": _EMPTY, role: _NEW},
        "bindings": {user.id: sorted(_ROLE)},
    }
    runner = TransactionRunner(
        TesseraStore(hass),
        writer,
        ha_version=SUPPORTED_HA_AUTH_VERSION,
        now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
        new_id=lambda: "operation",
    )
    group = await hass.auth.async_get_group(role)
    read_only = await hass.auth.async_get_group("system-read-only")
    assert group is not None
    assert read_only is not None

    def foreign_edit() -> None:
        match change:
            case "policy":
                # Dict equality equates 1 and True. Edit the existing leaf in place.
                group.policy["entities"]["entity_ids"]["light.prior"]["read"] = 1
            case "binding":
                user.groups = [read_only]
            case "active":
                user.is_active = False
            case "owner":
                user.is_owner = True

    execute = writer.execute
    rollback = runner.rollback
    steps = []

    async def schedule_edit_after_first_write(step, *, allow_system_users=False):
        steps.append(step)
        await execute(step, allow_system_users=allow_system_users)
        if len(steps) == 1:
            asyncio.get_running_loop().call_soon(foreign_edit)

    async def check_before_rollback(reason):
        assert steps == [SetPolicy("tessera:__default__", _EMPTY)]
        return await rollback(reason)

    monkeypatch.setattr(writer, "execute", schedule_edit_after_first_write)
    monkeypatch.setattr(runner, "rollback", check_before_rollback)
    async with mutation_lock(hass):
        result = await runner.apply(
            target, admin_revocations=frozenset(), was_live=False
        )
    assert (result.status, result.reason) == ("rolled_back", "stale_binding")


async def test_per_step_binding_policy_and_removal_guards(
    isolated_hass: HomeAssistant, writer: NativeWriter
) -> None:
    """Reject stale, untrusted, missing, and held targets before mutation."""
    hass = isolated_hass
    owner = await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    user = await hass.auth.async_create_user("user", group_ids=sorted(_USERS))
    generated = await hass.auth.async_create_system_user(
        "generated", group_ids=sorted(_READ_ONLY)
    )
    await writer.execute(SetPolicy("tessera:role", _READ))
    snapshot = await writer.read()
    assert set(snapshot.groups) == _ROLE
    snapshot.groups["tessera:role"]["entities"]["entity_ids"].clear()
    assert (await writer.read()).groups["tessera:role"] == _READ

    with pytest.raises(UnsafeAuthTarget):
        await writer.execute(SetPolicy("system-users", _EMPTY))
    with pytest.raises(UnsafeAuthTarget):
        await writer.execute(RemoveGroup("system-users"))
    with pytest.raises(AllowOnlyPolicyViolation):
        await writer.execute(
            SetPolicy(
                "tessera:role",
                {"entities": {"entity_ids": {"light.prior": {"read": False}}}},
            )
        )
    for account, groups in ((owner, _ADMIN), (generated, _READ_ONLY)):
        with pytest.raises(UnsafeAuthTarget):
            await writer.execute(Bind(account.id, groups, _ROLE))
    with pytest.raises(StaleBinding):
        await writer.execute(Bind(user.id, _READ_ONLY, _ROLE))
    for forbidden in (_ROLE | {"missing"}, {"tessera:missing"}, frozenset()):
        with pytest.raises(UnsafeAuthTarget):
            await writer.execute(Bind(user.id, _USERS, frozenset(forbidden)))

    assert user.permissions.check_entity("light.later", "read")
    await writer.execute(Bind(user.id, _USERS, _ROLE))
    assert user.permissions.check_entity("light.prior", "read")
    assert not user.permissions.check_entity("light.later", "read")
    other_role = frozenset({"tessera:other"})
    await writer.execute(SetPolicy("tessera:other", _NEW))
    await writer.execute(Bind(user.id, _ROLE, _ROLE | other_role))
    assert user.permissions.check_entity("light.later", "read")
    await writer.execute(Bind(user.id, _ROLE | other_role, _ROLE))
    assert not user.permissions.check_entity("light.later", "read")
    await writer.execute(SetPolicy("tessera:role", _NEW))
    assert not user.permissions.check_entity("light.prior", "read")
    assert user.permissions.check_entity("light.later", "read")
    with pytest.raises(UnsafeAuthTarget):
        await writer.execute(RemoveGroup("tessera:role"))
    with pytest.raises(UnsafeAuthTarget):
        await writer.execute(Bind(user.id, _ROLE, _USERS))

    await writer.execute(Bind(user.id, _ROLE, _USERS), allow_system_users=True)
    await writer.execute(RemoveGroup("tessera:role"))
    assert user.permissions.check_entity("light.prior", "read")


async def test_system_generated_group_cannot_be_updated_or_removed(
    isolated_hass: HomeAssistant, writer: NativeWriter
) -> None:
    """Leave a system-generated group untouched even in Tessera's namespace."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    group_id = "tessera:generated"
    await writer.execute(SetPolicy(group_id, _READ))
    group = await hass.auth.async_get_group(group_id)
    assert group is not None
    group.system_generated = True

    for step in (SetPolicy(group_id, _NEW), RemoveGroup(group_id)):
        with pytest.raises(UnsafeAuthTarget):
            await writer.execute(step)

    assert (await writer.read()).groups[group_id] == _READ


async def test_unchanged_bind_and_policy_write_fire_nothing(
    isolated_hass: HomeAssistant,
    writer: NativeWriter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reapplying a confirmed plan triggers no auth event or store save."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    user = await hass.auth.async_create_user("member", group_ids=sorted(_USERS))
    store = TesseraStore(hass)
    runner = TransactionRunner(
        store,
        writer,
        ha_version=SUPPORTED_HA_AUTH_VERSION,
        now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
        new_id=lambda: "apply",
    )
    target = {
        "groups": {"tessera:__default__": _EMPTY, "tessera:role": _READ},
        "bindings": {user.id: sorted(_ROLE)},
    }

    async with mutation_lock(hass):
        first = await runner.apply(
            target, admin_revocations=frozenset(), was_live=False
        )
    assert first.status == "committed"
    await hass.async_block_till_done()

    events = []
    unsubscribe = hass.bus.async_listen("user_updated", events.append)

    async def unexpected_save(*_args, **_kwargs):
        pytest.fail("unchanged apply tried to save the auth store")

    monkeypatch.setattr(hass.auth._store._store, "async_save", unexpected_save)
    try:
        async with mutation_lock(hass):
            again = await runner.apply(
                target, admin_revocations=frozenset(), was_live=True
            )
        await hass.async_block_till_done()
        assert again.status == "unchanged"
        assert events == []
    finally:
        unsubscribe()


async def test_version_gate_precedes_private_writes(
    isolated_hass: HomeAssistant,
) -> None:
    """An unvalidated line never performs an auth step or save."""
    writer = NativeWriter(isolated_hass, ha_version="2099.1.0")
    steps = (
        SetPolicy("tessera:role", _READ),
        Bind("absent", _USERS, _ROLE),
        RemoveGroup("tessera:role"),
    )
    for step in steps:
        with pytest.raises(UnsupportedAuthVersion):
            await writer.execute(step)
    assert not await writer.flush_confirmed()
    assert not (Path(isolated_hass.config.config_dir) / ".storage" / "auth").exists()


async def test_unvalidated_line_only_confirms_a_disk_backed_apply(
    isolated_hass: HomeAssistant, writer: NativeWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup can complete verify on an unvalidated line using a read-only check."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    user = await hass.auth.async_create_user("user", group_ids=sorted(_USERS))
    runtime = TesseraStore(hass)
    target = {
        "groups": {"tessera:__default__": _EMPTY, "tessera:role": _READ},
        "bindings": {user.id: sorted(_ROLE)},
    }

    def runner(adapter, version):
        return TransactionRunner(
            runtime,
            adapter,
            ha_version=version,
            now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
            new_id=lambda: "operation",
        )

    flush = writer.flush_confirmed

    async def leave_verifying():
        return False

    async def reject_auth_save(_data):
        pytest.fail("unvalidated auth write")

    async with mutation_lock(hass):
        with monkeypatch.context() as patch:
            patch.setattr(writer, "flush_confirmed", leave_verifying)
            attempted = await runner(writer, SUPPORTED_HA_AUTH_VERSION).apply(
                target, admin_revocations=frozenset(), was_live=False
            )
        assert attempted.reason == "auth_unconfirmed"
        unvalidated = runner(NativeWriter(hass, ha_version="2099.1"), "2099.1")
        with monkeypatch.context() as patch:
            patch.setattr(hass.auth._store._store, "async_save", reject_auth_save)
            assert (await unvalidated.commit()).status == "unconfirmed"
        assert await flush()
        with monkeypatch.context() as patch:
            patch.setattr(hass.auth._store._store, "async_save", reject_auth_save)
            assert (await unvalidated.commit()).status == "committed"


async def test_last_admin_rechecked_at_binding(
    isolated_hass: HomeAssistant, writer: NativeWriter
) -> None:
    """A deactivated survivor cannot justify revoking the last active admin."""
    auth = isolated_hass.auth
    owner = await auth.async_create_user("former owner", group_ids=sorted(_ADMIN))
    owner.is_owner = False  # Model an installation without an owner.
    admin = await auth.async_create_user("admin", group_ids=sorted(_ADMIN))
    await auth.async_update_user(owner, is_active=False)
    with pytest.raises(LockoutRisk):
        await writer.execute(Bind(admin.id, _ADMIN, _READ_ONLY))
    assert admin.is_admin


async def test_flush_detects_swallowed_write_and_shutdown(
    isolated_hass: HomeAssistant, writer: NativeWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A swallowed failure or shutdown cannot confirm unwritten auth data."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    assert await writer.flush_confirmed()
    await writer.execute(SetPolicy("tessera:role", _READ))

    async def fail_write(_store, _data):
        raise WriteError("fixture disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_async_write_data", fail_write)
        assert not await writer.flush_confirmed()
    with monkeypatch.context() as patch:
        # HA 2027.1 raises the error from async_save instead of logging it.
        patch.setattr(Store, "async_save", fail_write)
        assert not await writer.flush_confirmed()
    hass.set_state(CoreState.stopping)
    try:
        assert not await writer.flush_confirmed()
    finally:
        hass.set_state(CoreState.running)
    assert await writer.flush_confirmed()


async def test_flush_uses_only_public_store_attributes(
    isolated_hass: HomeAssistant, writer: NativeWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HA 2026.12 dropped private Store options that confirmation must not need."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    store = hass.auth._store._store
    public = SimpleNamespace(
        async_save=store.async_save,
        key=store.key,
        minor_version=store.minor_version,
        path=store.path,
        version=store.version,
    )
    monkeypatch.setattr(hass.auth._store, "_store", public)
    assert await writer.flush_confirmed()


async def test_flush_compares_captured_payload_and_all_users(
    isolated_hass: HomeAssistant, writer: NativeWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auth confirmation includes unmanaged bindings and the original policy copy."""
    hass = isolated_hass
    owner = await hass.auth.async_create_user("owner", group_ids=sorted(_ADMIN))
    await writer.execute(SetPolicy("tessera:role", _READ))
    save = hass.auth._store._store.async_save

    async def change_memory_after_save(data):
        await save(data)
        await writer.execute(SetPolicy("tessera:role", _NEW))

    with monkeypatch.context() as patch:
        patch.setattr(hass.auth._store._store, "async_save", change_memory_after_save)
        assert await writer.flush_confirmed()
    assert (await writer.read()).groups["tessera:role"] == _NEW

    async def save_with_different_owner_binding(data):
        for user in data["users"]:
            if user["id"] == owner.id:
                user["group_ids"] = sorted(_READ_ONLY)
        await save(data)

    with monkeypatch.context() as patch:
        patch.setattr(
            hass.auth._store._store, "async_save", save_with_different_owner_binding
        )
        assert not await writer.flush_confirmed()
    assert await writer.flush_confirmed()
