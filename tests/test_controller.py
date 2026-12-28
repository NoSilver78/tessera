"""Mode decisions and scheduling with in-memory dependencies."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from custom_components.tessera import controller
from custom_components.tessera.mode_manager import _blocked
from custom_components.tessera.restore_run import RestoreResult
from custom_components.tessera.runtime_state import default_runtime_data, fingerprint
from custom_components.tessera.schema import default_config_data, default_policy_data
from custom_components.tessera.state import default_state_data
from custom_components.tessera.transaction import TransactionResult
from custom_components.tessera.write_plan import NativeState, UserView

NOW = datetime(2026, 12, 22, tzinfo=UTC)
DEFAULT = "tessera:__default__"
EMPTY = {"entities": {"entity_ids": {}}}


def native(live=False):
    """Build bindings with a separate surviving admin."""
    return NativeState(
        {DEFAULT: EMPTY} if live else {},
        (
            UserView("admin", frozenset({"system-admin"}), True, True, False),
            UserView(
                "member",
                frozenset({DEFAULT if live else "system-users"}),
                True,
                False,
                False,
            ),
        ),
    )


class Store:
    """Expose the confirmed store operations and retain their results."""

    def __init__(self):
        """Initialize an empty runtime with enforce requested."""
        self.config = {**default_config_data(), "mode": "enforce"}
        self.policy = default_policy_data()
        self.runtime = "missing"
        self.state = default_state_data()
        self.snapshot_confirmed = True

    async def async_load_config(self):
        """Read the desired mode."""
        return deepcopy(self.config)

    async def async_load_state(self):
        """Read a copy of the recovery baseline."""
        return deepcopy(self.state)

    async def async_load_policy(self):
        """Read a copy of the policy staging flags."""
        return deepcopy(self.policy)

    async def async_load_policy_if_present(self):
        """Read the present policy without providing defaults."""
        return await self.async_load_policy()

    async def async_save_policy(self, policy):
        """Persist the provenance marker with the policy."""
        self.policy = deepcopy(policy)

    async def async_load_runtime(self, *, strict_policy_read: bool = False):
        """Read a copy of the journal and commit metadata."""
        return deepcopy(self.runtime)

    async def async_confirm_runtime_seen(self):
        """Confirm the marker."""
        return True

    async def async_save_runtime_confirmed(self, runtime):
        """Confirm a runtime replacement."""
        self.runtime = deepcopy(runtime)
        return True

    async def async_set_mode_confirmed(self, mode):
        """Confirm the requested mode."""
        self.config["mode"] = mode
        return True

    async def async_save_state_confirmed(self, state):
        """Allow injection of a failed readback."""
        if self.snapshot_confirmed:
            self.state = deepcopy(state)
        return self.snapshot_confirmed

    async def async_clear_recovery_state_confirmed(self):
        """Drop the old baseline."""
        self.state = default_state_data()
        return True


class Hass:
    """Store the process-scoped controller state."""

    def __init__(self):
        """Initialize an empty process data bucket."""
        self.data = {}


@pytest.fixture
def rig(monkeypatch):
    """Instrument the runner, preview, Repairs, and timer boundaries."""
    store = Store()
    hass = Hass()
    data = {"store": store}
    monkeypatch.setattr(controller, "_homeassistant_version", lambda: "2026.12.3")
    manager = controller.ModeController(hass, "entry", data)
    now = Mock(return_value=NOW)
    monkeypatch.setattr(controller.dt_util, "utcnow", now)
    timer = Mock(side_effect=lambda *_args: Mock())
    monkeypatch.setattr(controller, "async_call_later", timer)
    issue = Mock()
    monkeypatch.setattr(manager, "_issue", issue)
    monkeypatch.setattr(manager, "_clear_issue", Mock())
    monkeypatch.setattr(manager, "_preview", AsyncMock())
    read = AsyncMock(return_value=native())
    monkeypatch.setattr(manager, "_read_native", read)
    monkeypatch.setattr(manager._recovery, "read", read)
    plan = AsyncMock(
        return_value={
            "blocked": False,
            "block_reason": None,
            "block_detail": [],
            "groups": [],
            "orphan_group_ids": [],
            "admin_revocations": frozenset(),
            "bindings": [{"user_id": "member", "target_group_ids": [DEFAULT]}],
        }
    )
    monkeypatch.setattr(controller, "compute_enforce_plan", plan)
    tx = SimpleNamespace(apply=AsyncMock(), rollback=AsyncMock(), commit=AsyncMock())
    restore = SimpleNamespace(
        restore=AsyncMock(), resume=AsyncMock(), commit=AsyncMock()
    )
    monkeypatch.setattr(manager, "_transaction", lambda: tx)
    monkeypatch.setattr(manager, "_restore", lambda: restore)

    def set_live():
        read.return_value = native(live=True)
        store.state["pre_install_snapshot"] = {
            "users": [{"user_id": "member", "group_ids": ["system-users"]}]
        }

    return SimpleNamespace(
        manager=manager,
        store=store,
        data=data,
        plan=plan,
        read=read,
        tx=tx,
        restore=restore,
        timer=timer,
        issue=issue,
        now=now,
        set_live=set_live,
    )


@pytest.mark.parametrize(
    ("action", "live", "expected"),
    [
        ("committed", False, "enforced"),
        ("committed", True, "enforced"),
        ("unchanged", True, "enforced"),
        ("unchanged", False, "enforced"),
        ("refused", True, "stale"),
        ("refused", False, "monitor"),
        ("rolled_back", True, "stale"),
        ("rolled_back", False, "monitor"),
        ("unconfirmed", True, "unknown"),
        ("unconfirmed", False, "unknown"),
        ("rollback_failed", True, "unknown"),
        ("rollback_failed", False, "unknown"),
    ],
)
async def test_apply_result_table(rig, action, live, expected):
    """Report each transaction result and retry only recoverable work."""
    if live:
        rig.set_live()

    async def apply(target, **kwargs):
        assert kwargs["was_live"] is live
        assert target["groups"] == {DEFAULT: EMPTY}
        assert kwargs["admin_revocations"] == frozenset()
        assert rig.store.state["pre_install_snapshot"] == {
            "users": [{"user_id": "member", "group_ids": ["system-users"]}]
        }
        if action == "rolled_back":
            _failed(rig)
        return TransactionResult(
            action,
            None if action in ("committed", "unchanged") else "write_failed",
            None,
        )

    rig.tx.apply.side_effect = apply
    status = await rig.manager.run("change")
    assert status["effective"] == expected
    assert rig.store.config["mode"] == (
        "monitor" if expected == "monitor" else "enforce"
    )
    assert bool(status["retry_at"]) is (
        expected == "unknown" or (live and action == "rolled_back")
    )
    if action == "rolled_back" and not live:
        assert rig.store.state == default_state_data()
    await rig.manager.shutdown()


@pytest.mark.parametrize(
    ("trigger", "should_apply"),
    [
        ("auto", False),
        ("retry", False),
        ("startup", True),
        ("change", True),
        ("mode", True),
    ],
)
async def test_retry_gate_depends_on_trigger(rig, trigger, should_apply):
    """Automatic repeats honor the saved interval, explicit attempts bypass it."""
    rig.set_live()
    _failed(rig)
    rig.tx.apply.return_value = TransactionResult("committed", None, None)
    status = await rig.manager.run(trigger)
    assert rig.tx.apply.await_count == int(should_apply)
    assert status["effective"] == ("enforced" if should_apply else "stale")
    if not should_apply:
        assert status["retry_at"] == (NOW + timedelta(minutes=5)).isoformat()
        delay, callback = rig.timer.call_args.args[1:]
        assert delay == timedelta(minutes=5)
        rig.now.return_value = NOW + delay
        await callback(NOW + delay)
        rig.tx.apply.assert_awaited_once()
        assert rig.data["status"]["effective"] == "enforced"
    await rig.manager.shutdown()


def _failed(rig):
    runtime = rig.store.runtime = default_runtime_data()
    runtime["failed"] = {
        "target_fp": fingerprint({DEFAULT: EMPTY}, {"member": [DEFAULT]}),
        "count": 1,
        "next_retry": (NOW + timedelta(minutes=5)).isoformat(),
        "reason": "write_failed",
    }


async def test_new_target_bypasses_backoff_and_shutdown_cancels_retry(rig):
    """A changed plan applies immediately and a canceled callback stays inert."""
    rig.set_live()
    _failed(rig)
    assert (await rig.manager.run("auto"))["effective"] == "stale"
    _, callback = rig.timer.call_args.args[1:]
    cancel = rig.manager._cancel_retry
    rig.plan.return_value["groups"] = [{"group_id": "tessera:other", "policy": EMPTY}]
    rig.tx.apply.return_value = TransactionResult("committed", None, None)
    assert (await rig.manager.run("auto"))["effective"] == "enforced"
    rig.tx.apply.assert_awaited_once()
    await rig.manager.shutdown()
    await callback(NOW + timedelta(minutes=5))
    rig.tx.apply.assert_awaited_once()
    cancel.assert_called_once()


def _open(rig, kind, phase):
    runtime = rig.store.runtime = default_runtime_data()
    runtime["journal"] = {
        "id": "test",
        "kind": kind,
        "phase": phase,
        "origin": "own",
        "requested_mode": "off" if kind == "restore" else "enforce",
        "was_live": True,
        "before": {"groups": {}, "bindings": {}},
        "target": {
            "groups": {} if kind == "restore" else {DEFAULT: EMPTY},
            "bindings": {"member": ["system-users" if kind == "restore" else DEFAULT]},
        },
        "admin_revoked": [],
    }


@pytest.mark.parametrize(
    ("case", "effective", "reason"),
    [
        ("idle", "off", None),
        ("legacy_live", "legacy_live", "mode_mismatch"),
        ("legacy_restore", "restore_pending", "write_failed"),
        ("legacy_conflict", "unknown", "legacy_after_runtime"),
        ("invalid", "unknown", "runtime_invalid"),
        ("unreadable", "unknown", "native_unreadable"),
        ("apply_open", "stale", "interrupted"),
        ("apply_verify", "enforced", None),
        ("restore_open", "restore_pending", "write_failed"),
        ("restore_verify", "off", None),
        ("unvalidated_apply", "stale", "line_unvalidated"),
        ("unvalidated_legacy", "unknown", "line_unvalidated"),
    ],
)
async def test_startup_dispatch(rig, case, effective, reason):
    """Apply the startup table before running ordinary mode reconciliation."""
    if case in (
        "legacy_live",
        "apply_open",
        "apply_verify",
        "restore_open",
        "unvalidated_apply",
    ):
        rig.set_live()
    if case in ("idle", "legacy_live"):
        rig.store.config["mode"] = "off"
    if case in ("legacy_restore", "legacy_conflict", "unvalidated_legacy"):
        rig.store.state["apply_in_progress"] = True
    if case in ("legacy_conflict", "invalid"):
        rig.store.runtime = (
            default_runtime_data() if case == "legacy_conflict" else "invalid"
        )
    if case == "unreadable":
        rig.read.side_effect = RuntimeError
    if case.startswith("unvalidated"):
        rig.manager._line_validated = False
    if case in ("apply_open", "apply_verify"):
        _open(rig, "apply", case.split("_")[1])
    if case in ("restore_open", "restore_verify"):
        _open(rig, "restore", case.split("_")[1])

    async def commit_apply():
        rig.store.runtime = default_runtime_data()
        return TransactionResult("committed", None, None)

    async def rollback(_reason):
        _failed(rig)
        return TransactionResult("rolled_back", "interrupted", None)

    async def commit_restore(*, fresh_start):
        assert fresh_start is False  # a validated line can confirm directly
        rig.store.runtime = default_runtime_data()
        rig.store.config["mode"] = "off"
        return RestoreResult("restored")

    rig.tx.commit.side_effect = commit_apply
    rig.tx.rollback.side_effect = rollback
    rig.tx.apply.return_value = TransactionResult("unchanged", None, None)
    rig.restore.commit.side_effect = commit_restore
    rig.restore.restore.return_value = RestoreResult("unconfirmed", "write_failed")
    rig.restore.resume.return_value = RestoreResult("unconfirmed", "write_failed")

    status = await rig.manager.run("startup")
    assert (status["effective"], status["reason"]) == (effective, reason)
    assert rig.tx.commit.await_count == int(case == "apply_verify")
    assert rig.tx.rollback.await_count == int(case == "apply_open")
    assert rig.tx.apply.await_count == int(case == "apply_verify")
    assert rig.restore.commit.await_count == int(case == "restore_verify")
    assert rig.restore.resume.await_count == int(case == "restore_open")
    if case == "legacy_restore":
        rig.restore.restore.assert_awaited_once_with("enforce", legacy_startup=True)
    else:
        rig.restore.restore.assert_not_awaited()
    await rig.manager.shutdown()


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("reason", ["d9", "snapshot_unconfirmed"])
async def test_block_holds_live_and_first_apply_previews(rig, live, reason):
    """Plan blocks and swallowed snapshot writes leave native auth alone."""
    if live:
        rig.set_live()
    if reason == "d9":
        rig.plan.return_value = _blocked("d9", [])
    else:
        rig.store.snapshot_confirmed = False
    result = await rig.manager.run("startup")
    assert result["effective"] == (
        "stale" if live else "monitor" if reason == "d9" else "unknown"
    )
    assert result["reason"] == ("blocked:d9" if reason == "d9" else reason)
    assert result["retry_at"] == (
        (NOW + timedelta(minutes=5)).isoformat()
        if reason == "snapshot_unconfirmed"
        else None
    )
    assert rig.manager._preview.await_count == int(not live and reason == "d9")
    rig.tx.apply.assert_not_awaited()


@pytest.mark.parametrize(
    "restore_state", ["restored", "pending", "blocked", "unconfirmed", "refused"]
)
async def test_explicit_off_routes_through_restore(rig, restore_state):
    """Requested off becomes effective only after confirmed restore."""
    rig.set_live()
    rig.tx.apply.return_value = TransactionResult("committed", None, None)
    assert (await rig.manager.run("startup"))["effective"] == "enforced"

    async def restore(mode):
        assert mode == "off"
        assert rig.store.config["mode"] == "enforce"
        if restore_state != "refused":
            rig.store.config["mode"] = mode
            rig.data["mode"] = mode
        if restore_state == "restored":
            rig.read.return_value = native()
        return RestoreResult(
            restore_state, None if restore_state == "restored" else "test"
        )

    rig.restore.restore.side_effect = restore
    result = await rig.manager.set_mode("off")
    assert result["effective"] == {
        "restored": "off",
        "refused": "enforced",
    }.get(restore_state, "restore_pending")
    assert controller.mode_applied(result, "off") is (restore_state == "restored")
    await rig.manager.shutdown()


async def test_explicit_enforce_resets_invalid_runtime(rig):
    """Only an explicit request replaces a damaged runtime before apply."""
    rig.store.runtime = "invalid"
    rig.store.config["mode"] = "monitor"
    assert (await rig.manager.run("startup"))["effective"] == "unknown"
    rig.tx.apply.assert_not_awaited()
    rig.tx.apply.return_value = TransactionResult("committed", None, None)
    assert controller.mode_applied(await rig.manager.set_mode("enforce"), "enforce")
    assert rig.store.runtime == default_runtime_data()


async def test_backoff_fingerprint_includes_groups_still_held_by_owner(rig):
    """The retry gate hashes the same retained groups as the transaction."""
    rig.set_live()
    orphan = "tessera:held"
    current = native(live=True)
    owner = UserView("admin", frozenset({"system-admin", orphan}), True, True, False)
    rig.read.return_value = NativeState(
        {**current.groups, orphan: EMPTY}, (owner, current.users[1])
    )
    _failed(rig)
    rig.store.runtime["failed"]["target_fp"] = fingerprint(
        {DEFAULT: EMPTY, orphan: EMPTY}, {"member": [DEFAULT]}
    )
    assert (await rig.manager.run("auto"))["effective"] == "stale"
    rig.tx.apply.assert_not_awaited()
    await rig.manager.shutdown()


async def test_unvalidated_verify_holds_when_group_policies_cannot_be_read(rig):
    """Public recovery bindings alone cannot prove an apply took effect."""
    rig.set_live()
    _open(rig, "apply", "verify")
    rig.manager._line_validated = False
    rig.read.return_value = NativeState({}, native(live=True).users)

    status = await rig.manager.run("startup")
    assert status["effective"] == "stale"
    assert status["reason"] == "line_unvalidated"
    assert rig.store.runtime["journal"]["phase"] == "verify"
    rig.tx.commit.assert_not_awaited()
    rig.tx.rollback.assert_not_awaited()


@pytest.mark.parametrize("runtime", ["missing", "invalid"])
async def test_live_admin_migration_must_confirm_before_planning(
    rig, runtime, monkeypatch
):
    """Unconfirmed provenance never reaches the planner or auth writer."""
    rig.set_live()
    current = native(live=True)
    promoted = UserView(
        "member", frozenset({"system-admin", DEFAULT}), True, False, False
    )
    rig.read.return_value = NativeState(current.groups, (current.users[0], promoted))
    rig.store.runtime = runtime
    save = AsyncMock(return_value=False)
    monkeypatch.setattr(rig.store, "async_save_runtime_confirmed", save)

    result = await (
        rig.manager.run("startup")
        if runtime == "missing"
        else rig.manager.set_mode("enforce")
    )
    assert (result["effective"], result["reason"]) == ("stale", "runtime_unconfirmed")
    save.assert_awaited_once_with(
        {**default_runtime_data(), "admin": {"member": "unclear"}}
    )
    rig.plan.assert_not_awaited()
    rig.tx.apply.assert_not_awaited()
