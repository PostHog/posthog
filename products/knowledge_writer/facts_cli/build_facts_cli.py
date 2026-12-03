#!/usr/bin/env -S /usr/bin/python3 -I
"""Bundle the pure-Python `facts` CLI and PyYAML without runtime site-packages."""

from __future__ import annotations

import zipfile
import argparse
from pathlib import Path

SHEBANG = b"#!/usr/bin/env -S /usr/bin/python3 -I -S\n"
ZIP_ENTRYPOINT = (
    b"import builtins as _bi, dataclasses as _dc, sys\n"
    b"if sys.version_info < (3, 10):\n"
    b"    _orig_dc, _orig_zip = _dc.dataclass, _bi.zip\n"
    b"    _dc.dataclass = lambda cls=None, /, *, kw_only=False, slots=False, **kw: _orig_dc(cls, **kw)\n"
    b"    _bi.zip = lambda *it, strict=False: _orig_zip(*it)\n"
    b"from facts_cli.cli import main\n"
    b"raise SystemExit(main(sys.argv[1:]))\n"
)


def _resolve_yaml_lib_dir(yaml_source: Path) -> Path:
    for candidate in (yaml_source / "lib/yaml", yaml_source / "yaml", yaml_source):
        if (candidate / "__init__.py").is_file():
            return candidate
    raise FileNotFoundError(f"Could not locate pure-Python yaml package inside {yaml_source}")


def build_bundle(source_dir: Path, yaml_source: Path, output: Path) -> None:
    yaml_lib = _resolve_yaml_lib_dir(yaml_source)
    sources: dict[str, Path] = {
        f"facts_cli/{py_file.name}": py_file
        for py_file in sorted(source_dir.glob("*.py"))
        if py_file.name != "build_facts_cli.py"
    }
    for py_file in sorted(yaml_lib.glob("*.py")):
        sources[f"yaml/{py_file.name}"] = py_file
    license_file = yaml_source / "LICENSE"
    if license_file.is_file():
        sources["LICENSE.PyYAML"] = license_file

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as stream:
        stream.write(SHEBANG)
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(zipfile.ZipInfo("__main__.py"), ZIP_ENTRYPOINT, compress_type=zipfile.ZIP_DEFLATED)
            for name, path in sorted(sources.items()):
                archive.writestr(zipfile.ZipInfo(name), path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    output.chmod(0o755)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--yaml-source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build_bundle(args.source_dir, args.yaml_source, args.output)


if __name__ == "__main__":
    main()
