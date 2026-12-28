"""Synchronize Authentik roles through Tessera's confirmed config and mode paths."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from ..auto_recompile import EVENT_USER_ADDED
from ..const import DOMAIN
from ..controller import EntryStatus, mode_applied
from ..store import ConfigSaveFailed, TesseraStore, mutation_lock
from .authentik import AuthentikError, Connection, DirectoryRead, async_read
from .linking import OIDC_PROVIDER_TYPE, link_with_history
from .models import Block, Inputs, SyncPlan
from .plan import plan_sync
from .preview import PreviewData, display_name, preview_data
from .store import (
    DirectoryMapping,
    DirectoryStore,
    MappingError,
    OffAction,
    async_load_preview_config,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from ..schema import TesseraConfigData

_LOGGER = logging.getLogger(__name__)
CONFIRM_DELAY = 2.0
_SYNC_INTERVAL = timedelta(minutes=5)
_STALE_AFTER = timedelta(hours=1)
DirectoryState = Literal[
    "off",
    "never",
    "ok",
    "error",
    "waiting_approval",
    "provenance_lost",
    "saved_not_applied",
]
Changes = Mapping[str, tuple[str, ...]]


class DirectoryStatus(TypedDict):
    """Machine-readable entry status without names or identifiers."""

    enabled: bool
    state: DirectoryState
    reason: str | None
    last_success: str | None
    waiting: str | None
    managed_users: int


def directory_status(
    entry_data: dict[str, Any], config: TesseraConfigData
) -> DirectoryStatus:
    """Return the public status with a count from the current configuration."""
    if isinstance(job := entry_data.get("directory_sync"), DirectorySync):
        status = job.current_status()
    else:
        status = DirectoryStatus(
            enabled=False,
            state="off",
            reason=None,
            last_success=None,
            waiting=None,
            managed_users=0,
        )
    return {**status, "managed_users": len(config["membership"].get("managed", {}))}


def _current_status(
    entry_data: dict[str, Any], status: DirectoryStatus
) -> DirectoryStatus:
    if status["state"] not in ("ok", "waiting_approval", "saved_not_applied"):
        return status
    current = cast("EntryStatus | None", entry_data.get("status"))
    if current is None or not mode_applied(current, current["desired_mode"]):
        return {
            **status,
            "state": "saved_not_applied",
            "reason": current["reason"] if current else None,
        }
    if status["state"] == "saved_not_applied" and not status["enabled"]:
        return {**status, "state": "off", "reason": None}
    return status


class SyncError(HomeAssistantError):
    """A fixed reason for a rejected directory operation."""

    def __init__(self, code: str) -> None:
        """Keep directory or account details out of the error."""
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DirectoryProposal:
    """A fresh plan for an admin to display and confirm."""

    fingerprint: str
    add: Changes
    remove: Changes
    take_over: tuple[tuple[str, str], ...]
    deleted: tuple[str, ...]
    warnings: tuple[str, ...]
    blocked: str | None
    waiting: str | None
    user_names: Mapping[str, str]
    role_names: Mapping[str, str]


@dataclass(frozen=True)
class _Plan:
    inputs: Inputs
    plan: SyncPlan
    warnings: tuple[str, ...]
    subjects: frozenset[str]
    orphaned: Changes
    data: PreviewData


def entry_connection(entry: ConfigEntry) -> Connection | None:
    """Read the S2 connection fields without retaining the entry payload."""
    data = entry.data.get("directory")
    if isinstance(data, dict):
        address, issuer, token = (
            data.get(key) for key in ("discovery_url", "issuer", "token")
        )
        if (
            isinstance(address, str)
            and isinstance(issuer, str)
            and isinstance(token, str)
        ):
            return Connection(address, issuer, token)
    return None


def withdraw_directory_roles(
    config: TesseraConfigData, *, withdraw: bool
) -> TesseraConfigData:
    """Clear provenance and optionally remove precisely the directory memberships."""
    result = deepcopy(config)
    membership = result["membership"]
    if withdraw:
        for user, roles in membership.get("managed", {}).items():
            remaining = [
                role for role in membership["by_user"][user] if role not in roles
            ]
            if remaining:
                membership["by_user"][user] = remaining
            else:
                del membership["by_user"][user]
    membership["managed"] = {}
    return result


def assert_directory_unused(
    mapping: DirectoryMapping | None, config: TesseraConfigData
) -> None:
    """Block source replacement or removal while directory roles may be held."""
    if config["membership"].get("managed") or (
        mapping and (mapping.enabled or mapping.pending_off)
    ):
        raise SyncError("directory_in_use")


def _plan(
    data: PreviewData,
    saved_links: dict[str, str],
    managed: Mapping[str, frozenset[str]],
) -> _Plan:
    subjects = frozenset(account.subject for account in data.read.snapshot.accounts)
    matches = link_with_history(
        data.read.issuer,
        data.read.snapshot.accounts,
        data.users,
        data.providers,
        {user: subject for user, subject in saved_links.items() if user in managed},
    )
    inputs = Inputs(
        snapshot=data.read.snapshot,
        links=matches.links,
        by_user=data.by_user,
        managed=managed,
        mapping={key: group.assignment for key, group in data.mappings.items()},
        known_roles=frozenset(data.role_names),
        admin_roles=data.admin_roles,
        manageable_users=frozenset(user.id for user in data.users if user.manageable),
        confirmed_deleted=frozenset(),
        approved_plan=None,
    )
    user_ids = {user.id for user in data.users}
    orphaned = {
        user: tuple(sorted(roles))
        for user, roles in managed.items()
        if user_ids and user not in user_ids
    }
    return _Plan(inputs, plan_sync(inputs), matches.warnings, subjects, orphaned, data)


def _complete_plan(inputs: Inputs) -> tuple[SyncPlan, bool]:
    plan = plan_sync(inputs)
    if plan.blocked == Block.BULK_REMOVAL:
        return plan_sync(replace(inputs, approved_plan=plan.fingerprint)), True
    return plan, False


def _fingerprint(
    issuer: str,
    deleted: frozenset[str],
    add: Changes,
    remove: Changes,
    take_over: tuple[tuple[str, str], ...],
    links: tuple[tuple[str, str], ...],
    names: tuple[dict[str, str], dict[str, str]],
    admin_roles: frozenset[str],
) -> str:
    payload = json.dumps(
        [
            issuer,
            sorted(deleted),
            add,
            remove,
            take_over,
            links,
            names,
            sorted(admin_roles),
        ],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(payload.encode()).hexdigest()


def _proposal_labels(
    names: Mapping[str, str],
    ids: set[str],
    token: str,
    admins: frozenset[str] = frozenset(),
) -> dict[str, str]:
    plain = {key: display_name(names.get(key, "—").replace(token, "—")) for key in ids}
    counts = Counter(plain.values())
    prefixes = {key: display_name(key[:8]) for key in ids}
    collisions = Counter((label, prefixes[key]) for key, label in plain.items())
    labels = {}
    for key, label in plain.items():
        suffix = ""
        if counts[label] > 1:
            short_id = prefixes[key]
            if collisions[label, short_id] > 1:
                digest = sha256(key.encode("utf-8", "surrogatepass")).hexdigest()
                short_id = f"{short_id}…{digest[:8]}"
            suffix = f" ({short_id})"
        if key in admins:
            suffix += " (Admin)"
        labels[key] = label[: 80 - len(suffix)] + suffix
    return labels


def _confirmed_removals(
    plan: SyncPlan,
    initial: SyncPlan,
    original: Inputs,
    final: Inputs,
) -> dict[str, tuple[str, ...]]:
    previous = initial.remove or initial.withheld_remove
    original_links = {link.user_id: link.subject for link in original.links}
    same_link = {
        link.user_id
        for link in final.links
        if original_links.get(link.user_id) == link.subject
    }
    return {
        user: tuple(sorted(pairs))
        for user, roles in plan.remove.items()
        if user in same_link
        if (pairs := set(roles).intersection(previous.get(user, ())))
    }


class DirectorySync:
    """One loaded entry's timers, serialization, and directory lifecycle."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, entry_data: dict[str, Any]
    ) -> None:
        """Keep only process-local counters, status, and approval state."""
        self._hass = hass
        self._entry = entry
        self._data = entry_data
        self._config = cast(TesseraStore, entry_data["store"])
        self._directory = DirectoryStore(hass)
        self._ended = False
        self._subscriptions: list[Callable[[], None]] = []
        self._stop_listener: Callable[[], None] | None = None
        self._user_timer: Callable[[], None] | None = None
        self._serial = asyncio.Lock()
        self._runner: asyncio.Task[None] | None = None
        self._next: asyncio.Future[DirectoryStatus] | None = None
        self._operations: set[asyncio.Task[Any]] = set()
        self._writes: set[asyncio.Task[Any]] = set()
        self._approval: str | None = None
        self._connection: Connection | None = None
        self._connection_revision = 0
        self._missing: dict[str, int] = {}
        self._previous_subjects: frozenset[str] | None = None
        self._dirty = False
        self._before_unconfirmed: TesseraConfigData | None = None
        self._revoked_admins: set[str] = set()
        self._enabled = False
        self._mapping_problem = False
        self._managed_users = 0
        self._last_success: str | None = None
        self._last_contact: datetime | None = None
        self._publish("off")

    async def async_load_status(self) -> None:
        """Expose the persisted switch before scheduling the first run."""
        try:
            mapping, _ = await self._local()
        except MappingError as err:
            self._publish("error", err.code)
            return
        except SyncError:
            self._publish("provenance_lost", "directory_file_lost")
            return
        except ValueError:
            return  # The first run reports an invalid local configuration.
        if mapping and mapping.pending_off:
            self._publish("error", "directory_off_pending")
        elif self._enabled:
            self._publish("never")

    @callback
    def async_start(self) -> None:
        """Subscribe to HA start, the five-minute interval, and user additions."""

        @callback
        def request(*_args: object) -> None:
            self.async_request()

        @callback
        def after_user(_now: datetime) -> None:
            self._user_timer = None
            self.async_request()

        @callback
        def user_added(_event: object) -> None:
            if self._user_timer is None and not self._ended:
                self._user_timer = async_call_later(self._hass, 5, after_user)

        @callback
        def stop(_event: object) -> None:
            self._stop_listener = None
            self._hass.async_create_task(
                self.async_stop(), "Stop Tessera directory sync"
            )

        self._stop_listener = self._hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, stop
        )
        self._subscriptions.extend(
            (
                self._hass.bus.async_listen(EVENT_USER_ADDED, user_added),
                async_track_time_interval(self._hass, request, _SYNC_INTERVAL),
                async_at_started(self._hass, request),
            )
        )

    @callback
    def async_connection_changed(self) -> None:
        """Invalidate in-flight reads and trigger a run after an S2 connection edit."""
        self._connection_revision += 1
        self._reset_observations()
        self.async_request()

    @callback
    def async_mark_apply_pending(self) -> None:
        """Remember a model write whose confirmation or apply did not finish."""
        self._dirty = True
        self._before_unconfirmed = None

    @callback
    def async_request(self) -> asyncio.Future[DirectoryStatus] | None:
        """Queue one run, merging requests into at most one waiting run."""
        if self._ended or self._hass.is_stopping:
            return None
        if self._next is None:
            self._next = self._hass.loop.create_future()
        future = self._next
        if self._runner is None:
            self._runner = self._hass.async_create_background_task(
                self._drain(), "Tessera directory sync", eager_start=False
            )
        return future

    async def async_sync(self) -> DirectoryStatus:
        """Request a run and await the result of its batch."""
        future = self.async_request()
        if future is None:
            raise SyncError("directory_changed")
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.cancelled() and self._ended:
                raise SyncError("directory_changed") from None
            raise

    async def _drain(self) -> None:
        try:
            while (future := self._next) is not None:
                self._next = None
                try:
                    async with self._serial:
                        status = await self._sync()
                    future.set_result(status)
                finally:
                    if not future.done():
                        future.cancel()
        finally:
            self._runner = None

    async def async_stop(self) -> None:
        """Stop triggers and reads, then wait for any shielded writes."""
        self._ended = True
        if self._stop_listener is not None:
            self._stop_listener()
            self._stop_listener = None
        for unsubscribe in self._subscriptions:
            unsubscribe()
        self._subscriptions.clear()
        if self._user_timer is not None:
            self._user_timer()
            self._user_timer = None
        if self._next is not None:
            self._next.cancel()
            self._next = None
        tasks = [*self._operations]
        if self._runner is not None:
            tasks.append(self._runner)
        for task in tasks:
            task.cancel()
        await asyncio.gather(
            *tasks,
            *(asyncio.shield(task) for task in self._writes),
            return_exceptions=True,
        )
        if not self._hass.is_stopping:
            self._update_repairs(stale=False, waiting=False, provenance=False)

    async def _operation[T](self, work: Callable[[], Awaitable[T]]) -> T:
        async def run() -> T:
            async with self._serial:
                self._check_loaded()
                return await work()

        task = self._hass.async_create_task(run(), "Tessera directory operation")
        self._operations.add(task)
        try:
            return await task
        finally:
            self._operations.discard(task)

    async def _write_phase[T](self, work: Callable[[], Awaitable[T]]) -> T:
        async def run() -> T:
            async with mutation_lock(self._hass):
                self._check_loaded()
                return await work()

        task = self._hass.async_create_task(run(), "Tessera directory write")
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)
        # Observe even failures after the operation awaiting the shield was cancelled.
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        return await asyncio.shield(task)

    def _check_loaded(self) -> None:
        hass = self._hass
        loaded = hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        if (
            self._ended
            or hass.is_stopping
            or self._entry.disabled_by is not None
            or loaded is not self._data
            or self._data.get("directory_sync") is not self
            or hass.config_entries.async_get_entry(self._entry.entry_id)
            is not self._entry
        ):
            raise SyncError("directory_changed")

    def _publish(
        self,
        state: DirectoryState,
        reason: str | None = None,
        waiting: str | None = None,
    ) -> DirectoryStatus:
        self._last_status = DirectoryStatus(
            enabled=self._enabled,
            state=state,
            reason=reason,
            last_success=self._last_success,
            waiting=waiting,
            managed_users=self._managed_users,
        )
        now = dt_util.utcnow()
        if self._enabled or self._mapping_problem:
            self._last_contact = self._last_contact or now
        else:
            self._last_contact = None
        self._update_repairs(
            stale=self._last_contact is not None
            and now - self._last_contact > _STALE_AFTER,
            waiting=waiting is not None,
            provenance=state == "provenance_lost",
        )
        return self.current_status()

    def current_status(self) -> DirectoryStatus:
        """Refresh the entry status from the latest controller result."""
        status = _current_status(self._data, self._last_status)
        self._data["directory"] = status
        return status

    def _update_repairs(self, *, stale: bool, waiting: bool, provenance: bool) -> None:
        if self._hass.is_stopping or ir.DATA_REGISTRY not in self._hass.data:
            return
        for key, active in (
            ("directory_stale", stale),
            ("directory_waiting", waiting),
            ("directory_provenance", provenance),
        ):
            issue = f"{self._entry.entry_id}_{key}"
            if active:
                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    issue,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=(
                        "directory_provenance_file_lost"
                        if key == "directory_provenance" and self._mapping_problem
                        else key
                    ),
                )
            else:
                ir.async_delete_issue(self._hass, DOMAIN, issue)

    def _reset_observations(self) -> None:
        self._missing.clear()
        self._previous_subjects = None
        self._approval = None

    async def _local(self) -> tuple[DirectoryMapping | None, TesseraConfigData]:
        config = await async_load_preview_config(self._hass)
        self._managed_users = len(config["membership"].get("managed", {}))
        try:
            mapping = await self._directory.async_load()
        except MappingError:
            self._enabled = False
            self._mapping_problem = True
            if "managed" not in config["membership"]:
                raise SyncError("provenance_lost") from None
            raise
        self._mapping_problem = bool(self._managed_users) and (
            mapping is None or not mapping.initialized
        )
        self._enabled = bool(mapping and mapping.enabled)
        return mapping, config

    @staticmethod
    def _check_provenance(
        mapping: DirectoryMapping | None, config: TesseraConfigData
    ) -> None:
        if mapping and mapping.initialized and "managed" not in config["membership"]:
            raise SyncError("provenance_lost")
        if config["membership"].get("managed") and (
            mapping is None or not mapping.initialized
        ):
            raise SyncError("provenance_lost")

    async def _sync(
        self,
        approved: str | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> DirectoryStatus:
        try:
            self._check_loaded()
            try:
                async with mutation_lock(self._hass):
                    self._check_loaded()
                    mapping, config = await self._local()
            except (MappingError, SyncError):
                if self._dirty and approved is None:
                    await self._write_phase(self._retry_apply)
                raise
            if mapping and mapping.pending_off:
                if approved is not None:
                    raise SyncError("directory_off_pending")
                try:
                    return await self._write_phase(self._resume_off)
                except SyncError:
                    # Switching off applies on its own unless it is blocked.
                    if self._dirty:
                        await self._write_phase(self._retry_apply)
                    raise
            retried = self._dirty and approved is None
            if retried:
                await self._write_phase(self._retry_apply)
            self._check_provenance(mapping, config)
            if self._enabled and not self._data["directory"]["enabled"]:
                self._publish("never")
            if not mapping or not mapping.enabled:
                if approved is not None:
                    raise SyncError("directory_sync_off")
                self._reset_observations()
                unapplied = self._data["directory"]["state"] == "saved_not_applied"
                failure = self._apply_failure() if retried or unapplied else None
                return self._publish(*failure) if failure else self._publish("off")
            await self._evaluate(
                write=True, approved=approved, before_write=before_write
            )
        except (
            AuthentikError,
            HomeAssistantError,
            OSError,
            ValueError,
            RuntimeError,
        ) as err:
            if approved is not None:
                raise
            if isinstance(err, SyncError) and err.code == "directory_changed":
                return self.current_status()
            self._missing.clear()
            code = getattr(
                err,
                "code",
                (
                    "config_save_failed"
                    if isinstance(err, ConfigSaveFailed)
                    else "directory_local_invalid"
                ),
            )
            if code == "provenance_lost":
                if self._mapping_problem:
                    code = "directory_file_lost"
                return self._publish("provenance_lost", code)
            if self._data["directory"]["reason"] == "directory_off_pending":
                return self._publish("error", "directory_off_pending")
            previous = cast(DirectoryStatus, self._data["directory"])
            waiting = previous["waiting"] if self._enabled else None
            return self._publish("error", code, waiting)
        return self.current_status()

    async def _read(self, connection: Connection) -> DirectoryRead:
        return await async_read(
            async_get_clientsession(self._hass),
            connection.discovery_url,
            connection.token,
        )

    @staticmethod
    def _check_read(read: DirectoryRead, connection: Connection) -> None:
        if read.issuer != connection.issuer:
            raise SyncError("issuer_mismatch")
        if not read.snapshot.complete:
            raise SyncError("incomplete")

    async def _inputs(
        self, read: DirectoryRead, mapping: DirectoryMapping, config: TesseraConfigData
    ) -> _Plan:
        providers = frozenset(
            provider.id
            for provider in self._hass.auth.get_auth_providers(OIDC_PROVIDER_TYPE)
        )
        users = await self._hass.auth.async_get_users()
        data = preview_data(read, mapping.groups, config, users, providers)
        return await self._hass.async_add_executor_job(
            _plan, data, mapping.links, data.managed
        )

    async def _evaluate(
        self,
        *,
        write: bool = False,
        enabling: bool = False,
        take_over: bool = False,
        approved: str | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> DirectoryProposal:
        connection = entry_connection(self._entry)
        if connection is None:
            raise SyncError("directory_not_connected")
        if connection != self._connection:
            self._reset_observations()
            self._connection = connection
        revision = self._connection_revision

        async def read_local() -> tuple[DirectoryMapping, TesseraConfigData]:
            self._check_loaded()
            if (
                revision != self._connection_revision
                or entry_connection(self._entry) != connection
            ):
                raise SyncError("directory_changed")
            mapping, config = await self._local()
            self._check_provenance(mapping, config)
            if mapping is None and enabling:
                mapping = DirectoryMapping(connection.issuer, {})
            if mapping is not None and mapping.issuer != connection.issuer:
                raise SyncError("issuer_mismatch")
            if mapping and mapping.pending_off:
                raise SyncError("directory_off_pending")
            if enabling and mapping and mapping.enabled:
                raise SyncError("directory_already_enabled")
            if mapping is None or (not enabling and not mapping.enabled):
                raise SyncError("directory_sync_off")
            return mapping, config

        def clean_mapping(
            mapping: DirectoryMapping, config: TesseraConfigData
        ) -> DirectoryMapping:
            if enabling or not config["roles"]:
                return mapping
            unknown = {
                role
                for group in mapping.groups.values()
                for role in group.assignment.roles
                if role not in config["roles"]
            }
            return mapping.without_roles(unknown) if unknown else mapping

        if enabling or not write:
            async with mutation_lock(self._hass):
                await read_local()
        first = await self._read(connection)
        self._check_read(first, connection)
        async with mutation_lock(self._hass):
            mapping, config = await read_local()
            original = await self._inputs(first, clean_mapping(mapping, config), config)
            self._check_plan(original.plan)
            anticipated = frozenset(
                subject
                for subject in original.plan.missing
                if self._missing.get(subject, 0) >= 1
            )
            previous, _ = await self._hass.async_add_executor_job(
                _complete_plan, replace(original.inputs, confirmed_deleted=anticipated)
            )
        second = None
        if original.plan.confirm:
            await asyncio.sleep(CONFIRM_DELAY)
            second = await self._read(connection)
            self._check_read(second, connection)

        async def finish() -> DirectoryProposal:
            mapping, config = await read_local()
            cleaned = clean_mapping(mapping, config)
            result = await self._inputs(second or first, cleaned, config)
            self._check_plan(result.plan)
            count, suspect, deleted, multi = self._deletions(
                original, result, second is not None, mapping.suspect
            )
            proposal = await self._hass.async_add_executor_job(
                self._proposal,
                connection,
                result,
                original.inputs,
                previous,
                deleted,
                multi,
                take_over,
            )
            self._check_loaded()
            if approved is not None and (
                approved != proposal.fingerprint
                or (not enabling and not proposal.waiting)
            ):
                raise SyncError("directory_changed")
            if write:
                if before_write is not None:
                    before_write()
                if cleaned != mapping:
                    await self._directory.async_save(cleaned)
                    mapping = cleaned
                if enabling:
                    if proposal.waiting or proposal.blocked:
                        raise SyncError(proposal.blocked or "directory_enable_waiting")
                    if "managed" not in config["membership"]:
                        config["membership"]["managed"] = {}
                        await self._save_config(config)
                    if not mapping.initialized:
                        mapping = replace(mapping, initialized=True)
                        await self._directory.async_save(mapping)
                if suspect != mapping.suspect:
                    mapping = replace(mapping, suspect=suspect)
                    await self._directory.async_save(mapping)
                saved = await self._commit(
                    mapping,
                    config,
                    result,
                    proposal,
                    approved is not None and not enabling,
                )
                if enabling:
                    if self._dirty:
                        await self._retry_apply()
                    try:
                        await self._directory.async_save(replace(saved, enabled=True))
                    except (MappingError, OSError):
                        # A write can land even if its confirmation failed.
                        await self._directory.async_save(saved)
                        raise
                    self._enabled = True
                elif (
                    approved is not None
                    and multi
                    and saved.suspect.intersection(deleted)
                ):
                    # Without a linked account, the rest cannot affect any role.
                    remaining = saved.suspect - deleted
                    linked = {link.subject for link in result.inputs.links}
                    if remaining.isdisjoint(linked):
                        remaining = frozenset()
                    await self._directory.async_save(replace(saved, suspect=remaining))
                self._missing = count
                self._previous_subjects = result.subjects
                self._last_contact = dt_util.utcnow()
                self._last_success = self._last_contact.isoformat()
                self._finish_status(proposal, approved is not None)
            return proposal

        if write:
            return await self._write_phase(finish)
        async with mutation_lock(self._hass):
            return await finish()

    @staticmethod
    def _check_plan(plan: SyncPlan) -> None:
        if plan.blocked is not None and plan.blocked != Block.BULK_REMOVAL:
            raise SyncError(plan.blocked)

    def _deletions(
        self, first: _Plan, final: _Plan, confirmed: bool, suspect: frozenset[str]
    ) -> tuple[dict[str, int], frozenset[str], frozenset[str], bool]:
        unchanged = set(first.inputs.links).intersection(final.inputs.links)
        missing = (
            {link.subject for link in unchanged}.intersection(
                first.plan.missing, final.plan.missing
            )
            if confirmed
            else set()
        )
        counts = {
            subject: min(2, self._missing.get(subject, 0) + 1) for subject in missing
        }
        deleted = frozenset(subject for subject, count in counts.items() if count == 2)
        # Remember a disappearance from A even though it cannot yet be a deletion.
        # A returning account clears its suspicion immediately.
        baseline = (self._previous_subjects or frozenset()) | first.subjects
        lost = baseline - final.subjects
        suspect = suspect - final.subjects
        if len(lost) >= 2 and lost.intersection(final.plan.missing):
            suspect = suspect | lost
        if len(deleted) >= 2:
            suspect = suspect | deleted
        return counts, suspect, deleted, bool(suspect.intersection(deleted))

    @staticmethod
    def _proposal(
        connection: Connection,
        result: _Plan,
        original: Inputs,
        previous: SyncPlan,
        deleted: frozenset[str],
        multi: bool,
        take_over: bool,
    ) -> DirectoryProposal:
        inputs = replace(result.inputs, confirmed_deleted=deleted)
        plan, bulk = _complete_plan(inputs)
        remove = _confirmed_removals(plan, previous, original, inputs)
        adopted: tuple[tuple[str, str], ...] = ()
        if take_over:
            desired = plan_sync(replace(inputs, by_user={}, managed={}))
            adopted = tuple(
                sorted(
                    (user, role)
                    for user, roles in desired.add.items()
                    for role in roles
                    if role in inputs.by_user.get(user, ())
                    and role not in inputs.managed.get(user, ())
                )
            )
        adoption_users = {user for user, _role in adopted}
        links = tuple(
            sorted(
                (link.user_id, link.subject)
                for link in inputs.links
                if link.user_id in plan.add
                or link.user_id in remove
                or link.user_id in adoption_users
            )
        )
        pairs = set(adopted)
        for changes in (plan.add, remove):
            pairs.update(
                (user, role) for user, roles in changes.items() for role in roles
            )
        names = (
            _proposal_labels(
                {user.id: user.name for user in result.data.users},
                {user for user, _ in pairs},
                connection.token,
            ),
            _proposal_labels(
                result.data.role_names,
                {role for _, role in pairs},
                connection.token,
                inputs.admin_roles,
            ),
        )
        return DirectoryProposal(
            _fingerprint(
                connection.issuer,
                deleted,
                plan.add,
                remove,
                adopted,
                links,
                names,
                inputs.admin_roles,
            ),
            plan.add,
            remove,
            adopted,
            tuple(sorted(deleted)),
            tuple(sorted(set(result.warnings).union(plan.warnings))),
            plan.blocked,
            "multiple_missing" if multi else ("bulk_removal" if bulk else None),
            *names,
        )

    async def _save_config(
        self, config: TesseraConfigData, *, previous: TesseraConfigData | None = None
    ) -> None:
        # A failed confirmation may still have followed a successful write.
        if previous is not None and not self._dirty:
            self._dirty = True
            self._before_unconfirmed = previous
        if not await self._config.async_save_config_confirmed(config):
            raise ConfigSaveFailed
        if previous is not None:
            self._before_unconfirmed = None
        self._managed_users = len(config["membership"].get("managed", {}))

    async def _compile(self) -> None:
        from .. import _compile_for_mode_safely

        status = await _compile_for_mode_safely(
            self._hass, self._entry.entry_id, self._data, trigger="change"
        )
        self._dirty = False
        self._before_unconfirmed = None
        self._data["status"] = status

    def _apply_failure(self) -> tuple[DirectoryState, str | None] | None:
        """Use the controller's current result after it has retried apply."""
        status = cast("EntryStatus | None", self._data.get("status"))
        if status is not None and not mode_applied(status, status["desired_mode"]):
            return "saved_not_applied", status["reason"]
        return None

    async def _retry_apply(self) -> None:
        config = await async_load_preview_config(self._hass)
        if config == self._before_unconfirmed:
            self._dirty = False
            self._before_unconfirmed = None
        elif self._dirty:
            await self._compile()

    async def _commit(
        self,
        mapping: DirectoryMapping,
        config: TesseraConfigData,
        result: _Plan,
        proposal: DirectoryProposal,
        approved: bool,
    ) -> DirectoryMapping:
        next_config = deepcopy(config)
        membership = next_config["membership"]
        managed = membership.get("managed", {})
        by_user = membership["by_user"]
        remove, add = proposal.remove, proposal.add
        if proposal.waiting == "multiple_missing" and not approved:
            retained = await self._hass.async_add_executor_job(
                plan_sync, replace(result.inputs, confirmed_deleted=frozenset())
            )
            add = retained.add
            remove = {
                user: roles for user, roles in remove.items() if user in retained.remove
            }
        elif proposal.waiting and not approved:
            add, remove = {}, {}

        # HA has already deleted these users. This local cleanup is independent
        # of the directory's confirmation and mass-removal rules.
        remove = {**remove, **result.orphaned}
        for user, roles in remove.items():
            for assignments in (managed, by_user):
                remaining = [role for role in assignments[user] if role not in roles]
                if remaining:
                    assignments[user] = remaining
                else:
                    assignments.pop(user)
        for user, roles in add.items():
            for assignments in (managed, by_user):
                assignments[user] = sorted(set(assignments.get(user, ())).union(roles))
        for user, role in proposal.take_over:
            managed[user] = sorted(set(managed.get(user, ())) | {role})
        membership["managed"] = managed

        links = dict(mapping.links)
        links.update(
            (link.user_id, link.subject)
            for link in result.inputs.links
            if link.user_id in managed
        )
        # Remove stale metadata only after the memberships it describes are confirmed.
        pruned = {user: subject for user, subject in links.items() if user in managed}
        if len(links) != len(set(links.values())):
            # A stale link can collide with a new link. Confirm its absence from
            # the already-read config before removing it and trying a grant.
            old_managed = config["membership"].get("managed", {})
            mapping = replace(
                mapping,
                links={u: s for u, s in mapping.links.items() if u in old_managed},
            )
            await self._directory.async_save(mapping)
            links = pruned
        if links != mapping.links:
            mapping = replace(mapping, links=links)
            await self._directory.async_save(mapping)
        if next_config != config:
            await self._save_config(next_config, previous=config)
            self._revoked_admins.update(
                user
                for user, roles in remove.items()
                if result.inputs.admin_roles.intersection(roles)
            )
            for verb, changes in (("granted", add), ("revoked", remove)):
                for user, roles in changes.items():
                    for role in roles:
                        _LOGGER.info(
                            "Directory role %s: user_id=%s role_id=%s", verb, user, role
                        )
            await self._compile()
        if pruned != mapping.links:
            mapping = replace(mapping, links=pruned)
            await self._directory.async_save(mapping)
        self._revoked_admins = {
            user.id
            for user in await self._hass.auth.async_get_users()
            if user.id in self._revoked_admins
            and user.is_admin
            and not result.inputs.admin_roles.intersection(by_user.get(user.id, ()))
        }

        return mapping

    def _finish_status(self, proposal: DirectoryProposal, approved: bool) -> None:
        waiting = proposal.waiting if not approved else None
        reason = (
            "admin_unclear"
            if self._revoked_admins
            else (proposal.warnings[0] if proposal.warnings else None)
        )
        if waiting:
            self._publish("waiting_approval", waiting, waiting)
        else:
            self._publish("ok", reason)

    async def async_preview_enable(
        self, *, take_over: bool = False
    ) -> DirectoryProposal:
        """Calculate the enable proposal including individual adoption pairs."""
        return await self._operation(
            lambda: self._evaluate(enabling=True, take_over=take_over)
        )

    async def async_enable(
        self,
        fingerprint: str,
        *,
        preview_confirmed: bool,
        oidc_confirmed: bool,
        take_over: bool = False,
        before_write: Callable[[], None] | None = None,
    ) -> DirectoryStatus:
        """Enable only a matching, checked proposal and run its first sync."""
        if not preview_confirmed or not oidc_confirmed:
            raise SyncError("directory_confirmation_required")
        await self._operation(
            lambda: self._evaluate(
                write=True,
                enabling=True,
                take_over=take_over,
                approved=fingerprint,
                before_write=before_write,
            )
        )
        return self.current_status()

    async def async_preview_approval(self) -> DirectoryProposal:
        """Recalculate the full proposal and arm its one-use fingerprint."""

        async def preview() -> DirectoryProposal:
            self._approval = None
            proposal = await self._evaluate()
            if proposal.waiting:
                self._approval = proposal.fingerprint
            return proposal

        return await self._operation(preview)

    async def async_approve(
        self, fingerprint: str, *, before_write: Callable[[], None] | None = None
    ) -> DirectoryStatus:
        """Consume an approval and execute the normal confirmation sequence."""

        async def approve() -> DirectoryStatus:
            armed, self._approval = self._approval, None
            if armed is None or fingerprint != armed:
                raise SyncError("directory_changed")
            return await self._sync(approved=fingerprint, before_write=before_write)

        return await self._operation(approve)

    async def async_disable(
        self,
        *,
        withdraw: bool | None = True,
        before_write: Callable[[], None] | None = None,
    ) -> DirectoryStatus:
        """Persist the chosen off operation and complete it under the mutation lock."""

        async def disable() -> DirectoryStatus:
            config = await async_load_preview_config(self._hass)
            invalid = False
            try:
                mapping = await self._directory.async_load()
            except MappingError:
                invalid = True
                mapping = None
            provenance_lost = "managed" not in config["membership"] and (
                invalid
                or bool(mapping and mapping.initialized)
                or self._data["directory"]["state"] == "provenance_lost"
            )
            if not (
                invalid
                or config["membership"].get("managed")
                or (
                    mapping
                    and (mapping.enabled or mapping.pending_off or mapping.initialized)
                )
                or provenance_lost
            ):
                raise SyncError("directory_already_off")
            if mapping is None:
                connection = entry_connection(self._entry)
                mapping = DirectoryMapping(
                    connection.issuer if connection else None, {}
                )
            # A different choice may have been saved while the form was open.
            if (
                mapping.pending_off is not None
                and withdraw is not None
                and (mapping.pending_off == "withdraw") != withdraw
            ):
                raise SyncError("directory_off_pending")
            if provenance_lost and (
                mapping.pending_off == "withdraw"
                or (mapping.pending_off is None and withdraw)
            ):
                raise SyncError("provenance_lost")
            if before_write is not None:
                before_write()
            if mapping.pending_off is None:
                if withdraw is None:
                    raise SyncError("directory_already_off")
                action: OffAction = "withdraw" if withdraw else "keep"
                mapping = replace(
                    mapping, enabled=False, pending_off=action, suspect=frozenset()
                )
                try:
                    await self._directory.async_save(mapping, recover_invalid=True)
                except (MappingError, OSError):
                    # If the intent landed, show it even when save confirmation failed.
                    saved = await self._directory.async_load()
                    if saved and saved.pending_off:
                        self._enabled = self._mapping_problem = False
                        self._publish("error", "directory_off_pending")
                    raise
            self._enabled = self._mapping_problem = False
            self._publish("error", "directory_off_pending")
            self._connection_revision += 1
            self._reset_observations()
            return await self._resume_off()

        return await self._write_phase(disable)

    async def _resume_off(self) -> DirectoryStatus:
        mapping, config = await self._local()
        if mapping is None or mapping.pending_off is None:
            raise SyncError("directory_changed")
        if (
            mapping.pending_off == "withdraw"
            and mapping.initialized
            and "managed" not in config["membership"]
        ):
            raise SyncError("provenance_lost")
        self._publish("error", "directory_off_pending")
        next_config = withdraw_directory_roles(
            config, withdraw=mapping.pending_off == "withdraw"
        )
        if next_config != config:
            await self._save_config(next_config, previous=config)
        # A previous process may have crashed after writing config, before applying.
        await self._compile()
        await self._directory.async_save(
            replace(
                mapping,
                initialized=False,
                pending_off=None,
                links={},
                suspect=frozenset(),
            )
        )
        self._reset_observations()
        failure = self._apply_failure()
        return self._publish(*failure) if failure else self._publish("off")

    async def async_confirm_provenance(
        self, *, before_write: Callable[[], None] | None = None
    ) -> DirectoryStatus:
        """Treat existing roles as manually assigned after a detected downgrade."""

        async def confirm() -> DirectoryStatus:
            mapping, config = await self._local()
            if (
                mapping is None
                or not mapping.initialized
                or "managed" in config["membership"]
            ):
                raise SyncError("directory_provenance_not_needed")
            if before_write is not None:
                before_write()
            config["membership"]["managed"] = {}
            await self._save_config(config)
            self._reset_observations()
            status = self._publish("never" if mapping.enabled else "off")
            if mapping.enabled or mapping.pending_off:
                self.async_request()
            return status

        return await self._write_phase(confirm)
