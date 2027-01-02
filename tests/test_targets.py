"""Grant identities through isolated Home Assistant entry points."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from custom_components import tessera
from custom_components.tessera.compiler import compile_policies
from custom_components.tessera.config_flow import TesseraOptionsFlow, encode_grant
from custom_components.tessera.const import DOMAIN
from custom_components.tessera.native_writer import NativeWriter
from custom_components.tessera.resolver import AreaEntityResolver
from custom_components.tessera.schema import default_config_data, default_policy_data
from custom_components.tessera.store import TesseraStore, mutation_lock
from custom_components.tessera.targets import (
    GRANT_FIELDS,
    Markers,
    adopt_missing,
    async_load_effective_policy,
    clear_suspended,
    effective_policy,
    read_markers,
    set_cell,
    stamp_import,
)
from custom_components.tessera.websocket import async_get_matrix, async_set_matrix_grant
from freezegun import freeze_time
from homeassistant import data_entry_flow
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

OLD = "2024-01-01T00:00:00+00:00"
NEW = "2025-01-01T00:00:00+00:00"
DIRECT = "light.direct"
YAML = "light.yaml_only"
MARKERS = Markers(
    {"scope": OLD},
    {"scope": OLD},
    {"scope": OLD},
    {DIRECT: "registry-id"},
    frozenset(),
    True,
)


@pytest.mark.parametrize(
    ("kind", "target_id", "stamp", "markers", "applies", "unidentified"),
    [
        pytest.param("area", "scope", OLD, MARKERS, True, False, id="matching-area"),
        pytest.param("floor", "scope", OLD, MARKERS, True, False, id="matching-floor"),
        pytest.param("label", "scope", OLD, MARKERS, True, False, id="matching-label"),
        pytest.param(
            "entity", DIRECT, "registry-id", MARKERS, True, False, id="matching-entity"
        ),
        pytest.param("area", "gone", OLD, MARKERS, False, False, id="object-missing"),
        pytest.param(
            "floor", "scope", NEW, MARKERS, False, False, id="marker-mismatch"
        ),
        pytest.param(
            "label", "scope", None, MARKERS, False, False, id="invalid-null-marker"
        ),
        pytest.param(
            "entity", DIRECT, None, MARKERS, False, False, id="null-now-registered"
        ),
        pytest.param(
            "entity",
            DIRECT,
            None,
            replace(MARKERS, states=frozenset({DIRECT})),
            False,
            False,
            id="null-now-registered-with-state",
        ),
        pytest.param(
            "entity",
            YAML,
            None,
            replace(MARKERS, states=frozenset({YAML})),
            True,
            True,
            id="null-with-state",
        ),
        pytest.param(
            "entity", YAML, None, MARKERS, False, False, id="null-no-state-started"
        ),
        pytest.param(
            "entity",
            YAML,
            None,
            replace(MARKERS, started=False),
            True,
            False,
            id="null-no-state-starting",
        ),
        pytest.param(
            "entity",
            DIRECT,
            "old-registry-id",
            MARKERS,
            False,
            False,
            id="entity-marker-mismatch",
        ),
    ],
)
def test_effective_policy_target_table(
    kind, target_id, stamp, markers, applies, unidentified
):
    """Filter target rows by saved identity and preserve the original policy."""
    stored = default_policy_data()
    field = GRANT_FIELDS[kind]
    stored[field][target_id] = {"viewer": {"read": True}}
    stored["staging"]["targets"] = {kind: {target_id: stamp}}
    before = deepcopy(stored)

    result = effective_policy(stored, markers)

    assert (target_id in result.policy[field]) is applies
    assert result.suspended == (() if applies else ((kind, target_id),))
    assert result.unidentified == ((target_id,) if unidentified else ())
    assert stored == before


def test_adopt_missing_stamps_absent_objects_without_rebinding():
    """Migrate missing markers once and retain the saved identities."""
    stored = default_policy_data()
    for field in GRANT_FIELDS.values():
        stored[field]["gone"] = {"viewer": {"read": True}}
    stored["area_grants"]["scope"] = {"viewer": {"read": True}}
    stored["staging"] = {"runtime_seen": True, "admin_provenance_ready": True}

    migrated = adopt_missing(stored, MARKERS)

    assert migrated["staging"] == {
        "runtime_seen": True,
        "admin_provenance_ready": True,
        "targets": {
            "area": {"scope": OLD, "gone": "missing"},
            "floor": {"gone": "missing"},
            "label": {"gone": "missing"},
            "entity": {"gone": None},
        },
    }
    changed = replace(MARKERS, area={"scope": NEW, "gone": NEW})
    assert adopt_missing(migrated, changed) == migrated
    assert ("area", "gone") in effective_policy(migrated, changed).suspended
    assert "targets" not in stored["staging"]


@pytest.mark.parametrize("kind", list(GRANT_FIELDS))
def test_set_cell_reassigns_suspended_row_without_reviving_old_roles(kind):
    """Stamp the newly edited cell and discard grants on its old object."""
    target_id = DIRECT if kind == "entity" else "scope"
    field = GRANT_FIELDS[kind]
    stored = default_policy_data()
    stored[field][target_id] = {
        "viewer": {"read": True},
        "operator": {"control": True},
    }
    stored["staging"] = {
        "targets": {kind: {target_id: "old-marker"}},
        "runtime_seen": True,
    }

    updated = set_cell(stored, kind, target_id, "viewer", {"read": True}, MARKERS)

    assert updated[field] == {target_id: {"viewer": {"read": True}}}
    assert effective_policy(updated, MARKERS).suspended == ()
    assert updated["staging"]["runtime_seen"] is True
    assert "operator" in stored[field][target_id]
    removed = set_cell(updated, kind, target_id, "viewer", None, MARKERS)
    assert removed[field] == {}
    assert removed["staging"]["targets"][kind] == {}


def test_malformed_stamp_container_cannot_rebind_other_rows():
    """Editing a corrupt dimension leaves unrelated rows suspended."""
    stored = default_policy_data()
    stored["area_grants"] = {
        "scope": {"viewer": {"read": True}},
        "other": {"viewer": {"read": True}},
    }
    stored["staging"]["targets"] = False
    markers = replace(MARKERS, area={"scope": NEW, "other": NEW})

    assert adopt_missing(stored, markers) == stored
    updated = set_cell(stored, "area", "scope", "viewer", {"read": True}, markers)
    assert effective_policy(updated, markers).suspended == (("area", "other"),)


def test_clear_suspended_preserves_provisional_and_active_grants():
    """An early cleanup cannot delete state-only grants pending startup."""
    stored = default_policy_data()
    stored["entity_overrides"] = {
        DIRECT: {"viewer": {"read": True}},
        YAML: {"viewer": {"read": True}},
    }
    stored["area_grants"] = {"scope": {"viewer": {"read": True}}}
    stamped = stamp_import(stored, GRANT_FIELDS, MARKERS)
    cleared, removed = clear_suspended(
        stamped, replace(MARKERS, area={"scope": NEW}, started=False)
    )

    assert removed == 1
    assert cleared["area_grants"] == {}
    assert cleared["staging"]["targets"]["area"] == {}
    assert cleared["entity_overrides"] == stored["entity_overrides"]

    unstamped = default_policy_data()
    unstamped["area_grants"]["missing"] = {"viewer": {"read": True}}
    assert clear_suspended(unstamped, MARKERS) == (unstamped, 0)


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Place Home Assistant's policy and auth files in a temporary directory."""
    return str(tmp_path)


