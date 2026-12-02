"""NetworkStatus for the hb_compat adapter, resolved lazily at call time.

Nothing here imports data_type_primitives or hummingbot at module load.
``get_network_status`` tries, in order:

1. ``data_type_primitives.NetworkStatus`` (canonical; hummingbot's
   ``network_iterator`` re-exports this same object),
2. ``hummingbot.core.network_iterator.NetworkStatus``,
3. a local enum with the same member names and values.
"""

from enum import Enum
from importlib import import_module

_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("data_type_primitives", "NetworkStatus"),
    ("hummingbot.core.network_iterator", "NetworkStatus"),
)


class _FallbackNetworkStatus(Enum):
    """Local stand-in mirroring hummingbot's ``NetworkStatus`` members and values."""

    STOPPED = 0
    NOT_CONNECTED = 1
    CONNECTED = 2


def get_network_status() -> type[Enum]:
    """Return the first importable ``NetworkStatus`` candidate, else the local fallback."""
    for module_name, attr in _CANDIDATES:
        try:
            return getattr(import_module(module_name), attr)
        except (ImportError, AttributeError):
            continue
    return _FallbackNetworkStatus
