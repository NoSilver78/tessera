"""Exercise restore through interruptions, foreign edits and HA's public auth API."""

from __future__ import annotations

import random
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from custom_components.tessera.auth_adapter import (
    SUPPORTED_HA_AUTH_VERSION,
    AuthRecoverySnapshot,
    LockoutRisk,
    UnsafeAuthTarget,
    UserGroupSnapshot,
)
from custom_components.tessera.native_writer import NativeWriter
from custom_components.tessera.restore_run import (
    RecoveryWriter,
    RestoreResult,
    RestoreRunner,
    StaleRecoveryBinding,
    restore_target,
)
from custom_components.tessera.runtime_state import (
    Mode,
    decide_startup,
    default_runtime_data,
    validate_runtime_data,
)
from custom_components.tessera.state import default_state_data
from custom_components.tessera.store import TesseraStore, mutation_lock
from custom_components.tessera.transaction import TransactionRunner
from custom_components.tessera.write_plan import NativeState, SetPolicy, UserView
from homeassistant.auth.auth_store import AuthStore
from homeassistant.core import HomeAssistant

_ADMIN = "system-admin"
_USERS = "system-users"
_READ = "system-read-only"
_ROLE = "tessera:role"
_DEFAULT = "tessera:__default__"
_EMPTY = {"entities": {"entity_ids": {}}}
_NOW = datetime(2026, 12, 22, tzinfo=UTC)


def _user(user_id, *groups, owner=False, system=False, active=True):
    return UserView(user_id, frozenset(groups), active, owner, system)


@pytest.mark.parametrize(
    ("current", "recorded", "provenance", "expected"),
    [
        ([_READ], [_USERS], "confirmed", [_READ]),
        ([_ROLE], [_USERS, _ROLE], None, [_USERS]),
        ([_ROLE], [_ADMIN, _READ], "confirmed", [_READ]),
        ([_ADMIN, _ROLE], [_ADMIN], "unclear", [_ADMIN]),
        ([_ADMIN, _ROLE], [_READ], "pending", [_READ]),
        ([_ADMIN, _ROLE], [_READ], "confirmed", [_READ]),
        ([_ADMIN, _ROLE], [_READ], "unclear", [_READ]),
        ([_ADMIN, _ROLE], [_READ], None, [_READ]),
        ([_ADMIN, _ROLE], [_READ], "absent", [_ADMIN, _READ]),
        ([_ADMIN, _ROLE], None, None, []),
        ([_ADMIN, _ROLE], None, "absent", []),
        ([_ADMIN, _ROLE, _READ], [_ADMIN], "confirmed", [_READ]),
        ([_ADMIN, _ROLE, _READ], None, "confirmed", [_READ]),
        ([_READ, _ROLE], None, None, [_READ]),
        ([_ROLE], None, None, []),
        ([_ROLE], [_ROLE], None, []),
        ([_ROLE], [], "absent", []),
        ([_ROLE], [_ADMIN], "absent", [_USERS]),
        ([_ADMIN, _ROLE], [_USERS], "confirmed", [_USERS]),
    ],
)
def test_restore_target_rules(current, recorded, provenance, expected):
    """The target preserves evidence-backed rights and never guesses broad access."""
    native = NativeState(
        {},
        (
            _user("account", *current),
            _user("owner", _ADMIN, _ROLE, owner=True),
            _user("system", _READ, _ROLE, system=True),
        ),
    )
    admin = None if provenance is None else {}
    if provenance not in (None, "absent"):
        admin["account"] = provenance
    bindings = {} if recorded is None else {"account": recorded}
    assert restore_target(native, bindings, admin) == {"account": sorted(expected)}


def test_restore_target_randomized_is_monotone_for_admin_and_idempotent():
    """Detached accounts never change and all managed targets are idempotent."""
    randomizer = random.Random(3861)
    groups = (_USERS, _READ, _ADMIN, _ROLE, _DEFAULT)
    for _ in range(500):
        users = tuple(
            _user(str(index), *randomizer.sample(groups, randomizer.randint(1, 5)))
            for index in range(8)
        )
        recorded = {
            user.user_id: randomizer.sample(groups, randomizer.randint(1, 5))
            for user in users
            if randomizer.choice((False, True))
        }
        admin = {
            user.user_id: randomizer.choice(("pending", "confirmed", "unclear"))
            for user in users
            if randomizer.choice((False, True))
        }
        if randomizer.choice((False, True)):
            admin = None
        target = restore_target(NativeState({}, users), recorded, admin)
        for user in users:
            result = set(target[user.user_id])
            assert _ADMIN not in result or _ADMIN in user.group_ids
            assert not result & {_ROLE, _DEFAULT}
            if not user.group_ids & {_ROLE, _DEFAULT}:
                assert result == user.group_ids
            # Broad access needs evidence: held now, recorded, or covered by a
            # recorded admin membership that HA has since taken away.
            known = recorded.get(user.user_id, [])
            if _USERS in result - user.group_ids:
                assert _USERS in known or (result == {_USERS} and _ADMIN in known)
        restored = tuple(
            replace(user, group_ids=frozenset(target[user.user_id])) for user in users
        )
        assert restore_target(NativeState({}, restored), recorded, admin) == target