@pytest.fixture
def hass_storage() -> dict:
    """Use Home Assistant's real on-disk stores."""
    return {}


@pytest.fixture
def isolated_hass(hass: HomeAssistant, tmp_path: Path) -> HomeAssistant:
    """Require a temporary Home Assistant test instance before auth writes."""
    assert Path(hass.config.config_dir).resolve() == tmp_path, "FAIL_TARGET_ISOLATION"
    return hass


@pytest.fixture
async def site(isolated_hass: HomeAssistant):
    """Provide an isolated R2 auth fixture and unload Tessera after each test."""
    hass = isolated_hass
    hass.set_state(CoreState.running)
    owner = await hass.auth.async_create_user("owner", group_ids=["system-admin"])
    assert owner.is_owner
    user = await hass.auth.async_create_user("member", group_ids=["system-users"])
    entry = MockConfigEntry(domain=DOMAIN, title="Tessera")
    entry.add_to_hass(hass)
    store = TesseraStore(hass)
    config = default_config_data()
    config["roles"] = {"viewer": {}, "operator": {}}
    config["membership"]["by_user"][user.id] = ["viewer"]
    await store.async_save_config(config)
    yield hass, entry, store, user
    if entry.entry_id in hass.data.get(DOMAIN, {}):
        await _unload(hass, entry)
    hass.set_state(CoreState.running)


