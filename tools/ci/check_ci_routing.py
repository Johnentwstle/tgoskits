#!/usr/bin/env python3
"""Validate Jenkins suite ownership and mirrored StarryOS payloads."""

from pathlib import Path
import sys

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    sys.path.insert(0, str(WORKSPACE_ROOT / "scripts/jenkins/planning"))
    from ci_suite import validate_suite_catalog
    from matrix import CATALOGS, catalog
    from routing import route_checks

    errors = check_mirrored_payload_consistency(WORKSPACE_ROOT)
    for mode in CATALOGS:
        checks = catalog(mode, workspace=WORKSPACE_ROOT)
        if mode == "main":
            checks, _, _ = route_checks(WORKSPACE_ROOT, checks)
        validate_suite_catalog(WORKSPACE_ROOT, checks)
    return report(errors)


def check_mirrored_payload_consistency(workspace_root: Path) -> list[str]:
    """Check every shared Starry smoke/benchmark payload without a case list."""
    smoke_root = workspace_root / "apps/starry"
    benchmark_root = workspace_root / "tests/benchmarks/starry"
    errors: list[str] = []
    if not smoke_root.is_dir():
        errors.append(
            f"missing mirrored payload root: {smoke_root.relative_to(workspace_root)}"
        )
    if not benchmark_root.is_dir():
        errors.append(
            f"missing mirrored payload root: {benchmark_root.relative_to(workspace_root)}"
        )
    if errors:
        return errors

    def is_build_file(relative: Path) -> bool:
        return relative.name.startswith("build-") and relative.suffix == ".toml"

    def build_arch(relative: Path) -> str:
        return relative.name.removeprefix("build-").split("-", 1)[0].removesuffix("gc")

    def qemu_arches(directory: Path) -> set[str]:
        arches = set()
        for path in directory.rglob("qemu-*.toml"):
            stem = path.stem.removeprefix("qemu-")
            if stem.endswith("-benchmark"):
                stem = stem.removesuffix("-benchmark")
            arches.add(stem.split("-", 1)[0].removesuffix("gc"))
        return arches

    def is_variant_file(relative: Path) -> bool:
        return (
            relative.name == "README.md"
            or relative.name.startswith("RESULTS-")
            or (relative.name.startswith("qemu-") and relative.suffix == ".toml")
            or is_build_file(relative)
        )

    smoke_dirs = {
        path.relative_to(smoke_root) for path in smoke_root.rglob("*") if path.is_dir()
    }
    benchmark_dirs = {
        path.relative_to(benchmark_root)
        for path in benchmark_root.rglob("*")
        if path.is_dir()
    }
    shared_dirs = sorted(
        smoke_dirs & benchmark_dirs, key=lambda path: len(path.parts), reverse=True
    )
    leaf_shared_dirs: list[Path] = []
    for shared_dir in shared_dirs:
        if any(shared_dir in selected.parents for selected in leaf_shared_dirs):
            continue
        leaf_shared_dirs.append(shared_dir)

    for shared_dir in leaf_shared_dirs:
        smoke_dir = smoke_root / shared_dir
        benchmark_dir = benchmark_root / shared_dir
        smoke_files = {
            path.relative_to(smoke_dir)
            for path in smoke_dir.rglob("*")
            if path.is_file() and not is_variant_file(path.relative_to(smoke_dir))
        }
        benchmark_files = {
            path.relative_to(benchmark_dir)
            for path in benchmark_dir.rglob("*")
            if path.is_file() and not is_variant_file(path.relative_to(benchmark_dir))
        }
        for relative in sorted(smoke_files | benchmark_files):
            smoke_path = smoke_dir / relative
            benchmark_path = benchmark_dir / relative
            if not smoke_path.is_file():
                errors.append(
                    "missing mirrored benchmark payload file: "
                    f"{smoke_path.relative_to(workspace_root).as_posix()}"
                )
                continue
            if not benchmark_path.is_file():
                errors.append(
                    "missing mirrored benchmark payload file: "
                    f"{benchmark_path.relative_to(workspace_root).as_posix()}"
                )
                continue
            if smoke_path.read_bytes() != benchmark_path.read_bytes():
                errors.append(
                    "mirrored benchmark payload files must remain byte-identical: "
                    f"{smoke_path.relative_to(workspace_root).as_posix()} and "
                    f"{benchmark_path.relative_to(workspace_root).as_posix()} differ"
                )
        smoke_build_files = {
            path.relative_to(smoke_dir)
            for path in smoke_dir.rglob("*")
            if path.is_file() and is_build_file(path.relative_to(smoke_dir))
        }
        benchmark_build_files = {
            path.relative_to(benchmark_dir)
            for path in benchmark_dir.rglob("*")
            if path.is_file() and is_build_file(path.relative_to(benchmark_dir))
        }
        shared_qemu_arches = qemu_arches(smoke_dir) & qemu_arches(benchmark_dir)
        for relative in sorted(
            smoke_build_files ^ benchmark_build_files,
            key=lambda path: path.as_posix(),
        ):
            if build_arch(relative) not in shared_qemu_arches:
                continue
            present_path = (
                smoke_dir / relative
                if relative in smoke_build_files
                else benchmark_dir / relative
            )
            errors.append(
                "missing mirrored benchmark payload file: "
                f"{present_path.relative_to(workspace_root).as_posix()}"
            )
        for relative in sorted(smoke_build_files & benchmark_build_files):
            smoke_path = smoke_dir / relative
            benchmark_path = benchmark_dir / relative
            if smoke_path.read_bytes() != benchmark_path.read_bytes():
                errors.append(
                    "mirrored benchmark build files must remain byte-identical: "
                    f"{smoke_path.relative_to(workspace_root).as_posix()} and "
                    f"{benchmark_path.relative_to(workspace_root).as_posix()} differ"
                )
    return errors


def report(errors: list[str]) -> int:
    if not errors:
        print("CI routing checks passed")
        return 0
    print("CI routing checks failed:", file=sys.stderr)
    for error in errors:
        print(f"  - {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
