# Wartung — Home-Assistant-Versions-Tracking

Tessera schreibt teils über **nicht-öffentliche HA-Auth-APIs** (z. B. den internen Auth-Store, das
Gruppen-Objektmodell). Home Assistant gibt für diese **keine** Stabilitätsgarantie — sie können sich
zwischen Releases ändern. Das ist die größte Dauer-Belastung des Projekts. Dieses Dokument hält den
Prozess fest, der Tessera trotzdem sicher und installierbar hält.

## Das Risiko in einem Satz

Ein HA-Update kann eine interne API verschieben oder entfernen → Tesseras Schreibpfad bricht →
**im schlimmsten Fall falsche Rechte oder ein Lockout**. Deshalb gibt es mehrere ineinandergreifende
Schutzschichten.

## Schutzschichten

1. **Code-Guard auf die validierten HA-Feature-Linien.** Der Auth-Schreibpfad prüft im Code gegen die
   Menge validierter HA-**Feature-Linien** `YEAR.MONTH` (derzeit **`2026.7`**, **`2026.8`**,
   **`2026.9`**, **`2026.10`**, **`2026.11`**, **`2026.12`** und **`2027.1`**, `SUPPORTED_HA_AUTH_FEATURES`; zuletzt validiertes Release `2026.12.0`). Jedes
   Patch innerhalb einer validierten Linie passiert; auf einem **nicht validierten Monats-Release** wird der
   Enforce-/Schreibpfad **fail-closed blockiert** (`compute_enforce_plan` liefert einen
   `blocked`-Plan). Bereits angewandte Rechte bleiben wirksam, der Status kann `stale` sein. HA liefert
   Auth-Store-Breaking-Changes nur in der Monats-Linie aus; die Patch-Toleranz ist daher bewusst und
   kein blindes Weiterschreiben über Monatsgrenzen. Mehrere Linien gleichzeitig zu führen ist Absicht:
   wer eine HA-Version zurückhängt, verliert `enforce` nicht.

   **Frühwarnung in CI:** vier Contract-Test-Dateien prüfen gegen das *installierte* HA, nicht
   gegen Test-Doubles (die per Konstruktion immer zu ihren Protokollen passen):

   | Datei | prüft |
   |---|---|
   | `tests/test_ha_auth_contract.py` | den privaten Auth-Subset (`AuthStore._groups`/`_store`/`async_get_groups`/`_data_to_save`, `models.Group`, `PolicyPermissions`) — und wird **rot**, sobald CI auf einer nicht validierten Linie läuft |
   | `tests/test_ha_registry_contract.py` | die Device-Registry-Formen, die der Resolver liest: Mapping vs. iterierbare `devices`-View, `child_devices`, `ChildDeviceEntry.{id,area_id,parent_device_id}` |
   | `tests/test_ha_schema_contract.py` | dass `import voluptuous` genau dann probatio liefert, wenn probatio installiert ist (HAs Shim), und dass Tessera dieselbe Bibliothek baut, mit der HA validiert |
   | `tests/test_ha_policy_contract.py` | die **ganze Kette** Grant → Resolver → Compiler → HAs echtes `PolicyPermissions.check_entity`, inklusive eines Child-Devices — der Netz gegen Semantik-Drift |

   Dazu läuft **`mypy --strict` pro Linie** in derselben Matrix: HA annotiert seine
   Schema-Parameter bis 2026.9 als voluptuous und ab 2026.10 als probatio, und der `quality`-Job
   sieht davon nur die eine Version, die `pytest-homeassistant-custom-component` gerade auflöst.

   **Vorlauf statt Nachlauf:** der Job `HA upcoming line (pre-release)` installiert nightly
   `pip install --pre homeassistant` und fährt dieselben Contract-Tests gegen die **kommende**
   Linie. Jede bisher validierte Linie wurde erst *nach* HAs Release gediffed — in der Zwischenzeit
   stand `enforce` bei Nutzern still. Rot in diesem Job heißt: neue Linie da, diffen.

   **Rot wird sichtbar, nicht nur protokolliert.** Scheitern die Contract-Tests oder `mypy` in diesem
   Job, öffnet CI ein öffentliches Issue mit Label **`ha-upcoming`** (HA-Version, welche Prüfung rot
   ist, Link zum Lauf); ist schon eines offen, bekommt es einen Kommentar und den aktuellen Titel. Der
   nächste grüne Lauf schließt es selbst. Scheitert schon die Installation der Vorabversion (PyPI,
   kaputtes Beta-Wheel), wird **kein** Issue angelegt — das ist Infrastruktur, kein Signal.
   Anlass: Ab HA 2026.11 war der Job tagelang rot, ohne dass es jemand sah; aufgefallen ist es erst
   durch einen Nutzer (Issue #71).

   **Regel: validieren, bevor HA ausliefert.** Ein `ha-upcoming`-Issue während der Beta-Woche
   heißt: Diff (Schritt 1 unten) und das Release mit der erweiterten Linie **vor** HAs
   Release-Termin schneiden. Erscheint HA ohne validierte Linie, bleiben bei sofortigem Update bereits angewandte Rechte
   stehen und Tessera kann keine neuen Enforce-Pläne anwenden.
2. **HACS-Mindestversion — bewusst NICHT gesetzt (Entscheidung, kein offener Punkt).**
   `hacs.json` trägt keinen `homeassistant`-Pin. Ursprünglich, weil die `hacs/action`-Validierung
   den Wert als *künftiges* Minimum ablehnte; inzwischen aus einem inhaltlichen Grund: ein Pin
   würde HACS die Installation auf **älteren** Instanzen verweigern — und `off`/`monitor` sind
   ohne den privaten Enforce-Schreibpfad nutzbar. Ein Rückweg verwendet die öffentliche Auth-API.
   Der Pin würde also genau den Nutzern die Installation nehmen, denen Tessera gefahrlos nützt,
   um sie vor einem Schreibpfad zu schützen, den der Code-Guard aus #1 ohnehin fail-closed
   blockiert. Erst wenn Tessera eine untere HA-Grenze hätte, die auch `monitor` betrifft, wird der
   Pin richtig.
3. **Blockierte Anwendung und Rückweg.** Ein blockierter Erst-Apply kann auf `monitor` fallen.
   Bei laufendem `enforce` bleibt der gewünschte Modus erhalten. `stale` zeigt, dass Entzüge und
   neue Konten noch unberücksichtigt sein können. Ein fehlgeschlagener Apply versucht auf seinen
   vorherigen nativen Stand zurückzuspringen.

   > **Nuance (Dev-E2E 2026-07-01, `spike/reports/tessera-dev-e2e-report-2026-07-01.md`):**
   > Der damalige D9-Block hinterließ einen konsistenten nativen Stand, zeigte aber `monitor`.
   > Heute steht dafür `stale`. Ein vorhandener Altfall mit gewünschtem `monitor` und weiterhin
   > gebundenen Konten meldet `legacy_live`, bis der gewünschte Modus erneut explizit gewählt wird.
   >
   > Der Wechsel aus `enforce` auf `monitor` oder `off` ist ein Restore. Danach berechnet
   > `monitor` die Vorschau ohne Enforce-Schreibvorgänge. Neuladen belässt angewandte Rechte.
   > Vor Deaktivierung und Entfernen erst `off` wählen und den Rückweg prüfen. Auf einer
   > unvalidierten HA-Linie Rechte nach dem nächsten Neustart in HA prüfen.

## Prozess pro HA-Release

Der Pin `SUPPORTED_HA_AUTH_VERSION` nennt immer eine **Release-Version**. Die Contract-Matrix
fährt bei der Vorbereitung die Beta. Für die Regel „vor HAs Liefertermin releasen“ ist der PR
bis zum HA-Liefertermin fertig (Entscheidung Michael, 2026-11-26).

Für **jedes** neue Home-Assistant-Release:

1. **Quellen diffen (bevor irgendetwas angehoben wird).** Die neue Linie ist erst dann validiert, wenn
   der von den Adaptern angefasste Subset unverändert ist. Konkret gegen den zuletzt validierten Tag:

   ```
   homeassistant/auth/auth_store.py     # _groups, _store, async_get_groups, _data_to_save
   homeassistant/auth/models.py         # models.Group (id/name/policy/system_generated)
   homeassistant/auth/permissions/      # PolicyPermissions + entities-Policy-Shape
   homeassistant/auth/__init__.py       # async_get_users, async_get_user, async_update_user
   homeassistant/helpers/storage.py     # Store: Optionen, async_load, async_save samt Fehlerverhalten
   ```

   Ein reiner Versions-Bump ohne diesen Diff ist **kein** Validieren, sondern Raten.
2. **Testen** — die Integrations-Tests gegen die neue HA-Version laufen lassen (idealerweise per
   nightly/matrix-CI, die mehrere HA-Versionen abdeckt). Besonderes Augenmerk: Auth-Store-Schreiben,
   Rebind, Restore. `tests/test_ha_auth_contract.py` prüft dabei das installierte HA selbst.
3. **Bei grünem Lauf:** die neue Linie zu `SUPPORTED_HA_AUTH_FEATURES` hinzufügen (die alte Linie
   **bleibt** drin, solange ihr Subset kompatibel ist) und `SUPPORTED_HA_AUTH_VERSION` auf die neueste
   getestete Release-Version setzen; ggf. ein neues PATCH/MINOR-Release schneiden.
4. **Bei gebrochener interner API:**
   - den Versions-Guard anpassen (neue HA-Version erkennen, Enforce fail-closed blockieren),
   - (optional, sobald gesetzt) die `hacs.json`-Mindestversion anheben,
   - eine neue **MAJOR**-Version veröffentlichen (Bruch der Kompatibilität),
   - den Bruch im Changelog + den Release Notes klar benennen.

## Schema-Bibliothek (voluptuous → probatio)

Home Assistant migriert in **zwei** Schritten, die nicht zusammenfallen:

| Linie | Laufzeit | Annotationen |
|---|---|---|
| 2026.7 / 2026.8 | voluptuous | voluptuous |
| **2026.9** | probatio (via `install_as_voluptuous()`) | **noch voluptuous** |
| **2026.10+** | probatio | **probatio** |

Deshalb gibt es *keinen* Import, der auf allen vier validierten Linien typprüft:
`import voluptuous` fällt auf 2026.10 durch, `import probatio` auf 2026.9 — gemessen, nicht
vermutet. `custom_components/tessera/_vol.py` importiert daher zur **Laufzeit** voluptuous (HAs
unterstützter Weg für Custom-Integrationen, löst sich ab 2026.9 auf probatio auf) und lässt den
Namen für den Typchecker bewusst `Any`. Die Laufzeit-Hälfte dieser Annahme hält
`tests/test_ha_schema_contract.py` fest.

**Achtung, das ist ein bewusst akzeptiertes Risiko:** HA deklariert ab 2026.9 **nur noch probatio**
und aliast `voluptuous` beim Start per `probatio.compat.install_as_voluptuous()`; ein echtes
`voluptuous` liegt nur noch transitiv bei (`annotatedyaml`, `hass-nabucasa`). Warum wir trotzdem
`voluptuous` importieren — und die **drei Auslöser**, bei denen auf `probatio.*` migriert wird
(dann MAJOR, mit HA-Minimum) — steht in
[ADR 0006](../decisions/0006-schema-library-compat-over-migration.md).

## Validierte Linien (Diff-Protokoll)

Jede Zeile ist das Ergebnis von Schritt 1+2 des Prozesses oben — kein Versions-Bump, sondern ein
nachvollziehbarer Diff gegen den zuvor validierten Tag.

| Linie | Diff gegen | Ergebnis | Verifiziert |
|---|---|---|---|
| `2026.7` | — | Basis-Linie | 2026-07-06 (v0.9.1) |
| `2026.8` | 2026.7.1 | `auth_store.py` byte-identisch, `permissions/` unverändert, `models.Group` unverändert | 2026-08-16 (v0.9.2) |
| `2026.9` | 2026.8.1 | `auth_store.py` + `models.py` byte-identisch. `permissions/entities.py` geändert (Area-Sub-Policy löst jetzt die *effektive* Area eines Geräts auf, `dr.async_get_effective_area_id`, für Child-Device-Vererbung) — **für Tessera nicht erreichbar**: der Compiler emittiert ausschließlich `entity_ids`-Leaves (hart geprüft in `_assert_allow_only_policy`) | 2026-10-25 (v0.9.4) |
| `2026.10` | 2026.9.4 | `auth_store.py` byte-identisch; `models.Group` unverändert (`models.py` bekam nur PKCE-Felder am `AuthFlowContext` = Login-Flow, nicht das Gruppenmodell). `permissions/` tauschte `voluptuous` gegen `probatio` (HA ruft `install_as_voluptuous()` beim Import) — Schema-**Bibliothek** bei identischer Policy-Shape; HAs echtes `PolicyPermissions` gewährt weiterhin genau Tesseras allow-only-Policy | 2026-10-25 (v0.9.4) |
| `2026.11` | 2026.10.4 | Gegen das Release **2026.11.1** wiederholt: `auth_store.py`, `models.py` und alle 9 Dateien in `permissions/` **byte-identisch**. `auth/__init__.py` geändert (Login-Flow, paralleles Provider-Init, `DuplicateCredentialsError`) — die drei von Tessera aufgerufenen `AuthManager`-Methoden `async_get_users`/`async_get_user`/`async_update_user` sind **unverändert**. Device-Registry stark umgebaut (`DeviceInfo` als Dataclass), die vom Resolver gelesenen Formen bleiben (Registry-Contract grün). Contract-Tests 17/17 + `mypy --strict` grün gegen 2026.11.1. Auslöser: Issue #71 | 2026-11-15 (v0.9.5) |
| `2026.12` | 2026.11.1 → 2026.12.0b0 → **2026.12.0** | `models.py` und alle 9 Dateien in `permissions/` byte-identisch. Sechs Hunks in `auth_store.py` betreffen das Tracking für Long-Lived-Tokens mit verzögertem Speichern und Flush beim Stop. `_data_to_save()` bricht im neuen dreizeiligen Prolog den Timer ab. Serialisierung, `_groups`, `self._store` und `async_get_groups` bleiben unverändert. Gegen das Release **2026.12.0** wiederholt: `auth_store.py`, `models.py`, `auth/__init__.py`, alle 9 Dateien in `permissions/` und `helpers/device_registry.py` sind zwischen `2026.12.0b0` und `2026.12.0` **byte-identisch** (gleiche Blob-Hashes); Pin auf `2026.12.0`. **Nachtrag v0.10.0:** `helpers/storage.py` hat in 2026.12 `Store._private` und `Store._atomic_writes` entfernt; das Kontroll-Lesen nutzt seither nur öffentliche Attribute. Endtest auf einer echten Instanz mit 2026.12.3. | 2026-11-26 (Beta), 2026-12-03 (Release, v0.9.6) |
| `2027.1` | 2026.12.4 → **2027.1.0b0** | `permissions/` byte-identisch. `models.py`: nur `repr=False` für Anmeldedaten und Tokens. `auth_store.py`: Widerruf nicht eingelöster Anmeldedaten und `owner` für den Store; `_groups`, `_data_to_save()` und `async_get_groups` unverändert. `auth/__init__.py`: nur die Prüfung neuer Anmeldedaten; die drei genutzten `AuthManager`-Methoden unverändert. **`helpers/storage.py` wirkt auf Tessera:** `Store.async_save()` wirft Schreibfehler, statt sie nur zu protokollieren; die bestätigenden Schreibwege behandeln seit v0.10.2 beides gleich. Die Auth-Datei trägt zusätzlich `owner`. Contract-Tests, `mypy --strict` und die volle Suite grün gegen `2027.1.0b0`. **Offen:** gegen das Release `2027.1.0` wiederholen, dann den Pin setzen. | 2027-01-02 (v0.10.2) |

Belegt durch `tests/test_ha_auth_contract.py` gegen das jeweils installierte HA — der CI-Matrix-Job
`HA auth contract` fährt jede dieser Linien (`2026.7.1`, `2026.8.1`, `2026.9.4`, `2026.10.4`, `2026.11.1`, `2026.12.0`, `2027.1.0b0`).

> **Child-Devices (HA 2026.9+):** Ein Child-Device ohne eigene Area erbt die Area des
> Eltern-Geräts. `resolver._device_area_by_id()` löst diese **effektive** Area auf — dieselbe Regel
> wie HAs `device_registry.async_get_effective_area_id` — und Child-Devices zählen auch im
> Label-Pfad, wenn sie das Label **selbst** tragen (HA erbt Labels nie vom Eltern-Gerät). Eine am
> Child gesetzte Area gewinnt immer. Geschlossen mit v0.9.5.

> **`DeviceRegistry.devices` als Mapping ist ab HA 2026.9 deprecated** (`report_usage`, entfällt in
> **2027.9**); unterstützt ist nur noch das Iterieren der Einträge. `resolver._iter_device_entries()`
> liest ein echtes Mapping (HA 2026.7/2026.8, Test-Doubles) weiter als Mapping und iteriert alles
> andere — die Linie bestimmt also den Zugriffsweg, ohne HA-Version abzufragen. **Vor HA 2027.9**
> muss der Mapping-Pfad raus; bis dahin ist er die Kompatibilität zu den älteren validierten
> Linien.

## Versions-Invarianten

- **`manifest.json` → `version`** ist **byte-genau** gleich dem GitHub-Release-Tag. HACS nutzt das
  jüngste Release als Update-Ziel; eine Abweichung führt zu inkonsistenten Update-Anzeigen.
- **Semantische Versionierung:** `MAJOR.MINOR.PATCH`. MAJOR = Kompatibilitätsbruch (auch ein
  angehobenes HA-Minimum), MINOR = Feature, PATCH = Fix.
- **Releases statt nur Tags:** Nutzer pinnen auf konkrete Releases, die zu ihrer HA-Version passen.

- **Vor einem Downgrade den Verzeichnisabgleich ausschalten.** Wähle in den Tessera-Optionen
  **Abgleich ausschalten** und entscheide, ob du verwaltete Rollen entziehst oder als
  Handrollen behältst. Warte, bis der Abgleich aus und die Änderung wirksam ist.
  Ältere Versionen können die Herkunft verwalteter Rollen beim Speichern verlieren.
- **Downgrade erst nach bestätigtem `off`.** Frühere Tessera-Versionen kennen
  `.storage/tessera.runtime` nicht. Ein offener Vorgang kann beim Downgrade unbeachtet bleiben.

## Changelog

Jedes Release dokumentiert in [`CHANGELOG.md`](../CHANGELOG.md): neue getestete HA-Version(en), die
HA-Mindestversion, und jeden Bruch einer internen API. So können Nutzer eine Tessera-Version wählen,
die zu ihrer HA-Instanz passt.
