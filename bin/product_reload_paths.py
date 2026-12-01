import sys
from pathlib import Path

DEPENDENCY_DIRS = {"node_modules", ".venv", "venv"}


def product_reload_paths(products: Path) -> list[Path]:
    if not products.is_dir():
        raise NotADirectoryError(products)

    source_roots: set[Path] = set()
    dependency_ancestors: set[Path] = set()

    for directory, subdirectories, files in products.walk():
        if DEPENDENCY_DIRS.intersection(subdirectories + files):
            dependency_ancestors.update((directory, *directory.parents))
        subdirectories[:] = [name for name in subdirectories if name not in DEPENDENCY_DIRS and name != "__pycache__"]
        if directory.parent.parent == products and directory.name in {"mcp", "skills"}:
            source_roots.add(directory)
        for name in files:
            path = directory / name
            if path.suffix in {".py", ".pyi"} or name == "product.yaml":
                source_roots.add(products.joinpath(*path.relative_to(products).parts[:2]))

    def without_dependencies(path: Path) -> list[Path]:
        if path not in dependency_ancestors:
            return [path]
        return [
            root
            for child in path.iterdir()
            if child.name not in DEPENDENCY_DIRS and child.exists()
            for root in without_dependencies(child)
        ]

    return sorted({root for path in source_roots for root in without_dependencies(path)})


if __name__ == "__main__":
    for path in product_reload_paths(Path(sys.argv[1])):
        sys.stdout.write(f"{path}\n")
