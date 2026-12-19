"""Constraint-preserving proposals: free pocket packing or legacy compaction."""

from __future__ import annotations

from copy import deepcopy
import math

#: Manufacturing grid (um) used only when a model carries no ``grid_um``; the
#: optimizer records the PDK profile's ``manufacturing_grid_um`` in every model.
DEFAULT_GRID_UM = 0.005


def model_grid(model):
    """Placement grid of ``model``: the PDK profile's manufacturing grid."""
    return float((model or {}).get('grid_um') or DEFAULT_GRID_UM)


def oriented_size(model, name, plan):
    """Dimensions of the conserved physical slot after a quarter-turn."""
    w, h = model['sizes'][name]
    angle = int(plan[name].get('orientation', 'R0')[1:])
    return (h, w) if angle % 180 else (w, h)


def rotate_group(model, plan, group, angle):
    """Rotate an entire rigid unit about its lower-left frame, then normalize."""
    if angle not in (0, 90, 180, 270):
        raise ValueError('unsupported rotation')
    boxes = {}
    for n in group:
        x, y = plan[n]['x'], plan[n]['y']
        w, h = oriented_size(model, n, plan)
        corners = [(x, y), (x + w, y), (x, y + h), (x + w, y + h)]

        def turn(x, y):
            return {0: (x, y), 90: (-y, x), 180: (-x, -y), 270: (y, -x)}[angle]

        points = [turn(*q) for q in corners]
        boxes[n] = (min(q[0] for q in points), min(q[1] for q in points))
    ox = min(plan[n]['x'] for n in group)
    oy = min(plan[n]['y'] for n in group)
    bx = min(q[0] for q in boxes.values())
    by = min(q[1] for q in boxes.values())
    for n in group:
        plan[n]['x'] = round(boxes[n][0] - bx + ox, 8)
        plan[n]['y'] = round(boxes[n][1] - by + oy, 8)
        old = int(plan[n].get('orientation', 'R0')[1:])
        plan[n]['orientation'] = f'R{(old + angle) % 360}'


def row_locked(hints, names):
    """Devices whose vertical position is pinned by the baseline hints.

    ``rows`` and ``order`` entries name their devices directly. The ``wrap``
    hint ({row: N}) re-flows whole rows inside the placement engine, so which
    devices it touches cannot be known from planning alone; the conservative
    reading is that every device is row-locked, exactly as if each had a
    ``rows`` entry.
    """
    hints = hints or {}
    if hints.get('wrap'):
        return set(names)
    return set(hints.get('rows', {})) | {n for order in hints.get('order', {}).values() for n in order}


def _strict_clusters(model):
    """Strict clustering applies only to rc_first with device clustering on."""
    return (
        model.get('cluster_mode') == 'strict'
        and model.get('objective') == 'rc_first'
        and bool(model.get('device_clustering'))
    )


def _family(model, group):
    return tuple(sorted({model['roles'][n] for n in group}))


def validate_plan(model, plan):
    original = model['placements']
    if not isinstance(plan, dict) or set(plan) != set(original):
        raise ValueError('optimization plan must contain exactly the baseline devices')
    for name, pos in plan.items():
        if set(pos) != set(original[name]):
            raise ValueError('optimization plan cannot change placement fields')
        for axis in ('x', 'y'):
            v = pos[axis]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError('placement coordinates must be finite numbers')
        if any(pos.get(k) != v for k, v in original[name].items() if k not in ('x', 'y', 'orientation')):
            raise ValueError('optimization cannot change orientations or row roles')
    rotatable = model.get('rotatable_groups', [])
    for group in model['groups']:
        changes = {n for n in group if plan[n].get('orientation') != original[n].get('orientation')}
        if changes:
            if group not in rotatable:
                raise ValueError('only eligible resistor units can rotate')
            angles = {plan[n].get('orientation') for n in group}
            if len(angles) != 1 or not angles <= {'R0', 'R90', 'R180', 'R270'}:
                raise ValueError('matched resistor units rotate together')
            template = deepcopy(original)
            rotate_group(model, template, group, int(next(iter(angles))[1:]))
            shifts = {
                (round(plan[n]['x'] - template[n]['x'], 8), round(plan[n]['y'] - template[n]['y'], 8))
                for n in group
            }
            if len(shifts) != 1:
                raise ValueError('rotated rigid group cannot be split')
            continue
        shifts = {
            (round(plan[n]['x'] - original[n]['x'], 8), round(plan[n]['y'] - original[n]['y'], 8))
            for n in group
        }
        template = model.get('packing_placements', original)
        packed_shifts = {
            (round(plan[n]['x'] - template[n]['x'], 8), round(plan[n]['y'] - template[n]['y'], 8))
            for n in group
        }
        if len(shifts) > 1 and len(packed_shifts) > 1:
            raise ValueError('rigid matching/array/island group cannot be split')
    # Ratioed resistors (same model and width) stay parallel: separate units
    # may be placed freely but must share a single quarter-turn.
    for members in model.get('orientation_classes', []):
        turns = {
            (int(plan[n].get('orientation', 'R0')[1:]) - int(original[n].get('orientation', 'R0')[1:])) % 360
            for n in members
        }
        if len(turns) > 1:
            raise ValueError('ratioed resistors of one model and width must share an orientation')
    for n in (
        model.get('symmetric', [])
        if model.get('objective', 'area_rc') == 'area_rc' or model.get('global_symmetry')
        else []
    ):
        if abs(plan[n]['x'] - original[n]['x']) > 1e-8:
            raise ValueError('symmetry axis and pair separation must be preserved')
    for n in model.get('fixed', []):
        if plan[n] != original[n]:
            raise ValueError(f'fixed device {n} cannot move')
    hints = model.get('hints', {})
    row_members = row_locked(hints, plan)
    for n in row_members:
        if abs(plan[n]['y'] - original[n]['y']) > 1e-8:
            raise ValueError('explicit row cannot move vertically')
    for order in hints.get('order', {}).values():
        members = [n for n in order if n in plan]
        if any(
            plan[a]['x'] + model['sizes'][a][0] > plan[b]['x'] + 1e-8 for a, b in zip(members, members[1:])
        ):
            raise ValueError('explicit device ordering must be preserved')
    names = list(plan)
    for i, a in enumerate(names):
        pa = plan[a]
        wa, ha = oriented_size(model, a, plan)
        for b in names[i + 1 :]:
            pb = plan[b]
            wb, hb = oriented_size(model, b, plan)
            if (
                pa['x'] < pb['x'] + wb - 1e-8
                and pa['x'] + wa > pb['x'] + 1e-8
                and pa['y'] < pb['y'] + hb - 1e-8
                and pa['y'] + ha > pb['y'] + 1e-8
            ):
                raise ValueError(f'placement slots overlap: {a}/{b}')
    if _strict_clusters(model):
        # Strict clustering: the bounding boxes of two single-family clusters
        # may not overlap. Mixed-family and fixed/row-locked units are exempt.
        exempt = set(model.get('fixed', [])) | row_members
        boxes = {}
        for group in model['groups']:
            family = _family(model, group)
            if len(family) != 1 or set(group) & exempt:
                continue
            r = block_rect(model, group, plan)
            q = boxes.get(family[0])
            boxes[family[0]] = (
                r if q is None else (min(q[0], r[0]), min(q[1], r[1]), max(q[2], r[2]), max(q[3], r[3]))
            )
        families = list(boxes)
        for i, a in enumerate(families):
            for b in families[i + 1 :]:
                qa, qb = boxes[a], boxes[b]
                if (
                    qa[0] < qb[2] - 1e-8
                    and qa[2] > qb[0] + 1e-8
                    and qa[1] < qb[3] - 1e-8
                    and qa[3] > qb[1] + 1e-8
                ):
                    raise ValueError(f'device-family clusters overlap: {a}/{b}')


