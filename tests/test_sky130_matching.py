"""Matching unit arrays on sky130A, checked against the drawn GDS.

The report (``matching.json``) says which pattern was drawn; these tests read
the gates back off the GDS instead: every poly/diff crossing is a gate, gates
whose poly is joined by one strap are one device, and the centroid of each
device's gates is computed from their drawn x positions. A pattern is only
accepted when the report, the GDS and the netlist's unit counts agree.

Each flow test runs the full four-leg flow (Magic DRC, KLayout sign-off,
netgen LVS, internal connectivity) on one netlist from
``tests/netlists/sky130``, 10-30 s each. Nothing is waived: ``all_pass`` is
asserted for every design.
"""
import collections
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
os.environ.setdefault("MG_KLAYOUT_THREADS", "1")

NETLISTS = REPO / "tests" / "netlists" / "sky130"
PDK_ROOT = Path(os.environ.get("PDK_ROOT", os.path.expanduser("~/.volare")))

try:
    import glayout  # noqa: F401
    import klayout.db as kdb
    HAVE_STACK = True
except Exception:                                   # pragma: no cover
    HAVE_STACK = False

TOOLS = all(shutil.which(t) for t in ("magic", "netgen"))
HAVE_PDK = (PDK_ROOT / "sky130A").is_dir()

needs_flow = pytest.mark.skipif(
    not (HAVE_STACK and TOOLS and HAVE_PDK),
    reason="needs glayout, klayout, magic, netgen and the sky130A PDK")


# ----------------------------------------------------------------- GDS reader

def gate_rows(gds_path, *, by_drain=False):
    """Gates read off a GDS, one dict per row of gates sharing a y position.

    ``units`` is the gate count of each device in the row (in order of first
    appearance), ``sequence`` the left-to-right device order with ``d`` for a
    dummy gate (a gate whose poly is joined to no strap), ``centroids`` the
    mean drawn x of each device's gates in um.
    """
    layout = kdb.Layout()
    layout.read(str(gds_path))
    top, dbu = layout.top_cell(), layout.dbu
    l2n = kdb.LayoutToNetlist(kdb.RecursiveShapeIterator(layout, top, []))
    mk = lambda a, b: l2n.make_layer(layout.layer(a, b), f"l{a}_{b}")  # noqa: E731
    poly, diff, licon, li1, mcon, m1, via, m2 = (
        mk(66, 20), mk(65, 20), mk(66, 44), mk(67, 20), mk(67, 44), mk(68, 20),
        mk(68, 44), mk(69, 20))
    sd = diff - poly
    l2n.connect(sd)
    if by_drain:
        for layer in (licon, li1, mcon, m1, via, m2):
            l2n.connect(layer)
    l2n.connect(poly)
    for a, b in ((sd, licon), (poly, licon), (licon, li1), (li1, mcon), (mcon, m1),
                 (m1, via), (via, m2)):
        l2n.connect(a, b)
    l2n.extract_netlist()

    def region(a, b):
        return kdb.Region(top.begin_shapes_rec(layout.layer(a, b))).merged()

    psdm = region(94, 20)
    boxes = [p.bbox() for p in (region(65, 20) & region(66, 20)).each()]
    gates = []
    for g in boxes:
        c = g.center()
        net = l2n.probe_net(poly, kdb.DPoint(c.x * dbu, c.y * dbu))
        net_id = net.cluster_id
        if by_drain:
            # All mirror gates share BIAS. Read the separate right-hand
            # drains at the diffusion edge, before the global metal stack.
            net = l2n.probe_net(sd, kdb.DPoint((g.right + 2) * dbu, c.y * dbu))
            source = l2n.probe_net(sd, kdb.DPoint((g.left - 2) * dbu, c.y * dbu))
            # Shorted end dummies share the same body contact.
            net_id = ("dummy", c.x, c.y) if source.cluster_id == net.cluster_id else net.cluster_id
        gates.append({"x": c.x * dbu, "y": c.y * dbu, "net": net_id,
                      "pmos": bool(kdb.Region(g) & psdm)})
    size = collections.Counter(g["net"] for g in gates)
    rows = collections.defaultdict(list)
    for g in gates:
        rows[(g["pmos"], round(g["y"], 1))].append(g)
    out = []
    for (pmos, y), members in sorted(rows.items(), key=lambda kv: -kv[0][1]):
        members.sort(key=lambda g: g["x"])
        devs = collections.OrderedDict()
        for g in members:
            if size[g["net"]] > 1:
                devs.setdefault(g["net"], []).append(g["x"])
        seq = "".join(chr(65 + list(devs).index(g["net"])) if size[g["net"]] > 1 else "d"
                      for g in members)
        out.append({"pmos": pmos, "y": y, "units": [len(v) for v in devs.values()],
                    "sequence": seq,
                    "dummies": sum(1 for g in members if size[g["net"]] == 1),
                    "centroids": [sum(v) / len(v) for v in devs.values()]})
    return out


