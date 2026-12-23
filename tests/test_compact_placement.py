"""Regression checks for parity of automatic and fixed cell placement."""
import json
import os
import subprocess
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from mg.adaptive_hv import cell_placement, fixed_frame, manual_hints
from mg.compact_placement import choose, pack_cells, signal_order
from mg.design_context import Device
from mg.hybrid import options
from mg.placement_engine import HintError, _validate_hints
from mg.unified_layout import requested


@pytest.mark.parametrize("pdk", ["gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l"])
@pytest.mark.skipif(os.environ.get("MG_TEST_MULTI_PDK") != "1", reason="requires PDKs and decks")
def test_locked_replay_preserves_compact_masks(pdk, tmp_path):
    """A change of placement owner alone must not change the manufactured polygons."""
    import klayout.db as db

    root = Path(__file__).resolve().parents[1]
    fixture = "ihp" if pdk.startswith("ihp-") else pdk
    source = root / "tests/netlists/unified" / f"{fixture}.spice"

    def generate(name, hints):
        result = subprocess.run(
            [
                str(root / "scripts/mg"), "layout", "generate", str(source),
                "--pdk", pdk, "--pex-mode", "3", "--wait-s", "1200",
                "--hints", json.dumps(dict(hints, routing_style="adaptive_hv")),
                "--router", '{"max_expansions":24000,"ripup_iterations":3}',
            ],
            cwd=root, capture_output=True, text=True,
            env=dict(os.environ, MG_OUT=str(tmp_path / name)),
        )
        response = json.loads(result.stdout)
        assert result.returncode == 0 and response["status"] == "PASS", response["summary"]
        files = response["artifacts"]
        devices = json.loads(Path(files["layout_json"]).read_text())["devices"]
        layout = db.Layout()
        layout.read(files["gds"])
        return response["metrics"], devices, layout

    metrics, devices, auto = generate("auto", {"placement_style": "compact"})
    sizes = metrics["device_generator"]["padded_slots_um"]
    # Fixed coordinates refer to the padded slot. The snapshot reports its inner cell.
    fixed, rows, order = {}, {}, {}
    for name, d in devices.items():
        width, height = sizes[name]
        fixed[name] = {
            "x": round(d["x"] - (width - d["w"]) / 2, 6),
            "y": round(d["y"] - (height - d["h"]) / 2, 6),
        }
        rows[name] = d["row"]
        order.setdefault(str(d["row"]), []).append(name)
    for members in order.values():
        members.sort(key=lambda n: fixed[n]["x"])
    replay, locked_devices, locked = generate("locked", dict(fixed=fixed, rows=rows, order=order))
    assert replay["device_generator"] == metrics["device_generator"]
    assert replay["fixed_slots_um"] == {n: [p["x"], p["y"]] for n, p in fixed.items()}
    assert locked_devices == devices
    assert auto.dbu == locked.dbu

    def masks(layout):
        cell = layout.top_cell()
        return {
            (layer.layer, layer.datatype): db.Region(cell.begin_shapes_rec(layout.layer(layer)))
            for layer in layout.layer_infos()
        }

    a, b = masks(auto), masks(locked)
    assert a and a.keys() == b.keys()
    for layer in a:
        assert (a[layer] ^ b[layer]).is_empty(), layer


def test_whole_cells_take_the_same_path_and_keep_explicit_slots():
    fixed = {"fixed": {"xp": {"x": 2, "y": 4}}, "routing_style": "adaptive_hv"}
    compact = {"placement_style": "compact", "routing_style": "adaptive_hv"}
    profile = NS(name="gf180mcuD")
    for hints in (fixed, compact, dict(fixed, placement_style="compact")):
        stripped = manual_hints(hints)
        assert not requested(stripped)
        assert cell_placement(stripped)
        assert fixed_frame(profile, stripped, None, None) == ({"enabled": False}, None)
        assert fixed_frame(profile, stripped, None, "auto")[-1] == "auto"
    assert manual_hints(dict(fixed, placement_style="compact")) == {"fixed": fixed["fixed"]}
    assert requested(manual_hints({"routing_style": "adaptive_hv"}))
    assert not cell_placement(None)


