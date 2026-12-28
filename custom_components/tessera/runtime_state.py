"""Validate persisted runtime state and decide startup recovery from a native view."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal, NotRequired, TypedDict, cast

from .state import TesseraStateError

type Mode = Literal["off", "monitor", "enforce"]
type AdminStatus = Literal["pending", "confirmed", "unclear"]
type JsonValue = JsonObject | list[JsonValue] | str | int | float | bool | None
type JsonObject = dict[str, JsonValue]
type Action = Literal[
    "none",
    "apply",
    "rollback_apply",
    "continue_restore",
    "commit",
    "legacy_restore",
    "legacy_live",
    "hold",
]
type Reason = Literal[
    "legacy_apply_open",
    "restore_unfinished",
    "restore_complete",
    "apply_complete",
    "apply_unfinished",
    "mode_mismatch",
    "enforce_desired",
    "idle",
    "native_unreadable",
    "runtime_invalid",
    "legacy_after_runtime",
    "line_unvalidated",
]

_PREFIX = "tessera:"
_HEX = re.compile(r"[0-9a-f]{64}")
_REASON = re.compile(r"[a-z0-9_:.-]{1,64}")
_UTC_SUFFIX = re.compile(r"(?:Z|[+-]00(?::?00)?)$")


class Snapshot(TypedDict):
    """Group policies and user bindings at one point in a transaction."""

    groups: dict[str, JsonObject]
    bindings: dict[str, list[str]]


class Journal(TypedDict):
    """Persisted intent and progress of an apply or restore."""

    id: str
    kind: Literal["apply", "restore"]
    origin: Literal["own", "legacy"]
    phase: Literal["open", "verify"]
    requested_mode: Mode
    was_live: bool
    before: Snapshot
    target: Snapshot
    admin_revoked: list[str]
    restore_done: NotRequired[list[str]]


class LastCommit(TypedDict):
    """Metadata of the last confirmed native state."""

    id: str
    native_fp: str
    at: str
    ha_version: str


class Failed(TypedDict):
    """Retry metadata for a failed plan."""

    target_fp: str
    count: int
    next_retry: str
    reason: str


class RuntimeData(TypedDict):
    """Versioned contents of the runtime store."""

    version: Literal[1]
    journal: Journal | None
    last_commit: LastCommit | None
    admin: dict[str, AdminStatus]
    failed: Failed | None


class NativeView(Snapshot):
    """Readable native state with managed bindings and every existing user ID."""

    existing_user_ids: frozenset[str]
    enforce_live: bool


class StartupDecision(TypedDict):
    """Startup action, reason, and comparison with the last confirmed state."""

    action: Action
    reason: Reason
    drift: bool
    blocked_action: Action | None


def default_runtime_data() -> RuntimeData:
    """Return a fresh empty version-1 runtime record."""
    return {
        "version": 1,
        "journal": None,
        "last_commit": None,
        "admin": {},
        "failed": None,
    }


def validate_runtime_data(data: object) -> RuntimeData:
    """Validate runtime data and return an independent record with sorted ID lists."""
    fields = _fields(
        data, {"version", "journal", "last_commit", "admin", "failed"}, "runtime"
    )
    version = fields["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise TesseraStateError("unsupported runtime version")

    journal = fields["journal"]
    last_commit = fields["last_commit"]
    failed = fields["failed"]
    admin: dict[str, AdminStatus] = {}
    for user_id, status in _object(fields["admin"], "admin").items():
        _id(user_id, "admin")
        admin[user_id] = _choice(status, ("pending", "confirmed", "unclear"), "admin")
    return {
        "version": 1,
        "journal": _validate_journal(journal) if journal is not None else None,
        "last_commit": (
            _validate_commit(last_commit) if last_commit is not None else None
        ),
        "admin": admin,
        "failed": _validate_failed(failed) if failed is not None else None,
    }


def fingerprint(
    groups: Mapping[str, object], bindings: Mapping[str, Sequence[str]]
) -> str:
    """Hash Tessera policies and managed bindings without changing native policies."""
    payload = {
        "groups": {
            group_id: policy
            for group_id, policy in groups.items()
            if group_id.startswith(_PREFIX)
        },
        "bindings": {
            user_id: sorted(set(group_ids)) for user_id, group_ids in bindings.items()
        },
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def decide_startup(
    runtime: RuntimeData | Literal["missing", "invalid"],
    legacy_apply_open: bool,
    desired_mode: Mode,
    line_validated: bool,
    native: NativeView | None,
) -> StartupDecision:
    """Choose the first applicable recovery action and apply the HA line gate."""
    if native is None:
        return {
            "action": "hold",
            "reason": "native_unreadable",
            "drift": False,
            "blocked_action": None,
        }
    if runtime == "invalid":
        return {
            "action": "hold",
            "reason": "runtime_invalid",
            "drift": False,
            "blocked_action": None,
        }

    native_fp = fingerprint(native["groups"], native["bindings"])
    last_commit = None if runtime == "missing" else runtime["last_commit"]
    drift = last_commit is not None and last_commit["native_fp"] != native_fp
    action, reason = _startup_action(
        runtime, legacy_apply_open, desired_mode, native, native_fp
    )
    if not line_validated and action in ("legacy_restore", "rollback_apply", "apply"):
        return {
            "action": "hold",
            "reason": "line_unvalidated",
            "drift": drift,
            "blocked_action": action,
        }
    return {"action": action, "reason": reason, "drift": drift, "blocked_action": None}


def _startup_action(
    runtime: RuntimeData | Literal["missing"],
    legacy_apply_open: bool,
    desired_mode: Mode,
    native: NativeView,
    native_fp: str,
) -> tuple[Action, Reason]:
    journal = None if runtime == "missing" else runtime["journal"]
    if legacy_apply_open:
        if runtime == "missing":
            return "legacy_restore", "legacy_apply_open"
        if journal is None or journal["origin"] != "legacy":
            return "hold", "legacy_after_runtime"

    if journal is not None:
        target = journal["target"]
        if journal["kind"] == "restore":
            if _restore_matches(restore_remaining_targets(journal), native):
                return "commit", "restore_complete"
            return "continue_restore", "restore_unfinished"
        if journal["phase"] == "verify" and native_fp == fingerprint(
            target["groups"], target["bindings"]
        ):
            return "commit", "apply_complete"
        return "rollback_apply", "apply_unfinished"

    if desired_mode in ("monitor", "off") and native["enforce_live"]:
        return "legacy_live", "mode_mismatch"
    if desired_mode == "enforce":
        return "apply", "enforce_desired"
    return "none", "idle"


def restore_remaining_targets(journal: Journal) -> dict[str, list[str]]:
    """Return restore targets that still constrain native detached accounts."""
    done = set(journal.get("restore_done", ()))
    return {
        user_id: groups
        for user_id, groups in journal["target"]["bindings"].items()
        if user_id not in done
    }


def _restore_matches(target: Mapping[str, Sequence[str]], native: NativeView) -> bool:
    bindings = native["bindings"]
    if any(
        group_id.startswith(_PREFIX)
        for groups in bindings.values()
        for group_id in groups
    ):
        return False
    return all(
        user_id not in native["existing_user_ids"]
        or (user_id in bindings and set(bindings[user_id]) == set(group_ids))
        for user_id, group_ids in target.items()
    )


def _validate_journal(value: object) -> Journal:
    document = _object(value, "journal")
    fields = _fields(
        {key: item for key, item in document.items() if key != "restore_done"},
        {
            "id",
            "kind",
            "origin",
            "phase",
            "requested_mode",
            "was_live",
            "before",
            "target",
            "admin_revoked",
        },
        "journal",
    )
    kind: Literal["apply", "restore"] = _choice(
        fields["kind"], ("apply", "restore"), "journal.kind"
    )
    origin: Literal["own", "legacy"] = _choice(
        fields["origin"], ("own", "legacy"), "journal.origin"
    )
    phase: Literal["open", "verify"] = _choice(
        fields["phase"], ("open", "verify"), "journal.phase"
    )
    mode: Mode = _choice(
        fields["requested_mode"],
        ("off", "monitor", "enforce"),
        "journal.requested_mode",
    )
    was_live = fields["was_live"]
    if not isinstance(was_live, bool):
        raise TesseraStateError("journal.was_live must be boolean")
    before = _validate_snapshot(fields["before"], "before")
    target = _validate_snapshot(fields["target"], "target")
    revoked = _id_list(fields["admin_revoked"], "journal.admin_revoked")
    if kind == "apply":
        if origin != "own" or mode != "enforce":
            raise TesseraStateError("apply requires own origin and enforce mode")
    elif target["groups"] or revoked or (origin == "own" and mode == "enforce"):
        raise TesseraStateError("invalid restore journal combination")
    journal: Journal = {
        "id": _id(fields["id"], "journal.id"),
        "kind": kind,
        "origin": origin,
        "phase": phase,
        "requested_mode": mode,
        "was_live": was_live,
        "before": before,
        "target": target,
        "admin_revoked": revoked,
    }
    if "restore_done" in document:
        done = _id_list(document["restore_done"], "journal.restore_done")
        if kind != "restore" or any(
            "system-admin" not in before["bindings"].get(user_id, ())
            or user_id not in target["bindings"]
            or "system-admin" in target["bindings"][user_id]
            for user_id in done
        ):
            raise TesseraStateError("invalid restore progress")
        journal["restore_done"] = done
    return journal


def _validate_snapshot(value: object, field: Literal["before", "target"]) -> Snapshot:
    fields = _fields(value, {"groups", "bindings"}, field)
    groups_field = f"{field}.groups"
    groups: dict[str, JsonObject] = {}
    for group_id, raw_policy in _object(fields["groups"], groups_field).items():
        if not group_id.startswith(_PREFIX):
            raise TesseraStateError(f"{groups_field} requires Tessera groups")
        try:
            policy = _json_object(raw_policy, groups_field)
        except RecursionError:
            raise TesseraStateError(
                f"{groups_field} contains an invalid policy"
            ) from None
        if field == "target":
            _validate_target_policy(policy)
        groups[group_id] = policy

    bindings_field = f"{field}.bindings"
    bindings = {
        _id(user_id, bindings_field): _id_list(group_ids, bindings_field)
        for user_id, group_ids in _object(fields["bindings"], bindings_field).items()
    }
    return {"groups": groups, "bindings": bindings}


def _validate_target_policy(policy: JsonObject) -> None:
    entities = _fields(policy, {"entities"}, "target policy")["entities"]
    entity_ids = _fields(entities, {"entity_ids"}, "target policy entities")[
        "entity_ids"
    ]
    for entity_id, permissions in _object(
        entity_ids, "target policy entity_ids"
    ).items():
        _id(entity_id, "target policy entity_ids")
        leaf = _object(permissions, "target policy permissions")
        # Only explicit true: HA's merge_policies asserts on a false leaf, which
        # would break every permission check for the users holding the group.
        if not leaf.keys() <= {"read", "control"} or not all(
            item is True for item in leaf.values()
        ):
            raise TesseraStateError(
                "target policy allows only true read or control permissions"
            )


def _validate_commit(value: object) -> LastCommit:
    fields = _fields(value, {"id", "native_fp", "at", "ha_version"}, "last_commit")
    return {
        "id": _id(fields["id"], "last_commit.id"),
        "native_fp": _pattern(fields["native_fp"], _HEX, "last_commit.native_fp"),
        "at": _utc_timestamp(fields["at"], "last_commit.at"),
        "ha_version": _id(fields["ha_version"], "last_commit.ha_version"),
    }


def _validate_failed(value: object) -> Failed:
    fields = _fields(value, {"target_fp", "count", "next_retry", "reason"}, "failed")
    count = fields["count"]
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise TesseraStateError("failed.count must be a positive integer")
    return {
        "target_fp": _pattern(fields["target_fp"], _HEX, "failed.target_fp"),
        "count": count,
        "next_retry": _utc_timestamp(fields["next_retry"], "failed.next_retry"),
        "reason": _pattern(fields["reason"], _REASON, "failed.reason"),
    }


def _utc_timestamp(value: object, field: str) -> str:
    if isinstance(value, str) and "T" in value and _UTC_SUFFIX.search(value):
        try:
            datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            return value
    raise TesseraStateError(f"{field} must be an ISO-8601 UTC timestamp")


def _pattern(value: object, pattern: re.Pattern[str], field: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise TesseraStateError(f"invalid {field}")
    return value


def _choice[Choice: str](
    value: object, choices: tuple[Choice, ...], field: str
) -> Choice:
    if isinstance(value, str):
        for choice in choices:
            if value == choice:
                return choice
    raise TesseraStateError(f"invalid {field}")


def _id_list(value: object, field: str) -> list[str]:
    if not isinstance(value, list):
        raise TesseraStateError(f"{field} must be a list of IDs")
    ids = [_id(item, field) for item in value]
    if len(set(ids)) != len(ids):
        raise TesseraStateError(f"{field} contains duplicate IDs")
    return sorted(ids)


def _id(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise TesseraStateError(f"{field} requires a non-empty ID")
    return _utf8(value, field)


def _fields(value: object, keys: set[str], field: str) -> dict[str, object]:
    fields = _object(value, field)
    if fields.keys() != keys:
        raise TesseraStateError(f"unexpected {field} keys")
    return fields


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TesseraStateError(f"{field} must be a JSON object")
    for key in value:
        if not isinstance(key, str):
            raise TesseraStateError(f"{field} requires string keys")
        _utf8(key, field)
    return cast(dict[str, object], value)


def _json_object(value: object, field: str) -> JsonObject:
    return {
        key: _json_value(item, field) for key, item in _object(value, field).items()
    }


def _json_value(value: object, field: str) -> JsonValue:
    if isinstance(value, dict):
        return _json_object(value, field)
    if isinstance(value, list):
        return [_json_value(item, field) for item in value]
    if isinstance(value, str):
        return _utf8(value, field)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise TesseraStateError(f"{field} requires JSON values")


def _utf8(value: str, field: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise TesseraStateError(f"{field} requires UTF-8 text") from None
    return value
