"""GF180 macro guard rings and explicitly biased device isolation islands.

Owner: Huda (layout), with Ahmad's external DRC/LVS qualification dependency.
The perimeter is P+ VSS / N+ VDD in Nwell / optional outer P+ VSS. Deep-Nwell
mode isolates NMOS in their native generator's separate islands, rather than
putting substrate-collector PNPs inside a blanket well. No ring is credited as
connected merely because its drawing exists: each has real routing terminals.
"""

from __future__ import annotations

import math
from typing import Any

from mg.design_context import BoundingBox, Obstacle, PinAccessPoint


def _box_values(box):
    return [float(box.xmin), float(box.ymin), float(box.xmax), float(box.ymax)]


def _rect(top, box, layer):
    top.add_polygon(
        [(box.xmin, box.ymin), (box.xmax, box.ymin), (box.xmax, box.ymax), (box.xmin, box.ymax)], layer=layer
    )


def _rule(pdk, a, b=None, key='min_enclosure'):
    data = pdk.get_grule(a, b) if b else pdk.get_grule(a)
    value = float(data[key])
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f'invalid guard-ring PDK rule {a}/{b}/{key}')
    return value


def _profile(ctx, pdk):
    profile = getattr(ctx, 'profile', None)
    if profile is None:
        from mg import pdk_profile

        profile = pdk_profile.resolve(getattr(pdk, 'name', None))
    return profile


def _check(ctx, pdk, config):
    profile = _profile(ctx, pdk)
    modes = profile.macro_guardring_modes
    if not modes:
        raise ValueError(f'macro guard rings are not qualified for {profile.name}')
    if config.guardring not in ('ordinary', 'dnwell'):
        raise ValueError(f'unsupported guard-ring mode: {config.guardring}')
    if config.guardring not in modes:
        # Never downgrade: a ring mode the PDK has not qualified is refused.
        raise ValueError(
            f'macro guard-ring mode {config.guardring!r} is not qualified for '
            f'{profile.name} (qualified: {", ".join(modes)}); '
            'dnwell rings are qualified only for gf180mcuD'
        )
    for role in ('power', 'ground'):
        net = config.supplies[role]
        if net not in ctx.nets:
            raise ValueError(f'guard-ring supply {role} {net!r} is not in the macro interface')
    if config.supplies['power'] == config.supplies['ground']:
        raise ValueError('guard-ring power and ground supply must differ')


def _core_box(ctx):
    # Includes existing rail geometry as well as devices. Never use design_bbox:
    # that becomes macro_bbox once the caller reserves its pin aisle.
    if ctx.component is not None:
        return BoundingBox.from_gf(ctx.component.bbox)
    boxes = list(ctx.device_bboxes.values())
    if not boxes:
        raise ValueError('guard-ring planning requires a placed core')
    return BoundingBox(
        min(b.xmin for b in boxes),
        min(b.ymin for b in boxes),
        max(b.xmax for b in boxes),
        max(b.ymax for b in boxes),
    )


