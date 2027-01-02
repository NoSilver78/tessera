<!-- Sprache: Deutsch. English version: GUIDE.md -->

# Tessera — Einrichtung & Nutzung

> Rollenbasierte Zugriffskontrolle (RBAC) für Home Assistant — **Read / Control × Rolle × Bereich**, durchgesetzt über **native** HA-Berechtigungen.

**Deutsch** · [English](GUIDE.md)

[![HACS](https://img.shields.io/badge/HACS-Default%20Store-41BDF5.svg?style=flat-square)](https://github.com/NoSilver78/tessera)
[![Version](https://img.shields.io/badge/version-0.10.2-blue.svg?style=flat-square)](https://github.com/NoSilver78/tessera/releases)
[![HA](https://img.shields.io/badge/Home%20Assistant-2026.7.x%20--%202027.1.x-41BDF5.svg?style=flat-square)](#voraussetzungen)
[![License](https://img.shields.io/badge/license-MIT-green.svg?style=flat-square)](../LICENSE)

> [!WARNING]
> Tessera verändert, **wer** in deiner Home-Assistant-Instanz **was** sehen und tun darf. Im Modus
> `enforce` **schreibt Tessera aktiv** in den HA-Auth-Store. Lies den Abschnitt
> [Was zu beachten ist](#was-zu-beachten-ist) **bevor** du `enforce` aktivierst — und **beginne mit
> `monitor`**, prüfe die berechneten Rechte, und wechsle erst dann bewusst zu `enforce`.

---

## Inhalt

- [Was Tessera ist & für wen](#was-tessera-ist--für-wen)
- [Wie sich Tessera zu Alternativen verhält](#wie-sich-tessera-zu-alternativen-verhält)
- [Architektur & Datenfluss](#architektur--datenfluss)
- [Voraussetzungen](#voraussetzungen)
- [Installation](#installation)
- [Erste Einrichtung & die drei Betriebsmodi](#erste-einrichtung--die-drei-betriebsmodi)
- [Rollen, Grants & Mitgliedschaften](#rollen-grants--mitgliedschaften)
- [Das Admin-Panel „Tessera" (Area-Board)](#das-admin-panel-tessera-area-board)
- [Enforce scharfschalten — mit Preflight](#enforce-scharfschalten--mit-preflight)
- [Was zu beachten ist](#was-zu-beachten-ist)
- [Services & Referenz](#services--referenz)
- [Fehlerbehebung](#fehlerbehebung)
- [FAQ](#faq)
- [Deinstallation & Wiederherstellung](#deinstallation--wiederherstellung)
- [Mitwirken, Sicherheit & Credits](#mitwirken-sicherheit--credits)

---

## Was Tessera ist & für wen

Home Assistant kennt nur **drei feste Systemgruppen** (`system-admin`, `system-users`, `read-only`),
kein UI für feingranulare Rechte und einen harten Owner-Bypass. Sobald mehrere Personen dieselbe
Instanz nutzen — Familie, WG, Gäste, Kinder — fehlt eine Antwort auf „diese Person darf **dieses
Zimmer** sehen, aber nicht **jenes** schalten".

**Tessera** schließt genau diese Lücke. Du vergibst Rechte **pro Rolle × Bereich × Aktion**, und
Tessera kompiliert sie zu **nativen** HA-`PolicyPermissions`. Kein Monkeypatch, kein Core-Fork — nur
das, was Home Assistant selbst durchsetzt.

- **Zwei Aktionsstufen je Zelle:** `read` (ansehen) und `control` (bedienen). `control` schließt `read` ein.
- **Allow-only:** eine Regel *gewährt* Zugriff; nicht Gewährtes bleibt verwehrt. Es gibt **keine**
  Deny-Regeln, und Owner- sowie systemerzeugte Konten werden **nie** verändert.
- **Bereiche als Pflege-Ebene:** du arbeitest mit **Bereichen** (Areas) und **Etagen** (Floors);
  Tessera expandiert sie zu den konkreten Entitäten — inklusive der bereichslosen Direkt-Entitäten,
  die HAs `area_id`-Auflösung allein verfehlt.

**Für wen:** Home-Assistant-Administratoren mit HACS-Erfahrung, die feingranulare, nachvollziehbare
Rechte wollen — sicherheitsbewusst, aber ohne die HA-Auth-Interna kennen zu müssen.

> [!NOTE]
> Tessera ist **keine** vollständige Daten-Isolation für hochsensible Mehrmandanten-Szenarien. Es
> nutzt HAs eigene Permission-Schicht; deren dokumentierte Grenzen stehen unter
> [Was zu beachten ist → Bekannte Leak-Pfade](#bekannte-leak-pfade).

---

## Wie sich Tessera zu Alternativen verhält

Tessera ist nicht der erste Versuch, Home Assistant nutzerbezogene Rechte zu geben — der Bedarf ist
real, und andere haben das Thema ebenfalls angegangen. Zwei Alternativen sind im HACS-Store etabliert;
zu verstehen, wie sie sich unterscheiden, hilft bei der Werkzeugwahl.

| | **Durchsetzungs-Mechanismus** | **Scoping-Modell** | **Labels** | **Rollout** |
|---|---|---|---|---|
| **Tessera** | **Native** HA-`PolicyPermissions`, in den Auth-Store geschrieben — **kein Monkeypatch, kein Core-Fork** | **Bereich / Etage als erstklassige Achse** × Rolle × *view / operate / change* | **Lebende Dimension** — bei jedem Compile neu aufgelöst | `off → monitor → enforce`, fail-closed Gate + Snapshot/Restore |
| [`SamAthanas/user-rbac`](https://github.com/SamAthanas/user-rbac) | Middleware, die **Core-Service-Calls abfängt / patcht** (das README weist darauf hin, dass dies bei HA-Updates brechen kann) | Rolle × Domain / Entity, Aktions-Ebene | — | Komponente aktivieren/deaktivieren |
| [`Darkdragon14/ha-access-control-manager`](https://github.com/Darkdragon14/ha-access-control-manager) | Native HA-Gruppen-Permissions | Gruppe × Entity, read / write | Einmal-Bulk-Helfer (später hinzugefügte Entitäten mit demselben Label erben laut README **nicht** automatisch) | direkte Gruppen-Edits |
| [`FezVrasta/ha-rbac`](https://github.com/FezVrasta/ha-rbac) | Proxy vor Home Assistant (laut Projekt Alpha) | — | — | — |

**Was Tessera abhebt:**

- **Kein Core-Patching.** Tessera nutzt HAs native Gruppen-Permissions. Setze vor dem
  Deaktivieren `off` und prüfe die Rückkehr zum erwarteten Zugriff.
- **Bereich / Etage als primäre Achse.** Du vergibst so, wie du über dein Haus denkst; die
  Entity-Detailebene ist beim Aufklappen verfügbar, aber nicht die Arbeitseinheit.
- **Labels bleiben lebendig.** Ein Label-Grant wird bei jedem Compile neu aufgelöst; eine später
  getaggte Entität ist nach dem nächsten erfolgreichen Apply abgedeckt, solange der Grant zum Label passt.
- **Monitor-first-Sicherheit.** Du beobachtest die berechneten Verdikte im `monitor`-Modus, bevor je
  etwas geschrieben wird — hinter einer fail-closed Gate-Sequenz (Version-Guard → Compile → D9-Gate →
  Linter → Lockout-Precheck → bestätigter Snapshot → Apply), mit Journal und Rücksprung zum
  vorherigen Stand bei einem Schreibfehler.

Das ist eine Einordnung, kein Urteil: `user-rbac` ist populär und ausgereift, wenn du simples
Aktions-Blocken willst und eine Abfang-Schicht akzeptierst; `ha-access-control-manager` passt, wenn du
HA-Gruppen ohnehin von Hand pflegst. Tessera zielt auf **bereichszentrische, deklarative Rechte, die in
native HA-Permissions kompiliert werden — mit einem sicheren, monitor-first Rollout.**

---

## Architektur & Datenfluss

Tessera folgt dem klassischen RBAC-Modell (Policy-Verwaltung → Entscheidung → Durchsetzung):

```mermaid
flowchart LR
  subgraph T[Tessera]
    Store["Store<br/>Rollen · Grants · Modus<br/>(Source of Truth)"] --> Compiler["Compiler<br/>Bereiche/Etagen → Entity-IDs"]
  end
  Compiler -->|"nur in enforce: schreibt"| Native["Native HA-Gruppen<br/>PolicyPermissions"]
  Native --> PEP["HA check_entity<br/>(Enforcement Point)"]
  PEP --> Surf["Frontend · API · Assist"]
  OIDC["Authentik / OIDC<br/>(optional; by_group zurückgestellt)"] -. "Login / Rolle" .-> Store
  Owner["Owner + Admins"] -. "Bypass — nie eingeschränkt" .-> PEP
```

- **Store** = die Quelle der Wahrheit (Rollen, Grants, Mitgliedschaften, Modus).
- **Compiler** = übersetzt Bereiche/Etagen in konkrete Entity-IDs und baut die native Policy.
- **Native HA-Gruppen** = das kompilierte Ergebnis, das HA selbst durchsetzt (`check_entity`).
- Die Durchsetzung ist **netzpfad-agnostisch**: sie greift lokal wie über einen Reverse-Proxy/Tunnel,
  weil der Enforcement-Point in HA-Core sitzt.

---

## Voraussetzungen

> [!IMPORTANT]
> Für `enforce` ist eine **validierte Home-Assistant-Feature-Linie** erforderlich. Tessera schreibt
> über teils **private HA-Auth-APIs** ohne Stabilitätsgarantie und prüft die Version auf der
> `YEAR.MONTH`-Feature-Linien-Ebene — der Ebene, auf der HA Auth-Store-Breaking-Changes ausliefert.
> Jedes **Patch** innerhalb einer validierten Linie wird akzeptiert; auf einem **nicht validierten
> Monats-Release** blockiert der Schreibpfad **fail-closed**. Bereits angewandte Regeln bleiben wirksam. Details:
> [Versions-Guard](#der-versions-guard-und-ha-updates).

| Voraussetzung | Wert / Hinweis |
|---|---|
| Home Assistant (für `enforce`) | **die Linien 2026.7–2027.1** (`SUPPORTED_HA_AUTH_FEATURES`; zuletzt validiertes Release 2026.12.0) |
| Home Assistant (für `off`/`monitor`) | Vorschau ohne Enforce-Schreibpfad. Ein Rückweg nutzt die öffentliche Auth-API. |
| HACS | installiert (Tessera ist im HACS-Default-Store) |
| Zugriff | **Administrator** (Panel, Optionen und Services sind admin-only) |
| Testkonto | ein **Nicht-Admin**-Konto zum Prüfen (Admins werden per Bypass nie eingeschränkt) |

---

## Installation

Tessera ist **im HACS-Default-Store** (seit 18.10.2026), der kurze Weg ist also: **HACS →
Integrationen**, nach **Tessera** suchen, herunterladen, HA neu starten.

Der Custom-Repository-Weg unten bleibt dokumentiert — er funktioniert unabhängig vom Store-Eintrag
und erlaubt ein gepinntes Release.

1. **HACS** öffnen → Drei-Punkte-Menü oben rechts → **Custom repositories**.
2. Repository-URL `https://github.com/NoSilver78/tessera` eintragen, Kategorie **Integration**
   wählen, **ADD**.

   ![HACS „Custom repositories"-Dialog mit Tessera-URL und Kategorie Integration](images/hacs-custom-repo.svg)

3. In der HACS-Liste **Tessera** auswählen → **Download**.
4. **Home Assistant neu starten.**

   > [!NOTE]
   > Der Neustart ist eigenständig nötig — HACS lädt nur die Dateien; geladen wird die Integration
   > erst nach dem Neustart.

5. **Einstellungen → Geräte & Dienste → Integration hinzufügen → „Tessera"** auswählen.

Danach erscheint **Tessera** in der Seitenleiste (nur für Administratoren) und unter Geräte & Dienste.

---

## Erste Einrichtung & die drei Betriebsmodi

Tessera kennt drei Modi. **Der Standard ist nicht-eingreifend — beginne mit `monitor`.**

| Modus | Wirkung |
|---|---|
| `off` | Löst die Tessera-Bindungen und beendet Vorschau und Durchsetzung. |
| `monitor` | Löst beim Wechsel aus `enforce` zuerst die Bindungen. Danach berechnet Tessera die Vorschau und zeigt Abweichungen in Panel und Logs. |
| `enforce` | Tessera **schreibt** die kompilierten Rechte aktiv in den HA-Auth-Store (native Gruppen-`PolicyPermissions` + Rebind der `group_ids`) und greift real in Zugriffe ein. |

**Modus setzen** — über die Konfigurationsseite:

1. **Einstellungen → Geräte & Dienste → Tessera → Konfigurieren.**
2. Aktion **Set mode** wählen.
3. Modus `monitor` (Start) auswählen und bestätigen.

![Options-Flow „Set mode" mit den Optionen off / monitor / enforce](images/set-mode.svg)

> [!TIP]
> Der Modus lässt sich auch per Aktion `tessera.set_mode` setzen (z. B. für Automationen) — siehe
> [Services & Referenz](#services--referenz).

---

## Rollen, Grants & Mitgliedschaften

Das Modell besteht aus drei Bausteinen. Alle werden über **Tessera → Konfigurieren** (Options-Flow)
oder Services gepflegt — **nie** über `configuration.yaml`.

### 1. Rollen

Eine **Rolle** bündelt Rechte (z. B. `eg_nutzer`, `og_nutzer`, `gast`). Anlegen: Konfigurieren →
**Add role** (`role_id`, Name, Beschreibung).

> [!NOTE]
> Das Flag **`is_admin`** (das eine Rolle auf HAs globales `is_admin` = die `change`-Stufe hebt) ist
> **kein** Feld im „Add role"-Dialog. Es wird ausschließlich über die Aktion `tessera.import`
> (Feld `roles`) bzw. den Store gesetzt — bewusst, weil es die stärkste Stufe ist.

### 2. Grants (die eigentliche Rechtevergabe)

Ein **Grant** verknüpft **Bereich/Etage × Rolle** mit `read` und/oder `control`:

| Ebene | Womit | Wirkung |
|---|---|---|
| **Area-Grant** | Panel-Klick oder `add_area_grant` | Rechte für **einen Bereich** (primär, ~90 % der Pflege) |
| **Floor-Grant** | Panel-Klick oder `tessera.set_floor_grant` | Rechte für die **ganze Etage** (alle Bereiche darauf) |
| **Label-Grant** | Labels-Board-Klick oder `tessera.set_label_grant` | additive Rechte für **alles, was ein Label auflöst** (Entität + Gerät + Bereich) |
| **Entity-Override** | `tessera.import` (`entity_overrides`) | additive Einzel-Entity-Rechte |

Wirkung der Stufen je Rolle:

| Stufe | Bedeutung | Entspricht |
|---|---|---|
| `read` | Zustand ansehen | — |
| `control` | ansehen **und** bedienen | schließt `read` ein |
| `change` | globale Admin-Rechte | HAs `is_admin` (nicht bereichsscoped) |

**Label-Grants** sind die querschnittliche Dimension: Ein Label ist ein Tag, das du *quer* durchs Haus
vergibst — ein Label-Grant schneidet also durch Etagen und Bereiche. Ein Label-Grant erfasst die
**Vereinigung** aus — Entitäten, die das Label direkt tragen **+** Entitäten von *Geräten* mit dem Label
**+** Entitäten von *Bereichen* mit dem Label (genau so, wie Home Assistant selbst ein Label-Target
auflöst). Wie jeder Grant ist er additiv/allow-only, und `control` schließt `read` ein. Setzen im
**Labels-Board** (siehe [Panel](#das-admin-panel-tessera-area-board)) oder per `tessera.set_label_grant`
/ `tessera.import` (`label_grants`).

> [!TIP]
> Ein Label ist das richtige Werkzeug für ein Anliegen, das **über Räume hinweg** gilt — z. B. ein
> `security`-Label an jeder Kamera, jedem Schloss und Türsensor, mit `read` für eine `gast`-Rolle —
> statt einzelne Entity-Overrides zusammenzuklauben. Das Label muss in HA bereits existieren: unter
> **Einstellungen → Labels** anlegen/zuweisen (oder in den Entitäten-/Geräte-Tabellen mehrfach
> zuweisen), erst dann in Tessera darüber granten.

> [!CAUTION]
> Ein Label-Grant kann **deutlich breiter sein, als er aussieht**: Geräte- und Bereichs-Vererbung ziehen
> weit mehr Entitäten hinein, als buchstäblich getaggt sind. **Klappe die Label-Zeile im Panel (Monitor)
> auf und lies die aufgelöste Entitäten-Zahl, bevor du scharf schaltest.**

### 3. Mitgliedschaften

Eine **Mitgliedschaft** ordnet einen **HA-Nutzer** einer oder mehreren Rollen zu (`by_user`).
Setzen per Aktion `tessera.set_membership` (`user_id`, `role_ids`).

> [!TIP]
> Die `user_id` findest du unter **Einstellungen → Personen → Benutzer → [Nutzer]** in der URL
> (`/config/users/<user_id>`). Nutzer **ohne** Zuordnung erhalten die interne Default-Rolle
> (allow-nothing) — sie sehen also nichts, statt versehentlich alles.

> [!NOTE]
> `by_group` (Rollen aus Authentik/OIDC-Gruppen) wird gespeichert und ist derzeit wirkungslos. Aktuell gilt `by_user` per
> `user_id`. Zum OIDC-Setup siehe [FAQ](#faq).

Das ganze Modell lässt sich auch in **einem** idempotenten Aufruf provisionieren — siehe
[`tessera.import`](#services--referenz).

---

### Rollenvorschau mit Authentik

1. Gib einem eigenen Dienstkonto ohne Superuser-Rechte über eine Rolle die globalen
   Rechte `authentik_core.view_user` und `authentik_core.view_group`. Lege ein Token mit
   dem Verwendungszweck **API Token** an und schalte den Ablauf aus. Bei ablaufenden
   API-Tokens wechselt Authentik den Schlüssel automatisch, je nach Einstellung schon nach
   30 Minuten, und Tessera verliert den Zugriff. Lösche das Token, wenn du es nicht mehr
   brauchst. Einzelobjektrechte können Teillisten liefern,
   die vollständig aussehen.
2. Öffne **Tessera → Konfigurieren → Authentik verbinden**. Gib die HTTPS-Discovery-Adresse
   ein, die `hass-oidc-auth` verwendet, und das API-Token. Verwende in Authentik den
   Subject-Modus **hashed user ID**, damit Tessera die vorhandenen OIDC-Anmeldungen in
   Home Assistant zuordnen kann.
3. Wähle **Gruppe zuordnen** und dann **Probelauf**. Prüfe die vorgeschlagenen Vergaben
   und Entzüge. Die Vorschau lässt Nutzer und Rechte in Home Assistant unverändert.
4. Wähle **Abgleich einschalten**. Verlange in `hass-oidc-auth` vorhandene Nutzer
   (`require_existing_user`), schalte nach der Einrichtung die automatische Verknüpfung
   per Name ab (`automatic_user_linking`) und setze `roles.admin` auf einen leeren Text:

   ```yaml
   auth_oidc:
     features:
       require_existing_user: true
       automatic_user_linking: false
     roles:
       admin: ""
   ```

   Lass die Zeile `admin: ""` stehen. Fehlt sie, verwendet `hass-oidc-auth` den
   Standard-Gruppennamen `admins` und macht neue Konten aus dieser Gruppe zu
   Administratoren. Starte Home Assistant nach der YAML-Änderung neu.

   Bestätige die Vorschau und die OIDC-Einstellungen. Du kannst einzelne passende
   Handrollen übernehmen lassen. Der Dialog listet diese Zuweisungen vor der Bestätigung
   auf.

Im Modus **Durchsetzen** wendet Home Assistant die abgeglichenen Rollen an. Tessera
fragt Authentik alle fünf Minuten ab. Entzüge bei vorhandenen Konten brauchen einen
zweiten Abruf im selben Lauf. Gelöschte Authentik-Konten brauchen zwei erfolgreiche
Läufe. Wartet ein Entzug auf dich, prüfe die Änderungen unter **Entzüge freigeben**.
Im Panel siehst du den letzten Erfolg und was noch offen ist. Als Admin kannst du
den Abgleich über `tessera.sync_directory` sofort auslösen.

Ist Authentik nicht erreichbar, bleiben die bisherigen Zuweisungen bestehen. Die API
kann Teillisten liefern, die vollständig aussehen. Fehlen mehrere Konten in der Liste,
kann Tessera eine Freigabe verlangen. Entzogene Rollen können zurückkommen, sobald
ein fehlendes Konto wieder auftaucht.

Wenn du die Rollen eines Nutzers von Hand speicherst, gelten alle gewählten Rollen
als Handrollen. Lässt du eine Rolle weg, die weiter durch eine Gruppe begründet ist,
kommt sie beim nächsten Abgleich als verwaltete Rolle zurück. Ändere die Gruppe oder
die Zuordnung, wenn die Rolle dauerhaft wegfallen soll.

**Schalte vor einem Downgrade den Abgleich aus und warte, bis die Änderung wirksam ist.**
Unter **Abgleich ausschalten** kannst du verwaltete Rollen entziehen oder als Handrollen
behalten. Das geht auch bei fehlender oder beschädigter Zuordnungsdatei. Mit
**Herkunft bestätigen** läuft ein eingeschalteter Abgleich sofort weiter. Bestehende
Rollen gelten dann als von Hand vergeben und werden nicht mehr automatisch entzogen.

Home Assistant speichert das Token im Integrationseintrag unter `.storage` und nimmt es
in seine Backups auf. Nach dem Ausschalten löscht **Authentik-Verbindung entfernen**
die gespeicherte Verbindung und die Gruppenzuordnungen.


## Das Admin-Panel „Tessera" (Area-Board)

In der Seitenleiste erscheint (nur für Administratoren) die Seite **Tessera**. Ein Umschalter oben,
**`Bereiche ↔ Labels`**, wechselt zwischen zwei Boards: dem **Area-Board** (Grants nach Etage/Bereich)
und dem **Labels-Board** (Grants nach Label). Zusammen sind sie die zentrale, visuelle Pflege-Oberfläche
für Grants.

![Area-Board: nach Etage gruppiert, je Rolle die Spalten Floor und Area, mit Doppel-Markierung und aufklappbaren Entitäten](images/panel-areaboard.svg)

**Aufbau:**

- **Zeilen** sind nach **Etage gruppiert**. Je Etage gibt es eine **Kopfzeile** und darunter deren
  **Bereiche** (eingerückt).
- **Je Rolle zwei Spalten:**
  - **Floor** — das von der Etage **geerbte** Recht. Auf der **Etagen-Kopfzeile** ist diese Zelle
    **klickbar** (setzt den Grant der ganzen Etage); auf den Bereich-Zeilen zeigt sie den geerbten
    Wert nur **an** (gestrichelt, nicht editierbar).
  - **Area** — der **direkte** Bereich-Grant, **klickbar**.
- **Grant per Klick** — jede editierbare Zelle zykelt: `none → read → read+control → none`.
- **„doppelt"** markiert eine Zelle, deren Bereich zusätzlich gewährt, was die Etage schon gibt
  (redundant, kein Fehler).
- **Aufklappen** (Chevron an der Bereich-Zeile) listet die von Tessera aufgelösten **Entitäten** des
  Bereichs — sie erben das Bereich-Recht und haben daher keine eigenen Wertespalten.

**Das Labels-Board** (Umschalter → **Labels**) listet deine Home-Assistant-**Labels** als Zeilen, je mit
einem Farb-Punkt (die HA-Farbe des Labels) und der Zahl der aufgelösten Entitäten. Je Rolle gibt es eine
editierbare Zelle, die `none → read → read+control → none` zykelt; klappt man eine Label-Zeile auf,
erscheinen genau die Entitäten, die der Grant abdeckt — oft über mehrere Etagen und Bereiche hinweg.
Labels werden **zuerst in HA getaggt**; Tessera grantet nur über bestehende.

![Labels-Board: der Umschalter Bereiche↔Labels, Labels als Zeilen mit Read-/Control-Zelle je Rolle, ein Label aufgeklappt bis zu den über Bereiche hinweg aufgelösten Entitäten](images/panel-labels.svg)

> [!TIP]
> Oben zeigt das Panel eine **Vorschau** (Rollen, Entitäten, Read-/Control-Grants) — im `monitor`
> ist das die risikofreie Kontrolle, ob dein Modell das Gewünschte ergibt, **bevor** du scharf
> schaltest.

---

## Enforce scharfschalten — mit Preflight

> [!IMPORTANT]
> `enforce` schreibt real in den HA-Auth-Store. Führe **zuerst** den Preflight aus und lies
> [Was zu beachten ist](#was-zu-beachten-ist).

### Schritt 1 — Preflight (read-only)

Führe die Aktion **`tessera.preflight`** aus (Entwicklerwerkzeuge → Aktionen, „Antwort abrufen").
Sie ändert **nichts** und liefert:

- `would_enforce_succeed` — ob `enforce` gelingen würde,
- `blocked_reason` / `blocked_detail` — was ggf. blockt,
- `d9` — Klassifikation installierter Custom-Components (siehe [D9-Gate](#das-d9-gate)),
- `lint` — Konflikte im Modell,
- `model` — Rollen/Grants/Mitgliedschaften + kompilierte Entitätszahlen.

Erst wenn `would_enforce_succeed: true` und `blocked_reason: null` sind, ist alles bereit.

Preflight meldet außerdem `status`, ausgesetzte Ziele (`suspended`), wirkungslose
Gruppenzuordnungen (`inactive_group_mappings`) und Konten mit globalem Leserecht (`global_read_users`).

### Schritt 2 — Die fail-closed Gate-Sequenz

Beim ersten Umschalten auf `enforce` kann ein blockierter Plan auf `monitor` zurückfallen.
Bei laufendem `enforce` bleibt der vorherige Stand wirksam und Tessera meldet `stale`.
Scheitert ein Schreibvorgang, versucht Tessera den vorherigen Stand wiederherzustellen.

```
Version → Resolver/Store → Compile → D9-Gate → Linter → Lockout-Precheck → Snapshot → Apply
```

### Schritt 3 — Scharf schalten

**Tessera → Konfigurieren → Set mode → `enforce`** (oder Aktion `tessera.set_mode` mit `mode: enforce`).

Der „Money-Shot" eines RBAC-Produkts — dasselbe Dashboard, einmal als Admin (voll), einmal als
eingeschränkter Nutzer (gefiltert):

![Links: Dashboard als Admin (alle Bereiche). Rechts: dasselbe Dashboard als eingeschränkter Nutzer — nur die erlaubten Bereiche](images/before-after.svg)

### Schritt 4 — Verifizieren

Melde dich mit dem **Nicht-Admin-Testkonto** an: es sollte nur die erlaubten Bereiche/Entitäten
sehen und bedienen können. `tessera.preflight` sollte weiterhin `mode: enforce` melden, und in
**Einstellungen → System → Reparaturen** darf **keine** Tessera-Meldung stehen.

### Status im Panel

Das sichtbare Panel aktualisiert den Status alle 30 Sekunden.

Das Panel zeigt den gewünschten Modus und den tatsächlichen Stand (`status.effective` in der
Vorabprüfung). Lies bei Abweichungen den angezeigten Grund und **Einstellungen → System → Reparaturen**.

| Panel | Vorabprüfung | Bedeutung |
|---|---|---|
| Aus | `off` | Tessera ist aus. |
| Vorschau aktiv | `monitor` | Die Vorschau ist aktiv. Ein blockierter Erstversuch mit `enforce` kann hierher zurückfallen. |
| Rechte aktiv | `enforced` | Tessera hat den angewandten Rechtestand bestätigt. |
| Rechte nicht auf dem aktuellen Stand | `stale` | Laufendes `enforce` konnte den neuen Stand nicht anwenden. Frühere Rechte können weiter gelten. Entzüge und neue Konten können noch unberücksichtigt sein. |
| Ältere Tessera-Rechte noch aktiv | `legacy_live` | `off` oder `monitor` ist gespeichert, frühere Tessera-Rechte gelten aber noch. Wähle den gewünschten Modus ausdrücklich erneut. |
| Zurücksetzen noch unbestätigt | `restore_pending` | Das Zurücksetzen läuft noch oder ist unbestätigt. Bei gefordertem Neustart starte Home Assistant neu und prüfe den Zustand erneut. |
| Aktuelle Rechte unbestätigt | `unknown` | Tessera kann die aktuellen Rechte nicht bestätigen. Prüfe die Reparaturhinweise. |

Das Panel zählt auch ausgesetzte Rechte und Konten mit globalem Leserecht. Es nennt Konten mit
unklaren Admin-Rechten und Konten ohne Gruppe.

---

## Was zu beachten ist

Der wichtigste Abschnitt. Bitte vor dem Produktivbetrieb lesen.

Tessera bündelt Registry- und Nutzeränderungen für etwa 2 Sekunden (Debounce) und kompiliert dann
automatisch neu. Blockiert ein Linter-Konflikt oder ein D9-Veto den Plan, bleibt `enforce` mit den
zuletzt angewandten Berechtigungen aktiv und unter Reparaturen erscheint
**„Tessera could not recompile — enforce stays active“**. Die nächste Registry- oder
Nutzeränderung löst einen neuen Versuch aus, und Grants können bis zur Aufhebung der Blockade
hinter dem aktuellen Registry-Stand zurückbleiben.

### Der Versions-Guard und HA-Updates

> [!IMPORTANT]
> Tessera schreibt über **private/undokumentierte HA-Auth-APIs**. Ein Laufzeit-Guard
> (`SUPPORTED_HA_AUTH_FEATURES`) erlaubt den Schreibpfad auf den validierten HA-**Feature-Linien**
> (aktuell **2026.7**, **2026.8**, **2026.9**, **2026.10**, **2026.11**, **2026.12** und **2027.1**, d. h. jedes Patch innerhalb dieser
> Linien; zuletzt validiertes Release **2026.12.0**). HA liefert Auth-Store-Breaking-Changes nur in der
> Monats-Linie aus, daher
> funktionieren Patch-Updates weiter, und nur ein **nicht validiertes Monats-Release** pausiert
> `enforce`.

**Was bei einem HA-Monats-Update passiert:**

1. Eine unvalidierte Monats-Linie sperrt neue Enforce-Schreibvorgänge.
2. Bereits angewandte Gruppen bleiben im Auth-Store. Tessera behält den Wunschmodus `enforce`
   und meldet `stale` oder einen unbestätigten Vorgang.
3. Sobald Tessera die Linie unterstützt, kann es den weiterhin gewählten Modus wieder anwenden.
4. Über `off` oder `monitor` kannst du die Bindungen mit der öffentlichen Auth-API lösen.
   Prüfe die Rechte nach dem nächsten HA-Neustart. Fehlt eine Zielgruppe, nennt Reparaturen den
   offenen Vorgang.

### Owner- & Admin-Bypass

> [!WARNING]
> Home-Assistant-**Owner** und **Administratoren** unterliegen Tessera **nicht** — sie sehen und
> schalten immer alles. Wer eingeschränkt werden soll, darf **kein** Admin sein. Zum Testen der
> Einschränkung brauchst du ein **Nicht-Admin**-Konto.

### Allow-only

Tessera vergibt Rechte additiv. Bei Überschneidungen gilt die **Vereinigung** der Etagen- und
Bereichsrechte (im Panel „doppelt“). HA-eigene Admin-Rechte bleiben erhalten. Tessera entzieht
nachweislich selbst vergebene Adminrechte zusammen mit der Rolle. Die HA-Gruppe `system-read-only`
behält Leserecht auf alle Entitäten. Panel und Preflight zählen betroffene verwaltete Konten.

### Label-Breite & Vererbung

Ein **Label-Grant** löst über Entität **+** Gerät **+** Bereich auf, sein Scope ist also mindestens das
Getaggte und oft mehr. Read-lastige Label-Scopes wirken zudem mit den
[bekannten Leak-Pfaden](#bekannte-leak-pfade) unten zusammen. Vor dem Scharfschalten: **Label-Zeile im
Panel (Monitor) aufklappen** und die aufgelöste Entitäten-Zahl lesen. Labels werden zuerst in HA
getaggt — Tessera grantet ein bestehendes Label, es erstellt keines.

### Bekannte Leak-Pfade

> [!CAUTION]
> Tessera schützt vor Fehlbedienung. Die von Entitätsrechten nur eingeschränkt erfassten
> HA-Funktionen nennt die [Sicherheitsrichtlinie](../SECURITY.md#bekannte-grenzen-kein-bug--by-design-dokumentiert).
> Home Assistant filtert den Verlauf nach Leserecht.

- **Bereich als Dienstziel.** HA kann den ganzen Aufruf ablehnen, wenn das Konto eine steuerbare
  Entität im Bereich nicht bedienen darf. Vergib Bedienrechte für den ganzen Bereich oder
  wähle erlaubte Entitäten einzeln. Beobachtet auf Home Assistant 2026.7.0.

### Ausgesetzte Rechte

Wenn ein Ziel fehlt oder Tessera es nicht mehr als dasselbe Objekt erkennt, setzt Tessera das
Recht bei der Neuberechnung aus. Das kann bei einer geänderten Entitäts-ID oder einer Neuanlage
unter derselben ID passieren. Prüfe markierte Ziele im Panel und vergib gewünschte Rechte neu.
Das Bearbeiten einer Zelle an einem ausgesetzten Ziel entfernt dessen alte Rechte. Die Aktion
`tessera.clear_suspended_grants` löscht alle derzeit ausgesetzten Rechte.

Beim Upgrade übernimmt Tessera für bestehende Rechte das aktuelle Ziel. Prüfe unter Reparaturen,
ob es einen Hinweis auf Ziele gibt, die seit der Einrichtung von Tessera neu angelegt wurden.
Bereits vorher ersetzte Ziele lassen sich beim Upgrade unter Umständen nicht erkennen.

### Unklare Admin-Rechte klären

Tessera lässt beim Anwenden Admin-Rechte mit unklarer Herkunft bestehen und nennt die betroffenen
Konten im Panel. Bevor du Admin-Rechte änderst, stelle sicher, dass du dich mit einem zweiten
aktiven Eigentümer- oder Admin-Konto anmelden kannst. Öffne das betroffene Konto unter
**Einstellungen → Personen → Benutzer** und entscheide:

| Gewünschte Admin-Rechte | Vorgehen |
|---|---|
| Über Tessera | Behalte die Tessera-Admin-Rolle und schalte **Administrator** in Home Assistant aus. Bei erfolgreicher Anwendung vergibt Tessera das Recht neu. |
| Keine | Entziehe die Tessera-Admin-Rolle und schalte **Administrator** in Home Assistant aus. |
| Direkt über Home Assistant | Entziehe die Tessera-Admin-Rolle und schalte **Administrator** aus. Warte, bis Tessera das Ausschalten verarbeitet hat und der Hinweis verschwindet. Schalte **Administrator** dann wieder ein. |

Beim Zurücksetzen können Admin-Rechte mit unklarer Herkunft entfallen. Kläre sie vor dem Wechsel
zu `off`.

### Das D9-Gate

Installierte Custom-Components mit **auth-mutierenden** Flächen (z. B. ein OIDC-Provider) blocken
`enforce` **fail-closed**, bis ein Admin sie bewusst bestätigt (`tessera.acknowledge_component`,
gebunden an Domain + Version + Content-Hash). Generische Komponenten laufen per Default durch. Der
Preflight listet unter `d9` alle Verdikte.

### Fallback-Gründe

`tessera.preflight` / die Reparatur nennen einen Grund, warum `enforce` nicht (oder nicht mehr) läuft:

| `blocked_reason` / `refused_reason` | Bedeutung | Abhilfe |
|---|---|---|
| `version` | HA-Monats-Linie nicht validiert | Auf passende Tessera-Version warten/aktualisieren |
| `d9` | eine Custom-Component blockt (auth-Fläche, nicht ge-ackt) | Komponente prüfen und ggf. `acknowledge_component` |
| `admin_handover` | Apply würde das letzte aktive Admin-Konto entziehen | Zweites aktives Konto mit Admin- oder Eigentümerrechten einrichten |
| `allow-only` | eine Policy-Form verletzt allow-only | Modell/Import prüfen |
| `write_failed` | Schreibfehler beim Anwenden | Panel und Reparaturen auf Rücksprung oder offenen Vorgang prüfen |

---

## Services & Referenz

Alle Services sind **admin-only**. Modus- und Grant-ändernde Services laufen über den geschützten,
Apply-Pfad. Gespeicherte Änderungen können bei einer Blockade unwirksam bleiben. Die Aktion meldet das als Fehler.

| Service | Felder | Zweck |
|---|---|---|
| `tessera.set_mode` | `mode` (`off`/`monitor`/`enforce`, Pflicht) | Betriebsmodus setzen |
| `tessera.preflight` | — (liefert Antwort) | read-only Enforce-Readiness (Verdikt, D9, Linter, Modell) |
| `tessera.recompile` | — | alle Einträge im aktuellen Modus neu kompilieren (in `enforce`: nativer Re-Apply) |
| `tessera.set_membership` | `user_id` (Pflicht), `role_ids` (Objekt/Liste, Pflicht) | Nutzer → Rolle(n) zuordnen |
| `tessera.set_floor_grant` | `floor_id`, `role_id`, `read`, `control` (alle Pflicht) | Etagen-Grant setzen |
| `tessera.set_label_grant` | `label_id`, `role_id`, `read`, `control` (alle Pflicht) | Label-Grant setzen/entfernen |
| `tessera.acknowledge_component` | `domain` (Pflicht) | eine D9-blockende Component freigeben |
| `tessera.revoke_component_ack` | `domain` (Pflicht) | eine D9-Freigabe zurücknehmen |
| `tessera.clear_suspended_grants` | — | ausgesetzte Grants löschen |
| `tessera.import` | `roles`, `memberships`, `area_grants`, `floor_grants`, `label_grants`, `entity_overrides` (alle Objekt, optional) | ganzes Modell in **einem** idempotenten Aufruf provisionieren (bereitgestellt = ersetzt, weggelassen = bleibt) |

> [!TIP]
> `tessera.import` ist der schnellste Weg, ein komplettes Haushaltsmodell aufzusetzen oder
> versioniert (z. B. aus einem Skript) zu pflegen. `is_admin` je Rolle wird hier über `roles` gesetzt.

Area-Grants selbst werden im Panel per Klick gesetzt (WebSocket `tessera/matrix/set_grant`) bzw. über
den Options-Flow (**Add area grant** / **Remove area grant**). Floor- und Label-Grants werden an ihren
Panel-Zellen gesetzt (`tessera/matrix/set_floor_grant` / `set_label_grant`) oder über die passenden
Services — der Options-Flow deckt derzeit nur Area-Grants ab.

### Konfigurationsreferenz — wo welche Einstellung lebt

Tessera wird über den **Options-Flow** (Konfigurieren), das **Panel**, **Services** oder `tessera.import`
konfiguriert — **nie** über `configuration.yaml`. Diese Übersicht bildet jede Einstellung auf ihren
Setz-Weg ab und markiert, was heute **keinen Klick-Weg** hat und einen Service bzw. `import` braucht:

| Einstellung | Options-Flow | Panel | Service | `import` |
|---|:---:|:---:|:---:|:---:|
| Betriebs-`mode` | ✅ Set mode | — | `set_mode` | — |
| Rolle anlegen / löschen | ✅ Add/Remove role | — | — | ✅ `roles` |
| Rollen-**Name** / Beschreibung | ✅ | — | — | ✅ `roles` |
| Rollen-**`is_admin`** (die `change`-Stufe) | ❌ | ❌ | ❌ | ✅ `roles` |
| **Area-Grant** | ✅ Add/Remove area grant | ✅ Area-Zelle | — | ✅ `area_grants` |
| **Floor-Grant** | ❌ | ✅ Floor-Zelle | `set_floor_grant` | ✅ `floor_grants` |
| **Label-Grant** | ❌ | ✅ Labels-Board | `set_label_grant` | ✅ `label_grants` |
| **Entity-Override** | ❌ | ❌ | ❌ | ✅ `entity_overrides` |
| **Mitgliedschaft** (Nutzer → Rollen) | ❌ | ❌ | `set_membership` | ✅ `memberships` |
| D9-Freigabe | ❌ | ❌ | `acknowledge_component` / `revoke_component_ack` | — |

> [!NOTE]
> **Aktuelle Klick-UI-Lücken (Roadmap).** Drei Einstellungen haben noch keinen Klick-Weg und werden per
> `tessera.import` (oder den genannten Service) gesetzt: **`is_admin`** (bewusst — es ist die stärkste
> Stufe), **Entity-Overrides** (der einzige Einzel-Entity-Regler — nur `import`) und
> **Nutzer→Rollen-Mitgliedschaften** (`tessera.set_membership` oder `import`). Das Modell *setzt* alle
> drei voll durch; nur die Editier-UI fehlt noch. Zwei Store-Felder sind bewusst **inert**:
> `membership.by_group` (OIDC-Gruppe→Rolle, zurückgestellt — v1 nutzt `by_user`) und `policy.staging`
> (reservierter interner Puffer). Beide zu setzen hat heute keine Wirkung.

---

## Fehlerbehebung

### „Tessera fell back to monitor mode" (Reparatur)

Ein blockierter Erst-Apply kann fail-closed auf `monitor` fallen. Bei bereits angewandten Rechten
bleibt der Wunschmodus `enforce`. Führe `tessera.preflight` aus und lies `blocked_reason`:

- `version` → warte auf Tessera-Unterstützung für deine HA-Linie. Prüfe danach den Panel-Status.
- `d9` → siehe [D9-Gate](#das-d9-gate).
- `policy_missing` → importiere eine gesicherte Policy oder wähle ausdrücklich `off`.
- sonst → siehe [Fallback-Gründe](#fallback-gründe).

### „Konfigurieren" zeigt kein Modus-Menü / öffnet das Panel

Ab **v0.8.1** öffnet **Konfigurieren** den Options-Flow (mit **Set mode**), das Panel liegt in der
Seitenleiste. Bei älteren Versionen aktualisiere Tessera — oder setze den Modus übergangsweise per
Aktion `tessera.set_mode`.

### Ein Nutzer sieht weiterhin alles

Prüfe der Reihe nach:

1. Ist der Nutzer **Admin/Owner**? Dann greift der **Bypass** — er wird nie eingeschränkt.
2. Hat das Konto `system-read-only` oder zeigt das Panel einen anderen Zustand als `enforced`?
3. Hat der Nutzer eine **Mitgliedschaft**? (ohne Rolle: Default = allow-nothing).
4. Registry- und Nutzer-Änderungen kompilieren selbst neu (entprellt, etwa 2 s). Nach
   Modelländerungen außerhalb von Panel/Options-Flow `tessera.recompile` ausführen.

### Änderungen wirken nicht

Im Zustand `monitor` bleiben Modelländerungen in der Vorschau. Prüfe im Panel den tatsächlichen
Zustand und den Grund. Bei `stale` gelten möglicherweise noch frühere Rechte.

### Ein Label-Grant trifft mehr (oder weniger) Entitäten als erwartet

Ein Label-Grant expandiert über die **Entitäten + deren Geräte + deren Bereiche** des Labels. Klappe die
Label-Zeile im Panel (Monitor) auf, um die exakt aufgelöste Menge zu sehen. Ist sie leer, ist dem Label
noch nichts zugewiesen — tagge Entitäten/Geräte/Bereiche zuerst in HA (**Einstellungen → Labels** oder
die Mehrfachzuweisung in den Entitäten-/Geräte-Tabellen).

---

## FAQ

**Werden meine Nutzer eingeschränkt, wenn ich HA update?**
Sie bleiben eingeschränkt (die native Durchsetzung überlebt das Update), aber Tessera pausiert die
aktive Verwaltung, bis der Versions-Guard nachgezogen ist. Siehe
[Versions-Guard](#der-versions-guard-und-ha-updates).

**Funktioniert das über meinen Reverse-Proxy / Cloudflare-Tunnel?**
Ja — die Durchsetzung sitzt im HA-Core (`check_entity`) und ist netzpfad-agnostisch.

**Wie richte ich es mit Authentik/OIDC-Nutzern ein?**
Richte die OIDC-Anmeldung und die Nutzer in Home Assistant ein. Du kannst ihre Rollen
von Hand per `user_id` (`by_user`) zuweisen oder wie oben beschrieben mit Authentik
abgleichen. Halte Bewohner aus Authentik-Gruppen heraus, die ihnen native Admin-Rechte
in Home Assistant geben.

**Kann ich einzelne Entitäten statt ganzer Bereiche freigeben?**
Ja, additiv über `entity_overrides` (via `tessera.import`).

**Kann ich ein Recht vergeben, das über Räume hinweg gilt (z. B. alle Kameras)?**
Ja — ein **Label-Grant**. Tagge die Entitäten/Geräte mit einem Home-Assistant-Label und vergib dann
`read`/`control` auf dieses Label (Labels-Board oder `tessera.set_label_grant`). Das Label muss in HA
bereits existieren.

**Werden Daten in die Cloud gesendet?**
Nein. Tessera arbeitet **rein lokal** (HA-Auth-Store + eigener Store), keine Cloud, keine Telemetrie.

---

## Deinstallation & Wiederherstellung

> [!CAUTION]
> **Erst `off`, dann deaktivieren oder entfernen.** Prüfe zuerst, ob Tessera den Rückweg bestätigt hat.

1. Wähle **Tessera → Konfigurieren → Modus wählen → `off`**, solange Tessera läuft.
2. Warte, bis im Panel `off` bestätigt ist. Wird ein Neustart verlangt, starte Home Assistant neu
   und prüfe den Zustand erneut. Teste die erwarteten Rechte mit einem Konto ohne Admin-Rechte.
3. Deaktiviere oder entferne Tessera unter **Geräte & Dienste**. Wenn du Tessera deinstallierst,
   entferne es danach aus HACS und starte Home Assistant neu.

Beim Neuladen bleiben die angewandten Rechte bestehen. Beim Deaktivieren einer geladenen
Integration versucht Tessera, auf `monitor` zu wechseln und die Rechte zurückzusetzen. Beim
Entfernen versucht Tessera den Rückweg zu `off`. Scheitert bereits das Laden von Tessera, kann es
beim Deaktivieren nichts zurücksetzen. Setze deshalb zuerst `off`, solange die Integration läuft.

**Wiederherstellung von Hand.** Melde dich als Eigentümer oder Administrator an. Öffne
**Einstellungen → Personen → Benutzer** und bearbeite jedes betroffene Konto. Stelle dort die
gewünschte Home-Assistant-Gruppe wieder ein und speichere. Prüfe vor einem Admin-Entzug, dass ein
weiteres aktives Admin- oder Eigentümerkonto verfügbar ist. Prüfe die Rechte danach mit dem
betroffenen Konto. Falls Tessera noch läuft, setze zuerst `off`, damit `enforce` die manuelle
Änderung nicht erneut überschreibt. Wenn das Entfernen die Wiederherstellung offen lässt, kann
eine Neuinstallation sie fortsetzen. Wurden die Rechte auf einer ungeprüften HA-Linie
zurückgesetzt, prüfe sie nach dem nächsten Neustart in Home Assistant. Danach kannst du den
Hinweis ignorieren.

Installiere eine ältere Tessera-Version erst nach bestätigtem `off`. Warte bei einer offenen
Änderung oder Wiederherstellung auf den Abschluss.

---

## Mitwirken, Sicherheit & Credits

- **Mitwirken:** besonders willkommen sind Tests auf vielfältigen Multi-User-Setups und
  HA-Versions-Kompatibilität — siehe [CONTRIBUTING](../CONTRIBUTING.md).
- **Sicherheitslücken:** bitte **nicht** öffentlich als Issue, sondern über GitHub **Private
  Vulnerability Reporting** — siehe [SECURITY](../SECURITY.md).
- **Entwicklungsmodell:** jeder Auth-Schreibpfad durchläuft vor dem Merge ein adversariales
  Mehr-Agenten-Gate plus Mutationsproben — offen einsehbar in [`reports/`](../reports) und
  [`exchange/`](../exchange).
- **Lizenz:** [MIT](../LICENSE) © 2026 Michael Scholz.
