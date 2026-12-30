"""Exercise directory writes with real Tessera disk stores and offline snapshots."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import custom_components
import pytest
from custom_components import tessera
from custom_components.tessera import config_flow
from custom_components.tessera.config_flow import set_user_membership
from custom_components.tessera.directory import sync
from custom_components.tessera.directory.authentik import AuthentikError, DirectoryRead
from custom_components.tessera.directory.models import (
    Account,
    Group,
    GroupMapping,
    Snapshot,
)
from custom_components.tessera.directory.store import (
    DirectoryMapping,
    DirectoryStore,
    MappedGroup,
    MappingError,
)
from custom_components.tessera.schema import (
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
    validate_config_data,
)
from custom_components.tessera.store import TesseraStore, mutation_lock
from custom_components.tessera.websocket import async_get_matrix
from homeassistant import config_entries, loader
from homeassistant.auth.models import Credentials
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

ISSUER = "https://example.com/application/o/test/"
CONNECTION = {
    "issuer": ISSUER,
    "discovery_url": ISSUER + ".well-known/openid-configuration",
    "token": "fixture-token",
}


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Keep the real stores isolated."""
    return str(tmp_path)


@pytest.fixture
def hass_storage() -> dict:
    """Use actual disk I/O."""
    return {}


@pytest.fixture
def isolated_hass(hass, tmp_path):
    """Guard all fixture auth writes with temporary-directory isolation."""
    assert (
        Path(hass.config.config_dir).resolve() == tmp_path.resolve()
    ), "FAIL_TARGET_ISOLATION"
    return hass


@pytest.fixture
async def site(isolated_hass, tmp_path, monkeypatch):
    """Provide an isolated HA user, durable stores, and a scripted directory."""
    hass = isolated_hass
    await hass.auth.async_create_user("owner@example.com", group_ids=["system-admin"])

    async def link_user(user_id, subject, provider_id="test"):
        user = await hass.auth.async_get_user(user_id)
        await hass.auth.async_link_user(
            user,
            Credentials(
                auth_provider_type="auth_oidc",
                auth_provider_id=provider_id,
                data={"sub": sha256(f"{ISSUER}.{subject}".encode()).hexdigest()},
                is_new=False,
            ),
        )

    async def add_user(subject):
        user = await hass.auth.async_create_user(
            f"{subject}@example.com", group_ids=["system-users"]
        )
        await link_user(user.id, subject)
        return user.id

    user_id = await add_user("subject")
    monkeypatch.setattr(
        hass.auth, "get_auth_providers", lambda _kind: [SimpleNamespace(id="test")]
    )
    entry = MockConfigEntry(domain="tessera", data={"directory": CONNECTION})
    entry.add_to_hass(hass)
    store = TesseraStore(hass)
    config = default_config_data()
    config["roles"] = {"viewer": {}, "manual": {}}
    config["membership"]["managed"] = {}
    await store.async_save_config(config)
    directory = DirectoryStore(hass)
    await directory.async_save(
        DirectoryMapping(
            ISSUER,
            {"group": MappedGroup("group", GroupMapping(frozenset({"viewer"}), False))},
            enabled=True,
            initialized=True,
        )
    )
    entries = hass.data.setdefault("tessera", {})
    data = entries[entry.entry_id] = {
        "store": store,
        "config_entry": entry,
        "status": {"desired_mode": "monitor", "effective": "monitor", "reason": None},
    }
    job = sync.DirectorySync(hass, entry, data)
    data["directory_sync"] = job
    source = SimpleNamespace(answers=[], reads=0)
    member = Account("subject", True, frozenset({"group"}))
    service = Account("service", True, frozenset())

    def snapshot(*accounts):
        return DirectoryRead(
            ISSUER,
            Snapshot((*accounts, service), (Group("group", frozenset()),), True),
            {},
            {},
            frozenset({"service"}),
        )

    async def read(connection):
        assert not mutation_lock(hass).locked()
        assert connection.issuer == ISSUER
        source.reads += 1
        answer = source.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return await answer()
        return answer

    async def compile_mock(_hass, _entry, _data, *, trigger="change"):
        assert trigger == "change"
        assert mutation_lock(hass).locked()
        return {"desired_mode": "monitor", "effective": "monitor", "reason": None}

    real_compile = tessera._compile_for_mode_safely
    apply = AsyncMock(side_effect=compile_mock)
    monkeypatch.setattr(tessera, "_compile_for_mode_safely", apply)
    monkeypatch.setattr(job, "_read", read)
    monkeypatch.setattr(sync, "CONFIRM_DELAY", 0)
    yield SimpleNamespace(
        hass=hass,
        entry=entry,
        data=data,
        store=store,
        directory=directory,
        user=user_id,
        add_user=add_user,
        link_user=link_user,
        job=job,
        queue=source.answers,
        source=source,
        member=member,
        snapshot=snapshot,
        apply=apply,
        real_compile=real_compile,
        read=read,
        config=config,
        path=tmp_path / ".storage",
    )
    await job.async_stop()


def test_managed_is_optional_and_a_subset():
    """Normalization preserves absence, empty provenance and actual ownership."""
    config = default_config_data()
    assert "managed" not in validate_config_data(config)["membership"]
    config["membership"]["managed"] = {"user": []}
    assert validate_config_data(config)["membership"]["managed"] == {}
    config["membership"]["managed"] = {"user": ["viewer"]}
    with pytest.raises(TesseraSchemaError):
        validate_config_data(config)
    config["roles"] = {"viewer": {}}
    config["membership"]["by_user"] = {"user": ["viewer"]}
    assert validate_config_data(config)["membership"]["managed"] == {"user": ["viewer"]}
    assert (
        set_user_membership(config, "user", ["viewer"])["membership"]["managed"] == {}
    )


async def test_grant_reconfirm_and_unchanged_run(site):
    """A stable grant is written once and a revoked role needs two full reads."""
    active = site.snapshot(site.member)
    revoked = site.snapshot(replace(site.member, group_ids=frozenset()))
    site.queue.extend([active, active, revoked, revoked])
    assert (await site.job.async_sync())["state"] == "ok"
    expected = {site.user: ["viewer"]}
    membership = (await site.store.async_load_config())["membership"]
    assert membership["by_user"] == membership["managed"] == expected
    assert (await site.directory.async_load()).links == {site.user: "subject"}
    files = [site.path / name for name in ("tessera.config", "tessera.directory")]
    before = [file.stat().st_ino for file in files]
    await site.job.async_sync()
    assert [file.stat().st_ino for file in files] == before
    assert site.apply.await_count == 1
    await site.job.async_sync()
    membership = (await site.store.async_load_config())["membership"]
    assert membership["by_user"] == membership["managed"] == {}
    assert (await site.directory.async_load()).links == {}
    assert site.apply.await_count == 2


@pytest.mark.parametrize("second", ["error", "incomplete", "restored"])
async def test_confirmation_does_not_revoke_without_second_full_result(site, second):
    """A failed or restored B cannot change persisted membership."""
    active = site.snapshot(site.member)
    revoked = site.snapshot(replace(site.member, active=False))
    result = {
        "error": AuthentikError("auth_failed"),
        "incomplete": replace(
            revoked, snapshot=replace(revoked.snapshot, complete=False)
        ),
        "restored": active,
    }[second]
    site.queue.extend([active, revoked, result])
    await site.job.async_sync()
    status = await site.job.async_sync()
    assert status["state"] == ("ok" if second == "restored" else "error")
    assert site.apply.await_count == 1
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["viewer"]
    }


async def test_missing_requires_two_pairs_and_error_resets(site):
    """The last linked account can be deleted after two consecutive good pairs."""
    active = site.snapshot(site.member)
    missing = site.snapshot()
    site.queue.extend(
        [
            active,
            missing,
            missing,
            missing,
            AuthentikError("cannot_connect"),
            missing,
            missing,
            missing,
            missing,
        ]
    )
    await site.job.async_sync()
    for _ in range(3):
        await site.job.async_sync()
        assert (await site.store.async_load_config())["membership"]["managed"]
    await site.job.async_sync()
    assert not (await site.store.async_load_config())["membership"]["managed"]
    assert site.source.reads == 9


async def test_manual_role_during_b_is_never_revoked(site):
    """The final plan respects the fresh local membership and its provenance."""
    active = site.snapshot(site.member)
    revoked = site.snapshot(replace(site.member, active=False))

    async def hand_edit():
        async with mutation_lock(site.hass):
            config = await site.store.async_load_config()
            await site.store.async_save_config(
                set_user_membership(config, site.user, ["viewer"])
            )
        return revoked

    site.queue.extend([active, revoked, hand_edit])
    await site.job.async_sync()
    await site.job.async_sync()
    membership = (await site.store.async_load_config())["membership"]
    assert membership["by_user"] == {site.user: ["viewer"]}
    assert membership["managed"] == {}
    assert site.apply.await_count == 1


async def test_failed_config_confirmation_retries_apply(site, monkeypatch):
    """A write followed by failed read-back never applies until a subsequent run."""
    original = site.store.async_save_config_confirmed

    async def lost_confirmation(config):
        await original(config)
        return False

    active = site.snapshot(site.member)
    site.queue.extend([active, active])
    with monkeypatch.context() as patch:
        patch.setattr(site.store, "async_save_config_confirmed", lost_confirmation)
        assert (await site.job.async_sync())["state"] == "error"
        assert site.apply.await_count == 0
    assert (await site.job.async_sync())["state"] == "ok"
    assert site.apply.await_count == 1


