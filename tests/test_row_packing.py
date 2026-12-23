"""Rows of the symmetric floorplan chosen by score (mg.row_packing).

The one-axis arrangement itself is covered by test_symmetric_floorplan.py.
Here every candidate, chosen or not, has to keep what matching needs, and the
choice has to follow the documented rules.
"""
import copy
import hashlib
import json
import math
import sys
from functools import partial
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))

from mg import placement_engine as pe  # noqa: E402
from mg import row_packing as rp  # noqa: E402
from mg.placement_engine import PlacementConfig, plan_floorplan  # noqa: E402
from test_symmetric_floorplan import SYMMETRIC, _ctx, _plan, _sizes, from_context  # noqa: E402

WIDE = dict(channel_x=11.0, channel_y=20.0)
CASES = [(name, kw) for name in SYMMETRIC for kw in ({}, WIDE)]

#: Slots (um) of tests/netlists/sky130/vref_bgr_sky130.spice as the generators draw them.
BGR_SLOTS = {
    "XM1": (13.59, 12.25), "XM2": (13.59, 12.25), "XM3": (13.59, 12.25), "XMC": (4.54, 5.51),
    "XMN1": (24.395, 15.03), "XMN2": (24.395, 15.03), "XMP1": (11.78, 12.25), "XMP2": (9.12, 12.25),
    "XMS1": (4.54, 5.51), "XMS2": (4.54, 14.51), "XMSP": (11.28, 4.75), "XQ1": (3.98, 3.98),
    "XQ2": (6.7, 6.7), "XR0": (5.23, 32.54), "XR1": (5.23, 83.54), "XR2": (5.23, 83.54),
    "XR3": (5.23, 84.64), "XRT": (3.79, 46.54),
}  # fmt: skip


def _bgr(**kw):
    import glayout
    from mg.pdk_profile import load
    from mg.spice_parser import build_design_context, parse_netlist_with_pdk

    profile = load("sky130A")
    text = (REPO / "tests/netlists/sky130/vref_bgr_sky130.spice").read_text()
    ctx = build_design_context(
        parse_netlist_with_pdk(text), getattr(glayout, profile.glayout_pdk), profile=profile
    )
    cfg = PlacementConfig(verbosity=0, profile=profile, **kw)
    sym = from_context(ctx)
    return ctx, cfg, dict(BGR_SLOTS), sym, plan_floorplan(ctx, dict(BGR_SLOTS), cfg, symmetry=sym)


def _box(pl, sizes, d):
    return pl[d].x, pl[d].y, pl[d].x + sizes[d][0], pl[d].y + sizes[d][1]


def _record(ctx):
    record = ctx.metrics["row_packing"]
    return record, {c["id"]: c for c in record["candidates"]}


@pytest.fixture
def every_candidate(monkeypatch):
    """Placements and pair axes of each candidate that a run evaluates."""
    seen = []
    measure = rp._Search.measure

    def spy(self, groups, rows):
        seen.append(pe._layout_rows(self.ctx, self.sizes, self.cfg, rows))
        return measure(self, groups, rows)

    monkeypatch.setattr(rp._Search, "measure", spy)
    return seen


# ── what no candidate may change ───────────────────────────────────────


