import json
from pathlib import Path

import pytest

from mg.agent.handlers.audit import grade, WEIGHTS
from mg.agent.handlers.benchmark import CASES, NOMINAL, conditions, fixture, views, sha
from mg.agent.handlers.layout import differential_pins
from mg.pex_evidence import inspect_pex


def test_audit_needs_coverage_and_caps_critical_failures():
    rows = [dict(axis=a, status="PASS") for a in WEIGHTS]
    assert grade(rows[:-1])["grade"] is None
    assert grade(rows)["grade"] == "A+"
    rows.append(dict(axis="errors", status="FAIL", critical=True))
    assert grade(rows)["grade"] == "D"


@pytest.mark.parametrize("cell", CASES)
def test_fixture_legal(cell):
    from mg.netlist_check import check_netlist
    from mg.pdk_profile import load
    result = check_netlist(fixture(cell).read_text(), load("gf180mcuD"))
    assert not [i for i in result["issues"] if i["severity"] == "error"]


def test_points():
    for limited, count in [(False,45),(True,27)]:
        pts = list(conditions(True,limited))
        assert len(set(pts)) == len(pts) == count
        assert pts[0] == NOMINAL
    assert list(conditions(False,False)) == [NOMINAL]
    with pytest.raises(ValueError):
        fixture("../unknown")


def test_matching_pin_edges():
    cfg = differential_pins(["VDD", "VSS", "INP", "INN"])
    assert cfg["groups"] == [{"edge": "N", "pins": ["INN", "INP"], "symmetric": True, "ordered": False}]
    assert differential_pins(["VDD","VSS","INP","INN","OUTP","OUTN"]) is None
    assert differential_pins(["in","out","vdd","vss"]) is None


def test_incomplete_extraction(tmp_path):
    p = tmp_path/"sample.pex.spice"
    assert not inspect_pex(p,"sample",3)["valid"]
    base = ".subckt sample x y\nX1 x y vss vss nfet_03v3\nC1 x y 1f\n"
    p.write_text(base+".ends\n")
    assert inspect_pex(p,"sample",2)["valid"]
    assert not inspect_pex(p,"sample",3)["valid"]
    p.write_text(base+"R1 x y 10\n")
    assert not inspect_pex(p,"sample",3)["valid"]
    p.write_text(base+"R1 x y 10\n.ends\n")
    assert inspect_pex(p,"sample",3)["valid"]
    assert not inspect_pex(p,"other",3)["valid"]


def test_stale_or_escaping_view(tmp_path,monkeypatch):
    monkeypatch.setenv("MG_OUT",str(tmp_path))
    m = tmp_path/"test.views.json"
    src = tmp_path/"test.spice"
    src.write_text("initial")
    doc = dict(schema="mg.views/2",pdk="gf180mcuD",files={"dut_spice":src.name},hashes={"dut_spice":sha(src)})
    m.write_text(json.dumps(doc))
    assert views(m)[1]["dut_spice"] == src
    src.write_text("changed")
    with pytest.raises(ValueError,match="hash"):
        views(m)
    doc["files"]["dut_spice"] = "../test.spice"
    m.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        views(m)


def test_hierarchy_and_parameter_scopes():
    from mg.elaboration import flatten
    models = {"nfet_03v3", "pfet_03v3"}
    path = Path(__file__).parent/"benchmarks/buffer.spice"
    netlist,origins = flatten(path.read_text(), "buffer", models)
    assert netlist.count(".subckt") == 1
    assert origins["xm1__xsecond"] == "xsecond/xm1"
    assert "xm2__xsecond z mid vdd vdd pfet_03v3 w=8u" in netlist
    with pytest.raises(ValueError,match="recursive"):
        flatten(".subckt a n\nX1 n a\n.ends","a",models)
    with pytest.raises(ValueError):
        flatten(".subckt a n\n.param p={open('forbidden')}\nX1 n a\n.ends","a",models)


def test_physical_bus_port_names(tmp_path):
    from mg.composite_bundle import physical_ports,lef_interface
    from mg.outputs import write_verilog,PortSpec
    pins = physical_ports([dict(name="data",width=2)])
    lef = "SIZE 3 BY 2 ;\n"+"\n".join(
        f"PIN {name}\n DIRECTION INPUT ; USE SIGNAL ; PORT LAYER Metal4 ; RECT 0 0 1 1 ; END\nEND {name}"
        for name in pins)
    assert {p["name"] for p in lef_interface(lef)["pins"]} == {"data[0]","data[1]"}
    verilog = Path(write_verilog("top",[PortSpec("data","input",2)],str(tmp_path))).read_text()
    assert "[1:0] data;" in verilog