def build_model(
    placements,
    sizes,
    *,
    groups=(),
    symmetric=(),
    fixed=(),
    roles=None,
    objective="area_rc",
    global_symmetry=False,
    hints=None,
):
    """Union overlapping analog groups into indivisible placement units."""
    parent = {n: n for n in placements}

    def root(n):
        while parent[n] != n:
            n = parent[n]
        return n

    for group in groups:
        members = [n for n in group if n in parent]
        for n in members[1:]:
            parent[root(n)] = root(members[0])
    united = {}
    for n in sorted(parent):
        united.setdefault(root(n), []).append(n)
    model = {
        'placements': deepcopy(placements),
        'sizes': {n: list(sizes[n]) for n in placements},
        'groups': list(united.values()),
        'symmetric': sorted(set(symmetric) & set(parent)),
        'objective': objective,
        'global_symmetry': global_symmetry,
        'hints': deepcopy(hints or {}),
        'fixed': sorted(set(fixed) & set(parent)),
        'roles': roles or {n: '' for n in placements},
    }
    validate_plan(model, placements)
    return model


def routing_clearance(floor, pitch):
    """Packing gap (um) between rigid units: the DRC floor, but never less than
    one router track pitch, so every channel can hold at least one track line.

    ``pitch`` is the PDK-derived router pitch (None when unknown). GF180
    (1.5 um floor, 1.02 um pitch) keeps its floor; sky130A (1.37 um floor,
    1.9 um pitch) packs at one pitch.
    """
    return max(float(floor), float(pitch or 0.0))


def _profile_grid(profile):
    """Manufacturing grid of the bound PDK profile (GF180's 0.005 um if unbound)."""
    return float(getattr(profile, 'manufacturing_grid_um', None) or DEFAULT_GRID_UM)


