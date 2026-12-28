"""Tests for Tessera integration setup and unload lifecycle."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import custom_components.tessera as tessera_init
import pytest
import voluptuous as vol
from custom_components.tessera import (
    DATA_ACK_SERVICES_REGISTERED,
    DATA_CLEAR_SUSPENDED_GRANTS_REGISTERED,
    DATA_FLOOR_GRANT_SERVICE_REGISTERED,
    DATA_IMPORT_SERVICE_REGISTERED,
    DATA_LABEL_GRANT_SERVICE_REGISTERED,
    DATA_MEMBERSHIP_SERVICE_REGISTERED,
    DATA_PREFLIGHT_SERVICE_REGISTERED,
    DATA_SERVICE_REGISTERED,
    DATA_SET_MODE_SERVICE_REGISTERED,
    DOMAIN,
    SERVICE_ACK_COMPONENT,
    SERVICE_CLEAR_SUSPENDED_GRANTS,
    SERVICE_IMPORT,
    SERVICE_PREFLIGHT,
    SERVICE_RECOMPILE,
    SERVICE_REVOKE_COMPONENT_ACK,
    SERVICE_SET_FLOOR_GRANT,
    SERVICE_SET_LABEL_GRANT,
    SERVICE_SET_MEMBERSHIP,
    SERVICE_SET_MODE,
    controller,
)
from custom_components.tessera.auth_adapter import (
    AuthRecoverySnapshot,
    UserGroupSnapshot,
)
from custom_components.tessera.mode_manager import _blocked
from custom_components.tessera.native_writer import NativeWriter
from custom_components.tessera.schema import (
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
)
from custom_components.tessera.state import default_state_data
from custom_components.tessera.store import TesseraStore, mutation_lock
from custom_components.tessera.targets import Markers, read_markers
from custom_components.tessera.write_plan import Bind, RemoveGroup, SetPolicy, UserView
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized, UnknownUser
from homeassistant.helpers import issue_registry as ir


class FakeServices:
    """Minimal HA service registry double."""

    def __init__(self) -> None:
        """Initialize registered handlers and removal calls."""
        self.handlers: dict[tuple[str, str], Any] = {}
        self.schemas: dict[tuple[str, str], Any] = {}
        self.removed: list[tuple[str, str]] = []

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
        self.schemas[(domain, service)] = schema

    def async_remove(self, domain: str, service: str) -> None:
        """Record service removal and drop the fake handler."""
        self.removed.append((domain, service))
        self.handlers.pop((domain, service), None)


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
        """Fail if setup lifecycle touches native auth."""
        raise AssertionError("hass.auth must not be touched")


def _applied_status(mode: controller.Mode = "monitor") -> controller.EntryStatus:
    return {
        "desired_mode": mode,
        "effective": "enforced" if mode == "enforce" else mode,
        "reason": None,
        "last_commit_at": None,
        "retry_at": None,
        "suspended": 0,
        "unidentified": 0,
        "admin_unclear": 0,
        "users_without_group": 0,
        "global_read_users": 0,
    }


@pytest.fixture
def _status_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate translated service failures from the HA loader in service doubles."""

    async def placeholders(_hass: Any, effective: str, reason: str) -> dict[str, str]:
        return {"effective": f"({effective})", "reason": f"({reason})"}

    monkeypatch.setattr(tessera_init, "status_placeholders", placeholders)


@pytest.fixture(autouse=True)
def _fake_registry_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply marker data for service doubles and keep real HA registry reads."""

    def markers(hass: Any) -> Markers:
        if isinstance(hass, FakeHass):
            return Markers(
                {"ug_zimmer": "area-created"},
                {key: key for key in ("eg", "og", "new_floor", "f")},
                {"cozy": "label-created"},
                {},
                frozenset(),
                True,
            )
        return read_markers(hass)

    monkeypatch.setattr(tessera_init, "read_markers", markers)
    monkeypatch.setattr("custom_components.tessera.targets.read_markers", markers)


class FakeHttp:
    """Minimal HA HTTP double recording static-path registrations."""

    def __init__(self) -> None:
        """Initialize the recorded static-path list."""
        self.static_paths: list[Any] = []

    async def async_register_static_paths(self, configs: list[Any]) -> None:
        """Record registered static paths."""
        self.static_paths.extend(configs)


class PanelHass(FakeHass):
    """FakeHass that also exposes an HTTP server for panel registration."""

    def __init__(self) -> None:
        """Initialize HA-like state with an HTTP double."""
        super().__init__()
        self.http = FakeHttp()


@dataclass
class FakeUser:
    """Minimal native user double for enforce/restore tests."""

    id: str
    group_ids: list[str]
    is_owner: bool = False
    is_active: bool = True
    system_generated: bool = False
    is_admin: bool = False


class FakeAuth:
    """Small auth double exposing users without native write behavior."""

    def __init__(self, users: list[FakeUser]) -> None:
        """Initialize fake users."""
        self.users = users

    async def async_get_users(self) -> list[FakeUser]:
        """Return configured users."""
        return self.users

    async def async_get_user(self, user_id: str) -> FakeUser | None:
        """Return the user with ``user_id`` (or None), mirroring HA's AuthManager."""
        return next((user for user in self.users if user.id == user_id), None)


class AuthHass(FakeHass):
    """FakeHass variant with readable auth users for enforce tests."""

    def __init__(self, users: list[FakeUser]) -> None:
        """Initialize HA-like state with auth."""
        super().__init__()
        self._auth = FakeAuth(users)

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """Expose the loop so the controller can schedule retries."""
        return asyncio.get_running_loop()

    @property
    def auth(self) -> FakeAuth:
        """Return fake auth."""
        return self._auth


class RaisingStore:
    """Store double whose config load simulates an internal failure."""

    async def async_load_state(self) -> dict[str, Any]:
        """Load an empty recovery state."""
        return default_state_data()

    async def async_load_runtime(self, *, strict_policy_read: bool = False) -> str:
        """Return no committed runtime for this store fixture."""
        return "missing"

    async def async_load_config(self) -> dict[str, Any]:
        """Raise a schema-like failure without exposing message details."""
        raise TesseraSchemaError("private-ish entity light.private")


class OffStore:
    """Store double that keeps setup in off mode."""

    async def async_load_policy(self) -> dict[str, Any]:
        """Return the empty policy for target migration."""
        return default_policy_data()

    async def async_load_state(self) -> dict[str, Any]:
        """Load an empty recovery state."""
        return default_state_data()

    async def async_load_runtime(self, *, strict_policy_read: bool = False) -> str:
        """Return no committed runtime for this store fixture."""
        return "missing"

    async def async_load_config(self) -> dict[str, Any]:
        """Load a minimal off-mode config."""
        return {
            "version": 1,
            "mode": "off",
            "roles": {},
            "membership": {"by_user": {}, "by_group": {}},
        }


class E35Store:
    """Store double with config, policy, and recovery-state calls recorded."""

    def __init__(
        self,
        mode: str,
        state: dict[str, Any] | None = None,
        events: list[str] | None = None,
    ) -> None:
        """Initialize in-memory store payloads."""
        self.config = default_config_data()
        self.config["mode"] = mode
        self.policy = default_policy_data()
        self.state = deepcopy(state or default_state_data())
        self.events = events if events is not None else []

    async def async_load_config(self) -> dict[str, Any]:
        """Load fake config (copy-on-load, mirroring the real store)."""
        return deepcopy(self.config)

    async def async_save_config(self, config: dict[str, Any]) -> None:
        """Persist fake config."""
        self.config = deepcopy(config)

    async def async_save_config_confirmed(self, config: dict[str, Any]) -> bool:
        """Confirm the in-memory service store through its read path."""
        await self.async_save_config(config)
        return await self.async_load_config() == config

    async def async_load_policy(self) -> dict[str, Any]:
        """Load fake policy."""
        return self.policy

    async def async_load_state(self) -> dict[str, Any]:
        """Load fake recovery state."""
        return deepcopy(self.state)

    async def async_load_runtime(self, *, strict_policy_read: bool = False) -> str:
        """Return a missing runtime for service tests."""
        return "missing"

    async def async_set_mode_confirmed(self, mode: str) -> bool:
        """Record a confirmed mode change."""
        await self.async_save_config({**self.config, "mode": mode})
        return True


class AckStore(E35Store):
    """Store double for D9 ack service tests."""

    def __init__(self, *, fail_save: bool = False) -> None:
        """Initialize an off-mode config store with optional save failure."""
        super().__init__("off")
        self.fail_save = fail_save
        self.save_calls = 0

    async def async_save_config(self, config: dict[str, Any]) -> None:
        """Persist fake config or inject a write failure."""
        self.save_calls += 1
        if self.fail_save:
            raise RuntimeError("write failed")
        await super().async_save_config(config)


class MembershipStore(E35Store):
    """Store double for by-user membership service tests."""

    def __init__(
        self,
        mode: str = "monitor",
        *,
        roles: tuple[str, ...] = ("viewer",),
        fail_save: bool = False,
        events: list[str] | None = None,
    ) -> None:
        """Initialize config with known Tessera roles."""
        super().__init__(mode, events=events)
        self.fail_save = fail_save
        self.save_calls = 0
        for role_id in roles:
            self.config["roles"][role_id] = {"name": role_id}

    async def async_save_config(self, config: dict[str, Any]) -> None:
        """Persist fake config or inject a write failure."""
        self.save_calls += 1
        if self.fail_save:
            raise RuntimeError("write failed")
        await super().async_save_config(config)


