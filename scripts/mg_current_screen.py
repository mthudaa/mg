#!/usr/bin/env python3
"""Read a checked MG result from stdin and size the port feed for a DC load."""

import argparse
import json
import math
import sys


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("expected a positive finite number")
    return number


def screen(result, port, current_ma, *, via_ma=None, metal_ma_um=None, drop_mv=None):
    """Estimate distributed drop and entry requirements using supplied design limits."""
    metrics = result["metrics"]
    if (result.get("tool") != "layout.generate" or result.get("status") != "PASS"
            or not metrics.get("all_pass") or metrics.get("pex_mode") != 3
            or not metrics["pex_evidence"]["valid"]):
        raise ValueError("Provide a successful layout.generate result with verified PEX mode 3")
    ports = metrics["extracted_rc"]["equal_current_screen"]
    if port not in ports:
        raise ValueError("No resolved MOS diffusion path for that port")
    data = ports[port]
    current_ma = positive(current_ma)
    drop = current_ma * positive(data["max_drop_mv_per_ma"])
    report = dict(
        port=port,
        pdk=metrics["pdk"],
        current_ma=current_ma,
        diffusion_terminals=data["diffusion_terminals"],
        equal_split_max_drop_mv=drop,
        peak_extracted_branch_ma=current_ma * positive(data["peak_branch_ma_per_ma"]),
        em_signoff="NOT RUN",
    )
    # Size the unsplit input, before any fanout. Extracted resistors do
    # not identify individual physical via cuts or routing segments.
    if via_ma is not None:
        report["required_parallel_entry_cuts"] = math.ceil(current_ma / positive(via_ma))
    if metal_ma_um is not None:
        report["required_entry_width_um"] = current_ma / positive(metal_ma_um)
    if drop_mv is not None:
        report["estimated_drop_within_budget"] = drop <= positive(drop_mv)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--current-ma", type=positive, required=True)
    parser.add_argument("--via-ma", type=positive, help="allowed DC current per entry cut")
    parser.add_argument("--metal-ma-um", type=positive, help="allowed DC current per micron")
    parser.add_argument("--drop-mv", type=positive, help="maximum estimated IR drop")
    args = parser.parse_args()
    try:
        report = screen(json.load(sys.stdin), **vars(args))
        print(json.dumps(report, allow_nan=False))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        parser.error(f"Invalid input ({exc})")
    return int(report.get("estimated_drop_within_budget") is False)


if __name__ == "__main__":
    sys.exit(main())
