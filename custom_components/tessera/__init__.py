"""Tessera — RBAC for Home Assistant.

Store -> Compiler -> native HA ``PolicyPermissions``. The store is the single
source of truth; the compiler projects it into native group policies. See
``docs/spec-phase1-core.md`` for the architecture.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.frontend import async_remove_panel
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.panel_custom import async_register_panel
from homeassistant.core import CoreState, HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.start import async_at_started
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonObjectType

from . import websocket as tessera_websocket
from ._user_helpers import _is_unmanaged_user
from ._vol import vol
from .auto_recompile import async_setup_auto_recompile
from .compiler import compile_policies
from .config_flow import (
    set_floor_grant,
    set_label_grant,
    set_user_membership,
    status_placeholders,
)
from .const import DOMAIN, MODE_OFF, MODES
from .controller import (
    Effective,
    EntryStatus,
    Trigger,
    _target,
    async_restore_removed_entry,
    count_global_read_users,
    get_controller,
    mode_applied,
)
from .d9_gate import compute_component_ack_target, evaluate_d9_gate
from .directory.store import DirectoryMapping, DirectoryStore, MappingError
from .directory.sync import (
    DirectorySync,
    SyncError,
    directory_status,
    withdraw_directory_roles,
)
from .linter import lint_cross_role
from .mode_manager import compute_enforce_plan
from .resolver import AreaEntityResolver
from .restore_run import RecoveryWriter
from .runtime_state import Mode
from .schema import (
    D9AckData,
    TesseraConfigData,
    TesseraPolicyData,
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
    validate_config_data,
    validate_policy_data,
)
from .store import (
    REPAIR_STORAGE_REPLACED,
    ConfigSaveFailed,
    StoredModelSchemaError,
    TesseraStore,
    async_load_editable_policy,
    async_policy_missing,
    mutation_lock,
)
from .targets import (
    GRANT_FIELDS,
    EffectivePolicy,
    Kind,
    async_load_effective_policy,
    clear_grants_review,
    clear_suspended,
    read_markers,
    stamp_import,
)
from .write_plan import PlanRefused, plan_apply

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import ServiceCall, ServiceResponse

LOGGER = logging.getLogger(__name__)
SERVICE_RECOMPILE = "recompile"
SERVICE_SYNC_DIRECTORY = "sync_directory"
SERVICE_ACK_COMPONENT = "acknowledge_component"
SERVICE_REVOKE_COMPONENT_ACK = "revoke_component_ack"
SERVICE_COMPONENT_SCHEMA = vol.Schema({vol.Required("domain"): cv.string})
SERVICE_SET_MEMBERSHIP = "set_membership"
SERVICE_SET_MEMBERSHIP_SCHEMA = vol.Schema(
    {
        vol.Required("user_id"): cv.string,
        vol.Required("role_ids"): vol.All(cv.ensure_list, [cv.string]),
    }
)
SERVICE_SET_FLOOR_GRANT = "set_floor_grant"
SERVICE_SET_FLOOR_GRANT_SCHEMA = vol.Schema(
    {
        vol.Required("floor_id"): cv.string,
        vol.Required("role_id"): cv.string,
        vol.Required("read"): cv.boolean,
        vol.Required("control"): cv.boolean,
    }
)
SERVICE_SET_LABEL_GRANT = "set_label_grant"
SERVICE_SET_LABEL_GRANT_SCHEMA = vol.Schema(
    {
        vol.Required("label_id"): cv.string,
        vol.Required("role_id"): cv.string,
        vol.Required("read"): cv.boolean,
        vol.Required("control"): cv.boolean,
    }
)
SERVICE_CLEAR_SUSPENDED_GRANTS = "clear_suspended_grants"
SERVICE_IMPORT = "import"
SERVICE_IMPORT_SCHEMA = vol.Schema(
    {
        vol.Optional("roles"): dict,
        vol.Optional("memberships"): dict,
        vol.Optional("area_grants"): dict,
        vol.Optional("floor_grants"): dict,
        vol.Optional("entity_overrides"): dict,
        vol.Optional("label_grants"): dict,
    }
)
SERVICE_PREFLIGHT = "preflight"
SERVICE_SET_MODE = "set_mode"
SERVICE_SET_MODE_SCHEMA = vol.Schema({vol.Required("mode"): vol.In(sorted(MODES))})
# Bookkeeping sentinels stored in the domain bucket alongside per-entry dicts.
# Their values are non-dict (bool), so the isinstance(dict) filter in
# _has_loaded_entries cleanly distinguishes them from real entry data.
DATA_SERVICE_REGISTERED = "__recompile_service_registered"
DATA_ACK_SERVICES_REGISTERED = "__ack_services_registered"
DATA_WEBSOCKET_REGISTERED = "__websocket_registered"
DATA_PANEL_REGISTERED = "__panel_registered"
DATA_MEMBERSHIP_SERVICE_REGISTERED = "__membership_service_registered"
DATA_FLOOR_GRANT_SERVICE_REGISTERED = "__floor_grant_service_registered"
DATA_LABEL_GRANT_SERVICE_REGISTERED = "__label_grant_service_registered"
DATA_CLEAR_SUSPENDED_GRANTS_REGISTERED = "__clear_suspended_grants_registered"
DATA_IMPORT_SERVICE_REGISTERED = "__import_service_registered"
DATA_PREFLIGHT_SERVICE_REGISTERED = "__preflight_service_registered"
DATA_SET_MODE_SERVICE_REGISTERED = "__set_mode_service_registered"
PANEL_URL_PATH = "tessera"
PANEL_WEBCOMPONENT = "tessera-matrix-panel"
PANEL_STATIC_URL = "/tessera_static/tessera-panel.js"
PANEL_STATIC_DIR = Path(__file__).parent / "static"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tessera from a config entry.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry being set up.

    Returns:
        ``True`` once setup succeeds.
    """
    domain_data = _domain_data(hass)
    entry_data: dict[str, Any] = {"store": TesseraStore(hass), "config_entry": entry}
    domain_data[entry.entry_id] = entry_data
    _register_recompile_service(hass)
    _register_ack_services(hass)
    _register_membership_service(hass)
    _register_floor_grant_service(hass)
    _register_label_grant_service(hass)
    _register_import_service(hass)
    _register_clear_suspended_grants_service(hass)
    _register_preflight_service(hass)
    _register_set_mode_service(hass)
    if isinstance(hass, HomeAssistant):
        entry_data["directory_sync"] = DirectorySync(hass, entry, entry_data)
        _register_directory_service(hass)
    _register_websocket_api(hass)
    await _async_register_matrix_panel(hass)
    # A partial of the coroutine function, not a lambda: HA's Debouncer
    # classifies its job by the callable, and a lambda returning a coroutine is
    # run as a plain executor job whose coroutine is never awaited.
    async_setup_auto_recompile(
        hass,
        entry.async_on_unload,
        partial(_auto_recompile, hass, entry.entry_id),
        state_targets=lambda: entry_data.get("state_grant_targets", frozenset()),
    )
    async with mutation_lock(hass):
        if hass.state in (CoreState.not_running, CoreState.starting):

            async def _after_start(_hass: HomeAssistant) -> None:
                await _auto_recompile(_hass, entry.entry_id, after_start=True)

            entry.async_on_unload(async_at_started(hass, _after_start))
        await _compile_for_mode_safely(
            hass, entry.entry_id, entry_data, trigger="startup"
        )
        if isinstance(job := entry_data.get("directory_sync"), DirectorySync):
            await job.async_load_status()
    if isinstance(job, DirectorySync):
        job.async_start()
    return True


