"""Translation contracts and presentation of Tessera's status messages."""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path
from string import Formatter
from typing import get_args

import custom_components
import pytest
from custom_components import tessera
from custom_components.tessera.config_flow import status_placeholders
from custom_components.tessera.const import DOMAIN
from custom_components.tessera.mode_manager import BlockReason
from custom_components.tessera.runtime_state import Reason
from custom_components.tessera.transaction import Failure, Status
from custom_components.tessera.write_plan import Refusal
from homeassistant import loader
from homeassistant.core import HomeAssistant

ROOT = Path(tessera.__file__).parent
TRANSLATIONS = ("strings.json", "translations/en.json", "translations/de.json")


def _strings(path: str) -> dict:
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def _placeholders(node: str | dict, path: tuple[str, ...] = ()) -> dict:
    if isinstance(node, dict):
        return {
            key: fields
            for name, child in node.items()
            for key, fields in _placeholders(child, (*path, name)).items()
        }
    assert node.strip(), ".".join(path)
    return {path: {field for _, field, _, _ in Formatter().parse(node) if field}}


def test_tessera_translation_keys_and_placeholders_match() -> None:
    """Every German string covers the same keys and placeholders as English."""
    expected = _placeholders(_strings(TRANSLATIONS[0]))
    for path in TRANSLATIONS[1:]:
        assert _placeholders(_strings(path)) == expected, path


@pytest.mark.parametrize("path", TRANSLATIONS)
def test_translation_keys_follow_ha_schema(path: str) -> None:
    """Keep every translation key in the HA integration schema."""

    def check_keys(obj: dict) -> dict:
        for key in obj:
            assert re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?", key), key
        return obj

    data = json.loads((ROOT / path).read_text(encoding="utf-8"), object_hook=check_keys)
    assert data.keys() <= {
        "config",
        "options",
        "selector",
        "services",
        "issues",
        "exceptions",
    }
    for name in ("status_mode", "status_effective", "status_panel", "status_reason"):
        assert data["selector"][name].keys() == {"options"}


def _reason_literals(module: str, arguments: dict[str, int]) -> set[str]:
    """Collect diagnostic code literals where results and status are built."""
    tree = ast.parse((ROOT / f"{module}.py").read_text(encoding="utf-8"))
    return {
        literal.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        if (name := getattr(node.func, "id", getattr(node.func, "attr", "")))
        in arguments
        if len(node.args) > arguments[name]
        for argument in [node.args[arguments[name]]]
        for literal in (
            argument.values if isinstance(argument, ast.BoolOp) else [argument]
        )
        if isinstance(literal, ast.Constant)
        and isinstance(literal.value, str)
        and re.fullmatch(r"[a-z0-9_]+(?::[a-z0-9_]+)?", literal.value)
    }


