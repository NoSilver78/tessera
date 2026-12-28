"""Check ordered writes and interrupted recovery in native-state simulations."""

from __future__ import annotations

from copy import deepcopy
from random import Random
from time import perf_counter

import pytest
from custom_components.tessera.runtime_state import JsonObject, Snapshot
from custom_components.tessera.write_plan import (
    Bind,
    NativeState,
    PlanRefused,
    RemoveGroup,
    SetPolicy,
    UserView,
    WritePlan,
    apply_step,
    plan_apply,
    plan_rollback,
    rollback_target,
)

_DEFAULT = "tessera:__default__"
_ADMIN = "system-admin"
_USERS = "system-users"
_READ_ONLY = "system-read-only"
_R = "tessera:r"
_S = "tessera:s"
_T = "tessera:t"
_X = "light.x"
_Y = "light.y"
_Z = "light.z"
_READ = (_X, "read")
_CONTROL = (_X, "control")
_NO_REVOCATIONS: frozenset[str] = frozenset()
_SYSTEM_GROUPS = {_USERS, _ADMIN, _READ_ONLY}
_ALL_READ = frozenset((entity, "read") for entity in (_X, _Y, _Z))
_ALL_ENTITY = frozenset(
    (entity, action)
    for entity in (_X, _Y, _Z)
    for action in ("read", "control", "edit")
)
_ADMIN_RIGHT = ("", "admin")


def _policy(*grants: tuple[str, str]) -> JsonObject:
    leaves: dict[str, JsonObject] = {}
    for entity, action in grants:
        leaves.setdefault(entity, {})[action] = True
    entities: JsonObject = {entity: leaf for entity, leaf in leaves.items()}
    return {"entities": {"entity_ids": entities}}


def _user(
    user_id: str,
    *groups: str,
    active: bool = True,
    owner: bool = False,
    generated: bool = False,
) -> UserView:
    return UserView(user_id, frozenset(groups or (_USERS,)), active, owner, generated)


def _snapshot(state: NativeState) -> Snapshot:
    return {
        "groups": dict(state.groups),
        "bindings": {
            user.user_id: sorted(user.group_ids)
            for user in state.users
            if not (user.is_owner or user.system_generated)
        },
    }


def _expected_end(native: NativeState, target: Snapshot) -> NativeState:
    groups = dict(target["groups"])
    users: list[UserView] = []
    for user in native.users:
        if user.is_owner or user.system_generated:
            users.append(user)
            for group_id in user.group_ids - groups.keys():
                if group_id in native.groups:
                    groups[group_id] = native.groups[group_id]
        else:
            users.append(
                _user(
                    user.user_id,
                    *target["bindings"][user.user_id],
                    active=user.is_active,
                )
            )
    return NativeState(groups, tuple(users))


def _rights(state: NativeState) -> dict[str, set[tuple[str, str]]]:
    # Model HA's system policies and positive entity grants independently of the
    # planner. Edit and an unrelated entity distinguish all-access from a role.
    grants: dict[str, set[tuple[str, str]]] = {}
    for group_id, policy in state.groups.items():
        entities = policy["entities"]
        if entities is True:
            grants[group_id] = set(_ALL_ENTITY)
            continue
        assert isinstance(entities, dict)
        entity_ids = entities.get("entity_ids", {})
        assert isinstance(entity_ids, dict)
        rights = set()
        for entity, leaf in entity_ids.items():
            assert isinstance(leaf, dict)
            rights.update((entity, action) for action in leaf if leaf[action] is True)
        grants[group_id] = rights

    by_user: dict[str, set[tuple[str, str]]] = {}
    for user in state.users:
        rights = set()
        if user.is_owner or user.group_ids & {_USERS, _ADMIN}:
            rights.update(_ALL_ENTITY)
        if user.is_owner or (user.is_active and _ADMIN in user.group_ids):
            rights.add(_ADMIN_RIGHT)
        if _READ_ONLY in user.group_ids:
            rights.update(_ALL_READ)
        for group_id in user.group_ids - _SYSTEM_GROUPS:
            rights.update(grants[group_id])
        by_user[user.user_id] = rights
    return by_user


