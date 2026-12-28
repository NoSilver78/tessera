"""Tests for Tessera storage roundtrips."""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar, cast

import pytest
from custom_components.tessera.auth_adapter import (
    AuthRecoverySnapshot,
    UserGroupSnapshot,
)
from custom_components.tessera.const import (
    CONFIG_STORAGE_KEY,
    POLICY_STORAGE_KEY,
    RUNTIME_STORAGE_KEY,
    STATE_STORAGE_KEY,
)
from custom_components.tessera.runtime_state import default_runtime_data
from custom_components.tessera.schema import (
    TesseraPolicyData,
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
)
from custom_components.tessera.state import TesseraStateError
from custom_components.tessera.store import TesseraStore


class MemoryStore:
    """In-memory replacement for Home Assistant's Store helper."""

    buckets: ClassVar[dict[str, dict[str, Any]]] = {}

    def __init__(self, hass: object, version: int, key: str) -> None:
        """Create a memory-backed store bucket."""
        self.key = key

    async def async_load(self) -> dict[str, Any] | None:
        """Load the stored payload."""
        return self.buckets.get(self.key)

    async def async_save(self, data: dict[str, Any]) -> None:
        """Save the payload."""
        self.buckets[self.key] = data


class SlowMemoryStore(MemoryStore):
    """Memory store that yields during state load/save to expose races."""

    async def async_load(self) -> dict[str, Any] | None:
        """Load after yielding to the event loop."""
        await asyncio.sleep(0)
        return await super().async_load()

    async def async_save(self, data: dict[str, Any]) -> None:
        """Save after yielding to the event loop."""
        await asyncio.sleep(0)
        await super().async_save(data)


@pytest.fixture(autouse=True)
def clear_memory_store() -> None:
    """Reset in-memory storage between tests."""
    MemoryStore.buckets = {}


@pytest.mark.asyncio
async def test_store_returns_defaults_when_empty() -> None:
    """Store loads schema-valid defaults when HA storage has no payload."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)

    assert await store.async_load_config() == default_config_data()
    assert await store.async_load_policy() == default_policy_data()


@pytest.mark.asyncio
async def test_store_roundtrips_config_and_policy() -> None:
    """Store validates, saves, and loads config and policy payloads."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    config = default_config_data()
    config["mode"] = "monitor"
    config["roles"] = {"viewer": {"name": "Viewer"}}
    config["membership"] = {
        "by_user": {"user-1": ["viewer"]},
        "by_group": {"authentik:tessera-viewer": ["viewer"]},
    }
    policy = default_policy_data()
    policy["area_grants"] = {"living_room": {"viewer": {"read": True}}}

    await store.async_save_config(config)
    await store.async_save_policy(policy)

    assert MemoryStore.buckets[CONFIG_STORAGE_KEY] == config
    assert MemoryStore.buckets[POLICY_STORAGE_KEY] == policy
    assert await store.async_load_config() == config
    assert await store.async_load_policy() == policy


@pytest.mark.asyncio
async def test_store_rejects_invalid_empty_payload() -> None:
    """Store validates existing payloads instead of replacing them."""
    MemoryStore.buckets = {CONFIG_STORAGE_KEY: {}}
    store = TesseraStore(hass=object(), store_factory=MemoryStore)

    with pytest.raises(ValueError):
        await store.async_load_config()