class _PowerLoss(BaseException):
    """Stop recovery without allowing exception handlers to continue it."""


def _initial_native():
    return NativeState(
        {_DEFAULT: _EMPTY, _ROLE: _EMPTY},
        (
            _user("owner", _ADMIN, _ROLE, owner=True),
            _user("system", _READ, _ROLE, system=True),
            _user("alice", _ROLE, _ADMIN),
            _user("bob", _ROLE),
        ),
    )


@dataclass
class _Disk:
    native: NativeState = field(default_factory=_initial_native)
    runtime: dict | str = field(
        default_factory=lambda: default_runtime_data()
        | {"admin": {"alice": "confirmed"}}
    )
    state: dict = field(
        default_factory=lambda: {
            "pre_install_snapshot": {
                "users": [
                    {"user_id": "alice", "group_ids": [_READ]},
                    {"user_id": "bob", "group_ids": [_USERS]},
                ]
            },
            "apply_in_progress": False,
        }
    )
    mode: str = "enforce"


class _IO:
    """Track every I/O boundary and the possible delayed auth-store disk states."""

    def __init__(self, disk=None, *, validated=True, crash_at=None, auth_at=0):
        self.disk = _Disk() if disk is None else disk
        self.validated = validated
        self.crash_at = crash_at
        self.auth_at = auth_at
        self.points = []
        self.swallow = None
        self.fail_native = None
        self.missing = set()
        self.before_bind = None
        self.writes = []
        self.reboot()

    def reboot(self):
        """Load a fresh auth view from disk and drop pending auth writes."""
        self.native = deepcopy(self.disk.native)
        self.possible_auth = [deepcopy(self.native)]

    def _point(self, operation, side):
        index = len(self.points)
        self.points.append((operation, side, len(self.possible_auth)))
        if index == self.crash_at:
            self.disk.native = deepcopy(self.possible_auth[self.auth_at])
            raise _PowerLoss

    def _read(self, operation, data):
        self._point(operation, "before")
        value = deepcopy(data)
        self._point(operation, "after")
        return value

    def _write(self, operation, target, value):
        self._point(operation, "before")
        self.writes.append(operation)
        if self.swallow != operation:
            setattr(self.disk, target, deepcopy(value))
            if target == "native":
                self.possible_auth = [deepcopy(self.native)]
        self._point(operation, "after")
        return getattr(self.disk, target) == value

    async def async_load_state(self):
        """Load the recovery snapshot from simulated storage."""
        return self._read("state_read", self.disk.state)

    async def async_load_runtime(self):
        """Load the last durable runtime."""
        return self._read("runtime_read", self.disk.runtime)

    async def async_load_policy(self):
        """Model a policy with an already confirmed T5 provenance marker."""
        return self._read("policy_read", {"staging": {"admin_provenance_ready": True}})

    async def async_save_runtime_confirmed(self, data, *, mark_seen=True):
        """Write and confirm runtime through the journal's different phases."""
        data = validate_runtime_data(data)
        journal = data["journal"]
        operation = "commit" if journal is None else journal["phase"]
        return self._write(operation, "runtime", data)

    async def async_clear_recovery_state_confirmed(self):
        """Clear and confirm the old recovery state."""
        return self._write("clear_state", "state", default_state_data())

    async def persist_mode(self, mode):
        """Write and confirm the requested mode."""
        return self._write("mode", "mode", mode)

    async def read(self):
        """Read the public recovery view."""
        return self._read("recovery_read", NativeState({}, self.native.users))

    async def group_exists(self, group_id):
        """Model existing native groups and a missing lookup."""
        exists = group_id in ({_ADMIN, _READ, _USERS} | self.native.groups.keys())
        return self._read("group_exists", exists and group_id not in self.missing)

    async def bind(self, user_id, expected, group_ids):
        """Reject foreign changes and track every possibly persisted binding."""
        operation = f"bind_{user_id}"
        self._point(operation, "before")
        if self.before_bind is not None:
            self.before_bind(self, user_id)
        users = {user.user_id: user for user in self.native.users}
        user = users.get(user_id)
        if user is None or user.group_ids != expected:
            raise StaleRecoveryBinding
        assert user.group_ids & {_ROLE, _DEFAULT}
        if not user.managed and group_ids != user.group_ids - {_ROLE, _DEFAULT}:
            raise StaleRecoveryBinding
        self.writes.append(operation)
        self.change_user(replace(user, group_ids=group_ids))
        self._point(operation, "after")
        if self.fail_native == operation:
            raise RuntimeError("local injection")

    def change_user(self, user):
        """Apply an in-memory update, which may be saved by HA at any time."""
        users = {item.user_id: item for item in self.native.users}
        users[user.user_id] = user
        self.native = replace(self.native, users=tuple(users.values()))
        self.possible_auth.append(deepcopy(self.native))

    async def execute(self, step):
        """Remove an unheld group and track its possible disk state."""
        assert self.validated
        operation = "remove_group"
        self._point(operation, "before")
        assert all(step.group_id not in user.group_ids for user in self.native.users)
        self.writes.append(operation)
        groups = dict(self.native.groups)
        del groups[step.group_id]
        self.native = replace(self.native, groups=groups)
        self.possible_auth.append(deepcopy(self.native))
        self._point(operation, "after")
        if self.fail_native == operation:
            raise RuntimeError("local injection")

    async def flush_confirmed(self):
        """Confirm the latest auth disk state when the private writer is allowed."""
        assert self.validated
        return self._write("auth", "native", self.native)

    def runner(self):
        """Create a new runner against the same durable state."""
        io = self

        class Writer:
            async def read(self):
                assert io.validated
                return io._read("native_read", io.native)

            execute = io.execute
            flush_confirmed = io.flush_confirmed

        return RestoreRunner(
            self,
            self,
            Writer(),
            line_validated=self.validated,
            persist_mode=self.persist_mode,
            now=lambda: _NOW,
            new_id=lambda: "restore",
        )

    async def startup(self):
        """Use T1's managed view and dispatch the selected restore action."""
        self.reboot()
        decision = decide_startup(
            self.disk.runtime,
            self.disk.state["apply_in_progress"],
            self.disk.mode,
            self.validated,
            {
                "bindings": {
                    user.user_id: sorted(user.group_ids)
                    for user in self.native.users
                    if user.managed
                },
                "groups": dict(self.native.groups) if self.validated else {},
                "existing_user_ids": frozenset(
                    user.user_id for user in self.native.users
                ),
                "enforce_live": any(
                    user.group_ids & {_ROLE, _DEFAULT} for user in self.native.users
                ),
            },
        )
        match decision["action"]:
            case "commit":
                return await self.runner().commit(fresh_start=True)
            case "continue_restore":
                return await self.runner().resume()
            case "none":
                return RestoreResult("restored")
            case "legacy_restore" | "apply" | "hold":
                # A crash before intent is durable requires a fresh off request.
                if isinstance(self.disk.runtime, dict):
                    assert self.disk.runtime["journal"] is None
                return await self.runner().restore("off")
            case _:
                pytest.fail(f"unexpected startup decision {decision}")


