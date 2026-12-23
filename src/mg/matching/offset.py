"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Measure the input offset a matched pair actually produces.

Two numbers per circuit, kept apart because they answer different questions:

``systematic``  the offset with every device exactly as drawn — no random
                mismatch. On a schematic it is the offset the topology has;
                on an extracted netlist it also contains whatever the layout
                added by wiring the two halves differently.
``monte carlo`` the spread when each device gets its own random threshold
                and gain error, as the PDK models them
                (``delvto = mis_vth * sw_stat_mismatch``, sigma proportional
                to 1/sqrt(W*L)).

What neither number contains: **gradients**. The PDK's mismatch model knows a
device's area, not where it sits, and extraction does not record position. So
a Monte Carlo run cannot tell a common-centroid array from two devices drawn
side by side — it returns the same sigma for both. The gradient part is what
``mg.matching.scoring`` estimates, and it stays an estimate until silicon.
A report that shows the two side by side must say so; ``report`` does.

Every sample is reproducible: run ``i`` uses ``.option seed = seed0 + i``,
which ngspice applies before it evaluates the model's ``agauss`` draws.
"""

import math
import os
import re
from typing import Any, Dict, List, Optional, Sequence

_ECHO = re.compile(r"mg_val\s*=\s*([-+0-9.eE]+)")


def offset_yield(samples, limit_v: float) -> Dict[str, Any]:
    """Observed absolute-offset yield with explicit missing-run bounds.

    The two bounds assign every unresolved trial to failure or success.
    They describe the sample only and are not population confidence limits.
    """
    if not math.isfinite(limit_v) or limit_v <= 0:
        raise ValueError("absolute offset limit must be finite and positive")
    total = len(samples)
    valid = [v for v in samples if v is not None and math.isfinite(v)]
    good = sum(abs(v) <= limit_v for v in valid)
    unresolved = total - len(valid)
    return dict(
        limit_v=limit_v,
        runs=total,
        within_limit=good,
        outside_limit=len(valid) - good,
        unresolved=unresolved,
        lower=good / total if total else None,
        upper=(good + unresolved) / total if total else None,
    )


def _stats(values: Sequence[float]) -> Dict[str, Any]:
    v = [x for x in values if x is not None and math.isfinite(x)]
    if not v:
        return {"n": 0}
    n = len(v)
    mean = sum(v) / n
    sigma = math.sqrt(sum((x - mean) ** 2 for x in v) / (n - 1)) if n > 1 else None
    return {"n": n, "mean_v": mean, "sigma_v": sigma, "min_v": min(v), "max_v": max(v)}


def _record_trials(result, samples, seed0, limit_v):
    clean = [v if v is not None and math.isfinite(v) else None for v in samples]
    stats = _stats(clean)
    stats.update(
        runs=len(clean), seed_first=seed0, seed_last=seed0 + len(clean) - 1, failed=len(clean) - stats["n"]
    )
    if limit_v is not None:
        stats["offset_yield"] = offset_yield(clean, limit_v)
    result.update(samples_v=clean, monte_carlo=stats)


def _cell(netlist: str) -> str:
    m = re.search(r"^\s*\.subckt\s+(\S+)", netlist, re.I | re.M)
    if not m:
        raise ValueError("netlist has no .subckt")
    return m.group(1)


def _supplies(netlist: str, cell: str, supplies, prof):
    if supplies:
        return dict(supplies)
    from mg.analysis import Testbench
    from mg.measure import _role_ports

    roles = _role_ports(Testbench._ports_from_netlist(netlist, cell), None)
    return {roles["vdd"]: prof.supply_v, roles["vss"]: 0.0}


# ── extracted netlists: undo `.option scale` ───────────────────────────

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
_NUM = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|[tgkmunpfa])?[a-z]*$", re.I)
_MOS_MODEL = re.compile(r"(nfet|pfet|nmos|pmos)", re.I)
#: instance parameters ngspice multiplies by scale, and by scale squared
_LENGTHS = {"w", "l", "pd", "ps", "sa", "sb", "sd"}
_AREAS = {"ad", "as"}
_UNITLESS = {"nf", "m", "nrd", "nrs", "par", "dtemp"}


def _spice_number(text: str) -> float:
    m = _NUM.match(text.strip())
    if not m:
        raise ValueError(f"not a SPICE number: {text!r}")
    return float(m.group(1)) * _SI.get((m.group(2) or "").lower(), 1.0)


def descale_netlist(text: str):
    """Rewrite a netlist that uses ``.option scale=S`` with real dimensions.

    Magic's parasitic extraction writes ``.option scale=5n`` and device sizes
    in grid units (``w=400 l=200``). ngspice applies the scale when it
    builds the transistor, so the nominal behaviour is right — but the
    PDK's mismatch lives in the device *subcircuit*, in an expression that
    sees the raw ``w`` and ``l``. It reads 400 as 400 metres, the
    1/sqrt(W*L) term vanishes, and every Monte Carlo sample comes back
    identical. Here each length is multiplied by the scale and each area by
    its square, and the option is dropped.

    Magic also writes the junction counts with a unit suffix: ``ad``/``as`` as
    counts x 1e-12 and ``pd``/``ps`` as counts x 1e-6. ngspice does not undo
    that and loses the junction capacitance. A value below one is such a
    count, and is restored first. New MG extractions have no scale option;
    this function is for archived netlists.

    Only MOS instances are rewritten. A scaled netlist with any other device
    is refused rather than half-converted.

    Returns ``(text, scale)``; ``scale`` is ``None`` and the text unchanged
    when the netlist has no scale option.
    """
    scale = None
    for line in text.splitlines():
        m = re.match(r"^\s*\.option\s+scale\s*=\s*(\S+)\s*$", line, re.I)
        if m:
            scale = _spice_number(m.group(1))
    if scale is None:
        return text, None
    lines = text.split("\n")
    out = []
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j].lstrip().startswith("+"):
            j += 1
        head = lines[i]
        if re.match(r"^\s*\.option\s+scale\s*=", head, re.I):
            i = j
            continue
        tok = " ".join([head] + [line_text.lstrip()[1:] for line_text in lines[i + 1 : j]]).split()
        if tok and tok[0][:1].upper() in ("X", "M"):
            params = [t for t in tok if "=" in t]
            model = next((t for t in reversed(tok) if "=" not in t), "")
            if not _MOS_MODEL.search(model):
                raise NotImplementedError(
                    f"descale_netlist: instance {tok[0]} uses {model!r}; only MOS "
                    f"devices are converted from `.option scale`"
                )
            new = [t for t in tok if "=" not in t]
            for t in params:
                key, val = t.split("=", 1)
                k = key.lower()
                if k in _LENGTHS:
                    count = _spice_number(val)
                    if k in ("pd", "ps") and count < 1:
                        count *= 1e6
                    val = f"{count * scale:.6g}"
                elif k in _AREAS:
                    count = _spice_number(val)
                    if count < 1:
                        count *= 1e12
                    val = f"{count * scale * scale:.6g}"
                elif k not in _UNITLESS:
                    raise NotImplementedError(
                        f"descale_netlist: {tok[0]} has parameter {key!r}; its scaling is not known"
                    )
                new.append(f"{key}={val}")
            out.append(" ".join(new))
        else:
            out.extend(lines[i:j])
        i = j
    return "\n".join(out), scale


# ── amplifier: unity-gain offset ───────────────────────────────────────


def ota_offset(
    netlist: str,
    *,
    out: str,
    inp: str,
    inn: str,
    bias: Optional[Dict[str, float]] = None,
    supplies: Optional[Dict[str, float]] = None,
    vcm: Optional[float] = None,
    runs: int = 0,
    seed0: int = 1,
    pdk: Optional[str] = None,
    corner: str = "typical",
    workdir: str = "offset_ota",
    limit_v: Optional[float] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Offset of a single-ended amplifier in unity-gain feedback.

    The output is tied to the inverting input and the other input is held at
    ``vcm``; the offset is ``V(out) - vcm``. Which of ``inp``/``inn`` inverts
    is found by closing the loop both ways and keeping the one that settles —
    pin names are not trusted (in ``tests/netlists/ota_5t.spice`` the
    inverting input is the one called ``inp``).

    Returns ``systematic_v`` (no mismatch), and with ``runs > 0`` the Monte
    Carlo statistics over seeds ``seed0 .. seed0 + runs - 1``.
    """
    from mg.analysis import Testbench

    if timeout is None:
        from mg.config import tool_timeout

        timeout = tool_timeout("ngspice")
    if limit_v is not None and (runs < 1 or not math.isfinite(limit_v) or limit_v <= 0):
        raise ValueError("limit_v requires a finite positive limit and Monte Carlo runs")
    netlist, descaled = descale_netlist(netlist)
    cell = _cell(netlist)
    prof = Testbench._profile_for(pdk, netlist)
    supplies = _supplies(netlist, cell, supplies, prof)
    vdd = max(supplies.values())
    vcm = vdd / 2.0 if vcm is None else float(vcm)

    def run(inverting: str, driven: str, seed: Optional[int], tag: str) -> Optional[float]:
        sources = dict(bias or {})
        sources[driven] = vcm
        extra = [f"Vfb_mg {inverting} {out} 0"]
        if seed is not None:
            extra.append(f".option seed={int(seed)}")
        tb = Testbench(
            netlist,
            cell,
            pdk=prof.name,
            corner=corner,
            supplies=supplies,
            sources=sources,
            probes=[out],
            extra_lines=extra,
            workdir=os.path.join(workdir, tag),
            timeout=timeout,
        )
        tb.mismatch = seed is not None
        r = tb.run(["op", f'echo "mg_val = $&v({out})"'], analysis="op")
        m = _ECHO.search(r.stdout or "")
        return float(m.group(1)) - vcm if m else None

    closures = {}
    for inverting, driven in ((inn, inp), (inp, inn)):
        closures[inverting] = run(inverting, driven, None, f"sys_fb_{inverting}")
    settled = {k: v for k, v in closures.items() if v is not None and abs(v) < 0.5}
    if len(settled) != 1:
        return {
            "status": "FAIL",
            "kind": "ota_unity_gain",
            "message": ("neither" if not settled else "both")
            + " feedback connection settled within 0.5 V of the common mode; "
            "check the bias and the pin names",
            "closures_v": closures,
            "conditions": {"vcm": vcm, "bias": bias},
        }
    inverting = next(iter(settled))
    driven = inp if inverting == inn else inn
    out_d: Dict[str, Any] = {
        "status": "PASS",
        "kind": "ota_unity_gain",
        "cell": cell,
        "systematic_v": settled[inverting],
        "inverting_input": inverting,
        "conditions": {
            "pdk": prof.name,
            "corner": corner,
            "vcm": vcm,
            "supplies": supplies,
            "bias": dict(bias or {}),
            "descaled_from_option_scale": descaled,
            "mismatch_model": "PDK device mismatch (sw_stat_mismatch=1), global variation off",
        },
    }
    if runs > 0:
        samples = [run(inverting, driven, seed0 + i, f"mc{i:04d}") for i in range(runs)]
        _record_trials(out_d, samples, seed0, limit_v)
    return out_d


