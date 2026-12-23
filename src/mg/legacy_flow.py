"""First-generation shape-router flow, kept for ``legacy=True`` and archived designs.

Known limit: it cannot label top-level pins correctly, so LVS pin matching
fails on the reference blocks. New work uses :mod:`mg.pipeline`.
"""

import os
from glayout import gf180, sky130
from glayout import rename_ports_by_orientation
from glayout.util.snap_to_grid import component_snap_to_grid
from glayout.util.comp_utils import align_comp_to_port
from gdsfactory.components import rectangle

from mg.spice_parser import parse_netlist_with_pdk
from mg.placement import placement, petakan_koneksi_net, buat_daftar_koneksi, _get_first_port
from mg.routing import auto_router, set_pdk
from mg.power import add_power_strips
from mg.checks import run_drc, run_lvs, run_pex
from mg.utils import write_gds_foundry


def spice_to_gds(netlist_input, mode="analog", add_labels=True, run_checks=False, gds_path=None):
    if not netlist_input or not isinstance(netlist_input, str):
        raise ValueError(
            f"netlist_input must be a non-empty string, got {type(netlist_input).__name__}: {netlist_input!r}"
        )
    if ".subckt" not in netlist_input.lower():
        raise ValueError("netlist_input has no .subckt definition — cannot generate layout")
    config = parse_netlist_with_pdk(netlist_input, mode=mode)
    if not config.get("components"):
        raise ValueError("Parsed netlist has 0 components — check SPICE syntax")

    PDK = config["metadata"]["pdk"]
    print(f"[PIPELINE] PDK: {PDK}")
    if PDK == "gf180":
        pdk = gf180
    elif PDK == "sky130":
        pdk = sky130
    else:
        raise ValueError(f"Unknown PDK: {PDK}")
    pdk.activate()

    set_pdk(pdk)

    top_level, port_map = placement(config, pdk)

    for dev_name in port_map:
        if "body" in port_map[dev_name]:
            for arah in ["N", "S", "E", "W"]:
                if port_map[dev_name]["body"][arah].get("layer", 0) == 0:
                    src = port_map[dev_name].get("source", {}).get(arah, {})
                    if src.get("layer", 0) != 0:
                        port_map[dev_name]["body"][arah] = dict(src)

    top_level, vdd_strip_ports, vss_strip_ports = add_power_strips(top_level, pdk, strip_width=1.0)
    if not vdd_strip_ports:
        print("[WARN] No VDD strip ports created — routing may be incomplete")
    else:
        vport = vdd_strip_ports[0]
        port_map["VDD_STRIP"] = {"power": {}}
        for arah in ["N", "S", "E", "W"]:
            port_map["VDD_STRIP"]["power"][arah] = {"param": vport, "layer": 5}
        print(f"[POWER] VDD strip registered in port_map (port: {vport.name})")
    if not vss_strip_ports:
        print("[WARN] No VSS strip ports created — routing may be incomplete")
    else:
        vport = vss_strip_ports[0]
        port_map["VSS_STRIP"] = {"power": {}}
        for arah in ["N", "S", "E", "W"]:
            port_map["VSS_STRIP"]["power"][arah] = {"param": vport, "layer": 5}
        print(f"[POWER] VSS strip registered in port_map (port: {vport.name})")

    peta_koneksi = petakan_koneksi_net(config)
    vdd_key = next((k for k in peta_koneksi if k.upper() == "VDD"), "VDD")
    vss_key = next((k for k in peta_koneksi if k.upper() in ("VSS", "GND")), "VSS")
    if "VDD_STRIP" in port_map:
        peta_koneksi.setdefault(vdd_key, []).append({"device": "VDD_STRIP", "terminal": "power"})
        print(f"[POWER] VDD net '{vdd_key}': {len(peta_koneksi[vdd_key])} connections")
    if "VSS_STRIP" in port_map:
        peta_koneksi.setdefault(vss_key, []).append({"device": "VSS_STRIP", "terminal": "power"})
        print(f"[POWER] VSS net '{vss_key}': {len(peta_koneksi[vss_key])} connections")
    daftar_koneksi_final = buat_daftar_koneksi(peta_koneksi, port_map)
    power_nets = [(n, len(pins)) for n, pins in daftar_koneksi_final if n.upper() in ("VDD", "VSS")]
    print(f"[POWER] Nets in routing: {power_nets}")

    top_level = auto_router(top_level, daftar_koneksi_final)

    if add_labels:
        for comp in config["components"]:
            if comp["type"] == "device":
                dev_name = comp["name"]
                model = comp.get("model", "").lower()
                prefix = "P_" if "p" in model[:2] else "N_"
                for ref in top_level.references:
                    if hasattr(ref, 'name') and ref.name == dev_name:
                        if hasattr(ref, 'get_ports_list'):
                            try:
                                top_level.add_ports(ref.get_ports_list(), prefix=prefix)
                            except Exception:
                                pass
                        break

        top_level = component_snap_to_grid(rename_ports_by_orientation(top_level))

        net_to_best_port = {}
        for net_key in peta_koneksi:
            for koneksi in peta_koneksi[net_key]:
                dev_name = koneksi['device']
                terminal = koneksi['terminal']
                if terminal == "body":
                    if net_key.upper() not in ("VDD", "VPWR", "VSS", "VGND", "GND"):
                        continue
                result = _get_first_port(port_map, dev_name, terminal)
                if result is not None:
                    net_to_best_port[net_key.upper()] = result[0]
                    break

        psize = (0.5, 0.5)
        move_info = []
        subcircuit_ports = config["components"][0].get("port", [])

        for port_name in subcircuit_ports:
            net_key = port_name.upper()
            target_port = (
                net_to_best_port.get(net_key)
                or net_to_best_port.get(port_name.lower())
                or net_to_best_port.get(port_name)
            )

            if target_port is not None:
                try:
                    name = port_name
                    draw_layer = pdk.get_glayer("met2")
                    draw_rect = rectangle(layer=draw_layer, size=psize, centered=True).copy()
                    pin_rect = rectangle(layer=pdk.get_glayer("met2_pin"), size=psize, centered=True).copy()
                    pin_rect.add_label(text=name, layer=pdk.get_glayer("met2_label"))
                    move_info.append((draw_rect, target_port, None))
                    move_info.append((pin_rect, target_port, None))
                except Exception:
                    pass

        for comp, prt, alignment in move_info:
            try:
                alignment = ('c', 'b') if alignment is None else alignment
                compref = align_comp_to_port(comp, prt, alignment=alignment)
                top_level.add(compref)
            except Exception:
                pass

        print(f"[PIPELINE] {len(move_info)} pin labels added")

    top_level = top_level.flatten()
    top_level = component_snap_to_grid(top_level)

    top_level._cell.name = config["components"][0]["subcir"]
    print(f"[PIPELINE] Done: {top_level.name}")

    if run_checks:
        _run_post_processing(top_level, gds_path, netlist_input, PDK)

    return top_level


