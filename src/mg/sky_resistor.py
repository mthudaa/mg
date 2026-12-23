"""Explicit, source-bound SKY130 precision-resistor alternatives.

The stock Magic import grows each xpolyterm by 80 nm, then requires
350 nm of remaining resistor. Never change the submitted circuit or
the LVS reference. An alternative is a new circuit for characterization.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict

MODEL = "sky130_fd_pr__res_xhigh_po_5p73"
STOCK_MIN_UM = 0.51
# Nominal small-signal model, sky130_fd_pr__res_xhigh_po__base.model.spice.
# End resistance is in series with the body. No voltage/temperature fitting.
WIDTH = 5.73
END_OHM = -46.62 / WIDTH**2 + 331.73 / WIDTH + 20.576
SHEET_OHM = 2000.0
_LENGTH = re.compile(r"(?i)\bl=(?:0?\.50*|5[Ee]-0?1)$")


def propose(count):
    """Minimize the number of extra parallel units, then the nominal error.

    A 10 nm pitch keeps both edges of a centred resistor on the 5 nm grid.
    Return no proposal if the 2% added-unit or 0.05% resistance-error
    budgets cannot be met. These constrain the proposal, never the input.
    """
    if type(count) is not int or count <= 0:
        return None

    def conductance(length):
        return 1 / (END_OHM + SHEET_OHM * length / WIDTH)

    target = count * conductance(0.50)
    short, long = conductance(STOCK_MIN_UM), conductance(0.52)
    units = math.ceil(target / short)
    if units > count * 1.02:
        return None
    longer = round((units * short - target) / (short - long))
    if not 0 <= longer <= units:
        return None
    shorter = units - longer
    achieved = shorter * short + longer * long
    if abs(target / achieved - 1) > 0.0005:
        return None
    return dict(count_510nm=shorter, count_520nm=longer, original_units=count,
                original_ohm=1 / target, proposed_ohm=1 / achieved)


def alternative(text):
    """Rewrite only literal unit devices in a flat, already checked schematic."""
    lines = text.splitlines()
    groups = defaultdict(list)
    names = set()
    cell = None
    ended = False
    for i, line in enumerate(lines):
        fields = line.split()
        if not fields or fields[0].startswith("*"):
            continue
        name = fields[0].lower()
        if name == ".subckt" and cell is None and len(fields) >= 2:
            cell = fields[1].lower()
            continue
        if not cell or ended:
            return None
        if name == ".ends":
            if len(fields) > 2 or (len(fields) == 2 and fields[1].lower() != cell):
                return None
            ended = True
            continue
        if name.startswith((".", "+")) or name in names:
            return None
        names.add(name)
        if not name.startswith("x") or len(fields) < 5 or fields[4].lower() != MODEL:
            continue
        if not any(_LENGTH.fullmatch(p) for p in fields[5:]):
            continue
        if len(fields) != 7 or not any(re.fullmatch(r"w=5\.730*", p, re.I) for p in fields[5:]):
            return None
        groups[tuple(p.lower() for p in fields[1:4])].append(i)
    if not ended or not groups:
        return None

    banks = []
    for number, (nodes, positions) in enumerate(groups.items()):
        plan = propose(len(positions))
        if not plan:
            return None
        extra = []
        templates = [lines[pos].split() for pos in positions]
        original = [fields[0] for fields in templates]
        for k in range(plan["count_510nm"] + plan["count_520nm"]):
            pos = positions[min(k, len(positions) - 1)]
            fields = templates[min(k, len(templates) - 1)].copy()
            if k >= len(positions):
                name = f"XRMG_BANK_{number}_{k}"
                if name.lower() in names:
                    return None
                fields[0] = name
                extra.append(name)
            fields = [("l=0.51" if k < plan["count_510nm"] else "l=0.52")
                      if p.lower().startswith("l=") else p for p in fields]
            if k < len(positions):
                lines[pos] = " ".join(fields)
            else:
                lines[pos] += "\n" + " ".join(fields)
        banks.append(dict(plan, nodes=nodes, original=original, extra=extra))
    body = "* MG alternative circuit. Recheck capacitance, matching and operating points.\n"
    body += "\n".join(lines) + "\n"
    return body, banks


def offer(text, result, ctx, design=None):
    """Expose a reviewable alternative only. The caller still checks the original."""
    if result.errors:
        return
    if not any(i["code"] == "SKY_POLY_STOCK_LENGTH" for i in result.issues):
        return
    proposal = alternative(text)
    if proposal is None:
        result.issue(
            "RESISTOR_ALTERNATIVE_UNAVAILABLE",
            "No supported parallel bank meets the nominal error and unit-count budgets.",
            severity="warning",
            hint="Use a flat bank with literal 5p73 units, w=5.73 and l=0.50, or review sizing manually.",
        )
        return
    from mg.agent import runio

    source, banks = proposal
    folder = getattr(ctx, "run_dir", None) or runio.new_run_dir("netlist.check", design)
    result.run_dir = runio.rel(folder)
    path = folder / "resistor-alternative.spice"
    report = folder / "resistor-alternative.json"
    info = dict(model=MODEL, banks=banks, applied=False,
                source_sha256=hashlib.sha256(text.encode()).hexdigest(),
                alternative_sha256=hashlib.sha256(source.encode()).hexdigest(),
                basis="Nominal DC estimate only. Recharacterize before using this alternative.")
    path.write_text(source)
    report.write_text(json.dumps(info, indent=2) + "\n")
    result.artifacts.update(resistor_alternative=runio.rel(path), resistor_plan=runio.rel(report))
    result.next.append("Inspect resistor_plan and recheck resistor_alternative as a separate circuit.")


def generate_alternative(args, ctx, generate):
    """Run the ordinary verified pipeline against a new, explicitly requested input."""
    from pathlib import Path

    from mg.agent.envelope import Result
    from mg.agent.handlers.flow import _call

    def reject(message):
        return Result(tool="layout.generate").set("FAIL", message).issue(
            "RESISTOR_ALTERNATIVE_UNAVAILABLE", message,
            hint="Inspect netlist check --resistor-alternative before generating a layout.",
        )

    if not args.get("netlist") or not args.get("verify", True) or any(
        key in args for key in ("design", "top", "spice_units", "model_map", "physical_hierarchy", "pdk_path")
    ):
        return reject("Use an explicit flat SKY130A netlist and verification for the separate circuit.")
    source_args = {key: args[key] for key in ("netlist", "pdk", "components") if key in args}
    check = _call("netlist.check", dict(source_args, resistor_alternative=True), ctx, "original_check")
    if check.status != "PASS" or check.errors:
        failure = reject("Original input failed validation. " + check.summary)
        failure.issues.extend(check.issues)
        return failure
    candidate = check.artifacts.get("resistor_alternative")
    if not candidate:
        return reject("No supported 0.50 um SKY130A 5p73 bank meets the alternative sizing budgets.")

    plan = json.loads(Path(check.artifacts["resistor_plan"]).read_text())
    revised = _call("netlist.check", dict(source_args, netlist=candidate), ctx, "alternative_check")
    if revised.status != "PASS" or revised.errors or any(
        issue["code"] in ("SKY_POLY_LENGTH", "SKY_POLY_STOCK_LENGTH") for issue in revised.issues
    ):
        failure = reject("Alternative failed revalidation. " + revised.summary)
        failure.issues.extend(revised.issues)
        return failure
    if (hashlib.sha256(Path(args["netlist"]).read_text().encode()).hexdigest() != plan["source_sha256"]
            or hashlib.sha256(Path(candidate).read_bytes()).hexdigest() != plan["alternative_sha256"]):
        return reject("Source or proposed input changed during validation.")

    result = generate(dict(args, netlist=candidate), ctx)
    for key in ("resistor_plan", "resistor_alternative"):
        result.artifacts[key] = check.artifacts[key]
    result.metrics["resistor_alternative"] = dict(
        verified_input="alternative", source_sha256=plan["source_sha256"],
        alternative_sha256=plan["alternative_sha256"], original_layout="NOT RUN",
        banks=len(plan["banks"]), added_units=sum(len(b["extra"]) for b in plan["banks"]),
    )
    result.summary = "Alternative circuit only. " + result.summary
    result.issue(
        "REVISED_RESISTOR_BANK", "Resistor lengths and unit counts changed. LVS uses the revised circuit.",
        severity="warning", hint="Inspect resistor_plan and simulate the new circuit before adopting it.",
    )
    return result