class FloorGrantStore(E35Store):
    """Store double for floor-grant service tests."""

    def __init__(
        self,
        mode: str = "monitor",
        *,
        roles: tuple[str, ...] = ("viewer",),
        events: list[str] | None = None,
    ) -> None:
        """Initialize policy/config with known Tessera roles."""
        super().__init__(mode, events=events)
        self.save_policy_calls = 0
        for role_id in roles:
            self.config["roles"][role_id] = {"name": role_id}

    async def async_load_policy(self) -> dict[str, Any]:
        """Load fake policy (copy-on-load, mirroring the real store)."""
        return deepcopy(self.policy)

    async def async_save_policy(self, policy: dict[str, Any]) -> None:
        """Persist fake policy."""
        self.save_policy_calls += 1
        self.policy = deepcopy(policy)


class ImportStore(E35Store):
    """Store double for the declarative import service (tracks both saves)."""

    def __init__(
        self,
        mode: str = "monitor",
        *,
        roles: tuple[str, ...] = (),
        by_user: dict[str, list[str]] | None = None,
        d9_acks: dict[str, Any] | None = None,
        floor_grants: dict[str, Any] | None = None,
    ) -> None:
        """Initialize config + policy with the given baseline model."""
        super().__init__(mode)
        self.save_config_calls = 0
        self.save_policy_calls = 0
        for role_id in roles:
            self.config["roles"][role_id] = {"name": role_id}
        self.config["membership"]["by_user"] = deepcopy(dict(by_user or {}))
        self.config["d9_acks"] = deepcopy(dict(d9_acks or {}))
        self.policy["floor_grants"] = deepcopy(dict(floor_grants or {}))

    async def async_save_config(self, config: dict[str, Any]) -> None:
        """Persist fake config and record the write."""
        self.save_config_calls += 1
        await super().async_save_config(config)

    async def async_load_policy(self) -> dict[str, Any]:
        """Load fake policy (copy-on-load, mirroring the real store)."""
        return deepcopy(self.policy)

    async def async_save_policy(self, policy: dict[str, Any]) -> None:
        """Persist fake policy and record the write."""
        self.save_policy_calls += 1
        self.policy = deepcopy(policy)


@dataclass(frozen=True)
class FakeEntry:
    """Minimal config entry double."""

    entry_id: str
    unload_callbacks: list[Any] = field(default_factory=list, compare=False)
    disabled_by: str | None = None

    def async_on_unload(self, func: Any) -> None:
        """Record an unload callback, like ConfigEntry.async_on_unload."""
        self.unload_callbacks.append(func)


@dataclass(frozen=True)
class FakeServiceCall:
    """Minimal service call double carrying service data and admin state."""

    data: dict[str, Any]
    is_admin: bool = True


def _patch_admin_service_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str]]:
    """Replace HA's admin-service helper with an enforcing fake."""
    admin_services: list[tuple[str, str]] = []

    def fake_register_admin_service(
        hass: Any,
        domain: str,
        service: str,
        handler: Any,
        *,
        schema: Any = None,
    ) -> None:
        admin_services.append((domain, service))

        async def admin_wrapped(call: FakeServiceCall) -> None:
            if not call.is_admin:
                raise Unauthorized
            await handler(call)

        hass.services.async_register(domain, service, admin_wrapped, schema=schema)

    monkeypatch.setattr(
        tessera_init, "async_register_admin_service", fake_register_admin_service
    )
    return admin_services


@pytest.mark.asyncio
async def test_setup_entry_falls_back_to_monitor_on_compile_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Internal compile failures load the entry in a safe monitor state."""
    hass = AuthHass([])

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda _hass: RaisingStore())

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True

    entry_data = hass.data[DOMAIN]["entry-1"]
    assert "compiled" not in entry_data
    assert "preview" not in entry_data
    assert entry_data["status"]["effective"] == "unknown"
    assert entry_data["status"]["retry_at"] is not None
    assert hass.data[DOMAIN][DATA_SERVICE_REGISTERED] is True
    assert (DOMAIN, SERVICE_RECOMPILE) in hass.services.handlers
    assert "Tessera mode handling failed" in caplog.text
    assert "TesseraSchemaError" in caplog.text
    assert "light.private" not in caplog.text
    await entry_data["controller"].shutdown()


@pytest.mark.asyncio
async def test_setup_entry_wires_auto_recompile_as_a_coroutine_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setup hands the Debouncer something HA will actually await.

    HA classifies a Debouncer job by its callable. A lambda returning a
    coroutine is run as an executor job and the coroutine is never awaited —
    auto-recompile silently never ran. The listeners also hang off the entry's
    unload hooks.
    """
    from homeassistant.core import HassJob, HassJobType

    hass = FakeHass()
    entry = FakeEntry("entry-1")
    captured: dict[str, Any] = {}

    def fake_setup(_hass: Any, on_unload: Any, recompile: Any, **_kwargs: Any) -> None:
        captured["on_unload"] = on_unload
        captured["recompile"] = recompile

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda _hass: OffStore())
    monkeypatch.setattr(tessera_init, "async_setup_auto_recompile", fake_setup)

    assert await tessera_init.async_setup_entry(hass, entry) is True

    assert captured["on_unload"] == entry.async_on_unload
    assert HassJob(captured["recompile"]).job_type is HassJobType.Coroutinefunction


@pytest.mark.asyncio
async def test_unload_entry_keeps_bucket_and_removes_service_after_last_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unload pops entries and removes the service only after the last entry."""
    hass = FakeHass()

    monkeypatch.setattr(tessera_init, "TesseraStore", lambda _hass: OffStore())

    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1")) is True
    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-2")) is True

    assert await tessera_init.async_unload_entry(hass, FakeEntry("entry-1")) is True
    assert DOMAIN in hass.data
    assert "entry-1" not in hass.data[DOMAIN]
    assert "entry-2" in hass.data[DOMAIN]
    assert hass.services.removed == []
    assert hass.data[DOMAIN][DATA_SERVICE_REGISTERED] is True

    assert await tessera_init.async_unload_entry(hass, FakeEntry("entry-2")) is True

    assert DOMAIN in hass.data
    assert "entry-2" not in hass.data[DOMAIN]
    assert DATA_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert DATA_ACK_SERVICES_REGISTERED not in hass.data[DOMAIN]
    assert DATA_MEMBERSHIP_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert DATA_FLOOR_GRANT_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert DATA_LABEL_GRANT_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert DATA_IMPORT_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert DATA_CLEAR_SUSPENDED_GRANTS_REGISTERED not in hass.data[DOMAIN]
    assert DATA_PREFLIGHT_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert DATA_SET_MODE_SERVICE_REGISTERED not in hass.data[DOMAIN]
    assert hass.services.removed == [
        (DOMAIN, SERVICE_RECOMPILE),
        (DOMAIN, SERVICE_ACK_COMPONENT),
        (DOMAIN, SERVICE_REVOKE_COMPONENT_ACK),
        (DOMAIN, SERVICE_SET_MEMBERSHIP),
        (DOMAIN, SERVICE_SET_FLOOR_GRANT),
        (DOMAIN, SERVICE_SET_LABEL_GRANT),
        (DOMAIN, SERVICE_IMPORT),
        (DOMAIN, SERVICE_CLEAR_SUSPENDED_GRANTS),
        (DOMAIN, SERVICE_PREFLIGHT),
        (DOMAIN, SERVICE_SET_MODE),
    ]


@pytest.mark.asyncio
async def test_compile_for_mode_safely_drops_stale_projection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later compile failure discards a previously cached projection.

    The bucket is pre-seeded with stale ``compiled``/``preview`` values so the
    test proves they are *removed* (not merely absent), catching a regression
    that left a stale projection behind on the fail-safe-to-monitor path.
    """
    hass = AuthHass([])
    entry_data: dict[str, Any] = {
        "store": RaisingStore(),
        "compiled": {"STALE": 1},
        "preview": {"STALE": 1},
    }

    await tessera_init._compile_for_mode_safely(hass, "entry-1", entry_data)

    assert "compiled" not in entry_data
    assert "preview" not in entry_data
    assert "Tessera mode handling failed" in caplog.text
    await entry_data["controller"].shutdown()


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Isolate Home Assistant's storage for the native wiring tests."""
    return hass_tmp_config_dir


@pytest.fixture
def isolated_hass(hass: HomeAssistant, hass_tmp_config_dir: str) -> HomeAssistant:
    """Require a temporary Home Assistant fixture before auth writes."""
    assert hass.config.config_dir == hass_tmp_config_dir, "FAIL_TARGET_ISOLATION"
    return hass


async def _native_entry(
    hass: HomeAssistant, *, mode: str = "enforce", live: bool = False
) -> tuple[TesseraStore, Any, dict[str, Any]]:
    """Prepare a fixture entry with a real recoverable HA user."""
    await hass.auth.async_create_user("admin", group_ids=["system-admin"])
    user = await hass.auth.async_create_user("member", group_ids=["system-users"])
    store = TesseraStore(hass)
    config = default_config_data()
    config["mode"] = mode
    await store.async_save_config(config)
    entry_data = {"store": store}
    hass.data.setdefault(DOMAIN, {})["entry-1"] = entry_data
    if live:
        assert (await _run_entry(hass, entry_data))["effective"] == "enforced"
    return store, user, entry_data


async def _run_entry(
    hass: HomeAssistant, entry_data: dict[str, Any], *, trigger: str = "change"
) -> Any:
    """Run the same wrapper that entry callbacks and store changes use."""
    async with mutation_lock(hass):
        return await tessera_init._compile_for_mode_safely(
            hass, "entry-1", entry_data, trigger=trigger
        )


