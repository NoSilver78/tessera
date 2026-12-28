"""Offline contract tests for the Authentik preview reader."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import pytest
from custom_components.tessera.directory import authentik

DISCOVERY = (
    "https://example.com/prefix/application/o/ha/.well-known/openid-configuration"
)
ISSUER = "https://example.com/prefix/application/o/ha/"
API = "https://example.com/prefix/api/v3/"
TOKEN = "fixture-token"
ACCOUNT = {
    "uid": "account",
    "is_active": True,
    "groups": ["group"],
    "username": "member@example.com",
    "type": "internal",
    "roles": ["ignored-role"],
    "email": "ignored@example.com",
    "attributes": {"ignored": True},
}
SERVICE = {
    **ACCOUNT,
    "uid": "service",
    "username": "service@example.com",
    "type": "service_account",
    "groups": [],
}
GROUP = {"pk": "group", "name": "Example group", "parents": ["parent"]}
PARENT = {"pk": "parent", "name": "Parent group", "parents": []}


def page(*results, count=None, next_page=0, pages=1):
    """Build the Authentik list response envelope."""
    return {
        "pagination": {
            "count": len(results) if count is None else count,
            "next": next_page,
            "total_pages": pages,
        },
        "results": list(results),
    }


class Response:
    """Simulate aiohttp's response and bounded content stream."""

    def __init__(self, value=None, *, status=200, chunks=None, content_length=None):
        """Keep headers and chunks independent."""
        self.status = status
        self.content_length = content_length
        self.content = self
        self.chunks = [json.dumps(value).encode()] if chunks is None else chunks

    async def __aenter__(self):
        """Enter the response context."""
        return self

    async def __aexit__(self, *_args):
        """Close the response context."""

    async def iter_chunked(self, size):
        """Stream at most the requested chunk size."""
        for data in self.chunks:
            for offset in range(0, len(data), size):
                yield data[offset : offset + size]


