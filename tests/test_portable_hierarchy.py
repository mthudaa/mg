"""Unknown topologies are processed by connectivity, with no circuit-name templates."""

import itertools
import json
import os
from pathlib import Path
import subprocess

import pytest

from mg.elaboration import for_profile
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve
from mg.unified_groups import complementary_columns, differential_bank
from mg.unified_layout import ADAPTERS, connectivity_order, transistor_sizes

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/netlists/portable"
PROCESSES = ["gf180mcuD", "sky130A", "sg13g2", "sg13cmos5l"]
MODELS = {"nch": "@nmos", "pch": "@pmos"}


@pytest.mark.parametrize("pdk", PROCESSES)
@pytest.mark.parametrize("name,leaves,gates", [("interlock", 12, 12), ("weighted_sum", 8, 19)])
def test_flatten_and_plan(pdk, name, leaves, gates):
    profile = resolve(pdk)
    text = (FIXTURES / (name + ".spice")).read_text()
    # Circuit and instance labels carry no special meaning to the planner.
    text = text.replace(name, "unseen42")
    flat, origins = for_profile(text, "UNSEEN42", profile, MODELS, "si")
    spec = validate_layout_netlist(flat, profile)
    assert len(origins) == len(spec["devices"]) == leaves
    sizes = transistor_sizes(spec, ADAPTERS[profile.name])
    assert sum(x[2] for x in sizes.values()) == gates
    if name == "interlock":
        assert origins["xmdown__xright"] == "xright/mdown"
        assert "xright__mid" in flat and "xleft__mid" in flat
        assert sizes["xmdown__xright"] == (3, 0.5, 1)
    else:
        assert sizes["xmlo__xbeta"] == (2, 0.5, 4)
    order, base, span = connectivity_order(spec["devices"], {"vdd", "vss"})
    assert span <= base
    assert connectivity_order(spec["devices"][::-1], {"vdd", "vss"})[0] == order


@pytest.mark.parametrize(
    "cell,planner",
    [
        ("weighted_sum", differential_bank),
        ("interlock", complementary_columns),
    ],
)
def test_groups_follow_wires_and_reject_incomplete_graph(cell, planner):
    profile = resolve("gf180mcuD")
    text = (FIXTURES / (cell + ".spice")).read_text()
    flat, _ = for_profile(text, cell, profile, MODELS, "si")
    spec = validate_layout_netlist(flat, profile)
    sizes = transistor_sizes(spec, ADAPTERS[profile.name])
    rename = {
        n: f"net_{i}"
        for i, n in enumerate(sorted({n for dev in spec["devices"] for n in dev["nodes"]}))
    }
    ports = {rename[n] for n in spec["metrics"]["ports"]}
    groups = {"nmos": [], "pmos": []}
    for i, dev in enumerate(spec["devices"]):
        groups[dev["kind"]].append(
            dict(
                dev,
                name=f"q{i}",
                nodes=tuple(rename[n] for n in dev["nodes"]),
                size=sizes[dev["name"]],
            )
        )
    args = ports, rename["vdd"], rename["vss"]
    plan = planner(groups, *args)
    assert plan
    assert planner({k: row[::-1] for k, row in groups.items()}, *args) == plan
    assert planner(groups, ports | {"unconnected"}, *args[1:]) is None
    if cell == "weighted_sum":
        assert len(plan.branches) == 2
        _, pair = plan.branches[0]
        for dev in pair:
            dev["size"] = (2, 0.5, 3)
    else:
        tiles, outputs = plan
        assert len(tiles) == 4 and len(outputs) == 2
        for n, p in tiles:
            assert [d["nodes"][1] for d in n] == [d["nodes"][1] for d in p]
            for row in (n, p):
                assert len({d["nodes"][2] for d in row}) == 1
        groups["pmos"].pop()
    assert planner(groups, *args) is None


