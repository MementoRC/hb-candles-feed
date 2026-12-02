"""CandlesBaseAdapter — implements CandlesBaseProtocol by wrapping CandlesFeed.

This is the core translation layer between hummingbot's expected interface
and hb-candles-feed's native API. No hummingbot imports.
"""

import asyncio
import copy
import logging
from collections.abc import Iterable, Iterator, Sequence
from enum import Enum
from typing import ClassVar

import numpy as np
import pandas as pd

from candles_feed.core.candle_data import CandleData
from candles_feed.core.candles_feed import CandlesFeed
from candles_feed.core.protocols import RestRateLimiterProtocol
from candles_feed.hb_compat._network_status import get_network_status
from candles_feed.hb_compat.data_types import HistoricalCandlesConfig
from candles_feed.utils.time_utils import ensure_timestamp_in_seconds

logger = logging.getLogger(__name__)

# Standard column order matching hummingbot's CandlesBase.columns
COLUMNS = [
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_asset_volume",
    "n_trades",
    "taker_buy_base_volume",
    "taker_buy_quote_volume",
]


def _to_compat_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Shape a frame to the hummingbot contract: the 10 columns in order, all float64.

    ``df.attrs`` (e.g. the ``gaps`` list from historical fetches) is carried over.
    """
    out = df.reindex(columns=COLUMNS).astype(float)
    out.attrs = copy.deepcopy(df.attrs)
    return out


def _safe_float(value: float | int | str | None, default: float = 0.0) -> float:
    """Convert value to float, returning default for NaN/None."""
    if value is None or (isinstance(value, float | np.floating) and np.isnan(value)):
        return default
    return float(value)


def _safe_int(value: float | int | str | None, default: int = 0) -> int:
    """Convert value to int, returning default for NaN/None (incl. NumPy floats)."""
    if value is None or (isinstance(value, float | np.floating) and np.isnan(value)):
        return default
    return int(value)


# Attribute names on CandleData corresponding to COLUMNS order.
_CANDLE_ATTRS = [
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_asset_volume",
    "n_trades",
    "taker_buy_base_volume",
    "taker_buy_quote_volume",
]
assert _CANDLE_ATTRS == COLUMNS, "COLUMNS and _CANDLE_ATTRS must match"


def _candle_from_row(row: Sequence[float] | np.ndarray) -> CandleData:
    """Build a CandleData from a 10-value row in ``COLUMNS`` order.

    Optional values (columns 7-10) that are NaN/None default to 0.
    """
    if len(row) != len(COLUMNS):
        raise ValueError(f"A candle row needs {len(COLUMNS)} values, got {len(row)}")
    ts, o, h, lo, c, v, qav, nt, tbb, tbq = row
    return CandleData(
        timestamp_raw=int(ts),
        open=float(o),
        high=float(h),
        low=float(lo),
        close=float(c),
        volume=float(v),
        quote_asset_volume=_safe_float(qav),
        n_trades=_safe_int(nt),
        taker_buy_base_volume=_safe_float(tbb),
        taker_buy_quote_volume=_safe_float(tbq),
    )


def _row_from_candle(candle: CandleData) -> np.ndarray:
    """Return a candle as a 1-D float array in ``COLUMNS`` order."""
    return np.array([getattr(candle, attr) for attr in _CANDLE_ATTRS], dtype=float)


class _CandlesProxy:
    """Deque-like view of a feed's candle store, mimicking upstream ``CandlesBase._candles``.

    Rows are 10-value sequences in ``COLUMNS`` order. Writes go straight through to the
    feed's real store (``CandlesFeed.add_candle`` / ``clear_candles``), so ``candles_df``
    reflects them immediately; appending beyond ``maxlen`` drops the oldest candle.

    The proxy is write-through for ``clear`` / ``append`` / ``extend`` only. Rows returned
    by iteration or indexing are snapshots: mutating them does not change the feed.
    """

    def __init__(self, feed: CandlesFeed):
        self._feed = feed

    @property
    def maxlen(self) -> int:
        """Maximum number of stored candles."""
        return self._feed.max_records

    def clear(self) -> None:
        """Remove all candles."""
        self._feed.clear_candles()

    def append(self, row: Sequence[float] | np.ndarray) -> None:
        """Append one 10-value row."""
        self._feed.add_candle(_candle_from_row(row))

    def extend(self, rows: Iterable[Sequence[float] | np.ndarray]) -> None:
        """Append several 10-value rows in order.

        All rows are converted first, so an invalid row raises before anything is stored.
        """
        candles = [_candle_from_row(row) for row in rows]
        for candle in candles:
            self._feed.add_candle(candle)

    def __len__(self) -> int:
        return len(self._feed.get_candles())

    def __iter__(self) -> Iterator[np.ndarray]:
        return iter([_row_from_candle(c) for c in self._feed.get_candles()])

    def __getitem__(self, index: int | slice) -> np.ndarray | list[np.ndarray]:
        candles = self._feed.get_candles()
        if isinstance(index, slice):
            return [_row_from_candle(c) for c in candles[index]]
        return _row_from_candle(candles[index])

    def __bool__(self) -> bool:
        return len(self) > 0


class CandlesBaseAdapter:
    """Adapter implementing hummingbot's CandlesBase interface via CandlesFeed.

    Precondition for start()/stop(): Must be called from within a running
    asyncio event loop (always true in hummingbot's runtime).
    """

    # Class-level upstream names (CandlesBase.interval_to_seconds / columns /
    # ensure_timestamp_in_seconds). Plain dict: no bidict dependency.
    interval_to_seconds: ClassVar[dict[str, int]] = {
        "1s": 1,
        "1m": 60,
        "3m": 180,
        "5m": 300,
        "15m": 900,
        "30m": 1800,
        "1h": 3600,
        "2h": 7200,
        "4h": 14400,
        "6h": 21600,
        "8h": 28800,
        "12h": 43200,
        "1d": 86400,
        "3d": 259200,
        "1w": 604800,
        "1M": 2592000,
    }
    columns: ClassVar[list[str]] = list(COLUMNS)
    ensure_timestamp_in_seconds = staticmethod(ensure_timestamp_in_seconds)

    def __init__(
        self,
        exchange: str,
        trading_pair: str,
        interval: str = "1m",
        max_records: int = 500,
        *,
        rate_limiter: RestRateLimiterProtocol | None = None,
    ):
        """Create the adapter.

        :param rate_limiter: Optional limiter for this feed's REST requests, e.g. a
            ``ConnectorThrottlerBridge`` sharing a host connector's rate-limit budget.
        """
        self._feed = CandlesFeed(
            exchange=exchange,
            trading_pair=trading_pair,
            interval=interval,
            max_records=max_records,
            rate_limiter=rate_limiter,
        )
        self._start_task: asyncio.Task | None = None
        self._stop_task: asyncio.Task | None = None
        self._last_task_error: BaseException | None = None
        self._lifecycle_lock = asyncio.Lock()

    # --- Properties delegating to CandlesFeed ---

    @property
    def name(self) -> str:
        """Exchange identifier."""
        return self._feed.exchange

    @property
    def interval(self) -> str:
        """Candle interval."""
        return self._feed.interval

    @property
    def max_records(self) -> int:
        """Maximum candle count."""
        return self._feed.max_records

    @property
    def ready(self) -> bool:
        """True when candle deque is full."""
        return self._feed.ready

    @property
    def candles_df(self) -> pd.DataFrame:
        """OHLCV data as DataFrame. Property, not method."""
        return _to_compat_frame(self._feed.get_candles_df())

    @property
    def interval_in_seconds(self) -> int:
        """Interval duration in seconds."""
        return self._feed.interval_in_seconds

    @property
    def _candles(self) -> _CandlesProxy:
        """Deque-like proxy of the candle store (upstream ``CandlesBase._candles``).

        Writes pass through to the feed, so ``candles_df`` reflects them immediately.
        """
        return _CandlesProxy(self._feed)

    # --- Async lifecycle (upstream CandlesBase network API) ---

    async def start_network(self) -> None:
        """Start the feed's network/stream (awaitable counterpart of ``start()``).

        Serialized with ``stop_network`` so overlapping calls run one at a time in
        call order and a stop cannot interleave with a start.
        """
        async with self._lifecycle_lock:
            await self._feed.start()

    async def stop_network(self) -> None:
        """Stop the feed's network/stream (awaitable counterpart of ``stop()``).

        Cancels a still-pending scheduled ``start()`` so it cannot restart the feed
        afterwards, then stops the feed (serialized with ``start_network``).
        """
        if self._start_task is not None and not self._start_task.done():
            self._start_task.cancel()
        self._start_task = None
        async with self._lifecycle_lock:
            await self._feed.stop()

    async def check_network(self) -> Enum:
        """Return ``NetworkStatus.CONNECTED`` while the feed is running, else ``NOT_CONNECTED``.

        Deliberately a cheap local liveness check (no network I/O in the shim); data
        readiness is reported separately through ``ready``. ``NetworkStatus`` is hummingbot's
        enum when installed, otherwise a local fallback with the same members.
        """
        status = get_network_status()
        return status.CONNECTED if self._feed._active else status.NOT_CONNECTED  # type: ignore[attr-defined]

    # --- Sync lifecycle (bridge to async) ---

    @property
    def last_task_error(self) -> BaseException | None:
        """Exception from the most recent start/stop task, or None.

        Cancelled tasks are not errors. Reset to None when a new start()/stop()
        is scheduled.
        """
        return self._last_task_error

    def _track_task(self, task: asyncio.Task) -> None:
        """Done-callback: log and record a failure of a start/stop task."""
        if task.cancelled():
            return
        if (exc := task.exception()) is not None:
            self._last_task_error = exc
            logger.error("CandlesFeed task failed: %r", exc, exc_info=exc)

    def start(self) -> None:
        """Start the feed. Schedules async start on the running event loop.

        A no-op while a previous start task is still pending (no duplicate task).
        If a stop task is still pending, the start waits for it to finish first
        (as upstream ``start_network`` awaits ``stop_network``), so the stop cannot
        tear down the freshly started feed.
        """
        if self._start_task is not None and not self._start_task.done():
            return
        loop = asyncio.get_running_loop()
        self._last_task_error = None
        pending_stop = self._stop_task if self._stop_task and not self._stop_task.done() else None
        self._start_task = loop.create_task(self._start_after(pending_stop))
        self._start_task.add_done_callback(self._track_task)

    async def _start_after(self, pending_stop: asyncio.Task | None) -> None:
        """Await a pending stop (its failure is recorded by ``_track_task``), then start."""
        if pending_stop is not None:
            await asyncio.wait([pending_stop])
        await self._feed.start()

    def stop(self) -> None:
        """Stop the feed. Schedules async stop on the running event loop.

        Mirrors upstream ``CandlesBase.stop_network``, which cancels the pending
        listen task: a still-pending start task is cancelled so the feed cannot
        finish starting after stop(), then the feed's own stop() runs to release
        any partially acquired resources. Safe to call before start().
        """
        loop = asyncio.get_running_loop()
        if self._start_task is not None and not self._start_task.done():
            self._start_task.cancel()
        self._start_task = None
        self._last_task_error = None
        self._stop_task = loop.create_task(self._feed.stop())
        self._stop_task.add_done_callback(self._track_task)

    # --- Data fetching ---

    async def fetch_candles(
        self,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int | None = None,
    ) -> np.ndarray:
        """Fetch candles as numpy array (hummingbot's expected return type).

        Results are returned only; they are not stored in ``candles_df``.

        :param start_time: Start timestamp in seconds (optional if end_time given)
        :param end_time: End timestamp in seconds (optional if start_time given)
        :param limit: Maximum candles to fetch; defaults to the exchange maximum per
            request and is clamped to [1, exchange maximum]
        :return: ndarray of shape (N, 10), dtype float
        :raises ValueError: If neither start_time nor end_time is given
        """
        if start_time is None and end_time is None:
            raise ValueError("Either the start time or end time must be specified.")
        max_per_request = self._feed.max_candles_per_request
        if limit is None:
            limit = max_per_request
        effective_limit = min(max_per_request, max(limit, 1))
        candles = await self._feed.fetch_candles(
            start_time=start_time, end_time=end_time, limit=effective_limit
        )
        return self._candle_data_list_to_ndarray(candles)

    async def get_historical_candles(self, config: HistoricalCandlesConfig) -> pd.DataFrame:
        """Get historical candles. Unpacks config, ignores redundant fields.

        :param config: Historical candles configuration
        :return: DataFrame with candle data
        """
        df = await self._feed.get_historical_candles(
            start_time=config.start_time, end_time=config.end_time
        )
        return _to_compat_frame(df)

    # --- Trading pair ---

    def get_exchange_trading_pair(self, trading_pair: str) -> str:
        """Return exchange-formatted trading pair. Parameter ignored (set at init).

        :param trading_pair: Trading pair (unused; exchange pair set at construction)
        :return: Exchange-formatted trading pair string
        """
        return self._feed.ex_trading_pair

    # --- MarketDataProvider compatibility ---

    def reset_with_dataframe(self, df: pd.DataFrame) -> None:
        """Replace internal candle data from a DataFrame.

        Used by MarketDataProvider.get_historical_candles_df() instead of
        direct _candles deque manipulation.

        :param df: DataFrame with standard 10 columns (the first six are required;
            missing/NaN optional values default to 0). Empty clears candles.
        :raises KeyError: If a required column is missing
        """
        if df.empty:
            self._feed.clear_candles()
            return
        missing = [c for c in COLUMNS[:6] if c not in df.columns]
        if missing:
            raise KeyError(missing)
        rows = df.reindex(columns=COLUMNS).itertuples(index=False, name=None)
        self._feed.replace_candles(
            CandleData(
                timestamp_raw=int(ts),
                open=float(o),
                high=float(h),
                low=float(lo),
                close=float(c),
                volume=float(v),
                quote_asset_volume=_safe_float(qav),
                n_trades=_safe_int(nt),
                taker_buy_base_volume=_safe_float(tbb),
                taker_buy_quote_volume=_safe_float(tbq),
            )
            for ts, o, h, lo, c, v, qav, nt, tbb, tbq in rows
        )

    # --- Conversion helpers ---

    @staticmethod
    def _candle_data_list_to_ndarray(candles: list[CandleData]) -> np.ndarray:
        """Convert list[CandleData] to numpy array matching CandlesBase format.

        :param candles: List of CandleData objects
        :return: ndarray of shape (N, 10), dtype float
        """
        if not candles:
            return np.array([]).reshape(0, len(COLUMNS))
        return np.array(
            [[getattr(c, attr) for attr in _CANDLE_ATTRS] for c in candles],
            dtype=float,
        )


# Upstream class name (hummingbot.data_feed.candles_feed.candles_base.CandlesBase).
CandlesBase = CandlesBaseAdapter
