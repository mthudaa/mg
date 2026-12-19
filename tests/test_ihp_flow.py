"""Both IHP backends, including failure paths that must block qualification."""
import itertools
import json
import os
from pathlib import Path
import subprocess

import klayout.db as db
import pytest

from mg.ihp_layout import verify_routes
from mg.ihp_librelane import CHECKS, CORNERS, check_geometry, evaluate
from mg.rtl import prepare_rtl, read_design

ROOT = Path(__file__).resolve().parents[1]
PDKS = ("sg13g2", "sg13cmos5l")


@pytest.mark.parametrize("pdk", PDKS)
def test_snapshot(tmp_path, pdk):
    case = prepare_rtl(ROOT, f"tests/rtl/ihp/count_{pdk}.json", tmp_path)
    data = json.loads(Path(case["config"]).read_text())
    assert data["PDK"] == case["pdk_build"]["id"] == "ihp-"+pdk
    assert data["STD_CELL_LIBRARY"] == pdk+"_stdcell"
    assert data["VERILOG_FILES"] == ["dir::rtl/count.v"]
    assert "MACROS" not in data
    assert "CELL_LIBS" in (tmp_path/"scl.tcl").read_text()


@pytest.mark.parametrize("change", [{"netlist": "../outside.spice"}, {"instance": "u.*"},
                                     {"location": [160, 1]}, {"location": [False, 1]},
                                     {"netlist": ".env"}, {"netlist": "a.sv"}])
def test_malformed_macro_rejected(tmp_path, change):
    cfg, sources = read_design(ROOT, "tests/rtl/ihp/mixed_sg13g2.json")
    (tmp_path/"dut.v").write_bytes(sources["mixed.v"].read_bytes())
    (tmp_path/"cell.spice").write_text("* placeholder")
    cfg["sources"] = ["dut.v"]
    cfg["spice_macros"][0]["netlist"] = "cell.spice"
    cfg["spice_macros"][0].update(change)
    (tmp_path/"cfg.json").write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        read_design(tmp_path, "cfg.json")


def test_internal_connectivity_rejects_open_short_missing(tmp_path):
    path = tmp_path/"metal.gds"
    layout = db.Layout()
    cell = layout.create_cell("metal")
    for layer in [8, 10]:
        cell.shapes(layout.layer(layer, 0)).insert(db.Box(0, 0, 500, 500))
    layout.write(str(path))
    terminals = [("D", "OUT", 8, 250, 250), ("port", "OUT", 10, 250, 250)]
    assert verify_routes(path, terminals)["opens"] == ["OUT"]
    cell.shapes(layout.layer(19, 0)).insert(db.Box(155, 155, 345, 345))
    layout.write(str(path))
    assert verify_routes(path, terminals)["clean"]
    assert verify_routes(path, terminals+[("S", "VSS", 8, 10, 10)])["shorts"]
    assert verify_routes(path, terminals+[("G", "IN", 8, 750, 750)])["missing_access_points"]


def test_embedded_geometry_must_match(tmp_path):
    (tmp_path/"config.json").write_text(json.dumps(
        dict(MACROS=dict(inv=dict(instances=dict(u=dict(location=[1, 2])))))))
    source = tmp_path/"macros/inv"
    source.mkdir(parents=True)
    layout = db.Layout()
    inv = layout.create_cell("inv")
    inv.shapes(layout.layer(8, 0)).insert(db.Box(0, 0, 500, 500))
    layout.write(str(source/"inv.gds"))
    top = layout.create_cell("top")
    top.insert(db.CellInstArray(inv.cell_index(), db.Trans(1000, 2000)))
    path = tmp_path/"top.gds"
    layout.write(str(path))
    assert check_geometry(tmp_path, {"top": "top"}, path)["inv"]["xor"] == "PASS"
    inv.shapes(layout.layer(10, 0)).insert(db.Box(0, 0, 500, 500))
    layout.write(str(path))
    with pytest.raises(ValueError, match="geometry mismatch"):
        check_geometry(tmp_path, {"top": "top"}, path)
    inv.clear()
    layout.write(str(path))
    with pytest.raises(ValueError, match="missing"):
        check_geometry(tmp_path, {"top": "top"}, path)