def canonical(grid):
    """'B A B B A B' -> 'ABAABA': relabel by order of first appearance."""
    seen = []
    for tok in grid.replace(" ", ""):
        if tok not in seen:
            seen.append(tok)
    return "".join(chr(65 + seen.index(t)) for t in grid.replace(" ", ""))


def drawn_pairs(rows):
    """Two-device rows of a GDS reading, as (sorted units, sequence, error)."""
    out = []
    for r in rows:
        if len(r["units"]) == 2:
            seq = r["sequence"].replace("d", "")
            err = abs(r["centroids"][0] - r["centroids"][1])
            out.append((tuple(sorted(r["units"], reverse=True)), canonical(seq), err,
                        r["dummies"]))
    return sorted(out)


# ------------------------------------------------------------------ flow runs

_RUNS = {}


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    root = tmp_path_factory.mktemp("sky130_matching")

    def go(name):
        if name not in _RUNS:
            from mg.pdk_profile import load
            from mg.pipeline import spice_to_gds_with_checks
            out = root / name
            out.mkdir()
            with load("sky130A").env():
                r = spice_to_gds_with_checks((NETLISTS / f"{name}.spice").read_text(),
                                             pdk="sky130A", outdir=str(out))
            reports = list(out.glob("*.matching.json"))
            _RUNS[name] = (r, json.loads(reports[0].read_text()) if reports else {})
        return _RUNS[name]
    return go


def _legs(r):
    assert (r["drc"] or {}).get("clean") is True, r["drc"]
    assert r["drc_signoff"]["verdict"] == "PASS", r["drc_signoff"]
    assert r["lvs"]["match"] is True, r["lvs"]
    assert r["verification"]["clean"] is True, r["verification"]
    assert r["all_pass"] is True


# name -> two-device rows expected in the GDS: (units, sequence, dummies)
ARRAY_DESIGNS = {
    "match_cmirror_1to1_nf4": [((4, 4), "ABBABAAB", 2)],
    "match_cmirror_1to1_nf8": [((8, 8), "ABBABAABBAABABBA", 2)],
    "match_cmirror_1to2": [((4, 2), "ABAABA", 2)],
    "match_ota_nf4": [((4, 4), "ABBABAAB", 2)] * 2,
    "match_ota_pmos_in": [((4, 4), "ABBABAAB", 2)] * 2,
    "match_ota_2stage_nf4": [((4, 4), "ABBABAAB", 2)] * 2,
    "match_cascode_12mos": [((4, 4), "ABBABAAB", 2)] * 2 + [((4, 4), "ABBABAAB", 2)] * 2
                           + [((2, 2), "ABBA", 2)],
}


