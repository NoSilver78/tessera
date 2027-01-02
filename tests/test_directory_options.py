"""Exercise the S2 options flow with an isolated Home Assistant store."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import custom_components
import pytest
from custom_components import tessera
from custom_components.tessera import config_flow
from custom_components.tessera.directory.authentik import AuthentikError, DirectoryRead
from custom_components.tessera.directory.linking import link_accounts
from custom_components.tessera.directory.models import Account, Group, Snapshot
from custom_components.tessera.directory.store import DirectoryStore, MappingError
from custom_components.tessera.directory.sync import DirectorySync
from custom_components.tessera.runtime_state import default_runtime_data
from custom_components.tessera.schema import default_config_data, default_policy_data
from custom_components.tessera.store import (
    TesseraStore,
    mutation_lock,
)
from homeassistant import config_entries, data_entry_flow, loader
from homeassistant.auth.models import Credentials
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import MockConfigEntry

DISCOVERY = "https://example.com/application/o/ha/.well-known/openid-configuration"
ISSUER = "https://example.com/application/o/ha/"
TOKEN = "fixture-token"


def credential(subject="member", *, provider_type="auth_oidc", provider_id="test"):
    """Build the credential that hass-oidc-auth would store."""
    return Credentials(
        auth_provider_type=provider_type,
        auth_provider_id=provider_id,
        data={"sub": sha256(f"{ISSUER}.{subject}".encode()).hexdigest()},
        is_new=False,
    )


def fake_user(identifier, credentials, *, name="member@example.com"):
    """Make a user-like object for pure linking tests."""
    return SimpleNamespace(id=identifier, name=name, credentials=credentials)


def test_linking_uses_registered_provider_and_never_uses_names():
    """Only matching credentials from a registered OIDC provider qualify."""
    accounts = (Account("member", True, frozenset()),)
    users = [
        fake_user("namesake", [credential("different")]),
        fake_user("wrong_type", [credential(provider_type="homeassistant")]),
        fake_user("unregistered", [credential(provider_id="unknown")]),
    ]
    result = link_accounts(ISSUER, accounts, users, {"test"})
    assert result.links == ()
    assert result.warnings == ("no_identity_match",)
    result = link_accounts(
        ISSUER,
        accounts,
        [*users, fake_user("linked", [credential()], name="Renamed")],
        {"test"},
    )
    assert [(link.user_id, link.subject) for link in result.links] == [
        ("linked", "member")
    ]
    assert result.warnings == ()


def test_linking_excludes_every_participant_in_ambiguous_matches():
    """Ambiguity is assessed across both ends, including connected matches."""
    accounts = tuple(Account(uid, True, frozenset()) for uid in ("a", "b", "c"))
    result = link_accounts(
        ISSUER,
        accounts,
        [
            fake_user("first", [credential("a"), credential("b")]),
            fake_user("second", [credential("b")]),
            fake_user("unique", [credential("c"), credential("c")]),
        ],
        {"test"},
    )
    assert [(link.user_id, link.subject) for link in result.links] == [("unique", "c")]
    assert result.warnings == ("ambiguous_identity",)


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Use a temporary directory for the real disk stores."""
    return str(tmp_path)


@pytest.fixture
def hass_storage() -> dict:
    """Use Home Assistant's real Store I/O."""
    return {}


@pytest.fixture
def isolated_hass(hass, tmp_path):
    """Guard all fixture auth writes with temporary-directory isolation."""
    assert (
        Path(hass.config.config_dir).resolve() == tmp_path.resolve()
    ), "FAIL_TARGET_ISOLATION"
    return hass