def test_compact_does_not_silently_discard_matching_or_routing_intent():
    with pytest.raises(HintError):
        _validate_hints({"placement_style": "compact", "groups": [{"devices": ["a", "b"]}]})
    with pytest.raises(ValueError, match="adaptive_hv"):
        manual_hints({"placement_style": "compact", "routing_style": "unified"})
    with pytest.raises(ValueError, match="boolean"):
        options({"routing_style": "adaptive_hv", "compact_placement": 1}, [])


def test_order_ignores_supplies_and_is_repeatable():
    devs = [dict(name=k, model="mos", params={}, nodes=nodes) for k, nodes in
            [("b", ["out", "in", "vdd"]), ("c", ["a", "vdd"]), ("d", ["out", "vss"])]]
    for seq in (devs, devs[::-1]):
        assert [d["name"] for d in signal_order(seq, {"vss", "vdd"})] == ["b", "d", "c"]


@pytest.mark.parametrize("pitch", [0.46, 1.02, 1.45])
def test_measured_cells_keep_padding_rows_and_clearance(pitch):
    dims = {str(k): (3.455 + k, 4 + k % 2) for k in range(12)}
    devices = {n: Device(n, "pfet", "pmos", terminals={"source": "vdd", "gate": n}) for n in dims}
    ctx = NS(pdk=NS(grid_size=0.005), metrics={}, devices=devices, power_nets=["vdd"], ground_nets=[])
    cfg = NS(channel_x=3, channel_y=6, nwell_spacing=1.4, routing_pitch_um=pitch)
    plan = pack_cells(ctx, dims, cfg)
    assert len(set(p.row for p in plan.values())) > 1
    assert plan.keys() == devices.keys()
    assert ctx.metrics["packing"]["candidates"] > 1
    for a, b in combinations(plan.values(), 2):
        if a.row == b.row:
            assert b.x - a.x - dims[a.instance][0] >= max(3, 3*pitch) - 1e-8
        else:
            assert b.y - a.y - dims[a.instance][1] >= max(6, 5*pitch) - 1e-8
    with pytest.raises(ValueError):
        pack_cells(ctx, {"unknown": (2, 2)}, cfg)


def test_reject_lost_centroid_but_accept_a_smaller_long_layout(monkeypatch, tmp_path):
    from mg import compact_placement, unified_layout

    def array(*_):
        return NS(t=None, cell=NS(name="demo"), hybrid={}, channels={}, deep=False,
                  domains=False, passive_masks={}, length={}, vias={}, dummies=[])
    matched = [dict(devices=["a", "b"], common_centroid=True)]
    reference = (array(), (10000, 10000), ["x"], matched, [], [])
    def draw(a, *_):
        if a.hybrid["pack_neighbours"]:
            return (3000, 16000), ["x"], matched, []
        return (5000, 5000), ["x"], [], []
    monkeypatch.setattr(unified_layout, "Array", array)
    monkeypatch.setattr(unified_layout, "route_rows", draw)
    monkeypatch.setattr(compact_placement, "finish_routes", lambda a, box, *args: (box, []))
    best, report = choose(reference, {}, {}, None, tmp_path, 0, "connectivity")
    assert best[1] == (3000, 16000)
    assert report["trials"][0]["rejected"] == "matching"
    assert report["trials"][1]["area_um2"] == 48
    assert report["selected"] == "neighbours"


@pytest.mark.parametrize("delta", [-49.23, -0.01, 0, 0.01, 84.36, 46.89])
def test_dnw_bias_contact_follows_cell_at_half_grid_tie(delta):
    from mg.macro_guardring import _tap_midpoint

    rules = NS(manufacturing_grid=lambda: .005, snap_grid=lambda: .01)
    center = _tap_midpoint(rules, delta, delta + 19.13)
    assert round(center - delta, 6) == 9.57
