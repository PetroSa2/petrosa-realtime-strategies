"""
Strategy Configuration Manager.

Manages runtime configuration for trading strategies with:
- MongoDB persistence
- Configuration inheritance (global + per-symbol overrides)
- TTL-based caching for performance
- Full audit trail
- Automatic default persistence
- Environment variable fallback for backward compatibility
"""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import constants
from strategies.db.mongodb_client import MongoDBClient
from strategies.market_logic.defaults import (
    get_strategy_defaults,
    get_strategy_metadata,
    list_all_strategies,
    validate_parameters,
)
from strategies.models.strategy_config import StrategyConfig, StrategyConfigAudit
from strategies.services.data_manager_client import ConfigConflictError
from strategies.utils.metrics import initialize_metrics

logger = logging.getLogger(__name__)

# How often the settings used by the message path are read again in the background, and how
# soon after a failed read (#306).
RUNTIME_REFRESH_SECONDS = 60.0
RUNTIME_RETRY_SECONDS = 5.0
RUNTIME_FAILURE_LOG_SECONDS = 60.0
# Settings older than this are not used: the strategy sends no signals until a read succeeds.
RUNTIME_MAX_AGE_SECONDS = 900.0
# How long start-up waits for the first read. Strategies without settings stay silent.
RUNTIME_STARTUP_SECONDS = 30.0

AUDIT_FAILED_MSG = "Configuration changed but audit record could not be written"
NOT_SWITCHED_ON_MSG = (
    "Settings saved, but the strategy was not switched on: a pause came first"
)
ON_NOT_CONFIRMED_MSG = (
    "Settings saved, but it is not confirmed that the strategy is switched on"
)
STATE_NOT_READ_MSG = "Nothing saved: the state of the strategy could not be read"
PAUSE_SAVED_MSG = "The pause itself is saved: the strategy is switched off"