def capture_or_apply(ctx, placements, sizes, cfg, symmetry, arrays, islands):
    """Capture slots before macro translation, or replay a validated rigid plan.

    Called after matched-array/island geometry has been built, before ports
    and obstacles are harvested. The ordinary hints path is left untouched.
    """
    from dataclasses import asdict, replace

    plan = getattr(cfg, 'optimization_plan', None)
    editing = 'interactive' in (getattr(cfg, 'hints', None) or {}) or hasattr(cfg, 'interactive_edits')
    if not editing and plan is None and not getattr(cfg, 'optimization_capture', False):
        return placements
    if plan is not None:
        model = cfg.optimization_model
        if (
            model is None
            or set(sizes) != set(model['sizes'])
            or any(any(abs(a - b) > 1e-6 for a, b in zip(sizes[n], model['sizes'][n])) for n in sizes)
        ):
            raise ValueError('device geometry changed since optimization baseline')
        validate_plan(model, plan)
        ctx.metrics['optimization_model'] = deepcopy(model)
        if model.get('objective') in ('area', 'rc_first') and not model.get('global_symmetry'):
            ctx.metrics['optimization_local_axes'] = {
                f'{p.left}/{p.right}': (
                    plan[p.left]['x']
                    - model['placements'][p.left]['x']
                    + plan[p.right]['x']
                    - model['placements'][p.right]['x']
                )
                / 2
                for p in (symmetry.pairs if symmetry else [])
            }
            ctx.metrics['optimization_free_axes'] = True
            ctx.metrics['floorplan'] = 'free-packed'
            ctx.metrics.pop('floorplan_bands', None)
        for n in plan:
            sizes[n] = oriented_size(model, n, plan)
        ctx.metrics['optimization_rotations'] = {n: p.get('orientation', 'R0') for n, p in plan.items()}
        return {
            n: replace(placements[n], x=p['x'], y=p['y'], orientation=p.get('orientation', 'R0'))
            for n, p in plan.items()
        }
    objective = getattr(cfg, 'optimization_objective', 'area_rc')
    # Broad structural groups (e.g. four precharge switches) are not physical
    # matching units. In free mode the symmetry extractor supplies actual pairs.
    if symmetry is None and getattr(cfg, 'optimization_global_symmetry', False):
        from mg.matching.symmetry import from_context

        symmetry = from_context(ctx)
        # Hints can replace ordinary symmetric floorplanning. Never label that
        # baseline globally symmetric unless it actually respects the axis.
        for pair in symmetry.pairs:
            a, b = placements[pair.left], placements[pair.right]
            center_sum = a.x + sizes[pair.left][0] / 2 + b.x + sizes[pair.right][0] / 2
            if abs(center_sum) > 1e-6 or abs(a.y - b.y) > 1e-6:
                raise ValueError('explicit global symmetry conflicts with baseline placement hints')
        for name in symmetry.on_axis:
            if abs(placements[name].x + sizes[name][0] / 2) > 1e-6:
                raise ValueError('explicit global symmetry conflicts with on-axis placement hints')
    if editing and getattr(cfg, 'isolation_mode', None) == 'unified_dnwell':
        from mg.placement_engine import HintError

        raise HintError('HINT_EDIT_INVALID', 'unified_dnwell may shift slots after placement', 'interactive')
    groups = [
        g.devices
        for g in ctx.matching_groups.values()
        if (objective == 'area_rc' and not editing)
        or g.kind in ('diff_pair', 'current_mirror')
        or len(g.devices) <= 2
    ]
    if editing:
        from mg.placement_engine import _hint_blocks, HintError

        if ctx.metrics.get('symmetry_declared_ignored'):
            raise HintError('HINT_EDIT_INVALID', 'floorplan hints disabled declared symmetry', 'symmetry')
        if ctx.metrics.get('hint_overlaps'):
            raise HintError(
                'HINT_OVERLAP', f"baseline slots overlap: {ctx.metrics['hint_overlaps']}", 'fixed'
            )
        groups += [g['devices'] for g in cfg.hints.get('guard', [])]
        blocks = _hint_blocks(cfg.hints)
        for rule in cfg.hints.get('align', []):
            target = rule.get('devices') or blocks[rule['group']]
            groups.append(list(target) + blocks.get(rule['ref'], [rule['ref']]))
    groups += [g['devices'] for g in cfg.hints.get('groups', [])]
    groups += [a['members'] for a in arrays.values()]
    groups += list(islands.values())
    groups += [a['devices'] for a in cfg.hints.get('array', [])]
    # Identical repeated stages stay one rigid block: same tile, same pitch.
    groups += [[n for stage in g['stages'] for n in stage] for g in ctx.metrics.get('repeated_stages', [])]
    symmetric = []
    if symmetry:
        groups += [[p.left, p.right] for p in symmetry.pairs]
        symmetric = [n for p in symmetry.pairs for n in (p.left, p.right)] + list(symmetry.on_axis)
    model = build_model(
        {n: asdict(p) for n, p in placements.items()},
        sizes,
        groups=groups,
        symmetric=symmetric,
        fixed=cfg.hints.get('fixed', {}),
        roles={n: ctx.devices[n].kind for n in placements},
        objective=objective,
        global_symmetry=getattr(cfg, 'optimization_global_symmetry', False),
        hints=cfg.hints,
    )
    if editing:
        # Keep the original pair axis and internal geometry through PEX search.
        model['global_symmetry'] = True
        model['grid_um'] = _profile_grid(cfg.profile)
        from .interactive import apply_edit

        placements = apply_edit(ctx, cfg, model, placements)
    if objective in ('area', 'rc_first') and not model['global_symmetry'] and symmetry:
        template = deepcopy(model['placements'])
        protected = [set(a['members']) for a in arrays.values()] + [set(g) for g in islands.values()]
        locked = set(model['fixed']) | row_locked(cfg.hints, model['placements'])
        for pair in symmetry.pairs:
            unit = {pair.left, pair.right}
            # Structural flanks do not require the unrelated devices that
            # originally lay between them. Critical arrays/islands stay rigid.
            if pair.priority <= 2 or any(unit & p for p in protected) or unit & locked:
                continue
            if not any(set(g) == unit for g in model['groups']):
                continue
            a, b = sorted(unit, key=lambda n: template[n]['x'])
            width = sizes[a][0] + sizes[b][0] + max(cfg.nwell_spacing, cfg.intra_cluster_gap)
            center = (template[a]['x'] + sizes[a][0] / 2 + template[b]['x'] + sizes[b][0] / 2) / 2
            template[a]['x'] = center - width / 2
            template[b]['x'] = template[a]['x'] + sizes[a][0] + max(cfg.nwell_spacing, cfg.intra_cluster_gap)
        model['packing_placements'] = template
    # Pads are recorded by placement_engine where each padded slot is sized.
    model['pads'] = {n: float(v) for n, v in ctx.metrics.get('slot_pad', {}).items()}
    model['slot_model_exact'] = not arrays and not islands
    model['device_clustering'] = objective == 'rc_first' and getattr(
        cfg, 'optimization_device_clustering', True
    )
    model['cluster_mode'] = getattr(cfg, 'optimization_cluster_mode', 'soft')
    # Resistor quarter-turns are legal under every objective; area_rc keeps
    # symmetric members unrotated because it preserves their x positions.
    model['rotate_resistors'] = bool(getattr(cfg, 'optimization_rotate_resistors', True))
    locked = set(model['fixed']) | row_locked(cfg.hints, model['placements'])
    protected = {n for a in arrays.values() for n in a['members']} | {
        n for members in islands.values() for n in members
    }
    model['rotatable_groups'] = [
        g
        for g in model['groups']
        if model['rotate_resistors']
        and not model['global_symmetry']
        and not (set(g) & (locked | protected))
        and all(model['roles'][n] == 'res' for n in g)
        and not (objective == 'area_rc' and set(g) & set(model.get('symmetric', [])))
    ]
    classes = {}
    for g in model['rotatable_groups']:
        for n in g:
            d = ctx.devices[n]
            classes.setdefault((d.model, None if d.width is None else round(d.width, 6)), []).append(n)
    model['orientation_classes'] = [
        sorted(v) for _, v in sorted(classes.items(), key=lambda kv: str(kv[0])) if len(v) > 1
    ]
    model['clusters'] = {
        role: [g for g in model['groups'] if {model['roles'][n] for n in g} == {role}]
        for role in sorted(set(model['roles'].values()))
    }
    model['net_connections'] = {
        key: [n for n, terminal in net.terminals]
        for key, net in getattr(ctx, 'nets', {}).items()
        if not net.is_power and not net.is_ground
    }
    model['connections'] = list(model['net_connections'].values())
    model['routing_pitch_um'] = getattr(cfg, 'routing_pitch_um', None)
    model['clearance'] = routing_clearance(
        max(cfg.nwell_spacing, cfg.intra_cluster_gap), getattr(cfg, 'routing_pitch_um', None)
    )
    model['grid_um'] = _profile_grid(getattr(cfg, 'profile', None))
    model['effective_config'] = {k: getattr(cfg, k) for k in ('channel_x', 'channel_y', 'intra_cluster_gap')}
    ctx.metrics['optimization_model'] = model
    return placements


