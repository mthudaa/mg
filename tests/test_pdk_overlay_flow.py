"""End-to-end qualification of an explicit PDK overlay (``pdk_path``).

Runs ``scripts/qualify_pdk_overlay.py`` on the inverter case: generate, DRC,
LVS, PEX, post-layout simulation through ``--pdk-path``, and the overlay
identity checks. Native and slow, so it follows the repository's env-gated
convention (see ``tests/test_bjt_lvs_physical.py``): set
``MG_PDK_OVERLAY_FLOW=1`` to run it. It is also skipped when the installed
GF180MCU PDK or the EDA tools are missing.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "qualify_pdk_overlay.py"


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


@pytest.mark.skipif(os.environ.get("MG_PDK_OVERLAY_FLOW") != "1",
                    reason="native overlay flow; set MG_PDK_OVERLAY_FLOW=1 to run")
def test_inverter_overlay_flow_end_to_end():
    # The EDA probe runs only after the env gate, never during collection.
    missing = _eda_missing()
    if missing:
        pytest.skip(missing)
    proc = subprocess.run([sys.executable, str(SCRIPT), "--cases", "inverter"],
                          capture_output=True, text=True, cwd=REPO, timeout=3600)
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("QUALIFY_SUMMARY ")]
    assert lines, f"no summary printed; rc={proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
    summary = json.loads(lines[-1][len("QUALIFY_SUMMARY "):])
    assert proc.returncode == 0, f"failed checks: {summary['failed_checks']}"
    assert summary["status"] == "PASS"
    names = {c["name"] for c in summary["checks"]}
    for required in ("inverter:overlay_all_pass", "inverter:post_layout_sim_pass",
                     "inverter:canonical_geometry_identical", "env_unchanged_after_calls"):
        assert required in names
