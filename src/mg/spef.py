"""Strict routed-SPEF subset with SI units and explicit coupling endpoints.

Supports distributed D_NET/CONN/CAP/RES emitted by the pinned OpenRCX flow.
Missing aggressors are errors; a quiet-digital assumption is never implicit.
"""

import collections
import math
import re


def parse_spef(text):
    units = {}
    for quantity, scales in [('R', {'OHM': 1, 'KOHM': 1e3}), ('C', {'F': 1, 'PF': 1e-12, 'FF': 1e-15})]:
        m = re.search(r'^\*' + quantity + r'_UNIT\s+(\S+)\s+(\S+)\s*$', text, re.M)
        if not m or m[2] not in scales:
            raise ValueError('unsupported SPEF units')
        units[quantity] = float(m[1]) * scales[m[2]]
        if not math.isfinite(units[quantity]) or units[quantity] <= 0:
            raise ValueError('invalid SPEF units')
    names = {}
    for key, value in re.findall(r'^\*(\d+) ([^\s]+)\s*$', text, re.M):
        if key in names:
            raise ValueError('duplicate SPEF name map entry')
        names[key] = value

    def expand(token):
        def replace(m):
            if m[1] not in names:
                raise ValueError('unknown SPEF name map identifier ' + m[0])
            return names[m[1]]

        return re.sub(r'\*(\d+)', replace, token)

    nets = {}
    for block in re.findall(r'^\*D_NET[^\n]*\n.*?^\*END\s*$', text, re.M | re.S):
        lines = block.splitlines()
        h = lines[0].split()
        if len(h) != 3:
            raise ValueError('invalid D_NET record')
        name = expand(h[1])
        n = dict(name=name, capacitance=float(h[2]) * units['C'], connections=[], caps=[], res=[])
        if not math.isfinite(n['capacitance']) or n['capacitance'] < 0:
            raise ValueError('invalid net capacitance')
        section = None
        for line in lines[1:]:
            f = line.split()
            if not f:
                continue
            if f[0] in ('*CONN', '*CAP', '*RES', '*END'):
                section = f[0]
                continue
            if section == '*CONN':
                if len(f) < 3 or f[0] not in ('*I', '*P') or f[2] not in ('I', 'O', 'B'):
                    raise ValueError('unsupported connection record')
                n['connections'].append(
                    dict(
                        kind=f[0][1:],
                        node=expand(f[1]),
                        direction=f[2],
                        cell=f[f.index('*D') + 1] if '*D' in f else None,
                    )
                )
            elif section == '*CAP':
                if len(f) not in (3, 4):
                    raise ValueError('unsupported cap record')
                n['caps'].append(
                    (expand(f[1]), expand(f[2]) if len(f) == 4 else None, float(f[-1]) * units['C'])
                )
            elif section == '*RES':
                if len(f) != 4:
                    raise ValueError('unsupported resistor record')
                n['res'].append((expand(f[1]), expand(f[2]), float(f[3]) * units['R']))
            else:
                raise ValueError('unsupported SPEF section')
        if name in nets:
            raise ValueError('duplicate net')
        if any(v <= 0 or not math.isfinite(v) for _, _, v in n['res']):
            raise ValueError('invalid resistance')
        if any(v < 0 or not math.isfinite(v) for _, _, v in n['caps']):
            raise ValueError('invalid capacitance')
        nets[name] = n
    if len(nets) != len(re.findall(r'^\*D_NET\s', text, re.M)):
        raise ValueError('unterminated SPEF network')
    for name, net in nets.items():
        graph = collections.defaultdict(set)
        for a, b, _ in net['res']:
            graph[a].add(b)
            graph[b].add(a)
        terminals = {c['node'] for c in net['connections']}
        if not terminals:
            raise ValueError('network has no terminal: ' + name)
        todo = [next(iter(terminals))]
        seen = set(todo)
        while todo:
            for nxt in graph[todo.pop()] - seen:
                seen.add(nxt)
                todo.append(nxt)
        if not (terminals | set(graph)) <= seen:
            raise ValueError('disconnected SPEF terminal graph: ' + name)
        if any(a not in seen for a, b, v in net['caps'] if b is None):
            raise ValueError('floating capacitor node: ' + name)
    design = re.search(r'^\*DESIGN "([^"]+)"', text, re.M)
    if not design or not nets:
        raise ValueError('SPEF design/network missing')
    return dict(units=units, nets=nets, design=design[1])


def emit_network(network, selected_nets, external_nodes=None):
    """Return native SPICE R/C rows and original-to-SPICE node bindings.

    External coupling nodes must be bound to real driven circuit nodes by the
    caller. Coupling mirrored in two D_NET blocks is emitted exactly once.
    """
    external = dict(external_nodes or {})
    nodes = {}
    lines = []
    if any(not re.fullmatch(r'[A-Za-z0-9_.$]+', n) for n in external.values()):
        raise ValueError('unsafe external SPICE node')
    selected = list(selected_nets)
    if len(selected) != len(set(selected)):
        raise ValueError('duplicate selected net')
    if any(n not in network['nets'] for n in selected):
        raise ValueError('selected SPEF net missing')

    def node(n):
        if n is None:
            return 'vss'
        if n in external:
            return external[n]
        if n not in nodes:
            candidate = 'rc' + str(len(nodes))
            while candidate in external.values() or candidate in nodes.values():
                candidate += 'x'
            nodes[n] = candidate
        return nodes[n]

    selected_nodes = set(external)
    for name in selected:
        n = network['nets'][name]
        selected_nodes.update(c['node'] for c in n['connections'])
        for a, b, _ in n['res']:
            selected_nodes.update((a, b))
        selected_nodes.update(a for a, b, _ in n['caps'] if b is None)
        for c in n['connections']:
            node(c['node'])
    coupling = {}
    for name in selected:
        n = network['nets'][name]
        for a, b, v in n['res']:
            lines.append(f'Rroute{len(lines)} {node(a)} {node(b)} {v:.15g}')
        for a, b, v in n['caps']:
            if not v:
                continue
            if b is not None:
                pair = tuple(sorted((a, b)))
                if pair in coupling:
                    if not math.isclose(coupling[pair], v, rel_tol=1e-6, abs_tol=1e-24):
                        raise ValueError('inconsistent mirrored coupling')
                    continue
                coupling[pair] = v
                for endpoint in (a, b):
                    if endpoint not in selected_nodes:
                        raise ValueError('unresolved coupling aggressor: ' + endpoint)
            lines.append(f'Croute{len(lines)} {node(a)} {node(b)} {v:.15g}')
    return lines, {**nodes, **external}