def test_status_reason_codes_have_translations() -> None:
    """Include explicit results, startup decisions, plan refusals and retry codes."""
    restore_tree = ast.parse((ROOT / "restore_run.py").read_text(encoding="utf-8"))
    skipped_users = {
        node.value.value
        for node in ast.walk(restore_tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        and any(
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and target.value.id == "skipped"
            for target in node.targets
        )
    }
    expected = (
        set(get_args(Reason.__value__))
        | set(get_args(Failure.__value__))
        | set(get_args(Refusal.__value__))
        | (set(get_args(Status.__value__)) - {"committed", "unchanged"})
        | {f"blocked:{reason}" for reason in get_args(BlockReason)}
        | _reason_literals("transaction", {"TransactionResult": 1})
        | _reason_literals("restore_run", {"RestoreResult": 1})
        | _reason_literals(
            "controller",
            {
                "_unknown": 0,
                "_blocked": 0,
                "_publish": 1,
                "_issue": 1,
                "RestoreResult": 1,
            },
        )
        | _reason_literals("config_flow", {"_abort_unapplied": 1})
        | skipped_users
        | {"restore_pending", "status_unavailable"}
    )
    for path in TRANSLATIONS:
        translated = _strings(path)["selector"]["status_reason"]["options"]
        missing = {
            reason
            for reason in expected
            if reason.replace("-", "-h").replace(":", "-c") not in translated
        }
        assert not missing, (path, sorted(missing))


@pytest.mark.asyncio
async def test_ha_loads_german_status_and_keeps_unknown_reason(
    hass: HomeAssistant,
) -> None:
    """Exercise Home Assistant's actual custom translation loader."""
    integration = await hass.async_add_executor_job(
        loader.Integration.resolve_from_root, hass, custom_components, DOMAIN
    )
    assert integration is not None
    hass.data[loader.DATA_CUSTOM_COMPONENTS] = {DOMAIN: integration}
    hass.config.language = "de"

    assert await status_placeholders(hass, "restore_pending", "restart_required") == {
        "effective": "Zurücksetzen noch unbestätigt (restore_pending)",
        "reason": (
            "Die Rechte sind zurückgesetzt. Prüfe sie nach dem nächsten HA-Neustart "
            "kurz in Home Assistant. Danach kannst du diesen Hinweis ignorieren. "
            "(restart_required)"
        ),
    }
    blocked = await status_placeholders(hass, "stale", "blocked:d9")
    assert "Vorabprüfung" in blocked["reason"]
    assert blocked["reason"].endswith("(blocked:d9)")
    assert (await status_placeholders(hass, "unknown", "blocked-cd9"))[
        "reason"
    ] == "(blocked-cd9)"
    assert (await status_placeholders(hass, "unknown", "future_reason"))["reason"] == (
        "(future_reason)"
    )


def test_panel_renders_state_alerts_and_escapes_account_names() -> None:
    """Exercise the standalone panel's status and row rendering in Node."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable")
    subprocess.run(
        [
            node,
            "-",
            str(ROOT),
        ],
        input=r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = process.argv[2];
const lang = JSON.parse(fs.readFileSync(path.join(root, "translations/de.json")));
let Panel;
global.HTMLElement = class { attachShadow() {} };
global.customElements = { define: (_name, klass) => { Panel = klass; } };
const script = fs.readFileSync(path.join(root, "static/tessera-panel.js"), "utf8");
vm.runInThisContext(script);
const panel = new Panel();
for (const [section, { options }] of Object.entries(lang.selector)) {
  for (const [key, value] of Object.entries(options)) {
    const path = `component.tessera.selector.${section}.options.${key}`;
    panel._statusStrings[path] = value;
  }
}
panel._data = {
  status: {
    desired_mode: "enforce", effective: "enforced", reason: null, suspended: 0,
  },
  suspended: {
    area: ["kitchen"], floor: ["floor-1"], label: ["cozy"], entity: ["light.one"],
  },
};
assert.match(panel._statusTemplate(), /role="status"/);
assert.doesNotMatch(panel._statusTemplate(), /globalem Leserecht/);
panel._data.directory = { enabled: false, state: "off", managed_users: 0 };
assert.doesNotMatch(panel._statusTemplate(), /Verzeichnisabgleich/);
Object.assign(panel._data.directory, {
  enabled: true, state: "waiting_approval", reason: "bulk_removal",
  waiting: "bulk_removal", managed_users: 4, last_success: "2026-12-28T15:00:00Z",
});
const waiting = panel._statusTemplate();
assert.match(waiting, /wartet auf deine Freigabe/);
assert.match(waiting, /Viele Personen würden Rollen verlieren/);
assert.match(waiting, /Letzter erfolgreicher Abgleich/);
assert.match(waiting, /Konten mit verwalteten Rollen: 4/);
assert.doesNotMatch(waiting, /bulk_removal|waiting_approval/);
assert.match(waiting, /role="alert"/);
panel._data.directory.reason = "<future_reason>";
assert.match(panel._statusTemplate(), /Tessera-Optionen oder die Reparaturhinweise/);
assert.doesNotMatch(panel._statusTemplate(), /future_reason/);
delete panel._data.directory;
panel._data.status.global_read_users = 2;
assert.match(panel._statusTemplate(), /Konten mit globalem Leserecht: 2/);
assert.match(panel._statusTemplate(), /role="alert"/);
Object.assign(panel._data.status, {
  effective: "stale", reason: "<future>", suspended: 4,
});
panel._data.admin_unclear_users = [{ id: "one", name: "<Admin>" }];
const stale = panel._statusTemplate();
assert.match(stale, /role="alert"/);
assert.match(stale, /Entzüge und neue Konten sind noch nicht berücksichtigt\./);
assert.match(stale, /\(&lt;future&gt;\)/);
assert.match(stale, /&lt;Admin&gt;/);
assert.doesNotMatch(stale, /<Admin>/);
assert.match(stale, /Ausgesetzte Rechte: 4/);
panel._data.status.reason = "blocked:d9";
assert.match(panel._statusTemplate(), /Vorabprüfung/);
assert.match(panel._statusTemplate(), /\(blocked:d9\)/);
assert.match(panel._areaRow({ id: "kitchen", name: "Kitchen" }, []), /Ausgesetzt/);
const floor = { id: "floor-1", name: "Floor", areas: [] };
assert.match(panel._floorRow(floor, []), /Ausgesetzt/);
assert.match(panel._labelRow({ id: "cozy", name: "Cozy" }, []), /Ausgesetzt/);
panel._data.entities_by_area = { kitchen: ["light.one"] };
assert.match(panel._entityRow({ id: "kitchen" }, 0), /Ausgesetzt/);
Object.assign(panel._data.status, {
  desired_mode: "off", effective: "restore_pending", reason: "restart_required",
});
assert.match(panel._statusTemplate(), /Die Rechte sind zurückgesetzt/);
assert.match(panel._statusTemplate(), /\(restart_required\)/);
""",
        check=True,
        text=True,
        capture_output=True,
        timeout=10,
    )


