"""sky130A voltage references: vref_bgr_sky130 and vref_cmos.

Structure tests are static. Electrical tests run ngspice on the UNMODIFIED
netlists: no .nodeset, no .ic, no simulator hint anywhere -- the operating point
and the VDD-ramp startup must come from the circuit itself.
"""
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg import pdk_profile                                          # noqa: E402

SKY = pdk_profile.load("sky130A")
NETLISTS = REPO / "tests" / "netlists" / "sky130"
BGR = NETLISTS / "vref_bgr_sky130.spice"
CMOS = NETLISTS / "vref_cmos.spice"
HAVE_SIM = SKY.installed() and bool(shutil.which("ngspice"))


def _devices(path):
    """[(name, nodes, model, params)] of the single flat subckt."""
    text = path.read_text()
    assert len(re.findall(r"^\s*\.subckt\b", text, re.I | re.M)) == 1
    out = []
    for ln in text.splitlines():
        t = ln.split()
        if not t or ln.lstrip().startswith(("*", ".")):
            continue
        model = next(x for x in t if x.startswith("sky130_fd_pr__"))
        i = t.index(model)
        params = dict(x.split("=", 1) for x in t[i + 1:] if "=" in x)
        out.append((t[0], t[1:i], model, params))
    return out


def _ports(path):
    return re.search(r"^\s*\.subckt\s+\S+\s+(.*)$", path.read_text(), re.I | re.M).group(1).split()


# -- structure -------------------------------------------------------------

@pytest.mark.parametrize("path", [BGR, CMOS], ids=lambda p: p.stem)
def test_no_simulator_hints_in_the_netlist(path):
    text = path.read_text().lower()
    assert ".nodeset" not in text and not re.search(r"^\s*\.ic\b", text, re.M)


@pytest.mark.parametrize("path", [BGR, CMOS], ids=lambda p: p.stem)
def test_only_layout_enabled_devices_and_bodies(path):
    for name, nodes, model, _ in _devices(path):
        dev = SKY.data["devices"][model]
        assert dev["layout"] is True, (name, model)
        if "nfet" in model:
            assert nodes[3] == "VSS", f"{name}: NMOS body must be on ground"
        if "pfet" in model:
            assert nodes[3] == "VDD", f"{name}: PMOS body must be on VDD"


def test_bgr_is_self_biased_and_has_a_startup_circuit():
    ports = _ports(BGR)
    assert ports == ["VDD", "VSS", "VREF"]            # no external bias pin is needed
    names = {d[0] for d in _devices(BGR)}
    assert {"XMS1", "XMS2", "XMSP", "XMC"} <= names    # startup devices and the TAIL clamp diode
    devs = _devices(BGR)
    assert sum("pnp_05v5" in d[2] for d in devs) == 2
    assert sum("res_xhigh_po" in d[2] for d in devs) == 5
    assert sum(("fet" in d[2]) for d in devs) == 11     # incl. the TAIL clamp diode XMC


def test_bgr_ota_has_the_deliberate_negative_input_offset():
    """The diode-side load is wider than the output-side load (m < 1): this makes the
    loop equilibrium sit at VA < VB, which removes the unstable plateau solution that
    otherwise appears where the PTAT term vanishes."""
    w = {d[0]: float(d[3]["W"]) for d in _devices(BGR) if "fet" in d[2]}
    assert w["XMP2"] < w["XMP1"]


def test_cmos_reference_is_the_short_channel_diode():
    devs = {d[0]: d for d in _devices(CMOS)}
    assert all("fet" in d[2] for d in devs.values()) and len(devs) == 5
    assert float(devs["XM4"][3]["L"]) == pytest.approx(0.15)
    assert devs["XM4"][1][:3] == ["VREF", "VREF", "VSS"]            # diode to ground


# -- electrical, hint-free ---------------------------------------------------

def _bench(path, cell, supplies, workdir, ibias=None):
    from mg.analysis import Testbench
    from mg.measure import PRECISION
    return Testbench(path.read_text(), cell, pdk="sky130A", corner="tt",
                     supplies=supplies, isources=({"IBIAS": ibias} if ibias else {}),
                     loads={"VREF": "1p"}, probes=["VREF"], workdir=str(workdir),
                     extra_lines=PRECISION)


