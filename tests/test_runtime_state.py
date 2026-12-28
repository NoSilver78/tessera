"""Tests for the runtime schema, canonical fingerprints, and startup decisions."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from typing import Any, Literal

import pytest
from custom_components.tessera.runtime_state import (
    Action,
    Journal,
    Mode,
    NativeView,
    Reason,
    RuntimeData,
    Snapshot,
    StartupDecision,
    decide_startup,
    default_runtime_data,
    fingerprint,
    validate_runtime_data,
)
from custom_components.tessera.state import TesseraStateError


def _apply(phase: Literal["open", "verify"] = "verify") -> Journal:
    return {
        "id": "apply-1",
        "kind": "apply",
        "origin": "own",
        "phase": phase,
        "requested_mode": "enforce",
        "was_live": False,
        "before": {"groups": {}, "bindings": {"member": ["system-users"]}},
        "target": {
            "groups": {
                "tessera:role": {
                    "entities": {"entity_ids": {"light.hall": {"control": True}}}
                }
            },
            "bindings": {"member": ["tessera:role"]},
        },
        "admin_revoked": [],
    }


def _restore(origin: Literal["own", "legacy"] = "own") -> Journal:
    apply = _apply()
    return {
        "id": "restore-1",
        "kind": "restore",
        "origin": origin,
        "phase": "open",
        "requested_mode": "enforce" if origin == "legacy" else "monitor",
        "was_live": True,
        "before": apply["target"],
        "target": apply["before"],
        "admin_revoked": [],
    }


def _record() -> RuntimeData:
    data = default_runtime_data()
    data["journal"] = _apply()
    data["last_commit"] = {
        "id": "apply-0",
        "native_fp": "1" * 64,
        "at": "2026-12-22T20:01:02Z",
        "ha_version": "2026.12.3",
    }
    data["failed"] = {
        "target_fp": "a" * 64,
        "count": 1,
        "next_retry": "2026-12-22T20:06:02+00:00",
        "reason": "native:write-failed.retry_1",
    }
    data["admin"] = {"member": "pending", "second": "confirmed", "third": "unclear"}
    return data


def _native(snapshot: Snapshot, *, live: bool = False) -> NativeView:
    return {
        "groups": deepcopy(snapshot["groups"]),
        "bindings": deepcopy(snapshot["bindings"]),
        "existing_user_ids": frozenset(snapshot["bindings"]),
        "enforce_live": live,
    }


def _expected(
    action: Action,
    reason: Reason,
    *,
    drift: bool = False,
    blocked: Action | None = None,
) -> StartupDecision:
    return {
        "action": action,
        "reason": reason,
        "drift": drift,
        "blocked_action": blocked,
    }


@pytest.fixture(params=[True, False], ids=["validated", "unvalidated"])
def line_validated(request: pytest.FixtureRequest) -> bool:
    """Run each startup case on both kinds of HA line."""
    return request.param


def test_default_and_full_runtime_validate() -> None:
    """Fresh and populated records round-trip without sharing mutable state."""
    assert validate_runtime_data(default_runtime_data()) == {
        "version": 1,
        "journal": None,
        "last_commit": None,
        "admin": {},
        "failed": None,
    }
    assert default_runtime_data()["admin"] is not default_runtime_data()["admin"]
    data = _record()
    clean = validate_runtime_data(data)
    assert clean == data
    clean["admin"]["member"] = "confirmed"
    assert data["admin"]["member"] == "pending"


def test_validation_sorts_ids_and_preserves_before_policy() -> None:
    """Binding sets are sorted and arbitrary legacy JSON remains intact."""
    journal = _apply()
    journal["before"] = {
        "groups": {
            "tessera:old": {"devices": True, "custom": [None, 2.5, {"é": "x"}, 1]}
        },
        "bindings": {"member": ["tessera:old", "system-admin"]},
    }
    journal["target"]["bindings"]["member"] = ["tessera:role", "system-admin"]
    journal["admin_revoked"] = ["third", "second"]
    runtime = default_runtime_data()
    runtime["journal"] = journal

    clean = validate_runtime_data(runtime)["journal"]
    assert clean is not None
    assert clean["before"]["groups"] == journal["before"]["groups"]
    assert (
        clean["before"]["groups"]["tessera:old"]
        is not journal["before"]["groups"]["tessera:old"]
    )
    assert clean["before"]["bindings"] == {"member": ["system-admin", "tessera:old"]}
    assert clean["target"]["bindings"] == {"member": ["system-admin", "tessera:role"]}
    assert clean["admin_revoked"] == ["second", "third"]
    assert journal["before"]["bindings"]["member"] == ["tessera:old", "system-admin"]
    assert journal["admin_revoked"] == ["third", "second"]


def test_target_policy_accepts_optional_true_flags() -> None:
    """The target shape accepts empty leaves and either permission alone."""
    runtime = default_runtime_data()
    journal = _apply()
    journal["target"]["groups"]["tessera:role"] = {
        "entities": {
            "entity_ids": {
                "light.hall": {},
                "light.kitchen": {"control": True},
            }
        },
    }
    runtime["journal"] = journal
    assert validate_runtime_data(runtime) == runtime


@pytest.mark.parametrize("data", [None, [], "invalid", {}, {"version": 1}])
def test_rejects_malformed_runtime(data: object) -> None:
    """A runtime record requires the complete versioned object."""
    with pytest.raises(TesseraStateError):
        validate_runtime_data(data)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("version", True),
        ("version", 1.0),
        ("version", "1"),
        ("version", 2),
        ("journal", []),
        ("journal.id", ""),
        ("journal.id", 7),
        ("journal.kind", "secret-user-id"),
        ("journal.kind", []),
        ("journal.origin", "external"),
        ("journal.phase", None),
        ("journal.requested_mode", "live"),
        ("journal.was_live", 1),
        ("journal.before", []),
        ("journal.target", None),
        ("journal.before.groups", []),
        ("journal.target.groups", None),
        ("journal.before.groups", {"system-users": {}}),
        ("journal.target.groups", {"secret-group-id": {}}),
        ("journal.before.groups", {"tessera:secret-group-id": []}),
        ("journal.before.groups", {"tessera:role": {1: "secret-user-id"}}),
        ("journal.before.groups", {"tessera:role": {"x": [float("nan")]}}),
        ("journal.before.groups", {"tessera:role": {"x": float("inf")}}),
        ("journal.before.groups", {"tessera:role": {"x": ("tessera:role",)}}),
        ("journal.before.groups", {"tessera:role": {"x": "\ud800"}}),
        ("journal.before.bindings", []),
        ("journal.target.bindings", None),
        ("journal.before.bindings", {1: ["system-users"]}),
        ("journal.before.bindings", {"": ["system-users"]}),
        ("journal.before.bindings", {"secret-user-id": "system-users"}),
        (
            "journal.before.bindings",
            {"secret-user-id": ["system-users", "system-users"]},
        ),
        ("journal.target.bindings", {"member": [None]}),
        ("journal.target.bindings", {"member": [""]}),
        ("journal.target.bindings", {"member": ["tessera:role", "tessera:role"]}),
        ("journal.admin_revoked", "secret-user-id"),
        ("journal.admin_revoked", ["secret-user-id", "secret-user-id"]),
        ("journal.admin_revoked", [False]),
        ("last_commit", "bad"),
        ("last_commit.id", ""),
        ("last_commit.native_fp", "a" * 63),
        ("last_commit.native_fp", "A" * 64),
        ("last_commit.native_fp", "g" * 64),
        ("last_commit.native_fp", 4),
        ("last_commit.at", None),
        ("last_commit.at", "2026-12-22T20:00:00"),
        ("last_commit.at", "2026-12-22T20:00:00+01:00"),
        ("last_commit.at", "2026-12-22T20:00:00+00:00:00.1"),
        ("last_commit.at", "2026-12-22x20:00:00Z"),
        ("last_commit.at", "2026-02-30T20:00:00Z"),
        ("last_commit.ha_version", ""),
        ("last_commit.ha_version", 2026),
        ("admin", []),
        ("admin", {1: "pending"}),
        ("admin", {"": "confirmed"}),
        ("admin", {"secret-user-id": "unknown"}),
        ("admin", {"secret-user-id": False}),
        ("failed", False),
        ("failed.target_fp", "a" * 65),
        ("failed.target_fp", None),
        ("failed.count", 0),
        ("failed.count", -1),
        ("failed.count", True),
        ("failed.count", 1.0),
        ("failed.count", "1"),
        ("failed.next_retry", "2026-12-22"),
        ("failed.next_retry", "2026-12-22T20:00:00-03:00"),
        ("failed.reason", ""),
        ("failed.reason", "a" * 65),
        ("failed.reason", "UPPER"),
        ("failed.reason", "native failed"),
        ("failed.reason", "write\n"),
        ("failed.reason", 1),
    ],
)
def test_rejects_corrupted_fields_without_ids(path: str, value: object) -> None:
    """Malformed values raise the state error without including offending IDs."""
    data: dict[str, Any] = dict(_record())
    parent = data
    *keys, key = path.split(".")
    for ancestor in keys:
        parent = parent[ancestor]
    parent[key] = value
    with pytest.raises(TesseraStateError) as error:
        validate_runtime_data(data)
    assert "secret-user-id" not in str(error.value)
    assert "secret-group-id" not in str(error.value)


@pytest.mark.parametrize(
    "path", ["", "journal", "journal.before", "journal.target", "last_commit", "failed"]
)
@pytest.mark.parametrize("change", ["missing", "extra"])
def test_requires_exact_record_keys(path: str, change: str) -> None:
    """Each fixed record rejects missing and unknown fields."""
    data: dict[str, Any] = dict(_record())
    record = data
    for key in filter(None, path.split(".")):
        record = record[key]
    if change == "missing":
        record.pop(next(iter(record)))
    else:
        record["extra"] = None
    with pytest.raises(TesseraStateError):
        validate_runtime_data(data)


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"entities": {}, "devices": {}},
        {"entities": []},
        {"entities": {"entity_ids": {}, "areas": {}}},
        {"entities": {"entity_ids": []}},
        {"entities": {"entity_ids": {"light.hall": True}}},
        {"entities": {"entity_ids": {"light.hall": {"admin": True}}}},
        {"entities": {"entity_ids": {"light.hall": {"read": 1}}}},
        {"entities": {"entity_ids": {"light.hall": {"read": False}}}},
        {"entities": {"entity_ids": {"light.hall": {"read": True, "control": False}}}},
        {"entities": {"entity_ids": {"light.hall": {"control": "true"}}}},
    ],
)
def test_rejects_malformed_target_policy(policy: Any) -> None:
    """Apply targets use the strict entity-policy schema."""
    runtime = default_runtime_data()
    journal = _apply()
    journal["target"]["groups"]["tessera:role"] = policy
    runtime["journal"] = journal
    with pytest.raises(TesseraStateError):
        validate_runtime_data(runtime)


@pytest.mark.parametrize(
    ("scenario", "changes"),
    [
        ("apply", {"origin": "legacy"}),
        ("apply", {"requested_mode": "off"}),
        ("apply", {"requested_mode": "monitor"}),
        ("restore", {"requested_mode": "enforce"}),
        ("restore", {"target": _apply()["target"]}),
        ("legacy", {"target": _apply()["target"]}),
        ("restore", {"admin_revoked": ["member"]}),
        ("legacy", {"admin_revoked": ["member"]}),
    ],
)
def test_rejects_incompatible_journal_fields(
    scenario: str, changes: dict[str, Any]
) -> None:
    """Individually valid fields cannot make an invalid transaction actionable."""
    journal = (
        _apply()
        if scenario == "apply"
        else _restore("legacy" if scenario == "legacy" else "own")
    )
    runtime = {**default_runtime_data(), "journal": {**journal, **changes}}
    with pytest.raises(TesseraStateError):
        validate_runtime_data(runtime)


@pytest.mark.parametrize(
    ("origin", "mode"),
    [
        ("own", "off"),
        ("own", "monitor"),
        ("legacy", "off"),
        ("legacy", "monitor"),
        ("legacy", "enforce"),
    ],
)
def test_accepts_restore_modes(origin: Literal["own", "legacy"], mode: Mode) -> None:
    """Own restores leave enforce and legacy restores accept the historic mode."""
    runtime = default_runtime_data()
    journal = _restore(origin)
    journal["requested_mode"] = mode
    runtime["journal"] = journal
    assert validate_runtime_data(runtime) == runtime


@pytest.mark.parametrize(
    ("permission", "canonical_json", "digest"),
    [
        (
            {"control": True},
            '{"bindings":{"user-ä":["system-admin","tessera:küche"]},'
            '"groups":{"tessera:küche":{"entities":{"entity_ids":{"light.küche":{"control":true}}}}}}',
            "1ad61f1fba44340e8072dd8d99d4770fe6bf33b7ac70b7b903c0bc506b49e9c7",
        ),
        (
            {"read": True, "control": True},
            '{"bindings":{"user-ä":["system-admin","tessera:küche"]},'
            '"groups":{"tessera:küche":{"entities":{"entity_ids":{"light.küche":{"control":true,"read":true}}}}}}',
            "f4f082b7a41f1c4dd79a0807d571b95fa51d0845c12bebf04fa300da6dafc478",
        ),
    ],
    ids=["control", "read-and-control"],
)
def test_fingerprint_fixed_vectors(
    permission: dict[str, bool], canonical_json: str, digest: str
) -> None:
    """Literal UTF-8 vectors distinguish control from separate read plus control."""
    groups = {
        "tessera:küche": {"entities": {"entity_ids": {"light.küche": permission}}}
    }
    bindings = {"user-ä": ["tessera:küche", "system-admin", "tessera:küche"]}
    assert hashlib.sha256(canonical_json.encode("utf-8")).hexdigest() == digest
    assert fingerprint(groups, bindings) == digest


def test_fingerprint_ignores_map_order_binding_order_and_nontessera_policies() -> None:
    """Only managed bindings and Tessera policies enter the hash."""
    groups = {
        "tessera:one": {
            "entities": {"entity_ids": {"light.hall": {"read": True, "control": True}}}
        },
        "tessera:two": {},
    }
    reversed_groups = {
        "system-users": {"unrelated": True},
        "tessera:two": {},
        "tessera:one": {
            "entities": {"entity_ids": {"light.hall": {"control": True, "read": True}}}
        },
    }
    assert fingerprint(
        groups, {"one": ["tessera:one", "tessera:two"], "two": ["system-users"]}
    ) == fingerprint(
        reversed_groups,
        {"two": ["system-users"], "one": ["tessera:two", "tessera:one", "tessera:two"]},
    )


def test_fingerprint_includes_binding_group_and_native_policy_changes() -> None:
    """Permission additions, removals, and native values affect the hash."""
    snapshots = [
        (
            {"tessera:role": {"read": True, "control": True}},
            {"member": ["tessera:role"]},
        ),
        ({"tessera:role": {"read": True}}, {"member": ["tessera:role"]}),
        ({"tessera:role": {"read": False}}, {"member": ["tessera:role"]}),
        ({"tessera:role": {"read": True}}, {"member": ["system-users"]}),
        ({}, {"member": ["system-users"]}),
        ({}, {"another-member": ["system-users"]}),
        (
            {"tessera:role": {"other": ["first", "second"]}},
            {"member": ["tessera:role"]},
        ),
        (
            {"tessera:role": {"other": ["second", "first"]}},
            {"member": ["tessera:role"]},
        ),
    ]
    assert len(
        {fingerprint(groups, bindings) for groups, bindings in snapshots}
    ) == len(snapshots)
    assert fingerprint({"tessera:é": {}}, {}) != fingerprint(
        {"tessera:e\u0301": {}}, {}
    )
    with pytest.raises(ValueError):
        fingerprint({"tessera:role": {"other": float("nan")}}, {})


@pytest.mark.parametrize(
    ("runtime_present", "legacy_open", "mode", "live", "action", "reason"),
    [
        (False, True, "enforce", True, "legacy_restore", "legacy_apply_open"),
        (True, True, "enforce", True, "hold", "legacy_after_runtime"),
        (True, False, "monitor", True, "legacy_live", "mode_mismatch"),
        (False, False, "off", True, "legacy_live", "mode_mismatch"),
        (True, False, "enforce", True, "apply", "enforce_desired"),
        (False, False, "enforce", False, "apply", "enforce_desired"),
        (True, False, "monitor", False, "none", "idle"),
        (False, False, "off", False, "none", "idle"),
    ],
)
def test_startup_without_journal(
    line_validated: bool,
    runtime_present: bool,
    legacy_open: bool,
    mode: Mode,
    live: bool,
    action: Action,
    reason: Reason,
) -> None:
    """Startup table covers old state, mode mismatch, normal apply, and idle."""
    runtime: RuntimeData | Literal["missing"] = (
        default_runtime_data() if runtime_present else "missing"
    )
    native = _native(_apply()["target" if live else "before"], live=live)
    expected = _expected(action, reason)
    if not line_validated and action in ("legacy_restore", "apply"):
        expected = _expected("hold", "line_unvalidated", blocked=action)
    assert (
        decide_startup(runtime, legacy_open, mode, line_validated, native) == expected
    )


def test_unreadable_native_takes_priority(line_validated: bool) -> None:
    """Unreadable native state supersedes an invalid runtime and any journal."""
    for runtime in (
        "invalid",
        "missing",
        _record(),
        {**default_runtime_data(), "journal": _restore("legacy")},
    ):
        assert decide_startup(
            runtime, True, "enforce", line_validated, None
        ) == _expected("hold", "native_unreadable")


def test_invalid_runtime_takes_priority_over_legacy_flag(line_validated: bool) -> None:
    """An invalid runtime is held even when the legacy flag is set."""
    native = _native(_apply()["target"], live=True)
    assert decide_startup(
        "invalid", True, "enforce", line_validated, native
    ) == _expected("hold", "runtime_invalid")


@pytest.mark.parametrize(
    "journal", [_apply(), _restore()], ids=["apply", "own-restore"]
)
def test_legacy_flag_with_own_journal_holds(
    journal: Journal, line_validated: bool
) -> None:
    """An intervening legacy run preempts either own journal and retains drift."""
    runtime = _record()
    runtime["journal"] = journal
    native = _native(journal["target"])
    assert decide_startup(
        runtime, True, "enforce", line_validated, native
    ) == _expected("hold", "legacy_after_runtime", drift=True)


@pytest.mark.parametrize(
    ("phase", "current", "action", "reason"),
    [
        ("verify", "target", "commit", "apply_complete"),
        ("verify", "before", "rollback_apply", "apply_unfinished"),
        ("verify", "different-policy", "rollback_apply", "apply_unfinished"),
        ("open", "target", "rollback_apply", "apply_unfinished"),
        ("open", "before", "rollback_apply", "apply_unfinished"),
    ],
)
def test_apply_startup(
    line_validated: bool,
    phase: Literal["open", "verify"],
    current: Literal["target", "before", "different-policy"],
    action: Action,
    reason: Reason,
) -> None:
    """Only a verified apply with a matching native fingerprint can commit."""
    runtime = default_runtime_data()
    journal = _apply(phase)
    runtime["journal"] = journal
    side = "before" if current == "before" else "target"
    native = _native(journal[side], live=side == "target")
    if current == "different-policy":
        native["groups"]["tessera:role"] = {
            "entities": {"entity_ids": {"light.hall": {"read": True, "control": True}}}
        }
    expected = _expected(action, reason)
    if not line_validated and action == "rollback_apply":
        expected = _expected("hold", "line_unvalidated", blocked=action)
    assert decide_startup(runtime, False, "off", line_validated, native) == expected


@pytest.mark.parametrize(
    ("origin", "legacy_open", "phase"),
    [
        ("own", False, "open"),
        ("own", False, "verify"),
        ("legacy", True, "open"),
        ("legacy", False, "verify"),
    ],
)
@pytest.mark.parametrize("finished", [True, False], ids=["complete", "unfinished"])
def test_restore_startup(
    line_validated: bool,
    origin: Literal["own", "legacy"],
    legacy_open: bool,
    phase: Literal["open", "verify"],
    finished: bool,
) -> None:
    """Restore resumes or commits on either line and a legacy journal has priority."""
    journal = _restore(origin)
    journal["phase"] = phase
    runtime = default_runtime_data()
    runtime["journal"] = journal
    native = _native(journal["target" if finished else "before"], live=not finished)
    native["groups"]["tessera:unbound"] = {"legacy-policy": True}
    expected = (
        _expected("commit", "restore_complete")
        if finished
        else _expected("continue_restore", "restore_unfinished")
    )
    assert (
        decide_startup(runtime, legacy_open, "enforce", line_validated, native)
        == expected
    )


@pytest.mark.parametrize(
    ("existing", "bindings", "finished"),
    [
        (frozenset({"owner"}), {}, True),
        (frozenset({"owner", "member"}), {}, False),
        (frozenset({"member"}), {"member": ["system-admin"]}, False),
        (frozenset({"member"}), {"member": ["system-users", "system-admin"]}, False),
        (
            frozenset({"member", "second"}),
            {"member": ["system-users"], "second": ["tessera:role"]},
            False,
        ),
        (
            frozenset({"member", "second"}),
            {"member": ["system-users"], "second": ["system-users"]},
            True,
        ),
    ],
    ids=[
        "deleted",
        "existing-unseen",
        "wrong-group",
        "extra-group",
        "leftover-tessera",
        "extra-unbound",
    ],
)
def test_restore_requires_exact_surviving_bindings_and_no_tessera_binding(
    line_validated: bool,
    existing: frozenset[str],
    bindings: dict[str, list[str]],
    finished: bool,
) -> None:
    """Restore skips only deleted target users and checks every managed binding."""
    runtime = default_runtime_data()
    runtime["journal"] = _restore()
    native: NativeView = {
        "groups": {},
        "bindings": bindings,
        "existing_user_ids": existing,
        "enforce_live": False,
    }
    expected = (
        _expected("commit", "restore_complete")
        if finished
        else _expected("continue_restore", "restore_unfinished")
    )
    assert decide_startup(runtime, False, "monitor", line_validated, native) == expected


def test_restore_compares_group_membership_without_order(line_validated: bool) -> None:
    """Group order is immaterial when confirming a restore."""
    runtime = default_runtime_data()
    journal = _restore()
    journal["target"]["bindings"]["member"] = ["system-admin", "system-users"]
    runtime["journal"] = journal
    native = _native(journal["target"])
    native["bindings"]["member"].reverse()
    assert decide_startup(runtime, False, "off", line_validated, native) == _expected(
        "commit", "restore_complete"
    )


@pytest.mark.parametrize("matches", [True, False], ids=["same", "changed"])
def test_drift_compares_last_commit_even_if_line_blocks_apply(
    line_validated: bool, matches: bool
) -> None:
    """Drift measures divergence from the last commit across startup outcomes."""
    runtime = _record()
    runtime["journal"] = None
    native = _native(_apply()["before"])
    last_commit = runtime["last_commit"]
    assert last_commit is not None
    if matches:
        last_commit["native_fp"] = fingerprint(native["groups"], native["bindings"])
    assert decide_startup(runtime, False, "off", line_validated, native) == _expected(
        "none", "idle", drift=not matches
    )
    expected = _expected("apply", "enforce_desired", drift=not matches)
    if not line_validated:
        expected = _expected(
            "hold", "line_unvalidated", drift=not matches, blocked="apply"
        )
    assert decide_startup(runtime, False, "enforce", line_validated, native) == expected