async def _auto_recompile(
    hass: HomeAssistant, entry_id: str, *, after_start: bool = False
) -> None:
    """Recompile one entry after a registry or user change (debounced caller).

    Runs under ``mutation_lock`` like every other mode-handling path. A loaded
    entry can recompile while the desired mode is still unknown.
    """
    async with mutation_lock(hass):
        entry_data = _domain_data(hass).get(entry_id)
        if not isinstance(entry_data, dict):
            return
        if not after_start and entry_data.get("mode") == MODE_OFF:
            return
        await _compile_for_mode_safely(hass, entry_id, entry_data, trigger="auto")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stop entry callbacks and restore access when the entry is disabled."""
    domain_data = _domain_data(hass)
    await _stop_directory(domain_data.get(entry.entry_id))
    async with mutation_lock(hass):
        entry_data = domain_data.get(entry.entry_id)
        if isinstance(entry_data, dict):
            controller = get_controller(hass, entry.entry_id, entry_data)
            if entry.disabled_by is not None:
                status = await controller.set_mode("monitor")
                if not mode_applied(status, "monitor"):
                    controller.lifecycle_restore_failed(status["reason"])
                    if (status["effective"], status["reason"]) != (
                        "restore_pending",
                        "restart_required",
                    ):
                        raise await _status_error(
                            hass,
                            "mode_not_reached",
                            status["effective"],
                            status["reason"],
                        )
            await controller.shutdown()
        domain_data.pop(entry.entry_id, None)
    _remove_idle_entry_services(hass, domain_data)
    return True


def _remove_idle_entry_services(
    hass: HomeAssistant, domain_data: dict[str, Any]
) -> None:
    if not _has_loaded_entries(domain_data):
        if domain_data.pop(DATA_PANEL_REGISTERED, None) is True:
            async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
        hass.services.async_remove(DOMAIN, SERVICE_RECOMPILE)
        hass.services.async_remove(DOMAIN, SERVICE_ACK_COMPONENT)
        hass.services.async_remove(DOMAIN, SERVICE_REVOKE_COMPONENT_ACK)
        hass.services.async_remove(DOMAIN, SERVICE_SET_MEMBERSHIP)
        hass.services.async_remove(DOMAIN, SERVICE_SET_FLOOR_GRANT)
        hass.services.async_remove(DOMAIN, SERVICE_SET_LABEL_GRANT)
        hass.services.async_remove(DOMAIN, SERVICE_IMPORT)
        hass.services.async_remove(DOMAIN, SERVICE_CLEAR_SUSPENDED_GRANTS)
        hass.services.async_remove(DOMAIN, SERVICE_PREFLIGHT)
        hass.services.async_remove(DOMAIN, SERVICE_SET_MODE)
        if domain_data.pop("__directory_service_registered", None):
            hass.services.async_remove(DOMAIN, SERVICE_SYNC_DIRECTORY)
        domain_data.pop(DATA_SERVICE_REGISTERED, None)
        domain_data.pop(DATA_ACK_SERVICES_REGISTERED, None)
        domain_data.pop(DATA_MEMBERSHIP_SERVICE_REGISTERED, None)
        domain_data.pop(DATA_FLOOR_GRANT_SERVICE_REGISTERED, None)
        domain_data.pop(DATA_LABEL_GRANT_SERVICE_REGISTERED, None)
        domain_data.pop(DATA_IMPORT_SERVICE_REGISTERED, None)
        domain_data.pop(DATA_CLEAR_SUSPENDED_GRANTS_REGISTERED, None)
        domain_data.pop(DATA_PREFLIGHT_SERVICE_REGISTERED, None)
        domain_data.pop(DATA_SET_MODE_SERVICE_REGISTERED, None)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Restore native access before removing directory roles and metadata."""
    await _stop_directory(_domain_data(hass).get(entry.entry_id))
    async with mutation_lock(hass):
        domain_data = _domain_data(hass)
        entry_data = domain_data.pop(entry.entry_id, None)
        if isinstance(entry_data, dict):
            # HA removes an entry even when unloading it failed. A queued
            # recompile from that entry must not rebind anyone after removal.
            await get_controller(hass, entry.entry_id, entry_data).shutdown()
            _remove_idle_entry_services(hass, domain_data)
        clear_grants_review(hass, entry.entry_id)
        try:
            result = await async_restore_removed_entry(hass, entry.entry_id)
            if result.status != "restored" and (result.status, result.reason) != (
                "pending",
                "restart_required",
            ):
                raise await _status_error(
                    hass,
                    "mode_not_reached",
                    "restore_pending" if result.status == "pending" else "unknown",
                    result.reason,
                )
        except Exception:
            # Preserve S2 cleanup after a failed restore if there is no
            # directory-owned membership to account for during recovery.
            try:
                await _remove_directory(hass, restored=False)
            except (HomeAssistantError, OSError, ValueError):
                LOGGER.warning("Tessera directory cleanup could not be confirmed")
            raise
        await _remove_directory(hass, restored=True)


