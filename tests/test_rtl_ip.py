"""Digital implementation contracts. No PDK install or container needed here."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import rtl
from mg.agent import registry
from mg.agent.handlers import ip
from mg.agent.handlers import rtl as handler

ROOT = Path(__file__).resolve().parents[1]
CONFIG = "examples/rtl/divider.json"


def test_cli_and_mcp_prepare(tmp_path, monkeypatch):
    tool = registry.get("rtl.generate")
    assert registry.load_handler(tool) is handler.generate and tool.long
    assert "rtl_generate" in {t["name"] for t in registry.mcp_tools()}
    monkeypatch.setattr(handler, "repo_root", lambda: ROOT)
    result = handler.generate({"config": CONFIG, "prepare_only": True}, SimpleNamespace(run_dir=tmp_path))
    assert result.status == "NOT RUN" and "gds" not in result.artifacts
    config = json.loads((tmp_path / "config.json").read_text())
    assert config["STA_CORNERS"] == ["nom_tt_025C_3v30"]
    assert config["LIB"]["*_tt_025C_3v30"][0].endswith("__tt_025C_3v30.lib")
    assert config["RT_MAX_LAYER"] == "Metal4" and not config["PDN_MULTILAYER"]
    assert config["CLOCK_PERIOD"] == 50 and config["CLOCK_PORT"] == "clk"
    src = tmp_path / "rtl/mbg_divider.v"
    assert src.read_bytes() == (ROOT / "examples/rtl/mbg_divider.v").read_bytes()
    assert result.metrics["rtl_sha256"] == {src.name: rtl.digest(src)}


@pytest.mark.parametrize("change", [
    {"top": "bad/../top"}, {"top": "module"}, {"pdk": "nonexistent-pdk"},
    {"die_area": [0, 0, True, 10]}, {"clock": {"port": "clk", "period_ns": float("nan")}},
    {"clock": {"port": "clk", "period_ns": -10}}, {"sources": []}, {"sources": ["../outside.v"]},
    {"sources": ["/outside.v"]}, {"sources": ["a.v", "a.v"]}, {"EXTRA_LEFS": ["etc"]},
])
def test_reject_invalid_design(tmp_path, change):
    cfg = json.loads((ROOT / CONFIG).read_text())
    cfg.update(change)
    (tmp_path / "cfg.json").write_text(json.dumps(cfg))
    (tmp_path / "a.v").write_text("module a; endmodule")
    with pytest.raises(ValueError):
        rtl.prepare_rtl(tmp_path, "cfg.json", tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_reject_external_source_or_include(tmp_path):
    cfg = json.loads((ROOT / CONFIG).read_text())
    cfg.update(sources=["a.v"])
    root = tmp_path / "root"
    root.mkdir()
    (root / "design.json").write_text(json.dumps(cfg))
    (tmp_path / "a.v").write_text("")
    (root / "a.v").symlink_to(tmp_path / "a.v")
    with pytest.raises(ValueError, match="outside"):
        rtl.read_design(root, "design.json")
    (root / "a.v").unlink()
    (root / "a.v").write_text('`include "outside.v"')
    with pytest.raises(ValueError, match="self-contained"):
        rtl.read_design(root, "design.json")


def test_conflicting_ip_inputs():
    with pytest.raises(ValueError, match="exactly one"):
        ip.generate({"netlist": "a.spice", "rtl_config": CONFIG}, None)


def test_no_container_does_not_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(handler, "repo_root", lambda: ROOT)
    monkeypatch.setattr(handler, "_local_container_image", lambda image, pdk: (False, "missing"))
    result = ip.generate({"rtl_config": CONFIG}, SimpleNamespace(run_dir=tmp_path))
    assert result.tool == "ip.generate" and result.status == "NOT AVAILABLE"
    assert not result.artifacts


def test_timing_and_physical_gates(tmp_path):
    from mg.integrate import LIBRELANE_REQUIRED_CHECKS
    m = dict.fromkeys((*LIBRELANE_REQUIRED_CHECKS, "route__antenna_violation__count", "synthesis__check_error__count"), 0)
    path = tmp_path / "metrics.json"
    path.write_text(json.dumps(m))
    with pytest.raises(ValueError, match="setup and hold"):
        rtl._timing(path)
    for kind in ("setup", "hold"):
        for metric in ("__ws", "__wns", "__tns", "_vio__count"):
            m[f"timing__{kind}{metric}__corner:nom_tt_025C_3v30"] = 0
    path.write_text(json.dumps(m))
    assert rtl._timing(path)["status"] == "PASS"
    for k, v in [("timing__hold__ws__corner:nom_tt_025C_3v30", -0.01),
                 ("design__lvs_error__count", 1), ("route__drc_errors", None),
                 ("timing__setup__ws__corner:nom_tt_025C_3v30", 1e30)]:
        path.write_text(json.dumps({**m, k: v}))
        with pytest.raises(ValueError):
            rtl._timing(path)


def test_bus_and_power_pin_contract():
    header = {"modules": {"a": {"ports": {"clk": {"direction": "input", "bits": [2]},
                                            "d": {"direction": "output", "bits": [3, 4]}}}}}
    pins = [dict(name="clk", kind="digital", direction="input")]
    pins += [dict(name=f"d[{i}]", kind="digital", direction="output") for i in range(2)]
    pins += [dict(name=n, kind=k, shapes=[{"layer": "met4"}]) for n,k in (("VDD","power"),("VSS","ground"))]
    assert rtl._ports(header, {"pins": pins}, "a", "clk")[1]["width"] == 2
    with pytest.raises(ValueError, match="scalar"):
        rtl._ports(header, {"pins": pins}, "a", "d")
    pins[-1]["shapes"].append({"layer": "met5"})
    with pytest.raises(ValueError, match="Metal4"):
        rtl._ports(header, {"pins": pins}, "a", "clk")


def test_stale_digital_manifest(tmp_path):
    (tmp_path / "cell.gds").write_bytes(b"changed")
    manifest = tmp_path / "cell.views.json"
    manifest.write_text(json.dumps({"files": {"gds": "cell.gds"}, "hashes": {"gds": "0"*64}}))
    with pytest.raises(ValueError, match="hash mismatch"):
        rtl.verify_manifest(manifest)


def test_parent_selects_digital_timing_and_retains_cell_names(tmp_path):
    from mg.integrate import Module, write_librelane_config
    ports = [{"name": "VDD", "direction": "power"}, {"name": "VSS", "direction": "ground"}]
    files = {"gds": "leaf.gds", "lef": "leaf.lef", "lib": "leaf.lib"}
    for name in files.values():
        (tmp_path / name).write_text("MACRO leaf\n  SIZE 10 BY 10 ;\nEND leaf\n")
    module = Module("leaf", str(tmp_path), files, ports, schema="mg.views/2", pdk=rtl.PDK, kind="rtl")
    def config():
        path = write_librelane_config("top", [module], str(tmp_path), pdk=rtl.PDK,
                                      supply_map={"u_leaf": {"VDD": "vdd", "VSS": "vss"}})
        return json.loads(Path(path).read_text())
    ll = config()
    assert ll["PRIMARY_GDSII_STREAMOUT_TOOL"] == "klayout"
    assert ll["MACROS"]["leaf"]["lib"] == {"nom_tt_025C_3v30": ["dir::leaf.lib"]}
    module.kind = "analog"
    assert "lib" not in config()["MACROS"]["leaf"]


def test_source_order_survives_sorted_evidence(tmp_path):
    cfg = json.loads((ROOT / CONFIG).read_text())
    cfg["sources"] = ["z_pkg.sv", "a.v"]
    for src in cfg["sources"]:
        (tmp_path / src).write_text("// test source")
    (tmp_path / "design.json").write_text(json.dumps(cfg))
    case = rtl.prepare_rtl(tmp_path, "design.json", tmp_path / "out")
    restored = json.loads(json.dumps(case, sort_keys=True))
    assert rtl.recipe(restored["design"], restored["rtl_order"])["VERILOG_FILES"] == [
        "dir::rtl/z_pkg.sv", "dir::rtl/a.v"]


def test_broken_package_blocks_downstream_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(ip, "repo_root", lambda: tmp_path)
    (tmp_path / "manifest.json").write_text(json.dumps({"schema": "mg.ip/1", "views": "absent.views.json"}))
    for action in (ip.check, ip.qualify, ip.characterize):
        result = action({"package": "manifest.json"}, None)
        assert result.status == "FAIL" and result.issues[0]["code"] == "IP_INTEGRITY"
