"""Editable project sources stay local while runs use the output tree."""

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from mg.agent import cli, registry
from tests.test_agent_cli import MG


def invoke(root, *args, out=None):
    root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MG_OUT=str(out or root / "output"))
    process = subprocess.run([MG, *args], cwd=root, env=env, text=True, capture_output=True, timeout=60)
    code, lines = process.returncode, process.stdout.splitlines()
    assert len(lines) == 1, process.stderr
    result = json.loads(lines[0])
    assert result["schema"] == "mg.result/1"
    for key, path in result.get("artifacts", {}).items():
        result["artifacts"][key] = str(root / path)
    if result.get("run_dir"):
        result["run_dir"] = str(root / result["run_dir"])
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
        args = ["@" + str(root / v[1:]) if v.startswith("@") else v for v in args]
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


def test_local_source_and_separate_results(tmp_path):
    parent = tmp_path / "manual designs"
    parent.mkdir()
    out = tmp_path / "output"
    _, result = invoke(parent, "project", "init", "inverter", out=out)
    src = parent / "inverter"
    assert Path(result["artifacts"]["workspace"]) == src
    assert "result/layout/inverter.gds" in (src / "README.md").read_text()
    assert not out.exists()
    originals = {p.name: p.read_bytes() for p in src.iterdir()}
    code, check = invoke(src, "netlist", "check", "--design", "inverter", out=out)
    assert code == 0
    run = Path(check["run_dir"])
    assert run.is_relative_to(out / "runs")
    assert (run / "log.txt").is_file()
    assert (run.parent / "experiment.json").is_file()
    assert (run.parent / "generated_netlist.spice").read_bytes() == originals["generated_netlist.spice"]
    assert originals == {p.name: p.read_bytes() for p in src.iterdir() if p.is_file()}
    assert [p.name for p in src.iterdir() if p.is_dir()] == ["result"]
    summary = src / "result/netlist_check/summary.json"
    assert json.loads(summary.read_text())["status"] == "PASS"
    assert not (summary.parent / "log.txt").exists()
    code, status = invoke(parent, "design", "status", "inverter", out=out)
    assert code == 0 and status["metrics"]["stages"]["netlist_check"]["status"] == "PASS"
    assert Path(status["artifacts"]["runs"]) == run.parent
    assert Path(status["artifacts"]["deliverables"]) == src / "result"
    _, repeat = invoke(parent, "netlist", "check", "--design", "inverter", out=out)
    assert Path(repeat["run_dir"]).name == "netlist_check-2"


def test_same_name_does_not_mix_projects_or_legacy_design(tmp_path):
    out = tmp_path / "output"
    old = out / "inverter"
    old.mkdir(parents=True)
    (old / "generated_netlist.spice").write_text("old design")
    runs = []
    for name in ("first", "second"):
        folder = tmp_path / name
        folder.mkdir()
        assert invoke(folder, "project", "init", "inverter", out=out)[0] == 0
        code, check = invoke(folder, "netlist", "check", "--design", "inverter", out=out)
        assert code == 0
        runs.append(Path(check["run_dir"]).parent)
    assert runs[0] != runs[1]
    assert list(old.iterdir()) == [old / "generated_netlist.spice"]


def test_source_netlist_cannot_escape_project(tmp_path):
    invoke(tmp_path, "project", "init", "inverter")
    source = tmp_path / "inverter/generated_netlist.spice"
    external = tmp_path / "external.spice"
    source.rename(external)
    source.symlink_to(external)
    code, result = invoke(tmp_path, "netlist", "check", "--design", "inverter")
    assert code != 0 and result["error"]["code"] == "BAD_WORKSPACE"


def test_failed_check_keeps_last_successful_delivery(tmp_path):
    invoke(tmp_path, "project", "init", "inverter")
    source = tmp_path / "inverter"
    code, result = invoke(source, "netlist", "check", "--design", "inverter", out=tmp_path / "output")
    assert code == 0
    summary = source / "result/netlist_check/summary.json"
    assert summary.parent == Path(result["artifacts"]["deliverables"])
    before = summary.read_bytes()
    netlist = source / "generated_netlist.spice"
    netlist.write_text(netlist.read_text().replace("nfet_03v3", "missing_model"))
    code, result = invoke(source, "netlist", "check", "--design", "inverter", out=tmp_path / "output")
    assert code != 0 and "deliverables" not in result["artifacts"]
    assert summary.read_bytes() == before
    assert (Path(result["run_dir"]) / "log.txt").is_file()


def test_deliver_only_final_views_and_protect_user_files(tmp_path):
    from mg.agent.deliverables import publish
    from mg.agent.envelope import Result

    project = tmp_path / "src"
    project.mkdir()
    run = tmp_path / "layout-2"
    run.mkdir()
    gds = run / "inv.gds"
    gds.write_bytes(b"initial")
    (run / "inv.lef").write_text("macro")
    views = run / "inv.views.json"
    views.write_text(json.dumps({"files": {"lef": "inv.lef", "gds": "inv.gds"}}))
    log = run / "log.txt"
    log.write_text("internal")
    result = Result(
        tool="layout.generate",
        status="PASS",
        artifacts={"gds": str(gds), "manifest": str(views), "log": str(log)},
    )
    dest = publish(project, run, result)
    assert dest == project / "result/layout"
    assert sorted(p.name for p in dest.iterdir()) == ["inv.gds", "inv.lef", "inv.views.json", "summary.json"]
    gds.write_bytes(b"next")
    publish(project, run, result)
    assert (dest / "inv.gds").read_bytes() == b"next"
    (dest / "inv.gds").write_bytes(b"manual")
    with pytest.raises(ValueError, match="local edits"):
        publish(project, run, result)
    assert (dest / "inv.gds").read_bytes() == b"manual"
    assert gds.read_bytes() == b"next"


def test_linked_delivery_folder_never_receives_files(tmp_path):
    invoke(tmp_path, "project", "init", "inverter")
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "inverter/result").symlink_to(other, target_is_directory=True)
    code, result = invoke(tmp_path, "netlist", "check", "--design", "inverter")
    assert code == 1 and result["status"] == "PARTIAL"
    assert result["issues"][-1]["code"] == "DELIVERY_FAILED"
    assert not list(other.iterdir())


def test_old_project_keeps_working_inside_output_tree(tmp_path):
    root = tmp_path / "old"
    invoke(root, "project", "init", "inverter")
    manifest = root / "inverter/experiment.json"
    data = json.loads(manifest.read_text())
    del data["metadata"]["project_format"]
    manifest.write_text(json.dumps(data))
    code, check = invoke(root / "inverter", "netlist", "check", "--design", "inverter", out=root)
    assert code == 0 and "deliverables" not in check["artifacts"]
    assert (root / "inverter/netlist_check/log.txt").exists()


def test_view_path_accepts_local_delivery_only(tmp_path, monkeypatch):
    from mg.agent.handlers.benchmark import view_path

    invoke(tmp_path, "project", "init", "inverter")
    src = tmp_path / "inverter"
    monkeypatch.chdir(src)
    folder = src / "result/layout"
    folder.mkdir(parents=True)
    view = folder / "inv.views.json"
    view.write_text("{}")
    assert view_path("result/layout/inv.views.json") == view
    outside = src / "other.views.json"
    outside.write_text("{}")
    (folder / "linked.views.json").symlink_to(outside)
    with pytest.raises(ValueError):
        view_path("result/layout/linked.views.json")
