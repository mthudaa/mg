"""Union-area accounting and local, identical-scale layout comparisons."""

from pathlib import Path
from xml.sax.saxutils import escape
from .planning import free_rectangles


def union_area(rects):
    xs = sorted({v for r in rects for v in (r[0], r[2])})
    area = 0.0
    for lo, hi in zip(xs, xs[1:]):
        intervals = sorted((r[1], r[3]) for r in rects if r[0] < hi and r[2] > lo)
        end = None
        for a, b in intervals:
            area += (hi - lo) * max(0.0, b - max(a, end if end is not None else a))
            end = max(b, end if end is not None else b)
    return area


def footprint(bounds, device_boxes, model, physical_boxes=None, slot_boxes=None):
    physical_boxes = physical_boxes or device_boxes
    blocks = []
    for group in model['groups']:
        boxes = [physical_boxes[n] for n in group if n in physical_boxes]
        if boxes:
            blocks.append(
                [
                    min(b[0] for b in boxes),
                    min(b[1] for b in boxes),
                    max(b[2] for b in boxes),
                    max(b[3] for b in boxes),
                ]
            )
    core = (
        [
            min(b[0] for b in blocks),
            min(b[1] for b in blocks),
            max(b[2] for b in blocks),
            max(b[3] for b in blocks),
        ]
        if blocks
        else bounds
    )
    final = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
    core_area = (core[2] - core[0]) * (core[3] - core[1])
    used = union_area(blocks)
    # Slot union includes generator-provided well/array reserves, counted once.
    slots = (
        slot_boxes
        if slot_boxes is not None
        else [
            [p['x'], p['y'], p['x'] + model['sizes'][n][0], p['y'] + model['sizes'][n][1]]
            for n, p in model['placements'].items()
        ]
    )
    clearance = model.get('clearance', 0.0) + max(model.get('extra_clearance_um', {}).values(), default=0.0)
    exclusion = [
        (r[0] - clearance, r[1] - clearance, r[2] + clearance, r[3] + clearance) for r in slots + blocks
    ]
    return {
        'bounds_um': list(bounds),
        'width_um': bounds[2] - bounds[0],
        'height_um': bounds[3] - bounds[1],
        'final_footprint_um2': final,
        'core_bounds_um': core,
        'core_area_um2': core_area,
        'physical_block_area_um2': used,
        'physical_block_utilization': used / final if final else None,
        'perimeter_overhead_um2': final - core_area,
        'required_slot_reserve_um2': max(0.0, union_area(slots) - union_area(list(device_boxes.values()))),
        'reserve_note': 'Conservative generator slots; ring/rail/pin reserves lie in perimeter overhead and remain unchanged.',
        'physical_blocks': blocks,
        'required_slot_boxes_um': slots,
        'remaining_legal_pockets': free_rectangles(core, exclusion),
        'pocket_note': 'Pockets exclude modelled generator and routing reserves; every insertion still requires fresh physical checks.',
    }


def comparison(root, baseline, best):
    """GDS polygons and block whitespace at exactly the same micron scale."""
    import gdstk

    cells = []
    for c in (baseline, best):
        lib = gdstk.read_gds(c['artifacts']['gds'])
        top = lib.top_level()
        if len(top) != 1:
            raise ValueError('comparison requires a single top-level GDS cell')
        cells.append(top[0])
    boxes = [cell.bounding_box() for cell in cells]
    width = max(b[1][0] - b[0][0] for b in boxes)
    height = max(b[1][1] - b[0][1] for b in boxes)
    pad = 5.0
    panel = width + 2 * pad

    def begin():
        return [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" viewBox="0 0 {2 * panel} {height + 4 * pad}">',
            '<rect width="100%" height="100%" fill="#fff"/>',
        ]

    layout = begin()
    whitespace = begin()
    colors = ['#4361ee', '#ef476f', '#06a875', '#a855f7', '#e6a600']
    for i, (c, cell, b) in enumerate(zip((baseline, best), cells, boxes)):
        label = escape(f"{'Before' if i == 0 else 'After'}: candidate {c['index']}, {c.get('area_um2')} um²")
        for svg in (layout, whitespace):
            svg.append(f'<text x="{i * panel + pad}" y="4" font-size="2.5">{label}</text>')
        dx = i * panel + pad - b[0][0]
        dy = height + 2 * pad + b[0][1]
        layout.append(f'<g transform="translate({dx},{dy}) scale(1,-1)">')
        for poly in cell.get_polygons():
            points = ' '.join(f'{x:.4f},{y:.4f}' for x, y in poly.points)
            if [poly.layer, poly.datatype] == c.get('macro_interface', {}).get('boundary_layer'):
                layout.append(f'<polygon points="{points}" fill="none" stroke="#667" stroke-width=".1"/>')
            else:
                layout.append(
                    f'<polygon points="{points}" fill="{colors[poly.layer % len(colors)]}" fill-opacity=".5"/>'
                )
        layout.append('</g>')
        whitespace.append(f'<g transform="translate({dx},{dy}) scale(1,-1)" stroke-width=".15">')
        for r in c.get('footprint', {}).get('physical_blocks', []):
            whitespace.append(
                f'<rect x="{r[0]}" y="{r[1]}" width="{r[2] - r[0]}" height="{r[3] - r[1]}" fill="#4361ee" fill-opacity=".5" stroke="#223"/>'
            )
        for r in c.get('footprint', {}).get('remaining_legal_pockets', []):
            whitespace.append(
                f'<rect x="{r[0]}" y="{r[1]}" width="{r[2] - r[0]}" height="{r[3] - r[1]}" fill="none" stroke="#06a875"/>'
            )
        whitespace.append('</g>')
    artifacts = {}
    for name, svg in (('gds-comparison', layout), ('whitespace-comparison', whitespace)):
        path = Path(root) / f'{name}.svg'
        path.write_text('\n'.join(svg + ['</svg>']))
        artifacts[name] = str(path)
    return artifacts
