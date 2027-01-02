"""Execute guarded native auth steps and confirm persistence through HA storage."""

from __future__ import annotations

from contextlib import suppress
from copy import deepcopy
from itertools import chain, repeat
from operator import is_
from typing import Any, cast

from homeassistant.auth.models import Group
from homeassistant.auth.permissions import PolicyType
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.json import load_json

from ._user_helpers import _user_group_ids
from .auth_adapter import (
    GROUP_ID_USER,
    TESSERA_GROUP_PREFIX,
    AllowOnlyPolicyViolation,
    UnsafeAuthTarget,
    UnsupportedAuthVersion,
    _assert_allowed_binding_group_id,
    _assert_owner_or_admin_survives_in,
    _assert_supported_auth_version,
    _assert_tessera_group_id,
    _homeassistant_version,
    _invalidate_permission_cache,
    _is_managed_user,
    _make_group,
)
from .runtime_state import JsonObject, _validate_target_policy, fingerprint
from .state import TesseraStateError
from .write_plan import Bind, NativeState, SetPolicy, Step, UserView

type _Payload = dict[str, list[dict[str, Any]]]


class StaleBinding(Exception):
    """A planned binding no longer matches the current native account."""


class NativeWriter:
    """Apply individual auth mutations without forcing intermediate saves."""

    def __init__(self, hass: HomeAssistant, *, ha_version: str | None = None) -> None:
        """Use HA's active auth store and the validated feature-line guard."""
        self._hass = hass
        self._ha_version = ha_version or _homeassistant_version()

    async def read(self) -> NativeState:
        """Copy the current Tessera policies and all native account bindings."""
        native = await self._read_live()
        return NativeState(deepcopy(dict(native.groups)), native.users)

    async def matches(self, expected: NativeState) -> bool:
        """Check live policies and account flags without copying the policies."""
        return _same_state(await self._read_live(), expected)

    async def _read_live(self) -> NativeState:
        # Policies in this view belong to HA. Consume the view synchronously.
        users = await self._hass.auth.async_get_users()
        groups = await self._hass.auth._store.async_get_groups()
        return NativeState(
            {
                group.id: cast(JsonObject, group.policy)
                for group in groups
                if group.id.startswith(TESSERA_GROUP_PREFIX)
            },
            tuple(
                UserView(
                    user.id,
                    frozenset(_user_group_ids(user)),
                    user.is_active,
                    user.is_owner,
                    user.system_generated,
                )
                for user in sorted(users, key=lambda user: user.id)
            ),
        )

    async def execute(self, step: Step, *, allow_system_users: bool = False) -> None:
        """Check live preconditions and apply one planned mutation."""
        _assert_supported_auth_version(self._ha_version)
        auth = self._hass.auth
        users = {user.id: user for user in await auth.async_get_users()}
        groups = auth._store._groups

        if isinstance(step, Bind):
            user = users.get(step.user_id)
            if user is None:
                raise StaleBinding("native user missing")
            if not _is_managed_user(user):
                raise UnsafeAuthTarget("binding requires a managed user")
            if frozenset(_user_group_ids(user)) != step.expected:
                raise StaleBinding("native binding changed")
            if not step.group_ids:
                raise UnsafeAuthTarget("binding requires a group")
            for group_id in step.group_ids:
                if not (allow_system_users and group_id == GROUP_ID_USER):
                    _assert_allowed_binding_group_id(group_id)
                if group_id not in groups:
                    raise UnsafeAuthTarget("binding requires existing groups")
            _assert_owner_or_admin_survives_in(
                {user.id: set(step.group_ids)},
                users,
                message="no active owner or admin",
            )
            await auth.async_update_user(user, group_ids=sorted(step.group_ids))
            _invalidate_permission_cache(user)
            return

        _assert_tessera_group_id(step.group_id)
        group = groups.get(step.group_id)
        if group is not None and group.system_generated:
            raise UnsafeAuthTarget("cannot change a system-generated group")
        _assert_owner_or_admin_survives_in(
            {}, users, message="no active owner or admin"
        )
        holders = [
            user for user in users.values() if step.group_id in _user_group_ids(user)
        ]

        if isinstance(step, SetPolicy):
            try:
                _validate_target_policy(step.policy)
            except TesseraStateError:
                raise AllowOnlyPolicyViolation("invalid native policy") from None
            policy = deepcopy(step.policy)
            if group is None:
                groups[step.group_id] = cast(
                    Group, _make_group(step.group_id, step.group_id, policy)
                )
            else:
                group.policy = cast(PolicyType, policy)
            for user in holders:
                _invalidate_permission_cache(user)
        else:
            if holders:
                raise UnsafeAuthTarget("group is still held by a user")
            groups.pop(step.group_id, None)

    async def flush_confirmed(self) -> bool:
        """Save auth and compare its policies and bindings with a fresh disk load."""
        hass = self._hass
        if _stopping(hass):
            return False
        try:
            _assert_supported_auth_version(self._ha_version)
        except UnsupportedAuthVersion:
            return await self._confirm_without_save()
        auth_store = hass.auth._store
        store = auth_store._store
        payload = deepcopy(auth_store._data_to_save())
        expected = _auth_projection(payload)
        # HA 2027.1 raises write errors that older lines only log. Either way the
        # comparison with the disk below decides.
        with suppress(HomeAssistantError):
            await store.async_save(payload)
        if _stopping(hass):
            return False
        # Use public attributes only: HA 2026.12 dropped private write options.
        reader = Store[_Payload](
            hass,
            store.version,
            store.key,
            minor_version=store.minor_version,
            read_only=True,
        )
        loaded = await reader.async_load()
        return (
            loaded is not None
            and not _stopping(hass)
            and _auth_projection(loaded) == expected
        )

    async def _confirm_without_save(self) -> bool:
        # Startup permits finishing a verify journal on an unvalidated line.
        # Read the file directly to avoid Store migrations or corruption renames.
        hass = self._hass
        current = await self.read()
        store = hass.auth._store._store
        data = await hass.async_add_executor_job(load_json, store.path)
        return (
            not _stopping(hass)
            and isinstance(data, dict)
            and data.get("key") == store.key
            and data.get("version") == store.version
            and data.get("minor_version", 1) == store.minor_version
            and _auth_projection(cast(_Payload, data["data"]))
            == (
                fingerprint(current.groups, {}),
                {user.user_id: tuple(sorted(user.group_ids)) for user in current.users},
            )
        )


