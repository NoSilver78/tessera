"""Exercise the apply transaction across native, storage, and restart boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from custom_components.tessera.runtime_state import (
    decide_startup,
    default_runtime_data,
    fingerprint,
)
from custom_components.tessera.transaction import TransactionRunner
from custom_components.tessera.write_plan import (
    Bind,
    NativeState,
    SetPolicy,
    UserView,
    apply_step,
    plan_apply,
    plan_rollback,
)

_VERSION = "2026.12.3"
_NOW = datetime(2026, 12, 22, tzinfo=UTC)
_DEFAULT = "tessera:__default__"
_R = "tessera:r"
_S = "tessera:s"
_OBSOLETE = "tessera:obsolete"
_ADMIN = "system-admin"
_NORMAL = "system-users"
_READ_ONLY = "system-read-only"


def _policy(*entities):
    return {"entities": {"entity_ids": {entity: {"read": True} for entity in entities}}}


def _user(user_id, group, **flags):
    return UserView(user_id, frozenset({group}), True, flags.get("owner", False), False)


def _scenario(was_live):
    native = NativeState(
        {
            _R: _policy("light.shared", "light.prior"),
            _OBSOLETE: _policy("light.retired"),
        },
        (
            _user("owner", _ADMIN, owner=True),
            _user("alice", _R if was_live else _NORMAL),
            _user("bob", _OBSOLETE),
            _user("promote", _R),
            _user("revoke", _ADMIN),
        ),
    )
    target = {
        "groups": {
            _DEFAULT: _policy(),
            _R: _policy("light.shared", "light.extra"),
            _S: _policy("light.goal"),
        },
        "bindings": {
            "alice": [_S],
            "bob": [_R],
            "promote": [_ADMIN, _R],
            "revoke": [_DEFAULT],
        },
    }
    return native, target


def _snapshot(native):
    return {
        "groups": dict(native.groups),
        "bindings": {
            user.user_id: sorted(user.group_ids)
            for user in native.users
            if user.managed
        },
    }


def _fp(snapshot):
    return fingerprint(snapshot["groups"], snapshot["bindings"])


def _assert_no_extra_permissions(native, before):
    """Compare independent effective permissions for all fixture users."""
    universe = {
        "light.shared",
        "light.prior",
        "light.retired",
        "light.extra",
        "light.goal",
        "light.outside",
    }

    def grants(state, user):
        if user.is_owner or _ADMIN in user.group_ids:
            return universe | {"admin"}
        if user.group_ids & {_READ_ONLY, _NORMAL}:
            return universe.copy()
        return {
            entity
            for group_id in user.group_ids
            for entity, leaf in state.groups[group_id]["entities"]["entity_ids"].items()
            if leaf.get("read") is True
        }

    previous_users = {user.user_id: user for user in before.users}
    assert any(
        user.is_active and (user.is_owner or _ADMIN in user.group_ids)
        for user in native.users
    )
    for user in native.users:
        assert grants(native, user) <= grants(before, previous_users[user.user_id])


class Crash(BaseException):
    """Represent power loss without application exception handling."""


class Disk:
    """Track durable journal and native state independently from live auth."""

    def __init__(self, native: NativeState) -> None:
        """Start with durable native state and no outstanding transaction."""
        self.runtime = "missing"
        self.native = native
        self.possible = [native]


class IO:
    """Provide scripted failures and crash points on both sides of each I/O."""

    def __init__(self, disk: Disk) -> None:
        """Load a fresh in-memory native state from the simulated disk."""
        self.disk = disk
        self.native = deepcopy(disk.native)
        self.trace: list[tuple[str, tuple[NativeState, ...]]] = []
        self.crash_at: int | None = None
        self.drop: set[str] = set()
        self.hook: Callable[[str], None] = lambda _label: None
        self.steps: list = []

    def boundary(self, label):
        """Record auth images that HA's delayed store could have persisted."""
        index = len(self.trace)
        self.trace.append((label, tuple(self.disk.possible)))
        if self.crash_at == index:
            raise Crash
        self.hook(label)

    async def async_load_runtime(self):
        """Read only the persisted runtime."""
        self.boundary("load:before")
        value = deepcopy(self.disk.runtime)
        self.boundary("load:after")
        return value

    async def async_save_runtime_confirmed(self, data):
        """Save, optionally swallow a write error, and read back."""
        journal = data["journal"]
        phase = "close" if journal is None else journal["phase"]
        self.boundary(f"save:{phase}:before")
        if phase not in self.drop:
            self.disk.runtime = deepcopy(data)
        self.boundary(f"save:{phase}:written")
        confirmed = await self.async_load_runtime() == data
        self.boundary(f"save:{phase}:after")
        return confirmed

    async def read(self):
        """Take a snapshot of live native state."""
        self.boundary("read:before")
        native = deepcopy(self.native)
        self.boundary("read:after")
        return native

    async def execute(self, step, *, allow_system_users=False):
        """Mutate auth memory and let HA persist any newly reached image."""
        self.boundary("step:before")
        if isinstance(step, Bind) and _NORMAL in step.group_ids:
            assert allow_system_users
        self.native = apply_step(self.native, step)
        self.steps.append(step)
        self.disk.possible.append(self.native)
        self.boundary("step:after")

    async def flush_confirmed(self):
        """Write and confirm auth independently of the journal."""
        self.boundary("flush:before")
        captured = deepcopy(self.native)
        if "auth" not in self.drop:
            self.disk.native = captured
            self.disk.possible = [captured]
        self.boundary("flush:written")
        confirmed = self.disk.native == captured
        self.boundary("flush:after")
        return confirmed