@pytest.mark.parametrize(
    "line",
    [
        ".control",
        ".include other.spice",
        "V1 vdd vss DC 1",
        "R1 a vss 1k",
        "C1 a vss 1p",
        "M1 y a vss vss unknown W=1u L=.5u",
        "M1 y a vss vss nch W={bad(1)} L=.5u",
        "X1 a y vss vdd dut",
        "M1 y a vss vss nch W=2u L=.5u nf=2 ng=2",
        "M1 y a vss vss nch W=2u L=.5u\nXM1 y a vss vss nch W=1u L=.5u",
        "R1 y a vss nch W=1u L=1u",
    ],
)
def test_reject_unsupported_or_ambiguous(line):
    text = f".subckt dut a y vss vdd\n{line}\n.ends\n"
    with pytest.raises(ValueError):
        for_profile(text, "dut", resolve("gf180mcuD"), MODELS, "si")


def test_native_passive_and_case_sensitive_interface():
    text = (
        ".subckt MyFilter IN OUT VSS\nR1 in out vss rppd w=1u l=4u\n"
        "C1 OUT VSS cap_cmim W=4u L=4u\n.ends"
    )
    profile = resolve("sg13g2")
    flat, orig = for_profile(text, "myfilter", profile)
    assert flat.startswith(".subckt MyFilter IN OUT VSS\nxr1 IN OUT VSS")
    assert orig == {"xr1": "r1", "xc1": "c1"}
    assert [x["kind"] for x in validate_layout_netlist(flat, profile)["devices"]] == ["res", "cap"]


def test_native_units_and_no_rebinding():
    p = resolve("sky130A")
    text = ".subckt test a b vss\nM1 b a vss vss nch W=2 L=0.5\n.ends"
    flat, _ = for_profile(text, "test", p, MODELS)
    assert "w=2 l=0.5" in flat
    with pytest.raises(ValueError, match="override"):
        for_profile(text, "test", p, {"sky130_fd_pr__nfet_01v8": "@pmos"})
    with pytest.raises(ValueError, match="spice-units"):
        for_profile(text.replace("2 L", "2u L"), "test", p, MODELS)