def _legacy_propose_plan(model, current, rng):
    """One grid-aligned compaction, translation, or compatible group swap."""
    plan = deepcopy(current)
    groups = model['groups']
    movable = [g for g in groups if not set(g) & set(model.get('fixed', []))]
    if not movable:
        return None
    grid = model_grid(model)

    def shift(group, dx, dy):
        dx = round(dx / grid) * grid
        dy = round(dy / grid) * grid
        for n in group:
            plan[n]['x'] = round(plan[n]['x'] + dx, 8)
            plan[n]['y'] = round(plan[n]['y'] + dy, 8)

    group = rng.choice(movable)
    rotatable = [g for g in model.get('rotatable_groups', []) if g in movable]
    move = rng.randrange(4 if rotatable else 3)
    if move == 3:
        # Quarter-turn one resistor unit in place; ratioed resistors of one
        # model and width (orientation classes) turn together.
        turn = rng.choice((90, 180, 270))
        first = rng.choice(rotatable)
        linked = {
            n
            for members in model.get('orientation_classes', [])
            if set(members) & set(first)
            for n in members
        }
        turning = [g for g in rotatable if g is first or set(g) & linked]
        frames = []
        for g in turning:
            before = block_rect(model, g, plan)
            rotate_group(model, plan, g, turn)
            frames.append((g, before, block_rect(model, g, plan)))
        # Keep each turned unit inside its old footprint's corner pockets:
        # anchor a corner of the new frame to the matching old corner.
        for g, before, after in frames:
            anchors = [
                (0.0, 0.0),
                (before[2] - after[2], 0.0),
                (0.0, before[3] - after[3]),
                (before[2] - after[2], before[3] - after[3]),
            ]
            rng.shuffle(anchors)
            for dx, dy in anchors:
                trial = deepcopy(plan)
                for n in g:
                    trial[n]['x'] = round(trial[n]['x'] + round(dx / grid) * grid, 8)
                    trial[n]['y'] = round(trial[n]['y'] + round(dy / grid) * grid, 8)
                try:
                    validate_plan(model, trial)
                except ValueError:
                    continue
                plan = trial
                break
            else:
                # No pocket fits the turned unit: repack around it instead.
                # pack_plan draws fresh legal quarter-turns, and the full
                # area_rc validation below still rejects anything illegal.
                try:
                    packed = pack_plan(model, rng, aspect=rng.choice((0.5, 0.75, 1.0, 1.5, 2.0)))
                except ValueError:
                    packed = None
                if packed is None:
                    return None
                plan = packed
                break
    elif move == 0:
        step = rng.choice((0.1, 0.25, 0.5, 1.0, 2.0))
        axis = 'y' if set(group) & set(model.get('symmetric', [])) else rng.choice(('x', 'y'))
        direction = rng.choice((-1, 1))
        shift(group, direction * step if axis == 'x' else 0, direction * step if axis == 'y' else 0)
    elif move == 1:
        # Close one vertical routing channel, moving the complete upper band.
        levels = sorted({p['y'] for p in current.values()})
        if len(levels) < 2:
            return None
        upper = rng.choice(levels[1:])
        lower_top = max(
            current[n]['y'] + oriented_size(model, n, current)[1] for n in current if current[n]['y'] < upper
        )
        gap = upper - lower_top
        if gap <= grid:
            return None
        moving = [g for g in groups if any(current[n]['y'] >= upper for n in g)]
        if any(
            any(current[n]['y'] < upper for n in g) or set(g) & set(model.get('fixed', [])) for g in moving
        ):
            return None
        delta = max(grid, round(gap * rng.choice((0.25, 0.5, 0.75)) / grid) * grid)
        for g in moving:
            shift(g, 0, -delta)
    else:
        roles = model.get('roles', {})
        compatible = [
            g
            for g in movable
            if g != group
            and len(g) == len(group)
            and sorted(roles.get(n, '') for n in g) == sorted(roles.get(n, '') for n in group)
        ]
        if not compatible:
            return None
        other = rng.choice(compatible)
        dy = min(current[n]['y'] for n in other) - min(current[n]['y'] for n in group)
        shift(group, 0, dy)
        shift(other, 0, -dy)
    try:
        validate_plan(model, plan)
    except ValueError:
        return None
    return plan if plan != current else None


