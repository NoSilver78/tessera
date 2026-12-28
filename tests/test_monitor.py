"""Tests for Tessera monitor-mode wiring."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import custom_components.tessera as tessera_init
import pytest
from custom_components.tessera import DOMAIN, SERVICE_RECOMPILE, controller
from custom_components.tessera.linter import empty_lint_report
from custom_components.tessera.monitor import compile_current, monitor_preview
from custom_components.tessera.schema import default_config_data, default_policy_data
from custom_components.tessera.state import default_state_data
from custom_components.tessera.targets import Markers, adopt_missing
from custom_components.tessera.write_plan import NativeState, UserView
from homeassistant.core import CoreState

MARKERS = Markers(
    {"living": "area-created"}, {}, {}, {"light.sofa": "registry-id"}, frozenset(), True
)


class FakeResolver:
    """Deterministic area resolver for monitor tests."""

    def __init__(self, areas: dict[str, tuple[str, ...]]) -> None:
        """Initialize area fixtures."""
        self._areas = areas

    def entity_ids_for_area(self, area_id: str) -> tuple[str, ...]:
        """Return entities for one area."""
        return self._areas.get(area_id, ())


class FakeStore:
    """Async in-memory store double."""

    def __init__(self, config: dict[str, Any], policy: dict[str, Any]) -> None:
        """Initialize store payloads."""
        self.config = config
        self.policy = policy
        self.config_loads = 0
        self.policy_loads = 0

    async def async_load_config(self) -> dict[str, Any]:
        """Load fake config."""
        self.config_loads += 1
        return self.config

    async def async_load_policy(self) -> dict[str, Any]:
        """Load fake policy."""
        self.policy_loads += 1
        return self.policy

    async def async_load_state(self) -> dict[str, Any]:
        """Load empty recovery state."""
        return default_state_data()

    async def async_load_runtime(self, *, strict_policy_read: bool = False) -> str:
        """Load an empty runtime."""
        return "missing"

    async def async_set_mode_confirmed(self, mode: str) -> bool:
        """Persist and confirm a mode change."""
        self.config["mode"] = mode
        return True


class FakeServices:
    """Minimal HA services registry double."""

    def __init__(self) -> None:
        """Initialize service handler storage."""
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
        """Register a fake service handler."""
        self.handlers[(domain, service)] = handler


class FakeBus:
    """Event bus double recording listeners (auto-recompile wiring)."""

    def __init__(self) -> None:
        """Initialize the listener list."""
        self.listeners: list[tuple[str, Any]] = []

    def async_listen(self, event_type: str, listener: Any, **_kwargs: Any) -> Any:
        """Record a listener and return its remover."""
        self.listeners.append((event_type, listener))
        return lambda: self.listeners.remove((event_type, listener))


class FakeHass:
    """Minimal Home Assistant double with auth access trapped."""

    def __init__(self) -> None:
        """Initialize HA-like state."""
        self.bus = FakeBus()
        self.state = CoreState.running
        self.data: dict[str, Any] = {}
        self.services = FakeServices()

    @property
    def auth(self) -> object:
        """Fail if monitor-mode wiring touches native auth."""
        raise AssertionError("hass.auth must not be touched in monitor wiring")


@pytest.fixture(autouse=True)
def allow_startup_auth_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide an auth view without permitting other auth access."""

    async def read(_controller: controller.ModeController) -> NativeState:
        user = UserView("member", frozenset({"system-users"}), True, False, False)
        return NativeState({}, (user,))

    monkeypatch.setattr(controller.ModeController, "_read_native", read)
    monkeypatch.setattr(
        "custom_components.tessera.targets.read_markers", lambda _hass: MARKERS
    )


@dataclass(frozen=True)
class FakeEntry:
    """Minimal config entry double."""

    entry_id: str
    unload_callbacks: list[Any] = field(default_factory=list, compare=False)

    def async_on_unload(self, func: Any) -> None:
        """Record an unload callback, like ConfigEntry.async_on_unload."""
        self.unload_callbacks.append(func)


@dataclass(frozen=True)
class FakeServiceCall:
    """Minimal service call double for the admin-gated recompile service."""

    data: dict[str, Any]