async def _remove_directory(hass: HomeAssistant, *, restored: bool) -> None:
    store = TesseraStore(hass)
    config = await store.async_load_config()
    if config["membership"].get("managed"):
        if not restored:
            return
        next_config = withdraw_directory_roles(config, withdraw=True)
        if not await store.async_save_config_confirmed(next_config):
            raise ConfigSaveFailed
    await DirectoryStore(hass).async_remove()


async def _stop_directory(entry_data: object) -> None:
    if isinstance(entry_data, dict) and isinstance(
        job := entry_data.get("directory_sync"), DirectorySync
    ):
        await job.async_stop()


def _register_directory_service(hass: HomeAssistant) -> None:
    domain_data = _domain_data(hass)
    if domain_data.get("__directory_service_registered"):
        return

    async def handle(_call: ServiceCall) -> None:
        jobs = [
            data["directory_sync"]
            for data in domain_data.values()
            if isinstance(data, dict)
            and isinstance(data.get("directory_sync"), DirectorySync)
        ]
        if not jobs:
            raise HomeAssistantError(
                "directory_sync_failed",
                translation_domain=DOMAIN,
                translation_key="directory_sync_failed",
            )
        for job in jobs:
            try:
                status = await job.async_sync()
            except SyncError:
                status = {"state": "error"}
            if status["state"] not in ("ok", "never"):
                key = {
                    "off": "directory_sync_off",
                    "waiting_approval": "directory_sync_waiting",
                    "saved_not_applied": "directory_sync_unapplied",
                    "provenance_lost": "directory_sync_provenance",
                }.get(status["state"], "directory_sync_failed")
                raise HomeAssistantError(
                    key, translation_domain=DOMAIN, translation_key=key
                )

    async_register_admin_service(
        hass, DOMAIN, SERVICE_SYNC_DIRECTORY, handle, schema=vol.Schema({})
    )
    domain_data["__directory_service_registered"] = True


async def _report_unapplied(
    hass: HomeAssistant, statuses: list[EntryStatus], *, mode: Mode | None = None
) -> None:
    """Report the first unapplied result after every entry has been processed."""
    for status in statuses:
        if not mode_applied(
            status, mode if mode is not None else status["desired_mode"]
        ):
            raise await _status_error(
                hass,
                "mode_not_reached" if mode is not None else "saved_not_applied",
                status["effective"],
                status["reason"],
            )


async def _status_error(
    hass: HomeAssistant, key: str, effective: Effective, reason: str | None
) -> HomeAssistantError:
    placeholders = await status_placeholders(hass, effective, reason)
    return HomeAssistantError(
        f"{placeholders['effective']}. {placeholders['reason']}",
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def _register_recompile_service(hass: HomeAssistant) -> None:
    """Register the admin-only recompile service once per HA instance."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_SERVICE_REGISTERED) is True:
        return

    async def _handle_recompile(call: ServiceCall) -> None:
        """Recompile every loaded Tessera entry for its current mode.

        The controller also recovers pending work before reconciling the mode.
        """
        del call  # parameterless service; the call carries no Tessera input
        # Same lock as every other mode-changing path: without it a recompile
        # that read ``enforce`` could finish applying *after* a concurrent
        # ``set_mode off`` had restored, leaving native auth enforced behind a
        # config that says off.
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            for key, entry_data in list(_domain_data(hass).items()):
                if key == DATA_SERVICE_REGISTERED or not isinstance(entry_data, dict):
                    continue
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
        await _report_unapplied(hass, statuses)

    async_register_admin_service(hass, DOMAIN, SERVICE_RECOMPILE, _handle_recompile)
    domain_data[DATA_SERVICE_REGISTERED] = True


def _register_set_mode_service(hass: HomeAssistant) -> None:
    """Register the admin-only mode-switch service once per HA instance."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_SET_MODE_SERVICE_REGISTERED) is True:
        return

    async def _handle_set_mode(call: ServiceCall) -> None:
        mode = cast(Mode, call.data["mode"])
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                statuses.append(
                    await get_controller(hass, key, entry_data).set_mode(mode)
                )
        await _report_unapplied(hass, statuses, mode=mode)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_MODE,
        _handle_set_mode,
        schema=SERVICE_SET_MODE_SCHEMA,
    )
    domain_data[DATA_SET_MODE_SERVICE_REGISTERED] = True