def test_visible_panel_refreshes_status_without_replacing_active_input() -> None:
    """Poll visible status, keep the current matrix, and release the timer."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable")
    subprocess.run(
        [node, "-", str(ROOT)],
        input=r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
let Panel, poll, cleared;
let refreshes = 0, renders = 0, statusHtml = "", statusWrites = 0;
global.HTMLElement = class {
  attachShadow() {}
  getClientRects() { return [1]; }
};
global.customElements = { define: (_name, klass) => { Panel = klass; } };
global.document = { visibilityState: "visible" };
global.setInterval = (callback, ms) => {
  assert.equal(ms, 30000);
  poll = callback;
  return 42;
};
global.clearInterval = (id) => { cleared = id; };
require(path.join(process.argv[2], "static/tessera-panel.js"));
(async () => {
  const panel = new Panel();
  panel.isConnected = true;
  panel.shadowRoot = {
    getElementById: () => ({
      set innerHTML(value) { statusHtml = value; statusWrites++; },
    }),
  };
  panel._render = () => { renders++; };
  panel._hass = { connection: { sendMessagePromise: async (message) => {
    assert.equal(message.type, "tessera/matrix/get");
    refreshes++;
    return {
      status: { desired_mode: "enforce", effective: "stale", suspended: 2 },
      directory: { enabled: true, state: "ok", managed_users: 3 },
    };
  } } };
  panel._data = {
    status: { desired_mode: "enforce", effective: "enforced" }, grants: {},
  };
  const existing = panel._data.grants;
  panel.connectedCallback();
  panel._pending = "area::role";
  await poll();
  assert.equal(refreshes, 0);
  panel._pending = "";
  document.visibilityState = "hidden";
  await poll();
  assert.equal(refreshes, 0);
  document.visibilityState = "visible";
  await poll();
  assert.equal(refreshes, 1);
  assert.match(statusHtml, /role="alert"/);
  assert.match(statusHtml, /stale/i);
  assert.match(statusHtml, /Accounts with managed roles: 3/);
  await poll();
  assert.equal(refreshes, 2);
  assert.equal(statusWrites, 1);
  assert.equal(panel._data.grants, existing);
  assert.equal(renders, 0);
  panel.disconnectedCallback();
  assert.equal(cleared, 42);
})().catch((err) => { console.error(err); process.exitCode = 1; });
""",
        check=True,
        text=True,
        capture_output=True,
        timeout=10,
    )
