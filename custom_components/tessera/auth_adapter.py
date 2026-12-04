"""Native-auth adapters for Tessera's enforce path.

These adapters encapsulate the *only* code that mutates Home Assistant's native
auth store, and are wired into the enforce path (E3.5: setup applies an enforce
plan when the persisted mode is enforce). Every write is fail-closed behind a
version guard (``SUPPORTED_HA_AUTH_VERSION``), the ``tessera:`` namespace guard,
and an owner/admin lockout check — see docs/spec-e3-enforce.md.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from ._user_helpers import _user_group_ids
from .const import MODE_OFF
from .schema import TesseraConfigData

# The newest HA release whose native auth store has been validated against
# these adapters. Home Assistant ships breaking auth-store changes only in the
# monthly *feature* line (YEAR.MONTH); patch releases within a line
# (YEAR.MONTH.PATCH) are bugfix-only and do not migrate the auth store. Tessera
# therefore validates a feature line and tolerates any patch inside it, so a
# routine HA patch bump does not needlessly drop the enforce path to monitor.
SUPPORTED_HA_AUTH_VERSION = "2026.12.0"
SUPPORTED_HA_AUTH_FEATURE = ".".join(SUPPORTED_HA_AUTH_VERSION.split(".")[:2])

# Every feature line validated against these adapters, not just the newest one.
# A line stays in this set as long as its auth store is byte-compatible with the
# subset the adapters touch (``_groups``, ``_data_to_save()``, ``models.Group``,
# ``permissions``), so users who have not taken the latest monthly HA release
# keep a working enforce path instead of silently dropping to monitor.
#
# Adding a line is a *verification* step, not a version bump: diff HA's
# ``homeassistant/auth/auth_store.py``, ``auth/models.py`` and
# ``auth/permissions/`` between the newest validated tag and the candidate tag,
# and only add it when the touched subset is unchanged.
#   2026.7 → 2026.8: auth_store.py byte-identical, permissions/ unchanged,
#   models.Group unchanged (verified 2026-08-16).
#   2026.8 → 2026.9: auth_store.py and models.py byte-identical.
#   permissions/entities.py changed, but not in a way Tessera can reach: HA's
#   *area* sub-policy now resolves a device's effective area
#   (dr.async_get_effective_area_id, for child-device area inheritance). The
#   compiler emits entity_ids leaves only — never an area/device/domain
#   sub-policy, enforced by _assert_allow_only_policy — so that lookup is
#   unreachable from a tessera: group (verified 2026-10-25).
#   2026.9 → 2026.10: auth_store.py byte-identical; models.Group unchanged
#   (models.py only gained PKCE fields on AuthFlowContext, which is the login
#   flow, not the group model). permissions/ swapped voluptuous for probatio
#   (HA calls install_as_voluptuous() at import time) — a schema *library*
#   swap at identical policy shape; HA's real PolicyPermissions still grants
#   exactly Tessera's allow-only policy and nothing else
#   (tests/test_ha_auth_contract.py, green on both lines; verified 2026-10-25).
#   2026.10 → 2026.11: auth_store.py, models.py and all of permissions/
#   byte-identical (2026.10.4 → 2026.11.1). auth/__init__.py changed (login
#   flow, provider initialisation, duplicate-credentials guard), but the three
#   AuthManager methods Tessera calls — async_get_users, async_get_user,
#   async_update_user — are unchanged; contract tests and mypy --strict green
#   against 2026.11.1 (verified 2026-11-15, issue #71).
#   2026.11 → 2026.12: models.py and all 9 files in permissions/ are
#   byte-identical (2026.11.1 → 2026.12.0b0, verified 2026-11-26).
#   auth_store.py changed in six hunks for long-lived token usage debouncing
#   and shutdown flush. _data_to_save() gained only a three-line timer
#   cancellation prologue; serialization, _groups, self._store and
#   async_get_groups are unchanged.
#   Repeated against the 2026.12.0 release tag (verified 2026-12-03):
#   auth_store.py, models.py, auth/__init__.py, all of permissions/ and
#   helpers/device_registry.py are byte-identical between 2026.12.0b0 and
#   2026.12.0, so the beta validation carries over and the pin moves here.
SUPPORTED_HA_AUTH_FEATURES = frozenset(
    {"2026.7", "2026.8", "2026.9", "2026.10", "2026.11", SUPPORTED_HA_AUTH_FEATURE}
)
TESSERA_GROUP_PREFIX = "tessera:"
GROUP_ID_ADMIN = "system-admin"
GROUP_ID_READ_ONLY = "system-read-only"
GROUP_ID_USER = "system-users"
ALLOWED_NATIVE_GROUP_IDS = frozenset({GROUP_ID_ADMIN, GROUP_ID_READ_ONLY})


class AuthAdapterError(RuntimeError):
    """Base class for fail-closed native-auth adapter errors."""


class UnsupportedAuthVersion(AuthAdapterError):
    """Raised before writes when the HA auth-store version is unsupported."""


class UnsafeAuthTarget(AuthAdapterError):
    """Raised when a write target violates Tessera namespace guards."""


class AllowOnlyPolicyViolation(UnsafeAuthTarget):
    """Raised when a native policy is not Tessera's allow-only shape."""


