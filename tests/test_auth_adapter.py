"""Tests for Tessera native-auth adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import custom_components.tessera as tessera_init
import pytest
from custom_components.tessera import controller
from custom_components.tessera.auth_adapter import (
    SUPPORTED_HA_AUTH_FEATURE,
    SUPPORTED_HA_AUTH_FEATURES,
    SUPPORTED_HA_AUTH_VERSION,
    LockoutRisk,
    PermissionProbeAdapter,
    UnsupportedAuthVersion,
    _assert_owner_or_admin_survives_in,
    _assert_supported_auth_version,
)
from custom_components.tessera.const import DOMAIN
from custom_components.tessera.schema import default_policy_data
from custom_components.tessera.state import default_state_data
from custom_components.tessera.write_plan import NativeState, UserView
from homeassistant.core import CoreState


def test_version_guard_is_pinned_to_the_supported_feature_line() -> None:
    """The validated patch constant sits inside the guarded feature line."""
    assert SUPPORTED_HA_AUTH_VERSION.startswith(f"{SUPPORTED_HA_AUTH_FEATURE}.")


@pytest.mark.parametrize(
    "version",
    [
        SUPPORTED_HA_AUTH_VERSION,
        f"{SUPPORTED_HA_AUTH_FEATURE}.0",
        f"{SUPPORTED_HA_AUTH_FEATURE}.99",
        "2026.12.0b0",
        "2026.11.1",
        "2027.1.0b0",
        "2027.1.0",
    ],
)
def test_version_guard_tolerates_any_patch_in_the_feature_line(version: str) -> None:
    """Any patch within the validated feature line passes the guard."""
    _assert_supported_auth_version(version)  # must not raise


@pytest.mark.parametrize(
    "version", ["2026.13.0", "2026.6.9", "2027.2.0", "2027.10.0", "1900.1.1"]
)
def test_version_guard_blocks_other_feature_lines(version: str) -> None:
    """An unvalidated monthly release is fail-closed regardless of patch."""
    with pytest.raises(UnsupportedAuthVersion):
        _assert_supported_auth_version(version)


@pytest.mark.parametrize("feature", sorted(SUPPORTED_HA_AUTH_FEATURES))
def test_version_guard_accepts_every_validated_feature_line(feature: str) -> None:
    """Users on any validated monthly line keep a working enforce path."""
    _assert_supported_auth_version(f"{feature}.0")  # must not raise


def test_newest_validated_version_is_inside_the_validated_set() -> None:
    """The pinned patch constant belongs to one of the validated lines."""
    assert SUPPORTED_HA_AUTH_FEATURE in SUPPORTED_HA_AUTH_FEATURES


class FakeBus:
    """Event bus double recording listeners (auto-recompile wiring)."""

    def __init__(self) -> None:
        """Initialize the listener list."""
        self.listeners: list[tuple[str, Any]] = []

    def async_listen(self, event_type: str, listener: Any, **_kwargs: Any) -> Any:
        """Record a listener and return its remover."""
        self.listeners.append((event_type, listener))
        return lambda: self.listeners.remove((event_type, listener))


class AuthTrapHass:
    """Trap auth access outside the controlled startup read."""

    def __init__(self) -> None:
        """Initialize trap state."""
        self.data: dict[str, Any] = {}
        self.services = FakeServices()
        self.auth_access_count = 0
        self.bus = FakeBus()
        self.state = CoreState.running

    @property
    def auth(self) -> object:
        """Record and fail if setup touches native auth."""
        self.auth_access_count += 1
        raise AssertionError("unexpected hass.auth access outside the startup read")


class FakeServices:
    """Minimal service registry fake."""

    def __init__(self) -> None:
        """Initialize service calls."""
        self.handlers: dict[tuple[str, str], Any] = {}

    def async_register(
        self,
        domain: str,
        service: str,
        handler: Any,
        schema: Any = None,
        *_args: Any,
        **_kwargs: Any,
    ) -> None:
        """Register one fake service handler."""
        self.handlers[(domain, service)] = handler

    def async_remove(self, domain: str, service: str) -> None:
        """Remove one fake service handler."""
        self.handlers.pop((domain, service), None)


class FakePermissions:
    """Permission checker fake."""

    def __init__(self, allowed: dict[tuple[str, str], bool]) -> None:
        """Initialize check results."""
        self._allowed = allowed

    def check_entity(self, entity_id: str, permission: str) -> bool:
        """Return configured permission result."""
        return self._allowed.get((entity_id, permission), False)


@dataclass
class FakeUser:
    """HA user test double."""

    id: str
    group_ids: list[str]
    is_owner: bool = False
    system_generated: bool = False
    is_active: bool = True
    permissions: FakePermissions = field(default_factory=lambda: FakePermissions({}))
    invalidate_calls: int = 0

    def invalidate_cache(self) -> None:
        """Record cache invalidation."""
        self.invalidate_calls += 1


@dataclass(frozen=True)
class FakeEntry:
    """Minimal config entry test double."""

    entry_id: str
    unload_callbacks: list[Any] = field(default_factory=list, compare=False)

    def async_on_unload(self, func: Any) -> None:
        """Record an unload callback, like ConfigEntry.async_on_unload."""
        self.unload_callbacks.append(func)


class ModeStore:
    """Tessera store fake returning one configured mode."""

    def __init__(self, mode: str) -> None:
        """Initialize mode."""
        self._mode = mode

    async def async_load_config(self) -> dict[str, Any]:
        """Return config in the requested mode."""
        return {
            "version": 1,
            "mode": self._mode,
            "roles": {},
            "membership": {"by_user": {}, "by_group": {}},
        }

    async def async_load_policy(self) -> dict[str, Any]:
        """Return an empty policy for monitor-preview tests."""
        return default_policy_data()

    async def async_load_state(self) -> dict[str, Any]:
        """Return empty recovery state."""
        return default_state_data()

    async def async_load_runtime(self, *, strict_policy_read: bool = False) -> str:
        """Return no interrupted operation."""
        return "missing"


@pytest.fixture
def startup_auth_read(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Allow the required recovery inspection while exposing other auth access."""
    read = AsyncMock(
        return_value=NativeState(
            {}, (UserView("member", frozenset({"system-users"}), True, False, False),)
        )
    )
    monkeypatch.setattr(
        controller, "_homeassistant_version", lambda: SUPPORTED_HA_AUTH_VERSION
    )
    monkeypatch.setattr(controller.NativeWriter, "read", read)
    return read