@pytest.mark.parametrize("withdraw", [False, True])
async def test_disable_and_provenance_confirmation(site, withdraw):
    """Downgrade blocks until acknowledged and disabling preserves manual roles."""
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"] = {site.user: ["manual"]}
    await site.store.async_save_config(config)
    assert (await site.job.async_sync())["state"] == "provenance_lost"
    assert not site.source.reads
    site.queue.append(site.snapshot(site.member))
    await site.job.async_confirm_provenance()
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 1
    await site.job.async_disable(withdraw=withdraw)
    mapping = await site.directory.async_load()
    assert not mapping.enabled and mapping.pending_off is None and not mapping.links
    membership = (await site.store.async_load_config())["membership"]
    assert membership["managed"] == {}
    assert membership["by_user"] == {
        site.user: ["manual"] if withdraw else ["manual", "viewer"]
    }


async def test_requests_coalesce_and_stop_cancels_the_read(site):
    """Overlapping requests create one follow-up and shutdown prevents writes."""
    entered = asyncio.Event()
    release = asyncio.Event()
    active = site.snapshot(site.member)

    async def pause():
        entered.set()
        await release.wait()
        return active

    site.queue.extend([pause, active])
    first = asyncio.create_task(site.job.async_sync())
    await entered.wait()
    pending = [asyncio.create_task(site.job.async_sync()) for _ in range(5)]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, *pending)
    assert site.source.reads == 2
    assert site.apply.await_count == 1

    entered.clear()
    release.clear()
    site.queue.append(pause)
    running = asyncio.create_task(site.job.async_sync())
    await entered.wait()
    await site.job.async_stop()
    await asyncio.gather(running, return_exceptions=True)
    assert site.apply.await_count == 1


async def test_bulk_removal_preview_stale_and_one_use(site):
    """Three of eight needs an exact, single-use approval of the fresh changes."""
    accounts = [site.member]
    for index in range(7):
        subject = f"subject-{index}"
        await site.add_user(subject)
        accounts.append(replace(site.member, subject=subject))
    active = site.snapshot(*accounts)
    revoked = site.snapshot(
        *(
            replace(account, active=False) if index < 3 else account
            for index, account in enumerate(accounts)
        )
    )
    different = site.snapshot(
        *(
            replace(account, active=False) if 0 < index < 4 else account
            for index, account in enumerate(accounts)
        )
    )
    site.queue.extend(
        [active, revoked, revoked, revoked, revoked, different, different]
    )
    await site.job.async_sync()
    status = await site.job.async_sync()
    assert status["waiting"] == "bulk_removal"
    assert status["managed_users"] == 8
    preview = await site.job.async_preview_approval()
    assert len(preview.remove) == 3
    with pytest.raises(sync.SyncError, match="directory_changed"):
        await site.job.async_approve(preview.fingerprint)
    assert len((await site.store.async_load_config())["membership"]["managed"]) == 8
    site.queue.extend([revoked, revoked, revoked, revoked])
    preview = await site.job.async_preview_approval()
    assert (await site.job.async_approve(preview.fingerprint))["managed_users"] == 5
    with pytest.raises(sync.SyncError, match="directory_changed"):
        await site.job.async_approve(preview.fingerprint)


@pytest.mark.parametrize("linked", [False, True])
async def test_multiple_missing_holds_only_missing_removals(site, linked):
    """Unlinked accounts count towards the threshold and other changes continue."""
    second = replace(site.member, subject="subject-2")
    if linked:
        await site.add_user(second.subject)
    third = replace(site.member, subject="subject-3")
    third_user = await site.add_user(third.subject)
    active = site.snapshot(site.member, second, third)
    reduced = site.snapshot(replace(third, active=False))
    site.queue.extend([active, reduced, reduced, reduced, reduced])
    await site.job.async_sync()
    status = await site.job.async_sync()
    assert status["state"] == "ok"
    status = await site.job.async_sync()
    assert status["waiting"] == "multiple_missing"
    assert status["managed_users"] == (2 if linked else 1)
    assert (
        third_user
        not in (await site.store.async_load_config())["membership"]["by_user"]
    )
    site.queue.extend([reduced, reduced, reduced, reduced])
    preview = await site.job.async_preview_approval()
    assert len(preview.deleted) == (2 if linked else 1)
    assert len(preview.remove) == len(preview.deleted)
    assert (await site.job.async_approve(preview.fingerprint))["managed_users"] == 0


@pytest.mark.parametrize("provider_id", ["test", "unregistered"])
async def test_missing_link_and_new_oidc_credential_are_ambiguous(site, provider_id):
    """A second OIDC identity cannot replace an association that still owns roles."""
    active = site.snapshot(site.member)
    site.queue.append(active)
    await site.job.async_sync()
    await site.link_user(site.user, "other", provider_id)
    other = site.snapshot(replace(site.member, subject="other", active=False))
    site.queue.extend([other, other])
    for _ in range(2):
        assert (await site.job.async_sync())["reason"] == "ambiguous_identity"
    config = await site.store.async_load_config()
    assert config["membership"]["managed"] == {site.user: ["viewer"]}
    assert (await site.directory.async_load()).links == {site.user: "subject"}


async def test_enable_fingerprint_includes_adoption_and_requires_two_confirmations(
    site,
):
    """Only the displayed existing role may change origin during enable."""
    mapping = await site.directory.async_load()
    await site.directory.async_save(replace(mapping, enabled=False, initialized=False))
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"] = {site.user: ["viewer", "manual"]}
    await site.store.async_save_config(config)
    active = site.snapshot(site.member)
    site.queue.extend([active, active, active, active])
    preview = await site.job.async_preview_enable(take_over=True)
    assert preview.take_over == ((site.user, "viewer"),)
    assert preview.add == {}
    with pytest.raises(sync.SyncError, match="directory_confirmation_required"):
        await site.job.async_enable(
            preview.fingerprint,
            preview_confirmed=True,
            oidc_confirmed=False,
            take_over=True,
        )
    with pytest.raises(sync.SyncError, match="directory_changed"):
        await site.job.async_enable(
            preview.fingerprint, preview_confirmed=True, oidc_confirmed=True
        )
    with pytest.raises(sync.SyncError, match="directory_changed"):
        await site.job.async_enable(
            "stale", preview_confirmed=True, oidc_confirmed=True, take_over=True
        )
    status = await site.job.async_enable(
        preview.fingerprint, preview_confirmed=True, oidc_confirmed=True, take_over=True
    )
    assert status["enabled"] and status["managed_users"] == 1
    assert (await site.store.async_load_config())["membership"] == {
        "by_group": {},
        "by_user": {site.user: ["viewer", "manual"]},
        "managed": {site.user: ["viewer"]},
    }


async def test_links_save_failure_and_cleanup_retry(site, monkeypatch):
    """Grants wait for confirmed links, and a failed prune leaves retryable metadata."""

    async def fail_links(_self, _mapping, **_kwargs):
        raise MappingError("mapping_save_failed")

    active = site.snapshot(site.member)
    revoked = site.snapshot(replace(site.member, active=False))
    site.queue.extend([active, active, revoked, revoked, revoked])
    with monkeypatch.context() as patch:
        patch.setattr(DirectoryStore, "async_save", fail_links)
        assert (await site.job.async_sync())["reason"] == "mapping_save_failed"
        assert not (await site.store.async_load_config())["membership"]["managed"]
        assert not site.apply.await_count
    await site.job.async_sync()
    assert (await site.directory.async_load()).links == {site.user: "subject"}
    with monkeypatch.context() as patch:
        patch.setattr(DirectoryStore, "async_save", fail_links)
        assert (await site.job.async_sync())["reason"] == "mapping_save_failed"
        assert (await site.directory.async_load()).links
        assert not (await site.store.async_load_config())["membership"]["managed"]
    assert (await site.job.async_sync())["state"] == "ok"
    assert not (await site.directory.async_load()).links
    assert site.apply.await_count == 2


async def test_disable_corrupt_store_recovers_after_interrupted_apply(
    site, monkeypatch
):
    """Backup bytes and the persisted off intent survive failure before apply."""
    active = site.snapshot(site.member)
    site.queue.append(active)
    await site.job.async_sync()
    path = site.path / "tessera.directory"
    raw = b"\xff invalid"
    await site.hass.async_add_executor_job(path.write_bytes, raw)
    with monkeypatch.context() as patch:
        patch.setattr(
            tessera, "_compile_for_mode_safely", AsyncMock(side_effect=OSError)
        )
        with pytest.raises(OSError):
            await site.job.async_disable()
    assert path.with_suffix(".directory.corrupt").read_bytes() == raw
    mapping = await site.directory.async_load()
    assert mapping.pending_off == "withdraw"
    assert not (await site.store.async_load_config())["membership"]["by_user"]
    assert (await site.job.async_sync())["state"] == "off"
    assert not (await site.directory.async_load()).pending_off
    assert site.apply.await_count == 2