@pytest.fixture
async def site(isolated_hass, tmp_path, monkeypatch):
    """Provide durable bytes, realistic auth groups, and a fake Authentik read."""
    hass = isolated_hass
    owner = await hass.auth.async_create_user("Owner", group_ids=["system-admin"])
    member = await hass.auth.async_create_user(
        "Member <img> [click](https://example.com)\n\x1b",
        group_ids=["system-users"],
    )
    admin = await hass.auth.async_create_user("Admin", group_ids=["system-admin"])
    for user, subject in ((owner, "owner"), (member, "member"), (admin, "admin")):
        await hass.auth.async_link_user(user, credential(subject))
    await hass.auth._store._store.async_save(hass.auth._store._data_to_save())
    monkeypatch.setattr(
        hass.auth, "get_auth_providers", lambda _kind: [SimpleNamespace(id="test")]
    )
    config = default_config_data()
    config["roles"] = {"viewer": {}, "manual": {}, "admin_role": {"is_admin": True}}
    config["membership"]["by_user"][member.id] = ["manual"]
    store = TesseraStore(hass)
    await store.async_save_config(config)
    await store.async_save_policy(default_policy_data())
    assert await store.async_save_runtime_confirmed(
        default_runtime_data(), mark_seen=False
    )
    entry = MockConfigEntry(
        domain="tessera", data={"other": "keep"}, options={"keep": True}
    )
    entry.add_to_hass(hass)
    flow = config_flow.TesseraOptionsFlow(entry)
    with monkeypatch.context() as setup:
        setup.setattr(
            config_entries,
            "_async_get_flow_handler",
            AsyncMock(
                return_value=SimpleNamespace(async_get_options_flow=lambda _: flow)
            ),
        )
        await hass.config_entries.options.async_init(entry.entry_id)
    integration = await hass.async_add_executor_job(
        loader.Integration.resolve_from_root, hass, custom_components, "tessera"
    )
    assert integration is not None
    hass.data[loader.DATA_CUSTOM_COMPONENTS] = {"tessera": integration}
    hass.config.language = "en"
    session = Mock()
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda _hass: session)
    monkeypatch.setattr(
        hass.config_entries,
        "async_schedule_reload",
        Mock(side_effect=AssertionError("directory options must not reload")),
    )
    directory = DirectoryRead(
        ISSUER,
        Snapshot(
            (
                *(
                    Account(subject, True, frozenset({"group"}))
                    for subject in ("owner", "member", "unlinked", "service")
                ),
                Account("admin", True, frozenset()),
            ),
            (Group("group", frozenset()),),
            True,
        ),
        {
            "owner": "Owner",
            "member": "Member",
            "admin": "Admin",
            "unlinked": "<Unlinked>\n",
            "service": "Service",
        },
        {"group": "Group <img>\n"},
        frozenset({"service"}),
    )

    async def read(_session, _discovery, _token):
        assert not mutation_lock(hass).locked()
        return directory

    fetch = AsyncMock(side_effect=read)
    monkeypatch.setattr(config_flow, "async_read", fetch)
    path = tmp_path / ".storage"
    protected_paths = [
        path / key
        for key in ("auth", "tessera.config", "tessera.policy", "tessera.runtime")
    ]
    before = [file.read_bytes() for file in protected_paths]

    def assert_unchanged():
        assert [file.read_bytes() for file in protected_paths] == before

    yield SimpleNamespace(
        hass=hass,
        entry=entry,
        flow=flow,
        fetch=fetch,
        path=path,
        directory=directory,
        config=config,
        assert_unchanged=assert_unchanged,
    )
    assert_unchanged()
    for file in path.glob("tessera.*"):
        assert TOKEN.encode() not in file.read_bytes()


async def connect(site, *, discovery=DISCOVERY, token=TOKEN):
    """Submit the connection form."""
    return await site.flow.async_step_authentik_connect(
        {"discovery_url": discovery, "token": token}
    )


async def map_group(site, roles, allow_admin=False):
    """Walk both mapping forms and submit the role choices."""
    await site.flow.async_step_authentik_map()
    form = await site.flow.async_step_authentik_map({"group_id": "group"})
    assert form["step_id"] == "authentik_roles"
    return await site.flow.async_step_authentik_roles(
        {"roles": roles, "allow_admin": allow_admin}
    )


