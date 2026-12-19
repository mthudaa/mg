"""Emit GF180 Hybrid fixture inputs for the four AMS8 LibreLane examples."""

import argparse
import json
from pathlib import Path

from mg.ams_examples import dac8, pll, sar8, serdes8, hybrid_composition

SPICE = Path(__file__).resolve().parent / "spice"
SYSTEMS = {
    "sar": (sar8, ("sample_hold", "cdac8", "strongarm")),
    "dac": (dac8, ("r2r8",)),
    "pll": (pll, ("charge_pump", "loop_vco")),
    "serdes": (serdes8, ("inverter",)),
}


def hints(name):
    pins = json.loads((SPICE / f"{name}.json").read_text())["pins"]
    directions = {p: spec["direction"] for p, spec in pins.items() if p not in ("vdd", "vss")}
    options = dict(routing_style="hybrid", composition_pins=directions,
                   isolation="dnwell" if name in ("strongarm", "inverter") else "auto")
    if name == "charge_pump":
        options["passive_placement"] = {"allowed_regions": ["left", "right"]}
    return options


def ladder():
    """Give the passive ladder a physical VDD well tie for the two-rail interface."""
    source = (SPICE / "r2r8.spice").read_text()
    if source.count(".subckt r2r8 vss ") != 1 or source.count(".ends") != 1:
        raise ValueError("Expected a single VSS-only R–2R ladder")
    return source.replace(".subckt r2r8 vss ", ".subckt r2r8 vdd vss ").replace(
        ".ends", "* Quiet PMOS dummy ties the macro N-well to its explicit VDD port.\n"
        "XMDUMMY vdd vdd vdd vdd pfet_03v3 L=1u W=2u nf=1\n.ends")


def composition(name, manifests):
    make, cells = SYSTEMS[name]
    if len(manifests) != len(cells):
        raise ValueError(f"Expected manifests in this order: {', '.join(cells)}")
    return hybrid_composition(make(*manifests))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--hints", choices=sorted(c for _, cells in SYSTEMS.values() for c in cells))
    mode.add_argument("--ladder", action="store_true")
    mode.add_argument("--composition", choices=SYSTEMS)
    parser.add_argument("manifests", nargs="*")
    args = parser.parse_args()
    if args.composition:
        print(json.dumps(composition(args.composition, args.manifests), indent=2))
    elif args.ladder:
        print(ladder(), end="")
    else:
        print(json.dumps(hints(args.hints)))