async def test_stop_waits_for_a_started_config_write_without_holding_lock(
    site, monkeypatch
):
    """An unload cannot cancel a begun commit or compete with its mutation lock."""
    began = asyncio.Event()
    release = asyncio.Event()
    original = site.store.async_save_config_confirmed

    async def paused(config):
        began.set()
        await release.wait()
        return await original(config)

    monkeypatch.setattr(site.store, "async_save_config_confirmed", paused)
    site.queue.append(site.snapshot(site.member))
    run = asyncio.create_task(site.job.async_sync())
    await began.wait()
    stopping = asyncio.create_task(site.job.async_stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await asyncio.wait_for(stopping, timeout=1)
    await asyncio.gather(run, return_exceptions=True)
    assert site.apply.await_count == 1
    with pytest.raises(sync.SyncError, match="directory_changed"):
        await site.job.async_sync()


async def test_import_rejects_admin_promotion_and_removes_role_references(site):
    """Import rejects an in-place promotion, even when replacing memberships."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    tessera._register_import_service(site.hass)
    conforming = {
        "roles": {"viewer": {"is_admin": True}, "manual": {}},
        "memberships": {site.user: ["viewer"]},
    }
    config_before = (site.path / "tessera.config").read_bytes()
    with pytest.raises(HomeAssistantError) as err:
        await site.hass.services.async_call(
            "tessera", "import", conforming, blocking=True
        )
    assert err.value.translation_key == "managed_role_admin"
    assert (site.path / "tessera.config").read_bytes() == config_before
    config = await site.store.async_load_config()
    config["membership"]["by_group"] = {"local": ["viewer"]}
    await site.store.async_save_config(config)
    site.queue.append(site.snapshot(site.member))
    await site.hass.services.async_call(
        "tessera", "import", {"roles": {"manual": {}}}, blocking=True
    )
    config = await site.store.async_load_config()
    assert config["membership"] == {"by_group": {}, "by_user": {}, "managed": {}}
    assert (await site.directory.async_load()).groups == {}


async def test_second_snapshot_never_adds_unconfirmed_removals(site):
    """B can withdraw a planned role but must defer a newly appearing removal."""
    another = replace(site.member, subject="second")
    other_user = await site.add_user(another.subject)
    site.queue.extend(
        [
            site.snapshot(site.member, another),
            site.snapshot(replace(site.member, active=False), another),
            site.snapshot(
                replace(site.member, active=False), replace(another, active=False)
            ),
        ]
    )
    await site.job.async_sync()
    status = await site.job.async_sync()
    assert status["managed_users"] == 1
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        other_user: ["viewer"]
    }
    reduced = site.snapshot(
        replace(site.member, active=False), replace(another, active=False)
    )
    site.queue.extend([reduced, reduced])
    assert (await site.job.async_sync())["managed_users"] == 0


@pytest.mark.parametrize("allowed", [False, True])
async def test_admin_mapping_uses_guarded_native_apply_and_keeps_owner(
    site, monkeypatch, allowed
):
    """Grant only allowed admin roles and leave the owner untouched."""
    hass = site.hass
    owner = next(user for user in await hass.auth.async_get_users() if user.is_owner)
    await site.link_user(owner.id, "owner")
    config = await site.store.async_load_config()
    config["mode"] = "enforce"
    config["roles"]["viewer"]["is_admin"] = True
    await site.store.async_save_config(config)
    mapping = await site.directory.async_load()
    group = mapping.groups["group"]
    await site.directory.async_save(
        replace(
            mapping,
            groups={
                "group": replace(
                    group, assignment=replace(group.assignment, allow_admin=allowed)
                )
            },
        )
    )
    monkeypatch.setattr(tessera, "_compile_for_mode_safely", site.real_compile)
    user = await hass.auth.async_get_user(site.user)
    owner_account = replace(site.member, subject="owner")
    revoked = site.snapshot(replace(site.member, active=False), owner_account)
    site.queue.extend([site.snapshot(site.member, owner_account), revoked, revoked])
    status = await site.job.async_sync()
    try:
        assert status["managed_users"] == int(allowed)
        assert user.is_admin == allowed
        assert {group.id for group in owner.groups} == {"system-admin"}
        session = await hass.auth.async_create_refresh_token(
            user, client_id="https://example.com"
        )
        access = hass.auth.async_create_access_token(session)
        status = await site.job.async_sync()
        assert status["managed_users"] == 0
        assert not user.is_admin
        if allowed:
            assert not user.permissions.check_entity("light.example", "read")
        assert hass.auth.async_validate_access_token(access) is session
        assert {group.id for group in owner.groups} == {"system-admin"}
    finally:
        if controller := site.data.get("controller"):
            await controller.shutdown()


async def test_random_directory_and_hand_events_converge_without_losing_manual_roles(
    site,
):
    """Failures and hand edits preserve the subset and converge after two runs."""
    from random import Random

    random = Random(23)
    for _ in range(24):
        config = await site.store.async_load_config()
        if random.randrange(3) == 0:
            roles = ["manual", "viewer"] if random.randrange(2) == 0 else ["manual"]
            await site.store.async_save_config(
                set_user_membership(config, site.user, roles)
            )
            config = await site.store.async_load_config()
        before = config["membership"]
        manual = set(before["by_user"].get(site.user, ())) - set(
            before["managed"].get(site.user, ())
        )
        present, desired = random.choice([(True, True), (True, False), (False, False)])
        account = (
            site.snapshot(replace(site.member, active=desired))
            if present
            else site.snapshot()
        )
        if random.randrange(2):
            site.queue.append(AuthentikError("cannot_connect"))
            assert (await site.job.async_sync())["state"] == "error"
            assert (await site.store.async_load_config())["membership"] == before
        for _ in range(2):
            site.queue.extend([account, account])
            await site.job.async_sync()
            site.queue.clear()
            membership = (await site.store.async_load_config())["membership"]
            assigned = set(membership["by_user"].get(site.user, ()))
            managed = set(membership["managed"].get(site.user, ()))
            assert managed <= assigned
            assert manual <= assigned - managed
        assert managed == ({"viewer"} - manual if desired else set())


async def test_service_is_admin_only_and_reports_translated_status(site):
    """The service uses HA's admin check and machine-state translation keys."""
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    tessera._register_directory_service(site.hass)
    with pytest.raises(Unauthorized):
        await site.hass.services.async_call(
            "tessera",
            "sync_directory",
            blocking=True,
            context=Context(user_id=site.user),
        )
    assert site.source.reads == 0
    site.queue.append(AuthentikError("auth_failed"))
    with pytest.raises(HomeAssistantError) as err:
        await site.hass.services.async_call("tessera", "sync_directory", blocking=True)
    assert err.value.translation_key == "directory_sync_failed"
    assert site.data["directory"]["reason"] == "auth_failed"
    site.queue.append(site.snapshot(site.member))
    await site.hass.services.async_call("tessera", "sync_directory", blocking=True)
    assert site.data["directory"]["state"] == "ok"


async def test_disable_during_fetch_invalidates_the_result(site):
    """An old fetch cannot grant a role after a completed disable."""
    began = asyncio.Event()
    release = asyncio.Event()

    async def paused():
        began.set()
        await release.wait()
        return site.snapshot(site.member)

    site.queue.append(paused)
    request = asyncio.create_task(site.job.async_sync())
    await began.wait()
    await site.job.async_disable()
    release.set()
    assert (await request)["state"] == "off"
    assert not (await site.store.async_load_config())["membership"]["managed"]
    assert not (await site.directory.async_load()).enabled


async def test_start_timer_user_delay_and_stop_detach_directory_triggers(site):
    """Start and five-minute ticks run; user additions wait five seconds."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import (
        async_fire_time_changed_exact,
    )

    active = site.snapshot(site.member)
    site.queue.extend([active, active, active])
    site.job.async_start()
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 1
    site.hass.bus.async_fire("user_added")
    await site.hass.async_block_till_done(wait_background_tasks=True)
    now = dt_util.utcnow()
    async_fire_time_changed_exact(site.hass, now + timedelta(seconds=4))
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 1
    async_fire_time_changed_exact(site.hass, now + timedelta(seconds=6))
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 2
    async_fire_time_changed_exact(site.hass, now + timedelta(minutes=5, seconds=1))
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 3
    await site.job.async_stop()
    site.hass.bus.async_fire("user_added")
    async_fire_time_changed_exact(site.hass, now + timedelta(minutes=20))
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 3


async def test_remove_restores_before_directory_cleanup_even_if_cleanup_fails(
    site, monkeypatch
):
    """The native restore is attempted ahead of any directory cleanup write."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    phases = []

    async def restore(*_args):
        phases.append("restore")
        return SimpleNamespace(status="restored", reason=None)

    async def remove(_self):
        phases.append("directory")
        raise MappingError("mapping_save_failed")

    monkeypatch.setattr(tessera, "async_restore_removed_entry", restore)
    monkeypatch.setattr(DirectoryStore, "async_remove", remove)
    with pytest.raises(MappingError):
        await tessera.async_remove_entry(site.hass, site.entry)
    assert phases == ["restore", "directory"]
    assert not (await site.store.async_load_config())["membership"]["by_user"]


async def test_saved_admin_grant_cannot_leave_native_promotion_after_apply_fault(
    site, monkeypatch
):
    """A failure after binding rolls back admin rights and reports pending apply."""
    from custom_components.tessera.native_writer import NativeWriter
    from custom_components.tessera.write_plan import Bind
    from homeassistant.auth.auth_store import AuthStore

    site.config["mode"] = "enforce"
    site.config["roles"]["viewer"]["is_admin"] = True
    await site.store.async_save_config(site.config)
    mapping = await site.directory.async_load()
    group = mapping.groups["group"]
    await site.directory.async_save(
        replace(
            mapping,
            groups={
                "group": replace(
                    group, assignment=replace(group.assignment, allow_admin=True)
                )
            },
        )
    )
    monkeypatch.setattr(tessera, "_compile_for_mode_safely", site.real_compile)
    execute = NativeWriter.execute

    async def fail_after_bind(writer, step, **kwargs):
        await execute(writer, step, **kwargs)
        if isinstance(step, Bind) and "system-admin" in step.group_ids:
            raise OSError("fixture failure after bind")

    try:
        site.queue.append(site.snapshot(site.member))
        with monkeypatch.context() as patch:
            patch.setattr(NativeWriter, "execute", fail_after_bind)
            status = await site.job.async_sync()
        assert status["state"] == "saved_not_applied"
        assert (await site.store.async_load_config())["membership"]["managed"] == {
            site.user: ["viewer"]
        }
        fresh = AuthStore(site.hass)
        await fresh.async_load()
        assert {
            group.id for group in (await fresh.async_get_user(site.user)).groups
        } == {"system-users"}
    finally:
        if controller := site.data.get("controller"):
            await controller.shutdown()


async def test_failed_config_write_leaves_unchanged_run_without_apply(
    site, monkeypatch
):
    """If the old config is still on disk, the next unchanged run has no work."""
    site.queue.extend([site.snapshot(site.member), site.snapshot()])
    with monkeypatch.context() as patch:
        patch.setattr(
            site.store, "async_save_config_confirmed", AsyncMock(return_value=False)
        )
        assert (await site.job.async_sync())["reason"] == "config_save_failed"
    assert (await site.job.async_sync())["state"] == "ok"
    assert not site.apply.await_count


async def test_downgrade_during_pending_withdraw_needs_confirmation(site):
    """An unfinished withdrawal may not assume lost provenance was empty."""
    mapping = await site.directory.async_load()
    await site.directory.async_save(
        replace(mapping, enabled=False, pending_off="withdraw")
    )
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"][site.user] = ["viewer"]
    await site.store.async_save_config(config)

    assert (await site.job.async_sync())["state"] == "provenance_lost"
    assert not site.apply.await_count
    await site.job.async_confirm_provenance()
    assert (await site.job.async_sync())["state"] == "off"
    assert (await site.store.async_load_config())["membership"]["by_user"] == {
        site.user: ["viewer"]
    }


async def test_native_admin_from_another_source_is_retained_and_reported(
    site, monkeypatch
):
    """Removing a managed admin role must report the retained native admin."""
    user = await site.hass.auth.async_get_user(site.user)
    await site.hass.auth.async_update_user(user, group_ids=["system-admin"])
    site.config["mode"] = "enforce"
    site.config["roles"]["viewer"]["is_admin"] = True
    await site.store.async_save_config(site.config)
    mapping = await site.directory.async_load()
    group = mapping.groups["group"]
    await site.directory.async_save(
        replace(
            mapping,
            groups={
                "group": replace(
                    group, assignment=replace(group.assignment, allow_admin=True)
                )
            },
        )
    )
    monkeypatch.setattr(tessera, "_compile_for_mode_safely", site.real_compile)
    revoked = site.snapshot(replace(site.member, active=False))
    site.queue.extend([site.snapshot(site.member), revoked, revoked])
    try:
        assert (await site.job.async_sync())["managed_users"] == 1
        status = await site.job.async_sync()
        assert status["managed_users"] == 0
        assert status["reason"] == "admin_unclear"
        assert user.is_admin
        assert user.is_active
    finally:
        if controller := site.data.get("controller"):
            await controller.shutdown()


@pytest.mark.parametrize("withdraw", [True, False])
@pytest.mark.parametrize("interrupted", [None, "intent", "config", "apply", "finish"])
async def test_completed_disable_allows_downgrade_and_return(
    site, monkeypatch, withdraw, interrupted
):
    """The off intent recovers at each write boundary and clears initialization."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    config = await site.store.async_load_config()
    config["membership"]["by_user"][site.user].append("manual")
    await site.store.async_save_config(config)

    with monkeypatch.context() as patch:
        if interrupted == "config":
            patch.setattr(
                site.job._config,
                "async_save_config_confirmed",
                AsyncMock(side_effect=OSError),
            )
        elif interrupted == "apply":
            patch.setattr(
                tessera, "_compile_for_mode_safely", AsyncMock(side_effect=OSError)
            )
        elif interrupted in ("intent", "finish"):
            save = site.job._directory.async_save

            async def fail_at_boundary(mapping, **kwargs):
                if interrupted == "finish" and mapping.pending_off is None:
                    raise OSError
                await save(mapping, **kwargs)
                if interrupted == "intent":
                    raise OSError

            patch.setattr(site.job._directory, "async_save", fail_at_boundary)
        if interrupted:
            with pytest.raises(OSError):
                await site.job.async_disable(withdraw=withdraw)
            assert (await site.directory.async_load()).pending_off
        else:
            assert (await site.job.async_disable(withdraw=withdraw))["state"] == "off"

    await site.job.async_stop()
    restarted = sync.DirectorySync(site.hass, site.entry, site.data)
    site.data["directory_sync"] = restarted
    assert (await restarted.async_sync())["state"] == "off"
    config = await site.store.async_load_config()
    assert config["membership"].pop("managed") == {}
    assert set(config["membership"]["by_user"][site.user]) == (
        {"manual"} if withdraw else {"manual", "viewer"}
    )
    await site.store.async_save_config(config)
    assert (await restarted.async_sync())["state"] == "off"
    await restarted.async_stop()
    mapping = await site.directory.async_load()
    assert not mapping.initialized and not mapping.links and not mapping.pending_off


@pytest.mark.parametrize("empty_ha", [False, True])
async def test_directory_prunes_deleted_ha_users_without_second_read(
    site, monkeypatch, empty_ha
):
    """Even a large cleanup removes only managed roles, with a nonempty HA list."""
    subjects = ("subject", "second", "third")
    users = [site.user, await site.add_user("second"), await site.add_user("third")]
    active = site.snapshot(
        *(replace(site.member, subject=subject) for subject in subjects)
    )
    site.queue.append(active)
    await site.job.async_sync()
    config = await site.store.async_load_config()
    for user in users:
        config["membership"]["by_user"][user].append("manual")
        await site.hass.auth.async_remove_user(
            await site.hass.auth.async_get_user(user)
        )
    await site.store.async_save_config(config)
    if empty_ha:
        monkeypatch.setattr(
            site.hass.auth, "async_get_users", AsyncMock(return_value=[])
        )
    reads = site.source.reads
    site.queue.append(active)

    assert (await site.job.async_sync())["state"] == "ok"
    assert site.source.reads == reads + 1
    membership = (await site.store.async_load_config())["membership"]
    links = (await site.directory.async_load()).links
    if empty_ha:
        assert membership["managed"] == config["membership"]["managed"]
        assert {user: set(roles) for user, roles in membership["by_user"].items()} == {
            user: {"manual", "viewer"} for user in users
        }
        assert links == dict(zip(users, subjects, strict=True))
    else:
        assert membership["by_user"] == {user: ["manual"] for user in users}
        assert membership["managed"] == links == {}


@pytest.fixture
async def open_options(site, monkeypatch):
    """Provide fresh HA options flows with German system translations."""
    hass = site.hass
    integration = await hass.async_add_executor_job(
        loader.Integration.resolve_from_root, hass, custom_components, "tessera"
    )
    assert integration is not None
    hass.data[loader.DATA_CUSTOM_COMPONENTS] = {"tessera": integration}
    hass.config.language = "de"

    async def open_flow():
        flow = config_flow.TesseraOptionsFlow(site.entry)
        with monkeypatch.context() as setup:
            setup.setattr(
                config_entries,
                "_async_get_flow_handler",
                AsyncMock(
                    return_value=SimpleNamespace(async_get_options_flow=lambda _: flow)
                ),
            )
            await hass.config_entries.options.async_init(site.entry.entry_id)
        return flow

    return open_flow


async def test_enable_dialog_shows_escaped_adoptions_and_refreshes_changed_plan(
    site, open_options
):
    """The actual options flow adopts only the separately confirmed pairs."""
    mapping = await site.directory.async_load()
    await site.directory.async_save(replace(mapping, enabled=False, initialized=False))
    config = site.config
    config["roles"]["viewer"]["name"] = f"<Viewer> [role] {CONNECTION['token']}"
    config["membership"]["by_user"][site.user] = ["viewer"]
    await site.store.async_save_config(config)
    active = site.snapshot(site.member)
    site.queue.extend([active] * 5)

    manager = site.hass.config_entries.options
    flow_id = (await open_options()).flow_id
    choice = await manager.async_configure(flow_id, {"action": "authentik_enable"})
    assert choice["data_schema"]({}) == {"take_over": False}
    form = await manager.async_configure(flow_id, {"take_over": True})
    assert form["step_id"] == "authentik_enable_confirm"
    labels = form["description_placeholders"]
    assert labels["add"] == labels["remove"] == "Keine"
    assert "subject@example.com · <Viewer> [role]" in unescape(labels["take_over"])
    assert "<Viewer>" not in labels["take_over"]
    assert CONNECTION["token"] not in repr(labels)
    confirmation = {"preview_confirmed": True, "oidc_confirmed": True}
    incomplete = await manager.async_configure(
        flow_id, {**confirmation, "oidc_confirmed": False}
    )
    assert incomplete["errors"]["base"] == "directory_confirmation_required"
    assert not (await site.directory.async_load()).enabled

    group = replace(
        mapping.groups["group"],
        assignment=GroupMapping(frozenset({"viewer", "manual"}), False),
    )
    await site.directory.async_save(
        replace(mapping, enabled=False, initialized=False, groups={"group": group})
    )
    refreshed = await manager.async_configure(flow_id, confirmation)
    assert (
        "Vorschau hat sich geändert" in refreshed["description_placeholders"]["changed"]
    )
    assert "manual" in refreshed["description_placeholders"]["add"]
    assert not (await site.directory.async_load()).enabled
    assert (await manager.async_configure(flow_id, confirmation))[
        "type"
    ] == "create_entry"
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["manual", "viewer"]
    }


async def test_approval_dialog_displays_named_withdrawals_and_rechecks(
    site, open_options
):
    """A changed bulk plan is shown again and needs another confirmation."""
    others = ["second", "third", "fourth"]
    users = [site.user, *[await site.add_user(subject) for subject in others]]
    accounts = [
        site.member,
        *[replace(site.member, subject=subject) for subject in others],
    ]
    active = site.snapshot(*accounts)
    inactive = site.snapshot(*(replace(account, active=False) for account in accounts))
    partial = site.snapshot(
        accounts[0], *(replace(account, active=False) for account in accounts[1:])
    )
    site.queue.extend([active, inactive, inactive])
    await site.job.async_sync()
    await site.job.async_sync()

    site.queue.extend(
        [inactive, inactive, partial, partial, partial, partial, partial, partial]
    )
    manager = site.hass.config_entries.options
    flow_id = (await open_options()).flow_id
    form = await manager.async_configure(flow_id, {"action": "authentik_approve"})
    text = form["description_placeholders"]
    assert "Viele Personen" in text["reason"]
    assert "bulk_removal" not in repr(text)
    assert text["take_over"] == "Keine"
    assert "subject@example.com · viewer" in unescape(text["remove"])

    refreshed = await manager.async_configure(flow_id, {})
    text = refreshed["description_placeholders"]
    assert "Vorschau hat sich geändert" in text["changed"]
    assert "subject@example.com" not in unescape(text["remove"])
    assert "second@example.com · viewer" in unescape(text["remove"])
    assert len((await site.store.async_load_config())["membership"]["managed"]) == len(
        users
    )
    assert (await manager.async_configure(flow_id, {}))["type"] == "create_entry"
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["viewer"]
    }


@pytest.mark.parametrize("corrupt", [False, True])
async def test_disable_dialog_recovers_without_connection_or_readable_mapping(
    site, open_options, corrupt
):
    """Withdraw by default with absent credentials and unreadable metadata."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    site.hass.config_entries.async_update_entry(site.entry, data={})
    path = site.path / "tessera.directory"
    raw = b"invalid directory data"
    if corrupt:
        await site.hass.async_add_executor_job(path.write_bytes, raw)
    else:
        await site.directory.async_remove()
        assert (await site.job.async_sync())["state"] == "provenance_lost"

    manager = site.hass.config_entries.options
    flow_id = (await open_options()).flow_id
    form = await manager.async_configure(flow_id, {"action": "authentik_disable"})
    assert form["data_schema"]({}) == {"action": "withdraw"}
    assert (await manager.async_configure(flow_id, {}))["type"] == "create_entry"
    assert (await site.store.async_load_config())["membership"]["by_user"] == {}
    mapping = await site.directory.async_load()
    assert not mapping.enabled and not mapping.initialized and not mapping.pending_off
    if corrupt:
        assert path.with_suffix(".directory.corrupt").read_bytes() == raw


async def test_provenance_dialog_confirms_existing_roles_as_manual(site, open_options):
    """An initialized mapping and a lost marker unlock the explicit confirmation."""
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"] = {site.user: ["viewer"]}
    await site.store.async_save_config(config)
    assert (await site.job.async_sync())["state"] == "provenance_lost"
    manager = site.hass.config_entries.options
    flow_id = (await open_options()).flow_id
    form = await manager.async_configure(flow_id, {"action": "authentik_provenance"})
    assert form["step_id"] == "authentik_provenance"
    site.queue.append(site.snapshot(site.member))
    assert (await manager.async_configure(flow_id, {}))["type"] == "create_entry"
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert site.source.reads == 1
    membership = (await site.store.async_load_config())["membership"]
    assert membership["by_user"] == {site.user: ["viewer"]}
    assert membership["managed"] == {}


async def test_matrix_preflight_and_repairs_report_and_clear_directory_status(
    site, monkeypatch
):
    """Expose only the six public fields and clear repairs when their cause ends."""
    registry = ir.async_get(site.hass)
    now = sync.dt_util.utcnow()
    monkeypatch.setattr(sync.dt_util, "utcnow", lambda: now)

    def issue(key):
        return registry.async_get_issue("tessera", f"{site.entry.entry_id}_{key}")

    async def first_read():
        assert (await async_get_matrix(site.hass))["directory"]["state"] == "never"
        raise AuthentikError("cannot_connect")

    site.queue.append(first_read)
    assert (await site.job.async_sync())["state"] == "error"
    assert issue("directory_stale") is None
    now += timedelta(hours=1, seconds=1)
    site.queue.append(AuthentikError("cannot_connect"))
    status = await site.job.async_sync()
    assert issue("directory_stale") is not None
    tessera._register_preflight_service(site.hass)
    preflight = await site.hass.services.async_call(
        "tessera", "preflight", {}, blocking=True, return_response=True
    )
    assert (
        preflight["directory"]
        == (await async_get_matrix(site.hass))["directory"]
        == status
    )
    assert status == {
        "enabled": True,
        "state": "error",
        "reason": "cannot_connect",
        "last_success": None,
        "waiting": None,
        "managed_users": 0,
    }

    accounts = [site.member]
    for subject in ("second", "third"):
        await site.add_user(subject)
        accounts.append(replace(site.member, subject=subject))
    site.queue.append(site.snapshot(*accounts))
    await site.job.async_sync()
    assert issue("directory_stale") is None

    reduced = site.snapshot(*(replace(account, active=False) for account in accounts))
    site.queue.extend([reduced, reduced])
    assert (await site.job.async_sync())["waiting"] == "bulk_removal"
    assert issue("directory_waiting") is not None
    site.queue.append(site.snapshot(*accounts))
    await site.job.async_sync()
    assert issue("directory_waiting") is None

    config = await site.store.async_load_config()
    del config["membership"]["managed"]
    await site.store.async_save_config(config)
    assert (await site.job.async_sync())["state"] == "provenance_lost"
    assert issue("directory_provenance") is not None
    site.queue.append(site.snapshot(*accounts))
    await site.job.async_confirm_provenance()
    await site.hass.async_block_till_done(wait_background_tasks=True)
    assert issue("directory_provenance") is None


async def test_probelauf_shows_managed_withdrawals_without_changes(
    site, open_options, monkeypatch
):
    """Preview a withdrawal and keep manual assignments separate."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    config = await site.store.async_load_config()
    config["membership"]["by_user"][site.user].append("manual")
    await site.store.async_save_config(config)
    before = (site.path / "tessera.config").read_bytes()
    read = replace(
        site.snapshot(replace(site.member, active=False)),
        group_names={"group": "Group"},
    )
    monkeypatch.setattr(config_flow, "async_read", AsyncMock(return_value=read))
    flow = await open_options()
    form = await flow.async_step_authentik_preview()
    text = form["description_placeholders"]
    assert unescape(text["remove"]) == "- subject@example.com · viewer"
    assert unescape(text["manual"]) == "- subject@example.com · manual"
    assert (site.path / "tessera.config").read_bytes() == before


async def test_cancelled_enable_confirmation_does_not_save(site, open_options):
    """Closing the options flow during revalidation stops it before any write."""
    mapping = replace(
        await site.directory.async_load(), enabled=False, initialized=False
    )
    await site.directory.async_save(mapping)
    before = (site.path / "tessera.config").read_bytes()
    active = site.snapshot(site.member)
    site.queue.append(active)
    flow = await open_options()
    manager = site.hass.config_entries.options
    await manager.async_configure(flow.flow_id, {"action": "authentik_enable"})
    await manager.async_configure(flow.flow_id, {})
    started = asyncio.Event()
    release = asyncio.Event()

    async def read():
        started.set()
        await release.wait()
        return active

    site.queue.append(read)
    task = asyncio.create_task(
        flow.async_step_authentik_enable_confirm(
            {"preview_confirmed": True, "oidc_confirmed": True}
        )
    )
    await started.wait()
    manager.async_abort(flow.flow_id)
    release.set()
    with pytest.raises(
        config_flow.data_entry_flow.AbortFlow, match="directory_cancelled"
    ):
        await task
    assert (site.path / "tessera.config").read_bytes() == before
    assert await site.directory.async_load() == mapping
    assert not site.apply.await_count


async def test_disable_dialog_can_keep_roles_after_provenance_and_file_loss(
    site, open_options
):
    """Known provenance loss with neither store marker permits an explicit keep."""
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"] = {site.user: ["viewer"]}
    await site.store.async_save_config(config)
    assert (await site.job.async_sync())["state"] == "provenance_lost"
    await site.directory.async_remove()

    manager = site.hass.config_entries.options
    flow = await open_options()
    await manager.async_configure(flow.flow_id, {"action": "authentik_disable"})
    premature = await manager.async_configure(flow.flow_id, {"action": "withdraw"})
    assert premature["reason"] == "provenance_lost"
    assert await site.directory.async_load() is None

    flow = await open_options()
    await manager.async_configure(flow.flow_id, {"action": "authentik_disable"})
    kept = await manager.async_configure(flow.flow_id, {"action": "keep"})
    assert kept["type"] == "create_entry"
    membership = (await site.store.async_load_config())["membership"]
    assert membership["by_user"] == {site.user: ["viewer"]}
    assert membership["managed"] == {}
    assert not (await site.directory.async_load()).initialized


def _restart_directory(site, monkeypatch):
    site.job._ended = True
    site.job = sync.DirectorySync(site.hass, site.entry, site.data)
    site.data["directory_sync"] = site.job
    monkeypatch.setattr(site.job, "_read", site.read)
    return site.job


async def test_review_repairs_unknown_mapping_roles(site):
    """Clean a role ID left behind by a crash before applying the directory plan."""
    mapping = await site.directory.async_load()
    groups = {
        **mapping.groups,
        "old": MappedGroup("old", GroupMapping(frozenset({"removed"}), False)),
    }
    await site.directory.async_save(replace(mapping, groups=groups))
    site.queue.append(site.snapshot(site.member))
    assert (await site.job.async_sync())["state"] == "ok"
    assert (await site.directory.async_load()).groups == mapping.groups
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["viewer"]
    }


@pytest.mark.parametrize("reference", ["hand", "grant"])
async def test_review_import_rejects_referenced_role_before_writes(site, reference):
    """Preserve hand assignments and grants when a roles-only import omits them."""
    config, policy = site.config, default_policy_data()
    if reference == "hand":
        config["membership"]["by_user"][site.user] = ["viewer"]
    else:
        policy["area_grants"] = {"kitchen": {"viewer": {"read": True}}}
    await site.store.async_save_config(config)
    await site.store.async_save_policy(policy)
    paths = [
        site.path / f"tessera.{kind}" for kind in ("config", "policy", "directory")
    ]
    before = [path.read_bytes() for path in paths]
    site.queue.append(site.snapshot(site.member))
    tessera._register_import_service(site.hass)
    with pytest.raises(TesseraSchemaError, match="unknown role"):
        await site.hass.services.async_call(
            "tessera", "import", {"roles": {"manual": {}}}, blocking=True
        )
    assert [path.read_bytes() for path in paths] == before
    assert not site.apply.await_count


@pytest.mark.parametrize("landed", [False, True])
async def test_review_enable_resumes_failed_adoption(site, monkeypatch, landed):
    """Retry an interrupted adoption regardless of whether the write landed."""
    mapping = await site.directory.async_load()
    await site.directory.async_save(replace(mapping, enabled=False, initialized=False))
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"][site.user] = ["viewer"]
    await site.store.async_save_config(config)
    site.queue.extend([site.snapshot(site.member)] * 4)
    proposal = await site.job.async_preview_enable(take_over=True)
    save = site.store.async_save_config_confirmed

    async def fail_adoption(updated):
        if not updated["membership"]["managed"]:
            return await save(updated)
        if landed:
            await save(updated)
        return False

    confirmations = {
        "preview_confirmed": True,
        "oidc_confirmed": True,
        "take_over": True,
    }
    with monkeypatch.context() as patch:
        patch.setattr(site.store, "async_save_config_confirmed", fail_adoption)
        with pytest.raises(HomeAssistantError):
            await site.job.async_enable(proposal.fingerprint, **confirmations)
    mapping = await site.directory.async_load()
    assert mapping.initialized and not mapping.enabled
    assert site.data["directory"]["state"] != "ok"
    retry = await site.job.async_preview_enable(take_over=True)
    await site.job.async_enable(retry.fingerprint, **confirmations)
    assert (await site.directory.async_load()).enabled
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["viewer"]
    }


async def test_review_stale_repair_for_corrupt_directory_after_restart(
    site, freezer, monkeypatch
):
    """Track failed contact after restart even when the mapping cannot be read."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    await site.hass.async_add_executor_job(
        (site.path / "tessera.directory").write_bytes, b"invalid"
    )
    job = _restart_directory(site, monkeypatch)
    assert (await job.async_sync())["reason"] == "mapping_invalid"
    freezer.tick(timedelta(hours=1, seconds=1))
    await job.async_sync()
    assert ("tessera", f"{site.entry.entry_id}_directory_stale") in ir.async_get(
        site.hass
    ).issues