@pytest.mark.asyncio
async def test_store_rejects_contradictory_policy_on_save() -> None:
    """Store refuses to save read-deny/control-allow policy leaves."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    policy = default_policy_data()
    policy["entity_overrides"] = {
        "light.table": {"operator": {"read": False, "control": True}}
    }

    with pytest.raises(TesseraSchemaError, match="control implies read"):
        await store.async_save_policy(cast(TesseraPolicyData, policy))

    assert POLICY_STORAGE_KEY not in MemoryStore.buckets


@pytest.mark.asyncio
async def test_store_rejects_contradictory_policy_on_load() -> None:
    """Store refuses existing read-deny/control-allow policy leaves."""
    policy = default_policy_data()
    policy["area_grants"] = {
        "living_room": {"operator": {"read": False, "control": True}}
    }
    MemoryStore.buckets = {POLICY_STORAGE_KEY: cast(dict[str, Any], policy)}
    store = TesseraStore(hass=object(), store_factory=MemoryStore)

    with pytest.raises(TesseraSchemaError, match="control implies read"):
        await store.async_load_policy()


@pytest.mark.asyncio
async def test_store_persists_immutable_pre_install_snapshot_once() -> None:
    """Pre-install recovery snapshots are secret-free and immutable."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    snapshot = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-1", ("system-read-only",)),)
    )

    state = await store.async_set_pre_install_snapshot(snapshot)

    assert state == {
        "pre_install_snapshot": {
            "users": [{"user_id": "user-1", "group_ids": ["system-read-only"]}]
        },
        "apply_in_progress": False,
    }
    assert MemoryStore.buckets[STATE_STORAGE_KEY] == state
    assert "name" not in str(state)
    assert "token" not in str(state)
    with pytest.raises(TesseraStateError, match="immutable"):
        await store.async_set_pre_install_snapshot(
            AuthRecoverySnapshot(
                users=(UserGroupSnapshot("user-1", ("tessera:viewer",)),)
            )
        )


@pytest.mark.asyncio
async def test_store_drops_the_snapshot_after_restore_but_not_mid_apply() -> None:
    """A snapshot belongs to one enforce cycle; crash recovery still needs it.

    Kept across cycles it re-applied stale memberships on the next restore,
    e.g. system-admin for a user demoted in between.
    """
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    snapshot = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-1", ("system-admin",)),)
    )
    await store.async_mark_apply_in_progress(snapshot)

    with pytest.raises(TesseraStateError, match="apply_in_progress"):
        await store.async_clear_pre_install_snapshot()

    await store.async_clear_apply_in_progress()
    state = await store.async_clear_pre_install_snapshot()

    assert state == {"pre_install_snapshot": None, "apply_in_progress": False}
    fresh = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-1", ("system-users",)),)
    )
    await store.async_set_pre_install_snapshot(fresh)  # the next cycle takes a new one


@pytest.mark.asyncio
async def test_store_extends_the_snapshot_only_with_unknown_users() -> None:
    """Users created after the snapshot are added; captured entries never change.

    Without this, a user created during enforce and promoted through an
    is_admin role kept system-admin after leaving Tessera.
    """
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    with pytest.raises(TesseraStateError, match="no pre_install_snapshot"):
        await store.async_extend_pre_install_snapshot(
            AuthRecoverySnapshot(users=(UserGroupSnapshot("x", ("system-users",)),))
        )
    await store.async_set_pre_install_snapshot(
        AuthRecoverySnapshot(users=(UserGroupSnapshot("old", ("system-users",)),))
    )

    state = await store.async_extend_pre_install_snapshot(
        AuthRecoverySnapshot(
            users=(
                UserGroupSnapshot("old", ("system-admin",)),  # must not overwrite
                UserGroupSnapshot("new", ("system-users",)),
            )
        )
    )

    assert state["pre_install_snapshot"] == {
        "users": [
            {"user_id": "old", "group_ids": ["system-users"]},
            {"user_id": "new", "group_ids": ["system-users"]},
        ]
    }


@pytest.mark.asyncio
async def test_store_apply_journal_sets_and_clears_without_overwriting_snapshot() -> (
    None
):
    """Two-phase journal opens with the immutable snapshot and can be cleared."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    original = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-1", ("system-read-only",)),)
    )
    replacement = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-1", ("tessera:viewer",)),)
    )

    open_state = await store.async_mark_apply_in_progress(original)
    second_open = await store.async_mark_apply_in_progress(replacement)
    persisted_open = await store.async_load_state()
    cleared = await store.async_clear_apply_in_progress()

    assert open_state["apply_in_progress"] is True
    assert persisted_open == second_open
    assert persisted_open["apply_in_progress"] is True
    assert second_open["pre_install_snapshot"] == {
        "users": [{"user_id": "user-1", "group_ids": ["system-read-only"]}]
    }
    assert cleared["apply_in_progress"] is False
    assert await store.async_load_state() == cleared


@pytest.mark.asyncio
async def test_store_pre_install_snapshot_first_writer_wins_under_concurrency() -> None:
    """Concurrent first snapshot attempts are serialized by the state lock."""
    store = TesseraStore(hass=object(), store_factory=SlowMemoryStore)
    first = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-1", ("system-read-only",)),)
    )
    second = AuthRecoverySnapshot(
        users=(UserGroupSnapshot("user-2", ("system-read-only",)),)
    )

    results = await asyncio.gather(
        store.async_set_pre_install_snapshot(first),
        store.async_set_pre_install_snapshot(second),
        return_exceptions=True,
    )

    successes = [result for result in results if not isinstance(result, Exception)]
    failures = [result for result in results if isinstance(result, TesseraStateError)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert MemoryStore.buckets[STATE_STORAGE_KEY] == successes[0]


async def test_runtime_distinguishes_missing_invalid_and_confirmed() -> None:
    """Only valid, confirmed runtime data is returned as a record."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    assert await store.async_load_runtime() == "missing"
    MemoryStore.buckets[RUNTIME_STORAGE_KEY] = {"version": 99}
    assert await store.async_load_runtime() == "invalid"
    with pytest.raises(TesseraStateError):
        await store.async_save_runtime_confirmed(cast(Any, {"version": 99}))
    assert MemoryStore.buckets[RUNTIME_STORAGE_KEY] == {"version": 99}
    assert await store.async_save_runtime_confirmed(default_runtime_data())
    assert await store.async_load_runtime() == default_runtime_data()


