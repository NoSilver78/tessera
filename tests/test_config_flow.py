"""Tests for Tessera config-flow option helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from custom_components.tessera import config_flow, targets
from custom_components.tessera.config_flow import (
    TesseraConfigFlow,
    TesseraOptionsFlow,
    _compile_preview,
    add_area_grant,
    add_role,
    remove_area_grant,
    remove_floor_grant,
    remove_label_grant,
    remove_role,
    set_floor_grant,
    set_label_grant,
    set_mode,
    set_user_membership,
)
from custom_components.tessera.const import DOMAIN
from custom_components.tessera.schema import (
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
    validate_policy_data,
)
from custom_components.tessera.store import TesseraStore
from custom_components.tessera.targets import Markers
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant

MARKERS = Markers(
    {"living": "area-created"},
    {"eg": "floor-created"},
    {"cozy": "label-created"},
    {},
    frozenset(),
    True,
)


@pytest.fixture(autouse=True)
def _target_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply fixed registry identities for the fake preview registry."""
    monkeypatch.setattr(targets, "read_markers", lambda _hass: MARKERS)


class FakeStore:
    """Store double used by config-flow preview tests."""

    async def async_load_config(self) -> dict[str, Any]:
        """Load unused fake config."""
        return default_config_data()

    async def async_load_policy(self) -> dict[str, Any]:
        """Load unused fake policy."""
        return default_policy_data()


class FakeResolver:
    """Deterministic resolver double."""

    def entity_ids_for_area(self, area_id: str) -> tuple[str, ...]:
        """Resolve one fake area."""
        return ("light.sofa",) if area_id == "living" else ()


class FakeHass:
    """Minimal HA object with auth access trapped."""

    def __init__(self) -> None:
        """Initialize HA-like storage."""
        self.data: dict[str, Any] = {}

    @property
    def auth(self) -> object:
        """Fail if config-flow basics touch native auth."""
        raise AssertionError("config UI must not touch hass.auth")


@dataclass(frozen=True)
class FakeEntry:
    """Minimal config entry double for options-flow tests."""

    entry_id: str


class RecordingStore:
    """Store double that records saved config and policy for options tests."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        """Initialize preloaded stores and empty save sinks."""
        self._config = config or default_config_data()
        self._policy = policy or default_policy_data()
        self.saved_config: dict[str, Any] | None = None
        self.saved_policy: dict[str, Any] | None = None

    async def async_load_runtime(self) -> str:
        """Return no committed runtime for this store fixture."""
        return "missing"

    async def async_load_config(self) -> dict[str, Any]:
        """Return the preloaded config."""
        return self._config

    async def async_load_policy(self) -> dict[str, Any]:
        """Return the preloaded policy."""
        return self._policy

    async def async_save_config(self, config: dict[str, Any]) -> None:
        """Record a saved config."""
        self.saved_config = config

    async def async_save_config_confirmed(self, config: dict[str, Any]) -> bool:
        """Record a confirmed write to the in-memory store."""
        await self.async_save_config(config)
        return self.saved_config == config

    async def async_save_policy(self, policy: dict[str, Any]) -> None:
        """Record a saved policy."""
        self.saved_policy = policy


def _options_flow(store: RecordingStore) -> TesseraOptionsFlow:
    """Build an options flow wired to a fake hass and store double."""
    flow = TesseraOptionsFlow(FakeEntry("entry-1"))
    flow.hass = FakeHass()
    flow.handler = DOMAIN
    flow.flow_id = "test-options-flow"
    flow._store = store
    return flow


@pytest.mark.asyncio
async def test_config_flow_user_step_sets_single_instance_unique_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The initial flow stores a singleton unique id before creating the entry."""
    calls: list[str] = []
    flow = TesseraConfigFlow()

    async def fake_set_unique_id(self: TesseraConfigFlow, unique_id: str) -> None:
        """Record the requested unique id."""
        calls.append(unique_id)

    def fake_abort_if_unique_id_configured(self: TesseraConfigFlow) -> None:
        """Record the guard call."""
        calls.append("abort_guard")

    monkeypatch.setattr(TesseraConfigFlow, "async_set_unique_id", fake_set_unique_id)
    monkeypatch.setattr(
        TesseraConfigFlow,
        "_abort_if_unique_id_configured",
        fake_abort_if_unique_id_configured,
    )

    result = await flow.async_step_user({})

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["title"] == "Tessera"
    assert calls == [DOMAIN, "abort_guard"]