# ── clocked comparator: ramp through the decision threshold ────────────


def comparator_offset(
    netlist: str,
    *,
    outp: str,
    outn: str,
    inp: str,
    inn: str,
    clk: str,
    supplies: Optional[Dict[str, float]] = None,
    vcm: Optional[float] = None,
    span: float = 0.12,
    cycles: int = 240,
    period: float = 4e-9,
    runs: int = 0,
    seed0: int = 1,
    pdk: Optional[str] = None,
    corner: str = "typical",
    workdir: str = "offset_cmp",
    limit_v: Optional[float] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Offset of a clocked comparator, from one slow input ramp.

    The differential input ``inp - inn`` ramps from ``-span/2`` to
    ``+span/2`` (each pin moves half of that) while the clock runs for
    ``cycles`` periods. Each cycle makes one decision; the
    offset is the input difference at which the decision flips, so the
    resolution is ``span / cycles`` (0.5 mV with the defaults). The latch is
    reset every cycle, so one decision does not bias the next.

    A run whose decision never flips is out of range and is reported as
    ``None`` — counted in ``failed``, never clipped to the end of the ramp.
    """
    from mg.analysis import Testbench

    if timeout is None:
        from mg.config import tool_timeout

        timeout = tool_timeout("ngspice", 900)  # slow ramp: longer fallback
    if limit_v is not None and (runs < 1 or not math.isfinite(limit_v) or limit_v <= 0):
        raise ValueError("limit_v requires a finite positive limit and Monte Carlo runs")
    netlist, descaled = descale_netlist(netlist)
    cell = _cell(netlist)
    prof = Testbench._profile_for(pdk, netlist)
    supplies = _supplies(netlist, cell, supplies, prof)
    vdd = max(supplies.values())
    vcm = vdd / 2.0 if vcm is None else float(vcm)
    total = cycles * period
    edge = period / 40.0

    def run(seed: Optional[int], tag: str) -> Dict[str, Any]:
        sources = {
            clk: f"PULSE(0 {vdd} 0 {edge} {edge} {period / 2 - edge} {period})",
            # each input moves a quarter of the span, in opposite directions,
            # so the DIFFERENCE inp - inn covers -span/2 .. +span/2
            inp: f"PWL(0 {vcm - span / 4} {total} {vcm + span / 4})",
            inn: f"PWL(0 {vcm + span / 4} {total} {vcm - span / 4})",
        }
        extra = [f".option seed={int(seed)}"] if seed is not None else []
        tb = Testbench(
            netlist,
            cell,
            pdk=prof.name,
            corner=corner,
            supplies=supplies,
            sources=sources,
            probes=[outp, outn],
            extra_lines=extra,
            workdir=os.path.join(workdir, tag),
            timeout=timeout,
        )
        tb.mismatch = seed is not None
        r = tb.tran(f"{period / 100:.4g}", f"{total:.6g}")
        if not r.ok or not r.x:
            return {
                "offset_v": None,
                "flips": 0,
                "error": (r.stderr or "the transient produced no data")[-300:],
            }
        t, vp, vn = r.x, r.get(outp), r.get(outn)
        decisions: List[int] = []
        j = 0
        for k in range(cycles):
            # late in the evaluation half-cycle, before the reset
            ts = k * period + 0.45 * period
            while j + 1 < len(t) and t[j + 1] <= ts:
                j += 1
            decisions.append(1 if vp[j] - vn[j] > 0 else -1)
        flips = [k for k in range(1, cycles) if decisions[k] != decisions[k - 1]]
        if not flips:
            return {"offset_v": None, "flips": 0}
        k = flips[0]

        def dv(c):
            return -span / 2 + span * (c * period + 0.45 * period) / total

        return {"offset_v": (dv(k - 1) + dv(k)) / 2.0, "flips": len(flips)}

    sys_r = run(None, "sys")
    out_d: Dict[str, Any] = {
        "status": "PASS" if sys_r.get("offset_v") is not None else "FAIL",
        "kind": "clocked_comparator_ramp",
        "cell": cell,
        "systematic_v": sys_r.get("offset_v"),
        "systematic_flips": sys_r.get("flips"),
        "resolution_v": span / cycles,
        "conditions": {
            "pdk": prof.name,
            "corner": corner,
            "vcm": vcm,
            "span_v": span,
            "cycles": cycles,
            "period_s": period,
            "supplies": supplies,
            "descaled_from_option_scale": descaled,
            "mismatch_model": "PDK device mismatch (sw_stat_mismatch=1), global variation off",
        },
    }
    if sys_r.get("error"):
        out_d["message"] = sys_r["error"]
    if runs > 0:
        results = [run(seed0 + i, f"mc{i:04d}") for i in range(runs)]
        samples = [r["offset_v"] if r.get("flips") == 1 else None for r in results]
        _record_trials(out_d, samples, seed0, limit_v)
        out_d["monte_carlo"]["multiple_flips"] = sum(r.get("flips", 0) > 1 for r in results)
    return out_d


def pelgrom_sigma_v(a_vt_v_um: float, width_um: float, length_um: float) -> float:
    """sigma(delta Vt) of a matched pair from the Pelgrom coefficient:
    ``A_vt / sqrt(W * L)``. A sanity check for a Monte Carlo result, using
    the drawn dimensions (the model subtracts a small delta from each)."""
    return a_vt_v_um / math.sqrt(width_um * length_um)
