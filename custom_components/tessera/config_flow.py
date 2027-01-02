"""Config flow for the Tessera integration."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from homeassistant import config_entries, data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.translation import async_get_translations

from ._vol import vol
from .const import DOMAIN, MODE_ENFORCE, MODE_MONITOR, MODE_OFF, MODES
from .controller import Effective, EntryStatus, get_controller, mode_applied
from .directory.authentik import (
    AuthentikError,
    Connection,
    DirectoryRead,
    async_read,
    discovery_url,
    origin,
)
from .directory.linking import OIDC_PROVIDER_TYPE
from .directory.models import GroupMapping
from .directory.preview import display_name, preview, preview_data, role_lines
from .directory.store import (
    DirectoryMapping,
    DirectoryStore,
    MappedGroup,
    MappingError,
    async_load_preview_config,
)
from .directory.sync import (
    DirectoryProposal,
    DirectoryStatus,
    DirectorySync,
    SyncError,
    assert_directory_unused,
    entry_connection,
)
from .monitor import compile_current, lint_current_preview, log_monitor_preview
from .resolver import AreaEntityResolver
from .runtime_state import Mode
from .schema import (
    PermissionLeaf,
    RoleData,
    TesseraConfigData,
    TesseraPolicyData,
    TesseraSchemaError,
    validate_config_data,
    validate_policy_data,
)
from .store import ConfigSaveFailed, TesseraStore, async_policy_missing, mutation_lock
from .targets import (
    Markers,
    async_load_effective_policy,
    clear_grants_review,
    read_markers,
    set_cell,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema({})
ACTION_SET_MODE = "set_mode"
ACTION_ADD_ROLE = "add_role"
ACTION_REMOVE_ROLE = "remove_role"
ACTION_ADD_AREA_GRANT = "add_area_grant"
ACTION_REMOVE_AREA_GRANT = "remove_area_grant"
ACTION_AUTHENTIK_CONNECT = "authentik_connect"
ACTION_AUTHENTIK_MAP = "authentik_map"
ACTION_AUTHENTIK_PREVIEW = "authentik_preview"
ACTION_AUTHENTIK_REMOVE = "authentik_remove"
ACTION_AUTHENTIK_ENABLE = "authentik_enable"
ACTION_AUTHENTIK_DISABLE = "authentik_disable"
ACTION_AUTHENTIK_APPROVE = "authentik_approve"
ACTION_AUTHENTIK_PROVENANCE = "authentik_provenance"
_DIRECTORY = "directory"
_DIRECTORY_TRANSLATION = f"component.{DOMAIN}.selector.directory_preview.options."
# Separator for the ``area::role`` keys used by the remove-grant selector.
GRANT_SEPARATOR = "::"


async def status_placeholders(
    hass: HomeAssistant, effective: Effective, reason: str | None
) -> dict[str, str]:
    """Describe the observed state and preserve the diagnostic codes."""
    strings = await async_get_translations(
        hass, hass.config.language, "selector", [DOMAIN]
    )

    def describe(section: str, code: str) -> str:
        # Escape literal hyphens separately so a reason with a colon has a
        # distinct selector key. Keep the unencoded code in the display.
        key = code.replace("-", "-h").replace(":", "-c")
        message = strings.get(
            f"component.{DOMAIN}.selector.status_{section}.options.{key}"
        )
        return f"{message} ({code})" if message else f"({code})"

    return {
        "effective": describe("effective", effective),
        "reason": describe("reason", reason or "status_unavailable"),
    }


def encode_grant(area_id: str, role_id: str) -> str:
    """Encode an area/role pair into a stable ``area::role`` selection key."""
    return f"{area_id}{GRANT_SEPARATOR}{role_id}"


def decode_grant(encoded_grant: str) -> tuple[str, str]:
    """Decode an ``area::role`` selection key into its area and role ids.

    Raises:
        TesseraSchemaError: If the key is not a well-formed ``area::role`` pair.
    """
    area_id, separator, role_id = encoded_grant.partition(GRANT_SEPARATOR)
    if not area_id or separator != GRANT_SEPARATOR or not role_id:
        raise TesseraSchemaError("area grant selection must use area::role")
    return area_id, role_id


def _role_options(config: TesseraConfigData) -> list[str]:
    """Return sorted role choices for forms."""
    return sorted(config["roles"])


def _area_grant_options(policy: TesseraPolicyData) -> list[str]:
    """Return stable grant choices encoded as area::role."""
    return [
        encode_grant(area_id, role_id)
        for area_id, role_map in sorted(policy["area_grants"].items())
        for role_id in sorted(role_map)
    ]


def set_mode(config: TesseraConfigData, mode: str) -> TesseraConfigData:
    """Return config with an updated mode after schema validation."""
    next_config = deepcopy(config)
    next_config["mode"] = mode
    return validate_config_data(next_config)


def add_role(
    config: TesseraConfigData,
    role_id: str,
    *,
    name: str = "",
    description: str = "",
) -> TesseraConfigData:
    """Return config with one role added or replaced."""
    next_config = deepcopy(config)
    if role_id in next_config["roles"]:
        raise TesseraSchemaError("role id already exists")
    role: RoleData = {}
    if name:
        role["name"] = name
    if description:
        role["description"] = description
    next_config["roles"][role_id] = role
    return validate_config_data(next_config)


def remove_role(
    config: TesseraConfigData, policy: TesseraPolicyData, role_id: str
) -> tuple[TesseraConfigData, TesseraPolicyData]:
    """Return config and policy with one role removed everywhere."""
    return remove_roles(config, policy, {role_id})


def remove_roles(
    config: TesseraConfigData, policy: TesseraPolicyData, roles: set[str]
) -> tuple[TesseraConfigData, TesseraPolicyData]:
    """Return config and policy with the specified roles removed everywhere."""
    next_config = validate_config_data(config)
    next_policy = validate_policy_data(policy)
    for role in roles:
        next_config["roles"].pop(role, None)
    for membership in (
        next_config["membership"]["by_user"],
        next_config["membership"]["by_group"],
        next_config["membership"].get("managed", {}),
    ):
        empty_subjects: list[str] = []
        for subject, role_ids in membership.items():
            membership[subject] = [item for item in role_ids if item not in roles]
            if not membership[subject]:
                empty_subjects.append(subject)
        for subject in empty_subjects:
            membership.pop(subject, None)

    for grants in (
        next_policy["floor_grants"],
        next_policy["area_grants"],
        next_policy["label_grants"],
        next_policy["entity_overrides"],
    ):
        empty_targets: list[str] = []
        for target_id, role_map in grants.items():
            for role in role_map.keys() & roles:
                del role_map[role]
            if not role_map:
                empty_targets.append(target_id)
        for target_id in empty_targets:
            grants.pop(target_id, None)

    return validate_config_data(next_config), validate_policy_data(next_policy)


def set_user_membership(
    config: TesseraConfigData, user_id: str, role_ids: list[str]
) -> TesseraConfigData:
    """Return config with one HA user's Tessera role membership updated."""
    next_config = validate_config_data(config)
    if not isinstance(user_id, str) or not user_id:
        raise TesseraSchemaError("membership user id must be a non-empty string")

    normalized_role_ids = sorted(set(role_ids))
    unknown_role_ids = [
        role_id
        for role_id in normalized_role_ids
        if role_id not in next_config["roles"]
    ]
    if unknown_role_ids:
        raise TesseraSchemaError("membership role must exist in config.roles")

    if normalized_role_ids:
        next_config["membership"]["by_user"][user_id] = normalized_role_ids
    else:
        next_config["membership"]["by_user"].pop(user_id, None)
    if "managed" in next_config["membership"]:
        next_config["membership"]["managed"].pop(user_id, None)
    return validate_config_data(next_config)


