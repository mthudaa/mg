"""Physical invariants for matched rows and adaptive finger access."""
from types import SimpleNamespace

import klayout.db as db
import pytest

from mg.glayout_devices import geometry, mapped_pdk
from mg.matching.layout import matched_row
from mg.pdk_profile import resolve
from mg.pipeline import _choose_bridge_phase


@pytest.mark.parametrize("process", ["gf180mcuD", "sky130A"])
@pytest.mark.parametrize("kind", ["nmos", "pmos"])
@pytest.mark.parametrize("length", [0.5, 1.0])
def test_contacts_move_as_a_pair_or_not_at_all(process, kind, length):
    pdk = mapped_pdk(resolve(process))
    row = matched_row(pdk, kind, "ABBA", width=2, length=length, dummies=True)
    layout, top = geometry(row, "aligned")
    assert layout.dbu == pytest.approx(0.001)

    def region(layer):
        return db.Region(top.begin_shapes_rec(layout.layer(*pdk.get_glayer(layer)))).merged()

    cuts = region("mcon").interacting(region("poly"))
    buses = {round(row.ports[f"{name}_gate_W"].center[1] * 1000) for name in "AB"}
    assert len(buses) == 2
    if length == 0.5:
        assert not row.info.get("aligned_gate_contacts")
        assert sum(c.bbox().center().y in buses for c in cuts.each()) == 4
    else:
        assert row.info["aligned_gate_contacts"] == 8
        middle = round(sum(buses) / 10) * 5
        aligned = [c.bbox() for c in cuts.each() if c.bbox().center().y == middle]
        assert len(aligned) == 8
        metal = region("met1")
        for cut in aligned:
            assert (db.Region(cut) - metal).is_empty()
        assert not any(c.bbox().center().y in buses for c in cuts.each())


def test_no_exchange_of_lost_access_between_devices():
    def run(complete, partial, blocked):
        sites = dict(bridged=list(complete), partial=list(partial), blocked=list(blocked))
        return dict(context=SimpleNamespace(metrics=dict(finger_bridges=sites)),
                    verification=dict(clean=True), metrics=dict(wire_length=100, via_count=20))

    baseline = run("A", "BC", "D")
    assert _choose_bridge_phase(baseline, run("AB", "C", "D"))
    assert not _choose_bridge_phase(baseline, run("BC", "AD", ""))
    assert not _choose_bridge_phase(baseline, run("AD", "C", "B"))
    assert not _choose_bridge_phase(baseline, run("A", "BC", "D"))