def _register_ack_services(hass: HomeAssistant) -> None:
    """Register the admin-only D9 ack services once per HA instance.

    A D9 ack is a deliberate admin override of an auth-touching component's
    enforce veto, so both services are gated through HA's
    ``async_register_admin_service`` (the caller must be an admin). The one
    inherited caveat is HA platform behaviour: a context-less/internal service
    call (no ``context.user_id``) skips HA's admin check — but reaching that
    still requires admin rights elsewhere (e.g. editing an automation).
    """
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_ACK_SERVICES_REGISTERED) is True:
        return

    async def _handle_acknowledge(call: ServiceCall) -> None:
        domain = str(call.data["domain"])
        target = await compute_component_ack_target(hass, domain)  # type: ignore[arg-type]
        if target is None:
            raise HomeAssistantError(
                f"Cannot acknowledge unknown or non-disk component: {domain}"
            )

        accepted_at = dt_util.utcnow().isoformat()
        ack: D9AckData = {
            "version": target["version"],
            "content_hash": target["content_hash"],
            "accepted_at": accepted_at,
        }
        # The acknowledgement is saved for every entry. Report any unapplied
        # result after all entries have had a chance to reconcile their mode.
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                config = await store.async_load_config()
                config["d9_acks"] = {**config["d9_acks"], domain: ack}
                await store.async_save_config(config)
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
                LOGGER.warning(
                    "Tessera D9 component ack recorded: domain=%s version=%s",
                    domain,
                    target["version"],
                )
        await _report_unapplied(hass, statuses)

    async def _handle_revoke(call: ServiceCall) -> None:
        domain = str(call.data["domain"])
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                config = await store.async_load_config()
                revoked_ack = config["d9_acks"].get(domain)
                config["d9_acks"] = {
                    ack_domain: ack_entry
                    for ack_domain, ack_entry in config["d9_acks"].items()
                    if ack_domain != domain
                }
                await store.async_save_config(config)
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
                LOGGER.warning(
                    "Tessera D9 component ack revoked: domain=%s version=%s",
                    domain,
                    revoked_ack.get("version") if revoked_ack is not None else None,
                )
        await _report_unapplied(hass, statuses)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_ACK_COMPONENT,
        _handle_acknowledge,
        schema=SERVICE_COMPONENT_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REVOKE_COMPONENT_ACK,
        _handle_revoke,
        schema=SERVICE_COMPONENT_SCHEMA,
    )
    domain_data[DATA_ACK_SERVICES_REGISTERED] = True


def _register_membership_service(hass: HomeAssistant) -> None:
    """Register the admin-only user membership writer once per HA instance."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_MEMBERSHIP_SERVICE_REGISTERED) is True:
        return

    async def _handle_set_membership(call: ServiceCall) -> None:
        user_id = str(call.data["user_id"])
        role_ids = [str(role_id) for role_id in call.data["role_ids"]]
        await _assert_membership_target_user(hass, user_id)

        prepared_configs: list[
            tuple[str, dict[str, Any], TesseraStore, TesseraConfigData]
        ]
        prepared_configs = []
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                config = await store.async_load_config()
                next_config = set_user_membership(config, user_id, role_ids)
                prepared_configs.append((key, entry_data, store, next_config))

            for key, entry_data, store, next_config in prepared_configs:
                if not await store.async_save_config_confirmed(next_config):
                    if isinstance(
                        job := entry_data.get("directory_sync"), DirectorySync
                    ):
                        job.async_mark_apply_pending()
                    raise ConfigSaveFailed
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
                LOGGER.warning(
                    "Tessera user membership updated: user_id=%s role_ids=%s",
                    user_id,
                    sorted(set(role_ids)),
                )
        await _report_unapplied(hass, statuses)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_MEMBERSHIP,
        _handle_set_membership,
        schema=SERVICE_SET_MEMBERSHIP_SCHEMA,
    )
    domain_data[DATA_MEMBERSHIP_SERVICE_REGISTERED] = True


def _register_floor_grant_service(hass: HomeAssistant) -> None:
    """Register the admin-only floor grant writer once per HA instance."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_FLOOR_GRANT_SERVICE_REGISTERED) is True:
        return

    async def _handle_set_floor_grant(call: ServiceCall) -> None:
        floor_id = str(call.data["floor_id"])
        role_id = str(call.data["role_id"])
        read = bool(call.data["read"])
        control = bool(call.data["control"])
        _assert_floor_exists(hass, floor_id)

        prepared_policies: list[
            tuple[str, dict[str, Any], TesseraStore, TesseraPolicyData]
        ]
        prepared_policies = []
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            markers = read_markers(hass)
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                config = await store.async_load_config()
                policy = await async_load_editable_policy(store)
                next_policy = set_floor_grant(
                    config,
                    policy,
                    floor_id=floor_id,
                    role_id=role_id,
                    read=read,
                    control=control,
                    markers=markers,
                )
                prepared_policies.append((key, entry_data, store, next_policy))

            for key, entry_data, store, next_policy in prepared_policies:
                await store.async_save_policy(next_policy)
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
                clear_grants_review(hass, key)
                LOGGER.warning(
                    "Tessera floor grant updated: "
                    "floor_id=%s role_id=%s read=%s control=%s",
                    floor_id,
                    role_id,
                    read,
                    control,
                )
        await _report_unapplied(hass, statuses)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_FLOOR_GRANT,
        _handle_set_floor_grant,
        schema=SERVICE_SET_FLOOR_GRANT_SCHEMA,
    )
    domain_data[DATA_FLOOR_GRANT_SERVICE_REGISTERED] = True


