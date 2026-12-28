# Tessera

> Rollenbasierte Zugriffskontrolle (RBAC) für Home Assistant — *Read / Control* × **Rolle** × **Bereich**.

**Deutsch** · [English](README.md)

Tessera ist ein eigenständiges Berechtigungssystem für Home Assistant. Es schließt eine seit
Jahren offene Lücke: HA kennt nur drei feste Systemgruppen, kein UI für feingranulare Rechte und
einen Owner-Bypass. Tessera kompiliert deklarative Richtlinien (**Rolle × Bereich × Aktion**) zu
**nativen** HA-`PolicyPermissions` und schreibt sie — **im `enforce`-Modus** — in den
Home-Assistant-Auth-Store. **Kein Monkeypatch, kein Core-Fork.**

> ⚠️ **Sicherheitskritische Integration.** Tessera verändert, wer in deiner Home-Assistant-Instanz
> was sehen und tun darf. Im `enforce`-Modus **schreibt Tessera aktiv** in den HA-Auth-Store. Lies das
> **[Sicherheitsmodell](#sicherheitsmodell-ehrlich)** unten, bevor du `enforce` aktivierst — und beachte
> den **[Projektstatus](#projektstatus)**: Durchsetzung ist gebaut, verdrahtet und in einer **Live-Instanz
> nachgewiesen** (Dev-E2E + laufender Betrieb); breite Erprobung über viele Setups steht noch aus.
> **Beginne trotzdem mit `monitor`**, sichte die berechneten Verdicts und wechsle erst dann bewusst zu `enforce`.

## Was Tessera tut

- **Deklarative Policies** — Rollen × Bereiche × Aktionen. Pro Bereich × Rolle vergibst du im Panel
  **Read** (ansehen) und/oder **Control** (bedienen); eine dritte Stufe **change** entspricht
  HAs globalem `is_admin` (siehe [Sicherheitsmodell](#sicherheitsmodell-ehrlich)).
- **Compiler** — übersetzt Policies in native HA-`PolicyPermissions` (expandiert Bereiche, Etagen und
  Labels zu Entity-IDs, inkl. der area-losen Direkt-Entitäten, die HAs `area_ids` allein verfehlt).
- **Linter** — prüft Policies vor dem Anwenden auf Konflikte und Lücken.
- **Mitgliedschaften** — lokale Rollen pro HA-Konto (`by_user`), auf Wunsch abgeglichen mit
  **Authentik-Gruppen** (standardmäßig aus, mit Probelauf). `by_group` wird gespeichert und hat keine
  Wirkung; die Vorabprüfung zählt solche Zuordnungen in `inactive_group_mappings`.
- **Admin-Panel** „Tessera" in der HA-Seitenleiste (nur Administratoren), mit Umschalter
  `Bereiche ↔ Labels` zwischen zwei Boards: einem **Area-Board** (je Rolle die Herkunftsspalten
  **Floor | Area**, klickbar zum Setzen von Grants, Doppelvergabe-Markierung, aufklappbar bis auf
  Entity-Ebene) und einem **Labels-Board** — Labels als Zeilen mit editierbarer Zelle je Rolle,
  aufklappbar bis zu den Entitäten, die ein Label auflöst.
- **Drei Betriebsmodi** mit nicht-eingreifendem Default — siehe unten.

## Wie sich Tessera zu anderen Ansätzen verhält

Tessera ist nicht der erste Versuch, Home Assistant nutzerbezogene Rechte zu geben — und das ist
eine gute Nachricht: Es zeigt, dass der Bedarf real ist. Es gibt mehrere
Alternativen, und Tessera geht bewusst einen anderen Weg. Der ehrliche Vergleich:

| | **Durchsetzungs-Mechanismus** | **Scoping-Modell** | **Labels** |
|---|---|---|---|
| **Tessera** | **Native** HA-`PolicyPermissions`, geschrieben in den Auth-Store — **kein Monkeypatch, kein Core-Fork**; Apply mit Vorabprüfung und Journal | **Bereich / Etage als erstklassige Achse** × Rolle × *view / operate / change* | **Lebende Dimension** — Label × Rolle; später passende Entitäten werden beim nächsten Compile neu aufgelöst |
| [`SamAthanas/user-rbac`](https://github.com/SamAthanas/user-rbac) | Middleware, die **Core-Service-Calls abfängt / patcht** (das eigene README weist darauf hin, dass dies bei HA-Updates brechen kann) | Rolle × Domain / Entity, Aktions-Ebene | — |
| [`Darkdragon14/ha-access-control-manager`](https://github.com/Darkdragon14/ha-access-control-manager) | Native HA-Gruppen-Permissions | Gruppe × Entity, read / write | Einmal-Bulk-Helfer (laut dessen README erben später hinzugefügte Entitäten mit demselben Label **nicht** automatisch) |
| [`FezVrasta/ha-rbac`](https://github.com/FezVrasta/ha-rbac) | Proxy vor Home Assistant (laut Projekt Alpha) | — | — |

**Warum du Tessera wählen könntest:**

- **Es patcht den Home-Assistant-Core nicht.** Rechte werden in HAs *native* Gruppen-
  `PolicyPermissions` kompiliert. Setze vor dem Deaktivieren oder Entfernen den Modus auf `off`
  und prüfe das Ergebnis. Der [Guide](docs/GUIDE.de.md#deinstallation--wiederherstellung) beschreibt
  auch die Wiederherstellung von Hand.
- **Bereiche und Etagen sind die primäre Achse**, kein nachträglicher Aufsatz über Entitäten —
  Grants lesen sich so, wie du über dein Haus denkst.
- **Labels bleiben lebendig.** Ein Label-Grant wird bei jedem Compile neu aufgelöst; eine Entität,
  die du nächsten Monat taggst, ist abgedeckt, ohne den Grant erneut anzufassen.
- **Nicht-eingreifend per Default.** `off → monitor → enforce`: Du *beobachtest* die berechneten
  Verdikte, bevor je etwas geschrieben wird — hinter einer fail-closed Gate-Sequenz mit
  unveränderlichem Snapshot und automatischer Wiederherstellung.

Wenn du heute simples Aktions-Blocken willst und mit einer Abfang-Schicht leben kannst, ist
`user-rbac` populär und ausgereift. Wenn du HA-Gruppen ohnehin von Hand pflegst, passt
`ha-access-control-manager` zu dieser Denkweise. Tessera ist für dich, wenn du **bereichszentrische,
deklarative Rechte willst, die in native HA-Permissions kompiliert werden — mit einem sicheren,
monitor-first Rollout.**

## Projektstatus

**Veröffentlicht (v0.10.0) · im HACS-Default-Store · `enforce` dev-erprobt und in einer Live-Instanz aktiv · breite Multi-Setup-Erprobung erwünscht.**

Was sich geändert hat, steht im [Changelog](CHANGELOG.md).

| Baustein | Stand |
|---|---|
| **Core** (Store · Compiler · Linter · Schema · Config-Flow) | ✅ funktionsfähig |
| **Monitor** (read-only Vorschau + Matrix-Panel) | ✅ funktionsfähig |
| **Enforce-Maschinerie** (Plan · Bindings · Write+Guards · Restore/Recovery) | ✅ gebaut, adversarial gegated |
| **Enforce-Verdrahtung** (`mode=enforce` schaltet scharf) | ✅ verdrahtet — `mode=enforce` schreibt nativen Auth; Status zeigt gewünschte und tatsächliche Wirkung |
| **Area-Board-Panel** (Floor\|Area-Herkunft · Doppel-Markierung · Entity-Aufklappen · Area+Floor editierbar) | ✅ funktionsfähig |
| **End-to-End gegen Dev-Instanz + Live-Betrieb** | ✅ Dev-E2E durchlaufen + Live-`enforce` verifiziert; **breiter Multi-Setup-Soak erwünscht** |
| **HACS-Aktivierung** (`hacs.json` · HACS+hassfest-CI · Brand-Icon) | ✅ erledigt |
| **HACS** (public · getaggte Releases) | ✅ v0.2.0–v0.10.0 · **im HACS-Default-Store** seit 18.10.2026 ([hacs/default#8877](https://github.com/hacs/default/pull/8877)) |

Die ganze Geschichte — Vision, Phasen, was als Nächstes kommt und **wo wir Unterstützung gut
gebrauchen können** — steht in der **[ROADMAP](ROADMAP.md)** und in **[CONTRIBUTING](CONTRIBUTING.md)**.

## Ausführliche Anleitung

Vollständige **Einrichtung & Nutzung** — Installation, Betriebsmodi, Rollen/Grants/Mitgliedschaften,
Area-Board-Panel, `enforce` mit Preflight, **„was zu beachten ist"** (Versions-Guard/HA-Updates!),
Troubleshooting und FAQ — mit Screenshots:

**📖 [Deutsch](docs/GUIDE.de.md) · [English](docs/GUIDE.md)**

## Installation (HACS)

> Tessera ist **im HACS-Default-Store** (seit 18.10.2026): **HACS → Integrationen** öffnen, nach
> **Tessera** suchen, herunterladen, Home Assistant neu starten, dann die Integration hinzufügen.
> Aktuelles Release: **v0.10.0**.
>
> Der Custom-Repository-Weg unten funktioniert weiterhin und bleibt dokumentiert — für ein
> gepinntes Release oder wenn dein HACS den Store-Eintrag noch nicht kennt:

1. HACS öffnen → Drei-Punkte-Menü oben rechts → **Custom repositories**.
2. URL: `https://github.com/NoSilver78/tessera` · Kategorie: **Integration** → **ADD**.
3. Tessera in der HACS-Liste auswählen und herunterladen.
4. **Home Assistant neu starten.**
5. **Einstellungen → Geräte & Dienste → Integration hinzufügen → Tessera**.

**Getestete HA-Linien:** Home Assistant **2026.7.x–2026.12.x** (zuletzt validiertes Release
**2026.12.0**, siehe [Version-Guard](#version-guard-private-ha-apis)). Der Guard akzeptiert Patches
in validierten Linien und sperrt neue Enforce-Schreibvorgänge auf anderen Monats-Linien.

## Sicherheitsmodell (ehrlich)

Tessera kennt drei Betriebsmodi. **Der Default ist nicht-eingreifend.**

| Modus | Wirkung |
|---|---|
| `off` | Löst die Tessera-Bindungen und beendet Vorschau und Durchsetzung. |
| `monitor` | Löst beim Wechsel aus `enforce` zuerst die Bindungen. Danach berechnet Tessera die Vorschau und zeigt Abweichungen in Panel und Logs. |
| `enforce` | Tessera **schreibt** die kompilierten Permissions aktiv in den HA-Auth-Store (native Gruppen-`PolicyPermissions` + Rebind der `group_ids`) und greift real in Zugriffe ein. |

> **Aktueller Stand:** `enforce` schreibt nativen Auth-Zustand nach HA-Versionsprüfung, Compile,
> [D9-Gate](docs/GUIDE.de.md#das-d9-gate), Linter, Aussperrprüfung und gesichertem Snapshot.
> Ein blockierter Erst-Apply kann auf `monitor` fallen. Bei laufendem `enforce` bleibt der zuletzt
> angewandte Stand wirksam und Tessera meldet `stale`. Ein fehlgeschlagener Apply wird auf seinen
> vorherigen Stand zurückgeführt. Breite Erprobung steht weiter aus (siehe [ROADMAP](ROADMAP.md)).
> Beginne mit `monitor`, prüfe die Vorschau und wechsle dann bewusst zu `enforce`.

### Allow-only-Modell
Tessera vergibt Berechtigungen additiv. HA-eigene Administratorrechte bleiben erhalten. Tessera
kann nachweislich selbst vergebene Adminrechte entziehen. Owner und Systemkonten werden beim Apply
ausgelassen. HA-Konten in `system-read-only` behalten das Leserecht auf alle Entitäten. Panel und
Vorabprüfung nennen die Anzahl der betroffenen Konten.

### Dokumentierte Leak-Pfade (bekannte Grenzen)
- **Leseoberflächen:** Kamera-Streams, Templates, Logbuch, Statistik, Medien, Registries,
  Dashboard-Inhalte über WebSocket und Assist können Informationen über die Matrix hinaus zeigen.
  HA filtert den Verlauf nach Leserecht der Entitäten.
- **Aktionen:** To-do-Einträge verschieben, Skripte starten, Automationen ohne Nutzerbezug und
  Dienste ohne Entitätsziel können außerhalb der Entitätsprüfung liegen.
- **Offene Verbindungen:** Ein Rechteentzug schließt laufende Verbindungen nicht automatisch.

> Tessera schützt vor Fehlbedienung. Die Grenzen der Datenabschottung stehen in
> [SECURITY.md](SECURITY.md#bekannte-grenzen-kein-bug--by-design-dokumentiert).

### Version-Guard (private HA-APIs)
Tessera schreibt teils über **private/undokumentierte HA-Auth-APIs**, für die Home Assistant **keine**
Stabilitätsgarantie gibt — sie können zwischen Releases brechen. Schutz:

- **Aktiver Schutz (Laufzeit-Guard):** `SUPPORTED_HA_AUTH_FEATURES` erlaubt **2026.7 bis
  2026.12** einschließlich Patch-Releases. Auf einer unvalidierten Monats-Linie bleiben angewandte
  Rechte bestehen und der Status ist `stale`. `off` nutzt die öffentliche Auth-API. Prüfe den
  Rückweg nach dem nächsten HA-Neustart (siehe [Guide](docs/GUIDE.de.md#der-versions-guard-und-ha-updates)).
- Ein zusätzlicher `hacs.json`-Pin der HA-Mindestversion ist **bewusst noch nicht** gesetzt (die
  HACS-Validierung lehnte den Wert als künftiges Minimum ab); die eigentliche Absicherung ist und
  bleibt der Laufzeit-Guard oben.
- Bricht eine interne API, wird die getestete Version angehoben und eine neue Version veröffentlicht.

Mehr dazu: **[docs/MAINTENANCE.md](docs/MAINTENANCE.md)**.

## Datenschutz

Tessera verarbeitet **ausschließlich lokal** Account-/Rollen-/Bereichszuordnungen (HA-Benutzer,
Rollen, Bereichszuweisungen — personenbezogene Daten i. S. d. DSGVO). **Keine Cloud, keine
Telemetrie.** Persistenz nur lokal (HA-Auth-Store + Tesseras eigener Store).

## Mitwirken

Tessera ist bewusst offen für Beitragende — besonders **Tests auf vielfältigen Multi-User-Setups**,
**HA-Versions-Kompatibilität** und **Feedback zum RBAC-Modell**. Wo genau Hilfe gebraucht wird, steht
in **[CONTRIBUTING.md](CONTRIBUTING.md)** (Abschnitt *Help wanted*).

## Sicherheitslücken melden

Bitte **nicht** öffentlich als Issue. Nutze GitHub **Private Vulnerability Reporting** (Tab *Security*
des Repos) — Details in **[SECURITY.md](SECURITY.md)**.

## Entwicklung (transparent)

Tessera wird in einem ungewöhnlichen, bewusst dokumentierten Modell gebaut: **Claude** (Architektur,
Gate, Audit), **Codex** (Implementierung) und Michael (Eigentümer/Orchestrierung). Der Sinn ist
**Sicherheit durch Mehraugen-Prinzip**: jeder Auth-Schreibpfad durchläuft vor dem Merge ein
**adversariales Mehr-Agenten-Gate** (mehrere unabhängige, skeptische Reviewer) plus
**Mutationsproben** (Tests werden gezielt gebrochen, um zu beweisen, dass sie den Regress fangen).
Der Prozess ist offen einsehbar: [`CONTRACT.md`](CONTRACT.md), [`CLAUDE_WORKFLOW.md`](CLAUDE_WORKFLOW.md),
die Übergaben in [`exchange/`](exchange/) und die Gate-Reviews in [`reports/`](reports/).

## Lizenz

[MIT](LICENSE) © 2026 Michael Scholz