async def test_authentik_dialog_connect_map_preview_and_remove(site, caplog):
    """Every S2 dialog step preserves existing permissions and model bytes."""
    flow = site.flow
    menu = await flow.async_step_init()
    action = next(iter(menu["data_schema"].schema.values()))
    assert "authentik_connect" in action.config["options"]
    form = await flow.async_step_init({"action": "authentik_connect"})
    assert '"type": "password"' in json.dumps(
        next(
            value.serialize()
            for key, value in form["data_schema"].schema.items()
            if key.schema == "token"
        )
    )
    assert TOKEN not in repr(form)
    assert (await connect(site))["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert site.entry.data["directory"] == {
        "discovery_url": DISCOVERY,
        "issuer": ISSUER,
        "token": TOKEN,
    }
    assert site.entry.options == {"keep": True}
    site.assert_unchanged()
    assert TOKEN not in repr(await flow.async_step_authentik_connect())
    result = await map_group(site, ["viewer", "admin_role"])
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    saved = site.path / "tessera.directory"
    payload = json.loads(saved.read_text())["data"]
    assert payload["mapping"]["group"]["roles"] == ["admin_role", "viewer"]
    assert saved.stat().st_mode & 0o077 == 0
    before_preview = saved.read_bytes()
    site.assert_unchanged()
    result = await flow.async_step_init({"action": "authentik_preview"})
    placeholders = result["description_placeholders"]
    assert "viewer" in placeholders["add"]
    assert "admin_role" not in unescape(placeholders["add"])
    warning = unescape(placeholders["warnings"])
    assert "Tessera skipped the admin role admin_role for Member" in warning
    assert "allow admin roles for Group" in warning
    assert "manual" in placeholders["manual"]
    assert "Unlinked" in placeholders["unlinked"]
    assert "Service" not in repr(placeholders)
    assert (
        "Owner" in placeholders["privileged"] and "Admin" in placeholders["privileged"]
    )
    assert "<img>" not in repr(placeholders)
    assert "https://example.com" not in repr(placeholders)
    assert "Owner" not in placeholders["add"]
    assert saved.read_bytes() == before_preview
    site.assert_unchanged()
    assert TOKEN not in repr(result) + caplog.text
    form = await flow.async_step_init({"action": "authentik_remove"})
    assert form["step_id"] == "authentik_remove"
    assert (await flow.async_step_authentik_remove({}))["type"] is (
        data_entry_flow.FlowResultType.CREATE_ENTRY
    )
    assert site.entry.data == {"other": "keep"}
    site.assert_unchanged()
    assert not saved.exists()


async def test_authentik_dialog_connect_failure_and_same_origin_token_reuse(site):
    """Reuse only a same-origin token and persist only a complete read."""
    site.fetch.side_effect = AuthentikError("incomplete")
    result = await connect(site)
    assert result["errors"] == {"base": "incomplete"}
    assert "directory" not in site.entry.data
    assert TOKEN not in repr(result)
    site.fetch.side_effect = None
    site.fetch.return_value = site.directory
    await connect(site)
    changed = DISCOVERY.replace("/ha/", "/other/")
    await connect(site, discovery=changed, token="")
    assert site.entry.data["directory"]["discovery_url"] == changed
    assert site.fetch.await_args.args[2] == TOKEN
    result = await connect(
        site, discovery=DISCOVERY.replace("example.com", "other.example.com"), token=""
    )
    assert result["errors"] == {"base": "auth_failed"}
    assert site.entry.data["directory"]["discovery_url"] == changed


async def test_authentik_dialog_marks_removed_roles_and_missing_groups(
    site, monkeypatch
):
    """Preview reports stale mapping references using the saved group label."""
    await connect(site)
    await map_group(site, ["viewer"])
    site.config["roles"].pop("viewer")

    async def changed_config(_hass):
        return site.config

    monkeypatch.setattr(config_flow, "async_load_preview_config", changed_config)
    site.fetch.side_effect = None
    site.fetch.return_value = DirectoryRead(
        ISSUER,
        Snapshot(site.directory.snapshot.accounts, (), True),
        site.directory.usernames,
        {},
        site.directory.service_accounts,
    )
    output = (await site.flow.async_step_authentik_preview())[
        "description_placeholders"
    ]
    assert "A role mapped to Group" in unescape(output["blocked"])
    assert "no longer exists. Edit or remove the mapping." in output["blocked"]
    assert "Tessera could not find Group" in unescape(output["warnings"])
    assert "Check your read permissions or remove the mapping." in output["warnings"]


async def test_authentik_dialog_rechecks_role_and_checks_mapping_write(
    site, monkeypatch
):
    """Removed roles and unconfirmed disk writes cannot complete the mapping."""
    await connect(site)
    await site.flow.async_step_authentik_map()
    await site.flow.async_step_authentik_map({"group_id": "group"})
    site.config["roles"].pop("viewer")

    async def changed_config(_hass):
        return site.config

    with monkeypatch.context() as change:
        change.setattr(config_flow, "async_load_preview_config", changed_config)
        form = await site.flow.async_step_authentik_roles({"roles": ["viewer"]})
    assert form["errors"] == {"base": "unknown_role"}
    assert not (site.path / "tessera.directory").exists()
    save = Store.async_save

    async def silent_write_failure(self, data):
        if self.key != "tessera.directory":
            await save(self, data)

    monkeypatch.setattr(Store, "async_save", silent_write_failure)
    result = await site.flow.async_step_authentik_roles({"roles": ["viewer"]})
    assert result["reason"] == "mapping_save_failed"
    assert not (site.path / "tessera.directory").exists()


