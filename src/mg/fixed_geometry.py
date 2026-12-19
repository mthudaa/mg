"""Fixed template / power-stripe geometry as a first-class layout constraint.

A manifest (schema ``mg.fixed/1``) lists shapes that must not move: the pins
a TinyTapeout DEF template fixes (class ``template_pin``) and the power
stripes a project locks at fixed X positions (class ``project_stripe``).

    {"schema": "mg.fixed/1",
     "span_y": [0, 225],                       # optional: margins stripes must span
     "entries": [{"class": "project_stripe", "name": "VPWR", "layer": "met4",
                  "rect": [10, 0, 11.6, 225], "net": "VDD"}, ...]}

Before routing each shape becomes an obstacle of its net (a blockage when it
has no net); after routing it is drawn at exactly its rectangle, and
``evaluate`` XORs every shape against the final GDS. Layers are the PDK's own
physical names (``met4``; GF180 ``Metal4``) or a GDS ``[layer, datatype]``;
sky130A's gLayout names are shifted (glayer met5 = physical met4), so only the
physical name is accepted for a name.
"""

from __future__ import annotations

from mg.compat import schema_id
import json
import math
import re
import sys
from pathlib import Path

SCHEMA = 'mg.fixed/1'
CLASSES = ('template_pin', 'project_stripe')
GRID_UM = 0.005
#: area (um^2) below which a XOR remainder is rounding of the 1 nm database grid
AREA_TOL = 2e-4
#: slack (um) around a recorded rail rectangle: the GDS snap moves it by a few nm
RAIL_TOL = 0.01
TT_MIN_WIDTH_UM = 1.2
#: nets treated as supplies by the TinyTapeout power-pin rule unless an entry says otherwise
SUPPLY_NAMES = {
    'vdd',
    'vss',
    'gnd',
    'vpwr',
    'vgnd',
    'vdda',
    'vssa',
    'vddd',
    'vssd',
    'avdd',
    'avss',
    'dvdd',
    'dvss',
    'vccd1',
    'vssd1',
    'vdda1',
    'vssa1',
    'vcc',
    'vee',
    'vapwr',
    'vdpwr',
}  # TinyTapeout analog template supplies (VAPWR, VDPWR; ground is VGND)
_ENTRY_KEYS = {'class', 'name', 'layer', 'rect', 'net', 'supply', 'span_y', 'allow_attach'}
_TOP_KEYS = {'schema', 'pdk', 'entries', 'span_y', 'supply_nets', 'tt_power_pins'}


class FixedGeometryError(ValueError):
    """The manifest is malformed, off-grid, or names a layer the PDK lacks."""


def _canon(name):
    return re.sub(r'^metal', 'met', str(name).strip().lower())


# ── layers ─────────────────────────────────────────────────────────────


def _layer_table(profile):
    """``[(physical_name, (layer, datatype), glayer_or_None)]`` for the PDK.

    sky130A reads its layer map (glayer names are shifted); GF180 reads
    ``physical_metal_gds`` (glayer name == physical metal). A reserved metal
    the router cannot reach (sky130A physical met5) is listed with glayer None.
    """
    rows = []
    for glayer, v in profile.layer_map.items():
        if v.get('gds') and v.get('physical'):
            rows.append((v['physical'], tuple(v['gds']), glayer))
    names = profile.data.get('physical_metal_names', {})
    for glayer, gds in (profile.data.get('physical_metal_gds') or {}).items():
        rows.append((names.get(glayer, glayer), tuple(gds), glayer))
    ban = profile.forbidden_metal5()
    if ban and not any(_canon(r[0]) == _canon(ban['physical']) for r in rows):
        rows.append((ban['physical'], (int(ban['gds_layer']), 20), None))
    return rows


def resolve_layer(profile, spec):
    """``{"name", "gds", "glayer"}`` of a manifest ``layer`` value."""
    table = _layer_table(profile)
    if isinstance(spec, str) and re.fullmatch(r'\s*\d+\s*/\s*\d+\s*', spec):
        spec = [int(p) for p in spec.split('/')]
    if isinstance(spec, (list, tuple)):
        if len(spec) != 2 or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in spec):
            raise FixedGeometryError(f'layer {spec!r} must be a physical name or [gds_layer, datatype]')
        gds = tuple(spec)
        hit = [r for r in table if r[1] == gds]
        return {'name': hit[0][0] if hit else None, 'gds': list(gds), 'glayer': hit[0][2] if hit else None}
    if not isinstance(spec, str) or not spec.strip():
        raise FixedGeometryError(f'layer {spec!r} must be a physical name or [gds_layer, datatype]')
    want = _canon(spec)
    hit = [r for r in table if _canon(r[0]) == want]
    if not hit:
        known = sorted({r[0] for r in table})
        raise FixedGeometryError(
            f'unknown layer {spec!r} for {profile.name}; use a physical name '
            f'({", ".join(known)}) or [gds_layer, datatype]'
        )
    return {'name': hit[0][0], 'gds': list(hit[0][1]), 'glayer': hit[0][2]}