async def _unload(hass, entry):
    assert await tessera.async_unload_entry(hass, entry)
    await entry._async_process_on_unload(hass)


async def _setup(hass, entry):
    assert await tessera.async_setup_entry(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]


async def _service(hass, name, data=None, **kwargs):
    return await hass.services.async_call(DOMAIN, name, data, blocking=True, **kwargs)


async def _settle_recompile(hass):
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3))
    await hass.async_block_till_done()


@pytest.mark.parametrize("unloaded", [False, True], ids=["loaded", "unloaded"])
async def test_area_recreated_with_same_id_does_not_inherit_grant(site, unloaded):
    """Replace a real area with its same-name successor during enforce."""
    hass, entry, store, user = site
    areas = ar.async_get(hass)
    entities = er.async_get(hass)
    with freeze_time(OLD):
        area = areas.async_create("Kitchen")
    light = entities.async_get_or_create("light", "test", "first")
    entities.async_update_entity(light.entity_id, area_id=area.id)
    stored = default_policy_data()
    stored["area_grants"][area.id] = {"viewer": {"read": True}}
    await store.async_save_policy(stored)
    data = await _setup(hass, entry)
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    assert user.permissions.check_entity(light.entity_id, "read")
    if unloaded:
        await _unload(hass, entry)

    areas.async_delete(area.id)
    with freeze_time(NEW):
        replacement = areas.async_create("Kitchen")
    assert replacement.id == area.id
    entities.async_update_entity(light.entity_id, area_id=replacement.id)
    new_light = entities.async_get_or_create("light", "test", "second")
    entities.async_update_entity(new_light.entity_id, area_id=replacement.id)
    if unloaded:
        data = await _setup(hass, entry)
    else:
        await _settle_recompile(hass)

    assert data["status"]["effective"] == "enforced"
    assert data["status"]["suspended"] == 1
    assert not user.permissions.check_entity(light.entity_id, "read")
    assert not user.permissions.check_entity(new_light.entity_id, "read")
    saved = await store.async_load_policy()
    assert saved["area_grants"] == stored["area_grants"]
    assert saved["staging"]["targets"]["area"] == {area.id: OLD}


async def test_renamed_entity_and_reused_id_receive_no_direct_grant(site):
    """A direct grant follows neither the rename nor the replacement entity."""
    hass, entry, store, user = site
    entities = er.async_get(hass)
    original = entities.async_get_or_create(
        "light", "test", "original", suggested_object_id="direct"
    )
    stored = default_policy_data()
    stored["entity_overrides"][original.entity_id] = {"viewer": {"control": True}}
    await store.async_save_policy(stored)
    data = await _setup(hass, entry)
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    assert user.permissions.check_entity(original.entity_id, "control")

    renamed = entities.async_update_entity(
        original.entity_id, new_entity_id="light.renamed"
    )
    replacement = entities.async_get_or_create(
        "light", "test", "replacement", suggested_object_id="direct"
    )
    assert replacement.entity_id == original.entity_id
    assert replacement.id != original.id == renamed.id
    await _settle_recompile(hass)

    assert data["status"]["effective"] == "enforced"
    assert data["status"]["suspended"] == 1
    assert not user.permissions.check_entity(renamed.entity_id, "control")
    assert not user.permissions.check_entity(replacement.entity_id, "control")