async def _set_entry_mode(
    hass: HomeAssistant, entry_data: dict[str, Any], mode: str
) -> Any:
    """Make an explicit mode choice through the shared controller."""
    async with mutation_lock(hass):
        return await controller.get_controller(hass, "entry-1", entry_data).set_mode(
            mode
        )


def _groups(user: Any) -> list[str]:
    return sorted(group.id for group in user.groups)


def _issue(hass: HomeAssistant, key: str) -> Any:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"entry-1_{key}")


def _block_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    async def blocked(*_args: Any, **_kwargs: Any) -> Any:
        return _blocked("d9", ["component"])

    monkeypatch.setattr(controller, "compute_enforce_plan", blocked)


async def _late_plan(hass: HomeAssistant, store: TesseraStore, user: Any) -> None:
    config = await store.async_load_config()
    config["roles"]["viewer"] = {"name": "Viewer"}
    config["membership"]["by_user"][user.id] = ["viewer"]
    policy = default_policy_data()
    hass.states.async_set("light.fixture", "on")
    policy["entity_overrides"]["light.fixture"] = {"viewer": {"read": True}}
    await store.async_save_config(config)
    await store.async_save_policy(policy)


def _patch_floor_registry(
    monkeypatch: pytest.MonkeyPatch, floor_ids: tuple[str, ...] = ("eg",)
) -> None:
    """Replace HA's floor registry with a deterministic fake."""

    class FakeFloorRegistry:
        """Minimal floor registry double."""

        def __init__(self, known_floor_ids: tuple[str, ...]) -> None:
            self._known_floor_ids = set(known_floor_ids)

        def async_get_floor(self, floor_id: str) -> object | None:
            return object() if floor_id in self._known_floor_ids else None

        def async_list_floors(self) -> list[SimpleNamespace]:
            """Return floor entries with stable creation timestamps."""
            return [
                SimpleNamespace(
                    floor_id=floor_id, created_at=datetime(2026, 1, 1, tzinfo=UTC)
                )
                for floor_id in self._known_floor_ids
            ]

    monkeypatch.setattr(
        "homeassistant.helpers.floor_registry.async_get",
        lambda _hass: FakeFloorRegistry(floor_ids),
    )


def _patch_label_registry(
    monkeypatch: pytest.MonkeyPatch, label_ids: tuple[str, ...] = ("cozy",)
) -> None:
    """Replace HA's label registry with a deterministic fake."""

    class FakeLabelRegistry:
        """Minimal label registry double."""

        def __init__(self, known_label_ids: tuple[str, ...]) -> None:
            self._known_label_ids = set(known_label_ids)

        def async_get_label(self, label_id: str) -> object | None:
            return object() if label_id in self._known_label_ids else None

        def async_list_labels(self) -> list[SimpleNamespace]:
            """Return label entries with stable creation timestamps."""
            return [
                SimpleNamespace(
                    label_id=label_id, created_at=datetime(2026, 1, 1, tzinfo=UTC)
                )
                for label_id in self._known_label_ids
            ]

    monkeypatch.setattr(
        "homeassistant.helpers.label_registry.async_get",
        lambda _hass: FakeLabelRegistry(label_ids),
    )


@pytest.mark.asyncio
async def test_enforce_blocked_plan_fails_safe_to_monitor_without_auth_write(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first blocked enforce previews and leaves real native bindings alone."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass)
    _block_plan(monkeypatch)
    status = await _run_entry(hass, data)
    assert status["effective"] == "monitor"
    assert (await store.async_load_config())["mode"] == "monitor"
    assert await store.async_load_state() == default_state_data()
    assert await store.async_load_runtime() == "missing"
    assert _groups(user) == ["system-users"]
    assert "preview" in data
    assert (
        _issue(hass, controller.REPAIR_ENFORCE_FAIL_SAFE).translation_placeholders[
            "reason"
        ]
        == "blocked:d9"
    )


@pytest.mark.asyncio
async def test_enforce_clean_plan_snapshots_journals_applies_and_clears(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The snapshot and open journal are durable before the first native write."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass)
    execute = NativeWriter.execute
    observed: list[str] = []

    async def check(writer: NativeWriter, step: Any, **kwargs: Any) -> None:
        fresh = TesseraStore(hass)
        state = await fresh.async_load_state()
        assert state["apply_in_progress"] is False
        assert {"user_id": user.id, "group_ids": ["system-users"]} in state[
            "pre_install_snapshot"
        ]["users"]
        assert (await fresh.async_load_runtime())["journal"]["phase"] == "open"
        observed.append(type(step).__name__)
        await execute(writer, step, **kwargs)

    monkeypatch.setattr(NativeWriter, "execute", check)
    assert (await _run_entry(hass, data))["effective"] == "enforced"
    assert observed == ["SetPolicy", "Bind"]
    runtime = await store.async_load_runtime()
    assert runtime["journal"] is None
    assert runtime["last_commit"] is not None
    assert _groups(user) == ["tessera:__default__"]


@pytest.mark.asyncio
async def test_recompile_service_runs_enforce_apply_path(
    isolated_hass: HomeAssistant,
) -> None:
    """The admin recompile service applies through the transaction."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass)
    await _late_plan(hass, store, user)
    tessera_init._register_recompile_service(hass)
    await hass.services.async_call(DOMAIN, SERVICE_RECOMPILE, blocking=True)
    assert data["status"]["effective"] == "enforced"
    assert (await store.async_load_runtime())["journal"] is None
    assert _groups(user) == ["tessera:viewer"]
    assert user.permissions.check_entity("light.fixture", "read")


@pytest.mark.asyncio
async def test_recompile_service_is_admin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recompile is registered through HA's admin-only service helper.

    It re-applies enforce (writing the native auth store) and can fall safe to
    monitor, so a non-admin must not be able to reach it.
    """
    hass = FakeHass()
    admin_services = _patch_admin_service_registration(monkeypatch)

    tessera_init._register_recompile_service(hass)

    assert (DOMAIN, SERVICE_RECOMPILE) in admin_services
    handler = hass.services.handlers[(DOMAIN, SERVICE_RECOMPILE)]
    with pytest.raises(Unauthorized):
        await handler(FakeServiceCall({}, is_admin=False))
    await handler(FakeServiceCall({}, is_admin=True))


@pytest.mark.asyncio
async def test_d9_ack_services_are_admin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D9 ack services are registered through HA's admin-only service helper."""
    hass = FakeHass()
    admin_services = _patch_admin_service_registration(monkeypatch)
    store = AckStore()
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fake_target(_hass: Any, domain: str) -> dict[str, str | None]:
        assert domain == "auth_toucher"
        return {"version": "1.0.0", "content_hash": "a" * 64}

    async def compile_status(*_args: Any) -> controller.EntryStatus:
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", compile_status)
    monkeypatch.setattr(tessera_init, "compute_component_ack_target", fake_target)
    tessera_init._register_ack_services(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_ACK_COMPONENT)]

    with pytest.raises(Unauthorized):
        await handler(FakeServiceCall({"domain": "auth_toucher"}, is_admin=False))
    await handler(FakeServiceCall({"domain": "auth_toucher"}, is_admin=True))

    assert admin_services == [
        (DOMAIN, SERVICE_ACK_COMPONENT),
        (DOMAIN, SERVICE_REVOKE_COMPONENT_ACK),
    ]
    assert hass.data[DOMAIN][DATA_ACK_SERVICES_REGISTERED] is True
    assert store.config["d9_acks"]["auth_toucher"]["content_hash"] == "a" * 64


@pytest.mark.asyncio
async def test_d9_ack_service_persists_and_recompiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acknowledge writes a hash-bound ack and immediately recompiles safely."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = AckStore()
    entry_data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": entry_data}
    compile_calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_target(_hass: Any, domain: str) -> dict[str, str | None]:
        assert domain == "auth_toucher"
        return {"version": "1.0.0", "content_hash": "b" * 64}

    async def fake_compile(
        _hass: Any, entry_id: str, compiled_entry_data: dict[str, Any]
    ) -> controller.EntryStatus:
        compile_calls.append((entry_id, compiled_entry_data))
        return _applied_status()

    monkeypatch.setattr(tessera_init, "compute_component_ack_target", fake_target)
    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_ack_services(hass)

    handler = hass.services.handlers[(DOMAIN, SERVICE_ACK_COMPONENT)]
    await handler(FakeServiceCall({"domain": "auth_toucher"}))

    ack = store.config["d9_acks"]["auth_toucher"]
    assert ack["version"] == "1.0.0"
    assert ack["content_hash"] == "b" * 64
    assert isinstance(ack["accepted_at"], str)
    assert ack["accepted_at"]
    assert compile_calls == [("entry-1", entry_data)]


@pytest.mark.asyncio
async def test_d9_ack_service_unknown_domain_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown/non-disk domains cannot be acknowledged."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = AckStore()
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fake_target(_hass: Any, _domain: str) -> None:
        return None

    monkeypatch.setattr(tessera_init, "compute_component_ack_target", fake_target)
    tessera_init._register_ack_services(hass)

    handler = hass.services.handlers[(DOMAIN, SERVICE_ACK_COMPONENT)]
    with pytest.raises(HomeAssistantError, match="unknown or non-disk component"):
        await handler(FakeServiceCall({"domain": "missing"}))

    assert store.config["d9_acks"] == {}
    assert store.save_calls == 0


@pytest.mark.asyncio
async def test_d9_ack_service_save_failure_leaves_store_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Save failures bubble and do not mutate the persisted ack state."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = AckStore(fail_save=True)
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fake_target(_hass: Any, _domain: str) -> dict[str, str | None]:
        return {"version": "1.0.0", "content_hash": "c" * 64}

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run after save failure")

    monkeypatch.setattr(tessera_init, "compute_component_ack_target", fake_target)
    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_ack_services(hass)

    handler = hass.services.handlers[(DOMAIN, SERVICE_ACK_COMPONENT)]
    with pytest.raises(RuntimeError, match="write failed"):
        await handler(FakeServiceCall({"domain": "auth_toucher"}))

    assert store.config["d9_acks"] == {}


@pytest.mark.asyncio
async def test_d9_revoke_ack_is_idempotent_and_recompiles_on_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revoke removes an existing ack, recompiles, and tolerates missing acks."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = AckStore()
    store.config["d9_acks"] = {
        "auth_toucher": {
            "version": "1.0.0",
            "content_hash": "d" * 64,
            "accepted_at": "2026-07-01T00:00:00Z",
        }
    }
    entry_data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": entry_data}
    compile_calls: list[str] = []

    async def fake_compile(
        _hass: Any, entry_id: str, _entry_data: dict[str, Any]
    ) -> controller.EntryStatus:
        compile_calls.append(entry_id)
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_ack_services(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_REVOKE_COMPONENT_ACK)]

    await handler(FakeServiceCall({"domain": "auth_toucher"}))
    await handler(FakeServiceCall({"domain": "auth_toucher"}))

    assert store.config["d9_acks"] == {}
    assert compile_calls == ["entry-1", "entry-1"]