# ── manifest ───────────────────────────────────────────────────────────


def _on_grid(v):
    return abs(v / GRID_UM - round(v / GRID_UM)) < 1e-6


def _rect(value, where):
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 4
        or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in value
        )
    ):
        raise FixedGeometryError(f'{where}: rect must be four finite numbers [x0, y0, x1, y1] in um')
    x0, y0, x1, y1 = (float(v) for v in value)
    if not (x1 > x0 and y1 > y0):
        raise FixedGeometryError(f'{where}: rect {list(value)} must have x1 > x0 and y1 > y0')
    off = [v for v in (x0, y0, x1, y1) if not _on_grid(v)]
    if off:
        raise FixedGeometryError(
            f'{where}: rect coordinates {off} are off the {GRID_UM} um grid, so the '
            'shape could not be drawn exactly'
        )
    return [round(v, 3) for v in (x0, y0, x1, y1)]


def _span(value, where):
    if value is None:
        return None
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in value
        )
        or not value[1] > value[0]
    ):
        raise FixedGeometryError(f'{where}: span_y must be [ymin, ymax] with ymax > ymin')
    return [float(value[0]), float(value[1])]


def normalize(value, profile):
    """Validate a manifest (dict, entry list, JSON string or path) for ``profile``."""
    if isinstance(value, (str, Path)):
        text = str(value)
        value = (
            json.loads(text) if text.lstrip().startswith(('{', '[')) else json.loads(Path(text).read_text())
        )
    if isinstance(value, (list, tuple)):
        value = {'entries': list(value)}
    if not isinstance(value, dict):
        raise FixedGeometryError('fixed_geometry must be an object, entry list or JSON file')
    unknown = set(value) - _TOP_KEYS
    if unknown:
        raise FixedGeometryError(f'unknown fixed_geometry keys: {sorted(unknown)}')
    if schema_id(value.get('schema', SCHEMA)) != SCHEMA:
        raise FixedGeometryError(
            f'unsupported fixed_geometry schema {value.get("schema")!r}; expected {SCHEMA}'
        )
    if value.get('pdk') not in (None, profile.name):
        raise FixedGeometryError(f'manifest is for {value["pdk"]}, not {profile.name}; never mix PDKs')
    raw = value.get('entries')
    if not isinstance(raw, list) or not raw:
        raise FixedGeometryError('fixed_geometry needs a nonempty entries list')
    top_span = _span(value.get('span_y'), 'fixed_geometry')
    supply_nets = value.get('supply_nets', [])
    if not isinstance(supply_nets, list) or not all(isinstance(s, str) for s in supply_nets):
        raise FixedGeometryError('supply_nets must be a list of net names')
    entries, seen = [], set()
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            raise FixedGeometryError(f'entries[{i}] must be an object')
        where = f'entries[{i}]' + (f' ({e["name"]})' if isinstance(e.get('name'), str) else '')
        extra = set(e) - _ENTRY_KEYS
        if extra:
            raise FixedGeometryError(f'{where}: unknown keys {sorted(extra)}')
        cls = e.get('class')
        if cls not in CLASSES:
            raise FixedGeometryError(f'{where}: class must be one of {list(CLASSES)}, not {cls!r}')
        name = e.get('name')
        if not isinstance(name, str) or not name.strip():
            raise FixedGeometryError(f'{where}: name must be a nonempty string')
        if name in seen:
            raise FixedGeometryError(f'{where}: duplicate name {name!r}')
        seen.add(name)
        net = e.get('net')
        if net is not None and (not isinstance(net, str) or not net.strip()):
            raise FixedGeometryError(f'{where}: net must be a nonempty string')
        if e.get('supply') and net is None:
            raise FixedGeometryError(f'{where}: a supply entry must name its net (supply: true needs net)')
        entries.append(
            {
                'class': cls,
                'name': name,
                'layer': resolve_layer(profile, e.get('layer')),
                'rect': _rect(e.get('rect'), where),
                'net': net,
                'supply': (None if e.get('supply') is None else bool(e['supply'])),
                'span_y': _span(e.get('span_y'), where),
                'allow_attach': bool(e.get('allow_attach', False)),
            }
        )
    return {
        'schema': SCHEMA,
        'pdk': profile.name,
        'entries': entries,
        'span_y': top_span,
        'supply_nets': list(supply_nets),
        'tt_power_pins': bool(value.get('tt_power_pins', False)),
        'connections': [],
    }