def _register_label_grant_service(hass: HomeAssistant) -> None:
    """Register the admin-only label grant writer once per HA instance."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_LABEL_GRANT_SERVICE_REGISTERED) is True:
        return

    async def _handle_set_label_grant(call: ServiceCall) -> None:
        label_id = str(call.data["label_id"])
        role_id = str(call.data["role_id"])
        read = bool(call.data["read"])
        control = bool(call.data["control"])
        _assert_label_exists(hass, label_id)

        prepared_policies: list[
            tuple[str, dict[str, Any], TesseraStore, TesseraPolicyData]
        ]
        prepared_policies = []
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            markers = read_markers(hass)
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                config = await store.async_load_config()
                policy = await async_load_editable_policy(store)
                next_policy = set_label_grant(
                    config,
                    policy,
                    label_id=label_id,
                    role_id=role_id,
                    read=read,
                    control=control,
                    markers=markers,
                )
                prepared_policies.append((key, entry_data, store, next_policy))

            for key, entry_data, store, next_policy in prepared_policies:
                await store.async_save_policy(next_policy)
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
                clear_grants_review(hass, key)
                LOGGER.warning(
                    "Tessera label grant updated: "
                    "label_id=%s role_id=%s read=%s control=%s",
                    label_id,
                    role_id,
                    read,
                    control,
                )
        await _report_unapplied(hass, statuses)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_LABEL_GRANT,
        _handle_set_label_grant,
        schema=SERVICE_SET_LABEL_GRANT_SCHEMA,
    )
    domain_data[DATA_LABEL_GRANT_SERVICE_REGISTERED] = True


def _register_clear_suspended_grants_service(hass: HomeAssistant) -> None:
    """Register the admin-only service for deleting suspended grant rows."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_CLEAR_SUSPENDED_GRANTS_REGISTERED) is True:
        return

    async def _handle_clear_suspended_grants(_call: ServiceCall) -> None:
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            for entry_id, entry_data in list(domain_data.items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                stored = await async_load_editable_policy(store)
                updated, removed = clear_suspended(stored, read_markers(hass))
                if removed:
                    await store.async_save_policy(updated)
                statuses.append(
                    await _compile_for_mode_safely(hass, entry_id, entry_data)
                )
                clear_grants_review(hass, entry_id)
        await _report_unapplied(hass, statuses)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CLEAR_SUSPENDED_GRANTS,
        _handle_clear_suspended_grants,
        schema=vol.Schema({}),
    )
    domain_data[DATA_CLEAR_SUSPENDED_GRANTS_REGISTERED] = True


def _register_import_service(hass: HomeAssistant) -> None:
    """Register the admin-only declarative model-import service once per instance.

    ``tessera.import`` provisions the whole model in one idempotent call — the
    surface substitute while role/floor/membership editors are not yet in the
    panel/options-flow. Each PROVIDED dimension REPLACES that dimension
    declaratively; omitted dimensions are preserved. Operational fields (``mode``,
    ``membership.by_group``, ``d9_acks``, staging flags) are preserved —
    import provisions the *model*, never the enforcement switch. It is fail-closed
    (schema + role-reference validation over ALL entries before the first save)
    and routes through the same guarded ``_compile_for_mode_safely`` path.
    """
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_IMPORT_SERVICE_REGISTERED) is True:
        return

    async def _handle_import(call: ServiceCall) -> None:
        try:
            await _import(call)
        except MappingError as err:
            raise HomeAssistantError(
                err.code, translation_domain=DOMAIN, translation_key=err.code
            ) from None

    async def _import(call: ServiceCall) -> None:
        payload: Mapping[str, Any] = call.data
        statuses: list[EntryStatus] = []
        async with mutation_lock(hass):
            backups: list[tuple[TesseraStore, StoredModelSchemaError]] = []
            prepared: list[
                tuple[
                    str,
                    dict[str, Any],
                    TesseraStore,
                    TesseraConfigData,
                    TesseraPolicyData,
                    DirectoryMapping | None,
                    DirectoryMapping | None,
                ]
            ]
            prepared = []
            kinds = [kind for kind, field in GRANT_FIELDS.items() if field in payload]
            markers = read_markers(hass) if kinds else None
            for key, entry_data in list(_domain_data(hass).items()):
                if not isinstance(entry_data, dict):
                    continue
                store = cast(TesseraStore, entry_data["store"])
                try:
                    config = await store.async_load_config()
                except StoredModelSchemaError as err:
                    backups.append((store, err))
                    config = default_config_data()
                try:
                    policy = await store.async_load_policy()
                except StoredModelSchemaError as err:
                    backups.append((store, err))
                    policy = default_policy_data()
                next_config, next_policy = _import_model(config, policy, payload)
                old_roles, new_roles = set(config["roles"]), set(next_config["roles"])
                removed, added = old_roles - new_roles, new_roles - old_roles
                _assert_import_roles_resolve(next_config, next_policy)
                if markers is not None:
                    next_policy = stamp_import(next_policy, kinds, markers)
                before, after = None, None
                if isinstance(hass, HomeAssistant) and (removed or added):
                    mapping = await DirectoryStore(hass).async_load()
                    if mapping is not None:
                        without_added = mapping.without_roles(added)
                        without_removed = without_added.without_roles(removed)
                        before = without_added if without_added != mapping else None
                        after = (
                            without_removed
                            if without_removed != without_added
                            else None
                        )
                prepared.append(
                    (key, entry_data, store, next_config, next_policy, before, after)
                )

            for store, error in backups:
                await store.async_backup_invalid_model(error)
            for (
                key,
                entry_data,
                store,
                next_config,
                next_policy,
                before,
                after,
            ) in prepared:
                if before is not None:
                    await DirectoryStore(hass).async_save(before)
                try:
                    if not await store.async_save_config_confirmed(next_config):
                        raise ConfigSaveFailed
                    await store.async_save_policy(next_policy)
                    if after is not None:
                        await DirectoryStore(hass).async_save(after)
                except (HomeAssistantError, OSError, ValueError, RuntimeError):
                    if isinstance(
                        job := entry_data.get("directory_sync"), DirectorySync
                    ):
                        job.async_mark_apply_pending()
                    raise
                if (before is not None or after is not None) and isinstance(
                    job := entry_data.get("directory_sync"), DirectorySync
                ):
                    job.async_request()
                statuses.append(await _compile_for_mode_safely(hass, key, entry_data))
                LOGGER.warning(
                    "Tessera model imported: roles=%d memberships=%d area_grants=%d "
                    "floor_grants=%d label_grants=%d entity_overrides=%d",
                    len(next_config["roles"]),
                    len(next_config["membership"]["by_user"]),
                    sum(len(m) for m in next_policy["area_grants"].values()),
                    sum(len(m) for m in next_policy["floor_grants"].values()),
                    sum(len(m) for m in next_policy["label_grants"].values()),
                    sum(len(m) for m in next_policy["entity_overrides"].values()),
                )
            await _report_unapplied(hass, statuses)
            if statuses and (registry := hass.data.get(ir.DATA_REGISTRY)) is not None:
                registry.async_delete(DOMAIN, REPAIR_STORAGE_REPLACED)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_IMPORT,
        _handle_import,
        schema=SERVICE_IMPORT_SCHEMA,
    )
    domain_data[DATA_IMPORT_SERVICE_REGISTERED] = True


