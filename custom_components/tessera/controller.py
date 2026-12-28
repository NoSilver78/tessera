"""Coordinate Tessera modes, journal recovery, and automatic retries."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast
from uuid import uuid4

from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .auth_adapter import (
    GROUP_ID_ADMIN,
    GROUP_ID_READ_ONLY,
    GROUP_ID_USER,
    TESSERA_GROUP_PREFIX,
    UnsupportedAuthVersion,
    _assert_supported_auth_version,
    _homeassistant_version,
)
from .const import DOMAIN
from .mode_manager import DEFAULT_ROLE_ID, EnforcePlan, compute_enforce_plan
from .monitor import compile_current, lint_current_preview, log_monitor_preview
from .native_writer import NativeWriter
from .resolver import AreaEntityResolver
from .restore_run import (
    ADMIN_PROVENANCE_MARKER,
    RecoveryWriter,
    RestoreResult,
    RestoreRunner,
    _holds_tessera,
)
from .runtime_state import (
    Action,
    AdminStatus,
    Journal,
    JsonObject,
    Mode,
    NativeView,
    RuntimeData,
    Snapshot,
    StartupDecision,
    decide_startup,
    default_runtime_data,
)
from .schema import TesseraConfigData, TesseraSchemaError, default_config_data
from .state import TesseraStateData, default_state_data
from .store import TesseraStore, async_policy_missing, mutation_lock
from .targets import (
    EffectivePolicy,
    TargetMarkersUnconfirmed,
    async_load_effective_policy,
)
from .transaction import (
    TransactionResult,
    TransactionRunner,
    _snapshot,
    apply_target_fingerprint,
)
from .write_plan import NativeState, PlanRefused, plan_apply

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

type Trigger = Literal["startup", "auto", "retry", "change", "mode"]
type Effective = Literal[
    "off", "monitor", "enforced", "stale", "legacy_live", "restore_pending", "unknown"
]

LOGGER = logging.getLogger(__name__)
REPAIR_ENFORCE_FAIL_SAFE = "enforce_fail_safe"
REPAIR_ENFORCE_BLOCK_PENDING = "enforce_block_pending"
REPAIR_RESTORE_FAIL_SAFE = "restore_fail_safe"
REPAIR_RUNTIME = "runtime_attention"
REPAIR_DRIFT = "native_drift"
REPAIR_UNGROUPED = "users_without_group"
REPAIR_ADMIN_UNCLEAR = "admin_unclear"
_RETRY_INTERVAL = timedelta(minutes=5)
_TRANSIENT_REASONS = frozenset(
    {
        "snapshot_unconfirmed",
        "native_changed",
        "runtime_unconfirmed",
        "target_markers_unconfirmed",
        "mode_unconfirmed",
        "state_unconfirmed",
    }
)
_RECOVERY_RETRY_REASONS = frozenset(
    {
        "native_unreadable",
        "recovery_unreadable",
        "runtime_marker_unconfirmed",
        "journal_unconfirmed",
        "unexpected_error",
    }
)
# Kept for the life of HA, including integration reloads and removal.
_UNCONFIRMED_RESTORE = f"{DOMAIN}.unconfirmed_public_restore"
_LIFECYCLE_RESTORE = "lifecycle_restore"


class EntryStatus(TypedDict):
    """Desired mode and the confirmed or pending effective state."""

    desired_mode: Mode
    effective: Effective
    reason: str | None
    last_commit_at: str | None
    retry_at: str | None
    suspended: int
    unidentified: int
    admin_unclear: int
    users_without_group: int
    global_read_users: int


def mode_applied(status: EntryStatus, mode: Mode) -> bool:
    """Check that the requested mode was saved and took effect."""
    return (
        status["desired_mode"] == mode
        and status["effective"] == ("enforced" if mode == "enforce" else mode)
        and status["reason"] is None
    )


def get_controller(
    hass: HomeAssistant, entry_id: str, entry_data: dict[str, Any]
) -> ModeController:
    """Keep the same controller and retry timer across calls for an entry."""
    controller = entry_data.get("controller")
    if isinstance(controller, ModeController):
        return controller
    controller = entry_data["controller"] = ModeController(hass, entry_id, entry_data)
    return controller


def _new_id() -> str:
    return uuid4().hex


def _target(plan: EnforcePlan) -> Snapshot:
    groups = {
        item["group_id"]: cast(JsonObject, item["policy"]) for item in plan["groups"]
    }
    groups[f"{TESSERA_GROUP_PREFIX}{DEFAULT_ROLE_ID}"] = {
        "entities": {"entity_ids": {}}
    }
    return {
        "groups": groups,
        "bindings": {
            item["user_id"]: item["target_group_ids"] for item in plan["bindings"]
        },
    }


def _live(state: TesseraStateData, native: NativeState) -> bool:
    return state["pre_install_snapshot"] is not None and any(
        user.managed and _holds_tessera(user) for user in native.users
    )


def count_global_read_users(native: NativeState | None) -> int:
    """Count managed accounts that hold Home Assistant's global read group."""
    if native is None:
        return 0
    return sum(
        user.managed and GROUP_ID_READ_ONLY in user.group_ids for user in native.users
    )