def _patch_admin_service_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register admin-only services straight into the fake registry.

    Admin gating itself is covered in ``test_init``; here the handler only has
    to stay reachable so the monitor projection can be asserted.
    """

    def fake_register_admin_service(
        hass: Any,
        domain: str,
        service: str,
        handler: Any,
        *,
        schema: Any = None,
    ) -> None:
        hass.services.async_register(domain, service, handler, schema=schema)

    monkeypatch.setattr(
        tessera_init, "async_register_admin_service", fake_register_admin_service
    )


def _config(mode: str = "monitor") -> dict[str, Any]:
    config = default_config_data()
    config["mode"] = mode
    config["roles"] = {"viewer": {"name": "Viewer"}}
    return config


def _policy() -> dict[str, Any]:
    policy = default_policy_data()
    policy["area_grants"] = {"living": {"viewer": {"read": True}}}
    policy["entity_overrides"] = {
        "light.sofa": {"viewer": {"read": True, "control": True}}
    }
    return adopt_missing(policy, MARKERS)


@pytest.mark.asyncio
async def test_compile_current_uses_store_and_resolver_fakes() -> None:
    """Current store payloads compile through the injected resolver."""
    store = FakeStore(_config(), _policy())

    compiled = await compile_current(
        FakeHass(), store, FakeResolver({"living": ("light.sofa",)})
    )

    assert compiled == {
        "viewer": {
            "entities": {"entity_ids": {"light.sofa": {"read": True, "control": True}}}
        }
    }
    assert store.config_loads == 1
    assert store.policy_loads == 1


def test_monitor_preview_summarizes_counts_without_entity_dump() -> None:
    """Preview returns count-only role summaries."""
    compiled = {
        "operator": {
            "entities": {
                "entity_ids": {
                    "light.sofa": {"read": True, "control": True},
                    "sensor.temp": {"read": True},
                }
            }
        },
        "viewer": {"entities": {"entity_ids": {}}},
    }

    assert monitor_preview(compiled) == {
        "roles": {
            "operator": {"entities": 2, "read": 2, "control": 1},
            "viewer": {"entities": 0, "read": 0, "control": 0},
        },
        "roles_total": 2,
        "entities_total": 2,
        "read_total": 2,
        "control_total": 1,
        "lint": empty_lint_report(),
    }


@pytest.mark.asyncio
async def test_setup_entry_mode_off_does_not_compile_or_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Off mode reads the policy for migration without building a preview."""
    store = FakeStore(_config("off"), _policy())
    hass = FakeHass()

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda hass: store)
    monkeypatch.setattr(
        tessera_init.AreaEntityResolver,
        "from_hass",
        classmethod(lambda cls, hass: FakeResolver({"living": ("light.sofa",)})),
    )
    caplog.set_level(logging.INFO)

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True

    assert store.config_loads == 1
    assert store.policy_loads == 1
    assert "compiled" not in hass.data[DOMAIN]["entry-1"]
    assert "Tessera monitor preview" not in caplog.text


@pytest.mark.asyncio
async def test_setup_entry_mode_monitor_compiles_preview_without_auth_writes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Monitor mode compiles into hass.data and logs only redacted counts."""
    store = FakeStore(_config("monitor"), _policy())
    hass = FakeHass()

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda hass: store)
    monkeypatch.setattr(
        tessera_init.AreaEntityResolver,
        "from_hass",
        classmethod(lambda cls, hass: FakeResolver({"living": ("light.sofa",)})),
    )
    caplog.set_level(logging.INFO)

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True

    entry_data = hass.data[DOMAIN]["entry-1"]
    assert entry_data["status"]["effective"] == "monitor"
    assert entry_data["compiled"] == {
        "viewer": {
            "entities": {"entity_ids": {"light.sofa": {"read": True, "control": True}}}
        }
    }
    assert entry_data["preview"]["entities_total"] == 1
    assert entry_data["preview"]["lint"]["conflicts_total"] == 0
    assert "Tessera monitor preview" in caplog.text
    assert "light.sofa" not in caplog.text


@pytest.mark.asyncio
async def test_setup_entry_mode_enforce_blocked_fails_safe_to_monitor(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Blocked enforce plans fall back to monitor and keep redacted preview."""
    store = FakeStore(_config("enforce"), _policy())
    hass = FakeHass()
    issues: list[tuple[str, str]] = []

    async def fake_compute(
        _hass: Any, _store: Any, _admin: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        return {
            "groups": [],
            "bindings": [],
            "orphan_group_ids": [],
            "blocked": True,
            "block_reason": "d9",
            "block_detail": ["blocked"],
        }

    def fake_issue(_hass: Any, _domain: str, _issue_id: str, **kwargs: Any) -> None:
        issues.append(
            (kwargs["translation_key"], kwargs["translation_placeholders"]["reason"])
        )

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda hass: store)
    monkeypatch.setattr(controller, "compute_enforce_plan", fake_compute)
    monkeypatch.setattr(controller.ir, "async_create_issue", fake_issue)
    monkeypatch.setattr(
        tessera_init.AreaEntityResolver,
        "from_hass",
        classmethod(lambda cls, hass: FakeResolver({"living": ("light.sofa",)})),
    )
    caplog.set_level(logging.INFO)

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True

    entry_data = hass.data[DOMAIN]["entry-1"]
    assert store.config["mode"] == "monitor"
    assert entry_data["mode"] == "monitor"
    assert entry_data["compiled"] == {
        "viewer": {
            "entities": {"entity_ids": {"light.sofa": {"read": True, "control": True}}}
        }
    }
    assert entry_data["preview"]["control_total"] == 1
    assert entry_data["preview"]["lint"]["conflicts_total"] == 0
    assert issues == [(controller.REPAIR_ENFORCE_FAIL_SAFE, "blocked:d9")]
    assert "Tessera monitor preview" in caplog.text
    assert "light.sofa" not in caplog.text


@pytest.mark.asyncio
async def test_recompile_service_refreshes_compiled_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recompile service rebuilds the in-memory projection only."""
    store = FakeStore(_config("monitor"), _policy())
    hass = FakeHass()
    resolver = FakeResolver({"living": ("light.sofa", "sensor.temp")})

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda hass: store)
    monkeypatch.setattr(
        tessera_init.AreaEntityResolver,
        "from_hass",
        classmethod(lambda cls, hass: resolver),
    )
    _patch_admin_service_registration(monkeypatch)

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True
    await hass.services.handlers[(DOMAIN, SERVICE_RECOMPILE)](FakeServiceCall({}))

    assert store.policy_loads == 2
    assert hass.data[DOMAIN]["entry-1"]["preview"] == {
        "roles": {"viewer": {"entities": 2, "read": 2, "control": 1}},
        "roles_total": 1,
        "entities_total": 2,
        "read_total": 2,
        "control_total": 1,
        "lint": empty_lint_report(),
    }
