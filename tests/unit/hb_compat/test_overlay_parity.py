"""Overlay (sys.modules shim) parity: upstream module paths, _candles, network API."""

import asyncio
import sys
import types
from enum import Enum
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

import candles_feed.hb_compat as hb_compat
from candles_feed.hb_compat import _network_status
from candles_feed.hb_compat.adapter import COLUMNS, CandlesBaseAdapter


def _adapter(max_records: int = 5) -> CandlesBaseAdapter:
    return CandlesBaseAdapter("binance_spot", "BTC-USDT", "1m", max_records)


def _frame(n: int) -> pd.DataFrame:
    base = np.arange(n, dtype=float)
    return pd.DataFrame(
        {
            "timestamp": 1_700_000_000.0 + 60 * base,
            "open": 1.0 + base,
            "high": 2.0 + base,
            "low": 0.5 + base,
            "close": 1.5 + base,
            "volume": 10.0 + base,
            "quote_asset_volume": 100.0 + base,
            "n_trades": 5.0 + base,
            "taker_buy_base_volume": 3.0 + base,
            "taker_buy_quote_volume": 30.0 + base,
        }
    )


def test_candles_base_alias_and_module_paths():
    from candles_feed.hb_compat import candles_base, candles_factory, data_types

    assert hb_compat.CandlesBase is CandlesBaseAdapter
    assert candles_base.CandlesBase is hb_compat.CandlesBase
    assert candles_base.CandlesBaseAdapter is CandlesBaseAdapter
    assert candles_factory.CandlesFactory is hb_compat.CandlesFactory
    assert candles_factory.UnsupportedConnectorException is hb_compat.UnsupportedConnectorException
    assert data_types.CandlesConfig is hb_compat.CandlesConfig
    assert data_types.HistoricalCandlesConfig is hb_compat.HistoricalCandlesConfig
    assert "CandlesBase" in hb_compat.__all__


def test_candles_base_exposes_network_status():
    from candles_feed.hb_compat.candles_base import NetworkStatus

    assert {m.name for m in NetworkStatus} >= {"STOPPED", "NOT_CONNECTED", "CONNECTED"}


def test_patch_object_start():
    from candles_feed.hb_compat import CandlesBase

    with patch.object(CandlesBase, "start") as mock_start:
        _adapter().start()
    mock_start.assert_called_once_with()


def test_magicmock_spec_exposes_upstream_surface():
    from candles_feed.hb_compat import CandlesBase

    mock = MagicMock(spec=CandlesBase)
    for name in (
        "ready",
        "candles_df",
        "interval_in_seconds",
        "max_records",
        "_candles",
        "start",
        "stop",
        "start_network",
        "stop_network",
        "check_network",
        "get_historical_candles",
        "fetch_candles",
    ):
        assert hasattr(mock, name), name


def test_factory_patch_via_upstream_module_path_takes_effect():
    sentinel = object()
    with patch(
        "candles_feed.hb_compat.candles_factory.CandlesFactory.get_candle",
        return_value=sentinel,
    ):
        assert hb_compat.CandlesFactory.get_candle(MagicMock()) is sentinel


def test_candles_roundtrip_matches_frame():
    feed = _adapter(max_records=10)
    df = _frame(4)
    feed._candles.clear()
    for _, row in df.iterrows():
        feed._candles.append(row.values)
    out = feed.candles_df
    assert list(out.columns) == COLUMNS
    assert (out.dtypes == np.float64).all()
    pd.testing.assert_frame_equal(out.reset_index(drop=True), df)


def test_candles_maxlen_truncation_len_iter_getitem():
    feed = _adapter(max_records=3)
    proxy = feed._candles
    assert proxy.maxlen == 3
    assert len(proxy) == 0
    proxy.extend(_frame(5).values)
    assert len(proxy) == 3
    rows = list(proxy)
    assert [r[0] for r in rows] == [1_700_000_120.0, 1_700_000_180.0, 1_700_000_240.0]
    assert proxy[-1][0] == 1_700_000_240.0
    assert proxy[0][0] == 1_700_000_120.0
    assert len(feed.candles_df) == 3
    proxy.clear()
    assert len(proxy) == 0
    assert feed.candles_df.empty


