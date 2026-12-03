#!/usr/bin/env -S /usr/bin/python3 -I
"""Bundle the pure-Python `facts` CLI and PyYAML without runtime site-packages."""

from __future__ import annotations

from pathlib import Path

SHEBANG = b"#!/usr/bin/env -S /usr/bin/python3 -I -S\n"
ZIP_ENTRYPOINT = b"import builtins as _bi, dataclasses as _dc, sys\nif sys.version_info < (3, 10):\n    _orig_dc, _orig_zip = _dc.dataclass, _bi.zip\n    _dc.dataclass = lambda cls=None, /, *, kw_only=False, slots=False, **kw: _orig_dc(cls, **kw)\n    _bi.zip = lambda *it, strict=False: _orig_zip(*it)\nfrom facts_cli.cli import main\nraise SystemExit(main(sys.argv[1:]))\n"


def _resolve_yaml_lib_dir(yaml_source: Path) -> Path:
    raise NotImplementedError


def build_bundle(source_dir: Path, yaml_source: Path, output: Path) -> None:
    raise NotImplementedError


def main() -> None:
    raise NotImplementedError


if __name__ == "__main__":
    main()
