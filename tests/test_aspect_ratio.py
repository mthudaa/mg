"""Floorplan aspect-ratio window (width/height unrestricted by default)."""
import pytest

from mg.placement_opt.search import SearchConfig, eligible, aspect_ok
from mg.placement_opt.runtime import plan_aspect_ok
from mg.placement_opt.planning import build_model


def cand(index, area, ar):
    return {'index': index, 'valid': True, 'area_um2': area, 'resistance_ohm': 1., 'capacitance_f': 1.,
            'aspect_ratio': ar, 'gates': {}}


def test_defaults_and_validation():
    cfg = SearchConfig(objective='area')
    assert (cfg.aspect_ratio_min, cfg.aspect_ratio_max) == (None, None)
    assert eligible(cand(1, 90., 25.), cand(0, 100., 1.), cfg)
    for bad in ({'aspect_ratio_min': 0}, {'aspect_ratio_min': 1.2, 'aspect_ratio_max': 0.9},
                {'aspect_ratio_max': float('inf')}, {'aspect_ratio_min': True}):
        with pytest.raises(ValueError):
            SearchConfig(objective='area', **bad)


@pytest.mark.parametrize('ar,ok', [(0.49, False), (0.5, True), (1.0, True), (2.0, True), (2.01, False)])
def test_candidate_window(ar, ok):
    cfg = SearchConfig(objective='area')
    cfg = SearchConfig(objective='area', aspect_ratio_min=0.5, aspect_ratio_max=2.0)
    base = cand(0, 100., 3.0)          # baseline outside the window is exempt
    assert aspect_ok(base, base, cfg)
    assert eligible(cand(1, 90., ar), base, cfg) is ok


def test_custom_window():
    cfg = SearchConfig(objective='area', aspect_ratio_min=0.8, aspect_ratio_max=1.25)
    base = cand(0, 100., 1.)
    assert not eligible(cand(1, 90., 1.5), base, cfg)
    assert eligible(cand(1, 90., 1.2), base, cfg)


def test_pre_route_filter_on_slot_box():
    p = {'A': dict(x=0., y=0., orientation='R0', row=0, instance='A'),
         'B': dict(x=2., y=0., orientation='R0', row=0, instance='B')}
    m = build_model(p, {'A': (2., 2.), 'B': (2., 2.)}, roles={'A': 'nmos', 'B': 'nmos'}, objective='area')
    cfg = SearchConfig(objective='area')
    wide = {'A': dict(p['A']), 'B': dict(p['B'], x=8.)}       # 10 x 2 -> 5.0
    square = {'A': dict(p['A']), 'B': dict(p['B'], x=0., y=2.)}  # 2 x 4 -> 0.5
    assert plan_aspect_ok(m, wide, cfg)
    cfg = SearchConfig(objective='area', aspect_ratio_max=2.)
    assert not plan_aspect_ok(m, wide, cfg)
    assert plan_aspect_ok(m, square, cfg)