def test_candles_default_max_records_unchanged():
    assert CandlesBaseAdapter("binance_spot", "BTC-USDT")._candles.maxlen == 500


async def test_network_api_is_awaitable():
    feed = _adapter()
    feed._feed.start = MagicMock(side_effect=_async_none)
    feed._feed.stop = MagicMock(side_effect=_async_none)
    await feed.start_network()
    await feed.stop_network()
    feed._feed.start.assert_called_once()
    feed._feed.stop.assert_called_once()


async def _async_none(*_args, **_kwargs) -> None:
    return None


def test_nan_numpy_float32_optional_fields_default_to_zero():
    row = np.array(
        [1_700_000_000, 1, 2, 0.5, 1.5, 10, np.nan, np.nan, np.nan, np.nan], dtype=np.float32
    )
    feed = _adapter()
    feed._candles.append(row)
    candle = feed._feed.get_candles()[0]
    assert candle.n_trades == 0
    assert candle.quote_asset_volume == 0.0
    assert candle.taker_buy_base_volume == 0.0


def test_extend_is_atomic_when_a_row_is_invalid():
    feed = _adapter()
    rows = [list(r) for r in _frame(3).values]
    rows[2] = rows[2][:5]  # malformed row
    with pytest.raises(ValueError):
        feed._candles.extend(rows)
    assert len(feed._candles) == 0


def test_candles_base_wildcard_exports_network_status():
    ns: dict = {}
    exec("from candles_feed.hb_compat.candles_base import *", ns)  # noqa: S102
    assert {"CandlesBase", "CandlesBaseAdapter", "NetworkStatus"} <= set(ns)


async def test_stop_network_cancels_pending_scheduled_start():
    feed = _adapter()
    feed._feed.start = MagicMock(side_effect=_async_none)
    feed._feed.stop = MagicMock(side_effect=_async_none)
    feed.start()
    task = feed._start_task
    await feed.stop_network()
    await asyncio.wait([task])
    assert task.cancelled()
    feed._feed.start.assert_not_called()
    feed._feed.stop.assert_called_once()
    assert feed._start_task is None


async def test_overlapping_network_calls_are_serialized():
    feed = _adapter()
    events: list[str] = []

    async def slow_start(*_a, **_k):
        events.append("start_begin")
        await asyncio.sleep(0.01)
        events.append("start_end")

    async def stop(*_a, **_k):
        events.append("stop")

    feed._feed.start = slow_start
    feed._feed.stop = stop
    await asyncio.gather(feed.start_network(), feed.stop_network())
    assert events == ["start_begin", "start_end", "stop"]


async def test_check_network_reflects_feed_state():
    feed = _adapter()
    status = _network_status.get_network_status()
    assert await feed.check_network() is status.NOT_CONNECTED
    feed._feed._active = True
    assert await feed.check_network() is status.CONNECTED


def test_network_status_prefers_data_type_primitives(monkeypatch):
    fake = types.ModuleType("data_type_primitives")
    fake.NetworkStatus = Enum("NetworkStatus", {"STOPPED": 0, "NOT_CONNECTED": 1, "CONNECTED": 2})
    monkeypatch.setitem(sys.modules, "data_type_primitives", fake)
    assert _network_status.get_network_status() is fake.NetworkStatus


def test_network_status_fallback_without_hummingbot(monkeypatch):
    monkeypatch.setitem(sys.modules, "data_type_primitives", None)
    monkeypatch.setitem(sys.modules, "hummingbot.core.network_iterator", None)
    status = _network_status.get_network_status()
    assert status is _network_status._FallbackNetworkStatus
    assert (status.STOPPED.value, status.NOT_CONNECTED.value, status.CONNECTED.value) == (0, 1, 2)