class Session:
    """Record all requests without connecting to any host."""

    def __init__(self, *responses):
        """Set up the requested response sequence."""
        self.responses = iter(responses)
        self.calls = []

    def get(self, url, **kwargs):
        """Record one GET and return its fake response."""
        self.calls.append((str(url), kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, Response) else Response(response)


def session(*, groups=None, users=None, discovery=None, me=None):
    """Return the default successful endpoint sequence with optional overrides."""
    return Session(
        {"issuer": ISSUER} if discovery is None else discovery,
        {"user": {"uid": "service", "is_superuser": False}} if me is None else me,
        *(groups if groups is not None else [page(GROUP, PARENT)]),
        *(users if users is not None else [page(SERVICE, ACCOUNT)]),
    )


async def test_authentik_reads_minimum_fields_and_uses_fixed_gets():
    """Only direct membership and display data reach the result."""
    client = session(
        users=[
            page(SERVICE, count=2, next_page=2, pages=2),
            page(ACCOUNT, count=2, pages=2),
        ]
    )
    result = await authentik.async_read(client, DISCOVERY, TOKEN)

    assert result.issuer == ISSUER
    assert result.snapshot.complete
    assert result.service_accounts == {"service"}
    assert result.usernames == {
        "account": "member@example.com",
        "service": "service@example.com",
    }
    assert result.group_names == {"group": "Example group", "parent": "Parent group"}
    assert result.snapshot.accounts[1].group_ids == {"group"}
    assert result.snapshot.groups[0].parent_ids == {"parent"}
    assert "ignored" not in repr(result)
    assert TOKEN not in repr(result)
    assert [url for url, _ in client.calls] == [
        DISCOVERY,
        API + "core/users/me/",
        API + "core/groups/",
        API + "core/users/",
        API + "core/users/",
    ]
    assert [kwargs["params"]["page"] for _, kwargs in client.calls[2:]] == [1, 1, 2]
    assert client.calls[2][1]["params"]["include_users"] == "false"
    for index, (_, kwargs) in enumerate(client.calls):
        assert kwargs["allow_redirects"] is False
        assert kwargs["ssl"] is True
        assert kwargs["auto_decompress"] is False
        assert kwargs["headers"]["Accept-Encoding"] == "identity"
        assert kwargs["timeout"].total == 10
        assert kwargs["timeout"].ceil_threshold > 10
        assert kwargs["headers"].get("Authorization") == (
            None if index == 0 else f"Bearer {TOKEN}"
        )


@pytest.mark.parametrize(
    "suffix",
    [
        "http://example.com/application/o/ha/",
        "https://example.com/not-discovery/",
        "https://example.com@other.example.com/application/o/ha/",
        DISCOVERY + "?",
        DISCOVERY + "#fragment",
        "https://example.com:invalid/application/o/ha/",
        "https://example.com\\.example.com/application/o/ha/",
    ],
)
async def test_authentik_invalid_address_stops_before_get(suffix):
    """Unsafe or unusable discovery addresses cannot reach the session."""
    client = Session()
    with pytest.raises(authentik.AuthentikError, match=r"^invalid_url$"):
        await authentik.async_read(client, suffix, TOKEN)
    assert client.calls == []


@pytest.mark.parametrize(
    "issuer",
    [
        ISSUER.replace("https:", "http:"),
        ISSUER.replace("example.com", "other.example.com"),
        ISSUER.replace("example.com", "example.com:8443"),
    ],
)
async def test_authentik_issuer_mismatch_never_sends_token(issuer):
    """Only an issuer with the same HTTPS origin may proceed."""
    client = session(discovery={"issuer": issuer})
    with pytest.raises(authentik.AuthentikError, match=r"^issuer_mismatch$"):
        await authentik.async_read(client, DISCOVERY, TOKEN)
    assert len(client.calls) == 1
    assert "Authorization" not in client.calls[0][1]["headers"]


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (Response(status=401), "auth_failed"),
        (Response(status=403), "auth_failed"),
        (
            Response({"location": "https://other.example.com"}, status=302),
            "cannot_connect",
        ),
        (Response(status=500), "cannot_connect"),
        (TimeoutError(TOKEN), "cannot_connect"),
        (aiohttp.ClientConnectionError(f"{DISCOVERY} {TOKEN}"), "cannot_connect"),
        (aiohttp.ClientSSLError(None, OSError(DISCOVERY)), "cannot_connect"),
        (Response(chunks=[b"broken JSON " + TOKEN.encode()]), "invalid_response"),
        (Response({"missing": True}), "invalid_response"),
        (Response([], content_length=5_000_001), "invalid_response"),
        (Response(chunks=[b" " * 2_500_001, b" " * 2_500_000]), "invalid_response"),
        ({"user": {"uid": "service", "is_superuser": True}}, "token_privileged"),
        ({"user": {"uid": "service", "is_superuser": 0}}, "invalid_response"),
    ],
)
async def test_authentik_errors_are_redacted(response, code, caplog):
    """Response errors stop immediately and expose only a fixed code."""
    client = session(me=response)
    with pytest.raises(authentik.AuthentikError, match=f"^{code}$") as error:
        await authentik.async_read(client, DISCOVERY, TOKEN)
    assert len(client.calls) == 2
    assert error.value.__cause__ is error.value.__context__ is None
    for secret in (TOKEN, DISCOVERY, "broken JSON"):
        assert secret not in repr(error.value)
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (
            {"groups": [{"pagination": {"count": True}, "results": []}]},
            "invalid_response",
        ),
        ({"groups": [page({**GROUP, "parents": [42]})]}, "invalid_response"),
        ({"users": [page(SERVICE, {**ACCOUNT, "is_active": 1})]}, "invalid_response"),
        (
            {"users": [page(SERVICE, {**ACCOUNT, "groups": "group"})]},
            "invalid_response",
        ),
        ({"users": [page(SERVICE, {**ACCOUNT, "type": None})]}, "invalid_response"),
        (
            {"users": [page(SERVICE, {**ACCOUNT, "username": TOKEN})]},
            "invalid_response",
        ),
        ({"groups": [page(GROUP, GROUP)]}, "incomplete"),
        ({"users": [page(SERVICE, SERVICE)]}, "incomplete"),
        ({"users": [page(ACCOUNT)]}, "incomplete"),
        ({"users": [page()]}, "incomplete"),
        ({"groups": [page(GROUP, count=2)]}, "incomplete"),
        (
            {
                "groups": [
                    page(GROUP, count=3, pages=2, next_page=2),
                    page(PARENT, count=2, pages=2),
                ]
            },
            "incomplete",
        ),
        (
            {
                "groups": [
                    page(GROUP, count=2, pages=2, next_page=2),
                    page(PARENT, count=2, pages=3),
                ]
            },
            "incomplete",
        ),
        ({"groups": [page(GROUP, count=2, pages=2, next_page=1)]}, "incomplete"),
        ({"groups": [page(GROUP, count=3, pages=3, next_page=3)]}, "incomplete"),
        ({"groups": [page(GROUP, count=101, pages=101, next_page=2)]}, "incomplete"),
        (
            {
                "groups": [
                    page(GROUP, count=2, pages=2, next_page=2),
                    Response(status=503),
                ]
            },
            "cannot_connect",
        ),
    ],
)
async def test_authentik_refuses_invalid_or_incomplete_pages(changes, code):
    """A partial snapshot must never reach the preview."""
    with pytest.raises(authentik.AuthentikError, match=f"^{code}$"):
        await authentik.async_read(session(**changes), DISCOVERY, TOKEN)


