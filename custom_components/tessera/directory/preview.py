"""Combine the directory snapshot and current Home Assistant state for display."""

from __future__ import annotations

import string
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING

from .._user_helpers import _is_unmanaged_user
from .linking import OIDC_PROVIDER_TYPE, link_accounts, link_with_history
from .mapping import resolve_groups
from .models import Block, Inputs, Warning
from .plan import _desired_roles, plan_sync

if TYPE_CHECKING:
    from homeassistant.auth.models import User

    from ..schema import TesseraConfigData
    from .authentik import DirectoryRead
    from .store import MappedGroup

_MAX_LINES = 50


@dataclass(frozen=True)
class _PreviewCredential:
    auth_provider_type: str
    auth_provider_id: str | None
    data: Mapping[str, object]


@dataclass(frozen=True)
class _PreviewUser:
    id: str
    name: str
    credentials: tuple[_PreviewCredential, ...]
    manageable: bool
    privileged: bool


@dataclass(frozen=True)
class PreviewData:
    """Immutable directory and local inputs to the preview worker."""

    read: DirectoryRead
    mappings: Mapping[str, MappedGroup]
    users: tuple[_PreviewUser, ...]
    providers: frozenset[str | None]
    by_user: Mapping[str, frozenset[str]]
    role_names: Mapping[str, str]
    admin_roles: frozenset[str]
    managed: Mapping[str, frozenset[str]]
    held_links: Mapping[str, str] | None


def preview_data(
    read: DirectoryRead,
    mappings: Mapping[str, MappedGroup],
    config: TesseraConfigData,
    users: list[User],
    providers: frozenset[str | None],
    *,
    links: Mapping[str, str] | None = None,
) -> PreviewData:
    """Copy details needed by the worker while still on the event loop."""
    local_users = []
    for user in users:
        credentials = []
        for cred in user.credentials:
            if cred.auth_provider_type == OIDC_PROVIDER_TYPE:
                sub = cred.data.get("sub")
                credentials.append(
                    _PreviewCredential(
                        cred.auth_provider_type,
                        cred.auth_provider_id,
                        MappingProxyType({"sub": sub} if isinstance(sub, str) else {}),
                    )
                )
        local_users.append(
            _PreviewUser(
                user.id,
                user.name or "—",
                tuple(credentials),
                not _is_unmanaged_user(user),
                bool(credentials) and (user.is_owner or user.is_admin),
            )
        )
    role_data = config["roles"]
    return PreviewData(
        replace(
            read,
            usernames=MappingProxyType(dict(read.usernames)),
            group_names=MappingProxyType(dict(read.group_names)),
        ),
        MappingProxyType(dict(mappings)),
        tuple(local_users),
        providers,
        MappingProxyType(
            {
                user: frozenset(roles)
                for user, roles in config["membership"]["by_user"].items()
            }
        ),
        MappingProxyType(
            {role: data.get("name") or role for role, data in role_data.items()}
        ),
        frozenset(role for role, data in role_data.items() if data.get("is_admin")),
        MappingProxyType(
            {
                user: frozenset(roles)
                for user, roles in config["membership"].get("managed", {}).items()
            }
        ),
        MappingProxyType(dict(links)) if links is not None else None,
    )


def display_name(value: str) -> str:
    """Bound a plain-text name and neutralize line breaks and control characters."""
    return (
        "".join(
            (
                " "
                if char.isspace() or unicodedata.category(char).startswith("C")
                else char
            )
            for char in value[:80]
        ).strip()
        or "—"
    )


def _markdown(value: str, token: str) -> str:
    # Character references prevent names from becoming Markdown, HTML, or URLs.
    return "".join(
        f"&#{ord(char)};" if char in string.punctuation else char
        for char in display_name(value.replace(token, "—"))
    )


def _lines(rows: Iterable[str], empty: str, limit: int | None = _MAX_LINES) -> str:
    shown = []
    count = 0
    for count, row in enumerate(rows, 1):
        if limit is None or count <= limit:
            shown.append(f"- {row}")
    if limit is not None and count > limit:
        shown.append(f"- … ({limit}/{count})")
    return "\n".join(shown) or empty


def role_lines(
    pairs: Iterable[tuple[str, str]],
    users: Mapping[str, str],
    roles: Mapping[str, str],
    token: str,
    empty: str,
    *,
    limit: int | None = _MAX_LINES,
) -> str:
    """Render escaped HA user and role names with an optional row limit."""
    return _lines(
        sorted(
            f"{_markdown(users.get(user, '—'), token)} · "
            f"{_markdown(roles.get(role, '—'), token)}"
            for user, role in pairs
        ),
        empty,
        limit,
    )


