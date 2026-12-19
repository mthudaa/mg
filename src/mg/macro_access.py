"""Top-supply-layer (GF180 Metal4) supply-access corridors, proved against the unchanged child GDS.

Only obstruction geometry changes. No pin metal is invented, and no physical
metal outside the target supply's connected components may occupy a corridor.
"""

from pathlib import Path
import hashlib
import re


def open_bottom_power_access(gds, cell_name, lef_text, pdk='gf180mcuD'):
    import klayout.db as db
    from mg.composite_bundle import lef_interface

    if (
        pdk == 'gf180mcuD'
    ):  # GF180 Metal4 / met4 / GDS 46/0 (the profile's integration.pdn_layers; kept in step by a test)
        pin_lef, pin_glayer, pin_gds = 'Metal4', 'met4', (46, 0)
    else:
        from mg.pdk_profile import by_name

        profile = by_name(pdk)
        pdn = profile.integration['pdn_layers']
        pin_lef = pdn['pin']
        pin_glayer = profile.glayer_for_lef(pin_lef)
        pin_gds = tuple(pdn['pin_gds'])
    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.cell(cell_name)
    if cell is None:
        raise ValueError('supply access GDS cell missing')
    unit = layout.dbu
    metal = db.Region(cell.begin_shapes_rec(layout.layer(*pin_gds))).merged()
    seeds = {}
    columns = {}
    interface = lef_interface(lef_text, pdk)

    def box(values):
        return db.Box(*[round(v / unit) for v in values])

    for pin in interface['pins']:
        if pin['kind'] not in ('power', 'ground'):
            continue
        seed = db.Region()
        cols = {}
        for shape in pin['shapes']:
            if shape['layer'] != pin_glayer:
                continue
            if 'rect' in shape:
                x1, y1, x2, y2 = shape['rect']
                seed.insert(box((x1, y1, x2, y2)))
                if x2 - x1 <= 2 and y2 - y1 > 20:
                    cols[(x1, x2)] = min(y1, cols.get((x1, x2), y1))
            else:
                seed.insert(
                    db.Polygon([db.Point(round(x / unit), round(y / unit)) for x, y in shape['polygon']])
                )
        if not (seed - metal).is_empty():
            raise ValueError('supply seed not covered by actual GDS metal')
        seeds[pin['name']] = seed
        columns[pin['name']] = cols
    components = list(metal.each_merged())
    mask = db.Region()
    corridors = []
    for net, seed in seeds.items():
        connected = db.Region()
        for polygon in components:
            region = db.Region(polygon)
            if not (region & seed).is_empty():
                connected += region
        for other, otherseed in seeds.items():
            if other != net and not (connected & otherseed).is_empty():
                raise ValueError('cross-supply M4 component')
        for (x1, x2), y1 in columns[net].items():
            if not 0 < y1 <= 30:
                continue
            corridor = db.Region(box((x1, 0, x2, y1)))
            if not ((metal & corridor) - connected).is_empty():
                raise ValueError('supply access intersects unrelated child metal')
            mask += corridor
            corridors.append(dict(net=net, rect_um=[x1, 0, x2, y1]))
    mask.merge()
    cleared = 0

    def revise_obstructions(match):
        nonlocal cleared
        body = match[1]

        def layer_block(layer):
            nonlocal cleared
            if layer[1] != pin_lef:
                return layer[0]
            region = db.Region()
            for shape in re.finditer(r'\b(RECT|POLYGON)\s+([^;]+);', layer[2]):
                values = list(map(float, shape[2].split()))
                if shape[1] == 'RECT':
                    region.insert(box(values))
                else:
                    region.insert(
                        db.Polygon(
                            [
                                db.Point(round(x / unit), round(y / unit))
                                for x, y in zip(values[::2], values[1::2])
                            ]
                        )
                    )
            # Unsupported syntax cannot silently disappear from an obstruction.
            residual = re.sub(r'\b(?:RECT|POLYGON)\s+[^;]+;', '', layer[2]).strip()
            if residual:
                raise ValueError('unsupported M4 obstruction syntax')
            revised = region - mask
            cleared += (region & mask).area()
            lines = [f'LAYER {pin_lef} ;']
            for polygon in revised.decompose_trapezoids_to_region().each():
                if polygon.is_box():
                    b = polygon.bbox()
                    values = (b.left, b.bottom, b.right, b.top)
                    kind = 'RECT'
                else:
                    values = [v for p in polygon.each_point_hull() for v in (p.x, p.y)]
                    kind = 'POLYGON'
                lines.append('  ' + kind + ' ' + ' '.join(f'{v * unit:.6f}' for v in values) + ' ;')
            return '\n'.join(lines) + '\n'

        body = re.sub(r'\bLAYER\s+(\w+)\s*;([^\n]*(?:\n(?!\s*LAYER\b)[^\n]*)*)', layer_block, body)
        return 'OBS\n' + body + '\n  END'

    revised = re.sub(r'\bOBS\b(.*?)\n\s*END\b', revise_obstructions, lef_text, flags=re.S)
    report = dict(
        status='PASS',
        scope='safe bottom M4 supply access; GDS and pin geometry unchanged',
        gds_sha256=hashlib.sha256(Path(gds).read_bytes()).hexdigest(),
        original_lef_sha256=hashlib.sha256(lef_text.encode()).hexdigest(),
        revised_lef_sha256=hashlib.sha256(revised.encode()).hexdigest(),
        corridors=corridors,
        cleared_obstruction_area_um2=cleared * unit * unit,
    )
    return revised, report