async def test_authentik_default_port_matches_and_empty_groups_are_valid():
    """HTTPS's default port is equivalent and an empty group list is valid."""
    issuer = ISSUER.replace("example.com", "example.com:443")
    result = await authentik.async_read(
        session(discovery={"issuer": issuer}, groups=[page()], users=[page(SERVICE)]),
        DISCOVERY,
        TOKEN,
    )
    assert result.issuer == issuer
    assert result.snapshot.groups == ()


async def test_authentik_overall_timeout_covers_the_entire_read():
    """The overall deadline includes streaming, even before pagination."""

    class SlowResponse(Response):
        async def iter_chunked(self, size):
            await asyncio.sleep(10)
            yield b"{}"

    real_timeout = asyncio.timeout

    def expire(delay):
        assert delay == 60
        return real_timeout(0)

    with (
        patch.object(authentik, "asyncio", SimpleNamespace(timeout=expire)),
        pytest.raises(authentik.AuthentikError, match=r"^cannot_connect$"),
    ):
        await authentik.async_read(session(discovery=SlowResponse()), DISCOVERY, TOKEN)


@pytest.mark.parametrize("account_pages", [1, 2])
async def test_authentik_page_budget_is_shared_by_the_two_lists(account_pages):
    """The two endpoint lists share the same limit, including its boundary."""
    groups = [
        page(
            {**GROUP, "pk": f"group-{index}"},
            count=99,
            next_page=index + 1 if index < 99 else 0,
            pages=99,
        )
        for index in range(1, 100)
    ]
    if account_pages == 1:
        result = await authentik.async_read(
            session(groups=groups, users=[page(SERVICE)]), DISCOVERY, TOKEN
        )
        assert len(result.snapshot.groups) == 99
    else:
        with pytest.raises(authentik.AuthentikError, match=r"^incomplete$"):
            await authentik.async_read(
                session(
                    groups=groups, users=[page(SERVICE, count=2, pages=2, next_page=2)]
                ),
                DISCOVERY,
                TOKEN,
            )


def padded_page(value, size):
    """Pad valid JSON to an exact size without relying on headers."""
    body = json.dumps(value).encode()
    return Response(chunks=[body, b" " * (size - len(body))])


