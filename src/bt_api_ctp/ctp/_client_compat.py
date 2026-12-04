"""Dynamic attribute lookup helper for modules split from ``bt_api_ctp.ctp.client``.

Tests frequently monkeypatch attributes (native API factories, SPI classes,
clock modules, release helpers) directly on ``bt_api_ctp.ctp.client``. Helpers
extracted into sibling modules use ``client_attr`` so those monkeypatches
continue to take effect identically.
"""

from __future__ import annotations

import sys
from typing import Any


def client_mod() -> Any:
    return sys.modules.get("bt_api_ctp.ctp.client")


def client_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("bt_api_ctp.ctp.client")
    if mod is None:
        return default
    return getattr(mod, name, default)
