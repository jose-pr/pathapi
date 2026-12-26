#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# From Boriken-Dev/agent-overlays, overlays/python/repo/tools/floor_constraints.py, at commit 9e01f3bc5d6889776fdcbc62702d12669d1926b6.
# Copyright (c) 2026 Jose A.
"""Writes a pip constraints file pinning every declared dependency to its floor.

    python tools/floor_constraints.py [--pyproject FILE] [--output FILE] [--skip-extra NAME ...]

Reads `[project].dependencies` and every `[project.optional-dependencies]` extra
except the skipped ones (default `dev` and `docs`) and writes `NAME==FLOOR` for
each requirement whose specifier has a lower bound (`>=`, `~=` or `==`), then
prints the pins. Install at them with `pip install -c floors.txt -e ".[dev]"`.
A requirement's marker is kept on its pin, so pip applies the floor that holds for
the Python it installs into.

Standard library only. The TOML reader is `tomllib` (Python 3.11 or later), else
`tomli` (`pip install tomli`) on 3.9 and 3.10. A missing `pyproject.toml` or TOML reader
stops it with a message and a non-zero exit status.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SKIPPED_EXTRAS = ("dev", "docs")

# name, optional [extras], anything up to the first `>=`/`~=`/`==`, its version.
_REQUIREMENT = re.compile(
    r"^\s*([A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*[^;]*?(?:>=|~=|==)\s*([^,;\s]+)"
)


def load_toml(path: Path) -> dict:
    try:
        import tomllib as reader
    except ImportError:
        try:
            import tomli as reader  # type: ignore[no-redef]
        except ImportError:
            raise SystemExit(
                "no TOML reader: use Python 3.11 or later, or `pip install tomli`"
            )
    with open(path, "rb") as handle:
        return reader.load(handle)


def declared_specs(project: dict, skip_extras=SKIPPED_EXTRAS) -> list:
    specs = list(project.get("dependencies", []))
    for extra, deps in project.get("optional-dependencies", {}).items():
        if extra not in skip_extras:
            specs += deps
    return specs


def pins(specs) -> list:
    """`NAME==FLOOR`, with the spec's marker if it has one, for each spec that
    has a lower bound, in order, without repeats."""
    found = []
    for spec in specs:
        match = _REQUIREMENT.match(spec)
        if match:
            pin = f"{match.group(1)}=={match.group(2)}"
            marker = spec.partition(";")[2].strip()
            if marker:
                pin += f" ; {marker}"
            if pin not in found:
                found.append(pin)
    return found


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pyproject", default="pyproject.toml", type=Path)
    parser.add_argument("--output", default="floors.txt", type=Path)
    parser.add_argument(
        "--skip-extra",
        action="append",
        help="an extra to leave out (repeatable; default: dev and docs)",
    )
    args = parser.parse_args(argv)
    if not args.pyproject.is_file():
        print(f"{args.pyproject} not found", file=sys.stderr)
        return 2
    skip = tuple(args.skip_extra) if args.skip_extra else SKIPPED_EXTRAS
    found = pins(declared_specs(load_toml(args.pyproject).get("project", {}), skip))
    with open(args.output, "w", newline="") as handle:
        handle.write("".join(pin + "\n" for pin in found))
    print("\n".join(found) or "(no floors declared)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