def test_missing_and_failed_signoff(tmp_path):
    path = tmp_path/"metrics.json"
    data = dict.fromkeys(CHECKS, 0)
    data.update(design__instance__count__macros=1, design__instance__count__stdcell=4)
    for corner in CORNERS:
        for kind in ("setup", "hold"):
            for key in ("__ws", "__wns", "__tns", "_vio__count"):
                data[f"timing__{kind}{key}__corner:{corner}"] = 0
    path.write_text(json.dumps(data))
    assert evaluate(path, 1)["physical"] == "PASS"
    with pytest.raises(ValueError, match="macro count"):
        evaluate(path, 0)
    for key in CHECKS:
        path.write_text(json.dumps({k: v for k, v in data.items() if k != key}))
        with pytest.raises(ValueError, match=key):
            evaluate(path, 1)
    data["timing__hold__ws__corner:nom_fast_1p32V_m40C"] = -0.01
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="setup/hold"):
        evaluate(path, 1)


def _run(*args):
    proc = subprocess.run(["scripts/mg", *args, "--wait-s", "600"], cwd=ROOT,
                          capture_output=True, text=True, timeout=650)
    result = json.loads(proc.stdout)
    assert proc.returncode == 0 and result["status"] == "PASS", result
    return result


live = pytest.mark.skipif(os.getenv("MG_TEST_IHP_EDA") != "1",
                          reason="requires IHP decks, local EDA tools and LibreLane image")


@live
@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.parametrize("cell", ["inverter", "nand", "ota", "ota_centroid", "multi", "hv_inv"])
def test_checked_mos(pdk, cell):
    # These counts describe the SG13 shared-active backend.
    legacy = ["--hints", '{"routing_style":"compact"}'] if cell in ("nand", "ota", "ota_centroid") else []
    result = _run("layout", "generate", f"tests/netlists/ihp/{cell}.spice", "--pdk", pdk, *legacy)
    assert result["metrics"]["all_pass"] and result["metrics"]["pex_evidence"]["valid"]
    assert result["metrics"]["pdk"] == "ihp-"+pdk
    assert result["metrics"]["pex_mode"] == 3
    if cell in ("ota", "ota_centroid"):
        matched = cell == "ota_centroid"
        assert result["metrics"]["common_centroids"] == (2 if matched else 0)
        assert result["metrics"]["shared_diffusions"] == (4 if matched else 0)
    if cell == "nand":
        assert result["metrics"]["shared_diffusions"] == 1
    for name in ("lef", "verilog", "pex", "gds"):
        assert Path(result["artifacts"][name]).stat().st_size > 0
    for corner, supply, temp in _conditions(cell, os.getenv("MG_TEST_IHP_PVT") == "1"):
        _check_response(result, pdk, cell, corner, supply, temp)


def _conditions(cell, full):
    supplies = [3., 3.3, 3.6] if cell == "hv_inv" else [1.08, 1.2, 1.32]
    if not full:
        return [("tt", supplies[1], 27)]
    return list(itertools.product(["tt", "ss", "ff", "sf", "fs"], supplies, [-40, 27, 125]))


def test_conditions():
    for cell in ["hv_inv", "nand"]:
        grid = _conditions(cell, True)
        assert len(set(grid)) == len(grid) == 45
        assert _conditions(cell, False)[0] in grid


def _check_response(result, pdk, cell, corner, supply, temp):
    if cell == "nand":
        cases = [dict(A=a, B=b) for a in (0, supply) for b in (0, supply)]
    elif cell in ("ota", "ota_centroid"):
        cases = [dict(INP=p, INN=.7, BIAS=.43) for p in (.69, .70, .71)]
    else:
        cases = [dict(IN=a) for a in (0, supply)]
    outputs = []
    for phase in ("spice", "pex"):
        values = []
        pin = "Y" if cell == "nand" else "OUT"
        for inputs in cases:
            sim = _run("sim", "run", result["artifacts"][phase], "--pdk", pdk, "--analysis", "op",
                       "--corner", corner, "--temp", str(temp), "--supplies",
                       json.dumps(dict(inputs, VDD=supply, VSS=0)), "--probes", pin,
                       *(["--post-layout"] if phase == "pex" else []))
            values.append(sim["metrics"]["op"][pin])
        if cell in ("ota", "ota_centroid"):
            assert 0 < values[0] < values[1] < values[2] < supply
        else:
            assert all(abs(v-supply) < supply*.1 for v in values[:-1])
            assert abs(values[-1]) < supply*.1
        outputs.append(values)
    assert outputs[0] == pytest.approx(outputs[1], abs=.01)