@pytest.mark.skipif(not HAVE_SIM, reason="sky130A PDK or ngspice missing")
def test_bgr_operating_point_and_ramp_startup_agree_without_hints(tmp_path):
    op = _bench(BGR, "vref_bgr_sky130", {"VDD": 1.8, "VSS": 0.0}, tmp_path / "op").op()
    v_op = op.value("VREF")
    assert 1.15 <= v_op <= 1.25, v_op
    ramp = _bench(BGR, "vref_bgr_sky130", {"VDD": "PWL(0 0 10u 1.8)", "VSS": 0.0},
                  tmp_path / "ramp").tran("0.1u", "200u")
    assert ramp.ok and ramp.x
    final = ramp.get("VREF")[-1]
    assert abs(final - v_op) < 5e-3, (final, v_op)


@pytest.mark.skipif(not HAVE_SIM, reason="sky130A PDK or ngspice missing")
def test_cmos_operating_point_is_1p2_volts(tmp_path):
    op = _bench(CMOS, "vref_cmos_sky130", {"VDD": 1.8, "VSS": 0.0}, tmp_path / "op",
                ibias=20e-6).op()
    v = op.value("VREF")
    assert 1.15 <= v <= 1.25, v


# -- mismatch: the false DC state of the first bandgap -----------------------

# (seed, VDD) pairs at which the first redesign (small OTA/mirror, 3-9 mV offset) settled in a
# false low-VREF state under mismatch (mc_mm_switch=1). The netlist must give the one correct
# state, in the DC operating point and in both temperature-sweep directions, with no hint.
FALSE_STATE_SEEDS = [(14, 1.8), (20, 1.8), (27, 1.8), (28, 1.8), (29, 1.8), (4, 1.62), (18, 1.62)]


def _mc_case(seed, vdd, tmp):
    import subprocess
    cell = "vref_bgr_sky130"
    d = Path(tmp) / f"s{seed}_{vdd}"
    d.mkdir(parents=True, exist_ok=True)
    (d / ".spiceinit").write_text("set ngbehavior=hsa\n")
    lib = Path.home() / ".volare" / "sky130A" / "libs.tech" / "ngspice" / "sky130.lib.spice"
    (d / "d.sp").write_text(
        f"* mc\n.option seed={seed}\n.lib '{lib}' tt\n.param mc_mm_switch=1\n.include '{BGR}'\n"
        f"Xdut VDD 0 VREF {cell}\nVDD VDD 0 {vdd}\n"
        ".options reltol=1e-6 vntol=1e-9 abstol=1e-15\n.control\nop\nprint v(vref)\n"
        "dc temp -40 125 15\nwrdata up.dat v(vref)\ndc temp 125 -40 -15\nwrdata dn.dat v(vref)\n"
        ".endc\n.end\n")
    p = subprocess.run(["ngspice", "-b", "d.sp"], cwd=d, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=600)
    m = re.search(r"v\(vref\)\s*=\s*([-\d.e+]+)", p.stdout)
    vals = {}
    for k in ("up", "dn"):
        vals[k] = [float(l.split()[1]) for l in (d / f"{k}.dat").read_text().splitlines() if l.strip()]
    return (float(m.group(1)) if m else None), vals


@pytest.mark.skipif(not HAVE_SIM, reason="sky130A PDK or ngspice missing")
def test_bgr_has_a_single_dc_state_under_mismatch(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda sv: (sv, _mc_case(sv[0], sv[1], tmp_path)), FALSE_STATE_SEEDS))
    for (seed, vdd), (op, vals) in res:
        assert op is not None and 1.1 <= op <= 1.3, (seed, vdd, "op", op)
        for k, y in vals.items():
            assert len(y) == 12, (seed, vdd, k)
            assert all(1.1 <= v <= 1.3 for v in y), (seed, vdd, k, min(y), max(y))
            assert max(abs(a - b) for a, b in zip(y, y[1:])) < 0.03, (seed, vdd, k, "jump")
        assert max(abs(a - b) for a, b in zip(vals["up"], vals["dn"][::-1])) < 1e-3, (seed, vdd, "hysteresis")