class IncompleteSuperset(AuthAdapterError):
    """Raised when a user binding omits expected Tessera role groups."""


class LockoutRisk(AuthAdapterError):
    """Raised when a write could remove owner/admin recovery access."""


class AuthGroupLike(Protocol):
    """Small mutable subset of Home Assistant auth group objects."""

    id: str
    name: str
    policy: dict[str, Any]
    system_generated: bool


class AuthStoreLike(Protocol):
    """Small private HA auth-store subset used by E1 adapters."""

    _groups: dict[str, AuthGroupLike]
    _store: Any

    async def async_get_groups(self) -> list[AuthGroupLike]:
        """Load and return groups from the auth store."""
        ...

    def _data_to_save(self) -> dict[str, Any]:
        """Return HA auth-store payload for persistence."""
        ...


class AuthLike(Protocol):
    """Small Home Assistant auth subset used by E1 adapters."""

    _store: AuthStoreLike

    async def async_update_user(self, user: Any, **kwargs: Any) -> None:
        """Update one user through HA's public REPLACE binding API."""
        ...

    async def async_get_users(self) -> list[Any]:
        """Return Home Assistant users."""
        ...


class HassAuthLike(Protocol):
    """Home Assistant subset needed by the native-auth adapters."""

    auth: AuthLike


GroupFactory = Callable[[str, str, dict[str, Any]], AuthGroupLike]


@dataclass(frozen=True)
class UserGroupSnapshot:
    """Secret-free snapshot of one managed user's native group ids."""

    user_id: str
    group_ids: tuple[str, ...]


@dataclass(frozen=True)
class AuthRecoverySnapshot:
    """Namespace-guarded recovery snapshot for managed Tessera users."""

    users: tuple[UserGroupSnapshot, ...]


@dataclass(frozen=True)
class AuthRestoreResult:
    """Result of restoring managed user group bindings."""

    restored_user_ids: tuple[str, ...]