def pull(macro_config, fixed_geometry=None):
    """``(macro_config without fixed_geometry, fixed_geometry)``. A manifest in
    ``macro_config["fixed_geometry"]`` and an explicit one cannot both be given."""
    if isinstance(macro_config, dict) and 'fixed_geometry' in macro_config:
        macro_config = dict(macro_config)
        inner = macro_config.pop('fixed_geometry')
        if fixed_geometry is not None and inner is not None:
            raise FixedGeometryError('fixed_geometry given both explicitly and inside macro_config')
        fixed_geometry = inner if inner is not None else fixed_geometry
    return macro_config, fixed_geometry


# ── placement into a layout ────────────────────────────────────────────


def register_obstacles(ctx, fixed, offset=(0.0, 0.0)):
    """Make every fixed shape an obstacle of its net (a blockage with no net).

    ``offset`` maps the manifest frame to the router's frame (a macro is
    translated to the origin only at the very end). A shape overlapping
    another net's metal on its layer is refused here, not left to DRC.
    Returns the number of obstacles added.
    """
    from mg.design_context import BoundingBox, Obstacle

    dx, dy = offset
    added, clash = 0, []
    for e in fixed['entries']:
        glayer = e['layer']['glayer']
        if glayer is None or glayer not in ctx.rules.metals:
            continue  # not a routing metal: drawn and compared, nothing to route around
        x0, y0, x1, y1 = e['rect']
        box = BoundingBox(x0 + dx, y0 + dy, x1 + dx, y1 + dy)
        for ob in ctx.obstacles:
            if ob.layer != glayer or ob.kind == 'fixed_geometry':
                continue
            b = ob.bbox
            if (
                b.xmin < box.xmax
                and box.xmin < b.xmax
                and b.ymin < box.ymax
                and box.ymin < b.ymax
                and (e['net'] is None or ob.net != e['net'])
            ):
                clash.append(
                    f"{e['class']} {e['name']} overlaps {ob.owner}" + (f" (net {ob.net})" if ob.net else '')
                )
                break
        ctx.add_obstacle(
            Obstacle(layer=glayer, bbox=box, owner='FIXED_' + e['name'], kind='fixed_geometry', net=e['net'])
        )
        added += 1
    if clash:
        raise FixedGeometryError(
            'fixed geometry collides with the layout on its own layer: '
            + '; '.join(clash[:6])
            + '; move the shapes or the design'
        )
    return added


def _on_net(entry, fixed):
    """Entries that must be electrically part of their net: a supply entry, or a
    project stripe that names a net. Entries without a net stay blockages."""
    return bool(entry['net']) and (_is_supply(entry, fixed) or entry['class'] == 'project_stripe')


def _interval(a0, a1, b0, b1):
    lo, hi = max(a0, b0), min(a1, b1)
    return (lo, hi) if hi > lo else None


