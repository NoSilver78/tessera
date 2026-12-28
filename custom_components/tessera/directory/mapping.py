"""Resolve direct directory groups and their ancestors."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping

from .models import Block, Group, ResolvedGroups

_MAX_DEPTH = 10


def resolve_groups(
    direct: frozenset[str], groups: Mapping[str, Group]
) -> ResolvedGroups:
    """Return reachable IDs, including absent references, and detect cycles."""
    ids = _walk_groups(direct, groups, bounded=False)
    assert isinstance(ids, frozenset)
    return ResolvedGroups(ids, _has_cycle(ids, groups))


def _walk_groups(
    direct: frozenset[str], groups: Mapping[str, Group], *, bounded: bool = True
) -> frozenset[str] | Block:
    depths = dict.fromkeys(direct, 0)
    pending = deque(direct)
    while pending:
        group_id = pending.popleft()
        group = groups.get(group_id)
        if group is None:
            if bounded:
                return Block.UNKNOWN_GROUP
            continue
        for parent_id in group.parent_ids:
            if parent_id not in depths:
                depth = depths[group_id] + 1
                if bounded and depth > _MAX_DEPTH:
                    return Block.GROUP_DEPTH
                depths[parent_id] = depth
                pending.append(parent_id)

    return frozenset(depths)


def _unknown_ancestors(groups: Mapping[str, Group]) -> set[str]:
    # A missing group wins even when reached beyond the depth limit. Propagate
    # missing references back to their children once for all accounts.
    children: dict[str, list[str]] = defaultdict(list)
    missing: set[str] = set()
    for group_id, group in groups.items():
        for parent_id in group.parent_ids:
            children[parent_id].append(group_id)
            if parent_id not in groups:
                missing.add(parent_id)
    pending = deque(missing)
    while pending:
        for child in children[pending.popleft()]:
            if child not in missing:
                missing.add(child)
                pending.append(child)
    return missing


def _has_cycle(ids: frozenset[str], groups: Mapping[str, Group]) -> bool:
    # Strip groups with no remaining children. A shared parent only becomes
    # eligible after its last child is stripped. Any remainder contains a cycle.
    child_counts = dict.fromkeys(ids, 0)
    for group_id in ids:
        group = groups.get(group_id)
        if group is not None:
            for parent_id in group.parent_ids:
                child_counts[parent_id] += 1

    pending = deque(group_id for group_id, count in child_counts.items() if count == 0)
    visited = 0
    while pending:
        group = groups.get(pending.popleft())
        visited += 1
        if group is not None:
            for parent_id in group.parent_ids:
                child_counts[parent_id] -= 1
                if child_counts[parent_id] == 0:
                    pending.append(parent_id)
    return visited != len(ids)