@pytest.mark.parametrize("name,kw", CASES + [("bgr", {})])
def test_every_candidate_keeps_the_matching_rules(name, kw, every_candidate):
    ctx, cfg, sizes, sym, chosen = _bgr(**kw) if name == "bgr" else _plan(name, **kw)
    assert len(every_candidate) == len(ctx.metrics["row_packing"]["candidates"])
    for pl, axes in every_candidate:
        assert sorted(pl) == sorted(ctx.devices)
        for p in sym.pairs:
            a, b = _box(pl, sizes, p.left), _box(pl, sizes, p.right)
            axis = axes[f"{p.left}/{p.right}"]
            assert a[2] - axis == pytest.approx(axis - b[0], abs=1e-6), p
            assert a[0] - axis == pytest.approx(axis - b[2], abs=1e-6), p
            assert a[1] == b[1] and pl[p.left].orientation == pl[p.right].orientation == "R0"
            if p.priority > 2:
                continue
            wells = ctx.devices[p.left].kind == "pmos"
            want = max(cfg.intra_cluster_gap, cfg.nwell_spacing) if wells else cfg.intra_cluster_gap
            assert b[0] - a[2] == pytest.approx(want, abs=1e-6), p
        for a, b in combinations(sorted(pl), 2):
            x, y = _box(pl, sizes, a), _box(pl, sizes, b)
            if x[1] < y[3] - 1e-9 and y[1] < x[3] - 1e-9:  # they share a height
                gap = max(x[0], y[0]) - min(x[2], y[2])
                both = pe._needs_nwell_gap(ctx, a, b, cfg)
                assert gap + 1e-9 >= (cfg.nwell_spacing if both else cfg.intra_cluster_gap), (a, b)
        kinds = {k: [pl[d].y for d in pl if ctx.devices[d].kind == k] for k in ("pmos", "nmos")}
        assert min(kinds["pmos"]) > max(kinds["nmos"])
        rows = sorted({p.row for p in pl.values()})
        assert rows == list(range(len(rows)))


def test_pairs_go_side_by_side_and_never_inside_each_other(every_candidate):
    ctx, _cfg, sizes, sym, _pl = _plan("strongarm", row_aspect=[0.5, 2.0], **WIDE)
    critical = [p for p in sym.pairs if p.priority <= 2]
    together = 0
    for pl, axes in every_candidate:
        for p, q in combinations(critical, 2):
            if pl[p.left].y != pl[q.left].y:
                continue
            together += 1
            assert axes[f"{p.left}/{p.right}"] != axes[f"{q.left}/{q.right}"]
            a, b = (sorted(_box(pl, sizes, d)[0] for d in pair) for pair in (p, q))
            assert a[1] < b[0] or b[1] < a[0]
    assert together


# ── the choice ─────────────────────────────────────────────────────────


def test_a_tall_reference_comes_inside_the_target():
    ctx, _cfg, _s, _sym, _pl = _bgr(row_aspect=[0.5, 2.0])
    record, found = _record(ctx)
    before, after = found[rp.ONE_AXIS], found[record["selected"]]
    assert before["aspect_ratio"] < 0.5 <= after["aspect_ratio"] <= 2.0
    assert after["area_um2"] < before["area_um2"]
    assert after["weighted_hpwl"] < before["weighted_hpwl"]
    assert ctx.metrics["placement_weighted_hpwl"] == after["weighted_hpwl"]
    assert ctx.metrics["floorplan_bands"] == after["rows"]


@pytest.mark.parametrize("name", ["ota_5t", "ota_bb", "cmp_2stage_clk"])
def test_tall_channels_come_inside_the_target(name):
    ctx = _plan(name, row_aspect=[0.5, 2.0], **WIDE)[0]
    record, found = _record(ctx)
    assert found[rp.ONE_AXIS]["aspect_ratio"] < 0.5 <= found[record["selected"]]["aspect_ratio"] <= 2.0


def test_an_outline_inside_the_target_needs_a_clearly_better_candidate():
    ctx = _plan("strongarm", row_aspect=[0.5, 2.0])[0]
    record, found = _record(ctx)
    base = found[rp.ONE_AXIS]
    best = min(record["candidates"], key=lambda c: c["score"])
    assert 0.5 <= base["aspect_ratio"] <= 2.0 and best["score"] < base["score"]
    assert record["selected"] == rp.ONE_AXIS and "needed to replace" in record["reason"]
    eager = _plan("strongarm", row_aspect=[0.5, 2.0], row_packing_margin=0.0)[0]
    assert _record(eager)[0]["selected"] == best["id"]


def test_the_macro_frame_counts_as_part_of_the_outline():
    ctx = _ctx("ota_5t")
    cfg = PlacementConfig(verbosity=0, **WIDE)
    cfg.frame_margin = lambda: 40.0
    plan_floorplan(ctx, _sizes(ctx), cfg, symmetry=from_context(ctx))
    record, found = _record(ctx)
    assert found[rp.ONE_AXIS]["aspect_ratio"] > 0.5 and record["selected"] == rp.ONE_AXIS