@pytest.mark.parametrize("restart", [False, True])
async def test_review_multiple_missing_survives_restart_or_token_change(
    site, monkeypatch, restart
):
    """Require approval for persistent omissions after losing transient observations."""
    other = replace(site.member, subject="other")
    full, partial = site.snapshot(site.member, other), site.snapshot()
    site.queue.extend([full, partial, partial, partial, partial])
    for _ in range(3):
        status = await site.job.async_sync()
    assert status["waiting"] == "multiple_missing"
    if restart:
        _restart_directory(site, monkeypatch)
    else:
        site.hass.config_entries.async_update_entry(
            site.entry, data={"directory": {**CONNECTION, "token": "new-fixture-token"}}
        )
        site.job.async_connection_changed()
    site.queue[:] = [partial] * 8
    for _ in range(3):
        status = await site.job.async_sync()
    assert status["waiting"] == "multiple_missing"
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["viewer"]
    }


async def test_review_directory_status_follows_current_controller(site):
    """Report stale and recovered controller state even without a new model edit."""
    active = site.snapshot(site.member)
    site.queue.extend([active, active])
    await site.job.async_sync()
    site.data["status"] = {
        "desired_mode": "enforce",
        "effective": "stale",
        "reason": "native_changed",
    }
    config = await site.store.async_load_config()
    assert sync.directory_status(site.data, config)["state"] == "saved_not_applied"
    assert (await site.job.async_sync())["state"] == "saved_not_applied"
    assert site.data["directory"]["state"] == "saved_not_applied"
    site.data["status"].update(effective="enforced", reason=None)
    assert sync.directory_status(site.data, config)["state"] == "ok"