async def test_restored_entity_with_same_registry_id_regains_its_direct_grant(site):
    """The original registry identity can become effective again."""
    hass, entry, store, user = site
    entities = er.async_get(hass)
    original = entities.async_get_or_create("light", "test", "restorable")
    stored = default_policy_data()
    stored["entity_overrides"][original.entity_id] = {"viewer": {"read": True}}
    await store.async_save_policy(stored)
    data = await _setup(hass, entry)
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    assert user.permissions.check_entity(original.entity_id, "read")

    entities.async_remove(original.entity_id)
    await _settle_recompile(hass)
    assert data["status"]["suspended"] == 1
    assert not user.permissions.check_entity(original.entity_id, "read")

    restored = entities.async_get_or_create("light", "test", "restorable")
    assert (original.entity_id, original.id) == (restored.entity_id, restored.id)
    await _settle_recompile(hass)
    assert data["status"]["suspended"] == 0
    assert user.permissions.check_entity(restored.entity_id, "read")


async def test_migration_preserves_rights_and_reports_only_younger_target_count(site):
    """Project all four legacy dimensions without losing any unchanged grants."""
    hass, entry, store, user = site
    entities = er.async_get(hass)
    with freeze_time(OLD):
        area = ar.async_get(hass).async_create("Older area")
        floor = fr.async_get(hass).async_create("Older floor")
        ar.async_get(hass).async_create("On older floor", floor_id=floor.floor_id)
    with freeze_time(entry.created_at + timedelta(seconds=1)):
        label = lr.async_get(hass).async_create("Newer label")
    floor_area = ar.async_get(hass).async_get_area_by_name("On older floor")
    assert floor_area is not None
    area_light = entities.async_get_or_create("light", "test", "area")
    entities.async_update_entity(area_light.entity_id, area_id=area.id)
    floor_light = entities.async_get_or_create("light", "test", "floor")
    entities.async_update_entity(floor_light.entity_id, area_id=floor_area.id)
    label_light = entities.async_get_or_create("light", "test", "label")
    entities.async_update_entity(label_light.entity_id, labels={label.label_id})
    hass.states.async_set(YAML, "on")
    stored = default_policy_data()
    for kind, target_id in (
        ("area", area.id),
        ("floor", floor.floor_id),
        ("label", label.label_id),
        ("entity", YAML),
    ):
        stored[GRANT_FIELDS[kind]][target_id] = {"viewer": {"control": True}}
    await store.async_save_policy(stored)
    before_migration = await async_load_effective_policy(hass, store)
    assert before_migration.suspended == ()
    assert all(not before_migration.policy[field] for field in GRANT_FIELDS.values())
    assert await store.async_load_policy() == stored
    expected = compile_policies(
        await store.async_load_config(), stored, AreaEntityResolver.from_hass(hass)
    )

    data = await _setup(hass, entry)
    assert data["compiled"] == expected
    assert data["status"]["unidentified"] == 1
    assert data["status"]["suspended"] == 0
    issue_id = f"{entry.entry_id}_grants_review"
    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"count": "1"}
    ir.async_delete_issue(hass, DOMAIN, issue_id)
    await _service(hass, tessera.SERVICE_RECOMPILE)
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    for entity_id in (
        area_light.entity_id,
        floor_light.entity_id,
        label_light.entity_id,
        YAML,
    ):
        assert user.permissions.check_entity(entity_id, "control")