def _import_model(
    config: TesseraConfigData, policy: TesseraPolicyData, payload: Mapping[str, Any]
) -> tuple[TesseraConfigData, TesseraPolicyData]:
    """Replace supplied dimensions and drop only directory-owned role assignments."""
    next_config = validate_config_data(config)
    membership = next_config["membership"]
    if "roles" in payload:
        proposed = validate_config_data({**next_config, "roles": payload["roles"]})
        promoted = {
            role
            for role, details in proposed["roles"].items()
            if details.get("is_admin")
            and not config["roles"].get(role, {}).get("is_admin")
        }
        if any(
            promoted.intersection(roles)
            for roles in membership.get("managed", {}).values()
        ):
            raise HomeAssistantError(
                "managed_role_admin",
                translation_domain=DOMAIN,
                translation_key="managed_role_admin",
            )
        removed = config["roles"].keys() - proposed["roles"].keys()
        managed = membership.get("managed", {})
        for user, roles in list(managed.items()):
            dropped = removed.intersection(roles)
            if dropped:
                remaining = [role for role in roles if role not in dropped]
                if remaining:
                    managed[user] = remaining
                else:
                    del managed[user]
                kept = [
                    role for role in membership["by_user"][user] if role not in dropped
                ]
                if kept:
                    membership["by_user"][user] = kept
                else:
                    del membership["by_user"][user]
        for group, roles in list(membership["by_group"].items()):
            if removed.intersection(roles):
                remaining = [role for role in roles if role not in removed]
                if remaining:
                    membership["by_group"][group] = remaining
                else:
                    del membership["by_group"][group]
        next_config["roles"] = proposed["roles"]
    if "memberships" in payload:
        membership["by_user"] = payload["memberships"]
        if "managed" in membership:
            membership["managed"] = {}
    return validate_config_data(next_config), _import_into_policy(policy, payload)


def _import_into_policy(
    policy: TesseraPolicyData, payload: Mapping[str, Any]
) -> TesseraPolicyData:
    """Return policy with provided grant dimensions replaced (declarative)."""
    next_policy = validate_policy_data(policy)
    if "area_grants" in payload:
        next_policy["area_grants"] = payload["area_grants"]
    if "floor_grants" in payload:
        next_policy["floor_grants"] = payload["floor_grants"]
    if "entity_overrides" in payload:
        next_policy["entity_overrides"] = payload["entity_overrides"]
    if "label_grants" in payload:
        next_policy["label_grants"] = payload["label_grants"]
    return validate_policy_data(next_policy)


def _assert_import_roles_resolve(
    config: TesseraConfigData, policy: TesseraPolicyData
) -> None:
    """Fail closed if any imported grant or membership references an unknown role."""
    known = set(config["roles"])
    for name, matrix in (
        ("area_grants", policy["area_grants"]),
        ("floor_grants", policy["floor_grants"]),
        ("label_grants", policy["label_grants"]),
        ("entity_overrides", policy["entity_overrides"]),
    ):
        for target, role_map in matrix.items():
            unknown = sorted(role for role in role_map if role not in known)
            if unknown:
                raise TesseraSchemaError(
                    f"import: policy.{name}.{target} references unknown roles: "
                    f"{unknown}"
                )
    for role_ids in config["membership"]["by_user"].values():
        unknown = sorted(role for role in role_ids if role not in known)
        if unknown:
            raise TesseraSchemaError(
                f"import: membership references unknown roles: {unknown}"
            )