@pytest.mark.asyncio
async def test_set_membership_service_is_admin_only_and_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The by-user membership writer is admin-only and recompiles after save."""
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    admin_services = _patch_admin_service_registration(monkeypatch)
    store = MembershipStore(roles=("viewer", "operator"))
    entry_data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": entry_data}
    compile_calls: list[str] = []

    async def fake_compile(
        _hass: Any, entry_id: str, _entry_data: dict[str, Any]
    ) -> controller.EntryStatus:
        compile_calls.append(entry_id)
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_membership_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)]

    with pytest.raises(Unauthorized):
        await handler(
            FakeServiceCall(
                {"user_id": "user-1", "role_ids": ["viewer"]}, is_admin=False
            )
        )
    await handler(
        FakeServiceCall(
            {"user_id": "user-1", "role_ids": ["operator", "viewer", "operator"]}
        )
    )

    assert admin_services == [(DOMAIN, SERVICE_SET_MEMBERSHIP)]
    assert hass.data[DOMAIN][DATA_MEMBERSHIP_SERVICE_REGISTERED] is True
    assert store.config["membership"]["by_user"] == {"user-1": ["operator", "viewer"]}
    assert compile_calls == ["entry-1"]


@pytest.mark.asyncio
async def test_set_membership_service_unknown_user_fails_closed_without_save_or_compile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown Home Assistant user ids are rejected before config writes."""
    hass = AuthHass([FakeUser("other-user", ["system-users"])])
    _patch_admin_service_registration(monkeypatch)
    store = MembershipStore()
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run for unknown user")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_membership_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)]

    with pytest.raises(HomeAssistantError, match="unknown user"):
        await handler(FakeServiceCall({"user_id": "missing", "role_ids": ["viewer"]}))

    assert store.save_calls == 0
    assert store.config["membership"]["by_user"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user", "reason"),
    [
        (FakeUser("user-1", ["system-users"], is_owner=True), "owner"),
        (
            FakeUser("user-1", ["system-users"], system_generated=True),
            "system-generated",
        ),
    ],
)
async def test_set_membership_service_rejects_unmanaged_targets_without_save(
    monkeypatch: pytest.MonkeyPatch, user: FakeUser, reason: str
) -> None:
    """Owner and system-generated users are outside Tessera membership writes."""
    hass = AuthHass([user])
    _patch_admin_service_registration(monkeypatch)
    store = MembershipStore()
    hass.data[DOMAIN] = {"entry-1": {"store": store}}
    tessera_init._register_membership_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)]

    with pytest.raises(HomeAssistantError, match=reason):
        await handler(FakeServiceCall({"user_id": "user-1", "role_ids": ["viewer"]}))

    assert store.save_calls == 0


@pytest.mark.asyncio
async def test_set_membership_service_unknown_role_preflights_all_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Role validation happens for every entry before any entry is saved."""
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    _patch_admin_service_registration(monkeypatch)
    valid_store = MembershipStore(roles=("viewer",))
    invalid_store = MembershipStore(roles=("operator",))
    hass.data[DOMAIN] = {
        "entry-1": {"store": valid_store},
        "entry-2": {"store": invalid_store},
    }

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run after preflight failure")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_membership_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)]

    with pytest.raises(TesseraSchemaError):
        await handler(FakeServiceCall({"user_id": "user-1", "role_ids": ["viewer"]}))

    assert valid_store.save_calls == 0
    assert invalid_store.save_calls == 0
    assert valid_store.config["membership"]["by_user"] == {}
    assert invalid_store.config["membership"]["by_user"] == {}


@pytest.mark.asyncio
async def test_set_membership_service_empty_roles_remove_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty role list removes the by_user mapping and tolerates repeats."""
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    _patch_admin_service_registration(monkeypatch)
    store = MembershipStore()
    store.config["membership"]["by_user"] = {"user-1": ["viewer"]}
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fake_compile(*_args: Any, **_kwargs: Any) -> controller.EntryStatus:
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_membership_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)]

    await handler(FakeServiceCall({"user_id": "user-1", "role_ids": []}))
    await handler(FakeServiceCall({"user_id": "user-1", "role_ids": []}))

    assert store.config["membership"]["by_user"] == {}
    assert store.save_calls == 2


@pytest.mark.asyncio
async def test_set_membership_service_recompile_failure_fails_safe_to_monitor(
    monkeypatch: pytest.MonkeyPatch,
    _status_text: None,
) -> None:
    """A saved edit reports the enforce outcome without writing native auth."""
    store = MembershipStore("enforce")
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": data}
    _patch_admin_service_registration(monkeypatch)

    async def read(_self: Any) -> Any:
        return controller.NativeState(
            {}, (UserView("user-1", frozenset({"system-users"}), True, False, False),)
        )

    monkeypatch.setattr(NativeWriter, "read", read)

    async def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("private details")

    monkeypatch.setattr(controller, "compute_enforce_plan", fail)

    async def fail_write(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("native auth must not be written")

    monkeypatch.setattr(NativeWriter, "execute", fail_write)
    tessera_init._register_membership_service(hass)
    with pytest.raises(HomeAssistantError, match="unexpected_error") as error:
        await hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)](
            FakeServiceCall({"user_id": "user-1", "role_ids": ["viewer"]})
        )
    assert error.value.translation_key == "saved_not_applied"
    assert store.config["mode"] == "enforce"
    assert data["status"]["effective"] == "unknown"
    assert store.state == default_state_data()
    assert store.config["membership"]["by_user"] == {"user-1": ["viewer"]}
    assert data["status"]["reason"] == "unexpected_error"
    assert data["status"]["retry_at"] is not None
    await data["controller"].shutdown()


@pytest.mark.asyncio
async def test_set_membership_service_blocked_enforce_plan_avoids_native_write(
    monkeypatch: pytest.MonkeyPatch,
    _status_text: None,
) -> None:
    """A saved edit reports the enforce outcome without writing native auth."""
    store = MembershipStore("enforce")
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": data}
    _patch_admin_service_registration(monkeypatch)

    async def read(_self: Any) -> Any:
        return controller.NativeState(
            {}, (UserView("user-1", frozenset({"system-users"}), True, False, False),)
        )

    monkeypatch.setattr(NativeWriter, "read", read)
    _block_plan(monkeypatch)

    async def preview(self: Any) -> None:
        self._data["preview"] = {"mode": "monitor"}

    monkeypatch.setattr(controller.ModeController, "_preview", preview)

    async def fail_write(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("native auth must not be written")

    monkeypatch.setattr(NativeWriter, "execute", fail_write)
    tessera_init._register_membership_service(hass)
    with pytest.raises(HomeAssistantError, match="blocked:d9") as error:
        await hass.services.handlers[(DOMAIN, SERVICE_SET_MEMBERSHIP)](
            FakeServiceCall({"user_id": "user-1", "role_ids": ["viewer"]})
        )
    assert error.value.translation_key == "saved_not_applied"
    assert store.config["mode"] == "monitor"
    assert data["status"]["effective"] == "monitor"
    assert store.state == default_state_data()
    assert store.config["membership"]["by_user"] == {"user-1": ["viewer"]}
    assert data["preview"] == {"mode": "monitor"}


@pytest.mark.asyncio
async def test_set_floor_grant_service_is_admin_only_and_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The floor grant writer is admin-only and recompiles after policy save."""
    hass = FakeHass()
    admin_services = _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch, ("eg",))
    store = FloorGrantStore(roles=("viewer", "operator"))
    entry_data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": entry_data}
    compile_calls: list[str] = []

    async def fake_compile(
        _hass: Any, entry_id: str, _entry_data: dict[str, Any]
    ) -> controller.EntryStatus:
        compile_calls.append(entry_id)
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_floor_grant_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_FLOOR_GRANT)]

    with pytest.raises(Unauthorized):
        await handler(
            FakeServiceCall(
                {
                    "floor_id": "eg",
                    "role_id": "viewer",
                    "read": True,
                    "control": False,
                },
                is_admin=False,
            )
        )
    await handler(
        FakeServiceCall(
            {
                "floor_id": "eg",
                "role_id": "operator",
                "read": False,
                "control": True,
            }
        )
    )

    assert admin_services == [(DOMAIN, SERVICE_SET_FLOOR_GRANT)]
    assert hass.data[DOMAIN][DATA_FLOOR_GRANT_SERVICE_REGISTERED] is True
    assert store.policy["floor_grants"] == {
        "eg": {"operator": {"read": True, "control": True}}
    }
    assert store.save_policy_calls == 1
    assert compile_calls == ["entry-1"]


@pytest.mark.asyncio
async def test_set_label_grant_service_is_admin_only_and_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The label grant writer is admin-only and recompiles after policy save."""
    hass = FakeHass()
    admin_services = _patch_admin_service_registration(monkeypatch)
    _patch_label_registry(monkeypatch, ("cozy",))
    store = FloorGrantStore(roles=("viewer", "operator"))
    entry_data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": entry_data}
    compile_calls: list[str] = []

    async def fake_compile(
        _hass: Any, entry_id: str, _entry_data: dict[str, Any]
    ) -> controller.EntryStatus:
        compile_calls.append(entry_id)
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_label_grant_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_LABEL_GRANT)]

    with pytest.raises(Unauthorized):
        await handler(
            FakeServiceCall(
                {
                    "label_id": "cozy",
                    "role_id": "viewer",
                    "read": True,
                    "control": False,
                },
                is_admin=False,
            )
        )
    await handler(
        FakeServiceCall(
            {
                "label_id": "cozy",
                "role_id": "operator",
                "read": False,
                "control": True,
            }
        )
    )

    assert admin_services == [(DOMAIN, SERVICE_SET_LABEL_GRANT)]
    assert hass.data[DOMAIN][DATA_LABEL_GRANT_SERVICE_REGISTERED] is True
    assert store.policy["label_grants"] == {
        "cozy": {"operator": {"read": True, "control": True}}
    }
    assert store.save_policy_calls == 1
    assert compile_calls == ["entry-1"]