def _runner(io, *, version=_VERSION):
    return TransactionRunner(
        io, io, ha_version=version, now=lambda: _NOW, new_id=lambda: "test-id"
    )


async def _apply(runner, target, was_live):
    return await runner.apply(
        target, admin_revocations=frozenset({"revoke"}), was_live=was_live
    )


async def _recover(disk):
    io = IO(disk)
    disk.possible = [disk.native]
    decision = decide_startup(
        disk.runtime,
        False,
        "enforce",
        True,
        {
            **_snapshot(io.native),
            "existing_user_ids": frozenset(user.user_id for user in io.native.users),
            "enforce_live": True,
        },
    )
    match decision["action"]:
        case "commit":
            assert (await _runner(io).commit()).status == "committed"
        case "rollback_apply":
            assert (await _runner(io).rollback("interrupted")).status == "rolled_back"
        case "apply":
            assert disk.runtime == "missing" or disk.runtime["journal"] is None
        case other:
            pytest.fail(f"unexpected startup action: {other}")
    return io


@pytest.mark.parametrize("was_live", [False, True])
@pytest.mark.parametrize("operation", ["apply", "rollback_open", "rollback_verify"])
async def test_crash_before_and_after_each_io_at_every_possible_auth_disk_image(
    was_live, operation
):
    """Startup recovers independently of which delayed auth image reached disk."""
    prior, target = _scenario(was_live)
    start = Disk(prior)
    resumed_native = None
    if operation.startswith("rollback"):
        io = IO(start)
        io.drop.add("verify" if operation == "rollback_open" else "auth")
        assert (await _apply(_runner(io), target, was_live)).status == "unconfirmed"
        # Resume rollback from live auth after the failed confirmation.
        resumed_native = io.native

    async def run(io):
        runner = _runner(io)
        if operation == "apply":
            return await _apply(runner, target, was_live)
        return await runner.rollback("interrupted")

    def attempt_from_start():
        attempt = IO(deepcopy(start))
        if resumed_native is not None:
            attempt.native = resumed_native
        return attempt

    io = attempt_from_start()
    result = await run(io)
    assert result.status == ("committed" if operation == "apply" else "rolled_back")
    rollback_marked = False
    for index, (label, images) in enumerate(io.trace):
        rollback_marked |= label == "save:open:written"
        for image in images:
            attempt = attempt_from_start()
            disk = attempt.disk
            attempt.crash_at = index
            with pytest.raises(Crash):
                await run(attempt)
            assert attempt.trace[-1][0] == label
            disk.native = image
            recovered = await _recover(disk)
            committed = (
                disk.runtime != "missing"
                and disk.runtime["failed"] is None
                and disk.runtime["last_commit"] is not None
                and disk.runtime["last_commit"]["native_fp"] == _fp(target)
            )
            if not committed:
                _assert_no_extra_permissions(recovered.native, prior)
            if operation == "rollback_verify" and rollback_marked:
                assert disk.runtime["failed"] is not None
            if disk.runtime != "missing":
                assert disk.runtime["journal"] is None
                if disk.runtime["last_commit"] is not None:
                    assert disk.runtime["last_commit"]["native_fp"] == _fp(
                        _snapshot(disk.native)
                    )


