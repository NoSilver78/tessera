<!-- Language: English. Deutsche Version: GUIDE.de.md -->

# Tessera — Setup & Usage

> Role-based access control (RBAC) for Home Assistant — **Read / Control × Role × Area**, enforced through **native** HA permissions.

[Deutsch](GUIDE.de.md) · **English**

[![HACS](https://img.shields.io/badge/HACS-Default%20Store-41BDF5.svg?style=flat-square)](https://github.com/NoSilver78/tessera)
[![Version](https://img.shields.io/badge/version-0.10.2-blue.svg?style=flat-square)](https://github.com/NoSilver78/tessera/releases)
[![HA](https://img.shields.io/badge/Home%20Assistant-2026.7.x%20--%202027.1.x-41BDF5.svg?style=flat-square)](#prerequisites)
[![License](https://img.shields.io/badge/license-MIT-green.svg?style=flat-square)](../LICENSE)

> [!WARNING]
> Tessera changes **who** can see and do **what** in your Home Assistant instance. In `enforce` mode
> Tessera **actively writes** to the HA auth store. Read [Things to watch out for](#things-to-watch-out-for)
> **before** you enable `enforce` — and **start with `monitor`**, review the computed permissions, and
> only then move deliberately to `enforce`.

---

## Contents

- [What Tessera is & who it's for](#what-tessera-is--who-its-for)
- [How Tessera compares to alternatives](#how-tessera-compares-to-alternatives)
- [Architecture & data flow](#architecture--data-flow)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [First setup & the three modes](#first-setup--the-three-modes)
- [Roles, grants & memberships](#roles-grants--memberships)
- [The "Tessera" admin panel (Area-Board)](#the-tessera-admin-panel-area-board)
- [Going to enforce — with preflight](#going-to-enforce--with-preflight)
- [Things to watch out for](#things-to-watch-out-for)
- [Services & reference](#services--reference)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Uninstall & restore](#uninstall--restore)
- [Contributing, security & credits](#contributing-security--credits)

---

## What Tessera is & who it's for

Home Assistant only has **three fixed system groups** (`system-admin`, `system-users`, `read-only`),
no UI for fine-grained rights, and a hard owner bypass. The moment several people share one instance —
family, flatmates, guests, kids — there is no answer to "this person may see **this room** but not
control **that one**".

**Tessera** closes exactly that gap. You assign rights **per role × area × action**, and Tessera
compiles them into **native** HA `PolicyPermissions`. No monkeypatch, no core fork — only what Home
Assistant enforces itself.

- **Two action levels per cell:** `read` (view) and `control` (operate). `control` implies `read`.
- **Allow-only:** a rule *grants* access; anything not granted stays denied. There are **no** deny
  rules, and owner / system-generated accounts are **never** modified.
- **Areas as the maintenance layer:** you work with **areas** and **floors**; Tessera expands them to
  the concrete entities — including the area-less direct entities that HA's `area_id` resolution alone
  misses.

**Who it's for:** Home Assistant administrators with HACS experience who want fine-grained,
auditable rights — security-conscious, but without needing to know HA's auth internals.

> [!NOTE]
> Tessera is **not** full data isolation for high-sensitivity multi-tenant scenarios. It uses HA's own
> permission layer; its documented limits are under
> [Things to watch out for → Known leak paths](#known-leak-paths).

---

## How Tessera compares to alternatives

Tessera is not the first attempt to bring per-user rights to Home Assistant — the need is real and
others have tackled it. Two alternatives are established in the HACS store; understanding how they
differ helps you pick the right tool.

| | **Enforcement mechanism** | **Scoping model** | **Labels** | **Rollout** |
|---|---|---|---|---|
| **Tessera** | **Native** HA `PolicyPermissions` written into the auth store — **no monkeypatch, no core fork** | **Area / Floor as a first-class axis** × role × *view / operate / change* | **Living dimension** — re-resolved on every compile | `off → monitor → enforce`, fail-closed gate + snapshot/restore |
| [`SamAthanas/user-rbac`](https://github.com/SamAthanas/user-rbac) | Middleware that **intercepts / patches core service calls** (its README notes this may break on HA updates) | role × domain / entity, action-level | — | enable/disable component |
| [`Darkdragon14/ha-access-control-manager`](https://github.com/Darkdragon14/ha-access-control-manager) | Native HA group permissions | group × entity, read / write | one-shot bulk helper (later entities with the same label do **not** inherit automatically, per its README) | direct group edits |
| [`FezVrasta/ha-rbac`](https://github.com/FezVrasta/ha-rbac) | Proxy in front of Home Assistant (alpha according to the project) | — | — | — |

**What sets Tessera apart:**

- **No core patching.** Tessera uses HA's native group permissions. Set `off` before disabling
  Tessera and verify that access has returned to the expected state.
- **Area / floor as the primary axis.** You grant the way you think about your house; entity-level
  detail is available on expand but is not the unit of work.
- **Labels stay live.** A label grant is re-resolved on every compile, so an entity tagged later is
  covered after the next successful apply while the grant still matches its label.
- **Monitor-first safety.** You watch computed verdicts in `monitor` before anything is ever written,
  behind a fail-closed gate sequence (version guard → compile → D9 gate → linter → lockout precheck →
  confirmed snapshot → apply), with journaled rollback on write failure.

This is a positioning note, not a verdict: `user-rbac` is popular and mature if you want simple
action-blocking and accept an interception layer; `ha-access-control-manager` fits if you already
manage HA groups by hand. Tessera targets **area-centric, declarative rights compiled into native
HA permissions, with a safe monitor-first rollout.**

---

## Architecture & data flow

Tessera follows the classic RBAC model (policy administration → decision → enforcement):

```mermaid
flowchart LR
  subgraph T[Tessera]
    Store["Store<br/>roles · grants · mode<br/>(source of truth)"] --> Compiler["Compiler<br/>areas/floors → entity IDs"]
  end
  Compiler -->|"enforce only: writes"| Native["Native HA groups<br/>PolicyPermissions"]
  Native --> PEP["HA check_entity<br/>(enforcement point)"]
  PEP --> Surf["Frontend · API · Assist"]
  OIDC["Authentik / OIDC<br/>(optional; by_group deferred)"] -. "login / role" .-> Store
  Owner["Owner + admins"] -. "bypass — never restricted" .-> PEP
```

- **Store** = the source of truth (roles, grants, memberships, mode).
- **Compiler** = translates areas/floors into concrete entity IDs and builds the native policy.
- **Native HA groups** = the compiled result that HA itself enforces (`check_entity`).
- Enforcement is **network-path-agnostic**: it applies locally and through a reverse proxy / tunnel
  alike, because the enforcement point lives in HA core.

---

## Prerequisites

> [!IMPORTANT]
> `enforce` requires a **validated Home Assistant feature line**. Tessera writes through partly
> **private HA auth APIs** without a stability guarantee and checks the version at the `YEAR.MONTH`
> feature-line granularity — the level at which HA ships breaking auth-store changes. Any **patch**
> inside a validated line is accepted; on an **unvalidated monthly release** the write path is
> **fail-closed**. Applied rules stay in effect. See
> [The version guard](#the-version-guard-and-ha-updates).

| Requirement | Value / note |
|---|---|
| Home Assistant (for `enforce`) | **the 2026.7–2027.1 lines** (`SUPPORTED_HA_AUTH_FEATURES`; latest validated release 2026.12.0) |
| Home Assistant (for `off`/`monitor`) | Preview without enforce writes. Restore uses the public auth API. |
| HACS | installed (Tessera is in the HACS default store) |
| Access | **administrator** (panel, options and services are admin-only) |
| Test account | a **non-admin** account to verify (admins are never restricted, by bypass) |

---

## Installation

Tessera is **in the HACS default store** (since 2026-10-18), so the short path is: **HACS →
Integrations**, search for **Tessera**, download, restart HA.

The custom-repository path below stays documented — it works independently of the store entry and
lets you pin a specific release.

1. Open **HACS** → three-dot menu top right → **Custom repositories**.
2. Enter the repository URL `https://github.com/NoSilver78/tessera`, choose category **Integration**,
   click **ADD**.

   ![HACS "Custom repositories" dialog with the Tessera URL and category Integration](images/hacs-custom-repo-en.svg)

3. Select **Tessera** in the HACS list → **Download**.
4. **Restart Home Assistant.**

   > [!NOTE]
   > The restart is a step of its own — HACS only downloads the files; the integration loads only after
   > the restart.

5. **Settings → Devices & Services → Add Integration → "Tessera"**.

Tessera then appears in the sidebar (administrators only) and under Devices & Services.

---

## First setup & the three modes

Tessera has three modes. **The default is non-intrusive — start with `monitor`.**

| Mode | Effect |
|---|---|
| `off` | Releases Tessera bindings and stops preview and enforcement. |
| `monitor` | Restores bindings when leaving `enforce`. Then computes the preview and shows deviations in the panel and logs. |
| `enforce` | Tessera **writes** the compiled rights into the HA auth store (native group `PolicyPermissions` + rebind of `group_ids`) and really intervenes in access. |

**Set the mode** — via the configuration page:

1. **Settings → Devices & Services → Tessera → Configure.**
2. Choose the action **Set mode**.
3. Select mode `monitor` (to start) and confirm.

![Options flow "Set mode" with the options off / monitor / enforce](images/set-mode-en.svg)

> [!TIP]
> The mode can also be set with the `tessera.set_mode` action (e.g. for automations) — see
> [Services & reference](#services--reference).

---

## Roles, grants & memberships

The model has three building blocks. All are maintained through **Tessera → Configure** (options flow)
or services — **never** through `configuration.yaml`.

### 1. Roles

A **role** bundles rights (e.g. `ground_floor_user`, `upstairs_user`, `guest`). Create one via
Configure → **Add role** (`role_id`, name, description).

> [!NOTE]
> The **`is_admin`** flag (which lifts a role to HA's global `is_admin` = the `change` level) is **not**
> a field in the "Add role" dialog. It is set exclusively through the `tessera.import` action (field
> `roles`) or the store — deliberately, because it is the strongest level.

### 2. Grants (the actual rights assignment)

A **grant** links **area/floor × role** with `read` and/or `control`:

| Level | Set via | Effect |
|---|---|---|
| **Area grant** | panel click or `add_area_grant` | rights for **one area** (primary, ~90% of maintenance) |
| **Floor grant** | panel click or `tessera.set_floor_grant` | rights for the **whole floor** (all its areas) |
| **Label grant** | Labels board click or `tessera.set_label_grant` | additive rights for **everything a label resolves to** (entity + its device + its area) |
| **Entity override** | `tessera.import` (`entity_overrides`) | additive per-entity rights |

Meaning of the levels per role:

| Level | Meaning | Equivalent |
|---|---|---|
| `read` | view state | — |
| `control` | view **and** operate | implies `read` |
| `change` | global admin rights | HA's `is_admin` (not area-scoped) |

**Label grants** are the cross-cutting dimension: a label is a tag you apply *across* the house, so a
label grant cuts through floors and areas. A label grant covers the **union** of — entities carrying the
label directly **+** entities of *devices* carrying it **+** entities of *areas* carrying it (mirroring
how Home Assistant itself expands a label target). Like every grant it is additive/allow-only and
`control` implies `read`. Set it on the **Labels board** (see the
[panel](#the-tessera-admin-panel-area-board)) or via `tessera.set_label_grant` / `tessera.import`
(`label_grants`).

> [!TIP]
> A label is the right tool for a concern that **spans rooms** — e.g. a `security` label on every
> camera, lock and door sensor, granted `read` to a `guest` role — instead of hand-picking entity
> overrides. The label must already exist in HA: create/assign it under **Settings → Labels** (or
> bulk-assign in the entity/device tables) first, then grant over it in Tessera.

> [!CAUTION]
> A label grant can be **much broader than it looks**: device + area inheritance can pull in far more
> entities than are literally tagged. **Expand the label row in the panel (monitor mode) and read the
> resolved entity count before you enforce.**

### 3. Memberships

A **membership** maps an **HA user** to one or more roles (`by_user`). Set via the
`tessera.set_membership` action (`user_id`, `role_ids`).

> [!TIP]
> You find the `user_id` under **Settings → People → Users → [user]** in the URL
> (`/config/users/<user_id>`). Users **without** a mapping get the internal default role
> (allow-nothing) — so they see nothing, rather than accidentally everything.

> [!NOTE]
> `by_group` (roles from Authentik/OIDC groups) is stored and currently has no effect. Currently `by_user` per `user_id`
> applies. For the OIDC setup see [FAQ](#faq).

The whole model can also be provisioned in **one** idempotent call — see
[`tessera.import`](#services--reference).

---

### Authentik role preview

1. In Authentik, give a dedicated non-superuser service account the global permissions
   `authentik_core.view_user` and `authentik_core.view_group` through a role. Create a
   token with the **API Token** intent and turn expiry off. Authentik changes the key of
   expiring API tokens automatically, after as little as 30 minutes depending on its
   settings, and Tessera then loses access. Delete the token when you no longer need it.
   Object-specific permissions can return partial lists that look complete.
2. Open **Tessera → Configure → Connect Authentik**. Enter the HTTPS OIDC discovery URL
   used by `hass-oidc-auth` and the API token. Use Authentik's **hashed user ID** subject
   mode so Tessera can match existing Home Assistant OIDC credentials.
3. Choose **Map a group**, then **Preview**. Check the proposed grants and withdrawals.
   The preview leaves Home Assistant users and permissions unchanged.
4. Choose **Turn on directory sync**. In `hass-oidc-auth`, require existing users
   (`require_existing_user`), turn off automatic name linking after setup
   (`automatic_user_linking`), and set `roles.admin` to an empty string:

   ```yaml
   auth_oidc:
     features:
       require_existing_user: true
       automatic_user_linking: false
     roles:
       admin: ""
   ```

   Keep the `admin: ""` line. Without it, `hass-oidc-auth` uses its default group name
   `admins` and makes new accounts from that group administrators. Restart Home Assistant
   after changing the YAML.

   Confirm the preview and the OIDC settings. You can choose to let the sync take over
   individual matching roles you assigned manually. The dialog lists those assignments
   before you confirm.

With **Enforce**, Home Assistant applies the synchronized role assignments. Tessera
checks Authentik every five minutes. Withdrawals for existing accounts need a second
read during that run. Deleted Authentik accounts need two successful runs. If a
withdrawal needs your approval, check the change under **Approve role withdrawals**.
The panel shows the most recent success and any outstanding action. As an admin,
you can run `tessera.sync_directory` to sync immediately.

If Authentik is unreachable, the previous assignments stay in place. Its API can return
a partial list that looks complete. When some accounts disappear from the list, Tessera
may ask for approval. A role withdrawn for a missing account can return once it reappears.

Saving a user's roles manually makes all the selected roles manual. If you leave out a
role that is still backed by a group, it returns as a managed role on the next sync.
To stop a grant permanently, change the relevant group or mapping.

**Before downgrading, turn off directory sync and wait until the change takes effect.**
Under **Turn off directory sync**, choose whether to withdraw managed roles or keep
them as manual assignments. You can do this even if the group mapping file is missing
or damaged. **Confirm role origin** resumes an enabled sync immediately. Existing
roles then count as manual assignments and Tessera will no longer withdraw them
automatically.

Home Assistant stores the token in the integration config entry under `.storage` and
includes it in Home Assistant backups. After turning off the sync, use **Remove Authentik
connection** to delete the saved connection and group mappings.


## The "Tessera" admin panel (Area-Board)

In the sidebar (administrators only) you get the **Tessera** page. A header toggle
**`Bereiche ↔ Labels`** switches between two boards: the **Area-Board** (grants by floor/area) and the
**Labels board** (grants by label). Together they are the central visual maintenance surface for grants.

![Area-Board: grouped by floor, per role the Floor and Area columns, with the double marker and expandable entities](images/panel-areaboard-en.svg)

**Layout:**

- **Rows** are **grouped by floor**. Each floor has a **header row** with its **areas** (indented)
  below.
- **Two columns per role:**
  - **Floor** — the right **inherited** from the floor. On the **floor header row** this cell is
    **clickable** (sets the grant for the whole floor); on the area rows it only **displays** the
    inherited value (dashed, not editable).
  - **Area** — the **direct** area grant, **clickable**.
- **Grant by click** — each editable cell cycles: `none → read → read+control → none`.
- **"doppelt"** (double) marks a cell whose area additionally grants what the floor already grants
  (redundant, not an error).
- **Expand** (chevron on the area row) lists the **entities** Tessera resolves for the area — they
  inherit the area right and therefore carry no value columns of their own.

**The Labels board** (toggle → **Labels**) lists your Home Assistant **labels** as rows, each with a
colour dot (the label's HA colour) and the number of entities it resolves. Per role there is one
editable cell that cycles `none → read → read+control → none`; expanding a label row shows exactly the
entities the grant covers — often spanning several floors and areas. Labels are **tagged in HA first**;
Tessera only grants over existing ones.

![Labels board: the Bereiche↔Labels toggle, labels as rows with a read/control cell per role, one label expanded to the entities it resolves across areas](images/panel-labels-en.svg)

> [!TIP]
> At the top the panel shows a **preview** (roles, entities, read/control grants) — in `monitor` this
> is the risk-free way to check that your model produces what you intend, **before** you go live.

---

## Going to enforce — with preflight

> [!IMPORTANT]
> `enforce` really writes to the HA auth store. Run the preflight **first** and read
> [Things to watch out for](#things-to-watch-out-for).

### Step 1 — Preflight (read-only)

Run the **`tessera.preflight`** action (Developer Tools → Actions, "return response"). It changes
**nothing** and returns:

- `would_enforce_succeed` — whether `enforce` would succeed,
- `blocked_reason` / `blocked_detail` — what would block it, if anything,
- `d9` — classification of installed custom components (see [The D9 gate](#the-d9-gate)),
- `lint` — conflicts in the model,
- `model` — roles/grants/memberships + compiled entity counts.

Only when `would_enforce_succeed: true` and `blocked_reason: null` is everything ready.

Preflight also reports `status`, suspended targets (`suspended`), inactive group mappings
(`inactive_group_mappings`) and accounts with global read access (`global_read_users`).

### Step 2 — The fail-closed gate sequence

A blocked first attempt at `enforce` can fall back to `monitor`. With running `enforce`, the prior
state remains in effect and Tessera reports `stale`. After a write failure, Tessera attempts to
restore the previous state.

```
Version → Resolver/Store → Compile → D9 gate → Linter → Lockout precheck → Snapshot → Apply
```

### Step 3 — Go live

**Tessera → Configure → Set mode → `enforce`** (or the `tessera.set_mode` action with `mode: enforce`).

The "money shot" of an RBAC product — the same dashboard, once as admin (full), once as a restricted
user (filtered):

![Left: dashboard as admin (all areas). Right: the same dashboard as a restricted user — only the permitted areas](images/before-after-en.svg)

### Step 4 — Verify

Sign in with the **non-admin test account**: it should only see/operate the permitted areas/entities.
`tessera.preflight` should still report `mode: enforce`, and **Settings → System → Repairs** must show
**no** Tessera issue.

### Status in the panel

The open panel updates its status every 30 seconds while visible.

The panel shows the requested mode and the effective status (`status.effective` in preflight).
If they differ, read the reason shown and check **Settings → System → Repairs**.

| Panel | Preflight | Meaning |
|---|---|---|
| Off | `off` | Tessera is off. |
| Preview active | `monitor` | The preview is active. A blocked first attempt at `enforce` can fall back here. |
| Permissions active | `enforced` | Tessera confirmed the applied permissions. |
| Permissions out of date | `stale` | Running enforcement could not apply the update. Previous rights can remain in effect. Revocations and new accounts may still need to be accounted for. |
| Earlier permissions still active | `legacy_live` | `off` or `monitor` is saved, but earlier Tessera permissions still apply. Explicitly select the desired mode again. |
| Restore awaiting confirmation | `restore_pending` | The restore is in progress or unconfirmed. If asked to restart Home Assistant, do so and check the status again. |
| Current permissions unconfirmed | `unknown` | Tessera cannot confirm the current permissions. Check Repairs. |

The panel also counts suspended grants and accounts with global read access. It names accounts
with unclear admin access and accounts without a group.

---

## Things to watch out for

The most important section. Please read before production use.

Tessera batches registry and user changes for about 2 seconds (debounce) before recompiling
automatically. If a linter conflict or D9 veto blocks the plan, `enforce` stays active with the
last applied permissions and Repairs shows **“Tessera could not recompile — enforce stays active”**.
The next registry or user change triggers a retry, and grants can lag behind the current registry
state until the block is resolved.

### The version guard and HA updates

> [!IMPORTANT]
> Tessera writes through **private/undocumented HA auth APIs**. A runtime guard
> (`SUPPORTED_HA_AUTH_FEATURES`) permits the write path on the validated HA **feature lines**
> (currently **2026.7**, **2026.8**, **2026.9**, **2026.10**, **2026.11**, **2026.12** and **2027.1**, i.e. any patch inside those lines;
> latest validated release **2026.12.0**). HA ships breaking auth-store changes only in the monthly
> line, so patch updates keep working and only an **unvalidated monthly release** pauses
> `enforce`.

**What happens on an HA monthly update:**

1. An unvalidated monthly release blocks new enforce writes.
2. Applied groups remain in the auth store. Tessera keeps `enforce` as the requested mode and
   reports `stale` or an unconfirmed operation.
3. Once Tessera supports the line, it can apply the still-requested mode again.
4. Use `off` or `monitor` to release bindings through the public auth API. Check permissions
   after the next HA restart. Repairs identifies any pending restore if a required group is absent.

### Owner & admin bypass

> [!WARNING]
> Home Assistant **owners** and **administrators** are **not** subject to Tessera — they always see and
> operate everything. Anyone who should be restricted must **not** be an admin. To test restriction you
> need a **non-admin** account.

### Allow-only

Tessera grants permissions additively. Where floor and area overlap, the result is their **union**
(marked "doppelt" in the panel). Native HA administrator rights remain. Tessera revokes admin rights
it demonstrably granted when the role is removed. HA's `system-read-only` group keeps read access
to all entities. The panel and preflight count affected managed accounts.

### Label breadth & inheritance

A **label grant** resolves over entity **+** device **+** area, so its scope is at least what's tagged
and often more. Read-heavy label scopes also interact with the [known leak paths](#known-leak-paths)
below. Before enforce, **expand the label row in the panel (monitor)** and read the resolved entity
count. Labels are tagged in HA first — Tessera grants an existing label, it does not create one.

### Known leak paths

> [!CAUTION]
> Tessera helps prevent unintended use. See the [security policy](../SECURITY.md#bekannte-grenzen-kein-bug--by-design-dokumentiert)
> for HA features that entity permissions cover only partially. Home Assistant filters history by
> read permission.

- **Area as a service target.** HA can reject the entire call if the account cannot control a
  controllable entity in the area. Grant control for the whole area or target permitted entities
  individually. Observed on Home Assistant 2026.7.0.

### Suspended grants

If a target is missing or Tessera no longer recognizes it as the same object, Tessera suspends its
grant when it recalculates. This can happen when an entity ID changes or an object is recreated
under the same ID. Check marked targets in the panel and grant the access you want again. Editing
a cell on a suspended target removes its old grants. The `tessera.clear_suspended_grants` action
deletes all currently suspended grants.

During an upgrade, Tessera associates existing grants with today's targets. Check Repairs for a
notice about targets created since you set up Tessera. Tessera may be unable to spot replacements
that happened before the upgrade.

### Resolve unclear admin access

When applying permissions, Tessera preserves admin access of unclear origin and names the affected
accounts in the panel. Before changing admin access, make sure you can sign in as a second active
owner or administrator. Open the affected account under **Settings → People → Users** and choose:

| Desired admin access | What to do |
|---|---|
| Through Tessera | Keep the Tessera admin role and turn off **Administrator** in Home Assistant. Tessera regrants access when it applies successfully. |
| None | Remove the Tessera admin role and turn off **Administrator** in Home Assistant. |
| Directly through Home Assistant | Remove the Tessera admin role and turn off **Administrator**. Wait until Tessera sees it switched off and the notice disappears. Then turn **Administrator** back on. |

Restoring access can remove admin rights of unclear origin. Resolve them before switching to `off`.

### The D9 gate

Installed custom components with **auth-mutating** surfaces (e.g. an OIDC provider) block `enforce`
**fail-closed** until an admin deliberately acknowledges them (`tessera.acknowledge_component`, bound to
domain + version + content hash). Generic components pass by default. The preflight lists all verdicts
under `d9`.

### Fallback reasons

`tessera.preflight` / the repair name a reason why `enforce` is not (or no longer) running:

| `blocked_reason` / `refused_reason` | Meaning | Remedy |
|---|---|---|
| `version` | HA monthly line is unvalidated | wait for / install a matching Tessera version |
| `d9` | a custom component blocks (auth surface, not acknowledged) | review the component, `acknowledge_component` if OK |
| `admin_handover` | apply would remove the last active administrator | set up a second active admin or owner account |
| `allow-only` | a policy shape violates allow-only | review model/import |
| `write_failed` | apply write failed | check the panel and Repairs for rollback or a pending operation |

---

## Services & reference

All services are **admin-only**. Mode- and grant-changing services run through the guarded,
apply path. Changes can be stored while a blocker prevents them from taking effect. The action reports this as an error.

| Service | Fields | Purpose |
|---|---|---|
| `tessera.set_mode` | `mode` (`off`/`monitor`/`enforce`, required) | set the operating mode |
| `tessera.preflight` | — (returns a response) | read-only enforce readiness (verdict, D9, linter, model) |
| `tessera.recompile` | — | recompile all entries for the current mode (in `enforce`: native re-apply) |
| `tessera.set_membership` | `user_id` (required), `role_ids` (object/list, required) | map a user → role(s) |
| `tessera.set_floor_grant` | `floor_id`, `role_id`, `read`, `control` (all required) | set a floor grant |
| `tessera.set_label_grant` | `label_id`, `role_id`, `read`, `control` (all required) | set/remove a label grant |
| `tessera.acknowledge_component` | `domain` (required) | acknowledge a D9-blocking component |
| `tessera.revoke_component_ack` | `domain` (required) | revoke a D9 acknowledgement |
| `tessera.clear_suspended_grants` | — | delete suspended grants |
| `tessera.import` | `roles`, `memberships`, `area_grants`, `floor_grants`, `label_grants`, `entity_overrides` (all object, optional) | provision the whole model in **one** idempotent call (provided = replaced, omitted = kept) |

> [!TIP]
> `tessera.import` is the fastest way to set up a complete household model or maintain it in a versioned
> way (e.g. from a script). A role's `is_admin` is set here via `roles`.

Area grants themselves are set in the panel by click (WebSocket `tessera/matrix/set_grant`) or through
the options flow (**Add area grant** / **Remove area grant**). Floor and label grants are set on their
panel cells (`tessera/matrix/set_floor_grant` / `set_label_grant`) or the matching services — the
options flow currently covers area grants only.

### Configuration reference — where each setting lives

Tessera is configured through the **options flow** (Configure), the **panel**, **services**, or
`tessera.import` — **never** `configuration.yaml`. This maps every setting to how you set it, and flags
the ones that today have **no point-and-click path** and need a service or `import`:

| Setting | Options flow | Panel | Service | `import` |
|---|:---:|:---:|:---:|:---:|
| Operating `mode` | ✅ Set mode | — | `set_mode` | — |
| Create / delete **role** | ✅ Add/Remove role | — | — | ✅ `roles` |
| Role **name** / description | ✅ | — | — | ✅ `roles` |
| Role **`is_admin`** (the `change` level) | ❌ | ❌ | ❌ | ✅ `roles` |
| **Area grant** | ✅ Add/Remove area grant | ✅ Area cell | — | ✅ `area_grants` |
| **Floor grant** | ❌ | ✅ Floor cell | `set_floor_grant` | ✅ `floor_grants` |
| **Label grant** | ❌ | ✅ Labels board | `set_label_grant` | ✅ `label_grants` |
| **Entity override** | ❌ | ❌ | ❌ | ✅ `entity_overrides` |
| **Membership** (user → roles) | ❌ | ❌ | `set_membership` | ✅ `memberships` |
| D9 acknowledgement | ❌ | ❌ | `acknowledge_component` / `revoke_component_ack` | — |

> [!NOTE]
> **Current click-UI gaps (roadmap).** Three settings have no point-and-click path yet and are set via
> `tessera.import` (or the noted service): **`is_admin`** (deliberately — it is the strongest level),
> **entity overrides** (the sole per-entity knob — `import` only), and **user → role memberships**
> (`tessera.set_membership` or `import`). The model *enforces* all of them fully; only the editing UI is
> pending. Two store fields are **inert** on purpose: `membership.by_group` (OIDC group→role, deferred —
> v1 uses `by_user`) and `policy.staging` (a reserved internal buffer). Setting either has no effect today.

---

## Troubleshooting

### "Tessera fell back to monitor mode" (repair)

A blocked first apply can fall back to `monitor`. When Tessera has already applied rights, it
keeps `enforce` as the requested mode. Run `tessera.preflight` and read `blocked_reason`:

- `version` → wait for Tessera support for your HA line. Check the panel status after updating.
- `d9` → see [The D9 gate](#the-d9-gate).
- `policy_missing` → import a backed-up policy or explicitly choose `off`.
- otherwise → see [Fallback reasons](#fallback-reasons).

### "Configure" shows no mode menu / opens the panel

From **v0.8.1** onward, **Configure** opens the options flow (with **Set mode**), and the panel lives in
the sidebar. On older versions, update Tessera — or set the mode meanwhile via the `tessera.set_mode`
action.

### A user still sees everything

Check in order:

1. Is the user an **admin/owner**? Then the **bypass** applies — they are never restricted.
2. Does the account belong to `system-read-only`, or does the panel show a state other than `enforced`?
3. Does the user have a **membership**? (without a role: default = allow-nothing).
4. Registry and user changes recompile by themselves (debounced, about 2 s). After editing
   the Tessera model outside the panel/options flow, run `tessera.recompile`.

### Changes have no effect

In `monitor`, model changes appear in the preview. Check the effective state and reason in the
panel. In `stale`, earlier permissions may still be in effect.

### A label grant covers more (or fewer) entities than expected

A label grant expands over the label's **entities + their devices + their areas**. Expand the label row
in the panel (monitor mode) to see the exact resolved set. If it's empty, the label isn't assigned to
anything yet — tag entities/devices/areas in HA first (**Settings → Labels**, or the bulk-assign in the
entity/device tables).

---

## FAQ

**Will my users be restricted when I update HA?**
They stay restricted (the native enforcement survives the update), but Tessera pauses active management
until the version guard catches up. See [the version guard](#the-version-guard-and-ha-updates).

**Does this work through my reverse proxy / Cloudflare tunnel?**
Yes — enforcement sits in HA core (`check_entity`) and is network-path-agnostic.

**How do I set it up with Authentik/OIDC users?**
Set up OIDC sign-in and the users in Home Assistant. You can assign their roles manually by
`user_id` (`by_user`) or use the Authentik role sync described above. Keep residents out of
any Authentik group that gives them native Home Assistant admin access.

**Can I grant individual entities instead of whole areas?**
Yes, additively via `entity_overrides` (through `tessera.import`).

**Can I grant a right that spans rooms (e.g. all cameras)?**
Yes — a **label grant**. Tag the entities/devices with a Home Assistant label, then grant `read`/`control`
on that label (Labels board or `tessera.set_label_grant`). The label must already exist in HA.

**Is any data sent to the cloud?**
No. Tessera works **purely locally** (HA auth store + its own store), no cloud, no telemetry.

---

## Uninstall & restore

> [!CAUTION]
> **Set `off` before disabling or removing Tessera.** Check that Tessera has confirmed the restore.

1. Choose **Tessera → Configure → Set mode → `off`** while Tessera is running.
2. Wait for the panel to confirm `off`. If asked to restart Home Assistant, restart and check
   the status again. Verify the expected access with a non-admin account.
3. Disable or remove Tessera under **Devices & Services**. To uninstall, then remove it from HACS
   and restart Home Assistant.

Reloading leaves applied permissions in place. Disabling a loaded integration makes Tessera try to
switch to `monitor` and restore access. Removal makes Tessera try to restore access and switch to
`off`. If Tessera fails to load, it cannot restore permissions when disabled. Set `off` first while
the integration is running.

**Restore by hand.** Sign in as an owner or administrator. Open **Settings → People → Users**
and edit each affected account. Select the intended Home Assistant group and save. Before taking
away admin rights, check that another active administrator or owner account is available. Verify
access by signing in with the affected account. If Tessera is running, choose `off` first so
`enforce` does not overwrite your manual change. If removal leaves a restore pending,
reinstalling Tessera can continue it. After a restore on an unvalidated HA line, check
permissions in Home Assistant after the next restart. You can then ignore the notice.

Install an older Tessera version only after `off` is confirmed. Wait for any pending change or
restore to finish.

---

## Contributing, security & credits

- **Contributing:** especially welcome are tests on diverse multi-user setups and HA-version
  compatibility — see [CONTRIBUTING](../CONTRIBUTING.md).
- **Security issues:** please **not** as a public issue, but via GitHub **Private Vulnerability
  Reporting** — see [SECURITY](../SECURITY.md).
- **Development model:** every auth write path passes an adversarial multi-agent gate plus mutation
  proofs before merge — openly viewable in [`reports/`](../reports) and [`exchange/`](../exchange).
- **License:** [MIT](../LICENSE) © 2026 Michael Scholz.
