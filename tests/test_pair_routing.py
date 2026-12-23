"""Symmetric net pairs get facing pins and balanced wires in the default flow."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import pair_routing
from mg.pipeline import spice_to_gds_ctx

NETLISTS = Path(__file__).parent / "netlists"


def _lengths(result):
    pairs = result["metrics"]["pair_routing"]["pairs"]
    return {tuple(sorted(p["nets"])): p["length_um"] for p in pairs}


def test_ota_inputs_face_each_other_and_match():
    result = spice_to_gds_ctx((NETLISTS / "ota_5t.spice").read_text(), macro_config={}, verbosity=0)
    assert result["verification"]["clean"]
    pins = {p["name"]: p for p in result["context"].macro_interface["pins"]}
    assert {pins["inn"]["edge"], pins["inp"]["edge"]} == {"W", "E"}
    assert pins["inn"]["access"][1] == pytest.approx(pins["inp"]["access"][1])
    a, b = _lengths(result)["inn", "inp"]
    assert abs(a - b) < 0.05 * max(a, b)


def test_requested_pin_edge_is_kept():
    macro = {"pins": {"inp": {"edge": "N"}}}
    result = spice_to_gds_ctx((NETLISTS / "ota_5t.spice").read_text(), macro_config=macro, verbosity=0)
    pins = {p["name"]: p for p in result["context"].macro_interface["pins"]}
    assert pins["inp"]["edge"] == "N"


class _Context(SimpleNamespace):
    def is_power_or_ground(self, net):
        return net == "vdd"


def _run(outcomes, **settings):
    """Route with a stand-in router; ``outcomes`` is (length a, length b, failed) per mode."""
    ctx = _Context(
        metrics={"symmetry_plan": {"net_pairs": [("a", "b"), ("vdd", "a")]}},
        nets={"a", "b", "vdd"},
        routed_nets={},
        segments=[],
    )

    class Router:
        def __init__(self, ctx, cfg):
            self.mode = (bool(cfg.auto_mirror), cfg.swap_pair_seed)

        def run(self):
            *lengths, failed = outcomes[self.mode]
            wires = [SimpleNamespace(length=lambda v=v: v) for v in lengths]
            ctx.segments = wires
            ctx.routed_nets = {
                net: SimpleNamespace(plans=[SimpleNamespace(wire_length=w.length, vias=[])])
                for net, w in zip("ab", wires)
            }
            return {"failed": failed, "mode": self.mode}

    cfg = SimpleNamespace(
        **{"balance_pairs": True, "auto_mirror": None, "swap_pair_seed": False, "diff_pairs": [], **settings}
    )
    return ctx, pair_routing.route(ctx, cfg, Router)


PLAIN, MIRROR, SWAPPED = (False, False), (True, False), (True, True)


@pytest.mark.parametrize(
    "mirror, swapped, chosen",
    [
        ((30, 30, []), (25, 35, []), MIRROR),
        ((25, 35, []), (30, 30, []), SWAPPED),
        ((20, 40, []), (20, 40, []), PLAIN),  # worse balance
        ((30, 30, ["c"]), (30, 30, ["c"]), PLAIN),  # would lose a net
        ((60, 60, []), (60, 60, []), PLAIN),  # balanced only by adding wire
    ],
)
def test_best_balanced_complete_route_is_kept(mirror, swapped, chosen):
    ctx, result = _run({PLAIN: (25, 33, []), MIRROR: mirror, SWAPPED: swapped})
    assert result["mode"] == chosen
    expected = {PLAIN: (25, 33), MIRROR: mirror[:2], SWAPPED: swapped[:2]}[chosen]
    assert [s.length() for s in ctx.segments] == list(expected)
    assert ctx.metrics["pair_routing"]["pairs"] == [
        {"nets": ["a", "b"], "length_um": [*map(float, expected)]}
    ]


def test_explicit_settings_route_once():
    ctx, result = _run({MIRROR: (20, 40, [])}, auto_mirror=True)
    assert result["mode"] == MIRROR and "pair_routing" not in ctx.metrics
    ctx, result = _run({PLAIN: (20, 40, [])}, balance_pairs=False)
    assert result["mode"] == PLAIN and "pair_routing" not in ctx.metrics