async def test_runtime_confirmation_does_not_read_the_pending_write() -> None:
    """An instance-local write cache must not confirm a swallowed write."""

    class SwallowingStore(MemoryStore):
        """A store instance that retains pending data without updating disk."""

        pending: dict[str, Any] | None = None

        async def async_save(self, data: dict[str, Any]) -> None:
            """Record a pending write to memory only."""
            self.pending = data

        async def async_load(self) -> dict[str, Any] | None:
            """Expose the pending payload to callers reusing this instance."""
            return (
                self.pending if self.pending is not None else await super().async_load()
            )

    store = TesseraStore(hass=object(), store_factory=SwallowingStore)
    old = default_runtime_data()
    MemoryStore.buckets[RUNTIME_STORAGE_KEY] = dict(old)
    updated = default_runtime_data()
    updated["admin"] = {"user": "confirmed"}

    assert not await store.async_save_runtime_confirmed(updated)
    assert await store.async_load_runtime() == old


async def test_clear_recovery_state_confirms_both_fields_and_keeps_runtime() -> None:
    """The snapshot and old marker clear together, independent of the runtime."""
    store = TesseraStore(hass=object(), store_factory=MemoryStore)
    await store.async_mark_apply_in_progress(
        AuthRecoverySnapshot((UserGroupSnapshot("user", ("system-users",)),))
    )
    runtime = default_runtime_data()
    runtime["admin"] = {"user": "confirmed"}
    assert await store.async_save_runtime_confirmed(runtime)

    assert await store.async_clear_recovery_state_confirmed()
    assert MemoryStore.buckets[STATE_STORAGE_KEY] == {
        "pre_install_snapshot": None,
        "apply_in_progress": False,
    }
    assert await store.async_load_runtime() == runtime


@pytest.mark.parametrize("old_state", ["missing", "malformed", "open"])
async def test_clear_recovery_state_requires_valid_disk_confirmation(
    old_state: str,
) -> None:
    """A missing file, a malformed marker and a pending write cannot confirm."""

    class SwallowingStore(MemoryStore):
        """Keep the unwritten value visible only to the saving instance."""

        pending: dict[str, Any] | None = None

        async def async_save(self, data: dict[str, Any]) -> None:
            """Swallow the write but retain the instance-local data."""
            self.pending = data

        async def async_load(self) -> dict[str, Any] | None:
            """Prefer pending data when the same instance is reused."""
            if self.pending is not None:
                return self.pending
            return await super().async_load()

    if old_state == "malformed":
        MemoryStore.buckets[STATE_STORAGE_KEY] = {
            "pre_install_snapshot": None,
            "apply_in_progress": 0,
        }
    elif old_state == "open":
        await TesseraStore(object(), MemoryStore).async_mark_apply_in_progress(
            AuthRecoverySnapshot((UserGroupSnapshot("user", ("system-users",)),))
        )
    store = TesseraStore(object(), SwallowingStore)
    before = MemoryStore.buckets.get(STATE_STORAGE_KEY)

    assert not await store.async_clear_recovery_state_confirmed()
    assert MemoryStore.buckets.get(STATE_STORAGE_KEY) == before
