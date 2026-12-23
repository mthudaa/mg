"""Opt-in native BJT LVS polarity checks; scheduled separately from pure tests.

MG_BJT_PHYSICAL=1 .venv/bin/python -m pytest -q tests/test_bjt_lvs_physical.py
No implicit EDA execution during ordinary collection. Both the canonical and
deliberately swapped C/E schematic must be checked against the same geometry.
"""
import hashlib
import os

import pytest

from mg import pdk_profile


MODELS = tuple(pdk_profile.load("gf180mcuD").models("bjt", layout_only=True))


@pytest.mark.skipif(os.environ.get("MG_BJT_PHYSICAL") != "1", reason="EDA scheduled by main only")
@pytest.mark.parametrize("model", MODELS)
def test_native_bjt_lvs_detects_collector_emitter_swap(tmp_path, model):
    from mg.checks import run_lvs
    from mg.fixed_cells import build_fixed_device
    from mg.utils import write_gds_foundry
    from glayout import gf180
    import gdsfactory as gf

    gf180.activate()
    profile = pdk_profile.load("gf180mcuD")
    native = build_fixed_device(profile, model)
    name = "bjt_" + hashlib.sha256((model + str(tmp_path)).encode()).hexdigest()[:12]
    top = gf.Component(name)
    top << native
    # PNP collector is substrate; NPN collector is a separate circuit net.
    nets = {"c": "vss" if model.startswith("pnp_") else "collector",
            "b": "base", "e": "emitter", "s": "vss"}
    for terminal in profile.device(model).terminals:
        x, y = native.ports[terminal + "_N"].center
        top.add_polygon([(x-.19,y-.19),(x+.19,y-.19),(x+.19,y+.19),(x-.19,y+.19)],
                        layer=gf180.get_glayer("met2_pin"))
        top.add_label(nets[terminal], position=(x,y), layer=gf180.get_glayer("met2_label"))
    gds = tmp_path / (name + ".gds")
    # Match the checked pipeline's flat extraction boundary. The foundry
    # primitive is retained, while labels name the same physical conductors.
    flat = top.flatten()
    flat._cell.name = name
    write_gds_foundry(flat, str(gds))
    terminals = [nets[t] for t in profile.device(model).terminals]
    ports = list(dict.fromkeys(terminals))

    def schematic(swapped=False, params="par=1 dtemp=0"):
        pins = list(terminals)
        if swapped:
            pins[0], pins[2] = pins[2], pins[0]
        return (f".subckt {name} {' '.join(ports)}\n"
                f"XQ1 {' '.join(pins)} {model} {params}\n.ends\n")

    with profile.env():
        good = run_lvs(gds, cell_name=name, netlist_content=schematic(False),
                       workdir=tmp_path / "canonical")
        assert good["match"], good
        implicit = run_lvs(gds, cell_name=name, netlist_content=schematic(params=""),
                           workdir=tmp_path / "implicit")
        assert implicit["match"], implicit
        bad = run_lvs(gds, cell_name=name, netlist_content=schematic(True),
                      workdir=tmp_path / "swapped")
        # m is the device count. par only scales the mismatch sigma in the
        # models, so the PDK setup leaves it out of the comparison.
        scaled = run_lvs(gds, cell_name=name, netlist_content=schematic(params="m=2 dtemp=0"),
                         workdir=tmp_path / "scaled")
    assert not bad["match"] and bad["status"] == "FAIL", bad
    assert not scaled["match"] and scaled["status"] == "FAIL", scaled
