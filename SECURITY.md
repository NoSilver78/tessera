# Sicherheitsrichtlinie

Tessera verändert Home-Assistant-Zugriffsrechte und schreibt in den Auth-Store. Sicherheit hat
darum hohe Priorität. Danke, dass du hilfst, Tessera sicher zu halten.

## Eine Lücke melden

**Bitte melde Sicherheitslücken NICHT als öffentliches Issue.**

Nutze **GitHub Private Vulnerability Reporting**: Repo → Tab **Security** → **Report a vulnerability**.
So bleibt die Meldung privat, bis ein Fix verfügbar ist.

Bitte beschreibe nach Möglichkeit:
- betroffene Tessera-Version + Home-Assistant-Version,
- Modus (`off` / `monitor` / `enforce`),
- Reproduktionsschritte und die beobachtete vs. erwartete Wirkung,
- ob Rechte fälschlich **gewährt** (Privilege Escalation) oder Nutzer fälschlich **ausgesperrt**
  (Lockout) wurden.

Wir bestätigen den Eingang zeitnah, halten dich über den Fortschritt auf dem Laufenden und nennen
dich auf Wunsch in den Release Notes.

## Im Scope (besonders relevant)

- **Privilege Escalation** — ein Nutzer erhält Zugriff, den seine Rollen nicht gewähren.
- **Lockout** — eine legitime Owner-/Admin-Wiederherstellung wird unmöglich.
- **Guard-Umgehung** — Umgehen der allow-only-Assertion, des Lockout-Prechecks oder der
  Owner/System-Konten-Schonung.
- **Secret-Leak** — Tessera schreibt Geheimnisse/Token in Logs, State oder Repairs.
- **Fehlerhafte Restore-/Recovery-Logik** — ein abgebrochener `enforce`-Lauf hinterlässt einen
  unsicheren oder nicht wiederherstellbaren Zustand.

## Bekannte Grenzen (kein Bug — by design dokumentiert)

Tessera hilft, Fehlbedienung in einem Haushalt zu vermeiden. Für eine Trennung vertraulicher
Daten sind getrennte Home-Assistant-Instanzen nötig.

- **Lesen.** Die Entitätsrechte decken Kamera, Vorlagen (Templates), Logbuch, Statistik, Medien,
  Registries, Assist und Dashboard-Inhalte über WebSocket nur eingeschränkt ab. Home Assistant filtert
  den Verlauf (History) nach dem Leserecht der jeweiligen Entität.
- **Bedienen.** Für das Verschieben von To-do-Einträgen gelten die Entitätsrechte nur eingeschränkt.
  Skripte können ohne Prüfung der Entitätsrechte starten. Dienste ohne Entitätsziel
  können außerhalb der Entitätsprüfung liegen.
- **Automationen und Verbindungen.** Automationen laufen ohne den Bezug zum auslösenden
  Nutzerkonto. Nach einem Entzug können offene Verbindungen weiter bestehen.
- **HA-eigene Rechte.** Eigentümer und HA-Administratoren haben globalen Zugriff. Auch eine
  Tessera-Rolle mit `is_admin` vergibt instanzweite Admin-Rechte. Die HA-Gruppe `system-read-only`
  behält ihr globales Leserecht, unabhängig von der Matrix. Panel und Vorabprüfung zählen
  betroffene verwaltete Konten.
- **Zwischen Änderungen.** Bisherige Rechte können bis zur nächsten bestätigten Anwendung weiter
  gelten. Bei blockierter Aktualisierung eines laufenden `enforce` meldet Tessera `stale`.
  Entzüge und neue Konten können noch unberücksichtigt sein.

- **Abgleich mit Authentik.** Wer Authentik verwaltet, verwaltet über die zugeordneten
  Gruppen auch Tessera-Rechte. Bei vorhandenen Konten kann es bis zum nächsten Lauf
  bis zu fünf Minuten dauern. Der Entzug braucht einen bestätigenden Abruf und wird
  mit der nächsten bestätigten Anwendung wirksam. Gelöschte Konten brauchen zwei
  erfolgreiche Läufe. Fehler oder eine ausstehende Freigabe können den Entzug verzögern.
  Offene Sitzungen bleiben bestehen. Ohne weitere Rollen greifen für von Tessera
  verwaltete Nutzer die leeren Standardrechte. Eigene Home-Assistant-Rechte bleiben bestehen.