RING = {"ring": {"sides": 4, "width": 4.0}}


@pytest.mark.parametrize("power", [None, {"ring": {"sides": 4}}, RING])
def test_the_frame_margin_is_what_the_macro_planner_adds(power):
    """Same frame as around placed devices, supply ring included, and the context stays as it was."""
    from mg.design_context import BoundingBox
    from mg.glayout_devices import mapped_pdk
    from mg.macro import MacroConfig, frame_margin, plan_macro_bounds
    from mg.pdk_profile import load
    from mg.router import RouterConfig
    from mg.spice_parser import build_design_context, parse_netlist_with_pdk

    profile = load("gf180mcuD")
    pdk = mapped_pdk(profile)
    text = (REPO / "tests/netlists/ota_5t.spice").read_text()
    ctx = build_design_context(parse_netlist_with_pdk(text), pdk, profile=profile)
    before = dict(vars(ctx))
    macro, router = MacroConfig(), RouterConfig.for_profile(profile, power=power)
    margin = frame_margin(ctx, pdk, macro, router)
    assert vars(ctx) == before and not ctx.device_bboxes
    core = ctx.device_bboxes["XM1"] = BoundingBox(0.0, 0.0, 12.34, 31.62)
    frame = plan_macro_bounds(ctx, None, pdk, macro, router)
    for outer, inner in ((frame.width, core.width), (frame.height, core.height)):
        assert (outer - inner) / 2 == pytest.approx(margin, abs=0.02)


@pytest.mark.parametrize("name,source", [("ota_5t", "router"), ("ota_5t", "hints"), ("inverter", "router")])
def test_the_frame_is_drawn_once_and_only_to_score_rows(monkeypatch, name, source):
    """A supply ring asked for in either way; hints and circuits without pairs have no rows to score."""
    from mg import macro
    from mg.pipeline import spice_to_gds_ctx
    from mg.router import RouterConfig

    asked = []
    probe = macro.frame_margin
    monkeypatch.setattr(macro, "frame_margin", lambda *a: asked.append(probe(*a)) or asked[-1])
    text = (REPO / f"tests/netlists/{name}.spice").read_text()
    options = (
        dict(router_config=RouterConfig(power=RING))
        if source == "router"
        else dict(placement_config=PlacementConfig(verbosity=0, hints={"power": RING}))
    )
    metrics = spice_to_gds_ctx(text, place_only=True, verbosity=0, **options)["metrics"]
    assert metrics["power_intent"]["ring_sides"] == 4
    if (name, source) == ("ota_5t", "router"):
        assert len(asked) == 1 and len(metrics["row_packing"]["candidates"]) > 1
        assert metrics["row_packing"]["frame_margin_um"] == pytest.approx(asked[0], abs=1e-3)
    else:
        assert not asked and "row_packing" not in metrics


def test_unrestricted_rows_have_no_shape_penalty():
    ctx, *_ = _bgr()
    record, found = _record(ctx)
    assert record["aspect_target"] is None
    assert all(c["terms"]["aspect"] == 0 for c in found.values())


def test_scores_are_the_weighted_sum_of_the_reported_terms():
    ctx, cfg, sizes, _sym, pl = _bgr(row_aspect=[0.5, 2.0])
    record, found = _record(ctx)
    assert record["weights"] == {"wirelength": 1.0, "area": 0.5, "aspect": 2.0, "axis": 0.25}
    for c in found.values():
        total = sum(record["weights"][k] * v for k, v in c["terms"].items())
        assert c["score"] == pytest.approx(total, abs=2e-3)
        assert c["aspect_ratio"] == pytest.approx(c["width_um"] / c["height_um"], abs=1e-3)
        low = max(0.0, math.log(0.5 / c["aspect_ratio"]), math.log(c["aspect_ratio"] / 2.0))
        assert c["terms"]["aspect"] == pytest.approx(low, abs=2e-3)
    chosen = found[record["selected"]]
    boxes = [_box(pl, sizes, d) for d in pl]
    assert max(b[2] for b in boxes) - min(b[0] for b in boxes) == pytest.approx(chosen["width_um"], abs=2e-3)
    assert max(b[3] for b in boxes) - min(b[1] for b in boxes) == pytest.approx(chosen["height_um"], abs=2e-3)


