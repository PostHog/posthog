"""Load the scout world generator without Django, so a verifiers taskset can use it."""

from __future__ import annotations

import os
import sys
import types
import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PKG = "_scout_worlds_src"


def _frozen(cls: Any = None, /, **kwargs: Any) -> Any:
    options = {"frozen": True, "kw_only": True, "slots": True, **kwargs}
    if cls is None:
        return lambda inner: dataclass(inner, **options)
    return dataclass(cls, **options)


def _load(name: str) -> types.ModuleType:
    full = f"{_PKG}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    source = Path(os.environ.get("SCOUT_WORLDS_DIR", Path(__file__).resolve().parents[2]))
    if "posthog.dataclasses" not in sys.modules:
        stub = types.ModuleType("posthog.dataclasses")
        stub.frozen = _frozen  # type: ignore[attr-defined]
        sys.modules.setdefault("posthog", types.ModuleType("posthog"))
        sys.modules["posthog.dataclasses"] = stub
    if _PKG not in sys.modules:
        package = types.ModuleType(_PKG)
        package.__path__ = [str(source)]
        sys.modules[_PKG] = package
    spec = importlib.util.spec_from_file_location(full, source / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


synthesizer = _load("world_synthesizer")
catalog = _load("world_catalog")