- **Private HA-APIs.** Der Versions-Guard sperrt neue Enforce-Schreibvorgänge auf unvalidierten
  HA-Linien. Für den Rückweg verwendet Tessera die öffentliche Auth-API.

## D9-Vorprüfung (Enforce-Gate) — Sicherheitsmodell

Bevor `enforce` aktiviert wird, klassifiziert die **D9-Vorprüfung** alle installierten
Custom-Components. Ihr Zweck ist **Konflikt-Vermeidung**, kein Malware-Sandbox:

- **Threat-Model:** HA-Custom-Components führen beliebigen, voll privilegierten Python-Code aus.
  Eine *bösartige* Komponente kann jeden statischen Gate aushebeln — dagegen schützt D9 nicht und
  gibt das auch nicht vor. D9 verhindert **versehentliche Konflikte** (eine andere Komponente, die
  parallel denselben Auth-/Gruppen-Zustand verwaltet) und vermeidet ein falsches Sicherheitsgefühl.
- **Default-Posture (bewusste Entscheidung):** Nur Components, die den **verwalteten Auth-Zustand
  mutieren können** (erkannte Auth-API-Marker), **oder nicht statisch analysierbar** sind
  (kompiliert `.so/.pyd`, unparsebar/dynamisch), blockieren `enforce` — und auch das nur, solange
  sie nicht per **Ack** (Domain+Version+Content-Hash) oder kuratierter Klassifikation freigegeben
  sind. **Alles andere — generische UI-Surfaces (HTTP/Service/WebSocket) und unbekannte Components
  ohne Auth-Surface — läuft per Default.** Das ist bewusst eine *fail-open*-Haltung für
  Nicht-Auth-Surfaces; sie ersetzt die ursprüngliche „alles blockiert"-Haltung, die `enforce` auf
  realen Installationen unbenutzbar machte. Der Verlass liegt damit auf der **Vollständigkeit der
  Auth-Marker-Liste** (introspektiv gegen die installierte HA-Auth-API gepflegt).
- **Statische-Scan-Grenzen:** Die Auth-Erkennung ist ein Token-basierter AST-Scan echter
  HA-Auth-API-Namen. Ehrliche **Over-Matches** (z. B. ein reiner Type-Hint auf `UserMeta`) sind
  **sichere Über-Blockaden** und per Ack auflösbar. Bewusste Verschleierung ist — gemäß Threat-Model
  — out of scope. Fehlende Marker für echte HA-Auth-Mutations-Pfade sind hingegen **im Scope**
  (bitte melden).

## Unterstützte Versionen

Sicherheitskorrekturen erfolgen im aktuellen Entwicklungsstand. Tessera akzeptiert für
`enforce` die Home-Assistant-Monatslinien **2026.7 bis 2026.12** einschließlich ihrer
Patchversionen. Zuletzt validiert wurde **2026.12.0**. Der Laufzeit-Guard prüft
`SUPPORTED_HA_AUTH_FEATURES` und blockiert neue Enforce-Schreibvorgänge auf ungeprüften Linien.

Bereits angewandte Rechte können dabei weiter gelten. Tessera kann auf Anforderung die Bindungen
über die öffentliche Auth-API lösen, sofern die Zielgruppen vorhanden sind. Prüfe die Rechte auf
einer ungeprüften Linie nach dem nächsten HA-Neustart. Tessera verzichtet auf einen zusätzlichen HACS-Versionspin, damit der Guard im Betrieb greift
und der Rückweg verfügbar bleibt. Details stehen
in der [Wartungsdoku](docs/MAINTENANCE.md#schutzschichten).

## Verantwortungsvolle Offenlegung

Bitte gib uns angemessene Zeit, einen Fix zu veröffentlichen, bevor du Details öffentlich machst.
Wir handeln zügig und transparent.