def block_rect(model, group, plan):
    """Conservative physical slots include array/island exclusion reserves."""
    return (
        min(plan[n]['x'] for n in group),
        min(plan[n]['y'] for n in group),
        max(plan[n]['x'] + oriented_size(model, n, plan)[0] for n in group),
        max(plan[n]['y'] + oriented_size(model, n, plan)[1] for n in group),
    )


def area_gate_reason(model):
    """Why the pre-evaluation area bound cannot be trusted for ``model``, or None."""
    if model is None:
        return 'disabled: no baseline optimization model'
    if not model.get('slot_model_exact'):
        return 'disabled: arrays or islands present (geometry not described by slots)'
    missing = sorted(set(model.get('placements', {})) - set(model.get('pads') or {}))
    if missing:
        return f'disabled: no pad recorded for {missing}'
    return None


def body_area_bound(model, plan):
    """Area of the bounding box of the device body rectangles of ``plan``.

    Each body is its padded slot inset by the device's pad on all four sides;
    the slot dimensions follow the plan orientation exactly as ``oriented_size``
    does when a plan is applied. The final layout contains every device body,
    so its area is at least this value. Returns None when the bound cannot be
    justified (see ``area_gate_reason``).
    """
    if area_gate_reason(model) is not None or set(plan) != set(model['placements']):
        return None
    pads = model['pads']
    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    for name, pos in plan.items():
        pad = float(pads[name])
        w, h = oriented_size(model, name, plan)
        if w - 2 * pad <= 0 or h - 2 * pad <= 0:
            return None
        x0 = min(x0, pos['x'] + pad)
        y0 = min(y0, pos['y'] + pad)
        x1 = max(x1, pos['x'] + w - pad)
        y1 = max(y1, pos['y'] + h - pad)
    return (x1 - x0) * (y1 - y0)


def free_rectangles(bounds, occupied):
    """Maximal empty rectangles; overlapping free rectangles are intentional."""
    free = [tuple(bounds)]
    for ox0, oy0, ox1, oy1 in occupied:
        split = []
        for x0, y0, x1, y1 in free:
            if ox0 >= x1 or ox1 <= x0 or oy0 >= y1 or oy1 <= y0:
                split.append((x0, y0, x1, y1))
                continue
            if ox0 > x0:
                split.append((x0, y0, ox0, y1))
            if ox1 < x1:
                split.append((ox1, y0, x1, y1))
            if oy0 > y0:
                split.append((x0, y0, x1, oy0))
            if oy1 < y1:
                split.append((x0, oy1, x1, y1))
        unique = list(dict.fromkeys(r for r in split if r[2] > r[0] and r[3] > r[1]))
        free = [
            r
            for r in unique
            if not any(
                r != q and q[0] <= r[0] and q[1] <= r[1] and q[2] >= r[2] and q[3] >= r[3] for q in unique
            )
        ]
    return free


