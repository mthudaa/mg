"""The ``wrap`` placement hint and hint-key validation (placement_engine)."""
from types import SimpleNamespace as NS

import pytest

from mg.placement_engine import PlacementConfig, _plan_with_hints


def _mos(kind, d, g, s):
    return NS(kind=kind, model=f"{kind}_03v3", width=2.0, length=1.0, fingers=1, multipliers=1,
              terminals={"drain": d, "gate": g, "source": s, "bulk": s})


def _fixture():
    devices = {"XP": _mos("pmos", "o", "i", "vdd")}
    for k in range(1, 5):
        devices[f"XN{k}"] = _mos("nmos", f"o{k}", "i", "vss")
    nets = {}
    for name, dev in devices.items():
        for term, net in dev.terminals.items():
            nets.setdefault(net, NS(terminals=[])).terminals.append((name, term))
    ctx = NS(devices=devices, nets=nets, matching_groups={}, metrics={},
             net_weight=lambda _n: 1.0)
    sizes = {n: (6.0, 4.0) for n in devices}
    return ctx, sizes


def _plan(hints):
    ctx, sizes = _fixture()
    cfg = PlacementConfig(verbosity=0, hints=hints)
    return _plan_with_hints(ctx, sizes, cfg), sizes, cfg


ORDER = {"2": ["XN1", "XN2", "XN3", "XN4"]}


def _overlaps(pl, sizes):
    names = list(pl)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            pa, pb = pl[a], pl[b]
            if (pa.x < pb.x + sizes[b][0] and pb.x < pa.x + sizes[a][0]
                    and pa.y < pb.y + sizes[b][1] and pb.y < pa.y + sizes[a][1]):
                return True
    return False


def test_wrap_splits_a_row_into_stacked_sub_rows_without_overlap():
    pl, sizes, cfg = _plan({"order": ORDER, "wrap": {"2": 2}})
    ys = {n: pl[n].y for n in ORDER["2"]}
    assert ys["XN1"] == ys["XN2"] and ys["XN3"] == ys["XN4"]
    top, bottom = ys["XN1"], ys["XN3"]
    assert top - bottom >= sizes["XN1"][1] + cfg.channel_y - 1e-9     # first sub-row on top
    assert pl["XN1"].x < pl["XN2"].x and pl["XN3"].x < pl["XN4"].x    # order kept
    assert pl["XP"].y > top                                           # PMOS row stays above
    assert not _overlaps(pl, sizes)


def test_wrap_keeps_the_integer_role_row():
    pl, _, _ = _plan({"order": ORDER, "wrap": {"2": 2}})
    plain, _, _ = _plan({"order": ORDER})
    assert {n: p.row for n, p in pl.items()} == {n: p.row for n, p in plain.items()}


def test_wrap_of_one_equals_no_wrap():
    one, _, _ = _plan({"order": ORDER, "wrap": {"2": 1}})
    none, _, _ = _plan({"order": ORDER})
    assert one == none


def test_wrap_accepts_string_or_int_keys():
    a, _, _ = _plan({"order": ORDER, "wrap": {2: 2}})
    b, _, _ = _plan({"order": ORDER, "wrap": {"2": 2}})
    assert a == b


def test_unknown_hint_key_raises_naming_key_and_allowed_keys():
    with pytest.raises(ValueError) as e:
        _plan({"rows": {}, "warp": {"2": 2}})
    assert "warp" in str(e.value) and "wrap" in str(e.value) and "order" in str(e.value)


@pytest.mark.parametrize("wrap", [{"2": 0}, {"2": -1}, {"2": 1.5}, {"2": "2"}, {"x": 2},
                                  {"2": True}, [2]])
def test_bad_wrap_value_raises(wrap):
    with pytest.raises(ValueError):
        _plan({"order": ORDER, "wrap": wrap})