async def test_review_ha_stop_listener_removed_once(site, caplog):
    """Let HA remove the one-time stop listener before Tessera stops."""
    site.queue.append(site.snapshot(site.member))
    site.job.async_start()
    await site.hass.async_block_till_done()
    site.hass.bus.async_fire("homeassistant_stop")
    await site.hass.async_block_till_done()
    assert "unknown job listener" not in caplog.text


async def test_review_unloaded_service_returns_translated_error(site):
    """Map cancellation on unload to a normal service failure."""
    entered = asyncio.Event()

    async def wait():
        entered.set()
        await asyncio.Future()

    site.queue.append(wait)
    tessera._register_directory_service(site.hass)
    service = asyncio.create_task(
        site.hass.services.async_call("tessera", "sync_directory", {}, blocking=True)
    )
    await entered.wait()
    await site.job.async_stop()
    with pytest.raises(HomeAssistantError) as err:
        await service
    assert err.value.translation_domain == "tessera"
    assert err.value.translation_key


async def test_review_corrupt_mapping_without_provenance_allows_only_keep(site):
    """Require an explicit keep before recovering corrupt state of unknown origin."""
    config = site.config
    config["membership"].pop("managed")
    config["membership"]["by_user"][site.user] = ["viewer"]
    await site.store.async_save_config(config)
    path = site.path / "tessera.directory"
    await site.hass.async_add_executor_job(path.write_bytes, b"invalid")
    assert (await site.job.async_sync())["state"] == "provenance_lost"
    with pytest.raises(sync.SyncError, match="provenance_lost"):
        await site.job.async_disable(withdraw=True)
    assert path.read_bytes() == b"invalid"
    await site.job.async_disable(withdraw=False)
    assert (await site.store.async_load_config())["membership"]["by_user"] == {
        site.user: ["viewer"]
    }