def pack_plan(model, rng, aspect=1.0, clearance=None, order=None, anchor='sw'):
    """Repack rigid physical units using corner anchors of maximal pockets.

    The baseline is only a source of unit footprints and local offsets; its
    rows and origin do not constrain new packing. Only eligible resistor units rotate.
    """
    grid = model_grid(model)
    original = deepcopy(model.get('packing_placements', model['placements']))
    if model.get('rotate_resistors') and model.get('rotatable_groups'):
        shared = {}
        for k, members in enumerate(model.get('orientation_classes', [])):
            for n in members:
                shared[n] = k
        angles = {}
        for g in model.get('rotatable_groups', []):
            k = shared.get(g[0])
            angle = rng.choice((0, 90, 180, 270))
            if k is not None:
                angle = angles.setdefault(k, angle)
            rotate_group(model, original, g, angle)
    plan = deepcopy(original)
    groups = model['groups']
    gap = model.get('clearance', 1.5) if clearance is None else clearance
    rects = [block_rect(model, g, original) for g in groups]
    widths = [r[2] - r[0] for r in rects]
    heights = [r[3] - r[1] for r in rects]
    total = sum((w + gap) * (h + gap) for w, h in zip(widths, heights))
    fixed = set(model.get('fixed', [])) | row_locked(model.get('hints', {}), model['placements'])
    # A declared global axis is preserved by the conservative strategy.
    if model.get('global_symmetry'):
        return None
    locked = [i for i, g in enumerate(groups) if set(g) & fixed]
    origin_x = min([0.0] + [rects[i][0] for i in locked])
    origin_y = min([0.0] + [rects[i][1] for i in locked])
    width = (
        max(max(widths), math.sqrt(total * aspect), max([0.0] + [rects[i][2] - origin_x for i in locked]))
        + gap
    )
    height = max(
        sum(heights) + gap * (len(groups) + 1), max([0.0] + [rects[i][3] - origin_y for i in locked])
    )
    bounds = (origin_x, origin_y, origin_x + width, origin_y + height)
    placed = [rects[i] for i in locked]
    placed_ids = list(locked)
    extra = model.get('extra_clearance_um', {})

    def reserve(i):
        return max((extra.get(n, 0.0) for n in groups[i]), default=0.0)

    remaining = [i for i in range(len(groups)) if i not in locked]
    if order is None:
        # Randomized large-first ordering explores swaps without changing units.
        jitter = {i: rng.uniform(0.7, 1.3) for i in remaining}
        roles = sorted({tuple(sorted({model['roles'][n] for n in groups[i]})) for i in remaining})
        rng.shuffle(roles) if model.get('device_clustering') else None
        remaining.sort(
            key=lambda i: (
                (
                    roles.index(tuple(sorted({model['roles'][n] for n in groups[i]})))
                    if model.get('device_clustering')
                    else 0
                ),
                -widths[i] * heights[i] * jitter[i],
                -sum(bool(set(groups[i]) & set(net)) for net in model.get('connections', [])),
            )
        )
    else:
        remaining.sort(key=lambda i: order.index(i))
    strict = _strict_clusters(model)
    closed = []  # bounding boxes of finished single-family clusters
    family_now = None
    family_rects = []
    if strict:
        # Keep each device family contiguous in every proposal, including an
        # explicit order: stable regroup by first appearance of the family.
        first = {}
        for i in remaining:
            first.setdefault(_family(model, groups[i]), len(first))
        remaining.sort(key=lambda i: first[_family(model, groups[i])])
    for i in remaining:
        if strict:
            family = _family(model, groups[i])
            if family != family_now:
                if family_now is not None and len(family_now) == 1 and family_rects:
                    closed.append(
                        (
                            min(q[0] for q in family_rects),
                            min(q[1] for q in family_rects),
                            max(q[2] for q in family_rects),
                            max(q[3] for q in family_rects),
                        )
                    )
                family_now = family
                family_rects = []
        occupied = []
        for r, j in zip(placed, placed_ids):
            distance = gap + max(reserve(i), reserve(j))
            occupied.append((r[0] - distance, r[1] - distance, r[2] + distance, r[3] + distance))
        # Finished families stay clear of later families by one gap.
        occupied += [(c[0] - gap, c[1] - gap, c[2] + gap, c[3] + gap) for c in closed]
        pockets = free_rectangles(bounds, occupied)
        options = []
        r = rects[i]
        w, h = widths[i], heights[i]
        for x0, y0, x1, y1 in pockets:
            # Grid-aligned translations preserve existing half-grid centers.
            # Restart from each pocket corner. Coordinates remain on the
            # placement grid, while the alternate anchor changes which edge
            # of a legal pocket receives the rigid unit.
            raw_x = x0 if anchor in ('sw', 'nw') else x1 - w
            raw_y = y0 if anchor in ('sw', 'se') else y1 - h
            x = r[0] + math.ceil((raw_x - r[0] - 1e-8) / grid) * grid
            y = r[1] + math.ceil((raw_y - r[1] - 1e-8) / grid) * grid
            if x + w > x1 + 1e-8 or y + h > y1 + 1e-8:
                continue
            if strict and len(family_now) == 1:
                # Growing this family must not swallow a finished one.
                grown = family_rects + [(x, y, x + w, y + h)]
                fx0, fy0 = min(q[0] for q in grown), min(q[1] for q in grown)
                fx1, fy1 = max(q[2] for q in grown), max(q[3] for q in grown)
                if any(
                    fx0 < c[2] - 1e-8 and fx1 > c[0] + 1e-8 and fy0 < c[3] - 1e-8 and fy1 > c[1] + 1e-8
                    for c in closed
                ):
                    continue
            all_rects = placed + [(x, y, x + w, y + h)]
            bw = max(q[2] for q in all_rects) - min(q[0] for q in all_rects)
            bh = max(q[3] for q in all_rects) - min(q[1] for q in all_rects)
            wire = 0.0
            for net in model.get('connections', []):
                if not set(groups[i]) & set(net):
                    continue
                for n in net:
                    if n in plan and n not in groups[i]:
                        wire += model.get('net_weights', {}).get('|'.join(sorted(net)), 1.0) * (
                            abs(x + w / 2 - plan[n]['x']) + abs(y + h / 2 - plan[n]['y'])
                        )
            corner = {'sw': (y, x), 'se': (y, -x), 'nw': (-y, x), 'ne': (-y, -x)}[anchor]
            options.append(((bw * bh, wire, abs(bw / max(bh, grid) - aspect), *corner), x, y))
        if not options:
            return None
        _, x, y = min(options)
        for n in groups[i]:
            plan[n]['x'] = round(original[n]['x'] + x - r[0], 8)
            plan[n]['y'] = round(original[n]['y'] + y - r[1], 8)
            if 'orientation' in original[n]:
                plan[n]['orientation'] = original[n]['orientation']
        placed.append((x, y, x + w, y + h))
        placed_ids.append(i)
        if strict:
            family_rects.append((x, y, x + w, y + h))
    try:
        validate_plan(model, plan)
    except ValueError:
        return None
    return plan


def movable_units_exist(model, plan):
    """True when at least one unit of the model may move from ``plan``."""
    fixed = set(model.get('fixed', [])) | row_locked(model.get('hints', {}), plan)
    return any(not set(g) & fixed for g in model.get('groups', []))


def _required_gap(model, i, j):
    """Clearance between two units, with the same reserve rule as pack_plan."""
    extra = model.get('extra_clearance_um', {})
    groups = model['groups']
    reserve = max(
        max((extra.get(n, 0.0) for n in groups[i]), default=0.0),
        max((extra.get(n, 0.0) for n in groups[j]), default=0.0),
    )
    return model.get('clearance', 1.5) + reserve


def _separated(a, b, need):
    """Axis-aligned boxes are ``need`` apart when either axis gap reaches it."""
    gap_x = max(a[0] - b[2], b[0] - a[2])
    gap_y = max(a[1] - b[3], b[1] - a[3])
    return max(gap_x, gap_y) >= need - 1e-8


