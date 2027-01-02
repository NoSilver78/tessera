# Changelog

Alle nennenswerten Änderungen an Tessera werden hier dokumentiert.

Das Format orientiert sich an [Keep a Changelog](https://keepachangelog.com/de/1.1.0/), und das
Projekt folgt [Semantic Versioning](https://semver.org/lang/de/).

## [Unreleased]

## [0.10.2] — 2027-01-02

**Vor dem Update auf Home Assistant 2027.1 installieren.** Ältere Tessera-Versionen pausieren
`enforce` auf dieser Linie. Bestehende Rechte bleiben beim Update gleich.

### Hinzugefügt

- **HA 2027.1 als validierte Auth-Linie.** Der Versions-Guard akzeptiert jetzt die Linien
  **2026.7 bis 2027.1**. Im Quelldiff von `2026.12.4` zu `2027.1.0b0` ist `auth/permissions/`
  byte-identisch. `auth/models.py` blendet nur Geheimnisse in der Textdarstellung aus.
  `auth/auth_store.py` widerruft neuerdings nicht eingelöste Anmeldedaten. `_groups`,
  `_data_to_save()` und `async_get_groups` sind unverändert.
- Die Contract-Matrix fährt zusätzlich `2027.1.0b0`. Der Release-Pin bleibt bis zum stabilen
  HA-Release auf `2026.12.0`.

### Behoben

- **Schreibfehler auf HA 2027.1.** Home Assistant meldet einen fehlgeschlagenen Schreibvorgang
  jetzt als Ausnahme, statt ihn nur zu protokollieren. Tessera wertet beides gleich: Ein Apply oder
  Rückweg gilt als unbestätigt und behält den genauen Grund im Status. Scheitert in den Optionen
  das Speichern der Rechte, bleibt eine bereits gespeicherte Rollenänderung beim
  Authentik-Abgleich zur Anwendung vorgemerkt.

## [0.10.1] — 2026-12-30

Korrigiert eine Anleitung und den zugehörigen Dialogtext. Die Programmlogik ist unverändert.

### Behoben

- **Anleitung und Einschaltdialog zu `roles.admin` in `hass-oidc-auth`.** Der Wert muss
  ausdrücklich `""` sein. Fehlt die Zeile, gilt der Standard-Gruppenname `admins`, und neue
  Konten aus dieser Gruppe werden Administratoren. Wer die Zeile nach der bisherigen
  Anleitung entfernt hat, sollte sie als `admin: ""` eintragen, Home Assistant neu starten und
  prüfen, ob unerwartete Administratoren entstanden sind. Mit `require_existing_user: true`
  legt die Anmeldung keine neuen Konten an.

## [0.10.0] — 2026-12-29

**Update empfohlen.** Diese Version schließt Lücken beim Entzug von Admin-Rechten, beim Rückweg
und bei gelöschten Bereichen. Bestehende Rechte bleiben beim Update gleich. Rollen aus Authentik
sind neu und standardmäßig aus.

### Hinzugefügt

- **Vorschau und Rollenabgleich mit Authentik.** Verbinde Authentik in den
  Tessera-Optionen per HTTPS-Discovery-Adresse und API-Token, ordne Gruppen Rollen zu
  und prüfe Vergaben und Entzüge im Probelauf. Nach dem Einschalten gleicht Tessera
  die Rollen alle fünf Minuten ab. Im Panel siehst du den Status und offene Freigaben.
  Das Dienstkonto braucht global `authentik_core.view_user` und `authentik_core.view_group`.
  Das Token liegt im Integrationseintrag unter `.storage` und in Home-Assistant-Backups.
- **Automatisches Neukompilieren bei Registry- und Nutzer-Änderungen** (`auto_recompile.py`).
  Eine kompilierte Policy war ein Schnappschuss der Registries zum Compile-Zeitpunkt und blieb bis
  zum nächsten Service-Aufruf, Options-Edit oder Neustart in Kraft. Drei Folgen davon waren
  **Rechte-Drift nach oben**:
  - Eine Entität oder ein Gerät, das **aus** einer freigegebenen Area wanderte (oder ein Label
    verlor), behielt `read`/`control`.
  - Nach einer Entity-Umbenennung blieb die alte ID in der Policy. Eine *neue* Entität mit dieser
    ID erbte den Grant.
  - Ein unter `enforce` angelegter Nutzer behielt HAs `system-users` (alles erlaubt).

  Jetzt lösen Entity-, Device-, Area-, Floor- und Label-Registry-Events sowie
  `user_added`/`user_removed`/`user_updated` einen **entprellten** Recompile aus (2 s; ein Schwall
  wird zu einem Lauf). Er läuft über denselben abgesicherten Pfad wie `tessera.recompile`
  (`mutation_lock`, Fail-safe), nur für geladene Einträge in `monitor`/`enforce`.
  Entity-/Device-Updates, die nur Felder ändern, die der Resolver nicht liest (Name, Icon,
  Firmware), lösen nichts aus. Gegen eine Rückkopplung (Tesseras eigene Bindungen feuern
  `user_updated`) überspringen die Adapter Schreibvorgänge, die nichts ändern würden. Der vom eigenen Write ausgelöste Lauf findet
  bei unverändertem Modell nichts zu tun. Fehlgeschlagene Zielpläne werden mit Verzögerung
  erneut versucht.

  Belegt Ende-zu-Ende gegen echtes HA (Registries, `AuthStore`, Bus, Debouncer):
  `tests/test_auto_recompile_e2e.py` verschiebt ein Türschloss aus dem Kinderzimmer, und das Kind
  verliert `control` darauf; ein neuer Nutzer wird ungefragt auf `__default__` gebunden. Dabei fiel
  ein echter Fehler auf: Ein `lambda`, das eine Coroutine zurückgibt, stuft HAs Debouncer als
  Executor-Job ein und wartet die Coroutine nie ab. Der Recompile lief also nie. Ein eigener Test
  hält jetzt fest, dass Setup eine Coroutine-Funktion übergibt.

  Nachgeschärft nach unabhängiger Gegenprüfung (alle drei Befunde per Test belegt, jeder Fix
  einzeln gegengeprüft):
  - **Kritisch: Rechte-Cache.** HA cached `User.permissions` aus den Gruppen-Policies. Die neue
    Leerlauf-Prüfung übersprang Bindungen, die sich nicht ändern. Damit fiel auch das Leeren des
    Caches weg, und eine Policy, die sich *in place* änderte (Entität aus der Area entfernt),
    gewährte bis zum Neustart weiter. Heute verwerfen tatsächliche Policy- und Binding-Änderungen den Cache der betroffenen Nutzer. Das feuert kein Event, der Schleifenschutz
    bleibt.
  - **Hoch: blockierter Plan bei automatischem Recompile.** Ein Linter-Konflikt oder ein
    D9-Veto, unbeaufsichtigt durch eine Registry-Änderung ausgelöst, persistierte `monitor` bei
    weiter gebundenen Gruppen. Jeder spätere Recompile erzeugte dann nur noch eine Vorschau, und
    die Drift fror ein. Jetzt bleibt ein **laufendes** `enforce` beim automatischen Recompile
    `enforce`: Der zuletzt angewandte Stand bleibt, ein Repairs-Hinweis nennt den Block, und die
    nächste Änderung kann einen neuen Versuch auslösen. Das gilt auch für manuelle Wege.
    Ein blockierter Erst-Apply kann auf `monitor` fallen.
  - **Mittel: Unload gegen laufenden Recompile.** Das Entladen läuft jetzt unter `mutation_lock`.
    Damit wird ein laufender Apply vor einem Restore beim Deaktivieren oder Entfernen abgearbeitet.
    Beim Neuladen bleiben die angewandten Rechte bestehen.

### Geändert

- **Gewünschter Modus und tatsächlicher Stand.** Dienste und Optionen melden einen Fehler,
  wenn ihre Änderung gespeichert wurde, aber nicht wirksam ist. Panel und Vorabprüfung zeigen
  den Stand. Das offene Panel aktualisiert den Status alle 30 Sekunden, solange es sichtbar ist.
- **Apply und Rückweg.** Ein blockiertes laufendes `enforce` bleibt gewünscht und meldet `stale`.
  Ein fehlgeschlagener Apply setzt auf seinen vorherigen Stand zurück. Neuladen belässt die
  Bindungen. Deaktivieren einer geladenen Integration speichert `monitor` und stellt die
  Bindungen wieder her. Beim Entfernen ist der gewünschte Rückweg `off`.
- **Admin-Herkunft.** Tessera entzieht nachweislich selbst vergebene Admin-Rechte beim Entzug der
  Rolle. Native HA-Admin-Rechte bleiben erhalten. Unklare Herkunft wird im Panel gemeldet.
- **Ausgesetzte Grants.** Gelöschte, umbenannte oder ersetzte Grant-Ziele werden bei der nächsten
  erfolgreichen Anwendung ausgesetzt. Bei der Migration übernehmen Altgrants zunächst die heutige
  Objektidentität. Bereits vorher ersetzte Objekte können dabei unerkannt bleiben. Prüfe den
  Reparaturhinweis zu seit der Einrichtung neu angelegten Zielen.
- **Vorabprüfung.** `inactive_group_mappings` zählt gespeicherte Zuordnungen ohne Wirkung.
  `global_read_users` zählt verwaltete Konten mit HA-weitem Leserecht.
- **Downgrade erst nach bestätigtem `off`.** Ältere Versionen kennen das Runtime-Journal nicht.
  Warte bei offenem Apply oder Restore auf den Abschluss. Prüfe auf einer ungeprüften HA-Linie
  zurückgesetzte Rechte nach dem nächsten Neustart. Schalte vorher einen laufenden Abgleich mit
  Authentik aus.

### Behoben

- **Admin-Rechte nach Rollenentzug.** Verlor ein Konto seine Admin-Rolle in Tessera, konnte das
  Admin-Recht in Home Assistant bestehen bleiben. Tessera nimmt jetzt zurück, was es selbst
  vergeben hat. Bei Konten aus älteren Versionen ist die Herkunft unklar. Das Panel meldet sie,
  und du klärst sie einmalig in der Nutzerverwaltung von Home Assistant.
- **Rechte an wiederverwendeten Namen.** Ein neu angelegter Bereich mit dem Namen eines
  gelöschten erbt dessen Freigaben nicht mehr.
- **Rückweg.** `off` funktioniert auch auf nicht geprüften HA-Linien und mit beschädigten
  Tessera-Dateien. Ein Abbruch während des Schreibens wird beim nächsten Start aufgelöst.

Upgrade von v0.9.6, Rückweg und Abbrüche sind auf echten Instanzen mit HA 2026.7.0 und 2026.12.3
geprüft.

## [0.9.6] — 2026-12-03

### Hinzugefügt
- **HA 2026.12 als validierte Auth-Linie.** Der Versions-Guard akzeptiert jetzt die Linien
  **2026.7 bis 2026.12**. Der Quelldiff von `2026.11.1` zu `2026.12.0b0` bestätigt, dass
  `auth/models.py` und alle neun Dateien in `auth/permissions/` byte-identisch sind. Die sechs
  Hunks in `auth/auth_store.py` betreffen das Nutzungstracking für Long-Lived-Tokens.
  `_data_to_save()` erhält einen dreizeiligen Prolog zum Abbrechen des Timers. Die Serialisierung
  sowie `_groups`, `self._store` und `async_get_groups` bleiben unverändert.
- Die Contract-Matrix fährt zusätzlich `2026.12.0b0`. Damit kann der Nightly-Check für die
  installierte HA-Linie wieder grün werden.
- **Gegen das stabile Release `2026.12.0` bestätigt** (2026-12-03): `auth_store.py`,
  `auth/models.py`, `auth/__init__.py`, alle neun Dateien in `auth/permissions/` und
  `helpers/device_registry.py` sind zwischen `2026.12.0b0` und `2026.12.0` byte-identisch.
  `SUPPORTED_HA_AUTH_VERSION` steht jetzt auf **`2026.12.0`**, die Contract-Matrix fährt
  `2026.12.0` statt der Beta. Die Linie `2026.11` bleibt validiert.

## [0.9.5] — 2026-11-15

### Hinzugefügt
- **`mypy --strict` pro validierter HA-Linie** in der CI-Contract-Matrix. Der `quality`-Job
  typprüft gegen *eine* HA-Version — die, auf die `pytest-homeassistant-custom-component` gerade
  auflöst. Genau dort fiel auf, dass Typen linien-abhängig sind (siehe unten), und genau dort war
  es vorher unsichtbar.
- **Nightly-Job `HA upcoming line (pre-release)`** — `pip install --pre homeassistant` plus
  dieselben Contract-Tests und `mypy --strict` gegen die **kommende** HA-Linie, nur per Cron und
  `workflow_dispatch`, blockiert also keinen Push. Jede bisher validierte Linie (2026.7, 2026.8,
  2026.9/2026.10) wurde erst **nach** HAs Release gediffed, und bis zum Nachziehen stand `enforce`
  auf fremden Instanzen still. Ein rotes Ergebnis hier ist das Signal, kein Defekt.
- **`tests/test_ha_policy_contract.py` — die ganze Kette als Contract-Test.** Grant → Resolver →
  Compiler → HAs echtes `PolicyPermissions.check_entity`, gegen das *installierte* HA, mit einem
  Child-Device im Fixture. Bisher prüfte jeder Test ein Glied gegen Doubles, die per Konstruktion
  zu ihren Protokollen passen — die Frage, ob ein Grant am Ende *genau* diese Rechte in HA ergibt,
  stellte keiner. Das ist das Netz gegen Semantik-Drift der Klasse, die die Child-Device-Lücke war.
- **`tests/test_ha_schema_contract.py`** — hält fest, dass `import voluptuous` genau dann probatio
  liefert, wenn probatio installiert ist, und dass Tessera mit derselben Bibliothek baut, mit der HA
  validiert.
- **Diff-Protokoll um die kommende Linie erweitert** ([docs/MAINTENANCE.md](docs/MAINTENANCE.md)):
  HA `dev` (2026.11.0.dev0, Stand 25.10.2026) hat `auth/auth_store.py`, `auth/models.py` und **alle
  neun Dateien in `auth/permissions/` byte-identisch** zu 2026.10.4 — am Policy-Schema ändert sich
  für 2026.11 bislang nichts. Child-Devices und `async_get_effective_area_id` unverändert, die
  `devices`-Mapping-Deprecation weiter mit `breaks_in_ha_version=2027.9.0`. `dev` ist kein Release,
  die Linie bleibt daher **unvalidiert** und fail-closed.

### Behoben
- **Sicherheit/Verfügbarkeit — tiefer Code-Review vom 15.11.2026**, alle Befunde mit Regressionstests
  gegen HAs **echten** `AuthStore` (`tests/test_auth_restore_regressions.py`; die übrige Suite fährt
  `FakeHass`-Doubles, an denen keiner dieser Fehler sichtbar werden konnte — gegengeprüft: alle sechs
  neuen Tests sind auf dem alten Code rot):
  - **Kritisch: kein Login mehr nach `enforce`→`off`.** Restore band nur Nutzer aus dem Snapshot neu
    und löschte danach alle `tessera:*`-Gruppen. Ein nach dem ersten `enforce` angelegter Nutzer
    behielt die ID einer gelöschten Gruppe; HAs Auth-Store löst `group_ids` beim Laden mit
    `groups[id]` auf und scheiterte beim nächsten Start mit `KeyError` — **niemand** konnte sich
    anmelden, auch nicht der Owner. Restore setzt jetzt jeden verwalteten Nutzer mit `tessera:*`-Gruppe
    zurück (ohne Snapshot-Eintrag: `tessera:*` raus, sonst nichts; bleibt nichts übrig, `system-users`
    = HAs Standard für neue Nutzer), und `async_remove_group` verweigert das Löschen einer Gruppe, die
    noch ein Nutzer trägt.
  - **Hoch: Rollen-Entzug unter `enforce` hob alle Einschränkungen auf.** Die Bindungs-Prüfung
    verlangte, dass jede aktuelle `tessera:*`-Gruppe erhalten bleibt — jeder Entzug scheiterte, und
    der Rollback auf den Vor-Installations-Stand gab allen Nutzern `system-users` (alles erlaubt)
    zurück. Aktuelle Gruppen müssen jetzt nur *bestätigt*, nicht behalten werden.
  - **Hoch: veralteter Vor-Installations-Snapshot.** Er wurde nie verworfen; ein zweiter
    `enforce`→`off`-Zyklus spielte den Stand vom *ersten* zurück — z. B. `system-admin` für einen
    zwischenzeitlich herabgestuften Nutzer. Der Snapshot wird jetzt nach erfolgreichem Restore
    verworfen (nicht bei offenem Apply-Journal), der nächste `enforce` nimmt einen frischen.
  - **Hoch: Restore nach `is_admin`-Rolle dauerhaft blockiert.** Eine Admin-Beförderung über eine
    Tessera-Rolle machte jeden späteren Restore zu `failed/lockout`; `enforce` ließ sich nicht mehr
    verlassen. Der Schutz „mindestens ein Owner/Admin bleibt“ gilt weiter über den ganzen Restore.
  - **Hoch: gelöschter Nutzer blockierte jeden Restore** (`KeyError`) — wird übersprungen.
  - **Hoch: `off` nach einem Fail-safe stellte nicht wieder her.** Fiel `enforce` auf `monitor`
    zurück, blieben die nativen Gruppen gebunden, und `off` prüfte nur den In-Memory-Modus. Jetzt
    gilt der persistierte Snapshot als Marker: `off` und Entladen stellen wieder her, solange er
    existiert. (`monitor` behält bewusst den zuletzt angewandten, strengeren Stand — siehe
    docs/MAINTENANCE.md.)
  - **Hoch: `tessera.recompile` lief ohne `mutation_lock`** und konnte nach einem parallelen `off`
    erneut `enforce` anwenden.
  - **Hoch: `remove_role` ließ Label-Grants stehen** — jeder spätere Compile scheiterte an der
    unbekannten Rolle (`enforce` fiel auf `monitor`), und eine neu angelegte Rolle gleicher ID erbte
    den alten Grant.
  - **Mittel: Options-Flow auf einem entladenen Eintrag** legte einen Daten-Bucket an, den die
    Websocket-API für einen geladenen Eintrag hielt — sie konnte dann `enforce` nativ anwenden, ohne
    dass ein Unload-Hook es je zurücknimmt.
  - **Nachgeschärft nach unabhängiger Gegenprüfung des Fix-Diffs:**
    - Der Snapshot allein ist **kein** Marker für „`enforce` aktiv“: Installationen bis 0.9.4 tragen
      einen nie verworfenen Snapshot, und dessen Restore nach dem Update hätte genau die alte
      Rechte-Ausweitung automatisch ausgelöst. `enforce` gilt jetzt nur als aktiv, wenn ein Snapshot
      existiert **und** das Journal offen ist oder ein Nutzer noch an eine `tessera:*`-Gruppe gebunden
      ist. Ein Snapshot ohne beides ist veraltet und wird **ohne** Restore verworfen (auch bevor
      `enforce` ihn wiederverwenden würde).
    - Nach dem Snapshot angelegte Nutzer werden vor ihrer ersten Bindung in den Snapshot
      aufgenommen. Eine `is_admin`-Beförderung durch Tessera fällt beim Restore dann auch für sie weg.
    - Eine von Hand auf den Owner gesetzte `tessera:*`-Gruppe wird beim Restore nur entzogen; das
      verengt Rechte, erweitert sie nie. Vorher blockierte sie jeden Restore.
    - Der Restore läuft unter offenem Journal. Ein Absturz mittendrin wird beim Start fortgesetzt,
      statt einen halb zurückgesetzten Zustand ohne Hinweis zu hinterlassen.
  - **Niedrig:** Repairs-Hinweise `enforce_fail_safe`/`restore_fail_safe` werden nach erfolgreichem
    Apply/Restore wieder entfernt; `frontend` und `panel_custom` stehen jetzt in den
    `dependencies` des Manifests.
- **HA 2026.11 als validierte Auth-Linie** ([#71](https://github.com/NoSilver78/tessera/issues/71)).
  Auf HA 2026.11.x blockierte der Versions-Guard jeden `enforce`-Versuch fail-closed
  (`unsupported HA auth version 2026.11.0`) — Schutz wie vorgesehen, aber das Kernfeature stand
  still. `SUPPORTED_HA_AUTH_FEATURES` ist jetzt `{2026.7, 2026.8, 2026.9, 2026.10, 2026.11}`,
  neueste validiert **2026.11.1**. Am Release verifiziert, nicht blind angehoben: `auth/auth_store.py`,
  `auth/models.py` und alle 9 Dateien in `auth/permissions/` sind byte-identisch zu 2026.10.4;
  `auth/__init__.py` änderte sich (Login-Flow, Provider-Init), die drei von Tessera aufgerufenen
  `AuthManager`-Methoden (`async_get_users`, `async_get_user`, `async_update_user`) nicht.
  Contract-Tests 17/17 und `mypy --strict` grün gegen 2026.11.1; CI-Matrix um `2026.11.1` erweitert.
  Ältere Linien bleiben unterstützt.
- **`mypy --strict` gegen aktuelles Home Assistant.** HA migriert voluptuous → **probatio** in zwei
  Schritten, die nicht zusammenfallen: 2026.9 installiert probatio *als* voluptuous (Laufzeit),
  2026.10 dreht die **Annotationen** um. Damit typprüft kein einzelner Import auf allen vier
  validierten Linien — `import voluptuous` scheitert auf 2026.10 (34 Fehler, exakt die, die CI nach
  dem v0.9.4-Push zeigte), `import probatio` auf 2026.9 (35 Fehler, spiegelbildlich); beides
  gemessen auf 2026.8.2, 2026.9.4 und 2026.10.4. Neu: `custom_components/tessera/_vol.py` importiert
  zur Laufzeit voluptuous (HAs unterstützter Weg, löst sich ab 2026.9 auf probatio auf) und lässt
  den Namen für den Typchecker bewusst untypisiert — genau das, was die bestehende
  `ignore_missing_imports`-Override vorher implizit tat, bevor HA diese Parameter überhaupt
  annotierte. Die Laufzeit-Hälfte der Annahme ist jetzt ein Contract-Test. **Keine Verhaltens-,
  nur eine Typ-Änderung** — die Schemata selbst sind unverändert.

  Die zugrunde liegende Richtungsfrage ist in
  [ADR 0006](decisions/0006-schema-library-compat-over-migration.md) festgehalten: HA deklariert
  ab 2026.9 **nur noch probatio** und aliast `voluptuous` beim Start per
  `probatio.compat.install_as_voluptuous()`; ein echtes `voluptuous` liegt nur noch transitiv bei
  (`annotatedyaml`, `hass-nabucasa`). Die Migration auf `probatio.*` (Option A aus dem Audit vom
  12.10.2026, mit HA ≥ 2026.9 als Folge) wurde am 25.10.2026 **revidiert**: die Kompatibilität zu
  2026.7/2026.8 bleibt, weil `off`/`monitor` für jede HA-Version zugesagt sind. Der ADR benennt
  das akzeptierte Risiko und die drei Auslöser, bei denen Option A doch gilt.
- **Child-Device-Area-Vererbung in der Area-/Floor-/Label-Auflösung.** HA **2026.9** führt
  Child-Devices ein: ein Child ohne eigene Area erbt die Area des Eltern-Geräts, und HA selbst löst
  Area-Policies seitdem über `device_registry.async_get_effective_area_id` auf. Tesseras Resolver las
  nur das rohe `area_id` des Geräts — Entities an einem solchen Child fielen damit aus Area-, Floor-
  und Label-Grants heraus, obwohl HA und die HA-UI sie in der Area zeigen. Richtung war
  **fail-closed** (der Grant war zu eng, nie zu weit, kein Rechte-Leck), aber Matrix und Vorschau
  versprachen etwas anderes als am Ende galt. `resolver._device_area_by_id()` löst jetzt die
  **effektive** Area auf; eine am Child gesetzte Area gewinnt, und im Label-Pfad zählen
  Child-Devices mit, die das Label **selbst** tragen — HA erbt Labels nie vom Eltern-Gerät.
- **Kein deprecated Mapping-Zugriff auf `DeviceRegistry.devices` mehr.** Ab HA 2026.9 meldet jeder
  `items()`/`get()`/`[]`-Zugriff auf `devices` über `report_usage` (für Custom-Integrationen ein Log,
  Entfall in **2027.9**); unterstützt ist nur noch das Iterieren der Einträge. Der Resolver liest ein
  echtes Mapping weiter als Mapping (HA 2026.7/2026.8 und die Test-Doubles, wo der Schlüssel die
  einzige Quelle der Device-ID ist) und iteriert alles andere — ohne HA-Versionsabfrage.
- **Fail-closed-Guard im Area-Pfad nachgezogen.** Ein Device-Eintrag unter einem falsy Schlüssel
  (`None`/`""`) konnte seine Area an *device-lose* Entities weitergeben: `_effective_area_id` suchte
  mit `device_id=None` im Mapping und fand den `None`-Key. Aus live HA nicht erreichbar (Device-IDs
  sind UUID-Hex), aber der Label-Pfad hatte diesen Guard längst und der Floor-Pfad seine
  `None`-Key-Verteidigung — der Area-Pfad nicht. Neuer Test
  `test_falsy_device_key_does_not_leak_its_area_to_deviceless_entities` als Gegenstück zum
  bestehenden Label-Test.
- 12 neue Resolver-Tests: Child mit/ohne eigene Area, Eltern-Gerät ohne Area, dangling/falsy
  Parent-Referenz, `child_devices` als Collection *und* als Mapping, iterierbare `devices`-View (HA
  2026.9+), Registry **ohne** `child_devices` (Regression für 2026.7/2026.8), Floor- und
  Label-Pfad über die geerbte Area, Label am Child selbst, kein Label-Erben vom Eltern-Gerät.

## [0.9.4] — 2026-10-25

### Hinzugefügt
- **HA 2026.9 und 2026.10 als validierte Auth-Linien.** `SUPPORTED_HA_AUTH_FEATURES` führt jetzt
  `{2026.7, 2026.8, 2026.9, 2026.10}`, `SUPPORTED_HA_AUTH_VERSION` = **2026.10.4**. Damit läuft der
  `enforce`-Schreibpfad auf aktuellem Home Assistant wieder — vorher blockierte der Guard auf jeder
  Instanz ab 2026.9 **jeden** Enforce-Versuch fail-closed und hielt sie im read-only `monitor`:
  genau der dokumentierte Schutzmechanismus, aber für Neuinstallationen aus dem HACS-Default-Store
  heißt das, dass das Kernfeature stumm blieb. Aufgefallen im Approve-Review von @frenck
  ([hacs/default#8877](https://github.com/hacs/default/pull/8877)).

  **Validierung** (Schritt 1+2 aus [docs/MAINTENANCE.md](docs/MAINTENANCE.md), kein blinder Bump —
  das Diff-Protokoll steht dort jetzt als Tabelle):
  - **2026.8.1 → 2026.9.4:** `auth/auth_store.py` und `auth/models.py` byte-identisch.
    `auth/permissions/entities.py` hat sich geändert — HAs **Area**-Sub-Policy löst jetzt die
    *effektive* Area eines Geräts auf (`dr.async_get_effective_area_id`, neu für Child-Device-
    Vererbung). Für Tessera **nicht erreichbar**: der Compiler emittiert ausschließlich
    `entity_ids`-Leaves, und `_assert_allow_only_policy` lehnt jede andere Policy-Shape hart ab.
  - **2026.9.4 → 2026.10.4:** `auth/auth_store.py` byte-identisch, `models.Group` unverändert
    (`models.py` bekam nur PKCE-Felder am `AuthFlowContext`, also am Login-Flow). `auth/permissions/`
    tauschte **`voluptuous` gegen `probatio`** (HA ruft `install_as_voluptuous()` beim Import) — ein
    Wechsel der Schema-**Bibliothek** bei identischer Policy-Shape; Tesseras eigene
    `voluptuous`-Nutzung (Service-/WebSocket-Schemata) ist davon nicht betroffen.
  - Belegt, nicht behauptet: `tests/test_ha_auth_contract.py` läuft gegen das *installierte* HA und
    ist auf **2026.9.4** und **2026.10.4** grün — inklusive des Checks, dass HAs echtes
    `PolicyPermissions` genau Tesseras allow-only-Policy gewährt und nichts darüber hinaus.

### Behoben
- **Fehlermeldung des Version-Guards sortiert die Linien numerisch** (`_ha_line_sort_key`). Mit der
  zweistelligen Monatszahl 2026.10 hätte die lexikografische Sortierung „2026.10.x, 2026.7.x, …"
  ausgegeben und wie ein Tippfehler gewirkt. Der Contract-Test nutzt jetzt dieselbe Funktion statt
  einer eigenen Kopie.

### CI
- Matrix-Job **`HA auth contract`** deckt jede validierte Linie ab: `2026.7.1`, `2026.8.1`,
  **`2026.9.4`**, **`2026.10.4`**.

### Dokumentation
- **HACS-Default-Store-Status korrigiert.** README (EN/DE) und Guides sagten „Einreichung in Review";
  der PR ist am **18.10.2026** gemerged — Tessera ist seit dem **im HACS-Default-Store** und direkt
  über HACS → Integrationen installierbar. Der Custom-Repository-Weg bleibt dokumentiert (gepinnte
  Releases, HACS kennt den Store-Eintrag noch nicht).
- Getestete HA-Linien, Guide-Badges und Versionsstände auf **v0.9.4** / **2026.7.x–2026.10.x**
  gezogen.
- **Bekannte Lücke dokumentiert** ([docs/MAINTENANCE.md](docs/MAINTENANCE.md)): HA 2026.9 führt
  Child-Devices ein, die ohne eigene Area die Area des Eltern-Geräts erben. Tesseras Resolver liest
  nur das rohe `area_id` des Geräts; Entities an einem Child-Device ohne eigene Area fallen deshalb
  aus einem Area-/Floor-Grant heraus, obwohl HA sie in der Area zeigt. Der Grant ist damit **zu eng,
  nie zu weit** (fail-closed-Richtung, kein Rechte-Leck) — eigenes Thema, eigener Fix.

## [0.9.3] — 2026-08-25

### Behoben
- **`tessera.recompile` ist jetzt admin-only.** Der Service war als einziger schreib-naher Service
  mit dem blanken `hass.services.async_register` registriert, während alle anderen mutierenden
  Services über `async_register_admin_service` laufen. Damit konnte ihn **jeder authentifizierte
  Nicht-Admin** aufrufen — im `enforce`-Modus schreibt er über `_apply_enforce_mode` den nativen
  Auth-Store, und ein blockierter Plan fällt über `_fail_safe_to_monitor` auf `mode: monitor`
  zurück. Ein Nicht-Admin konnte die Instanz also aus der Durchsetzung kippen; für ein
  Berechtigungs-Produkt genau die falsche Richtung. Gefunden im HACS-Default-Store-Review durch
  @frenck ([hacs/default#8877](https://github.com/hacs/default/pull/8877)); stand als Backlog-Punkt
  bereits in der ROADMAP und ist damit erledigt. Neuer Regressionstest
  `test_recompile_service_is_admin_only`; die Zusage „Alle Services sind admin-only" aus
  `docs/GUIDE.md` stimmt jetzt wörtlich.

### Dokumentation
- Service-Beschreibung von `recompile` in `strings.json`/`translations/en.json` als **admin-only**
  ausgewiesen.
- Versionsstände im README (EN/DE) und in den Guide-Badges auf den tatsächlich veröffentlichten
  Stand gezogen — der Projektstatus nannte weiterhin v0.9.0.

## [0.9.2] — 2026-08-16

### Hinzugefügt
- **HA 2026.8 als validierte Auth-Linie.** Der Laufzeit-Guard führt jetzt eine **Menge** validierter
  Feature-Linien (`SUPPORTED_HA_AUTH_FEATURES` = `{2026.7, 2026.8}`) statt einer einzelnen. Damit
  läuft der `enforce`-Schreibpfad auf HA **2026.8.x** wieder, **ohne** Nutzer auszusperren, die noch
  auf **2026.7.x** stehen — ein reines Verschieben der Linie hätte genau das getan.
  `SUPPORTED_HA_AUTH_VERSION` benennt weiterhin die neueste validierte Patch-Version (**2026.8.1**).
- **Contract-Tests gegen das installierte Home Assistant** (`tests/test_ha_auth_contract.py`). Die
  übrige Suite prüft den Schreibpfad gegen `FakeHass`/`FakeGroup`-Doubles, die per Konstruktion zu den
  `auth_adapter`-Protokollen passen — auch dann noch, wenn HA sich darunter ändert. Die neuen Tests
  prüfen denselben Subset (`AuthStore._groups`/`_store`/`async_get_groups`/`_data_to_save`,
  `models.Group`, `PolicyPermissions` mit Tesseras allow-only-Shape) am echten HA und werden **rot**,
  sobald CI auf einer noch nicht validierten HA-Linie läuft. Ein Bruch wird damit in CI sichtbar,
  statt sich erst als stiller Fail-Closed-Rückfall auf `monitor` auf einer fremden Instanz zu zeigen.

### CI
- **CI läuft jetzt auf Python 3.14** — die Version, die aktuelles HA verlangt (2026.3+ fordert
  `>=3.14.2`). Auf 3.13 löste pip `pytest-homeassistant-custom-component` still auf einen alten Build
  herunter, der HA **2026.2.3** zog: die Suite testete sieben Monate an der validierten Linie vorbei,
  ohne dass irgendetwas rot wurde. Zusätzlich neuer Matrix-Job **`HA auth contract`**, der **jede**
  Linie aus `SUPPORTED_HA_AUTH_FEATURES` direkt installiert (`pip install homeassistant==<Linie>`) und
  die Contract-Tests dagegen fährt — der Guard-Anspruch wird damit real geprüft, nicht behauptet.
  Actions aktualisiert (`checkout` v4/v5 → v7, `setup-python` v6 → v7).
- **Toolchain-Targets bleiben bewusst auf `py313`** (ruff/black), obwohl der Runner 3.14 ist: mit
  `target py314` schreibt Black `except (A, B):` in das 3.14-only `except A, B:` (PEP 758) um, was den
  Import auf älteren HA-Installationen zerlegen würde — und dort ist `off`/`monitor` dokumentiert
  lauffähig. `mypy` läuft dagegen auf 3.14, weil es das *installierte* HA mitparst und an dessen
  eigener PEP-758-Syntax sonst abbricht; die 3.13-Kompatibilität von Tesseras Code bewacht ruff.

### Behoben
- **mypy-strict-Bruch durch HA-2026.8-Umbau.** HA hat `StaticPathConfig` aus
  `homeassistant/components/http/__init__.py` nach `http/server.py` verschoben und reicht sie nur noch
  per `# noqa: F401` durch — für strict-mypy ein impliziter Re-Export. Der Import bleibt unverändert
  (er funktioniert auf **beiden** validierten Linien; auf 2026.7 gibt es `http/server.py` gar nicht),
  gelockert wird nur die Re-Export-Regel für genau dieses Modul. Die Existenzprüfung des Symbols
  bleibt aktiv.

### Verifikation
- HA **2026.7.1 → 2026.8.1** quellseitig gediffed: `homeassistant/auth/auth_store.py` ist
  **byte-identisch** (md5 `9d1a32ec…`), `auth/permissions/` unverändert, `models.Group` unverändert.
  Die beiden Änderungen in `auth/__init__.py` (Wegfall des `credential_only`-Pfads, zusätzliches
  `jwt.InvalidKeyError`) liegen im Login-/Token-Pfad und berühren keinen von Tessera genutzten
  Aufruf. Die Linie ist damit **verifiziert**, nicht angenommen.

## [0.9.1] — 2026-07-06

### Geändert
- **HA-Auth-Version-Guard von Exakt-Match auf Feature-Linie umgestellt.** Der Laufzeit-Guard prüft
  jetzt die HA-**Feature-Linie** `YEAR.MONTH` (`SUPPORTED_HA_AUTH_FEATURE`, derzeit **2026.7**) statt
  eine exakte Patch-Version. HA liefert Auth-Store-Breaking-Changes nur in der Monats-Linie aus, daher
  wird jedes **Patch** darin (2026.7.x) akzeptiert, während ein **anderes Monats-Release** weiterhin
  fail-closed auf `monitor` fällt. Dadurch bleibt `enforce` über HA-Patch-Updates hinweg aktiv statt
  bei jedem Patch zu pausieren. Validiert auf HA **2026.7.1** (`SUPPORTED_HA_AUTH_VERSION`); die
  Fail-Safe-Kette (Snapshot/Restore, Lockout-Precheck) bleibt unverändert. Anlass: Live-Instanz auf
  2026.7.1 fiel gegen den 2026.7.0-Pin unnötig in `monitor`.

### Dokumentation
- **Abschnitt „Wie sich Tessera zu Alternativen verhält"** in README und GUIDE (EN + DE): ehrliche,
  belegte Abgrenzung zu `SamAthanas/user-rbac` und `Darkdragon14/ha-access-control-manager`
  (nativer Auth-Write statt Core-Patch · Bereich/Etage als erstklassige Achse · lebende Label-Dimension).

## [0.8.1] — 2026-07-02

### Behoben
- **Modus jetzt über „Konfigurieren" schaltbar (Bug #26 sauber behoben).** Die Panel-Registrierung
  setzte `config_panel_domain=DOMAIN`, was den Options-Flow verdeckte — „Konfigurieren" öffnete das
  Matrix-Panel statt der Einstellungen. Der Shadow ist entfernt: **Einstellungen → Geräte & Dienste →
  Tessera → Konfigurieren** öffnet jetzt den (admin-only) Options-Flow mit **Modus-Auswahl**
  (`off`/`monitor`/`enforce`) über den guarded `_compile_for_mode_safely`-Pfad, plus Rollen/Grants. Das
  Matrix-Panel bleibt über seinen admin-only Seitenleisten-Eintrag erreichbar; der `tessera.set_mode`-
  Service bleibt für Automationen bestehen.

## [0.8.0] — 2026-07-02

### Geändert
- **HA-Auth-Version-Guard auf `2026.7.0` angehoben.** Der Laufzeit-Guard `SUPPORTED_HA_AUTH_VERSION`
  (exakter Gleichheits-Match, fail-closed auf `monitor`) unterstützt jetzt HA **2026.7.0** statt
  `2026.6.4`. **Verifiziert:** der native Auth-Write-Pfad (Gruppen-`PolicyPermissions` + `group_ids`-
  Rebind + Snapshot) wurde live gegen eine HA-2026.7.0-Dev-Instanz bewiesen — allow-only-Policies,
  korrekte Rollen-Bindungen, Owner unangetastet, sauberes Journal, kein Fail-Safe. Auf HA ≠ `2026.7.0`
  bleibt der Schreibpfad fail-closed blockiert (enforce → read-only `monitor`).
- **Hinweis für Updater:** Nach einem HA-Update, das den Guard auslöst, persistiert der Fail-Safe den
  Modus auf `monitor`. Nach dem Anheben des Guards muss `enforce` daher **explizit** neu gesetzt werden
  (`tessera.set_mode`); die zuvor angewandte native Durchsetzung bleibt bis dahin bestehen.

## [0.7.0] — 2026-07-02

### Geändert
- **Matrix-Panel nach Etage gruppiert (Floor-First-Class):** das Area-Board gruppiert Bereiche jetzt
  unter ihrer Etage. Je Etage gibt es **eine** Kopfzeile mit dem editierbaren Floor-Grant
  (`set_floor_grant`); die Bereich-Zeilen darunter zeigen den geerbten Floor-Grant **display-only**
  (gestrichelt, farbiger Text) und ihren editierbaren Area-Grant. Damit ist der Floor-Grant genau
  einmal editierbar (statt auf jeder Area-Zeile) und die Etagen↔Bereich-Hierarchie explizit; die
  Zwei-Spalten-Provenance `Floor | Area` und die `doppelt`-Markierung bleiben erhalten. Bereiche ohne
  Etage stehen unter „Ohne Etage". Etagen werden nach `level` sortiert, sonst nach HA-Registry-
  Reihenfolge, sonst nach Name — dafür liefert die WS `MatrixFloor` jetzt zusätzlich `level` + `order`.
  Kein Auth-/Enforce-Pfad berührt.

### Entfernt
- **Spike-Harness-Komponente** (`spike/tools/tessera_spike/harness/`) aus dem Repo entfernt — die
  ladbare HA-Test-Komponente aus Phase 0, die `docs/spec-phase0.md` ausdrücklich als „nach Spike
  entfernbar" markiert und die nie an Nutzer ausgeliefert wurde (HACS installiert nur
  `custom_components/tessera/`). Sie enthielt eine zweite `manifest.json`, über die der Hassfest-Helper
  von `hacs/default` (`integration_path` — naiver `*manifest.json`-Glob über das gesamte Repo, verlangt
  **genau eine**) stolperte. Die Spike-Probe-Skripte (`d0_preflight_spike.py` wird weiterhin von der
  Test-Suite geprüft), -Evidence und -Reports bleiben erhalten.

## [0.6.1] — 2026-07-02

### Geändert
- **CI: die `brands`-Prüfung läuft jetzt ohne `ignore`-Key.** Empirisch verifiziert, dass die
  `hacs/action`-Brands-Prüfung das Inline-`custom_components/tessera/brand/icon.png` eigenständig
  akzeptiert — ein `home-assistant/brands`-Eintrag ist **nicht** nötig. `ignore: brands` wurde aus
  `validate.yml` entfernt; damit erfüllt der HACS-Lauf die Anforderung des
  `hacs/default`-Einreichungs-Templates (HACS-Action **ohne** `ignore`-Key grün).

## [0.6.0] — 2026-07-01

### Hinzugefügt
- **Floor-Grants im Panel editierbar:** die `Floor`-Zellen des Area-Boards sind jetzt klickbar
  (none → read → read+control → none) und schreiben über das neue WS-Command
  `tessera/matrix/set_floor_grant` — ein Klick setzt den Grant der **ganzen Etage**, alle Areas des
  Floors aktualisieren sich. In enforce wird nativ re-applied (CXR-02, guarded, fail-safe-to-monitor).
  Floor-Grants haben damit erstmals ein echtes UI (bisher nur der Admin-Service). Areas ohne Etage
  bleiben in der Floor-Spalte display-only.

### Behoben
- **Die erste Sub-Header-Zelle („Floor") erbte fälschlich das Sticky-Style der Bereich-Spalte**
  (`th:first-child` traf auch den Sub-Header) und sah dadurch anders aus als die übrigen
  Floor/Area-Header — Selektor auf `th:first-child:not(.sub)` eingegrenzt.

## [0.5.1] — 2026-07-01

### Behoben
- **Panel-Updates waren im Browser bis zu 4 h unsichtbar** — HA liefert das Panel-Modul unter fester
  URL mit `max-age=14400`, sodass Browser nach einem Update das alte Modul behielten (real beobachtet
  beim 0.5.0-Rollout). Die `module_url` trägt jetzt die Integrations-Version als Query (`?v=<version>`)
  → jeder Release bustet den Browser-Cache, neue Panels laden sofort.

## [0.5.0] — 2026-07-01

### Hinzugefügt
- **Area-Board (Matrix-Panel):** je Rolle zwei Provenance-Spalten **`Floor | Area`** — die
  Floor-Zelle zeigt das von der Etage geerbte Recht (bisher im Panel unsichtbar), die Area-Zelle den
  direkten Grant (klickbar/editierbar wie gehabt). Deckt eine Area beide Quellen, wird die Zeile als
  **`doppelt`** markiert (redundante Doppelvergabe). Jede Area-Zeile ist **aufklappbar** und listet
  die von Tessera aufgelösten Entities (die das Area-Recht erben, daher ohne eigene Wertespalten).
- **Matrix-WS** (`tessera/matrix/get`) liefert dafür Grants **nach Quelle getrennt** (`floor_grants`
  je Area zusätzlich zu den bestehenden `grants` = Area-Quelle), `area_floor` (Etage je Area) und
  `entities_by_area` (für das Aufklappen).

### Behoben
- **Floor-Grants waren im Panel unsichtbar** — das Panel las bisher nur `area_grants`, sodass
  floor-abgedeckte Areas irreführend „none" zeigten. Die Floor-Spalte macht die Herkunft sichtbar.

## [0.4.0] — 2026-07-01

### Hinzugefügt
- **`tessera.set_mode`** — Admin-Service zum Setzen des Betriebsmodus (`off`/`monitor`/`enforce`).
  Läuft über denselben guarded `_compile_for_mode_safely`-Pfad wie der Options-Flow: `enforce`
  rechnet/journalt/appliet nativ, das Verlassen von `enforce` restauriert den Pre-Install-Snapshot,
  jeder Fehler fällt sicher auf `monitor` zurück. Admin-only.

### Behoben
- **Enforce-Modus war über die HA-UI nicht erreichbar.** Das Matrix-Panel ist als Config-Panel der
  Integration registriert → das Zahnrad öffnet das Panel statt des Options-Flows, und das ⋮-Menü hat
  kein „Konfigurieren"; der `set_mode`-Options-Flow-Schritt war damit verwaist. `tessera.set_mode`
  macht den Modus wieder regulär bedienbar (via `ha_call_service` / Entwicklerwerkzeuge). Auf der
  Dev-Instanz nie aufgefallen, weil der Modus dort per Storage-Seed + Restart geflippt wurde.

## [0.3.0] — 2026-07-01

### Hinzugefügt
- **`tessera.preflight`** — read-only Enforce-Readiness-Check (admin-only). Führt die
  Enforce-Planung vollständig **read-only** aus (kein nativer Write, kein Mode-Wechsel) und gibt als
  Service-Response zurück: ob `enforce` durchliefe, die **vollständige D9-Component-Blockerliste**
  (welche Custom-Components vetoen und warum), die Cross-Rollen-Linter-Konflikte und eine
  Modell-Zusammenfassung. Redacted (keine content-hashes, gekürzte user_ids). Abfragbar via
  `ha_call_service(return_response=true)` — das „würde enforce laufen, und was blockt?"-Werkzeug.

## [0.2.0] — 2026-07-01

Erste getaggte Auslieferung (Dogfood/Soak-Stand). Enthält den vollständigen Kern, den
Monitor-Modus, die adversarial gegatete Enforce-Maschinerie und die deklarative
Modell-Pflege. (Version `0.1.0` war interner Vorbereitungsstand und wurde nie getaggt.)

### Hinzugefügt
- **Core** — Store (Source of Truth), Compiler (Bereich → Entity-Expansion), Linter, Schema, Config-Flow.
- **Monitor-Modus** — read-only Vorschau der kompilierten Permissions + Area×Rolle-Admin-Panel.
- **Enforce-Maschinerie (E3.1–E3.5)** — Plan, Bindings, Write+Guards, Restore/Recovery, im Setup-Pfad
  verdrahtet: `mode=enforce` löst die Durchsetzungs-Sequenz aus (compute → Snapshot/Journal → Apply →
  clear; Crash-Recovery beim Start) und **schreibt** nativen Auth-Zustand; jeder Fehler fällt sicher
  auf `monitor` zurück.
- **D9-Vorprüfung v2 (auth-scoped)** — nur auth-mutierende oder nicht statisch analysierbare Components
  veto'en `enforce`; per Ack/Klassifikation überstimmbar (siehe SECURITY.md).
- **D9-Ack-Admin-Services** — `tessera.acknowledge_component` / `tessera.revoke_component_ack`
  (admin-only, versions- und hash-gebunden; Ack verfällt bei Änderung der Component).
- **`by_user`-Mitgliedschaft** — `tessera.set_membership` (admin-only) weist lokale Nicht-Admin-User
  einer oder mehreren Rollen zu.
- **Floor-Grant-Selektor** — Policy-Dimension `floor_grants` + `tessera.set_floor_grant`: ein
  Etagen-Grant expandiert additiv über die Area-Registry auf alle Entities der Etage (allow-only,
  fail-closed).
- **Deklarativer Modell-Import** — `tessera.import` (admin-only) provisioniert das ganze Modell
  (Rollen inkl. `is_admin`, `by_user`-Memberships, area/floor-Grants, Entity-Overrides) in **einem**
  idempotenten, fail-closed Call; bereitgestellte Dimensionen ersetzen, ausgelassene bleiben erhalten,
  Betriebsfelder (`mode`, `d9_acks`) werden nie angetastet.
- **HACS-Aktivierung** — `hacs.json`, Validierungs-CI (hassfest + HACS), Inline-Brand-Icon.

### Behoben
- **Matrix-Panel schreibt in `enforce` nativ nach** — ein über das Panel gesetzter Grant löst in
  `enforce` sofort einen guarded nativen Re-Apply aus (Lockout/D9/allow-only), statt nur die read-only
  Vorschau zu aktualisieren.
- **Store-Mutationen serialisiert** — alle Store-Schreibpfade laufen unter einem prozessweiten
  Mutation-Lock; parallele Edits (z.B. schnelles Multi-Zell-Toggeln im Panel) verlieren keine Grants
  mehr (behobenes last-write-wins Lost-Update).

### In Arbeit
- **Praxis-Validierung von `enforce`** — Monitor-Soak an der Zielinstanz + Dogfood, vor `enforce`-als-Default.