def _register_preflight_service(hass: HomeAssistant) -> None:
    """Register the admin-only, read-only enforce-preflight service once per instance.

    Provisioning tells you nothing about whether ``enforce`` would actually succeed.
    ``tessera.preflight`` runs the full enforce-planning pipeline READ-ONLY (no native
    write, no mode change) and returns it as a service response: the would-enforce
    verdict, the complete D9 component breakdown (which components would veto and why —
    the enforce-readiness blocker list), the cross-role linter conflicts, a model
    summary, and the count of inactive group mappings. Registered directly with
    ``supports_response`` and a manual admin gate,
    because HA's ``async_register_admin_service`` cannot return a response.
    """
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_PREFLIGHT_SERVICE_REGISTERED) is True:
        return

    async def _handle_preflight(call: ServiceCall) -> ServiceResponse:
        # Admin gate mirrors homeassistant.helpers.service._async_admin_handler; this
        # read-only diagnostic exposes the RBAC model plus a custom-component scan.
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None:
                raise UnknownUser(context=call.context)
            if not user.is_admin:
                raise Unauthorized(context=call.context)

        async with mutation_lock(hass):
            entry_data = next(
                (
                    data
                    for data in _domain_data(hass).values()
                    if isinstance(data, dict) and "store" in data
                ),
                None,
            )
            if entry_data is None:
                raise HomeAssistantError("Tessera is not loaded")
            store = cast(TesseraStore, entry_data["store"])
            config = await store.async_load_config()
            runtime = await store.async_load_runtime()
            missing = await async_policy_missing(store, runtime)
            effective = (
                EffectivePolicy(default_policy_data(), (), ())
                if missing
                else await async_load_effective_policy(hass, store)
            )
            policy = effective.policy
            resolver = AreaEntityResolver.from_hass(hass)
            compiled = compile_policies(config, policy, resolver)
            lint = lint_cross_role(config, policy, resolver, compiled=compiled)
            # Compute the verdict against the same filtered policy snapshot.
            admin = runtime["admin"] if isinstance(runtime, dict) else {}
            plan = await compute_enforce_plan(
                hass, store, admin, config=config, effective=effective
            )
            # Enumerate all components; the plan stops at the first blocker.
            d9 = await evaluate_d9_gate(hass, config, self_domain=DOMAIN)  # type: ignore[arg-type]
            response = _preflight_response(config, policy, compiled, plan, d9, lint)
            status = _surface_status(entry_data, config, effective)
            refused = "policy_missing" if missing else None
            try:
                native = await RecoveryWriter(hass).read()
                status["global_read_users"] = count_global_read_users(native)
            except Exception as err:
                LOGGER.debug(
                    "Could not count HA read-only accounts (%s)", type(err).__name__
                )
            else:
                if not missing and not plan["blocked"]:
                    try:
                        plan_apply(
                            native,
                            _target(plan),
                            admin_revocations=plan["admin_revocations"],
                        )
                    except PlanRefused as err:
                        refused = err.reason
            if refused is not None:
                response.update(
                    would_enforce_succeed=False,
                    blocked_reason=refused,
                    blocked_detail=[],
                )
            if missing:
                status["effective"] = "unknown"
                status["reason"] = "policy_missing"
            response["global_read_users"] = status["global_read_users"]
            response["status"] = cast(JsonObjectType, status)
            response["directory"] = cast(
                JsonObjectType, directory_status(entry_data, config)
            )
            response["suspended"] = {
                kind: list(ids) for kind, ids in _suspended_by_kind(effective).items()
            }
            return response

    hass.services.async_register(
        DOMAIN,
        SERVICE_PREFLIGHT,
        _handle_preflight,
        schema=vol.Schema({}),
        supports_response=SupportsResponse.ONLY,
    )
    domain_data[DATA_PREFLIGHT_SERVICE_REGISTERED] = True


def _preflight_response(
    config: TesseraConfigData,
    policy: TesseraPolicyData,
    compiled: Mapping[str, Any],
    plan: Mapping[str, Any],
    d9: Mapping[str, Any],
    lint: Mapping[str, Any],
) -> JsonObjectType:
    """Build the redacted, JSON-safe enforce-preflight report."""
    d9_components = {
        domain: {
            "verdict": result["verdict"],
            "source": result["source"],
            "reason": result["reason"],
            "version": result["version"],
        }
        for domain, result in sorted(d9["by_component"].items())
    }
    lint_conflicts = [
        {
            "user": conflict["user_id"][:8],
            "entity_id": conflict["entity_id"],
            "exposing_roles": conflict["exposing_roles"],
            "restricting_roles": conflict["restricting_roles"],
            "level": conflict["level"],
            "severity": conflict["severity"],
        }
        for report in lint["users"].values()
        for conflict in report["conflicts"]
    ]
    return {
        "mode": config["mode"],
        "inactive_group_mappings": len(config["membership"]["by_group"]),
        "would_enforce_succeed": not plan["blocked"],
        "blocked_reason": plan["block_reason"],
        "blocked_detail": plan["block_detail"],
        "d9": {
            "enforce_blocked": d9["enforce_blocked"],
            "blocking": sorted(d9["blocking"]),
            "components": d9_components,
        },
        "lint": {
            "conflicts_total": lint["conflicts_total"],
            "blocking": lint["blocking_conflicts"],
            "conflicts": lint_conflicts,
        },
        "model": {
            "roles": sorted(config["roles"]),
            "members": len(config["membership"]["by_user"]),
            "floor_grants": sum(len(m) for m in policy["floor_grants"].values()),
            "area_grants": sum(len(m) for m in policy["area_grants"].values()),
            "label_grants": sum(len(m) for m in policy["label_grants"].values()),
            "entity_overrides": sum(
                len(m) for m in policy["entity_overrides"].values()
            ),
            "compiled_entities_per_role": {
                role: len(compiled[role]["entities"]["entity_ids"])
                for role in sorted(compiled)
            },
        },
    }


