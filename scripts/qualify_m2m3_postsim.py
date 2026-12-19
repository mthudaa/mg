#!/usr/bin/env python3
"""Pre-layout vs post-layout (extracted) simulation of the native M2/M3 MIM designs.

For each of rc_filter_m2m3, pll_lf, vco_stage_c and ring3_c and for both routing
variants (``default`` and ``m4only`` = Metal1-4 routing) this simulates the
schematic netlist and the Magic-extracted netlist side by side with the MG
simulation stack (``mg.analysis.Testbench`` -> ``mg.simulation.run_spice``)
and compares them:

* rc_filter_m2m3  AC: transfer vout/vin, -3 dB frequency and phase there.
* pll_lf          AC: admittance at the control node -> low/high-frequency
                  capacitance, series resistance, zero frequency, C1.
* vco_stage_c     transient: tpHL / tpLH of the current-starved stage, average
                  and quiescent supply current, initial output level.
* ring3_c         transient: oscillation frequency, supply current, start-up
                  (kicked at every corner, natural at typical only).

Conditions: typical 27 C for both variants; ss/ff x -40/125 C for ``m4only``.

Acceptance per case (see ``judge``): both simulations ran, the extracted device
inventory equals the schematic (including every M2/M3 MIM with the same
c_width/c_length), and the post/pre deviation of the primary metric is
(a) <= 10 % and (b) explained by the extracted parasitic capacitance
(first-order prediction within 3 percentage points). A deviation above 10 %
is PARTIAL (up to 30 %) or FAIL (above 30 %), never PASS. A case that is not
explained is PARTIAL. Statuses: PASS, FAIL, PARTIAL, NOT RUN, NOT AVAILABLE.

The extracted MIM device is the PDK model driven by the extracted c_width and
c_length, so its capacitance matches the schematic whenever those match; the
script verifies the parameters AND simulates the model capacitance of both.
It does not measure the drawn plate area independently of Magic.

Output (never overwritten; a new timestamped directory per run):
  <out>/summary.json, <out>/summary.md, <out>/runs/<design>/<variant>/<cond>/{pre,post}

Example:
  .venv/bin/python scripts/qualify_m2m3_postsim.py
  .venv/bin/python scripts/qualify_m2m3_postsim.py --designs rc_filter_m2m3 --variants default
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PASS, FAIL, PARTIAL, NOT_RUN, NOT_AVAILABLE = "PASS", "FAIL", "PARTIAL", "NOT RUN", "NOT AVAILABLE"

TOL_PASS = 0.10  # |post/pre - 1| above this is never PASS
TOL_FAIL = 0.30  # above this it is FAIL
TOL_EXPLAIN = 0.03  # |measured - predicted| deviation, absolute fraction
SUPPLIES = ("vdd", "vss", "gnd", "vsubs")
VDD = 3.3
BIAS_VBN, BIAS_VBP = 1.0, 2.0
MIN_MEM_KB = 3_000_000

TYPICAL = [("typical", 27.0)]
CORNERS = TYPICAL + [("ss", -40.0), ("ss", 125.0), ("ff", -40.0), ("ff", 125.0)]
VARIANT_CONDITIONS = {"default": TYPICAL, "m4only": CORNERS}


# ═══════════════════════════ pure helpers (unit tested) ═══════════════════════════

_SI = {
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "a": 1e-18,
}
_NUM_RE = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)([a-zA-Z]*)$")


def spice_number(text: str) -> float:
    """``5n`` -> 5e-09, ``1.5meg`` -> 1.5e6, ``0.2f`` -> 2e-16, ``3`` -> 3."""
    m = _NUM_RE.match(str(text).strip())
    if not m:
        raise ValueError(f"not a SPICE number: {text!r}")
    suffix = m.group(2).lower()
    if not suffix:
        return float(m.group(1))
    if suffix.startswith("meg"):
        return float(m.group(1)) * 1e6
    if suffix[0] in _SI:
        return float(m.group(1)) * _SI[suffix[0]]
    return float(m.group(1))  # a unit like V or F with no multiplier


def parse_scale(text: str) -> Optional[float]:
    """The value of ``.option scale=...`` or None."""
    m = re.search(r"^\s*\.opt(?:ion|ions)?\s+.*?\bscale\s*=\s*(\S+)", text, re.I | re.M)
    if not m:
        return None
    try:
        return spice_number(m.group(1))
    except ValueError:
        return None


def _logical_lines(text: str) -> List[str]:
    out: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "*;":
            continue
        if line[0] == "+" and out:
            out[-1] += " " + line[1:].strip()
        else:
            out.append(line)
    return out


def _subckt_lines(text: str, cell: Optional[str]) -> List[str]:
    """Element lines of ``.subckt cell`` (the first one if ``cell`` is None)."""
    inside, body = False, []
    for line in _logical_lines(text):
        low = line.lower()
        if low.startswith(".subckt"):
            name = line.split()[1] if len(line.split()) > 1 else ""
            inside = cell is None or name.lower() == cell.lower()
            if inside and body:
                break
            continue
        if low.startswith(".ends"):
            if inside:
                break
            continue
        if inside and not line.startswith("."):
            body.append(line)
    return body


def subckt_ports(text: str, cell: str) -> List[str]:
    for line in _logical_lines(text):
        parts = line.split()
        if len(parts) > 1 and parts[0].lower() == ".subckt" and parts[1].lower() == cell.lower():
            ports = []
            for tok in parts[2:]:
                if "=" in tok:
                    break
                ports.append(tok)
            return ports
    raise ValueError(f".subckt {cell} not found")


def subckt_devices(text: str, cell: Optional[str] = None) -> List[dict]:
    """``X`` instances of a subcircuit: name, nodes, model and raw params."""
    devs = []
    for line in _subckt_lines(text, cell):
        if line[0] not in "Xx":
            continue
        toks = line.split()
        pidx = next((i for i, t in enumerate(toks) if "=" in t), len(toks))
        head, params = toks[1:pidx], {}
        if not head:
            continue
        for t in toks[pidx:]:
            if "=" in t:
                k, v = t.split("=", 1)
                params[k.lower()] = v
        devs.append({"name": toks[0], "nodes": head[:-1], "model": head[-1].lower(), "params": params})
    return devs


_GEOM = ("w", "l", "r_width", "r_length", "c_width", "c_length")


def device_key(dev: dict, scale: Optional[float]) -> tuple:
    """Hashable identity of a device: model, geometry in nm, nf*m.

    Unitless geometry is multiplied by the ``.option scale`` of its netlist
    (Magic writes ``w=800 l=100`` with ``scale=5n``); values with a suffix are
    used as written.
    """
    geo = []
    for k in _GEOM:
        if k not in dev["params"]:
            continue
        raw = dev["params"][k]
        v = spice_number(raw)
        if scale and re.fullmatch(r"[-+]?[\d.]+(?:[eE][-+]?\d+)?", raw.strip()):
            v *= scale
        geo.append((k, int(round(v * 1e9))))
    mult = int(round(spice_number(dev["params"].get("nf", "1")))) * int(
        round(spice_number(dev["params"].get("m", "1")))
    )
    return (dev["model"], tuple(geo), mult)


def compare_devices(
    pre: Sequence[dict],
    post: Sequence[dict],
    pre_scale: Optional[float] = None,
    post_scale: Optional[float] = None,
) -> dict:
    """Multiset comparison of schematic and extracted devices."""

    def count(devs, scale):
        c: Dict[tuple, int] = {}
        for d in devs:
            k = device_key(d, scale)
            c[k] = c.get(k, 0) + 1
        return c

    a, b = count(pre, pre_scale), count(post, post_scale)
    missing = [{"key": list(map(str, k)), "n": a[k] - b.get(k, 0)} for k in a if a[k] > b.get(k, 0)]
    extra = [{"key": list(map(str, k)), "n": b[k] - a.get(k, 0)} for k in b if b[k] > a.get(k, 0)]
    return {
        "ok": not missing and not extra,
        "schematic_devices": len(pre),
        "extracted_devices": len(post),
        "missing": missing,
        "extra": extra,
    }


_M2M3_RE = re.compile(r"^cap_mim_\d?f\d_m2m3_noshield$", re.I)


def mim_devices(devs: Sequence[dict]) -> List[dict]:
    return [d for d in devs if d["model"].startswith("cap_mim_")]


def all_m2m3(devs: Sequence[dict]) -> bool:
    m = mim_devices(devs)
    return bool(m) and all(_M2M3_RE.match(d["model"]) for d in m)


def parasitic_caps(text: str, cell: Optional[str] = None) -> List[Tuple[str, str, str, float]]:
    """``C`` elements of a subcircuit as (name, a, b, farads)."""
    out = []
    for line in _subckt_lines(text, cell):
        if line[0] not in "Cc":
            continue
        toks = line.split()
        if len(toks) < 4:
            continue
        try:
            out.append((toks[0], toks[1], toks[2], spice_number(toks[3])))
        except ValueError:
            continue
    return out


def node_parasitic(caps: Sequence[Tuple[str, str, str, float]], node: str) -> float:
    """Sum of capacitance of every parasitic element touching ``node``."""
    return sum(c for _, a, b, c in caps if (a == node) != (b == node))


def lf_ground_parasitic(
    caps: Sequence[Tuple[str, str, str, float]], supplies: Sequence[str] = SUPPLIES
) -> float:
    """Capacitance that loads a node that moves with the stimulus at low
    frequency: elements from a signal net to a supply net count in full,
    signal-to-signal and supply-to-supply elements count zero."""
    sup = {s.lower() for s in supplies}
    total = 0.0
    for _, a, b, c in caps:
        if (a.lower() in sup) != (b.lower() in sup):
            total += c
    return total


# ── waveform helpers ──


def crossings(x: Sequence[float], y: Sequence[float], level: float, edge: str) -> List[float]:
    """All x where y crosses ``level`` ('rise' or 'fall'), linearly interpolated."""
    out = []
    for i in range(1, min(len(x), len(y))):
        a, b = y[i - 1], y[i]
        if (edge == "rise" and a < level <= b) or (edge == "fall" and a > level >= b):
            t = 0.0 if b == a else (level - a) / (b - a)
            out.append(x[i - 1] + t * (x[i] - x[i - 1]))
    return out


def avg_over(x: Sequence[float], y: Sequence[float], t0: float, t1: float) -> Optional[float]:
    """Trapezoidal mean of y on [t0, t1]; None if the window has no data."""
    if t1 <= t0:
        return None
    area, span = 0.0, 0.0
    for i in range(1, len(x)):
        a, b = max(x[i - 1], t0), min(x[i], t1)
        if b <= a:
            continue
        ya = y[i - 1] + (y[i] - y[i - 1]) * (a - x[i - 1]) / (x[i] - x[i - 1])
        yb = y[i - 1] + (y[i] - y[i - 1]) * (b - x[i - 1]) / (x[i] - x[i - 1])
        area += 0.5 * (ya + yb) * (b - a)
        span += b - a
    return area / span if span > 0 else None


def propagation_delays(t, vin, vout, vdd: float, window=None) -> dict:
    """50 % delays of an inverting stage: tpHL (in rise -> out fall) and tpLH.

    ``window`` limits the search to (t0, t1). Uses the first in-edge of each
    polarity and the first output edge after it.
    """
    mid = vdd / 2.0
    lo, hi = window if window else (-math.inf, math.inf)
    in_r = [c for c in crossings(t, vin, mid, "rise") if lo <= c <= hi]
    in_f = [c for c in crossings(t, vin, mid, "fall") if lo <= c <= hi]
    out_f = crossings(t, vout, mid, "fall")
    out_r = crossings(t, vout, mid, "rise")

    def first_after(edges, start, stop):
        for e in edges:
            if e > start and (stop is None or e < stop):
                return e
        return None

    res = {"tpHL": None, "tpLH": None}
    if in_r:
        nxt = next((c for c in in_f if c > in_r[0]), None)
        e = first_after(out_f, in_r[0], nxt)
        if e is not None:
            res["tpHL"] = e - in_r[0]
    if in_f:
        nxt = next((c for c in in_r if c > in_f[0]), None)
        e = first_after(out_r, in_f[0], nxt)
        if e is not None:
            res["tpLH"] = e - in_f[0]
    vals = [v for v in res.values() if v is not None]
    res["tp_avg"] = sum(vals) / len(vals) if len(vals) == 2 else None
    return res


def oscillation(
    t, v, level: float, min_cycles: int = 6, agree: float = 0.05, t_after: float = 0.0, last: int = 4
) -> dict:
    """Frequency, cycle count, onset and swing of a (nearly) periodic signal.

    The rising crossings after ``t_after`` give the periods. Onset is the
    first crossing from which every later period agrees with the final period
    within ``agree``. ``osc`` is False unless at least ``min_cycles`` periods
    exist and the last ``last`` periods agree.
    """
    rises = [c for c in crossings(t, v, level, "rise") if c >= t_after]
    res = {
        "osc": False,
        "n_rises": len(rises),
        "freq_hz": None,
        "period_s": None,
        "onset_s": None,
        "period_spread": None,
        "vmin": None,
        "vmax": None,
    }
    if len(rises) < min_cycles + 1:
        return res
    periods = [b - a for a, b in zip(rises, rises[1:])]
    tail = periods[-last:]
    ref = statistics.median(tail)
    spread = (max(tail) - min(tail)) / ref if ref else math.inf
    res["period_s"], res["freq_hz"] = ref, 1.0 / ref
    res["period_spread"] = spread
    res["osc"] = spread <= agree
    onset = None
    for i in range(len(periods)):
        if all(abs(p - ref) <= agree * ref for p in periods[i:]):
            onset = rises[i]
            break
    res["onset_s"] = onset
    seg = [y for x, y in zip(t, v) if x >= rises[-2]]
    if seg:
        res["vmin"], res["vmax"] = min(seg), max(seg)
    return res


def three_db_frequency(freq, mag) -> Optional[float]:
    """First frequency where |H| falls 3 dB below its first value (log-f interpolation)."""
    if not freq or not mag or mag[0] <= 0:
        return None
    target = mag[0] / math.sqrt(2.0)
    for i in range(1, len(mag)):
        if mag[i] <= target < mag[i - 1]:
            a, b = mag[i - 1], mag[i]
            f = (target - a) / (b - a) if b != a else 0.0
            return 10 ** (math.log10(freq[i - 1]) + f * (math.log10(freq[i]) - math.log10(freq[i - 1])))
    return None


def value_at(freq, series, f0) -> Optional[float]:
    """Series value at f0 by linear interpolation in log f."""
    if not freq or f0 < freq[0] or f0 > freq[-1]:
        return None
    for i in range(1, len(freq)):
        if freq[i] >= f0:
            if freq[i] == freq[i - 1]:
                return series[i]
            fr = (math.log10(f0) - math.log10(freq[i - 1])) / (math.log10(freq[i]) - math.log10(freq[i - 1]))
            return series[i - 1] + fr * (series[i] - series[i - 1])
    return series[-1]


def rc_ac_metrics(freq, re_, im_) -> dict:
    """-3 dB frequency, DC gain and phase at the corner of a transfer function."""
    mag = [math.hypot(a, b) for a, b in zip(re_, im_)]
    f3 = three_db_frequency(freq, mag)
    phase = None
    if f3 is not None:
        pr, pi = value_at(freq, re_, f3), value_at(freq, im_, f3)
        phase = math.degrees(math.atan2(pi, pr))
    return {"gain_lf": mag[0] if mag else None, "f3db_hz": f3, "phase_at_f3db_deg": phase}


def admittance_metrics(freq, i_re, i_im, f_lo=1e3, f_r=1e7, f_hi=1e8) -> dict:
    """Series-RC-with-shunt-C admittance Y = jwC2 + 1/(R + 1/jwC1).

    ``i_*`` is the current of the AC voltage source (SPICE sign: delivered
    current is negative), so Y = -I. Returns the low-frequency capacitance
    (C1 + C2), the high-frequency capacitance (C2), R from Re(Y) on its
    plateau, the zero frequency (Re(Y) = half of the plateau, where
    w*R*C1 = 1) and C1 derived from them.
    """
    yre = [-a for a in i_re]
    yim = [-b for b in i_im]

    def ceff(f0):
        im = value_at(freq, yim, f0)
        return None if im is None else im / (2 * math.pi * f0)

    g_plateau = value_at(freq, yre, f_r)
    out = {
        "c_low_f": ceff(f_lo),
        "c_high_f": ceff(f_hi),
        "r_ohm": (1.0 / g_plateau) if g_plateau else None,
        "fz_hz": None,
        "c1_f": None,
    }
    if g_plateau:
        half = g_plateau / 2.0
        for i in range(1, len(freq)):
            if yre[i - 1] < half <= yre[i]:
                fr = (half - yre[i - 1]) / (yre[i] - yre[i - 1])
                out["fz_hz"] = 10 ** (
                    math.log10(freq[i - 1]) + fr * (math.log10(freq[i]) - math.log10(freq[i - 1]))
                )
                break
        if out["fz_hz"] and out["r_ohm"]:
            out["c1_f"] = 1.0 / (2 * math.pi * out["fz_hz"] * out["r_ohm"])
    return out


def deviation(pre: Optional[float], post: Optional[float]) -> Optional[float]:
    if pre is None or post is None or pre == 0:
        return None
    return post / pre - 1.0


def judge(
    sim_ok: bool, inventory_ok: bool, dev: Optional[float], pred_dev: Optional[float]
) -> Tuple[str, List[str]]:
    """Status and reasons for one case (see the module docstring)."""
    reasons: List[str] = []
    if not sim_ok:
        return FAIL, ["a simulation produced no usable data"]
    if not inventory_ok:
        return FAIL, ["extracted device inventory differs from the schematic"]
    if dev is None:
        return FAIL, ["primary metric not measurable"]
    if abs(dev) > TOL_FAIL:
        return FAIL, [f"primary deviation {dev:+.1%} exceeds {TOL_FAIL:.0%}"]
    status = PASS
    if abs(dev) > TOL_PASS:
        status = PARTIAL
        reasons.append(f"primary deviation {dev:+.1%} exceeds {TOL_PASS:.0%}")
    if pred_dev is None:
        status = PARTIAL if status == PASS else status
        reasons.append("no parasitic prediction available")
    elif abs(dev - pred_dev) > TOL_EXPLAIN:
        status = PARTIAL
        reasons.append(
            f"deviation {dev:+.2%} not explained by extracted parasitics "
            f"(predicted {pred_dev:+.2%}, tolerance {TOL_EXPLAIN:.0%} points)"
        )
    return status, reasons


def combine_status(statuses: Sequence[str]) -> str:
    s = list(statuses)
    if not s:
        return NOT_RUN
    if FAIL in s:
        return FAIL
    if PARTIAL in s or NOT_RUN in s or NOT_AVAILABLE in s:
        return PARTIAL
    return PASS


def _fmt(v, fmt="{:.4g}"):
    return "-" if v is None else fmt.format(v)


def render_markdown(summary: dict) -> str:
    lines = [
        f"# M2/M3 MIM post-layout simulation  ({summary['created']})",
        "",
        f"Overall: **{summary['status']}**  ({', '.join(f'{k} {v}' for k, v in summary['counts'].items())})",
        "",
        f"Run root: `{summary['run_root']}`  |  ngspice: {summary.get('ngspice', '?')}",
        "",
        "## Per design and variant",
        "",
        "| design | variant | devices | MIM (M2/M3) | C_mim sch / ext (fF) | parasitic C total (fF) |",
        "|---|---|---|---|---|---|",
    ]
    for key, d in summary["variants"].items():
        inv = d.get("inventory", {})
        mims = d.get("mim", [])
        c = (
            "; ".join(f"{_fmt(m['c_schematic_f'] * 1e15)} / {_fmt(m['c_extracted_f'] * 1e15)}" for m in mims)
            or "-"
        )
        lines.append(
            f"| {d['design']} | {d['variant']} | {inv.get('extracted_devices', '-')}"
            f"/{inv.get('schematic_devices', '-')} {'ok' if inv.get('ok') else 'MISMATCH'} | "
            f"{len(mims)} {'M2/M3' if d.get('all_m2m3') else 'NOT M2/M3'} | {c} | "
            f"{_fmt(d.get('parasitic_total_f', 0) * 1e15)} |"
        )
    lines += [
        "",
        "## Cases",
        "",
        "| design | variant | corner | T (C) | primary metric | pre | post | dev | predicted | status |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for c in summary["cases"]:
        pm = c.get("primary_metric", "-")
        lines.append(
            f"| {c['design']} | {c['variant']} | {c['corner']} | {c['temp_c']:g} | {pm} | "
            f"{_fmt(c.get('pre', {}).get(pm))} | {_fmt(c.get('post', {}).get(pm))} | "
            f"{_fmt(c.get('dev'), '{:+.2%}')} | {_fmt(c.get('pred_dev'), '{:+.2%}')} | "
            f"{c['status']} |"
        )
        for r in c.get("reasons", []):
            lines.append(f"|  |  |  |  | note: {r} |  |  |  |  |  |")
    lines += ["", "## Secondary metrics (post vs pre)", ""]
    for c in summary["cases"]:
        sec = c.get("secondary", {})
        if not sec:
            continue
        lines.append(
            f"* {c['design']} / {c['variant']} / {c['corner']} {c['temp_c']:g} C: "
            + ", ".join(
                f"{k} {_fmt(v['pre'])} -> {_fmt(v['post'])} ({_fmt(v['dev'], '{:+.2%}')})"
                for k, v in sec.items()
            )
        )
    lines += ["", "## Notes", ""] + [f"* {n}" for n in summary.get("notes", [])]
    return "\n".join(lines) + "\n"


# ═══════════════════════════ simulation (needs ngspice + PDK) ═══════════════════════════


def _available_kb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 1 << 40


def wait_for_memory(min_kb: int = MIN_MEM_KB, timeout_s: float = 900.0) -> int:
    t0 = time.time()
    while _available_kb() < min_kb:
        if time.time() - t0 > timeout_s:
            raise RuntimeError(f"MemAvailable stayed below {min_kb} kB for {timeout_s:.0f} s")
        time.sleep(10)
    return _available_kb()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _testbench(netlist: str, cell: str, corner: str, temp: float, workdir: Path, **kw):
    from mg.analysis import Testbench

    return Testbench(netlist, cell, pdk="gf180mcuD", corner=corner, temp=temp, workdir=str(workdir), **kw)


def sim_rc_filter(netlist, cell, corner, temp, wd) -> dict:
    tb = _testbench(
        netlist,
        cell,
        corner,
        temp,
        wd,
        supplies={"vdd": VDD, "vss": 0.0},
        sources={"vin": "DC 1.65"},
        probes=["vout"],
    )
    r = tb.ac(1e6, 1e12, points=60, ac_node="vin")
    if not r.ok:
        return {"ok": False, "error": (r.stdout or r.stderr)[-400:]}
    m = rc_ac_metrics(r.x, r.get("vout.re"), r.get("vout.im"))
    m["ok"] = m["f3db_hz"] is not None
    return m


def sim_pll_lf(netlist, cell, corner, temp, wd) -> dict:
    tb = _testbench(
        netlist,
        cell,
        corner,
        temp,
        wd,
        supplies={"vdd": VDD, "vss": 0.0},
        sources={"vctrl": "DC 1.65"},
        probes=["i(Vsrc0)"],
    )
    r = tb.ac(1e2, 1e10, points=60, ac_node="vctrl")
    if not r.ok:
        return {"ok": False, "error": (r.stdout or r.stderr)[-400:]}
    m = admittance_metrics(r.x, r.get("i(Vsrc0).re"), r.get("i(Vsrc0).im"))
    m["ok"] = all(m[k] is not None for k in ("c_low_f", "c_high_f", "r_ohm", "fz_hz"))
    return m


# Window long enough for >= 6 periods at the slowest corner (ss, -40 C: ~1 us period;
# the first run with 6 us gave only 6 rising edges for the slower extracted ring).
RING_STOP = "10u"
VCO_PULSE = f"PULSE(0 {VDD} 100n 1n 1n 600n 1200n)"


def sim_vco_stage(netlist, cell, corner, temp, wd) -> dict:
    tb = _testbench(
        netlist,
        cell,
        corner,
        temp,
        wd,
        supplies={"vdd": VDD, "vss": 0.0},
        sources={"in": VCO_PULSE, "vbp": BIAS_VBP, "vbn": BIAS_VBN},
        probes=["out", "in", "i(Vsupply0)"],
    )
    r = tb.tran("0.5n", "2.6u")
    if not r.ok:
        return {"ok": False, "error": (r.stdout or r.stderr)[-400:]}
    t, vo, vi, isup = r.x, r.get("out"), r.get("in"), r.get("i(Vsupply0)")
    d = propagation_delays(t, vi, vo, VDD)
    iq = avg_over(t, [-i for i in isup], 50e-9, 95e-9)
    idyn = avg_over(t, [-i for i in isup], 1300e-9, 2500e-9)
    v_init = avg_over(t, vo, 50e-9, 95e-9)
    m = {
        "tpHL_s": d["tpHL"],
        "tpLH_s": d["tpLH"],
        "tp_avg_s": d["tp_avg"],
        "i_avg_a": idyn,
        "i_quiescent_a": iq,
        "out_initial_v": v_init,
    }
    m["ok"] = d["tp_avg"] is not None and idyn is not None
    return m


def sim_ring(netlist, cell, corner, temp, wd, kick: bool = True, stop: str = RING_STOP) -> dict:
    extra = ["Vfb out in 0"]
    if kick:
        extra.append("Ikick 0 out PULSE(0 100u 20n 1n 1n 5n 1)")
    tb = _testbench(
        netlist,
        cell,
        corner,
        temp,
        wd,
        supplies={"vdd": f"PWL(0 0 10n {VDD})", "vss": 0.0},
        sources={"vbp": BIAS_VBP, "vbn": BIAS_VBN},
        probes=["out", "i(Vsupply0)"],
        extra_lines=extra,
    )
    r = tb.tran("0.5n", stop)
    if not r.ok:
        return {"ok": False, "error": (r.stdout or r.stderr)[-400:]}
    t, vo, isup = r.x, r.get("out"), r.get("i(Vsupply0)")
    osc = oscillation(t, vo, VDD / 2.0, t_after=30e-9)
    m = {
        "osc": osc["osc"],
        "n_rises": osc["n_rises"],
        "freq_hz": osc["freq_hz"],
        "period_spread": osc["period_spread"],
        "onset_s": osc["onset_s"],
        "vmin_v": osc["vmin"],
        "vmax_v": osc["vmax"],
        "i_avg_a": None,
    }
    rises = [c for c in crossings(t, vo, VDD / 2.0, "rise") if c >= 30e-9]
    if len(rises) >= 4:
        m["i_avg_a"] = avg_over(t, [-i for i in isup], rises[-4], rises[-1])
    m["ok"] = bool(osc["osc"]) and m["i_avg_a"] is not None
    if not m["ok"]:
        m["error"] = (
            f"no established oscillation in {stop}: {osc['n_rises']} rising edges, "
            f"last-period spread {osc['period_spread']}"
        )
    return m


def mim_capacitance(
    model: str, w_um: float, l_um: float, corner: str, temp: float, wd: Path
) -> Optional[float]:
    """Capacitance of one PDK MIM model at 1 MHz from an ngspice AC run."""
    nl = f".subckt capprobe a b\nXC1 a b {model} c_width={w_um:g}u c_length={l_um:g}u\n.ends capprobe\n"
    tb = _testbench(
        nl, "capprobe", corner, temp, wd, supplies={"b": 0.0}, sources={"a": "DC 0"}, probes=["i(Vsrc0)"]
    )
    r = tb.ac(1e6, 1e6, points=1, ac_node="a")
    if not r.ok:
        return None
    im = r.get("i(Vsrc0).im")[0]
    return abs(im) / (2 * math.pi * r.x[0])


def mim_um(dev: dict, scale: Optional[float]) -> Tuple[float, float]:
    def val(k):
        raw = dev["params"][k]
        v = spice_number(raw)
        if scale and re.fullmatch(r"[-+]?[\d.]+(?:[eE][-+]?\d+)?", raw.strip()):
            v *= scale
        return v * 1e6

    return val("c_width"), val("c_length")


# ═══════════════════════════ per-design recipes ═══════════════════════════

DESIGNS = {
    "rc_filter_m2m3": {
        "cell": "rc_filter",
        "sim": sim_rc_filter,
        "primary": "f3db_hz",
        "secondary": ["gain_lf", "phase_at_f3db_deg"],
        "kind": "ac",
    },
    "pll_lf": {
        "cell": "pll_lf",
        "sim": sim_pll_lf,
        "primary": "c_low_f",
        "secondary": ["c_high_f", "r_ohm", "fz_hz", "c1_f"],
        "kind": "ac",
    },
    "vco_stage_c": {
        "cell": "vco_stage_c",
        "sim": sim_vco_stage,
        "primary": "tp_avg_s",
        "secondary": ["tpHL_s", "tpLH_s", "i_avg_a", "i_quiescent_a", "out_initial_v"],
        "kind": "tran",
    },
    "ring3_c": {
        "cell": "ring3_c",
        "sim": sim_ring,
        "primary": "freq_hz",
        "secondary": ["i_avg_a", "onset_s", "vmin_v", "vmax_v"],
        "kind": "tran",
    },
}


def predict_deviation(
    design: str, caps, mim_info: List[dict], pre_primary: Optional[float], post_netlist: str, cell: str
) -> Optional[float]:
    """First-order prediction of the primary-metric deviation from the extracted
    parasitic capacitance alone (see the notes of each branch)."""
    if not mim_info:
        return None
    if design == "rc_filter_m2m3":
        # RC pole: f ~ 1/(R*C); the extracted capacitance on the MIM node adds to C.
        m = mim_info[0]
        cpar = node_parasitic(caps, m["post_node"])
        return 1.0 / (1.0 + cpar / m["c_extracted_f"]) - 1.0
    if design == "pll_lf":
        # Low-frequency capacitance: every net follows the control node, so
        # signal-to-supply elements add; elements between signal nets do not.
        if not pre_primary:
            return None
        return lf_ground_parasitic(caps) / pre_primary
    if design in ("vco_stage_c", "ring3_c"):
        # Delay (or period) ~ C*dV/I: the extracted capacitance on each MIM node
        # adds to the MIM. Mean relative increase over the stages.
        ratios = [node_parasitic(caps, m["post_node"]) / m["c_extracted_f"] for m in mim_info]
        mean = sum(ratios) / len(ratios)
        return (1.0 / (1.0 + mean) - 1.0) if design == "ring3_c" else mean
    return None


def run_variant(
    design: str, variant: str, run_root: Path, out: Path, pre_cache: dict
) -> Tuple[dict, List[dict]]:
    spec = DESIGNS[design]
    cell = spec["cell"]
    rdir = run_root / f"{cell}_m2m3_{variant}"
    src, pex = rdir / f"{cell}.spice", rdir / f"{cell}.pex.spice"
    info = {"design": design, "variant": variant, "run_dir": str(rdir)}
    if not src.is_file() or not pex.is_file():
        info["status"] = NOT_AVAILABLE
        info["error"] = f"missing {src.name} or {pex.name} in {rdir}"
        return info, []
    pre_text, post_text = src.read_text(), pex.read_text()
    info.update({"source_sha256": sha256_file(src), "pex_sha256": sha256_file(pex)})
    pre_scale, post_scale = parse_scale(pre_text), parse_scale(post_text)
    pre_devs, post_devs = subckt_devices(pre_text, cell), subckt_devices(post_text, cell)
    inv = compare_devices(pre_devs, post_devs, pre_scale, post_scale)
    caps = parasitic_caps(post_text, cell)
    info["inventory"] = inv
    info["all_m2m3"] = all_m2m3(post_devs)
    info["post_scale"] = post_scale
    info["parasitic_caps"] = len(caps)
    info["parasitic_total_f"] = sum(c for *_, c in caps)
    info["parasitic_signal_to_supply_f"] = lf_ground_parasitic(caps)

    # M2/M3 MIM presence and capacitance (schematic vs extracted device)
    mim_info = []
    sch_mims, ext_mims = mim_devices(pre_devs), mim_devices(post_devs)
    mwd = out / "runs" / design / variant / "mim_probe"
    for k, ext in enumerate(ext_mims):
        w, length_um = mim_um(ext, post_scale)
        sch = sch_mims[k] if k < len(sch_mims) else None
        ws, ls = mim_um(sch, pre_scale) if sch else (None, None)
        c_ext = mim_capacitance(ext["model"], w, length_um, "typical", 27.0, mwd / f"ext{k}")
        c_sch = mim_capacitance(sch["model"], ws, ls, "typical", 27.0, mwd / f"sch{k}") if sch else None
        dens = (
            {"1f0": 1.0, "1f5": 1.5, "2f0": 2.0}.get(re.search(r"(\df\d)", ext["model"]).group(1), None)
            if re.search(r"(\df\d)", ext["model"])
            else None
        )
        mim_info.append(
            {
                "device": ext["name"],
                "model": ext["model"],
                "post_node": ext["nodes"][0],
                "c_width_um": w,
                "c_length_um": length_um,
                "c_schematic_f": c_sch,
                "c_extracted_f": c_ext,
                "ratio": (c_ext / c_sch) if c_ext and c_sch else None,
                "c_nominal_area_f": (dens * 1e-15 * w * length_um) if dens else None,
                "params_equal": bool(sch)
                and (abs(w - ws) < 1e-6 and abs(length_um - ls) < 1e-6 and sch["model"] == ext["model"]),
            }
        )
    info["mim"] = mim_info
    info["mim_ok"] = (
        len(sch_mims) == len(ext_mims)
        and bool(ext_mims)
        and info["all_m2m3"]
        and all(m["params_equal"] and m["ratio"] is not None and abs(m["ratio"] - 1) < 1e-3 for m in mim_info)
    )
    if not info["mim_ok"]:
        info["note"] = "MIM presence/capacitance check failed"
    cases = []
    for corner, temp in VARIANT_CONDITIONS[variant]:
        tag = f"{corner}_{temp:g}C"
        cwd = out / "runs" / design / variant / tag
        key = (design, info["source_sha256"], corner, temp)
        if key not in pre_cache:
            wait_for_memory()
            pre_cache[key] = (spec["sim"](pre_text, cell, corner, temp, cwd / "pre"), str(cwd / "pre"))
        pre, pre_wd = pre_cache[key]
        wait_for_memory()
        post = spec["sim"](post_text, cell, corner, temp, cwd / "post")
        prim = spec["primary"]
        sim_ok = bool(pre.get("ok")) and bool(post.get("ok"))
        dev = deviation(pre.get(prim), post.get(prim)) if sim_ok else None
        pred = predict_deviation(design, caps, mim_info, pre.get(prim), post_text, cell) if sim_ok else None
        status, reasons = judge(sim_ok, inv["ok"] and info["mim_ok"], dev, pred)
        case = {
            "design": design,
            "variant": variant,
            "corner": corner,
            "temp_c": temp,
            "primary_metric": prim,
            "pre": pre,
            "post": post,
            "dev": dev,
            "pred_dev": pred,
            "status": status,
            "reasons": reasons,
            "artifacts": {"pre_workdir": pre_wd, "post_workdir": str(cwd / "post")},
            "secondary": {
                k: {"pre": pre.get(k), "post": post.get(k), "dev": deviation(pre.get(k), post.get(k))}
                for k in spec["secondary"]
                if sim_ok
            },
        }
        if design == "ring3_c" and sim_ok and (corner, temp) == ("typical", 27.0):
            nat_pre_key = key + ("natural",)
            if nat_pre_key not in pre_cache:
                pre_cache[nat_pre_key] = (
                    spec["sim"](pre_text, cell, corner, temp, cwd / "pre_natural", kick=False),
                    "",
                )
            nat_pre = pre_cache[nat_pre_key][0]
            nat_post = spec["sim"](post_text, cell, corner, temp, cwd / "post_natural", kick=False)
            case["startup_natural"] = {
                "pre": {k: nat_pre.get(k) for k in ("osc", "onset_s", "freq_hz")},
                "post": {k: nat_post.get(k) for k in ("osc", "onset_s", "freq_hz")},
                "note": (
                    "noise-free simulation of a symmetric odd ring starts from a "
                    "metastable point; onset time is not an acceptance metric"
                ),
            }
            if nat_pre.get("osc") and not nat_post.get("osc"):
                case["status"] = combine_status([case["status"], PARTIAL])
                case["reasons"].append("natural start-up: pre oscillates, post does not within the window")
        if design == "vco_stage_c" and sim_ok:
            vi = post.get("out_initial_v")
            if vi is None or vi < 0.9 * VDD:
                case["status"] = combine_status([case["status"], PARTIAL])
                case["reasons"].append(f"output initial level {vi} below 90 % of VDD")
        cases.append(case)
    info["status"] = combine_status([c["status"] for c in cases])
    return info, cases


def ngspice_version() -> str:
    try:
        r = subprocess.run(["ngspice", "--version"], capture_output=True, text=True, timeout=20)
        m = re.search(r"ngspice[- ]\s*(\d+\S*)", r.stdout + r.stderr, re.I)
        return m.group(0) if m else (r.stdout or r.stderr).strip().splitlines()[0]
    except Exception as exc:  # noqa: BLE001
        return f"unavailable ({exc})"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    base = Path(os.environ.get("MG_OUT") or Path.home() / "mg")
    ap.add_argument(
        "--run-root",
        default=str(base / "mim-m2m3" / "final10"),
        help="directory holding <cell>_m2m3_<variant> run dirs",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="output directory (default <MG_OUT or ~/mg>/final-round/W2-postsim/<timestamp>)",
    )
    ap.add_argument("--designs", nargs="*", default=list(DESIGNS), choices=list(DESIGNS))
    ap.add_argument("--variants", nargs="*", default=["default", "m4only"], choices=list(VARIANT_CONDITIONS))
    args = ap.parse_args(argv)

    stamp = time.strftime("%Y%m%dT%H%M%S")
    out = Path(args.out) if args.out else base / "final-round" / "W2-postsim" / stamp
    if out.exists() and any(out.iterdir()):
        print(f"refusing to write into non-empty {out}", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    run_root = Path(args.run_root)

    t0 = time.time()
    pre_cache: dict = {}
    variants, cases = {}, []
    for design in args.designs:
        for variant in args.variants:
            info, cs = run_variant(design, variant, run_root, out, pre_cache)
            variants[f"{design}/{variant}"] = info
            cases.extend(cs)
            print(f"{design}/{variant}: {info['status']}", flush=True)
    counts: Dict[str, int] = {}
    for c in cases:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    unavailable = [k for k, v in variants.items() if v["status"] == NOT_AVAILABLE]
    status = combine_status([c["status"] for c in cases] + ([NOT_AVAILABLE] if unavailable else []))
    summary = {
        "schema": "mg.m2m3-postsim/1",
        "created": stamp,
        "status": status,
        "counts": counts,
        "run_root": str(run_root),
        "out": str(out),
        "ngspice": ngspice_version(),
        "pdk": "gf180mcuD",
        "runtime_s": round(time.time() - t0, 1),
        "tolerances": {"pass": TOL_PASS, "fail": TOL_FAIL, "explain_points": TOL_EXPLAIN},
        "bias": {"vdd": VDD, "vbn": BIAS_VBN, "vbp": BIAS_VBP},
        "variants": variants,
        "cases": cases,
        "unavailable": unavailable,
        "notes": [
            "Extracted netlists are C-coupled (capacitances only; no interconnect R).",
            "The extracted MIM is the PDK model with the extracted c_width/c_length; "
            "capacitance equality follows from parameter equality and is also simulated.",
            "Post-layout MOS ad/as/pd/ps from Magic are not converted from .option scale "
            "units (see open finding on missing junction capacitance); their effect is "
            "bounded by a few fF against a ~1 pF MIM load here.",
        ],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    (out / "summary.md").write_text(render_markdown(summary))
    print(f"overall {status}  {counts}  -> {out}")
    return 0 if status == PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
