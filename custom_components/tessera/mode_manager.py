"""Read-only enforce planning for Tessera E3 (wired into setup's enforce path)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, Protocol, TypedDict, cast

from ._user_helpers import _is_unmanaged_user, _user_group_ids
from .auth_adapter import (
    GROUP_ID_ADMIN,
    GROUP_ID_READ_ONLY,
    TESSERA_GROUP_PREFIX,
    UnsupportedAuthVersion,
    _assert_supported_auth_version,
    _homeassistant_version,
)
from .compiler import NativePolicy
from .const import DOMAIN
from .d9_gate import evaluate_d9_gate
from .linter import LintReport, has_blocking_conflicts, lint_cross_role
from .monitor import compile_current
from .resolver import AreaEntityResolver
from .runtime_state import AdminStatus, RuntimeData
from .schema import TesseraConfigData, TesseraPolicyData
from .targets import EffectivePolicy, async_load_effective_policy

BlockReason = Literal["version", "resolver", "store", "compile", "d9", "linter", "auth"]
DEFAULT_ROLE_ID = "__default__"
_PRESERVED_SYSTEM_GROUP_IDS = frozenset({GROUP_ID_ADMIN, GROUP_ID_READ_ONLY})


class GroupPlan(TypedDict):
    """Read-only native group policy projection for one Tessera role."""

    group_id: str
    role_id: str
    policy: NativePolicy


class UserBindingPlan(TypedDict):
    """Read-only target native group superset for one managed HA user."""

    user_id: str
    target_group_ids: list[str]


class EnforcePlan(TypedDict):
    """Read-only E3 enforce plan, blocked before any native write surface."""

    groups: list[GroupPlan]
    bindings: list[UserBindingPlan]
    orphan_group_ids: list[str]
    admin_revocations: frozenset[str]
    blocked: bool
    block_reason: BlockReason | None
    block_detail: list[str]


class _StoreLike(Protocol):
    """Small store subset needed by the mode manager."""

    async def async_load_config(self) -> TesseraConfigData:
        """Load Tessera configuration."""
        ...

    async def async_load_policy(self) -> TesseraPolicyData:
        """Load Tessera policy."""
        ...

    async def async_load_runtime(self) -> RuntimeData | Literal["missing", "invalid"]:
        """Read provenance for callers without a loaded runtime."""
        ...


async def compute_enforce_plan(
    hass: object,
    store: _StoreLike,
    admin: Mapping[str, AdminStatus] | None = None,
    *,
    config: TesseraConfigData | None = None,
    effective: EffectivePolicy | None = None,
) -> EnforcePlan:
    """Compute the read-only E3 enforce plan (no native auth writes here).

    The gate sequence is fail-closed. This function is wired into setup: it runs
    when the persisted mode is enforce, and the caller applies the returned plan.
    It performs no native auth writes itself; E3.2 reads native HA users and
    group ids only after all gates pass, so off/monitor paths remain free of
    ``hass.auth`` access.

    Args:
        hass: Home Assistant instance or test double.
        store: Tessera store adapter or test double.
        admin: Loaded provenance, or None to read it for preflight.
        config: Optional config snapshot paired with the effective policy.
        effective: Optional preloaded, identity-filtered policy.

    Returns:
        A deterministic group-policy plan, or an empty blocked plan when any
        gate or read-only infrastructure step refuses enforce. Compile is a
        deliberately broad fail-closed catch; task cancellation still
        propagates because only ``Exception`` is caught.
    """
    try:
        _assert_supported_auth_version(_homeassistant_version())
    except UnsupportedAuthVersion as error:
        return _blocked("version", [str(error)])

    try:
        resolver = AreaEntityResolver.from_hass(cast(Any, hass))
    except Exception as error:
        return _blocked("resolver", [f"{type(error).__name__}: {error}"])

    try:
        if config is None:
            config = await store.async_load_config()
        if effective is None:
            effective = await async_load_effective_policy(
                cast(Any, hass), cast(Any, store)
            )
    except Exception as error:
        return _blocked("store", [f"{type(error).__name__}: {error}"])

    try:
        compiled = await compile_current(
            cast(Any, hass),
            cast(Any, store),
            resolver,
            config=config,
            effective=effective,
        )
    except Exception as error:
        return _blocked("compile", [f"{type(error).__name__}: {error}"])

    try:
        d9 = await evaluate_d9_gate(hass, config, self_domain=DOMAIN)  # type: ignore[arg-type]
    except Exception as error:
        return _blocked("d9", [f"{type(error).__name__}: {error}"])
    if d9["enforce_blocked"]:
        return _blocked("d9", list(d9["blocking"]))

    lint_report = lint_cross_role(config, effective.policy, resolver, compiled=compiled)
    if has_blocking_conflicts(lint_report):
        return _blocked("linter", _lint_block_detail(lint_report))

    try:
        if admin is None:
            runtime = await store.async_load_runtime()
            admin = runtime["admin"] if isinstance(runtime, dict) else {}
        binding_plan = await _compute_user_bindings_and_orphans(
            cast(Any, hass), config, admin
        )
    except Exception as error:
        return _blocked("auth", [f"{type(error).__name__}: {error}"])

    groups: list[GroupPlan] = [
        {
            "group_id": f"{TESSERA_GROUP_PREFIX}{role_id}",
            "role_id": role_id,
            "policy": compiled[role_id],
        }
        for role_id in sorted(compiled)
    ]
    if binding_plan["needs_default_role"]:
        groups.append(
            {
                "group_id": f"{TESSERA_GROUP_PREFIX}{DEFAULT_ROLE_ID}",
                "role_id": DEFAULT_ROLE_ID,
                "policy": _empty_policy(),
            }
        )
        groups.sort(key=lambda group: group["role_id"])

    return {
        "groups": groups,
        "bindings": binding_plan["bindings"],
        "orphan_group_ids": binding_plan["orphan_group_ids"],
        "admin_revocations": binding_plan["admin_revocations"],
        "blocked": False,
        "block_reason": None,
        "block_detail": [],
    }


class _BindingAndOrphanPlan(TypedDict):
    bindings: list[UserBindingPlan]
    orphan_group_ids: list[str]
    admin_revocations: frozenset[str]
    needs_default_role: bool


def _blocked(reason: BlockReason, detail: list[str]) -> EnforcePlan:
    return {
        "groups": [],
        "bindings": [],
        "orphan_group_ids": [],
        "admin_revocations": frozenset(),
        "blocked": True,
        "block_reason": reason,
        "block_detail": sorted(detail),
    }


def _lint_block_detail(report: LintReport) -> list[str]:
    details: list[str] = []
    for user_id, user_report in sorted(report["users"].items()):
        for conflict in user_report["conflicts"]:
            details.append(
                ":".join(
                    (
                        user_id,
                        conflict["entity_id"],
                        conflict["level"],
                        ",".join(conflict["restricting_roles"]),
                        "blocked-by",
                        ",".join(conflict["exposing_roles"]),
                    )
                )
            )
    return details


async def _compute_user_bindings_and_orphans(
    hass: Any, config: TesseraConfigData, admin: Mapping[str, AdminStatus]
) -> _BindingAndOrphanPlan:
    users = await hass.auth.async_get_users()
    existing_group_ids = await _existing_native_group_ids(hass)
    known_role_ids = set(config["roles"])
    bindings: list[UserBindingPlan] = []
    admin_revocations: set[str] = set()
    needs_default_role = False

    for user in sorted(users, key=_user_id):
        if _is_unmanaged_user(user):
            continue
        user_id = _user_id(user)
        current_group_ids = set(_user_group_ids(user))
        role_ids = [
            role_id
            for role_id in config["membership"]["by_user"].get(user_id, [])
            if role_id in known_role_ids
        ]
        target_group_ids = {f"{TESSERA_GROUP_PREFIX}{role_id}" for role_id in role_ids}
        target_group_ids.update(current_group_ids & _PRESERVED_SYSTEM_GROUP_IDS)
        if _has_admin_role(role_ids, config):
            target_group_ids.add(GROUP_ID_ADMIN)
        elif GROUP_ID_ADMIN in current_group_ids and admin.get(user_id) in (
            "pending",
            "confirmed",
        ):
            target_group_ids.remove(GROUP_ID_ADMIN)
            admin_revocations.add(user_id)
        if not role_ids:
            needs_default_role = True
            target_group_ids.add(f"{TESSERA_GROUP_PREFIX}{DEFAULT_ROLE_ID}")
        bindings.append(
            {
                "user_id": user_id,
                "target_group_ids": sorted(target_group_ids),
            }
        )

    managed_group_ids = {
        f"{TESSERA_GROUP_PREFIX}{role_id}" for role_id in known_role_ids
    } | {f"{TESSERA_GROUP_PREFIX}{DEFAULT_ROLE_ID}"}
    orphan_group_ids = sorted(
        group_id
        for group_id in existing_group_ids
        if group_id.startswith(TESSERA_GROUP_PREFIX)
        and group_id not in managed_group_ids
    )

    return {
        "bindings": bindings,
        "orphan_group_ids": orphan_group_ids,
        "admin_revocations": frozenset(admin_revocations),
        "needs_default_role": needs_default_role,
    }


async def _existing_native_group_ids(hass: Any) -> set[str]:
    groups = await hass.auth._store.async_get_groups()
    return {str(group.id) for group in groups}


def _has_admin_role(role_ids: list[str], config: TesseraConfigData) -> bool:
    return any(config["roles"][role_id].get("is_admin") is True for role_id in role_ids)


def _user_id(user: Any) -> str:
    user_id = getattr(user, "id", None)
    if not isinstance(user_id, str) or not user_id:
        # Layer-specific: plan failures use ValueError; do not consolidate.
        raise ValueError("managed users require a stable id")
    return user_id


def _empty_policy() -> NativePolicy:
    return {"entities": {"entity_ids": {}}}
