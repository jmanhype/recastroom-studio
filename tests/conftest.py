# SPDX-License-Identifier: MIT
"""Session-scoped real evidence shared by the M3 capstone tests."""
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def m3_studio_evidence(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from test_m3_studio_e2e import build_m3_evidence

    root = tmp_path_factory.mktemp("m3-studio-evidence-session")
    evidence, _store, _status = build_m3_evidence(root / "m3-studio-evidence")
    return evidence
