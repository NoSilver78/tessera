"""Shared auth guards, snapshot types, and permission probes for Tessera."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from ._user_helpers import _user_group_ids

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
#   sub-policy, enforced by the native writer — so that lookup is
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
#   2026.12 → 2027.1: all of permissions/ byte-identical; models.py only hides
#   secrets from repr (2026.12.4 → 2027.1.0b0, verified 2027-01-02).
#   auth_store.py gained the revocation of unredeemed credentials and an owner
#   for its Store; _groups, _data_to_save() and async_get_groups are unchanged,
#   as are the AuthManager methods Tessera calls. helpers/storage.py changed in
#   a way that reaches Tessera: Store.async_save() raises write errors it used
#   to log, so the confirming writers treat both the same.
#   2027.1 is listed explicitly after validation against the beta. The version
#   pin follows when the 2027.1.0 release tag is available.
SUPPORTED_HA_AUTH_FEATURES = frozenset(
    {
        "2026.7",
        "2026.8",
        "2026.9",
        "2026.10",
        "2026.11",
        SUPPORTED_HA_AUTH_FEATURE,
        "2027.1",
    }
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


class LockoutRisk(AuthAdapterError):
    """Raised when a write could remove owner/admin recovery access."""


class AuthGroupLike(Protocol):
    """Small mutable subset of Home Assistant auth group objects."""

    id: str
    name: str
    policy: dict[str, Any]
    system_generated: bool


@dataclass(frozen=True)
class UserGroupSnapshot:
    """Secret-free snapshot of one managed user's native group ids."""

    user_id: str
    group_ids: tuple[str, ...]


@dataclass(frozen=True)
class AuthRecoverySnapshot:
    """Namespace-guarded recovery snapshot for managed Tessera users."""

    users: tuple[UserGroupSnapshot, ...]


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


def _is_managed_user(user: Any) -> bool:
    """Return whether Tessera manages this user (not owner, not system-generated)."""
    return not getattr(user, "is_owner", False) and not getattr(
        user, "system_generated", False
    )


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

    Shared by the native and recovery writers. Each caller builds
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
