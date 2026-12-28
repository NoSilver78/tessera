"""Plan native policy and binding changes from snapshots without side effects."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Literal

from .runtime_state import JsonObject, Snapshot

_PREFIX = "tessera:"
_DEFAULT = "tessera:__default__"
_ADMIN = "system-admin"
_SYSTEM_USERS = "system-users"
_APPLY_SYSTEM_GROUPS = frozenset({_ADMIN, "system-read-only"})
_SYSTEM_GROUPS = _APPLY_SYSTEM_GROUPS | {_SYSTEM_USERS}
_PERMISSION_KEYS = frozenset({"read", "control"})

type Refusal = Literal[
    "incomplete_target",
    "missing_default_group",
    "forbidden_group",
    "empty_binding",
    "admin_revocation_not_authorised",
    "admin_handover",
]
type _Grants = set[tuple[str, str]]


@dataclass(frozen=True)
class UserView:
    """Current native group membership and account flags."""

    user_id: str
    group_ids: frozenset[str]
    is_active: bool
    is_owner: bool
    system_generated: bool

    @property
    def managed(self) -> bool:
        """Return whether the planner may change this user's binding."""
        return not self.is_owner and not self.system_generated


@dataclass(frozen=True)
class NativeState:
    """Current Tessera policies and all native users, including unmanaged users."""

    groups: Mapping[str, JsonObject]
    users: tuple[UserView, ...]


@dataclass(frozen=True)
class SetPolicy:
    """Create a Tessera group or replace its policy."""

    group_id: str
    policy: JsonObject


@dataclass(frozen=True)
class Bind:
    """Replace a managed user's group membership if it matches the expected set."""

    user_id: str
    expected: frozenset[str]
    group_ids: frozenset[str]


@dataclass(frozen=True)
class RemoveGroup:
    """Remove an unreferenced Tessera group."""

    group_id: str


type Step = SetPolicy | Bind | RemoveGroup


@dataclass(frozen=True)
class WritePlan:
    """Ordered changes and obsolete groups retained for existing holders."""

    steps: tuple[Step, ...]
    kept_groups: tuple[str, ...]


class PlanRefused(ValueError):
    """A preflight condition prevented the creation of a write plan."""

    def __init__(self, reason: Refusal) -> None:
        """Expose the refusal code without including native identifiers."""
        super().__init__(reason)
        self.reason: Refusal = reason


def plan_apply(
    native: NativeState, target: Snapshot, *, admin_revocations: frozenset[str]
) -> WritePlan:
    """Plan an apply to a schema-validated target after checking its bindings."""
    users = {user.user_id: user for user in native.users if user.managed}
    bindings = _bindings(target)
    if bindings.keys() != users.keys():
        raise PlanRefused("incomplete_target")
    if target["groups"].get(_DEFAULT) != _policy(set()):
        raise PlanRefused("missing_default_group")
    allowed = _APPLY_SYSTEM_GROUPS | target["groups"].keys()
    if any(group_ids - allowed for group_ids in bindings.values()):
        raise PlanRefused("forbidden_group")
    if any(not group_ids for group_ids in bindings.values()):
        raise PlanRefused("empty_binding")
    if any(
        _ADMIN in user.group_ids
        and _ADMIN not in bindings[user_id]
        and user_id not in admin_revocations
        for user_id, user in users.items()
    ):
        raise PlanRefused("admin_revocation_not_authorised")
    return _plan(native, target["groups"], bindings)


def rollback_target(
    native: NativeState, before: Snapshot, *, was_live: bool
) -> Snapshot:
    """Recover verifiable prior memberships and keep completed admin revocations."""
    groups = {
        # Rebuilt from the true grants: HA's permission merge fails on a false
        # leaf, so one found in the old policy must not be written back.
        group_id: _policy(_grants(policy) or set())
        for group_id, policy in before["groups"].items()
    }
    if _DEFAULT in groups:
        groups[_DEFAULT] = _policy(set())
    allowed = (_APPLY_SYSTEM_GROUPS if was_live else _SYSTEM_GROUPS) | groups.keys()
    bindings: dict[str, list[str]] = {}
    for user in native.users:
        if not user.managed:
            continue
        recorded = before["bindings"].get(user.user_id)
        group_ids = set(user.group_ids if recorded is None else recorded) & allowed
        if _ADMIN not in user.group_ids:
            group_ids.discard(_ADMIN)
        if recorded is None:
            # A user absent from the snapshot has no recorded grant for the old
            # policy of a role they hold today.
            group_ids = {
                group_id
                for group_id in group_ids
                if group_id not in groups
                or (_grants(groups[group_id]) or set())
                <= (_grants(native.groups.get(group_id, {})) or set())
            }
        if not group_ids:
            # Falling back to system-users would grant unrestricted entity access
            # without a recorded or current membership to justify it.
            groups.setdefault(_DEFAULT, _policy(set()))
            group_ids.add(_DEFAULT)
        bindings[user.user_id] = sorted(group_ids)
    return {"groups": groups, "bindings": bindings}