@pytest.mark.asyncio
async def test_set_mode_service_is_admin_only_and_routes_through_guarded_path(
    isolated_hass: HomeAssistant,
) -> None:
    """The real admin service alone can request and confirm a mode change."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, mode="monitor")
    tessera_init._register_set_mode_service(hass)
    from homeassistant.core import Context

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_MODE,
            {"mode": "enforce"},
            blocking=True,
            context=Context(user_id=user.id),
        )
    assert (await store.async_load_config())["mode"] == "monitor"
    await hass.services.async_call(
        DOMAIN, SERVICE_SET_MODE, {"mode": "enforce"}, blocking=True
    )
    assert data["status"]["effective"] == "enforced"
    assert _groups(user) == ["tessera:__default__"]
    await hass.services.async_call(
        DOMAIN, SERVICE_SET_MODE, {"mode": "monitor"}, blocking=True
    )
    assert (await store.async_load_config())["mode"] == "monitor"
    assert data["status"]["effective"] == "monitor"
    assert _groups(user) == ["system-users"]


def test_set_mode_service_schema_restricts_to_known_modes() -> None:
    """The set_mode schema accepts only off/monitor/enforce."""
    for mode in ("off", "monitor", "enforce"):
        assert tessera_init.SERVICE_SET_MODE_SCHEMA({"mode": mode}) == {"mode": mode}
    with pytest.raises(vol.Invalid):
        tessera_init.SERVICE_SET_MODE_SCHEMA({"mode": "bogus"})


@pytest.mark.asyncio
async def test_set_floor_grant_service_unknown_floor_fails_closed_without_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown HA floor ids are rejected before policy writes or recompiles."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch, ())
    store = FloorGrantStore()
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run for unknown floor")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_floor_grant_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_FLOOR_GRANT)]

    with pytest.raises(HomeAssistantError, match="unknown floor"):
        await handler(
            FakeServiceCall(
                {
                    "floor_id": "missing",
                    "role_id": "viewer",
                    "read": True,
                    "control": False,
                }
            )
        )

    assert store.save_policy_calls == 0
    assert store.policy["floor_grants"] == {}


@pytest.mark.asyncio
async def test_set_label_grant_service_unknown_label_fails_closed_without_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown HA label ids are rejected before policy writes or recompiles."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    _patch_label_registry(monkeypatch, ())
    store = FloorGrantStore()
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run for unknown label")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_label_grant_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_LABEL_GRANT)]

    with pytest.raises(HomeAssistantError, match="unknown label"):
        await handler(
            FakeServiceCall(
                {
                    "label_id": "missing",
                    "role_id": "viewer",
                    "read": True,
                    "control": False,
                }
            )
        )

    assert store.save_policy_calls == 0
    assert store.policy["label_grants"] == {}


@pytest.mark.asyncio
async def test_set_floor_grant_service_unknown_role_preflights_all_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Role validation happens for every entry before any entry is saved."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch, ("eg",))
    valid_store = FloorGrantStore(roles=("viewer",))
    invalid_store = FloorGrantStore(roles=("operator",))
    hass.data[DOMAIN] = {
        "entry-1": {"store": valid_store},
        "entry-2": {"store": invalid_store},
    }

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run after preflight failure")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_floor_grant_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_FLOOR_GRANT)]

    with pytest.raises(TesseraSchemaError):
        await handler(
            FakeServiceCall(
                {
                    "floor_id": "eg",
                    "role_id": "viewer",
                    "read": True,
                    "control": False,
                }
            )
        )

    assert valid_store.save_policy_calls == 0
    assert invalid_store.save_policy_calls == 0
    assert valid_store.policy["floor_grants"] == {}
    assert invalid_store.policy["floor_grants"] == {}


@pytest.mark.asyncio
async def test_set_floor_grant_service_false_false_removes_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """False/false removes the floor grant and tolerates repeated calls."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch, ("eg",))
    store = FloorGrantStore()
    store.policy["floor_grants"] = {"eg": {"viewer": {"read": True}}}
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fake_compile(*_args: Any, **_kwargs: Any) -> controller.EntryStatus:
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_floor_grant_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_SET_FLOOR_GRANT)]

    removal_call = FakeServiceCall(
        {"floor_id": "eg", "role_id": "viewer", "read": False, "control": False}
    )
    await handler(removal_call)
    await handler(removal_call)

    assert store.policy["floor_grants"] == {}
    assert store.save_policy_calls == 2


@pytest.mark.asyncio
async def test_set_floor_grant_service_recompile_failure_fails_safe_to_monitor(
    monkeypatch: pytest.MonkeyPatch,
    _status_text: None,
) -> None:
    """A saved edit reports the enforce outcome without writing native auth."""
    store = FloorGrantStore("enforce")
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": data}
    _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch)

    async def read(_self: Any) -> Any:
        return controller.NativeState(
            {}, (UserView("user-1", frozenset({"system-users"}), True, False, False),)
        )

    monkeypatch.setattr(NativeWriter, "read", read)

    async def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("private details")

    monkeypatch.setattr(controller, "compute_enforce_plan", fail)

    async def fail_write(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("native auth must not be written")

    monkeypatch.setattr(NativeWriter, "execute", fail_write)
    tessera_init._register_floor_grant_service(hass)
    with pytest.raises(HomeAssistantError, match="unexpected_error") as error:
        await hass.services.handlers[(DOMAIN, SERVICE_SET_FLOOR_GRANT)](
            FakeServiceCall(
                {"floor_id": "eg", "role_id": "viewer", "read": True, "control": False}
            )
        )
    assert error.value.translation_key == "saved_not_applied"
    assert store.config["mode"] == "enforce"
    assert data["status"]["effective"] == "unknown"
    assert store.state == default_state_data()
    assert store.policy["floor_grants"] == {"eg": {"viewer": {"read": True}}}
    assert data["status"]["reason"] == "unexpected_error"
    assert data["status"]["retry_at"] is not None
    await data["controller"].shutdown()


@pytest.mark.asyncio
async def test_set_floor_grant_service_blocked_enforce_plan_avoids_native_write(
    monkeypatch: pytest.MonkeyPatch,
    _status_text: None,
) -> None:
    """A saved edit reports the enforce outcome without writing native auth."""
    store = FloorGrantStore("enforce")
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    data: dict[str, Any] = {"store": store}
    hass.data[DOMAIN] = {"entry-1": data}
    _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch)

    async def read(_self: Any) -> Any:
        return controller.NativeState(
            {}, (UserView("user-1", frozenset({"system-users"}), True, False, False),)
        )

    monkeypatch.setattr(NativeWriter, "read", read)
    _block_plan(monkeypatch)

    async def preview(self: Any) -> None:
        self._data["preview"] = {"mode": "monitor"}

    monkeypatch.setattr(controller.ModeController, "_preview", preview)

    async def fail_write(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("native auth must not be written")

    monkeypatch.setattr(NativeWriter, "execute", fail_write)
    tessera_init._register_floor_grant_service(hass)
    with pytest.raises(HomeAssistantError, match="blocked:d9") as error:
        await hass.services.handlers[(DOMAIN, SERVICE_SET_FLOOR_GRANT)](
            FakeServiceCall(
                {"floor_id": "eg", "role_id": "viewer", "read": True, "control": False}
            )
        )
    assert error.value.translation_key == "saved_not_applied"
    assert store.config["mode"] == "monitor"
    assert data["status"]["effective"] == "monitor"
    assert store.state == default_state_data()
    assert store.policy["floor_grants"] == {"eg": {"viewer": {"read": True}}}
    assert data["preview"] == {"mode": "monitor"}


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True])
async def test_enforce_apply_failure_rolls_back_and_clears_journal(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """A real partial apply restores the appropriate confirmed baseline."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=live)
    await _late_plan(hass, store, user)
    execute = NativeWriter.execute
    failed = False

    async def fail_after_bind(writer: NativeWriter, step: Any, **kwargs: Any) -> None:
        nonlocal failed
        await execute(writer, step, **kwargs)
        if isinstance(step, Bind) and step.user_id == user.id and not failed:
            failed = True
            raise RuntimeError("write interrupted after native effect")

    monkeypatch.setattr(NativeWriter, "execute", fail_after_bind)
    status = await _run_entry(hass, data)
    assert failed
    assert (await store.async_load_runtime())["journal"] is None
    state = await store.async_load_state()
    assert state["apply_in_progress"] is False
    if live:
        assert status["effective"] == "stale"
        assert (await store.async_load_config())["mode"] == "enforce"
        assert state["pre_install_snapshot"] is not None
        assert _groups(user) == ["tessera:__default__"]
        assert not user.permissions.check_entity("light.fixture", "read")
    else:
        assert status["effective"] == "monitor"
        assert (await store.async_load_config())["mode"] == "monitor"
        assert state["pre_install_snapshot"] is None
        assert _groups(user) == ["system-users"]
    await data["controller"].shutdown()


@pytest.mark.asyncio
async def test_enforce_apply_failure_rollback_failure_leaves_journal_open(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply and rollback write failures retain the journal for a retry."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass)
    await _late_plan(hass, store, user)
    execute = NativeWriter.execute

    async def fail(writer: NativeWriter, step: Any, **kwargs: Any) -> None:
        if isinstance(step, RemoveGroup):
            raise RuntimeError("rollback refused")
        await execute(writer, step, **kwargs)
        if isinstance(step, Bind) and step.user_id == user.id:
            raise RuntimeError("apply stopped after binding")

    monkeypatch.setattr(NativeWriter, "execute", fail)
    status = await _run_entry(hass, data)
    assert status["effective"] == "unknown"
    assert status["retry_at"]
    assert (await store.async_load_config())["mode"] == "enforce"
    assert (await store.async_load_runtime())["journal"]["kind"] == "apply"
    assert (await store.async_load_state())["apply_in_progress"] is False
    assert _issue(hass, controller.REPAIR_RUNTIME) is not None
    monkeypatch.setattr(NativeWriter, "execute", execute)
    assert (await _run_entry(hass, data, trigger="retry"))["effective"] == "monitor"
    assert _groups(user) == ["system-users"]
    assert (await store.async_load_runtime())["journal"] is None


async def _make_legacy_journal(
    hass: HomeAssistant, store: TesseraStore, user: Any
) -> None:
    """Seed the on-disk recovery state produced by an older Tessera."""
    await store.async_mark_apply_in_progress(
        AuthRecoverySnapshot((UserGroupSnapshot(user.id, ("system-users",)),))
    )
    writer = NativeWriter(hass)
    await writer.execute(SetPolicy("tessera:viewer", {"entities": {"entity_ids": {}}}))
    await hass.auth.async_update_user(user, group_ids=["tessera:viewer"])
    assert await writer.flush_confirmed()


@pytest.mark.asyncio
async def test_startup_open_journal_restores_and_clears_before_compile(
    isolated_hass: HomeAssistant,
) -> None:
    """A v0.9.6 journal restores and clears before monitor previews."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, mode="monitor")
    await _make_legacy_journal(hass, store, user)
    assert (await _run_entry(hass, data, trigger="startup"))["effective"] == "monitor"
    assert _groups(user) == ["system-users"]
    assert "preview" in data
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_runtime())["journal"] is None