def _assert_restored(io):
    assert io.disk.runtime == default_runtime_data()
    assert io.disk.state == default_state_data()
    assert io.disk.mode == "off"
    assert {user.user_id: user.group_ids for user in io.disk.native.users} == {
        "owner": {_ADMIN},
        "system": {_READ},
        "alice": {_READ},
        "bob": {_USERS},
    }
    assert set(io.disk.native.groups) == (set() if io.validated else {_DEFAULT, _ROLE})


@pytest.mark.parametrize("validated", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
async def test_crash_before_and_after_each_io_at_every_reachable_auth_disk_state(
    validated, legacy
):
    """All durable restore intents survive any boundary and auth autosave prefix."""

    def make_io(**kwargs):
        disk = _Disk()
        if legacy:
            disk.runtime = "missing"
            disk.state["apply_in_progress"] = True
        return _IO(disk, validated=validated, **kwargs)

    async def run(io, *, requested):
        result = await (io.runner().restore("off") if requested else io.startup())
        for _ in range(4):
            if result.status == "restored":
                _assert_restored(io)
                return
            assert result == RestoreResult("pending", "restart_required")
            io.disk.native = deepcopy(io.native)
            result = await io.startup()
        pytest.fail("durable restore did not finish in four starts")

    baseline = make_io()
    await run(baseline, requested=True)
    for checkpoint, (_, _, disk_states) in enumerate(baseline.points):
        for auth_at in range(disk_states):
            interrupted = make_io(crash_at=checkpoint, auth_at=auth_at)
            with pytest.raises(_PowerLoss):
                await run(interrupted, requested=True)
            await run(interrupted, requested=False)


@pytest.mark.parametrize(
    ("point", "expected"),
    [
        ("open", RestoreResult("refused", "journal_unconfirmed")),
        ("mode", RestoreResult("unconfirmed", "mode_unconfirmed")),
        ("verify", RestoreResult("unconfirmed", "journal_unconfirmed")),
        ("auth", RestoreResult("unconfirmed", "auth_unconfirmed")),
        ("clear_state", RestoreResult("unconfirmed", "state_unconfirmed")),
        ("commit", RestoreResult("unconfirmed", "commit_unconfirmed")),
    ],
)
async def test_swallowed_writes_preserve_recovery(point, expected):
    """A missing durable write stops at its boundary and allows a safe retry."""
    io = _IO()
    io.swallow = point
    assert await io.runner().restore("off") == expected
    if point in ("open", "mode"):
        assert io.native == _initial_native()
    if point in ("verify", "auth"):
        assert io.disk.state["pre_install_snapshot"] is not None
    if point != "open":
        assert io.disk.runtime["journal"]["kind"] == "restore"
    io.swallow = None
    assert await io.startup() == RestoreResult("restored")
    _assert_restored(io)


@pytest.mark.parametrize(
    "point", ["bind_alice", "bind_bob", "bind_owner", "bind_system", "remove_group"]
)
async def test_native_failure_after_effect_resumes_without_widening_rights(point):
    """A write may take effect before raising, with its remaining intent intact."""
    io = _IO()
    io.fail_native = point
    result = await io.runner().restore("off")
    reason = "auth_unconfirmed" if point == "remove_group" else "write_failed"
    assert result == RestoreResult("unconfirmed", reason)
    if point != "remove_group":
        assert "remove_group" not in io.writes
    assert io.native.users[0].is_owner
    assert io.disk.runtime["journal"] is not None
    io.disk.native = deepcopy(io.native)
    io.fail_native = None
    assert await io.startup() == RestoreResult("restored")
    _assert_restored(io)


async def test_skipped_missing_groups_and_manual_repair():
    """A missing target leaves only its holder pending until an administrator acts."""
    io = _IO()
    io.missing.add(_READ)
    assert await io.runner().restore("off") == RestoreResult(
        "blocked", "missing_group", 2
    )
    assert "bind_bob" in io.writes
    assert "bind_alice" not in io.writes
    assert "bind_system" not in io.writes
    assert io.disk.runtime["journal"]["phase"] == "open"

    # An administrator fixes the affected account through the native user dialog.
    io.change_user(_user("alice", _READ))
    io.missing.clear()
    assert await io.runner().resume() == RestoreResult("restored")
    _assert_restored(io)


@pytest.mark.parametrize("change", ["owner", "delete", "manual", "new", "stale_twice"])
async def test_user_change_between_plan_and_binding(change):
    """Recovery recomputes once and preserves changes made outside Tessera."""
    io = _IO()
    changed = 0

    def edit(io, user_id):
        nonlocal changed
        if user_id != "bob" or (changed and change != "stale_twice"):
            return
        changed += 1
        match change:
            case "owner":
                io.change_user(_user("bob", _ROLE, _READ, owner=True))
            case "delete":
                io.native = replace(
                    io.native,
                    users=tuple(u for u in io.native.users if u.user_id != "bob"),
                )
            case "manual":
                io.change_user(_user("bob", _READ))
            case "new":
                io.change_user(_user("new", _USERS))
            case "stale_twice":
                extra = _DEFAULT if changed == 1 else _READ
                io.change_user(_user("bob", _ROLE, extra))

    io.before_bind = edit
    result = await io.runner().restore("off")
    if change == "stale_twice":
        assert changed == 2
        assert result == RestoreResult("blocked", "stale_binding", 1)
        assert "bind_alice" in io.writes
        io.before_bind = None
        assert await io.runner().resume() == RestoreResult("restored")
    else:
        assert result == RestoreResult("restored")
        users = {user.user_id: user.group_ids for user in io.disk.native.users}
        if change == "delete":
            assert "bob" not in users
        elif change == "new":
            assert users["new"] == {_USERS}
        else:
            assert users["bob"] == {_READ}


@pytest.mark.parametrize("inactive", [False, 0])
async def test_last_active_admin_is_preserved_before_any_write(inactive):
    """An inactive owner and a system-generated admin are no recovery path."""
    disk = _Disk(
        native=NativeState(
            {_ROLE: _EMPTY},
            (
                _user("owner", _ADMIN, owner=True, active=inactive),
                _user("system", _ADMIN, system=True),
                _user("alice", _ADMIN, _ROLE),
            ),
        )
    )
    io = _IO(disk)
    assert await io.runner().restore("off") == RestoreResult(
        "refused", "admin_handover"
    )
    assert io.writes == []


async def test_explicit_mode_replaces_invalid_runtime_and_removes_unknown_admin():
    """Explicit off survives invalid runtime without trusting unexplained grants."""
    io = _IO(_Disk(runtime="invalid"))
    assert await io.runner().restore("off") == RestoreResult("restored")
    _assert_restored(io)


@pytest.mark.parametrize(
    ("legacy_startup", "reason"),
    [(False, "invalid_restore_mode"), (True, "legacy_after_runtime")],
)
async def test_restore_cannot_request_enforce_without_legacy_marker(
    legacy_startup, reason
):
    """A restore must not save enforce without the old apply marker."""
    disk = _Disk(runtime="missing")
    io = _IO(disk)
    assert await io.runner().restore(
        "enforce", legacy_startup=legacy_startup
    ) == RestoreResult("refused", reason)
    assert io.writes == []
    assert io.native == disk.native


async def test_no_snapshot_or_provenance_cannot_justify_admin_or_system_users():
    """Explicit rescue permits removing Tessera even after losing both records."""
    disk = _Disk(runtime="invalid", state=default_state_data())
    io = _IO(disk)
    assert await io.runner().restore("off") == RestoreResult("restored")
    assert io.disk.runtime == default_runtime_data()
    assert {user.user_id: user.group_ids for user in io.disk.native.users} == {
        "owner": {_ADMIN},
        "system": {_READ},
        "alice": set(),
        "bob": set(),
    }


async def test_explicit_off_supersedes_apply_and_removes_unrecorded_promotion():
    """A pending native admin promotion cannot pass as a manual HA promotion."""
    disk = _Disk()
    disk.runtime["admin"] = {}
    disk.runtime["journal"] = {
        "id": "apply",
        "kind": "apply",
        "origin": "own",
        "phase": "open",
        "requested_mode": "enforce",
        "was_live": True,
        "before": {"groups": {}, "bindings": {"alice": [_ROLE]}},
        "target": {"groups": {_ROLE: _EMPTY}, "bindings": {"alice": [_ADMIN, _ROLE]}},
        "admin_revoked": [],
    }
    io = _IO(disk)
    assert await io.runner().restore("off") == RestoreResult("restored")
    _assert_restored(io)


async def test_fresh_commit_handles_unmanaged_holders_hidden_from_startup_view():
    """T1 can choose commit while an owner still references a Tessera group."""
    io = _IO(validated=False)
    io.swallow = "verify"
    assert (await io.runner().restore("off")).status == "unconfirmed"
    io.swallow = None
    io.change_user(_user("owner", _ADMIN, _ROLE, owner=True))
    io.disk.native = deepcopy(io.native)
    assert await io.startup() == RestoreResult("pending", "restart_required")
    assert io.disk.native.users[0].group_ids == {_ADMIN, _ROLE}
    io.disk.native = deepcopy(io.native)
    assert await io.startup() == RestoreResult("restored")
    _assert_restored(io)


async def test_fresh_commit_confirms_mode_even_if_open_target_already_matches():
    """The next two boots honor off even if the first mode save was swallowed."""
    io = _IO(validated=False)
    io.swallow = "mode"
    assert await io.runner().restore("off") == RestoreResult(
        "unconfirmed", "mode_unconfirmed"
    )
    io.swallow = None
    for user in (
        _user("alice", _READ),
        _user("bob", _USERS),
        _user("owner", _ADMIN, owner=True),
        _user("system", _READ, system=True),
    ):
        io.change_user(user)
    io.disk.native = deepcopy(io.native)
    assert io.disk.mode == "enforce"
    assert await io.startup() == RestoreResult("restored")
    _assert_restored(io)
    assert await io.startup() == RestoreResult("restored")


async def test_detached_manual_edit_does_not_keep_startup_in_a_restore_loop():
    """A different durable manual target is accepted without rebinding the user."""
    io = _IO(validated=False)
    assert await io.runner().restore("off") == RestoreResult(
        "pending", "restart_required"
    )
    io.change_user(_user("bob", _READ))
    io.disk.native = deepcopy(io.native)
    io.writes.clear()
    assert await io.startup() == RestoreResult("pending", "restart_required")
    assert await io.startup() == RestoreResult("restored")
    assert "bind_bob" not in io.writes
    assert io.disk.runtime == default_runtime_data()
    assert next(
        user for user in io.disk.native.users if user.user_id == "bob"
    ).group_ids == {_READ}


async def test_reloaded_holder_does_not_inherit_undurable_manual_grants():
    """A discarded in-memory edit may not become the recovered auth baseline."""
    io = _IO(validated=False)
    io.change_user(_user("alice", _USERS))
    assert await io.runner().restore("off") == RestoreResult(
        "pending", "restart_required"
    )
    assert "alice" not in io.disk.runtime["journal"]["target"]["bindings"]
    # Leave auth on the old disk state across this restart.
    assert await io.startup() == RestoreResult("pending", "restart_required")
    io.disk.native = deepcopy(io.native)
    assert await io.startup() == RestoreResult("restored")
    _assert_restored(io)


async def test_explicit_mode_updates_open_restore_before_retrying():
    """Changing intent during recovery is durable before user bindings resume."""
    io = _IO(validated=False)
    io.swallow = "mode"
    assert await io.runner().restore("off") == RestoreResult(
        "unconfirmed", "mode_unconfirmed"
    )
    io.swallow = None
    assert await io.runner().restore("monitor") == RestoreResult(
        "pending", "restart_required"
    )
    assert io.disk.runtime["journal"]["requested_mode"] == "monitor"
    assert io.disk.mode == "monitor"
    assert io.writes[:4] == ["open", "mode", "open", "mode"]
    assert await io.runner().commit(fresh_start=False) == RestoreResult(
        "pending", "restart_required"
    )


class _PublicAuth:
    """A future auth manager exposing only the public recovery contract."""

    def __init__(self, users):
        self.users = users
        self.updates = []
        self.ignore_update = False

    def __getattribute__(self, name):
        if name.startswith("_"):
            raise AssertionError(f"private HA API accessed: {name}")
        return object.__getattribute__(self, name)

    async def async_get_users(self):
        """Return accounts with only public attributes."""
        return list(self.users.values())

    async def async_get_group(self, group_id):
        """Look up one native group via the public API."""
        return SimpleNamespace(id=group_id)

    async def async_update_user(self, user, *, group_ids):
        """Update native group membership."""
        self.updates.append(group_ids)
        if not self.ignore_update:
            user.group_ids = group_ids


def _public_user(user):
    return SimpleNamespace(
        id=user.user_id,
        group_ids=sorted(user.group_ids),
        is_owner=user.is_owner,
        system_generated=user.system_generated,
        is_active=user.is_active,
    )


async def test_future_line_uses_only_public_auth_and_confirms_on_restart():
    """HA 2099.1 needs no private reads or writes for public recovery."""
    io = _IO(validated=False)
    users = {user.user_id: _public_user(user) for user in io.native.users}
    auth = _PublicAuth(users)
    hass = SimpleNamespace(auth=auth, version="2099.1")

    class ForbiddenWriter:
        def __getattribute__(self, name):
            raise AssertionError(f"private writer used: {name}")

    invalidations = []
    users["alice"].invalidate_cache = lambda: invalidations.append("alice")
    runner = RestoreRunner(
        io,
        RecoveryWriter(hass),
        ForbiddenWriter(),
        line_validated=False,
        persist_mode=io.persist_mode,
        now=lambda: _NOW,
        new_id=lambda: "restore",
    )
    assert await runner.restore("off") == RestoreResult("pending", "restart_required")
    assert auth.updates == [[_USERS], [_READ], [_ADMIN], [_READ]]
    assert invalidations == ["alice"]
    assert io.disk.state["pre_install_snapshot"] is not None
    assert await runner.commit(fresh_start=True) == RestoreResult("restored")
    assert io.disk.runtime == default_runtime_data()


async def test_recovery_writer_rejects_stale_binding_lockout_and_failed_readback():
    """Each native update checks live groups, the survivor and the readback."""
    alice = _public_user(_user("alice", _ADMIN, _ROLE))
    owner = _public_user(_user("owner", _ADMIN, owner=True, active=False))
    auth = _PublicAuth({"alice": alice, "owner": owner})
    writer = RecoveryWriter(SimpleNamespace(auth=auth))
    with pytest.raises(UnsafeAuthTarget):
        await writer.bind("alice", frozenset({_ROLE, _ADMIN}), frozenset({_ROLE}))
    with pytest.raises(StaleRecoveryBinding):
        await writer.bind("alice", frozenset({_ROLE}), frozenset({_READ}))
    with pytest.raises(LockoutRisk):
        await writer.bind("alice", frozenset({_ROLE, _ADMIN}), frozenset({_READ}))
    assert auth.updates == []

    owner.is_active = True
    auth.ignore_update = True
    with pytest.raises(StaleRecoveryBinding):
        await writer.bind("alice", frozenset({_ROLE, _ADMIN}), frozenset({_READ}))
    assert alice.group_ids == sorted({_ROLE, _ADMIN})


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Give the real auth store an isolated, temporary config directory."""
    return str(tmp_path)


@pytest.fixture
def hass_storage() -> dict:
    """Let Store read and write real files under the temporary directory."""
    return {}


@pytest.fixture
def isolated_hass(hass: HomeAssistant, tmp_path: Path) -> HomeAssistant:
    """Require the temporary fixture before any real auth write."""
    assert (
        Path(hass.config.config_dir).resolve() == tmp_path.resolve()
    ), "FAIL_TARGET_ISOLATION"
    return hass


@pytest.mark.parametrize("validated", [True, False])
async def test_real_auth_store_roundtrip_restores_original_permissions(
    isolated_hass: HomeAssistant, validated: bool
) -> None:
    """Apply restricts a normal account, and the restore returns the real baseline."""
    hass = isolated_hass
    owner = await hass.auth.async_create_user("owner", group_ids=[_ADMIN])
    user = await hass.auth.async_create_user("reader", group_ids=[_READ])
    ordinary = await hass.auth.async_create_user("normal", group_ids=[_USERS])
    deleted = await hass.auth.async_create_user("deleted", group_ids=[_USERS])
    system = await hass.auth.async_create_system_user("system", group_ids=[_READ])
    assert owner.is_owner
    assert user.permissions.check_entity("light.outside", "read")
    assert not user.permissions.check_entity("light.outside", "control")
    assert ordinary.permissions.check_entity("light.outside", "control")
    store = TesseraStore(hass)
    writer = NativeWriter(hass, ha_version=SUPPORTED_HA_AUTH_VERSION)

    async def persist_mode(mode):
        config = await store.async_load_config()
        config["mode"] = mode
        await store.async_save_config(config)
        return (await TesseraStore(hass).async_load_config())["mode"] == mode

    async with mutation_lock(hass):
        await store.async_set_pre_install_snapshot(
            AuthRecoverySnapshot(
                (
                    UserGroupSnapshot(user.id, (_READ,)),
                    UserGroupSnapshot(ordinary.id, (_USERS,)),
                    UserGroupSnapshot(deleted.id, (_USERS,)),
                )
            )
        )
        await hass.auth.async_remove_user(deleted)
        apply = TransactionRunner(
            store,
            writer,
            ha_version=SUPPORTED_HA_AUTH_VERSION,
            now=lambda: _NOW,
            new_id=lambda: "apply",
        )
        applied = await apply.apply(
            {
                "groups": {_DEFAULT: _EMPTY},
                "bindings": {user.id: [_DEFAULT], ordinary.id: [_DEFAULT]},
            },
            admin_revocations=frozenset(),
            was_live=False,
        )
        assert applied.status == "committed"
        assert not user.permissions.check_entity("light.outside", "read")
        assert not ordinary.permissions.check_entity("light.outside", "control")
        await hass.auth.async_update_user(owner, group_ids=[_ADMIN, _DEFAULT])
        await hass.auth.async_update_user(system, group_ids=[_READ, _DEFAULT])
        recovery = RestoreRunner(
            store,
            RecoveryWriter(hass),
            writer if validated else None,
            line_validated=validated,
            persist_mode=persist_mode,
            now=lambda: _NOW,
            new_id=lambda: "restore",
        )
        result = await recovery.restore("off")
        if not validated:
            assert result == RestoreResult("pending", "restart_required")
            # Emulate HA's scheduled save and then load a new auth store.
            assert await writer.flush_confirmed()
            fresh = AuthStore(hass)
            await fresh.async_load()
            fresh_auth = SimpleNamespace(
                async_get_users=fresh.async_get_users,
                async_get_group=fresh.async_get_group,
            )
            recovery = RestoreRunner(
                store,
                RecoveryWriter(SimpleNamespace(auth=fresh_auth)),
                None,
                line_validated=False,
                persist_mode=persist_mode,
                now=lambda: _NOW,
                new_id=lambda: "other",
            )
            result = await recovery.commit(fresh_start=True)
        assert result == RestoreResult("restored")

    fresh = AuthStore(hass)
    await fresh.async_load()
    assert await fresh.async_get_user(deleted.id) is None
    for account, group in ((owner, _ADMIN), (system, _READ)):
        reloaded = await fresh.async_get_user(account.id)
        assert reloaded is not None
        assert {item.id for item in reloaded.groups} == {group}
    for account, group, can_control in ((user, _READ, False), (ordinary, _USERS, True)):
        reloaded = await fresh.async_get_user(account.id)
        assert reloaded is not None
        for current in (account, reloaded):
            assert {group.id for group in current.groups} == {group}
            assert current.permissions.check_entity("light.outside", "read")
            assert (
                current.permissions.check_entity("light.outside", "control")
                == can_control
            )
    assert (await fresh.async_get_group(_DEFAULT) is None) is validated
    assert await store.async_load_runtime() == default_runtime_data()
    assert await store.async_load_state() == default_state_data()


def test_admin_demoted_in_ha_returns_as_a_regular_user() -> None:
    """A recorded admin who lost it natively keeps the access of a normal user."""
    native = NativeState(
        {},
        (
            UserView("owner", frozenset({"system-admin"}), True, True, False),
            UserView("former", frozenset({"tessera:role"}), True, False, False),
            UserView("unknown", frozenset({"tessera:role"}), True, False, False),
        ),
    )
    once = restore_target(native, {"former": ["system-admin"]}, {})
    assert once == {"former": ["system-users"], "unknown": []}
    assert restore_target(native, once, None) == once


async def test_recovery_writer_never_adds_an_administrator(hass: HomeAssistant) -> None:
    """Recovery may keep or remove system-admin but has no way to grant it."""
    owner = await hass.auth.async_create_user("owner", group_ids=[_ADMIN])
    owner.is_owner = True
    writer = NativeWriter(hass)
    await writer.execute(SetPolicy(_ROLE, _EMPTY))
    member = await hass.auth.async_create_user("member", group_ids=[_ROLE])
    with pytest.raises(UnsafeAuthTarget):
        await RecoveryWriter(hass).bind(
            member.id, frozenset({_ROLE}), frozenset({_ADMIN})
        )
    assert [group.id for group in member.groups] == [_ROLE]


async def test_resume_checks_the_last_admin_before_rebinding_anyone(
    hass: HomeAssistant,
) -> None:
    """A resume that would end without an admin leaves every holder untouched."""
    admin = await hass.auth.async_create_user("admin", group_ids=[_ADMIN])
    await NativeWriter(hass).execute(SetPolicy(_ROLE, _EMPTY))
    member = await hass.auth.async_create_user("member", group_ids=[_ROLE])
    await hass.auth.async_update_user(admin, group_ids=[_ADMIN, _ROLE])
    admin.is_owner = False
    store = TesseraStore(hass)
    runtime = default_runtime_data()
    runtime["journal"] = {
        "id": "restore",
        "kind": "restore",
        "origin": "own",
        "phase": "open",
        "requested_mode": "off",
        "was_live": True,
        "before": {
            "groups": {},
            "bindings": {admin.id: [_ADMIN, _ROLE], member.id: [_ROLE]},
        },
        "target": {
            "groups": {},
            "bindings": {admin.id: [_USERS], member.id: [_USERS]},
        },
        "admin_revoked": [],
    }
    assert await store.async_save_runtime_confirmed(runtime)

    async def persist_mode(_mode: Mode) -> bool:
        return True

    result = await RestoreRunner(
        store,
        RecoveryWriter(hass),
        NativeWriter(hass),
        line_validated=True,
        persist_mode=persist_mode,
        now=lambda: datetime.now(UTC),
        new_id=lambda: "unused",
    ).resume()
    assert (result.status, result.reason) == ("refused", "admin_handover")
    assert {group.id for group in member.groups} == {_ROLE}
    assert {group.id for group in admin.groups} == {_ADMIN, _ROLE}