@needs_flow
@pytest.mark.parametrize("name", sorted(ARRAY_DESIGNS))
def test_array_drawn_and_verified(run, name):
    r, report = run(name)
    _legs(r)

    # what the GDS shows
    rows = gate_rows(r["gds_path"])
    if name == "match_ota_2stage_nf4":
        # The mirror shares its gate net. Its three drains are checked below.
        rows = [row for row in rows if row["y"] != min(r["y"] for r in rows)]
    pairs = drawn_pairs(rows)
    want = sorted((u, s, d) for u, s, d in ARRAY_DESIGNS[name])
    assert [(u, s, d) for u, s, _e, d in pairs] == want
    # centroid error read from the drawn gates, not from the report
    assert max(e for *_x, e, _d in pairs) < 1e-3, pairs

    # the report agrees with the GDS
    arrays = r["metrics"]["matched_arrays"]
    pair_arrays = [a for a in arrays.values() if len(a["members"]) == 2]
    assert len(arrays) == len(want) + int(name == "match_ota_2stage_nf4")
    assert sorted(canonical(a["grid"][0]) for a in pair_arrays) == sorted(s for _u, s, _d in want)
    assert all(a["centroid_error_um"] == 0.0 for a in arrays.values())
    assert all(g["drawn_as"] == "unit array" for g in report["groups"])


@needs_flow
@pytest.mark.parametrize("name", ["match_cmirror_3x3_fallback", "match_cmirror_fw_fallback"])
def test_unsupported_pair_stays_two_devices(run, name):
    """Odd unit counts (3:3) and unequal finger widths have no unit array;
    the pair is drawn as two devices and still passes every leg."""
    r, _report = run(name)
    _legs(r)
    assert not r["metrics"].get("matched_arrays")
    # the GDS shows two separate blocks, not an interleaved row: in every
    # row each device's gates are contiguous, and the two matched devices
    # (3 and 4 gates, the end dummies excluded) sit far apart
    rows = gate_rows(r["gds_path"])
    for row in rows:
        letters = [c for c in row["sequence"] if c != "d"]
        collapsed = [c for i, c in enumerate(letters) if i == 0 or c != letters[i - 1]]
        assert len(collapsed) == len(set(collapsed)), row["sequence"]
    mains = [c for row in rows for n, c in zip(row["units"], row["centroids"]) if n >= 3]
    assert len(mains) == 2, rows
    assert abs(mains[0] - mains[1]) > 1.0, mains


# ------------------------------------------------------- eligibility, no flow

def _dev(name, nf, w, kind="nmos", body="VSS"):
    from mg.design_context import Device
    model = f"sky130_fd_pr__{kind[0]}fet_01v8"
    d = Device(name=name, model=model, kind=kind,
               terminals={"drain": "d", "gate": "g", "source": "s", "body": body},
               width=w, length=1.0, fingers=nf, multipliers=1)
    d.finger_width = w / nf
    return d


@pytest.mark.skipif(not HAVE_STACK, reason="glayout is not importable")
@pytest.mark.parametrize("a,b,ok", [
    ((4, 8.0), (4, 8.0), True),       # 4:4
    ((2, 4.0), (4, 8.0), True),       # 1:2
    ((3, 6.0), (3, 6.0), False),      # odd: no centroid pattern
    ((4, 4.0), (4, 8.0), False),      # different finger width
])
def test_eligibility_on_sky130_models(a, b, ok):
    from mg.placement_engine import array_ineligible
    why = array_ineligible(_dev("A", *a), _dev("B", *b), 48)
    assert (why is None) is ok, why


@pytest.mark.skipif(not HAVE_STACK, reason="glayout is not importable")
def test_different_bulk_nets_are_not_an_array():
    from mg.placement_engine import array_ineligible
    why = array_ineligible(_dev("A", 4, 8.0), _dev("B", 4, 8.0, body="BULKB"), 48)
    assert why and "bulk" in why


@needs_flow
def test_three_device_mirror_is_one_array(run):
    r, _ = run("match_ota_2stage_nf4")
    _legs(r)
    mirror, = [a for a in r["metrics"]["matched_arrays"].values()
               if set(a["members"]) == {"XM5", "XM6", "XM8"}]
    assert mirror["units"] == {"XM5": 2, "XM6": 2, "XM8": 4}
    assert mirror["centroid_error_um"] == 0
    row = min(gate_rows(r["gds_path"], by_drain=True), key=lambda r: r["y"])
    assert row["dummies"] == 2
    assert sorted(row["units"]) == [2, 2, 4]
    assert row["sequence"] == "d" + canonical(mirror["grid"][0]) + "d"
    assert max(row["centroids"]) - min(row["centroids"]) < 1e-3