def plan_connections(ctx, fixed, rails, offset=(0.0, 0.0)):
    """Join every net-carrying fixed shape to a same-net supply rail on its own layer.

    A rail that already overlaps the stripe needs nothing; otherwise a straight
    strap spans the gap where the two share an x or y projection. The strap is
    registered as an obstacle of the net before routing, so the router keeps off
    it, and is drawn by :func:`draw`. A shape that cannot be joined (net not in
    the design, no rail on its layer, no shared projection, foreign metal in the
    way) is refused: a floating supply stripe is never accepted. Plans are in
    the final (manifest) frame; ``offset`` maps them to the router frame.
    Returns the number of straps planned.
    """
    from mg.design_context import BoundingBox, Obstacle

    dx, dy = offset
    fixed['connections'] = []
    nets = {n.lower(): n for n in ctx.nets}
    straps = 0
    for e in fixed['entries']:
        if not _on_net(e, fixed):
            continue
        net = nets.get(e['net'].lower())
        if net is None:
            raise FixedGeometryError(
                f"{e['class']} {e['name']} carries net {e['net']!r}, which is not a net of the design "
                f"({sorted(ctx.nets)}); a net-carrying fixed shape must be part of its net (drop the net "
                "to keep it as a blockage)"
            )
        glayer = e['layer']['glayer']
        mine = [r for r in (rails or {}).get('rails', []) if r['net'] == net and r['layer'] == glayer]
        if not mine:
            raise FixedGeometryError(
                f"{e['class']} {e['name']} (net {net}, layer {e['layer']['name']}) has no {net} rail on its "
                "layer to join; supply stripes must sit on the supply-rail layer (physical met4 for TinyTapeout)"
            )
        sx0, sy0, sx1, sy1 = e['rect']
        best = None
        for r in mine:
            rx0, rx1 = r['x0'] - dx, r['x1'] - dx
            ry0, ry1 = r['y'] - r['width'] / 2.0 - dy, r['y'] + r['width'] / 2.0 - dy
            rail = [round(rx0, 3), round(ry0, 3), round(rx1, 3), round(ry1, 3)]
            if _interval(sx0, sx1, rx0, rx1) and _interval(sy0, sy1, ry0, ry1):
                cand = (0.0, rail, None)  # already overlapping
            elif ov := _interval(sy0, sy1, ry0, ry1):
                gap = (sx1, rx0) if rx0 >= sx1 else (rx1, sx0)  # side by side
                cand = (gap[1] - gap[0], rail, [gap[0], ov[0], gap[1], ov[1]]) if gap[1] > gap[0] else None
            elif ov := _interval(sx0, sx1, rx0, rx1):
                gap = (sy1, ry0) if ry0 >= sy1 else (ry1, sy0)  # one above the other
                cand = (gap[1] - gap[0], rail, [ov[0], gap[0], ov[1], gap[1]]) if gap[1] > gap[0] else None
            else:
                cand = None
            if cand and (best is None or cand[0] < best[0]):
                best = cand
        if best is None:
            raise FixedGeometryError(
                f"{e['class']} {e['name']} (net {net}) shares no x or y extent with a {net} rail on its layer, "
                "so no straight strap can join them; move the stripe to span a rail"
            )
        _, rail, strap = best
        if strap is not None:
            strap = [round(v, 3) for v in strap]
            box = BoundingBox(strap[0] + dx, strap[1] + dy, strap[2] + dx, strap[3] + dy)
            for ob in ctx.obstacles:
                b = ob.bbox
                if (
                    ob.layer == glayer
                    and ob.net != net
                    and b.xmin < box.xmax
                    and box.xmin < b.xmax
                    and b.ymin < box.ymax
                    and box.ymin < b.ymax
                ):
                    raise FixedGeometryError(
                        f"strap joining {e['name']} to the {net} rail overlaps {ob.owner} (net {ob.net})"
                    )
            ctx.add_obstacle(
                Obstacle(
                    layer=glayer, bbox=box, owner='FIXED_STRAP_' + e['name'], kind='fixed_geometry', net=net
                )
            )
            straps += 1
        fixed['connections'].append(
            {
                'entry': e['name'],
                'net': net,
                'strap': strap,
                'rail': rail,
                'layer_gds': list(e['layer']['gds']),
                'glayer': glayer,
            }
        )
    return straps


def draw(top, fixed, pdk=None):
    """Draw every fixed shape at exactly its rectangle on its GDS layer, then the
    planned straps and a net label on each connected shape."""
    by_name = {e['name']: e for e in fixed['entries']}
    for e in fixed['entries']:
        x0, y0, x1, y1 = e['rect']
        top.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=tuple(e['layer']['gds']))
    for c in fixed.get('connections', []):
        if c['strap']:
            x0, y0, x1, y1 = c['strap']
            top.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=tuple(c['layer_gds']))
        if pdk is not None:
            x0, y0, x1, y1 = by_name[c['entry']]['rect']
            c['label_gds'] = list(pdk.get_glayer(c['glayer'] + '_label'))
            top.add_label(c['net'], position=((x0 + x1) / 2.0, (y0 + y1) / 2.0), layer=tuple(c['label_gds']))
    return len(fixed['entries'])


# ── comparison against the final GDS ───────────────────────────────────


def _is_supply(entry, fixed):
    if entry['supply'] is not None:
        return entry['supply']
    net = (entry['net'] or '').lower()
    return bool(net) and (net in SUPPLY_NAMES or net in {s.lower() for s in fixed.get('supply_nets', [])})


def _physical_canon(entry):
    return _canon(entry['layer']['name']) if entry['layer']['name'] else None


def tt_power_violations(fixed, tt_min_width=TT_MIN_WIDTH_UM):
    """TinyTapeout power-pin rule: every supply shape is vertical, physical met4,
    at least 1.2 um wide, and spans its declared margins (``span_y``)."""
    out = []
    for e in fixed['entries']:
        if not _is_supply(e, fixed):
            continue
        x0, y0, x1, y1 = e['rect']
        why = []
        if _physical_canon(e) != 'met4':
            why.append(f"layer is {e['layer']['name'] or e['layer']['gds']}, not physical met4")
        if not (y1 - y0) > (x1 - x0):
            why.append(f'not vertical ({x1 - x0:g} x {y1 - y0:g} um)')
        if x1 - x0 < tt_min_width - 1e-9:
            why.append(f'width {x1 - x0:g} um is below {tt_min_width} um')
        span = e['span_y'] or fixed.get('span_y')
        if span and (y0 > span[0] + 1e-6 or y1 < span[1] - 1e-6):
            why.append(f'spans y {y0:g}..{y1:g}, not the declared margins {span[0]:g}..{span[1]:g}')
        if why:
            out.append(
                {'class': e['class'], 'name': e['name'], 'net': e['net'], 'rect': e['rect'], 'reasons': why}
            )
    return out