@pytest.mark.parametrize("was_live", [False, True])
@pytest.mark.parametrize("side", ["before", "after"])
async def test_exception_in_every_apply_and_rollback_step(was_live, side):
    """A second rollback completes after an exception in any native step."""
    prior, target = _scenario(was_live)
    plan = plan_apply(prior, target, admin_revocations=frozenset({"revoke"}))
    for apply_index in range(len(plan.steps)):
        prior_steps = apply_index + (side == "after")
        intermediate = prior
        for step in plan.steps[:prior_steps]:
            intermediate = apply_step(intermediate, step)
        rollback_plan = plan_rollback(intermediate, _snapshot(prior), was_live=was_live)
        for rollback_index in [None, *range(len(rollback_plan.steps))]:
            io = IO(Disk(prior))
            step_index = 0

            def inject(label, apply_index=apply_index, rollback_index=rollback_index):
                nonlocal step_index
                if label != f"step:{side}":
                    return
                current = step_index
                step_index += 1
                if current == apply_index or (
                    rollback_index is not None
                    and current == apply_index + 1 + rollback_index
                ):
                    raise RuntimeError("sensitive exception text")

            io.hook = inject
            result = await _apply(_runner(io), target, was_live)
            if rollback_index is not None:
                assert result.status == "rollback_failed"
                assert io.disk.runtime["journal"] is not None
                io.hook = lambda _: None
                result = await _runner(io).rollback("interrupted")
            assert result.status == "rolled_back"
            _assert_no_extra_permissions(io.native, prior)
            assert io.disk.runtime["journal"] is None
            assert io.disk.runtime["failed"]["reason"] in {
                "write_failed",
                "interrupted",
            }


@pytest.mark.parametrize(
    ("point", "status", "reason", "phase"),
    [
        ("open", "unconfirmed", "journal_unconfirmed", None),
        ("verify", "unconfirmed", "journal_unconfirmed", "open"),
        ("auth", "unconfirmed", "auth_unconfirmed", "verify"),
        ("close", "unconfirmed", "commit_unconfirmed", "verify"),
    ],
)
async def test_swallowed_apply_write_at_each_storage_point(
    point, status, reason, phase
):
    """Each unconfirmed write leaves the disk state needed for the next start."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    io.drop.add(point)
    result = await _apply(_runner(io), target, True)
    assert (result.status, result.reason) == (status, reason)
    if phase is None:
        assert io.disk.runtime == "missing"
        assert not io.steps
    else:
        assert io.disk.runtime["journal"]["phase"] == phase
        await _recover(io.disk)
        assert io.disk.runtime["journal"] is None


@pytest.mark.parametrize("point", ["open", "auth", "close"])
async def test_swallowed_rollback_write_preserves_recovery(point):
    """Rollback cannot close until its direction and auth image are durable."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    io.drop.add("auth")
    assert (await _apply(_runner(io), target, True)).reason == "auth_unconfirmed"
    io.drop = {point}
    steps = len(io.steps)
    result = await _runner(io).rollback("interrupted")
    assert result.status == "unconfirmed"
    assert io.disk.runtime["journal"]["phase"] == (
        "verify" if point == "open" else "open"
    )
    if point == "open":
        assert len(io.steps) == steps
    io.drop.clear()
    result = await _runner(io).rollback("interrupted")
    assert result.status == "rolled_back"
    assert io.disk.runtime["journal"] is None
    _assert_no_extra_permissions(io.native, prior)