def _check_transition(
    native: NativeState, target: Snapshot, plan: WritePlan
) -> list[NativeState]:
    expected = _expected_end(native, target)
    initial_rights, final_rights = _rights(native), _rights(expected)
    has_bind = {
        old.user_id
        for old, final in zip(native.users, expected.users, strict=True)
        if old.group_ids != final.group_ids
    }
    # A user whose binding changes crosses the boundary at Bind. For unchanged
    # bindings the policy changes cross it, once, after all real bindings.
    awaiting_bind = set(has_bind)
    policy_transitioned: set[str] = set()
    states = [native]
    for step in plan.steps:
        state = apply_step(states[-1], step)
        states.append(state)
        if isinstance(step, Bind):
            awaiting_bind.remove(step.user_id)
        assert any(
            user.is_active
            and not user.system_generated
            and (user.is_owner or _ADMIN in user.group_ids)
            for user in state.users
        )
        for user in state.users:
            assert user.group_ids <= state.groups.keys() | _SYSTEM_GROUPS
        for user_id, rights in _rights(state).items():
            if (
                user_id not in has_bind
                and not awaiting_bind
                and not rights <= initial_rights[user_id]
            ):
                policy_transitioned.add(user_id)
            if user_id in (has_bind - awaiting_bind) or user_id in policy_transitioned:
                assert rights <= final_rights[user_id]
            else:
                assert rights <= initial_rights[user_id]
    assert states[-1] == expected
    assert plan.kept_groups == tuple(sorted(expected.groups.keys() - target["groups"]))
    return states


@pytest.mark.parametrize(
    ("bindings", "groups", "reason"),
    [
        ({}, {}, "incomplete_target"),
        ({"member": [_USERS], "owner": [_ADMIN]}, {}, "incomplete_target"),
        ({"member": [_USERS]}, {}, "missing_default_group"),
        ({"member": [_USERS]}, {_DEFAULT: _policy(_READ)}, "missing_default_group"),
        ({"member": [_USERS]}, {_DEFAULT: {}}, "missing_default_group"),
        ({"member": [_USERS]}, {_DEFAULT: _policy()}, "forbidden_group"),
        ({"member": [_R]}, {_DEFAULT: _policy()}, "forbidden_group"),
        ({"member": ["custom"]}, {_DEFAULT: _policy()}, "forbidden_group"),
        ({"member": []}, {_DEFAULT: _policy()}, "empty_binding"),
        (
            {"member": [_DEFAULT]},
            {_DEFAULT: _policy()},
            "admin_revocation_not_authorised",
        ),
    ],
)
def test_apply_refuses_in_order(
    bindings: dict[str, list[str]], groups: dict[str, JsonObject], reason: str
) -> None:
    """Reject unsafe targets before returning a step, in the documented order."""
    native = NativeState(
        {}, (_user("owner", _ADMIN, owner=True), _user("member", _ADMIN))
    )
    with pytest.raises(PlanRefused) as refused:
        plan_apply(
            native,
            {"groups": groups, "bindings": bindings},
            admin_revocations=frozenset(),
        )
    assert refused.value.reason == reason
    assert str(refused.value) == reason


@pytest.mark.parametrize(
    "other",
    [
        _user("other", _ADMIN, owner=True, active=False),
        _user("other", _ADMIN, owner=True, generated=True),
        _user("other", _ADMIN, generated=True),
        _user("other", _ADMIN, active=False),
    ],
)
def test_only_active_human_admin_or_owner_can_keep_apply_safe(other: UserView) -> None:
    """An ineligible account cannot let the only active admin change hands."""
    native = NativeState({}, (other, _user("old", _ADMIN), _user("new")))
    target: Snapshot = {
        "groups": {_DEFAULT: _policy()},
        "bindings": {"old": [_DEFAULT], "new": [_ADMIN]},
    }
    if not (other.is_owner or other.system_generated):
        target["bindings"]["other"] = [_ADMIN]
    with pytest.raises(PlanRefused) as refused:
        plan_apply(native, target, admin_revocations=frozenset({"old"}))
    assert refused.value.reason == "admin_handover"


def test_apply_cannot_bootstrap_without_an_initial_admin() -> None:
    """A proposed promotion cannot repair the starting lockout in this plan."""
    native = NativeState({}, (_user("member"),))
    target: Snapshot = {
        "groups": {_DEFAULT: _policy()},
        "bindings": {"member": [_ADMIN]},
    }
    with pytest.raises(PlanRefused) as refused:
        plan_apply(native, target, admin_revocations=_NO_REVOCATIONS)
    assert refused.value.reason == "admin_handover"