async def test_suspended_unknown_role_is_ignored_by_all_calculations(site):
    """A stale row cannot block preview, matrix, preflight or a native plan."""
    hass, entry, store, user = site
    areas = ar.async_get(hass)
    with freeze_time(NEW):
        area = areas.async_create("Replacement")
    entities = er.async_get(hass)
    light = entities.async_get_or_create("light", "test", "target")
    entities.async_update_entity(light.entity_id, area_id=area.id)
    stored = default_policy_data()
    stored["area_grants"][area.id] = {"retired-role": {"control": True}}
    stored["staging"]["targets"] = {"area": {area.id: OLD}}
    await store.async_save_policy(stored)

    data = await _setup(hass, entry)
    assert data["status"]["suspended"] == 1
    assert data["preview"]["control_total"] == 0
    matrix = await async_get_matrix(hass)
    assert matrix["grants"][area.id]["viewer"] == {"read": False, "control": False}
    assert matrix["lint"]["conflicts_total"] == 0
    preflight = await _service(hass, tessera.SERVICE_PREFLIGHT, return_response=True)
    assert preflight["would_enforce_succeed"] is True
    assert preflight["model"]["area_grants"] == 0
    assert preflight["lint"]["conflicts_total"] == 0
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    assert data["status"]["effective"] == "enforced"
    assert not user.permissions.check_entity(light.entity_id, "control")


async def test_started_event_rechecks_provisional_state_only_grant(site):
    """Evaluate state-only targets at complete HA startup and on presence changes."""
    hass, entry, store, user = site
    hass.set_state(CoreState.starting)
    stored = default_policy_data()
    stored["entity_overrides"][YAML] = {"viewer": {"read": True}}
    await store.async_save_policy(stored)
    data = await _setup(hass, entry)
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    assert data["status"]["suspended"] == data["status"]["unidentified"] == 0
    assert user.permissions.check_entity(YAML, "read")

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert data["status"]["suspended"] == 1
    assert not user.permissions.check_entity(YAML, "read")

    hass.states.async_set(YAML, "on")
    await _settle_recompile(hass)
    assert data["status"]["unidentified"] == 1
    assert user.permissions.check_entity(YAML, "read")
    hass.states.async_remove(YAML)
    await _settle_recompile(hass)
    assert data["status"]["suspended"] == 1
    assert not user.permissions.check_entity(YAML, "read")


def test_shutdown_does_not_make_state_only_targets_provisional(hass):
    """Treat every shutdown phase as having passed the startup grace period."""
    previous = hass.state
    try:
        for phase in (CoreState.stopping, CoreState.final_write, CoreState.stopped):
            hass.set_state(phase)
            assert read_markers(hass).started
    finally:
        hass.set_state(previous)


