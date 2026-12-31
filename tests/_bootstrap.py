"""Package loader so tests work regardless of cwd or checkout folder name."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PKG_NAME = "astrbot_plugin_shitbotultra"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def ensure_plugin_package() -> None:
    if PKG_NAME in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(
        PKG_NAME,
        PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    if spec is not None and spec.loader is not None:
        module = importlib.util.module_from_spec(spec)
        sys.modules[PKG_NAME] = module
        spec.loader.exec_module(module)