class AuthPolicyStoreAdapter:
    """Version-guarded access to native HA group policy storage.

    It exposes the private auth-store choke point behind a narrow guard; the E3
    enforce path uses it behind the version/namespace/lockout guards.
    """

    def __init__(
        self,
        hass: HassAuthLike,
        *,
        ha_version: str | None = None,
        group_factory: GroupFactory | None = None,
    ) -> None:
        """Initialize the policy-store adapter.

        Args:
            hass: Home Assistant instance or a test double.
            ha_version: Optional version override for tests.
            group_factory: Optional HA group factory for tests.
        """
        self._hass = hass
        self._ha_version = ha_version or _homeassistant_version()
        self._group_factory = group_factory or _make_group

    async def async_get_group_policy(self, group_id: str) -> dict[str, Any] | None:
        """Return a defensive copy of one Tessera native group policy."""
        _assert_tessera_group_id(group_id)
        store = self._hass.auth._store
        await store.async_get_groups()
        group = store._groups.get(group_id)
        if group is None:
            return None
        return deepcopy(group.policy)

    async def async_list_tessera_group_ids(self) -> list[str]:
        """Return all current Tessera-managed native group ids."""
        store = self._hass.auth._store
        await store.async_get_groups()
        return sorted(
            group_id
            for group_id in store._groups
            if group_id.startswith(TESSERA_GROUP_PREFIX)
        )

    async def async_set_group_policy(
        self, group_id: str, name: str, policy: Mapping[str, Any]
    ) -> None:
        """Create or update one Tessera native group policy.

        Raises:
            UnsupportedAuthVersion: If HA auth-store version is not allow-listed.
            UnsafeAuthTarget: If ``group_id`` is outside the ``tessera:`` namespace.
        """
        self._assert_supported_version()
        _assert_tessera_group_id(group_id)
        _assert_allow_only_policy(policy)
        store = self._hass.auth._store
        await store.async_get_groups()
        policy_copy = deepcopy(dict(policy))
        group = store._groups.get(group_id)
        if group is None:
            store._groups[group_id] = self._group_factory(group_id, name, policy_copy)
        else:
            if group.system_generated:
                raise UnsafeAuthTarget(f"{group_id} is system-generated")
            if group.name == name and group.policy == policy_copy:
                return  # nothing to write; keeps a recompile of an unchanged plan quiet
            group.name = name
            group.policy = policy_copy
        await _async_persist_auth_store(store)
        # HA caches each user's permissions from the policies of their groups;
        # an in-place policy change reaches a holder only once that cache drops.
        for user in await self._hass.auth.async_get_users():
            if group_id in _user_group_ids(user):
                _invalidate_permission_cache(user)

    async def async_remove_group(self, group_id: str) -> None:
        """Remove a Tessera native group if present."""
        self._assert_supported_version()
        _assert_tessera_group_id(group_id)
        store = self._hass.auth._store
        await store.async_get_groups()
        group = store._groups.get(group_id)
        if group is not None and group.system_generated:
            raise UnsafeAuthTarget(f"{group_id} is system-generated")
        if group is not None:
            # HA's auth store resolves every user's ``group_ids`` on load with a
            # bare ``groups[group_id]``; a dangling id makes the whole store fail
            # to load and nobody can log in. Never remove a group a user still
            # holds — callers rebind first.
            for user in await self._hass.auth.async_get_users():
                if group_id in _user_group_ids(user):
                    raise UnsafeAuthTarget(f"{group_id} is still bound to a user")
        store._groups.pop(group_id, None)
        await _async_persist_auth_store(store)

    def _assert_supported_version(self) -> None:
        """Raise before writes when the current HA version is unsupported."""
        _assert_supported_auth_version(self._ha_version)