def grant_leaf(*, read: bool, control: bool) -> PermissionLeaf | None:
    """Normalize a cell choice to an allow-only leaf or deletion."""
    if control:
        return {"read": True, "control": True}
    return {"read": True} if read else None


def add_area_grant(
    config: TesseraConfigData,
    policy: TesseraPolicyData,
    *,
    area_id: str,
    role_id: str,
    read: bool,
    control: bool,
    markers: Markers,
) -> TesseraPolicyData:
    """Return policy with one schema-aware area grant added."""
    if role_id not in config["roles"]:
        raise TesseraSchemaError("area grant role must exist in config.roles")
    leaf = grant_leaf(read=read, control=control)
    if leaf is None:
        raise TesseraSchemaError("area grant must enable read or control")
    return validate_policy_data(
        set_cell(policy, "area", area_id, role_id, leaf, markers)
    )


def set_floor_grant(
    config: TesseraConfigData,
    policy: TesseraPolicyData,
    *,
    floor_id: str,
    role_id: str,
    read: bool,
    control: bool,
    markers: Markers,
) -> TesseraPolicyData:
    """Return policy with one schema-aware floor grant set."""
    if role_id not in config["roles"]:
        raise TesseraSchemaError("floor grant role must exist in config.roles")
    leaf = grant_leaf(read=read, control=control)
    return validate_policy_data(
        set_cell(policy, "floor", floor_id, role_id, leaf, markers)
    )


def remove_floor_grant(
    policy: TesseraPolicyData, encoded_grant: str, *, markers: Markers
) -> TesseraPolicyData:
    """Return policy with one encoded floor::role grant removed."""
    floor_id, role_id = decode_grant(encoded_grant)
    return validate_policy_data(
        set_cell(policy, "floor", floor_id, role_id, None, markers)
    )


def set_label_grant(
    config: TesseraConfigData,
    policy: TesseraPolicyData,
    *,
    label_id: str,
    role_id: str,
    read: bool,
    control: bool,
    markers: Markers,
) -> TesseraPolicyData:
    """Return policy with one schema-aware label grant set."""
    if role_id not in config["roles"]:
        raise TesseraSchemaError("label grant role must exist in config.roles")
    leaf = grant_leaf(read=read, control=control)
    return validate_policy_data(
        set_cell(policy, "label", label_id, role_id, leaf, markers)
    )


def remove_label_grant(
    policy: TesseraPolicyData, encoded_grant: str, *, markers: Markers
) -> TesseraPolicyData:
    """Return policy with one encoded label::role grant removed."""
    label_id, role_id = decode_grant(encoded_grant)
    return validate_policy_data(
        set_cell(policy, "label", label_id, role_id, None, markers)
    )


def remove_area_grant(
    policy: TesseraPolicyData, encoded_grant: str, *, markers: Markers
) -> TesseraPolicyData:
    """Return policy with one encoded area::role grant removed."""
    area_id, role_id = decode_grant(encoded_grant)
    return validate_policy_data(
        set_cell(policy, "area", area_id, role_id, None, markers)
    )


class TesseraConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Minimal config flow for Tessera phase-1 setup."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle the initial user step.

        Args:
            user_input: Optional submitted form payload.

        Returns:
            A Home Assistant config-flow result.
        """
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title="Tessera", data={})

        return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA)

    @staticmethod
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> TesseraOptionsFlow:
        """Create the Tessera options flow."""
        return TesseraOptionsFlow(config_entry)


class TesseraOptionsFlow(config_entries.OptionsFlow):
    """Options flow for the Tessera model and Authentik synchronization."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow state."""
        self._config_entry = config_entry
        self._store: TesseraStore | None = None
        self._directory_picker: (
            tuple[Connection, dict[str, str], frozenset[str]] | None
        ) = None
        self._directory_group: str | None = None
        self._directory_remove_expected: Connection | None = None
        self._directory_fingerprint: str | None = None
        self._directory_take_over = False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose the basic configuration action."""
        if user_input is not None:
            return await self.async_step_action(user_input)

        entry_data = self._directory_entry_data()
        directory_actions: list[str] = []
        if isinstance(entry_data.get("directory_sync"), DirectorySync):
            directory_actions.extend(
                (ACTION_AUTHENTIK_ENABLE, ACTION_AUTHENTIK_DISABLE)
            )
            if entry_data.get("directory", {}).get("waiting"):
                directory_actions.append(ACTION_AUTHENTIK_APPROVE)
            try:
                async with mutation_lock(self.hass):
                    mapping = await DirectoryStore(self.hass).async_load()
                    if mapping and mapping.initialized:
                        config = await async_load_preview_config(self.hass)
                        if "managed" not in config["membership"]:
                            directory_actions.append(ACTION_AUTHENTIK_PROVENANCE)
            except (MappingError, TesseraSchemaError):
                pass
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("action"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                ACTION_SET_MODE,
                                ACTION_ADD_ROLE,
                                ACTION_REMOVE_ROLE,
                                ACTION_ADD_AREA_GRANT,
                                ACTION_REMOVE_AREA_GRANT,
                                ACTION_AUTHENTIK_CONNECT,
                                ACTION_AUTHENTIK_MAP,
                                ACTION_AUTHENTIK_PREVIEW,
                                ACTION_AUTHENTIK_REMOVE,
                                *directory_actions,
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="action",
                        )
                    )
                }
            ),
        )

    async def async_step_action(
        self, user_input: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Route the selected action to its form."""
        action = user_input["action"]
        if action == ACTION_SET_MODE:
            return await self.async_step_set_mode()
        if action == ACTION_ADD_ROLE:
            return await self.async_step_add_role()
        if action == ACTION_REMOVE_ROLE:
            return await self.async_step_remove_role()
        if action == ACTION_ADD_AREA_GRANT:
            return await self.async_step_add_area_grant()
        if action == ACTION_REMOVE_AREA_GRANT:
            return await self.async_step_remove_area_grant()
        if action == ACTION_AUTHENTIK_CONNECT:
            return await self.async_step_authentik_connect()
        if action == ACTION_AUTHENTIK_MAP:
            return await self.async_step_authentik_map()
        if action == ACTION_AUTHENTIK_PREVIEW:
            return await self.async_step_authentik_preview()
        if action == ACTION_AUTHENTIK_REMOVE:
            return await self.async_step_authentik_remove()
        if action == ACTION_AUTHENTIK_ENABLE:
            return await self.async_step_authentik_enable()
        if action == ACTION_AUTHENTIK_DISABLE:
            return await self.async_step_authentik_disable()
        if action == ACTION_AUTHENTIK_APPROVE:
            return await self.async_step_authentik_approve()
        if action == ACTION_AUTHENTIK_PROVENANCE:
            return await self.async_step_authentik_provenance()
        return self.async_abort(reason="unknown_action")

    async def async_step_set_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Persist the Tessera mode."""
        async with mutation_lock(self.hass):
            store = self._get_store()
            config = await store.async_load_config()
            if user_input is not None:
                try:
                    mode = cast(Mode, set_mode(config, user_input["mode"])["mode"])
                except (KeyError, TesseraSchemaError):
                    return self._form_set_mode(config, {"base": "invalid"})
                entry_id = self._config_entry.entry_id
                entry_data = self.hass.data.get(DOMAIN, {}).get(entry_id)
                loaded = isinstance(entry_data, dict)
                if not loaded:
                    if mode == "enforce":
                        return await self._abort_unapplied(
                            "unknown", "integration_not_loaded"
                        )
                    entry_data = {"store": store}
                controller = get_controller(self.hass, entry_id, entry_data)
                try:
                    status = await controller.set_mode(mode)
                finally:
                    if not loaded:
                        await controller.shutdown()
                if not mode_applied(status, mode):
                    return await self._abort_unapplied(
                        status["effective"], status["reason"]
                    )
                return self.async_create_entry(title="", data={})

            return self._form_set_mode(config)

    async def async_step_add_role(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add or update a Tessera role."""
        async with mutation_lock(self.hass):
            try:
                config = await self._get_store().async_load_config()
            except OSError:
                return self._form_add_role({"base": "role_save_failed"})
            if user_input is not None:
                try:
                    role_id = cast(str, user_input["role_id"])
                    config = add_role(
                        config,
                        role_id,
                        name=cast(str, user_input.get("name", "")),
                        description=cast(str, user_input.get("description", "")),
                    )
                    if (
                        mapping := await self._role_mapping_cleanup(role_id)
                    ) is not None:
                        await DirectoryStore(self.hass).async_save(mapping)
                        self._request_directory()
                    return await self._save_preview_finish(config, confirm_config=True)
                except MappingError as err:
                    return self._form_add_role({"base": err.code})
                except (ConfigSaveFailed, OSError):
                    return self._form_add_role({"base": "role_save_failed"})
                except (KeyError, TesseraSchemaError):
                    return self._form_add_role({"base": "invalid"})

            return self._form_add_role()

    async def async_step_remove_role(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Remove a role and its grants."""
        async with mutation_lock(self.hass):
            try:
                if await async_policy_missing(self._get_store()):
                    return self.async_abort(reason="policy_missing")
                config, policy = await self._load()
            except OSError:
                return self.async_abort(reason="role_save_failed")
            if user_input is not None:
                try:
                    role_id = cast(str, user_input["role_id"])
                    config, policy = remove_role(config, policy, role_id)
                    mapping = await self._role_mapping_cleanup(role_id)
                    return await self._save_preview_finish(
                        config, policy, confirm_config=True, directory_mapping=mapping
                    )
                except (MappingError, SyncError) as err:
                    return self._form_remove_role(config, {"base": err.code})
                except (ConfigSaveFailed, OSError):
                    return self._form_remove_role(config, {"base": "role_save_failed"})
                except (KeyError, TesseraSchemaError):
                    return self._form_remove_role(config, {"base": "invalid"})

            return self._form_remove_role(config)

    async def _role_mapping_cleanup(self, role_id: str) -> DirectoryMapping | None:
        if isinstance(self.hass, HomeAssistant):
            mapping = await DirectoryStore(self.hass).async_load()
            if mapping is not None:
                updated = mapping.without_roles({role_id})
                if updated != mapping:
                    return updated
        return None

    async def async_step_add_area_grant(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add an Area x Role grant."""
        async with mutation_lock(self.hass):
            if await async_policy_missing(self._get_store()):
                return self.async_abort(reason="policy_missing")
            config, policy = await self._load()
            if user_input is not None:
                try:
                    policy = add_area_grant(
                        config,
                        policy,
                        area_id=cast(str, user_input["area_id"]),
                        role_id=cast(str, user_input["role_id"]),
                        read=cast(bool, user_input["read"]),
                        control=cast(bool, user_input["control"]),
                        markers=read_markers(self.hass),
                    )
                    return await self._save_preview_finish(
                        config, policy, grant_edited=True
                    )
                except (KeyError, TesseraSchemaError):
                    return self._form_add_area_grant(config, {"base": "invalid"})

            return self._form_add_area_grant(config)

    async def async_step_remove_area_grant(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Remove an Area x Role grant."""
        async with mutation_lock(self.hass):
            if await async_policy_missing(self._get_store()):
                return self.async_abort(reason="policy_missing")
            config, policy = await self._load()
            if user_input is not None:
                try:
                    policy = remove_area_grant(
                        policy,
                        cast(str, user_input["grant"]),
                        markers=read_markers(self.hass),
                    )
                    return await self._save_preview_finish(
                        config, policy, grant_edited=True
                    )
                except (KeyError, TesseraSchemaError):
                    return self._form_remove_area_grant(policy, {"base": "invalid"})

            return self._form_remove_area_grant(policy)

    async def async_step_authentik_connect(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Test the Authentik connection before storing it in the config entry."""
        current = self._directory_connection()
        errors: dict[str, str] | None = None
        if user_input is not None:
            try:
                address = user_input.get("discovery_url", "")
                url = discovery_url(address)
                token = user_input.get("token", "")
                if (
                    not token
                    and current
                    and origin(url) == origin(discovery_url(current.discovery_url))
                ):
                    token = current.token
                if not token:
                    raise AuthentikError("auth_failed")
                read = await async_read(
                    async_get_clientsession(self.hass), address, token
                )
                async with mutation_lock(self.hass):
                    self._require_directory_flow()
                    if not self._directory_is_current(current):
                        return self.async_abort(reason="directory_changed")
                    store = DirectoryStore(self.hass)
                    saved = await store.async_load()
                    self._require_directory_flow()
                    if (current and current.issuer != read.issuer) or (
                        saved and saved.issuer != read.issuer
                    ):
                        config = await async_load_preview_config(self.hass)
                        assert_directory_unused(saved, config)
                        self._require_directory_flow()
                        await store.async_remove()
                    self._update_directory(Connection(address, read.issuer, token))
                return self._finish_directory()
            except (AuthentikError, MappingError) as err:
                errors = {"base": err.code}
            except SyncError as err:
                return self.async_abort(reason=err.code)
            except TesseraSchemaError:
                return self.async_abort(reason="directory_local_invalid")
        return self.async_show_form(
            step_id=ACTION_AUTHENTIK_CONNECT,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "discovery_url",
                        default=current.discovery_url if current else "",
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    ),
                    vol.Optional("token"): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_authentik_map(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Select a group from a fresh Authentik snapshot."""
        connection = self._directory_connection()
        if connection is None:
            return self.async_abort(reason="directory_not_connected")
        if user_input is None:
            try:
                read = await self._read_directory(connection)
                async with mutation_lock(self.hass):
                    self._require_directory_flow()
                    if not self._directory_is_current(connection):
                        return self.async_abort(reason="directory_changed")
                    mapping = await self._load_directory_mapping(connection)
                    self._require_directory_flow()
            except (AuthentikError, MappingError) as err:
                return self.async_abort(reason=err.code)
            missing = mapping.groups.keys() - read.group_names.keys()
            if not read.group_names and not missing:
                return self.async_abort(reason="directory_no_groups")
            picker = dict(read.group_names)
            if missing:
                messages = await self._directory_messages()
                suffix = messages.get("missing_group", "(missing in Authentik)")
                picker.update({key: mapping.groups[key].label for key in missing})
            else:
                suffix = ""
            self._directory_picker = (connection, picker, frozenset(missing))
            return self.async_show_form(
                step_id=ACTION_AUTHENTIK_MAP,
                data_schema=vol.Schema(
                    {
                        vol.Required("group_id"): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=[
                                    selector.SelectOptionDict(
                                        value=key,
                                        label=display_name(
                                            name.replace(connection.token, "—")
                                        )
                                        + (f" {suffix}" if key in missing else ""),
                                    )
                                    for key, name in sorted(
                                        picker.items(),
                                        key=lambda item: (item[1], item[0]),
                                    )
                                ],
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        )
                    }
                ),
            )
        group_id = user_input.get("group_id")
        if (
            self._directory_picker is None
            or not isinstance(group_id, str)
            or group_id not in self._directory_picker[1]
        ):
            return self.async_abort(reason="directory_changed")
        self._directory_group = group_id
        if group_id in self._directory_picker[2]:
            return await self.async_step_authentik_missing_group()
        return await self.async_step_authentik_roles()

    async def async_step_authentik_missing_group(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Keep or delete an assignment whose group is absent from Authentik."""
        group_id = self._directory_group
        if self._directory_picker is None or group_id not in self._directory_picker[2]:
            return self.async_abort(reason="directory_changed")
        connection, _, _ = self._directory_picker
        errors = None
        if user_input is not None:
            action = user_input.get("action")
            if user_input.keys() != {"action"} or action not in ("keep", "remove"):
                errors = {"base": "invalid"}
            else:
                try:
                    async with mutation_lock(self.hass):
                        self._require_directory_flow()
                        if not self._directory_is_current(connection):
                            return self.async_abort(reason="directory_changed")
                        if action == "remove":
                            mapping = await self._load_directory_mapping(connection)
                            if group_id in mapping.groups:
                                updated = mapping.groups.copy()
                                del updated[group_id]
                                await DirectoryStore(self.hass).async_save(
                                    replace(mapping, groups=updated),
                                    before_write=self._require_directory_flow,
                                )
                                self._request_directory()
                except (AuthentikError, MappingError) as err:
                    return self.async_abort(reason=err.code)
                return self._finish_directory()
        try:
            async with mutation_lock(self.hass):
                if not self._directory_is_current(connection):
                    return self.async_abort(reason="directory_changed")
                mapping = await self._load_directory_mapping(connection)
        except (AuthentikError, MappingError) as err:
            return self.async_abort(reason=err.code)
        return self.async_show_form(
            step_id="authentik_missing_group",
            data_schema=vol.Schema(
                {
                    vol.Required("action"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["keep", "remove"],
                            translation_key="directory_missing_action",
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "sync_warning": (
                    (await self._directory_messages()).get("mapping_live", "")
                    if mapping.enabled
                    else ""
                )
            },
        )

    async def async_step_authentik_roles(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Edit one group's assignments using roles still present in Tessera."""
        if self._directory_group is None or self._directory_picker is None:
            return self.async_abort(reason="directory_changed")
        group_id = self._directory_group
        connection, groups, missing = self._directory_picker
        if group_id in missing:
            return self.async_abort(reason="directory_changed")
        try:
            async with mutation_lock(self.hass):
                self._require_directory_flow()
                if not self._directory_is_current(connection):
                    return self.async_abort(reason="directory_changed")
                mapping = await self._load_directory_mapping(connection)
                config = await async_load_preview_config(self.hass)
                self._require_directory_flow()
                known = config["roles"]
                existing = mapping.groups.get(group_id)
                roles = existing.assignment.roles if existing else frozenset()
                allow_admin = existing.assignment.allow_admin if existing else False
                errors = None
                if user_input is not None:
                    submitted = user_input.get("roles", [])
                    allow = user_input.get("allow_admin", False)
                    if (
                        not isinstance(submitted, list)
                        or not all(isinstance(role, str) for role in submitted)
                        or not isinstance(allow, bool)
                    ):
                        errors = {"base": "invalid"}
                    elif set(submitted) - known.keys():
                        errors = {"base": "unknown_role"}
                    else:
                        updated = mapping.groups.copy()
                        if submitted:
                            updated[group_id] = MappedGroup(
                                display_name(groups[group_id]),
                                GroupMapping(frozenset(submitted), allow),
                            )
                        else:
                            updated.pop(group_id, None)
                        if updated != mapping.groups:
                            await DirectoryStore(self.hass).async_save(
                                replace(mapping, groups=updated),
                                before_write=self._require_directory_flow,
                            )
                            self._request_directory()
                        return self._finish_directory()
        except (AuthentikError, MappingError) as err:
            return self.async_abort(reason=err.code)
        except TesseraSchemaError:
            return self.async_abort(reason="directory_local_invalid")
        return self.async_show_form(
            step_id="authentik_roles",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "roles", default=sorted(roles & known.keys())
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=sorted(known),
                            multiple=True,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "allow_admin", default=allow_admin
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={
                "sync_warning": (
                    (await self._directory_messages()).get("mapping_live", "")
                    if mapping.enabled
                    else ""
                )
            },
        )

    async def async_step_authentik_preview(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show the read-only directory proposal using fresh local state."""
        if user_input is not None:
            return self._finish_directory()
        connection = self._directory_connection()
        if connection is None:
            return self.async_abort(reason="directory_not_connected")
        try:
            read = await self._read_directory(connection)
            async with mutation_lock(self.hass):
                if not self._directory_is_current(connection):
                    return self.async_abort(reason="directory_changed")
                mappings = await self._load_directory_mapping(connection)
                config = await async_load_preview_config(self.hass)
                users = await self.hass.auth.async_get_users()
                providers = frozenset(
                    provider.id
                    for provider in self.hass.auth.get_auth_providers(
                        OIDC_PROVIDER_TYPE
                    )
                )
                data = preview_data(
                    read,
                    mappings.groups,
                    config,
                    users,
                    providers,
                    links=(
                        mappings.links
                        if mappings.enabled or mappings.initialized
                        else None
                    ),
                )
        except (AuthentikError, MappingError) as err:
            return self.async_abort(reason=err.code)
        except TesseraSchemaError:
            return self.async_abort(reason="directory_local_invalid")
        messages = MappingProxyType(await self._directory_messages())
        placeholders = await self.hass.async_add_executor_job(
            preview, data, connection.token, messages
        )
        return self.async_show_form(
            step_id=ACTION_AUTHENTIK_PREVIEW,
            data_schema=vol.Schema({}),
            description_placeholders=placeholders,
        )

    async def async_step_authentik_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm removal and delete only the directory connection and mapping."""
        if user_input is None:
            self._directory_remove_expected = self._directory_connection()
            if self._directory_remove_expected is None:
                return self.async_abort(reason="directory_not_connected")
            return self.async_show_form(
                step_id=ACTION_AUTHENTIK_REMOVE, data_schema=vol.Schema({})
            )
        try:
            async with mutation_lock(self.hass):
                self._require_directory_flow()
                if not self._directory_is_current(self._directory_remove_expected):
                    return self.async_abort(reason="directory_changed")
                if self._directory_remove_expected is None:
                    return self.async_abort(reason="directory_not_connected")
                store = DirectoryStore(self.hass)
                config = await async_load_preview_config(self.hass)
                try:
                    saved = await store.async_load()
                except MappingError:
                    if "managed" in config["membership"]:
                        raise
                    saved = None
                assert_directory_unused(saved, config)
                self._require_directory_flow()
                await store.async_remove()
                self._update_directory(None)
        except MappingError as err:
            return self.async_abort(reason=err.code)
        except SyncError as err:
            return self.async_abort(reason=err.code)
        except TesseraSchemaError:
            return self.async_abort(reason="directory_local_invalid")
        return self._finish_directory()

    async def async_step_authentik_enable(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose whether to adopt existing matching roles."""
        try:
            self._directory_job()
            if self._directory_connection() is None:
                raise SyncError("directory_not_connected")
            if user_input is not None:
                self._directory_take_over = user_input.get("take_over") is True
                self._directory_fingerprint = None
                return await self.async_step_authentik_enable_confirm()
        except SyncError as err:
            return self.async_abort(reason=err.code)
        return self.async_show_form(
            step_id=ACTION_AUTHENTIK_ENABLE,
            data_schema=vol.Schema(
                {vol.Optional("take_over", default=False): selector.BooleanSelector()}
            ),
        )

    async def async_step_authentik_enable_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show the current grants, withdrawals, and individual adoption pairs."""
        changed = False
        try:
            job = self._directory_job()
            if user_input is not None and self._directory_fingerprint is not None:
                if (
                    user_input.get("preview_confirmed") is not True
                    or user_input.get("oidc_confirmed") is not True
                ):
                    return await self._directory_preview_form(
                        job, enabling=True, error="directory_confirmation_required"
                    )
                try:
                    status = await job.async_enable(
                        self._directory_fingerprint,
                        preview_confirmed=True,
                        oidc_confirmed=True,
                        take_over=self._directory_take_over,
                        before_write=self._require_directory_flow,
                    )
                except SyncError as err:
                    if err.code != "directory_changed":
                        raise
                    changed = True
                else:
                    return self._finish_directory_action(status)
            return await self._directory_preview_form(
                job, enabling=True, changed=changed
            )
        except (ConfigSaveFailed, OSError):
            return self.async_abort(reason="directory_enable_failed")
        except MappingError as err:
            return self.async_abort(
                reason=(
                    "directory_enable_failed"
                    if err.code == "mapping_save_failed"
                    else err.code
                )
            )
        except (
            AuthentikError,
            SyncError,
            TesseraSchemaError,
        ) as err:
            return self._abort_directory_action(err)

    async def async_step_authentik_approve(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Approve only the displayed, freshly rechecked withdrawals."""
        changed = False
        try:
            job = self._directory_job()
            if user_input is not None and self._directory_fingerprint is not None:
                try:
                    status = await job.async_approve(
                        self._directory_fingerprint,
                        before_write=self._require_directory_flow,
                    )
                except SyncError as err:
                    if err.code != "directory_changed":
                        raise
                    changed = True
                else:
                    return self._finish_directory_action(status)
            return await self._directory_preview_form(
                job, enabling=False, changed=changed
            )
        except AuthentikError as err:
            temporary = err.code in ("cannot_connect", "incomplete")
            return self.async_abort(
                reason="directory_approval_wait_success" if temporary else err.code
            )
        except (
            MappingError,
            SyncError,
            OSError,
            TesseraSchemaError,
            ConfigSaveFailed,
        ) as err:
            return self._abort_directory_action(err)

    async def _directory_preview_form(
        self,
        job: DirectorySync,
        *,
        enabling: bool,
        changed: bool = False,
        error: str | None = None,
    ) -> config_entries.ConfigFlowResult:
        connection = self._directory_connection()
        if connection is None:
            raise SyncError("directory_not_connected")
        proposal = (
            await job.async_preview_enable(take_over=self._directory_take_over)
            if enabling
            else await job.async_preview_approval()
        )
        self._require_directory_flow()
        if not self._directory_is_current(connection):
            raise SyncError("directory_changed")
        if proposal.blocked or (enabling and proposal.waiting):
            raise SyncError(proposal.blocked or "directory_enable_waiting")
        if not enabling and (not proposal.waiting or not proposal.remove):
            status = self._directory_entry_data().get("directory", {})
            if status.get("state") == "error" and status.get("waiting"):
                raise SyncError("directory_approval_wait_success")
            raise SyncError("directory_approval_not_needed")
        changed = changed or (
            self._directory_fingerprint is not None
            and self._directory_fingerprint != proposal.fingerprint
        )
        messages = await self._directory_messages()
        placeholders = await self.hass.async_add_executor_job(
            self._directory_proposal_text, proposal, connection.token, messages, changed
        )
        self._require_directory_flow()
        self._directory_fingerprint = proposal.fingerprint
        fields = (
            {
                vol.Required(
                    "preview_confirmed", default=False
                ): selector.BooleanSelector(),
                vol.Required(
                    "oidc_confirmed", default=False
                ): selector.BooleanSelector(),
            }
            if enabling
            else {}
        )
        return self.async_show_form(
            step_id=(
                "authentik_enable_confirm" if enabling else ACTION_AUTHENTIK_APPROVE
            ),
            data_schema=vol.Schema(fields),
            errors={"base": error} if error else None,
            description_placeholders=placeholders,
        )

    @staticmethod
    def _directory_proposal_text(
        proposal: DirectoryProposal, token: str, messages: dict[str, str], changed: bool
    ) -> dict[str, str]:
        def explain(code: str) -> str:
            return messages.get(
                f"reason_{code}", messages.get("unknown", "Review the preview again.")
            )

        def roles(pairs: Iterable[tuple[str, str]]) -> str:
            return role_lines(
                pairs,
                proposal.user_names,
                proposal.role_names,
                token,
                messages.get("empty", "None"),
                limit=None,
            )

        return {
            "changed": (
                messages.get("proposal_changed", "Check the updated preview.")
                if changed
                else ""
            ),
            "reason": explain(proposal.waiting) if proposal.waiting else "",
            "warnings": " ".join(map(explain, proposal.warnings))
            or messages.get("empty", "None"),
            "add": roles(
                (user, role) for user, items in proposal.add.items() for role in items
            ),
            "remove": roles(
                (user, role)
                for user, items in proposal.remove.items()
                for role in items
            ),
            "take_over": roles(proposal.take_over),
        }

    async def async_step_authentik_disable(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Withdraw roles or keep them as manual assignments, even without Authentik."""
        try:
            job = self._directory_job()
            async with mutation_lock(self.hass):
                try:
                    mapping = await DirectoryStore(self.hass).async_load()
                except MappingError:
                    config = await async_load_preview_config(self.hass)
                    keep_only = "managed" not in config["membership"]
                else:
                    keep_only = False
                    if mapping and mapping.pending_off:
                        messages = await self._directory_messages()
                        return self.async_show_form(
                            step_id="authentik_disable_resume",
                            data_schema=vol.Schema({}),
                            description_placeholders={
                                "choice": messages[f"off_{mapping.pending_off}"]
                            },
                        )
            if user_input is not None:
                action = user_input.get("action")
                if action not in ("withdraw", "keep"):
                    return self.async_abort(reason="directory_choose_off_action")
                status = await job.async_disable(
                    withdraw=action == "withdraw",
                    before_write=self._require_directory_flow,
                )
                return self._finish_directory_action(status)
        except SyncError as err:
            if err.code == "directory_off_pending":
                return await self.async_step_authentik_disable()
            return self._abort_directory_action(err)
        except (
            MappingError,
            OSError,
            TesseraSchemaError,
            ConfigSaveFailed,
        ) as err:
            return self._abort_directory_action(err)
        return self.async_show_form(
            step_id=ACTION_AUTHENTIK_DISABLE,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "action", default="keep" if keep_only else "withdraw"
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["keep"] if keep_only else ["withdraw", "keep"],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="directory_off_action",
                        )
                    )
                }
            ),
        )

    async def async_step_authentik_disable_resume(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Finish the off operation using its previously saved choice."""
        if user_input is None:
            return await self.async_step_authentik_disable()
        try:
            status = await self._directory_job().async_disable(
                withdraw=None, before_write=self._require_directory_flow
            )
        except (
            MappingError,
            SyncError,
            OSError,
            TesseraSchemaError,
            ConfigSaveFailed,
        ) as err:
            return self._abort_directory_action(err)
        return self._finish_directory_action(status)

    async def async_step_authentik_provenance(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm that existing roles should count as manual assignments."""
        try:
            job = self._directory_job()
            if user_input is not None:
                status = await job.async_confirm_provenance(
                    before_write=self._require_directory_flow
                )
                return self._finish_directory_action(status)
            async with mutation_lock(self.hass):
                mapping = await DirectoryStore(self.hass).async_load()
                config = await async_load_preview_config(self.hass)
                if (
                    not mapping
                    or not mapping.initialized
                    or "managed" in config["membership"]
                ):
                    raise SyncError("directory_provenance_not_needed")
        except (
            MappingError,
            SyncError,
            OSError,
            TesseraSchemaError,
            ConfigSaveFailed,
        ) as err:
            return self._abort_directory_action(err)
        return self.async_show_form(
            step_id=ACTION_AUTHENTIK_PROVENANCE, data_schema=vol.Schema({})
        )

    def _abort_directory_action(
        self, err: Exception
    ) -> config_entries.ConfigFlowResult:
        if isinstance(err, (SyncError, MappingError, AuthentikError)):
            reason = err.code
        elif isinstance(err, TesseraSchemaError):
            reason = "directory_local_invalid"
        else:
            reason = "directory_save_failed"
        return self.async_abort(reason=reason)

    def _finish_directory_action(
        self, status: DirectoryStatus
    ) -> config_entries.ConfigFlowResult:
        if status["state"] == "saved_not_applied":
            return self.async_abort(reason="directory_saved_not_applied")
        return self._finish_directory()

    def _directory_entry_data(self) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id, {}),
        )

    def _directory_job(self) -> DirectorySync:
        if not isinstance(
            job := self._directory_entry_data().get("directory_sync"), DirectorySync
        ):
            raise SyncError("directory_not_loaded")
        return job

    def _request_directory(self, *, changed_connection: bool = False) -> None:
        entry_data = self._directory_entry_data()
        if isinstance(job := entry_data.get("directory_sync"), DirectorySync):
            if changed_connection:
                job.async_connection_changed()
            else:
                job.async_request()

    def _require_directory_flow(self) -> None:
        try:
            self.hass.config_entries.options.async_get(self.flow_id)
        except data_entry_flow.UnknownFlow:
            raise data_entry_flow.AbortFlow("directory_cancelled") from None

    async def _directory_messages(self) -> dict[str, str]:
        strings = await async_get_translations(
            self.hass, self.hass.config.language, "selector", [DOMAIN]
        )
        return {
            key.removeprefix(_DIRECTORY_TRANSLATION): message
            for key, message in strings.items()
            if key.startswith(_DIRECTORY_TRANSLATION)
        }

    def _directory_connection(self) -> Connection | None:
        return entry_connection(self._config_entry)

    def _directory_is_current(self, connection: Connection | None) -> bool:
        return (
            self.hass.config_entries.async_get_entry(self._config_entry.entry_id)
            is self._config_entry
            and self._directory_connection() == connection
        )

    def _update_directory(self, connection: Connection | None) -> None:
        data = dict(self._config_entry.data)
        if connection is None:
            data.pop(_DIRECTORY, None)
        else:
            data[_DIRECTORY] = {
                "discovery_url": connection.discovery_url,
                "issuer": connection.issuer,
                "token": connection.token,
            }
        # Tessera uses plain OptionsFlow without an entry reload listener.
        if self.hass.config_entries.async_update_entry(self._config_entry, data=data):
            self._request_directory(changed_connection=True)

    async def _read_directory(self, connection: Connection) -> DirectoryRead:
        read = await async_read(
            async_get_clientsession(self.hass),
            connection.discovery_url,
            connection.token,
        )
        if read.issuer != connection.issuer:
            raise AuthentikError("issuer_mismatch")
        return read

    async def _load_directory_mapping(self, connection: Connection) -> DirectoryMapping:
        mapping = await DirectoryStore(self.hass).async_load()
        if mapping is None:
            return DirectoryMapping(connection.issuer, {})
        if mapping.issuer != connection.issuer:
            raise AuthentikError("issuer_mismatch")
        return mapping

    def _finish_directory(self) -> config_entries.ConfigFlowResult:
        return self.async_create_entry(title="", data=dict(self._config_entry.options))

    async def _load(self) -> tuple[TesseraConfigData, TesseraPolicyData]:
        """Load config and policy stores."""
        store = self._get_store()
        return await store.async_load_config(), await store.async_load_policy()

    async def _save_preview_finish(
        self,
        config: TesseraConfigData,
        policy: TesseraPolicyData | None = None,
        *,
        grant_edited: bool = False,
        confirm_config: bool = False,
        directory_mapping: DirectoryMapping | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Persist stores, refresh the loaded entry, and finish the options flow."""
        store = self._get_store()
        try:
            if confirm_config:
                if not await store.async_save_config_confirmed(config):
                    raise ConfigSaveFailed
            else:
                await store.async_save_config(config)
            if policy is not None:
                await store.async_save_policy(policy)
            if directory_mapping is not None:
                try:
                    await DirectoryStore(self.hass).async_save(directory_mapping)
                except (MappingError, OSError):
                    raise SyncError("role_removed_mapping_failed") from None
                self._request_directory()
        except (HomeAssistantError, SyncError, OSError, RuntimeError):
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self._config_entry.entry_id, {}
            )
            if confirm_config and isinstance(
                job := entry_data.get("directory_sync"), DirectorySync
            ):
                job.async_mark_apply_pending()
            raise
        status = await _refresh_loaded_entry(
            self.hass, self._config_entry.entry_id, store
        )
        if grant_edited:
            clear_grants_review(self.hass, self._config_entry.entry_id)
        mode = cast(Mode, config["mode"])
        if status is None:
            if mode == MODE_ENFORCE:
                return await self._abort_unapplied("unknown", "integration_not_loaded")
            await _compile_preview(
                self.hass, self._config_entry.entry_id, store, config=config
            )
        elif not mode_applied(status, mode):
            return await self._abort_unapplied(status["effective"], status["reason"])
        return self.async_create_entry(title="", data={})

    async def _abort_unapplied(
        self, effective: Effective, reason: str | None
    ) -> config_entries.ConfigFlowResult:
        return self.async_abort(
            reason="saved_not_applied",
            description_placeholders=await status_placeholders(
                self.hass, effective, reason
            ),
        )

    def _get_store(self) -> TesseraStore:
        """Return the options-flow store."""
        if self._store is None:
            self._store = TesseraStore(self.hass)
        return self._store

    def _form_set_mode(
        self, config: TesseraConfigData, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_form(
            step_id=ACTION_SET_MODE,
            data_schema=vol.Schema(
                {vol.Required("mode", default=config["mode"]): vol.In(sorted(MODES))}
            ),
            errors=errors,
        )

    def _form_add_role(
        self, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_form(
            step_id=ACTION_ADD_ROLE,
            data_schema=vol.Schema(
                {
                    vol.Required("role_id"): str,
                    vol.Optional("name", default=""): str,
                    vol.Optional("description", default=""): str,
                }
            ),
            errors=errors,
        )

    def _form_remove_role(
        self, config: TesseraConfigData, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        if not _role_options(config):
            return self.async_show_form(
                step_id=ACTION_REMOVE_ROLE,
                data_schema=vol.Schema({}),
                errors=errors or {"base": "no_roles"},
            )
        return self.async_show_form(
            step_id=ACTION_REMOVE_ROLE,
            data_schema=vol.Schema(
                {vol.Required("role_id"): vol.In(_role_options(config))}
            ),
            errors=errors,
        )

    def _form_add_area_grant(
        self, config: TesseraConfigData, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        if not _role_options(config):
            return self.async_show_form(
                step_id=ACTION_ADD_AREA_GRANT,
                data_schema=vol.Schema({}),
                errors=errors or {"base": "no_roles"},
            )
        return self.async_show_form(
            step_id=ACTION_ADD_AREA_GRANT,
            data_schema=vol.Schema(
                {
                    vol.Required("area_id"): selector.AreaSelector(),
                    vol.Required("role_id"): vol.In(_role_options(config)),
                    vol.Optional("read", default=True): bool,
                    vol.Optional("control", default=False): bool,
                }
            ),
            errors=errors,
        )

    def _form_remove_area_grant(
        self, policy: TesseraPolicyData, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        if not _area_grant_options(policy):
            return self.async_show_form(
                step_id=ACTION_REMOVE_AREA_GRANT,
                data_schema=vol.Schema({}),
                errors=errors or {"base": "no_area_grants"},
            )
        return self.async_show_form(
            step_id=ACTION_REMOVE_AREA_GRANT,
            data_schema=vol.Schema(
                {vol.Required("grant"): vol.In(_area_grant_options(policy))}
            ),
            errors=errors,
        )


async def _compile_preview(
    hass: HomeAssistant,
    entry_id: str,
    store: TesseraStore,
    *,
    config: TesseraConfigData,
) -> None:
    """Refresh the read-only monitor preview after an options change."""
    # Only a loaded entry has a bucket. Creating one here made an unloaded
    # entry look loaded to the websocket API, which could then drive the
    # native enforce path with no unload hook left to restore it.
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if not isinstance(entry_data, dict):
        return
    entry_data["store"] = store
    if config["mode"] == MODE_OFF:
        entry_data.pop("compiled", None)
        entry_data.pop("preview", None)
        return
    if config["mode"] == MODE_ENFORCE:
        LOGGER.warning(
            "Tessera enforce mode saved for unloaded entry %s; enforce applies "
            "on next setup/reload",
            entry_id,
        )
    if config["mode"] in {MODE_MONITOR, MODE_ENFORCE}:
        resolver = AreaEntityResolver.from_hass(hass)
        effective = await async_load_effective_policy(hass, store)
        compiled = await compile_current(
            hass, store, resolver, config=config, effective=effective
        )
        lint_report = lint_current_preview(config, effective.policy, resolver, compiled)
        entry_data["compiled"] = compiled
        entry_data["lint"] = lint_report
        entry_data["preview"] = log_monitor_preview(
            compiled, mode=config["mode"], lint_report=lint_report
        )


async def _refresh_loaded_entry(
    hass: HomeAssistant, entry_id: str, store: TesseraStore
) -> EntryStatus | None:
    """Run central mode handling for a live entry after options changed."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    entry_data = domain_data.get(entry_id)
    if not isinstance(entry_data, dict):
        return None
    entry_data["store"] = store
    from . import _compile_for_mode_safely

    return await _compile_for_mode_safely(hass, entry_id, entry_data)