async def test_review_pending_apply_runs_despite_provenance_loss(site):
    """Retry the local apply while leaving directory grants blocked."""
    config = site.config
    config["membership"].pop("managed")
    await site.store.async_save_config(config)
    site.job.async_mark_apply_pending()
    assert (await site.job.async_sync())["state"] == "provenance_lost"
    assert site.apply.await_count == 1
    assert not site.source.reads


async def test_review_activation_labels_and_renames_require_confirmation(
    site, open_options
):
    """Mark Admin and duplicate names and confirm renamed targets again."""
    mapping = await site.directory.async_load()
    group = replace(
        mapping.groups["group"],
        assignment=GroupMapping(frozenset({"viewer", "manual"}), True),
    )
    await site.directory.async_save(
        replace(mapping, enabled=False, initialized=False, groups={"group": group})
    )
    config = site.config
    config["roles"] = {
        "viewer": {"name": "Gast", "is_admin": True},
        "manual": {"name": "Gast"},
    }
    await site.store.async_save_config(config)
    other = await site.add_user("second")
    for user_id in (site.user, other):
        user = await site.hass.auth.async_get_user(user_id)
        await site.hass.auth.async_update_user(user, name="Anna")
    site.queue.extend(
        [site.snapshot(site.member, replace(site.member, subject="second"))] * 3
    )
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    await manager.async_configure(fid, {"action": "authentik_enable"})
    first = await manager.async_configure(fid, {"take_over": False})
    config["roles"]["viewer"]["name"] = "Vollzugriff"
    await site.store.async_save_config(config)
    checked = await manager.async_configure(
        fid, {"preview_confirmed": True, "oidc_confirmed": True}
    )
    shown = unescape(first["description_placeholders"]["add"])
    assert "(Admin)" in shown and site.user[:8] in shown and other[:8] in shown
    assert "Gast (viewer)" in shown and "Gast (manual)" in shown
    assert checked["type"] == "form" and checked["description_placeholders"]["changed"]
    assert "Vollzugriff" in checked["description_placeholders"]["add"]
    assert not (await site.directory.async_load()).enabled