def preview(
    data: PreviewData, token: str, messages: Mapping[str, str]
) -> dict[str, str]:
    """Build bounded, escaped text from a proposal that never changes roles."""
    read = data.read
    users_by_id = {user.id: user for user in data.users}
    if data.held_links is None:
        matches = link_accounts(
            read.issuer, read.snapshot.accounts, data.users, data.providers
        )
    else:
        matches = link_with_history(
            read.issuer,
            read.snapshot.accounts,
            data.users,
            data.providers,
            {
                user: subject
                for user, subject in data.held_links.items()
                if user in data.managed
            },
        )
    # With no existing roles, additions are the full directory proposal. One
    # plan suffices to classify the real local memberships against it.
    empty_roles: Mapping[str, frozenset[str]] = MappingProxyType({})
    inputs = Inputs(
        snapshot=read.snapshot,
        links=matches.links,
        by_user=empty_roles,
        managed=empty_roles,
        mapping=MappingProxyType(
            {key: group.assignment for key, group in data.mappings.items()}
        ),
        known_roles=frozenset(data.role_names),
        admin_roles=data.admin_roles,
        manageable_users=frozenset(user.id for user in data.users if user.manageable),
        confirmed_deleted=frozenset(),
        approved_plan=None,
    )
    plan = plan_sync(inputs)

    def label(value: str) -> str:
        return _markdown(value, token)

    def describe(code: str, **fields: str) -> str:
        if message := messages.get(code):
            # Replace only the placeholders in the trusted template. Values
            # such as foreign names already contain escaped punctuation.
            for field, value in fields.items():
                message = message.replace("{" + field + "}", value)
            return message
        fallback = messages.get(
            "unknown", "Review this notice and run the preview again."
        )
        return f"{fallback} ({label(code)})"

    def account_label(subject: str) -> str:
        return label(read.usernames.get(subject, subject))

    def user_label(user_id: str) -> str:
        return label(users_by_id[user_id].name)

    def role_label(role: str) -> str:
        return label(data.role_names.get(role, role))

    def group_label(group_id: str) -> str:
        return label(read.group_names.get(group_id, data.mappings[group_id].label))

    empty = messages.get("empty", "None")
    not_calculated = messages.get("not_calculated", "Not calculated")
    warnings = [
        describe("mapped_group_missing", group=group_label(key))
        for key in sorted(data.mappings)
        if key not in read.group_names
    ]
    actual = plan_sync(replace(inputs, by_user=data.by_user, managed=data.managed))
    if actual.blocked is not None and actual.blocked != Block.BULK_REMOVAL:
        if actual.blocked == Block.UNKNOWN_ROLE:
            reasons = [
                describe(actual.blocked, group=group_label(key))
                for key, assignment in sorted(inputs.mapping.items())
                if assignment.roles - inputs.known_roles
            ]
        else:
            reasons = [describe(actual.blocked)]
        return {
            **dict.fromkeys(
                (
                    "add",
                    "remove",
                    "existing",
                    "manual",
                    "unlinked",
                    "ambiguous",
                    "inactive",
                    "privileged",
                ),
                not_calculated,
            ),
            "warnings": _lines(warnings, not_calculated),
            "blocked": _lines(reasons, empty),
        }

    accounts = {account.subject: account for account in read.snapshot.accounts}
    groups = {group.id: group for group in read.snapshot.groups}
    assignments: dict[str, list[str]] = {"add": [], "existing": [], "manual": []}
    for link in matches.links:
        user, subject = link.user_id, link.subject
        name = user_label(user)
        if user not in inputs.manageable_users:
            warnings.append(describe(Warning.UNMANAGEABLE_USER, user=name))
            continue
        if subject not in accounts:
            continue
        account = accounts[subject]
        if account.active is None:
            warnings.append(
                describe(Warning.ACTIVE_UNKNOWN, account=account_label(subject))
            )
        if Warning.ADMIN_NOT_ALLOWED in plan.warnings and account.active is not False:
            group_ids = resolve_groups(account.group_ids, groups).ids
            _, denied = _desired_roles(inputs, group_ids)
            for key in sorted(group_ids & inputs.mapping.keys()):
                for role in sorted(inputs.mapping[key].roles & denied):
                    warnings.append(
                        describe(
                            Warning.ADMIN_NOT_ALLOWED,
                            user=name,
                            role=role_label(role),
                            group=group_label(key),
                        )
                    )

        desired = frozenset(plan.add.get(user, ()))
        local = data.by_user.get(user, frozenset())
        for field, roles in (
            ("add", desired - local),
            ("existing", local & desired),
            ("manual", local - desired - data.managed.get(user, frozenset())),
        ):
            assignments[field].extend(f"{name} · {role_label(role)}" for role in roles)

    detailed = {
        Warning.UNMANAGEABLE_USER,
        Warning.ACTIVE_UNKNOWN,
        Warning.ADMIN_NOT_ALLOWED,
    }
    warnings.extend(describe(code) for code in actual.warnings if code not in detailed)
    ambiguous = dict(matches.ambiguous)
    for code in matches.warnings:
        if code == "ambiguous_identity":
            warnings.extend(
                describe(
                    code,
                    account=account_label(subject),
                    users=", ".join(user_label(user) for user in user_ids[:_MAX_LINES])
                    + (
                        f" … ({_MAX_LINES}/{len(user_ids)})"
                        if len(user_ids) > _MAX_LINES
                        else ""
                    ),
                )
                for subject, user_ids in matches.ambiguous
            )
        else:
            warnings.append(describe(code))

    visible = accounts.keys() - read.service_accounts
    inactive = {subject for subject in visible if accounts[subject].active is False}
    unlinked = (visible & set(plan.unlinked)) - ambiguous.keys() - inactive
    return {
        **{field: _lines(sorted(rows), empty) for field, rows in assignments.items()},
        "remove": role_lines(
            (
                (user, role)
                for user, roles in (actual.remove or actual.withheld_remove).items()
                for role in roles
            ),
            {user.id: user.name for user in data.users},
            data.role_names,
            token,
            empty,
        ),
        "unlinked": _lines(sorted(account_label(key) for key in unlinked), empty),
        "ambiguous": _lines(
            sorted(account_label(key) for key in visible & ambiguous.keys()), empty
        ),
        "inactive": _lines(
            (
                describe("inactive_account", account=name)
                for name in sorted(map(account_label, inactive))
            ),
            empty,
        ),
        "privileged": _lines(
            sorted(label(user.name) for user in data.users if user.privileged), empty
        ),
        "warnings": _lines(warnings, empty),
        "blocked": describe(actual.blocked) if actual.blocked else "",
    }