async def test_matrix_write_import_and_admin_cleanup_preserve_raw_policy(site):
    """Edit a replacement, import a dimension, and clean suspended grants."""
    hass, entry, store, user = site
    areas = ar.async_get(hass)
    with freeze_time(NEW):
        replacement = areas.async_create("Replacement")
        existing = areas.async_create("Existing")
        label = lr.async_get(hass).async_create("Imported")
    stored = default_policy_data()
    stored["area_grants"][replacement.id] = {
        "viewer": {"read": True},
        "operator": {"read": True, "control": True},
    }
    stored["area_grants"]["gone"] = {"viewer": {"control": True}}
    stored["label_grants"][label.label_id] = {"operator": {"control": True}}
    stored["staging"]["targets"] = {
        "area": {replacement.id: OLD, "gone": OLD},
        "label": {label.label_id: OLD},
    }
    await store.async_save_policy(stored)
    data = await _setup(hass, entry)
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})
    assert data["status"]["suspended"] == 3

    await async_set_matrix_grant(
        hass, area_id=replacement.id, role_id="viewer", read=True, control=False
    )
    edited = await store.async_load_policy()
    assert edited["area_grants"][replacement.id] == {"viewer": {"read": True}}
    assert edited["area_grants"]["gone"] == stored["area_grants"]["gone"]
    assert edited["staging"]["targets"]["area"] == {replacement.id: NEW, "gone": OLD}

    await _service(
        hass,
        tessera.SERVICE_IMPORT,
        {"label_grants": {label.label_id: {"viewer": {"read": True}}}},
    )
    imported = await store.async_load_policy()
    assert imported["area_grants"] == edited["area_grants"]
    assert (
        imported["staging"]["targets"]["area"] == edited["staging"]["targets"]["area"]
    )
    assert imported["staging"]["targets"]["label"] == {label.label_id: NEW}
    assert imported["label_grants"] == {label.label_id: {"viewer": {"read": True}}}
    assert imported["staging"]["runtime_seen"] is True
    assert imported["staging"]["admin_provenance_ready"] is True

    await async_set_matrix_grant(
        hass, area_id=existing.id, role_id="viewer", read=True, control=False
    )
    with pytest.raises(Unauthorized):
        await _service(
            hass,
            tessera.SERVICE_CLEAR_SUSPENDED_GRANTS,
            context=Context(user_id=user.id),
        )
    assert "gone" in (await store.async_load_policy())["area_grants"]
    await _service(hass, tessera.SERVICE_CLEAR_SUSPENDED_GRANTS)

    cleared = await store.async_load_policy()
    assert cleared["area_grants"] == {
        replacement.id: {"viewer": {"read": True}},
        existing.id: {"viewer": {"read": True}},
    }
    assert cleared["label_grants"] == imported["label_grants"]
    assert "gone" not in cleared["staging"]["targets"]["area"]
    assert cleared["staging"]["runtime_seen"] is True
    assert cleared["staging"]["admin_provenance_ready"] is True
    assert data["status"]["suspended"] == 0