@pytest.mark.asyncio
async def test_config_flow_second_user_step_aborts_when_already_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second config flow aborts before it can create another fixed-store entry."""
    flow = TesseraConfigFlow()

    async def fake_set_unique_id(self: TesseraConfigFlow, unique_id: str) -> None:
        """Accept the configured singleton id."""
        assert unique_id == DOMAIN

    def fake_abort_if_unique_id_configured(self: TesseraConfigFlow) -> None:
        """Simulate Home Assistant's duplicate unique-id abort."""
        raise data_entry_flow.AbortFlow("already_configured")

    monkeypatch.setattr(TesseraConfigFlow, "async_set_unique_id", fake_set_unique_id)
    monkeypatch.setattr(
        TesseraConfigFlow,
        "_abort_if_unique_id_configured",
        fake_abort_if_unique_id_configured,
    )

    with pytest.raises(data_entry_flow.AbortFlow, match="already_configured"):
        await flow.async_step_user({})


def test_set_mode_persists_schema_valid_mode() -> None:
    """Mode changes remain schema-validated."""
    config = set_mode(default_config_data(), "monitor")

    assert config["mode"] == "monitor"


def test_add_role_and_remove_role_updates_config_and_grants() -> None:
    """Role management keeps config and policy internally consistent."""
    config = add_role(
        default_config_data(),
        "viewer",
        name="Viewer",
        description="Read-only role",
    )
    config["membership"]["by_user"] = {"user-1": ["viewer"]}
    config["membership"]["by_group"] = {"authentik:tessera-test-eg": ["viewer"]}
    policy = add_area_grant(
        config,
        default_policy_data(),
        area_id="living",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )
    policy = set_floor_grant(
        config,
        policy,
        floor_id="eg",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )

    policy["label_grants"] = {"kids": {"viewer": {"read": True, "control": False}}}

    next_config, next_policy = remove_role(config, policy, "viewer")

    # A leftover label grant made every later compile fail on an unknown role
    # (enforce fell safe to monitor) and came back if the role id was re-added.
    assert next_policy["label_grants"] == {}
    assert config["roles"]["viewer"] == {
        "name": "Viewer",
        "description": "Read-only role",
    }
    assert next_config["roles"] == {}
    assert next_config["membership"]["by_user"] == {}
    assert next_config["membership"]["by_group"] == {}
    assert next_policy["floor_grants"] == {}
    assert next_policy["area_grants"] == {}


def test_add_role_rejects_empty_role_id() -> None:
    """Role ids remain schema-validated."""
    with pytest.raises(TesseraSchemaError):
        add_role(default_config_data(), "")


def test_add_role_rejects_duplicate_role_id() -> None:
    """Adding roles does not silently replace an existing role."""
    config = add_role(default_config_data(), "viewer")

    with pytest.raises(TesseraSchemaError):
        add_role(config, "viewer")


def test_set_user_membership_sorts_dedupes_and_removes_idempotently() -> None:
    """Direct user membership writes normalize role ids and remove empty entries."""
    config = add_role(add_role(default_config_data(), "viewer"), "operator")

    next_config = set_user_membership(
        config, "user-1", ["operator", "viewer", "operator"]
    )
    removed_config = set_user_membership(next_config, "user-1", [])
    removed_again_config = set_user_membership(removed_config, "user-1", [])

    assert config["membership"]["by_user"] == {}
    assert next_config["membership"]["by_user"] == {"user-1": ["operator", "viewer"]}
    assert removed_config["membership"]["by_user"] == {}
    assert removed_again_config["membership"]["by_user"] == {}


def test_set_user_membership_rejects_unknown_role() -> None:
    """Membership writes fail closed when any role id is unknown."""
    config = add_role(default_config_data(), "viewer")

    with pytest.raises(TesseraSchemaError):
        set_user_membership(config, "user-1", ["viewer", "missing"])


def test_add_area_grant_is_schema_aware_and_never_bare_true() -> None:
    """Area grants store explicit permission leaves only."""
    config = add_role(default_config_data(), "operator")

    policy = add_area_grant(
        config,
        default_policy_data(),
        area_id="living",
        role_id="operator",
        read=False,
        control=True,
        markers=MARKERS,
    )

    leaf = policy["area_grants"]["living"]["operator"]
    assert leaf == {"read": True, "control": True}
    assert leaf is not True
    assert validate_policy_data(policy) == policy