@live
@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.parametrize("kind", ["count", "mixed"])
def test_real_librelane(pdk, kind):
    data = _run("rtl", "generate", "--config", f"tests/rtl/ihp/{kind}_{pdk}.json")
    assert data["metrics"]["pdk"] == "ihp-"+pdk
    assert data["metrics"]["digital_sta"]["status"] == "PASS"
    assert data["metrics"]["macro_count"] == int(kind == "mixed")
    if kind == "mixed":
        assert data["metrics"]["embedded"]["ihpinv"]["xor"] == "PASS"


def test_ihp_readback_requires_continuous_active(tmp_path):
    layout = db.Layout()
    cell = layout.create_cell("shared")
    path = tmp_path/"pair.gds"
    cell.shapes(layout.layer(8, 0)).insert(db.Box(0, 0, 1000, 400))
    active = cell.shapes(layout.layer(1, 0))
    devices = {}
    for name, x in (("a", 200), ("b", 800)):
        active.insert(db.Box(x-200, 0, x+200, 400))
        cell.shapes(layout.layer(5, 0)).insert(db.Box(x-50, -100, x+50, 500))
        devices[name] = dict(kind="nmos", center_nm=[x, 200])
    shared = [dict(members=list(devices), center_nm=[500, 200])]
    terminals = [("a.S", "VSS", 8, 500, 200)]
    layout.write(str(path))
    assert verify_routes(path, terminals, devices, shared)["placement_errors"]
    active.insert(db.Box(400, 0, 600, 400))
    layout.write(str(path))
    assert verify_routes(path, terminals, devices, shared)["clean"]
    devices["a"]["center_nm"][0] += 5
    assert not verify_routes(path, terminals, devices, shared)["clean"]


def test_ihp_explicit_split_and_constraints():
    from copy import deepcopy
    from mg.ihp_placement import _groups, _edit

    pair = {name: dict(model="sg13_lv_nmos", kind="nmos", size=(2, .5), count=1,
                       nodes=["D"+name, "G"+name, "TAIL", "VSS"]) for name in ["A", "B"]}
    assert not _groups(pair, {})[1]
    devices = deepcopy(pair)
    assert _groups(devices, {"common_centroid": True})[1] == [["A", "B", "B", "A"]]
    assert all(d["size"] == (1., .5) and d["count"] == 2 for d in devices.values())
    for hint in ({"rows": {"unknown": 1}}, {"order": {"0": ["A", "A"]}},
                 {"row_pattern": [{"row": 0, "pattern": ["A", "B", "A"]}]},
                 {"array": [{"devices": ["A", "B"], "cols": 1, "common_centroid": [["A"], ["A"]]}]}):
        with pytest.raises(ValueError):
            _groups(deepcopy(pair), hint)
    with pytest.raises(ValueError, match="unlock"):
        _edit({"locked": ["A"]}, {"A": {"x": 0, "y": 0}}, {"move": {"A": {"dx": 1, "dy": 0}}})


