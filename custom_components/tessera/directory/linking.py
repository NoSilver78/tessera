"""Match Authentik subjects against registered Home Assistant OIDC credentials."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

from .models import Account, Link

OIDC_PROVIDER_TYPE = "auth_oidc"


class _Credential(Protocol):
    @property
    def auth_provider_type(self) -> str: ...
    @property
    def auth_provider_id(self) -> str | None: ...
    @property
    def data(self) -> Mapping[str, object]: ...


class _CredentialUser(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def credentials(self) -> Sequence[_Credential]: ...


@dataclass(frozen=True)
class IdentityMatches:
    """Unambiguous links and any reasons to review the OIDC credentials."""

    links: tuple[Link, ...]
    warnings: tuple[str, ...]
    ambiguous: tuple[tuple[str, tuple[str, ...]], ...] = ()


def link_accounts(
    issuer: str,
    accounts: Iterable[Account],
    users: Iterable[_CredentialUser],
    provider_ids: Collection[str | None],
    *,
    all_oidc_for_ambiguity: bool = False,
) -> IdentityMatches:
    """Link matching immutable subjects, rejecting ambiguity at either end."""
    lookup = {
        sha256(f"{issuer}.{account.subject}".encode()).hexdigest(): account.subject
        for account in accounts
    }
    by_subject: dict[str, set[str]] = defaultdict(set)
    by_user: dict[str, set[str]] = defaultdict(set)
    eligible: set[Link] = set()
    has_oidc = False
    for user in users:
        for credential in user.credentials:
            if credential.auth_provider_type != OIDC_PROVIDER_TYPE:
                continue
            has_oidc = True
            registered = credential.auth_provider_id in provider_ids
            if not registered and not all_oidc_for_ambiguity:
                continue
            sub = credential.data.get("sub")
            if isinstance(sub, str) and sub in lookup:
                subject = lookup[sub]
                by_subject[subject].add(user.id)
                by_user[user.id].add(subject)
                if registered:
                    eligible.add(Link(user.id, subject))
    links = tuple(
        link
        for link in sorted(eligible, key=lambda link: link.subject)
        if len(by_subject[link.subject]) == len(by_user[link.user_id]) == 1
    )
    ambiguous = tuple(
        (subject, tuple(sorted(users)))
        for subject, users in sorted(by_subject.items())
        if len(users) > 1 or any(len(by_user[user]) > 1 for user in users)
    )
    if ambiguous:
        return IdentityMatches(
            links,
            ("ambiguous_identity",),
            ambiguous,
        )
    if not links and has_oidc:
        return IdentityMatches(links, ("no_identity_match",))
    return IdentityMatches(links, ())


def link_with_history(
    issuer: str,
    accounts: tuple[Account, ...],
    users: Iterable[_CredentialUser],
    providers: Collection[str | None],
    held_links: Mapping[str, str],
) -> IdentityMatches:
    """Check current and held subjects together when planning managed roles."""
    subjects = {account.subject for account in accounts}
    matches = link_accounts(
        issuer,
        (
            *accounts,
            *(
                Account(subject, None, frozenset())
                for subject in set(held_links.values()) - subjects
            ),
        ),
        users,
        providers,
        all_oidc_for_ambiguity=True,
    )
    conflicts: dict[str, set[str]] = defaultdict(set)
    saved_owners = {subject: user for user, subject in held_links.items()}
    for link in matches.links:
        if link.user_id in held_links and held_links[link.user_id] != link.subject:
            conflicts[link.subject].add(link.user_id)
        if link.subject in saved_owners and saved_owners[link.subject] != link.user_id:
            conflicts[link.subject].update((link.user_id, saved_owners[link.subject]))
    excluded = {user for affected in conflicts.values() for user in affected}
    links = tuple(
        link
        for link in matches.links
        if link.user_id not in excluded
        and (link.subject in subjects or held_links.get(link.user_id) == link.subject)
    )
    ambiguous = {subject: set(affected) for subject, affected in matches.ambiguous}
    for subject, affected in conflicts.items():
        ambiguous.setdefault(subject, set()).update(affected)
    return IdentityMatches(
        links,
        ("ambiguous_identity",) if conflicts else matches.warnings,
        tuple(
            (subject, tuple(sorted(affected)))
            for subject, affected in sorted(ambiguous.items())
        ),
    )