async def test_raised_policy_write_keeps_saved_config_pending(site, monkeypatch):
    """A policy write that raises leaves the saved config marked for apply.

    HA raises write errors from 2027.1 on. The config is on disk by then, so the
    directory sync must still apply it.
    """
    job = Mock(spec=DirectorySync)
    monkeypatch.setitem(
        site.hass.data.setdefault("tessera", {}),
        site.entry.entry_id,
        {"directory_sync": job},
    )
    save = Store.async_save

    async def raise_policy_write(self, data):
        if self.key == "tessera.policy":
            raise WriteError("simulated write failure")
        await save(self, data)

    monkeypatch.setattr(Store, "async_save", raise_policy_write)
    with pytest.raises(WriteError):
        await site.flow._save_preview_finish(
            site.config, default_policy_data(), confirm_config=True
        )
    job.async_mark_apply_pending.assert_called_once_with()


@pytest.mark.parametrize(
    "contents",
    [
        b"invalid JSON",
        b"{}",
        b'{"version":1,"minor_version":1,"key":"tessera.directory","data":null}',
        b'{"version":1,"key":"tessera.directory","data":{"version":true}}',
    ],
)
async def test_authentik_invalid_mapping_preserved_until_explicit_remove(
    site, contents
):
    """HA's normal corrupt-file recovery must not rename or overwrite this file."""
    await connect(site)
    path = site.path / "tessera.directory"
    path.write_bytes(contents)
    with pytest.raises(MappingError, match=r"^mapping_invalid$"):
        await DirectoryStore(site.hass).async_load()
    assert (await site.flow.async_step_authentik_preview())[
        "reason"
    ] == "mapping_invalid"
    assert (await connect(site))["errors"] == {"base": "mapping_invalid"}
    assert path.read_bytes() == contents
    assert not list(site.path.glob("tessera.directory.corrupt.*"))
    await site.flow.async_step_authentik_remove()
    await site.flow.async_step_authentik_remove({})
    assert not path.exists()
    assert "directory" not in site.entry.data


async def test_authentik_changed_issuer_never_reuses_old_mappings(site):
    """Switching away and back cannot resurrect an issuer's old mappings."""
    await connect(site)
    await map_group(site, ["viewer"])
    site.fetch.side_effect = None
    new_issuer = ISSUER.replace("/ha/", "/other/")
    site.fetch.return_value = DirectoryRead(
        new_issuer,
        site.directory.snapshot,
        site.directory.usernames,
        site.directory.group_names,
        site.directory.service_accounts,
    )
    drift = await site.flow.async_step_authentik_preview()
    assert drift["reason"] == "issuer_mismatch"
    assert (site.path / "tessera.directory").exists()
    await connect(site)
    assert site.entry.data["directory"]["issuer"] == new_issuer
    assert not (site.path / "tessera.directory").exists()
    site.fetch.return_value = site.directory
    await connect(site)
    assert not (site.path / "tessera.directory").exists()


async def test_authentik_existing_options_preserve_directory_connection(
    site, monkeypatch
):
    """A failed role write and replacing options both preserve the connection."""
    await connect(site)
    config_before = (site.path / "tessera.config").read_bytes()
    monkeypatch.setattr(TesseraStore, "async_save_config", AsyncMock())
    result = await site.flow.async_step_add_role({"role_id": "another"})
    assert result["errors"] == {"base": "role_save_failed"}
    site.hass.config_entries.async_update_entry(site.entry, options={})
    assert site.entry.data["directory"]["token"] == TOKEN
    assert (site.path / "tessera.config").read_bytes() == config_before


async def test_authentik_remove_integration_deletes_directory_even_if_restore_fails(
    site, monkeypatch
):
    """Directory cleanup is also performed by the integration removal hook."""
    await connect(site)
    await map_group(site, ["viewer"])
    monkeypatch.setattr(
        tessera,
        "async_restore_removed_entry",
        AsyncMock(side_effect=HomeAssistantError("restore failed")),
    )
    with pytest.raises(HomeAssistantError, match="restore failed"):
        await tessera.async_remove_entry(site.hass, site.entry)
    assert not (site.path / "tessera.directory").exists()