@live
@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.parametrize("case", ["manual", "bridge", "resistors", "pnp", "mirror", "rc", "npn", "bias"])
def test_ihp_native_layout(pdk, case):
    if case == "npn" and pdk != "sg13g2":
        pytest.skip("NPN HBT is SG13G2 only")
    name = {"manual": "inverter", "rc": "rc_cmim" if pdk == "sg13g2" else "rc_cmomf"}.get(case, case)
    if case == "bias":
        name = "bias_cmim" if pdk == "sg13g2" else "bias_cmomf"
    options = {"routing_style": "compact"}
    if case in ("manual", "bridge"):
        options.update(json.loads((ROOT / f"tests/netlists/ihp/{case}.json").read_text()))
    hints = ["--hints", json.dumps(options)]
    run = _run("layout", "generate", f"tests/netlists/ihp/{name}.spice", "--pdk", pdk, *hints)
    snap = json.loads(Path(run["artifacts"]["layout"]).read_text())
    assert run["metrics"]["pex_evidence"]["valid"] and snap["verification"]["clean"]
    if case == "manual":
        assert [snap["devices"][f"XM{i}[0]"]["y"] for i in (1, 2)] == [2., 20.]
    if case in ("bridge", "mirror"):
        assert snap["metrics"]["common_centroids"] == 1
    if case == "bias":
        outputs = []
        for phase in ("spice", "pex"):
            sim = _run("sim", "run", run["artifacts"][phase], "--pdk", pdk, "--analysis", "op",
                       "--supplies", '{"VDD":1.2,"VSS":0}', "--probes", "OUT",
                       *(["--post-layout"] if phase == "pex" else []))
            outputs.append(sim["metrics"]["op"]["OUT"])
        assert 0 < outputs[0] < 1.2 and abs(outputs[0]-outputs[1]) < .01
    if case == "rc":
        for phase in ("spice", "pex"):
            ac = _run("sim", "run", run["artifacts"][phase], "--pdk", pdk, "--analysis", "ac",
                      "--supplies", '{"VSS":0}', "--sources", '{"IN":0}', "--probes", "OUT",
                      "--ac", '{"node":"IN","fstart":1e6,"fstop":1e12,"points":60}',
                      *(["--post-layout"] if phase == "pex" else []))
            assert 1e6 < ac["metrics"]["ac"]["OUT"]["bw_3db_hz"] < 1e12


@pytest.mark.parametrize("raw", ["1", "0u", "bad", "-1u"])
def test_ihp_invalid_passive_dimensions(raw):
    from mg.ihp_cells import dimensions
    with pytest.raises(ValueError):
        dimensions(dict(name="XR1", model="rppd", kind="res", params=dict(w=raw, l="2u")))


def test_tracks_share_only_disjoint_intervals():
    from mg.ihp_tracks import plan_tracks
    drops = {"A": {(3000, 0)}, "B": {(3500, 0)}, "C": {(9000, 0)}, "VSS": {(1000, 0)}}
    compact, reference = [plan_tracks(drops, {}, set(drops), {"VSS"}, 16000, style)
                          for style in (True, False)]
    assert len(compact) == 3 and len(reference) == 4
    assert compact[-1][0].power and compact[-1][0].left == 300
    for lane in compact:
        for a, b in itertools.combinations(lane, 2):
            assert a.right + 650 <= b.left or b.right + 650 <= a.left


def test_port_resistance_with_parallel_paths(tmp_path):
    from mg.ihp_rc import extracted_rc
    deck = tmp_path/"network.spice"
    deck.write_text(""".subckt network OUT GND
X1 T GND GND GND sg13_lv_nmos w=1u l=0.5u
R0 OUT A 2
R1 A T 8
R2 OUT T 10
C0 T GND 0.1p
C1 A T 2f
.ends
""")
    result = extracted_rc(deck)
    assert result["max_port_to_terminal_ohm"] == {"OUT": 5.}
    assert result["unresolved_ports"] == ["GND"]
    assert result["discrete_capacitance_ff"] == 102
    deck.write_text(deck.read_text().replace("2f", "-2f"))
    with pytest.raises(ValueError):
        extracted_rc(deck)


@live
@pytest.mark.parametrize("name", ["hbt_l", "hbt_v", "hbt"])
def test_hbt_drc_and_unrelated_active(tmp_path, name):
    result = _run("layout", "generate", f"tests/netlists/ihp/{name}.spice", "--pdk", "sg13g2")
    assert result["metrics"]["pex_evidence"]["resistors"] > 0
    if name == "hbt":
        return
    # Plant a separate island inside TRANS, well clear of the legal collector.
    layout = db.Layout()
    layout.read(result["artifacts"]["gds"])
    top = layout.top_cell()
    marker = db.Region(top.shapes(layout.layer(26, 0))).bbox()
    x, y = marker.left + 1100, marker.top - 1350
    top.shapes(layout.layer(1, 0)).insert(db.Box(x, y, x+400, y+400))
    path = tmp_path/f"{name}.gds"
    layout.write(str(path))
    proc = subprocess.run(["scripts/mg", "verify", "drc", str(path), "--pdk", "sg13g2",
                           "--wait-s", "180"], cwd=ROOT, capture_output=True, text=True, timeout=210)
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["metrics"]["engines"]["magic"]["status"] == "FAIL"
    assert "No unrelated diffusion" in proc.stdout


