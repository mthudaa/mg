"""Validated macro interfaces and physical boundary pins.

Owner: Huda (geometry), Jabir (declarative interface). Coordinates are microns;
manual rectangles are relative to the final macro lower-left corner. This module
does not imply DRC/LVS or LibreLane success merely by generating geometry.
"""

from __future__ import annotations

from mg.compat import schema_id
from dataclasses import asdict, dataclass, field
from copy import deepcopy
import math
import re


class MacroConfigError(ValueError):
    """An impossible or unsafe macro request, before physical sign-off."""


_POWER = {'vdd', 'vdda', 'avdd', 'vcc', 'vpwr', 'vddio'}
_GROUND = {'vss', 'vssa', 'avss', 'agnd', 'gnd', 'vgnd', 'vssio'}
_DIRECTIONS = {'input', 'output', 'inout', 'power', 'ground'}
_EDGES = {'N', 'E', 'S', 'W'}
_VERILOG_RESERVED = set(
    '''always and assign automatic begin buf bufif0 bufif1 case
casex casez cell cmos config deassign default defparam design disable edge else end
endcase endconfig endfunction endgenerate endmodule endprimitive endspecify endtable
endtask event for force forever fork function generate genvar highz0 highz1 if ifnone
incdir include initial inout input instance integer join large liblist library localparam
macromodule medium module nand negedge nmos nor noshowcancelled not notif0 notif1 or
output parameter pmos posedge primitive pull0 pull1 pulldown pullup pulsestyle_onevent
pulsestyle_ondetect rcmos real realtime reg release repeat rnmos rpmos rtran rtranif0
rtranif1 scalared showcancelled signed small specify specparam strong0 strong1 supply0
supply1 table task time tran tranif0 tranif1 tri tri0 tri1 triand trior trireg unsigned
use vectored wait wand weak0 weak1 while wire wor xnor xor'''.split()
)


def validate_identifier(name, kind='macro'):
    """Reject names unsafe for both file paths and unescaped Verilog views."""
    if (
        not isinstance(name, str)
        or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', name)
        or name in _VERILOG_RESERVED
    ):
        raise MacroConfigError(f'{kind} must be a safe, non-keyword Verilog identifier: {name!r}')
    return name