def test_deterministic_and_bounded():
    first, second = _bgr(), _bgr()
    assert first[4] == second[4]
    assert first[0].metrics["row_packing"] == second[0].metrics["row_packing"]
    for limit in (1, 3):
        record, _found = _record(_plan("cmp_2stage_clk", row_max_candidates=limit)[0])
        assert len(record["candidates"]) == limit
    assert len(_record(_plan("cmp_2stage_clk")[0])[1]) == 10  # 2 PMOS and 3 NMOS rows: 2 x 5 partitions


# ── the way back ───────────────────────────────────────────────────────

#: Coordinates of the placer before mg.row_packing existed.
BEFORE = {
    "ota_5t": ("b2b9fa77729469d4", "46f93df8da3b2f5a"),
    "ota_bb": ("f1fa2876af3d06b6", "dc48e0ac619ef279"),
    "strongarm": ("30639125ec4a7547", "7b37db703174eeb9"),
    "cmp_2stage_clk": ("7ab7d67e58afc520", "f575c0068eca770f"),
    "vref_bgr_1v2": ("08444943a59e6a4f", "5c6959b33bd64a4e"),
}


@pytest.mark.parametrize("name", SYMMETRIC)
def test_switched_off_gives_the_former_coordinates(name):
    for kw, want in zip(({}, WIDE), BEFORE[name]):
        ctx, _cfg, _sizes_, _sym, pl = _plan(name, row_packing=False, **kw)
        text = json.dumps({d: [round(p.x, 6), round(p.y, 6), p.row, p.orientation] for d, p in sorted(pl.items())})
        assert hashlib.sha256(text.encode()).hexdigest()[:16] == want
        assert "row_packing" not in ctx.metrics and "symmetry_local_axes" not in ctx.metrics


@pytest.mark.parametrize(
    "hints,attribute",
    [
        ({"nets": {"out": {"width": 0.5}}}, {}),
        ({"interactive": {"offsets": {}}}, {}),
        ({}, {"optimization_capture": True}),
        ({}, {"isolation_mode": "unified_dnwell"}),
    ],
)
def test_hints_edits_optimizer_and_unified_well_keep_their_rows(hints, attribute):
    ctx = _ctx("ota_5t")
    sizes = _sizes(ctx)
    cfg = PlacementConfig(verbosity=0, hints=hints, **WIDE)
    for key, value in attribute.items():
        setattr(cfg, key, value)
    placed = plan_floorplan(ctx, sizes, cfg, symmetry=from_context(ctx))
    assert placed == _plan("ota_5t", row_packing=False, **WIDE)[4]


STRIPE = {"class": "project_stripe", "name": "VDD", "layer": "Metal4", "rect": [0, 0, 2, 200], "net": "VDD"}


@pytest.mark.parametrize(
    "given",
    [
        {},
        {"macro_config": {"compact_rings": True, "outline": [90.0, 200.0]}},
        {"macro_config": {"compact_rings": True, "pins": {"out": {"edge": "E", "offset": 130.0}}}},
        {"fixed_geometry": {"schema": "mg.fixed/1", "entries": [STRIPE]}},
    ],
)
def test_a_given_outline_keeps_the_one_axis_rows(given):
    """Sizes and positions measured on it are settled, so wider rows gain nothing and may not fit."""
    from mg.pipeline import spice_to_gds_ctx

    text = (REPO / "tests/netlists/ota_5t.spice").read_text()
    tall = PlacementConfig(verbosity=0, channel_y=30.0, row_aspect=[0.5, 2.0])
    options = {"macro_config": {"compact_rings": True}, "placement_config": tall, **given}
    metrics = spice_to_gds_ctx(text, place_only=True, verbosity=0, **options)["metrics"]
    if given:
        assert "row_packing" not in metrics
    else:
        assert metrics["row_packing"]["selected"] != rp.ONE_AXIS


