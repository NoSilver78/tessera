"""Run and recover journaled native auth changes under the caller's mutation lock."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol, runtime_checkable

from .auth_adapter import (
    GROUP_ID_ADMIN,
    GROUP_ID_READ_ONLY,
    GROUP_ID_USER,
    TESSERA_GROUP_PREFIX,
    UnsupportedAuthVersion,
    _assert_supported_auth_version,
)
from .native_writer import StaleBinding, _same_state
from .runtime_state import (
    AdminStatus,
    Journal,
    RuntimeData,
    Snapshot,
    default_runtime_data,
    fingerprint,
    validate_runtime_data,
)
from .write_plan import (
    NativeState,
    PlanRefused,
    Step,
    WritePlan,
    _grants,
    apply_step,
    plan_apply,
    plan_rollback,
    rollback_target,
)

type Status = Literal[
    "committed", "unchanged", "refused", "rolled_back", "rollback_failed", "unconfirmed"
]
type Failure = Literal[
    "stale_binding",
    "unsupported_version",
    "write_failed",
    "native_mismatch",
    "interrupted",
]
_FAILURES = frozenset(
    {
        "stale_binding",
        "unsupported_version",
        "write_failed",
        "native_mismatch",
        "interrupted",
    }
)


@dataclass(frozen=True)
class TransactionResult:
    """Outcome of a native operation and the fingerprint of the attempted target."""

    status: Status
    reason: str | None
    target_fp: str | None


class RuntimeStore(Protocol):
    """Runtime storage operations available to the transaction runner."""

    async def async_load_runtime(self) -> RuntimeData | Literal["missing", "invalid"]:
        """Read the persisted runtime."""
        ...

    async def async_save_runtime_confirmed(self, data: RuntimeData) -> bool:
        """Save and confirm the runtime."""
        ...


class TransactionWriter(Protocol):
    """Native operations available to the transaction runner."""

    async def read(self) -> NativeState:
        """Read a snapshot of native state."""
        ...

    async def execute(self, step: Step, *, allow_system_users: bool = False) -> None:
        """Execute one native mutation."""
        ...

    async def flush_confirmed(self) -> bool:
        """Save and confirm native state."""
        ...


@runtime_checkable
class CheckingWriter(TransactionWriter, Protocol):
    """A writer that can check current state without making another snapshot."""

    async def matches(self, expected: NativeState) -> bool:
        """Check all current Tessera policies and native account flags."""
        ...


class TransactionRunner:
    """Execute an apply or recover the apply currently recorded on disk."""

    def __init__(
        self,
        store: RuntimeStore,
        writer: TransactionWriter,
        *,
        ha_version: str,
        now: Callable[[], datetime],
        new_id: Callable[[], str],
    ) -> None:
        """Inject the storage, writer, and inputs for durable metadata."""
        self._store = store
        self._writer: TransactionWriter = writer
        self._matches = (
            writer.matches
            if isinstance(writer, CheckingWriter)
            else self._matches_snapshot
        )
        self._ha_version = ha_version
        self._now = now
        self._new_id = new_id

    async def apply(
        self,
        target: Snapshot,
        *,
        admin_revocations: frozenset[str],
        was_live: bool,
        snapshot_native: NativeState | None = None,
    ) -> TransactionResult:
        """Plan, execute, and confirm an apply."""
        runtime = await self._load()
        if runtime == "invalid":
            return TransactionResult("refused", "runtime_invalid", None)
        if runtime["journal"] is not None:
            return TransactionResult("refused", "journal_open", None)

        target_fp: str | None = None
        try:
            _assert_supported_auth_version(self._ha_version)
            target_fp = _fingerprint(target)
            await asyncio.sleep(0)
            native = await self._writer.read()
            if snapshot_native is not None and not _same_state(native, snapshot_native):
                return TransactionResult("refused", "native_changed", target_fp)
            await asyncio.sleep(0)
            target, plan = _prepare_apply(native, target, admin_revocations)
            target_fp = _fingerprint(target)
            if _expands_system_user_policy(native, target):
                return TransactionResult(
                    "refused", "unmanaged_policy_expansion", target_fp
                )
            before = _snapshot(native)
            admin = _apply_admin(runtime, before, target)
            last_commit = runtime["last_commit"]
            if (
                not plan.steps
                and last_commit is not None
                and last_commit["native_fp"] == target_fp == _fingerprint(before)
                and runtime["failed"] is None
            ):
                if not await self._matches(native):
                    return TransactionResult("refused", "native_changed", target_fp)
                if admin != runtime["admin"] and not await self._save(
                    {**runtime, "admin": admin}
                ):
                    return TransactionResult(
                        "unconfirmed", "runtime_unconfirmed", target_fp
                    )
                return TransactionResult("unchanged", None, target_fp)

            journal: Journal = {
                "id": self._new_id(),
                "kind": "apply",
                "origin": "own",
                "phase": "open",
                "requested_mode": "enforce",
                "was_live": was_live,
                "before": before,
                "target": target,
                "admin_revoked": [
                    user_id
                    for user_id, groups in before["bindings"].items()
                    if GROUP_ID_ADMIN in groups
                    and GROUP_ID_ADMIN not in target["bindings"][user_id]
                ],
            }
            await asyncio.sleep(0)
            opened = validate_runtime_data(
                {**runtime, "journal": journal, "admin": admin}
            )
        except PlanRefused as err:
            return TransactionResult("refused", err.reason, target_fp)
        except Exception as err:
            return TransactionResult("refused", _failure(err), target_fp)

        await asyncio.sleep(0)
        if not await self._save(opened):
            return TransactionResult("unconfirmed", "journal_unconfirmed", target_fp)

        try:
            await asyncio.sleep(0)
            unchanged = await self._matches(native)
        except Exception:
            return TransactionResult("unconfirmed", "native_unreadable", target_fp)
        if not unchanged:
            if await self._save(runtime):
                return TransactionResult("refused", "native_changed", target_fp)
            return TransactionResult("unconfirmed", "journal_unconfirmed", target_fp)

        try:
            expected = await self._execute(native, plan, allow_system_users=False)
            expected_fp = _fingerprint(_snapshot(expected))
            await asyncio.sleep(0)
            matches = await self._matches(expected)
        except Exception as err:
            return await self.rollback(_failure(err))
        # A match includes every input of the managed snapshot fingerprint.
        if not matches or expected_fp != target_fp:
            return await self.rollback("native_mismatch")

        verifying: RuntimeData = {**opened, "journal": {**journal, "phase": "verify"}}
        if not await self._save(verifying):
            return TransactionResult("unconfirmed", "journal_unconfirmed", target_fp)
        return await self._finish_apply(verifying, journal, expected, target_fp)

    async def rollback(self, reason: str) -> TransactionResult:
        """Recover the previous enforce state and retain retry metadata."""
        runtime = await self._load()
        journal = None if runtime == "invalid" else runtime["journal"]
        if runtime == "invalid" or journal is None or journal["kind"] != "apply":
            return TransactionResult("refused", "no_apply_journal", None)
        target_fp = _fingerprint(journal["target"])
        try:
            _assert_supported_auth_version(self._ha_version)
            native = await self._writer.read()
            before = _restrict_unexpected_bindings(native, journal)
            plan = plan_rollback(native, before, was_live=journal["was_live"])
            if plan.kept_groups:
                before = deepcopy(before)
                _add_empty_groups(before, plan.kept_groups)
                plan = plan_rollback(native, before, was_live=journal["was_live"])

            # Once rollback can write, a restart must keep rolling back even
            # when HA's last disk write still contains the original apply target.
            if journal["phase"] != "open" or before != journal["before"]:
                journal = {**journal, "phase": "open", "before": before}
                runtime = {**runtime, "journal": journal}
                if not await self._save(runtime):
                    return TransactionResult(
                        "unconfirmed", "journal_unconfirmed", target_fp
                    )

            expected = await self._execute(
                native, plan, allow_system_users=not journal["was_live"]
            )
            if not await self._matches(expected):
                return TransactionResult(
                    "rollback_failed", "native_mismatch", target_fp
                )
            if not await self._confirm_auth(expected):
                return TransactionResult("unconfirmed", "auth_unconfirmed", target_fp)

            previous = runtime["failed"]
            count = (
                previous["count"] + 1
                if previous is not None and previous["target_fp"] == target_fp
                else 1
            )
            now = self._now().astimezone(UTC)
            delay = min(5 * 2 ** min(count - 1, 4), 60)
            failure_reason = reason if reason in _FAILURES else "interrupted"
            failed: RuntimeData = {
                **runtime,
                "admin": _remaining_admin(runtime, _snapshot(expected)),
                "failed": {
                    "target_fp": target_fp,
                    "count": count,
                    "next_retry": (now + timedelta(minutes=delay)).isoformat(),
                    "reason": failure_reason,
                },
            }
            closed = self._closed(
                failed, journal, _fingerprint(_snapshot(expected)), now
            )
        except PlanRefused as err:
            return TransactionResult("rollback_failed", err.reason, target_fp)
        except Exception as err:
            return TransactionResult("rollback_failed", _failure(err), target_fp)

        if not await self._save(closed):
            return TransactionResult("unconfirmed", "commit_unconfirmed", target_fp)
        return TransactionResult("rolled_back", failure_reason, target_fp)

    async def commit(self) -> TransactionResult:
        """Complete a verifiable apply without repeating its write steps."""
        runtime = await self._load()
        journal = None if runtime == "invalid" else runtime["journal"]
        if (
            runtime == "invalid"
            or journal is None
            or journal["kind"] != "apply"
            or journal["phase"] != "verify"
        ):
            return TransactionResult("refused", "not_verifiable", None)
        target_fp = _fingerprint(journal["target"])
        try:
            current = await self._writer.read()
            if _fingerprint(_snapshot(current)) != target_fp:
                return TransactionResult("refused", "not_verifiable", target_fp)
        except Exception:
            return TransactionResult("refused", "not_verifiable", target_fp)
        return await self._finish_apply(runtime, journal, current, target_fp)

    async def _finish_apply(
        self,
        runtime: RuntimeData,
        journal: Journal,
        current: NativeState,
        target_fp: str,
    ) -> TransactionResult:
        try:
            if not await self._confirm_auth(current):
                return TransactionResult("unconfirmed", "auth_unconfirmed", target_fp)
            admin: dict[str, AdminStatus] = {
                user_id: (
                    "confirmed"
                    if status == "pending"
                    and GROUP_ID_ADMIN not in journal["before"]["bindings"][user_id]
                    else status
                )
                for user_id, status in _remaining_admin(
                    runtime, _snapshot(current)
                ).items()
            }
            closed = self._closed(
                {**runtime, "failed": None, "admin": admin},
                journal,
                target_fp,
                self._now(),
            )
        except Exception:
            return TransactionResult("unconfirmed", "auth_unconfirmed", target_fp)
        if not await self._save(closed):
            return TransactionResult("unconfirmed", "commit_unconfirmed", target_fp)
        return TransactionResult("committed", None, target_fp)

    async def _execute(
        self, native: NativeState, plan: WritePlan, *, allow_system_users: bool
    ) -> NativeState:
        for step in plan.steps:
            # Auth may change while this task yields, so check the live state
            # before applying the next simulated and native steps.
            await asyncio.sleep(0)
            if not await self._matches(native):
                raise StaleBinding("native state changed between steps")
            native = apply_step(native, step)
            await self._writer.execute(step, allow_system_users=allow_system_users)
        return native

    async def _matches_snapshot(self, expected: NativeState) -> bool:
        return _same_state(await self._writer.read(), expected)

    async def _confirm_auth(self, expected: NativeState) -> bool:
        # Journal I/O and the auth save both yield to other HA operations.
        await asyncio.sleep(0)
        if not await self._matches(expected):
            return False
        return await self._writer.flush_confirmed() and await self._matches(expected)

    async def _load(self) -> RuntimeData | Literal["invalid"]:
        try:
            runtime = await self._store.async_load_runtime()
        except Exception:
            return "invalid"
        return default_runtime_data() if runtime == "missing" else runtime

    async def _save(self, runtime: RuntimeData) -> bool:
        try:
            return await self._store.async_save_runtime_confirmed(runtime)
        except Exception:
            return False

    def _closed(
        self, runtime: RuntimeData, journal: Journal, native_fp: str, now: datetime
    ) -> RuntimeData:
        return {
            **runtime,
            "journal": None,
            "last_commit": {
                "id": journal["id"],
                "native_fp": native_fp,
                "at": now.astimezone(UTC).isoformat(),
                "ha_version": self._ha_version,
            },
        }


def apply_target_fingerprint(
    native: NativeState,
    target: Snapshot,
    *,
    admin_revocations: frozenset[str] = frozenset(),
) -> str:
    """Fingerprint the same target as apply, including retained groups."""
    try:
        prepared, _ = _prepare_apply(native, target, admin_revocations)
    except PlanRefused:
        return _fingerprint(target)
    return _fingerprint(prepared)


def _apply_admin(
    runtime: RuntimeData, before: Snapshot, target: Snapshot
) -> dict[str, AdminStatus]:
    admin: dict[str, AdminStatus] = {}
    for user_id, groups in before["bindings"].items():
        was_admin = GROUP_ID_ADMIN in groups
        will_be_admin = GROUP_ID_ADMIN in target["bindings"][user_id]
        previous = runtime["admin"].get(user_id)
        if will_be_admin and not was_admin:
            admin[user_id] = "pending"
        elif was_admin and previous is not None:
            admin[user_id] = previous
    return admin


def _remaining_admin(runtime: RuntimeData, native: Snapshot) -> dict[str, AdminStatus]:
    return {
        user_id: status
        for user_id, status in runtime["admin"].items()
        if GROUP_ID_ADMIN in native["bindings"].get(user_id, ())
    }


def _prepare_apply(
    native: NativeState, target: Snapshot, admin_revocations: frozenset[str]
) -> tuple[Snapshot, WritePlan]:
    target = deepcopy(target)
    plan = plan_apply(native, target, admin_revocations=admin_revocations)
    if plan.kept_groups:
        _add_empty_groups(target, plan.kept_groups)
        plan = plan_apply(native, target, admin_revocations=admin_revocations)
    return target, plan


def _snapshot(native: NativeState) -> Snapshot:
    return {
        "groups": dict(native.groups),
        "bindings": {
            user.user_id: sorted(user.group_ids)
            for user in native.users
            if user.managed
        },
    }


def _fingerprint(snapshot: Snapshot) -> str:
    return fingerprint(snapshot["groups"], snapshot["bindings"])


def _add_empty_groups(snapshot: Snapshot, group_ids: tuple[str, ...]) -> None:
    for group_id in group_ids:
        snapshot["groups"][group_id] = {"entities": {"entity_ids": {}}}


def _expands_system_user_policy(native: NativeState, target: Snapshot) -> bool:
    # These accounts have no target binding. A shared group's new grants
    # would affect them even though the binding plan never mentions them.
    return any(
        (_grants(target["groups"][group_id]) or set())
        - (_grants(native.groups[group_id]) or set())
        for user in native.users
        if user.system_generated and not user.is_owner
        for group_id in user.group_ids & target["groups"].keys() & native.groups.keys()
    )


def _restrict_unexpected_bindings(native: NativeState, journal: Journal) -> Snapshot:
    before = journal["before"]
    target = journal["target"]
    # Each Bind is atomic. Derive the membership produced by rollback from
    # either endpoint so a restarted rollback recognises its own earlier work.
    known = [before, target]
    for endpoint in (before, target):
        endpoint_users = tuple(
            replace(
                user,
                group_ids=frozenset(
                    endpoint["bindings"].get(user.user_id, sorted(user.group_ids))
                ),
            )
            for user in native.users
        )
        known.append(
            rollback_target(
                replace(native, users=endpoint_users),
                before,
                was_live=journal["was_live"],
            )
        )

    bindings = dict(before["bindings"])
    for user in native.users:
        recorded = bindings.get(user.user_id)
        if not user.managed or recorded is None:
            continue
        # Apply never changes HA's read-only membership. If it differs now,
        # preserve the current native decision across this rollback.
        read_only = user.group_ids & {GROUP_ID_READ_ONLY}
        if any(
            user.group_ids == set(snapshot["bindings"].get(user.user_id, ()))
            for snapshot in known
        ):
            bindings[user.user_id] = sorted(
                (set(recorded) - {GROUP_ID_READ_ONLY}) | read_only
            )
            continue
        # A third-party edit may be a revocation. Do not recover Tessera
        # bindings for that account or add system memberships it no longer has.
        current = (
            user.group_ids.intersection(recorded, {GROUP_ID_ADMIN, GROUP_ID_USER})
            | read_only
        )
        if GROUP_ID_ADMIN in user.group_ids and not any(
            group.startswith(TESSERA_GROUP_PREFIX) for group in user.group_ids
        ):
            # A native admin edit can land after the journal opens, before
            # Tessera's atomic bind. Do not undo that independent decision.
            current |= {GROUP_ID_ADMIN}
        bindings[user.user_id] = sorted(current)
    return {**before, "bindings": bindings}


def _failure(error: Exception) -> Failure:
    if isinstance(error, StaleBinding):
        return "stale_binding"
    if isinstance(error, UnsupportedAuthVersion):
        return "unsupported_version"
    return "write_failed"