class UserBindingAdapter:
    """Version-guarded public ``async_update_user(group_ids=...)`` wrapper."""

    def __init__(self, hass: HassAuthLike, *, ha_version: str | None = None) -> None:
        """Initialize the user-binding adapter."""
        self._hass = hass
        self._ha_version = ha_version or _homeassistant_version()

    async def async_bind_full_superset(
        self,
        user: Any,
        full_group_ids: Collection[str],
        *,
        expected_tessera_group_ids: Collection[str],
    ) -> None:
        """Bind a managed user to the full intended native group superset.

        REPLACE semantics: ``full_group_ids`` wholly replaces the user's native
        ``group_ids``. The caller must acknowledge every Tessera group the user
        currently holds in ``expected_tessera_group_ids`` (computed from the
        user's live membership, docs/spec-e3-enforce.md §8); an unacknowledged
        current Tessera group fails closed, so a binding computed against a
        stale view cannot silently overwrite it. Acknowledged groups may be
        dropped — that is how a role revocation reaches HA.

        Args:
            user: HA user or test double to update.
            full_group_ids: Complete replacement set for ``user.group_ids``.
            expected_tessera_group_ids: The user's current Tessera groups, as
                seen by the caller when it computed ``full_group_ids``.
        """
        self._assert_supported_version()
        sorted_group_ids = _validate_full_group_superset(
            user, full_group_ids, expected_tessera_group_ids
        )
        if sorted_group_ids == _user_group_ids(user):
            # No write, so no ``user_updated`` event: the recompile that Tessera's
            # own previous write triggered ends here instead of looping. The
            # permission cache is still dropped — HA caches ``User.permissions``
            # from the group policies, and a policy that changed in place (an
            # entity left a granted area) must not keep granting until restart.
            # Dropping the cache fires no event.
            _invalidate_permission_cache(user)
            return
        await self._hass.auth.async_update_user(user, group_ids=sorted_group_ids)
        invalidate_cache = getattr(user, "invalidate_cache", None)
        if callable(invalidate_cache):
            invalidate_cache()

    async def async_restore_exact_groups(
        self, user: Any, group_ids: Collection[str]
    ) -> None:
        """Restore one managed user to an exact pre-install group set.

        Unlike enforce binding, restore must be allowed to drop current
        ``tessera:*`` groups and re-apply the captured original (including
        ``system-users``). It still rejects owner/system-generated users and
        refuses admin demotion.
        """
        self._assert_supported_version()
        sorted_group_ids = _validate_exact_restore_binding(user, group_ids)
        await self._hass.auth.async_update_user(user, group_ids=sorted_group_ids)
        invalidate_cache = getattr(user, "invalidate_cache", None)
        if callable(invalidate_cache):
            invalidate_cache()

    async def async_strip_tessera_groups(self, user: Any) -> None:
        """Remove only ``tessera:*`` ids from any user, owner included.

        Restore never rebinds the owner or system-generated users, but HA lets
        an admin put a group on the owner by hand. Such a binding would keep the
        group alive and block every restore. Dropping an allow-list group can
        only narrow a user's grants, never widen them, so this is safe for
        users Tessera otherwise leaves alone.
        """
        self._assert_supported_version()
        current = _user_group_ids(user)
        kept = [
            group_id
            for group_id in current
            if not group_id.startswith(TESSERA_GROUP_PREFIX)
        ]
        if kept == current:
            return
        await self._hass.auth.async_update_user(user, group_ids=kept)
        invalidate_cache = getattr(user, "invalidate_cache", None)
        if callable(invalidate_cache):
            invalidate_cache()

    def snapshot_user_groups(self, users: Iterable[Any]) -> AuthRecoverySnapshot:
        """Capture namespace-guarded group bindings for managed Tessera users."""
        return self.snapshot_managed_user_groups(users, include_without_tessera=False)

    def snapshot_managed_user_groups(
        self, users: Iterable[Any], *, include_without_tessera: bool
    ) -> AuthRecoverySnapshot:
        """Capture namespace-guarded group bindings for managed users."""
        snapshots: list[UserGroupSnapshot] = []
        for user in users:
            if not _is_managed_user(user):
                # Owner/system-generated users are never bound or restored by
                # Tessera; excluding them keeps the full pre-install snapshot
                # writable instead of raising on the first unmanaged user.
                continue
            group_ids = _user_group_ids(user)
            if not include_without_tessera and not any(
                group_id.startswith(TESSERA_GROUP_PREFIX) for group_id in group_ids
            ):
                continue
            snapshots.append(
                UserGroupSnapshot(
                    user_id=_user_id(user),
                    group_ids=tuple(_capture_managed_group_ids(user)),
                )
            )
        return AuthRecoverySnapshot(users=tuple(snapshots))

    def _assert_supported_version(self) -> None:
        """Raise before writes when the current HA version is unsupported."""
        _assert_supported_auth_version(self._ha_version)


class PermissionProbeAdapter:
    """Read/control check wrapper used by monitor, verify, and impersonation."""

    def check_entity(
        self, user: Any, entity_id: str, level: Literal["read", "control"]
    ) -> bool:
        """Return whether ``user`` may access ``entity_id`` at ``level``.

        ``level`` is passed straight through to Home Assistant: the Tessera
        levels ``"read"`` and ``"control"`` are exactly HA's native entity
        permission keys (``POLICY_READ`` / ``POLICY_CONTROL``).
        """
        return bool(user.permissions.check_entity(entity_id, level))