# ── manual edits ───────────────────────────────────────────────────────


@pytest.mark.parametrize("change", [{}, {"frame": 40.0}, {"row_max_candidates": 1}])
def test_an_edit_keeps_the_rows_it_was_made_on(change):
    """The frame and the settings steer the first choice, not the replay."""
    ctx, _cfg, sizes, sym, edited = _plan("ota_5t", row_aspect=[0.5, 2.0], **WIDE)
    record, found = _record(ctx)
    hints = {"interactive": {"row_packing": found[record["selected"]]["merges"]}}
    options = dict(change)
    frame = options.pop("frame", 0.0)

    def place(hints):
        cfg = PlacementConfig(verbosity=0, hints=hints, row_aspect=[0.5, 2.0], **WIDE, **options)
        cfg.frame_margin = lambda: frame
        return plan_floorplan(ctx, sizes, cfg, symmetry=sym)

    assert (place({}) == edited) is (not change)
    assert place(json.loads(json.dumps(hints))) == edited
    assert ctx.metrics["row_packing"]["selected"] != rp.ONE_AXIS


@pytest.mark.parametrize(
    "merges",
    [True, [], "all", {"0": 1}, [[0], [1]], [[0, 0], [1], [2]], [[0, 1], [2]], [["0"], ["1"], ["2"]], [[0.0], [1], [2]]],
)
def test_saved_rows_that_do_not_belong_to_the_circuit_are_refused(merges):
    ctx = _ctx("ota_5t")
    cfg = PlacementConfig(verbosity=0, hints={"interactive": {"row_packing": merges}})
    with pytest.raises(pe.HintError, match="HINT_EDIT_STALE"):
        plan_floorplan(ctx, _sizes(ctx), cfg, symmetry=from_context(ctx))


def test_an_edit_on_merged_rows_replays_inside_a_frame(tmp_path, monkeypatch):
    from mg.agent.mcp import call_tool

    monkeypatch.setenv("MG_OUT", str(tmp_path))
    args = dict(netlist=str(REPO / "tests/netlists/unified/sky130A.spice"), pdk="sky130A",
                placement={"row_aspect": [0.5, 2.0]})
    first = call_tool("layout_edit", dict(args, edits={"lock": ["XM5"]}))
    if first["status"] == "NOT AVAILABLE":
        pytest.skip(first["summary"])
    assert first["metrics"]["row_packing"]["selected"] != rp.ONE_AXIS
    args["macro_config"] = {"guardring": "ordinary"}
    assert call_tool("layout_plan", args)["metrics"]["row_packing"]["selected"] == rp.ONE_AXIS
    again = call_tool("layout_edit", dict(args, hints=first["artifacts"]["hints"]))
    assert again["status"] == "PASS", again
    assert again["metrics"]["slots"] == first["metrics"]["slots"]
    assert Path(again["artifacts"]["hints"]).read_bytes() == Path(first["artifacts"]["hints"]).read_bytes()


@pytest.mark.parametrize(
    "pdk,name,frame", [("ihp-sg13g2", "ihp/ota", {"guardring": "ordinary"}), ("sky130A", "sky130/ota_5t", None)]
)
def test_plan_and_edit_see_the_frame_that_generate_draws(monkeypatch, tmp_path, pdk, name, frame):
    from mg import pipeline
    from mg.agent.handlers import layout

    seen = []

    def stop(*_args, macro_config=None, **_options):
        seen.append(macro_config)
        raise pe.HintError("STOP", "seen enough")

    monkeypatch.setattr(pipeline, "spice_to_gds_ctx", stop)
    args = dict(netlist=str(REPO / f"tests/netlists/{name}.spice"), pdk=pdk, verify=False)
    run = SimpleNamespace(run_dir=tmp_path, stage=lambda *_a: None)
    for tool in (layout.plan, partial(layout.plan, editing=True), layout.generate):
        if tool(dict(args), run).status == "NOT AVAILABLE":
            pytest.skip(f"{pdk} is not installed")
    assert seen == [frame] * 3


