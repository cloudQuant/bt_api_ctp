from __future__ import annotations

import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PACKAGE_ROOT / "src"
# A standalone clone can live directly below a drive root. Only add the parent
# checkout for the actual bt_api/<plugin> monorepo layout, never an arbitrary
# ancestor such as D:/ or /tmp. The plugin's own source stays first.
if PACKAGE_ROOT.parent.name == "bt_api":
    parent_root = PACKAGE_ROOT.parent.parent
    if (parent_root / "bt_api_py" / "__init__.py").is_file():
        parent_text = str(parent_root)
        if parent_text not in sys.path:
            sys.path.append(parent_text)

source_text = str(SRC_ROOT)
if source_text in sys.path:
    sys.path.remove(source_text)
sys.path.insert(0, source_text)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_instrument_catalog_cache_dir(tmp_path_factory, monkeypatch):
    """Keep the CTP instrument catalog cache (D62-11b/11c) out of the user cache dir."""

    monkeypatch.setenv(
        "BT_API_CTP_CATALOG_CACHE_DIR", str(tmp_path_factory.mktemp("ctp-catalog-cache"))
    )


@pytest.fixture
def calendar_supported_host(monkeypatch):
    """For test-owned child mocks; actual host restrictions have isolated tests."""
    import os
    import signal
    import threading

    if os.name != "posix" or not hasattr(signal, "SIGCHLD"):
        pytest.skip("POSIX child supervisor requires POSIX SIGCHLD")

    old = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    monkeypatch.setattr(threading, "active_count", lambda: 1)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)
