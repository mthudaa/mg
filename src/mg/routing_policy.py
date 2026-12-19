"""Validated routing policy shared by checked layouts and design configuration."""

from __future__ import annotations
import re


def metal(value):
    match = re.fullmatch(r'(?:met|m)([1-6])', value.lower()) if isinstance(value, str) else None
    if not match:
        raise ValueError(f'invalid routing metal {value!r}; use met1..met6')
    return 'met' + match[1]


def layers(value, label):
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError(f'{label} must be a nonempty list of metal layers')
    result = [metal(v) for v in value]
    if len(set(result)) != len(result):
        raise ValueError(f'{label} cannot contain duplicates')
    result.sort(key=lambda name: int(name[3:]))
    if any(int(b[3:]) - int(a[3:]) != 1 for a, b in zip(result, result[1:])):
        raise ValueError(f'{label} must form a contiguous metal range')
    return result


# ── named presets (per PDK, from the profile's ``routing_presets`` block) ──


class PresetViolation(ValueError):
    """An unknown preset, or an override that breaks the rules of its preset."""


_PRESET_KEYS = ('device_connection_layers', 'routing_layers', 'access_layer', 'supply_rail_layer')


def preset_policy(profile, name):
    """The router options of preset ``name`` for ``profile`` (glayer names)."""
    if profile is None:
        raise PresetViolation(f'routing preset {name!r} needs a PDK profile; pass --pdk')
    block = profile.routing_presets.get(name)
    if block is None:
        known = sorted(profile.routing_presets)
        raise PresetViolation(f'unknown routing preset {name!r} for {profile.name} (known: {known})')
    return {k: (list(v) if isinstance(v, list) else v) for k, v in block.items() if k in _PRESET_KEYS}


def preset_violations(profile, policy):
    """Messages for every layer of ``policy`` that lands on the PDK's reserved
    physical metal (TinyTapeout: Metal5). glayer names are mapped through the
    profile's layer map first, so a shifted PDK (sky130A) is judged by what is
    drawn, not by what the layer is called."""
    ban = profile.forbidden_metal5()
    if not ban:
        return []
    roles = {
        'device_connection_layers': policy.get('device_connection_layers') or [],
        'routing_layers': policy.get('routing_layers') or [],
        'access_layer': [policy['access_layer']] if policy.get('access_layer') else [],
        'supply_rail_layer': [policy['supply_rail_layer']] if policy.get('supply_rail_layer') else [],
    }
    out = []
    for role, glayers in roles.items():
        for g in glayers:
            if profile.physical_layer(g) == ban['physical']:
                out.append(
                    f"{role} includes {g}, which is physical {ban['label']} "
                    f"(reserved for the TinyTapeout power grid)"
                )
    return out


def physical_policy(profile, policy):
    """The layer policy again in the PDK's PHYSICAL metal names, so the glayer
    shift (sky130A glayer met2 = physical met1) cannot hide."""
    name = profile.physical_metal_name
    out = {}
    for key in ('device_connection_layers', 'routing_layers', 'local_only_layers'):
        if policy.get(key):
            out[key + '_physical'] = [name(g) for g in policy[key]]
    for key in ('access_layer', 'supply_rail_layer'):
        if policy.get(key):
            out[key + '_physical'] = name(policy[key])
    return out


def scan_forbidden_metal(gds_path, profile, max_bboxes=5):
    """Count every shape on the PDK's reserved Metal5 GDS layer, whatever its
    datatype (drawing, dummy, slot, block, pin ...); labels/text are not shapes.

    Returns ``{"layer", "gds_layer", "shapes", "by_datatype", "bboxes"}``;
    ``by_datatype`` maps datatype -> count and ``bboxes`` is at most
    ``max_bboxes`` entries ``[x0, y0, x1, y1]`` in um.
    """
    import gdstk

    ban = profile.forbidden_metal5()
    if not ban:
        raise ValueError(f'{profile.name} has no reserved-metal definition')
    layer = int(ban['gds_layer'])
    lib = gdstk.read_gds(str(gds_path))
    scale = lib.unit / 1e-6  # database coordinates -> um
    shapes = []
    for cell in lib.top_level():
        shapes += [q for q in cell.get_polygons(depth=None) if q.layer == layer]  # every datatype
    by_dt = {}
    for poly in shapes:
        by_dt[poly.datatype] = by_dt.get(poly.datatype, 0) + 1
    boxes = []
    for poly in shapes[:max_bboxes]:
        (x0, y0), (x1, y1) = poly.bounding_box()
        boxes.append([round(float(v) * scale, 3) for v in (x0, y0, x1, y1)])
    return {
        'layer': ban['label'],
        'gds_layer': layer,
        'shapes': len(shapes),
        'by_datatype': {str(k): by_dt[k] for k in sorted(by_dt)},
        'bboxes': boxes,
    }