def test_add_area_grant_rejects_unknown_role_and_empty_leaf() -> None:
    """Invalid UI inputs are rejected before persistence."""
    config = add_role(default_config_data(), "viewer")

    with pytest.raises(TesseraSchemaError):
        add_area_grant(
            config,
            default_policy_data(),
            area_id="living",
            role_id="ghost",
            read=True,
            control=False,
            markers=MARKERS,
        )

    with pytest.raises(TesseraSchemaError):
        add_area_grant(
            config,
            default_policy_data(),
            area_id="living",
            role_id="viewer",
            read=False,
            control=False,
            markers=MARKERS,
        )


def test_set_floor_grant_is_schema_aware_and_control_implies_read() -> None:
    """Floor grants store normalized allow-only permission leaves."""
    config = add_role(default_config_data(), "operator")

    policy = set_floor_grant(
        config,
        default_policy_data(),
        floor_id="eg",
        role_id="operator",
        read=False,
        control=True,
        markers=MARKERS,
    )

    leaf = policy["floor_grants"]["eg"]["operator"]
    assert leaf == {"read": True, "control": True}
    assert leaf is not True
    assert validate_policy_data(policy) == policy


def test_set_floor_grant_rejects_unknown_role() -> None:
    """Floor grant writes fail closed when the role is unknown."""
    config = add_role(default_config_data(), "viewer")

    with pytest.raises(TesseraSchemaError):
        set_floor_grant(
            config,
            default_policy_data(),
            floor_id="eg",
            role_id="ghost",
            read=True,
            control=False,
            markers=MARKERS,
        )


def test_set_floor_grant_false_false_removes_idempotently() -> None:
    """False/false is the floor-grant removal form and tolerates repeats."""
    config = add_role(default_config_data(), "viewer")
    policy = set_floor_grant(
        config,
        default_policy_data(),
        floor_id="eg",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )

    removed = set_floor_grant(
        config,
        policy,
        floor_id="eg",
        role_id="viewer",
        read=False,
        control=False,
        markers=MARKERS,
    )
    removed_again = set_floor_grant(
        config,
        removed,
        floor_id="eg",
        role_id="viewer",
        read=False,
        control=False,
        markers=MARKERS,
    )

    assert removed["floor_grants"] == {}
    assert removed_again["floor_grants"] == {}


def test_remove_floor_grant_deletes_empty_floor_bucket() -> None:
    """Removing the final floor role grant removes the empty floor target."""
    config = add_role(default_config_data(), "viewer")
    policy = set_floor_grant(
        config,
        default_policy_data(),
        floor_id="eg",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )

    assert (
        remove_floor_grant(policy, "eg::viewer", markers=MARKERS)["floor_grants"] == {}
    )


def test_set_label_grant_is_schema_aware_and_control_implies_read() -> None:
    """Label grants store normalized allow-only permission leaves."""
    config = add_role(default_config_data(), "operator")

    policy = set_label_grant(
        config,
        default_policy_data(),
        label_id="cozy",
        role_id="operator",
        read=False,
        control=True,
        markers=MARKERS,
    )

    leaf = policy["label_grants"]["cozy"]["operator"]
    assert leaf == {"read": True, "control": True}
    assert leaf is not True
    assert validate_policy_data(policy) == policy


def test_set_label_grant_rejects_unknown_role() -> None:
    """Label grant writes fail closed when the role is unknown."""
    config = add_role(default_config_data(), "viewer")

    with pytest.raises(TesseraSchemaError):
        set_label_grant(
            config,
            default_policy_data(),
            label_id="cozy",
            role_id="ghost",
            read=True,
            control=False,
            markers=MARKERS,
        )


def test_set_label_grant_false_false_removes_idempotently() -> None:
    """False/false is the label-grant removal form and tolerates repeats."""
    config = add_role(default_config_data(), "viewer")
    policy = set_label_grant(
        config,
        default_policy_data(),
        label_id="cozy",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )

    removed = set_label_grant(
        config,
        policy,
        label_id="cozy",
        role_id="viewer",
        read=False,
        control=False,
        markers=MARKERS,
    )
    removed_again = set_label_grant(
        config,
        removed,
        label_id="cozy",
        role_id="viewer",
        read=False,
        control=False,
        markers=MARKERS,
    )

    assert removed["label_grants"] == {}
    assert removed_again["label_grants"] == {}


def test_remove_label_grant_deletes_empty_label_bucket() -> None:
    """Removing the final label role grant removes the empty label target."""
    config = add_role(default_config_data(), "viewer")
    policy = set_label_grant(
        config,
        default_policy_data(),
        label_id="cozy",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )

    assert (
        remove_label_grant(policy, "cozy::viewer", markers=MARKERS)["label_grants"]
        == {}
    )