class StrategyConfigManager:
    """
    Strategy configuration manager with MongoDB persistence and caching.

    Configuration Resolution Priority:
    1. Cache (if not expired)
    2. MongoDB symbol-specific config
    3. MongoDB global config
    4. Environment variables (backward compatibility)
    5. Hardcoded defaults
    """

    def __init__(
        self,
        mongodb_client: MongoDBClient | None = None,
        cache_ttl_seconds: int = 60,
    ):
        """
        Initialize configuration manager.

        Args:
            mongodb_client: MongoDB client (will create if None)
            cache_ttl_seconds: Cache TTL in seconds (default: 60)
        """
        self.mongodb_client = mongodb_client
        self.cache_ttl_seconds = cache_ttl_seconds

        # Cache: key = f"{strategy_id}:{symbol or 'global'}", value = (config, timestamp)
        self._cache: dict[str, tuple[dict[str, Any], float]] = {}
        self._lifecycle_cache: dict[str, tuple[dict[str, Any] | None, float]] = {}
        self._lifecycle_cache_lock = asyncio.Lock()

        # Last settings read per strategy, served to the message path without waiting on
        # data-manager. Times are time.monotonic().
        self._runtime: dict[str, dict[str, Any]] = {}
        self._runtime_read_at: dict[str, float] = {}
        self._runtime_next_read: dict[str, float] = {}
        self._runtime_next_log: dict[str, float] = {}
        self._runtime_next_blocked_log: dict[str, float] = {}
        self._runtime_tasks: dict[str, asyncio.Task[None]] = {}
        self._runtime_changes: dict[str, int] = {}

        # Background tasks
        self._cache_refresh_task: asyncio.Task | None = None
        self._running = False
        self.resume_cooldown_seconds = 60

    async def _ensure_store_connected(self) -> bool:
        if not self.mongodb_client:
            return False
        if self.mongodb_client.is_connected:
            return True
        return await self.mongodb_client.ensure_connected()

    async def start(self) -> None:
        """Start the configuration manager and background tasks."""
        # Initialize database connections
        if self.mongodb_client:
            if await self.mongodb_client.ensure_connected():
                logger.info("Configuration manager data-manager connection established")
        else:
            logger.warning(
                "Configuration manager running without MongoDB (env vars + defaults only)"
            )

        # Start cache refresh task
        self._running = True
        self._cache_refresh_task = asyncio.create_task(self._cache_refresh_loop())

        logger.info(
            f"Configuration manager started (cache_ttl={self.cache_ttl_seconds}s)"
        )

    async def stop(self) -> None:
        """Stop the configuration manager and clean up."""
        self._running = False

        if self._cache_refresh_task:
            self._cache_refresh_task.cancel()
            try:
                await self._cache_refresh_task
            except asyncio.CancelledError:
                pass

        runtime_tasks = list(self._runtime_tasks.values())
        for task in runtime_tasks:
            task.cancel()
        await asyncio.gather(*runtime_tasks, return_exceptions=True)

        if self.mongodb_client:
            await self.mongodb_client.disconnect()

        logger.info("Configuration manager stopped")

    async def _cache_refresh_loop(self) -> None:
        """Background task to refresh cache periodically."""
        while self._running:
            try:
                await asyncio.sleep(self.cache_ttl_seconds)
                await self._ensure_store_connected()
                # Clear expired cache entries
                current_time = time.time()
                expired_keys = [
                    key
                    for key, (_, timestamp) in self._cache.items()
                    if current_time - timestamp > self.cache_ttl_seconds
                ]
                for key in expired_keys:
                    del self._cache[key]
                expired_lifecycle_keys = [
                    key
                    for key, (_, timestamp) in self._lifecycle_cache.items()
                    if current_time - timestamp > self.cache_ttl_seconds
                ]
                for key in expired_lifecycle_keys:
                    del self._lifecycle_cache[key]

                if expired_keys or expired_lifecycle_keys:
                    logger.debug(
                        "Cleared expired configuration cache entries: %s config, %s lifecycle",
                        len(expired_keys),
                        len(expired_lifecycle_keys),
                    )
            except Exception as e:
                logger.error(f"Cache refresh loop error: {e}")
                await asyncio.sleep(10)

    def _make_cache_key(self, strategy_id: str, symbol: str | None) -> str:
        """Generate cache key for config lookup."""
        symbol_part = symbol or "global"
        return f"{strategy_id}:{symbol_part}"

    def _get_from_cache(self, cache_key: str) -> dict[str, Any | None]:
        """Get configuration from cache if not expired."""
        if cache_key in self._cache:
            config, timestamp = self._cache[cache_key]
            if time.time() - timestamp < self.cache_ttl_seconds:
                return config.copy()
        return None

    def _set_cache(self, cache_key: str, config: dict[str, Any]) -> None:
        """Store configuration in cache with current timestamp."""
        self._cache[cache_key] = (config.copy(), time.time())

    def _set_lifecycle_cache(
        self, strategy_id: str, lifecycle: dict[str, Any] | None
    ) -> None:
        if (
            strategy_id not in self._lifecycle_cache
            and len(self._lifecycle_cache) >= 1024
        ):
            oldest = min(
                self._lifecycle_cache,
                key=lambda key: self._lifecycle_cache[key][1],
            )
            del self._lifecycle_cache[oldest]
        self._lifecycle_cache[strategy_id] = (lifecycle, time.time())

    async def get_config(
        self, strategy_id: str, symbol: str | None = None
    ) -> dict[str, Any]:
        """
        Get configuration for a strategy.

        Implements priority resolution:
        1. Check cache
        2. MongoDB symbol-specific (if symbol provided)
        3. MongoDB global
        4. Environment variables (backward compatibility)
        5. Hardcoded defaults

        Args:
            strategy_id: Strategy identifier
            symbol: Optional trading symbol for symbol-specific config

        Returns:
            Dictionary containing:
                - parameters: Dict of parameter values
                - version: Config version
                - source: Where config came from
                - is_override: Whether this is a symbol-specific override
        """
        start_time = time.time()

        await self._ensure_store_connected()
        lifecycle = await self.get_lifecycle_state(strategy_id)

        # Check cache first
        cache_key = self._make_cache_key(strategy_id, symbol)
        cached = self._get_from_cache(cache_key)
        if cached:
            cached["cache_hit"] = True
            cached["load_time_ms"] = (time.time() - start_time) * 1000
            return self._apply_lifecycle(cached, lifecycle)

        # Try MongoDB symbol-specific
        if symbol and await self._ensure_store_connected():
            config_doc = await self.mongodb_client.get_symbol_config(
                strategy_id, symbol
            )
            if config_doc:
                result = self._doc_to_config_result(config_doc, "mongodb", True)
                self._set_cache(cache_key, result)
                result["cache_hit"] = False
                result["load_time_ms"] = (time.time() - start_time) * 1000
                return self._apply_lifecycle(result, lifecycle)

        # Try MongoDB global
        if await self._ensure_store_connected():
            config_doc = await self.mongodb_client.get_global_config(strategy_id)
            if config_doc:
                result = self._doc_to_config_result(config_doc, "mongodb", False)
                self._set_cache(cache_key, result)
                result["cache_hit"] = False
                result["load_time_ms"] = (time.time() - start_time) * 1000
                return self._apply_lifecycle(result, lifecycle)

        result = self._config_without_document(strategy_id)
        self._set_cache(cache_key, result)
        result["cache_hit"] = False
        result["load_time_ms"] = (time.time() - start_time) * 1000
        return self._apply_lifecycle(result, lifecycle)

    def _config_without_document(self, strategy_id: str) -> dict[str, Any]:
        """Environment variables (backward compatibility), else the hardcoded defaults."""
        env_params = self._get_from_environment(strategy_id)
        return {
            "parameters": env_params or dict(get_strategy_defaults(strategy_id)),
            "version": 0,
            "source": "environment" if env_params else "default",
            "is_override": False,
            "created_at": None,
            "updated_at": None,
        }

    async def get_runtime_config(self, strategy_id: str) -> dict[str, Any] | None:
        """Settings for the message path: the last ones read, refreshed in the background.

        Never waits: ``get_config`` can take minutes on a slow data-manager, and awaiting it
        for each message filled the queue until messages were dropped (#306).

        A failed refresh keeps the last settings, up to ``RUNTIME_MAX_AGE_SECONDS``. None
        means they are older than that or were never read. The strategy may be disabled by
        now, so the caller must not run it.
        """
        now = time.monotonic()
        if now >= self._runtime_next_read.get(strategy_id, float("-inf")):
            self._start_runtime_refresh(strategy_id)
        read_at = self._runtime_read_at.get(strategy_id)
        if read_at is not None and now - read_at <= RUNTIME_MAX_AGE_SECONDS:
            return self._runtime[strategy_id]
        initialize_metrics().record_strategy_blocked(strategy_id)
        self._log_blocked(strategy_id, now, read_at)
        return None

    def _log_blocked(self, strategy_id: str, now: float, read_at: float | None) -> None:
        """At most once a minute per strategy; the message path calls this per message."""
        if now < self._runtime_next_blocked_log.get(strategy_id, float("-inf")):
            return
        self._runtime_next_blocked_log[strategy_id] = now + RUNTIME_FAILURE_LOG_SECONDS
        if read_at is None:
            reason = "its settings were never read"
        else:
            reason = f"its settings are {now - read_at:.0f} s old"
        logger.error("Strategy %s is blocked, no signals: %s", strategy_id, reason)

    def _start_runtime_refresh(self, strategy_id: str) -> asyncio.Task[None]:
        task = self._runtime_tasks.get(strategy_id)
        if task is None or task.done():
            task = asyncio.create_task(self._refresh_runtime(strategy_id))
            self._runtime_tasks[strategy_id] = task
        return task

    async def _refresh_runtime(self, strategy_id: str) -> None:
        """Read the settings again until no change was saved while reading them."""
        try:
            while True:
                changes = self._runtime_changes.get(strategy_id, 0)
                started = time.monotonic()
                config = await self._read_runtime_config(strategy_id)
                if changes == self._runtime_changes.get(strategy_id, 0):
                    break
        except Exception as e:
            self._runtime_next_read[strategy_id] = (
                time.monotonic() + RUNTIME_RETRY_SECONDS
            )
            self._log_runtime_failure(strategy_id, e)
            return
        self._runtime[strategy_id] = config
        self._runtime_read_at[strategy_id] = started  # a slow read is already old
        self._runtime_next_read[strategy_id] = (
            time.monotonic() + RUNTIME_REFRESH_SECONDS
        )

    async def _read_runtime_config(self, strategy_id: str) -> dict[str, Any]:
        """Resolve the settings from data-manager, raising when they cannot be read.

        ``get_config`` answers defaults when a read fails, and defaults are enabled.
        """
        if self.mongodb_client is None:
            return await self.get_config(strategy_id)
        if not await self._ensure_store_connected():
            raise ConnectionError("data-manager is not available")
        lifecycle, document = await self.mongodb_client.read_strategy_settings(
            strategy_id
        )
        if lifecycle:
            lifecycle = await self._resume_expired_lifecycle(strategy_id, lifecycle)
        if document:
            config = self._doc_to_config_result(document, "mongodb", False)
        else:
            config = self._config_without_document(strategy_id)
        return self._apply_lifecycle(config, lifecycle)

    def _log_runtime_failure(self, strategy_id: str, error: Exception) -> None:
        """Log why the read failed, at most once a minute per strategy."""
        now = time.monotonic()
        if now < self._runtime_next_log.get(strategy_id, float("-inf")):
            return
        self._runtime_next_log[strategy_id] = now + RUNTIME_FAILURE_LOG_SECONDS
        read_at = self._runtime_read_at.get(strategy_id)
        if read_at is None:
            logger.error(
                "Settings of %s were never read; it sends no signals until they are: %s",
                strategy_id,
                error,
            )
        else:
            logger.error(
                "Settings refresh failed for %s; last read %.0f s ago: %s",
                strategy_id,
                now - read_at,
                error,
            )

    def _runtime_changed(self, strategy_id: str, enabled: bool | None = None) -> None:
        """A change was saved: re-read on the next message; a pause or resume applies at once."""
        self._runtime_changes[strategy_id] = (
            self._runtime_changes.get(strategy_id, 0) + 1
        )
        self._runtime_next_read.pop(strategy_id, None)
        known = self._runtime.get(strategy_id)
        if known and enabled is not None:
            parameters = {**(known.get("parameters") or {}), "enabled": enabled}
            self._runtime[strategy_id] = {**known, "parameters": parameters}

    @staticmethod
    def _apply_lifecycle(config: dict[str, Any], lifecycle: dict[str, Any] | None):
        """Expose lifecycle state through the deprecated enabled alias."""
        if lifecycle and lifecycle.get("state"):
            # A copy: these can be the shared defaults or a cached config.
            config["parameters"] = {
                **(config.get("parameters") or {}),
                "enabled": lifecycle["state"] == "running",
            }
        return config

    @staticmethod
    def _as_utc_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                return datetime.fromtimestamp(value, UTC)
            except (OverflowError, OSError, ValueError):
                return None
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return (
                parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
            )
        return None

    @classmethod
    def _same_pause_version(cls, first: dict[str, Any], second: dict[str, Any]) -> bool:
        return (
            first.get("state") == second.get("state") == "paused"
            and cls._as_utc_datetime(first.get("changed_at"))
            == cls._as_utc_datetime(second.get("changed_at"))
            and cls._as_utc_datetime(first.get("expires_at"))
            == cls._as_utc_datetime(second.get("expires_at"))
        )

    async def _resume_expired_lifecycle(
        self, strategy_id: str, lifecycle: dict[str, Any]
    ) -> dict[str, Any]:
        expires_at = self._as_utc_datetime(lifecycle.get("expires_at"))
        if lifecycle.get("state") != "paused" or expires_at is None:
            return lifecycle
        if expires_at > datetime.now(UTC):
            return lifecycle

        logger.error(
            "LIFECYCLE_PAUSE_EXPIRED strategy_id=%s expires_at=%s",
            strategy_id,
            expires_at.isoformat(),
        )
        try:
            latest = await self.mongodb_client.get_lifecycle_state(strategy_id)
        except Exception as exc:
            logger.error(
                "LIFECYCLE_PAUSE_EXPIRY_CHECK_FAILED strategy_id=%s error=%s",
                strategy_id,
                exc,
            )
            latest = None
        if isinstance(latest, dict) and not self._same_pause_version(lifecycle, latest):
            self._set_lifecycle_cache(strategy_id, latest)
            return latest.copy()

        if not isinstance(latest, dict):
            # None means "not found" or a failed read; the two cannot be told
            # apart, so keep the expired pause and retry on the next read (#302).
            logger.error(
                "LIFECYCLE_PAUSE_EXPIRY_NOT_PERSISTED strategy_id=%s", strategy_id
            )
            return lifecycle.copy()

        resumed = {
            "strategy_id": strategy_id,
            "state": "running",
            "reason": "lifecycle pause expired",
            "changed_by": "realtime-strategies:expiry",
            "changed_at": datetime.now(UTC),
            "expires_at": None,
        }
        if (
            await self._ensure_store_connected()
            and await self.mongodb_client.upsert_lifecycle_state(strategy_id, resumed)
        ):
            self._set_lifecycle_cache(strategy_id, resumed)
            return resumed.copy()
        # Not persisted: keep reporting the expired pause so a later read retries
        # the resume, instead of claiming "running" with no stored state (#302).
        logger.error("LIFECYCLE_PAUSE_EXPIRY_RESUME_FAILED strategy_id=%s", strategy_id)
        self._set_lifecycle_cache(strategy_id, lifecycle)
        return lifecycle.copy()

    async def get_lifecycle_state(self, strategy_id: str) -> dict[str, Any] | None:
        """Return lifecycle state, failing open when its store is unavailable."""
        cached = self._lifecycle_cache.get(strategy_id)
        if cached and time.time() - cached[1] < self.cache_ttl_seconds:
            if cached[0]:
                return await self._resume_expired_lifecycle(
                    strategy_id, cached[0].copy()
                )
            return None

        async with self._lifecycle_cache_lock:
            cached = self._lifecycle_cache.get(strategy_id)
            if cached and time.time() - cached[1] < self.cache_ttl_seconds:
                if cached[0]:
                    return await self._resume_expired_lifecycle(
                        strategy_id, cached[0].copy()
                    )
                return None
            if not await self._ensure_store_connected():
                self._set_lifecycle_cache(strategy_id, None)
                return None
            try:
                lifecycle = await self.mongodb_client.get_lifecycle_state(strategy_id)
                if not isinstance(lifecycle, dict):
                    lifecycle = None
                self._set_lifecycle_cache(strategy_id, lifecycle)
                if lifecycle:
                    return await self._resume_expired_lifecycle(
                        strategy_id, lifecycle.copy()
                    )
                return None
            except Exception as e:
                logger.warning("Lifecycle lookup failed for %s: %s", strategy_id, e)
                self._set_lifecycle_cache(strategy_id, None)
                return None

    async def set_lifecycle_state(
        self,
        strategy_id: str,
        state: str,
        changed_by: str,
        reason: str | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[bool, dict[str, Any] | None, int | None]:
        """Persist an idempotent lifecycle state and enforce resume cooldown."""
        if state not in {"running", "paused"}:
            return False, None, None
        if not get_strategy_defaults(strategy_id):
            return False, None, None
        now = datetime.now(UTC)
        previous = await self.get_lifecycle_state(strategy_id)
        if state == "running" and previous and previous.get("state") == "running":
            changed_at = previous.get("changed_at")
            if isinstance(changed_at, str):
                changed_at = datetime.fromisoformat(changed_at.replace("Z", "+00:00"))
            if changed_at and now - changed_at < timedelta(
                seconds=self.resume_cooldown_seconds
            ):
                retry = (
                    int(
                        self.resume_cooldown_seconds
                        - (now - changed_at).total_seconds()
                    )
                    + 1
                )
                return False, previous, retry
        if (
            previous
            and previous.get("state") == state
            and (
                self._as_utc_datetime(previous.get("expires_at"))
                == self._as_utc_datetime(expires_at)
            )
        ):
            return True, previous, None
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        elif expires_at:
            expires_at = expires_at.astimezone(UTC)
        document = {
            "state": state,
            "reason": reason,
            "changed_by": changed_by,
            "changed_at": now,
            "expires_at": expires_at,
        }
        if not await self._ensure_store_connected():
            return False, None, None
        if not await self.mongodb_client.upsert_lifecycle_state(strategy_id, document):
            return False, None, None
        self._cache.pop(self._make_cache_key(strategy_id, None), None)
        self._lifecycle_cache.pop(strategy_id, None)
        self._runtime_changed(strategy_id, enabled=state == "running")
        return True, {"strategy_id": strategy_id, **document}, None

    @staticmethod
    def _iso(value: Any) -> str | None:
        """Dates arrive from data-manager as text."""
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value) if value else None

    def _doc_to_config_result(
        self, doc: dict[str, Any], source: str, is_override: bool
    ) -> dict[str, Any]:
        """Convert MongoDB document to config result format."""
        parameters = dict(get_strategy_defaults(doc.get("strategy_id", "")))
        parameters.update(doc.get("parameters") or {})
        return {
            "parameters": parameters,
            "version": doc.get("version", 1),
            "source": source,
            "is_override": is_override,
            "created_at": self._iso(doc.get("created_at")),
            "updated_at": self._iso(doc.get("updated_at")),
        }

    async def log_resolved_configs(self) -> None:
        """Log the resolved configuration source for every runtime strategy."""
        strategy_ids = list_all_strategies()
        for strategy_id in strategy_ids:
            # Export the series at 0, so an alert on its increase sees the first message.
            initialize_metrics().record_strategy_blocked(strategy_id, 0)
        await asyncio.wait(
            [self._start_runtime_refresh(strategy_id) for strategy_id in strategy_ids],
            timeout=RUNTIME_STARTUP_SECONDS,
        )
        for strategy_id in strategy_ids:
            config = self._runtime.get(strategy_id)
            if config is None:
                logger.error(
                    "Settings of %s not read at start-up; it sends no signals until they are",
                    strategy_id,
                )
                continue
            logger.info(
                "Strategy configuration resolved",
                extra={
                    "event_type": "strategy_config_resolved",
                    "strategy": strategy_id,
                    "source": config.get("source", "unknown"),
                    "enabled": config.get("parameters", {}).get("enabled", True),
                },
            )

    def _get_from_environment(self, strategy_id: str) -> dict[str, Any]:
        """
        Get configuration from environment variables (backward compatibility).

        Reads from constants.py which loads from environment.
        """
        env_params = {}

        if strategy_id == "btc_dominance":
            env_params = {
                "high_threshold": constants.BTC_DOMINANCE_HIGH_THRESHOLD,
                "low_threshold": constants.BTC_DOMINANCE_LOW_THRESHOLD,
                "change_threshold": constants.BTC_DOMINANCE_CHANGE_THRESHOLD,
                "window_hours": constants.BTC_DOMINANCE_WINDOW_HOURS,
                "min_signal_interval": constants.BTC_DOMINANCE_MIN_SIGNAL_INTERVAL,
            }
        elif strategy_id == "cross_exchange_spread":
            env_params = {
                "spread_threshold_percent": constants.SPREAD_THRESHOLD_PERCENT,
                "min_signal_interval": constants.SPREAD_MIN_SIGNAL_INTERVAL,
                "max_position_size": constants.SPREAD_MAX_POSITION_SIZE,
                "exchanges": constants.SPREAD_EXCHANGES,
            }
        elif strategy_id == "onchain_metrics":
            env_params = {
                "network_growth_threshold": constants.ONCHAIN_NETWORK_GROWTH_THRESHOLD,
                "volume_threshold": constants.ONCHAIN_VOLUME_THRESHOLD,
                "min_signal_interval": constants.ONCHAIN_MIN_SIGNAL_INTERVAL,
            }

        # Only return if we found env vars (not empty dict)
        return env_params if env_params else {}

    async def _read_stored_config(
        self, strategy_id: str, symbol: str | None
    ) -> dict[str, Any] | None:
        if not await self._ensure_store_connected():
            return None
        if symbol:
            return await self.mongodb_client.get_symbol_config(strategy_id, symbol)
        return await self.mongodb_client.get_global_config(strategy_id)

    async def set_config(
        self,
        strategy_id: str,
        parameters: dict[str, Any],
        changed_by: str,
        symbol: str | None = None,
        reason: str | None = None,
        validate_only: bool = False,
        expected_version: int | None = None,
    ) -> tuple[bool, StrategyConfig | None, list[str]]:
        """
        Set strategy configuration.

        Args:
            strategy_id: Strategy identifier
            parameters: Configuration parameters to set
            changed_by: Who is making the change
            symbol: Trading symbol (None for global)
            reason: Reason for the change
            validate_only: If True, only validate without saving
            expected_version: Save only over this stored version (0: nothing stored)

        Returns:
            Tuple of (success, config, errors)
        """
        # Validate parameters
        is_valid, errors = validate_parameters(strategy_id, parameters)
        if not is_valid:
            return False, None, errors

        if validate_only:
            return True, None, []

        # A pause is stored before the settings, so it holds when their save loses. Switching
        # on comes after them, so a save that lost never switches a strategy on (#315).
        switch_on = bool(parameters.get("enabled"))
        pause_saved: list[str] = []
        state_before = None
        if switch_on:
            try:
                state_before = await self._state_to_switch_on(strategy_id, changed_by)
            except Exception as e:
                logger.error("State of %s not read: %s", strategy_id, e)
                return False, None, [STATE_NOT_READ_MSG]
        elif "enabled" in parameters:
            ok, _, _ = await self.set_lifecycle_state(
                strategy_id, "paused", changed_by, reason
            )
            if not ok:
                return False, None, ["Lifecycle state could not be saved"]
            pause_saved = [PAUSE_SAVED_MSG]

        if not await self._ensure_store_connected():
            return (
                False,
                None,
                ["config store (data-manager) not connected", *pause_saved],
            )

        try:
            # Get existing config for version increment
            existing_config = await self._read_stored_config(strategy_id, symbol)

            if (
                expected_version is not None
                and (existing_config or {}).get("version", 0) != expected_version
            ):
                raise ConfigConflictError

            # Create new config
            version = (existing_config.get("version", 0) + 1) if existing_config else 1
            now = datetime.now(UTC)

            new_config = StrategyConfig(
                strategy_id=strategy_id,
                symbol=symbol,
                parameters=parameters,
                version=version,
                created_at=(
                    existing_config.get("created_at", now) if existing_config else now
                ),
                updated_at=now,
                created_by=changed_by,
                metadata={"reason": reason} if reason else {},
            )

            # Save to MongoDB
            metadata = {
                "changed_by": changed_by,
                "reason": reason,
            }

            if symbol:
                config_id = await self.mongodb_client.upsert_symbol_config(
                    strategy_id, symbol, parameters, metadata, existing_config
                )
            else:
                config_id = await self.mongodb_client.upsert_global_config(
                    strategy_id, parameters, metadata, existing_config
                )

            if not config_id:
                return False, None, ["Failed to save configuration", *pause_saved]

            # Create audit record
            audit = StrategyConfigAudit(
                strategy_id=strategy_id,
                symbol=symbol,
                action="UPDATE" if existing_config else "CREATE",
                old_parameters=(
                    {
                        **existing_config.get("parameters"),
                        "version": existing_config.get("version"),
                    }
                    if existing_config and existing_config.get("parameters")
                    else None
                ),
                new_parameters={**parameters, "version": version},
                changed_by=changed_by,
                changed_at=now,
                reason=reason,
            )

            audit_data = {
                "strategy_id": audit.strategy_id,
                "symbol": audit.symbol,
                "side": None,
                "action": audit.action,
                "old_parameters": audit.old_parameters,
                "new_parameters": audit.new_parameters,
                "changed_by": audit.changed_by,
                "changed_at": audit.changed_at,
                "reason": audit.reason,
            }
            audit_id = await self.mongodb_client.create_audit_record(audit_data)

            # Invalidate cache (the config write already happened)
            cache_key = self._make_cache_key(strategy_id, symbol)
            if cache_key in self._cache:
                del self._cache[cache_key]
            self._runtime_changed(strategy_id)

            if not audit_id:
                self._record_audit_failure(strategy_id, symbol)
                return False, None, [AUDIT_FAILED_MSG, *pause_saved]

            if switch_on:
                not_on = await self._switch_on(
                    strategy_id, state_before, changed_by, reason
                )
                if not_on:
                    return False, None, [not_on]

            # Record configuration change metric
            metrics = initialize_metrics()
            if metrics:
                action = "UPDATE" if existing_config else "CREATE"
                metrics.record_config_change(strategy_id, symbol, action)

            logger.info(
                f"Config updated: {strategy_id}"
                f"{' (' + symbol + ')' if symbol else ''} by {changed_by}"
            )

            return True, new_config, []

        except ConfigConflictError as e:
            logger.warning(
                "Config of %s not saved: another write came first", strategy_id
            )
            # The stored settings are newer than the cached ones.
            self._cache.pop(self._make_cache_key(strategy_id, symbol), None)
            self._lifecycle_cache.pop(strategy_id, None)
            self._runtime_changed(strategy_id)
            return False, None, [str(e), *pause_saved]
        except Exception as e:
            logger.error(f"Error setting config: {e}")
            return False, None, [str(e), *pause_saved]

    async def _read_settings_now(
        self, strategy_id: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """State and settings as stored, past the cache; raises when a read fails.

        ``get_lifecycle_state`` answers None for a failed read too, and can hand out a read
        that began before a pause.
        """
        if not await self._ensure_store_connected():
            raise ConnectionError("data-manager is not available")
        state, document = await self.mongodb_client.read_strategy_settings(strategy_id)
        self._set_lifecycle_cache(strategy_id, state)
        return state, document

    async def _state_to_switch_on(
        self, strategy_id: str, changed_by: str
    ) -> dict[str, Any] | None:
        """The stored state before the save; None means that only the settings decide.

        A strategy that is off only in its settings is paused first. Else the saved settings
        would switch it on before their audit record is stored.
        """
        state, document = await self._read_settings_now(strategy_id)
        stored = (document or {}).get("parameters") or {}
        if state or stored.get("enabled", True):
            return state
        ok, _, _ = await self.set_lifecycle_state(
            strategy_id, "paused", changed_by, "off in its settings"
        )
        if not ok:
            raise ConnectionError("the pause in the settings could not be kept")
        return (await self._read_settings_now(strategy_id))[0]

    async def _switch_on(
        self,
        strategy_id: str,
        state_before: dict[str, Any] | None,
        changed_by: str,
        reason: str | None,
    ) -> str | None:
        """Switch on, unless a pause landed during the save; the answer says why it is not on."""
        try:
            current, _ = await self._read_settings_now(strategy_id)
        except Exception as e:
            logger.error("State of %s not read after its save: %s", strategy_id, e)
            return ON_NOT_CONFIRMED_MSG
        if not current or current.get("state") == "running":
            return None  # without a stored state the saved settings switch it on
        if current != state_before:
            logger.warning("%s not switched on: it was paused meanwhile", strategy_id)
            return NOT_SWITCHED_ON_MSG
        # shortcut: a pause between this read and the write is replaced, until data-manager
        # offers a conditional state write.
        ok, state, _ = await self.set_lifecycle_state(
            strategy_id, "running", changed_by, reason
        )
        # Refused because a pause that had run out was resumed just now: it is on.
        if ok or (state or {}).get("state") == "running":
            return None
        return ON_NOT_CONFIRMED_MSG

    def _record_audit_failure(self, strategy_id: str, symbol: str | None) -> None:
        """Count and log a config change whose audit row was not written (#302)."""
        logger.error(
            f"Config changed but audit write failed: {strategy_id}"
            f"{' (' + symbol + ')' if symbol else ''}"
        )
        metrics = initialize_metrics()
        if metrics:
            metrics.record_error("config_audit_write", strategy_id)

    async def rollback_config(
        self,
        strategy_id: str,
        changed_by: str,
        symbol: str | None = None,
        target_version: int | None = None,
        rollback_id: str | None = None,
        reason: str | None = None,
    ) -> tuple[bool, StrategyConfig | None, list[str]]:
        """
        Rollback strategy configuration to a previous version.

        Args:
            strategy_id: Strategy identifier
            changed_by: Who is performing the rollback
            symbol: Optional symbol for symbol-specific config
            target_version: Optional specific version to rollback to
            rollback_id: Optional specific audit ID to rollback to
            reason: Optional reason for the rollback

        Returns:
            Tuple of (success, config, errors)
        """
        # Determine configuration to restore
        config_to_restore = None
        expected_version = None
        scope = f"symbol {symbol}" if symbol else "global settings"

        if rollback_id:
            config_to_restore = await self.get_config_by_id(
                strategy_id, rollback_id, symbol
            )
            if not config_to_restore:
                return (
                    False,
                    None,
                    [
                        f"Configuration with ID {rollback_id} not found for strategy {strategy_id} ({scope})"
                    ],
                )
        elif target_version is not None:
            if target_version < 1:
                return False, None, ["Invalid version number (must be >= 1)"]
            config_to_restore = await self.get_config_by_version(
                strategy_id, target_version, symbol
            )
            if not config_to_restore:
                return (
                    False,
                    None,
                    [
                        f"Configuration version {target_version} not found for {strategy_id} ({scope})"
                    ],
                )
        else:
            # Default to previous. That is only right while the version read here, before the
            # history, is the stored one (#315).
            current = await self._read_stored_config(strategy_id, symbol)
            expected_version = (current or {}).get("version", 0)
            config_to_restore = await self.get_previous_config(strategy_id, symbol)
            if not config_to_restore:
                return (
                    False,
                    None,
                    [
                        f"No previous configuration found for {strategy_id} ({scope}) to rollback to"
                    ],
                )

        # Ensure we don't persist metadata like "version" as strategy parameters
        clean_parameters = (
            {k: v for k, v in config_to_restore.items() if k != "version"}
            if isinstance(config_to_restore, dict)
            else config_to_restore
        )

        # Perform rollback using set_config
        rollback_reason = (
            reason
            or f"Rollback to {'version ' + str(target_version) if target_version is not None else ('ID ' + rollback_id if rollback_id else 'previous')}"
        )

        success, config, errors = await self.set_config(
            strategy_id=strategy_id,
            parameters=clean_parameters,
            changed_by=changed_by,
            symbol=symbol,
            reason=rollback_reason,
            expected_version=expected_version,
        )

        # Explicit cache invalidation on success
        if success:
            cache_key = self._make_cache_key(strategy_id, symbol)
            if cache_key in self._cache:
                del self._cache[cache_key]
            self._runtime_changed(strategy_id)

            # Record configuration change metric
            metrics = initialize_metrics()
            if metrics:
                metrics.record_config_change(strategy_id, symbol, "ROLLBACK")

        return success, config, errors

    async def delete_config(
        self,
        strategy_id: str,
        changed_by: str,
        symbol: str | None = None,
        reason: str | None = None,
    ) -> tuple[bool, list[str]]:
        """
        Delete strategy configuration.

        Args:
            strategy_id: Strategy identifier
            changed_by: Who is making the change
            symbol: Trading symbol (None for global)
            reason: Reason for deletion

        Returns:
            Tuple of (success, errors)
        """
        if not await self._ensure_store_connected():
            return False, ["config store (data-manager) not connected"]

        try:
            # Get existing config for audit
            existing_config = None
            if symbol:
                existing_config = await self.mongodb_client.get_symbol_config(
                    strategy_id, symbol
                )
            else:
                existing_config = await self.mongodb_client.get_global_config(
                    strategy_id
                )

            # Delete from MongoDB
            if symbol:
                success = await self.mongodb_client.delete_symbol_config(
                    strategy_id, symbol
                )
            else:
                success = await self.mongodb_client.delete_global_config(strategy_id)

            if not success:
                return False, ["Failed to delete configuration"]

            # Create audit record
            if existing_config:
                audit_data = {
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "side": None,
                    "action": "DELETE",
                    "old_parameters": {
                        **existing_config.get("parameters"),
                        "version": existing_config.get("version"),
                    },
                    "new_parameters": None,
                    "changed_by": changed_by,
                    "changed_at": datetime.now(UTC),
                    "reason": reason,
                }
                audit_id = await self.mongodb_client.create_audit_record(audit_data)
                audit_failed = not audit_id
            else:
                audit_failed = False

            # Invalidate cache (the delete already happened)
            cache_key = self._make_cache_key(strategy_id, symbol)
            if cache_key in self._cache:
                del self._cache[cache_key]
            self._runtime_changed(strategy_id)

            if audit_failed:
                self._record_audit_failure(strategy_id, symbol)
                return False, [AUDIT_FAILED_MSG]

            # Record configuration change metric
            metrics = initialize_metrics()
            if metrics:
                metrics.record_config_change(strategy_id, symbol, "DELETE")

            logger.info(
                f"Config deleted: {strategy_id}"
                f"{' (' + symbol + ')' if symbol else ''} by {changed_by}"
            )

            return True, []

        except Exception as e:
            logger.error(f"Error deleting config: {e}")
            return False, [str(e)]

    async def list_strategies(self) -> list[dict[str, Any]]:
        """
        List all available strategies with their configuration status.

        Returns:
            List of strategy info dictionaries
        """
        all_strategy_ids = list_all_strategies()
        result = []

        for strategy_id in all_strategy_ids:
            metadata = get_strategy_metadata(strategy_id)
            defaults = get_strategy_defaults(strategy_id)

            # Check if has global config
            has_global = False
            if await self._ensure_store_connected():
                global_config = await self.mongodb_client.get_global_config(strategy_id)
                has_global = global_config is not None

            # Get symbol overrides
            symbol_overrides = []
            if await self._ensure_store_connected():
                symbol_overrides = await self.mongodb_client.list_symbol_overrides(
                    strategy_id
                )

            result.append(
                {
                    "strategy_id": strategy_id,
                    "name": metadata.get("name", strategy_id),
                    "description": metadata.get("description", ""),
                    "has_global_config": has_global,
                    "symbol_overrides": symbol_overrides,
                    "parameter_count": len(defaults),
                }
            )

        return result

    async def get_audit_trail(
        self,
        strategy_id: str,
        symbol: str | None = None,
        limit: int = 100,
        exact_scope: bool = False,
    ) -> list[StrategyConfigAudit]:
        """
        Get configuration change history.

        Args:
            strategy_id: Strategy identifier
            symbol: Optional symbol filter
            limit: Maximum number of records to return
            exact_scope: Without a symbol, return only the global records, not all

        Returns:
            List of audit records (most recent first)
        """
        if not await self._ensure_store_connected():
            return []

        try:
            records = await self.mongodb_client.get_audit_trail(
                strategy_id, symbol, limit, exact_scope
            )

            # Convert to StrategyConfigAudit objects
            audit_list = []
            for record in records:
                audit = StrategyConfigAudit(
                    id=str(record.get("_id", "")),
                    strategy_id=record["strategy_id"],
                    symbol=record.get("symbol"),
                    action=record["action"],
                    old_parameters=record.get("old_parameters"),
                    new_parameters=record.get("new_parameters"),
                    changed_by=record["changed_by"],
                    changed_at=record["changed_at"],
                    reason=record.get("reason"),
                )
                audit_list.append(audit)

            return audit_list

        except Exception as e:
            logger.error(f"Error getting audit trail: {e}")
            return []

    async def refresh_cache(self) -> None:
        """Force immediate cache invalidation."""
        self._cache.clear()
        logger.info("Configuration cache cleared")

    async def get_previous_config(
        self, strategy_id: str, symbol: str | None = None
    ) -> dict[str, Any] | None:
        """
        Get the immediately preceding configuration version of one scope.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol (None for global)

        Returns:
            Dictionary of configuration values or None if no history exists
        """
        history = await self.get_audit_trail(
            strategy_id, symbol, limit=2, exact_scope=True
        )
        if len(history) < 1:
            return None

        latest = history[0]
        prev_params: dict[str, Any] | None = None

        # If the latest action is an UPDATE, use the previous parameters
        if latest.action == "UPDATE" and latest.old_parameters:
            # Copy to avoid mutating the stored audit record
            prev_params = dict(latest.old_parameters)

        # Otherwise, if we have at least two records, fall back to the
        # parameters from the immediately preceding audit entry.
        elif len(history) >= 2 and history[1].new_parameters:
            # Copy to avoid mutating the stored audit record
            prev_params = dict(history[1].new_parameters)

        if prev_params is None:
            return None

        # Ensure we return parameters consistently without version metadata.
        # We strip it here for consistency since new_parameters includes it.
        return {k: v for k, v in prev_params.items() if k != "version"}

    async def get_config_by_version(
        self, strategy_id: str, version: int, symbol: str | None = None
    ) -> dict[str, Any] | None:
        """
        Get a specific configuration version of one scope from audit history.

        Args:
            version: Version number to find
            strategy_id: Strategy identifier
            symbol: Trading symbol (None for global)

        Returns:
            Dictionary of configuration values or None if not found
        """
        if version < 1:
            return None

        if not await self._ensure_store_connected():
            return None

        record = await self.mongodb_client.get_audit_record_by_version(
            strategy_id, version, symbol
        )
        if record:
            params = record.get("new_parameters")
            if params:
                return {k: v for k, v in params.items() if k != "version"}

        return None

    async def get_config_by_id(
        self, strategy_id: str, audit_id: str, symbol: str | None = None
    ) -> dict[str, Any] | None:
        """
        Get a specific configuration from a specific audit record.

        Args:
            strategy_id: Strategy identifier (for security validation)
            audit_id: Audit record unique identifier
            symbol: Trading symbol the record must belong to (None for global)

        Returns:
            Dictionary of configuration values or None if not found
        """
        if not await self._ensure_store_connected():
            return None

        # Direct database lookup by ID
        record = await self.mongodb_client.get_audit_record_by_id(audit_id)
        if record:
            # Explicit security validation to ensure audit record belongs to requested strategy
            if record.get("strategy_id") != strategy_id:
                logger.warning(
                    f"Security: Audit ID {audit_id} belongs to {record.get('strategy_id')}, not {strategy_id}"
                )
                return None
            if (record.get("symbol") or None) != (symbol or None) or record.get("side"):
                logger.warning(
                    "Audit ID %s is of another scope: symbol %s, side %s; asked for symbol %s",
                    audit_id,
                    record.get("symbol"),
                    record.get("side"),
                    symbol,
                )
                return None

            params = record.get("new_parameters")
            if params:
                return {k: v for k, v in params.items() if k != "version"}

        return None