def run(*args):
    p = subprocess.run(
        [str(ROOT / "scripts/mg"), *map(str, args)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=650,
    )
    r = json.loads(p.stdout)
    assert p.returncode == 0 and r["status"] == "PASS", r["summary"]
    return r


@pytest.mark.skipif(
    os.environ.get("MG_TEST_PORTABLE_SPICE") != "1", reason="needs local EDA and PDKs"
)
@pytest.mark.parametrize("pdk", PROCESSES)
@pytest.mark.parametrize("cell", ["interlock", "weighted_sum"])
def test_live_nominal(cell, pdk):
    r = run(
        "layout",
        "generate",
        FIXTURES / (cell + ".spice"),
        "--top",
        cell,
        "--pdk",
        pdk,
        "--model-map",
        json.dumps(MODELS),
        "--spice-units",
        "si",
        "--pex-mode",
        "3",
        "--layout-profile",
        "professional",
        "--wait-s",
        "600",
    )
    m = r["metrics"]
    assert m["routing_style"] == "unified" and m["topology"] == "functional_rows"
    assert m["placement_order"]["method"] == "connectivity"
    assert m["all_pass"] and m["pex_evidence"]["complete"] and m["pdk"] == resolve(pdk).name
    placement = m["placement_order"]
    snapshot = json.loads(Path(r["artifacts"]["layout"]).read_text())
    # The routed cell is centred in its outline on the 10 nm grid.
    assert abs(placement["axis_nm"] - m["width_um"] * 500) < 10
    if cell == "weighted_sum":
        assert placement["structure"] == "differential_bank"
        assert m["common_centroids"] == 3
        for match in snapshot["matching"]:
            a, b = match["centroids_nm"]
            assert a == b and a[0] == placement["axis_nm"]
            assert all(len(row) == 2 for row in match["grid"])
        pairs = m["extracted_rc"]["pair_balance"]
        assert len(pairs) == 3 and m["pair_limits"]["max_extracted_fraction"] == 0.02
        assert all(max(p["c_relative"], p["r_relative"]) <= 0.02 for p in pairs)
        assert all(p["vias_p"] == p["vias_n"] and not p["mismatch_um"] for p in m["diff_pairs"])
    else:
        assert placement["structure"] == "complementary_columns"
        assert m["shared_diffusions"] == 4

        def columns(kind):
            return sorted(
                (d["center_nm"][0], d["terminals"]["G"])
                for d in snapshot["devices"].values()
                if d["kind"] == kind
            )

        n = columns("nmos")
        assert len(n) == 6 and n == columns("pmos")
        assert all(
            left[0] + right[0] == 2 * placement["axis_nm"] for left, right in zip(n, reversed(n))
        )
    v = resolve(pdk).data["supply"]["nominal_v"]
    bias = {"gf180mcuD": 0.951, "sky130A": 0.868, "sg13g2": 0.475, "sg13cmos5l": 0.475}[pdk]
    for stage in ("flat_netlist", "pex"):

        def measure(inputs, pins):
            return run(
                "sim",
                "run",
                r["artifacts"][stage],
                "--pdk",
                pdk,
                "--analysis",
                "op",
                "--supplies",
                json.dumps(dict(vdd=v, vss=0, **inputs)),
                "--probes",
                *pins,
                *(["--post-layout"] if stage == "pex" else []),
            )["metrics"]["op"]

        if cell == "interlock":
            for a, b, en, ban in itertools.product((0, v), repeat=4):
                op = measure(dict(a=a, b=b, en=en, ban=ban), ["y", "z"])
                y = not (a and en or ban)
                z = not (b and en or y)
                assert abs(op["y"] / v - y) <= 0.1 and abs(op["z"] / v - z) <= 0.1
        else:
            diff = {}
            for step in (-2, -1, 0, 1, 2):
                inputs = dict(a=v / 2, b=v / 2, c=v / 2, d=v / 2, vb=bias, vc=bias)
                if step:
                    x, y = ("a", "b") if abs(step) == 1 else ("c", "d")
                    sign = 1 if step > 0 else -1
                    inputs[x] += 0.01 * sign
                    inputs[y] -= 0.01 * sign
                op = measure(inputs, ["lo", "hi"])
                assert 0 < op["lo"] < v and 0 < op["hi"] < v
                diff[step] = op["hi"] - op["lo"]
            assert abs(diff[0]) < 0.001
            assert diff[-2] < diff[-1] < 0 < diff[1] < diff[2]
            assert 1.8 < (diff[2] - diff[-2]) / (diff[1] - diff[-1]) < 2.2


@pytest.mark.parametrize("pdk", PROCESSES)
def test_hierarchy_does_not_change_flat_circuit(pdk):
    import runpy

    portable = runpy.run_path(str(ROOT / "tests/benchmarks/portable.py"))
    profile = resolve(pdk)
    for case in portable["CASES"]:
        text = portable["source"](case, pdk)
        before = validate_layout_netlist(text, profile)
        flat, _ = for_profile(text, before["metrics"]["cell"], profile)
        after = validate_layout_netlist(flat, profile)
        for left, right in zip(before["devices"], after["devices"], strict=True):
            assert left["name"].lower() == right["name"].lower()
            assert left["model"].lower() == right["model"].lower()
            assert [n.lower() for n in left["nodes"]] == [n.lower() for n in right["nodes"]]

        def sizes(net):
            return list(transistor_sizes(net, ADAPTERS[profile.name]).values())

        assert sizes(before) == sizes(after)


def test_top_cli_with_and_without_valid_cell(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_OUT", str(tmp_path))
    args = (
        "netlist",
        "check",
        FIXTURES / "interlock.spice",
        "--pdk",
        "sg13g2",
        "--model-map",
        json.dumps(MODELS),
        "--spice-units",
        "si",
        "--top",
    )
    checked = run(*args, "interlock")
    assert checked["metrics"]["elaboration"]["leaf_count"] == 12
    path = Path(checked["artifacts"]["instances"])
    assert json.loads(path.read_text())["xmkill__xright"] == "xright/mkill"
    failed = subprocess.run(
        [str(ROOT / "scripts/mg"), *map(str, args), "undefined"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert failed.returncode == 1
    assert json.loads(failed.stdout)["issues"][0]["code"] == "ELABORATION_FAILED"