class RecoveryController:
    """Recovery helpers for the enforce path: snapshot, restore, lockout guards."""

    def __init__(self, hass: HassAuthLike, binding: UserBindingAdapter) -> None:
        """Initialize recovery helpers with a guarded binding adapter."""
        self._hass = hass
        self._binding = binding

    async def async_snapshot(
        self,
        users: Iterable[Any] | None = None,
        *,
        include_without_tessera: bool = False,
    ) -> AuthRecoverySnapshot:
        """Return a namespace-guarded managed-user group snapshot."""
        source_users = (
            list(users)
            if users is not None
            else await self._hass.auth.async_get_users()
        )
        return self._binding.snapshot_managed_user_groups(
            source_users, include_without_tessera=include_without_tessera
        )

    async def async_restore(
        self, snapshot: AuthRecoverySnapshot, users_by_id: Mapping[str, Any]
    ) -> AuthRestoreResult:
        """Restore managed users to a previously captured full group superset."""
        restored: list[str] = []
        for user_snapshot in snapshot.users:
            user = users_by_id[user_snapshot.user_id]
            tessera_groups = [
                group_id
                for group_id in user_snapshot.group_ids
                if group_id.startswith(TESSERA_GROUP_PREFIX)
            ]
            if tessera_groups:
                await self._binding.async_bind_full_superset(
                    user,
                    user_snapshot.group_ids,
                    expected_tessera_group_ids=tessera_groups,
                )
            else:
                await self._binding.async_restore_exact_groups(
                    user, user_snapshot.group_ids
                )
            restored.append(user_snapshot.user_id)
        return AuthRestoreResult(restored_user_ids=tuple(restored))

    async def async_has_owner_or_admin(self) -> bool:
        """Return whether at least one active owner/admin recovery user exists."""
        users = await self._hass.auth.async_get_users()
        return any(_is_active_owner_or_admin(user) for user in users)

    async def async_assert_no_admin_lockout(self) -> None:
        """Fail closed when no active owner/admin recovery path remains."""
        if not await self.async_has_owner_or_admin():
            raise LockoutRisk("no active owner/admin recovery user remains")

    async def async_fail_safe_to_off(self, store: Any) -> TesseraConfigData:
        """Persist Tessera mode ``off`` without touching native HA auth state."""
        config = await store.async_load_config()
        config["mode"] = MODE_OFF
        await store.async_save_config(config)
        return cast(TesseraConfigData, config)


def _homeassistant_version() -> str:
    """Return the running Home Assistant version lazily."""
    from homeassistant.const import __version__ as ha_version

    return str(ha_version)


def _make_group(group_id: str, name: str, policy: dict[str, Any]) -> AuthGroupLike:
    """Create a native HA group object lazily."""
    from homeassistant.auth import models

    return cast(
        AuthGroupLike,
        models.Group(id=group_id, name=name, policy=policy, system_generated=False),
    )


def _invalidate_permission_cache(user: Any) -> None:
    """Drop HA's cached ``User.permissions`` (test doubles may not have one)."""
    invalidate_cache = getattr(user, "invalidate_cache", None)
    if callable(invalidate_cache):
        invalidate_cache()


async def _async_persist_auth_store(store: AuthStoreLike) -> None:
    """Persist HA auth-store private group mutations."""
    await store._store.async_save(store._data_to_save())


