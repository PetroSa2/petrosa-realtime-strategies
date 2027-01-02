"""
Data Manager client for petrosa-realtime-strategies.

This module provides a client for interacting with the petrosa-data-manager API
for configuration management and market data access.
"""

import json
import os
import uuid
from datetime import UTC, datetime
from typing import Any

from data_manager_client import DataManagerClient as BaseDataManagerClient
from data_manager_client.exceptions import ConnectionError

logger = None


class ConfigConflictError(Exception):
    """Another write changed the stored settings since they were read; nothing was saved."""

    def __init__(self) -> None:
        super().__init__(
            "Not saved: another change to this configuration came first. Read it again"
        )


def get_logger():
    """Get logger instance."""
    global logger
    if logger is None:
        import logging

        logger = logging.getLogger(__name__)
    return logger


class DataManagerClient:
    """
    Data Manager client for the Realtime Strategies service.

    Provides methods for configuration management and market data access
    through the petrosa-data-manager API.
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout: int = 30,
        max_retries: int = 3,
    ):
        """
        Initialize the Data Manager client.

        Args:
            base_url: Data Manager API base URL
            timeout: Request timeout in seconds
            max_retries: Maximum number of retry attempts
        """
        self.base_url = base_url or os.getenv(
            "DATA_MANAGER_URL", "http://petrosa-data-manager:8000"
        )
        self.timeout = timeout
        self.max_retries = max_retries

        # Initialize the base client
        self._client = BaseDataManagerClient(
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=self.max_retries,
        )

        self._logger = get_logger()
        self._logger.info(f"Initialized Data Manager client: {self.base_url}")

    async def connect(self):
        """Connect to the Data Manager service."""
        try:
            # Test connection with health check
            health = await self._client.health()
            if not health.get("ready", False):
                raise ConnectionError(f"Data Manager health check failed: {health}")

            self._logger.info("Connected to Data Manager service")

        except Exception as e:
            self._logger.error(f"Failed to connect to Data Manager: {e}")
            raise

    async def disconnect(self):
        """Disconnect from the Data Manager service."""
        try:
            await self._client.close()
            self._logger.info("Disconnected from Data Manager service")
        except Exception as e:
            self._logger.warning(f"Error disconnecting from Data Manager: {e}")

    # Configuration Management Methods

    async def read_strategy_settings(
        self, strategy_id: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Read the lifecycle and settings documents, raising when a read fails.

        The getters below answer None both for "not stored" and for a failed read. Whoever
        decides if a strategy may run needs to tell the two apart (#306).
        """
        documents: list[dict[str, Any] | None] = []
        for collection in ("strategy_lifecycle_states", "strategy_configs_global"):
            result = await self._client.query(
                database="mongodb",
                collection=collection,
                filter={"strategy_id": strategy_id},
                limit=1,
            )
            rows = result.get("data")
            if not isinstance(rows, list):
                raise ValueError(f"unexpected answer for {collection}")
            documents.append(rows[0] if rows else None)
        return documents[0], documents[1]

    async def get_lifecycle_state(self, strategy_id: str) -> dict[str, Any] | None:
        """Read a strategy lifecycle document from the dedicated collection."""
        try:
            result = await self._client.query(
                database="mongodb",
                collection="strategy_lifecycle_states",
                filter={"strategy_id": strategy_id},
                limit=1,
            )
            return result["data"][0] if result.get("data") else None
        except Exception as e:
            self._logger.warning(
                "Error fetching lifecycle state for %s: %s", strategy_id, e
            )
            return None

    async def upsert_lifecycle_state(
        self, strategy_id: str, state: dict[str, Any]
    ) -> str | None:
        """Persist a strategy lifecycle document in the dedicated collection."""
        try:
            result = await self._client.update(
                database="mongodb",
                collection="strategy_lifecycle_states",
                filter={"strategy_id": strategy_id},
                data={"strategy_id": strategy_id, **state},
                upsert=True,
            )
            return (
                strategy_id
                if result.get("updated_count", 0) or result.get("upserted", False)
                else None
            )
        except Exception as e:
            self._logger.error(
                "Error saving lifecycle state for %s: %s", strategy_id, e
            )
            return None

    async def get_global_config(self, strategy_id: str) -> dict[str, Any | None]:
        """
        Get global configuration for a strategy.

        Args:
            strategy_id: Strategy identifier

        Returns:
            Configuration document or None if not found
        """
        try:
            result = await self._client.query(
                database="mongodb",
                collection="strategy_configs_global",
                filter={"strategy_id": strategy_id},
                limit=1,
            )

            if result.get("data") and len(result["data"]) > 0:
                return result["data"][0]
            return None

        except Exception as e:
            self._logger.error(f"Error fetching global config for {strategy_id}: {e}")
            return None

    async def get_symbol_config(
        self, strategy_id: str, symbol: str
    ) -> dict[str, Any | None]:
        """
        Get symbol-specific configuration for a strategy.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol

        Returns:
            Configuration document or None if not found
        """
        try:
            result = await self._client.query(
                database="mongodb",
                collection="strategy_configs_symbol",
                filter={"strategy_id": strategy_id, "symbol": symbol, "side": None},
                limit=1,
            )

            if result.get("data") and len(result["data"]) > 0:
                return result["data"][0]
            return None

        except Exception as e:
            self._logger.error(
                f"Error fetching symbol config for {strategy_id}/{symbol}: {e}"
            )
            return None

    async def _save_config(
        self,
        collection: str,
        scope: dict[str, Any],
        parameters: dict[str, Any],
        metadata: dict[str, Any],
        existing: dict[str, Any] | None,
    ) -> bool:
        """Save settings only if the stored ones are still ``existing`` (#315).

        ``existing`` is the document the change was based on, None when none is stored.
        The database compares the version and writes in one step. A first save has a fixed
        ``_id``, the one data-manager gives it too: of two, the database refuses one.

        shortcut: settings deleted and created again between read and write can have the same
        version. Compare ``updated_at`` too when the gateway compares dates.

        Raises:
            ConfigConflictError: other settings are stored by now; nothing was saved.
        """
        now = datetime.now(UTC)
        save_id = uuid.uuid4().hex
        doc = {
            **scope,
            "parameters": parameters,
            "version": ((existing or {}).get("version") or 0) + 1,
            "created_at": (existing or {}).get("created_at") or now,
            "updated_at": now,
            "metadata": {**metadata, "save_id": save_id},
        }

        async def stored() -> dict[str, Any] | None:
            result = await self._client.query(
                database="mongodb", collection=collection, filter=scope, limit=1
            )
            rows = result.get("data")
            if not isinstance(rows, list):
                raise ValueError(f"unexpected answer for {collection}")
            return rows[0] if rows else None

        if existing:
            result = await self._client.update(
                database="mongodb",
                collection=collection,
                filter={**scope, "version": existing.get("version")},
                data=doc,
            )
            if result.get("updated_count", 0) > 0:
                return True
        else:
            # The getters answer None for a failed read too; this read raises.
            if await stored():
                raise ConfigConflictError
            first_id = json.dumps([scope["strategy_id"], scope.get("symbol"), None])
            result = await self._client.insert(
                database="mongodb",
                collection=collection,
                data={"_id": first_id, **doc},
            )
            if result.get("inserted_count", 0) > 0:
                return True

        # Nothing written: another write came first, or an earlier attempt of this request
        # was saved and only its answer was lost.
        current = await stored()
        if current and (current.get("metadata") or {}).get("save_id") == save_id:
            return True
        if current or existing:
            raise ConfigConflictError
        return False

    async def upsert_global_config(
        self,
        strategy_id: str,
        parameters: dict[str, Any],
        metadata: dict[str, Any],
        existing: dict[str, Any] | None = None,
    ) -> str | None:
        """
        Create or update global configuration.

        Args:
            strategy_id: Strategy identifier
            parameters: Parameter key-value pairs
            metadata: Additional metadata
            existing: The stored document the change is based on, None for a first save

        Returns:
            Configuration ID or None on failure

        Raises:
            ConfigConflictError: another write came first; nothing was saved
        """
        try:
            saved = await self._save_config(
                "strategy_configs_global",
                {"strategy_id": strategy_id},
                parameters,
                metadata,
                existing,
            )
        except ConfigConflictError:
            raise
        except Exception as e:
            self._logger.error(f"Error upserting global config for {strategy_id}: {e}")
            return None
        if not saved:
            self._logger.warning(f"No changes made to global config for {strategy_id}")
            return None
        self._logger.info(f"Upserted global config for {strategy_id}")
        return strategy_id

    async def upsert_symbol_config(
        self,
        strategy_id: str,
        symbol: str,
        parameters: dict[str, Any],
        metadata: dict[str, Any],
        existing: dict[str, Any] | None = None,
    ) -> str | None:
        """
        Create or update symbol-specific configuration.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol
            parameters: Parameter key-value pairs
            metadata: Additional metadata
            existing: The stored document the change is based on, None for a first save

        Returns:
            Configuration ID or None on failure

        Raises:
            ConfigConflictError: another write came first; nothing was saved
        """
        try:
            saved = await self._save_config(
                "strategy_configs_symbol",
                {"strategy_id": strategy_id, "symbol": symbol, "side": None},
                parameters,
                metadata,
                existing,
            )
        except ConfigConflictError:
            raise
        except Exception as e:
            self._logger.error(
                f"Error upserting symbol config for {strategy_id}/{symbol}: {e}"
            )
            return None
        if not saved:
            self._logger.warning(
                f"No changes made to symbol config for {strategy_id}/{symbol}"
            )
            return None
        self._logger.info(f"Upserted symbol config for {strategy_id}/{symbol}")
        return f"{strategy_id}:{symbol}"

    async def delete_global_config(self, strategy_id: str) -> bool:
        """
        Delete global configuration.

        Args:
            strategy_id: Strategy identifier

        Returns:
            True if deleted, False otherwise
        """
        try:
            result = await self._client.delete(
                database="mongodb",
                collection="strategy_configs_global",
                filter={"strategy_id": strategy_id},
            )

            if result.get("deleted_count", 0) > 0:
                self._logger.info(f"Deleted global config for {strategy_id}")
                return True
            return False

        except Exception as e:
            self._logger.error(f"Error deleting global config for {strategy_id}: {e}")
            return False

    async def delete_symbol_config(self, strategy_id: str, symbol: str) -> bool:
        """
        Delete symbol-specific configuration.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol

        Returns:
            True if deleted, False otherwise
        """
        try:
            result = await self._client.delete(
                database="mongodb",
                collection="strategy_configs_symbol",
                filter={"strategy_id": strategy_id, "symbol": symbol},
            )

            if result.get("deleted_count", 0) > 0:
                self._logger.info(f"Deleted symbol config for {strategy_id}/{symbol}")
                return True
            return False

        except Exception as e:
            self._logger.error(
                f"Error deleting symbol config for {strategy_id}/{symbol}: {e}"
            )
            return False

    async def create_audit_record(self, audit_data: dict[str, Any]) -> str | None:
        """
        Create audit trail record for configuration change.

        Args:
            audit_data: Audit information

        Returns:
            Audit record ID or None on failure
        """
        # One stable _id for every attempt: if an attempt commits but its
        # response is lost, the retry hits a duplicate key (data-manager
        # reports duplicates > 0) and counts as success, never a second row.
        audit_data = {
            **audit_data,
            "_id": audit_data.get("_id") or uuid.uuid4().hex,
            "changed_at": datetime.now(UTC),
        }
        audit_id = audit_data["_id"]
        for attempt in (1, 2):
            try:
                result = await self._client.insert(
                    database="mongodb",
                    collection="strategy_config_audit",
                    data=audit_data,
                )
                if (
                    result.get("inserted_count", 0) > 0
                    or result.get("duplicates", 0) > 0
                ):
                    self._logger.info(
                        f"Created audit record for {audit_data.get('strategy_id')}"
                    )
                    return str(audit_id)
                self._logger.warning(f"Audit insert attempt {attempt} inserted 0 rows")
            except Exception as e:
                self._logger.warning(
                    f"Error creating audit record (attempt {attempt}): {e}"
                )
        self._logger.error(
            f"Audit record not created for {audit_data.get('strategy_id')}"
        )
        return None

    @staticmethod
    def _audit_scope(strategy_id: str, symbol: str | None) -> dict[str, Any]:
        """Filter for the audit records of exactly one scope (#312).

        Null also matches a record without the field. This service saves no settings per
        side, so a record that names a side belongs to another scope.
        """
        return {"strategy_id": strategy_id, "symbol": symbol or None, "side": None}

    async def get_audit_trail(
        self,
        strategy_id: str,
        symbol: str | None = None,
        limit: int = 100,
        exact_scope: bool = False,
    ) -> list[dict[str, Any]]:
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
        try:
            filter_dict: dict[str, Any] = {"strategy_id": strategy_id}
            if exact_scope:
                filter_dict = self._audit_scope(strategy_id, symbol)
            elif symbol:
                filter_dict["symbol"] = symbol

            result = await self._client.query(
                database="mongodb",
                collection="strategy_config_audit",
                filter=filter_dict,
                sort={"changed_at": -1},
                limit=limit,
            )

            return result.get("data", [])

        except Exception as e:
            self._logger.error(f"Error fetching audit trail for {strategy_id}: {e}")
            return []

    async def get_audit_record_by_id(self, audit_id: str) -> dict[str, Any] | None:
        """
        Get a specific audit record by its ID.

        Args:
            audit_id: Audit record unique identifier

        Returns:
            Audit record or None if not found
        """
        try:
            result = await self._client.query(
                database="mongodb",
                collection="strategy_config_audit",
                filter={"_id": audit_id},
                limit=1,
            )

            if result.get("data") and len(result["data"]) > 0:
                return result["data"][0]
            return None

        except Exception as e:
            self._logger.error(f"Error fetching audit record {audit_id}: {e}")
            return None

    async def get_audit_record_by_version(
        self, strategy_id: str, version: int, symbol: str | None = None
    ) -> dict[str, Any] | None:
        """
        Get the newest audit record of one scope with a version.

        Args:
            strategy_id: Strategy identifier
            version: Version number
            symbol: Trading symbol (None for global)

        Returns:
            Audit record or None if not found
        """
        try:
            result = await self._client.query(
                database="mongodb",
                collection="strategy_config_audit",
                filter={
                    **self._audit_scope(strategy_id, symbol),
                    "new_parameters.version": version,
                },
                sort={"changed_at": -1},
                limit=1,
            )

            if result.get("data") and len(result["data"]) > 0:
                return result["data"][0]
            return None

        except Exception as e:
            self._logger.error(
                f"Error fetching audit record for {strategy_id} v{version}: {e}"
            )
            return None

    async def list_all_strategy_ids(self) -> list[str]:
        """
        Get list of all strategy IDs with configurations.

        Returns:
            List of unique strategy IDs
        """
        try:
            # Get global configs
            global_result = await self._client.query(
                database="mongodb",
                collection="strategy_configs_global",
                fields=["strategy_id"],
            )
            global_ids = [doc["strategy_id"] for doc in global_result.get("data", [])]

            # Get symbol configs
            symbol_result = await self._client.query(
                database="mongodb",
                collection="strategy_configs_symbol",
                fields=["strategy_id"],
            )
            symbol_ids = [doc["strategy_id"] for doc in symbol_result.get("data", [])]

            # Combine and deduplicate
            all_ids = list(set(global_ids + symbol_ids))
            return sorted(all_ids)

        except Exception as e:
            self._logger.error(f"Error listing strategy IDs: {e}")
            return []

    async def list_symbol_overrides(self, strategy_id: str) -> list[str]:
        """
        Get list of symbols with configuration overrides for a strategy.

        Args:
            strategy_id: Strategy identifier

        Returns:
            List of symbols with overrides
        """
        try:
            result = await self._client.query(
                database="mongodb",
                collection="strategy_configs_symbol",
                filter={"strategy_id": strategy_id},
                fields=["symbol"],
            )

            symbols = [doc["symbol"] for doc in result.get("data", [])]
            return sorted(symbols)

        except Exception as e:
            self._logger.error(f"Error listing symbol overrides for {strategy_id}: {e}")
            return []

    async def rollback_strategy_config(
        self,
        strategy_id: str,
        changed_by: str,
        symbol: str | None = None,
        target_version: int | None = None,
        reason: str | None = None,
    ) -> bool:
        """
        Rollback strategy configuration via Data Manager.

        Args:
            strategy_id: Strategy identifier
            changed_by: Who is performing the rollback
            symbol: Optional symbol
            target_version: Optional specific version
            reason: Optional reason

        Returns:
            True if successful, False otherwise
        """
        try:
            payload = {
                "changed_by": changed_by,
                "target_version": target_version,
                "reason": reason,
            }

            url = f"/api/v1/config/rollback/strategies/{strategy_id}"
            params = {}
            if symbol:
                params["symbol"] = symbol

            # Use the internal _client which handles base_url and auth
            response = await self._client.post(url, json=payload, params=params)

            return isinstance(response, dict) and response.get("success") is True
        except Exception as e:
            self._logger.error(f"Failed to rollback config via Data Manager: {e}")
            return False

    # Market Data Methods

    async def get_btc_dominance(self) -> float | None:
        """
        Get current Bitcoin dominance percentage.

        Returns:
            BTC dominance percentage or None if not available
        """
        try:
            # This would need to be implemented in the Data Manager
            # For now, return None as a placeholder
            self._logger.warning("BTC dominance not yet implemented in Data Manager")
            return None

        except Exception as e:
            self._logger.error(f"Error fetching BTC dominance: {e}")
            return None

    async def get_market_metrics(self, symbol: str) -> dict[str, Any]:
        """
        Get market metrics for a symbol.

        Args:
            symbol: Trading symbol

        Returns:
            Dictionary of market metrics
        """
        try:
            # This would need to be implemented in the Data Manager
            # For now, return empty dict as a placeholder
            self._logger.warning("Market metrics not yet implemented in Data Manager")
            return {}

        except Exception as e:
            self._logger.error(f"Error fetching market metrics for {symbol}: {e}")
            return {}

    async def health_check(self) -> dict[str, Any]:
        """
        Check the health of the Data Manager service.

        Returns:
            Health status information
        """
        try:
            health = await self._client.health()
            self._logger.info(
                f"Data Manager health check: {'ready' if health.get('ready') else 'not ready'}"
            )
            return health
        except Exception as e:
            self._logger.error(f"Data Manager health check failed: {e}")
            return {"ready": False, "error": str(e)}

    async def __aenter__(self):
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.disconnect()