def _layer_polygons(gds_path, gds):
    import gdstk

    lib = gdstk.read_gds(str(gds_path))
    scale = lib.unit / 1e-6
    layer, datatype = gds
    polys = []
    for cell in lib.top_level():
        polys += [p for p in cell.get_polygons(depth=None) if p.layer == layer and p.datatype == datatype]
    if scale != 1.0:
        for p in polys:
            p.scale(scale)
    return polys


def _area(polys):
    return float(sum(abs(p.area()) for p in polys))


def _bboxes(polys, n=3):
    out = []
    for p in polys[:n]:
        (x0, y0), (x1, y1) = p.bounding_box()
        out.append([round(float(v), 3) for v in (x0, y0, x1, y1)])
    return out


def compare(fixed, gds_path):
    """Per entry: area missing from the fixed rectangle and extra metal that
    overlaps it from outside (geometric XOR on the entry's GDS layer).

    Returns ``(rows, counts)``; ``rows`` has one dict per entry with
    ``ok``, ``missing_um2``, ``extra_um2`` and the offending ``bboxes``.
    """
    import gdstk

    by_layer = {}
    for e in fixed['entries']:
        by_layer.setdefault(tuple(e['layer']['gds']), []).append(e)
    rows = []
    joined = {c['entry'] for c in fixed.get('connections', [])}  # joined to a rail by a planned strap
    for gds, entries in by_layer.items():
        polys = _layer_polygons(gds_path, gds)
        allowed = [
            gdstk.rectangle((e['rect'][0], e['rect'][1]), (e['rect'][2], e['rect'][3])) for e in entries
        ]
        for e, rect in zip(entries, allowed):
            inside = gdstk.boolean(polys, rect, 'and') if polys else []
            missing = gdstk.boolean(rect, inside, 'not') if inside else [rect]
            touching = (
                [p for p in gdstk.boolean(polys, [], 'or') if gdstk.boolean(p, rect, 'and')] if polys else []
            )
            if e['name'] in joined:
                # Only the planned strap and the rail it joins may touch a connected shape. Anything
                # else attached to the shape or to its strap (wider, longer, a foreign trace) is extra.
                legit = allowed + [
                    gdstk.rectangle((c['strap'][0], c['strap'][1]), (c['strap'][2], c['strap'][3]))
                    for c in fixed['connections']
                    if c['strap'] and tuple(c['layer_gds']) == gds
                ]
                legit += [
                    gdstk.rectangle(
                        (c['rail'][0] - RAIL_TOL, c['rail'][1] - RAIL_TOL),
                        (c['rail'][2] + RAIL_TOL, c['rail'][3] + RAIL_TOL),
                    )
                    for c in fixed['connections']
                    if tuple(c['layer_gds']) == gds
                ]
                mine = [c for c in fixed['connections'] if c['entry'] == e['name']]
                halo = [
                    gdstk.rectangle((r[0] - RAIL_TOL, r[1] - RAIL_TOL), (r[2] + RAIL_TOL, r[3] + RAIL_TOL))
                    for r in [e['rect']] + [c['strap'] for c in mine if c['strap']]
                ]
                rest = gdstk.boolean(touching, legit, 'not') if touching else []
                outside = [q for q in rest if gdstk.boolean(q, halo, 'and')]  # attached to the shape or strap
            else:
                outside = gdstk.boolean(touching, allowed, 'not') if touching else []
            m, x = _area(missing), _area(outside)
            extra_bad = x > AREA_TOL and not e['allow_attach']
            rows.append(
                {
                    'class': e['class'],
                    'name': e['name'],
                    'layer': e['layer']['name'] or e['layer']['gds'],
                    'rect': e['rect'],
                    'missing_um2': round(m, 4),
                    'extra_um2': round(x, 4),
                    'ok': m <= AREA_TOL and not extra_bad,
                    'bboxes': _bboxes(missing if m > AREA_TOL else outside),
                }
            )
    names = [e['name'] for e in fixed['entries']]
    rows.sort(key=lambda r: names.index(r['name']))
    counts = {c: {'total': 0, 'ok': 0} for c in CLASSES}
    for r in rows:
        counts[r['class']]['total'] += 1
        counts[r['class']]['ok'] += int(r['ok'])
    return rows, counts