async def test_authentik_preview_caps_each_list_and_renders_foreign_text_as_text(site):
    """Bound the preview and ensure names cannot produce HTML or links."""
    from markdown_it import MarkdownIt

    await connect(site)
    await map_group(site, ["viewer"])
    unlinked = {
        f"account-{index}": f"<img> [click](https://example.com)\n\x1b {'x' * 100}"
        for index in range(51)
    }
    site.fetch.side_effect = None
    site.fetch.return_value = DirectoryRead(
        ISSUER,
        Snapshot(
            (
                *site.directory.snapshot.accounts,
                *(Account(key, True, frozenset()) for key in unlinked),
            ),
            site.directory.snapshot.groups,
            True,
        ),
        {**site.directory.usernames, **unlinked},
        site.directory.group_names,
        site.directory.service_accounts,
    )
    result = await site.flow.async_step_authentik_preview()
    output = result["description_placeholders"]["unlinked"]
    assert "(50/52)" in output
    assert len(output.splitlines()) == 51
    html = MarkdownIt("commonmark").render(output)
    assert "<img>" not in html and "<a " not in html
    assert "&lt;img&gt;" in html
    assert "\x1b" not in html and "x" * 81 not in html


async def test_authentik_mapping_reopens_with_saved_values_and_empty_clears(site):
    """Current role choices are prefilled and the explicit admin opt-in is honored."""
    await connect(site)
    await map_group(site, ["viewer", "admin_role"], allow_admin=True)
    await site.flow.async_step_authentik_map()
    form = await site.flow.async_step_authentik_map({"group_id": "group"})
    defaults = {key.schema: key.default() for key in form["data_schema"].schema}
    assert defaults == {"roles": ["admin_role", "viewer"], "allow_admin": True}
    preview = await site.flow.async_step_authentik_preview()
    assert "admin_role" in unescape(preview["description_placeholders"]["add"])
    await map_group(site, [])
    data = await DirectoryStore(site.hass).async_load()
    assert data is not None and not data.groups
    preview = await site.flow.async_step_authentik_preview()
    assert preview["description_placeholders"]["add"] == "None"


async def test_authentik_unconfirmed_remove_keeps_connection(site, monkeypatch):
    """A failed unlink must not discard the only route back to the mapping."""
    await connect(site)
    await map_group(site, ["viewer"])
    before = (site.path / "tessera.directory").read_bytes()
    await site.flow.async_step_authentik_remove()
    monkeypatch.setattr(Store, "async_remove", AsyncMock())
    failed = await site.flow.async_step_authentik_remove({})
    assert failed["reason"] == "mapping_save_failed"
    assert site.entry.data["directory"]["token"] == TOKEN
    assert (site.path / "tessera.directory").read_bytes() == before


async def test_authentik_stale_remove_confirmation_keeps_reconnected_entry(site):
    """An older removal form cannot discard a connection just replaced."""
    await connect(site)
    await site.flow.async_step_authentik_remove()
    await connect(site, token="replacement-token")
    failed = await site.flow.async_step_authentik_remove({})
    assert failed["reason"] == "directory_changed"
    assert site.entry.data["directory"]["token"] == "replacement-token"


@pytest.mark.parametrize(
    "contents",
    [
        b"corrupt config JSON",
        b'{"version":1,"minor_version":5,"key":"tessera.config","data":{}}',
    ],
)
async def test_authentik_preview_does_not_repair_or_migrate_local_model(site, contents):
    """The preview leaves invalid or unsupported local configuration untouched."""
    await connect(site)
    config_path = site.path / "tessera.config"
    original = config_path.read_bytes()
    try:
        config_path.write_bytes(contents)
        result = await site.flow.async_step_authentik_preview()
        assert result["reason"] == "directory_local_invalid"
        assert config_path.read_bytes() == contents
        assert not list(site.path.glob("tessera.config.corrupt.*"))
    finally:
        config_path.write_bytes(original)