def _plan_bounds(model, plan):
    rects = [block_rect(model, g, plan) for g in model['groups']]
    return (
        min(r[0] for r in rects),
        min(r[1] for r in rects),
        max(r[2] for r in rects),
        max(r[3] for r in rects),
    )


def _envelope(model, plan, w, h):
    """Plan bounds grown by one moving unit's own size on each side.

    Moves may leave the current bounding box by one unit size so the search
    can leave a tight packing. Such plans can only raise area, so they are
    never eligible; the annealing step decides whether to continue from them.
    """
    x0, y0, x1, y1 = _plan_bounds(model, plan)
    return (x0 - w, y0 - h, x1 + w, y1 + h)


def _grid_delta(delta, up=None, grid=DEFAULT_GRID_UM):
    """Displacement on the manufacturing grid; ``up`` rounds toward +/- inf, None rounds to nearest."""
    k = delta / grid
    if up is None:
        k = round(k)
    else:
        k = math.ceil(k - 1e-9) if up else math.floor(k + 1e-9)
    return round(k * grid, 8)


def _shifted(current, group, dx, dy):
    plan = deepcopy(current)
    for n in group:
        plan[n]['x'] = round(plan[n]['x'] + dx, 8)
        plan[n]['y'] = round(plan[n]['y'] + dy, 8)
    return plan


def _aligned_row(model, plan, upper, lower):
    """Try placing a tall stack side by side with both top edges on one rail."""
    left, right = (model['groups'][i] for i in (upper, lower))
    a, b = (block_rect(model, group, plan) for group in (left, right))
    if a[3] - b[1] <= max(a[2], b[2]) - min(a[0], b[0]):
        return None
    grid = model_grid(model)
    dx = _grid_delta((a[0] - a[2]) / 2, grid=grid)
    gap = _required_gap(model, upper, lower)
    shifted = _shifted(plan, left, dx, 0)
    candidate = _shifted(
        shifted,
        right,
        _grid_delta(a[2] + dx + gap - b[0], up=True, grid=grid),
        _grid_delta(a[3] - b[3], grid=grid),
    )
    try:
        validate_plan(model, candidate)
    except ValueError:
        return None
    return candidate


def channel_compactions(model, current):
    """Close empty channels without reordering rows or splitting rigid groups.

    A full cut through whitespace permits one side to translate as a unit.
    Keep clearance on every crossing, including reserves from failed routes.
    Yield vertical compaction first so short searches try aligned terminals.
    """
    groups = model['groups']
    boxes = [block_rect(model, g, current) for g in groups]
    fixed = set(model.get('fixed', ()))
    try_row = len(groups) == 2 and not fixed and not model.get('global_symmetry')
    for axis in (1, 0):
        if axis == 0 and model.get('global_symmetry'):
            continue
        for cut in sorted({r[axis] for r in boxes})[1:]:
            low = [i for i, r in enumerate(boxes) if r[axis] < cut]
            high = [i for i, r in enumerate(boxes) if r[axis] >= cut]
            if max(boxes[i][axis + 2] for i in low) >= cut:
                continue
            slack = min(
                boxes[j][axis] - boxes[i][axis + 2] - _required_gap(model, i, j) for i in low for j in high
            )
            if slack <= 0:
                continue
            for side, sign in ((high, -1), (low, 1)):
                names = [n for i in side for n in groups[i]]
                if fixed.intersection(names):
                    continue
                # Try integral track displacements too. This preserves the
                # alignment of the moved terminals to the router lattice.
                pitch = model.get('routing_pitch_um') or model.get('clearance') or model_grid(model)
                steps = int((slack + 1e-8) / pitch)
                moves = [slack, steps * pitch, slack / 2, pitch, slack * 0.75, slack * 0.25]
                for amount in dict.fromkeys(moves):
                    if amount > slack + 1e-8:
                        continue
                    delta = sign * _grid_delta(amount, up=False, grid=model_grid(model))
                    if not delta:
                        continue
                    plan = _shifted(current, names, 0 if axis else delta, delta if axis else 0)
                    try:
                        validate_plan(model, plan)
                    except ValueError:
                        continue
                    yield plan
                    if axis == 1 and try_row:
                        try_row = False
                        row = _aligned_row(model, plan, high[0], low[0])
                        if row is not None:
                            yield row
                break


def _checked_move(model, plan, i, bounds):
    """Return ``plan`` only if it is legal, keeps unit i inside bounds and clear of the others."""
    try:
        validate_plan(model, plan)
    except ValueError:
        return None
    groups = model['groups']
    r = block_rect(model, groups[i], plan)
    if (
        r[0] < bounds[0] - 1e-8
        or r[1] < bounds[1] - 1e-8
        or r[2] > bounds[2] + 1e-8
        or r[3] > bounds[3] + 1e-8
    ):
        return None
    for j, other in enumerate(groups):
        if j != i and not _separated(r, block_rect(model, other, plan), _required_gap(model, i, j)):
            return None
    return plan


def _movable_indices(model, current):
    fixed = set(model.get('fixed', [])) | row_locked(model.get('hints', {}), current)
    return [i for i, g in enumerate(model['groups']) if not set(g) & fixed]