def _missing_snapshot(state: TesseraStateData, native: NativeState) -> bool:
    return state["pre_install_snapshot"] is None and any(
        user.managed and _holds_tessera(user) for user in native.users
    )


def _journal(runtime: RuntimeData | str) -> Journal | None:
    return runtime["journal"] if isinstance(runtime, dict) else None


class ModeController:
    """Run mode decisions while the caller holds Tessera's mutation lock."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, entry_data: dict[str, Any]
    ) -> None:
        """Attach this controller to one config entry."""
        self._hass = hass
        self._entry_id = entry_id
        self._data = entry_data
        self._version = _homeassistant_version()
        self._line_validated = True
        try:
            _assert_supported_auth_version(self._version)
        except UnsupportedAuthVersion:
            self._line_validated = False
        self._writer = NativeWriter(hass, ha_version=self._version)
        self._recovery = RecoveryWriter(hass, before_bind=self._mark_public_restore)
        self._cancel_retry: Callable[[], None] | None = None
        self._retry_at: datetime | None = None
        self._retry_journal: str | None = None
        self._retry_mode: Mode | None = None
        self._runtime: RuntimeData | Literal["missing", "invalid"] = "missing"
        self._native: NativeState | None = None
        self._suspended = 0
        self._unidentified = 0

    @property
    def _store(self) -> TesseraStore:
        return cast(TesseraStore, self._data["store"])

    def _transaction(self) -> TransactionRunner:
        return TransactionRunner(
            self._store,
            self._writer,
            ha_version=self._version,
            now=dt_util.utcnow,
            new_id=_new_id,
        )

    def _restore(self) -> RestoreRunner:
        return RestoreRunner(
            self._store,
            self._recovery,
            self._writer,
            line_validated=self._line_validated,
            persist_mode=self._persist_mode,
            now=dt_util.utcnow,
            new_id=_new_id,
        )

    async def _persist_mode(self, mode: Mode) -> bool:
        if not await self._store.async_set_mode_confirmed(mode):
            return False
        self._data["mode"] = mode
        return True

    async def _read_native(self) -> NativeState:
        if self._line_validated:
            return await self._writer.read()
        return await self._recovery.read()

    def _startup_decision(
        self, state: TesseraStateData, mode: Mode, native: NativeState
    ) -> StartupDecision:
        view: NativeView = {
            **_snapshot(native),
            "existing_user_ids": frozenset(user.user_id for user in native.users),
            "enforce_live": _live(state, native),
        }
        return decide_startup(
            self._runtime, state["apply_in_progress"], mode, self._line_validated, view
        )

    def _enforce_live(self, state: TesseraStateData, native: NativeState) -> bool:
        return _live(state, native) or (
            self._data["mode"] == "enforce"
            and state["pre_install_snapshot"] is not None
            and isinstance(self._runtime, dict)
            and self._runtime["last_commit"] is not None
        )

    async def run(self, trigger: Trigger) -> EntryStatus:
        """Recover interrupted work, then reconcile the requested mode."""
        if trigger == "auto" and self._retry_mode is not None:
            return cast(EntryStatus, self._data["status"])
        mode_read = False
        try:
            self._runtime = await self._store.async_load_runtime(
                strict_policy_read=True
            )
            journal = _journal(self._runtime)
            try:
                config = await self._store.async_load_config()
                mode_read = True
            except Exception:
                if journal is None or journal["kind"] != "restore":
                    raise
                config = default_config_data()
                config["mode"] = journal["requested_mode"]
            return await self._run(trigger, config)
        except Exception as err:
            LOGGER.error("Tessera mode handling failed (%s)", type(err).__name__)
            if not mode_read:
                self._data.pop("mode", None)
            return self._unknown(
                "unexpected_error",
                retry=not mode_read or not isinstance(err, TesseraSchemaError),
            )

    async def _run(self, trigger: Trigger, config: TesseraConfigData) -> EntryStatus:
        journal = _journal(self._runtime)
        restoring = journal is not None and journal["kind"] == "restore"
        mode = cast(Mode, config["mode"])
        self._data["mode"] = mode
        try:
            native = self._native = await self._read_native()
        except Exception:
            self._native = None
            return self._unknown("native_unreadable", retry=journal is not None)
        if (
            journal is None or journal["kind"] == "apply"
        ) and await async_policy_missing(self._store, self._runtime):
            return self._unknown("policy_missing")
        try:
            state = await self._store.async_load_state()
        except Exception:
            if journal is None or journal["kind"] != "restore":
                return self._unknown("recovery_unreadable")
            state = default_state_data()

        live = self._enforce_live(state, native)
        if (
            mode == "enforce"
            and journal is None
            and not state["apply_in_progress"]
            and _missing_snapshot(state, native)
        ):
            return self._unknown("snapshot_missing")
        decision = self._startup_decision(state, mode, native)
        action = decision["action"]
        if action == "hold":
            await self._refresh_target_status()
            reason = decision["reason"]
            if reason == "line_unvalidated" and live:
                return self._publish(
                    "stale", reason, issue=REPAIR_ENFORCE_BLOCK_PENDING
                )
            return self._unknown(reason)
        if (
            isinstance(self._runtime, dict)
            and not restoring
            and action != "legacy_restore"
            and mode == "enforce"
            and not await self._store.async_confirm_runtime_seen()
        ):
            return self._unknown(
                "runtime_marker_unconfirmed", retry=journal is not None
            )

        if (
            journal is not None
            and trigger == "auto"
            and (
                self._retry_journal == journal["id"]
                and self._retry_at is not None
                and dt_util.utcnow() < self._retry_at
            )
        ):
            return cast(EntryStatus, self._data["status"])

        if action == "legacy_restore" or journal is not None:
            result = await self._recover(action, journal, mode, trigger)
            if result is not None:
                return result
            # A restore can both persist another mode and remove the old snapshot.
            config = await self._store.async_load_config()
            mode = cast(Mode, config["mode"])
            self._data["mode"] = mode
            state = await self._store.async_load_state()
            native = self._native = await self._read_native()
            live = self._enforce_live(state, native)
        elif trigger == "startup" and action == "apply" and decision["drift"]:
            self._issue(REPAIR_DRIFT, "native_drift")

        if mode in ("off", "monitor"):
            if mode == "monitor":
                await self._preview()
            else:
                await self._refresh_target_status()
            if live or any(_holds_tessera(user) for user in native.users):
                return self._publish(
                    "legacy_live", "mode_mismatch", issue=REPAIR_RESTORE_FAIL_SAFE
                )
            return self._publish(mode)
        if _missing_snapshot(state, native):
            return self._unknown("snapshot_missing")
        return await self._apply(trigger, state, native, config, live=live)

    async def _recover(
        self,
        action: Action,
        journal: Journal | None,
        mode: Mode,
        trigger: Trigger,
    ) -> EntryStatus | None:
        if action == "legacy_restore":
            result = await self._restore().restore(mode, legacy_startup=True)
        elif journal is not None and journal["kind"] == "restore":
            # A reload sees this process's memory, including delayed public
            # auth saves. Only a new process can confirm this restore.
            fresh_start = trigger == "startup" and self._can_confirm_public_restore()
            if action == "commit":
                result = await self._restore().commit(fresh_start=fresh_start)
                if result.reason == "not_verifiable":
                    result = await self._restore().resume()
            else:
                result = await self._restore().resume()
            if fresh_start:
                result = await self._reconfirm_public_restore(result)
        else:
            assert journal is not None
            runner = self._transaction()
            tx_result = (
                await runner.commit()
                if action == "commit"
                else await runner.rollback("interrupted")
            )
            self._runtime = await self._store.async_load_runtime()
            if tx_result.status == "committed" and _journal(self._runtime) is None:
                return None
            return await self._after_apply(tx_result, was_live=journal["was_live"])

        self._runtime = await self._store.async_load_runtime()
        self._native = await self._read_native()
        if result.status == "restored" and _journal(self._runtime) is None:
            return None
        return self._restore_pending(result.reason)

    async def _apply(
        self,
        trigger: Trigger,
        state: TesseraStateData,
        native: NativeState,
        config: TesseraConfigData,
        *,
        live: bool,
    ) -> EntryStatus:
        if live and not await self._prepare_admin_provenance(state, native, live=live):
            return await self._blocked("runtime_unconfirmed", live=True)
        admin = self._runtime["admin"] if isinstance(self._runtime, dict) else {}
        try:
            effective = await self._load_targets()
        except TargetMarkersUnconfirmed:
            if live:
                return self._publish(
                    "stale",
                    "target_markers_unconfirmed",
                    issue=REPAIR_ENFORCE_BLOCK_PENDING,
                )
            return self._unknown("target_markers_unconfirmed")
        plan = await compute_enforce_plan(
            self._hass, self._store, admin, config=config, effective=effective
        )
        if plan["blocked"]:
            return await self._blocked(f"blocked:{plan['block_reason']}", live=live)
        target = _target(plan)
        revocations = plan["admin_revocations"]
        if revocations:
            # Refuse a handover before touching the recovery snapshot.
            try:
                plan_apply(native, target, admin_revocations=revocations)
            except PlanRefused as err:
                return await self._blocked(err.reason, live=live)
        failed = self._runtime["failed"] if isinstance(self._runtime, dict) else None
        if trigger in ("auto", "retry") and failed is not None:
            retry_at = datetime.fromisoformat(failed["next_retry"])
            if (
                dt_util.utcnow() < retry_at
                and apply_target_fingerprint(
                    native, target, admin_revocations=revocations
                )
                == failed["target_fp"]
            ):
                return self._publish(
                    "stale",
                    failed["reason"],
                    issue=REPAIR_ENFORCE_BLOCK_PENDING,
                    retry_at=retry_at,
                )

        snapshot = state["pre_install_snapshot"] if live else None
        users = (
            {item["user_id"]: item for item in snapshot["users"]}
            if snapshot is not None
            else {}
        )
        for user in native.users:
            if not user.managed:
                continue
            previous = users.get(user.user_id)
            former_groups = {
                group
                for group in (previous["group_ids"] if previous is not None else ())
                if not group.startswith(TESSERA_GROUP_PREFIX)
            }
            demoted = (
                GROUP_ID_ADMIN in former_groups and GROUP_ID_ADMIN not in user.group_ids
            )
            known_origin = user.user_id in admin
            held = _holds_tessera(user)
            if held and not demoted and not known_origin:
                continue
            # A still-bound member's Tessera groups cannot establish its
            # pre-install binding. Sanitize its saved baseline when available.
            groups = {
                group
                for group in user.group_ids
                if not group.startswith(TESSERA_GROUP_PREFIX)
            }
            if held and not demoted:
                groups = former_groups.copy()
            if known_origin:
                groups.discard(GROUP_ID_ADMIN)
            if not groups and user.group_ids and (known_origin or demoted):
                groups = former_groups - {GROUP_ID_ADMIN}
            if (
                not groups
                and user.group_ids
                and demoted
                and former_groups == {GROUP_ID_ADMIN}
            ):
                groups = {GROUP_ID_USER}
            if groups or not user.group_ids:
                users[user.user_id] = {
                    "user_id": user.user_id,
                    "group_ids": sorted(groups),
                }
            else:
                # Tessera bindings alone provide no evidence for a fallback.
                users.pop(user.user_id, None)
        if not await self._store.async_save_state_confirmed(
            {**state, "pre_install_snapshot": {"users": list(users.values())}}
        ):
            return await self._blocked("snapshot_unconfirmed", live=live)
        if not live and not await self._prepare_admin_provenance(
            state, native, live=False
        ):
            return await self._blocked("runtime_unconfirmed", live=False)
        result = await self._transaction().apply(
            target, admin_revocations=revocations, was_live=live, snapshot_native=native
        )
        self._runtime = await self._store.async_load_runtime()
        self._native = await self._read_native()
        journal = _journal(self._runtime)
        # A failed readback can leave a durable journal. Recover from the
        # observed phase before reporting the outcome of this mode change.
        if (
            result.reason == "journal_unconfirmed"
            and journal is not None
            and journal["kind"] == "apply"
            and not self._hass.is_stopping
        ):
            action = self._startup_decision(state, "enforce", self._native)["action"]
            if action in ("rollback_apply", "commit"):
                recovered = await self._recover(action, journal, "enforce", trigger)
                return self._publish("enforced") if recovered is None else recovered
        return await self._after_apply(result, was_live=live)

    async def _initialize_runtime(
        self, state: TesseraStateData, native: NativeState, *, live: bool
    ) -> bool:
        runtime = (
            self._runtime if isinstance(self._runtime, dict) else default_runtime_data()
        )
        snapshot = state["pre_install_snapshot"]
        if snapshot is not None and live:
            original_admins = {
                item["user_id"]
                for item in snapshot["users"]
                if GROUP_ID_ADMIN in item["group_ids"]
            }
            admin: dict[str, AdminStatus] = {
                user.user_id: "unclear"
                for user in native.users
                if user.managed
                and GROUP_ID_ADMIN in user.group_ids
                and user.user_id not in original_admins
            }
            runtime = {**runtime, "admin": {**admin, **runtime["admin"]}}
        try:
            confirmed = await self._store.async_save_runtime_confirmed(runtime)
        except Exception:
            return False
        if confirmed:
            self._runtime = runtime
        return confirmed

    async def _prepare_admin_provenance(
        self, state: TesseraStateData, native: NativeState, *, live: bool
    ) -> bool:
        """Confirm legacy provenance before relying on an absent admin entry."""
        try:
            policy = await self._store.async_load_policy()
            ready = policy["staging"].get(ADMIN_PROVENANCE_MARKER) is True
            if live and (not ready or not isinstance(self._runtime, dict)):
                if not await self._initialize_runtime(state, native, live=True):
                    return False
                # Initializing runtime may have just set runtime_seen in policy.
                policy = await self._store.async_load_policy()
            if ready:
                return True
            policy["staging"][ADMIN_PROVENANCE_MARKER] = True
            await self._store.async_save_policy(policy)
            return (await self._store.async_load_policy()) == policy
        except Exception:
            return False

    async def _after_apply(
        self, result: TransactionResult, *, was_live: bool
    ) -> EntryStatus:
        reason = result.reason or result.status
        if _journal(self._runtime) is not None or result.status in (
            "unconfirmed",
            "rollback_failed",
        ):
            return self._unknown(reason, retry=True)
        if self._runtime == "invalid":
            return self._unknown("runtime_invalid")
        if result.status in ("committed", "unchanged"):
            self._clear_issue(REPAIR_DRIFT)
            return self._publish("enforced")
        if result.status == "rolled_back":
            if (
                was_live
                and isinstance(self._runtime, dict)
                and self._runtime["failed"] is not None
            ):
                return self._publish(
                    "stale",
                    reason,
                    issue=REPAIR_ENFORCE_BLOCK_PENDING,
                    retry_at=datetime.fromisoformat(
                        self._runtime["failed"]["next_retry"]
                    ),
                )
            if (
                not was_live
                and not await self._store.async_clear_recovery_state_confirmed()
            ):
                return self._unknown("state_unconfirmed")
        return await self._blocked(reason, live=was_live)

    async def _blocked(self, reason: str, *, live: bool) -> EntryStatus:
        if live:
            return self._publish("stale", reason, issue=REPAIR_ENFORCE_BLOCK_PENDING)
        self._native = await self._read_native()
        if any(user.managed and _holds_tessera(user) for user in self._native.users):
            return self._publish("stale", reason, issue=REPAIR_ENFORCE_BLOCK_PENDING)
        if reason in _TRANSIENT_REASONS:
            return self._unknown(reason)
        if not await self._persist_mode("monitor"):
            return self._unknown("mode_unconfirmed")
        await self._preview()
        return self._publish("monitor", reason, issue=REPAIR_ENFORCE_FAIL_SAFE)

    async def _load_targets(self, *, migrate: bool = True) -> EffectivePolicy:
        effective = await async_load_effective_policy(
            self._hass,
            self._store,
            migrate=migrate,
            entry=self._data.get("config_entry"),
        )
        self._suspended = len(effective.suspended)
        self._unidentified = len(effective.unidentified)
        self._data["state_grant_targets"] = effective.state_targets
        return effective

    async def _refresh_target_status(self, *, best_effort: bool = False) -> None:
        try:
            await self._load_targets(migrate=False)
        except TesseraSchemaError:
            # A damaged model has no grants that can be counted.
            return
        except Exception as err:
            if not best_effort:
                raise
            LOGGER.debug("Could not read Tessera grant status (%s)", type(err).__name__)

    async def _preview(self) -> None:
        config = await self._store.async_load_config()
        effective = await self._load_targets()
        resolver = AreaEntityResolver.from_hass(self._hass)
        compiled = await compile_current(
            self._hass, self._store, resolver, config=config, effective=effective
        )
        lint = lint_current_preview(config, effective.policy, resolver, compiled)
        self._data["compiled"] = compiled
        self._data["lint"] = lint
        self._data["preview"] = log_monitor_preview(
            compiled, mode="monitor", lint_report=lint
        )

    async def set_mode(self, mode: Mode) -> EntryStatus:
        """Persist an explicit mode choice through the corresponding journal."""
        try:
            return await self._set_mode(mode)
        except Exception as err:
            LOGGER.error("Tessera mode switch failed (%s)", type(err).__name__)
            return self._unknown("unexpected_error", retry=True)

    async def _set_mode(self, mode: Mode) -> EntryStatus:
        self._runtime = await self._store.async_load_runtime()
        if mode == "enforce":
            self._data["mode"] = (await self._store.async_load_config())["mode"]
            journal = _journal(self._runtime)
            if journal is not None and journal["kind"] == "restore":
                return await self.run("mode")
            if await async_policy_missing(self._store, self._runtime):
                return self._unknown("policy_missing")
            state = await self._store.async_load_state()
            native = self._native = await self._read_native()
            if journal is None and _missing_snapshot(state, native):
                return self._unknown("snapshot_missing")
            if state["apply_in_progress"]:
                cleared: TesseraStateData = {**state, "apply_in_progress": False}
                if not await self._store.async_save_state_confirmed(cleared):
                    return self._unknown("state_unconfirmed", retry_mode=mode)
            if self._runtime == "invalid":
                live = _live(state, native)
                confirmed = await (
                    self._prepare_admin_provenance(state, native, live=True)
                    if live
                    else self._initialize_runtime(state, native, live=False)
                )
                if not confirmed:
                    if live:
                        return self._publish(
                            "stale",
                            "runtime_unconfirmed",
                            issue=REPAIR_ENFORCE_BLOCK_PENDING,
                            retry_mode=mode,
                        )
                    return self._unknown("runtime_unconfirmed", retry_mode=mode)
            if not await self._persist_mode(mode):
                return self._unknown("mode_unconfirmed", retry_mode=mode)
            return await self.run("mode")

        result = await self._restore_mode(mode)
        if result.status == "restored":
            if mode == "monitor":
                try:
                    await self._preview()
                except Exception as err:
                    LOGGER.debug(
                        "Could not preview restored Tessera policy (%s)",
                        type(err).__name__,
                    )
            await self._refresh_target_status(best_effort=True)
            return self._publish(mode)
        journal = _journal(self._runtime)
        if result.status == "refused" and journal is None:
            previous: EntryStatus | None = self._data.get("status")
            effective = previous["effective"] if previous is not None else "unknown"
            return self._publish(
                effective,
                result.reason,
                issue=REPAIR_RESTORE_FAIL_SAFE,
                retry_at=self._retry_at,
                retry_mode=self._retry_mode,
            )
        if journal is not None and journal["kind"] == "apply":
            return self._unknown(result.reason or "apply_unfinished", retry=True)
        return self._restore_pending(
            result.reason,
            retry_mode=(
                mode
                if journal is None and result.reason == "mode_unconfirmed"
                else None
            ),
        )

    async def _remove(self) -> RestoreResult:
        if self._can_confirm_public_restore():
            journal = _journal(await self._store.async_load_runtime())
            if journal is not None and journal["kind"] == "restore":
                await self._restore().commit(fresh_start=True)
        result = await self._restore_mode("off")
        return await self._reconfirm_public_restore(result)

    def _can_confirm_public_restore(self) -> bool:
        return not self._line_validated and not self._hass.data.get(
            _UNCONFIRMED_RESTORE
        )

    async def _reconfirm_public_restore(self, result: RestoreResult) -> RestoreResult:
        if result.reason == "restart_required" and self._can_confirm_public_restore():
            return await self._restore().commit(fresh_start=True)
        return result

    async def _restore_mode(self, mode: Literal["off", "monitor"]) -> RestoreResult:
        result = await self._restore().restore(mode)
        self._runtime = await self._store.async_load_runtime()
        self._native = await self._recovery.read()
        return result

    def _mark_public_restore(self) -> None:
        if not self._line_validated:
            self._hass.data[_UNCONFIRMED_RESTORE] = True

    def _restore_pending(
        self, reason: str | None, *, retry_mode: Mode | None = None
    ) -> EntryStatus:
        return self._publish(
            "restore_pending",
            reason,
            issue=REPAIR_RESTORE_FAIL_SAFE,
            retry_at=dt_util.utcnow() + _RETRY_INTERVAL,
            retry_mode=retry_mode,
        )

    def _unknown(
        self, reason: str, *, retry: bool = False, retry_mode: Mode | None = None
    ) -> EntryStatus:
        return self._publish(
            "unknown",
            reason,
            issue=REPAIR_RUNTIME,
            retry_at=dt_util.utcnow() + _RETRY_INTERVAL if retry else None,
            retry_mode=retry_mode,
        )

    def _publish(
        self,
        effective: Effective,
        reason: str | None = None,
        *,
        issue: str | None = None,
        retry_at: datetime | None = None,
        retry_mode: Mode | None = None,
    ) -> EntryStatus:
        mode = cast(Mode, self._data.get("mode", "off"))
        if retry_at is None and (
            reason in _TRANSIENT_REASONS
            or (
                reason in _RECOVERY_RETRY_REASONS
                and (mode == "enforce" or _journal(self._runtime) is not None)
            )
        ):
            retry_at = dt_util.utcnow() + _RETRY_INTERVAL
        runtime = (
            self._runtime if isinstance(self._runtime, dict) else default_runtime_data()
        )
        commit = runtime["last_commit"]
        admin_unclear_ids = tuple(
            user_id for user_id, value in runtime["admin"].items() if value == "unclear"
        )
        ungrouped_ids = (
            tuple(
                user.user_id
                for user in self._native.users
                if user.managed and not user.group_ids
            )
            if self._native is not None
            else ()
        )
        self._data["admin_unclear_ids"] = admin_unclear_ids
        self._data["users_without_group_ids"] = ungrouped_ids
        admin_unclear = len(admin_unclear_ids)
        ungrouped = len(ungrouped_ids)
        if effective not in ("monitor", "legacy_live") or mode != "monitor":
            for key in ("compiled", "preview", "lint"):
                self._data.pop(key, None)
        status: EntryStatus = {
            "desired_mode": mode,
            "effective": effective,
            "reason": reason,
            "last_commit_at": commit["at"] if commit is not None else None,
            "retry_at": retry_at.isoformat() if retry_at is not None else None,
            "suspended": self._suspended,
            "unidentified": self._unidentified,
            "admin_unclear": admin_unclear,
            "users_without_group": ungrouped,
            "global_read_users": count_global_read_users(self._native),
        }
        self._data["status"] = status
        for key in (
            REPAIR_ENFORCE_FAIL_SAFE,
            REPAIR_ENFORCE_BLOCK_PENDING,
            REPAIR_RESTORE_FAIL_SAFE,
            REPAIR_RUNTIME,
        ):
            if key == issue:
                self._issue(key, reason or effective)
            else:
                self._clear_issue(key)
        if effective in ("off", "monitor"):
            self._clear_issue(REPAIR_DRIFT)
            if reason is None:
                self._clear_issue(_LIFECYCLE_RESTORE)
        if ungrouped:
            self._issue(REPAIR_UNGROUPED, str(ungrouped))
        elif self._native is not None:
            self._clear_issue(REPAIR_UNGROUPED)
        if admin_unclear:
            self._issue(REPAIR_ADMIN_UNCLEAR, str(admin_unclear))
        else:
            self._clear_issue(REPAIR_ADMIN_UNCLEAR)

        journal = runtime["journal"]
        self._schedule(
            retry_at, journal["id"] if journal is not None else None, retry_mode
        )
        return status

    def _issue(self, issue: str, reason: str, *, persistent: bool = False) -> None:
        translation_key = (
            reason if reason in ("admin_handover", "restart_required") else issue
        )
        try:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._issue_id(issue),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=translation_key,
                translation_placeholders={"entry_id": self._entry_id, "reason": reason},
                is_persistent=persistent,
            )
        except Exception as err:
            LOGGER.debug("Could not register Tessera repair (%s)", type(err).__name__)

    def _clear_issue(self, issue: str) -> None:
        try:
            ir.async_delete_issue(self._hass, DOMAIN, self._issue_id(issue))
        except Exception as err:
            LOGGER.debug("Could not clear Tessera repair (%s)", type(err).__name__)

    def lifecycle_restore_failed(self, reason: str | None) -> None:
        """Flag a restore that interrupted deactivation or removal."""
        self._issue(_LIFECYCLE_RESTORE, reason or "restore_pending", persistent=True)

    def _issue_id(self, issue: str) -> str:
        if issue in (_LIFECYCLE_RESTORE, REPAIR_ADMIN_UNCLEAR):
            return issue
        return f"{self._entry_id}_{issue}"

    def _schedule(
        self, retry_at: datetime | None, journal_id: str | None, mode: Mode | None
    ) -> None:
        if (self._retry_at, self._retry_journal, self._retry_mode) == (
            retry_at,
            journal_id,
            mode,
        ):
            return
        self._stop_timer()
        if retry_at is None:
            return

        async def retry(_now: datetime) -> None:
            async with mutation_lock(self._hass):
                if self._cancel_retry is not cancel:
                    return
                self._cancel_retry = None
                self._retry_at = None
                self._retry_journal = None
                self._retry_mode = None
                if mode is None:
                    await self.run("retry")
                else:
                    await self.set_mode(mode)

        cancel = async_call_later(
            self._hass, max(retry_at - dt_util.utcnow(), timedelta()), retry
        )
        self._cancel_retry = cancel
        self._retry_at = retry_at
        self._retry_journal = journal_id
        self._retry_mode = mode

    def _stop_timer(self) -> None:
        if self._cancel_retry is not None:
            self._cancel_retry()
        self._cancel_retry = None
        self._retry_at = None
        self._retry_journal = None
        self._retry_mode = None

    async def shutdown(self) -> None:
        """Cancel this entry's pending retry."""
        self._stop_timer()


async def async_restore_removed_entry(
    hass: HomeAssistant, entry_id: str
) -> RestoreResult:
    """Restore the shared auth state even if the config entry is unloaded."""
    controller = ModeController(hass, entry_id, {"store": TesseraStore(hass)})
    try:
        result = await controller._remove()
    except Exception:
        result = RestoreResult("unconfirmed", "recovery_unreadable")
    if result.status != "restored":
        controller.lifecycle_restore_failed(result.reason)
    else:
        controller._clear_issue(_LIFECYCLE_RESTORE)
        controller._clear_issue(REPAIR_ADMIN_UNCLEAR)
    if result.status == "restored" or (
        result.status == "pending" and result.reason == "restart_required"
    ):
        controller._clear_issue(REPAIR_RESTORE_FAIL_SAFE)
    return result
