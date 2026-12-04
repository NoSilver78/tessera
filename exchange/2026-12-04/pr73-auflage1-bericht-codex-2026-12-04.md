# PR #73 – Bericht zu Auflage 1

Branch `feat/auto-recompile`, Ausgangsstand `c78c409` mit dem Merge von `main` (v0.9.6).

## Geänderte Dateien

- `custom_components/tessera/__init__.py:132,1071,1130` verwendet `REPAIR_ENFORCE_BLOCK_PENDING`
  beim blockierten automatischen Recompile. Der Modus bleibt `enforce`, der zuletzt angewandte
  Stand gilt weiter und der nächste Change löst einen neuen Versuch aus. Ein erfolgreicher
  Apply entfernt den Hinweis wie zuvor. Echte Fail-Safe-Pfade verwenden weiterhin
  `REPAIR_ENFORCE_FAIL_SAFE` mit dem bisherigen Text.
- `custom_components/tessera/strings.json:212` und `custom_components/tessera/translations/en.json:212`
  enthalten denselben neuen Eintrag `issues.enforce_block_pending` mit `{entry_id}` und `{reason}`.
- `tests/test_auto_recompile_e2e.py:201` prüft in der HA-Issue-Registry genau den neuen Tessera-Hinweis
  mit `auto_recompile_blocked:linter` und nach dem erfolgreichen Retry dessen Entfernung. Die
  bestehenden Fail-Safe-Assertions in `test_init.py` und `test_monitor.py` betreffen Rückfälle zu
  `monitor`.
- `docs/GUIDE.md:355` („Things to watch out for“) und `docs/GUIDE.de.md:360` („Was zu beachten ist“)
  beschreiben in je drei Sätzen dasselbe Verhalten. Beide zitieren den exakten Repairs-Titel und
  nennen den Debounce von etwa zwei Sekunden, Linter-Konflikt und D9-Veto, den letzten angewandten
  Stand, den Retry beim nächsten Change und möglicherweise veraltete Grants. Die vorhandenen Links
  und die Anker der Abschnitte wurden geprüft.

## Neuer Repairs-Text (EN)

**Titel**

> Tessera could not recompile — enforce stays active

**Beschreibung**

> Tessera could not re-apply entry {entry_id} and kept the last applied enforce state. Permissions stay as last applied until the block clears; a later change retries. Reason: {reason}.

## Prüfergebnisse

Lokal mit Python 3.14.6. Alle vier Prüfungen endeten mit Exit-Code `0`.

| Prüfung | Exakte Ergebniszeilen |
| --- | --- |
| `ruff check .` | `All checks passed!` |
| `black --check .` | `All done! ✨ 🍰 ✨`<br>`43 files would be left unchanged.` |
| `mypy --strict custom_components/tessera` (je ein Lauf mit HA 2026.10.4 und 2026.12.0) | `Success: no issues found in 19 source files` |
| `pytest -q` (volle Suite, HA 2026.10.4) | `432 passed in 50.88s` |

Die lokale Suite verwendet `pytest-homeassistant-custom-component` 0.13.375, das HA 2026.10.4
fest vorgibt. Der temporäre Windows-Starter stellte leere Module für die POSIX-Imports `fcntl`
und `resource` bereit und erlaubte das Loopback-Socketpaar für den Windows-Event-Loop von
`asyncio`. Zugriffe auf APIs der leeren Module würden fehlschlagen. Die HA-Fixtures und die
Socket-Sperre der Tests blieben aktiv. Bericht und Testbelege enthalten keine Zugangsdaten.

## Mutationsprobe (QUALITY R6)

Im Produktionsaufruf bei `custom_components/tessera/__init__.py:1071` wurde der Schlüssel
vorübergehend auf `REPAIR_ENFORCE_FAIL_SAFE` zurückgesetzt. Der gezielte Testlauf scheiterte bei
`tests/test_auto_recompile_e2e.py:202` am Schlüssel. Der Reason war in beiden Fällen
`auto_recompile_blocked:linter`.

| Lauf von `test_a_blocked_auto_recompile_keeps_enforce_and_retries` | Exit-Code | Exakte Ergebniszeile |
| --- | --- | --- |
| Neuer Schlüssel | `0` | `1 passed in 0.69s` |
| Alter Schlüssel (`enforce_fail_safe` statt `enforce_block_pending`) | `1` | `1 failed in 1.25s` |
| Neuer Schlüssel nach Wiederherstellung | `0` | `1 passed in 0.76s` |