def test_permission_probe_uses_user_check_entity() -> None:
    """Permission probes delegate to HA user permission checks."""
    user = FakeUser(
        "user-1",
        ["tessera:viewer"],
        permissions=FakePermissions({("light.sofa", "control"): True}),
    )
    adapter = PermissionProbeAdapter()

    assert adapter.check_entity(user, "light.sofa", "control") is True
    assert adapter.check_entity(user, "light.sofa", "read") is False


def test_owner_or_admin_survives_helper_allows_owner() -> None:
    """Owner users preserve the recovery path without a target admin group."""
    _assert_owner_or_admin_survives_in(
        {},
        {"owner": FakeUser("owner", [], is_owner=True)},
        message="custom lockout message",
    )


def test_owner_or_admin_survives_helper_allows_target_admin() -> None:
    """A target system-admin group preserves the recovery path."""
    _assert_owner_or_admin_survives_in(
        {"user-1": {"system-admin"}},
        {"user-1": FakeUser("user-1", ["tessera:viewer"])},
        message="custom lockout message",
    )


def test_owner_or_admin_survives_helper_rejects_system_generated_admin() -> None:
    """System-generated admin users do not preserve the recovery path."""
    with pytest.raises(LockoutRisk, match="custom lockout message"):
        _assert_owner_or_admin_survives_in(
            {},
            {
                "generated": FakeUser(
                    "generated", ["system-admin"], system_generated=True
                )
            },
            message="custom lockout message",
        )


def test_owner_or_admin_survives_helper_skips_inactive_admin() -> None:
    """Inactive admin users do not preserve the recovery path."""
    with pytest.raises(LockoutRisk, match="custom lockout message"):
        _assert_owner_or_admin_survives_in(
            {},
            {"admin": FakeUser("admin", ["system-admin"], is_active=False)},
            message="custom lockout message",
        )


def test_owner_or_admin_survives_helper_empty_users_uses_message() -> None:
    """Empty user maps fail closed with the caller-supplied message."""
    with pytest.raises(LockoutRisk, match="exact message"):
        _assert_owner_or_admin_survives_in({}, {}, message="exact message")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "monitor"])
async def test_setup_entry_modes_only_inspect_native_auth(
    monkeypatch: pytest.MonkeyPatch, mode: str, startup_auth_read: AsyncMock
) -> None:
    """Off and monitor inspect the recovery state without applying auth changes."""
    hass = AuthTrapHass()

    async def fake_compile_current(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"viewer": {"entities": {"entity_ids": {}}}}

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda _hass: ModeStore(mode))
    monkeypatch.setattr(
        controller.AreaEntityResolver, "from_hass", lambda _hass: object()
    )
    monkeypatch.setattr(controller, "compile_current", fake_compile_current)
    monkeypatch.setattr(controller, "lint_current_preview", lambda *_args: None)
    monkeypatch.setattr(
        controller,
        "log_monitor_preview",
        lambda compiled, *, mode, lint_report: {
            "compiled": compiled,
            "mode": mode,
            "lint_report": lint_report,
        },
    )

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True
    startup_auth_read.assert_awaited_once()
    assert hass.auth_access_count == 0
    assert hass.data[DOMAIN]["entry-1"]["status"]["effective"] == mode


@pytest.mark.asyncio
async def test_auth_trap_records_swallowed_auth_access(
    monkeypatch: pytest.MonkeyPatch, startup_auth_read: AsyncMock
) -> None:
    """Prove the off/monitor boundary guard catches swallowed hass.auth access."""
    hass = AuthTrapHass()
    monkeypatch.setattr(controller, "async_call_later", lambda *_args: lambda: None)

    monkeypatch.setattr(
        controller.AreaEntityResolver,
        "from_hass",
        lambda leaking_hass: leaking_hass.auth,
    )

    entry_data: dict[str, Any] = {"store": ModeStore("monitor")}
    status = await tessera_init._compile_for_mode_safely(hass, "entry-1", entry_data)

    startup_auth_read.assert_awaited_once()
    assert hass.auth_access_count == 1
    assert status["effective"] == "unknown"
    assert "compiled" not in entry_data
    assert "preview" not in entry_data