def _plan(ctx, pdk, config):
    from glayout import tapring
    from gdsfactory.components import rectangular_ring

    _check(ctx, pdk, config)
    core = _core_box(ctx)
    cx, cy = core.center
    # A legal odd-grid core width puts its center on half a grid step.
    # Translating a native ring to that center moves every contact off-grid.
    # Align the whole ring, then grow its opening to retain all clearances.
    cx, cy = ctx.rules.snap(cx), ctx.rules.snap(cy)
    # Conservative inter-ring distance includes the PDK's well clearance and
    # metal separation. It is deliberately a spacing, not an area-scale guess.
    gap = max(
        _rule(pdk, 'dnwell', key='min_separation'),
        _rule(pdk, 'nwell', key='min_separation'),
        2 * ctx.rules.max_metal_separation(),
    )
    core_gap = gap
    if getattr(config, 'compact_rings', False):
        if _profile(ctx, pdk).name != 'gf180mcuD':
            raise ValueError('compact_rings requires gf180mcuD')
        # Only the core can contain DNW. The perimeter consists of substrate
        # taps and an Nwell bias ring. Grow from each actual outer bbox.
        gap = max(
            _rule(pdk, 'nwell', key='min_separation'),
            _rule(pdk, 'active_tap', key='min_separation'),
            2 * ctx.rules.max_metal_separation(),
        )
        # Retain the core aisle. Rail drops are added *after* this plan
        # and share the snapped access grid with the inner ring taps.
    tap_width = max(
        _rule(pdk, 'active_tap', key='min_width'),
        2 * _rule(pdk, 'active_tap', 'mcon') + _rule(pdk, 'mcon', key='width'),
    )
    nwell_enc = max(_rule(pdk, 'active_tap', 'nwell'), (_rule(pdk, 'nwell', key='min_width') - tap_width) / 2)
    # A small manufacturing-grid guard band avoids an exactly-minimum Nwell
    # becoming under-width after GDS quantization.
    nwell_enc = ctx.rules.snap(nwell_enc + 2 * ctx.rules.manufacturing_grid())
    rings = []
    enclosure = core.inflate(core_gap)
    roles = [
        ('inner_ground', 'p+s/d', config.supplies['ground']),
        ('outer_power', 'n+s/d', config.supplies['power']),
    ]
    if config.guardring == 'dnwell':
        roles.append(('substrate_ground', 'p+s/d', config.supplies['ground']))
    for role, doping, net in roles:
        double_grid = 2 * ctx.rules.manufacturing_grid()
        enclosed = tuple(
            math.ceil(2 * extent / double_grid - 1e-8) * double_grid
            for extent in (
                max(cx - enclosure.xmin, enclosure.xmax - cx),
                max(cy - enclosure.ymin, enclosure.ymax - cy),
            )
        )
        c = (
            pdk.tapring(enclosed, doping)
            if hasattr(pdk, "tapring")
            else tapring(pdk, enclosed_rectangle=enclosed, sdlayer=doping).copy()
        )
        if doping == 'n+s/d':
            c.add_ref(
                rectangular_ring(
                    enclosed_size=(enclosed[0] - 2 * nwell_enc, enclosed[1] - 2 * nwell_enc),
                    width=tap_width + 2 * nwell_enc,
                    centered=True,
                    layer=pdk.get_glayer('nwell'),
                )
            )
        bb = BoundingBox.from_gf(c.bbox)
        world = BoundingBox(bb.xmin + cx, bb.ymin + cy, bb.xmax + cx, bb.ymax + cy)
        rings.append(
            {
                'component': c,
                'role': role,
                'doping': doping,
                'net': net,
                'enclosed': enclosed,
                'bounds': world,
                'center': (cx, cy),
                'tap_width': tap_width,
            }
        )
        enclosure = world.inflate(gap)
    return {'core': core, 'rings': rings, 'bounds': rings[-1]['bounds'], 'gap': gap, 'core_gap': core_gap}


def plan_guardring_bounds(ctx, pdk, config) -> BoundingBox:
    """Return all perimeter implant/well/metal bounds, excluding the pin aisle.

    Cache the generated cells only for this placed component; a placement retry
    receives a fresh component and therefore builds a fresh ring plan.
    """
    plan = _plan(ctx, pdk, config)
    ctx._macro_guardring_plan = (id(ctx.component), plan)
    return plan['bounds']


def _metal_obstacles(ctx, ref, pdk, owner, net):
    """Decompose actual polygons; never turn a hollow ring into a filled box."""
    import gdstk
    from mg.fixed_cells import rect_decompose

    polygons = ref.get_polygons(by_spec=True)
    records = []
    for layer in ctx.rules.metals:
        pts = polygons.get(pdk.get_glayer(layer), [])
        if not pts:
            continue
        merged = gdstk.boolean(pts, [], 'or', precision=ctx.rules.manufacturing_grid())
        for polygon in merged:
            for rect in rect_decompose([tuple(p) for p in polygon.points]):
                box = BoundingBox(*map(float, rect))
                ctx.add_obstacle(Obstacle(layer, box, owner=owner, kind='guardring', net=net))
                records.append({'layer': layer, 'rect': _box_values(box)})
    return records