@pytest.mark.parametrize("drop_close", [False, True])
async def test_external_change_during_journal_open_is_not_rebound(drop_close):
    """Aborting before native writes must leave a concurrent revocation intact."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))

    def modify(label):
        if label == "save:open:written":
            io.native = apply_step(
                io.native, Bind("alice", frozenset({_R}), frozenset({_READ_ONLY}))
            )
            io.disk.native = io.native

    io.hook = modify
    if drop_close:
        io.drop.add("close")
    result = await _apply(_runner(io), target, True)
    assert not io.steps
    assert (result.status, result.reason) == (
        ("unconfirmed", "journal_unconfirmed")
        if drop_close
        else ("refused", "native_changed")
    )
    # An unconfirmed cancellation still leaves an Apply journal at startup.
    if drop_close:
        recovered = await _recover(io.disk)
        assert _snapshot(recovered.native)["bindings"]["alice"] == [_READ_ONLY]
        assert io.disk.runtime["journal"] is None
    else:
        assert _snapshot(io.native)["bindings"]["alice"] == [_READ_ONLY]


async def test_external_binding_between_steps_does_not_restore_revoked_role():
    """A stale bind rolls back Tessera while retaining the native restriction."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    external_edit = Bind("alice", frozenset({_R}), frozenset({_READ_ONLY}))

    def modify(label):
        if label == "step:after" and len(io.steps) == 1:
            io.native = apply_step(io.native, external_edit)

    io.hook = modify
    result = await _apply(_runner(io), target, True)
    assert (result.status, result.reason) == ("rolled_back", "stale_binding")
    assert _snapshot(io.native)["bindings"]["alice"] == [_READ_ONLY]
    assert io.disk.native == io.native
    _assert_no_extra_permissions(io.native, apply_step(prior, external_edit))


async def test_rollback_does_not_restore_read_only_revoked_in_ha():
    """A durable rollback must honor a read-only membership removed in HA."""
    prior, target = _scenario(True)
    prior = apply_step(
        prior, Bind("alice", frozenset({_R}), frozenset({_R, _READ_ONLY}))
    )
    target["bindings"]["alice"] = [_READ_ONLY, _S]
    io = IO(Disk(prior))
    external_edit = Bind("alice", frozenset({_R, _READ_ONLY}), frozenset({_R}))

    def modify(label):
        if label == "step:after" and len(io.steps) == 1:
            io.native = apply_step(io.native, external_edit)

    io.hook = modify
    result = await _apply(_runner(io), target, True)
    assert (result.status, result.reason) == ("rolled_back", "stale_binding")
    assert _snapshot(io.disk.native)["bindings"]["alice"] == [_DEFAULT]
    _assert_no_extra_permissions(io.disk.native, apply_step(prior, external_edit))


