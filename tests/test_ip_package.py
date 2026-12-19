"""Portable IP layout and provenance contracts, without a PDK or EDA runtime."""
from pathlib import Path
import json
from xml.etree import ElementTree as ET

import pytest

from mg import ip_package as ip
from mg.agent import registry
from mg.agent.handlers import ip as handler
from mg.composite_bundle import check_child_sources
from mg.composition import digest
from mg.pdk_profile import PDKProfile

PDK = "gf180mcuD"
REVISION = "ab" * 20


@pytest.fixture
def build(tmp_path, monkeypatch):
    (tmp_path / "SOURCES").write_text(f"open_pdks {REVISION}\n")
    monkeypatch.setattr(PDKProfile, "path", lambda self: tmp_path)
    return ip.installed_pdk(PDK)


def sample(root, build=None, *, kind=None):
    root.mkdir(parents=True, exist_ok=True)
    data = dict(schema="mg.views/2", cell="leaf", pdk=PDK,
                ports=[dict(name="d", direction="input", width=8), dict(name="VSS", direction="ground")],
                timing={"status": "NOT RUN", "characterized": False})
    if build is not None:
        data["pdk_build"] = build
    if kind:
        data["kind"] = kind
    files = {}
    for k, name in {"lef": "leaf.lef", "gds": "leaf.gds", "lib": "leaf.lib", "verilog": "leaf.v",
                    "sch_spice": "leaf.spice", "librelane_config": "config.json"}.items():
        files[k] = root / name
        files[k].write_text(k)
    if kind == "rtl":
        data["timing"].update(model="OpenSTA", corner="nom_tt_025C_3v30")
        files["rtl/leaf.v"] = root / "rtl/leaf.v"
        files["rtl/leaf.v"].parent.mkdir()
        files["rtl/leaf.v"].write_text("module leaf; endmodule")
        ip.write_json(files["librelane_config"], {"VERILOG_FILES": ["dir::rtl/leaf.v"]})
    else:
        ip.write_json(files["librelane_config"], {"view": ["dir::leaf.lef"], "pdk": "pdk_dir::libs.ref"})
    data["files"] = {k: str(v.relative_to(root)) for k, v in files.items()}
    data["hashes"] = {k: digest(v) for k, v in files.items()}
    return data, files


def test_pdk_identity_and_missing_build(tmp_path, build):
    assert build["version"] == REVISION and build["source"] == "open_pdks"
    assert build["sources_sha256"] == digest(tmp_path / "SOURCES")
    assert ip.installed_pdk("sky130A")["id"] == "sky130A"
    m, _ = sample(tmp_path / "old")
    assert ip.identity(m)["version"] == "unknown"
    (tmp_path / "SOURCES").write_text("vendor local\n")
    assert ip.installed_pdk(PDK)["version"] == digest(tmp_path / "SOURCES")
    (tmp_path / "SOURCES").unlink()
    assert ip.installed_pdk(PDK) == ip.unknown_pdk(PDK)


def test_revision_conflict_is_rejected(tmp_path, build):
    m, _ = sample(tmp_path / "source", build)
    ip.require_compatible(m, build)
    with pytest.raises(ValueError, match="PDK mismatch"):
        ip.require_compatible(m, dict(build, version="0"*40))
    with pytest.raises(ValueError, match="PDK mismatch"):
        ip.require_compatible(m, dict(build, id="sky130A"))
    with pytest.raises(ValueError, match="PDK revision"):
        ip.directory(dict(m, pdk_build=dict(build, version="../../invalid")), "1.0.0")


@pytest.mark.parametrize("value", ["1", "1.0", "2.x.0", "../latest", "01.2.3", "", None])
def test_release_format(value):
    with pytest.raises(ValueError):
        ip.ip_version(value)


@pytest.mark.parametrize("kind", [None, "rtl"])
def test_canonical_views_are_relocatable(tmp_path, build, kind):
    m, src = sample(tmp_path / "sources", build, kind=kind)
    view = ip.publish(m, src, tmp_path, version="3.2.1", root=tmp_path)
    assert view.parent.name == f"leaf-{PDK}-{REVISION[:12]}-v3.2.1-ip"
    assert all((view.parent / folder).is_dir() for folder in ip.FOLDERS)
    target = tmp_path / "moved"
    view.parent.rename(target)
    idx = json.loads((target / "manifest.json").read_text())
    assert idx["schema"] == "mg.ip/2" and idx["pdk_version"] == REVISION
    metadata = json.loads((target / idx["views"]).read_text())
    assert ip.validate_structure(target / "manifest.json", metadata) > 10
    recipe = target / metadata["files"]["librelane_config"]
    config = json.loads(recipe.read_text())
    rel = config["VERILOG_FILES" if kind else "view"][0]
    assert (recipe.parent / rel.removeprefix("dir::")).resolve() == target / (
        "source/rtl/leaf.v" if kind else "views/lef/leaf.lef")
    assert all(digest(v) == m["hashes"][k] for k, v in src.items())
    component = ET.parse(target / "integration/ipxact/component.xml")
    assert component.findtext("{*}version") == "3.2.1"
    assert component.findtext(".//{*}vector/{*}left") == "7"
    assert ("read_liberty" in (target/"integration/openroad/load.tcl").read_text()) == bool(kind)
    (target / "unlisted.txt").write_text("extra")
    with pytest.raises(ValueError, match="inventory"):
        ip.validate_structure(target / "manifest.json", metadata)


