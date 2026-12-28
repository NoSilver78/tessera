# Tessera

> Role-based access control (RBAC) for Home Assistant — *Read / Control* × **Role** × **Area**.

[Deutsch](README.de.md) · **English**

Tessera is a standalone permission system for Home Assistant. It closes a gap that has been open for
years: HA only has three fixed system groups, no UI for fine-grained rights, and a hard owner bypass.
Tessera compiles declarative policies (**role × area × action**) into **native** HA
`PolicyPermissions` and writes them — **in `enforce` mode** — into the Home Assistant auth store.
**No monkeypatch, no core fork.**

> ⚠️ **Security-critical integration.** Tessera changes who can see and do what in your Home Assistant
> instance. In `enforce` mode Tessera **actively writes** to the HA auth store. Read the
> **[security model](#security-model-honest)** below before you enable `enforce` — and note the
> **[project status](#project-status)**: enforcement is built, wired, and **proven in a live instance**
> (dev E2E + running operation); broad testing across many setups is still pending.
> **Start with `monitor` anyway**, review the computed verdicts, and only then move deliberately to `enforce`.

## What Tessera does

- **Declarative policies** — roles × areas × actions. Per area × role you grant, in the panel,
  **Read** (view) and/or **Control** (operate); a third level **change** corresponds to HA's global
  `is_admin` (see [security model](#security-model-honest)).
- **Compiler** — translates policies into native HA `PolicyPermissions` (expands areas, floors and
  labels to entity IDs, including the area-less direct entities that HA's `area_ids` alone misses).
- **Linter** — checks policies for conflicts and gaps before applying.
- **Memberships** — local roles per HA account (`by_user`), optionally kept in sync with **Authentik
  groups** (off by default, with a preview). `by_group` is stored and has no effect; preflight counts
  these mappings in `inactive_group_mappings`.
- **Admin panel** "Tessera" in the HA sidebar (administrators only), with a `Bereiche ↔ Labels`
  toggle between two boards: an **Area-Board** (per role the provenance columns **Floor | Area**,
  clickable to set grants, a double-grant marker, expandable to entity level) and a **Labels board**
  — labels as rows with an editable cell per role, expandable to the entities a label resolves to.
- **Three operating modes** with a non-intrusive default — see below.

## How Tessera relates to other approaches

Tessera is not the first attempt to bring per-user rights to Home Assistant — which is good news:
it means the need is real. There are several alternatives, and Tessera
deliberately takes a different path. The honest comparison:

| | **Enforcement mechanism** | **Scoping model** | **Labels** |
|---|---|---|---|
| **Tessera** | **Native** HA `PolicyPermissions`, written into the auth store — **no monkeypatch, no core fork**; Apply with preflight and journal | **Area / Floor as a first-class axis** × role × *view / operate / change* | **Living dimension** — label × role; entities that match a label later are re-resolved on the next compile |
| [`SamAthanas/user-rbac`](https://github.com/SamAthanas/user-rbac) | Middleware that **intercepts / patches core service calls** (its own README notes this may break on HA updates) | role × domain / entity, action-level | — |
| [`Darkdragon14/ha-access-control-manager`](https://github.com/Darkdragon14/ha-access-control-manager) | Native HA group permissions | group × entity, read / write | one-shot bulk helper (per its README, later entities with the same label do **not** inherit automatically) |
| [`FezVrasta/ha-rbac`](https://github.com/FezVrasta/ha-rbac) | Proxy in front of Home Assistant (alpha according to the project) | — | — |

**Why you might pick Tessera:**

- **It doesn't patch Home Assistant core.** Rights are compiled into HA's *native* group
  `PolicyPermissions`. Set `off` before disabling or removing Tessera and verify the outcome.
  The [guide](docs/GUIDE.md#uninstall--restore) also covers manual recovery.
- **Areas and floors are the primary axis**, not an afterthought on top of entities — grants read
  the way you think about your house.
- **Labels stay live.** A label grant is re-resolved on every compile, so an entity you tag next
  month is covered without re-touching the grant.
- **Non-intrusive by default.** `off → monitor → enforce`: you *watch* the computed verdicts before
  anything is ever written, behind a fail-closed gate sequence with an immutable snapshot and
  automatic restore.

If you want simple action-blocking today and don't mind an interception layer, `user-rbac` is
popular and mature. If you already manage HA groups by hand, `ha-access-control-manager` fits that
grain. Tessera is for you if you want **area-centric, declarative rights compiled into native HA
permissions, with a safe monitor-first rollout.**

## Project status

**Published (v0.10.0) · in the HACS default store · `enforce` dev-proven and active in a live instance · broad multi-setup testing wanted.**

See the [changelog](CHANGELOG.md) for what has changed.

| Building block | Status |
|---|---|
| **Core** (store · compiler · linter · schema · config flow) | ✅ working |
| **Monitor** (read-only preview + matrix panel) | ✅ working |
| **Enforce machinery** (plan · bindings · write+guards · restore/recovery) | ✅ built, adversarially gated |
| **Enforce wiring** (`mode=enforce` goes live) | ✅ wired — `mode=enforce` writes native auth; status shows requested and effective mode |
| **Area-Board panel** (Floor\|Area provenance · double marker · entity expand · Area+Floor editable) | ✅ working |
| **End-to-end against a dev instance + live operation** | ✅ dev E2E run + live `enforce` verified; **broad multi-setup soak wanted** |
| **HACS enablement** (`hacs.json` · HACS+hassfest CI · brand icon) | ✅ done |
| **HACS** (public · tagged releases) | ✅ v0.2.0–v0.10.0 · **in the HACS default store** since 2026-10-18 ([hacs/default#8877](https://github.com/hacs/default/pull/8877)) |

The whole story — vision, phases, what comes next, and **where help is most useful** — is in the
**[ROADMAP](ROADMAP.md)** and in **[CONTRIBUTING](CONTRIBUTING.md)**.

## Full guide

Complete **setup & usage** — installation, operating modes, roles/grants/memberships, the Area-Board
panel, `enforce` with preflight, a prominent **"things to watch out for"** section (version guard /
HA updates!), troubleshooting and FAQ — with screenshots:

**📖 [English](docs/GUIDE.md) · [Deutsch](docs/GUIDE.de.md)**

## Installation (HACS)

> Tessera is **in the HACS default store** (since 2026-10-18): open **HACS → Integrations**, search
> for **Tessera**, download it, restart Home Assistant, then add the integration. Current release:
> **v0.10.0**.
>
> The custom-repository path below still works and stays documented — use it to pin a specific
> release or if your HACS has not picked up the store entry yet:

1. Open HACS → three-dot menu top right → **Custom repositories**.
2. URL: `https://github.com/NoSilver78/tessera` · category: **Integration** → **ADD**.
3. Select Tessera in the HACS list and download it.
4. **Restart Home Assistant.**
5. **Settings → Devices & Services → Add Integration → Tessera**.

**Tested HA lines:** Home Assistant **2026.7.x–2026.12.x** (latest validated release **2026.12.0**,
see [version guard](#version-guard-private-ha-apis)). The guard accepts patches on validated lines
and blocks new enforce writes on other monthly releases.

## Security model (honest)

Tessera has three operating modes. **The default is non-intrusive.**

| Mode | Effect |
|---|---|
| `off` | Releases Tessera bindings and stops preview and enforcement. |
| `monitor` | Restores bindings when leaving `enforce`. Then computes the preview and shows deviations in the panel and logs. |
| `enforce` | Tessera **writes** the compiled permissions into the HA auth store (native group `PolicyPermissions` + rebind of `group_ids`) and really intervenes in access. |

> **Current state:** `enforce` writes native auth state after the HA version check, compilation,
> the [D9 gate](docs/GUIDE.md#the-d9-gate), lint, a lockout check and a confirmed snapshot.
> A blocked first apply may fall back to `monitor`. With running `enforce`, the last applied
> permissions remain in effect and Tessera reports `stale`. A failed apply rolls back to its prior
> state. Broad practical testing is still pending (see [ROADMAP](ROADMAP.md)).
> Start with `monitor`, review the preview and then deliberately switch to `enforce`.

### Allow-only model
Tessera grants permissions additively. Native HA administrator rights remain in effect. Tessera can
revoke administrator rights it demonstrably granted. Apply skips owners and system accounts.
HA accounts in `system-read-only` retain read access to every entity. The panel and preflight show
how many accounts are affected.

### Documented leak paths (known limits)
- **Read surfaces:** Camera streams, templates, logbook, statistics, media, registries, dashboard
  content over WebSocket and Assist may expose information beyond the matrix. HA filters history
  by entity read permission.
- **Actions:** Moving to-do items, starting scripts, automations that run without user context, and
  services without an entity target can fall outside entity-level checks.
- **Active connections:** An access revocation does not automatically close open connections.

> Tessera helps prevent unintended use. For the limits of data isolation, see
> [SECURITY.md](SECURITY.md#bekannte-grenzen-kein-bug--by-design-dokumentiert).

### Version guard (private HA APIs)
Tessera writes partly through **private/undocumented HA auth APIs** for which Home Assistant gives
**no** stability guarantee — they can break between releases. Protection:

- **Active protection (runtime guard):** `SUPPORTED_HA_AUTH_FEATURES` permits **2026.7 through
  2026.12**, including patch releases. On an unvalidated monthly release, applied permissions remain
  and status is `stale`. `off` uses the public auth API. Check the restored rights after the next
  HA restart (see [guide](docs/GUIDE.md#the-version-guard-and-ha-updates)).
- An additional `hacs.json` pin of the minimum HA version is **deliberately not** set (HACS validation
  rejected the value as a future minimum); the real safeguard is and remains the runtime guard above.
- If an internal API breaks, the tested version is raised and a new version is published.

More on this: **[docs/MAINTENANCE.md](docs/MAINTENANCE.md)**.

## Privacy

Tessera processes account/role/area mappings (HA users, roles, area assignments — personal data under
the GDPR) **entirely locally**. **No cloud, no telemetry.** Persistence is local only (HA auth store +
Tessera's own store).

## Contributing

Tessera is deliberately open to contributors — especially **tests on diverse multi-user setups**,
**HA-version compatibility**, and **feedback on the RBAC model**. Where exactly help is needed is in
**[CONTRIBUTING.md](CONTRIBUTING.md)** (section *Help wanted*).

## Reporting security issues

Please **not** as a public issue. Use GitHub **Private Vulnerability Reporting** (the repo's *Security*
tab) — details in **[SECURITY.md](SECURITY.md)**.

## Development (transparent)

Tessera is built in an unusual, deliberately documented model: **Claude** (architecture, gate, audit),
**Codex** (implementation), and Michael (owner/orchestration). The point is **safety through
multiple-eyes review**: every auth write path passes, before merge, an **adversarial multi-agent gate**
(several independent, skeptical reviewers) plus **mutation proofs** (tests are deliberately broken to
prove they catch the regression). The process is openly viewable: [`CONTRACT.md`](CONTRACT.md),
[`CLAUDE_WORKFLOW.md`](CLAUDE_WORKFLOW.md), the handoffs in [`exchange/`](exchange/), and the gate
reviews in [`reports/`](reports/).

## License

[MIT](LICENSE) © 2026 Michael Scholz
