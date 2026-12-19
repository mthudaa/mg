"""Placement-only visual and electrical diagnostics, with no routing side effects."""

from collections import defaultdict
from html import escape
import json
from statistics import median


def estimate_rc(pdk, pins, nets):
    # GF180MCU-D gf180mcu_fd_sc_mcu7t5v0__nom.tlef, Metal2/Metal3
    # WIDTH, RPERSQ (ohm), CPERSQDIST (pF/um² converted to fF/um²).
    if pdk != "gf180mcuD":
        return {"summary": {"status": "NOT AVAILABLE", "pdk": pdk}}
    layers = {"met2": (0.28, 0.090, 0.30), "met3": (0.28, 0.090, 0.28)}
    points = defaultdict(lambda: defaultdict(list))
    for pin in pins:
        net = pin["net"]
        if net in nets and not (nets[net]["power"] or nets[net]["ground"]):
            points[net][pin["dev"], pin["term"]].append(pin)
    estimates = {}
    incomplete = []
    for name, info in nets.items():
        if info["power"] or info["ground"]:
            continue
        if len(points[name]) < info["degree"]:
            incomplete.append(name)
            continue
        if len(points[name]) < 2:
            continue
        row = {"wire_r_ohm": 0.0, "area_c_ff": 0.0}
        for axis, layer in (("x", "met2"), ("y", "met3")):
            centers = [median(p[axis] for p in aps) for aps in points[name].values()]
            length = max(centers) - min(centers)
            width, sheet, area = layers[layer]
            row[layer + "_um"] = length
            row["wire_r_ohm"] += length * sheet / width
            row["area_c_ff"] += length * width * area
        estimates[name] = {k: round(v, 6) for k, v in row.items()}
    return {
        "model": "nominal M2-H/M3-V terminal median HPWL, signal nets only",
        "excludes": "external pads, vias, coupling, fringe, detours, device parasitics",
        "nets": estimates,
        "incomplete_nets": incomplete,
        "summary": {
            "basis": "pre-route HPWL",
            "nets": len(estimates),
            "incomplete": len(incomplete),
            **{k: round(sum(row[k] for row in estimates.values()), 6) for k in ("wire_r_ohm", "area_c_ff")},
        },
    }


