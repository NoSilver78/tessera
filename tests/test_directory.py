"""Exercise the pure directory planner and its conservative change rules."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from random import Random

import pytest
from custom_components.tessera.directory.mapping import resolve_groups
from custom_components.tessera.directory.models import (
    Account,
    Block,
    Group,
    GroupMapping,
    Inputs,
    Link,
    ResolvedGroups,
    Snapshot,
    SyncPlan,
    Warning,
)
from custom_components.tessera.directory.plan import plan_sync

_EMPTY: frozenset[str] = frozenset()
_VIEW = frozenset({"view"})
_ADMIN = frozenset({"admin"})
_OLD = frozenset({"old"})
_ROLES = _VIEW | _ADMIN | _OLD


def _inputs() -> Inputs:
    return Inputs(
        snapshot=Snapshot(
            (Account("subject", True, frozenset({"team"})),),
            (Group("team", _EMPTY),),
            True,
        ),
        links=(Link("user", "subject"),),
        by_user={},
        managed={},
        mapping={"team": GroupMapping(_VIEW, False)},
        known_roles=_ROLES,
        admin_roles=_ADMIN,
        manageable_users=frozenset({"user"}),
        confirmed_deleted=_EMPTY,
        approved_plan=None,
    )


def _chain(depth: int) -> tuple[Group, ...]:
    return tuple(
        Group(str(index), frozenset({str(index + 1)}) if index < depth else _EMPTY)
        for index in range(depth + 1)
    )


def test_preflight_returns_first_block_and_no_other_output() -> None:
    """Earlier blockers take priority even when every later rule would fail."""
    inputs = _inputs()
    account = Account("subject", True, frozenset({"0", "absent"}))
    groups = _chain(11)
    snapshot = Snapshot((account,), groups, True)
    cases = [(replace(inputs, snapshot=snapshot), Block.UNKNOWN_GROUP)]
    invalid = replace(cases[-1][0], managed={"any-user": _OLD})
    cases.append((invalid, Block.INVALID_MANAGED))
    invalid = replace(invalid, mapping={"unseen": GroupMapping(_VIEW, True)})
    invalid = replace(invalid, known_roles=_ADMIN | _OLD)
    cases.append((invalid, Block.UNKNOWN_ROLE))
    invalid = replace(invalid, links=inputs.links * 2)
    cases.append((invalid, Block.DUPLICATE_LINK))
    invalid = replace(invalid, snapshot=replace(snapshot, groups=groups + groups[:1]))
    cases.append((invalid, Block.DUPLICATE_GROUP))
    invalid = replace(
        invalid, snapshot=replace(invalid.snapshot, accounts=(account,) * 2)
    )
    cases.append((invalid, Block.DUPLICATE_ACCOUNT))
    invalid = replace(invalid, snapshot=replace(invalid.snapshot, complete=False))
    cases.append((invalid, Block.INCOMPLETE))

    for candidate, reason in cases:
        for approved in (None, "approval-of-a-different-plan"):
            assert plan_sync(replace(candidate, approved_plan=approved)) == SyncPlan(
                {}, {}, {}, (), (), (), (), reason, ""
            )


@pytest.mark.parametrize("other", [Link("user", "other"), Link("other", "subject")])
def test_either_link_key_must_be_unique(other: Link) -> None:
    """A repeated user or a repeated subject independently blocks planning."""
    inputs = _inputs()
    assert plan_sync(replace(inputs, links=(*inputs.links, other))).blocked is (
        Block.DUPLICATE_LINK
    )


@pytest.mark.parametrize("depth", [10, 11])
def test_depth_uses_shortest_distance_from_any_direct_group(depth: int) -> None:
    """Ten edges are valid and a second direct group shortens the other route."""
    inputs = _inputs()
    account = Account("subject", True, frozenset({"0"}))
    snapshot = Snapshot((account,), _chain(depth), True)
    inputs = replace(
        inputs, snapshot=snapshot, mapping={str(depth): GroupMapping(_VIEW, False)}
    )
    plan = plan_sync(inputs)
    if depth == 10:
        assert plan.blocked is None
        assert plan.add == {"user": ("view",)}
    else:
        assert plan == SyncPlan({}, {}, {}, (), (), (), (), Block.GROUP_DEPTH, "")
    closer = replace(account, group_ids=frozenset({"0", "1"}))
    plan = plan_sync(replace(inputs, snapshot=replace(snapshot, accounts=(closer,))))
    assert plan.blocked is None
    assert plan.add == {"user": ("view",)}


def test_unknown_parent_before_depth_even_in_a_later_account() -> None:
    """Preflight checks missing references globally before rejecting depth."""
    inputs = _inputs()
    snapshot = Snapshot(
        (
            Account("subject", True, frozenset({"0"})),
            Account("z-subject", False, frozenset({"team"})),
        ),
        (*_chain(11), Group("team", frozenset({"absent"}))),
        True,
    )
    inputs = replace(
        inputs,
        snapshot=snapshot,
        links=(*inputs.links, Link("z-user", "z-subject")),
        manageable_users=frozenset({"user", "z-user"}),
    )
    assert plan_sync(inputs).blocked is Block.UNKNOWN_GROUP


def test_group_validation_ignores_unlinked_and_unmanageable_accounts() -> None:
    """Absent and deep groups outside the managed links cannot affect rights."""
    inputs = _inputs()
    snapshot = replace(
        inputs.snapshot,
        accounts=(
            *inputs.snapshot.accounts,
            Account("unlinked", True, frozenset({"absent"})),
            Account("owner-subject", True, frozenset({"0", "absent"})),
        ),
        groups=(*inputs.snapshot.groups, *_chain(11)),
    )
    inputs = replace(
        inputs,
        snapshot=snapshot,
        links=(*inputs.links, Link("owner", "owner-subject")),
        by_user={"owner": _OLD},
        managed={"owner": _OLD},
    )
    plan = plan_sync(inputs)
    assert plan.blocked is None
    assert plan.add == {"user": ("view",)}
    assert plan.remove == {}
    assert plan.warnings == (Warning.UNMANAGEABLE_USER,)
    assert plan.unlinked == ("unlinked",)


def test_group_resolution_distinguishes_shared_ancestors_and_cycles() -> None:
    """A diamond is acyclic and a loop or self-loop visits each group once."""
    groups = {
        "left": Group("left", frozenset({"top"})),
        "right": Group("right", frozenset({"top"})),
        "top": Group("top", _EMPTY),
    }
    direct = frozenset({"left", "right"})
    assert resolve_groups(_EMPTY, groups) == ResolvedGroups(_EMPTY, False)
    assert resolve_groups(direct, groups) == ResolvedGroups(frozenset(groups), False)
    for parent in ("left", "top"):
        groups["top"] = Group("top", frozenset({parent}))
        assert resolve_groups(direct, groups) == ResolvedGroups(frozenset(groups), True)

    inputs = _inputs()
    plan = plan_sync(
        replace(
            inputs,
            snapshot=Snapshot(
                (Account("subject", True, direct),), tuple(groups.values()), True
            ),
            mapping={"top": GroupMapping(_VIEW, False)},
        )
    )
    assert plan.add == {"user": ("view",)}
    assert plan.warnings == (Warning.GROUP_CYCLE,)


@pytest.mark.parametrize("active", [True, None, False])
def test_active_status_and_deletion_marker_for_present_account(
    active: bool | None,
) -> None:
    """A present account overrides a stale deletion marker regardless of status."""
    inputs = _inputs()
    plan = plan_sync(
        replace(
            inputs,
            snapshot=replace(
                inputs.snapshot,
                accounts=(replace(inputs.snapshot.accounts[0], active=active),),
            ),
            by_user={"user": _OLD},
            managed={"user": _OLD},
            confirmed_deleted=frozenset({"subject"}),
        )
    )
    assert plan.blocked is None
    assert plan.add == ({} if active is False else {"user": ("view",)})
    assert plan.remove == {"user": ("old",)}
    assert plan.confirm == ("subject",)
    assert plan.missing == ()
    assert plan.warnings == ((Warning.ACTIVE_UNKNOWN,) if active is None else ())


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("empty_snapshot", [False, True])
def test_missing_accounts_lose_roles_only_after_confirmation(
    confirmed: bool, empty_snapshot: bool
) -> None:
    """An empty list alone keeps roles; a confirmed deletion removes them."""
    inputs = _inputs()
    accounts = () if empty_snapshot else (Account("unlinked", True, _EMPTY),)
    plan = plan_sync(
        replace(
            inputs,
            snapshot=replace(inputs.snapshot, accounts=accounts),
            by_user={"user": _OLD},
            managed={"user": _OLD},
            confirmed_deleted=frozenset({"subject"}) if confirmed else _EMPTY,
        )
    )
    assert plan.blocked is None
    assert plan.add == {}
    if confirmed:
        assert plan.remove == {"user": ("old",)}
        assert plan.missing == plan.confirm == ()
    else:
        assert plan.remove == {}
        assert plan.missing == plan.confirm == ("subject",)
    assert plan.unlinked == (() if empty_snapshot else ("unlinked",))


def test_mapping_union_and_admin_requires_allowance_for_each_role() -> None:
    """An allowing parent can supply an admin role also listed by a child."""
    inputs = _inputs()
    snapshot = replace(
        inputs.snapshot,
        groups=(Group("team", frozenset({"parent"})), Group("parent", _EMPTY)),
    )
    mapping = {
        "team": GroupMapping(_VIEW | _ADMIN | {"other-admin"}, False),
        "parent": GroupMapping(_OLD | _ADMIN, True),
    }
    inputs = replace(
        inputs,
        snapshot=snapshot,
        mapping=mapping,
        known_roles=_ROLES | {"other-admin"},
        admin_roles=_ADMIN | {"other-admin"},
    )
    plan = plan_sync(inputs)
    assert plan.add == {"user": ("admin", "old", "view")}
    assert plan.warnings == (Warning.ADMIN_NOT_ALLOWED,)
    only_allowed_admin = {**mapping, "team": GroupMapping(_VIEW | _ADMIN, False)}
    plan = plan_sync(replace(inputs, mapping=only_allowed_admin))
    assert plan.add == {"user": ("admin", "old", "view")}
    assert plan.warnings == ()


def test_mapping_removal_and_revoked_admin_allowance_preserve_manual_roles() -> None:
    """Only managed roles disappear when a mapping or its admin allowance ends."""
    inputs = replace(
        _inputs(),
        mapping={"team": GroupMapping(_VIEW | _ADMIN, False)},
        by_user={"user": _ROLES, "unlinked-user": _OLD},
        managed={"user": _OLD | _ADMIN, "unlinked-user": _OLD},
        manageable_users=frozenset({"user", "unlinked-user"}),
    )
    plan = plan_sync(inputs)
    assert plan.add == {}
    assert plan.remove == {"user": ("admin", "old")}
    assert plan.confirm == ("subject",)
    assert plan.warnings == (Warning.ADMIN_NOT_ALLOWED, Warning.MANAGED_WITHOUT_LINK)

    plan = plan_sync(replace(inputs, mapping={}))
    assert plan.remove == {"user": ("admin", "old")}
    assert plan.warnings == (Warning.MANAGED_WITHOUT_LINK,)


def _population(size: int, losing: int) -> Inputs:
    inputs = _inputs()
    links = tuple(Link(f"u{i}", f"s{i}") for i in range(size))
    roles = {link.user_id: _VIEW for link in links}
    return replace(
        inputs,
        snapshot=replace(
            inputs.snapshot,
            accounts=tuple(
                Account(link.subject, index >= losing, frozenset({"team"}))
                for index, link in enumerate(links)
            ),
        ),
        links=links,
        by_user=roles,
        managed=roles,
        manageable_users=frozenset(roles),
    )


@pytest.mark.parametrize(
    ("size", "losing", "blocked"),
    [
        (1, 1, False),
        (2, 1, False),
        (2, 2, False),
        (8, 3, True),
        (9, 3, False),
        (10, 3, False),
        (10, 4, True),
        (50, 17, False),
    ],
)
def test_bulk_threshold(size: int, losing: int, blocked: bool) -> None:
    """Both strict thresholds must be exceeded, even at exactly 34 percent."""
    plan = plan_sync(_population(size, losing))
    changes = {f"u{i}": ("view",) for i in range(losing)}
    assert plan.confirm == tuple(sorted(f"s{i}" for i in range(losing)))
    assert plan.add == {}
    assert plan.remove == ({} if blocked else changes)
    assert plan.withheld_remove == (changes if blocked else {})
    assert plan.blocked is (Block.BULK_REMOVAL if blocked else None)


def test_bulk_approval_is_specific_to_both_additions_and_removals() -> None:
    """A held plan keeps diagnostics and needs the fingerprint of both changes."""
    inputs = _population(8, 3)
    inputs = replace(
        inputs,
        snapshot=replace(
            inputs.snapshot,
            accounts=(
                *inputs.snapshot.accounts,
                Account("new", None, frozenset({"team"})),
                Account("unlinked", True, _EMPTY),
                Account("owner", False, _EMPTY),
            ),
        ),
        links=(
            *inputs.links,
            Link("new", "new"),
            Link("missing", "missing"),
            Link("owner", "owner"),
        ),
        by_user={**inputs.by_user, "owner": _VIEW, "manual": _VIEW},
        managed={**inputs.managed, "owner": _VIEW, "new": _EMPTY},
        manageable_users=inputs.manageable_users | {"new", "missing", "manual"},
    )
    plan = plan_sync(inputs)
    assert plan.blocked is Block.BULK_REMOVAL
    assert plan.add == plan.remove == {}
    assert plan.withheld_remove == {f"u{i}": ("view",) for i in range(3)}
    assert plan.confirm == ("missing", "s0", "s1", "s2")
    assert plan.missing == ("missing",)
    assert plan.unlinked == ("unlinked",)
    assert plan.warnings == (Warning.ACTIVE_UNKNOWN, Warning.UNMANAGEABLE_USER)
    assert (
        plan.fingerprint
        == sha256(
            b'{"add":{"new":["view"]},"remove":{"u0":["view"],"u1":["view"],'
            b'"u2":["view"]}}'
        ).hexdigest()
    )

    approved = replace(inputs, approved_plan=plan.fingerprint)
    assert plan_sync(approved) == replace(
        plan,
        add={"new": ("view",)},
        remove=plan.withheld_remove,
        withheld_remove={},
        blocked=None,
    )
    changed = replace(approved, by_user={**approved.by_user, "new": _VIEW})
    assert plan_sync(changed).blocked is Block.BULK_REMOVAL
    assert plan_sync(changed).fingerprint != plan.fingerprint
    accounts = tuple(
        replace(account, active=False) if account.subject == "s3" else account
        for account in approved.snapshot.accounts
    )
    changed = replace(approved, snapshot=replace(approved.snapshot, accounts=accounts))
    assert plan_sync(changed).blocked is Block.BULK_REMOVAL
    assert plan_sync(changed).fingerprint != plan.fingerprint


def test_group_depth_precedes_even_an_approved_bulk_removal() -> None:
    """An exact approval bypasses only the mass-removal threshold."""
    inputs = _population(8, 3)
    approval = plan_sync(inputs).fingerprint
    snapshot = replace(
        inputs.snapshot, groups=(Group("team", frozenset({"1"})), *_chain(11)[1:])
    )
    plan = plan_sync(replace(inputs, snapshot=snapshot, approved_plan=approval))
    assert plan == SyncPlan({}, {}, {}, (), (), (), (), Block.GROUP_DEPTH, "")


def test_order_independence_and_canonical_utf8_fingerprint() -> None:
    """Equivalent inputs yield sorted output and keep their original contents."""
    inputs = _inputs()
    inputs = replace(
        inputs,
        snapshot=Snapshot(
            (
                Account("z", True, frozenset({"child"})),
                Account("a", True, frozenset({"child"})),
            ),
            (Group("parent", _EMPTY), Group("child", frozenset({"parent"}))),
            True,
        ),
        links=(Link("z", "z"), Link("ä", "a")),
        by_user={"ä": _OLD, "z": _OLD},
        managed={"ä": _OLD, "z": _OLD},
        mapping={
            "parent": GroupMapping(frozenset({"küche"}), False),
            "child": GroupMapping(_VIEW, False),
        },
        known_roles=_ROLES | {"küche"},
        manageable_users=frozenset({"z", "ä"}),
    )
    original = deepcopy(inputs)
    reordered = replace(
        inputs,
        snapshot=replace(
            inputs.snapshot,
            accounts=inputs.snapshot.accounts[::-1],
            groups=inputs.snapshot.groups[::-1],
        ),
        links=inputs.links[::-1],
        by_user=dict(reversed(tuple(inputs.by_user.items()))),
        managed=dict(reversed(tuple(inputs.managed.items()))),
        mapping=dict(reversed(tuple(inputs.mapping.items()))),
    )
    plan = plan_sync(inputs)
    assert plan == plan_sync(reordered)
    assert list(plan.add.items()) == [
        ("z", ("küche", "view")),
        ("ä", ("küche", "view")),
    ]
    assert list(plan.remove.items()) == [("z", ("old",)), ("ä", ("old",))]
    assert plan.confirm == ("a", "z")
    payload = '{"add":{"z":["küche","view"],"ä":["küche","view"]},'
    payload += '"remove":{"z":["old"],"ä":["old"]}}'
    assert plan.fingerprint == sha256(payload.encode("utf-8")).hexdigest()
    assert inputs == original


def test_random_changes_respect_provenance_and_are_idempotent() -> None:
    """Check grants against an independent closure and apply every approved delta."""
    random = Random(26010)
    groups = (
        Group("a", frozenset({"root"})),
        Group("b", frozenset({"a", "root"})),
        Group("root", _EMPTY),
    )
    group_ids = sorted(group.id for group in groups)
    roles = sorted(_ROLES)
    for _ in range(100):
        inputs = _population(random.randint(1, 10), 0)
        accounts = tuple(
            Account(
                account.subject,
                random.choice([True, False, None]),
                frozenset(random.sample(group_ids, random.randint(0, 3))),
            )
            for account in inputs.snapshot.accounts
        )
        mapping = {
            group_id: GroupMapping(
                frozenset(random.sample(roles, random.randint(0, 3))),
                random.choice([True, False]),
            )
            for group_id in group_ids
        }
        by_user = {
            link.user_id: frozenset(random.sample(roles, random.randint(0, 3)))
            for link in inputs.links
        }
        managed = {
            user: frozenset(role for role in held if random.choice([True, False]))
            for user, held in by_user.items()
        }
        inputs = replace(
            inputs,
            snapshot=Snapshot(accounts, groups, True),
            mapping=mapping,
            by_user=by_user,
            managed=managed,
        )
        plan = plan_sync(inputs)
        if plan.blocked is Block.BULK_REMOVAL:
            plan = plan_sync(replace(inputs, approved_plan=plan.fingerprint))
        assert plan.blocked is None

        next_by_user = {}
        next_managed = {}
        for account, link in zip(accounts, inputs.links, strict=True):
            user = link.user_id
            reachable = set(account.group_ids)
            for _ in groups:
                for group in groups:
                    if group.id in reachable:
                        reachable.update(group.parent_ids)
            desired = {
                role
                for group_id in reachable
                for role in mapping[group_id].roles
                if account.active is not False
                and (role not in _ADMIN or mapping[group_id].allow_admin)
            }
            added = frozenset(plan.add.get(user, ()))
            removed = frozenset(plan.remove.get(user, ()))
            assert removed == managed[user] - desired
            assert added == desired - by_user[user]
            next_by_user[user] = (by_user[user] - removed) | added
            next_managed[user] = (managed[user] - removed) | added
        next_plan = plan_sync(
            replace(inputs, by_user=next_by_user, managed=next_managed)
        )
        assert next_plan.blocked is None
        assert next_plan.add == next_plan.remove == next_plan.withheld_remove == {}


@pytest.mark.parametrize("unknown", [False, True])
def test_invalid_group_walk_skips_cycle_detection(monkeypatch, unknown):
    """Stop the account walk early, keeping unknown groups ahead of depth."""
    from custom_components.tessera.directory import mapping

    def unexpected(*_args):
        pytest.fail("cycle detection ran for a blocked account")

    monkeypatch.setattr(mapping, "_has_cycle", unexpected)
    groups = _chain(14)
    if unknown:
        groups = (*groups[:-1], Group("14", frozenset({"missing"})))
    inputs = _inputs()
    snapshot = Snapshot((Account("subject", True, frozenset({"0"})),), groups, True)
    assert plan_sync(replace(inputs, snapshot=snapshot)).blocked is (
        Block.UNKNOWN_GROUP if unknown else Block.GROUP_DEPTH
    )