async def test_last_write_without_effect_is_rolled_back():
    """A missing last policy mutation cannot become a verified apply."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    plan = plan_apply(prior, target, admin_revocations=frozenset({"revoke"}))

    def miss_last_write(label):
        if label == "step:after" and len(io.steps) == len(plan.steps):
            io.native = io.disk.possible[-2]

    io.hook = miss_last_write
    result = await _apply(_runner(io), target, True)

    assert (result.status, result.reason) == ("rolled_back", "native_mismatch")
    assert not any(label == "save:verify:before" for label, _ in io.trace)
    assert io.disk.runtime["journal"] is None
    assert io.disk.runtime["failed"]["target_fp"] == _fp(target)
    _assert_no_extra_permissions(io.disk.native, prior)


async def test_change_during_verify_cannot_be_committed_as_the_old_target():
    """A fresh auth save must actually correspond to the verified apply target."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))

    def modify(label):
        if label == "save:verify:after":
            io.native = apply_step(io.native, SetPolicy(_S, _policy()))

    io.hook = modify
    result = await _apply(_runner(io), target, True)
    assert (result.status, result.reason) == ("unconfirmed", "auth_unconfirmed")
    assert io.disk.runtime["journal"]["phase"] == "verify"
    assert not any(label == "flush:before" for label, _ in io.trace)
    assert (await _runner(io).commit()).status == "refused"


async def test_open_journal_cannot_be_committed_even_if_native_matches():
    """An open journal stays available for rollback after a lost verify write."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    io.drop.add("verify")
    runner = _runner(io)
    assert (await _apply(runner, target, True)).status == "unconfirmed"
    assert _fp(_snapshot(io.native)) == _fp(target)
    assert io.disk.runtime["journal"]["phase"] == "open"

    result = await runner.commit()

    assert (result.status, result.reason) == ("refused", "not_verifiable")
    assert io.disk.runtime["journal"]["phase"] == "open"
    assert io.disk.runtime["last_commit"] is None
    assert not any(label == "flush:before" for label, _ in io.trace)


async def test_kept_group_is_neutralised_in_confirmed_target():
    """An obsolete group with an unmanaged holder remains present and empty."""
    prior, target = _scenario(True)
    owner = replace(prior.users[0], group_ids=frozenset({_ADMIN, _OBSOLETE}))
    io = IO(Disk(replace(prior, users=(owner, *prior.users[1:]))))
    result = await _apply(_runner(io), target, True)
    assert result.status == "committed"
    assert io.native.groups[_OBSOLETE] == _policy()
    assert _OBSOLETE not in target["groups"]
    assert result.target_fp == _fp(_snapshot(io.native))


async def test_shared_role_cannot_extend_unmanaged_system_user_permissions():
    """A system account outside the plan must not inherit new Tessera grants."""
    prior, target = _scenario(True)
    generated = replace(_user("generated", _R), system_generated=True)
    io = IO(Disk(replace(prior, users=(*prior.users, generated))))

    result = await _apply(_runner(io), target, True)

    assert (result.status, result.reason) == ("refused", "unmanaged_policy_expansion")
    assert io.disk.runtime == "missing"
    assert not io.steps


async def test_completed_admin_revocation_survives_rollback():
    """Recovery undoes a new promotion and leaves a completed revocation in force."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))

    def fail_after_revocation(label):
        if label == "step:after" and isinstance(step := io.steps[-1], Bind):
            if step.user_id == "revoke":
                raise RuntimeError("interrupted after revocation")

    io.hook = fail_after_revocation
    result = await _apply(_runner(io), target, True)

    assert result.status == "rolled_back"
    bindings = _snapshot(io.disk.native)["bindings"]
    assert _ADMIN not in bindings["revoke"]
    assert _ADMIN not in bindings["promote"]
    assert io.disk.runtime["journal"] is None