@pytest.mark.asyncio
async def test_startup_recovery_failure_skips_enforce_attempt(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed legacy restore keeps its intent and skips fresh apply."""
    hass = isolated_hass
    store, user, _ = await _native_entry(hass)
    await _make_legacy_journal(hass, store, user)

    async def fail_restore(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("blocked recovery write")

    async def fail_compute(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("startup recovery failure must skip enforce")

    monkeypatch.setattr(controller.RecoveryWriter, "bind", fail_restore)
    monkeypatch.setattr(controller, "compute_enforce_plan", fail_compute)
    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1"))
    data = hass.data[DOMAIN]["entry-1"]
    assert (await store.async_load_config())["mode"] == "enforce"
    assert data["status"]["effective"] == "restore_pending"
    assert (await store.async_load_runtime())["journal"]["origin"] == "legacy"
    assert (await store.async_load_state())["apply_in_progress"] is True
    assert _issue(hass, controller.REPAIR_RESTORE_FAIL_SAFE)
    await data["controller"].shutdown()


@pytest.mark.asyncio
async def test_mode_switch_from_enforce_to_off_restores_pre_install_snapshot(
    isolated_hass: HomeAssistant,
) -> None:
    """Explicit off restores the pre-install snapshot and clears recovery data."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=True)
    assert (await _set_entry_mode(hass, data, "off"))["effective"] == "off"
    assert (await store.async_load_config())["mode"] == "off"
    assert _groups(user) == ["system-users"]
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_runtime())["journal"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("config_mode", ["off", "monitor"])
async def test_switch_after_fail_safe_restores_only_on_off(
    isolated_hass: HomeAssistant, config_mode: str
) -> None:
    """A stored non-enforce mode keeps live bindings until an explicit restore."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=True)
    assert await store.async_set_mode_confirmed(config_mode)
    assert (await _run_entry(hass, data, trigger="startup"))[
        "effective"
    ] == "legacy_live"
    assert _groups(user) == ["tessera:__default__"]
    assert (await store.async_load_state())["pre_install_snapshot"] is not None
    if config_mode == "monitor":
        assert "preview" in data
    assert (await _set_entry_mode(hass, data, config_mode))["effective"] == config_mode
    assert _groups(user) == ["system-users"]
    assert await store.async_load_state() == default_state_data()


@pytest.mark.asyncio
async def test_off_drops_a_stale_snapshot_without_restoring(
    isolated_hass: HomeAssistant,
) -> None:
    """Explicit off clears an old snapshot without replaying detached admin rights."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, mode="off")
    await store.async_set_pre_install_snapshot(
        AuthRecoverySnapshot((UserGroupSnapshot(user.id, ("system-admin",)),))
    )
    assert (await _run_entry(hass, data, trigger="startup"))["effective"] == "off"
    assert _groups(user) == ["system-users"]
    assert (await _set_entry_mode(hass, data, "off"))["effective"] == "off"
    assert _groups(user) == ["system-users"]
    assert await store.async_load_state() == default_state_data()


@pytest.mark.asyncio
async def test_unload_live_enforce_entry_restores_pre_install(
    isolated_hass: HomeAssistant,
) -> None:
    """Disabling a live entry restores pre-install access before unloading."""
    hass = isolated_hass
    store, user, _ = await _native_entry(hass, live=True)
    assert await tessera_init.async_unload_entry(
        hass, FakeEntry("entry-1", disabled_by="user")
    )
    assert _groups(user) == ["system-users"]
    assert await store.async_load_state() == default_state_data()
    assert (await store.async_load_config())["mode"] == "monitor"
    assert "entry-1" not in hass.data[DOMAIN]


@pytest.mark.asyncio
async def test_unload_live_enforce_restore_failure_fails_safe_to_monitor(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disabled entry reports failed restore and keeps the open intent."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=True)

    async def fail(*_args: Any) -> None:
        raise RuntimeError("restore interrupted")

    monkeypatch.setattr(controller.RecoveryWriter, "bind", fail)
    with pytest.raises(HomeAssistantError, match="write_failed") as error:
        await tessera_init.async_unload_entry(
            hass, FakeEntry("entry-1", disabled_by="user")
        )
    assert error.value.translation_key == "mode_not_reached"
    assert data["status"]["effective"] == "restore_pending"
    assert _groups(user) == ["tessera:__default__"]
    journal = (await store.async_load_runtime())["journal"]
    assert journal["kind"] == "restore" and journal["requested_mode"] == "monitor"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "lifecycle_restore")
    assert issue is not None and issue.is_persistent
    await data["controller"].shutdown()


@pytest.mark.asyncio
async def test_mode_switch_restore_failure_fails_safe_to_monitor(
    isolated_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted restore leaves off requested and a pending journal."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=True)
    bind = controller.RecoveryWriter.bind

    async def fail(*_args: Any) -> None:
        raise RuntimeError("restore interrupted")

    monkeypatch.setattr(controller.RecoveryWriter, "bind", fail)
    status = await _set_entry_mode(hass, data, "off")
    assert status["desired_mode"] == "off"
    assert status["effective"] == "restore_pending"
    assert _groups(user) == ["tessera:__default__"]
    assert (await store.async_load_runtime())["journal"]["kind"] == "restore"
    assert _issue(hass, controller.REPAIR_RESTORE_FAIL_SAFE)
    monkeypatch.setattr(controller.RecoveryWriter, "bind", bind)
    assert (await _run_entry(hass, data, trigger="retry"))["effective"] == "off"
    assert _groups(user) == ["system-users"]
    assert (await store.async_load_runtime())["journal"] is None


@pytest.mark.asyncio
async def test_second_enforce_run_reuses_pre_install_snapshot(
    isolated_hass: HomeAssistant,
) -> None:
    """A repeated enforce keeps the original restore basis of a bound user."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=True)
    original = await store.async_load_state()
    await _late_plan(hass, store, user)
    assert (await _run_entry(hass, data))["effective"] == "enforced"
    assert await store.async_load_state() == original
    assert _groups(user) == ["tessera:viewer"]


@pytest.mark.asyncio
async def test_enforce_captures_users_created_since_the_snapshot(
    isolated_hass: HomeAssistant,
) -> None:
    """An account added during enforce returns to its initial native groups."""
    hass = isolated_hass
    store, user, data = await _native_entry(hass, live=True)
    before = (await store.async_load_state())["pre_install_snapshot"]["users"]
    late = await hass.auth.async_create_user("late", group_ids=["system-users"])
    assert (await _run_entry(hass, data, trigger="auto"))["effective"] == "enforced"
    assert _groups(late) == ["tessera:__default__"]
    after = (await store.async_load_state())["pre_install_snapshot"]["users"]
    assert after == [*before, {"user_id": late.id, "group_ids": ["system-users"]}]
    assert (await _set_entry_mode(hass, data, "off"))["effective"] == "off"
    assert _groups(user) == _groups(late) == ["system-users"]


@pytest.mark.asyncio
async def test_enforce_exception_during_setup_fails_safe_without_bubbling(
    isolated_hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected startup failures report unknown and keep live bindings."""
    hass = isolated_hass
    store, user, _ = await _native_entry(hass, live=True)

    async def fail_compute(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("private-ish native payload")

    monkeypatch.setattr(controller, "compute_enforce_plan", fail_compute)
    assert await tessera_init.async_setup_entry(hass, FakeEntry("entry-1"))
    assert (await store.async_load_config())["mode"] == "enforce"
    assert _groups(user) == ["tessera:__default__"]
    assert hass.data[DOMAIN]["entry-1"]["status"]["effective"] == "unknown"
    assert hass.data[DOMAIN]["entry-1"]["status"]["retry_at"] is not None
    assert _issue(hass, controller.REPAIR_RUNTIME)
    assert "private-ish native payload" not in caplog.text
    await tessera_init.async_unload_entry(hass, FakeEntry("entry-1"))


@pytest.mark.asyncio
async def test_panel_registers_admin_only_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The matrix panel registers admin-only (require_admin) and only once."""
    hass = PanelHass()
    panel_calls: list[dict[str, Any]] = []

    async def fake_register_panel(_hass: Any, **kwargs: Any) -> None:
        panel_calls.append(kwargs)

    class _FakeIntegration:
        version = "9.9.9"

    async def _fake_get_integration(_hass: Any, _domain: str) -> _FakeIntegration:
        return _FakeIntegration()

    monkeypatch.setattr(tessera_init, "async_register_panel", fake_register_panel)
    monkeypatch.setattr(tessera_init, "async_get_integration", _fake_get_integration)
    monkeypatch.setattr(tessera_init, "StaticPathConfig", lambda *args: args)

    await tessera_init._async_register_matrix_panel(hass)

    assert len(panel_calls) == 1
    assert panel_calls[0]["require_admin"] is True
    # Must NOT register as the domain config panel: that shadows the options flow
    # so "Configure" opens the matrix instead of the mode/roles settings (bug #26).
    assert "config_panel_domain" not in panel_calls[0]
    assert panel_calls[0]["frontend_url_path"] == tessera_init.PANEL_URL_PATH
    assert panel_calls[0]["webcomponent_name"] == tessera_init.PANEL_WEBCOMPONENT
    assert panel_calls[0]["module_url"] == f"{tessera_init.PANEL_STATIC_URL}?v=9.9.9"
    assert len(hass.http.static_paths) == 1
    assert hass.data[DOMAIN][tessera_init.DATA_PANEL_REGISTERED] is True

    await tessera_init._async_register_matrix_panel(hass)
    assert len(panel_calls) == 1


@pytest.mark.asyncio
async def test_import_service_is_admin_only_and_provisions_full_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Import is admin-only, provisions every dimension at once, and recompiles."""
    hass = FakeHass()
    admin_services = _patch_admin_service_registration(monkeypatch)
    store = ImportStore(mode="monitor")
    hass.data[DOMAIN] = {"entry-1": {"store": store}}
    compile_calls: list[str] = []

    async def fake_compile(
        _hass: Any, entry_id: str, _entry_data: dict[str, Any]
    ) -> controller.EntryStatus:
        compile_calls.append(entry_id)
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fake_compile)
    tessera_init._register_import_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_IMPORT)]

    model = {
        "roles": {"ug_nutzer": {"name": "UG"}, "og_nutzer": {"name": "OG"}},
        "memberships": {"user-1": ["ug_nutzer"]},
        "area_grants": {"ug_zimmer": {"ug_nutzer": {"read": True, "control": True}}},
        "floor_grants": {"og": {"og_nutzer": {"read": True, "control": True}}},
    }

    with pytest.raises(Unauthorized):
        await handler(FakeServiceCall(model, is_admin=False))
    await handler(FakeServiceCall(model))

    assert admin_services == [(DOMAIN, SERVICE_IMPORT)]
    assert set(store.config["roles"]) == {"ug_nutzer", "og_nutzer"}
    assert store.config["membership"]["by_user"] == {"user-1": ["ug_nutzer"]}
    assert store.policy["floor_grants"] == {
        "og": {"og_nutzer": {"read": True, "control": True}}
    }
    assert store.policy["area_grants"] == {
        "ug_zimmer": {"ug_nutzer": {"read": True, "control": True}}
    }
    assert store.config["mode"] == "monitor"  # import never touches mode
    assert store.save_config_calls == 1  # only the admin call wrote
    assert store.save_policy_calls == 1
    assert compile_calls == ["entry-1"]