@pytest.mark.parametrize("action", ["add", "remove"])
async def test_review_role_form_handles_config_save_failure(
    site, open_options, monkeypatch, action
):
    """Report an unconfirmed config save in each role form."""
    await site.store.async_save_policy(default_policy_data())
    monkeypatch.setattr(
        TesseraStore, "async_save_config_confirmed", AsyncMock(return_value=False)
    )
    flow = await open_options()
    if action == "add":
        form = await flow.async_step_add_role({"role_id": "new"})
    else:
        form = await flow.async_step_remove_role({"role_id": "manual"})
    assert form["errors"] == {"base": "role_save_failed"}
    assert (await site.store.async_load_config())["roles"] == site.config["roles"]
    assert not site.apply.await_count


async def test_review_role_removal_reports_saved_config_if_mapping_fails(
    site, open_options, monkeypatch
):
    """Explain that removal landed before its mapping cleanup failed."""
    await site.store.async_save_policy(default_policy_data())
    monkeypatch.setattr(
        DirectoryStore,
        "async_save",
        AsyncMock(side_effect=MappingError("mapping_save_failed")),
    )
    form = await (await open_options()).async_step_remove_role({"role_id": "viewer"})
    assert form["errors"] == {"base": "role_removed_mapping_failed"}
    assert "viewer" not in (await site.store.async_load_config())["roles"]
    assert not site.apply.await_count


async def test_review_disable_shows_pending_choice_immediately(
    site, open_options, monkeypatch
):
    """Expose an interrupted off operation and only continue the saved choice."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    await manager.async_configure(fid, {"action": "authentik_disable"})
    with monkeypatch.context() as patch:
        patch.setattr(
            site.store, "async_save_config_confirmed", AsyncMock(return_value=False)
        )
        await manager.async_configure(fid, {"action": "withdraw"})
    status = site.data["directory"]
    assert not status["enabled"] and status["reason"] == "directory_off_pending"
    assert (await site.directory.async_load()).pending_off == "withdraw"
    fid = (await open_options()).flow_id
    form = await manager.async_configure(fid, {"action": "authentik_disable"})
    assert form["step_id"] == "authentik_disable_resume"
    assert form["description_placeholders"]["choice"]
    assert form["data_schema"]({}) == {}
    assert (await manager.async_configure(fid, {}))["type"] == "create_entry"
    assert (await site.store.async_load_config())["membership"]["by_user"] == {}


@pytest.mark.parametrize(
    "blocked", ["empty_roles", "missing_provenance", "write_failure"]
)
async def test_review_mapping_cleanup_stops_without_confirmed_prerequisites(
    site, monkeypatch, blocked
):
    """Preserve the mapping and grants unless cleanup has sufficient local evidence."""
    config = site.config
    if blocked == "empty_roles":
        config["roles"] = {}
    elif blocked == "missing_provenance":
        config["membership"].pop("managed")
    else:
        config["roles"].pop("viewer")
        monkeypatch.setattr(
            DirectoryStore,
            "async_save",
            AsyncMock(side_effect=MappingError("mapping_save_failed")),
        )
    await site.store.async_save_config(config)
    mapping = await site.directory.async_load()
    site.queue.append(site.snapshot(site.member))
    status = await site.job.async_sync()
    assert (
        status["reason"]
        == {
            "empty_roles": "unknown_role",
            "missing_provenance": "provenance_lost",
            "write_failure": "mapping_save_failed",
        }[blocked]
    )
    assert await site.directory.async_load() == mapping
    assert await site.store.async_load_config() == config
    assert not site.apply.await_count


@pytest.mark.parametrize("phase", ["initialize", "links", "enable"])
@pytest.mark.parametrize("landed", [False, True])
async def test_review_activation_switch_is_last(site, monkeypatch, phase, landed):
    """Leave sync off after any interrupted metadata step and recover safely."""
    mapping = await site.directory.async_load()
    await site.directory.async_save(replace(mapping, enabled=False, initialized=False))
    config = site.config
    config["membership"].pop("managed")
    await site.store.async_save_config(config)
    site.queue.extend([site.snapshot(site.member)] * 4)
    preview = await site.job.async_preview_enable()
    save = DirectoryStore.async_save

    async def fail_step(store, updated, **kwargs):
        fails = {
            "initialize": updated.initialized and not updated.links,
            "links": bool(updated.links) and not updated.enabled,
            "enable": updated.enabled,
        }[phase]
        if fails:
            if landed:
                await save(store, updated, **kwargs)
            raise MappingError("mapping_save_failed")
        await save(store, updated, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(DirectoryStore, "async_save", fail_step)
        with pytest.raises(MappingError):
            await site.job.async_enable(
                preview.fingerprint, preview_confirmed=True, oidc_confirmed=True
            )
    saved = await site.directory.async_load()
    assert not saved.enabled
    assert (await site.job.async_sync())["state"] == "off"
    assert (await site.store.async_load_config())["membership"]["managed"] == (
        {site.user: ["viewer"]} if phase == "enable" else {}
    )
    if phase == "enable":
        assert (await site.job.async_disable())["state"] == "off"
        assert not (await site.store.async_load_config())["membership"]["by_user"]
    else:
        preview = await site.job.async_preview_enable()
        assert (
            await site.job.async_enable(
                preview.fingerprint, preview_confirmed=True, oidc_confirmed=True
            )
        )["state"] == "ok"


async def test_review_startup_reads_enabled_before_first_run(site, monkeypatch):
    """An enabled entry begins in never state before a directory request."""
    job = _restart_directory(site, monkeypatch)
    await job.async_load_status()
    status = (await async_get_matrix(site.hass))["directory"]
    assert status["enabled"] and status["state"] == "never"
    assert not site.source.reads


@pytest.mark.parametrize("action", ["add", "remove"])
async def test_review_role_forms_explain_corrupt_mapping(site, open_options, action):
    """Identify corrupt mapping storage while preserving the previous role list."""
    await site.store.async_save_policy(default_policy_data())
    await site.hass.async_add_executor_job(
        (site.path / "tessera.directory").write_bytes, b"invalid"
    )
    flow = await open_options()
    if action == "add":
        form = await flow.async_step_add_role({"role_id": "new"})
    else:
        form = await flow.async_step_remove_role({"role_id": "manual"})
    assert form["errors"] == {"base": "mapping_invalid"}
    assert (await site.store.async_load_config())["roles"] == site.config["roles"]


async def test_review_mapping_warns_before_live_change(site, open_options, monkeypatch):
    """The role form warns that an enabled sync applies edits without preview."""
    read = replace(site.snapshot(site.member), group_names={"group": "Group"})
    monkeypatch.setattr(config_flow, "async_read", AsyncMock(return_value=read))
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    await manager.async_configure(fid, {"action": "authentik_map"})
    form = await manager.async_configure(fid, {"group_id": "group"})
    assert (
        "beim nächsten Abgleich ohne Vorschau"
        in form["description_placeholders"]["sync_warning"]
    )


async def test_review_import_translates_mapping_error(site):
    """Service callers get a localized mapping error before any model write."""
    await site.store.async_save_policy(default_policy_data())
    await site.hass.async_add_executor_job(
        (site.path / "tessera.directory").write_bytes, b"invalid"
    )
    tessera._register_import_service(site.hass)
    with pytest.raises(HomeAssistantError) as err:
        await site.hass.services.async_call(
            "tessera", "import", {"roles": {"viewer": {}}}, blocking=True
        )
    assert err.value.translation_domain == "tessera"
    assert err.value.translation_key == "mapping_invalid"
    assert "manual" in (await site.store.async_load_config())["roles"]
    assert not site.apply.await_count


async def test_review_approval_waits_after_read_error(site, open_options):
    """An earlier missing-account plan cannot be approved after a failed run."""
    other = await site.add_user("second")
    active = site.snapshot(site.member, replace(site.member, subject="second"))
    missing = site.snapshot()
    site.queue.extend([active, missing, missing, missing, missing])
    for _ in range(3):
        status = await site.job.async_sync()
    assert status["waiting"] == "multiple_missing"
    site.queue.append(AuthentikError("cannot_connect"))
    assert (await site.job.async_sync())["state"] == "error"
    site.queue.extend([missing, missing])
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    result = await manager.async_configure(fid, {"action": "authentik_approve"})
    assert result["reason"] == "directory_approval_wait_success"
    assert (await site.store.async_load_config())["membership"]["managed"] == {
        site.user: ["viewer"],
        other: ["viewer"],
    }


async def test_review_lost_file_status_points_to_disable(site, open_options):
    """Name the recovery action that is available after the file goes missing."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    await site.directory.async_remove()
    status = await site.job.async_sync()
    assert status["state"] == "provenance_lost"
    flow = await open_options()
    messages = await flow._directory_messages()
    assert "Abgleich ausschalten" in messages[f"reason_{status['reason']}"]
    form = await flow.async_step_init()
    options = form["data_schema"].schema["action"].config["options"]
    assert "authentik_disable" in options
    assert "authentik_provenance" not in options