def net_check(fixed, gds_path):
    """For every planned connection: is the shape in one same-layer polygon with
    its rail (geometry, not label merging), and does it carry its net label?"""
    import gdstk

    conns = fixed.get('connections', [])
    if not conns:
        return []
    by_name = {e['name']: e for e in fixed['entries']}
    lib = gdstk.read_gds(str(gds_path))
    labels = []
    for cell in lib.top_level():
        labels += [
            (label.text, tuple(label.origin), label.layer, label.texttype)
            for label in cell.get_labels(depth=None)
        ]
    out = []
    unions = {}
    for c in conns:
        gds = tuple(c['layer_gds'])
        if gds not in unions:
            unions[gds] = gdstk.boolean(_layer_polygons(gds_path, gds), [], 'or')
        e = by_name[c['entry']]
        x0, y0, x1, y1 = e['rect']
        rx0, ry0, rx1, ry1 = c['rail']
        pts = [((x0 + x1) / 2.0, (y0 + y1) / 2.0), ((rx0 + rx1) / 2.0, (ry0 + ry1) / 2.0)]
        joined = any(all(gdstk.inside(pts, [u])) for u in unions[gds])
        label_gds = tuple(c.get('label_gds') or ())
        labelled = any(
            t == c['net']
            and x0 <= ox <= x1
            and y0 <= oy <= y1
            and (not label_gds or (label_layer, tt_) == label_gds)
            for t, (ox, oy), label_layer, tt_ in labels
        )
        out.append(
            {
                'name': e['name'],
                'class': e['class'],
                'net': c['net'],
                'strap': c['strap'],
                'connected_to_rail': bool(joined),
                'labelled': bool(labelled),
            }
        )
    return out


def evaluate(fixed, gds_path, *, tt=False):
    """Preservation and (optionally) TinyTapeout power-pin verdicts.

    ``{"status", "fixed_geometry": {class: n_ok}, "counts", "changed", "tt_power_pin", "issues"}``;
    each issue is ``{"code", "message", "hint", ...}``. Status is FAIL on any
    changed shape or power-pin violation, PASS otherwise.
    """
    rows, counts = compare(fixed, gds_path)
    changed = [r for r in rows if not r['ok']]
    nets = net_check(fixed, gds_path)
    required = [e['name'] for e in fixed['entries'] if _on_net(e, fixed)]
    unverified = [n for n in required if n not in {c['entry'] for c in fixed.get('connections', [])}]
    issues = []
    off_net = [n for n in nets if not (n['connected_to_rail'] and n['labelled'])]
    if off_net:
        issues.append(
            {
                'code': 'FIXED_GEOMETRY_NOT_ON_NET',
                'message': '; '.join(
                    f"{n['class']} {n['name']} (net {n['net']}): "
                    f"{'not joined to its rail' if not n['connected_to_rail'] else 'no net label'}"
                    for n in off_net[:3]
                ),
                'hint': 'a net-carrying fixed shape must be one polygon with its rail and labelled with its net',
            }
        )
    if changed:
        per = ', '.join(
            f"{c}: {counts[c]['total'] - counts[c]['ok']}/{counts[c]['total']} changed"
            for c in CLASSES
            if counts[c]['total']
        )
        sample = '; '.join(
            f"{r['class']} {r['name']} {r['rect']} missing {r['missing_um2']} um2, extra {r['extra_um2']} um2"
            for r in changed[:3]
        )
        issues.append(
            {
                'code': 'FIXED_GEOMETRY_CHANGED',
                'message': f'{len(changed)} fixed shape(s) differ from the manifest ({per}); {sample}',
                'hint': 'a fixed shape was moved, resized or covered; the GDS must contain each manifest '
                'rectangle exactly on its layer (set allow_attach for a pin that routing may touch)',
                'counts': {c: dict(v) for c, v in counts.items()},
                'classes': sorted({r['class'] for r in changed}),
                'bboxes': [b for r in changed[:3] for b in r['bboxes'][:1]],
            }
        )
    violations = tt_power_violations(fixed) if tt else []
    tt_entries = sum(1 for e in fixed['entries'] if _is_supply(e, fixed)) if tt else 0
    if tt and tt_entries == 0:
        # a rule that had nothing to look at did not pass: say it did not run
        issues.append(
            {
                'code': 'TT_POWER_PIN_NOT_RUN',
                'severity': 'warning',
                'message': 'the TinyTapeout power-pin rule was requested but the manifest has no '
                'eligible supply shape (net VDD/VSS/VPWR/VGND or listed in supply_nets), '
                'so nothing was checked',
                'hint': 'give the power stripes a supply net (or list them in supply_nets) so the rule '
                'can check them',
            }
        )
    for v in violations[:5]:
        issues.append(
            {
                'code': 'TT_POWER_PIN',
                'message': f"{v['class']} {v['name']} {v['rect']}: " + '; '.join(v['reasons']),
                'hint': 'TinyTapeout power pins are vertical physical met4, >= 1.2 um wide, spanning the '
                'module margins (span_y)',
            }
        )
    errors = [i for i in issues if i.get('severity', 'error') != 'warning']
    return {
        'status': 'FAIL' if errors else 'PASS',
        'fixed_geometry': {c: counts[c]['ok'] for c in CLASSES},
        'counts': counts,
        'changed': changed,
        'nets': nets,
        'tt_checked': bool(tt) and tt_entries > 0,
        'tt_checked_entries': tt_entries,
        'net_verification': (
            'n/a'
            if not required
            else 'checked'
            if not unverified
            else 'NOT RUN: no connection plan for ' + ', '.join(unverified)
        ),
        'tt_power_pin': violations,
        'issues': issues,
    }


