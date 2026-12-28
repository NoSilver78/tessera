"""Read and validate Authentik snapshots for preview and synchronization."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from aiohttp import ClientError, ClientSession, ClientTimeout
from yarl import URL

from .models import Account, Group, Snapshot

_MAX_BYTES = 5_000_000
_MAX_TOTAL_BYTES = 20_000_000
_MAX_PAGES = 100
_MAX_RECORDS = 5_000
_MAX_REFERENCES = 50_000
_MAX_ID = 255
_MAX_NAME = 1_000
_APPLICATION_PATH = "/application/o/"
_SERVICE_TYPES = {"service_account", "internal_service_account"}
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")

ReadError = Literal[
    "invalid_url",
    "issuer_mismatch",
    "auth_failed",
    "cannot_connect",
    "invalid_response",
    "token_privileged",
    "incomplete",
]


class AuthentikError(Exception):
    """Report a fixed code without request or response details."""

    def __init__(self, code: ReadError) -> None:
        """Initialize the redacted error."""
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Connection:
    """The Authentik connection kept in the Home Assistant config entry."""

    discovery_url: str
    issuer: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class DirectoryRead:
    """The validated snapshot and the minimum display metadata for the preview."""

    issuer: str
    snapshot: Snapshot
    usernames: Mapping[str, str]
    group_names: Mapping[str, str]
    service_accounts: frozenset[str]


@dataclass
class _ReadBudget:
    bytes_left: int = _MAX_TOTAL_BYTES
    references_left: int = _MAX_REFERENCES


def _https_url(value: str, code: ReadError) -> URL:
    url: URL | None = None
    if isinstance(value, str) and not re.search(r"[\s\\?#\x00-\x1f\x7f]", value):
        try:
            candidate = URL(value)
            if (
                candidate.scheme == "https"
                and candidate.host
                and candidate.raw_user is None
                and candidate.raw_password is None
                and candidate.port
            ):
                url = candidate
        except (ValueError, UnicodeError):
            pass
    if url is None:
        raise AuthentikError(code)
    return url


def discovery_url(value: str) -> URL:
    """Validate a discovery address before using it or comparing its origin."""
    url = _https_url(value, "invalid_url")
    if _APPLICATION_PATH not in url.raw_path:
        raise AuthentikError("invalid_url")
    return url


def origin(url: URL) -> tuple[str, str | None, int | None]:
    """Compare URL origins with default and explicit ports normalized."""
    return url.scheme, url.raw_host, url.port


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AuthentikError("invalid_response")
    return value


def _text(value: object, token: str, limit: int | None = None) -> str:
    if (
        not isinstance(value, str)
        or not value
        or (limit is not None and len(value) > limit)
        or token in value
        or re.search(r"[\ud800-\udfff]", value)
    ):
        raise AuthentikError("invalid_response")
    return value


def _ids(value: object, token: str, budget: _ReadBudget) -> frozenset[str]:
    if not isinstance(value, list) or len(value) > budget.references_left:
        raise AuthentikError("invalid_response")
    budget.references_left -= len(value)
    return frozenset(_text(item, token, _MAX_ID) for item in value)


def _boolean(value: object) -> bool:
    if not isinstance(value, bool):
        raise AuthentikError("invalid_response")
    return value


def _integer(value: object) -> int:
    if type(value) is not int:
        raise AuthentikError("invalid_response")
    return value


async def _get(
    session: ClientSession,
    url: URL,
    budget: _ReadBudget,
    *,
    token: str = "",
    params: dict[str, str | int] | None = None,
) -> dict[str, Any]:
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with session.get(
            url,
            headers=headers,
            params=params,
            ssl=True,
            allow_redirects=False,
            auto_decompress=False,
            raise_for_status=False,
            timeout=ClientTimeout(total=10, ceil_threshold=float("inf")),
        ) as response:
            if response.status in (401, 403):
                raise AuthentikError("auth_failed")
            if response.status != 200:
                raise AuthentikError("cannot_connect")
            limit = min(_MAX_BYTES, budget.bytes_left)
            if response.content_length is not None and response.content_length > limit:
                raise AuthentikError("invalid_response")
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(body) + len(chunk) > limit:
                    raise AuthentikError("invalid_response")
                body.extend(chunk)
            budget.bytes_left -= len(body)
    except (ClientError, TimeoutError, OSError, ValueError):
        pass
    else:
        try:
            return _object(json.loads(body))
        except (ValueError, UnicodeError, RecursionError):
            pass
        raise AuthentikError("invalid_response")
    raise AuthentikError("cannot_connect")


async def _read_pages[T](
    session: ClientSession,
    url: URL,
    budget: _ReadBudget,
    token: str,
    parse: Callable[[dict[str, Any], str, _ReadBudget], tuple[str, T]],
    *,
    limit: int,
    include_users: bool = True,
) -> tuple[dict[str, T], int]:
    records: dict[str, T] = {}
    params: dict[str, str | int] = {"page_size": 100}
    if not include_users:
        params["include_users"] = "false"
    expected: tuple[int, int] | None = None
    for page in range(1, limit + 1):
        params["page"] = page
        response = await _get(session, url, budget, token=token, params=params.copy())
        pagination = _object(response.get("pagination"))
        count = _integer(pagination.get("count"))
        total = _integer(pagination.get("total_pages"))
        next_page = _integer(pagination.get("next"))
        if not 0 <= count <= _MAX_RECORDS or total < 0:
            raise AuthentikError("invalid_response")
        if expected is None:
            expected = count, total
        if (
            expected != (count, total)
            or total > limit
            or (count > 0 and total == 0)
            or page > max(1, total)
            or next_page != (page + 1 if page < total else 0)
        ):
            raise AuthentikError("incomplete")
        results = response.get("results")
        if not isinstance(results, list) or len(records) + len(results) > _MAX_RECORDS:
            raise AuthentikError("invalid_response")
        if not results and (count or total > 1):
            raise AuthentikError("incomplete")
        for item in results:
            identifier, record = parse(_object(item), token, budget)
            if identifier in records:
                raise AuthentikError("incomplete")
            records[identifier] = record
        if len(records) > count:
            raise AuthentikError("incomplete")
        if next_page == 0:
            if len(records) != count:
                raise AuthentikError("incomplete")
            return records, page
        del response, results, pagination
    raise AuthentikError("incomplete")


def _group(
    item: dict[str, Any], token: str, budget: _ReadBudget
) -> tuple[str, tuple[Group, str]]:
    key = _text(item.get("pk"), token, _MAX_ID)
    return key, (
        Group(key, _ids(item.get("parents"), token, budget)),
        _text(item.get("name"), token, _MAX_NAME),
    )


def _account(
    item: dict[str, Any], token: str, budget: _ReadBudget
) -> tuple[str, tuple[Account, str, bool]]:
    key = _text(item.get("uid"), token, _MAX_ID)
    account = Account(
        key, _boolean(item.get("is_active")), _ids(item.get("groups"), token, budget)
    )
    name = _text(item.get("username"), token, _MAX_NAME)
    kind = _text(item.get("type"), token)
    return key, (account, name, kind in _SERVICE_TYPES)


async def async_read(session: ClientSession, address: str, token: str) -> DirectoryRead:
    """Read discovery and complete account and group lists with bounded GETs."""
    url = discovery_url(address)
    if not isinstance(token, str) or not _BEARER.fullmatch(token):
        raise AuthentikError("auth_failed")
    if token in address or token in str(url):
        raise AuthentikError("invalid_url")
    prefix = url.raw_path.partition(_APPLICATION_PATH)[0]
    api = url.with_path(f"{prefix}/api/v3/", encoded=True)
    budget = _ReadBudget()
    try:
        async with asyncio.timeout(60):
            issuer = _text((await _get(session, url, budget)).get("issuer"), token)
            if origin(url) != origin(_https_url(issuer, "issuer_mismatch")):
                raise AuthentikError("issuer_mismatch")
            me = _object(
                (await _get(session, api / "core/users/me/", budget, token=token)).get(
                    "user"
                )
            )
            if _boolean(me.get("is_superuser")):
                raise AuthentikError("token_privileged")
            service = _text(me.get("uid"), token, _MAX_ID)
            del me
            groups, pages = await _read_pages(
                session,
                api / "core/groups/",
                budget,
                token,
                _group,
                limit=_MAX_PAGES - 1,
                include_users=False,
            )
            accounts, _ = await _read_pages(
                session,
                api / "core/users/",
                budget,
                token,
                _account,
                limit=_MAX_PAGES - pages,
            )
            if service not in accounts:
                raise AuthentikError("incomplete")
            return DirectoryRead(
                issuer,
                Snapshot(
                    tuple(account for account, _, _ in accounts.values()),
                    tuple(group for group, _ in groups.values()),
                    True,
                ),
                {key: name for key, (_, name, _) in accounts.items()},
                {key: name for key, (_, name) in groups.items()},
                frozenset(
                    {service}
                    | {key for key, (_, _, system) in accounts.items() if system}
                ),
            )
    except TimeoutError:
        pass
    raise AuthentikError("cannot_connect")
