"""Offline contracts for the shared RTL, SPICE and IP flows."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import ip_package
from mg.agent.handlers import ams
from mg.ihp_librelane import corners_for
from mg.native_ip import normalized_recipe
from mg.native_ams import logic_model
from mg.pdk_profile import resolve
from mg.rtl import read_design, prepare_rtl

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("pdk,folder,n", [
    ("gf180mcuD","multi",1), ("sky130A","multi",3),
    ("sg13g2","ihp",3), ("sg13cmos5l","ihp",3)])
def test_shared_design_contract(pdk, folder, n, tmp_path):
    cfg = f"tests/rtl/{folder}/mixed_{pdk}.json"
    result = ams.check(dict(config=cfg), None)
    assert result.status == "PASS" and result.metrics["testbench"]
    profile = resolve(pdk)
    assert result.metrics["pdk"] == profile.name and len(corners_for(profile)) == n
    case = prepare_rtl(ROOT, f"tests/rtl/{folder}/count_{pdk}.json", tmp_path)
    recipe = json.loads(Path(case["config"]).read_text())
    assert recipe["STD_CELL_LIBRARY"] == profile.std_cell_library
    assert recipe["PDK"] == case["pdk_build"]["id"] == profile.name
    if pdk == "sky130A":
        assert recipe["DEFAULT_CORNER"] in corners_for(profile)
        assert len(recipe["LIB"]) == 3


def test_build_mismatch_same_revision():
    build = dict(id="ihp-sg13g2", version="b"*40, sources_sha256="a"*64, source="IHP-Open-PDK")
    meta = dict(cell="inv", pdk=build["id"], pdk_build=build)
    assert ip_package.identity(meta) == build
    with pytest.raises(ValueError, match="PDK mismatch"):
        ip_package.require_compatible(meta, dict(build,id="ihp-sg13cmos5l"))
    with pytest.raises(ValueError, match="source mismatch"):
        ip_package.identity(dict(meta, pdk_build=dict(build,source="open_pdks")))


def test_recipe_only_accepts_frozen_views(tmp_path):
    cfg = tmp_path/"config.json"
    files = dict(librelane_config=cfg, gds=tmp_path/"inv.gds")
    cfg.write_text('{"MACROS":{"inv":{"gds":["dir::inv.gds"]}}}')
    assert normalized_recipe(files)["MACROS"]["inv"]["gds"] == ["view::gds"]
    cfg.write_text('{"MACROS":{"inv":{"gds":["dir::other.gds"]}}}')
    with pytest.raises(ValueError, match="outside"):
        normalized_recipe(files)


@pytest.mark.parametrize("key,value", [
    ("package","../manifest.json"), ("testbench","../tb.v"),
    ("macro_config","unsupported"), ("package","tests/rtl/ihp/count_sg13g2.json")])
def test_no_ambiguous_or_unsafe_input(key, value, tmp_path):
    cfg = json.loads((ROOT/"tests/rtl/ihp/mixed_sg13g2.json").read_text())
    cfg["sources"] = ["top.v"]
    (tmp_path/"top.v").write_text("module count; endmodule")
    cfg["testbench"] = "top.v"
    (cfg if key=="testbench" else cfg["spice_macros"][0])[key] = value
    (tmp_path/"case.json").write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        read_design(tmp_path,"case.json")


def test_measured_logic_rejects_ambiguous_output(tmp_path, monkeypatch):
    from mg.composition import digest
    pex = tmp_path/"inv.spice"
    pex.write_text("* test")
    profile = resolve("sg13g2")
    ports = {"Y":"output", "A":"input", "VDD":"power", "VSS":"ground"}
    meta = dict(pdk=profile.name, cell="inv",hashes=dict(pex_spice=digest(pex)),
                ports=[dict(name=k,direction=v) for k,v in ports.items()])
    def fake(*args, **opts):
        return SimpleNamespace(op=lambda:SimpleNamespace(ok=True,value=lambda p:1.2-opts["sources"]["A"]))
    monkeypatch.setattr("mg.analysis.Testbench",fake)
    model,evidence = logic_model(profile,meta,pex,tmp_path)
    assert "module inv" in model and [r["output"] for r in evidence["table"]] == ["1","0"]
    monkeypatch.setattr("mg.analysis.Testbench",lambda *a,**k:
                        SimpleNamespace(op=lambda:SimpleNamespace(ok=True,value=lambda p:.6)))
    with pytest.raises(ValueError,match="ambiguous"):
        logic_model(profile,meta,pex,tmp_path)


def test_native_pair_counts_include_bars_drops_and_all_cuts():
    from mg.ihp_layout import pair_metrics
    from mg.agent.handlers.layout import _balance_gate
    from mg.agent.envelope import Result
    routes = [dict(net=n, right_nm=1000, left_nm=0, y_nm=2000,
                   drops_nm=[[100,1000],[400,1000]]) for n in ("VINP","VINN")]
    pairs = pair_metrics(["VINP","VINN"],routes,{},True)
    assert pairs[0]["length_p_um"] == 3 and pairs[0]["vias_p"] == 4
    r = Result(tool="layout.generate",metrics=dict(diff_pairs=pairs))
    assert _balance_gate(r)
    pairs[0]["vias_n"] -= 1
    assert not _balance_gate(r)
    assert r.errors[0]["code"] == "PAIR_IMBALANCE"


def test_sky_variants_respect_ordinary_guardring():
    from mg.agent.handlers.rc_search import variants
    cases = list(variants({}, None, {"guardring":"ordinary"}, compact_rings=False))
    assert cases and all("compact_rings" not in opts.get("macro_config",{}) for _,opts in cases)


def test_reject_unrequested_geometry_on_mixed_top():
    with pytest.raises(ValueError,match="fixed geometry"):
        ams.harden(dict(config="tests/rtl/ihp/mixed_sg13g2.json", fixed_geometry={}),None)


@pytest.mark.skipif(os.getenv("MG_TEST_MULTI_PDK")!="1",reason="local PDKs and LibreLane required")
@pytest.mark.parametrize("pdk,folder,spice", [
    ("gf180mcuD","multi","inverter.spice"), ("sky130A","multi","sky130/inverter.spice"),
    ("sg13g2","ihp","ihp/inverter.spice"), ("sg13cmos5l","ihp","ihp/inverter.spice")])
def test_live_ip_and_mixed(pdk,folder,spice):
    import subprocess
    def run(*args):
        proc = subprocess.run([str(ROOT/"scripts/mg"),*args],cwd=ROOT,text=True,capture_output=True,timeout=1000)
        r = json.loads(proc.stdout)
        assert proc.returncode==0 and r["status"]=="PASS", (r["summary"],r["issues"])
        return r
    base = f"tests/rtl/{folder}"
    mixed = f"{base}/mixed_{pdk}.json"
    entry = json.loads((ROOT/mixed).read_text())["spice_macros"][0]
    options = ["--macro-config",json.dumps(entry["macro_config"])] if "macro_config" in entry else []
    analog = run("ip","generate","--netlist","tests/netlists/"+spice,"--pdk",pdk,*options,"--wait-s","900")
    pkg = analog["artifacts"]["package"]
    pin = ("in","out") if pdk=="gf180mcuD" else ("IN","OUT")
    timing = run("ip","characterize","--package",pkg,"--input",pin[0],"--output",pin[1],"--wait-s","900")
    assert timing["metrics"]["arcs"]==24
    count = run("rtl","generate","--config",f"{base}/count_{pdk}.json","--wait-s","900")
    run("ams","check","--config",mixed)
    top = run("ams","run","--config",mixed,"--wait-s","900")
    assert top["metrics"]["digital_sta"]["status"]=="PASS"
    assert set(top["metrics"]["functional"]["simulations"])=={"rtl","gates"}
    assert top["metrics"]["macro_count"]==1 and top["metrics"]["stdcells"]>0
    for result,kind in [(analog,"analog"),(count,"digital"),(top,"mixed-signal")]:
        checked = run("ip","check","--package",result["artifacts"]["package"])
        assert checked["metrics"]["kind"]==kind and checked["metrics"]["pdk"]==resolve(pdk).name


@pytest.mark.skipif(os.getenv("MG_TEST_HYBRID_IP") != "1", reason="local PDKs and LibreLane required")
@pytest.mark.parametrize("pdk,deep,x", [
    ("gf180mcuD", False, 56.3), ("gf180mcuD", True, 53.19),
    ("sky130A", False, 67), ("sky130A", True, 65.35),
    ("sg13g2", False, 62.8), ("sg13g2", True, 59.89), ("sg13cmos5l", False, 62.8),
])
def test_hybrid_inverter_in_rtl(pdk, deep, x):
    import subprocess
    import tempfile

    def run(*args):
        proc = subprocess.run([str(ROOT/"scripts/mg"), "ip", *args], cwd=ROOT,
                              text=True, capture_output=True, timeout=1300)
        result = json.loads(proc.stdout)
        assert proc.returncode == 0 and result["status"] == "PASS", result["issues"]
        return result

    folder = "ihp" if pdk.startswith("sg") else "multi"
    cfg = json.loads((ROOT/"tests"/"rtl"/folder/f"mixed_{pdk}.json").read_text())
    entry = cfg["spice_macros"][0]
    source = entry.pop("netlist")
    if folder == "ihp":
        source = "tests/netlists/ihp/inverter_hybrid.spice"
    selection = ("--isolation", "dnwell") if deep else ("--hints", '{"routing_style":"hybrid"}')
    ip = run("generate", "--netlist", source, "--pdk", pdk, *selection,
             "--wait-s", "600")
    snapshot = json.loads(Path(ip["artifacts"]["matching"]).read_text())
    assert bool(snapshot["metrics"].get("isolation", {}).get("contains_dnwell")) == deep
    package = ip["artifacts"]["package"]
    run("check", "--package", package)
    entry.pop("macro_config", None)
    # Align the M3 pin span to the two vertical straps of each fixture grid.
    entry.update(package=package, location=[x, 70])
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        path = Path(folder)/"parent.json"
        path.write_text(json.dumps(cfg))
        result = run("qualify", "--package", package, "--config", str(path.relative_to(ROOT)),
                     "--wait-s", "1200")
    m = result["metrics"]
    assert m["stdcells"] > 0 and m["macro_count"] == 1
    assert m["physical"] == m["digital_sta"]["status"] == "PASS"
    assert m["checks"]["design__power_grid_violation__count"] == 0
    assert len(m["embedded"]) == 1 and next(iter(m["embedded"].values()))["xor"] == "PASS"
    assert all(m["functional"]["simulations"][stage]["status"] == "PASS" for stage in ("rtl", "gates"))


def test_ip_isolation_cannot_be_lost_or_override_explicit_configuration():
    from mg.agent.handlers.ip import generate

    base = dict(pdk="sg13g2", netlist="tests/netlists/ihp/inverter_hybrid.spice",
                isolation="dnwell")
    for args, error in [
        (dict(manifest="unused.json", isolation="dnwell"), "requires a SPICE netlist"),
        (dict(base, hints={"routing_style": "hybrid", "isolation": "auto"}), "Conflicting isolation"),
        (dict(base, macro_config={"guardring": "ordinary"}), "fixed pin access"),
    ]:
        result = generate(args, None)
        assert result.status == "FAIL"
        assert error in result.issues[0]["message"]


@pytest.mark.parametrize("override", [False, True])
def test_native_manifest_reopens_from_design_directory(tmp_path, monkeypatch, override):
    """A CLI workspace can provide relative paths even when outside the repo."""
    from mg import native_ip
    from mg.agent.handlers import ip

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MG_OUT", raising=False)
    root = tmp_path / "mg"
    if override:
        root = tmp_path / "custom outputs"
        monkeypatch.setenv("MG_OUT", str(root))
    project = root / "inv"
    folder = Path("layout-4")
    (project / folder).mkdir(parents=True)
    monkeypatch.chdir(project)
    profile = resolve("gf180mcuD")
    monkeypatch.setattr(native_ip, "physical_interface", lambda *_: {"pins": []})
    monkeypatch.setattr(ip_package, "installed_pdk", ip_package.unknown_pdk)
    artifacts = {}
    for key in ("gds", "lef", "verilog", "svg", "spice", "pex"):
        path = folder / f"inv.{key}"
        path.write_text(key)
        artifacts[key] = str(path)
    (folder / "inv_extracted.spice").write_text("extracted")
    artifacts["report"] = str(folder / "verification.json")
    report = dict(
        cell_name="inv", pdk=profile.name, all_pass=True, pex_evidence={"valid": True},
        metrics={}, verified_gds_sha256="fixture", verification={}, drc_signoff={}, pex={},
        drc={"report_path": artifacts["report"]}, lvs={"report_path": artifacts["report"]},
    )
    Path(artifacts["report"]).write_text(json.dumps(report))
    manifest = native_ip.analog_views(profile, ".subckt inv A Y\n.ends inv", artifacts)
    monkeypatch.chdir(tmp_path)
    metadata, files = ip.views(manifest)
    assert files["gds"] == project / folder / "inv.gds"
    assert metadata["files"]["gds"] == "inv.gds"
    files["gds"].write_text("changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        ip.views(manifest)
