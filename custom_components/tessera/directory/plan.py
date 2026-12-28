"""Propose directory membership changes from local state and a read snapshot."""

from __future__ import annotations

import json
from hashlib import sha256

from .mapping import _has_cycle, _unknown_ancestors, _walk_groups
from .models import Block, Inputs, SyncPlan, Warning

_EMPTY: frozenset[str] = frozenset()


def plan_sync(inputs: Inputs) -> SyncPlan:
    """Validate the inputs and compute a deterministic membership proposal."""
    blocked = _validate_inputs(inputs)
    if blocked is not None:
        return _blocked_plan(blocked)

    accounts = {account.subject: account for account in inputs.snapshot.accounts}
    groups = {group.id: group for group in inputs.snapshot.groups}
    linked_users = {link.user_id for link in inputs.links}
    linked_subjects = {link.subject for link in inputs.links}

    direct_groups = {
        accounts[link.subject].group_ids
        for link in inputs.links
        if link.user_id in inputs.manageable_users and link.subject in accounts
    }
    if direct_groups:
        known_groups = frozenset(groups)
        if any(not direct <= known_groups for direct in direct_groups):
            return _blocked_plan(Block.UNKNOWN_GROUP)
        unknown = _unknown_ancestors(groups)
        if any(not direct.isdisjoint(unknown) for direct in direct_groups):
            return _blocked_plan(Block.UNKNOWN_GROUP)

    add: dict[str, tuple[str, ...]] = {}
    remove: dict[str, tuple[str, ...]] = {}
    confirm: set[str] = set()
    missing: set[str] = set()
    warnings: set[Warning] = set()
    if any(roles for user, roles in inputs.managed.items() if user not in linked_users):
        warnings.add(Warning.MANAGED_WITHOUT_LINK)

    for link in sorted(inputs.links, key=lambda link: link.user_id):
        user, subject = link.user_id, link.subject
        if user not in inputs.manageable_users:
            warnings.add(Warning.UNMANAGEABLE_USER)
            continue

        account = accounts.get(subject)
        desired = _EMPTY
        if account is None:
            # Absence alone, even from an empty list, never removes a role.
            if subject not in inputs.confirmed_deleted:
                missing.add(subject)
                confirm.add(subject)
                continue
        else:
            membership = _walk_groups(account.group_ids, groups)
            if isinstance(membership, Block):
                return _blocked_plan(membership)
            if _has_cycle(membership, groups):
                warnings.add(Warning.GROUP_CYCLE)
            if account.active is None:
                warnings.add(Warning.ACTIVE_UNKNOWN)
            if account.active is not False:
                desired, admin_denied = _desired_roles(inputs, membership)
                if admin_denied:
                    warnings.add(Warning.ADMIN_NOT_ALLOWED)

        added = desired - inputs.by_user.get(user, _EMPTY)
        removed = inputs.managed.get(user, _EMPTY) - desired
        if added:
            add[user] = tuple(sorted(added))
        if removed:
            remove[user] = tuple(sorted(removed))
            if account is not None:
                confirm.add(subject)

    canonical = json.dumps(
        {"add": add, "remove": remove},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    fingerprint = sha256(canonical.encode("utf-8")).hexdigest()
    managed_count = sum(
        bool(roles)
        for user, roles in inputs.managed.items()
        if user in inputs.manageable_users
    )
    bulk = len(remove) > 2 and 100 * len(remove) > 34 * managed_count
    withheld = bulk and inputs.approved_plan != fingerprint
    return SyncPlan(
        add={} if withheld else add,
        remove={} if withheld else remove,
        withheld_remove=remove if withheld else {},
        confirm=tuple(sorted(confirm)),
        missing=tuple(sorted(missing)),
        unlinked=tuple(sorted(accounts.keys() - linked_subjects)),
        warnings=tuple(sorted(warnings)),
        blocked=Block.BULK_REMOVAL if withheld else None,
        fingerprint=fingerprint,
    )


def _validate_inputs(inputs: Inputs) -> Block | None:
    snapshot = inputs.snapshot
    if not snapshot.complete:
        return Block.INCOMPLETE
    if len({account.subject for account in snapshot.accounts}) != len(
        snapshot.accounts
    ):
        return Block.DUPLICATE_ACCOUNT
    if len({group.id for group in snapshot.groups}) != len(snapshot.groups):
        return Block.DUPLICATE_GROUP
    if len({link.user_id for link in inputs.links}) != len(inputs.links) or len(
        {link.subject for link in inputs.links}
    ) != len(inputs.links):
        return Block.DUPLICATE_LINK
    if any(entry.roles - inputs.known_roles for entry in inputs.mapping.values()):
        return Block.UNKNOWN_ROLE
    if any(
        roles - inputs.by_user.get(user, _EMPTY)
        for user, roles in inputs.managed.items()
    ):
        return Block.INVALID_MANAGED
    return None


def _blocked_plan(reason: Block) -> SyncPlan:
    return SyncPlan({}, {}, {}, (), (), (), (), reason, "")


def _desired_roles(
    inputs: Inputs, group_ids: frozenset[str]
) -> tuple[frozenset[str], frozenset[str]]:
    roles: set[str] = set()
    allowed_admin: set[str] = set()
    for group_id in group_ids:
        entry = inputs.mapping.get(group_id)
        if entry is not None:
            roles.update(entry.roles)
            if entry.allow_admin:
                allowed_admin.update(entry.roles & inputs.admin_roles)
    denied = (roles & inputs.admin_roles) - allowed_admin
    return frozenset(roles - denied), frozenset(denied)
