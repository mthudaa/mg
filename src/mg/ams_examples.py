"""Typed GF180 compositions shared by CLI examples and their electrical benches."""

import math


def hybrid_composition(cfg):
    """Apply the same power-grid policy to the physical and electrical examples."""
    from copy import deepcopy

    cfg = deepcopy(cfg)
    cfg["pdn"] = dict(hspacing=4.4, hwidth=1.6)
    for child in cfg["children"]:
        if "placement" in child:
            child["placement"]["align_power"] = True
    return cfg


def port(name, direction, kind="digital", width=1):
    return dict(name=name, direction=direction, kind=kind, width=width)


def serdes8(manifest):
    width, height = _macro_size(manifest)
    receiver_x = max(215, math.ceil(75 + width + 60))
    common = [port("clk", "input"), port("rst_n", "input")]
    ports = common + [
        port("vdd", "inout", "power"),
        port("vss", "inout", "ground"),
        port("din", "input", width=8),
        port("dout", "output", width=8),
        port("ready", "output"),
        port("valid", "output"),
    ]
    nets = [port("tx", "inout"), port("link", "inout", "analog"), port("rx", "inout")]
    children = []
    for sender in (True, False):
        pins = common + [
            port("data", "input" if sender else "output", width=8),
            port("tx", "output") if sender else port("rx", "input"),
            port("ready" if sender else "valid", "output"),
        ]
        connections = {p["name"]: p["name"] for p in pins}
        connections["data"] = "din" if sender else "dout"
        children.append(
            dict(
                instance="u_ser" if sender else "u_des",
                connections=connections,
                rtl=dict(
                    module="serializer8" if sender else "deserializer8",
                    sources=["projects/ams8/rtl/serdes.sv"],
                    ports=pins,
                ),
            )
        )
    for driver in (True, False):
        children.append(
            dict(
                instance="u_driver" if driver else "u_receiver",
                manifest=manifest,
                connections={
                    "vdd": "vdd",
                    "vss": "vss",
                    "in": "tx" if driver else "link",
                    "out": "link" if driver else "rx",
                },
                pin_kinds={"in": "digital" if driver else "analog", "out": "analog" if driver else "digital"},
                placement=dict(location=[75 if driver else receiver_x, 120], orientation="N"),
            )
        )
    return dict(
        schema="mg.composition/1",
        pdk="gf180mcuD",
        name="serdes8",
        std_cell_library="gf180mcu_fd_sc_mcu7t5v0",
        clock=dict(port="clk", period_ns=100),
        die_area=[0, 0, max(360, math.ceil(receiver_x + width + 75)), max(360, math.ceil(120 + height + 75))],
        macro_power_bridges=True,
        ports=ports,
        nets=nets,
        children=children,
    )


def dac8(manifest):
    width, height = _macro_size(manifest)
    digital = [port(n, "input") for n in ["clk", "rst_n", "load"]] + [port("data", "input", width=8)]
    ports = digital + [
        port("vdd", "inout", "power"),
        port("vss", "inout", "ground"),
        port("out", "output", "analog"),
    ]
    pins = digital + [port("code", "output", width=8)]
    signals = {f"d{i}": f"code[{i}]" for i in range(8)}
    children = [
        dict(
            instance="u_code",
            rtl=dict(module="dac8", sources=["projects/ams8/rtl/converters.sv"], ports=pins),
            connections={p["name"]: p["name"] for p in pins},
        ),
        dict(
            instance="u_ladder",
            manifest=manifest,
            connections=dict(signals, vdd="vdd", vss="vss", out="out"),
            pin_kinds=dict({n: "digital" for n in signals}, out="analog"),
            placement=dict(location=[90, 100], orientation="N"),
        ),
    ]
    return dict(
        schema="mg.composition/1",
        pdk="gf180mcuD",
        name="dac8_top",
        std_cell_library="gf180mcu_fd_sc_mcu7t5v0",
        clock=dict(port="clk", period_ns=1000),
        die_area=[0, 0, max(500, math.ceil(width + 180)), max(450, math.ceil(height + 200))],
        macro_power_bridges=True,
        ports=ports,
        nets=[port("code", "inout", width=8)],
        children=children,
    )


def _macro_size(manifest):
    """Read the verified physical outline. Symbolic example names have no outline."""
    import json
    from pathlib import Path
    from mg.config import repo_root
    from mg.output_paths import _artifact_path

    # Templates may refer to a bare leaf name before packaging. Resolve
    # paths inside the artifact roots even when a placeholder is allowed.
    name = Path(manifest)
    symbolic = len(name.parts) == 1 and (not name.suffix or name.name.endswith(".views.json"))
    path = _artifact_path(manifest, repository=repo_root(), must_exist=not symbolic)
    if symbolic and not path.exists():
        return 0, 0
    x0, y0, x1, y1 = json.loads(path.read_text())["interface"]["bounds"]
    size = (x1 - x0, y1 - y0)
    if not all(math.isfinite(v) and v > 0 for v in size):
        raise ValueError("invalid macro outline")
    return size