def _run_post_processing(top_level, gds_path, netlist_input, pdk_name):
    cell_name = top_level.name.split("$")[0]

    workdir = os.path.dirname(os.path.abspath(gds_path)) if gds_path else os.getcwd()
    gds_path = os.path.join(workdir, f"{cell_name}.gds")
    write_gds_foundry(top_level, gds_path)
    print(f"[CHECKS] GDS written to {gds_path}")

    if pdk_name == "gf180":
        os.environ.setdefault("PDK", "gf180mcuD")
        os.environ.setdefault("STD_CELL_LIBRARY", "gf180mcu_fd_sc_mcu7t5v0")
    elif pdk_name == "sky130":
        os.environ.setdefault("PDK", "sky130A")
        os.environ.setdefault("STD_CELL_LIBRARY", "sky130_fd_sc_hd")

    os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
    os.environ.setdefault("PDKPATH", f"{os.environ['PDK_ROOT']}/{os.environ['PDK']}")

    print("=" * 60)
    print("[CHECKS] Running DRC...")
    print("=" * 60)
    try:
        drc_result = run_drc(gds_path, cell_name=cell_name, engine="magic", workdir=workdir)
        print(drc_result["log"][-2000:] if len(drc_result["log"]) > 2000 else drc_result["log"])
        if drc_result["clean"]:
            print("[CHECKS] DRC: CLEAN")
        else:
            print(f"[CHECKS] DRC: ERRORS FOUND (report: {drc_result['report_path']})")
    except Exception as e:
        print(f"[CHECKS] DRC skipped: {e}")

    if netlist_input:
        print("=" * 60)
        print("[CHECKS] Running LVS...")
        print("=" * 60)
        netlist_path = os.path.join(workdir, f"{cell_name}.spice")
        with open(netlist_path, "w") as f:
            f.write(netlist_input)
        try:
            lvs_result = run_lvs(gds_path, netlist_path, cell_name=cell_name, workdir=workdir)
            print(lvs_result["log"][-2000:] if len(lvs_result["log"]) > 2000 else lvs_result["log"])
            if lvs_result["match"]:
                print("[CHECKS] LVS: MATCH")
            else:
                print(f"[CHECKS] LVS: MISMATCH (report: {lvs_result['report_path']})")
        except Exception as e:
            print(f"[CHECKS] LVS skipped: {e}")

    print("=" * 60)
    print("[CHECKS] Running PEX...")
    print("=" * 60)
    try:
        pex_result = run_pex(gds_path, cell_name=cell_name, mode=2, workdir=workdir)
        print(pex_result["log"][-2000:] if len(pex_result["log"]) > 2000 else pex_result["log"])
        if pex_result["pex_path"]:
            print(f"[CHECKS] PEX done: {pex_result['pex_path']} ({pex_result['mode']})")
        else:
            print("[CHECKS] PEX: no output produced")
    except Exception as e:
        print(f"[CHECKS] PEX skipped: {e}")


