"""Manual SPICE starter projects use the same workspace as design.init."""

import json
import shlex
from pathlib import Path

import pytest

from mg.agent import cli, registry
from tests.test_agent_cli import run


def invoke(root, *args):
    code, lines, process = run(*args, env={"MG_OUT": str(root)})
    assert len(lines) == 1, process.stderr
    result = json.loads(lines[0])
    assert result["schema"] == "mg.result/1"
    return code, result


@pytest.mark.parametrize(
    "pdk,canonical,nmos,width,fingers,supply",
    [
        ("gf180", "gf180mcuD", "nfet_03v3", "2u", "nf", 3.3),
        ("sky130", "sky130A", "sky130_fd_pr__nfet_01v8", "2", "nf", 1.8),
        ("sg13g2", "ihp-sg13g2", "sg13_lv_nmos", "2u", "ng", 1.2),
        ("sg13cmos", "ihp-sg13cmos5l", "sg13_lv_nmos", "2u", "ng", 1.2),
    ],
)
@pytest.mark.parametrize("template", ["inverter", "ota", "current-mirror", "blank"])
def test_templates_use_native_models_and_runnable_arguments(
    tmp_path, pdk, canonical, nmos, width, fingers, supply, template
):
    root = tmp_path / "manual projects"
    code, result = invoke(root, "project", "init", "amp-01", "--pdk", pdk, "--template", template)
    assert (code, result["status"]) == (0, "PASS")
    ws = root / "amp-01"
    assert all(Path(value).exists() for value in result["artifacts"].values())
    spice = (ws / "generated_netlist.spice").read_text()
    assert ".subckt amp_01 " in spice and spice.endswith(".ends amp_01\n")
    expected_width = width.replace("2", "4") if template == "current-mirror" else width
    assert f"{nmos} W={expected_width} " in spice and f"{fingers}=2" in spice
    assert result["metrics"]["supply_v"] == supply
    experiment = json.loads((ws / "experiment.json").read_text())
    assert experiment["pdk"] == canonical
    assert experiment["metadata"]["template"] == template
    assert experiment["artifacts"]["netlist"] == "generated_netlist.spice"
    for command in result["next"][-3:-1]:
        _, group, action, *args = shlex.split(command)
        parsed, _ = cli.parse_args(registry.get(f"{group}.{action}"), args)
        assert parsed["design"] == "amp-01" and parsed["pdk"] == canonical
        if group == "layout":
            assert parsed["pex_mode"] == 3
        else:
            assert parsed["analysis"] == "op"
            assert parsed["supplies"]["VDD"] == supply
            assert parsed["supplies"]["VSS"] == 0
            if template == "current-mirror":
                # The macro guard ring requires both rails even on an NMOS mirror.
                assert "REF OUT VDD VSS" in spice
                assert "XM3 REF REF VDD VDD" in spice
                assert "REF" not in parsed["supplies"]
    if template == "blank":
        assert not any(line.startswith("XM") for line in spice.splitlines())
        assert result["next"][0].startswith("Add devices")
    else:
        _, group, action, *options = shlex.split(result["next"][0])
        code, check = invoke(root, group, action, *options)
        assert (code, check["status"]) == (0, "PASS"), check


def test_templates_are_discoverable_without_writing(tmp_path):
    code, result = invoke(tmp_path, "project", "templates")
    assert code == 0
    assert set(result["data"]["templates"]) == {"blank", "ota", "current-mirror", "inverter"}
    assert not list(tmp_path.iterdir())


def test_blank_project_can_be_filled_in_place(tmp_path):
    code, result = invoke(tmp_path, "project", "init", "1st-cell", "--template", "blank")
    assert code == 0
    netlist = Path(result["artifacts"]["netlist"])
    assert ".subckt cell_1st_cell " in netlist.read_text()
    netlist.write_text(netlist.read_text().replace("* XM", "XM"))
    code, check = invoke(tmp_path, "netlist", "check", "--design", "1st-cell")
    assert code == 0 and check["metrics"]["mos"] == 2


def test_manual_edits_are_used_and_never_overwritten(tmp_path):
    code, result = invoke(tmp_path, "project", "init", "1st-project", "--cell", "MyInv")
    assert code == 0 and result["metrics"]["template"] == "inverter"
    src = Path(result["artifacts"]["netlist"])
    assert ".subckt MyInv " in src.read_text()
    changed = src.read_text().replace("nfet_03v3", "missing_model")
    src.write_text(changed)
    code, check = invoke(tmp_path, "netlist", "check", "--design", "1st-project")
    assert code != 0 and any(issue["code"] == "UNKNOWN_MODEL" for issue in check["issues"])
    code, retry = invoke(tmp_path, "project", "init", "1st-project", "--template", "ota")
    assert code == 1 and retry["issues"][0]["code"] == "EXISTS"
    assert src.read_text() == changed


@pytest.mark.parametrize(
    "args",
    [
        ["../outside"],
        ["not_valid"],
        ["new-block", "--cell", "bad\n.ends"],
        ["new-block", "--template", "unknown"],
        ["new-block", "--pdk", "unknown"],
    ],
)
def test_invalid_inputs_leave_no_workspace(tmp_path, args):
    code, _ = invoke(tmp_path, "project", "init", *args)
    assert code == 2
    assert not list(tmp_path.iterdir())


def test_project_does_not_follow_aliases(tmp_path):
    target = tmp_path / "existing"
    target.mkdir()
    (tmp_path / "alias").symlink_to(target, target_is_directory=True)
    code, _ = invoke(tmp_path, "project", "init", "alias")
    assert code != 0
    assert not list(target.iterdir())