def pll(pump, oscillator):
    pw, ph = _macro_size(pump)
    vw, vh = _macro_size(oscillator)
    # Preserve the original outline and grid origins where possible. Reserve
    # a 60 µm channel and the original top/right power-routing margins.
    vco_x = max(260, math.ceil(70 + pw + 60))
    width = max(450, math.ceil(vco_x + vw + 88))
    height = max(350, math.ceil(95 + max(ph, vh) + 88))
    pins = [port("ref_clk", "input"), port("rst_n", "input"), port("divisor", "input", width=5)]
    ios = pins + [port("vdd", "inout", "power"), port("vss", "inout", "ground"), port("vco", "output")]
    rtl = pins + [port("vco", "input"), port("upb", "output"), port("down", "output")]
    nets = [port("ctrl", "inout", "analog"), port("upb", "inout"), port("down", "inout")]
    children = [
        dict(
            instance="u_pll",
            rtl=dict(module="pll_control", sources=["projects/ams8/rtl/pll.sv"], ports=rtl),
            connections={p["name"]: p["name"] for p in rtl},
        ),
        dict(
            instance="u_pump",
            manifest=pump,
            connections=dict(vdd="vdd", vss="vss", upb="upb", down="down", ctrl="ctrl"),
            pin_kinds=dict(upb="digital", down="digital", ctrl="analog"),
            placement=dict(location=[70, 95], orientation="N"),
        ),
        dict(
            instance="u_vco",
            manifest=oscillator,
            connections=dict(vdd="vdd", vss="vss", ctrl="ctrl", out="vco"),
            pin_kinds=dict(ctrl="analog", out="digital"),
            placement=dict(location=[vco_x, 95], orientation="N"),
        ),
    ]
    return dict(
        schema="mg.composition/1",
        pdk="gf180mcuD",
        name="pll_top",
        std_cell_library="gf180mcu_fd_sc_mcu7t5v0",
        clock=dict(port="ref_clk", period_ns=1000),
        die_area=[0, 0, width, height],
        macro_power_bridges=True,
        ports=ios,
        nets=nets,
        children=children,
    )


def sar8(sample_hold, cdac, comparator):
    sw, sh = _macro_size(sample_hold)
    dw, dh = _macro_size(cdac)
    cw, ch = _macro_size(comparator)
    # Keep a channel between capacitor and sample blocks. Place the
    # comparator to the right of both even after a change to unit sizing.
    sample_y = max(285, math.ceil(80 + dh + 36))
    cmp_x = max(480, math.ceil(max(120 + sw, 80 + dw) + 60))
    width = max(700, math.ceil(cmp_x + cw + 80))
    height = max(550, math.ceil(max(sample_y + sh, 220 + ch) + 80))
    digital = [port(n, "input") for n in ("clk", "rst_n", "start")]
    digital += [port("result", "output", width=8), port("done", "output"), port("busy", "output")]
    ports = digital + [
        port("vdd", "inout", "power"),
        port("vss", "inout", "ground"),
        port("vin", "input", "analog"),
        port("vcm", "input", "analog"),
        port("cmp_lt", "output"),
    ]
    control = ["sample", "sampleb", "evaluate"]
    rtl = digital + [port("cmp_ge", "input"), port("code", "output", width=8)]
    rtl += [port(n, "output") for n in control]
    nets = [port(n, "inout") for n in control + ["cmp_ge"]]
    nets += [port("code", "inout", width=8), port("top", "inout", "analog")]

    def leaf(name, manifest, xy, analog, **connections):
        return dict(
            instance=name,
            manifest=manifest,
            connections=dict(connections, vdd="vdd", vss="vss"),
            pin_kinds={k: "analog" if k in analog else "digital" for k in connections},
            placement=dict(location=xy, orientation="N"),
        )

    children = [
        dict(
            instance="u_sar",
            rtl=dict(
                module="sar_control",
                sources=["projects/ams8/rtl/converters.sv", "projects/ams8/rtl/sar_control.sv"],
                ports=rtl,
            ),
            connections={p["name"]: p["name"] for p in rtl},
        ),
        leaf(
            "u_sample",
            sample_hold,
            [120, sample_y],
            {"vin", "held"},
            vin="vin",
            held="top",
            sample="sample",
            sampleb="sampleb",
        ),
        leaf(
            "u_cdac",
            cdac,
            [80, 80],
            {"vcm", "top"},
            reset="sample",
            resetb="sampleb",
            vcm="vcm",
            top="top",
            **{f"d{i}": f"code[{i}]" for i in range(8)},
        ),
        leaf(
            "u_cmp",
            comparator,
            [cmp_x, 220],
            {"inp", "inn"},
            clk="evaluate",
            inp="vcm",
            inn="top",
            outp="cmp_lt",
            outn="cmp_ge",
        ),
    ]
    return dict(
        schema="mg.composition/1",
        pdk="gf180mcuD",
        name="sar8_top",
        std_cell_library="gf180mcu_fd_sc_mcu7t5v0",
        clock=dict(port="clk", period_ns=1000),
        die_area=[0, 0, width, height],
        macro_power_bridges=True,
        ports=ports,
        nets=nets,
        children=children,
    )