def _terminal(ctx, instance, net, points):
    terminal = (instance, 'tap')
    if terminal not in ctx.nets[net].terminals:
        ctx.nets[net].terminals.append(terminal)
    for layer, x, y, width in points:
        ctx.add_access_point(PinAccessPoint(instance, 'tap', net, layer, x, y, orientation=0, width=width))


def metal_boxes(rules, component, x, y):
    """The box of every metal polygon of a cell placed at (x, y), as (layer, box)."""
    boxes = []
    for spec, polygons in component.get_polygons(by_spec=True).items():
        layer = rules.name_of_gds(*spec)
        if layer in rules.metals:
            for polygon in polygons:
                low, high = polygon.min(axis=0) + (x, y), polygon.max(axis=0) + (x, y)
                boxes.append((layer, BoundingBox(*map(float, (*low, *high)))))
    return boxes


def _too_close(rules, layer, box, obstacle):
    gap = max(rules.min_spacing(layer), obstacle.clearance)
    return layer == obstacle.layer and box.inflate(gap - 1e-6).overlaps(obstacle.bbox)


def _contact_spots(ctx, x, y, side, reach, rcfg):
    """Points of a ring contact, on the ring and on the routing grid, best first.

    The middle of the ring side, then the tracks ever farther from it, up to
    ``reach`` along the side.
    """
    from mg.router import grid_params, snap_to_grid

    gx, gy = snap_to_grid(ctx, x, y, rcfg)
    yield x, y, gx, gy
    _, pitch = grid_params(ctx, rcfg)
    for step in range(1, int(reach / pitch) + 1):
        for shift in (step * pitch, -step * pitch):
            if side in 'NS' and abs(gx + shift - x) <= reach:
                yield ctx.rules.snap(gx + shift), y, ctx.rules.snap(gx + shift), gy
            elif side in 'EW' and abs(gy + shift - y) <= reach:
                yield x, ctx.rules.snap(gy + shift), gx, ctx.rules.snap(gy + shift)


def _ring_connections(ctx, top, pdk, ring, rcfg, reserved=()):
    """Contact a ring from the access layer in the middle of each side.

    The supply rails and a lone pin of an edge are centred on the same macro,
    so their metal can stand there. The contact then moves to the nearest track
    that keeps the spacing to every other net. ``reserved`` is metal that is
    not drawn yet: the pins. A side without such a track gets no contact.
    """
    from glayout import via_stack

    rules = ctx.rules
    foreign = [o for o in (*ctx.obstacles, *reserved) if o.net != ring['net']]
    owner = 'GUARD_' + ring['role']
    net = ring['net']
    cx, cy = ring['center']
    ew, eh = ring['enclosed']
    half = ring['tap_width'] / 2
    locations = [
        ('N', 'met2', cx, cy + eh / 2 + half),
        ('S', 'met2', cx, cy - eh / 2 - half),
        ('E', 'met1', cx + ew / 2 + half, cy),
        ('W', 'met1', cx - ew / 2 - half, cy),
    ]
    aps = []
    if hasattr(pdk, "tapring"):
        locations = [(side, "met1", x, y) for side, _, x, y in locations]
    for side, layer, mx, my in locations:
        stack = (
            pdk.via_component(layer, rcfg.access_layer)
            if hasattr(pdk, "via_component")
            else via_stack(pdk, layer, rcfg.access_layer, centered=True)
        )
        width = max(rules.via_footprint(layer, rcfg.access_layer), rules.min_width(layer))
        # Fill the tiny grid-alignment rectangle. An L-shaped stub can leave
        # a sub-spacing notch alongside the continuous ring even though both
        # pieces are the same net (observed GF180 M1.2a at 0.03um). This pad
        # occupies only the reserved perimeter channel, not the circuit core.
        h = width / 2
        reach = (ew if side in 'NS' else eh) / 2 - h
        for x, y, gx, gy in _contact_spots(ctx, rules.snap(mx), rules.snap(my), side, reach, rcfg):
            box = BoundingBox(min(x, gx) - h, min(y, gy) - h, max(x, gx) + h, max(y, gy) + h)
            metal = [(layer, box), *metal_boxes(rules, stack, gx, gy)]
            if not any(_too_close(rules, name, pad, o) for name, pad in metal for o in foreign):
                break
        else:
            continue
        ref = top.add_ref(stack)
        ref.move((gx, gy))
        _metal_obstacles(ctx, ref, pdk, owner, net)
        _rect(top, box, pdk.get_glayer(layer))
        ctx.add_obstacle(Obstacle(layer, box, owner=owner, kind='guardring_drop', net=net))
        aps.append((rcfg.access_layer, gx, gy, width))
    if not aps:
        raise ValueError(f'{owner}: metal of other nets leaves no room for a contact on any side')
    _terminal(ctx, owner, net, aps)