def test_remove_area_grant_deletes_empty_area_bucket() -> None:
    """Removing the final role grant removes the empty area target."""
    config = add_role(default_config_data(), "viewer")
    policy = add_area_grant(
        config,
        default_policy_data(),
        area_id="living",
        role_id="viewer",
        read=True,
        control=False,
        markers=MARKERS,
    )

    assert (
        remove_area_grant(policy, "living::viewer", markers=MARKERS)["area_grants"]
        == {}
    )


@pytest.mark.asyncio
async def test_compile_preview_updates_hass_data_without_native_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Options persistence refreshes monitor preview read-only."""
    config = add_role(set_mode(default_config_data(), "monitor"), "viewer")
    policy = add_area_grant(
        config,
        default_policy_data(),
        area_id="living",
        role_id="viewer",
        read=True,
        control=True,
        markers=MARKERS,
    )
    hass = FakeHass()
    hass.data[DOMAIN] = {"entry-1": {"store": FakeStore()}}  # a loaded entry

    monkeypatch.setattr(
        "custom_components.tessera.config_flow.AreaEntityResolver.from_hass",
        classmethod(lambda cls, hass: FakeResolver()),
    )

    await _compile_preview(
        hass,
        "entry-1",
        RecordingStore(config, policy),
        config=config,
    )

    assert hass.data[DOMAIN]["entry-1"]["compiled"] == {
        "viewer": {
            "entities": {"entity_ids": {"light.sofa": {"read": True, "control": True}}}
        }
    }
    assert hass.data[DOMAIN]["entry-1"]["preview"]["control_total"] == 1
    assert hass.data[DOMAIN]["entry-1"]["preview"]["lint"]["conflicts_total"] == 0
    assert hass.data[DOMAIN]["entry-1"]["lint"]["conflicts_total"] == 0


@pytest.mark.asyncio
async def test_compile_preview_never_creates_a_bucket_for_an_unloaded_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An options save on an unloaded entry must not make it look loaded.

    The websocket API treats any bucket with a store as the loaded entry; a
    bucket created here let it drive the native enforce path for an entry with
    no unload hook left to restore.
    """
    config = add_role(set_mode(default_config_data(), "enforce"), "viewer")
    hass = FakeHass()
    monkeypatch.setattr(
        "custom_components.tessera.config_flow.AreaEntityResolver.from_hass",
        classmethod(lambda cls, hass: FakeResolver()),
    )

    await _compile_preview(hass, "entry-1", FakeStore(), config=config)

    assert "entry-1" not in hass.data.get(DOMAIN, {})


@pytest.mark.asyncio
async def test_compile_preview_off_clears_stale_preview() -> None:
    """Off mode clears stale monitor projections without native writes."""
    hass = FakeHass()
    hass.data[DOMAIN] = {
        "entry-1": {
            "compiled": {"stale": {}},
            "preview": {"stale": True},
        }
    }

    await _compile_preview(
        hass,
        "entry-1",
        FakeStore(),
        config=set_mode(default_config_data(), "off"),
    )

    assert "compiled" not in hass.data[DOMAIN]["entry-1"]
    assert "preview" not in hass.data[DOMAIN]["entry-1"]


@pytest.mark.asyncio
async def test_options_flow_init_shows_action_form() -> None:
    """The options entry step presents the action selection form."""
    result = await _options_flow(RecordingStore()).async_step_init()

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "init"


