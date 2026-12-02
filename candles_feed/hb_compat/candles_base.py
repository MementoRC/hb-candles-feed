"""Mirror of upstream ``hummingbot.data_feed.candles_feed.candles_base``.

Re-exports the identical adapter objects under the upstream module path.
``NetworkStatus`` is resolved lazily (hummingbot's enum when installed, else a
local fallback), so importing this module never imports hummingbot.
"""

from enum import Enum

from candles_feed.hb_compat._network_status import get_network_status
from candles_feed.hb_compat.adapter import CandlesBase, CandlesBaseAdapter

# NetworkStatus is resolved lazily via module __getattr__ (no static hummingbot import).
__all__ = ["CandlesBase", "CandlesBaseAdapter", "NetworkStatus"]  # noqa: F822


def __getattr__(name: str) -> type[Enum]:
    if name == "NetworkStatus":
        return get_network_status()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
