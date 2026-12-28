"""Persist directory mappings and sync state with fresh disk confirmation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import STORAGE_DIR, Store

from ..const import CONFIG_STORAGE_KEY, STORAGE_VERSION
from ..schema import (
    TesseraConfigData,
    TesseraSchemaError,
    default_config_data,
    validate_config_data,
)
from ..store import read_storage_payload
from .authentik import AuthentikError, _https_url
from .models import GroupMapping

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_KEY = "tessera.directory"
_VERSION = 1

MappingErrorCode = Literal["mapping_invalid", "mapping_save_failed"]
OffAction = Literal["withdraw", "keep"]


class MappingError(HomeAssistantError):
    """Report a fixed error code for the mapping file."""

    def __init__(self, code: MappingErrorCode) -> None:
        """Initialize the redacted error."""
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MappedGroup:
    """A retained display label and the mapped roles."""

    label: str
    assignment: GroupMapping


@dataclass(frozen=True)
class DirectoryMapping:
    """Mappings scoped to one exact OIDC issuer."""

    issuer: str | None
    groups: dict[str, MappedGroup]
    enabled: bool = False
    initialized: bool = False
    links: dict[str, str] = field(default_factory=dict)
    pending_off: OffAction | None = None
    suspect: frozenset[str] = frozenset()

    def without_roles(self, roles: set[str]) -> DirectoryMapping:
        """Drop removed or recycled role IDs from all group assignments."""
        groups = {}
        for key, group in self.groups.items():
            remaining = group.assignment.roles - roles
            if remaining:
                groups[key] = replace(
                    group, assignment=replace(group.assignment, roles=remaining)
                )
        return replace(self, groups=groups)


class DirectoryStore:
    """Use HA's private atomic writes and validate the on-disk contents."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Set up the directory mapping store."""
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, _VERSION, _KEY, private=True, atomic_writes=True
        )

    async def async_load(self) -> DirectoryMapping | None:
        """Read disk without HA's automatic migration and corrupt-file recovery."""
        return await self._hass.async_add_executor_job(_load, Path(self._store.path))

    async def async_save(
        self,
        mapping: DirectoryMapping,
        *,
        before_write: Callable[[], None] | None = None,
        recover_invalid: bool = False,
    ) -> None:
        """Save a validated mapping and confirm it with an independent file read."""
        try:
            await self.async_load()
        except MappingError:
            if not recover_invalid or not mapping.pending_off or self._hass.is_stopping:
                raise
            try:
                await self._hass.async_add_executor_job(
                    _backup_corrupt, Path(self._store.path)
                )
            except OSError:
                raise MappingError("mapping_save_failed") from None
        if before_write is not None:
            before_write()
        payload = {
            "version": _VERSION,
            "issuer": mapping.issuer,
            "enabled": mapping.enabled,
            "initialized": mapping.initialized,
            "links": mapping.links,
            "pending_off": mapping.pending_off,
            "suspect": sorted(mapping.suspect),
            "mapping": {
                key: {
                    "label": group.label,
                    "roles": sorted(group.assignment.roles),
                    "allow_admin": group.assignment.allow_admin,
                }
                for key, group in sorted(mapping.groups.items())
            },
        }
        try:
            _validate(payload)
            if not self._hass.is_stopping:
                await self._store.async_save(payload)
                if await self.async_load() == mapping:
                    return
        except (HomeAssistantError, OSError, ValueError):
            pass
        raise MappingError("mapping_save_failed")

    async def async_remove(self) -> None:
        """Delete the file, including an invalid one, and confirm its absence."""
        try:
            await self._store.async_remove()
            if not await self._hass.async_add_executor_job(
                Path(self._store.path).exists
            ):
                return
        except (HomeAssistantError, OSError):
            pass
        raise MappingError("mapping_save_failed")


def _backup_corrupt(path: Path) -> None:
    raw = path.read_bytes()
    backup = path.with_suffix(".directory.corrupt")
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(raw)
            file.close()
            temporary.replace(backup)
            if backup.read_bytes() != raw:
                raise OSError("directory backup mismatch")
        finally:
            temporary.unlink(missing_ok=True)


def _load(path: Path) -> DirectoryMapping | None:
    try:
        return _validate(read_storage_payload(path, _KEY, _VERSION))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError, MappingError):
        pass
    raise MappingError("mapping_invalid")


def _load_preview_config(path: Path) -> TesseraConfigData:
    try:
        return validate_config_data(
            read_storage_payload(path, CONFIG_STORAGE_KEY, STORAGE_VERSION)
        )
    except FileNotFoundError:
        return default_config_data()
    except (OSError, ValueError, RecursionError, TesseraSchemaError):
        pass
    raise TesseraSchemaError("invalid preview configuration")


async def async_load_preview_config(hass: HomeAssistant) -> TesseraConfigData:
    """Load current roles without invoking HA's storage recovery or migration."""
    path = Path(hass.config.path(STORAGE_DIR, CONFIG_STORAGE_KEY))
    return await hass.async_add_executor_job(_load_preview_config, path)


def _string(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not any(0xD800 <= ord(char) <= 0xDFFF for char in value)
    )


def _validate(payload: object) -> DirectoryMapping:
    required = {"version", "issuer", "mapping"}
    if (
        not isinstance(payload, dict)
        or not required <= payload.keys()
        or payload.keys()
        - required
        - {"enabled", "initialized", "links", "pending_off", "suspect"}
        or type(payload["version"]) is not int
        or payload["version"] != _VERSION
        or not isinstance(payload["mapping"], dict)
    ):
        raise MappingError("mapping_invalid")
    issuer = payload["issuer"]
    enabled = payload.get("enabled", False)
    initialized = payload.get("initialized", False)
    links = payload.get("links", {})
    pending = payload.get("pending_off")
    suspect = payload.get("suspect", [])
    if (
        type(enabled) is not bool
        or type(initialized) is not bool
        or not isinstance(links, dict)
        or not all(
            _string(user) and _string(subject) for user, subject in links.items()
        )
        or len(links.values()) != len(set(links.values()))
        or not isinstance(suspect, list)
        or not all(_string(subject) for subject in suspect)
        or len(suspect) != len(set(suspect))
        or pending not in (None, "withdraw", "keep")
        or (enabled and (not initialized or pending is not None))
    ):
        raise MappingError("mapping_invalid")
    if issuer is None:
        if enabled or links or suspect or payload["mapping"]:
            raise MappingError("mapping_invalid")
    else:
        if not _string(issuer):
            raise MappingError("mapping_invalid")
        try:
            _https_url(issuer, "issuer_mismatch")
        except AuthentikError:
            raise MappingError("mapping_invalid") from None
    groups: dict[str, MappedGroup] = {}
    for key, entry in payload["mapping"].items():
        if (
            not _string(key)
            or not isinstance(entry, dict)
            or entry.keys() != {"label", "roles", "allow_admin"}
            or not _string(entry["label"])
            or not isinstance(entry["roles"], list)
            or not entry["roles"]
            or not all(_string(role) for role in entry["roles"])
            or len(set(entry["roles"])) != len(entry["roles"])
            or type(entry["allow_admin"]) is not bool
        ):
            raise MappingError("mapping_invalid")
        groups[key] = MappedGroup(
            entry["label"],
            GroupMapping(frozenset(entry["roles"]), entry["allow_admin"]),
        )
    return DirectoryMapping(
        issuer, groups, enabled, initialized, links, pending, frozenset(suspect)
    )
