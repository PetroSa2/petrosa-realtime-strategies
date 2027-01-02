"""A save never silently replaces a newer one (#315).

The requests go through the real route, manager and data-manager client. Only the HTTP
client is replaced, by a store that answers as the gateway of data-manager does.
"""

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from strategies.api import config_routes
from strategies.db.mongodb_client import MongoDBClient
from strategies.services.config_manager import (
    NOT_SWITCHED_ON_MSG,
    ON_NOT_CONFIRMED_MSG,
    PAUSE_SAVED_MSG,
    STATE_NOT_READ_MSG,
    StrategyConfigManager,
)

STRATEGY = "iceberg_detector"
KEY = "min_refill_count"
AUDIT = "strategy_config_audit"
GLOBAL = "strategy_configs_global"
SYMBOL = "strategy_configs_symbol"
STATES = "strategy_lifecycle_states"
URL = f"/api/v1/strategies/{STRATEGY}"
SCOPES = pytest.mark.parametrize("symbol", [None, "BTCUSDT"])


class Gateway:
    """Equality filters, null matches a missing field, ``_id`` is unique and never answered."""

    def __init__(self) -> None:
        self.data: dict[str, list[dict[str, Any]]] = {}
        self.before_write: Callable[[], None] | None = None
        self.lose_answers = 0
        self.fail_reads = 0
        self.refuse_states = False
        self.fail_state_reads: set[int] = set()  # which of the next reads fail

    def rows(
        self, collection: str, filter: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return [
            doc
            for doc in self.data.get(collection, [])
            if all(doc.get(key) == want for key, want in (filter or {}).items())
        ]

    def _write(self, collection: str) -> None:
        if collection in (GLOBAL, SYMBOL) and self.before_write:
            other, self.before_write = self.before_write, None
            other()

    async def _answer(
        self, collection: str, send: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        answer = send()
        if collection in (GLOBAL, SYMBOL) and self.lose_answers:
            self.lose_answers -= 1
            return send()  # the HTTP client sends the same request again
        return answer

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
        if collection in (GLOBAL, SYMBOL) and self.fail_reads:
            self.fail_reads -= 1
            raise ConnectionError("read failed")
        if collection == STATES and self.fail_state_reads:
            failed = 1 in self.fail_state_reads
            self.fail_state_reads = {n - 1 for n in self.fail_state_reads if n > 1}
            if failed:
                raise ConnectionError("read failed")
        rows = self.rows(collection, filter)
        for key, order in (sort or {}).items():
            rows = sorted(rows, key=lambda row: row[key], reverse=order < 0)
        return {
            "data": [{k: v for k, v in r.items() if k != "_id"} for r in rows[:limit]]
        }

    async def update(
        self,
        database: str,
        collection: str,
        filter: dict[str, Any],
        data: dict[str, Any],
        upsert: bool = False,
    ) -> dict[str, Any]:
        self._write(collection)
        if collection == STATES and self.refuse_states:
            raise ConnectionError("write failed")

        def send() -> dict[str, Any]:
            rows = self.rows(collection, filter)
            for row in rows:
                row.update(data)
            if not rows and upsert:
                self.data.setdefault(collection, []).append({**filter, **data})
            return {
                "updated_count": len(rows) or int(upsert),
                "upserted": not rows and upsert,
            }

        return await self._answer(collection, send)

    async def insert(
        self, database: str, collection: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        self._write(collection)

        def send() -> dict[str, Any]:
            if self.rows(collection, {"_id": data["_id"]}):
                return {"inserted_count": 0, "duplicates": 1}
            self.data.setdefault(collection, []).append(dict(data))
            return {"inserted_count": 1, "duplicates": 0}

        return await self._answer(collection, send)

    def put(self, symbol: str | None, value: int, version: int) -> None:
        """What a config route of data-manager leaves: one whole document per scope."""
        collection = SYMBOL if symbol else GLOBAL
        scope = {"strategy_id": STRATEGY, "symbol": symbol, "side": None}
        others = [d for d in self.data.get(collection, []) if not _same(d, scope)]
        doc = {
            "_id": json.dumps([STRATEGY, symbol, None]),
            **scope,
            "parameters": {KEY: value},
            "version": version,
            "changed_by": "somebody else",
        }
        self.data[collection] = [*others, doc]

    def pause(self) -> None:
        """The state another pod writes for a pause."""
        self.data[STATES] = [
            {
                "strategy_id": STRATEGY,
                "state": "paused",
                "changed_by": "petrosa-cio:lifecycle",
                "changed_at": datetime.now(UTC).isoformat(),
                "expires_at": None,
            }
        ]

    def save_off(self, version: int) -> None:
        """The settings that follow when the pause was sent as a setting."""
        self.put(None, 3, version)
        self.rows(GLOBAL)[0]["parameters"]["enabled"] = False

    def states(self) -> list[str]:
        return [row["state"] for row in self.rows(STATES)]

    def saved(self, symbol: str | None) -> list[tuple[int, int]]:
        rows = self.rows(SYMBOL if symbol else GLOBAL)
        return [(row["parameters"][KEY], row["version"]) for row in rows]


def _same(doc: dict[str, Any], scope: dict[str, Any]) -> bool:
    return all(doc.get(key) == want for key, want in scope.items())


@pytest.fixture
def gateway() -> Gateway:
    return Gateway()


@pytest.fixture
def api(gateway: Gateway) -> Iterator[TestClient]:
    client = MongoDBClient()
    with patch.object(client.data_manager_client, "_client", gateway):
        app = FastAPI()
        app.include_router(config_routes.router)
        manager = StrategyConfigManager(mongodb_client=client)
        with patch.object(config_routes, "_config_manager", manager):
            yield TestClient(app)


def save(api: TestClient, symbol: str | None, **parameters: Any) -> dict[str, Any]:
    answer = api.post(
        f"{URL}/config" + (f"/{symbol}" if symbol else ""),
        json={"parameters": parameters, "changed_by": "me"},
    )
    return dict(answer.json())


def reads_on(api: TestClient) -> bool:
    """What the strategy itself reads: the stored state first, else the settings."""
    manager = config_routes.get_config_manager()
    config = asyncio.run(manager._read_runtime_config(STRATEGY))
    return bool(config["parameters"].get("enabled", True))


@SCOPES
def test_save_that_lost_is_answered_as_not_saved(
    api: TestClient, gateway: Gateway, symbol: str | None
) -> None:
    gateway.put(symbol, 3, version=4)
    read = f"{URL}/config" + (f"/{symbol}" if symbol else "")
    assert api.get(read).json()["data"]["version"] == 4
    gateway.before_write = lambda: gateway.put(symbol, 7, version=5)

    answer = save(api, symbol, **{KEY: 5})

    assert answer["success"] is False
    assert answer["error"]["code"] == "CONFIG_CONFLICT"
    assert gateway.saved(symbol) == [(7, 5)]
    assert api.get(read).json()["data"]["version"] == 5
    assert gateway.rows(AUDIT) == []


@SCOPES
def test_two_first_saves_leave_one_document(
    api: TestClient, gateway: Gateway, symbol: str | None
) -> None:
    gateway.before_write = lambda: gateway.put(symbol, 7, version=1)

    answer = save(api, symbol, **{KEY: 5})

    assert answer["error"]["code"] == "CONFIG_CONFLICT"
    assert gateway.saved(symbol) == [(7, 1)]
    assert gateway.rows(AUDIT) == []


@SCOPES
def test_saves_one_after_the_other_count_up(
    api: TestClient, gateway: Gateway, symbol: str | None
) -> None:
    versions = [
        save(api, symbol, **{KEY: value})["data"]["version"] for value in (5, 6, 7)
    ]

    assert versions == [1, 2, 3]
    assert gateway.saved(symbol) == [(7, 3)]
    audit = [row["new_parameters"]["version"] for row in gateway.rows(AUDIT)]
    assert audit == [1, 2, 3]


@SCOPES
@pytest.mark.parametrize("stored", [False, True])
def test_save_whose_answer_was_lost_is_not_a_conflict(
    api: TestClient, gateway: Gateway, symbol: str | None, stored: bool
) -> None:
    if stored:
        gateway.put(symbol, 3, version=4)
    gateway.lose_answers = 1

    answer = save(api, symbol, **{KEY: 5})

    assert answer["success"] is True
    assert gateway.saved(symbol) == [(5, 5 if stored else 1)]
    assert len(gateway.rows(AUDIT)) == 1


@SCOPES
@pytest.mark.parametrize("failed_reads", [1, 2])
def test_failed_read_never_replaces_the_stored_settings(
    api: TestClient, gateway: Gateway, symbol: str | None, failed_reads: int
) -> None:
    gateway.put(symbol, 3, version=4)
    gateway.rows(SYMBOL if symbol else GLOBAL)[0]["_id"] = "made by an older save"
    gateway.fail_reads = failed_reads

    answer = save(api, symbol, **{KEY: 5})

    assert answer["success"] is False
    assert gateway.saved(symbol) == [(3, 4)]
    assert gateway.rows(AUDIT) == []


@pytest.mark.parametrize("side_version", [1, 8])
def test_symbol_save_leaves_the_settings_of_a_side_alone(
    api: TestClient, gateway: Gateway, side_version: int
) -> None:
    gateway.put("BTCUSDT", 3, version=1)
    side = {"_id": "side", "side": "LONG", "version": side_version}
    gateway.data[SYMBOL].insert(0, {**gateway.rows(SYMBOL)[0], **side})

    answer = save(api, "BTCUSDT", **{KEY: 5})

    assert answer["success"] is True
    assert gateway.saved("BTCUSDT") == [(3, side_version), (5, 2)]


@SCOPES
def test_rollback_to_previous_gives_way_to_a_newer_save(
    api: TestClient, gateway: Gateway, symbol: str | None
) -> None:
    for value in (5, 6):
        save(api, symbol, **{KEY: value})
    read_history = gateway.query

    async def query(**kwargs: Any) -> dict[str, Any]:
        answer = await read_history(**kwargs)
        if kwargs["collection"] == AUDIT:
            gateway.put(symbol, 9, version=3)
        return answer

    with patch.object(gateway, "query", query):
        answer = api.post(
            f"{URL}/rollback",
            params={"symbol": symbol} if symbol else {},
            json={"changed_by": "me"},
        ).json()

    assert answer["success"] is False
    assert gateway.saved(symbol) == [(9, 3)]
    assert len(gateway.rows(AUDIT)) == 2


@pytest.mark.parametrize("by_config", [False, True])
def test_pause_holds_when_a_config_save_loses(
    api: TestClient, gateway: Gateway, by_config: bool
) -> None:
    """The pause of CIO, and one sent as a setting, whose own config save then loses."""
    gateway.put(None, 3, version=4)

    def other_save() -> None:
        gateway.put(None, 7, version=5)

    if by_config:
        gateway.before_write = other_save
        assert save(api, None, enabled=False)["success"] is False
    else:
        pause = {"state": "paused", "changed_by": "petrosa-cio:lifecycle", "reason": ""}
        assert api.put(f"{URL}/state", json=pause).json()["success"] is True
        gateway.before_write = other_save
        assert save(api, None, **{KEY: 5})["success"] is False

    assert [row["state"] for row in gateway.rows(STATES)] == ["paused"]
    assert api.get(f"{URL}/state").json()["data"]["state"] == "paused"
    config = api.get(f"{URL}/config").json()["data"]
    assert config["parameters"]["enabled"] is False
    assert config["version"] == 5


@pytest.mark.parametrize("paused_before", [False, True])
def test_save_that_lost_to_a_pause_does_not_switch_on(
    api: TestClient, gateway: Gateway, paused_before: bool
) -> None:
    gateway.put(None, 3, version=1)
    if paused_before:
        gateway.pause()

    def other_pod() -> None:
        if not paused_before:
            gateway.pause()
        gateway.save_off(version=2)

    gateway.before_write = other_pod

    answer = save(api, None, enabled=True)

    assert answer["error"]["code"] == "CONFIG_CONFLICT"
    assert gateway.states() == ["paused"]
    assert gateway.rows(GLOBAL)[0]["parameters"]["enabled"] is False
    assert api.get(f"{URL}/state").json()["data"]["state"] == "paused"


def test_rollback_that_lost_to_a_pause_does_not_switch_on(
    api: TestClient, gateway: Gateway
) -> None:
    for value in (5, 6):
        assert save(api, None, enabled=True, **{KEY: value})["success"] is True
    read_history = gateway.query

    async def query(**kwargs: Any) -> dict[str, Any]:
        answer = await read_history(**kwargs)
        if kwargs["collection"] == AUDIT:
            gateway.pause()
            gateway.save_off(version=3)
        return answer

    with patch.object(gateway, "query", query):
        answer = api.post(f"{URL}/rollback", json={"changed_by": "me"}).json()

    assert answer["success"] is False
    assert gateway.states() == ["paused"]
    assert gateway.rows(GLOBAL)[0]["parameters"]["enabled"] is False


@SCOPES
@pytest.mark.parametrize("paused_before", [False, True])
def test_pause_that_lands_during_a_save_holds(
    api: TestClient, gateway: Gateway, symbol: str | None, paused_before: bool
) -> None:
    """The pause of CIO changes only the state, so the settings are saved."""
    if paused_before:
        gateway.pause()
    gateway.before_write = gateway.pause

    answer = save(api, symbol, enabled=True)

    assert answer["success"] is False
    assert answer["error"]["details"]["errors"] == [NOT_SWITCHED_ON_MSG]
    assert len(gateway.rows(SYMBOL if symbol else GLOBAL)) == 1
    assert gateway.states() == ["paused"]


def test_pause_of_another_pod_is_seen_behind_the_cached_state(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.pause()
    assert save(api, None, enabled=True)["success"] is True
    assert api.get(f"{URL}/state").json()["data"]["state"] == "running"
    gateway.pause()

    assert save(api, None, enabled=True)["success"] is True

    assert gateway.states() == ["running"]


def test_refused_switch_on_says_that_the_settings_are_saved(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.pause()
    gateway.refuse_states = True

    answer = save(api, None, enabled=True)

    assert answer["success"] is False
    assert answer["error"]["details"]["errors"] == [ON_NOT_CONFIRMED_MSG]
    assert gateway.rows(GLOBAL)[0]["version"] == 1
    assert gateway.states() == ["paused"]


def test_switch_on_waits_for_the_audit_record(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.pause()

    async def insert(**kwargs: Any) -> dict[str, Any]:
        if kwargs["collection"] == AUDIT:
            raise ConnectionError("write failed")
        return await Gateway.insert(gateway, **kwargs)

    with patch.object(gateway, "insert", insert):
        assert save(api, None, enabled=True)["success"] is False

    assert gateway.states() == ["paused"]


@SCOPES
@pytest.mark.parametrize("paused_before", [False, True])
def test_save_switches_on_and_can_be_repeated(
    api: TestClient, gateway: Gateway, symbol: str | None, paused_before: bool
) -> None:
    if paused_before:
        gateway.pause()

    for version in (1, 2):
        answer = save(api, symbol, enabled=True)
        assert answer["data"]["version"] == version

    assert gateway.states() == (["running"] if paused_before else [])
    assert reads_on(api)


@pytest.mark.parametrize("paused_before", [False, True])
@pytest.mark.parametrize("failed", [{1}, {2}, {1, 2}, {1, 2, 3, 4}])
def test_pause_holds_when_the_state_cannot_be_read(
    api: TestClient, gateway: Gateway, paused_before: bool, failed: set[int]
) -> None:
    gateway.put(None, 3, version=1)
    if paused_before:
        gateway.pause()
    gateway.fail_state_reads = set(failed)
    gateway.before_write = gateway.pause

    answer = save(api, None, enabled=True)

    first_failed = 1 in failed
    message = STATE_NOT_READ_MSG if first_failed else ON_NOT_CONFIRMED_MSG
    assert answer["error"]["details"]["errors"] == [message]
    assert gateway.rows(GLOBAL)[0]["version"] == (1 if first_failed else 2)
    assert "running" not in gateway.states()
    if not first_failed:
        assert gateway.states() == ["paused"]


def test_pause_holds_behind_a_read_that_began_before_it(
    api: TestClient, gateway: Gateway
) -> None:
    """The older read holds the lock of the cache and answers after the pause."""
    gateway.put(None, 3, version=1)
    manager = config_routes.get_config_manager()
    query, insert = gateway.query, gateway.insert
    slow: list[asyncio.Event] = []

    async def slow_query(**kwargs: Any) -> dict[str, Any]:
        answer = await query(**kwargs)
        if kwargs["collection"] == STATES and slow:
            await slow.pop().wait()
        return answer

    async def run() -> tuple[bool, Any, list[str]]:
        older: list[asyncio.Task[Any]] = []

        async def audit(**kwargs: Any) -> dict[str, Any]:
            release = asyncio.Event()
            manager._lifecycle_cache.clear()
            slow.append(release)
            older.append(asyncio.create_task(manager.get_lifecycle_state(STRATEGY)))
            await asyncio.sleep(0)
            assert slow == []
            gateway.pause()
            asyncio.get_running_loop().call_later(0.05, release.set)
            return await insert(**kwargs)

        with patch.object(gateway, "insert", audit):
            result = await manager.set_config(STRATEGY, {"enabled": True}, "me")
        await older[0]
        return result

    with patch.object(gateway, "query", slow_query):
        saved, _, errors = asyncio.run(run())

    assert (saved, errors) == (False, [NOT_SWITCHED_ON_MSG])
    assert gateway.states() == ["paused"]


@SCOPES
@pytest.mark.parametrize("states_refused", [False, True])
def test_strategy_off_only_in_its_settings(
    api: TestClient, gateway: Gateway, symbol: str | None, states_refused: bool
) -> None:
    gateway.save_off(version=1)
    gateway.refuse_states = states_refused

    answer = save(api, symbol, enabled=True)

    assert answer["success"] is not states_refused
    assert reads_on(api) is not states_refused
    if states_refused:
        assert answer["error"]["details"]["errors"] == [STATE_NOT_READ_MSG]
        assert gateway.rows(AUDIT) == []


def test_strategy_off_only_in_its_settings_stays_off_when_only_the_on_fails(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.save_off(version=1)

    def refuse() -> None:
        gateway.refuse_states = True

    gateway.before_write = refuse

    answer = save(api, None, enabled=True)

    assert answer["error"]["details"]["errors"] == [ON_NOT_CONFIRMED_MSG]
    assert gateway.rows(GLOBAL)[0]["version"] == 2
    assert reads_on(api) is False


def test_strategy_that_is_on_by_its_settings_needs_no_state(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.put(None, 3, version=1)
    gateway.refuse_states = True

    assert save(api, None, enabled=True)["success"] is True
    assert reads_on(api) is True


def test_pause_that_had_run_out_is_switched_on(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.pause()
    run_out = datetime.now(UTC) - timedelta(minutes=1)
    gateway.rows(STATES)[0]["expires_at"] = run_out.isoformat()

    assert save(api, None, enabled=True)["success"] is True
    assert gateway.states() == ["running"]


def test_lost_pause_save_says_that_the_pause_is_saved(
    api: TestClient, gateway: Gateway
) -> None:
    gateway.put(None, 3, version=1)
    gateway.before_write = lambda: gateway.put(None, 7, version=2)

    error = save(api, None, enabled=False)["error"]

    assert error["code"] == "CONFIG_CONFLICT"
    assert error["details"]["errors"][1:] == [PAUSE_SAVED_MSG]
    assert PAUSE_SAVED_MSG in error["message"]
    assert reads_on(api) is False