def _tap_midpoint(rules, lo, hi):
    """Round a midpoint tie consistently under whole-grid translations.

    A slot offset by one output tick changes which neighbour is even.
    Resolve the tie towards the higher coordinate in manufacturing ticks
    so a translated isolated cell keeps the same tap location locally.
    """
    grid = rules.manufacturing_grid()
    step = round(rules.snap_grid() / grid)
    total = round(lo / grid) + round(hi / grid)
    return round(((total + step) // (2 * step)) * step * grid, 6)


def _device_dnwell_connections(ctx, top, pdk, config, rcfg):
    """Add a real VDD well tap and VSS substrate terminal for each native DNW.

    The Nwell tap fits in the native generator's DNW enclosure around Pwell;
    adding it there preserves the original island and all neighboring spacing.
    The independently biased Pwell itself is deliberately not modified.
    """
    from glayout import via_stack

    power = config.supplies['power']
    ground = config.supplies['ground']
    coverage = []
    # A matched pair may share one island (mg.isolation): the deep Nwell and
    # the substrate ring then belong to the island frame, not to either
    # device, and are biased once for both.
    islands = getattr(ctx, 'islands', None) or {}
    island_of = {member: iname for iname, isl in islands.items() for member in isl['members']}
    biased = {}
    for name, dev in ctx.devices.items():
        iname = island_of.get(name)
        if iname in biased:
            info = dict(biased[iname])
            info.update(device=name, body_net=dev.terminals.get('body') or dev.terminals.get('b'))
            coverage.append(info)
            continue
        ref = islands[iname]['ref'] if iname else ctx.references.get(name)
        owner_key = iname or name
        polygons = ref.get_polygons(by_spec=True) if ref is not None else {}
        dnws = [] if _profile(ctx, pdk).is_ihp else polygons.get(pdk.get_glayer('dnwell'), [])
        body = dev.terminals.get('body') or dev.terminals.get('b')
        info = {
            'device': name,
            'kind': dev.kind,
            'body_net': body,
            'isolated': bool(dnws),
            'bias_net': None,
            'substrate_net': ground,
        }
        if dev.kind == 'bjt' and dnws:
            # The NPN collector is its native deep well, not an NMOS
            # isolation supply. Its C and S ports are routed from the
            # schematic; adding the NMOS VDD tap here would short C to VDD.
            info.update(
                bias_net=dev.terminals.get('c'),
                substrate_net=dev.terminals.get('s'),
                reason='intrinsic foundry BJT well; collector and substrate ports preserved',
            )
            coverage.append(info)
            continue
        if dev.kind != 'nmos' or not dnws:
            info['reason'] = (
                'substrate-connected device preserved outside isolation'
                if dev.kind in ('bjt', 'res', 'cap')
                else 'native Nwell isolation'
                if dev.kind == 'pmos'
                else 'no deep-Nwell island'
            )
            coverage.append(info)
            if dev.kind == 'nmos' and config.guardring == 'dnwell':
                raise ValueError(f'{name}: DNW mode requires NMOS generated with with_dnwell=True')
            continue
        pwells = polygons.get(pdk.get_glayer('pwell'), [])
        if len(dnws) != 1 or not pwells:
            raise ValueError(f'{name}: unsupported native deep-Nwell island geometry')
        import numpy as np

        dnw = BoundingBox.from_gf([np.min(dnws[0], axis=0), np.max(dnws[0], axis=0)])
        pw = BoundingBox(
            min(float(p[:, 0].min()) for p in pwells),
            min(float(p[:, 1].min()) for p in pwells),
            max(float(p[:, 0].max()) for p in pwells),
            max(float(p[:, 1].max()) for p in pwells),
        )
        # Native 2.5um DNW enclosure leaves a legal Nwell tap corridor. Choose
        # its right side, clear of the Pwell and enclosed by DNW at least 0.5um
        # (GF180 NW.5). The 0.5 is the installed deck's explicit rule.
        tap = via_stack(pdk, 'active_tap', rcfg.access_layer, centered=True)
        actives = tap.get_polygons(by_spec=True).get(pdk.get_glayer('active_tap'), [])
        if not actives:
            raise ValueError('PDK failed to generate an active deep-Nwell contact')
        aw = max(float(p[:, 0].max() - p[:, 0].min()) for p in actives)
        ah = max(float(p[:, 1].max() - p[:, 1].min()) for p in actives)
        dope = _rule(pdk, 'active_tap', 'n+s/d')
        # Native via_stack emits only a contact-sized 0.36um COMP island,
        # below GF180 DF.9 (0.2025um2) and NP.8a (0.35um2). glayout does
        # not expose these area rules; these fallbacks are from the foundry
        # comp.drc/nplus.drc decks, not an arbitrary nominal tap dimension.
        active_area = float(pdk.get_grule('active_tap').get('min_area', 0.2025))
        implant_area = float(pdk.get_grule('n+s/d').get('min_area', 0.35))
        # Magic reconstructs an N-ohmic implant with just 0.02um overlap,
        # rather than retaining the imported 0.16um mask. Satisfy NP.8a on
        # the COMP island itself so both engines agree, irrespective of that
        # reconstruction. This also avoids depending on implant overhang.
        side = ctx.rules.snap(
            max(math.sqrt(active_area), math.sqrt(implant_area)) + 2 * ctx.rules.manufacturing_grid()
        )
        double_grid = 2 * ctx.rules.manufacturing_grid()
        side = math.ceil((side - 1e-9) / double_grid) * double_grid
        aw = max(aw, side)
        ah = max(ah, side)
        enc = _rule(pdk, 'active_tap', 'nwell')
        nw = _rule(pdk, 'nwell', key='min_width') + 2 * ctx.rules.manufacturing_grid()
        wellw = max(nw, aw + 2 * enc)
        wellh = max(nw, ah + 2 * enc)
        x = _tap_midpoint(ctx.rules, pw.xmax, dnw.xmax)
        y = _tap_midpoint(ctx.rules, pw.ymin, pw.ymax)
        well = BoundingBox(x - wellw / 2, y - wellh / 2, x + wellw / 2, y + wellh / 2)
        if not dnw.inflate(-0.5).contains_box(well) or pw.overlaps(well):
            raise ValueError(f'{name}: native DNW cannot accommodate a legal VDD Nwell tap')
        tapref = top.add_ref(tap)
        tapref.move((x, y))
        _rect(top, well, pdk.get_glayer('nwell'))
        _rect(top, BoundingBox(x - aw / 2, y - ah / 2, x + aw / 2, y + ah / 2), pdk.get_glayer('active_tap'))
        _rect(
            top,
            BoundingBox(x - aw / 2 - dope, y - ah / 2 - dope, x + aw / 2 + dope, y + ah / 2 + dope),
            pdk.get_glayer('n+s/d'),
        )
        owner = 'DNW_BIAS_' + owner_key
        _metal_obstacles(ctx, tapref, pdk, owner, power)
        width = ctx.rules.via_footprint('met1', rcfg.access_layer)
        _terminal(ctx, owner, power, [(rcfg.access_layer, x, y, width)])
        # The original generator's outer P+ ring is physically continuous.
        # Register its true ports as alternatives of one substrate terminal;
        # do not confuse them with the independently biased inner body ring.
        ports = [p for pname, p in ref.ports.items() if pname.startswith('guardring_') and 'top_met' in pname]
        points = []
        for port in ports:
            layer = ctx.rules.name_of_gds(int(port.layer[0]), int(port.layer[1]))
            if layer in ctx.rules.metals:
                points.append((layer, float(port.center[0]), float(port.center[1]), float(port.width)))
        if not points:
            raise ValueError(f'{name}: native DNW has no accessible outer substrate guard ring')
        # The generator also exposes hundreds of individual via-array edge
        # ports. Four aggregate side ports describe the same continuous ring
        # and avoid making access selection scale with the contact count.
        aggregate = []
        for side in 'NESW':
            pname = f'guardring_{side}_top_met_{side}'
            port = ref.ports.get(pname)
            if port is not None:
                layer = ctx.rules.name_of_gds(int(port.layer[0]), int(port.layer[1]))
                if layer in ctx.rules.metals:
                    aggregate.append((layer, float(port.center[0]), float(port.center[1]), float(port.width)))
        _terminal(ctx, 'DNW_SUBSTRATE_' + owner_key, ground, aggregate or points)
        # Attribute the original outer guard-ring conductors by touching ports.
        # Existing placement harvest left those polygons anonymous; retain all
        # other device geometry exactly as harvested.
        for obstacle in ctx.obstacles:
            if obstacle.owner == owner_key and obstacle.net is None:
                if any(
                    obstacle.layer == metal_name and obstacle.bbox.inflate(1e-6).contains_point(px, py)
                    for metal_name, px, py, _ in points
                ):
                    obstacle.net = ground
        info.update(
            bias_net=power,
            substrate_net=ground,
            bounds=_box_values(dnw),
            tap=_box_values(well),
            reason='native isolated Pwell; explicit VDD DNW bias and VSS substrate ring',
        )
        if iname:
            info.update(
                shared_island=iname,
                island_members=list(islands[iname]['members']),
                reason='shared isolated Pwell for a matched pair; one VDD DNW bias and one VSS substrate ring',
            )
            biased[iname] = info
        coverage.append(info)
    return coverage


def add_macro_guardrings(ctx, top, pdk, config, router_config, reserved=()) -> dict[str, Any]:
    """Draw/register perimeter rings and device isolation contacts before routing.

    ``reserved`` lists obstacles that will be drawn later, such as the pins:
    ring contacts keep clear of them.

    DRC/LVS remain required; this function reports geometry and net ownership,
    never a sign-off verdict. The caller must retain the returned coverage.
    """
    _check(ctx, pdk, config)
    cached = getattr(ctx, '_macro_guardring_plan', None)
    plan = cached[1] if cached is not None and cached[0] == id(ctx.component) else _plan(ctx, pdk, config)
    if getattr(ctx, 'macro_bbox', None) is None:
        ctx.macro_bbox = plan['bounds'].inflate(5 * ctx.rules.max_metal_separation())
    rings = []
    for ring in plan['rings']:
        ref = top.add_ref(ring['component'])
        ref.move(ring['center'])
        records = _metal_obstacles(ctx, ref, pdk, 'GUARD_' + ring['role'], ring['net'])
        _ring_connections(ctx, top, pdk, ring, router_config, reserved)
        rings.append(
            {
                'role': ring['role'],
                'net': ring['net'],
                'doping': ring['doping'],
                'bounds': _box_values(ring['bounds']),
                'closed': True,
                'metal': records,
            }
        )
    coverage = _device_dnwell_connections(ctx, top, pdk, config, router_config)
    return {
        'mode': config.guardring,
        'rings': rings,
        'bounds': _box_values(plan['bounds']),
        'core_gap_um': plan['core_gap'],
        'inter_ring_gap_um': plan['gap'],
        'core_bounds': _box_values(plan['core']),
        'isolation_regions': coverage,
        'isolation_scope': 'device-aware native NMOS islands; substrate-dependent devices retained',
        'notes': (
            ['No MOS device requires isolation in this macro.']
            if config.guardring == 'dnwell' and not any(i['isolated'] for i in coverage)
            else []
        ),
    }