async def test_refusals_do_not_write():
    """Runtime, pending journal, version, and planner vetoes fail closed."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    assert (await _apply(_runner(io, version="2099.1"), target, True)).reason == (
        "unsupported_version"
    )
    assert (await _runner(io).commit()).reason == "not_verifiable"
    assert (await _runner(io).rollback("interrupted")).reason == "no_apply_journal"
    assert (
        await _apply(_runner(io), {**target, "bindings": {}}, True)
    ).reason == "incomplete_target"
    io.disk.runtime = "invalid"
    assert (await _apply(_runner(io), target, True)).reason == "runtime_invalid"
    assert not any(label.startswith(("step:", "save:")) for label, _ in io.trace)
    io.disk.runtime = "missing"
    io.drop.add("verify")
    await _apply(_runner(io), target, True)
    assert (await _apply(_runner(io), target, True)).reason == "journal_open"


@pytest.mark.parametrize(
    "policy",
    [
        {"entities": True},
        {"entities": {"entity_ids": {"light.a": True}}},
        {"entities": {"entity_ids": {}}, "domains": {"light": True}},
        {"entities": {"entity_ids": {"light.a": {"read": False}}}},
    ],
)
async def test_apply_refuses_invalid_policy_before_any_write(policy):
    """Validate the entire journal target before any valid step can write."""
    prior, target = _scenario(True)
    target["groups"]["tessera:invalid"] = policy
    io = IO(Disk(prior))

    result = await _apply(_runner(io), target, True)

    assert result.status == "refused"
    assert not any(label.startswith(("step:", "save:")) for label, _ in io.trace)
    assert io.native == io.disk.native == prior


async def test_rollback_waits_for_an_independent_admin_after_external_demotion():
    """Recovery keeps access for the only remaining administrator."""
    prior = NativeState(
        {_DEFAULT: _policy()},
        (_user("original", _ADMIN), _user("successor", _NORMAL)),
    )
    target = {
        "groups": {_DEFAULT: _policy()},
        "bindings": {"original": [_ADMIN], "successor": [_ADMIN, _DEFAULT]},
    }
    io = IO(Disk(prior))
    runner = _runner(io)
    io.drop = {"auth"}
    result = await runner.apply(target, admin_revocations=frozenset(), was_live=False)
    assert (result.status, result.reason) == ("unconfirmed", "auth_unconfirmed")
    io.drop.clear()
    _, successor = io.native.users
    io.native = replace(io.native, users=(_user("original", _READ_ONLY), successor))
    steps = list(io.steps)

    result = await runner.rollback("interrupted")

    assert (result.status, result.reason) == ("rollback_failed", "admin_handover")
    assert io.steps == steps
    assert io.disk.runtime["journal"]["phase"] == "verify"
    assert _ADMIN in successor.group_ids

    io.native = replace(io.native, users=(*io.native.users, _user("rescue", _ADMIN)))
    assert (await runner.rollback("interrupted")).status == "rolled_back"
    assert io.disk.runtime["journal"] is None
    assert _snapshot(io.disk.native)["bindings"] == {
        "original": [_READ_ONLY],
        "successor": [_NORMAL],
        "rescue": [_ADMIN],
    }


async def test_retry_backoff_preserves_admin_metadata_and_resets_for_new_target():
    """Same-plan failures back off to an hour and never persist exception text."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    io.disk.runtime = default_runtime_data()
    io.disk.runtime["admin"] = {"revoke": "confirmed"}

    def fail_apply(label):
        if label == "step:before":
            io.hook = lambda _: None
            raise RuntimeError("exception text")

    for count, minutes in enumerate((5, 10, 20, 40, 60, 60), start=1):
        io.hook = fail_apply
        result = await _apply(_runner(io), target, True)
        assert result.status == "rolled_back"
        assert io.disk.runtime["failed"] == {
            "target_fp": _fp(target),
            "count": count,
            "next_retry": (_NOW + timedelta(minutes=minutes)).isoformat(),
            "reason": "write_failed",
        }
        assert io.disk.runtime["admin"] == {"revoke": "confirmed"}

    target["groups"][_S] = _policy("light.next")
    io.drop.add("verify")
    assert (await _apply(_runner(io), target, True)).status == "unconfirmed"
    assert (await _runner(io).rollback("exception text")).status == "rolled_back"
    assert io.disk.runtime["failed"]["count"] == 1
    assert io.disk.runtime["failed"]["target_fp"] == _fp(target)
    assert io.disk.runtime["failed"]["reason"] == "interrupted"