def _translate_unit(model, current, rng):
    """Move one complete movable unit by a legal offset in one or both axes.

    Per axis the target offsets are: edge alignment with every other unit,
    abutment on either side of every other unit (grid-aligned inward and
    outward), the plan bounds, and half/one unit size. Single-axis moves and
    two-axis combinations are tried in a fixed order; a seeded sample of them
    is kept only when it passes validate_plan, clearance and the plan bounds.
    """
    movable = _movable_indices(model, current)
    if not movable:
        return None
    i = rng.choice(movable)
    groups = model['groups']
    box = block_rect(model, groups[i], current)
    bounds = _envelope(model, current, box[2] - box[0], box[3] - box[1])
    axes = {}
    for a in (0, 1):
        size = box[a + 2] - box[a]
        targets = {
            bounds[a],
            bounds[a + 2] - size,
            box[a] + size / 2,
            box[a] - size / 2,
            box[a] + size,
            box[a] - size,
        }
        for j, other in enumerate(groups):
            if j == i:
                continue
            o = block_rect(model, other, current)
            need = _required_gap(model, i, j)
            targets.update({o[a], o[a + 2] - size, o[a] - need - size, o[a + 2] + need})
        deltas = set()
        for t in targets:
            for up in (True, False, None):
                d = _grid_delta(t - box[a], up=up, grid=model_grid(model))
                if d != 0:
                    deltas.add(d)
        axes[a] = sorted(deltas)
    candidates = [(dx, 0.0) for dx in axes[0]] + [(0.0, dy) for dy in axes[1]]
    candidates += [(dx, dy) for dx in axes[0] for dy in axes[1]]
    sample = rng.sample(candidates, min(len(candidates), 64))
    legal = []
    for dx, dy in sample:
        plan = _checked_move(model, _shifted(current, groups[i], dx, dy), i, bounds)
        if plan is not None and plan not in legal:
            legal.append(plan)
    if not legal:
        return None
    return rng.choice(legal)


def _insert_unit(model, current, rng):
    """Relocate one movable unit into a free pocket of the rest of the plan.

    Pockets are the maximal empty rectangles of the plan bounds after each other
    unit is expanded by its required clearance. The unit is placed at a pocket
    corner, grid-aligned inward, and must pass the same legality checks.
    """
    movable = _movable_indices(model, current)
    if not movable:
        return None
    i = rng.choice(movable)
    groups = model['groups']
    box = block_rect(model, groups[i], current)
    w, h = box[2] - box[0], box[3] - box[1]
    bounds = _envelope(model, current, w, h)
    occupied = []
    for j, other in enumerate(groups):
        if j != i:
            r = block_rect(model, other, current)
            need = _required_gap(model, i, j)
            occupied.append((r[0] - need, r[1] - need, r[2] + need, r[3] + need))
    legal = []
    for x0, y0, x1, y1 in free_rectangles(bounds, occupied):
        if x1 - x0 < w - 1e-8 or y1 - y0 < h - 1e-8:
            continue
        for tx, up_x in ((x0, True), (x1 - w, False)):
            for ty, up_y in ((y0, True), (y1 - h, False)):
                dx = _grid_delta(tx - box[0], up=up_x, grid=model_grid(model))
                dy = _grid_delta(ty - box[1], up=up_y, grid=model_grid(model))
                if dx == 0 and dy == 0:
                    continue
                plan = _checked_move(model, _shifted(current, groups[i], dx, dy), i, bounds)
                if plan is not None and plan not in legal:
                    legal.append(plan)
    if not legal:
        return None
    return rng.choice(legal)


def propose_plan(model, current, rng, phase='refine'):
    """Propose one legal plan from ``current``, or None when none is legal.

    ``phase='pool'`` (the initial pool, generated from the baseline) draws only
    packing restarts, which vary order, anchor and aspect ratio. ``'refine'``
    mixes local translation, pocket insertion and packing restarts. Area_rc and
    global-symmetry models keep the legacy single-move path.
    """
    if model.get('objective', 'area_rc') == 'area_rc' or model.get('global_symmetry'):
        return _legacy_propose_plan(model, current, rng)
    if model.get('objective') in ('area', 'rc_first'):
        strategy = 3 if phase == 'pool' else rng.randrange(4)
        try:
            if strategy == 0:
                plan = _translate_unit(model, current, rng)
                if plan is not None:
                    return plan
            elif strategy == 1:
                plan = _insert_unit(model, current, rng)
                if plan is not None:
                    return plan
            order = sorted(
                range(len(model['groups'])),
                key=lambda i: (
                    min(current[n]['y'] for n in model['groups'][i]),
                    min(current[n]['x'] for n in model['groups'][i]),
                ),
            )
            if len(order) > 1:
                a, b = rng.sample(range(len(order)), 2)
                order[a], order[b] = order[b], order[a]
            anchor = rng.choice(('sw', 'se', 'nw', 'ne'))
            return pack_plan(
                model, rng, aspect=rng.choice((0.5, 0.75, 1.0, 1.5, 2.0)), order=order, anchor=anchor
            )
        except ValueError:
            return None
    if rng.randrange(3) == 0:
        local = deepcopy(model)
        local['placements'] = deepcopy(current)
        local.pop('packing_placements', None)
        movable = [g for g in model['groups'] if not set(g) & set(model.get('fixed', []))]
        if not movable:
            return None
        move = rng.choice(movable)
        local['fixed'] = sorted(set(current) - set(move))
        return pack_plan(local, rng, aspect=rng.choice((0.5, 0.75, 1.0, 1.5, 2.0)))
    return pack_plan(model, rng, aspect=rng.choice((0.5, 0.75, 1.0, 1.5, 2.0)))


def expand_clearance(model, failed_devices, step=0.5):
    """Reserve extra routing access around the units touched by failed nets."""
    failed = set(failed_devices)
    extra = model.setdefault('extra_clearance_um', {})
    for group in model['groups']:
        if failed.intersection(group):
            for name in group:
                extra[name] = extra.get(name, 0.0) + step