def _surface_status(
    entry_data: dict[str, Any], config: TesseraConfigData, effective: EffectivePolicy
) -> EntryStatus:
    """Report last observed native state with counts from the current policy."""
    status: EntryStatus | None = entry_data.get("status")
    if status is not None:
        return {
            **status,
            "suspended": len(effective.suspended),
            "unidentified": len(effective.unidentified),
        }
    return {
        "desired_mode": cast(Mode, config["mode"]),
        "effective": "unknown",
        "reason": "status_unavailable",
        "last_commit_at": None,
        "retry_at": None,
        "suspended": len(effective.suspended),
        "unidentified": len(effective.unidentified),
        "admin_unclear": 0,
        "users_without_group": 0,
        "global_read_users": 0,
    }


def _suspended_by_kind(effective: EffectivePolicy) -> dict[Kind, list[str]]:
    """List the suspended target IDs by matrix dimension."""
    suspended: dict[Kind, list[str]] = {kind: [] for kind in GRANT_FIELDS}
    for kind, target_id in effective.suspended:
        suspended[kind].append(target_id)
    return suspended


async def _assert_membership_target_user(hass: HomeAssistant, user_id: str) -> None:
    """Fail closed unless ``user_id`` is a managed HA user."""
    if not user_id:
        raise HomeAssistantError("Cannot set Tessera membership for empty user id")
    user = (await _users_by_id(hass)).get(user_id)
    if user is None:
        raise HomeAssistantError("Cannot set Tessera membership for an unknown user")
    if _is_unmanaged_user(user):
        raise HomeAssistantError(
            "Cannot set Tessera membership for owner or system-generated users"
        )


def _assert_floor_exists(hass: HomeAssistant, floor_id: str) -> None:
    """Fail closed unless ``floor_id`` exists in Home Assistant's floor registry."""
    if not floor_id:
        raise HomeAssistantError("Cannot set Tessera grant for empty floor id")
    from homeassistant.helpers import floor_registry as fr

    if fr.async_get(hass).async_get_floor(floor_id) is None:
        raise HomeAssistantError(
            f"Cannot set Tessera grant for unknown floor: {floor_id}"
        )


def _assert_label_exists(hass: HomeAssistant, label_id: str) -> None:
    """Fail closed unless ``label_id`` exists in Home Assistant's label registry."""
    if not label_id:
        raise HomeAssistantError("Cannot set Tessera grant for empty label id")
    from homeassistant.helpers import label_registry as lr

    if lr.async_get(hass).async_get_label(label_id) is None:
        raise HomeAssistantError(
            f"Cannot set Tessera grant for unknown label: {label_id}"
        )


def _register_websocket_api(hass: HomeAssistant) -> None:
    """Register Tessera's WebSocket API once per HA instance."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_WEBSOCKET_REGISTERED) is True:
        return

    tessera_websocket.async_register(hass)
    domain_data[DATA_WEBSOCKET_REGISTERED] = True


async def _async_register_matrix_panel(hass: HomeAssistant) -> None:
    """Register the Tessera custom panel and its static JS module."""
    domain_data = _domain_data(hass)
    if domain_data.get(DATA_PANEL_REGISTERED) is True:
        return
    if getattr(hass, "http", None) is None:
        LOGGER.debug("Skipping Tessera panel registration without HA HTTP server")
        return

    await hass.http.async_register_static_paths(
        [StaticPathConfig("/tessera_static", str(PANEL_STATIC_DIR), False)]
    )
    # Version-bust the module URL: HA serves the static panel behind a multi-hour
    # cache header at a fixed path, so without a per-version query browsers keep
    # the stale module after an update. The query changes each release; the static
    # handler ignores it and serves the file, so the browser refetches on bump.
    integration = await async_get_integration(hass, DOMAIN)
    module_url = f"{PANEL_STATIC_URL}?v={integration.version}"
    await async_register_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name=PANEL_WEBCOMPONENT,
        sidebar_title="Tessera",
        sidebar_icon="mdi:shield-account",
        module_url=module_url,
        require_admin=True,
        # NB: intentionally NOT config_panel_domain=DOMAIN. Registering the panel
        # as the domain's config panel shadows the options flow, so the "Configure"
        # button opens the matrix instead of the mode/roles settings (bug #26). The
        # panel stays reachable via its admin-only sidebar entry; "Configure" now
        # opens the options flow (mode selector + roles/grants).
    )
    domain_data[DATA_PANEL_REGISTERED] = True


async def _compile_for_mode_safely(
    hass: HomeAssistant,
    entry_id: str,
    entry_data: dict[str, Any],
    *,
    trigger: Trigger = "change",
) -> EntryStatus:
    """Run mode handling under the caller's mutation lock."""
    return await get_controller(hass, entry_id, entry_data).run(trigger)


async def _users_by_id(hass: HomeAssistant) -> dict[str, Any]:
    """Return HA users keyed by stable user id."""
    users_by_id: dict[str, Any] = {}
    for user in await hass.auth.async_get_users():
        user_id = getattr(user, "id", None)
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("managed users require a stable id")
        users_by_id[user_id] = user
    return users_by_id


def _domain_data(hass: HomeAssistant) -> dict[str, Any]:
    """Return the mutable Tessera domain data bucket."""
    return cast(dict[str, Any], hass.data.setdefault(DOMAIN, {}))


def _has_loaded_entries(domain_data: dict[str, Any]) -> bool:
    """Return whether the domain bucket still contains entry data.

    Entry-data values are dicts; bookkeeping sentinels are not, so the
    ``isinstance(value, dict)`` test already excludes them. The explicit
    ``key != DATA_SERVICE_REGISTERED`` guard is kept as defensive redundancy.
    """
    return any(
        key != DATA_SERVICE_REGISTERED and isinstance(value, dict)
        for key, value in domain_data.items()
    )
