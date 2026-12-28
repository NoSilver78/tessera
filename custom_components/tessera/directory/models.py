"""Immutable records and outcome codes for directory planning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class Block(StrEnum):
    """Reasons to withhold every role change in a plan."""

    INCOMPLETE = "incomplete"
    DUPLICATE_ACCOUNT = "duplicate_account"
    DUPLICATE_GROUP = "duplicate_group"
    DUPLICATE_LINK = "duplicate_link"
    UNKNOWN_ROLE = "unknown_role"
    INVALID_MANAGED = "invalid_managed"
    UNKNOWN_GROUP = "unknown_group"
    GROUP_DEPTH = "group_depth"
    BULK_REMOVAL = "bulk_removal"


class Warning(StrEnum):
    """Conditions to report alongside a computed plan."""

    UNMANAGEABLE_USER = "unmanageable_user"
    ACTIVE_UNKNOWN = "active_unknown"
    GROUP_CYCLE = "group_cycle"
    ADMIN_NOT_ALLOWED = "admin_not_allowed"
    MANAGED_WITHOUT_LINK = "managed_without_link"


@dataclass(frozen=True)
class Account:
    """A directory account and its direct group memberships."""

    subject: str
    active: bool | None
    group_ids: frozenset[str]


@dataclass(frozen=True)
class Group:
    """A directory group and its immediate parents."""

    id: str
    parent_ids: frozenset[str]


@dataclass(frozen=True)
class Snapshot:
    """Directory data from a single read, with a completeness indicator."""

    accounts: tuple[Account, ...]
    groups: tuple[Group, ...]
    complete: bool


@dataclass(frozen=True)
class Link:
    """A local user's link to a stable directory account identifier."""

    user_id: str
    subject: str


@dataclass(frozen=True)
class GroupMapping:
    """Roles mapped to one directory group and its admin opt-in."""

    roles: frozenset[str]
    allow_admin: bool


@dataclass(frozen=True)
class Inputs:
    """Directory snapshot, local memberships, mappings, and confirmations."""

    snapshot: Snapshot
    links: tuple[Link, ...]
    by_user: Mapping[str, frozenset[str]]
    managed: Mapping[str, frozenset[str]]
    mapping: Mapping[str, GroupMapping]
    known_roles: frozenset[str]
    admin_roles: frozenset[str]
    manageable_users: frozenset[str]
    confirmed_deleted: frozenset[str]
    approved_plan: str | None


@dataclass(frozen=True)
class ResolvedGroups:
    """Reachable group identifiers and whether they form a cycle."""

    ids: frozenset[str]
    cycle: bool


@dataclass(frozen=True)
class SyncPlan:
    """Proposed role changes, account follow-up, and any blocking condition."""

    add: Mapping[str, tuple[str, ...]]
    remove: Mapping[str, tuple[str, ...]]
    withheld_remove: Mapping[str, tuple[str, ...]]
    confirm: tuple[str, ...]
    missing: tuple[str, ...]
    unlinked: tuple[str, ...]
    warnings: tuple[Warning, ...]
    blocked: Block | None
    fingerprint: str