def test_reject_wrong_version_and_modified_views(tmp_path, build):
    m, files = sample(tmp_path / "source", build)
    path = ip.publish(m, files, tmp_path, root=tmp_path)
    index = path.parent / "manifest.json"
    data = json.loads(path.read_text())
    pkg = json.loads(index.read_text())
    ip.write_json(index, dict(pkg, pdk_version="0"*40))
    with pytest.raises(ValueError, match="metadata"):
        ip.validate_structure(index, data)
    ip.write_json(index, pkg)
    (path.parent / data["files"]["lef"]).write_text("tampered")
    with pytest.raises(ValueError, match="stale lef"):
        ip.validate_structure(index, data)


def test_copy_failure_leaves_no_published_directory(tmp_path, build):
    m, files = sample(tmp_path / "source", build)
    files["lef"].write_text("tampered")
    with pytest.raises(ValueError, match="changed"):
        ip.publish(m, files, tmp_path, root=tmp_path)
    assert not list(tmp_path.glob("*-ip"))


def test_archived_child_resolves_independently_of_original(tmp_path, build):
    child, _ = sample(tmp_path / "child", build)
    manifest = tmp_path / "child/leaf.views.json"
    ip.write_json(manifest, child)
    m, files = sample(tmp_path / "original", build, kind="composite")
    m.update(cell="top", children=[dict(manifest="child/leaf.views.json", sha256=digest(manifest))])
    parent = ip.publish(m, files, tmp_path, root=tmp_path)
    manifest.rename(manifest.with_suffix(".old"))
    check_child_sources(m["children"], root=tmp_path, archive=parent)
    local = ip.dependency_path(parent, m["children"][0])
    (local.parent / "leaf.gds").write_text("changed")
    with pytest.raises(ValueError, match="child view hash"):
        check_child_sources(m["children"], root=tmp_path, archive=parent)


def test_catalog_and_cli(tmp_path, monkeypatch, build):
    monkeypatch.setenv("MG_OUT", str(tmp_path))
    run = tmp_path / "run"
    m, files = sample(run / "original", build)
    ip.publish(m, files, run, root=tmp_path)
    assert handler.catalog({"cell":"missing"}, None).metrics["count"] == 0
    result = handler.catalog({"pdk": PDK}, None)
    assert result.data["packages"][0]["pdk_version"] == REVISION
    assert result.metrics["verification"] == "NOT RUN"
    assert "ip_catalog" in {t["name"] for t in registry.mcp_tools()}
    assert "ip_version" in registry.get("ip.generate").schema["properties"]
    assert handler.generate({"manifest": "file", "ip_version": "../bad"}, None).status == "FAIL"


def test_revalidation_does_not_rewrite_published_metadata(tmp_path):
    from mg.outputs import OutputSet, validate_macro_bundle
    manifest = tmp_path / "leaf.views.json"
    manifest.write_text('{"cell":"leaf","files":{}}\n')
    before = digest(manifest)
    output = OutputSet("leaf", str(tmp_path), {"manifest": str(manifest)})
    verdict = validate_macro_bundle({"cell_name": "leaf"}, output, persist=False)
    assert verdict["status"] != "PASS" and digest(manifest) == before


def test_hierarchical_build_rejects_known_child_revision_conflict(tmp_path, build):
    child, _ = sample(tmp_path / "child", dict(build, version="1" * 40))
    manifest = tmp_path / "child/leaf.views.json"
    ip.write_json(manifest, child)
    parent, files = sample(tmp_path / "parent", build, kind="composite")
    parent.update(cell="top", children=[dict(manifest="child/leaf.views.json", sha256=digest(manifest))])
    with pytest.raises(ValueError, match="PDK mismatch"):
        ip.publish(parent, files, tmp_path, root=tmp_path)


def test_bad_child_preserves_diagnostic(monkeypatch):
    from mg import composite_bundle
    monkeypatch.setattr(composite_bundle, "validate_composite_bundle",
                        lambda *a, **kw: {"status": "FAIL", "issues": ["child view hash mismatch: lef"]})
    with pytest.raises(ValueError, match="child view hash mismatch"):
        handler._verify_views("top.views.json", {"kind": "composite"}, {})


def test_legacy_ip_metadata_validates_without_rewriting_or_skipping_hashes(tmp_path, build):
    metadata, src = sample(tmp_path / "sources", build)
    view = ip.publish(metadata, src, tmp_path, version="3.2.1", root=tmp_path)
    folder = view.parent
    # Reproduce the previous distribution format, including the checksums.
    for rel in (view.name, "manifest.json", "README.md", "CHANGELOG.md", "docs/datasheet.md",
                "revisions/version.json", "integration/openroad/load.tcl", "integration/ipxact/component.xml"):
        path = folder / rel
        value = path.read_text().replace("mg.ip/2", "mbg.ip/2").replace("mg.views/2", "mbg.views/2")
        value = value.replace("mg.local", "mbg.local").replace("mg_ip", "mbg_ip")
        path.write_text(value.replace("for MG composition", "for MBG composition"))
    sums = folder / "SHA256SUMS"
    files = [line.split("  ", 1)[1] for line in sums.read_text().splitlines()]
    sums.write_text("".join(f"{digest(folder / rel)}  {rel}\n" for rel in files))
    archived = json.loads(view.read_text())
    before = digest(view)
    ip.validate_structure(folder / "manifest.json", archived)
    assert digest(view) == before
    (folder / "README.md").write_text("changed")
    with pytest.raises(ValueError, match="stale"):
        ip.validate_structure(folder / "manifest.json", archived)