def render_svg(data, devices):
    slots = data["slots"]
    xmin = min(d["x"] for d in slots.values())
    ymax = max(d["y"] + d["h"] for d in slots.values())
    w = max(d["x"] + d["w"] for d in slots.values()) - xmin
    h = ymax - min(d["y"] for d in slots.values())
    height = max(720, 190 + 44 * len(slots))
    scale = min(632 / w, (height - 150) / h)

    def x(v):
        return 358 + scale * (v - xmin - w / 2)

    def y(v):
        return height / 2 + scale * (ymax - v - h / 2)

    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1100 {height}">',
        '<rect width="100%" height="100%" fill="#101d2a"/>',
        '<g font-family="sans-serif" fill="white">',
        f'<text x="38" y="40" font-size="22">{escape(data["cell"])}   /   Placement and pin access</text>',
        f'<rect x="706" y="68" width="363" height="{height - 136}" rx="12" fill="#192e41"/>',
        '<text x="728" y="101" font-size="15" fill="#a3bed2">Slot origin (µm)</text>',
        '<text x="898" y="101" font-size="15">X</text><text x="982" y="101" font-size="15">Y</text>',
    ]
    labels = []
    boxes = set()
    order = sorted(slots, key=lambda n: (-slots[n]["y"], slots[n]["x"]))
    for index, name in enumerate(order, 1):
        slot = slots[name]
        dev = devices[name]
        color = "#ffca65" if name in data["locked"] else "#d5e7f5"
        rect = tuple(dev[k] for k in ("x", "y", "w", "h"))
        for d, fill, dash in [(slot, "none", "4 3"), (dev, "#21405a", "none")]:
            if d is dev and rect in boxes:
                continue  # shared centroid array has one physical outline
            svg.append(
                f'<rect x="{x(d["x"])}" y="{y(d["y"] + d["h"])}" '
                f'width="{scale * d["w"]}" height="{scale * d["h"]}" '
                f'fill="{fill}" stroke="{color}" stroke-dasharray="{dash}"/>'
            )
        boxes.add(rect)
        row = 136 + 44 * (index - 1)
        size = min(16, 150 / (len(name) + 1))
        labels.append(
            f'<g fill="{color}" font-size="15">'
            f'<text x="728" y="{row}">{index:02}</text>'
            f'<text x="762" y="{row}" font-size="{size}">{escape(name)}</text>'
            f'<text x="882" y="{row}">{slot["x"]:.3f}</text>'
            f'<text x="968" y="{row}">{slot["y"]:.3f}</text></g>'
        )
        detail = data["patterns"].get(name, "")
        if name in data["blocked"]:
            detail += "  blocked pin"
        if detail:
            labels.append(
                f'<text x="762" y="{row + 16}" fill="#a3bed2" font-size="12">{escape(detail)}</text>'
            )
        unit = min(1.0, scale * min(slot["w"], slot["h"]) / 40)
        labels.append(
            f'<g transform="translate({x(slot["x"])},{y(slot["y"] + slot["h"])}) scale({unit})">'
            f'<rect width="26" height="19" rx="3" fill="#101d2a"/>'
            f'<text x="4" y="14" fill="{color}" font-size="13">{index:02}</text></g>'
        )
    svg.extend(labels)
    for p in data["pins"]:
        color = {"blocked": "#ff7369", "lower_only": "#e5a7ff", "ok": "#47ebbc"}.get(p["status"], "#aaa")
        label = escape(f'{p["dev"]}.{p["term"]} · {p["net"]} · {p["layer"]} · {p["status"]}')
        svg.append(
            f'<circle cx="{x(p["x"])}" cy="{y(p["y"])}" r="3" fill="{color}"><title>{label}</title></circle>'
        )
    svg.append(
        f'<text x="38" y="{height - 30}" font-size="15">Dashed = slot   /   Gold = locked   /   '
        'Pin access by terminal: green = OK, purple = lower only, red = blocked</text></g></svg>'
    )
    return "\n".join(svg)


def write_preview(ctx, snap, outdir, hints):
    model = ctx.metrics["optimization_model"]
    state = ctx.metrics["interactive"]
    slots = {
        n: dict(x=p["x"], y=p["y"], w=model["sizes"][n][0], h=model["sizes"][n][1])
        for n, p in model["placements"].items()
    }
    status = {(t["dev"], t["term"]): t["status"] for t in snap["pin_access"]["terminals"]}
    pins = [
        dict(
            dev=p.instance,
            term=p.terminal,
            net=p.net,
            layer=p.layer,
            x=float(p.x),
            y=float(p.y),
            status=status.get((p.instance, p.terminal), "unknown"),
        )
        for aps in ctx.net_to_access.values()
        for p in aps
    ]
    patterns = {
        name: " / ".join(arr["grid"])
        for arr in ctx.metrics.get("matched_arrays", {}).values()
        for name in arr["members"]
    }
    data = {
        "cell": ctx.name,
        "patterns": patterns,
        "blocked": sorted({n for (n, term), flag in status.items() if flag == "blocked"}),
        "slots": slots,
        "grid_um": model["grid_um"],
        "locked": model["fixed"],
        "rigid_groups": [g for g in model["groups"] if len(g) > 1],
        "fixed_x": model["symmetric"],
        "pins": pins,
        "rc_estimate": estimate_rc(ctx.profile.name, pins, snap["nets"]),
    }
    (outdir / "placement.json").write_text(json.dumps(data, indent=2))
    (outdir / "placement.svg").write_text(render_svg(data, snap["devices"]))
    (outdir / "hints.json").write_text(json.dumps({**hints, "interactive": state}, indent=2))
    return data