async def test_matching_state_is_confirmed_again_if_a_failure_is_pending():
    """A no-op apply must clear persisted failure metadata through confirmation."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    runner = _runner(io)
    assert (await _apply(runner, target, True)).status == "committed"
    changed = deepcopy(target)
    changed["groups"][_S] = _policy("light.next")

    def fail_before_write(label):
        if label == "step:before":
            io.hook = lambda _: None
            raise RuntimeError("local test failure")

    io.hook = fail_before_write
    assert (await _apply(runner, changed, True)).status == "rolled_back"
    assert io.disk.runtime["failed"]["target_fp"] == _fp(changed)
    assert io.disk.runtime["last_commit"]["native_fp"] == _fp(target)
    step_count = len(io.steps)
    io.trace.clear()

    result = await _apply(runner, target, True)

    assert result.status == "committed"
    assert len(io.steps) == step_count
    assert any(label == "flush:before" for label, _ in io.trace)
    assert io.disk.runtime["journal"] is None
    assert io.disk.runtime["failed"] is None


async def test_noop_apply_detects_native_change_after_planning_snapshot():
    """A concurrent policy revocation may invalidate an otherwise no-op apply."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    runner = _runner(io)
    assert (await _apply(runner, target, True)).status == "committed"
    io.trace.clear()

    def revoke_access():
        io.native = apply_step(io.native, SetPolicy(_S, _policy()))

    def schedule_edit(label):
        if label == "read:after":
            io.hook = lambda _: None
            asyncio.get_running_loop().call_soon(revoke_access)

    io.hook = schedule_edit
    result = await _apply(runner, target, True)

    assert (result.status, result.reason) == ("refused", "native_changed")
    assert io.native.groups[_S] == _policy()
    assert not any(label.startswith(("step:", "save:")) for label, _ in io.trace)


@pytest.mark.parametrize("drop_cleanup", [False, True])
async def test_unchanged_apply_confirms_only_admin_cleanup(drop_cleanup):
    """Deleted and demoted users are cleaned without writing native auth."""
    prior, target = _scenario(True)
    io = IO(Disk(prior))
    runner = _runner(io)
    assert (await _apply(runner, target, True)).status == "committed"
    io.disk.runtime["admin"].update(
        {"deleted": "confirmed", "revoke": "confirmed", "alice": "unclear"}
    )
    io.trace.clear()
    if drop_cleanup:
        io.drop.add("close")
    result = await _apply(runner, target, True)
    assert (result.status, result.reason) == (
        ("unconfirmed", "runtime_unconfirmed") if drop_cleanup else ("unchanged", None)
    )
    assert [label for label, _ in io.trace if label.startswith("save:")] == [
        "save:close:before",
        "save:close:written",
        "save:close:after",
    ]
    assert not any(label.startswith(("step:", "flush:")) for label, _ in io.trace)
    assert io.disk.runtime["admin"] == (
        {
            "promote": "confirmed",
            "deleted": "confirmed",
            "revoke": "confirmed",
            "alice": "unclear",
        }
        if drop_cleanup
        else {"promote": "confirmed"}
    )


async def test_admin_promoted_in_ha_during_open_journal_survives_recovery():
    """An independent HA group replacement supersedes a pending Tessera bind."""
    prior, target = _scenario(True)
    disk = Disk(prior)
    io = IO(disk)

    def crash_with_native_promotion(label):
        if label == "save:open:written":
            assert disk.runtime["admin"] == {"promote": "pending"}
            disk.native = replace(
                prior,
                users=tuple(
                    _user("promote", _ADMIN) if user.user_id == "promote" else user
                    for user in prior.users
                ),
            )
            raise Crash

    io.hook = crash_with_native_promotion
    with pytest.raises(Crash):
        await _apply(_runner(io), target, True)
    reloaded = IO(disk)
    assert (await _runner(reloaded).rollback("interrupted")).status == "rolled_back"
    assert _snapshot(disk.native)["bindings"]["promote"] == [_ADMIN]
    assert disk.runtime["admin"] == {"promote": "pending"}