def _number(value, label, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise MacroConfigError(f'{label} must be a finite number')
    if positive and value <= 0:
        raise MacroConfigError(f'{label} must be positive')
    return float(value)


@dataclass(eq=True)
class MacroConfig:
    enabled: bool = True
    guardring: str = 'ordinary'
    supplies: dict = field(default_factory=lambda: {'power': 'vdd', 'ground': 'vss'})
    pins: dict = field(default_factory=dict)
    outline: tuple | None = None
    groups: list = field(default_factory=list)
    #: optional pad pitch for signal pins along their edge:
    #: {'pitch': um, 'origin': um}, measured like a pin ``offset``
    pin_grid: dict | None = None
    compact_rings: bool = False

    @classmethod
    def from_dict(cls, value=None):
        if isinstance(value, cls):
            value = value.as_dict()
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise MacroConfigError('macro configuration must be an object')
        unknown = set(value) - {
            'schema',
            'enabled',
            'guardring',
            'supplies',
            'pins',
            'outline',
            'groups',
            'pin_grid',
            'compact_rings',
        }
        if unknown:
            raise MacroConfigError(f'unknown macro keys: {sorted(unknown)}')
        if schema_id(value.get('schema', 'mg.macro/1')) != 'mg.macro/1':
            raise MacroConfigError('unsupported macro schema')
        enabled = value.get('enabled', True)
        if not isinstance(enabled, bool):
            raise MacroConfigError('enabled must be a boolean')
        mode = value.get('guardring', 'ordinary')
        if mode not in ('ordinary', 'dnwell'):
            raise MacroConfigError('guardring must be ordinary or dnwell')
        supplies = value.get('supplies', {'power': 'vdd', 'ground': 'vss'})
        if not isinstance(supplies, dict) or set(supplies) != {'power', 'ground'}:
            raise MacroConfigError('supplies must specify power and ground')
        for role, name in supplies.items():
            validate_identifier(name, f'{role} supply')
        if supplies['power'].casefold() == supplies['ground'].casefold():
            raise MacroConfigError('power and ground must be distinct nets')
        outline = value.get('outline')
        if outline is not None:
            if not isinstance(outline, (tuple, list)) or len(outline) != 2:
                raise MacroConfigError('outline must be [width, height]')
            outline = tuple(_number(x, 'outline', positive=True) for x in outline)
        pin_grid = value.get('pin_grid')
        if pin_grid is not None:
            if not isinstance(pin_grid, dict):
                raise MacroConfigError('pin_grid must be an object with pitch and optional origin')
            extra = set(pin_grid) - {'pitch', 'origin'}
            if extra:
                raise MacroConfigError(f'unknown pin_grid options: {sorted(extra)}')
            if 'pitch' not in pin_grid:
                raise MacroConfigError('pin_grid requires a pitch')
            pin_grid = {
                'pitch': _number(pin_grid['pitch'], 'pin_grid.pitch', positive=True),
                'origin': _number(pin_grid.get('origin', 0.0), 'pin_grid.origin'),
            }
        pins = deepcopy(value.get('pins', {}))
        if not isinstance(pins, dict):
            raise MacroConfigError('pins must be an object keyed by port name')
        for name, spec in pins.items():
            if not isinstance(name, str) or not isinstance(spec, dict):
                raise MacroConfigError('each pin must have a name and an object specification')
            extra = set(spec) - {'direction', 'edge', 'order', 'layer', 'width', 'height', 'offset', 'rect'}
            if extra:
                raise MacroConfigError(f'unknown options for pin {name}: {sorted(extra)}')
            if spec.get('direction', 'inout') not in _DIRECTIONS:
                raise MacroConfigError(f'invalid direction for {name}')
            if 'edge' in spec and spec['edge'] not in _EDGES:
                raise MacroConfigError(f'invalid edge for {name}; expected N/E/S/W')
            if 'layer' in spec and spec['layer'] not in ('met3', 'met4', 'met5'):
                raise MacroConfigError(f'invalid macro pin layer for {name}; expected met3/met4/met5')
            for key in ('width', 'height', 'offset', 'order'):
                if key in spec:
                    _number(spec[key], f'{name}.{key}', positive=key in ('width', 'height'))
            if 'rect' in spec:
                if outline is None:
                    raise MacroConfigError('fixed pin rect requires a fixed outline')
                rect = spec['rect']
                if not isinstance(rect, (list, tuple)) or len(rect) != 4:
                    raise MacroConfigError(f'{name}.rect must be [xmin,ymin,xmax,ymax]')
                rect = [_number(x, f'{name}.rect') for x in rect]
                if rect[0] >= rect[2] or rect[1] >= rect[3]:
                    raise MacroConfigError(f'{name}.rect must have positive dimensions')
                if {'edge', 'offset', 'width', 'height'} & set(spec):
                    raise MacroConfigError(f'{name}.rect cannot be combined with edge/offset/size')
                spec['rect'] = rect
        groups = deepcopy(value.get('groups', []))
        if not isinstance(groups, list):
            raise MacroConfigError('groups must be a list of pin-group objects')
        grouped = set()
        for group in groups:
            if not isinstance(group, dict) or set(group) - {'pins', 'edge', 'symmetric', 'ordered'}:
                raise MacroConfigError('each pin group accepts pins, edge, symmetric and ordered')
            members = group.get('pins')
            if (
                not isinstance(members, list)
                or len(members) < 2
                or not all(isinstance(n, str) and n for n in members)
            ):
                raise MacroConfigError('a pin group requires at least two named pins')
            if len(set(members)) != len(members) or grouped.intersection(members):
                raise MacroConfigError('pin groups must not contain duplicate/overlapping members')
            grouped.update(members)
            if group.get('edge') not in _EDGES:
                raise MacroConfigError('a pin group requires one edge N/E/S/W')
            if not all(isinstance(group.get(k, False), bool) for k in ('symmetric', 'ordered')):
                raise MacroConfigError('group symmetric and ordered must be booleans')
            group.setdefault('symmetric', False)
            orders = []
            for name in members:
                spec = pins.get(name, {})
                if 'edge' in spec and spec['edge'] != group['edge']:
                    raise MacroConfigError(f'group edge conflicts with pin {name}')
                if 'order' in spec:
                    orders.append(spec['order'])
            if any(a >= b for a, b in zip(orders, orders[1:])):
                raise MacroConfigError('individual pin order conflicts with group member order')
        compact = value.get('compact_rings', False)
        if not isinstance(compact, bool):
            raise MacroConfigError('compact_rings must be a boolean')
        return cls(enabled, mode, dict(supplies), pins, outline, groups, pin_grid, compact)

    def as_dict(self):
        value = asdict(self)
        if value['outline'] is not None:
            value['outline'] = list(value['outline'])
        if value['pin_grid'] is None:
            del value['pin_grid']
        if not self.compact_rings:
            del value['compact_rings']
        return {'schema': 'mg.macro/1', **value}


def resolve_interface(netlist: str, config: MacroConfig):
    """Return a flattened macro reference and explicit immutable DUT mapping.

    The top signature gains required ring supplies. Two-terminal GF180 poly
    resistors gain an explicit substrate ground in the generated reference;
    this matches the native three-terminal extracted device, not a new DUT.
    The returned metadata preserves the original input byte-for-byte; callers
    must archive it separately rather than overwrite the DUT source.
    """
    config = MacroConfig.from_dict(config)
    headers = list(re.finditer(r'(?im)^[ \t]*\.subckt[ \t]+([^\r\n]+)(?:\r?\n[ \t]*\+[^\r\n]*)*', netlist))
    if len(headers) != 1:
        raise MacroConfigError('macro generation requires a single flat .subckt')
    match = headers[0]
    tokens = re.sub(r'\r?\n[ \t]*\+', ' ', match.group(0)).split()
    cell, ports = tokens[1], tokens[2:]
    validate_identifier(cell, 'cell name')
    for port in ports:
        validate_identifier(port, 'port name')
    if any('=' in p or p.lower() == 'params:' for p in ports):
        raise MacroConfigError('parameterized .subckt signatures are not supported')
    if len(set(p.casefold() for p in ports)) != len(ports):
        raise MacroConfigError('duplicate or case-ambiguous subcircuit ports')
    actual, added = {}, []
    for role, aliases in (('power', _POWER), ('ground', _GROUND)):
        requested = config.supplies[role]
        exact = next((p for p in ports if p.casefold() == requested.casefold()), None)
        candidates = [p for p in ports if p.casefold() in aliases]
        if exact is None and requested.casefold() in aliases:
            if len(candidates) > 1:
                raise MacroConfigError(f'ambiguous {role} supply ports; configure supplies explicitly')
            exact = candidates[0] if candidates else None
        if exact is None:
            if candidates:
                raise MacroConfigError(f'configured {role} supply does not identify an existing supply port')
            exact = requested
            added.append(exact)
        actual[role] = exact
    macro_ports = ports + added
    unknown = (set(config.pins) | {n for g in config.groups for n in g['pins']}) - set(macro_ports)
    if unknown:
        raise MacroConfigError(f'unknown macro pin overrides: {sorted(unknown)}')
    for role, name in actual.items():
        direction = config.pins.get(name, {}).get('direction', role)
        if direction != role:
            raise MacroConfigError(f'supply pin {name} must retain direction {role}')
    resolved = config.as_dict()
    resolved['supplies'] = actual
    macro_netlist = netlist
    if config.enabled and added:
        signature = '.subckt ' + ' '.join([cell] + macro_ports)
        macro_netlist = netlist[: match.start()] + signature + netlist[match.end() :]
    substrate_connections = []
    if config.enabled:
        lines = []
        for line in macro_netlist.splitlines(keepends=True):
            resistor = re.match(
                r'^[ \t]*(XR\S*)[ \t]+(\S+)[ \t]+(\S+)[ \t]+(ppolyf_u(?:_1k)?)(?=[ \t\r\n]|$)',
                line,
                re.IGNORECASE,
            )
            if resistor:
                line = line[: resistor.start(4)] + actual['ground'] + ' ' + line[resistor.start(4) :]
                substrate_connections.append(
                    {
                        'instance': resistor.group(1),
                        'terminal': 'body',
                        'net': actual['ground'],
                        'model': resistor.group(4),
                    }
                )
            lines.append(line)
        macro_netlist = ''.join(lines)
    return macro_netlist, {
        'schema': 'mg.macro-wrapper/1',
        'cell': cell,
        'original_netlist': netlist,
        'dut_ports': ports,
        'macro_ports': macro_ports if config.enabled else ports,
        'added_supply_ports': added if config.enabled else [],
        'dut_to_macro_ports': {p: p for p in ports},
        'config': resolved,
        'substrate_connections': substrate_connections,
    }


def _device_bbox(ctx):
    from mg.design_context import BoundingBox

    boxes = ctx.placed_boxes()
    if not boxes:
        raise MacroConfigError('macro planning requires placed device geometry')
    return BoundingBox(
        min(b.xmin for b in boxes),
        min(b.ymin for b in boxes),
        max(b.xmax for b in boxes),
        max(b.ymax for b in boxes),
    )


def plan_macro_bounds(ctx, top, pdk, config, router_config=None):
    """Freeze bounds before ANY rail, ring or pin routing-grid snaps."""
    from mg.design_context import BoundingBox
    from mg.macro_guardring import plan_guardring_bounds

    config = MacroConfig.from_dict(config)
    ring = plan_guardring_bounds(ctx, pdk, config)
    if isinstance(ring, (list, tuple)):
        ring = BoundingBox(*ring)
    rules = ctx.rules
    # Pin escape aisle beyond the outer diffusion/metal ring. Include space
    # for complete access-layer/top-metal via stacks and unrelated-net spacing.
    access = getattr(router_config, 'access_layer', 'met3')
    aisle = (
        max(
            rules.via_footprint(access, layer) + 2 * rules.min_spacing(layer)
            for layer in ('met3', 'met4', 'met5')
            if rules.has_layer(layer)
        )
        * 3
    )
    bb = ring.inflate(aisle)
    # Existing device-centered supply rails lie up to 8um outside device boxes.
    reserve = 8.0
    if ((getattr(router_config, 'power', None) or {}).get('ring') or {}).get('sides') == 4:
        from mg.power import ring_reserve  # a 4-sided supply ring must fit inside the frame

        reserve = max(reserve, ring_reserve(ctx, rules, router_config))
    core = _device_bbox(ctx).inflate(reserve)
    bb = BoundingBox(
        min(core.xmin, bb.xmin), min(core.ymin, bb.ymin), max(core.xmax, bb.xmax), max(core.ymax, bb.ymax)
    )
    if config.outline is not None:
        width, height = config.outline
        grid = rules.manufacturing_grid()
        if any(abs(x / grid - round(x / grid)) > 1e-6 for x in (width, height)):
            raise MacroConfigError('fixed outline dimensions must lie on the manufacturing grid')
        # A reported, manufacturing-grid-snapped outline must be reusable
        # exactly despite IEEE subtraction at an off-origin placed frame.
        tolerance = grid * 1e-6
        if width + tolerance < bb.width or height + tolerance < bb.height:
            raise MacroConfigError(
                f'fixed outline too small: requires at least {bb.width:g} x {bb.height:g} um'
            )
        cx, cy = bb.center
        xmin = math.floor((cx - width / 2) / grid) * grid
        ymin = math.floor((cy - height / 2) / grid) * grid
        bb = BoundingBox(xmin, ymin, xmin + width, ymin + height)
    grid = rules.manufacturing_grid()
    if config.outline is None:
        from mg.outline import balanced_bounds

        bb = BoundingBox(*balanced_bounds((bb.xmin, bb.ymin, bb.xmax, bb.ymax), grid))
    ctx.macro_bbox = bb
    return bb


def frame_margin(ctx, pdk, config, router_config=None) -> float:
    """Width in um that the automatic frame adds on each side of the core.

    Asks :func:`plan_macro_bounds` about a square core, so the placer can judge
    the finished outline before any device has a position. The frame is equally
    wide around every core; a small one keeps the rings, and the time to draw
    them, short. The core goes into a copy: ``ctx`` keeps its own placement.
    """
    from dataclasses import replace
    from mg.design_context import BoundingBox

    side = 1.0
    core = {'core': BoundingBox(0.0, 0.0, side, side)}
    probe = replace(ctx, component=None, device_bboxes=core, islands={}, guard_rings={})
    config = replace(MacroConfig.from_dict(config), outline=None)
    return (plan_macro_bounds(probe, None, pdk, config, router_config).width - side) / 2.0


def _snap_pin(ctx, x, y, router_config):
    from mg.router import snap_to_grid

    return snap_to_grid(ctx, x, y, router_config)


def _pin_landing(rules, layer, rect, cx, cy, pitch, bounds):
    """Same-net fill from a pin out to complete via landings on router tracks.

    A broad pin beside a narrow routed via can otherwise leave a same-net notch
    (.02um M3.2a on the RC filter and StrongArm).
    """
    from mg.design_context import BoundingBox

    x0, y0, x1, y1 = rect
    half = max(rules.via_footprint(layer, other) for other in rules.metals) / 2
    counts = [
        math.ceil(max(0, distance - half) / pitch - 1e-9) for distance in (cx - x0, cy - y0, x1 - cx, y1 - cy)
    ]
    return BoundingBox(
        max(rules.snap(cx - counts[0] * pitch - half), bounds.xmin),
        max(rules.snap(cy - counts[1] * pitch - half), bounds.ymin),
        min(rules.snap(cx + counts[2] * pitch + half), bounds.xmax),
        min(rules.snap(cy + counts[3] * pitch + half), bounds.ymax),
    )


def _pin_footprint(rules, layer, access, rect, cx, cy, pitch, bounds):
    """Every box a pin will draw, per metal: conductor, landing and via stack."""
    from mg.design_context import BoundingBox

    boxes = {layer: [BoundingBox(*rect), _pin_landing(rules, layer, rect, cx, cy, pitch, bounds)]}
    if layer != access:
        lo, hi = sorted((rules.metals.index(access), rules.metals.index(layer)))
        half = max(rules.via_footprint(layer, other) for other in rules.metals) / 2
        for metal in rules.metals[lo : hi + 1]:
            boxes.setdefault(metal, []).append(BoundingBox(cx - half, cy - half, cx + half, cy + half))
    return boxes


def _footprints_conflict(rules, a, b):
    """True when two pins of different nets come closer than metal spacing."""
    return any(
        p.inflate(rules.min_spacing(metal) - 1e-6).overlaps(q)
        for metal in set(a) & set(b)
        for p in a[metal]
        for q in b[metal]
    )


def _paired_pins(ctx, bb, config, assignments, membership, router_config):
    """Matching edge offsets for the automatic pins of symmetric net pairs.

    Pins on opposite side edges share the height of the pair's own terminals;
    pins on one horizontal edge sit equally far from the vertical axis. Pins
    with any requested position keep it, and so does their partner.
    """
    from mg.pair_routing import signal_pairs

    if not getattr(router_config, 'balance_pairs', False):
        return {}
    offsets = {}
    for pair in signal_pairs(ctx):
        if any(
            n not in assignments
            or n in membership
            or set(config.pins.get(n, {})) & {'edge', 'offset', 'rect', 'order'}
            for n in pair
        ):
            continue
        points = [ctx.net_to_access.get(n, []) for n in pair]
        if not all(points):
            continue
        edges = [assignments[n][3] for n in pair]
        if set(edges) == {'W', 'E'}:
            ys = [sum(a.y for a in aps) / len(aps) for aps in points]
            offsets.update(dict.fromkeys(pair, sum(ys) / 2 - bb.ymin))
        elif edges[0] == edges[1] and edges[0] in ('N', 'S'):
            xs = [sum(a.x for a in aps) / len(aps) - bb.xmin for aps in points]
            half = (xs[1] - xs[0]) / 2
            offsets.update({pair[0]: bb.width / 2 - half, pair[1]: bb.width / 2 + half})
    return offsets


def _assign_pin(ctx, bb, config, membership, router_config, name):
    """Requested settings, direction, metal layer and edge of one port."""
    rules = ctx.rules
    spec = deepcopy(config.pins.get(name, {}))
    direction = (
        'power'
        if name == config.supplies['power']
        else 'ground'
        if name == config.supplies['ground']
        else spec.get('direction', 'inout')
    )
    if name in config.supplies.values() and spec.get('direction', direction) != direction:
        raise MacroConfigError(f'supply pin {name} has conflicting direction')
    layer = spec.get(
        'layer',
        getattr(router_config, 'supply_rail_layer', 'met5')
        if direction in ('power', 'ground')
        else (
            'met3'
            if 'met3' in getattr(router_config, 'routing_layers', ['met3'])
            else getattr(router_config, 'access_layer', 'met3')
        ),
    )
    if layer not in rules.metals:
        raise MacroConfigError(f'pin {name} requests unavailable layer {layer}')
    if name in membership:
        edge = config.groups[membership[name]]['edge']
    elif 'edge' in spec:
        edge = spec['edge']
    elif direction in ('input', 'power', 'ground', 'output'):
        edge = {'input': 'W', 'output': 'E', 'power': 'N', 'ground': 'S'}[direction]
    else:
        aps = ctx.net_to_access.get(name, [])
        if aps:
            x = sum(a.x for a in aps) / len(aps)
            y = sum(a.y for a in aps) / len(aps)
            edge = min(
                ('W', 'E', 'S', 'N'),
                key=lambda e: {
                    'W': abs(x - bb.xmin),
                    'E': abs(bb.xmax - x),
                    'S': abs(y - bb.ymin),
                    'N': abs(bb.ymax - y),
                }[e],
            )
        else:
            edge = 'W'
    return spec, direction, layer, edge


def _group_members(ctx, config, group, pitch):
    """Pin names of a group along its edge.

    That is the listed order. With ``ordered: false`` the pins follow the
    placed terminals of their nets, so that the routes need not cross. Terminals
    less than a track apart, as in a common-centroid pair, give no order.
    """
    members = group['pins']
    fixed = any(set(config.pins.get(n, {})) & {'offset', 'rect', 'order'} for n in members)
    if group.get('ordered', True) or fixed or not all(ctx.net_to_access.get(n) for n in members):
        return members
    axis = 'x' if group['edge'] in 'NS' else 'y'
    at = {n: sum(getattr(a, axis) for a in ctx.net_to_access[n]) / len(ctx.net_to_access[n]) for n in members}
    placed = sorted(members, key=at.get)
    if any(at[b] - at[a] < pitch for a, b in zip(placed, placed[1:])):
        return members
    return placed


def _symmetric_offsets(rules, members, values, assignments, edge, length, pitch, extra_tracks=0):
    """Complete the offsets of a pin group so that it mirrors about the edge centre."""
    step = 0
    for member in members:
        pspec, _, player, _ = assignments[member]
        if 'rect' in pspec:
            r = pspec['rect']
            size = r[3] - r[1] if edge in ('W', 'E') else r[2] - r[0]
        else:
            size = pspec['height'] if edge in ('W', 'E') else pspec['width']
        # Each landing can extend by one track past the rectangle
        # on either side. Separate the actual metal of paired pins.
        step = max(step, size + 2 * pitch + rules.min_spacing(player))
    step = (math.ceil(step / pitch) + 2 * extra_tracks) * pitch
    for i in range((len(members) + 1) // 2):
        j = len(members) - 1 - i
        a, b = values[i], values[j]
        if i == j:
            if a is not None and abs(a - length / 2) > 1e-7:
                raise MacroConfigError('fixed middle pin contradicts group symmetry')
            values[i] = length / 2
        elif a is not None and b is not None:
            if abs(a + b - length) > 1e-7:
                raise MacroConfigError('fixed pin offsets contradict group symmetry')
        elif a is not None:
            values[j] = length - a
        elif b is not None:
            values[i] = length - b
        else:
            values[i] = rules.snap(length / 2 + (i - (len(members) - 1) / 2) * step)
            values[j] = length - values[i]
    return values


def _pin_rectangle(ctx, bb, spec, edge, layer, width, height, offset, pad, fixed, padded, router_config):
    """Conductor rectangle of a pin at ``offset`` and the routing track it lands on."""
    rules = ctx.rules
    if 'rect' in spec:
        r = spec['rect']
        rect = [bb.xmin + r[0], bb.ymin + r[1], bb.xmin + r[2], bb.ymin + r[3]]
        cx, cy = _snap_pin(ctx, (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2, router_config)
    else:
        perpendicular = width if edge in ('W', 'E') else height
        inset = perpendicular + rules.min_spacing(layer) + pad
        raw = {
            'W': (bb.xmin + inset, bb.ymin + offset),
            'E': (bb.xmax - inset, bb.ymin + offset),
            'S': (bb.xmin + offset, bb.ymin + inset),
            'N': (bb.xmin + offset, bb.ymax - inset),
        }[edge]
        cx, cy = _snap_pin(ctx, *raw, router_config)
        rx, ry = cx, cy
        if 'offset' in spec or padded:
            # Preserve the explicit position while landing the route
            # on a nearby track inside the physical conductor.
            if edge in ('W', 'E'):
                ry = raw[1]
            else:
                rx = raw[0]
        rect = [rx - width / 2, ry - height / 2, rx + width / 2, ry + height / 2]
        if not fixed:
            rect = [rules.snap(x) for x in rect]
            if padded:
                # keep the conductor centred on the pad-grid position:
                # an even number of manufacturing-grid units along it
                mg = rules.manufacturing_grid()
                along_key = 'height' if edge in ('W', 'E') else 'width'
                if along_key not in spec:
                    size = rect[3] - rect[1] if edge in ('W', 'E') else rect[2] - rect[0]
                    half = math.ceil(size / (2 * mg) - 1e-9) * mg
                    c = ry if edge in ('W', 'E') else rx
                    lo, hi = rules.snap(c - half), rules.snap(c + half)
                    if edge in ('W', 'E'):
                        rect[1], rect[3] = lo, hi
                    else:
                        rect[0], rect[2] = lo, hi
    return rect, cx, cy


def _pad_grid_record(rules, bb, edge, rect, access, pitch, requested):
    """Requested and snapped pad-grid position, with any distance to the router track."""
    cx, cy = access
    snapped = (rect[1] + rect[3]) / 2 - bb.ymin if edge in ('W', 'E') else (rect[0] + rect[2]) / 2 - bb.xmin
    shift = abs(((cy if edge in ('W', 'E') else cx) - (bb.ymin if edge in ('W', 'E') else bb.xmin)) - snapped)
    record = {'requested': requested, 'snapped': rules.snap(snapped)}
    if shift > pitch / 2 + 1e-9:
        # router snap would leave the pad grid by more than half a
        # router pitch: the conductor stays on the pad grid.
        record['router_conflict'] = shift
    return record


def plan_pins(ctx, config, router_config=None):
    """Resolve deterministic physical pin rectangles in the placed frame."""
    from mg.design_context import BoundingBox

    config = MacroConfig.from_dict(config)
    bb = getattr(ctx, 'macro_bbox', None)
    if bb is None:
        raise MacroConfigError('macro bounds must be finalized before pin planning')
    rules = ctx.rules
    unknown = (set(config.pins) | {n for g in config.groups for n in g['pins']}) - set(ctx.top_ports)
    if unknown:
        raise MacroConfigError(f'unknown macro pin overrides: {sorted(unknown)}')
    assignments = {}
    from mg.router import grid_params

    _, pitch = grid_params(ctx, router_config)
    groups = [_group_members(ctx, config, group, pitch) for group in config.groups]
    membership = {name: index for index, members in enumerate(groups) for name in members}
    for name in ctx.top_ports:
        assignments[name] = _assign_pin(ctx, bb, config, membership, router_config, name)
    paired = _paired_pins(ctx, bb, config, assignments, membership, router_config)
    # Reserve every explicit constraint first. Automatic pins then search free
    # routing tracks instead of failing on the first uniformly spaced slot.
    pin_grid = config.pin_grid
    pad_requested = {}
    if pin_grid is not None:
        mg = rules.manufacturing_grid()
        if any(abs(v / mg - round(v / mg)) > 1e-6 for v in (pin_grid['pitch'], pin_grid['origin'])):
            raise MacroConfigError('pin_grid pitch and origin must lie on the manufacturing grid')

    def pad_snapped(name):
        """Signal pins placed by edge position take part in the pad grid;
        supply bands and fixed rectangles never do."""
        spec, direction = assignments[name][0], assignments[name][1]
        return pin_grid is not None and 'rect' not in spec and direction not in ('power', 'ground')

    def pad_snap(offset):
        o, k = pin_grid['origin'], pin_grid['pitch']
        return rules.snap(o + round((offset - o) / k) * k)

    tasks = []
    group_intervals = []
    for edge in ('W', 'E', 'S', 'N'):
        names = sorted(
            (n for n in ctx.top_ports if assignments[n][3] == edge),
            key=lambda n: (assignments[n][0].get('order', ctx.top_ports.index(n)), n),
        )
        ordered, included = [], set()
        for name in names:
            if name in included:
                continue
            members = groups[membership[name]] if name in membership else [name]
            ordered.extend(members)
            included.update(members)
        names = ordered
        length = bb.height if edge in ('W', 'E') else bb.width
        for gi, group in enumerate(config.groups):
            if group['edge'] != edge:
                continue
            members = groups[gi]
            # Sufficient conductor extent for any nearest routing track landing.
            # Explicit dimensions remain constraints and can fail if too small.
            for member in members:
                pspec, _, player, _ = assignments[member]
                if 'rect' not in pspec:
                    pad = rules.via_footprint(getattr(router_config, 'access_layer', 'met3'), player)
                    size = max(1.5, pad + pitch + 2 * rules.min_spacing(player))
                    size = math.ceil(size / (2 * rules.manufacturing_grid())) * (
                        2 * rules.manufacturing_grid()
                    )
                    pspec.setdefault('width', size)
                    pspec.setdefault('height', size)

            def fixed_offset(member):
                pspec = assignments[member][0]
                if 'rect' in pspec:
                    r = pspec['rect']
                    return (r[1] + r[3]) / 2 if edge in ('W', 'E') else (r[0] + r[2]) / 2
                return pspec.get('offset')

            values = [fixed_offset(member) for member in members]
            if group['symmetric']:
                tracks = getattr(router_config, "pair_pin_tracks", 0) if len(members) == 2 else 0
                values = _symmetric_offsets(rules, members, values, assignments, edge, length, pitch, tracks)
            else:
                values = [
                    v if v is not None else rules.snap(length * (names.index(member) + 1) / (len(names) + 1))
                    for v, member in zip(values, members)
                ]
            if pin_grid is not None:
                before = list(values)
                values = [pad_snap(v) if pad_snapped(m) else v for v, m in zip(values, members)]
                pad_requested.update({m: b for m, b, v in zip(members, before, values) if pad_snapped(m)})
                if group['symmetric'] and any(
                    abs(values[i] + values[len(values) - 1 - i] - length) > 1e-7 for i in range(len(values))
                ):
                    raise MacroConfigError(
                        'pin_grid snapping breaks the symmetry of a pin group; '
                        'choose a pitch/origin symmetric about the edge centre'
                    )
            if any(a >= b for a, b in zip(values, values[1:])):
                raise MacroConfigError('fixed positions contradict consecutive group pin order')
            group_intervals.append((edge, gi, min(values), max(values)))
            for member, offset in zip(members, values):
                spec = assignments[member][0]
                if 'rect' not in spec:
                    # A center on a half manufacturing-grid step needs an odd
                    # grid-unit dimension; preserve exact symmetry and snap the
                    # conductor edges, not the requested symmetry center.
                    along_dimension = 'height' if edge in ('W', 'E') else 'width'
                    if along_dimension not in config.pins.get(member, {}):
                        grid = rules.manufacturing_grid()
                        units = math.ceil(spec[along_dimension] / grid)
                        parity = round(2 * offset / grid) % 2
                        if units % 2 != parity:
                            units += 1
                        spec[along_dimension] = units * grid
                    if pin_grid is not None and pad_snapped(member):
                        spec['offset'] = offset  # already pad-snapped above
                    else:
                        spec.setdefault('offset', offset)
        tasks.extend((edge, i, n, len(names)) for i, n in enumerate(names))
    # Fixed pins first. Then the supply bands: a band spans its edge and cannot
    # step aside, while a signal pin can search for a slot clear of its via stack.
    tasks.sort(
        key=lambda task: (
            not any(k in assignments[task[2]][0] for k in ('rect', 'offset')),
            assignments[task[2]][1] not in ('power', 'ground'),
            # the two pins of a symmetric pair pick their common position first
            list(paired).index(task[2]) if task[2] in paired else len(paired),
        )
    )
    pins = []
    footprints = []
    for edge, idx, name, count in tasks:
        spec, direction, layer, _ = assignments[name]
        access = getattr(router_config, 'access_layer', 'met3')
        pad = rules.via_footprint(access, layer)
        minimum = max(rules.min_width(layer), math.sqrt(rules.min_area(layer)), pad)
        default_width = default_height = max(1.5, minimum + rules.min_spacing(layer))
        if direction in ('power', 'ground'):
            # Broad perimeter PG shapes intersect multiple top-level PDN
            # straps; a tiny center pad can miss all straps of a legal grid.
            lateral = max(2.0, 2 * rules.min_spacing(layer), pad + rules.min_spacing(layer))
            thickness = max(2.0, minimum + 2 * rules.min_spacing(layer))
            if edge in ('N', 'S'):
                default_width, default_height = bb.width - 2 * lateral, thickness
            else:
                default_width, default_height = thickness, bb.height - 2 * lateral
        width = spec.get('width', default_width)
        height = spec.get('height', default_height)
        fixed = 'rect' in spec or 'offset' in spec
        length = bb.height if edge in ('W', 'E') else bb.width
        desired = spec.get('offset', paired.get(name, length * (idx + 1) / (count + 1)))
        padded = pad_snapped(name)
        if padded:
            if 'offset' in spec:
                pad_requested.setdefault(name, desired)
                desired = pad_snap(desired)
            else:
                pad_requested.setdefault(name, None)
        if 'rect' in spec:
            offsets = [None]
        elif fixed:
            if desired <= 0 or desired >= length:
                raise MacroConfigError(f'pin {name} offset outside macro edge bounds')
            offsets = [desired]
        else:
            offsets = sorted(
                set([desired] + [pitch * k for k in range(1, int(length / pitch))]),
                key=lambda x: (abs(x - desired), x),
            )
            if padded:
                offsets = sorted(
                    {pad_snap(x) for x in offsets if 0 < pad_snap(x) < length},
                    key=lambda x: (abs(x - desired), x),
                )
        chosen = None
        failure = f'pin {name} has no free slot satisfying bounds and spacing'
        for offset in offsets:
            rect, cx, cy = _pin_rectangle(
                ctx, bb, spec, edge, layer, width, height, offset, pad, fixed, padded, router_config
            )
            rb = BoundingBox(*rect)
            if not bb.contains_box(rb):
                failure = f'pin {name} rectangle outside macro bounds/outline'
                continue
            if min(rb.width, rb.height) < minimum - 1e-9:
                failure = f'pin {name} dimensions below minimum landing size {minimum:g}'
                continue
            manufacturing_grid = rules.manufacturing_grid()
            if fixed and any(
                abs(round(x / manufacturing_grid) * manufacturing_grid - x) > 1e-7 for x in rect
            ):
                failure = f'fixed pin {name} rectangle must lie on the manufacturing grid'
                continue
            if not rb.contains_box(BoundingBox(cx - pad / 2, cy - pad / 2, cx + pad / 2, cy + pad / 2)):
                failure = f'fixed pin {name} must enclose a routing-grid via landing'
                continue
            if any(
                previous['layer'] == layer
                and rb.inflate(rules.min_spacing(layer)).overlaps(BoundingBox(*previous['rect']))
                for previous in pins
            ):
                failure = f'pin overlap/spacing conflict for {name}'
                continue
            # Pins on different layers still meet: a met5 supply band has a
            # met3/met4 via stack, and a met3 signal pin must stay clear of it.
            footprint = _pin_footprint(rules, layer, access, rect, cx, cy, pitch, bb)
            if any(_footprints_conflict(rules, footprint, other) for other in footprints):
                failure = f'pin overlap/spacing conflict for {name} (via stack or landing)'
                continue
            along = (
                (rect[1] + rect[3]) / 2 - bb.ymin if edge in ('W', 'E') else (rect[0] + rect[2]) / 2 - bb.xmin
            )
            if any(
                e == edge and membership.get(name) != gi and lo <= along <= hi
                for e, gi, lo, hi in group_intervals
            ):
                failure = f'pin {name} would split a consecutive pin group'
                continue
            chosen = {
                'name': name,
                'net': name,
                'direction': direction,
                'edge': edge,
                'layer': layer,
                'rect': rect,
                'access': [cx, cy],
                'fixed': fixed,
            }
            if name in membership:
                chosen['group'] = membership[name]
            if padded:
                chosen['pin_grid'] = _pad_grid_record(
                    rules, bb, edge, rect, (cx, cy), pitch, pad_requested.get(name)
                )
            break
        if chosen is None:
            raise MacroConfigError(failure)
        pins.append(chosen)
        footprints.append(footprint)
    return sorted(pins, key=lambda p: ctx.top_ports.index(p['name']))


def _pin_stack(pdk, access_layer, layer):
    """Vias between a pin and the access layer; None for a pin on that layer."""
    from glayout import via_stack

    if layer == access_layer:
        return None
    if hasattr(pdk, "via_component"):
        return pdk.via_component(access_layer, layer)
    return via_stack(pdk, access_layer, layer, centered=True)


def _pin_obstacles(ctx, pdk, pin, router_config):
    """All metal of a planned pin as obstacles of its net: conductor, landing and vias."""
    from mg.design_context import BoundingBox, Obstacle
    from mg.macro_guardring import metal_boxes
    from mg.router import grid_params

    rules, layer, rect, (cx, cy) = ctx.rules, pin['layer'], pin['rect'], pin['access']
    _, pitch = grid_params(ctx, router_config)
    landing = _pin_landing(rules, layer, rect, cx, cy, pitch, ctx.macro_bbox)
    metal = [('macro_pin', layer, BoundingBox(*rect)), ('macro_pin_landing', layer, landing)]
    stack = _pin_stack(pdk, getattr(router_config, 'access_layer', 'met3'), layer)
    if stack is not None:
        # The actual stack can have asymmetric pads; register each metal's
        # polygon boxes rather than guess a single equivalent square.
        metal += [('macro_pin_via', name, box) for name, box in metal_boxes(rules, stack, cx, cy)]
    return [
        Obstacle(layer=name, bbox=box, owner='PIN_' + pin['name'], kind=kind, net=pin['name'])
        for kind, name, box in metal
    ]


def add_macro_pins(ctx, top, pdk, config, router_config=None, pins=None):
    """Draw conductors and register actual router terminals before routing."""
    from mg.design_context import Net, PinAccessPoint

    rules = ctx.rules
    if pins is None:
        pins = plan_pins(ctx, config, router_config)
    access_layer = getattr(router_config, 'access_layer', 'met3')
    for pin in pins:
        name, layer, rect = pin['name'], pin['layer'], pin['rect']
        x0, y0, x1, y1 = rect
        metal = tuple(pdk.get_glayer(layer))
        pin['gds_layer'] = list(metal)
        pin['label_layer'] = list(pdk.get_glayer(layer + '_label'))
        pin['pin_layer'] = list(pdk.get_glayer(layer + '_pin'))
        points = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        top.add_polygon(points, layer=metal)
        top.add_polygon(points, layer=tuple(pin['pin_layer']))
        owner = 'PIN_' + name
        cx, cy = pin['access']
        # Filled BEFORE routing; this pad is owned by this net and takes part
        # in routing clearance.
        obstacles = _pin_obstacles(ctx, pdk, pin, router_config)
        landing = obstacles[1].bbox
        top.add_polygon(
            [
                (landing.xmin, landing.ymin),
                (landing.xmax, landing.ymin),
                (landing.xmax, landing.ymax),
                (landing.xmin, landing.ymax),
            ],
            layer=metal,
        )
        stack = _pin_stack(pdk, access_layer, layer)
        if stack is not None:
            top.add_ref(stack).move((cx, cy))
        for obstacle in obstacles:
            ctx.add_obstacle(obstacle)
        terminal = (owner, 'pin')
        net = ctx.nets.setdefault(name, Net(name))
        if terminal not in net.terminals:
            net.terminals.append(terminal)
        # Inward-facing: the first escape step goes INTO the macro, never
        # across the outline or the neighbouring pins.
        ctx.add_access_point(
            PinAccessPoint(
                owner,
                'pin',
                name,
                access_layer,
                cx,
                cy,
                {'W': 0, 'E': 180, 'N': 270, 'S': 90}[pin['edge']],
                width=rules.via_footprint(access_layer, layer),
            )
        )
    return pins


def prepare_macro(ctx, top, pdk, config, router_config=None):
    """Populate the finalized macro frame for one placement attempt."""
    from mg.macro_guardring import add_macro_guardrings

    config = MacroConfig.from_dict(config)
    if not config.enabled:
        return None
    if getattr(ctx, 'macro_bbox', None) is None:
        plan_macro_bounds(ctx, top, pdk, config, router_config)
    # A ring contact can step aside, a pin cannot: plan the pins before the
    # rings, and draw them after. The router ties its choices in drawing order.
    pins = plan_pins(ctx, config, router_config)
    reserved = [o for pin in pins for o in _pin_obstacles(ctx, pdk, pin, router_config)]
    rings = add_macro_guardrings(ctx, top, pdk, config, router_config, reserved)
    pins = add_macro_pins(ctx, top, pdk, config, router_config, pins)
    bb = ctx.macro_bbox
    result = {
        'schema': 'mg.macro-interface/1',
        'cell': ctx.name,
        'bounds': [bb.xmin, bb.ymin, bb.xmax, bb.ymax],
        'pins': pins,
        'supplies': dict(config.supplies),
        'guardrings': rings,
        'config': config.as_dict(),
        'timing_status': 'NOT RUN',
    }
    ctx.macro_interface = result
    return result


def label_macro_pins(ctx, top, pdk):
    """Label the resolved physical pins, after final connectivity verification."""
    interface = getattr(ctx, 'macro_interface', None) or {}
    for pin in interface.get('pins', []):
        x0, y0, x1, y1 = pin['rect']
        top.add_label(
            text=pin['name'], position=((x0 + x1) / 2, (y0 + y1) / 2), layer=tuple(pin['label_layer'])
        )
