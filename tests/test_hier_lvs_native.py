"""Native hierarchical LVS of a parent built by MG composition.

Runs scripts/qualify_hier_lvs.py: two inverter macros are composed by
prepare_composition and hardened by the LibreLane integration runner; the
published parent GDS and schematic are compared by netgen through
mg.checks.run_lvs (positive match, wrong-schematic mismatch). Native and
slow, so it follows the repository's env-gated convention (see
tests/test_pdk_overlay_flow.py): set MG_HIER_LVS=1 to run it. It is skipped
when the PDK, the EDA tools, or the local LibreLane container are missing.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "qualify_hier_lvs.py"


def _eda_missing() -> str | None:
    from mg import config, pdk_profile
    if not pdk_profile.load("gf180mcuD").installed():
        return "installed gf180mcuD PDK not found"
    for name, probe in (("magic", config.resolve_magic), ("netgen", config.resolve_netgen),
                        ("klayout", config.resolve_klayout), ("ngspice", config.resolve_ngspice)):
        try:
            probe()
        except Exception as exc:  # any resolver failure means the tool is unavailable
            return f"{name} not available: {exc}"
    return None


@pytest.mark.skipif(os.environ.get("MG_HIER_LVS") != "1",
                    reason="native hierarchical LVS; set MG_HIER_LVS=1 to run it")
def test_composed_parent_matches_and_wrong_schematic_mismatches():
    # The EDA probe runs only after the env gate, never during collection.
    missing = _eda_missing()
    if missing:
        pytest.skip(missing)
    proc = subprocess.run([sys.executable, str(SCRIPT)], cwd=REPO,
                          capture_output=True, text=True, timeout=10800)
    marker = [l for l in proc.stdout.splitlines() if l.startswith("SUMMARY_JSON=")]
    summary = json.loads(Path(marker[-1].split("=", 1)[1]).read_text()) if marker else {}
    if proc.returncode == 3:
        pytest.skip(summary.get("reason", "composition path not available"))
    assert proc.returncode == 0, (
        f"qualify_hier_lvs.py exited {proc.returncode}; status={summary.get('status')}\n"
        f"stderr tail:\n{proc.stderr[-2000:]}")
    checks = summary["checks"]
    assert checks["composition_pass"] is True
    assert checks["bundle_valid"] is True and checks["standalone_audit"] is True
    assert checks["parent_is_streamout"] is True
    assert checks["positive_match"] is True
    assert checks["parent_compared"] is True
    assert checks["negative_mismatch"] is True