async def test_review_missing_tick_and_changed_plan_show_both(site, open_options):
    """Keep the missing-confirmation error and show the changed proposal together."""
    mapping = await site.directory.async_load()
    mapping = replace(mapping, enabled=False, initialized=False)
    await site.directory.async_save(mapping)
    site.queue.extend([site.snapshot(site.member)] * 2)
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    await manager.async_configure(fid, {"action": "authentik_enable"})
    await manager.async_configure(fid, {"take_over": False})
    group = replace(
        mapping.groups["group"],
        assignment=GroupMapping(frozenset({"viewer", "manual"}), False),
    )
    await site.directory.async_save(replace(mapping, groups={"group": group}))
    form = await manager.async_configure(
        fid, {"preview_confirmed": True, "oidc_confirmed": False}
    )
    assert form["errors"] == {"base": "directory_confirmation_required"}
    assert form["description_placeholders"]["changed"]
    assert "manual" in form["description_placeholders"]["add"]
    assert not (await site.directory.async_load()).enabled


async def test_review_approval_displays_admin_withdrawals(site, open_options):
    """Mark Admin roles in the actual approval form before writing any removal."""
    config = site.config
    config["roles"]["viewer"]["is_admin"] = True
    await site.store.async_save_config(config)
    mapping = await site.directory.async_load()
    group = replace(
        mapping.groups["group"], assignment=GroupMapping(frozenset({"viewer"}), True)
    )
    await site.directory.async_save(replace(mapping, groups={"group": group}))
    members = [site.member]
    for subject in ("second", "third"):
        await site.add_user(subject)
        members.append(replace(site.member, subject=subject))
    gone = site.snapshot(*(replace(account, active=False) for account in members))
    site.queue.extend([site.snapshot(*members), gone, gone, gone, gone])
    await site.job.async_sync()
    assert (await site.job.async_sync())["waiting"] == "bulk_removal"
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    form = await manager.async_configure(fid, {"action": "authentik_approve"})
    assert unescape(form["description_placeholders"]["remove"]).count("(Admin)") == 3
    assert len((await site.store.async_load_config())["membership"]["managed"]) == 3


def test_review_admin_label_survives_duplicate_long_names_and_id_prefixes():
    """Keep distinct short ID hints and a visible Admin marker within 80 characters."""
    first = "sameprefix" * 10 + "a"
    second = "sameprefix" * 10 + "b"
    labels = sync._proposal_labels(
        {first: "a" * 100, second: "a" * 100},
        {first, second},
        CONNECTION["token"],
        frozenset({first, second}),
    )
    assert labels[first] != labels[second]
    assert all(
        len(label) <= 80 and label.endswith(" (Admin)") for label in labels.values()
    )


@pytest.mark.parametrize("language", ["en", "de"])
def test_review_oidc_instructions_and_guide(language):
    """Keep the OIDC settings, role ownership, and admin service in both languages."""
    path = Path(tessera.__file__).parent / "translations" / f"{language}.json"
    strings = json.loads(path.read_text())
    steps = strings["options"]["step"]
    oidc = steps["authentik_enable_confirm"]["data"]["oidc_confirmed"]
    assert all(
        setting in oidc
        for setting in (
            "require_existing_user",
            "automatic_user_linking",
            'roles.admin auf ""' if language == "de" else 'roles.admin is set to ""',
        )
    )
    activation = steps["authentik_enable"]["description"]
    provenance = steps["authentik_provenance"]["description"]
    invalid = strings["options"]["error"]["mapping_invalid"]
    root = Path(__file__).resolve().parents[1]
    if language == "de":
        assert "alle fünf Minuten" in activation and "entzieht" in activation
        assert "sofort weiter" in provenance and "nicht mehr automatisch" in provenance
        assert "Zuordnungen verloren" in invalid
        guide = root / "docs" / "GUIDE.de.md"
    else:
        assert "every five minutes" in activation and "withdraws" in activation
        assert "immediately" in provenance and "no longer withdraw" in provenance
        assert "clears your mappings" in invalid
        guide = root / "docs" / "GUIDE.md"
    # Omitting the key falls back to the "admins" group in hass-oidc-auth.
    assert '       admin: ""\n' in guide.read_text()
    assert "`tessera.sync_directory`" in guide.read_text()


async def test_review2_stranded_activation_can_be_switched_off(site):
    """An activation stopped after its marker must not need a provenance check later."""
    mapping = await site.directory.async_load()
    await site.directory.async_save(replace(mapping, enabled=False, initialized=True))
    assert (await site.job.async_disable())["state"] == "off"
    assert not (await site.directory.async_load()).initialized


async def test_review2_pending_apply_runs_before_a_blocked_switch_off(site):
    """A blocked withdrawal must not hide an earlier model change from native auth."""
    config = site.config
    del config["membership"]["managed"]
    await site.store.async_save_config(config)
    mapping = await site.directory.async_load()
    await site.directory.async_save(
        replace(mapping, enabled=False, pending_off="withdraw")
    )
    site.job.async_mark_apply_pending()
    await site.job.async_sync()
    assert site.apply.await_count == 1
    await site.job.async_sync()
    assert site.apply.await_count == 1


async def test_review2_approval_drops_suspicion_about_unlinked_accounts(site):
    """Permanently deleted accounts without a user do not accumulate on disk."""
    full = site.snapshot(site.member, replace(site.member, subject="other"))
    gone = site.snapshot()
    for answer in (full, gone, gone):
        site.queue[:] = [answer, answer]
        status = await site.job.async_sync()
    assert status["state"] == "waiting_approval"
    site.queue[:] = [gone] * 4
    proposal = await site.job.async_preview_approval()
    await site.job.async_approve(proposal.fingerprint)
    assert not (await site.directory.async_load()).suspect
    assert not (await site.store.async_load_config())["membership"]["managed"]


async def test_review2_replaced_file_still_names_the_available_exit(site):
    """A new mapping file without its marker needs the same exit as a lost one."""
    site.queue.append(site.snapshot(site.member))
    await site.job.async_sync()
    await site.directory.async_save(DirectoryMapping(ISSUER, {}))
    status = await site.job.async_sync()
    assert (status["state"], status["reason"]) == (
        "provenance_lost",
        "directory_file_lost",
    )


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("auth_failed", "auth_failed"),
        ("token_privileged", "token_privileged"),
        ("cannot_connect", "directory_approval_wait_success"),
        ("incomplete", "directory_approval_wait_success"),
    ],
)
async def test_review2_approval_names_errors_that_waiting_cannot_fix(
    site, open_options, code, reason
):
    """Only temporary read errors tell the admin to wait."""
    active = site.snapshot(site.member, replace(site.member, subject="second"))
    await site.add_user("second")
    missing = site.snapshot()
    site.queue.extend([active, missing, missing, missing, missing])
    for _ in range(3):
        status = await site.job.async_sync()
    assert status["waiting"] == "multiple_missing"
    site.queue.append(AuthentikError(code))
    manager = site.hass.config_entries.options
    fid = (await open_options()).flow_id
    result = await manager.async_configure(fid, {"action": "authentik_approve"})
    assert result["reason"] == reason


async def test_review2_blocked_activation_names_switching_off(site):
    """A resumed activation cannot offer an approval that is not available."""
    subjects = ["subject", "second", "third"]
    users = [site.user, await site.add_user("second"), await site.add_user("third")]
    config = site.config
    roles = {user: ["viewer"] for user in users}
    config["membership"].update(by_user=roles, managed=roles)
    await site.store.async_save_config(config)
    mapping = await site.directory.async_load()
    links = dict(zip(users, subjects, strict=True))
    await site.directory.async_save(replace(mapping, enabled=False, links=links))
    empty = site.snapshot(
        *(
            replace(site.member, subject=name, group_ids=frozenset())
            for name in subjects
        )
    )
    site.queue.extend([empty] * 4)
    proposal = await site.job.async_preview_enable()
    assert proposal.waiting == "bulk_removal"
    with pytest.raises(sync.SyncError) as err:
        await site.job.async_enable(
            proposal.fingerprint, preview_confirmed=True, oidc_confirmed=True
        )
    assert err.value.code == "directory_enable_waiting"