def test_apply_orders_creation_tightening_bindings_widening_and_cleanup() -> None:
    """Within each phase IDs are sorted and unchanged bindings are skipped."""
    obsolete = "tessera:obsolete"
    native = NativeState(
        {_T: _policy(_CONTROL), obsolete: _policy(), _R: _policy(_READ, _CONTROL)},
        (
            _user("z-gain"),
            _user("z-neutral", _R),
            _user("z-loss", _ADMIN),
            _user("stable", _ADMIN),
            _user("a-loss", _ADMIN),
            _user("a-neutral", obsolete),
            _user("a-gain"),
        ),
    )
    target: Snapshot = {
        "groups": {
            _T: _policy(_READ),
            _S: _policy(),
            _R: _policy(_READ),
            _DEFAULT: _policy(),
        },
        "bindings": {
            "z-gain": [_R, _ADMIN],
            "a-gain": [_ADMIN],
            "z-neutral": [_S],
            "a-neutral": [_T],
            "z-loss": [_DEFAULT],
            "a-loss": [_READ_ONLY],
            "stable": [_ADMIN],
        },
    }
    plan = plan_apply(native, target, admin_revocations=frozenset({"z-loss", "a-loss"}))
    assert plan == WritePlan(
        (
            SetPolicy(_DEFAULT, _policy()),
            SetPolicy(_S, _policy()),
            SetPolicy(_R, _policy(_READ)),
            SetPolicy(_T, _policy()),
            Bind("a-gain", frozenset({_USERS}), frozenset({_ADMIN})),
            Bind("z-gain", frozenset({_USERS}), frozenset({_R, _ADMIN})),
            Bind("a-neutral", frozenset({obsolete}), frozenset({_T})),
            Bind("z-neutral", frozenset({_R}), frozenset({_S})),
            Bind("a-loss", frozenset({_ADMIN}), frozenset({_READ_ONLY})),
            Bind("z-loss", frozenset({_ADMIN}), frozenset({_DEFAULT})),
            SetPolicy(_T, _policy(_READ)),
            RemoveGroup(obsolete),
        ),
        (),
    )
    _check_transition(native, target, plan)


def test_role_expansion_does_not_reach_departing_user() -> None:
    """Every prefix excludes the new grant for R's departing member."""
    new_grant = (_Y, "control")
    native = NativeState(
        {_R: _policy(_READ), _DEFAULT: _policy()},
        (_user("owner", _ADMIN, owner=True), _user("leaves", _R), _user("stays", _R)),
    )
    target: Snapshot = {
        "groups": {_R: _policy(_READ, new_grant), _S: _policy(), _DEFAULT: _policy()},
        "bindings": {"leaves": [_S], "stays": [_R]},
    }
    plan = plan_apply(native, target, admin_revocations=_NO_REVOCATIONS)
    states = _check_transition(native, target, plan)
    assert all(new_grant not in _rights(state)["leaves"] for state in states)
    assert new_grant in _rights(states[-1])["stays"]


def test_unrecognised_native_policy_is_emptied_before_binding() -> None:
    """Even a native allow-all policy is cleared before a user enters its role."""
    native = NativeState(
        {_R: {"entities": True}},
        (_user("owner", _ADMIN, owner=True), _user("member", _READ_ONLY)),
    )
    target: Snapshot = {
        "groups": {_R: _policy(_CONTROL), _DEFAULT: _policy()},
        "bindings": {"member": [_R]},
    }
    plan = plan_apply(native, target, admin_revocations=_NO_REVOCATIONS)
    assert plan.steps == (
        SetPolicy(_DEFAULT, _policy()),
        SetPolicy(_R, _policy()),
        Bind("member", frozenset({_READ_ONLY}), frozenset({_R})),
        SetPolicy(_R, _policy(_CONTROL)),
    )
    _check_transition(native, target, plan)


