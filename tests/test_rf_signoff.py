from types import SimpleNamespace

import klayout.db as db
import pytest

from mg.hybrid import options
from mg.outline import constrained_size, outline_cost
from mg.rf_signoff import _same_masks, check_rc_graph


@pytest.mark.parametrize("w,h", [(100, 200), (200, 100), (9, 60001), (300019, 500), (1570, 1570)])
def test_grid_outline(w, h):
    width, height = constrained_size(w, h)
    assert width >= w and height >= h
    assert (width, height) == (w, h)
    assert constrained_size(width, height) == (width, height)
    assert outline_cost((w, h)) == (width * height, width * height - w * h)


@pytest.mark.parametrize("ratio", [-1, 0, float("nan"), True])
def test_invalid_aspect_target(ratio):
    with pytest.raises(ValueError, match="target_aspect_ratio"):
        options({"routing_style": "hybrid", "target_aspect_ratio": ratio}, [])


def test_leaf_mismatch_with_intact_terminal_continuity():
    layout = db.Layout()
    a, b = (layout.create_cell(k) for k in ("master", "copy"))
    for cell in (a, b):
        cell.shapes(layout.layer(81, 0)).insert(db.Box(0, 0, 4000, 6000))
    _same_masks(a, b)
    b.shapes(layout.layer(81, 0)).insert(db.Box(4000, 0, 4010, 6000))
    with pytest.raises(ValueError, match="geometry"):
        _same_masks(a, b)


def test_parent_rc_does_not_collapse_windings():
    calls = [("X1", SimpleNamespace(cell="coil"), ["A", "B"])]
    valid = "X1 x y coil\nR1 A x 0.5\nR2 B y 1\nC1 x y 1f"
    check_rc_graph(valid, calls, ["A", "B"])
    for broken in (valid + "\nR3 x y 2", valid.replace("x y coil", "y x coil"),
                   valid.replace("B y", "B z"), valid + "\nR4 z w 2"):
        with pytest.raises(ValueError):
            check_rc_graph(broken, calls, ["A", "B"])


def test_pex_header_continuation_keeps_terminal_order():
    from mg.rf_signoff import _headers

    assert _headers(".subckt core P N\n+ A B\r\n  + C\n.ends") == [
        [".subckt", "core", "P", "N", "A", "B", "C"]
    ]


def test_gf_clamp_model_section_only_for_diodes():
    from mg.analysis import Testbench
    from mg.pdk_profile import resolve

    profile = resolve("gf180mcuD")
    circuit = ".subckt protect A K\nD1 A K diode_nd2ps_03v3 area=9p pj=12u\n.ends protect"
    tb = Testbench(circuit, cell="protect", pdk=profile.name)
    assert "diode" in tb.device_kinds()
    assert profile.lib_sections(tb.device_kinds(), "ss") == ["ss", "diode_ss"]
    assert profile.lib_sections(["nmos"]) == ["typical"]