def plan_rollback(
    native: NativeState, before: Snapshot, *, was_live: bool
) -> WritePlan:
    """Plan a rollback from the native state at the time of this attempt."""
    target = rollback_target(native, before, was_live=was_live)
    return _plan(native, target["groups"], _bindings(target))


def apply_step(native: NativeState, step: Step) -> NativeState:
    """Simulate a single step and reject stale bindings or dangling references."""
    if isinstance(step, Bind):
        user = next(
            (user for user in native.users if user.user_id == step.user_id), None
        )
        if user is None or not user.managed or user.group_ids != step.expected:
            raise ValueError("binding precondition failed")
        if not step.group_ids or step.group_ids - (
            _SYSTEM_GROUPS | native.groups.keys()
        ):
            raise ValueError("binding requires existing groups")
        updated = replace(user, group_ids=step.group_ids)
        return NativeState(
            native.groups,
            tuple(updated if item is user else item for item in native.users),
        )

    if not step.group_id.startswith(_PREFIX):
        raise ValueError("policy changes require a Tessera group")
    groups = dict(native.groups)
    if isinstance(step, SetPolicy):
        groups[step.group_id] = deepcopy(step.policy)
    else:
        if any(step.group_id in user.group_ids for user in native.users):
            raise ValueError("group is still held")
        groups.pop(step.group_id, None)
    return NativeState(groups, native.users)


def _bindings(target: Snapshot) -> dict[str, frozenset[str]]:
    return {
        user_id: frozenset(group_ids)
        for user_id, group_ids in target["bindings"].items()
    }


def _plan(
    native: NativeState,
    groups: Mapping[str, JsonObject],
    bindings: Mapping[str, frozenset[str]],
) -> WritePlan:
    # The same eligible account survives every step, including an atomic Bind
    # that replaces its entire set of group IDs.
    if not any(
        user.is_active
        and not user.system_generated
        and (
            user.is_owner
            or (_ADMIN in user.group_ids and _ADMIN in bindings[user.user_id])
        )
        for user in native.users
    ):
        raise PlanRefused("admin_handover")

    steps: list[Step] = [
        SetPolicy(group_id, deepcopy(groups[group_id]))
        for group_id in sorted(groups.keys() - native.groups.keys())
    ]
    final_policies: list[SetPolicy] = []
    for group_id in sorted(groups.keys() & native.groups.keys()):
        old = native.groups[group_id]
        target = groups[group_id]
        old_grants = _grants(old)
        intersection = (old_grants or set()) & (_grants(target) or set())
        if old_grants != intersection:
            old = _policy(intersection)
            steps.append(SetPolicy(group_id, old))
        if old != target:
            final_policies.append(SetPolicy(group_id, deepcopy(target)))

    promotions: list[Bind] = []
    other_bindings: list[Bind] = []
    revocations: list[Bind] = []
    for user in sorted(native.users, key=lambda user: user.user_id):
        if not user.managed or (target_ids := bindings[user.user_id]) == user.group_ids:
            continue
        binding = Bind(user.user_id, user.group_ids, target_ids)
        was_admin = _ADMIN in user.group_ids
        will_be_admin = _ADMIN in target_ids
        if was_admin == will_be_admin:
            other_bindings.append(binding)
        elif will_be_admin:
            promotions.append(binding)
        else:
            revocations.append(binding)
    for changes in (promotions, other_bindings, revocations):
        steps.extend(changes)
    # Users with unchanged bindings cross into the target policy here too.
    steps.extend(final_policies)

    held = {
        group_id
        for user in native.users
        for group_id in bindings.get(user.user_id, user.group_ids)
    }
    obsolete = native.groups.keys() - groups.keys()
    steps.extend(RemoveGroup(group_id) for group_id in sorted(obsolete - held))
    return WritePlan(tuple(steps), tuple(sorted(obsolete & held)))


def _grants(policy: JsonObject) -> _Grants | None:
    """Read explicit true grants, returning None for policies outside the subset."""
    entities = policy.get("entities")
    if policy.keys() != {"entities"} or not isinstance(entities, dict):
        return None
    entity_ids = entities.get("entity_ids")
    if entities.keys() != {"entity_ids"} or not isinstance(entity_ids, dict):
        return None
    grants: _Grants = set()
    for entity_id, leaf in entity_ids.items():
        if (
            not entity_id
            or not isinstance(leaf, dict)
            or leaf.keys() - _PERMISSION_KEYS
        ):
            return None
        for key, value in leaf.items():
            if not isinstance(value, bool):
                return None
            if value:
                grants.add((entity_id, key))
    return grants


def _policy(grants: _Grants) -> JsonObject:
    leaves: dict[str, JsonObject] = {}
    for entity_id, key in sorted(grants):
        leaves.setdefault(entity_id, {})[key] = True
    entity_ids: JsonObject = {entity_id: leaf for entity_id, leaf in leaves.items()}
    return {"entities": {"entity_ids": entity_ids}}