@pytest.mark.parametrize(
    "option",
    [
        {"row_packing": 1},
        {"row_aspect": [2.0, 0.5]},
        {"row_aspect": [0.0, 2.0]},
        {"row_aspect": [0.5]},
        {"row_packing_margin": 1.0},
        {"row_max_candidates": 0},
        {"row_max_candidates": 2.5},
        {"w_row_area": -1},
        {"w_row_axis": float("nan")},
    ],
)
def test_bad_options_are_refused(option):
    with pytest.raises(ValueError, match="row_packing"):
        PlacementConfig(**option)


# ── falling back ───────────────────────────────────────────────────────


def _packed_metrics(source="search"):
    return {"row_packing": {"selected": "packed-1", "source": source, "reason": "", "candidates": []}}


@pytest.mark.parametrize("problem", ["did not route", "no free slot"])
def test_rows_that_do_not_route_or_fit_are_given_up(monkeypatch, problem):
    calls = []
    ctx = SimpleNamespace(metrics={}, clear_routing=lambda: calls.append("clear"))

    def trial(_ctx, _pdk, cfg, *_rest):
        calls.append((cfg.row_packing, cfg.channel_x, cfg.channel_y))
        ctx.metrics = _packed_metrics() if cfg.row_packing else {}
        cfg.channel_x, cfg.channel_y = 14.0, 24.0
        if cfg.row_packing and problem == "no free slot":
            raise ValueError("pin A has no free slot")
        return "top", SimpleNamespace(clean=not cfg.row_packing)

    monkeypatch.setattr(pe, "_trial_routes", trial)
    _top, feedback = pe.place_with_routability(ctx, None, PlacementConfig(verbosity=0))
    assert calls == [(True, 3.0, 6.0), "clear", (False, 3.0, 6.0)] and feedback.clean
    record = ctx.metrics["row_packing"]
    assert (record["selected"], record["withdrawn"]) == (rp.ONE_AXIS, "packed-1")
    assert problem in record["reason"]


@pytest.mark.parametrize("metrics", [{}, _packed_metrics("edit")])
def test_other_placement_errors_are_not_hidden(monkeypatch, metrics):
    """One-axis rows and those of a manual edit have nothing to go back to."""

    def trial(*_args):
        raise ValueError("pin A has no free slot")

    monkeypatch.setattr(pe, "_trial_routes", trial)
    with pytest.raises(ValueError, match="no free slot"):
        pe.place_with_routability(SimpleNamespace(metrics=metrics), None, PlacementConfig(verbosity=0))


#: What is wrong with the first layout, and whether another one is tried.
PROBLEMS = {
    "sign-off": ({"all_pass": False}, "search", True),
    "macro checks": ({"macro": {"status": "FAIL"}}, "search", True),
    "unbalanced": ({"unbalanced": True}, "search", True),
    "nothing": ({}, "search", False),
    "nothing was checked": ({"all_pass": False, "stopped_after_route": True}, "search", False),
    "a manual edit failed": ({"all_pass": False}, "edit", False),
    "one-axis rows failed": ({"all_pass": False}, None, False),
}


@pytest.mark.parametrize("problem", PROBLEMS)
def test_rows_that_do_not_pass_are_repeated_on_one_axis(tmp_path, monkeypatch, problem):
    from mg import pipeline

    wrong, source, repeated = PROBLEMS[problem]
    calls = []
    report = tmp_path / "cell.lyrdb"

    def run(_netlist, outdir=None, placement_config=None, **_rest):
        rows = placement_config is None or placement_config.row_packing
        calls.append(rows)
        gds = tmp_path / "cell.gds"
        gds.write_text(f"rows={rows}")
        assert not report.exists()  # the IHP deck refuses to overwrite a report
        report.write_text(f"rows={rows}")
        ctx = SimpleNamespace(metrics=_packed_metrics(source) if rows and source else {})
        verdict = {"all_pass": True, "macro": {"status": "PASS"}, **(wrong if rows else {})}
        verdict["drc_signoff"] = {"results": [{"reports": [str(report)]}, {"reports": None}]}
        return dict(verdict, outdir=str(tmp_path), gds_path=str(gds), context=ctx, metrics={}, lvs={"rows": rows})

    monkeypatch.setattr(pipeline, "spice_to_gds_with_checks_ctx", run)
    result = pipeline.spice_to_gds_with_checks(
        ".subckt a\n.ends\n", outdir=str(tmp_path), reject=lambda r: "unbalanced" if r.get("unbalanced") else None
    )
    assert calls == ([True, False] if repeated else [True])
    if repeated:
        assert problem in result["context"].metrics["row_packing"]["reason"]
        for name in ("cell.gds", "cell.lyrdb"):
            assert (tmp_path / "rejected_rows" / name).read_text() == "rows=True"
        assert json.loads((tmp_path / "rejected_rows/verification.json").read_text())["lvs"] == {"rows": True}
    else:
        assert not (tmp_path / "rejected_rows").exists()


