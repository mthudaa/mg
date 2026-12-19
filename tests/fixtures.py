"""Loader for the regression netlists in ``tests/netlists``.

The netlists used to live in a dict inside ``test_all_designs.py``, and the
one that mattered most — the 12-MOS clocked comparator that first exposed
MG's complexity boundary — lived only inside a notebook cell, where it could
not be run by any test and was lost the moment someone edited the notebook.
They are files now so every test, script and notebook reads the same bytes.

Each file keeps the convention the inline designs used: the model library is
the literal placeholder ``{PDK_LIB}``, resolved against the live ``$PDKPATH``
at load time, so no personal path is ever committed.

    from fixtures import load, load_all, names
    netlist = load("cmp_2stage_clk")
"""

import os
from typing import Dict, List

NETLIST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "netlists")


def pdk_lib() -> str:
    """Path to the ngspice model library of the active PDK."""
    pdkpath = os.environ.get("PDKPATH") or os.path.join(
        os.environ.get("PDK_ROOT", os.path.expanduser("~/.volare")),
        os.environ.get("PDK", "gf180mcuD"))
    return os.path.join(pdkpath, "libs.tech", "ngspice", "sm141064.ngspice")


def names() -> List[str]:
    """Every available netlist name, sorted."""
    return sorted(f[:-6] for f in os.listdir(NETLIST_DIR) if f.endswith(".spice"))


def path(name: str) -> str:
    p = os.path.join(NETLIST_DIR, f"{name}.spice")
    if not os.path.isfile(p):
        raise FileNotFoundError(
            f"no regression netlist named {name!r} in {NETLIST_DIR} "
            f"(have: {', '.join(names())})")
    return p


def load(name: str) -> str:
    """The netlist text with ``{PDK_LIB}`` resolved."""
    with open(path(name)) as fh:
        return fh.read().replace("{PDK_LIB}", pdk_lib())


def load_all() -> Dict[str, str]:
    return {n: load(n) for n in names()}


# Explicit external OP drives. These are stimuli, not functional acceptance
# criteria: clocks, oscillation and startup require the electrical regressions.
_NOMINAL_STIMULI = {
    "inverter": ({"in": 0.0}, {}),
    "ota_5t": ({"inp": 1.65, "inn": 1.65, "vb": 0.8}, {}),
    "ota_bb": ({"inp": 1.65, "inm": 1.65, "vb": 0.8, "vbb": 0.0}, {}),
    "rc_filter": ({"vin": 1.0}, {}),
    "ring_osc_3": ({}, {}),
    "strongarm": ({"inp": 1.65, "inn": 1.65, "clk": 0.0}, {}),
    "cmp_2stage_clk": ({"inp": 1.65, "inm": 1.65, "clk": 0.0}, {}),
    "vref_1v2": ({}, {}),
    "vref_cmos_1v2": ({}, {"IBIAS": 20e-6}),
    "vref_bgr_1v2": ({}, {"IBIAS": 20e-6}),
}


def nominal_stimulus(name):
    """Copy the declared nominal external stimulus; never guess missing bias."""
    if name not in _NOMINAL_STIMULI:
        raise ValueError(f"no nominal stimulus declared for fixture {name!r}")
    sources, isources = _NOMINAL_STIMULI[name]
    return {"sources": dict(sources), "isources": dict(isources)}