def test_rollback_never_writes_back_a_false_leaf() -> None:
    """HA's permission merge asserts on false, so only true grants return."""
    native = NativeState(
        {_DEFAULT: _policy(), _R: _policy()},
        (_user("owner", _ADMIN, owner=True), _user("member", _R)),
    )
    before: Snapshot = {
        "groups": {
            _DEFAULT: _policy(),
            _R: {"entities": {"entity_ids": {_X: {"read": True, "control": False}}}},
        },
        "bindings": {"member": [_R]},
    }
    plan = plan_rollback(native, before, was_live=True)
    assert plan.steps == (SetPolicy(_R, _policy(_READ)),)


def test_false_and_empty_leaves_do_not_enter_the_intersection() -> None:
    """Both sides must explicitly grant the same action on the same entity."""
    old: JsonObject = {
        "entities": {
            "entity_ids": {_X: {"read": True, "control": True}, _Y: {"read": False}}
        }
    }
    new: JsonObject = {
        "entities": {
            "entity_ids": {
                _X: {"read": False, "control": True},
                _Y: {},
                _Z: {"read": True},
            }
        }
    }
    native = NativeState(
        {_DEFAULT: _policy(), _R: old},
        (_user("owner", _ADMIN, owner=True), _user("member", _R)),
    )
    target: Snapshot = {
        "groups": {_DEFAULT: _policy(), _R: new},
        "bindings": {"member": [_R]},
    }
    plan = plan_apply(native, target, admin_revocations=_NO_REVOCATIONS)
    assert plan.steps == (SetPolicy(_R, _policy(_CONTROL)), SetPolicy(_R, new))
    _check_transition(native, target, plan)


def test_cleanup_retains_groups_held_by_unmanaged_users_and_sorts_removals() -> None:
    """Obsolete groups held by an owner or generated account remain reachable."""
    native = NativeState(
        {
            _T: _policy(),
            _S: _policy(_READ),
            _R: _policy(),
            "tessera:a": _policy(),
            "tessera:z": _policy(),
        },
        (
            _user("owner", _ADMIN, _T, owner=True),
            _user("generated", _S, generated=True),
            _user("member", _R),
        ),
    )
    target: Snapshot = {
        "groups": {_DEFAULT: _policy()},
        "bindings": {"member": [_DEFAULT]},
    }
    plan = plan_apply(native, target, admin_revocations=_NO_REVOCATIONS)
    assert plan.steps[-3:] == (
        RemoveGroup("tessera:a"),
        RemoveGroup(_R),
        RemoveGroup("tessera:z"),
    )
    assert plan.kept_groups == (_S, _T)
    _check_transition(native, target, plan)


def test_identical_target_has_no_writes() -> None:
    """Established policies and bindings remain a no-op on repeat apply."""
    native = NativeState(
        {_DEFAULT: _policy(), _R: _policy(_READ)}, (_user("member", _R, _ADMIN),)
    )
    assert plan_apply(
        native, _snapshot(native), admin_revocations=_NO_REVOCATIONS
    ) == WritePlan((), ())


@pytest.mark.parametrize("was_live", [False, True])
def test_rollback_restores_memberships_without_restoring_revoked_admins(
    was_live: bool,
) -> None:
    """Ignore deleted/unmanaged users and drop unsupported or missing groups."""
    native = NativeState(
        {_R: _policy(_READ), _T: _policy(_CONTROL)},
        (
            _user("owner", _ADMIN, owner=True),
            _user("generated", _ADMIN, generated=True),
            _user("still-admin", _ADMIN, _R),
            _user("revoked-admin", _R),
            _user("new-admin", _ADMIN, _R),
            _user("new-member", _R, _T, _USERS),
            _user("regular", _R),
            _user("malformed", _T),
            _user("unsupported", _T),
        ),
    )
    before: Snapshot = {
        "groups": {_R: _policy(_READ), _S: {"entities": True}},
        "bindings": {
            "no-longer-exists": [_ADMIN],
            "owner": [_USERS],
            "generated": [_R],
            "still-admin": [_ADMIN],
            "revoked-admin": [_ADMIN, _R, _T],
            "regular": [_USERS],
            "malformed": [_S],
            "unsupported": ["external-group"],
        },
    }
    target = rollback_target(native, before, was_live=was_live)
    assert target == {
        "groups": {_DEFAULT: _policy(), _R: _policy(_READ), _S: _policy()},
        "bindings": {
            "still-admin": [_ADMIN],
            "revoked-admin": [_R],
            "new-admin": [_ADMIN, _R],
            "new-member": [_R] if was_live else [_USERS, _R],
            "regular": [_DEFAULT] if was_live else [_USERS],
            "malformed": [_S],
            "unsupported": [_DEFAULT],
        },
    }
    _check_transition(native, target, plan_rollback(native, before, was_live=was_live))