@pytest.mark.asyncio
async def test_import_service_provisions_label_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Import provisions the label-grant dimension declaratively."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = ImportStore(mode="monitor", roles=("guest",))
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def _noop(*_args: Any, **_kwargs: Any) -> controller.EntryStatus:
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", _noop)
    tessera_init._register_import_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_IMPORT)]

    await handler(
        FakeServiceCall(
            {"label_grants": {"cozy": {"guest": {"read": True, "control": True}}}}
        )
    )

    assert store.policy["label_grants"] == {
        "cozy": {"guest": {"read": True, "control": True}}
    }


@pytest.mark.asyncio
async def test_import_service_replaces_provided_and_preserves_operational(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provided dimension is replaced; omitted + operational fields survive."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    ack = {
        "version": "1.0",
        "content_hash": "a" * 64,
        "accepted_at": "2026-07-01T00:00:00",
    }
    store = ImportStore(
        mode="monitor",
        roles=("viewer",),
        by_user={"u": ["viewer"]},
        d9_acks={"some_component": ack},
        floor_grants={"old_floor": {"viewer": {"read": True}}},
    )
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def _noop(*_args: Any, **_kwargs: Any) -> controller.EntryStatus:
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", _noop)
    tessera_init._register_import_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_IMPORT)]

    await handler(
        FakeServiceCall(
            {"floor_grants": {"new_floor": {"viewer": {"read": True, "control": True}}}}
        )
    )

    # provided dimension replaced
    assert store.policy["floor_grants"] == {
        "new_floor": {"viewer": {"read": True, "control": True}}
    }
    # omitted dimensions preserved
    assert set(store.config["roles"]) == {"viewer"}
    assert store.config["membership"]["by_user"] == {"u": ["viewer"]}
    assert store.policy["area_grants"] == {}
    # operational fields preserved (never touched by import)
    assert store.config["mode"] == "monitor"
    assert store.config["d9_acks"]["some_component"]["version"] == "1.0"


@pytest.mark.asyncio
async def test_import_service_fails_closed_on_unknown_role_without_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant referencing an unknown role raises before any store write."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = ImportStore(roles=("viewer",))
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run on a rejected import")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_import_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_IMPORT)]

    with pytest.raises(TesseraSchemaError, match="unknown role"):
        await handler(
            FakeServiceCall({"area_grants": {"a1": {"ghost": {"read": True}}}})
        )

    assert store.save_config_calls == 0
    assert store.save_policy_calls == 0


@pytest.mark.asyncio
async def test_import_service_fails_closed_on_malformed_leaf_without_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed grant leaf is rejected by schema validation before any write."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = ImportStore(roles=("viewer",))
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def fail_compile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("compile must not run on a rejected import")

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", fail_compile)
    tessera_init._register_import_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_IMPORT)]

    with pytest.raises(TesseraSchemaError):
        await handler(
            FakeServiceCall({"area_grants": {"a1": {"viewer": {"read": "yes"}}}})
        )

    assert store.save_config_calls == 0
    assert store.save_policy_calls == 0


