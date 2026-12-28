# Qualitäts-Charta — Tessera

Diese Regeln sind aus echten Befunden des Härtungslaufs **2026-06-30** entstanden: ein CRITICAL-Bug,
den 41 Review-Agenten **und** ein Dev-E2E übersahen (weil der Test-User leere Gruppen statt des realen
`system-users` hatte), und ein scharfer Apply-Halbzustand, den erst eine **unabhängige
Kreuzvalidierung** fand. Sie gelten für **alle** Beiträge — Mensch wie Agent — und sind Teil des
Review-Gates (siehe [CONTRIBUTING](../CONTRIBUTING.md), [CONTRACT](../CONTRACT.md), [AGENTS](../AGENTS.md)).

## Leitlinie
**Realistische Verifikation schlägt „mehr Reviewer".** Qualität entsteht nicht aus mehr Gates, sondern
aus **realistischen Fixtures, getesteten Invarianten und unabhängigen Perspektiven**.

## Regeln R1–R7
- **R1 — Tests behaupten das sichere Soll, nie nur das Ist.** Ein Test, der einen unsicheren Zustand als
  „erwartet" dokumentiert, ist ein *Finding*, kein Test. *(Anlass: der Apply-Failure-Test fixierte den
  scharfen Halbzustand als korrekt und blockierte damit den Fix.)*
- **R2 — Auth-/Permission-Tests nutzen reale HA-Fixtures.** Normaler Nicht-Admin-Nutzer = `system-users`,
  nie `group_ids=[]`. *(Anlass: der CRITICAL-Bug schlüpfte durch, weil die Fixtures unrealistisch waren.)*
- **R3 — Jede `SECURITY.md`-Zusage hat einen benannten Test.** Neue/geänderte Zusage ⇒ Zeile in der
  Invarianten-Tabelle unten + verlinkter Test.
- **R4 — Modul verdrahten ⇒ Docstring/Phase-Marker im selben Commit aktualisieren.** Der CI-Check
  *stale-markers* erzwingt es: verdrahteter Code darf sich nicht „dormant/not wired" nennen.
- **R5 — Jeder Native-Write-Pfad braucht einen Failure-Injection-Test,** der den **sicheren Endzustand**
  beweist (sofortiger Rollback, kein Halbzustand), nicht nur den Happy Path.
- **R6 — Grünes Gate ≠ Beweis.** Beweis = grünes Gate **+** Mutationsprobe (Verhalten brechen ⇒ Test
  failt) **+** realistischer E2E gegen `ha-tessera-dev`.
- **R7 — Sicherheitskritische Änderung ⇒ zwei *unabhängige* Reviews** (z. B. Claude-Adversarial-Gate +
  Codex), nicht nur redundante. *(Anlass: CXR-01 fand nur Codex, nicht der 41-Agenten-Lauf.)*

> **Schichtungs-Lektion (2026-06-30):** Defense-in-Depth gehört auf die Schicht, die die nötige
> Information hat. Ein Promotion-Guard am Binding-Choke-Point (ohne Rollen-Kontext) konnte legitime
> von verbotener Admin-Vergabe nicht unterscheiden und blockierte still die `change`-Stufe — Rollen-
> Policy gehört in den **Plan** (`_has_admin_role`), nicht in den strukturellen Validator. Ein Guard
> am falschen Layer ist ein False-Positive-Generator. (Vom Verifikations-Panel gefangen → R7.)