def test_rollback_drops_admin_acquired_after_snapshot_without_authorisation() -> None:
    """A newly granted admin group is removed during recovery for a known user."""
    native = NativeState(
        {_R: _policy()},
        (_user("owner", _ADMIN, owner=True), _user("new-admin", _ADMIN, _R)),
    )
    before: Snapshot = {"groups": {_R: _policy()}, "bindings": {"new-admin": [_R]}}
    target = rollback_target(native, before, was_live=True)
    assert target == before
    assert plan_rollback(native, before, was_live=True).steps == (
        Bind("new-admin", frozenset({_ADMIN, _R}), frozenset({_R})),
    )


def test_rollback_refuses_removing_last_active_admin() -> None:
    """An external change since the snapshot can leave no common active admin."""
    native = NativeState({}, (_user("last", _ADMIN), _user("former")))
    before: Snapshot = {
        "groups": {},
        "bindings": {"last": [_USERS], "former": [_ADMIN]},
    }
    with pytest.raises(PlanRefused) as refused:
        plan_rollback(native, before, was_live=False)
    assert refused.value.reason == "admin_handover"


def test_interrupted_first_apply_cannot_give_new_user_unrecorded_allow_all() -> None:
    """Losing the temporary role leaves a new user in the empty default group."""
    native = NativeState(
        {_T: _policy(_READ)}, (_user("owner", _ADMIN, owner=True), _user("arrived", _T))
    )
    before: Snapshot = {"groups": {}, "bindings": {}}
    target = rollback_target(native, before, was_live=False)
    assert target == {
        "groups": {_DEFAULT: _policy()},
        "bindings": {"arrived": [_DEFAULT]},
    }
    end = _check_transition(
        native, target, plan_rollback(native, before, was_live=False)
    )[-1]
    assert _rights(end)["arrived"] == set()


def test_interrupted_first_apply_restores_recorded_system_users() -> None:
    """The first apply can return a known user to the original system group."""
    native = NativeState(
        {_T: _policy(_READ)},
        (_user("owner", _ADMIN, owner=True), _user("member", _T)),
    )
    before: Snapshot = {"groups": {}, "bindings": {"member": [_USERS]}}
    assert rollback_target(native, before, was_live=False) == before
    plan = plan_rollback(native, before, was_live=False)
    assert plan.steps == (
        Bind("member", frozenset({_T}), frozenset({_USERS})),
        RemoveGroup(_T),
    )
    _check_transition(native, before, plan)


def test_rollback_of_revoked_admin_only_binding_uses_empty_default() -> None:
    """A completed admin revocation cannot become an unrecorded allow-all grant."""
    native = NativeState(
        {_R: _policy(_READ)},
        (_user("owner", _ADMIN, owner=True), _user("revoked", _R)),
    )
    before: Snapshot = {"groups": {}, "bindings": {"revoked": [_ADMIN]}}
    target = rollback_target(native, before, was_live=False)
    assert target == {
        "groups": {_DEFAULT: _policy()},
        "bindings": {"revoked": [_DEFAULT]},
    }
    _check_transition(native, target, plan_rollback(native, before, was_live=False))


def test_rollback_cannot_enlarge_an_unrecorded_role_or_restore_default_grants() -> None:
    """A restored role's old grants need evidence of prior membership."""
    native = NativeState(
        {_R: _policy(_READ), _S: _policy(_READ, _CONTROL)},
        (
            _user("owner", _ADMIN, owner=True),
            _user("arrived", _R, _S),
            _user("established", _R),
        ),
    )
    before: Snapshot = {
        "groups": {
            _R: _policy(_READ, _CONTROL),
            _S: _policy(_READ),
            _DEFAULT: _policy(_CONTROL),
        },
        "bindings": {"established": [_R]},
    }
    target = rollback_target(native, before, was_live=True)
    assert target["groups"][_DEFAULT] == _policy()
    assert target["bindings"] == {"arrived": [_S], "established": [_R]}
    end = _check_transition(
        native, target, plan_rollback(native, before, was_live=True)
    )[-1]
    assert _rights(end)["arrived"] == {_READ}
    assert _rights(end)["established"] == {_READ, _CONTROL}


