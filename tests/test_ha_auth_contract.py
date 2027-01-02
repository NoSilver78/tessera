"""Contract tests against the *installed* Home Assistant, not a test double.

Tessera's enforce path writes through a small subset of HA's private auth store
(``AuthStore._groups``, ``AuthStore._data_to_save``, ``models.Group``, and the
``permissions`` policy shape). Every other test in this suite exercises that
path through test doubles or verifies the result of a transaction.

These tests close that blind spot: they assert the same subset against whatever
Home Assistant is actually installed, so a breaking upstream change surfaces as
a red test rather than as a silent fail-closed drop to ``monitor`` on a user's
box. See docs/MAINTENANCE.md for the validation workflow.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from custom_components.tessera.auth_adapter import (
    SUPPORTED_HA_AUTH_FEATURES,
    _ha_feature_line,
    _ha_line_sort_key,
)

# Import the submodule explicitly: ``import homeassistant`` alone does not bind
# ``homeassistant.const``, so reaching through the package only works when some
# other import happened to load it first (as pytest-homeassistant-custom-
# component's conftest does). These tests must also run in a bare environment
# that has nothing but Home Assistant itself installed.
ha_const = pytest.importorskip(
    "homeassistant.const", reason="contract tests need a real Home Assistant install"
)

HA_VERSION: str = ha_const.__version__


def _installed_feature_line() -> str:
    """Return the ``YEAR.MONTH`` line of the installed Home Assistant."""
    return _ha_feature_line(HA_VERSION)


def test_installed_ha_line_is_validated() -> None:
    """Fail loudly when running against an HA line nobody has validated yet.

    This is the early-warning half of the version guard. The guard itself is
    fail-closed at runtime (users silently drop to ``monitor``); this test makes
    the same condition visible in CI the moment HA ships a new monthly line, so
    the line gets diffed and validated deliberately.

    An *older* line is skipped rather than failed: a stale development
    environment is not a product defect.
    """
    installed = _installed_feature_line()
    validated = sorted(SUPPORTED_HA_AUTH_FEATURES, key=_ha_line_sort_key)
    if _ha_line_sort_key(installed) < _ha_line_sort_key(validated[0]):
        pytest.skip(
            f"installed HA {installed} predates every validated line "
            f"({validated}) — stale dev environment"
        )

    assert installed in SUPPORTED_HA_AUTH_FEATURES, (
        f"Home Assistant {HA_VERSION} is newer than every "
        f"validated line {validated}. Diff HA's "
        "homeassistant/auth/auth_store.py, auth/models.py and auth/permissions/ "
        "against the newest validated tag; if the touched subset is unchanged, "
        "add the line to SUPPORTED_HA_AUTH_FEATURES (docs/MAINTENANCE.md)."
    )


def test_installed_auth_store_exposes_the_internals_tessera_writes_through() -> None:
    """The private auth-store subset used by the native writer still exists."""
    from homeassistant.auth.auth_store import AuthStore

    assert callable(getattr(AuthStore, "async_get_groups", None))
    assert inspect.iscoroutinefunction(AuthStore.async_get_groups)
    assert callable(getattr(AuthStore, "_data_to_save", None))

    source = inspect.getsource(AuthStore)
    assert "self._groups" in source, "AuthStore no longer keeps a _groups mapping"
    assert "self._store" in source, "AuthStore no longer keeps a _store handle"


def test_installed_group_model_matches_the_adapter_group_protocol() -> None:
    """``models.Group`` still carries the fields ``AuthGroupLike`` declares."""
    from homeassistant.auth import models

    group = models.Group(
        id="tessera:contract",
        name="Contract",
        policy={"entities": {"entity_ids": {"light.kitchen": True}}},
        system_generated=False,
    )

    assert group.id == "tessera:contract"
    assert group.name == "Contract"
    assert group.policy == {"entities": {"entity_ids": {"light.kitchen": True}}}
    assert group.system_generated is False


def test_installed_permissions_accept_tesseras_allow_only_policy_shape() -> None:
    """HA still grants exactly what Tessera's compiled allow-only policy says."""
    from homeassistant.auth.permissions import PolicyPermissions

    # ``perm_lookup`` stays None on purpose: it is only consulted for the
    # area/device/domain sub-policies, and Tessera compiles entity_ids only.
    # Passing None here keeps the contract test free of a hass fixture while
    # still exercising HA's real policy compiler.
    permissions = PolicyPermissions(
        {"entities": {"entity_ids": {"light.kitchen": True}}},
        None,  # type: ignore[arg-type]
    )

    assert permissions.check_entity("light.kitchen", "read") is True
    assert permissions.check_entity("light.hallway", "read") is False


@pytest.fixture
async def isolated_hass(tmp_path: Path):
    """Provide a bare Home Assistant with real storage in the test directory.

    The contract job installs each HA line without the pytest plugin, so this
    must not use the plugin's ``hass`` fixture.
    """
    from homeassistant.auth import auth_manager_from_config
    from homeassistant.config_entries import ConfigEntries
    from homeassistant.core import HomeAssistant, async_get_hass_or_none
    from homeassistant.helpers import device_registry, entity_registry

    assert async_get_hass_or_none() is None
    hass = HomeAssistant(str(tmp_path))
    (tmp_path / ".storage").mkdir()
    # The auth store resolves the registries while loading, and these wait for
    # the config entries from 2026.11 on.
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    for registry in (device_registry, entity_registry):
        if setup := getattr(registry, "async_setup", None):
            setup(hass)
        await registry.async_load(hass)
    hass.auth = await auth_manager_from_config(hass, [], [])
    yield hass
    await hass.async_stop(force=True)


async def test_installed_auth_storage_can_be_confirmed_and_reopened(
    isolated_hass,
) -> None:
    """Exercise all Store constructor options used for auth readback."""
    from custom_components.tessera.native_writer import NativeWriter
    from homeassistant.auth.auth_store import AuthStore
    from homeassistant.helpers.storage import Store

    hass = isolated_hass
    user = await hass.auth.async_create_user("member", group_ids=["system-users"])
    auth = hass.auth._store
    store = auth._store
    for attribute in (
        "key",
        "version",
        "minor_version",
        "path",
    ):
        assert hasattr(store, attribute), f"Auth Store lost {attribute}"
    expected_options = {
        "minor_version",
        "read_only",
    }
    # Read the names from the code object. inspect.signature() would evaluate the
    # annotations, and HA 2027.1 imports one of their types for type checking only.
    code = Store.__init__.__code__
    parameters = code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]
    assert expected_options <= set(parameters)
    assert inspect.iscoroutinefunction(Store.async_load)
    assert inspect.iscoroutinefunction(Store.async_save)

    assert await NativeWriter(hass).flush_confirmed()
    reloaded = AuthStore(hass)
    await reloaded.async_load()
    user_on_disk = await reloaded.async_get_user(user.id)
    assert user_on_disk is not None
    assert [group.id for group in user_on_disk.groups] == ["system-users"]