def _same_state(left: NativeState, right: NativeState) -> bool:
    if {user.user_id: user for user in left.users} != {
        user.user_id: user for user in right.users
    }:
        return False
    if left.groups.keys() != right.groups.keys():
        return False
    return all(
        _same_policy(left.groups[group_id], policy)
        for group_id, policy in right.groups.items()
    )


def _same_policy(current: JsonObject, expected: JsonObject) -> bool:
    if current != expected:
        return False
    # Dict equality is exact for allow-only policies once both sets of leaves
    # contain actual True values: Python otherwise equates True, 1, and 1.0.
    if _has_true_leaves(current) and _has_true_leaves(expected):
        return True
    # Older native policies may contain other JSON values. Keep the canonical
    # comparison for these, including distinctions such as 0.0 and -0.0.
    return fingerprint({"tessera:policy": current}, {}) == fingerprint(
        {"tessera:policy": expected}, {}
    )


def _has_true_leaves(policy: object) -> bool:
    if not isinstance(policy, dict) or policy.keys() != {"entities"}:
        return False
    entities = policy.get("entities")
    if not isinstance(entities, dict):
        return False
    leaves = entities.get("entity_ids")
    if entities.keys() != {"entity_ids"} or not isinstance(leaves, dict):
        return False
    # A dict-only walk covers the regular policies without allocating a new
    # tree. Check key types too: Python equates numeric keys across types.
    leaf_dicts = cast(dict[str, JsonObject], leaves)
    try:
        keys = chain(
            leaf_dicts, chain.from_iterable(map(dict.keys, leaf_dicts.values()))
        )
        values = chain.from_iterable(map(dict.values, leaf_dicts.values()))
        return all(map(is_, map(type, keys), repeat(str))) and all(
            map(is_, values, repeat(True))
        )
    except TypeError:
        return False


def _auth_projection(data: _Payload) -> tuple[str, dict[str, tuple[str, ...]]]:
    return (
        fingerprint({group["id"]: group.get("policy") for group in data["groups"]}, {}),
        {user["id"]: tuple(sorted(user["group_ids"])) for user in data["users"]},
    )


def _stopping(hass: HomeAssistant) -> bool:
    return hass.is_stopping or hass.state is CoreState.stopped
