"""Bind stored grants to Home Assistant registry objects and project active grants."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol

from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr

from .const import DOMAIN
from .schema import PermissionLeaf, TesseraPolicyData, TesseraSchemaError

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

type Kind = Literal["area", "floor", "label", "entity"]
type GrantField = Literal[
    "area_grants", "floor_grants", "label_grants", "entity_overrides"
]
GRANT_FIELDS: dict[Kind, GrantField] = {
    "area": "area_grants",
    "floor": "floor_grants",
    "label": "label_grants",
    "entity": "entity_overrides",
}
_UNSTAMPED = object()
_INVALID = object()


@dataclass(frozen=True)
class Markers:
    """Current registry identities, entity states, and startup phase."""

    area: dict[str, str]
    floor: dict[str, str]
    label: dict[str, str]
    entity: dict[str, str]
    states: frozenset[str]
    started: bool

    def for_kind(self, kind: Kind) -> dict[str, str]:
        """Return the registry identities for one grant dimension."""
        return {
            "area": self.area,
            "floor": self.floor,
            "label": self.label,
            "entity": self.entity,
        }[kind]


@dataclass(frozen=True)
class EffectivePolicy:
    """Policy used for calculations and a summary of excluded or untracked targets."""

    policy: TesseraPolicyData
    suspended: tuple[tuple[Kind, str], ...]
    unidentified: tuple[str, ...]

    @property
    def state_targets(self) -> frozenset[str]:
        """Return state-only target IDs that need presence-change tracking."""
        direct = set(self.policy["entity_overrides"])
        direct.update(
            target_id for kind, target_id in self.suspended if kind == "entity"
        )
        return frozenset(
            target_id
            for target_id in direct
            if _stored_marker(self.policy, "entity", target_id) is None
        )


class TargetMarkersUnconfirmed(TesseraSchemaError):
    """The stored target identities could not be read back after migration."""


class _PolicyStore(Protocol):
    async def async_load_policy(self) -> TesseraPolicyData: ...
    async def async_save_policy(self, data: TesseraPolicyData) -> None: ...


def read_markers(hass: HomeAssistant) -> Markers:
    """Read registry entries and state IDs in one event-loop turn."""
    entities = er.async_get(hass).entities
    return Markers(
        area={
            entry.id: entry.created_at.isoformat()
            for entry in ar.async_get(hass).async_list_areas()
        },
        floor={
            entry.floor_id: entry.created_at.isoformat()
            for entry in fr.async_get(hass).async_list_floors()
        },
        label={
            entry.label_id: entry.created_at.isoformat()
            for entry in lr.async_get(hass).async_list_labels()
        },
        entity={key: entry.id for key, entry in entities.items()},
        states=frozenset(hass.states.async_entity_ids()),
        started=hass.state not in (CoreState.not_running, CoreState.starting),
    )


def _stored_marker(policy: TesseraPolicyData, kind: Kind, target_id: str) -> object:
    dimensions = policy.get("staging", {}).get("targets", {})
    if not isinstance(dimensions, dict):
        return _INVALID
    values = dimensions.get(kind, {})
    if not isinstance(values, dict):
        return _INVALID
    return values.get(target_id, _UNSTAMPED)


def _current_marker(markers: Markers, kind: Kind, target_id: str) -> str | None:
    return markers.for_kind(kind).get(
        target_id, None if kind == "entity" else "missing"
    )


def _target_status(
    marker: object, markers: Markers, kind: Kind, target_id: str
) -> Literal["identified", "unidentified", "provisional", "suspended"]:
    current = markers.for_kind(kind).get(target_id)
    if current is not None and marker == current:
        return "identified"
    if kind == "entity" and marker is None and current is None:
        if target_id in markers.states:
            return "unidentified"
        if not markers.started:
            return "provisional"
    return "suspended"


def effective_policy(policy: TesseraPolicyData, markers: Markers) -> EffectivePolicy:
    """Copy the policy and discard grants whose identities no longer match."""
    filtered = deepcopy(policy)
    suspended: list[tuple[Kind, str]] = []
    unidentified: list[str] = []
    for kind, field_name in GRANT_FIELDS.items():
        for target_id in sorted(policy[field_name]):
            marker = _stored_marker(policy, kind, target_id)
            if marker is _UNSTAMPED:
                # The migration has yet to confirm an identity for this grant.
                del filtered[field_name][target_id]
                continue
            status = _target_status(marker, markers, kind, target_id)
            if status == "suspended":
                del filtered[field_name][target_id]
                suspended.append((kind, target_id))
            elif status == "unidentified":
                unidentified.append(target_id)
    return EffectivePolicy(filtered, tuple(suspended), tuple(unidentified))


def _writable_dimensions(policy: TesseraPolicyData) -> dict[str, object]:
    staging = policy.setdefault("staging", {})
    dimensions: object = staging.setdefault("targets", {})
    if isinstance(dimensions, dict):
        return dimensions
    # Keep other dimensions suspended until they are explicitly restamped.
    invalid_dimensions: dict[str, object] = dict.fromkeys(GRANT_FIELDS, None)
    staging["targets"] = invalid_dimensions
    return invalid_dimensions


def _write_marker(
    policy: TesseraPolicyData, kind: Kind, target_id: str, marker: str | None
) -> None:
    dimensions = _writable_dimensions(policy)
    values = dimensions.get(kind)
    if isinstance(values, dict):
        values[target_id] = marker
        return
    # An invalid container cannot make other grants in this dimension adoptable.
    repaired: dict[str, object] = (
        dict.fromkeys(policy[GRANT_FIELDS[kind]], "missing")
        if kind in dimensions
        else {}
    )
    repaired[target_id] = marker
    dimensions[kind] = repaired


def _remove_marker(policy: TesseraPolicyData, kind: Kind, target_id: str) -> None:
    dimensions = policy.get("staging", {}).get("targets", {})
    if isinstance(dimensions, dict) and isinstance(
        values := dimensions.get(kind), dict
    ):
        values.pop(target_id, None)


def adopt_missing(policy: TesseraPolicyData, markers: Markers) -> TesseraPolicyData:
    """Stamp legacy grants once, preserving existing identities and staging fields."""
    adopted = deepcopy(policy)
    for kind, field_name in GRANT_FIELDS.items():
        for target_id in policy[field_name]:
            if _stored_marker(policy, kind, target_id) is _UNSTAMPED:
                _write_marker(
                    adopted, kind, target_id, _current_marker(markers, kind, target_id)
                )
    return adopted


def set_cell(
    policy: TesseraPolicyData,
    kind: Kind,
    target_id: str,
    role_id: str,
    leaf: PermissionLeaf | None,
    markers: Markers,
) -> TesseraPolicyData:
    """Edit a stored grant cell and replace stale grants when reassigning its target."""
    updated = deepcopy(policy)
    matrix = updated[GRANT_FIELDS[kind]]
    marker = _stored_marker(policy, kind, target_id)
    current = _current_marker(markers, kind, target_id)
    if marker is _UNSTAMPED:
        marker = current
    if _target_status(marker, markers, kind, target_id) == "suspended":
        matrix.pop(target_id, None)
    if leaf is not None:
        if _target_status(current, markers, kind, target_id) == "suspended":
            raise TesseraSchemaError("grant target must exist")
        matrix.setdefault(target_id, {})[role_id] = deepcopy(leaf)
    elif target_id in matrix:
        matrix[target_id].pop(role_id, None)
    if matrix.get(target_id):
        _write_marker(updated, kind, target_id, current)
    else:
        matrix.pop(target_id, None)
        _remove_marker(updated, kind, target_id)
    return updated


def stamp_import(
    policy: TesseraPolicyData, kinds: Iterable[Kind], markers: Markers
) -> TesseraPolicyData:
    """Replace identity stamps for the grant dimensions supplied by an import."""
    stamped = deepcopy(policy)
    for kind in kinds:
        dimensions = _writable_dimensions(stamped)
        dimensions[kind] = {
            target_id: _current_marker(markers, kind, target_id)
            for target_id in stamped[GRANT_FIELDS[kind]]
        }
    return stamped


def clear_suspended(
    policy: TesseraPolicyData, markers: Markers
) -> tuple[TesseraPolicyData, int]:
    """Delete suspended target rows and their stamps from a stored policy copy."""
    cleared = deepcopy(policy)
    suspended = effective_policy(policy, markers).suspended
    for kind, target_id in suspended:
        del cleared[GRANT_FIELDS[kind]][target_id]
        _remove_marker(cleared, kind, target_id)
    return cleared, len(suspended)


async def async_load_effective_policy(
    hass: HomeAssistant,
    store: _PolicyStore,
    *,
    migrate: bool = False,
    entry: ConfigEntry | None = None,
) -> EffectivePolicy:
    """Load the filtered policy, optionally adopting targets under the mutation lock."""
    stored = await store.async_load_policy()
    if not any(stored[field_name] for field_name in GRANT_FIELDS.values()):
        return EffectivePolicy(stored, (), ())
    markers = read_markers(hass)
    if migrate and (adopted := adopt_missing(stored, markers)) != stored:
        young = _count_young_targets(hass, entry, stored, markers)
        # HA 2027.1 raises write errors that older lines only log.
        with suppress(HomeAssistantError):
            await store.async_save_policy(adopted)
        if await store.async_load_policy() != adopted:
            raise TargetMarkersUnconfirmed(
                "grant target markers could not be confirmed"
            )
        if entry is not None and young:
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{entry.entry_id}_grants_review",
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="grants_review",
                translation_placeholders={"count": str(young)},
            )
        stored = adopted
        markers = read_markers(hass)
    return effective_policy(stored, markers)


def clear_grants_review(hass: HomeAssistant, entry_id: str) -> None:
    """Dismiss the target migration issue when its administrator acts."""
    if (registry := hass.data.get(ir.DATA_REGISTRY)) is not None:
        registry.async_delete(DOMAIN, f"{entry_id}_grants_review")


def _count_young_targets(
    hass: HomeAssistant,
    entry: ConfigEntry | None,
    policy: TesseraPolicyData,
    markers: Markers,
) -> int:
    created_at = getattr(entry, "created_at", None)
    if created_at is None:
        return 0
    count = 0
    for kind, field_name in GRANT_FIELDS.items():
        dates = markers.for_kind(kind)
        for target_id in policy[field_name]:
            if (
                _stored_marker(policy, kind, target_id) is not _UNSTAMPED
                or target_id not in dates
            ):
                continue
            if kind == "entity":
                entity = er.async_get(hass).entities[target_id]
                target_created_at = entity.created_at
            else:
                target_created_at = datetime.fromisoformat(dates[target_id])
            count += target_created_at > created_at
    return count