@pytest.mark.parametrize("extra", [0, 1])
async def test_authentik_total_body_limit_includes_discovery_and_me(extra):
    """The fifth streamed body crosses the shared limit by one byte."""
    client = session(
        discovery=padded_page({"issuer": ISSUER}, 4_000_000),
        me=padded_page({"user": {"uid": "service", "is_superuser": False}}, 4_000_000),
        groups=[padded_page(page(GROUP, PARENT), 4_000_000)],
        users=[
            padded_page(page(SERVICE, count=2, next_page=2, pages=2), 4_000_000),
            padded_page(page(ACCOUNT, count=2, pages=2), 4_000_000 + extra),
        ],
    )
    if extra:
        with pytest.raises(authentik.AuthentikError, match=r"^invalid_response$"):
            await authentik.async_read(client, DISCOVERY, TOKEN)
    else:
        assert (await authentik.async_read(client, DISCOVERY, TOKEN)).snapshot.complete
    assert len(client.calls) == 5


@pytest.mark.parametrize("endpoint", ["groups", "users"])
@pytest.mark.parametrize("reported", [True, False])
async def test_authentik_rejects_excess_records_on_first_invalid_page(
    endpoint, reported
):
    """Check declared and actual counts before following the next page."""
    count = 5001 if reported else 5000
    size = 1 if reported else 5001
    rows = (
        [{**GROUP, "pk": f"g{i}"} for i in range(size)]
        if endpoint == "groups"
        else [{**ACCOUNT, "uid": f"u{i}"} for i in range(size)]
    )
    client = session(
        **{endpoint: [page(*rows, count=count, next_page=2, pages=2), page()]}
    )
    with pytest.raises(authentik.AuthentikError, match=r"^invalid_response$"):
        await authentik.async_read(client, DISCOVERY, TOKEN)
    assert len(client.calls) == (3 if endpoint == "groups" else 4)


async def test_authentik_accepts_five_thousand_accounts_and_groups():
    """Both record limits fit into the shared hundred-page budget."""

    def pages(records):
        return [
            page(
                *records[index * 100 : (index + 1) * 100],
                count=5000,
                next_page=index + 2 if index < 49 else 0,
                pages=50,
            )
            for index in range(50)
        ]

    groups = [{**GROUP, "pk": f"g{i}"} for i in range(5000)]
    users = [SERVICE, *({**ACCOUNT, "uid": f"u{i}"} for i in range(4999))]
    result = await authentik.async_read(
        session(groups=pages(groups), users=pages(users)), DISCOVERY, TOKEN
    )
    assert len(result.snapshot.groups) == len(result.snapshot.accounts) == 5000


@pytest.mark.parametrize("extra", [0, 1])
async def test_authentik_reference_limit_is_shared_before_deduplication(extra):
    """Count repeated references from both endpoints before allocating sets."""
    client = session(
        groups=[page({**GROUP, "parents": ["parent"] * 25_000}, PARENT)],
        users=[page(SERVICE, {**ACCOUNT, "groups": ["group"] * (25_000 + extra)})],
    )
    if extra:
        with pytest.raises(authentik.AuthentikError, match=r"^invalid_response$"):
            await authentik.async_read(client, DISCOVERY, TOKEN)
    else:
        snapshot = (await authentik.async_read(client, DISCOVERY, TOKEN)).snapshot
        assert snapshot.groups[0].parent_ids == {"parent"}
        assert snapshot.accounts[1].group_ids == {"group"}


@pytest.mark.parametrize(
    ("endpoint", "field", "limit"),
    [
        ("users", "uid", 255),
        ("users", "username", 1000),
        ("users", "groups", 255),
        ("groups", "pk", 255),
        ("groups", "name", 1000),
        ("groups", "parents", 255),
    ],
)
@pytest.mark.parametrize("extra", [0, 1])
async def test_authentik_text_limits_apply_to_fields_and_references(
    endpoint, field, limit, extra
):
    """Allow the exact character limit, including non-ASCII names."""
    value = "ü" * (limit + extra)
    if field in {"groups", "parents"}:
        value = [value]
    rows = (
        page(SERVICE, {**ACCOUNT, field: value})
        if endpoint == "users"
        else page({**GROUP, field: value})
    )
    client = session(**{endpoint: [rows]})
    if extra:
        with pytest.raises(authentik.AuthentikError, match=r"^invalid_response$"):
            await authentik.async_read(client, DISCOVERY, TOKEN)
    else:
        assert (await authentik.async_read(client, DISCOVERY, TOKEN)).snapshot.complete