def spice_to_gds_with_checks_legacy(netlist_input, gds_path=None, mode="analog", add_labels=True):
    """Full flow: SPICE → GDS + DRC + LVS + PEX.

    All output files are placed in a directory named after the cell
    (e.g. ``ota_5t/``).

    Args:
        netlist_input: SPICE subcircuit netlist string.
        gds_path: Output GDS path (default: ``<cell_name>/<cell_name>.gds``).
        mode: Layout mode (default "analog").
        add_labels: Add pin labels (default True).

    Returns:
        dict: {
            "outdir": str,       output directory path
            "gds_path": str,     GDS file path
            "svg_path": str,     SVG preview path
            "cell_name": str,
            "drc": dict from run_drc(),
            "lvs": dict from run_lvs(),
            "pex": dict from run_pex(),
            "all_pass": bool   (True if DRC+LVS+PEX all pass)
        }
    """
    import re

    cell = re.search(r'\.subckt\s+(\S+)', netlist_input)
    cell_name = cell.group(1) if cell else "top"

    from mg.output_paths import new_run_directory

    outdir = (
        os.path.dirname(os.path.abspath(gds_path))
        if gds_path
        else str(new_run_directory("layouts", cell_name))
    )
    os.makedirs(outdir, exist_ok=True)

    gds_path = gds_path or os.path.join(outdir, f"{cell_name}.gds")
    svg_path = os.path.join(outdir, f"{cell_name}.svg")

    # 1. Generate layout
    result = spice_to_gds(netlist_input, mode=mode, add_labels=add_labels)
    write_gds_foundry(result, gds_path)

    # SVG preview
    try:
        import gdstk

        lib = gdstk.read_gds(gds_path)
        lib.top_level()[0].write_svg(svg_path)
        bb = lib.top_level()[0].bounding_box()
        print(f"  Size: {bb[1][0] - bb[0][0]:.0f} x {bb[1][1] - bb[0][1]:.0f} um")
    except Exception:
        svg_path = None
    print(f"[PIPELINE] Output: {outdir}/")

    # 2. DRC
    print("=" * 60)
    print("[CHECKS] DRC...")
    print("=" * 60)
    try:
        drc = run_drc(gds_path, cell_name=cell_name, workdir=outdir)
    except Exception as e:
        drc = {"clean": False, "summary": f"DRC ERROR: {e}"}
    print(f"  {drc.get('summary', '?')}")

    # 3. LVS
    print("=" * 60)
    print("[CHECKS] LVS...")
    print("=" * 60)
    try:
        lvs = run_lvs(gds_path, netlist_content=netlist_input, cell_name=cell_name, workdir=outdir)
    except Exception as e:
        lvs = {"match": False, "summary": {"message": f"LVS ERROR: {e}"}}
    lvs_msg = "MATCH" if lvs.get("match") else "MISMATCH"
    print(f"  LVS: {lvs_msg}")

    # 4. PEX
    print("=" * 60)
    print("[CHECKS] PEX...")
    print("=" * 60)
    try:
        pex = run_pex(gds_path, cell_name=cell_name, mode=2, workdir=outdir)
    except Exception as e:
        pex = {"pex_path": None, "summary": f"PEX ERROR: {e}"}
    print(f"  PEX: {pex.get('summary', '?')}")

    all_pass = drc.get("clean", False) and lvs.get("match", False) and pex.get("pex_path") is not None
    print(f"\n{'=' * 60}")
    print(f"  RESULT: {'ALL PASS' if all_pass else 'SOME CHECKS FAILED'}")
    print(f"{'=' * 60}")

    return {
        "outdir": outdir,
        "gds_path": gds_path,
        "svg_path": svg_path,
        "cell_name": cell_name,
        "drc": drc,
        "lvs": lvs,
        "pex": pex,
        "all_pass": all_pass,
    }


# ══════════════════════════════════════════════════════════════════════
#  DesignContext flow (§84)
#
#      SPICE -> parser -> DesignContext -> analog placement
#            <-> trial routing / feedback
#            -> DRC-aware router -> internal connectivity check
#            -> gdsfactory geometry -> GDS -> DRC/LVS
#
#  ``spice_to_gds`` above is untouched so existing scripts keep running;
#  this is the repaired path and it returns the context alongside the
#  component so callers can inspect what actually happened.
# ══════════════════════════════════════════════════════════════════════