def test_step_simulation_validates_preconditions_and_does_not_mutate_inputs() -> None:
    """Binding simulation rejects stale inputs and never deletes referenced groups."""
    native = NativeState(
        {_R: _policy(_READ)}, (_user("owner", _ADMIN, _R, owner=True), _user("member"))
    )
    original = deepcopy(native)
    with pytest.raises(ValueError, match="precondition"):
        apply_step(native, Bind("member", frozenset({_R}), frozenset({_READ_ONLY})))
    with pytest.raises(ValueError, match="precondition"):
        apply_step(native, Bind("absent", frozenset({_USERS}), frozenset({_R})))
    with pytest.raises(ValueError, match="precondition"):
        apply_step(native, Bind("owner", frozenset({_ADMIN, _R}), frozenset({_ADMIN})))
    with pytest.raises(ValueError, match="requires existing groups"):
        apply_step(native, Bind("member", frozenset({_USERS}), frozenset({_S})))
    with pytest.raises(ValueError, match="still held"):
        apply_step(native, RemoveGroup(_R))
    with pytest.raises(ValueError, match="require a Tessera group"):
        apply_step(native, RemoveGroup(_USERS))
    changed = _policy(_CONTROL)
    after = apply_step(native, SetPolicy(_R, changed))
    changed.clear()
    assert native == original
    assert after.groups[_R] == _policy(_CONTROL)
    assert after.users == native.users


def _random_policy(random: Random) -> JsonObject:
    return _policy(
        *(grant for grant in (_READ, _CONTROL, (_Y, "read")) if random.randrange(2))
    )


def _random_case(random: Random, *, was_live: bool) -> tuple[NativeState, Snapshot]:
    old = {role: _random_policy(random) for role in (_R, _S, _T) if random.randrange(2)}
    if was_live:
        old[_DEFAULT] = _policy()
        if _R in old and random.randrange(5) == 0:
            old[_R] = {"entities": True}
    new = {role: _random_policy(random) for role in (_R, _S, _T) if random.randrange(2)}
    new[_DEFAULT] = _policy()
    owner = random.choice([True, False])
    users = [
        _user("anchor", _ADMIN, *random.sample(list(old), k=bool(old)), owner=owner),
    ]
    bindings: dict[str, list[str]] = {} if owner else {"anchor": [_ADMIN]}
    for user_id in ("a", "b"):
        old_ids = random.sample(
            [*old, _ADMIN, _READ_ONLY] + ([] if was_live else [_USERS]),
            k=random.randint(1, 2),
        )
        new_ids = random.sample([*new, _ADMIN, _READ_ONLY], k=random.randint(1, 2))
        users.append(_user(user_id, *old_ids, active=bool(random.randrange(2))))
        bindings[user_id] = new_ids
    return NativeState(old, tuple(users)), {"groups": new, "bindings": bindings}


def test_random_prefixes_preserve_rights_references_and_admin_reachability() -> None:
    """Check every apply prefix and every recovery prefix in 2,000 seeded cases."""
    started = perf_counter()
    random = Random(20261222)
    for case in range(2_000):
        was_live = bool(case % 2)
        native, target = _random_case(random, was_live=was_live)
        before = _snapshot(native)
        before_rights = _rights(native)
        apply = plan_apply(
            native, target, admin_revocations=frozenset(before["bindings"])
        )
        for partial in _check_transition(native, target, apply):
            recovery_target = rollback_target(partial, before, was_live=was_live)
            recovery = plan_rollback(partial, before, was_live=was_live)
            recovery_states = _check_transition(partial, recovery_target, recovery)
            for interrupted in recovery_states:
                retry_target = rollback_target(interrupted, before, was_live=was_live)
                retry = plan_rollback(interrupted, before, was_live=was_live)
                end = _check_transition(interrupted, retry_target, retry)[-1]
                for user_id, rights in _rights(end).items():
                    assert rights <= before_rights[user_id]
    assert perf_counter() - started < 20