@pytest.mark.asyncio
async def test_options_flow_unknown_action_aborts() -> None:
    """An unrecognized action aborts instead of failing silently."""
    result = await _options_flow(RecordingStore()).async_step_action({"action": "nope"})

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "unknown_action"


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Isolate the auth fixture used by the options flow test."""
    return hass_tmp_config_dir


@pytest.mark.asyncio
async def test_options_flow_set_mode_saves_and_finishes(
    hass: HomeAssistant, hass_tmp_config_dir: str
) -> None:
    """A valid monitor choice is confirmed without changing native groups."""
    assert hass.config.config_dir == hass_tmp_config_dir, "FAIL_TARGET_ISOLATION"
    store = TesseraStore(hass)
    user = await hass.auth.async_create_user("member", group_ids=["system-users"])
    flow = _options_flow(store)
    flow.hass = hass
    result = await flow.async_step_set_mode({"mode": "monitor"})

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert (await store.async_load_config())["mode"] == "monitor"
    assert [group.id for group in user.groups] == ["system-users"]
    assert store._hass.data.get(DOMAIN, {}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("effective", ["off", "restore_pending"])
async def test_options_flow_set_mode_refreshes_live_entry_via_central_handler(
    monkeypatch: pytest.MonkeyPatch, effective: str
) -> None:
    """The options handler delegates persistence and reports incomplete restore."""
    calls = []
    store = RecordingStore(config=set_mode(default_config_data(), "enforce"))
    flow = _options_flow(store)
    data = {"store": store, "mode": "enforce"}
    flow.hass.data[DOMAIN] = {"entry-1": data}

    async def placeholders(_hass: Any, effective: str, reason: str) -> dict[str, str]:
        return {"effective": effective, "reason": reason}

    monkeypatch.setattr(config_flow, "status_placeholders", placeholders)

    class Controller:
        async def set_mode(self, mode: str) -> dict[str, Any]:
            assert store.saved_config is None
            await store.async_save_config(
                set_mode(await store.async_load_config(), mode)
            )
            data["mode"] = mode
            return {
                "desired_mode": mode,
                "effective": effective,
                "reason": (
                    "restart_required" if effective == "restore_pending" else None
                ),
            }

    def get_controller(hass: Any, entry_id: str, entry_data: dict[str, Any]) -> Any:
        calls.append((entry_id, entry_data))
        assert hass is flow.hass
        return Controller()

    monkeypatch.setattr(config_flow, "get_controller", get_controller)
    result = await flow.async_step_set_mode({"mode": "off"})

    if effective == "off":
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    else:
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "saved_not_applied"
        assert result["description_placeholders"] == {
            "effective": "restore_pending",
            "reason": "restart_required",
        }
    assert store.saved_config["mode"] == "off"
    assert calls == [("entry-1", data)]
    assert data["mode"] == "off"


@pytest.mark.asyncio
async def test_options_flow_set_mode_invalid_shows_error() -> None:
    """An invalid mode re-renders the form with a base error and saves nothing."""
    store = RecordingStore()

    result = await _options_flow(store).async_step_set_mode({"mode": "banana"})

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "set_mode"
    assert result["errors"] == {"base": "invalid"}
    assert store.saved_config is None


@pytest.mark.asyncio
async def test_options_flow_remove_role_without_roles_shows_no_roles() -> None:
    """Removing a role with none present surfaces a no_roles hint, not a crash."""
    result = await _options_flow(RecordingStore()).async_step_remove_role()

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "remove_role"
    assert result["errors"] == {"base": "no_roles"}


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [True, False], ids=["applied", "unapplied"])
async def test_options_saved_grant_reports_outcome(
    monkeypatch: pytest.MonkeyPatch,
    applied: bool,
) -> None:
    """The role and grant editors use the same outcome as the mode step."""
    store = RecordingStore(
        config=add_role(set_mode(default_config_data(), "enforce"), "viewer")
    )
    flow = _options_flow(store)
    flow.hass.data[DOMAIN] = {"entry-1": {"store": store, "mode": "enforce"}}

    async def refresh(*_args: Any) -> dict[str, Any]:
        assert store.saved_policy["area_grants"] == {
            "living": {"viewer": {"read": True}}
        }
        return {
            "desired_mode": "enforce",
            "effective": "enforced" if applied else "stale",
            "reason": None if applied else "blocked:d9",
        }

    async def placeholders(_hass: Any, effective: str, reason: str) -> dict[str, str]:
        return {"effective": effective, "reason": reason}

    monkeypatch.setattr(config_flow, "_refresh_loaded_entry", refresh)
    monkeypatch.setattr(config_flow, "read_markers", lambda _hass: MARKERS)
    monkeypatch.setattr(config_flow, "status_placeholders", placeholders)
    result = await flow.async_step_add_area_grant(
        {"area_id": "living", "role_id": "viewer", "read": True, "control": False}
    )
    if applied:
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
        return
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "saved_not_applied"
    assert result["description_placeholders"] == {
        "effective": "stale",
        "reason": "blocked:d9",
    }


@pytest.mark.asyncio
async def test_options_unloaded_enforce_aborts_with_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unloaded integration cannot apply enforce or save it as confirmed."""
    store = RecordingStore(config=set_mode(default_config_data(), "off"))
    flow = _options_flow(store)

    async def placeholders(_hass: Any, effective: str, reason: str) -> dict[str, str]:
        return {"effective": effective, "reason": reason}

    monkeypatch.setattr(config_flow, "status_placeholders", placeholders)
    result = await flow.async_step_set_mode({"mode": "enforce"})
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "saved_not_applied"
    assert result["description_placeholders"] == {
        "effective": "unknown",
        "reason": "integration_not_loaded",
    }
    assert store.saved_config is None
