"""Reusable SPICE instances, hierarchy and GDS terminal correspondence."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from mg import component_library as lib
from mg.elaboration import for_profile, read_hierarchy
from mg.pdk_profile import resolve

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "spice" / "hierarchy"
MODELS = {"nch": "@nmos", "pch": "@pmos"}
PDKS = ("gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l")


@pytest.mark.parametrize("pdk", PDKS)
def test_nested_reuse_and_distinct_local_nets(pdk):
    source, hashes = read_hierarchy(EXAMPLES / "chain.spice")
    assert set(hashes) == {"chain.spice", "stages.spice", "inverter.inc"}
    tree = []
    flat, origins = for_profile(source, "auto", resolve(pdk), MODELS, "si", hierarchy=tree)
    assert len(origins) == 8 and len(tree) == 7
    assert origins["xmp__xlast__xi"] == "xlast/xi/mp"
    assert "xfirst__mid" in flat and "xlast__mid" in flat
    nodes = {x["path"]: x for x in tree}
    assert nodes["xlast/xo"]["parameters"]["w0"] == pytest.approx(3e-6)
    assert nodes["xfirst/xo"]["parameters"]["w0"] == pytest.approx(2e-6)
    assert nodes["xfirst/xo"]["pins"]["o"] == nodes["xlast/xi"]["pins"]["i"] == "link"


def test_schematic_includes(tmp_path):
    root = tmp_path / "root.spice"
    child = tmp_path / "nested block.inc"
    root.write_text('.include "nested block.inc" ; local block\n')
    child.write_text(".subckt test a b\n.ends\n")
    assert read_hierarchy(root)[0].startswith(".subckt test")
    child.write_text(".include root.spice")
    with pytest.raises(ValueError, match="Cyclic"):
        read_hierarchy(root)
    for invalid in ["../x.spice", "/tmp/x.inc", "file.log", "$HOME/spice", ".env.inc"]:
        root.write_text(".include " + invalid)
        with pytest.raises(ValueError):
            read_hierarchy(root)
    alias = tmp_path / "other.inc"
    alias.symlink_to(child)
    root.write_text(".include other.inc")
    with pytest.raises(ValueError, match="Symbolic"):
        read_hierarchy(root)


def test_component_instance_flattening():
    pdk = resolve("gf180mcuD")
    catalog = {"mg_balun": "balun/device.json", "mg_mom_cap": "cap/device.json"}
    source = (EXAMPLES / "receiver.spice").read_text()
    flat, origins = for_profile(source, "auto", pdk, components=catalog)
    assert len(origins) == 3
    assert "xb__xrx A VSS OP ON VSS mg_balun" in flat
    assert "xc__xrx__xp OP VSS VSS mg_mom_cap" in flat
    assert "xc__xrx__xn ON VSS VSS mg_mom_cap" in flat
    with pytest.raises(ValueError, match="override"):
        for_profile(source, "auto", pdk, components={"NFET_03V3": "path"})
    with pytest.raises(ValueError, match="duplicate subcircuit"):
        for_profile(source, "auto", pdk, components={**catalog, "load": "path"})
    with pytest.raises(ValueError, match="port count"):
        for_profile(source.replace("Xp high g load", "Xp high load"), "auto", pdk, components=catalog)


@pytest.mark.parametrize(
    "statement", [".control", ".include x.inc", "R1 P N 10\n.endc", "L1 P N inf", "R1 P N 2 $ bad"]
)
def test_no_executable_model_statements(statement):
    with pytest.raises(ValueError):
        lib._check_model(".subckt coil P N\n" + statement + "\n.ends coil", "coil", ["P", "N"])


def test_component_paths_and_integrity(tmp_path):
    folder = tmp_path / "library"
    folder.mkdir()
    gds = folder / "part.gds"
    gds.write_bytes(b"fixture")
    doc = {"files": {"gds": gds.name}, "hashes": {"gds": lib.digest(gds)}}
    assert lib._view(folder, doc, "gds") == gds
    gds.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        lib._view(folder, doc, "gds")
    for path in ["../part.gds", str(gds), ".env.gds", "part.spice"]:
        doc["files"]["gds"] = path
        with pytest.raises(ValueError):
            lib._view(folder, doc, "gds")
    with pytest.raises(ValueError, match="duplicate"):
        lib._catalogue({"Coil": "x", "coil": "y"})


def test_detect_parent_opens_and_shorts():
    import klayout.db as db
    from types import SimpleNamespace
    from mg.component_layout import Fabric

    fab = Fabric(SimpleNamespace(cell="test", ports=["A", "B"]), "gf180mcuD")
    for i, net in enumerate(fab.ports):
        x = 4000 * i
        fab.contacts.append((net, 3, db.Box(x - 400, 4000, x + 400, 4800)))
        fab.columns[net].append((x, 4400, 3))
        fab.tracks[net] = i * 2000
    fab.route()
    assert fab._trace(fab.layout, fab.top) == 2
    labels = fab.top.shapes(fab.layout.layer(*fab.port_layer))
    labels.clear()
    with pytest.raises(ValueError, match="Missing"):
        fab._trace(fab.layout, fab.top)
    for port, (x, y) in fab.pin_boxes.items():
        labels.insert(db.Text("A" if port == "B" else "B", db.Trans(x, y)))
    with pytest.raises(ValueError, match="disconnected"):
        fab._trace(fab.layout, fab.top)
    labels.clear()
    for port, (x, y) in fab.pin_boxes.items():
        labels.insert(db.Text(port, db.Trans(x, y)))
    vias = fab.top.shapes(fab.layout.layer(*fab.cuts[3][0]))
    vias.clear()
    with pytest.raises(ValueError):
        fab._trace(fab.layout, fab.top)
    for i in range(2):
        fab.via(fab.ports[i], 2, 3, i * 4000, i * 2000)
    fab.wire("A", 3, 0, 3000, 4000, 3000)
    with pytest.raises(ValueError, match="Short"):
        fab._trace(fab.layout, fab.top)


@pytest.mark.skipif(not os.getenv("MG_TEST_COMPONENTS"), reason="uses checked local device manifests and EDA")
@pytest.mark.parametrize("pdk", PDKS)
def test_live_balun_and_two_mom_loads(pdk, tmp_path):
    catalog = Path(os.environ["MG_TEST_COMPONENTS"]) / pdk / "components.json"
    if not catalog.is_file():
        pytest.skip(f"no component catalogue for {pdk}")
    result = subprocess.run(
        [
            str(ROOT / "scripts/mg"),
            "layout",
            "generate",
            str(EXAMPLES / "receiver.spice"),
            "--top",
            "auto",
            "--pdk",
            pdk,
            "--components",
            str(catalog),
        ],
        cwd=ROOT,
        env={**os.environ, "MG_OUT": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=300,
    )
    doc = json.loads(result.stdout)
    assert doc["status"] == "PARTIAL", doc["summary"]
    assert doc["metrics"]["drc"] and not doc["metrics"]["all_pass"]
    assert doc["metrics"]["drc_terminal_lvs"] == "PASS"
    assert doc["metrics"]["lvs"] == "NOT AVAILABLE"
    evidence = json.loads(Path(doc["artifacts"]["terminal_lvs"]).read_text())
    assert evidence["match"] and evidence["groups"]
    assert set(evidence["conductors"]) == {"mg_balun", "mg_mom_cap"}
    assert sorted(len(g) for g in evidence["conductors"]["mg_balun"]["layout"]) == [2, 3]
    assert doc["metrics"]["parent"]["terminals"] == 9
    assert doc["metrics"]["parent"]["labels"] == 4
    assert doc["metrics"]["parent"]["child_instances"] == 3
    assert doc["metrics"]["parent"]["vias"] > 0
    assert doc["metrics"]["elaboration"]["leaf_count"] == 3
    assert Path(doc["artifacts"]["gds"]).is_file()


def test_workspace_import_preserves_sources_and_flattens(tmp_path):
    def invoke(*args):
        result = subprocess.run(
            [str(ROOT / "scripts/mg"), *map(str, args)],
            env={**os.environ, "MG_OUT": str(tmp_path)},
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=60,
        )
        return json.loads(result.stdout)

    source = EXAMPLES / "chain.spice"
    opts = ("--netlist", source, "--model-map", json.dumps(MODELS), "--spice-units", "si")
    invalid = invoke("design", "init", "bad-import", *opts, "--top", "missing")
    assert invalid["status"] == "FAIL"
    assert not (tmp_path / "bad-import").exists()
    result = invoke("design", "init", "nested-chain", *opts, "--top", "auto")
    assert result["status"] == "PASS", result["summary"]
    meta = result["metrics"]["elaboration"]
    assert meta["depth"] == 2
    files = result["artifacts"]
    for file, sha in meta["source_files"].items():
        assert lib.digest(Path(files["sources"]) / file) == sha == lib.digest(EXAMPLES / file)
    assert lib.digest(Path(files["netlist"])) == meta["flat_sha256"]
    assert len(json.loads(Path(files["instances"]).read_text())) == 8
    followup = invoke("netlist", "check", "--design", "nested-chain", "--pdk", "gf180mcuD")
    assert followup["status"] == "PASS" and followup["metrics"]["mos"] == 8


def test_standalone_component_manifest_and_rejections(tmp_path, monkeypatch):
    import mg.ip_package

    manifest = tmp_path / "device.json"
    manifest.write_text(json.dumps({"spec": {"cell": "coil"}}))
    assert lib._catalogue(str(manifest)) == {"coil": manifest}
    monkeypatch.setattr(mg.ip_package, "installed_pdk", lambda pdk: {"version": "test"})
    part = lib.Part(
        "coil",
        "spiral",
        ["P", "N"],
        ["P", "N"],
        {},
        ".subckt coil P N\nL1 P N 1n\n.ends coil",
        tmp_path / "coil.gds",
        {},
        False,
    )
    monkeypatch.setattr(lib, "_load", lambda *args: part)
    pdk = resolve("gf180mcuD")

    def bind(lines):
        return lib.bind(".subckt test A B\n" + lines + "\n.ends test", str(manifest), pdk)

    circuit = bind("X1 A mid coil\nX2 MID B COIL")
    assert circuit.source.count(".subckt coil") == 1
    assert circuit.instances[0]["pins"]["N"] == circuit.instances[1]["pins"]["P"]
    for line in (
        "X1 A B coil m=2",
        "X1 A coil",
        "X1 A B 0 coil",
        "X1 A B coil\nx1 A B coil",
        "X1 A floating coil",
    ):
        with pytest.raises(ValueError):
            bind(line)
    with pytest.raises(ValueError, match="signature"):
        lib._check_model(part.model, "coil", ["N", "P"])


@pytest.mark.skipif(not os.getenv("MG_TEST_COMPONENTS"), reason="uses local EDA and generated devices")
@pytest.mark.parametrize("cell", ["chain", "receiver"])
def test_checked_python_hierarchy(cell, tmp_path):
    from mg.pipeline import spice_to_gds_with_checks

    library = Path(os.environ["MG_TEST_COMPONENTS"]) / "gf180mcuD" / "components.json"
    options = (
        dict(model_map=MODELS, spice_units="si", pex_mode=3)
        if cell == "chain"
        else dict(components=str(library))
    )
    result = spice_to_gds_with_checks(
        EXAMPLES / (cell + ".spice"), pdk="gf180mcuD", top="auto", outdir=str(tmp_path), **options
    )
    hierarchy = result["elaboration"]
    assert hierarchy["top"] == cell
    assert len(hierarchy["instances"]) == (8 if cell == "chain" else 3)
    assert Path(result["gds_path"]).is_file()
    assert result["drc_signoff"]["verdict"] == "PASS" and result["verification"]["clean"]
    if cell == "chain":
        assert result["all_pass"] and result["pex_evidence"]["valid"]
    else:
        assert not result["all_pass"] and result["lvs"]["status"] == "NOT AVAILABLE"


@pytest.mark.skipif(not os.getenv("MG_TEST_COMPONENTS"), reason="uses local ngspice and generated devices")
@pytest.mark.parametrize("pdk", PDKS)
def test_receiver_nominal_ac(pdk, tmp_path):
    import cmath
    import math

    library = Path(os.environ["MG_TEST_COMPONENTS"]) / pdk / "components.json"
    result = subprocess.run(
        [
            str(ROOT / "scripts/mg"),
            "sim",
            "run",
            str(EXAMPLES / "receiver.spice"),
            "--top",
            "auto",
            "--pdk",
            pdk,
            "--components",
            str(library),
            "--analysis",
            "ac",
            "--ac",
            json.dumps(dict(node="A", fstart=1e6, fstop=2e9, points=20)),
            "--supplies",
            '{"VSS":0}',
            "--sources",
            '{"A":0}',
            "--probes",
            "OP",
            "ON",
        ],
        cwd=ROOT,
        env={**os.environ, "MG_OUT": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=240,
    )
    report = json.loads(result.stdout)
    assert result.returncode == 0 and report["status"] == "PASS", report["summary"]
    assert len(json.loads(Path(report["artifacts"]["bindings"]).read_text())["instances"]) == 3
    raw = Path(report["artifacts"]["deck"]).parent / "ac.dat"
    rows = [list(map(float, line.split())) for line in raw.read_text().splitlines()]
    freq, pr, pi, other_freq, nr, ni = min(rows, key=lambda row: abs(row[0] - 1e9))
    assert freq == other_freq and abs(freq - 1e9) < 1e7
    ratio = complex(pr, pi) / complex(nr, ni)
    # Nominal schematic regression for the generated models and this load only.
    assert abs(math.degrees(cmath.phase(ratio))) > 175
    assert abs(20 * math.log10(abs(ratio))) < 0.25


@pytest.mark.parametrize(
    "current, order, expected_order, cut",
    [
        (0, ["balun", "cap1", "cap2"], ["cap1", "cap2", "balun"], 2),
        (0, ["cap1", "balun"], ["cap1", "balun"], 1),  # 130 x 192 beats 200 x 132
        (0, ["cap1", "cap2"], ["cap1", "cap2"], 2),
    ],
)
def test_windings_move_to_a_second_row_to_reduce_area(current, order, expected_order, cut):
    from types import SimpleNamespace

    from mg.component_layout import _facing_rows

    def part(kind, w, h):
        return SimpleNamespace(kind=kind, interface={"bounds": [0, 0, w, h]})

    parts = {
        "cap1": part("mom_cap", 60, 60),
        "cap2": part("mom_cap", 60, 60),
        "balun": part("balun", 120, 120),
    }
    items = [{"model": name} for name in order]
    fab = SimpleNamespace(placements=[], current=current, base=12000)
    moved, first_south = _facing_rows(fab, items, parts)
    assert [i["model"] for i in moved] == expected_order
    assert first_south == cut