# ── manifest builders ──────────────────────────────────────────────────

_ORIENT = {
    'N': (1, 0, 0, 1),
    'S': (-1, 0, 0, -1),
    'W': (0, -1, 1, 0),
    'E': (0, 1, -1, 0),
    'FN': (-1, 0, 0, 1),
    'FS': (1, 0, 0, -1),
    'FW': (0, 1, 1, 0),
    'FE': (0, -1, -1, 0),
}


def parse_def_pins(text):
    """Pins of a DEF ``PINS`` section as ``[{"name","net","layer","rect","use"}]``
    (rect in um, placement and orientation applied)."""
    m = re.search(r'UNITS\s+DISTANCE\s+MICRONS\s+(\d+)', text)
    dbu = float(m.group(1)) if m else 1000.0
    sec = re.search(r'^\s*PINS\s+\d+\s*;(.*?)^\s*END\s+PINS', text, re.S | re.M)
    if not sec:
        raise FixedGeometryError('DEF has no PINS section')
    pins = []
    for block in re.split(r'^\s*-\s+', sec.group(1), flags=re.M)[1:]:
        block = block.split(';')[0]
        tok = re.findall(r'\(|\)|[^\s()]+', block)
        name = tok[0]
        net, use, pending, shapes, i = name, None, [], [], 1
        while i < len(tok):
            t = tok[i].upper()
            if t == 'NET':
                net = tok[i + 1]
                i += 2
            elif t == 'USE':
                use = tok[i + 1].upper()
                i += 2
            elif t == 'LAYER':
                layer, i = tok[i + 1], i + 2
                while tok[i] != '(':
                    i += 1  # skip MASK / SPACING / DESIGNRULEWIDTH options
                pts = []
                for _ in range(2):
                    pts.append((float(tok[i + 1]), float(tok[i + 2])))
                    i += 4
                pending.append((layer, pts))
            elif t in ('PLACED', 'FIXED', 'COVER'):
                px, py, orient = float(tok[i + 2]), float(tok[i + 3]), tok[i + 5].upper()
                if orient not in _ORIENT:
                    raise FixedGeometryError(f'pin {name}: unknown orientation {orient}')
                a, b, c, d = _ORIENT[orient]
                for layer, pts in pending:
                    xs = [a * x + b * y + px for x, y in pts]
                    ys = [c * x + d * y + py for x, y in pts]
                    shapes.append((layer, [min(xs) / dbu, min(ys) / dbu, max(xs) / dbu, max(ys) / dbu]))
                pending = []
                i += 6
            elif t == 'POLYGON':
                raise FixedGeometryError(
                    f'pin {name}: POLYGON pin shapes are not supported (rectangles only)'
                )
            else:
                i += 1
        if pending or not shapes:
            raise FixedGeometryError(f'pin {name}: no placement for its shape (needs PLACED/FIXED/COVER)')
        for k, (layer, rect) in enumerate(shapes):
            pins.append(
                {
                    'name': name if len(shapes) == 1 else f'{name}#{k + 1}',
                    'net': net,
                    'layer': layer,
                    'rect': [round(v, 3) for v in rect],
                    'use': use,
                }
            )
    return pins


def manifest_from_def(def_path, profile, *, project_stripes=None, span_y=None):
    """A normalized manifest of the template pins of a DEF file (class
    ``template_pin``), plus optional ``project_stripes`` entries (dicts)."""
    pins = parse_def_pins(Path(def_path).read_text())
    entries = [
        {
            'class': 'template_pin',
            'name': p['name'],
            'layer': p['layer'],
            'rect': p['rect'],
            'net': p['net'],
            **({'supply': True} if p['use'] in ('POWER', 'GROUND') else {}),
        }
        for p in pins
    ]
    entries += [dict(s, **{'class': 'project_stripe'}) for s in (project_stripes or [])]
    return normalize({'entries': entries, **({'span_y': span_y} if span_y else {})}, profile)