@pytest.mark.parametrize("profile", ["professional", "standard"])
def test_the_professional_balance_gate_applies_while_rows_can_change(monkeypatch, tmp_path, profile):
    from mg import pipeline
    from mg.agent.handlers import layout

    seen = {}

    def stop(*_args, **options):
        seen.update(options)
        raise pe.HintError("STOP", "seen enough")

    monkeypatch.setattr(pipeline, "spice_to_gds_with_checks", stop)
    args = dict(netlist=str(REPO / "tests/netlists/ota_5t.spice"), pdk="gf180mcuD", layout_profile=profile)
    if layout.generate(args, SimpleNamespace(run_dir=tmp_path, stage=lambda *_a: None)).status == "NOT AVAILABLE":
        pytest.skip("gf180mcuD is not installed")
    if profile == "standard":
        assert seen["reject"] is None
        return
    pair = dict(p="inp", n="inn", length_p_um=100.0, length_n_um=100.0, mismatch_um=0.0, vias_p=2, vias_n=2)
    for change, reason in (({}, None), ({"mismatch_um": 6.0}, "unbalanced"), ({"vias_n": 3}, "unbalanced")):
        found = seen["reject"]({"context": SimpleNamespace(metrics={"diff_pairs": [{**pair, **change}]})})
        assert found is None if reason is None else reason in found


# ── reports ────────────────────────────────────────────────────────────


def test_reports_measure_every_pair_against_its_own_axis():
    from mg.design_context import BoundingBox

    ctx, cfg, sizes, sym, pl = _bgr()
    axes = ctx.metrics["symmetry_local_axes"]
    assert set(axes) == {f"{p.left}/{p.right}" for p in sym.pairs} | set(sym.on_axis)
    moved = copy.copy(ctx)
    moved.metrics = {**ctx.metrics, "symmetry_local_axes": {k: v + 5.0 for k, v in axes.items()}}
    for each, off in ((ctx, 0.0), (moved, 5.0)):
        each.device_bboxes = {d: BoundingBox(*_box(pl, sizes, d)) for d in pl}
        pe._report_symmetry(each, sym, cfg)
        assert each.metrics["symmetry_axis_offset_max_um"] == pytest.approx(off, abs=1e-4)
    assert ctx.metrics["symmetry_axis_device_offset_max_um"] > 0  # XMC or XRT left the centre


@pytest.mark.parametrize("axes,met", [({"A/B": -4.5, "C/D": 4.5}, True), (None, False), ({"C/D": 8.0}, False)])
def test_constraint_report_uses_the_declared_axes(axes, met):
    from mg.constraint_report import symmetry_report

    devices = {n: dict(x=x, y=0.0, w=2.0, h=2.0) for n, x in (("A", 0.0), ("B", 3.0), ("C", 9.0), ("D", 12.0))}
    symmetry = {"pairs": [["A", "B"], ["C", "D"]], "on_axis": [], **({"axes": axes} if axes else {})}
    boxes = [((d["x"], 0.0), (d["x"] + 2.0, 2.0)) for d in devices.values()]
    rows = symmetry_report({"devices": devices, "symmetry": symmetry}, None, boxes, 0.01)
    assert [r["met"] for r in rows] == [met, met]