@pytest.mark.asyncio
async def test_import_service_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-importing the same model leaves the same final state (idempotent)."""
    hass = FakeHass()
    _patch_admin_service_registration(monkeypatch)
    store = ImportStore(mode="monitor")
    hass.data[DOMAIN] = {"entry-1": {"store": store}}

    async def _noop(*_args: Any, **_kwargs: Any) -> controller.EntryStatus:
        return _applied_status()

    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", _noop)
    tessera_init._register_import_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_IMPORT)]

    model = {
        "roles": {"r": {"name": "R"}},
        "memberships": {"u": ["r"]},
        "floor_grants": {"f": {"r": {"read": True, "control": True}}},
    }
    await handler(FakeServiceCall(model))
    first_config = deepcopy(store.config)
    first_policy = deepcopy(store.policy)
    await handler(FakeServiceCall(model))

    assert store.config == first_config
    assert store.policy == first_policy


class _PreflightCall:
    """Service-call double carrying only a context.user_id (preflight admin gate)."""

    class _Context:
        def __init__(self, user_id: str | None) -> None:
            self.user_id = user_id

    def __init__(self, user_id: str | None) -> None:
        self.context = _PreflightCall._Context(user_id)
        self.data: dict[str, Any] = {}


@pytest.mark.parametrize(
    ("by_group", "inactive_count"),
    [
        ({}, 0),
        ({"idp:residents": ["ug_nutzer", "og_nutzer"], "idp:guests": ["ug_nutzer"]}, 2),
    ],
)
def test_preflight_response_redacts_and_aggregates(
    by_group: dict[str, list[str]], inactive_count: int
) -> None:
    """The preflight report aggregates D9 + lint + verdict and redacts PII/hashes."""
    config = default_config_data()
    config["mode"] = "monitor"
    config["roles"] = {"ug_nutzer": {"name": "UG"}, "og_nutzer": {"name": "OG"}}
    config["membership"]["by_user"] = {"u1": ["ug_nutzer"]}
    config["membership"]["by_group"] = by_group
    policy = default_policy_data()
    policy["floor_grants"] = {"og": {"og_nutzer": {"read": True, "control": True}}}
    policy["area_grants"] = {"a1": {"ug_nutzer": {"read": True, "control": True}}}
    policy["label_grants"] = {"cozy": {"og_nutzer": {"read": True}}}
    compiled = {
        "ug_nutzer": {"entities": {"entity_ids": {"light.a": {"read": True}}}},
        "og_nutzer": {
            "entities": {"entity_ids": {"light.b": {"read": True}, "light.c": {}}}
        },
    }
    plan = {"blocked": True, "block_reason": "d9", "block_detail": ["hacs"]}
    d9 = {
        "enforce_blocked": True,
        "blocking": ["hacs"],
        "by_component": {
            "hacs": {
                "verdict": "unknown",
                "version": "1.0",
                "reason": "auth surface",
                "source": "surface_veto",
                "content_hash": "SECRET_CONTENT_HASH",
            },
            "foo": {
                "verdict": "allow",
                "version": None,
                "reason": "no surface",
                "source": "default",
                "content_hash": None,
            },
        },
    }
    lint = {
        "conflicts_total": 1,
        "blocking_conflicts": False,
        "users": {
            "user-abcdef1234": {
                "roles": ["ug_nutzer"],
                "conflicts": [
                    {
                        "user_id": "user-abcdef1234",
                        "entity_id": "light.x",
                        "exposing_roles": ["r1"],
                        "restricting_roles": ["r2"],
                        "level": "control",
                        "severity": "error",
                    }
                ],
            }
        },
    }

    resp = tessera_init._preflight_response(config, policy, compiled, plan, d9, lint)

    assert resp["mode"] == "monitor"
    assert resp["inactive_group_mappings"] == inactive_count
    assert resp["would_enforce_succeed"] is False
    assert resp["blocked_reason"] == "d9"
    assert resp["blocked_detail"] == ["hacs"]
    assert resp["d9"]["enforce_blocked"] is True
    assert resp["d9"]["blocking"] == ["hacs"]
    assert set(resp["d9"]["components"]) == {"hacs", "foo"}
    assert resp["d9"]["components"]["hacs"]["verdict"] == "unknown"
    assert "content_hash" not in resp["d9"]["components"]["hacs"]  # redacted
    assert resp["lint"]["conflicts_total"] == 1
    assert resp["lint"]["conflicts"][0]["user"] == "user-abc"  # truncated, no full id
    assert resp["lint"]["conflicts"][0]["entity_id"] == "light.x"
    assert set(resp["model"]["roles"]) == {"ug_nutzer", "og_nutzer"}
    assert resp["model"]["members"] == 1
    assert resp["model"]["floor_grants"] == 1
    assert resp["model"]["area_grants"] == 1
    assert resp["model"]["label_grants"] == 1
    assert resp["model"]["compiled_entities_per_role"] == {
        "ug_nutzer": 1,
        "og_nutzer": 2,
    }


@pytest.mark.asyncio
async def test_preflight_service_registers_and_is_idempotent() -> None:
    """Preflight registers a handler once and marks the sentinel."""
    hass = FakeHass()
    tessera_init._register_preflight_service(hass)
    assert (DOMAIN, SERVICE_PREFLIGHT) in hass.services.handlers
    assert hass.data[DOMAIN][DATA_PREFLIGHT_SERVICE_REGISTERED] is True
    tessera_init._register_preflight_service(hass)  # idempotent, no raise


@pytest.mark.asyncio
async def test_preflight_service_rejects_non_admin_and_unknown_user() -> None:
    """The read-only preflight diagnostic is admin-only (fail-closed before reads)."""
    hass = AuthHass(
        [
            FakeUser(id="admin-1", group_ids=["system-admin"], is_admin=True),
            FakeUser(id="reg-1", group_ids=["system-users"], is_admin=False),
        ]
    )
    tessera_init._register_preflight_service(hass)
    handler = hass.services.handlers[(DOMAIN, SERVICE_PREFLIGHT)]

    with pytest.raises(Unauthorized):
        await handler(_PreflightCall("reg-1"))
    with pytest.raises(UnknownUser):
        await handler(_PreflightCall("ghost"))


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [True, False], ids=["applied", "unapplied"])
@pytest.mark.parametrize(
    ("service", "payload"),
    [
        (SERVICE_SET_MODE, {"mode": "enforce"}),
        (SERVICE_RECOMPILE, {}),
        (SERVICE_ACK_COMPONENT, {"domain": "example"}),
        (SERVICE_REVOKE_COMPONENT_ACK, {"domain": "example"}),
        (SERVICE_SET_MEMBERSHIP, {"user_id": "user-1", "role_ids": ["viewer"]}),
        (
            SERVICE_SET_FLOOR_GRANT,
            {"floor_id": "eg", "role_id": "viewer", "read": True, "control": False},
        ),
        (
            SERVICE_SET_LABEL_GRANT,
            {"label_id": "cozy", "role_id": "viewer", "read": True, "control": False},
        ),
        (SERVICE_IMPORT, {"roles": {"imported": {"name": "Imported"}}}),
        (SERVICE_CLEAR_SUSPENDED_GRANTS, {}),
    ],
)
async def test_write_service_reports_outcome_after_all_entries(
    monkeypatch: pytest.MonkeyPatch,
    _status_text: None,
    service: str,
    payload: dict[str, Any],
    applied: bool,
) -> None:
    """A first-entry failure is translated after both entries were processed."""
    hass = AuthHass([FakeUser("user-1", ["system-users"])])
    _patch_admin_service_registration(monkeypatch)
    _patch_floor_registry(monkeypatch)
    _patch_label_registry(monkeypatch)
    ack = {
        "version": "1.0",
        "content_hash": "a" * 64,
        "accepted_at": "2026-07-01T00:00:00Z",
    }
    stores = [
        ImportStore("enforce", roles=("viewer",), d9_acks={"example": ack})
        for _ in range(2)
    ]
    if service == SERVICE_CLEAR_SUSPENDED_GRANTS:
        for store in stores:
            store.policy["area_grants"] = {"absent": {"viewer": {"read": True}}}
            store.policy["staging"]["targets"] = {"area": {"absent": "missing"}}
    hass.data[DOMAIN] = {
        f"entry-{index}": {"store": store} for index, store in enumerate(stores)
    }
    calls: list[str] = []

    async def compile_status(
        _hass: Any, entry_id: str, data: dict[str, Any]
    ) -> controller.EntryStatus:
        calls.append(entry_id)
        store = data["store"]
        if service == SERVICE_ACK_COMPONENT:
            assert store.config["d9_acks"]["example"]["content_hash"] == "b" * 64
        elif service == SERVICE_REVOKE_COMPONENT_ACK:
            assert store.config["d9_acks"] == {}
        elif service == SERVICE_SET_MEMBERSHIP:
            assert store.config["membership"]["by_user"] == {"user-1": ["viewer"]}
        elif service == SERVICE_SET_FLOOR_GRANT:
            assert store.policy["floor_grants"] == {"eg": {"viewer": {"read": True}}}
        elif service == SERVICE_SET_LABEL_GRANT:
            assert store.policy["label_grants"] == {"cozy": {"viewer": {"read": True}}}
        elif service == SERVICE_IMPORT:
            assert store.config["roles"] == {"imported": {"name": "Imported"}}
        elif service == SERVICE_CLEAR_SUSPENDED_GRANTS:
            assert store.policy["area_grants"] == {}
        status = _applied_status("enforce")
        if not applied and entry_id == "entry-0":
            status.update(effective="stale", reason="blocked:d9")
        return status

    class ModeHandler:
        def __init__(self, entry_id: str, data: dict[str, Any]) -> None:
            self.entry_id = entry_id
            self.data = data

        async def set_mode(self, mode: str) -> controller.EntryStatus:
            assert mode == "enforce"
            return await compile_status(hass, self.entry_id, self.data)

    async def ack_target(_hass: Any, domain: str) -> dict[str, str]:
        assert domain == "example"
        return {"version": "2.0", "content_hash": "b" * 64}

    monkeypatch.setattr(tessera_init, "compute_component_ack_target", ack_target)
    monkeypatch.setattr(tessera_init, "_compile_for_mode_safely", compile_status)
    monkeypatch.setattr(
        tessera_init, "get_controller", lambda _hass, key, data: ModeHandler(key, data)
    )
    tessera_init._register_set_mode_service(hass)
    tessera_init._register_recompile_service(hass)
    tessera_init._register_ack_services(hass)
    tessera_init._register_membership_service(hass)
    tessera_init._register_floor_grant_service(hass)
    tessera_init._register_label_grant_service(hass)
    tessera_init._register_import_service(hass)
    tessera_init._register_clear_suspended_grants_service(hass)
    handler = hass.services.handlers[DOMAIN, service]

    if applied:
        await handler(FakeServiceCall(payload))
    else:
        with pytest.raises(HomeAssistantError) as error:
            await handler(FakeServiceCall(payload))
        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == (
            "mode_not_reached" if service == SERVICE_SET_MODE else "saved_not_applied"
        )
        assert error.value.translation_placeholders == {
            "effective": "(stale)",
            "reason": "(blocked:d9)",
        }
    assert calls == ["entry-0", "entry-1"]
