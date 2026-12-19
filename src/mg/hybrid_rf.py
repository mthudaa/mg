"""Peripheral RF macro planning using MG GDS and standalone openEMS evidence.

Keep the RF hierarchy separate from transistor LVS. A plan is a floorplan
proposal, never electrical signoff of the assembled circuit.
"""

from mg.compat import schema_id
import hashlib
import json
from math import isfinite
from pathlib import Path

import klayout.db as db

from mg.output_paths import _reject_secrets


def _load(path):
    _reject_secrets(path)
    _reject_secrets(path.resolve())
    if path.is_symlink() or ".." in path.parts:
        raise ValueError("Invalid RF manifest path")
    return json.loads(path.read_text())


def _verified_macro(path, process):
    if not isinstance(path, str) or Path(path).name not in ("device.json", "inductor.json"):
        raise ValueError("Expected device.json or inductor.json")
    path = Path(path).expanduser()
    doc = _load(path)
    spec = doc["spec"]
    if doc["status"] != "PASS" or doc.get("pdk", spec.get("pdk")) != process:
        raise ValueError("RF device needs a successful report for the selected PDK")
    rel = Path(doc["files"]["gds"])
    gds = path.parent / rel
    _reject_secrets(gds)
    _reject_secrets(gds.resolve())
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or gds.suffix != ".gds"
        or not gds.resolve().is_relative_to(path.parent.resolve())
        or gds.is_symlink()
    ):
        raise ValueError("Invalid RF GDS reference")
    digest = hashlib.sha256(gds.read_bytes()).hexdigest()
    if digest != doc["hashes"]["gds"]:
        raise ValueError("RF GDS digest changed")
    if schema_id(doc["schema"]) == "mg.inductor/1":
        bounds = doc["geometry"]["bounds"]
        pins = doc["geometry"]["pins"]
        em = doc["checks"]["em"]
    elif schema_id(doc["schema"]) == "mg.device/1" and spec["kind"] in (
        "spiral",
        "differential_inductor",
        "center_tapped_inductor",
        "transformer",
        "balun",
        "transmission_line",
        "coupled_line",
        "loop_antenna",
    ):
        evidence = _load(path.with_name("functional.json"))
        if (
            schema_id(evidence["schema"]) != "mg.device-functional/1"
            or evidence["gds_sha256"] != digest
            or evidence["status"] != "PASS"
            or evidence["spec"]["pdk"] != process
        ):
            raise ValueError("Missing matching openEMS characterization")
        em = evidence["functional"]
        bounds = doc["interface"]["bounds"]
        pins = {}
        for pin in doc["interface"]["pins"]:
            x, y, u, v = pin["shapes"][0]["rect"]
            pins[pin["name"]] = ((x + u) / 2, (y + v) / 2)
    else:
        raise ValueError("Unsupported RF device")
    if em["status"] != "PASS":
        raise ValueError("Standalone RF simulation must pass")
    layout = db.Layout()
    layout.read(str(gds))
    actual = layout.top_cell().dbbox()
    if (
        bounds[:2] != [0, 0]
        or actual.left < -0.001
        or actual.bottom < -0.001
        or actual.right > bounds[2] + 0.001
        or actual.top > bounds[3] + 0.001
    ):
        raise ValueError("RF bounds do not contain the full GDS")
    return layout, bounds[2:], pins, digest


def plan(a, snap, macros, folder):
    if not isinstance(macros, list) or not macros:
        raise ValueError("rf_macros must be a nonempty list")
    # Grow the exterior envelope after each macro so that keepouts cannot
    # overlap the active core, passives or earlier RF devices.
    w, h = snap["size_um"]
    left, bottom, right, top = 0, 0, w, h
    placements = []
    preview = db.Layout()
    preview.dbu = 0.001
    assembly = preview.create_cell("HYBRID_RF_PLAN")
    core = preview.create_cell("ACTIVE_CORE")
    core.copy_tree(a.cell)
    assembly.insert(db.CellInstArray(core.cell_index(), db.Trans()))
    for i, item in enumerate(macros):
        if not isinstance(item, dict) or set(item) - {
            "manifest",
            "connect",
            "region",
            "clearance_um",
        }:
            raise ValueError("Unexpected RF macro options")
        clearance = item.get("clearance_um")
        if type(clearance) not in (float, int) or not isfinite(clearance) or not 0 < clearance <= 10000:
            raise ValueError("Explicit positive EM clearance in micrometres required")
        layout, (mw, mh), pins, digest = _verified_macro(item["manifest"], snap["pdk"])
        mapping = item["connect"]
        if (
            not isinstance(mapping, dict)
            or pins.keys() != mapping.keys()
            or not set(mapping.values()) <= a.pins.keys()
        ):
            raise ValueError("Map every RF pin to an existing core port")
        origins = {
            "left": (left - clearance - mw, (h - mh) / 2),
            "right": (right + clearance, (h - mh) / 2),
            "top": ((w - mw) / 2, top + clearance),
            "bottom": ((w - mw) / 2, bottom - clearance - mh),
        }
        side = item.get("region", "auto")
        if side != "auto" and side not in origins:
            raise ValueError("Unknown RF macro region")

        def distance(region):
            x, y = origins[region]
            total = 0
            for key, (px, py) in pins.items():
                target = a.pins[mapping[key]][2].center()
                total += abs(x + px - target.x / 1000) + abs(y + py - target.y / 1000)
            return total

        if side == "auto":
            side = min(origins, key=distance)
        x, y = origins[side]
        x, y = round(x * 1000) / 1000, round(y * 1000) / 1000
        cell = preview.create_cell(f"RF_{i}")
        cell.copy_tree(layout.top_cell())
        assembly.insert(db.CellInstArray(cell.cell_index(), db.Trans(round(x * 1000), round(y * 1000))))
        box = [x - clearance, y - clearance, x + mw + clearance, y + mh + clearance]
        left, bottom, right, top = (
            min(left, box[0]),
            min(bottom, box[1]),
            max(right, box[2]),
            max(top, box[3]),
        )
        placements.append(
            dict(
                region=side,
                origin_um=[x, y],
                size_um=[mw, mh],
                keepout_um=box,
                connect=mapping,
                gds_sha256=digest,
                standalone_em="PASS",
                access_um=distance(side),
            )
        )
    preview.write(str(folder / "rf_floorplan.gds"))
    snap["metrics"]["rf_plan"] = dict(
        macros=placements,
        bounds_um=[left, bottom, right, top],
        interconnect="NOT RUN",
        assembled_em="NOT RUN",
        physical_verification="NOT RUN",
    )