def manifest_from_gds(gds_path, profile, *, layer, region, cls='project_stripe', prefix=None, net=None):
    """Rectangles of ``layer`` whose bounding box lies inside ``region`` ``[x0,y0,x1,y1]``
    of a reference GDS, as a normalized manifest of class ``cls``."""
    info = resolve_layer(profile, layer)
    x0, y0, x1, y1 = (float(v) for v in region)
    entries = []
    for p in _layer_polygons(gds_path, tuple(info['gds'])):
        (a, b), (c, d) = p.bounding_box()
        if not (a >= x0 - 1e-6 and b >= y0 - 1e-6 and c <= x1 + 1e-6 and d <= y1 + 1e-6):
            continue
        if abs(abs(p.area()) - (c - a) * (d - b)) > AREA_TOL:
            raise FixedGeometryError(
                f'shape at {[round(float(v), 3) for v in (a, b, c, d)]} is not a rectangle'
            )
        entries.append(
            {
                'class': cls,
                'layer': info['gds'] if info['name'] is None else info['name'],
                'rect': [round(float(v), 3) for v in (a, b, c, d)],
                'net': net,
            }
        )
    if not entries:
        raise FixedGeometryError(f'no {layer} rectangles inside {list(region)} of {gds_path}')
    entries.sort(key=lambda e: (e['rect'][0], e['rect'][1]))
    for i, e in enumerate(entries):
        e['name'] = f'{prefix or cls}_{i}'
    return normalize({'entries': entries}, profile)


def main(argv=None):
    import argparse
    from mg import pdk_profile

    ap = argparse.ArgumentParser(
        description='Build an mg.fixed/1 manifest from a DEF template or a reference GDS'
    )
    sub = ap.add_subparsers(dest='cmd', required=True)
    d = sub.add_parser('def')
    d.add_argument('def_file')
    d.add_argument('--pdk', required=True)
    d.add_argument('--span-y', nargs=2, type=float)
    d.add_argument('-o', '--out', required=True)
    g = sub.add_parser('gds')
    g.add_argument('gds_file')
    g.add_argument('--pdk', required=True)
    g.add_argument('--layer', required=True)
    g.add_argument('--region', nargs=4, type=float, required=True)
    g.add_argument('--class', dest='cls', default='project_stripe', choices=CLASSES)
    g.add_argument('--net')
    g.add_argument('-o', '--out', required=True)
    c = sub.add_parser('check', help='compare a GDS with a manifest (exit 1 on FAIL)')
    c.add_argument('manifest')
    c.add_argument('gds_file')
    c.add_argument('--pdk', required=True)
    c.add_argument('--tt-power-pins', action='store_true')
    a = ap.parse_args(argv)
    prof = pdk_profile.resolve(a.pdk)
    if a.cmd == 'check':
        raw = json.loads(Path(a.manifest).read_text())
        if isinstance(raw, dict) and 'manifest' in raw and 'check' in raw:
            # a fixed_geometry.json report of a layout run: its manifest carries the planned straps, so
            # joined shapes are compared (and verified on their net) exactly as the run did
            if raw['manifest'].get('pdk') != prof.name:
                raise SystemExit(f"report is for {raw['manifest'].get('pdk')}, not {prof.name}")
            fixed = raw['manifest']
        else:
            fixed = normalize(raw, prof)
        res = evaluate(fixed, a.gds_file, tt=a.tt_power_pins)
        not_run = res['net_verification'].startswith('NOT RUN')
        if not_run and res['status'] == 'PASS':
            # preservation alone is not the whole verdict: PARTIAL, and a non-zero exit
            res['status'] = 'PARTIAL'
        print(json.dumps(res, indent=1))
        if not_run:
            print(
                'note: preservation only; net-carrying shapes were not verified on their net '
                '(layout generate plans and checks that): ' + res['net_verification'],
                file=sys.stderr,
            )
        raise SystemExit(0 if res['status'] == 'PASS' else 1)
    m = (
        manifest_from_def(a.def_file, prof, span_y=a.span_y)
        if a.cmd == 'def'
        else manifest_from_gds(a.gds_file, prof, layer=a.layer, region=a.region, cls=a.cls, net=a.net)
    )
    out = {
        'schema': SCHEMA,
        'pdk': m['pdk'],
        'entries': [
            {
                'class': e['class'],
                'name': e['name'],
                'layer': e['layer']['name'] or e['layer']['gds'],
                'rect': e['rect'],
                **({'net': e['net']} if e['net'] else {}),
            }
            for e in m['entries']
        ],
    }
    if m['span_y']:
        out['span_y'] = m['span_y']
    Path(a.out).write_text(json.dumps(out, indent=1) + '\n')
    print(f"{len(out['entries'])} entries -> {a.out}")


if __name__ == '__main__':
    main()
