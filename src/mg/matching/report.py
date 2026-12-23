"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: One page that says how the matched devices were drawn.

Written next to every layout that has a matched group: which pattern was
chosen, what it leaves under a test gradient, and — when it has been
measured — the offset of the circuit before and after layout.

The gradient numbers and the Monte Carlo numbers sit in the same report and
are deliberately not combined. See :mod:`mg.matching.offset` for why a Monte
Carlo run cannot see a gradient.
"""

import json
import os
from typing import Any, Dict, List, Optional

#: The test gradient every pattern is scored against: a fractional parameter
#: change per micron, and per micron squared. Chosen to be round, not fitted.
TEST_LINEAR_PER_UM = 1e-3
TEST_QUADRATIC_PER_UM2 = 1e-4

CAVEAT = (
    "The gradient columns are estimates from the drawn positions under a "
    "test gradient of 0.1 %/um (linear) and 0.01 %/um^2 (quadratic); they "
    "rank arrangements and are not a prediction in volts. The Monte Carlo "
    "columns use the PDK's device mismatch model, which depends on device "
    "area only: it cannot see position, so it gives the same spread for "
    "any arrangement of the same devices. Neither is a silicon result."
)


def build_report(
    cell: str, metrics: Dict[str, Any], offsets: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """The matching report as a plain dictionary (what the JSON file holds)."""
    arrays = metrics.get("matched_arrays") or {}
    pairs = metrics.get("matching_report") or {}
    gaps = metrics.get("symmetry_pair_gap_um") or {}
    in_arrays = set()
    groups: List[Dict[str, Any]] = []
    for name, a in arrays.items():
        in_arrays.update(a["members"])
        groups.append(
            {
                "devices": list(a["members"]),
                "origin": a["origin"],
                "drawn_as": "unit array",
                "pattern": a["pattern"],
                "grid": a["grid"],
                "units": a["units"],
                "unit_pitch_um": a["unit_pitch_um"],
                "row_pitch_um": a.get("row_pitch_um"),
                "dummy_gates": a["dummy_gates"],
                "shared_island": bool(a["isolated"]),
                "centroid_distance_um": a["centroid_error_um"],
                "second_moment_error_um2": a.get("second_moment_error_um2"),
                "linear_mismatch": a["linear_mismatch_per_1e-3_per_um"],
                "quadratic_mismatch": a["quadratic_mismatch_per_1e-4_per_um2"],
            }
        )
    for key, p in pairs.items():
        devs = key.split("/")
        if in_arrays.intersection(devs):
            continue
        d = float(p.get("centroid_distance_um") or 0.0)
        groups.append(
            {
                "devices": devs,
                "origin": p.get("origin"),
                "drawn_as": "one block per device, side by side",
                "pattern": None,
                "grid": None,
                "units": p.get("units_per_device"),
                "edge_gap_um": gaps.get(key),
                "shared_island": any(
                    set(v) == set(devs) for v in (metrics.get("shared_islands") or {}).values()
                ),
                "centroid_distance_um": d,
                # two blocks, each seeing the gradient at its own centre
                "linear_mismatch": round(TEST_LINEAR_PER_UM * d, 9),
                "quadratic_mismatch": 0.0,
                "array_available": bool(p.get("interleaved_array_available")),
                "array_pattern_available": p.get("best_pattern"),
            }
        )
    report: Dict[str, Any] = {
        "schema": "mg.matching/1",
        "cell": cell,
        "floorplan": metrics.get("floorplan"),
        "local_axes_um": metrics.get("optimization_local_axes") or metrics.get("symmetry_local_axes"),
        "bands": metrics.get("floorplan_bands"),
        "groups": groups,
        "symmetry": {
            k: metrics.get(k)
            for k in (
                "symmetry_pairs",
                "symmetry_on_axis",
                "symmetry_axis_offset_max_um",
                "symmetry_dy_max_um",
                "symmetry_axis_device_offset_max_um",
                "matched_pair_gap_max_um",
            )
            if k in metrics
        },
        "dummy_devices": metrics.get("dummy_devices"),
        "dummy_gates_drawn": metrics.get("dummy_fingers_expected"),
        "dummy_instances": list(metrics.get("dummy_instances") or []),
        "test_gradient": {"linear_per_um": TEST_LINEAR_PER_UM, "quadratic_per_um2": TEST_QUADRATIC_PER_UM2},
        "capacitance_balance": metrics.get("capacitance_balance"),
        "offsets": dict(offsets or {}),
        "caveat": CAVEAT,
    }
    return report


def _mv(v) -> str:
    return "not measured" if v is None else f"{1e3 * float(v):+.3f}"


def render_markdown(report: Dict[str, Any]) -> str:
    out = [f"# Matching report — {report['cell']}", ""]
    if report.get("bands"):
        out += [f"Floorplan: **{report['floorplan']}**, bands top to bottom:", ""]
        out += [f"    {b}" for b in report["bands"]] + [""]
    elif report.get("floorplan"):
        out += [f"Floorplan: **{report['floorplan']}**", ""]
    if report["groups"]:
        out += [
            "## Matched groups",
            "",
            "| Devices | Drawn as | Units | Centroid distance (um) | "
            "Mismatch, linear test gradient | Mismatch, quadratic test gradient |",
            "|---|---|---|---|---|---|",
        ]
        for g in report["groups"]:
            drawn = g["drawn_as"]
            if g.get("grid"):
                drawn = f"unit array, {g['pattern']}: `{' / '.join(g['grid'])}`"
            if g.get("second_moment_error_um2") is not None:
                drawn += f", second moment error {g['second_moment_error_um2']:.6g} um²"
            if g.get("shared_island"):
                drawn += ", one isolation island"
            units = g.get("units")
            if isinstance(units, dict):
                units = " + ".join(str(v) for v in units.values())
            out.append(
                f"| {' / '.join(g['devices'])} | {drawn} | {units} | "
                f"{g['centroid_distance_um']:.3f} | {g['linear_mismatch']:.2e} | "
                f"{g['quadratic_mismatch']:.2e} |"
            )
        out.append("")
        unused = [g for g in report["groups"] if g.get("array_available")]
        for g in unused:
            out.append(
                f"- {' / '.join(g['devices'])} has several units per device and "
                f"could be drawn as `{g['array_pattern_available']}`, but was not."
            )
        if unused:
            out.append("")
    else:
        out += ["No matched group in this design.", ""]
    sym = report.get("symmetry") or {}
    if sym:
        out += ["## Symmetry, measured on the placed layout", ""]
        labels = {
            "symmetry_pairs": "mirror pairs",
            "symmetry_on_axis": "devices on the axis",
            "symmetry_axis_offset_max_um": "worst pair-midpoint offset from the axis (um)",
            "symmetry_dy_max_um": "worst vertical misalignment in a pair (um)",
            "symmetry_axis_device_offset_max_um": "worst offset of an axis device (um)",
            "matched_pair_gap_max_um": "largest gap inside a matching-critical pair (um)",
        }
        out += [f"- {labels[k]}: {v}" for k, v in sym.items()] + [""]
    out += [f"Dummy gates drawn: {report.get('dummy_gates_drawn', 0)}.", ""]
    if report.get("dummy_instances"):
        out += [
            f"The {len(report['dummy_instances'])} dummy gates are listed in the "
            "schematic netlist (`XDUMMY_*`, D=G=S=B on the bulk net), and LVS "
            "compares them explicitly.",
            "",
        ]
    bal = report.get("capacitance_balance")
    if bal and (bal.get("pairs") or bal.get("not_compared")):
        out += [
            "## Extracted capacitance balance",
            "",
            "The opposite-switching estimate assumes equal swings in opposite directions "
            "and quiet third nets.",
            "",
        ]
        if bal.get("pairs"):
            out += [
                "| Mirror nets | Total C (fF) | Difference | Most unequal coupling |",
                "|---|---|---|---|",
            ]
            for p in bal["pairs"]:
                worst = p["unequal_coupling"][0] if p["unequal_coupling"] else None
                agg = (
                    "—"
                    if worst is None
                    else f"{worst['net']}: {1e15 * worst['to_first_f']:.2f} vs "
                    f"{1e15 * worst['to_second_f']:.2f} fF"
                )
                out.append(
                    f"| {p['nets'][0]} / {p['nets'][1]} | "
                    f"{1e15 * p['total_f'][0]:.2f} / {1e15 * p['total_f'][1]:.2f} | "
                    f"{100 * p['relative']:+.1f}% | {agg} |"
                )
            out.append("")
            for pair in bal["pairs"]:
                if pair.get("opposite_switching_f"):
                    values = " / ".join(f"{v * 1e15:.2f}" for v in pair["opposite_switching_f"])
                    out.append(f"- {' / '.join(pair['nets'])} under opposite switching loads {values} fF.")
            out.append("")
        if bal.get("not_compared"):
            names = ", ".join("/".join(p) for p in bal["not_compared"])
            out += [f"Not compared (the names do not survive extraction): {names}.", ""]
    offs = report.get("offsets") or {}
    if offs:
        out += [
            "## Input offset",
            "",
            "| Netlist | Method | Systematic (mV) | Monte Carlo mean (mV) | "
            "Monte Carlo sigma (mV) | Runs | Seeds |",
            "|---|---|---|---|---|---|---|",
        ]
        for label, o in offs.items():
            mc = o.get("monte_carlo") or {}
            seeds = f"{mc['seed_first']}–{mc['seed_last']}" if mc.get("runs") else "—"
            runs = f"{mc.get('n', 0)} of {mc['runs']}" if mc.get("runs") else "0"
            out.append(
                f"| {label} | {o.get('kind')} | {_mv(o.get('systematic_v'))} | "
                f"{_mv(mc.get('mean_v'))} | {_mv(mc.get('sigma_v')).lstrip('+')} | "
                f"{runs} | {seeds} |"
            )
        out.append("")
        for label, o in offs.items():
            if o.get("status") != "PASS":
                out.append(f"- {label}: **{o.get('status')}** — {o.get('message', '')}")
            observed = (o.get("monte_carlo") or {}).get("offset_yield")
            if observed and observed.get("runs"):
                out.append(
                    f"- {label} sample yield at ±{1e3 * observed['limit_v']:.3f} mV "
                    f"ranges from {observed['lower']:.1%} to {observed['upper']:.1%} "
                    f"with {observed['unresolved']} unresolved trials."
                )
            if o.get("resolution_v"):
                out.append(
                    f"- {label}: resolution {1e3 * o['resolution_v']:.2f} mV per "
                    f"clock cycle of the input ramp."
                )
        out.append("")
    else:
        out += ["## Input offset", "", "Not measured.", ""]
    out += [report["caveat"], ""]
    return "\n".join(out)


def write_report(
    outdir: str, cell: str, metrics: Dict[str, Any], offsets: Optional[Dict[str, Any]] = None
) -> Dict[str, str]:
    """Write ``<cell>.matching.json`` and ``<cell>.matching.md`` to ``outdir``."""
    report = build_report(cell, metrics, offsets)
    paths = {
        "json": os.path.join(outdir, f"{cell}.matching.json"),
        "md": os.path.join(outdir, f"{cell}.matching.md"),
    }
    with open(paths["json"], "w") as f:
        json.dump(report, f, indent=2, default=str)
    with open(paths["md"], "w") as f:
        f.write(render_markdown(report))
    return paths


def add_offsets(outdir: str, cell: str, offsets: Dict[str, Any]) -> Dict[str, str]:
    """Merge measured offsets into an existing report and rewrite both files.

    ``offsets`` maps a label (``"pre-layout schematic"``, ``"post-layout,
    extracted"``) to a result of :mod:`mg.matching.offset`.
    """
    path = os.path.join(outdir, f"{cell}.matching.json")
    with open(path) as f:
        report = json.load(f)
    report.setdefault("offsets", {}).update(offsets)
    with open(path, "w") as f:
        json.dump(report, f, indent=2, default=str)
    md = os.path.join(outdir, f"{cell}.matching.md")
    with open(md, "w") as f:
        f.write(render_markdown(report))
    return {"json": path, "md": md}
