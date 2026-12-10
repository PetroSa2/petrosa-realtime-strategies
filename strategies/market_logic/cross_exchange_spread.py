"""
Cross-Exchange Spread Strategy.

Adapted from QTZD MS Cash NoSQL service's spread calculation logic.
Monitors price differences across exchanges to identify arbitrage opportunities.

Strategy Logic:
- Large spreads (>0.5%) = Arbitrage opportunity
- Persistent spreads = Market inefficiency to exploit
- Spread direction indicates price discovery leadership
"""

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, Optional

import aiohttp
import structlog
from opentelemetry import trace

import constants
from strategies.models.market_data import MarketDataMessage
from strategies.models.signals import Signal, SignalAction, SignalConfidence, SignalType
from strategies.utils.bounded_state import STRATEGY_STATE_ENTRIES, set_bounded

# OpenTelemetry tracer for manual spans
tracer = trace.get_tracer(__name__)

# Hard cap on distinct keys in price_cache and spread_history (#278).
MAX_CACHE_ENTRIES = 500


class CrossExchangeSpreadStrategy:
    """
    Cross-Exchange Spread Strategy for arbitrage opportunities.

    This strategy monitors price differences between exchanges to identify
    profitable arbitrage opportunities with minimal risk.
    """

    def __init__(self, logger: structlog.BoundLogger | None = None):
        """Initialize the Cross-Exchange Spread Strategy."""
        self.logger = logger or structlog.get_logger()

        # Configuration from constants (QTZD-style thresholds)
        self.spread_threshold = constants.SPREAD_THRESHOLD_PERCENT  # 0.5%
        self.min_signal_interval = constants.SPREAD_MIN_SIGNAL_INTERVAL  # 5 minutes
        self.max_position_size = constants.SPREAD_MAX_POSITION_SIZE  # 500 USDT
        self.exchanges = constants.SPREAD_EXCHANGES  # ["binance", "coinbase"]

        # Price cache (QTZD-style data storage)
        self.price_cache: dict[str, dict[str, Any]] = {}
        self.spread_history: dict[str, list[dict[str, Any]]] = {}
        self.last_signal_times: dict[str, datetime] = {}

        # Exchange API endpoints (simplified for demo)
        self.exchange_apis = {
            "binance": "https://api.binance.com/api/v3/ticker/price",
            "coinbase": "https://api.coinbase.com/v2/exchange-rates",
            "kraken": "https://api.kraken.com/0/public/Ticker",
        }

        # Strategy metrics
        self.signals_generated = 0
        self.arbitrage_opportunities_found = 0
        self.last_update_time = time.time()

        # Shared HTTP session + rate-limited external fetch (#187):
        # `_fetch_external_exchange_prices` previously opened a brand-new
        # `aiohttp.ClientSession` and issued a live HTTP request on EVERY inbound
        # market message. That is pure overhead on the hot path (and the egress is
        # blocked by network policy in production), so the external fetch is now
        # rate-limited to at most once per `min_signal_interval` and reuses a single
        # lazily-created session across calls instead of opening one per message.
        self._session: Optional[aiohttp.ClientSession] = None
        self._last_external_fetch_time: float = 0.0

        self.logger.info(
            "Cross-Exchange Spread Strategy initialized",
            spread_threshold=self.spread_threshold,
            exchanges=self.exchanges,
        )

    async def process_market_data(
        self, market_data: MarketDataMessage
    ) -> list[Signal] | None:
        """
        Process market data and generate spread-based arbitrage signals.

        Args:
            market_data: Real-time market data from Binance WebSocket

        Returns:
            List of signals if arbitrage opportunities found, None otherwise
        """
        with tracer.start_as_current_span(
            "cross_exchange_spread.process_market_data"
        ) as span:
            span.set_attribute("symbol", market_data.symbol or "UNKNOWN")
            try:
                # Update Binance price from WebSocket (primary exchange)
                await self._update_binance_price(market_data)

                # Fetch prices from other exchanges (QTZD-style external data)
                await self._fetch_external_exchange_prices()

                # Calculate spreads and generate signals
                signals = await self._generate_spread_signals(market_data)

                if signals:
                    self.signals_generated += len(signals)
                    self.arbitrage_opportunities_found += 1
                    span.set_attribute("result", "signals_generated")
                    span.set_attribute("signal_count", len(signals))
                    self.logger.info(
                        "Cross-exchange arbitrage signals generated",
                        signal_count=len(signals),
                        symbol=market_data.symbol,
                    )
                else:
                    span.set_attribute("result", "no_signals")

                return signals if signals else None

            except Exception as e:
                span.set_attribute("error", str(e))
                span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
                self.logger.error(
                    "Error processing cross-exchange spread data", error=str(e)
                )
                return None

    async def _update_binance_price(self, market_data: MarketDataMessage) -> None:
        """Update Binance price from WebSocket data."""
        symbol = market_data.symbol
        current_time = time.time()

        # Extract price from market data.
        # NOTE (#197): TickerData/TradeData (strategies/models/market_data.py) expose
        # `last_price`/`price`, never Binance's raw `c`/`p` keys — this previously made
        # the hasattr gate always False and price never populated.
        price = None
        if market_data.is_ticker and hasattr(market_data.data, "last_price"):
            price = float(market_data.data.last_price)  # Close price from ticker
        elif market_data.is_trade and hasattr(market_data.data, "price"):
            price = float(market_data.data.price)  # Trade price

        if price:
            cache_key = f"binance_{symbol}"
            self._cache_price(
                cache_key,
                {
                    "price": price,
                    "timestamp": current_time,
                    "exchange": "binance",
                    "symbol": symbol,
                },
            )

    def _cache_price(self, key: str, entry: dict[str, Any]) -> None:
        """Single bounded write path for price_cache, keeps the gauge current."""
        set_bounded(self.price_cache, key, entry, MAX_CACHE_ENTRIES)
        STRATEGY_STATE_ENTRIES.labels(structure="cross_exchange_price_cache").set(
            len(self.price_cache)
        )

    def _get_session(self) -> aiohttp.ClientSession:
        """Lazily create (or reuse) the shared HTTP session for external exchanges.

        A single session is reused across calls instead of opening a new
        `aiohttp.ClientSession` per inbound message (#187).
        """
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)
            )
        return self._session

    async def close(self) -> None:
        """Close the shared HTTP session, if one was ever created."""
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _fetch_external_exchange_prices(self) -> None:
        """
        Fetch current prices from external exchanges.

        QTZD-style external data fetching with error handling.

        Rate-limited (#187): the previous implementation issued a live HTTP
        request to every non-Binance exchange on EVERY inbound market message
        (`process_market_data` is called per message). External spot prices do
        not need sub-second freshness for a strategy whose own signal cooldown
        (`min_signal_interval`, default 300s) is far coarser, so the fetch is
        skipped unless at least `min_signal_interval` seconds have passed since
        the last attempt. This also reuses a single shared `aiohttp.ClientSession`
        (see `_get_session`) rather than constructing one per call.
        """
        now = time.time()
        if (now - self._last_external_fetch_time) < self.min_signal_interval:
            return
        self._last_external_fetch_time = now

        try:
            session = self._get_session()
            tasks = []
            for exchange in self.exchanges:
                if exchange != "binance":  # Binance comes from WebSocket
                    tasks.append(self._fetch_exchange_price(session, exchange))

            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        except Exception as e:
            self.logger.error("Error fetching external exchange prices", error=str(e))

    async def _fetch_exchange_price(
        self, session: aiohttp.ClientSession, exchange: str
    ) -> None:
        """Fetch price from a specific exchange."""
        try:
            current_time = time.time()

            # Simplified exchange API calls (in production, use proper API clients)
            if exchange == "coinbase":
                # Coinbase Pro API (simplified)
                url = "https://api.coinbase.com/v2/exchange-rates?currency=BTC"
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        if "data" in data and "rates" in data["data"]:
                            btc_price = float(data["data"]["rates"].get("USD", 0))
                            if btc_price > 0:
                                self._cache_price(
                                    "coinbase_BTCUSDT",
                                    {
                                        "price": btc_price,
                                        "timestamp": current_time,
                                        "exchange": "coinbase",
                                        "symbol": "BTCUSDT",
                                    },
                                )

            elif exchange == "kraken":
                # Kraken API (simplified)
                url = "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        if "result" in data and "XXBTZUSD" in data["result"]:
                            ticker_data = data["result"]["XXBTZUSD"]
                            if "c" in ticker_data and len(ticker_data["c"]) > 0:
                                btc_price = float(ticker_data["c"][0])  # Current price
                                self._cache_price(
                                    "kraken_BTCUSDT",
                                    {
                                        "price": btc_price,
                                        "timestamp": current_time,
                                        "exchange": "kraken",
                                        "symbol": "BTCUSDT",
                                    },
                                )

        except Exception as e:
            self.logger.error(f"Error fetching {exchange} prices", error=str(e))

    async def _generate_spread_signals(
        self, market_data: MarketDataMessage
    ) -> list[Signal] | None:
        """
        Generate arbitrage signals based on cross-exchange spreads.

        Uses QTZD-style spread analysis and threshold logic.
        """
        with tracer.start_as_current_span(
            "cross_exchange_spread.generate_spread_signals"
        ) as span:
            span.set_attribute("symbol", market_data.symbol)
            symbol = market_data.symbol
            signals = []

            # Get prices from all exchanges for this symbol
            exchange_prices = self._get_exchange_prices(symbol)

            if len(exchange_prices) < 2:
                span.set_attribute("result", "insufficient_exchanges")
                return None  # Need at least 2 exchanges

            # Find highest and lowest prices (QTZD-style min/max analysis)
            highest_exchange = max(
                exchange_prices, key=lambda x: exchange_prices[x]["price"]
            )
            lowest_exchange = min(
                exchange_prices, key=lambda x: exchange_prices[x]["price"]
            )

            highest_price = exchange_prices[highest_exchange]["price"]
            lowest_price = exchange_prices[lowest_exchange]["price"]

            # Calculate spread percentage
            spread_percent = ((highest_price - lowest_price) / lowest_price) * 100
            span.set_attribute("spread_percent", spread_percent)
            span.set_attribute("highest_exchange", highest_exchange)
            span.set_attribute("lowest_exchange", lowest_exchange)

            # Update spread history (QTZD-style time series tracking)
            self._update_spread_history(
                symbol, spread_percent, highest_exchange, lowest_exchange
            )

            # Generate signal if spread exceeds threshold (QTZD-style threshold logic)
            if spread_percent >= self.spread_threshold:
                # Rate limiting (QTZD-style minimum intervals)
                signal_key = f"{symbol}_{highest_exchange}_{lowest_exchange}"
                if self._should_generate_signal(signal_key):
                    # Calculate confidence based on spread size
                    confidence_score = min(
                        0.95, spread_percent / 2.0
                    )  # Higher spread = higher confidence

                    # Create buy signal for lower-priced exchange
                    buy_signal = self._create_arbitrage_signal(
                        signal_type=SignalType.BUY,
                        action=SignalAction.OPEN_LONG,
                        symbol=symbol,
                        confidence_score=confidence_score,
                        reasoning=f"Arbitrage buy on {lowest_exchange}: {spread_percent:.2f}% spread",
                        market_data=market_data,
                        exchange=lowest_exchange,
                        price=lowest_price,
                        metadata={
                            "spread_percent": spread_percent,
                            "buy_exchange": lowest_exchange,
                            "sell_exchange": highest_exchange,
                            "buy_price": lowest_price,
                            "sell_price": highest_price,
                            "potential_profit": spread_percent,
                            "arbitrage_type": "cross_exchange",
                            "position_size_usdt": min(
                                self.max_position_size,
                                self.max_position_size * confidence_score,
                            ),
                        },
                    )

                    # Create sell signal for higher-priced exchange
                    sell_signal = self._create_arbitrage_signal(
                        signal_type=SignalType.SELL,
                        action=SignalAction.OPEN_SHORT,
                        symbol=symbol,
                        confidence_score=confidence_score,
                        reasoning=f"Arbitrage sell on {highest_exchange}: {spread_percent:.2f}% spread",
                        market_data=market_data,
                        exchange=highest_exchange,
                        price=highest_price,
                        metadata={
                            "spread_percent": spread_percent,
                            "buy_exchange": lowest_exchange,
                            "sell_exchange": highest_exchange,
                            "buy_price": lowest_price,
                            "sell_price": highest_price,
                            "potential_profit": spread_percent,
                            "arbitrage_type": "cross_exchange",
                            "position_size_usdt": min(
                                self.max_position_size,
                                self.max_position_size * confidence_score,
                            ),
                        },
                    )

                    signals.extend([buy_signal, sell_signal])
                    self.last_signal_times[signal_key] = datetime.now(UTC)
                    span.set_attribute("result", "signals_generated")
                    span.set_attribute("signal_count", len(signals))
                else:
                    span.set_attribute("result", "rate_limited")
            else:
                span.set_attribute("result", "spread_below_threshold")
                span.set_attribute("spread_threshold", self.spread_threshold)

            return signals if signals else None

    def _get_exchange_prices(self, symbol: str) -> dict[str, dict[str, Any]]:
        """Get current prices from all exchanges for a symbol."""
        exchange_prices = {}
        current_time = time.time()
        max_age = 60  # 1 minute max age for prices

        for cache_key, price_data in self.price_cache.items():
            if (
                price_data["symbol"] == symbol
                and current_time - price_data["timestamp"] <= max_age
            ):
                exchange_prices[price_data["exchange"]] = price_data

        return exchange_prices

    def _update_spread_history(
        self,
        symbol: str,
        spread_percent: float,
        highest_exchange: str,
        lowest_exchange: str,
    ) -> None:
        """Update spread history for trend analysis."""
        current_time = time.time()
        spread_entry = {
            "timestamp": current_time,
            "spread_percent": spread_percent,
            "highest_exchange": highest_exchange,
            "lowest_exchange": lowest_exchange,
        }

        # Keep only recent history (1 hour); the symbol count is capped too.
        cutoff_time = current_time - 3600
        entries = [
            entry
            for entry in self.spread_history.get(symbol, [])
            if entry["timestamp"] > cutoff_time
        ]
        entries.append(spread_entry)
        set_bounded(self.spread_history, symbol, entries, MAX_CACHE_ENTRIES)
        STRATEGY_STATE_ENTRIES.labels(structure="cross_exchange_spread_history").set(
            len(self.spread_history)
        )

    def _should_generate_signal(self, signal_key: str) -> bool:
        """
        Check if enough time has passed since last signal.

        QTZD-style rate limiting to prevent signal spam.
        """
        if signal_key not in self.last_signal_times:
            return True

        time_since_last = datetime.now(UTC) - self.last_signal_times[signal_key]
        return time_since_last.total_seconds() >= self.min_signal_interval

    def _create_arbitrage_signal(
        self,
        signal_type: SignalType,
        action: SignalAction,
        symbol: str,
        confidence_score: float,
        reasoning: str,
        market_data: MarketDataMessage,
        exchange: str,
        price: float,
        metadata: dict[str, Any],
    ) -> Signal:
        """Create an arbitrage trading signal."""

        # Map confidence score to confidence level
        if confidence_score >= 0.8:
            confidence = SignalConfidence.HIGH
        elif confidence_score >= 0.6:
            confidence = SignalConfidence.MEDIUM
        else:
            confidence = SignalConfidence.LOW

        return Signal(
            symbol=symbol,
            signal_type=signal_type,
            signal_action=action,
            confidence=confidence,
            confidence_score=confidence_score,
            price=price,
            strategy_name="cross_exchange_spread",
            metadata={
                **metadata,
                "reasoning": reasoning,
                "target_exchange": exchange,
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    def get_metrics(self) -> dict[str, Any]:
        """Get strategy metrics."""
        return {
            "strategy_name": "cross_exchange_spread",
            "signals_generated": self.signals_generated,
            "arbitrage_opportunities_found": self.arbitrage_opportunities_found,
            "cached_prices_count": len(self.price_cache),
            "spread_history_symbols": list(self.spread_history.keys()),
            "active_exchanges": list(
                set(data["exchange"] for data in self.price_cache.values())
            ),
            "uptime_seconds": time.time() - self.last_update_time,
        }