## Invarianten ⇄ Tests (R3)
| Sicherheits-Invariante | Beweisende Tests |
|---|---|
| Apply und NativeWriter lehnen Policies außerhalb der Entitäts-Allow-Liste ab | `test_apply_refuses_invalid_policy_before_any_write`, `test_per_step_binding_policy_and_removal_guards` |
| Aktiver Owner oder Admin bleibt bei Apply und Restore erhalten | `test_last_tessera_admin_revocation_refuses_before_writes`, `test_last_admin_rechecked_at_binding`, `test_last_active_admin_is_preserved_before_any_write`, `test_resume_checks_the_last_admin_before_rebinding_anyone` |
| `system_generated` zählt nie als Lockout-Survivor | `test_only_active_human_admin_or_owner_can_keep_apply_safe`, `test_last_active_admin_is_preserved_before_any_write` |
| `is_admin` steuert die Admin-Vergabe und den Entzug mit bestätigter oder ausstehender Tessera-Herkunft. Native Admins behalten ihre Rechte | `test_binding_plan_promotion_guard_and_existing_admin_retention`, `test_binding_plan_uses_full_multi_role_superset_and_admin_role`, `test_admin_revocation_plan_uses_provenance`, `test_admin_role_provenance_controls_revocation_and_off` |
| Apply und Snapshot lassen Owner und Systemkonten aus. Restore entfernt bei ihnen ausschließlich gehaltene Tessera-Gruppen | `test_binding_plan_skips_owner_and_system_generated_users`, `test_bus_changes_reach_native_permissions_and_new_user_snapshot`, `test_crash_before_and_after_each_io_at_every_reachable_auth_disk_state` |
| Pre-Install-Snapshot erfasst originale Bindungen einschließlich `system-users`. Restore stellt nachweisbare Bindungen wieder her | `test_bus_changes_reach_native_permissions_and_new_user_snapshot`, `test_real_auth_store_roundtrip_restores_original_permissions` |
| Apply-Fehler lösen einen Rollback aus. Bei fehlgeschlagenem Rollback bleibt das Journal für die Wiederaufnahme erhalten | `test_exception_in_every_apply_and_rollback_step`, `test_real_store_roundtrip_apply_and_rollback`, `test_enforce_apply_failure_rollback_failure_leaves_journal_open` |
| Der Versionswächter akzeptiert Patchversionen validierter HA-Linien und sperrt Enforce-Schreibschritte auf unvalidierten Linien. Der Rückweg nutzt dort die öffentliche Auth-API. Ein Neustart erlaubt die Prüfung der gespeicherten Gruppen | [`test_version_guard_tolerates_any_patch_in_the_feature_line`](../tests/test_auth_adapter.py), [`test_version_guard_accepts_every_validated_feature_line`](../tests/test_auth_adapter.py), [`test_version_gate_precedes_private_writes`](../tests/test_native_writer.py), [`test_future_line_uses_only_public_auth_and_confirms_on_restart`](../tests/test_restore_run.py) |
| HA-eigenes `system-read-only` bleibt erhalten. Status, Panel und Vorabprüfung melden die betroffenen verwalteten Konten | [`test_global_read_only_binding_is_preserved_and_reported`](../tests/test_wiring_e2e.py), [`test_restore_keeps_read_only_added_by_ha`](../tests/test_wiring_e2e.py), [`test_panel_renders_state_alerts_and_escapes_account_names`](../tests/test_t7_status.py) |
| Default-Rolle statt allow-all bei leerer Rollen-Union | `test_binding_plan_empty_union_uses_default_role_not_system_users` |
| Ein blockierter Erst-Apply kann auf `monitor` zurückfallen. Bei laufendem enforce meldet ein blockierter Plan `stale`. Unterbrochene Restores bleiben zur Wiederaufnahme offen | [`test_block_holds_live_and_first_apply_previews`](../tests/test_controller.py), [`test_d9_block_and_reload_keep_rights_until_ack`](../tests/test_wiring_e2e.py), [`test_native_failure_after_effect_resumes_without_widening_rights`](../tests/test_restore_run.py) |
| Persistierter Recovery-State und Runtime-Journal werden validiert | `test_rejects_malformed_snapshot_container`, `test_rejects_snapshot_user_missing_user_id`, `test_rejects_duplicate_snapshot_user_id`, `test_rejects_malformed_runtime`, `test_rejects_incompatible_journal_fields` |
| D9 auth-scoped Veto + Ack-Override | `test_auth_mutating_component_is_vetoed`, `test_admin_ack_overrides_auth_surface_veto`, `test_compiled_artifact_is_vetoed` |
| D9-Ack nur durch Admin schreibbar | `test_d9_ack_services_are_admin_only` |
| D9-Ack matcht exakt aktuelle Version + Content-Hash (Service↔Gate-Konsistenz) | `test_computed_ack_target_matches_gate_then_revoke_blocks_again`, `test_d9_ack_service_persists_and_recompiles` |
| Membership-Write nur admin-only, fail-closed und über guarded recompile | `test_set_membership_service_is_admin_only_and_persists`, `test_set_membership_service_unknown_user_fails_closed_without_save_or_compile`, `test_set_membership_service_rejects_unmanaged_targets_without_save`, `test_set_membership_service_unknown_role_preflights_all_entries`, `test_set_membership_service_recompile_failure_fails_safe_to_monitor`, `test_set_membership_service_blocked_enforce_plan_avoids_native_write` |
| Floor-Grants sind additive allow-only, fail-closed und laufen über guarded recompile | `test_floor_grant_compiles_to_entity_policy_leafs`, `test_overlapping_floor_and_area_grants_union_permissions`, `test_floor_grant_referencing_unknown_role_fails_closed`, `test_set_floor_grant_service_is_admin_only_and_persists`, `test_set_floor_grant_service_unknown_floor_fails_closed_without_save`, `test_set_floor_grant_service_unknown_role_preflights_all_entries`, `test_set_floor_grant_service_recompile_failure_fails_safe_to_monitor`, `test_set_floor_grant_service_blocked_enforce_plan_avoids_native_write` |
| Panel/Matrix nur für Admins | `test_matrix_websocket_requires_admin`, `test_panel_registers_admin_only_and_is_idempotent` |
| Store-Mutationen serialisiert (kein Lost-Update bei parallelen Edits; Mutation-Lock top-level-only, non-reentrant) | `test_concurrent_matrix_set_grant_persists_all_cells`, `test_enforce_reapply_runs_inside_lock_without_deadlock` |
| Import provisioniert das Modell deklarativ: admin-only, fail-closed (Schema + Rollen-Referenzen über alle Entries vor dem ersten Save), replace-provided/preserve-operational, idempotent, guarded recompile | `test_import_service_is_admin_only_and_provisions_full_model`, `test_import_service_replaces_provided_and_preserves_operational`, `test_import_service_fails_closed_on_unknown_role_without_save`, `test_import_service_fails_closed_on_malformed_leaf_without_save`, `test_import_service_is_idempotent` |
| Preflight ist read-only + admin-only: Enforce-Verdikt + volle D9-Blockerliste + Linter-Konflikte als Response, redacted (kein `content_hash`, `user_id` gekürzt); schreibt/enforced nichts, ändert keinen Mode | `test_preflight_response_redacts_and_aggregates`, `test_preflight_service_registers_and_is_idempotent`, `test_preflight_service_rejects_non_admin_and_unknown_user` |
| Gespeicherte `by_group`-Zuordnungen beeinflussen die Rechteplanung nicht. Preflight zählt die Zuordnungen in `inactive_group_mappings` | [`test_by_group_membership_is_v1_inert_for_policy_compilation`](../tests/test_compiler.py), [`test_preflight_response_redacts_and_aggregates`](../tests/test_init.py) |
| `set_mode` ist admin-only. Der Controller persistiert den gewünschten Modus und steuert Apply oder Restore. Das Schema akzeptiert off, monitor und enforce | `test_set_mode_service_is_admin_only_and_routes_through_guarded_path`, `test_set_mode_service_schema_restricts_to_known_modes`, `test_lifecycle_restore_is_confirmed_on_disk` |
| Matrix-WS trennt Grants nach Quelle (Floor über den Floor der Area vs direkter Area-Grant), liefert `area_floor` (inkl. Floor-`level` + Registry-`order` für die Etagen-Gruppierung/Sortierung im Panel) + `entities_by_area`; eine Doppelvergabe (beide Quellen) ist an den unterschiedlichen Zellwerten erkennbar | `test_matrix_get_splits_floor_and_area_sources_with_entities` |
| Floor-Grant-Writer im Panel (`tessera/matrix/set_floor_grant`) ist admin-only, schema-aware (control⇒read), fail-closed bei unbekanntem Floor/Rolle, und re-appliet in enforce nativ über den guarded Mode-Handler (CXR-02) | `test_matrix_set_floor_grant_writes_and_control_implies_read`, `test_matrix_set_floor_grant_rejects_unknown_floor_and_role`, `test_matrix_set_floor_grant_in_enforce_reapplies_native` |
| Ein offener Restore widerruft nach beobachtetem Abschluss keine spätere HA-Beförderung. Ein umbenannter Tessera-Admin ohne beobachteten Entzug bleibt bis zum Rückweg in der Restarbeit | [`test_open_restore_keeps_promotion_after_observed_manual_demotion`](../tests/test_wiring_e2e.py), [`test_public_restore_preserves_admin_assigned_after_completed_binding`](../tests/test_wiring_e2e.py), [`test_startup_recovers_interrupted_restore_of_renamed_admin`](../tests/test_wiring_e2e.py) |
| Fehlende oder beschädigte Policy blockiert Rechtemutationen und verhindert den expliziten Rückweg nicht | [`test_lost_policy_rejects_grant_edits_and_role_add_leaves_file_absent`](../tests/test_wiring_e2e.py), [`test_restore_with_corrupt_model_preserves_storage_copy`](../tests/test_wiring_e2e.py) |
| Authentik-Gruppen steuern verwaltete Rollen. Der Abgleich läuft im Fünf-Minuten-Takt. Entzüge brauchen einen bestätigenden Abruf, fehlende Konten zwei erfolgreiche Läufe. Der normale Apply ändert Rollenbindungen, erhält fremde Admin-Rechte und gibt verwalteten Nutzern ohne Rollen die leere Standardrolle | [`test_start_timer_user_delay_and_stop_detach_directory_triggers`](../tests/test_directory_sync.py), [`test_confirmation_does_not_revoke_without_second_full_result`](../tests/test_directory_sync.py), [`test_missing_requires_two_pairs_and_error_resets`](../tests/test_directory_sync.py), [`test_admin_mapping_uses_guarded_native_apply_and_keeps_owner`](../tests/test_directory_sync.py), [`test_native_admin_from_another_source_is_retained_and_reported`](../tests/test_directory_sync.py), `test_binding_plan_empty_union_uses_default_role_not_system_users` |

## Mechanismen
1. **Stale-Marker-CI-Check** (R4) — `.github/workflows/ci.yml` schlägt fehl, wenn verdrahteter Code in
   `custom_components/tessera/*.py` sich „dormant/not wired" nennt. (`v1-inert`/`by_group` sind by-design
   und nicht betroffen.)
2. **Invarianten-Tabelle** (R3, oben) — jede neue oder geänderte Zusage trägt einen Test. Pytest prüft
   die Namen in der Tabelle gegen die Testfunktionen im Repo.