@live
@pytest.mark.parametrize("pdk,case", [(pdk, case) for pdk in PDKS
                                      for case in ("telescopic", "miller", "cascode_mirror")]
                         + [("sg13g2", "hbt_pair")])
def test_ihp_complex_analog(pdk, case):
    name = ("miller_cmim" if pdk == "sg13g2" else "miller_cmomf") if case == "miller" else case
    src = f"tests/netlists/ihp/{name}.spice"
    hints = json.loads((ROOT/Path(src).with_suffix(".json")).read_text()) if case in (
        "telescopic", "hbt_pair") else {}
    runs = [_run("layout", "generate", src, "--pdk", pdk, "--hints",
                 json.dumps(dict(hints, routing_style=style))) for style in ("reference", "compact")]
    old, new = [d["metrics"]["extracted_rc"] for d in runs]
    assert new["discrete_capacitance_ff"] < old["discrete_capacitance_ff"]
    out = {"cascode_mirror": "OUT1", "hbt_pair": "OPLUS"}.get(case, "OUT")
    assert new["max_port_to_terminal_ohm"][out] < old["max_port_to_terminal_ohm"][out]
    if case == "telescopic":
        assert runs[1]["metrics"]["common_centroids"] == 4
    for corner, supply, temp in _conditions(case, os.getenv("MG_TEST_IHP_PVT") == "1"):
        values = []
        for phase in ("spice", "pex"):
            results = []
            for i in (-1, 0, 1):
                dc = dict(VSS=0, VDD=supply, BIAS=.43)
                probes = [out]
                if case == "telescopic":
                    dc.update(INP=.7+.005*i, INN=.7, NCAS=.86, PCAS=supply-.82)
                elif case == "miller":
                    dc.update(IN=.7+.05*i)
                elif case == "hbt_pair":
                    dc.update(INP=.89+.005*i, INN=.89)
                    probes.append("OMINUS")
                else:
                    dc = dict(VSS=0, REF=.75*supply, OUT1=.85+.15*i, OUT2=.85+.15*i)
                    probes.append("OUT2")
                sim = _run("sim", "run", runs[1]["artifacts"][phase], "--pdk", pdk,
                           "--analysis", "op", "--corner", corner, "--temp", str(temp),
                           "--supplies", json.dumps(dc), "--probes", *probes,
                           *(["--post-layout"] if phase == "pex" else []))["metrics"]
                op = sim["op"]
                if case == "cascode_mirror":
                    currents = sim["supply_currents"]
                    for scale, node in enumerate(probes, 1):
                        assert currents[node]/currents["REF"] == pytest.approx(scale, rel=.05)
                        results.append(currents[node])
                else:
                    results.extend(op[node] for node in probes)
                    if case == "miller":
                        assert abs(op[out] - dc["IN"]) < .01
            if case == "hbt_pair":
                diff = [a-b for a, b in zip(results[::2], results[1::2])]
                assert diff[0] < diff[1] < diff[2] and diff[0] < 0 < diff[2]
            elif case != "cascode_mirror":
                assert 0 < results[0] < results[1] < results[2] < supply
            values.append(results)
        tolerance = dict(rel=.01) if case == "cascode_mirror" else dict(abs=.01)
        assert values[0] == pytest.approx(values[1], **tolerance)


def _ota_source(pdk, name):
    from mg.netlist_check import validate_layout_netlist
    from mg.pdk_profile import resolve
    path = ROOT/"tests"/"netlists"/"ihp"/f"{name}.spice"
    return validate_layout_netlist(path.read_text(), resolve(pdk))


