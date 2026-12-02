"""Mirror of upstream ``hummingbot.data_feed.candles_feed.candles_factory``.

Re-exports the identical factory and exception objects under the upstream module path.
"""

from candles_feed.hb_compat.factory import CandlesFactory, UnsupportedConnectorException

__all__ = ["CandlesFactory", "UnsupportedConnectorException"]