async def test_authentik_connection_through_ha_options_manager(site, monkeypatch):
    """Home Assistant finishes the real options flow without updating its options."""
    from homeassistant import config_entries

    monkeypatch.setattr(
        config_entries,
        "_async_get_flow_handler",
        AsyncMock(return_value=config_flow.TesseraConfigFlow),
    )
    manager = site.hass.config_entries.options
    menu = await manager.async_init(site.entry.entry_id)
    flow_id = menu["flow_id"]
    form = await manager.async_configure(flow_id, {"action": "authentik_connect"})
    assert form["step_id"] == "authentik_connect"
    done = await manager.async_configure(
        flow_id, {"discovery_url": DISCOVERY, "token": TOKEN}
    )
    assert done["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert TOKEN not in repr(done)
    assert site.entry.data["directory"]["token"] == TOKEN
    assert site.entry.options == {"keep": True}
    await site.hass.async_block_till_done()
    site.assert_unchanged()


async def test_authentik_preview_links_and_plans_in_executor(site, monkeypatch):
    """Copy HA state on the loop, then link and plan using plain data."""
    from threading import get_ident

    from custom_components.tessera.directory import preview

    loop_thread = get_ident()
    calls = []
    link_accounts = preview.link_accounts
    plan_sync = preview.plan_sync

    def link(issuer, accounts, users, providers):
        assert get_ident() != loop_thread
        assert isinstance(users, tuple) and isinstance(providers, frozenset)
        assert all(
            isinstance(user.credentials, tuple)
            and all(not isinstance(cred, Credentials) for cred in user.credentials)
            for user in users
        )
        calls.append("link")
        return link_accounts(issuer, accounts, users, providers)

    def plan(inputs):
        assert get_ident() != loop_thread
        with pytest.raises(TypeError):
            inputs.by_user["changed"] = frozenset()
        calls.append("plan")
        return plan_sync(inputs)

    monkeypatch.setattr(preview, "link_accounts", link)
    monkeypatch.setattr(preview, "plan_sync", plan)
    await connect(site)
    await map_group(site, ["viewer"])
    result = await site.flow.async_step_authentik_preview()
    assert "viewer" in result["description_placeholders"]["add"]
    assert calls[0] == "link" and "plan" in calls


@pytest.mark.parametrize("action", ["keep", "remove"])
async def test_authentik_missing_group_can_only_be_kept_or_removed(site, action):
    """A missing group stays selectable even if its old role is gone."""
    site.hass.config.language = "de"
    await connect(site)
    await map_group(site, ["viewer"])
    path = site.path / "tessera.directory"
    saved = path.read_bytes()
    config_path = site.path / "tessera.config"
    original_config = config_path.read_bytes()
    config = json.loads(original_config)
    del config["data"]["roles"]["viewer"]
    empty = replace(
        site.directory,
        snapshot=replace(site.directory.snapshot, groups=()),
        group_names={},
    )
    site.fetch.side_effect = None
    site.fetch.return_value = empty
    try:
        config_path.write_text(json.dumps(config))
        form = await site.flow.async_step_authentik_map()
        selector = next(iter(form["data_schema"].schema.values()))
        assert selector.config["options"] == [
            {"value": "group", "label": "Group <img> (fehlt in Authentik)"}
        ]
        form = await site.flow.async_step_authentik_map({"group_id": "group"})
        assert form["step_id"] == "authentik_missing_group"
        for forged in ({"action": "extend"}, {"action": "keep", "roles": ["manual"]}):
            denied = await site.flow.async_step_authentik_missing_group(forged)
            assert denied["errors"] == {"base": "invalid"}
            assert path.read_bytes() == saved
        done = await site.flow.async_step_authentik_missing_group({"action": action})
        assert done["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
        if action == "keep":
            assert path.read_bytes() == saved
        else:
            assert json.loads(path.read_bytes())["data"]["mapping"] == {}
            assert (await site.flow.async_step_authentik_map())[
                "reason"
            ] == "directory_no_groups"
    finally:
        config_path.write_bytes(original_config)


@pytest.mark.parametrize(
    ("language", "empty", "uncomputed", "denied", "blocked"),
    [
        ("de", "Keine", "Nicht berechnet", "Admin-Rolle", "fehlt in Authentik"),
        ("en", "None", "Not calculated", "admin role", "is missing in Authentik"),
    ],
)
async def test_authentik_preview_translates_warnings_and_lists(
    site, language, empty, uncomputed, denied, blocked
):
    """Show readable warnings with names and put a block ahead of the lists."""
    site.hass.config.language = language
    await connect(site)
    await map_group(site, ["viewer", "admin_role"])
    flow = site.flow
    normal = (await flow.async_step_authentik_preview())["description_placeholders"]
    warnings = unescape(normal["warnings"])
    assert "Owner" in warnings
    assert all(value in warnings for value in (denied, "Member", "admin_role", "Group"))
    assert "admin_not_allowed" not in warnings and "unmanageable_user" not in warnings
    assert normal["blocked"] == ""
    await map_group(site, [])
    assert (await flow.async_step_authentik_preview())["description_placeholders"][
        "add"
    ] == empty

    directory = site.directory
    accounts = tuple(
        (
            replace(account, group_ids=frozenset({"gone"}))
            if account.subject == "member"
            else account
        )
        for account in directory.snapshot.accounts
    )
    site.fetch.side_effect = None
    site.fetch.return_value = replace(
        directory, snapshot=replace(directory.snapshot, accounts=accounts)
    )
    preview = (await flow.async_step_authentik_preview())["description_placeholders"]
    assert blocked in preview["blocked"]
    assert "unknown_group" not in preview["blocked"]
    for field in (
        "add",
        "existing",
        "manual",
        "unlinked",
        "ambiguous",
        "inactive",
        "privileged",
        "warnings",
    ):
        assert preview[field] == uncomputed
    translation = "de.json" if language == "de" else "en.json"
    language_file = Path(config_flow.__file__).parent / "translations" / translation
    template = json.loads(language_file.read_text())["options"]["step"][
        "authentik_preview"
    ]["description"]
    assert template.index("{blocked}") < template.index("{add}")


async def test_authentik_preview_lists_new_existing_and_local_roles(site):
    """Each role appears in exactly its applicable category."""
    await connect(site)
    await map_group(site, ["viewer", "manual"])
    result = (await site.flow.async_step_authentik_preview())[
        "description_placeholders"
    ]
    assert "viewer" in result["add"] and "manual" not in result["add"]
    assert "manual" in result["existing"] and "viewer" not in result["existing"]
    assert "manual" not in result["manual"]
    await map_group(site, ["viewer"])
    result = (await site.flow.async_step_authentik_preview())[
        "description_placeholders"
    ]
    assert "manual" in result["manual"] and "manual" not in result["existing"]


@pytest.mark.parametrize("action", ["connect", "map", "remove", "map_save"])
async def test_authentik_cancelled_options_flow_never_writes(site, monkeypatch, action):
    """Abort a real HA flow during the fetch, lock wait, or last disk read."""
    monkeypatch.setattr(
        config_entries,
        "_async_get_flow_handler",
        AsyncMock(return_value=config_flow.TesseraConfigFlow),
    )
    await connect(site)
    await map_group(site, ["viewer"])
    path = site.path / "tessera.directory"
    saved, entry_data = path.read_bytes(), dict(site.entry.data)
    manager = site.hass.config_entries.options
    flow_id = (await manager.async_init(site.entry.entry_id))["flow_id"]
    route = action.removesuffix("_save")
    await manager.async_configure(flow_id, {"action": "authentik_" + route})
    if route == "map":
        await manager.async_configure(flow_id, {"group_id": "group"})

    started, release = asyncio.Event(), asyncio.Event()
    if action == "connect":

        async def read(*_args):
            started.set()
            await release.wait()
            return replace(site.directory, issuer=ISSUER.replace("/ha/", "/other/"))

        site.fetch.side_effect = read
        submitted = {"discovery_url": DISCOVERY, "token": "replacement-token"}
        task = asyncio.create_task(manager.async_configure(flow_id, submitted))
        await asyncio.wait_for(started.wait(), timeout=5)
        manager.async_abort(flow_id)
        release.set()
    elif action == "map_save":
        load = DirectoryStore.async_load
        reads = 0

        async def load_before_save(store):
            nonlocal reads
            reads += 1
            if reads == 2:
                started.set()
                await release.wait()
            return await load(store)

        monkeypatch.setattr(DirectoryStore, "async_load", load_before_save)
        task = asyncio.create_task(
            manager.async_configure(flow_id, {"roles": ["manual"]})
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        manager.async_abort(flow_id)
        release.set()
    else:
        submitted = {"roles": ["manual"]} if action == "map" else {}
        async with mutation_lock(site.hass):
            task = asyncio.create_task(manager.async_configure(flow_id, submitted))
            await asyncio.sleep(0)
            assert not task.done()
            manager.async_abort(flow_id)
    try:
        result = await task
    except data_entry_flow.UnknownFlow:
        pass
    else:
        assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert site.entry.data == entry_data
    assert path.read_bytes() == saved
    site.assert_unchanged()


async def test_authentik_preview_distinguishes_ambiguous_and_inactive_accounts(site):
    """Ambiguity is named and inactive linked accounts get no role proposal."""
    site.hass.config.language = "en"
    await connect(site)
    await map_group(site, ["viewer"])
    second = await site.hass.auth.async_create_user(
        "Second", group_ids=["system-users"]
    )
    await site.hass.auth.async_link_user(second, credential("member"))
    directory = site.directory
    accounts = tuple(
        (
            replace(account, active=False, group_ids=frozenset({"group"}))
            if account.subject == "admin"
            else account
        )
        for account in directory.snapshot.accounts
    )
    site.fetch.side_effect = None
    site.fetch.return_value = replace(
        directory, snapshot=replace(directory.snapshot, accounts=accounts)
    )
    result = (await site.flow.async_step_authentik_preview())[
        "description_placeholders"
    ]
    assert "Unlinked" in result["unlinked"]
    assert "Member" not in result["unlinked"]
    assert "Member" in result["ambiguous"]
    warnings = unescape(result["warnings"])
    assert (
        "Member" in warnings
        and "Second" in warnings
        and "ambiguous_identity" not in warnings
    )
    assert "Admin" in result["inactive"]
    assert "no role is proposed" in result["inactive"]
    assert "Admin" not in result["add"]
    await site.hass.async_block_till_done()


async def test_authentik_preview_names_unknown_status_and_keeps_future_code(
    site, monkeypatch
):
    """Describe a named warning and show an unfamiliar code with a neutral sentence."""
    from custom_components.tessera.directory import preview

    site.hass.config.language = "de"
    await connect(site)
    await map_group(site, ["viewer"])
    directory = site.directory
    accounts = tuple(
        replace(account, active=None) if account.subject == "member" else account
        for account in directory.snapshot.accounts
    )
    site.fetch.side_effect = None
    site.fetch.return_value = replace(
        directory, snapshot=replace(directory.snapshot, accounts=accounts)
    )
    plan_sync = preview.plan_sync

    def plan_with_future_warning(inputs):
        plan = plan_sync(inputs)
        return replace(plan, warnings=(*plan.warnings, "future_warning"))

    monkeypatch.setattr(preview, "plan_sync", plan_with_future_warning)
    result = await site.flow.async_step_authentik_preview()
    warnings = unescape(result["description_placeholders"]["warnings"])
    assert "Tessera konnte den Aktiv-Status von Member nicht prüfen." in warnings
    assert "Sieh in Authentik nach." in warnings
    assert (
        "Prüfe diesen Hinweis und starte den Probelauf erneut. (future_warning)"
        in warnings
    )
    assert "active_unknown" not in warnings


async def test_authentik_enabled_mapping_blocks_removal_and_issuer_change(site):
    """Existing S2 options cannot drop a mapping used by the loaded sync."""
    await connect(site)
    await map_group(site, ["viewer"])
    store = DirectoryStore(site.hass)
    mapping = await store.async_load()
    await store.async_save(replace(mapping, enabled=True, initialized=True))
    await site.flow.async_step_authentik_remove()
    result = await site.flow.async_step_authentik_remove({})
    assert result["reason"] == "directory_in_use"
    assert await store.async_load() == replace(mapping, enabled=True, initialized=True)
    issuer = "https://example.com/application/o/other/"
    site.fetch.side_effect = None
    site.fetch.return_value = replace(site.directory, issuer=issuer)
    result = await connect(site, discovery=issuer + ".well-known/openid-configuration")
    assert result["reason"] == "directory_in_use"
    assert site.entry.data["directory"]["issuer"] == ISSUER
    assert (await store.async_load()).enabled


async def test_authentik_actions_without_connection_explain_how_to_connect(site):
    """Explain how to set up a connection when the chosen action needs one."""
    assert (await site.flow.async_step_authentik_map())[
        "reason"
    ] == "directory_not_connected"
    assert (await site.flow.async_step_authentik_preview())[
        "reason"
    ] == "directory_not_connected"
    await site.flow.async_step_authentik_remove()
    assert (await site.flow.async_step_authentik_remove({}))[
        "reason"
    ] == "directory_not_connected"