@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.parametrize("name", ["ota", "ota_centroid", "telescopic"])
def test_ota_recognition_tracks_connections(pdk, name):
    from mg.ihp_analog import analog_style
    source = _ota_source(pdk, name)
    source["devices"].reverse()
    for i, d in enumerate(source["devices"]):
        d["name"] = f"XQ{i}"
    ota = analog_style(source)
    assert [i["nodes"][1].upper() for i in ota.inputs] == ["INP", "INN"]
    assert ota.tail["nodes"][1].upper() == "BIAS"
    assert len(ota.cascodes) == (2 if name == "telescopic" else 0)
    assert ota.inputs[0]["size"][2] == (1 if name == "ota" else 2)
    assert analog_style(source, {"routing_style": "compact"}) is None
    assert analog_style(source, {"rows": {"XQ0": 2}}) is None
    assert analog_style(source, edits={}) is None
    with pytest.raises(ValueError, match="placement constraints"):
        analog_style(source, {"routing_style": "analog", "shared_diffusion": False})


def test_ota_rejects_unmatched_or_incompatible_devices():
    from mg.ihp_analog import analog_style
    source = _ota_source("sg13g2", "ota_centroid")
    source["devices"][0]["params"]["w"] = "3u"
    assert analog_style(source) is None
    with pytest.raises(ValueError, match="supported"):
        analog_style(source, {"routing_style": "analog"})
    source = _ota_source("sg13cmos5l", "telescopic")
    source["devices"][2]["nodes"] = ["REF", "NCAS", "DN1", "VDD"]
    assert analog_style(source) is None


def test_ihp_port_coupling_and_balance(tmp_path):
    from mg.ihp_rc import extracted_rc
    path = tmp_path/"pair.spice"
    path.write_text(""".subckt amp P N B
X0 A Z B B sg13_lv_nmos w=1u l=0.5u
R1 P A 10
R2 N Z 10
C0 A Z 3f
C1 B A 1f
C2 B Z 2f
C3 P A 4f
.ends
""")
    rc = extracted_rc(path, [dict(p="P", n="N")])
    assert rc["discrete_capacitance_ff"] == 10
    assert rc["port_capacitance_ff"] == {"P": 4, "N": 5, "B": 3}
    assert rc["pair_balance"][0]["r_relative"] == 0
    assert rc["pair_balance"][0]["c_relative"] == pytest.approx(2/9)


@live
@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.parametrize("case,rows,dummies,arrays", [
    ("ota", 3, 4, 0), ("ota_centroid", 5, 8, 2), ("telescopic", 9, 16, 4)])
def test_ihp_guarded_arrays(pdk, case, rows, dummies, arrays):
    source = f"tests/netlists/ihp/{case}.spice"
    result = _run("layout", "generate", source, "--pdk", pdk, "--layout-profile", "professional",
                  "--hints", '{"routing_style":"analog"}')
    a, m = result["artifacts"], result["metrics"]
    snap = json.loads(Path(a["layout"]).read_text())
    report = json.loads(Path(a["report"]).read_text())
    assert report["all_pass"] and report["pex_evidence"]["complete"]
    assert m["rows"] == rows and m["common_centroids"] == arrays
    assert len(snap["dummy_instances"]) == report["lvs"]["summary"]["dummies_compared"] == dummies
    assert report["lvs"]["summary"]["dummy_mode"] == "explicit"
    assert len(snap["matching"]) == arrays
    for match in snap["matching"]:
        bottom, top = match["grid"]
        assert bottom == top[::-1] and len(set(top)) == 2
        assert match["centroids_nm"][0] == match["centroids_nm"][1]
    assert not m["extracted_rc"]["unresolved_ports"]
    assert m["diff_pairs"][0]["mismatch_um"] == 0
    assert m["diff_pairs"][0]["vias_p"] == m["diff_pairs"][0]["vias_n"]
    pins = {uid: y for uid, net, _, x, y in snap["terminals"] if uid == net}
    assert pins["VSS"] < pins["INP"] == pins["INN"] < pins["VDD"]
    assert all((r["start_nm"][0] == r["end_nm"][0] if r["layer"] == 30
                else r["start_nm"][1] == r["end_nm"][1]) for r in snap["routing"])
    if case == "ota_centroid":
        baseline = _run("layout", "generate", source, "--pdk", pdk,
                        "--hints", '{"routing_style":"compact"}')
        old = baseline["metrics"]["extracted_rc"]
        new = m["extracted_rc"]
        assert new["discrete_capacitance_ff"] < old["discrete_capacitance_ff"]
        for port in ("INN", "INP", "OUT", "BIAS"):
            for key in ("port_capacitance_ff", "max_port_to_terminal_ohm"):
                assert new[key][port] < old[key][port]