async def test_options_area_edit_reassigns_suspended_row_and_clears_last_stamp(site):
    """Options flow edits use the same target replacement rules as matrix writes."""
    hass, entry, store, _user = site
    with freeze_time(NEW):
        area = ar.async_get(hass).async_create("Replacement")
    stored = default_policy_data()
    stored["area_grants"][area.id] = {"operator": {"control": True}}
    stored["staging"]["targets"] = {"area": {area.id: OLD}}
    await store.async_save_policy(stored)
    await _setup(hass, entry)
    flow = TesseraOptionsFlow(entry)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.flow_id = "t6-options-test"

    added = await flow.async_step_add_area_grant(
        {"area_id": area.id, "role_id": "viewer", "read": True, "control": False}
    )

    assert added["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    saved = await store.async_load_policy()
    assert saved["area_grants"] == {area.id: {"viewer": {"read": True}}}
    assert saved["staging"]["targets"]["area"] == {area.id: NEW}

    removed = await flow.async_step_remove_area_grant(
        {"grant": encode_grant(area.id, "viewer")}
    )

    assert removed["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    saved = await store.async_load_policy()
    assert saved["area_grants"] == {}
    assert saved["staging"]["targets"]["area"] == {}


@pytest.mark.parametrize("method", ["_async_write_data", "async_save"])
async def test_unconfirmed_marker_migration_never_writes_native_auth(
    site, monkeypatch, method
):
    """A policy store error blocks apply before the first native write.

    Patching ``async_save`` covers HA 2027.1, which raises the error to the caller.
    """
    hass, entry, store, user = site
    data = await _setup(hass, entry)
    area = ar.async_get(hass).async_create("Legacy")
    stored = default_policy_data()
    stored["area_grants"][area.id] = {"viewer": {"read": True}}
    await store.async_save_policy(stored)
    executed = AsyncMock()
    monkeypatch.setattr(NativeWriter, "execute", executed)
    original = getattr(Store, method)

    async def fail_policy_write(storage, payload):
        if storage.key == "tessera.policy":
            policy = payload["data"] if method == "_async_write_data" else payload
            if "targets" in policy["staging"]:
                raise WriteError("simulated write failure")
        await original(storage, payload)

    monkeypatch.setattr(Store, method, fail_policy_write)
    async with mutation_lock(hass):
        status = await data["controller"].set_mode("enforce")

    assert status["reason"] == "target_markers_unconfirmed"
    assert status["retry_at"] is not None
    assert status["effective"] == "unknown"
    executed.assert_not_awaited()
    assert {group.id for group in user.groups} == {"system-users"}
    assert "targets" not in (await store.async_load_policy())["staging"]


async def test_area_replaced_during_migration_write_stays_suspended(site, monkeypatch):
    """Expand a migrated scope only after checking its identity again after I/O."""
    hass, entry, store, user = site
    data = await _setup(hass, entry)
    areas = ar.async_get(hass)
    with freeze_time(OLD):
        area = areas.async_create("Legacy")
    stored = default_policy_data()
    stored["area_grants"][area.id] = {"viewer": {"read": True}}
    await store.async_save_policy(stored)
    entities = er.async_get(hass)
    light = entities.async_get_or_create("light", "test", "migration-race")
    replaced = False
    original = Store._async_write_data

    async def replace_area_during_write(storage, payload):
        nonlocal replaced
        if (
            not replaced
            and storage.key == "tessera.policy"
            and "targets" in payload["data"]["staging"]
        ):
            replaced = True
            areas.async_delete(area.id)
            with freeze_time(NEW):
                replacement = areas.async_create("Legacy")
            assert replacement.id == area.id
            entities.async_update_entity(light.entity_id, area_id=replacement.id)
        await original(storage, payload)

    monkeypatch.setattr(Store, "_async_write_data", replace_area_during_write)
    await _service(hass, tessera.SERVICE_SET_MODE, {"mode": "enforce"})

    assert replaced
    assert data["status"]["effective"] == "enforced"
    assert data["status"]["suspended"] == 1
    assert not user.permissions.check_entity(light.entity_id, "read")
    saved = await store.async_load_policy()
    assert saved["staging"]["targets"]["area"] == {area.id: OLD}


@pytest.mark.parametrize(
    "operation", ["clear", "matrix", "service", "options", "remove"]
)
async def test_grants_review_clears_after_admin_action(site, operation):
    """The migration issue clears through each real grant edit or removal path."""
    hass, entry, store, _user = site
    with freeze_time(entry.created_at + timedelta(seconds=1)):
        area = ar.async_get(hass).async_create("New scope")
        floor = fr.async_get(hass).async_create("New floor")
    policy = default_policy_data()
    policy["area_grants"][area.id] = {"viewer": {"read": True}}
    await store.async_save_policy(policy)
    await _setup(hass, entry)
    issues = ir.async_get(hass)
    issue_id = f"{entry.entry_id}_grants_review"
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    if operation == "clear":
        await _service(hass, tessera.SERVICE_CLEAR_SUSPENDED_GRANTS)
    elif operation == "matrix":
        await async_set_matrix_grant(
            hass, area_id=area.id, role_id="viewer", read=True, control=True
        )
    elif operation == "service":
        await _service(
            hass,
            tessera.SERVICE_SET_FLOOR_GRANT,
            {
                "floor_id": floor.floor_id,
                "role_id": "viewer",
                "read": True,
                "control": False,
            },
        )
    elif operation == "options":
        flow = TesseraOptionsFlow(entry)
        flow.hass = hass
        flow.handler = DOMAIN
        flow.flow_id = "gate2-grants-review"
        response = await flow.async_step_remove_area_grant(
            {"grant": encode_grant(area.id, "viewer")}
        )
        assert response["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    else:
        await tessera.async_remove_entry(hass, entry)
    assert issues.async_get_issue(DOMAIN, issue_id) is None