def _validate_full_group_superset(
    user: Any,
    full_group_ids: Collection[str],
    expected_tessera_group_ids: Collection[str],
) -> list[str]:
    """Validate a complete replacement group set before binding a user."""
    _assert_managed_user(user)
    group_ids = set(full_group_ids)
    if not group_ids:
        raise IncompleteSuperset("full_group_ids must not be empty")
    for group_id in group_ids:
        _assert_allowed_binding_group_id(group_id)
    expected_group_ids = set(expected_tessera_group_ids)
    for group_id in expected_group_ids:
        _assert_tessera_group_id(group_id)
    current_group_ids = set(_user_group_ids(user))
    current_tessera_group_ids = {
        group_id
        for group_id in current_group_ids
        if group_id.startswith(TESSERA_GROUP_PREFIX)
    }
    unasserted_current = current_tessera_group_ids - expected_group_ids
    if unasserted_current:
        raise IncompleteSuperset(
            "expected_tessera_group_ids missing current Tessera groups: "
            f"{sorted(unasserted_current)}"
        )
    # ``expected_tessera_group_ids`` is the caller's acknowledgement of every
    # Tessera group the user holds *now* (checked above, so a concurrent change
    # cannot be overwritten blind). It is deliberately NOT required to survive
    # in ``group_ids``: a revoked role must be droppable. An earlier "no-drop"
    # check here failed every revocation under enforce, and the failed apply
    # then rolled everybody back to the unrestricted pre-install state.
    if GROUP_ID_ADMIN in current_group_ids and GROUP_ID_ADMIN not in group_ids:
        raise LockoutRisk("refusing to remove system-admin from an admin user")
    # Admin assignment (the `change` tier) is governed by the PLAN
    # (_has_admin_role -> system-admin), NOT this choke point: the structural
    # validator has no role context, so it must not second-guess a legitimate
    # is_admin-role promotion. (An earlier guard here silently broke enforce for
    # every admin-role assignment — caught by the verification panel.)
    return sorted(group_ids)


def _capture_managed_group_ids(user: Any) -> list[str]:
    """Capture one managed user's CURRENT group ids for the recovery snapshot.

    Records the pre-install state verbatim — it must NOT apply the
    forward-binding allow-list (``_assert_allowed_binding_group_id``). Normal
    non-admin HA users carry ``system-users`` (the allow-all group); rejecting
    it here raised on the first such user and silently fail-safed enforce to
    monitor on every real install. The allow-list belongs on the FORWARD
    enforce binding (``_validate_full_group_superset``) only.
    """
    _assert_managed_user(user)
    return sorted(_user_group_ids(user))


def _validate_exact_restore_binding(user: Any, group_ids: Collection[str]) -> list[str]:
    """Validate an exact restore replacement group set.

    Restore writes the captured pre-install snapshot back verbatim, so it must
    NOT apply the forward-binding allow-list — the original legitimately
    contains ``system-users`` (or other native groups) for normal users.
    Snapshot integrity itself is validated on load (``validate_state_data``);
    here only the managed-user guard and the admin-demotion lockout guard apply.
    """
    _assert_managed_user(user)
    # No per-user admin-demotion refusal here: restore puts back the captured
    # pre-install state, and a user promoted through an ``is_admin`` role under
    # enforce must lose that promotion again. Refusing it made every later
    # restore fail for good. The lockout protection that matters — at least one
    # active owner/admin survives — is checked over the whole restore plan by
    # the caller (``_assert_owner_or_admin_survives_in``).
    return sorted(set(group_ids))


def _ha_feature_line(ha_version: str) -> str:
    """Return the ``YEAR.MONTH`` feature line of an HA version string."""
    return ".".join(str(ha_version).split(".")[:2])


def _ha_line_sort_key(feature_line: str) -> tuple[int, int]:
    """Order feature lines numerically, so 2026.10 sorts after 2026.9.

    Lexicographic order would put the two-digit month 2026.10 *before* 2026.7
    and make the guard's error message read like a typo.
    """
    year, month = feature_line.split(".")[:2]
    return int(year), int(month)


def _assert_supported_auth_version(ha_version: str) -> None:
    """Raise before writes when the current HA auth feature line is unsupported.

    Matches on the ``YEAR.MONTH`` feature line — the granularity at which HA
    ships auth-store changes — so any patch inside a validated line is accepted,
    while an unvalidated monthly release is fail-closed.
    """
    if _ha_feature_line(ha_version) not in SUPPORTED_HA_AUTH_FEATURES:
        expected = ", ".join(
            f"{line}.x"
            for line in sorted(SUPPORTED_HA_AUTH_FEATURES, key=_ha_line_sort_key)
        )
        raise UnsupportedAuthVersion(
            f"unsupported HA auth version {ha_version}; "
            f"expected one of {expected} "
            f"(newest validated: {SUPPORTED_HA_AUTH_VERSION})"
        )