def test_2d_mirror_preserves_units():
    from mg.placement_engine import PlacementConfig, _plan_arrays
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    ctx = build_design_context(parse_netlist_with_pdk(fixture("current_mirror").read_text()),None)
    arrays = _plan_arrays(ctx,PlacementConfig(array_rows=2),None)
    score, = [entry["score"] for entry in arrays.values()]
    assert score.rows == 2 and score.centroid_error == 0
    assert sorted(sum(score.grid,[])) == list("AAAABBBB")
    with pytest.raises(ValueError):
        PlacementConfig(array_rows=3)


def test_repeated_rtl_uses_one_source(tmp_path):
    from mg.composition import validate_composition
    (tmp_path/"shared.sv").write_text("module a(); endmodule\nmodule b(); endmodule\n")
    config = dict(schema="mg.composition/1", name="top",pdk="gf180mcuD",
                  ports=[dict(name="vdd",kind="power"),dict(name="vss",kind="ground")],
                  children=[dict(instance="u_"+name,rtl=dict(module=name,sources=["shared.sv"],ports=[]),
                                 connections={}) for name in ("a","b")])
    assert len(validate_composition(config,root=tmp_path)["sources"])==1


def test_flow_rejects_pre_failure_even_if_post_passes(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from mg.agent.handlers import flow
    from mg.agent.envelope import Result
    def stage(tool,args,ctx,name):
        return Result(tool=tool,status="FAIL" if name=="2_pre_layout" else "PASS",
                      artifacts={"pex":"output.pex.spice"},run_dir=str(tmp_path))
    monkeypatch.setattr(flow,"_call",stage)
    result = flow.run({"recipe":"ota","pdk":"gf180mcuD"},SimpleNamespace(run_dir=tmp_path))
    assert result.status=="PARTIAL"


def test_rectangular_mim_plate_preserves_requested_area():
    from mg.passives import CAPM, mim_cap
    for width, length in [(5, 10), (10, 5), (5, 5)]:
        polygon, = mim_cap(width, length=length).get_polygons(by_spec=True)[CAPM]
        assert tuple(polygon.max(axis=0) - polygon.min(axis=0)) == (width, length)
    with pytest.raises(ValueError):
        mim_cap(10, length=4)
    with pytest.raises(ValueError):
        mim_cap(10, length=5, stack="m2m3")


def test_nominal_lib_grid_requires_both_edges():
    from mg.agent.handlers.ip import _nominal_lib
    arcs = [dict(output_edge=edge, input_ramp_ns=slew, load_ff=load, delay_ns=.2, transition_ns=.1)
            for edge in ("rise", "fall") for slew in (.1,.5,1.) for load in (10,50,100)]
    lib = _nominal_lib("inv", "A", "Y", True, arcs)
    assert "negative_unate" in lib and lib.count("values (") == 4
    with pytest.raises(ValueError):
        _nominal_lib("inv", "A", "Y", True, arcs[:-1])
    arcs[0]["delay_ns"] = float("nan")
    with pytest.raises(ValueError):
        _nominal_lib("inv", "A", "Y", True, arcs)


def test_partial_grade_excludes_unobserved_axes():
    report = grade([dict(axis="function", status=s) for s in ["PASS"]*4+["FAIL"]])
    assert report["grade"] is None and report["observed_grade"] == "B"
    assert report["weight_covered"] == 25
    assert grade([])["status"] == "NOT RUN"


@pytest.mark.parametrize("kind", ["serdes8", "dac8", "sar8", "pll"])
def test_ams_bench_bound_to_composition(kind, tmp_path, monkeypatch):
    from mg import ams_examples, ams_project
    names = {"serdes8":["inverter"], "dac8":["r2r8"], "sar8":["sample_hold","cdac8","strongarm"],
             "pll":["charge_pump","loop_vco"]}[kind]
    composition = getattr(ams_examples,kind)(*names)
    path = tmp_path/"system.json"
    path.write_text(json.dumps(composition))
    cfg = dict(schema="mg.ams/2",pdk="gf180mcuD",bench=kind,composition=path.name)
    monkeypatch.setattr(ams_project, "validate_composition", lambda *a, **k: {"sources":[]})
    monkeypatch.setattr(ams_project, "resolve_floorplan", lambda checked: None)
    monkeypatch.setattr(ams_project, "physical", lambda *a: None)
    monkeypatch.setattr(ams_project, "views", lambda name: ({"cell": name}, {"dut_spice":path, "pex_spice":path}))
    assert ams_project.validate(cfg,tmp_path)["timing"] == "NOT RUN"
    composition["clock"]["period_ns"] += 1
    path.write_text(json.dumps(composition))
    with pytest.raises(ValueError,match="topology"):
        ams_project.validate(cfg,tmp_path)


def test_ams_corner_keeps_failure_and_context(tmp_path,monkeypatch):
    from mg import ams_project
    def fail(*args):
        raise ValueError("missing samples")
    monkeypatch.setattr(ams_project,"dac",fail)
    data=ams_project.electrical({"bench":"dac8"},tmp_path,tmp_path)
    assert data == {"status":"FAIL","reason":"missing samples","corner":"typical","temp":27,"vdd":3.3}
    assert json.loads((tmp_path/"point0/measurement.json").read_text()) == data


def test_analog_drive_levels_follow_supply():
    from mg.ams_project import _wave
    assert _wave([(10,0),(20,1),(30,0)],3.0) == "PWL(0 0 20n 0.0 20.2n 3.0 30n 3.0 30.2n 0.0)"


def test_audit_cli_preserves_structured_arguments():
    from mg.agent.cli import UsageError, _coerce
    from mg.agent import registry
    schema = registry.get("audit.run").schema["properties"]["observations"]
    rows = [{"result":"result.json","axis":"verification","critical":True}]
    assert _coerce("observations",schema,[json.dumps(rows)]) == rows
    with pytest.raises(UsageError):
        _coerce("observations",schema,["invalid"])


@pytest.mark.parametrize("scenario",["clear","blocked","via","branch","large"])
def test_single_layer_balance_is_bounded(scenario):
    from test_diff_pair_routing import build
    from mg.design_context import RoutePlan, Segment, Via
    _, router, _, (x, y) = build()
    short = RoutePlan(net="INP", segments=[Segment(net="INP",layer="met3",
        x1=x(30),y1=y(30),x2=x(50),y2=y(30),width=.28)])
    if scenario=="branch":
        short.segments.append(Segment(net="INP",layer="met3",x1=x(40),y1=y(30),x2=x(40),y2=y(32),width=.28))
    if scenario=="blocked":
        for j in (29,31):
            for i in range(30,51):
                router.occ.block("met3",(i,j),"other")
    if scenario=="via":
        short.vias.append(Via("INP",x(30),y(30),"met2","met3",.5))
    stop = {"branch":56,"large":70}.get(scenario,54)
    long = RoutePlan(net="INN",segments=[Segment(net="INN",layer="met3",
        x1=x(30),y1=y(50),x2=x(stop),y2=y(50),width=.28)])
    initial = short.wire_length()
    added = router._balance_short_run(short,long)
    if scenario=="clear":
        assert added>0 and short.wire_length()==pytest.approx(long.wire_length())
        assert len(short.segments)==5
    else:
        assert added==0 and short.wire_length()==initial


def test_digital_sta_never_qualifies_macro_timing(tmp_path):
    from mg.agent.handlers.ams import digital_sta
    assert digital_sta(tmp_path)["status"] == "NOT RUN"
    path = tmp_path/"runs/qualification/final/metrics.json"
    path.parent.mkdir(parents=True)
    data = {f"timing__{kind}{key}__corner:nom":0 for kind in ("setup","hold")
            for key in ("__ws","__wns","__tns","_vio__count")}
    path.write_text(json.dumps(data))
    assert digital_sta(tmp_path)["status"]=="PASS"
    assert digital_sta(tmp_path)["macro_timing"]=="NOT RUN"
    data["timing__hold__ws__corner:nom"] = -.1
    path.write_text(json.dumps(data))
    assert digital_sta(tmp_path)["status"]=="FAIL"
    del data["timing__hold__ws__corner:nom"]
    path.write_text(json.dumps(data))
    assert digital_sta(tmp_path)["status"]=="PARTIAL"


@pytest.mark.parametrize("explicit", [False, True])
def test_pin_retry_keeps_requested_layout_and_view(tmp_path, monkeypatch, explicit):
    from types import SimpleNamespace
    from mg.agent.handlers import flow, layout
    from mg.agent.envelope import Result

    ctx = SimpleNamespace(run_dir=tmp_path)
    rejected = Result(tool="layout.generate", status="FAIL", summary="LVS mismatch",
                      metrics=dict(inferred_pin_groups=["inputs"], all_pass=False, drc_signoff="PASS"))
    monkeypatch.setattr(layout, "_generate", lambda args, ctx: rejected)
    calls = []

    def retry(tool, args, ctx, sub):
        calls.append(args["macro_config"])
        folder = ctx.run_dir / sub
        folder.mkdir()
        (folder / "layout.json").write_text(json.dumps(dict(cell="selected", size_um=[1, 2])))
        return Result(tool=tool, status="FAIL", summary="matching failure",
                      metrics=dict(all_pass=True, pex=True))

    monkeypatch.setattr(flow, "_call", retry)
    result = layout.generate({"macro_config": {}} if explicit else {}, ctx)
    assert result.status == "FAIL"
    if explicit:
        assert calls == [] and result is rejected
    else:
        assert calls == [{}] and result.metrics["rejected_pin_groups"] == ["inputs"]
        assert layout.view(dict(run=str(tmp_path), format="json"), ctx).data["layout"]["cell"] == "selected"


def test_input_charge_subtracts_leakage_and_checks_polarity():
    from mg.agent.handlers.ip import _input_cap_pf
    times = [i * 1e-9 for i in range(11)]
    currents = [1e-9] * 11
    currents[2] -= 3.3e-6
    assert _input_cap_pf(times, currents, 2e-9, 3.3, "rise") == pytest.approx(.001)
    with pytest.raises(ValueError):
        _input_cap_pf(times, currents, 2e-9, 3.3, "fall")
    with pytest.raises(ValueError):
        _input_cap_pf(times[:3], currents[:3], 2e-9, 3.3, "rise")


@pytest.mark.parametrize("line", [
    "XR1 a b b ppolyf_u_1k r_width=0.5u r_length=50u",
    "XC1 a b cap_mim_2f0_m4m5_noshield c_width=10u c_length=4u",
])
def test_reject_undersized_gf180_passive(line):
    from mg.netlist_check import check_netlist
    from mg.pdk_profile import load
    report = check_netlist(f".subckt passive a b\n{line}\n.ends", load("gf180mcuD"))
    assert any(i["code"] == "SIZE_RANGE" and i["severity"] == "error" for i in report["issues"])


def test_kelvin_feedback_and_tracking_bias(tmp_path):
    from mg.measure import bind_ldo_ports, find_loop_breaks, measure_ldo, LdoUsageError
    ports = dict(vref="ref", vout="out", sense="sense", vbias="vb")
    text = fixture("ldo").read_text()
    binding = bind_ldo_ports("vdd vss ref out sense vb".split(), ports)
    assert find_loop_breaks(text, "ldo", binding["sense"]) == [{"element":"XR1","net":"sense"}]
    with pytest.raises(LdoUsageError, match="vbias_drop"):
        measure_ldo(text, ports=ports, workdir=str(tmp_path), pdk="gf180mcuD")


def test_kelvin_pex_break_requires_unique_path():
    from mg.measure import kelvin_loop_break
    header = ".subckt ldo sense out vss\nR5 sense sense.t0 11\nC1 sense vss 10f\n"
    assert kelvin_loop_break(header + ".ends", "ldo", "sense") == [dict(element="R5", net="sense")]
    for branch in ("R2 x sense 0.1", "XM1 d sense s b nfet_03v3"):
        assert not kelvin_loop_break(header + branch + "\n.ends", "ldo", "sense")


@pytest.mark.parametrize("actual", [0,1,127,128,181,255,None])
def test_adc_sweep_uses_measured_latch_decisions(actual, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from mg import ams_project
    records = [((code >> (8-i)) << (8-i)) | (1 << (7-i))
               for code in range(256) for i in range(8)]
    histories = []

    def replay(deck, point, trim, vin, trials, directory):
        histories.append(trials)
        values = [1.65 if actual is None else 3.3 * (actual >= code) for _, code in trials]
        return SimpleNamespace(x=[(1990+i*1000)*1e-9 for i in range(8)],get=lambda probe:values)

    monkeypatch.setattr(ams_project, "_sar_waveform", replay)
    row = ams_project._sar_conversion(("deck",NOMINAL,0,records,0.0,tmp_path))
    assert row["code"] == actual
    if actual is not None:
        assert [r for _,r in histories[-1]] == records[actual*8:(actual+1)*8]
        assert len(histories)<=9


def test_interface_lib_can_be_read_without_inventing_arcs(tmp_path):
    from mg.outputs import write_lib
    lib = Path(write_lib("cell_a", [], str(tmp_path))).read_text()
    for edge in ("rise", "fall"):
        for threshold, percent in (("input", 50), ("output", 50), ("slew_lower", 20), ("slew_upper", 80)):
            assert f"{threshold}_threshold_pct_{edge} : {percent};" in lib
    assert "timing (" not in lib


def test_invalid_adc_sweep_density(tmp_path, monkeypatch):
    from mg import ams_project
    from mg.ams_examples import sar8
    source = tmp_path / "system.json"
    source.write_text(json.dumps(sar8("sample", "cdac", "cmp")))
    cfg = dict(schema="mg.ams/2", pdk="gf180mcuD", composition=source.name, bench="sar8")
    monkeypatch.setattr(ams_project, "validate_composition", lambda *a, **k: {"sources":[]})
    monkeypatch.setattr(ams_project, "resolve_floorplan", lambda checked: None)
    monkeypatch.setattr(ams_project, "physical", lambda *a: None)
    monkeypatch.setattr(ams_project, "views", lambda name: ({"cell":name}, {"dut_spice":source,"pex_spice":source}))
    for params in [dict(substeps=10),dict(sweep=True,substeps=11),dict(sweep=True,pvt=True)]:
        with pytest.raises(ValueError):
            ams_project.validate({**cfg,**params},tmp_path)
