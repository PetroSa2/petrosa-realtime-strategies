"""A rollback only uses audit records of the scope it was asked for (#312, #311).

The requests go through the real route, manager and data-manager client. Only the HTTP
client is replaced, by a store that applies the filter, sort and limit it is given.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from strategies.api import config_routes
from strategies.db.mongodb_client import MongoDBClient
from strategies.services.config_manager import StrategyConfigManager

STRATEGY = "iceberg_detector"
KEY = "min_refill_count"
AUDIT = "strategy_config_audit"
GLOBAL = "strategy_configs_global"
SYMBOL = "strategy_configs_symbol"
START = datetime(2026, 12, 1, tzinfo=UTC)
MISSING = object()


def _value(doc: dict[str, Any], path: str) -> Any:
    value: Any = doc
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


class Store:
    """Equality filters as in data-manager: null also matches a missing field."""

    def __init__(self) -> None:
        self.data: dict[str, list[dict[str, Any]]] = {}
        self.writes: list[str] = []

    def _match(self, collection: str, filter: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            doc
            for doc in self.data.get(collection, [])
            if all(_value(doc, key) == want for key, want in filter.items())
        ]

    async def health(self) -> dict[str, Any]:
        return {"ready": True}

    async def query(
        self,
        database: str,
        collection: str,
        filter: dict[str, Any] | None = None,
        sort: dict[str, int] | None = None,
        limit: int = 100,
        **_: Any,
    ) -> dict[str, Any]:
        rows = self._match(collection, filter or {})
        for key, order in (sort or {}).items():
            rows = sorted(rows, key=lambda row: row[key], reverse=order < 0)
        return {"data": [dict(row) for row in rows[:limit]]}

    async def update(
        self,
        database: str,
        collection: str,
        filter: dict[str, Any],
        data: dict[str, Any],
        **_: Any,
    ) -> dict[str, Any]:
        self.writes.append(collection)
        rows = self._match(collection, filter)
        if rows:
            rows[0].update(data)
        else:
            self.data.setdefault(collection, []).append({**filter, **data})
        return {"updated_count": 1}

    async def delete(
        self, database: str, collection: str, filter: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        self.writes.append(collection)
        gone = self._match(collection, filter)
        self.data[collection] = [d for d in self.data[collection] if d not in gone]
        return {"deleted_count": len(gone)}

    async def insert(
        self, database: str, collection: str, data: dict[str, Any], **_: Any
    ) -> dict[str, Any]:
        self.writes.append(collection)
        self.data.setdefault(collection, []).append(data)
        return {"inserted_count": 1}

    def setting(self, symbol: str | None, value: int, version: int) -> None:
        doc = {
            "strategy_id": STRATEGY,
            "parameters": {KEY: value},
            "version": version,
            "created_at": START,
            "updated_at": START,
        }
        if symbol:
            doc["symbol"] = symbol
        self.data.setdefault(SYMBOL if symbol else GLOBAL, []).append(doc)

    def audit(
        self,
        symbol: Any,
        version: int,
        new: int,
        old: int | None = None,
        side: Any = MISSING,
        strategy: str = STRATEGY,
    ) -> str:
        rows = self.data.setdefault(AUDIT, [])
        record = {
            "_id": f"a{len(rows)}",
            "strategy_id": strategy,
            "action": "CREATE" if old is None else "UPDATE",
            "old_parameters": (
                None if old is None else {KEY: old, "version": version - 1}
            ),
            "new_parameters": {KEY: new, "version": version},
            "changed_by": "ops",
            "changed_at": START + timedelta(hours=len(rows)),
            "reason": None,
        }
        for field, value in (("symbol", symbol), ("side", side)):
            if value is not MISSING:
                record[field] = value
        rows.append(record)
        return str(record["_id"])

    def saved(self, symbol: str | None) -> int:
        rows = self._match(
            SYMBOL if symbol else GLOBAL, {"symbol": symbol} if symbol else {}
        )
        return int(rows[0]["parameters"][KEY])


class Roll(Protocol):
    def __call__(self, symbol: str | None = None, **body: Any) -> dict[str, Any]: ...


@pytest.fixture
def store() -> Store:
    return Store()


@pytest.fixture
def api(store: Store) -> Iterator[TestClient]:
    db = MongoDBClient()
    app = FastAPI()
    app.include_router(config_routes.router)
    with (
        patch.object(db.data_manager_client, "_client", store),
        patch.object(config_routes, "_config_manager", StrategyConfigManager(db)),
    ):
        yield TestClient(app)


@pytest.fixture(params=["rollback", "restore"])
def roll(request: pytest.FixtureRequest, api: TestClient) -> Roll:
    def call(symbol: str | None = None, **body: Any) -> dict[str, Any]:
        response = api.post(
            f"/api/v1/strategies/{STRATEGY}/{request.param}",
            params={} if symbol is None else {"symbol": symbol},
            json={"changed_by": "ops", **body},
        )
        assert response.status_code == 200
        return dict(response.json())

    return call


def _global_then_symbol(store: Store, no_symbol: Any = None) -> tuple[str, str]:
    """Global 3, 4; then BTCUSDT 7, 8. The symbol was changed last."""
    store.setting(None, 4, 2)
    store.setting("BTCUSDT", 8, 2)
    first = store.audit(no_symbol, 1, 3)
    store.audit(no_symbol, 2, 4, old=3)
    btc = store.audit("BTCUSDT", 1, 7)
    store.audit("BTCUSDT", 2, 8, old=7)
    return first, btc


def _refused(answer: dict[str, Any], store: Store, scope: str) -> None:
    assert answer["success"] is False
    assert answer["error"]["code"] == "ROLLBACK_FAILED"
    assert scope in answer["error"]["details"]["errors"][0]
    assert store.writes == []


@pytest.mark.parametrize("no_symbol", [None, MISSING])
def test_global_previous_ignores_a_newer_symbol_change(
    roll: Roll, store: Store, no_symbol: Any
) -> None:
    _global_then_symbol(store, no_symbol)
    assert roll()["data"]["parameters"] == {KEY: 3}
    assert (store.saved(None), store.saved("BTCUSDT")) == (3, 8)


@pytest.mark.parametrize("no_symbol", [None, MISSING])
def test_global_version_ignores_an_older_symbol_record(
    roll: Roll, store: Store, no_symbol: Any
) -> None:
    store.setting(None, 4, 2)
    store.audit("BTCUSDT", 1, 7)
    store.audit(no_symbol, 1, 3)
    store.audit(no_symbol, 2, 4, old=3)
    assert roll(target_version=1)["success"] is True
    assert store.saved(None) == 3


def test_global_refuses_the_id_of_a_symbol_record(roll: Roll, store: Store) -> None:
    _, btc = _global_then_symbol(store)
    _refused(roll(rollback_id=btc), store, "global settings")
    assert store.saved(None) == 4


def test_symbol_refuses_the_id_of_another_symbol(roll: Roll, store: Store) -> None:
    _, btc = _global_then_symbol(store)
    store.setting("ETHUSDT", 5, 1)
    _refused(roll("ETHUSDT", rollback_id=btc), store, "symbol ETHUSDT")
    assert store.saved("ETHUSDT") == 5


def test_symbol_refuses_the_id_of_a_global_record(roll: Roll, store: Store) -> None:
    first, _ = _global_then_symbol(store)
    _refused(roll("BTCUSDT", rollback_id=first), store, "symbol BTCUSDT")
    assert store.saved("BTCUSDT") == 8


@pytest.mark.parametrize("body", [{}, {"target_version": 1}])
@pytest.mark.parametrize(
    "asked,other", [(None, "BTCUSDT"), ("BTCUSDT", None), ("ETHUSDT", "BTCUSDT")]
)
def test_scope_without_records_is_refused(
    roll: Roll, store: Store, body: dict[str, Any], asked: str | None, other: str | None
) -> None:
    store.audit(other, 1, 7)
    store.audit(other, 2, 8, old=7)
    _refused(roll(asked, **body), store, asked or "global settings")
    assert store.writes == []


@pytest.mark.parametrize("side", [MISSING, None])
@pytest.mark.parametrize("by", ["previous", "version", "id"])
@pytest.mark.parametrize("symbol", [None, "BTCUSDT", "btcusdt", ""])
def test_own_records_are_used_with_or_without_the_side_field(
    roll: Roll, store: Store, side: Any, by: str, symbol: str | None
) -> None:
    scope = symbol.upper() if symbol else None
    store.setting(scope, 4, 2)
    first = store.audit(scope, 1, 3, side=side)
    store.audit(scope, 2, 4, old=3, side=side)
    body: dict[str, dict[str, Any]] = {
        "previous": {},
        "version": {"target_version": 1},
        "id": {"rollback_id": first},
    }
    assert roll(symbol, **body[by])["success"] is True
    assert store.saved(scope) == 3


@pytest.mark.parametrize("by", ["previous", "version", "id"])
def test_record_that_names_a_side_is_another_scope(
    roll: Roll, store: Store, by: str
) -> None:
    store.setting("BTCUSDT", 8, 1)
    store.audit("BTCUSDT", 1, 6, side="LONG")
    long = store.audit("BTCUSDT", 2, 7, old=6, side="LONG")
    body: dict[str, dict[str, Any]] = {
        "previous": {},
        "version": {"target_version": 2},
        "id": {"rollback_id": long},
    }
    _refused(roll("BTCUSDT", **body[by]), store, "symbol BTCUSDT")
    assert store.saved("BTCUSDT") == 8


def test_id_of_another_strategy_is_refused(roll: Roll, store: Store) -> None:
    other = store.audit(None, 1, 7, strategy="spread_liquidity")
    _refused(roll(rollback_id=other), store, "global settings")
    assert store.writes == []


def test_repeated_version_number_uses_the_newest(roll: Roll, store: Store) -> None:
    """Version numbers start at 1 again after a delete."""
    store.setting(None, 5, 2)
    store.audit(None, 1, 3)
    store.audit(None, 1, 4)
    assert roll(target_version=1)["success"] is True
    assert store.saved(None) == 4


@pytest.mark.parametrize("symbol", [None, "BTCUSDT"])
def test_saves_and_deletes_write_a_null_side(
    api: TestClient, store: Store, symbol: str | None
) -> None:
    url = f"/api/v1/strategies/{STRATEGY}/config" + (f"/{symbol}" if symbol else "")
    body = {"parameters": {KEY: 4}, "changed_by": "ops", "reason": "test"}
    assert api.post(url, json=body).json()["success"] is True
    assert api.delete(url, params={"changed_by": "ops"}).json()["success"] is True
    created, deleted = store.data[AUDIT]
    for record in (created, deleted):
        assert record.pop("side", MISSING) is None
        assert set(record) == {
            "_id",
            "strategy_id",
            "symbol",
            "action",
            "old_parameters",
            "new_parameters",
            "changed_by",
            "changed_at",
            "reason",
        }
        assert record["symbol"] == symbol
    assert (created["action"], deleted["action"]) == ("CREATE", "DELETE")


def test_audit_list_still_shows_every_scope(api: TestClient, store: Store) -> None:
    _global_then_symbol(store)
    store.audit(None, 3, 5, old=4, side=None)
    url = f"/api/v1/strategies/{STRATEGY}/audit"
    everything = api.get(url).json()["data"]
    assert [r["symbol"] for r in everything] == [None, "BTCUSDT", "BTCUSDT", None, None]
    assert all("side" not in r for r in everything)
    assert len(api.get(url, params={"symbol": "BTCUSDT"}).json()["data"]) == 2
