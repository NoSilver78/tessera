"""Resume native binding recovery after a mode change or interrupted restore."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol

from ._user_helpers import _user_group_ids
from .auth_adapter import (
    GROUP_ID_ADMIN,
    GROUP_ID_READ_ONLY,
    GROUP_ID_USER,
    TESSERA_GROUP_PREFIX,
    LockoutRisk,
    UnsafeAuthTarget,
    _assert_owner_or_admin_survives_in,
    _invalidate_permission_cache,
)
from .runtime_state import (
    AdminStatus,
    Journal,
    Mode,
    RuntimeData,
    default_runtime_data,
    restore_remaining_targets,
)
from .schema import TesseraPolicyData
from .state import TesseraStateData
from .store import ModeConfigUnreadable
from .write_plan import NativeState, RemoveGroup, UserView

if TYPE_CHECKING:
    from homeassistant.auth.models import User
    from homeassistant.core import HomeAssistant

type _Status = Literal["restored", "pending", "blocked", "refused", "unconfirmed"]
ADMIN_PROVENANCE_MARKER = "admin_provenance_ready"


@dataclass(frozen=True)
class RestoreResult:
    """Outcome of a restore, with a redacted count of blocked accounts."""

    status: _Status
    reason: str | None = None
    blocked_users: int = 0


def _without_tessera(groups: frozenset[str]) -> frozenset[str]:
    return frozenset(
        group_id for group_id in groups if not group_id.startswith(TESSERA_GROUP_PREFIX)
    )


def _holds_tessera(user: UserView) -> bool:
    return any(group.startswith(TESSERA_GROUP_PREFIX) for group in user.group_ids)


def _admin_restores(journal: Journal) -> set[str]:
    return {
        user_id
        for user_id, groups in journal["target"]["bindings"].items()
        if GROUP_ID_ADMIN not in groups
        and GROUP_ID_ADMIN in journal["before"]["bindings"].get(user_id, ())
    }


def _needs_restore(user: UserView, admin_restores: set[str]) -> bool:
    return _holds_tessera(user) or (
        user.managed
        and user.user_id in admin_restores
        and GROUP_ID_ADMIN in user.group_ids
    )


def _restore_groups(
    user: UserView,
    recorded: Mapping[str, list[str]],
    admin: Mapping[str, AdminStatus] | None,
) -> frozenset[str]:
    if not _holds_tessera(user):
        return user.group_ids
    groups = _without_tessera(user.group_ids)
    if not user.managed:
        return groups
    known_groups = recorded.get(user.user_id)
    if (
        GROUP_ID_ADMIN in user.group_ids
        and known_groups is not None
        and GROUP_ID_ADMIN in known_groups
        and admin is not None
        and admin.get(user.user_id) in ("pending", "confirmed")
    ):
        # A newer Tessera grant proves the snapshot admin was lost. Keep the
        # user's current native restrictions instead of replaying the baseline.
        return groups - {GROUP_ID_ADMIN}
    if known_groups is not None:
        groups = _without_tessera(frozenset(known_groups))
        if GROUP_ID_READ_ONLY in user.group_ids - groups:
            # HA added a restriction after the snapshot. Retain it when
            # restoring the binding and leave the old broad grant behind.
            groups = (groups - {GROUP_ID_USER}) | {GROUP_ID_READ_ONLY}
    keep_admin = (
        GROUP_ID_ADMIN in user.group_ids
        and known_groups is not None
        and (
            GROUP_ID_ADMIN in known_groups
            or (admin is not None and user.user_id not in admin)
        )
    )
    # Without evidence for a native group, an empty binding is safer than
    # granting the broad system-users policy to a formerly restricted account.
    if keep_admin:
        return groups | {GROUP_ID_ADMIN}
    groups -= {GROUP_ID_ADMIN}
    if not groups and known_groups is not None and GROUP_ID_ADMIN in known_groups:
        # Demoted in HA since the snapshot. The recorded admin membership already
        # covered everything system-users grants, so HA's regular group is safe.
        return frozenset({GROUP_ID_USER})
    return groups


def _journal_groups(
    user: UserView, recorded: Mapping[str, list[str]], journal: Journal
) -> frozenset[str]:
    if not _holds_tessera(user):
        return frozenset(recorded[user.user_id])
    before = journal["before"]["bindings"].get(user.user_id)
    if (
        user.managed
        and GROUP_ID_ADMIN in user.group_ids
        and before is not None
        and GROUP_ID_ADMIN not in before
        and user.user_id in journal["target"]["bindings"]
    ):
        # HA promoted an account that was not an admin when the restore opened.
        return _without_tessera(user.group_ids)
    return _restore_groups(user, recorded, None)


def restore_target(
    native: NativeState,
    recorded: Mapping[str, list[str]],
    admin: Mapping[str, AdminStatus] | None,
) -> dict[str, list[str]]:
    """Compute managed bindings without adding an administrator or guessing groups."""
    return {
        user.user_id: sorted(_restore_groups(user, recorded, admin))
        for user in native.users
        if user.managed
    }


def _view(user: User) -> UserView:
    return UserView(
        user.id,
        frozenset(_user_group_ids(user)),
        user.is_active,
        user.is_owner,
        user.system_generated,
    )


class StaleRecoveryBinding(Exception):
    """The account changed before recovery could verify its binding."""


class RecoveryWriter:
    """Recover bindings through the public Home Assistant auth API."""

    def __init__(
        self, hass: HomeAssistant, *, before_bind: Callable[[], None] | None = None
    ) -> None:
        """Use the current HA auth manager for each recovery operation."""
        self._hass = hass
        self._before_bind = before_bind

    async def read(self) -> NativeState:
        """Read every account and its current binding without reading policies."""
        users = await self._hass.auth.async_get_users()
        return NativeState({}, tuple(_view(user) for user in users))

    async def group_exists(self, group_id: str) -> bool:
        """Check whether a target group exists."""
        return await self._hass.auth.async_get_group(group_id) is not None

    async def bind(
        self, user_id: str, expected: frozenset[str], group_ids: frozenset[str]
    ) -> None:
        """Check the live binding, update it, and verify the resulting membership."""
        auth = self._hass.auth
        if _without_tessera(group_ids) != group_ids:
            raise UnsafeAuthTarget("recovery requires native groups")
        for group_id in sorted(group_ids):
            if not await self.group_exists(group_id):
                raise _MissingGroup

        users = {user.id: user for user in await auth.async_get_users()}
        user = users.get(user_id)
        if user is None:
            raise StaleRecoveryBinding("recovery user missing")
        current = _view(user)
        # A journaled target can also revoke admin after HA removed tessera:*.
        revokes_admin = current.managed and GROUP_ID_ADMIN in expected - group_ids
        if current.group_ids != expected or not (
            _holds_tessera(current) or revokes_admin
        ):
            raise StaleRecoveryBinding("recovery binding changed")
        if not current.managed and group_ids != _without_tessera(expected):
            raise StaleRecoveryBinding("recovery account changed")
        if GROUP_ID_ADMIN in group_ids - expected:
            raise UnsafeAuthTarget("recovery cannot add an administrator")
        _assert_owner_or_admin_survives_in(
            {user_id: set(group_ids)}, users, message="no active owner or admin"
        )
        if self._before_bind is not None:
            self._before_bind()
        try:
            await auth.async_update_user(user, group_ids=sorted(group_ids))
        finally:
            _invalidate_permission_cache(user)
        for updated in await auth.async_get_users():
            if updated.id == user_id:
                if updated is not user:
                    _invalidate_permission_cache(updated)
                if _view(updated).group_ids == group_ids:
                    return
                break
        raise StaleRecoveryBinding("recovery write did not match")


class _MissingGroup(Exception):
    """A recovery binding names a group that no longer exists."""


class _Recovery(Protocol):
    async def read(self) -> NativeState: ...

    async def group_exists(self, group_id: str) -> bool: ...

    async def bind(
        self, user_id: str, expected: frozenset[str], group_ids: frozenset[str]
    ) -> None: ...


class _NativeWriter(Protocol):
    async def read(self) -> NativeState: ...

    async def execute(self, step: RemoveGroup) -> None: ...

    async def flush_confirmed(self) -> bool: ...


class _Store(Protocol):
    async def async_load_policy(self) -> TesseraPolicyData: ...

    async def async_load_state(self) -> TesseraStateData: ...

    async def async_load_runtime(
        self,
    ) -> RuntimeData | Literal["missing", "invalid"]: ...

    async def async_save_runtime_confirmed(
        self, data: RuntimeData, *, mark_seen: bool = True
    ) -> bool: ...

    async def async_clear_recovery_state_confirmed(self) -> bool: ...


def _recorded(state: TesseraStateData) -> dict[str, list[str]]:
    snapshot = state["pre_install_snapshot"]
    if snapshot is None:
        return {}
    return {user["user_id"]: user["group_ids"] for user in snapshot["users"]}


def _assert_survivor(
    native: NativeState, targets: Mapping[str, frozenset[str]]
) -> None:
    _assert_owner_or_admin_survives_in(
        {user_id: set(groups) for user_id, groups in targets.items()},
        {user.user_id: user for user in native.users},
        message="no active owner or admin",
    )


def _matches(native: NativeState, targets: Mapping[str, list[str]]) -> bool:
    # Exact target matches also confirm admin removal from detached accounts.
    return all(
        not _holds_tessera(user)
        and (
            user.user_id not in targets
            or (user.managed and user.group_ids == set(targets[user.user_id]))
        )
        for user in native.users
    )


class RestoreRunner:
    """Journal and confirm recovery. The caller holds Tessera's mutation lock."""

    def __init__(
        self,
        store: _Store,
        recovery: _Recovery,
        native_writer: _NativeWriter | None,
        *,
        line_validated: bool,
        persist_mode: Callable[[Mode], Awaitable[bool]],
        now: Callable[[], datetime],
        new_id: Callable[[], str],
    ) -> None:
        """Set up recovery dependencies. Restore clears any commit timestamp."""
        self._store = store
        self._recovery = recovery
        self._line_validated = line_validated
        self._writer = native_writer if line_validated else None
        self._persist_mode = persist_mode
        self._new_id = new_id

    async def restore(
        self, requested_mode: Mode, *, legacy_startup: bool = False
    ) -> RestoreResult:
        """Open an explicit restore or update the mode of an existing restore."""
        try:
            loaded = await self._store.async_load_runtime()
            native = await self._recovery.read()
        except Exception:
            return RestoreResult("refused", "recovery_unreadable")
        state = await self._read_state()
        legacy_open = state is not None and state["apply_in_progress"]
        if legacy_startup and (loaded != "missing" or not legacy_open):
            return RestoreResult("refused", "legacy_after_runtime")
        if requested_mode == "enforce" and not legacy_startup:
            return RestoreResult("refused", "invalid_restore_mode")

        runtime = loaded if isinstance(loaded, dict) else default_runtime_data()
        journal = runtime["journal"]
        if journal is not None and journal["kind"] == "restore":
            if journal["origin"] == "legacy" or not legacy_open:
                if journal["requested_mode"] != requested_mode:
                    journal["requested_mode"] = requested_mode
                    if not await self._save_runtime(runtime):
                        return RestoreResult("refused", "journal_unconfirmed")
                return await self._resume(runtime, journal)

        holders = [user for user in native.users if _holds_tessera(user)]
        has_snapshot = state is not None and state["pre_install_snapshot"] is not None
        recorded = _recorded(state) if state is not None else {}
        if journal is not None and journal["kind"] == "apply":
            # An interrupted apply may have granted admin before recording it.
            for user_id, groups in journal["target"]["bindings"].items():
                if GROUP_ID_ADMIN in groups and GROUP_ID_ADMIN not in journal["before"][
                    "bindings"
                ].get(user_id, []):
                    runtime["admin"].setdefault(user_id, "pending")
        admin = None
        if (
            holders
            and isinstance(loaded, dict)
            and state is not None
            and not legacy_open
        ):
            admin = runtime["admin"]
            if not await self._admin_provenance_ready():
                # T4 stored an empty map for grants it never tracked. Absence
                # is evidence only after the provenance migration is durable.
                admin = {
                    user.user_id: admin.get(user.user_id, "unclear")
                    for user in holders
                    if user.managed
                }
        targets = {
            user.user_id: _restore_groups(user, recorded, admin) for user in holders
        }
        if isinstance(loaded, dict) and not legacy_open:
            for user in native.users:
                if (
                    user.managed
                    and user.user_id not in targets
                    and GROUP_ID_ADMIN in user.group_ids
                    and user.user_id in runtime["admin"]
                ):
                    native_groups = _without_tessera(
                        frozenset(recorded.get(user.user_id, []))
                    ) - {GROUP_ID_ADMIN}
                    if GROUP_ID_READ_ONLY in user.group_ids:
                        native_groups = (native_groups - {GROUP_ID_USER}) | {
                            GROUP_ID_READ_ONLY
                        }
                    targets[user.user_id] = native_groups or frozenset({GROUP_ID_USER})
        if (
            state is not None
            and not has_snapshot
            and not targets
            and journal is None
            and loaded != "invalid"
        ):
            if await self._save_mode(requested_mode):
                return RestoreResult("restored")
            return RestoreResult("unconfirmed", "mode_unconfirmed")

        if targets:
            try:
                _assert_survivor(native, targets)
            except LockoutRisk:
                return RestoreResult("refused", "admin_handover")

        journal = {
            "id": self._new_id(),
            "kind": "restore",
            "origin": "legacy" if legacy_open else "own",
            "phase": "open",
            "requested_mode": requested_mode,
            "was_live": has_snapshot and bool(targets),
            "before": {
                "groups": {},
                "bindings": {
                    user.user_id: sorted(user.group_ids)
                    for user in native.users
                    if user.managed
                },
            },
            "target": {
                "groups": {},
                "bindings": {
                    user.user_id: sorted(targets[user.user_id])
                    for user in native.users
                    if user.managed and user.user_id in targets
                },
            },
            "admin_revoked": [],
        }
        runtime["journal"] = journal
        if not await self._save_runtime(runtime):
            return RestoreResult("refused", "journal_unconfirmed")
        return await self._resume(runtime, journal)

    async def resume(self) -> RestoreResult:
        """Persist the journal's mode and recover the remaining bindings."""
        runtime = await self._load_runtime()
        if runtime is None:
            return RestoreResult("unconfirmed", "runtime_unreadable")
        journal = runtime["journal"]
        if journal is None or journal["kind"] != "restore":
            return RestoreResult("refused", "no_restore_journal")
        return await self._resume(runtime, journal)

    async def _resume(self, runtime: RuntimeData, journal: Journal) -> RestoreResult:
        try:
            if not await self._save_mode(
                journal["requested_mode"], defer_read_error=True
            ):
                return RestoreResult("unconfirmed", "mode_unconfirmed")
        except ModeConfigUnreadable:
            if journal["requested_mode"] == "enforce":
                return RestoreResult("unconfirmed", "mode_unconfirmed")
            # The confirmed journal protects the restore across restarts.
            # Keep it until the mode can also be confirmed.
            mode_confirmed = False
        else:
            mode_confirmed = True
        try:
            native = await self._recovery.read()
        except Exception:
            return RestoreResult("unconfirmed", "recovery_unreadable")

        # A detached account's live binding may never have reached auth storage.
        # The journal's targets take precedence over the snapshot on retry.
        targets = journal["target"]["bindings"]
        state = await self._read_state()
        recorded = targets if state is None else _recorded(state) | targets
        admin_restores = _admin_restores(journal) - set(journal.get("restore_done", ()))
        observed_done = self._observed_done(native, admin_restores)
        if result := await self._record_admin_progress(runtime, journal, observed_done):
            return result
        admin_restores -= observed_done
        pending = [
            user for user in native.users if _needs_restore(user, admin_restores)
        ]
        planned = {
            user.user_id: _journal_groups(user, recorded, journal) for user in pending
        }
        try:
            if planned:
                _assert_survivor(native, planned)
        except LockoutRisk:
            return RestoreResult("refused", "admin_handover")

        order = sorted(
            pending,
            key=lambda user: (
                not user.managed,
                GROUP_ID_ADMIN in user.group_ids - planned[user.user_id],
                user.user_id,
            ),
        )
        skipped: dict[str, str] = {}
        reached = restore_remaining_targets(journal)
        try:
            group_ids = {group for groups in planned.values() for group in groups}
            missing = {
                group_id
                for group_id in sorted(group_ids)
                if not await self._recovery.group_exists(group_id)
            }
            for user in order:
                groups = planned[user.user_id]
                if groups & missing:
                    skipped[user.user_id] = "missing_group"
                    continue
                try:
                    restored = await self._restore_user(
                        user, groups, recorded, admin_restores, journal
                    )
                except _MissingGroup:
                    skipped[user.user_id] = "missing_group"
                except StaleRecoveryBinding:
                    skipped[user.user_id] = "stale_binding"
                else:
                    if restored is not None:
                        if (
                            user.user_id in admin_restores
                            and GROUP_ID_ADMIN not in restored
                        ):
                            if result := await self._record_admin_progress(
                                runtime, journal, {user.user_id}
                            ):
                                return result
                            admin_restores.remove(user.user_id)
                            reached.pop(user.user_id, None)
                        else:
                            reached[user.user_id] = sorted(restored)
        except LockoutRisk:
            return RestoreResult("refused", "admin_handover")
        except Exception:
            return RestoreResult("unconfirmed", "write_failed")

        try:
            current = await self._recovery.read()
        except Exception:
            return RestoreResult("unconfirmed", "native_unreadable")
        newly_done = self._observed_done(current, admin_restores)
        if result := await self._record_admin_progress(runtime, journal, newly_done):
            return result
        admin_restores -= newly_done
        for user_id in newly_done:
            reached.pop(user_id, None)
        remaining = [
            user for user in current.users if _needs_restore(user, admin_restores)
        ]
        if remaining:
            return RestoreResult(
                "blocked",
                next(iter(skipped.values()), "native_changed"),
                len(remaining),
            )
        achieved = {
            user.user_id: reached[user.user_id]
            for user in current.users
            if user.managed
            and user.user_id in reached
            and user.group_ids == set(reached[user.user_id])
        }
        return await self._verify(
            runtime, journal, achieved, fresh_start=False, mode_confirmed=mode_confirmed
        )

    @staticmethod
    def _observed_done(native: NativeState, admin_restores: set[str]) -> set[str]:
        return {
            user.user_id
            for user in native.users
            if user.user_id in admin_restores
            and user.managed
            and not _needs_restore(user, admin_restores)
        }

    async def _record_admin_progress(
        self, runtime: RuntimeData, journal: Journal, completed: set[str]
    ) -> RestoreResult | None:
        if not completed:
            return None
        # Confirm auth first on supported versions, so a crash cannot leave a
        # detached admin on disk after recording the revocation as complete.
        try:
            if self._writer is not None and not await self._writer.flush_confirmed():
                return RestoreResult("unconfirmed", "auth_unconfirmed")
        except Exception:
            return RestoreResult("unconfirmed", "auth_unconfirmed")
        journal["restore_done"] = sorted(
            set(journal.get("restore_done", ())) | completed
        )
        if not await self._save_runtime(runtime):
            return RestoreResult("unconfirmed", "journal_unconfirmed")
        return None

    async def _restore_user(
        self,
        user: UserView,
        groups: frozenset[str],
        recorded: Mapping[str, list[str]],
        admin_restores: set[str],
        journal: Journal,
    ) -> frozenset[str] | None:
        try:
            await self._recovery.bind(user.user_id, user.group_ids, groups)
        except StaleRecoveryBinding:
            native = await self._recovery.read()
            current = next(
                (item for item in native.users if item.user_id == user.user_id), None
            )
            if current is None:
                return None
            if not _needs_restore(current, admin_restores):
                return current.group_ids if current.managed else None
            groups = _journal_groups(current, recorded, journal)
            _assert_survivor(native, {current.user_id: groups})
            for group_id in sorted(groups):
                if not await self._recovery.group_exists(group_id):
                    raise _MissingGroup from None
            await self._recovery.bind(current.user_id, current.group_ids, groups)
            user = current
        return groups if user.managed else None

    async def commit(self, *, fresh_start: bool) -> RestoreResult:
        """Complete a matching restore, confirming auth when startup cannot."""
        runtime = await self._load_runtime()
        if runtime is None:
            return RestoreResult("unconfirmed", "runtime_unreadable")
        journal = runtime["journal"]
        if journal is None or journal["kind"] != "restore":
            return RestoreResult("refused", "no_restore_journal")
        try:
            native = await self._recovery.read()
        except Exception:
            return RestoreResult("unconfirmed", "native_unreadable")
        targets = restore_remaining_targets(journal)
        if not _matches(native, targets):
            if fresh_start:
                # The recovery pass handles remaining bindings, including
                # unmanaged holders that are hidden from the startup view.
                return await self._resume(runtime, journal)
            return RestoreResult("refused", "not_verifiable")
        if not await self._save_mode(journal["requested_mode"]):
            return RestoreResult("unconfirmed", "mode_unconfirmed")
        outstanding = _admin_restores(journal) - set(journal.get("restore_done", ()))
        observed_done = self._observed_done(native, outstanding)
        if result := await self._record_admin_progress(runtime, journal, observed_done):
            return result
        return await self._verify(
            runtime,
            journal,
            restore_remaining_targets(journal),
            fresh_start=fresh_start,
        )

    async def _verify(
        self,
        runtime: RuntimeData,
        journal: Journal,
        achieved: dict[str, list[str]],
        *,
        fresh_start: bool,
        mode_confirmed: bool = True,
    ) -> RestoreResult:
        completed = {
            user_id: journal["target"]["bindings"][user_id]
            for user_id in journal.get("restore_done", ())
        }
        target = achieved | completed
        if journal["phase"] != "verify" or journal["target"]["bindings"] != target:
            journal["target"]["bindings"] = target
            journal["phase"] = "verify"
            if not await self._save_runtime(runtime):
                return RestoreResult("unconfirmed", "journal_unconfirmed")

        writer = self._writer
        try:
            if not _matches(await self._recovery.read(), achieved):
                return RestoreResult("unconfirmed", "native_changed")
            if writer is None:
                if self._line_validated:
                    return RestoreResult("unconfirmed", "native_writer_unavailable")
                if not fresh_start:
                    if not mode_confirmed:
                        return RestoreResult("unconfirmed", "mode_unconfirmed")
                    return RestoreResult("pending", "restart_required")
            else:
                native = await writer.read()
                if not _matches(native, achieved):
                    return RestoreResult("unconfirmed", "native_changed")
                for group_id in sorted(native.groups):
                    await writer.execute(RemoveGroup(group_id))
                if (
                    native.groups or not fresh_start
                ) and not await writer.flush_confirmed():
                    return RestoreResult("unconfirmed", "auth_unconfirmed")
        except Exception:
            return RestoreResult("unconfirmed", "auth_unconfirmed")

        if not mode_confirmed:
            return RestoreResult("unconfirmed", "mode_unconfirmed")
        try:
            if not _matches(await self._recovery.read(), achieved):
                return RestoreResult("unconfirmed", "native_changed")
            if not await self._store.async_clear_recovery_state_confirmed():
                return RestoreResult("unconfirmed", "state_unconfirmed")
        except Exception:
            return RestoreResult("unconfirmed", "state_unconfirmed")
        if not await self._save_runtime(default_runtime_data()):
            return RestoreResult("unconfirmed", "commit_unconfirmed")
        return RestoreResult("restored")

    async def _read_state(self) -> TesseraStateData | None:
        try:
            return await self._store.async_load_state()
        except Exception:
            return None

    async def _admin_provenance_ready(self) -> bool:
        try:
            policy = await self._store.async_load_policy()
            return policy["staging"].get(ADMIN_PROVENANCE_MARKER) is True
        except Exception:
            return False

    async def _load_runtime(self) -> RuntimeData | None:
        try:
            data = await self._store.async_load_runtime()
        except Exception:
            return None
        if data == "invalid":
            return None
        return default_runtime_data() if data == "missing" else data

    async def _save_runtime(self, data: RuntimeData) -> bool:
        try:
            return await self._store.async_save_runtime_confirmed(data, mark_seen=False)
        except Exception:
            return False

    async def _save_mode(self, mode: Mode, *, defer_read_error: bool = False) -> bool:
        try:
            return await self._persist_mode(mode)
        except ModeConfigUnreadable:
            if defer_read_error:
                raise
            return False
        except Exception:
            return False
