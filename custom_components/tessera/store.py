"""Async storage adapter for Tessera's phase-1 data."""

from __future__ import annotations

import asyncio
import json
import weakref
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONFIG_STORAGE_KEY,
    DOMAIN,
    POLICY_STORAGE_KEY,
    RUNTIME_STORAGE_KEY,
    STATE_STORAGE_KEY,
    STORAGE_VERSION,
)
from .runtime_state import RuntimeData, validate_runtime_data
from .schema import (
    TesseraConfigData,
    TesseraPolicyData,
    TesseraSchemaError,
    default_config_data,
    default_policy_data,
    validate_config_data,
    validate_policy_data,
)
from .state import (
    TesseraStateData,
    TesseraStateError,
    default_state_data,
    snapshot_to_state_data,
    validate_state_data,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .auth_adapter import AuthRecoverySnapshot


REPAIR_STORAGE_REPLACED = "storage_replaced"


class StoredModelSchemaError(TesseraSchemaError):
    """A stored model failed validation after a successful read."""

    def __init__(self, error: TesseraSchemaError, key: str, data: object) -> None:
        """Keep the rejected payload for an explicit import."""
        super().__init__(str(error))
        self.key = key
        self.data = data


class ModeConfigUnreadable(Exception):
    """The config could not be read before persisting a restore mode."""


class PolicyMissing(HomeAssistantError):
    """The committed policy needs explicit replacement before it can be edited."""

    def __init__(self) -> None:
        """Report the same reason on every mutation surface."""
        super().__init__(
            "policy_missing",
            translation_domain=DOMAIN,
            translation_key="policy_missing",
        )


class ConfigSaveFailed(HomeAssistantError):
    """The saved configuration could not be confirmed independently."""

    def __init__(self) -> None:
        """Report a fixed, translatable error."""
        super().__init__(
            "config_save_failed",
            translation_domain=DOMAIN,
            translation_key="config_save_failed",
        )


def _unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def read_storage_payload(path: Path, key: str, version: int) -> object:
    """Read the exact on-disk HA envelope without caching or recovery."""
    envelope = json.loads(path.read_bytes(), object_pairs_hook=_unique_keys)
    if (
        not isinstance(envelope, dict)
        or envelope.keys()
        not in (
            {"version", "minor_version", "key", "data"},
            {"version", "key", "data"},
        )
        or type(envelope["version"]) is not int
        or envelope["version"] != version
        or type(envelope.get("minor_version", 1)) is not int
        or envelope.get("minor_version", 1) != 1
        or envelope["key"] != key
    ):
        raise ValueError("invalid storage envelope")
    return envelope["data"]


class StoreLike(Protocol):
    """Small subset of Home Assistant's storage helper used by Tessera."""

    async def async_load(self) -> dict[str, Any] | None:
        """Load a payload from storage."""
        ...

    async def async_save(self, data: dict[str, Any]) -> None:
        """Persist a payload to storage."""
        ...


StoreFactory = Callable[[Any, int, str], StoreLike]


# One process-wide mutation lock per Home Assistant instance. Every TOP-LEVEL
# store mutation (admin services, matrix websocket, options flow) acquires it so
# its ``load -> mutate -> save (-> compile)`` sequence runs atomically; concurrent
# edits would otherwise each reload the same base and last-write-wins (lost
# update — observed: 8 concurrent matrix set_grant calls persisted only 1).
#
# NON-REENTRANT (``asyncio.Lock``): the compile / enforce / fail-safe path runs
# INSIDE the held lock and MUST use the raw ``async_load_*``/``async_save_*``
# methods and NEVER re-acquire this lock. Acquire ONLY at the top-level
# mutation entry points, never inside compile/apply/fail-safe/restore.
_MUTATION_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def mutation_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Return the process-wide Tessera store-mutation lock for ``hass``."""
    lock = _MUTATION_LOCKS.get(hass)
    if lock is None:
        lock = asyncio.Lock()
        _MUTATION_LOCKS[hass] = lock
    return lock


class TesseraStore:
    """Load and save Tessera's config and policy stores via HA storage."""

    def __init__(
        self, hass: HomeAssistant, store_factory: StoreFactory | None = None
    ) -> None:
        """Initialize the Tessera storage adapter.

        Args:
            hass: Home Assistant instance passed to the HA storage helper.
            store_factory: Optional factory used by tests to avoid importing HA.
        """
        factory = store_factory or _homeassistant_store_factory
        self._hass = hass
        self._factory = factory
        self._config_store = factory(hass, STORAGE_VERSION, CONFIG_STORAGE_KEY)
        self._policy_store = factory(hass, STORAGE_VERSION, POLICY_STORAGE_KEY)
        self._state_store = factory(hass, STORAGE_VERSION, STATE_STORAGE_KEY)
        self._state_lock = asyncio.Lock()

    async def async_load_runtime(
        self, *, strict_policy_read: bool = False
    ) -> RuntimeData | Literal["missing", "invalid"]:
        """Read the runtime and optionally propagate policy marker read failures."""
        try:
            store = self._factory(self._hass, STORAGE_VERSION, RUNTIME_STORAGE_KEY)
            data = await store.async_load()
            if data is not None:
                return validate_runtime_data(data)
        except Exception:
            return "invalid"
        try:
            policy = await self.async_load_policy()
        except TesseraSchemaError:
            return "invalid"
        except Exception:
            if strict_policy_read:
                raise
            return "invalid"
        return "invalid" if policy["staging"].get("runtime_seen") is True else "missing"

    async def async_save_runtime_confirmed(
        self, data: RuntimeData, *, mark_seen: bool = True
    ) -> bool:
        """Save validated runtime data and confirm it with an independent load."""
        payload = validate_runtime_data(data)
        if getattr(self._hass, "is_stopping", False):
            return False
        expected = json.dumps(payload, sort_keys=True)
        store = self._factory(self._hass, STORAGE_VERSION, RUNTIME_STORAGE_KEY)
        await store.async_save(cast(dict[str, Any], payload))
        loaded = await self.async_load_runtime()
        if (
            not isinstance(loaded, dict)
            or json.dumps(loaded, sort_keys=True) != expected
        ):
            return False
        return not mark_seen or await self.async_confirm_runtime_seen()

    async def async_confirm_runtime_seen(self) -> bool:
        """Persist the marker for a runtime that has been read from disk."""
        reader = self._factory(self._hass, STORAGE_VERSION, POLICY_STORAGE_KEY)
        loaded = await reader.async_load()
        policy = validate_policy_data(
            default_policy_data() if loaded is None else loaded
        )
        if policy["staging"].get("runtime_seen") is True:
            return True
        policy["staging"]["runtime_seen"] = True
        await self.async_save_policy(policy)
        reader = self._factory(self._hass, STORAGE_VERSION, POLICY_STORAGE_KEY)
        loaded = await reader.async_load()
        return loaded is not None and validate_policy_data(loaded) == policy

    async def async_load_config(self) -> TesseraConfigData:
        """Load Tessera configuration, returning defaults when absent.

        Returns:
            A schema-valid configuration payload.
        """
        data = await self._config_store.async_load()
        if data is None:
            return default_config_data()
        try:
            return validate_config_data(data)
        except TesseraSchemaError as err:
            raise StoredModelSchemaError(err, CONFIG_STORAGE_KEY, data) from err

    async def async_save_config(self, data: TesseraConfigData) -> None:
        """Validate and save Tessera configuration.

        Args:
            data: Configuration payload to persist.
        """
        await self._config_store.async_save(
            cast(dict[str, Any], validate_config_data(data))
        )

    async def async_save_config_confirmed(self, data: TesseraConfigData) -> bool:
        """Write validated config and confirm its contents through a fresh read."""
        expected = validate_config_data(data)
        if getattr(self._hass, "is_stopping", False):
            return False
        try:
            await self.async_save_config(expected)
            reader = self._factory(self._hass, STORAGE_VERSION, CONFIG_STORAGE_KEY)
            loaded: object
            if (path := getattr(reader, "path", None)) is None:
                loaded = await reader.async_load()
            else:
                loaded = await self._hass.async_add_executor_job(
                    read_storage_payload,
                    Path(path),
                    CONFIG_STORAGE_KEY,
                    STORAGE_VERSION,
                )
            return loaded is not None and validate_config_data(loaded) == expected
        except (HomeAssistantError, OSError, ValueError, RuntimeError):
            return False

    async def _read_quarantined(self, reader: StoreLike) -> dict[str, Any] | None:
        path = getattr(reader, "path", None)
        if path is None:
            return None

        def read_original() -> dict[str, str] | None:
            original = Path(path)
            if original.exists():
                return None
            backups = sorted(original.parent.glob(f"{original.name}.corrupt.*"))
            return {"raw": backups[-1].read_bytes().hex()} if backups else None

        return await self._hass.async_add_executor_job(read_original)

    async def _save_corrupt(self, key: str, data: object) -> bool:
        payload = data if isinstance(data, dict) else {"data": data}
        backup_key = f"{key}.corrupt"
        backup = self._factory(self._hass, STORAGE_VERSION, backup_key)
        if await backup.async_load() != payload:
            await backup.async_save(payload)
        return (
            await self._factory(self._hass, STORAGE_VERSION, backup_key).async_load()
            == payload
        )

    async def async_backup_invalid_model(self, error: StoredModelSchemaError) -> None:
        """Confirm the backup of a schema-invalid payload before import."""
        if not await self._save_corrupt(error.key, error.data):
            raise HomeAssistantError("Tessera could not confirm the model backup")

    async def _preserve_corrupt_policy(self) -> None:
        reader = self._factory(self._hass, STORAGE_VERSION, POLICY_STORAGE_KEY)
        loaded = await reader.async_load()
        try:
            if loaded is not None:
                validate_policy_data(loaded)
                return
        except TesseraSchemaError:
            pass
        backup = loaded if loaded is not None else await self._read_quarantined(reader)
        if backup is not None:
            await self._save_corrupt(POLICY_STORAGE_KEY, backup)

    async def _read_mode_config(self) -> tuple[StoreLike, dict[str, Any] | None]:
        reader = self._factory(self._hass, STORAGE_VERSION, CONFIG_STORAGE_KEY)
        try:
            return reader, await reader.async_load()
        except Exception as err:
            raise ModeConfigUnreadable from err

    async def async_set_mode_confirmed(self, mode: str) -> bool:
        """Persist the mode, backing up confirmed corruption during restore."""
        if getattr(self._hass, "is_stopping", False):
            return False
        reader, loaded = await self._read_mode_config()
        config = default_config_data()
        invalid = False
        if loaded is not None:
            try:
                config = validate_config_data(loaded)
            except TesseraSchemaError:
                if mode == "enforce":
                    raise
                invalid = True
        backup: object = None
        if mode != "enforce" and (invalid or loaded is None):
            reader, loaded = await self._read_mode_config()
            if loaded is None:
                backup = await self._read_quarantined(reader)
                if invalid and backup is None:
                    return False
            else:
                try:
                    config = validate_config_data(loaded)
                except TesseraSchemaError:
                    if not invalid:
                        return False
                    backup = loaded
            if backup is not None and not await self._save_corrupt(
                CONFIG_STORAGE_KEY, backup
            ):
                return False
        if mode != "enforce":
            # The policy is never overwritten by recovery. A failed backup
            # must not prevent restoring native bindings.
            try:
                await self._preserve_corrupt_policy()
            except Exception:
                pass
        if backup is None and loaded is not None and config["mode"] == mode:
            return True
        config["mode"] = mode
        await self.async_save_config(config)
        reader = self._factory(self._hass, STORAGE_VERSION, CONFIG_STORAGE_KEY)
        loaded = await reader.async_load()
        confirmed = (
            loaded is not None
            and not getattr(self._hass, "is_stopping", False)
            and validate_config_data(loaded) == config
        )
        if confirmed and backup is not None:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                REPAIR_STORAGE_REPLACED,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=REPAIR_STORAGE_REPLACED,
                translation_placeholders={"backup": f"{CONFIG_STORAGE_KEY}.corrupt"},
            )
        return confirmed

    async def async_load_policy(self) -> TesseraPolicyData:
        """Load Tessera policy, returning defaults when absent.

        Returns:
            A schema-valid policy payload.
        """
        data = await self.async_load_policy_if_present()
        return default_policy_data() if data is None else data

    async def async_load_policy_if_present(self) -> TesseraPolicyData | None:
        """Read stored policy without masking an absent or unreadable file."""
        data = await self._policy_store.async_load()
        if data is None:
            return None
        try:
            return validate_policy_data(data)
        except TesseraSchemaError as err:
            raise StoredModelSchemaError(err, POLICY_STORAGE_KEY, data) from err

    async def async_save_policy(self, data: TesseraPolicyData) -> None:
        """Validate and save Tessera policy.

        Args:
            data: Policy payload to persist.
        """
        await self._policy_store.async_save(
            cast(dict[str, Any], validate_policy_data(data))
        )

    async def async_load_state(self) -> TesseraStateData:
        """Load secret-free recovery state, returning defaults when absent."""
        data = await self._state_store.async_load()
        return validate_state_data(
            cast(dict[str, Any], default_state_data()) if data is None else data
        )

    async def async_save_state(self, data: TesseraStateData) -> None:
        """Validate and save secret-free recovery state."""
        await self._state_store.async_save(
            cast(dict[str, Any], validate_state_data(cast(dict[str, Any], data)))
        )

    async def async_set_pre_install_snapshot(
        self, snapshot: AuthRecoverySnapshot
    ) -> TesseraStateData:
        """Persist the immutable pre-install snapshot exactly once."""
        async with self._state_lock:
            state = await self.async_load_state()
            if state["pre_install_snapshot"] is not None:
                raise TesseraStateError("pre_install_snapshot is immutable")
            state["pre_install_snapshot"] = snapshot_to_state_data(snapshot)
            await self.async_save_state(state)
            return state

    async def async_mark_apply_in_progress(
        self, snapshot: AuthRecoverySnapshot
    ) -> TesseraStateData:
        """Open the two-phase apply journal, setting the snapshot if absent."""
        async with self._state_lock:
            state = await self.async_load_state()
            if state["pre_install_snapshot"] is None:
                state["pre_install_snapshot"] = snapshot_to_state_data(snapshot)
            state["apply_in_progress"] = True
            await self.async_save_state(state)
            return state

    async def async_extend_pre_install_snapshot(
        self, additions: AuthRecoverySnapshot
    ) -> TesseraStateData:
        """Add users the snapshot does not know yet; never touch existing ones.

        Captured entries stay immutable — this only covers users created after
        the snapshot was taken, before Tessera binds them for the first time.
        """
        async with self._state_lock:
            state = await self.async_load_state()
            current = state["pre_install_snapshot"]
            if current is None:
                raise TesseraStateError("no pre_install_snapshot to extend")
            known = {user["user_id"] for user in current["users"]}
            merged = snapshot_to_state_data(additions)
            current["users"].extend(
                user for user in merged["users"] if user["user_id"] not in known
            )
            await self.async_save_state(state)
            return state

    async def async_clear_pre_install_snapshot(self) -> TesseraStateData:
        """Drop the snapshot once it has been restored.

        A snapshot is only valid for the enforce cycle it was taken for. Kept
        across cycles it re-applies stale memberships on the next restore —
        e.g. ``system-admin`` for a user an admin demoted in between. The next
        enforce takes a fresh one. Refused while the apply journal is open,
        because crash recovery still needs it then.
        """
        async with self._state_lock:
            state = await self.async_load_state()
            if state["apply_in_progress"]:
                raise TesseraStateError(
                    "pre_install_snapshot is needed while apply_in_progress"
                )
            state["pre_install_snapshot"] = None
            await self.async_save_state(state)
            return state

    async def async_clear_apply_in_progress(self) -> TesseraStateData:
        """Clear the two-phase apply journal after a successful apply."""
        async with self._state_lock:
            state = await self.async_load_state()
            state["apply_in_progress"] = False
            await self.async_save_state(state)
            return state

    async def async_clear_recovery_state_confirmed(self) -> bool:
        """Clear both recovery fields and confirm them with a fresh disk load."""
        return await self.async_save_state_confirmed(default_state_data())

    async def async_save_state_confirmed(self, data: TesseraStateData) -> bool:
        """Save recovery state and confirm the exact contents from disk."""
        async with self._state_lock:
            if getattr(self._hass, "is_stopping", False):
                return False
            if await self._state_matches_disk(data):
                return True
            # HA 2027.1 raises write errors that older lines only log.
            with suppress(HomeAssistantError):
                await self.async_save_state(data)
            return await self._state_matches_disk(data)

    async def _state_matches_disk(self, data: TesseraStateData) -> bool:
        reader = self._factory(self._hass, STORAGE_VERSION, STATE_STORAGE_KEY)
        try:
            loaded = await reader.async_load()
            if loaded is None or getattr(self._hass, "is_stopping", False):
                return False
            return validate_state_data(loaded) == data
        except Exception:
            return False


async def async_policy_missing(
    store: TesseraStore,
    runtime: RuntimeData | Literal["missing", "invalid"] | None = None,
) -> bool:
    """Detect a missing or invalid policy after a committed native apply."""
    if runtime is None:
        runtime = await store.async_load_runtime()
    if not isinstance(runtime, dict) or runtime["last_commit"] is None:
        return False
    try:
        return await store.async_load_policy_if_present() is None
    except TesseraSchemaError:
        return True


async def async_load_editable_policy(store: TesseraStore) -> TesseraPolicyData:
    """Load a policy for editing only if a committed model has not gone missing."""
    if await async_policy_missing(store):
        raise PolicyMissing
    return await store.async_load_policy()


def _homeassistant_store_factory(
    hass: HomeAssistant, version: int, key: str
) -> StoreLike:
    """Create a Home Assistant storage helper lazily.

    Args:
        hass: Home Assistant instance.
        version: Storage schema version.
        key: Storage key under ``.storage``.

    Returns:
        A Home Assistant ``Store`` instance.
    """
    from homeassistant.helpers.storage import Store

    return cast(
        StoreLike,
        Store(hass, version, key, atomic_writes=True),
    )
