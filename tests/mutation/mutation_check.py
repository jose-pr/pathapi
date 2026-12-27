# SPDX-License-Identifier: MIT
# From Boriken-Dev/agent-overlays, overlays/python/repo/tests/mutation/mutation_check.py, at commit 6b46251a67a0c8f052bb745a4b94ecf50d2e005b.
# Copyright (c) 2026 Jose A.
"""pytest plugin for `run.py`: fail the session unless the package under test
is the mutated copy named by `MUTATION_ROOT`, not the checkout. `run.py` names
the package in `MUTATION_PACKAGE`."""

from __future__ import annotations

import importlib
import os


def pytest_sessionstart(session):
    name = os.environ["MUTATION_PACKAGE"]
    module = importlib.import_module(name)

    expected = os.path.normcase(os.path.abspath(os.environ["MUTATION_ROOT"]))
    loaded = os.path.normcase(os.path.abspath(module.__file__))
    if not loaded.startswith(expected + os.sep):
        raise RuntimeError(f"{name} was loaded from {loaded}, not {expected}")
    print(f"\nmutation copy loaded: {module.__file__}")