def _assert_allow_only_policy(policy: Mapping[str, Any]) -> None:
    """Reject native policy shapes outside Tessera's entity allow-list subset."""
    if not isinstance(policy, Mapping) or set(policy) != {"entities"}:
        raise AllowOnlyPolicyViolation("allow-only")
    entities = policy["entities"]
    if not isinstance(entities, Mapping) or set(entities) != {"entity_ids"}:
        raise AllowOnlyPolicyViolation("allow-only")
    entity_ids = entities["entity_ids"]
    if not isinstance(entity_ids, Mapping):
        raise AllowOnlyPolicyViolation("allow-only")
    for leaf in entity_ids.values():
        if not isinstance(leaf, Mapping):
            raise AllowOnlyPolicyViolation("allow-only")
        if any(key not in {"read", "control"} for key in leaf):
            raise AllowOnlyPolicyViolation("allow-only")
        if any(not isinstance(value, bool) for value in leaf.values()):
            raise AllowOnlyPolicyViolation("allow-only")


def _is_managed_user(user: Any) -> bool:
    """Return whether Tessera manages this user (not owner, not system-generated)."""
    return not getattr(user, "is_owner", False) and not getattr(
        user, "system_generated", False
    )


def _assert_managed_user(user: Any) -> None:
    """Reject owner/system-generated users from native binding writes."""
    if getattr(user, "is_owner", False):
        raise LockoutRisk("owner users are not managed by Tessera")
    if getattr(user, "system_generated", False):
        raise UnsafeAuthTarget("system-generated users are not managed by Tessera")


def _assert_tessera_group_id(group_id: str) -> None:
    """Require the Tessera-managed group namespace."""
    if not group_id.startswith(TESSERA_GROUP_PREFIX):
        raise UnsafeAuthTarget(f"{group_id} is outside the Tessera namespace")


def _assert_allowed_binding_group_id(group_id: str) -> None:
    """Reject allow-all and non-Tessera groups from managed bindings."""
    if group_id == GROUP_ID_USER:
        raise UnsafeAuthTarget("system-users allow-all group is forbidden")
    if group_id in ALLOWED_NATIVE_GROUP_IDS:
        return
    _assert_tessera_group_id(group_id)


def _assert_owner_or_admin_survives_in(
    target_group_ids_by_user: Mapping[str, set[str]],
    users_by_id: Mapping[str, Any],
    *,
    message: str,
) -> None:
    """Fail closed if no active owner/admin recovery user survives.

    Shared by the enforce-plan and restore lockout prechecks. Each caller builds
    ``target_group_ids_by_user`` from its own source and passes its own message.
    """
    for user_id, user in users_by_id.items():
        if not getattr(user, "is_active", True):
            continue
        if getattr(user, "system_generated", False):
            continue
        if getattr(user, "is_owner", False):
            return
        group_ids = target_group_ids_by_user.get(user_id, set(_user_group_ids(user)))
        if GROUP_ID_ADMIN in group_ids:
            return
    raise LockoutRisk(message)


def _user_id(user: Any) -> str:
    """Return a stable user id from HA user or test double objects."""
    user_id = getattr(user, "id", None)
    if not isinstance(user_id, str) or not user_id:
        # Layer-specific: auth writes use UnsafeAuthTarget; do not consolidate.
        raise UnsafeAuthTarget("managed users require a stable id")
    return user_id


def _is_active_owner_or_admin(user: Any) -> bool:
    """Return whether a user preserves the owner/admin recovery path."""
    if not getattr(user, "is_active", True):
        return False
    if getattr(user, "system_generated", False):
        return False
    if getattr(user, "is_owner", False):
        return True
    return GROUP_ID_ADMIN in set(_user_group_ids(user))
