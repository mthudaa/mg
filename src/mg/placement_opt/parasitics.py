"""Account for explicit parasitics in a flattened extraction, in SI units."""

from __future__ import annotations

import math
import re


class ParasiticError(ValueError):
    """The extraction cannot support a comparable R/C objective."""


_NUMBER = re.compile(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpfa])?(?:ohm|farad|f)?', re.I)
_UNITS = {
    '': 1.0,
    't': 1e12,
    'g': 1e9,
    'meg': 1e6,
    'k': 1e3,
    'm': 1e-3,
    'u': 1e-6,
    'n': 1e-9,
    'p': 1e-12,
    'f': 1e-15,
    'a': 1e-18,
}


def logical_lines(text):
    lines = []
    for raw in text.splitlines():
        line = re.split(r'[$;]', raw, maxsplit=1)[0].strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not lines:
                raise ParasiticError('orphan SPICE continuation')
            lines[-1] += ' ' + line[1:].strip()
        else:
            lines.append(line)
    return lines


def _value(token):
    match = _NUMBER.fullmatch(token)
    if not match:
        raise ParasiticError(f'unresolved or unsupported passive value: {token!r}')
    value = float(match[1]) * _UNITS[(match[2] or '').lower()]
    if not math.isfinite(value) or value < 0:
        raise ParasiticError('passive values must be finite and nonnegative')
    return value


def summarize_pex(
    text, schematic, supplies=('0', 'gnd', 'vss', 'vdd', 'vsubs'), known_nets=(), *, moment_ports=()
):
    """Sum primitive R/C only; native X-model intentional passives are excluded.

    Primitive passives in the source schematic make provenance ambiguous and
    are rejected. A flattened top is required: model/subcircuit definitions
    cannot silently multiply the objective. Each capacitor contributes once
    to the global total and to both endpoint load summaries. Optional port
    moments assume an ideal step at that port and all other nets quiet.
    """
    source = logical_lines(schematic)
    if any(line[0].lower() in 'rc' for line in source):
        raise ParasiticError(
            'intentional primitive R/C provenance is ambiguous; use native PDK passive models'
        )
    lines = logical_lines(text)
    if sum(line.lower().startswith('.subckt ') for line in lines) != 1:
        raise ParasiticError('parasitic metrics require one flattened top subcircuit')
    if sum(line.lower().startswith('.ends') for line in lines) != 1:
        raise ParasiticError('incomplete extracted subcircuit')
    quiet = {n.lower() for n in supplies} | {'0'}
    resistance = capacitance = coupling = 0.0
    nr = nc = 0
    per_node, caps, resistors = {}, [], []
    inside = False
    seen = set()
    for line in lines:
        fields = line.split()
        name = fields[0].lower()
        if name == '.subckt':
            inside = True
            continue
        if name == '.ends':
            inside = False
            continue
        if name[0] not in 'rc':
            continue
        if not inside or len(fields) != 4 or name in seen:
            raise ParasiticError('ambiguous, duplicate, or nonnumeric extracted passive')
        seen.add(name)
        value = _value(fields[3])
        a, b = fields[1].lower(), fields[2].lower()
        if a == b:
            raise ParasiticError('self-connected extracted passive is not valid RC evidence')
        if name[0] == 'r':
            resistance += value
            nr += 1
            resistors.append((a, b, value))
        else:
            capacitance += value
            nc += 1
            for n in (a, b):
                per_node[n] = per_node.get(n, 0.0) + value
            caps.append((a, b, value))
    if not nr or not nc or resistance <= 0 or capacitance <= 0:
        raise ParasiticError(
            'full RC extraction must deliver positive interconnect resistance and capacitance'
        )
    if not math.isfinite(resistance + capacitance):
        raise ParasiticError('nonfinite total parasitics')
    # Full-RC node names change with placement. Correspondence comes from
    # resistor connectivity to exact schematic anchors, never name prefixes.
    anchors = {n.lower() for n in known_nets} | quiet
    for line in source:
        fields = line.split()
        if fields[0].lower() == '.subckt':
            anchors.update(n.lower() for n in fields[2:] if '=' not in n)
    parent = {}

    def find(n):
        parent.setdefault(n, n)
        root = n
        while parent[root] != root:
            root = parent[root]
        while parent[n] != n:
            nxt = parent[n]
            parent[n] = root
            n = nxt
        return root

    for a, b, _ in resistors:
        parent[find(a)] = find(b)
    for a, b, _ in caps:
        find(a)
        find(b)
    components = {}
    for n in parent:
        components.setdefault(find(n), set()).add(n)
    mapping, conflicts = {}, []
    for nodes in components.values():
        labels = nodes & anchors
        if len(labels) == 1:
            label = next(iter(labels))
            mapping.update({n: label for n in nodes})
        elif len(labels) > 1:
            conflicts.append(sorted(labels))
    per_net = {}
    per_net_r = {}
    unmapped_r = 0.0
    for a, b, value in resistors:
        la, lb = mapping.get(a), mapping.get(b)
        if la is not None and la == lb:
            per_net_r[la] = per_net_r.get(la, 0.0) + value
        else:
            unmapped_r += value
    unclassified_coupling = 0.0
    for a, b, value in caps:
        la, lb = mapping.get(a), mapping.get(b)
        for net in {la, lb} - {None}:
            per_net[net] = per_net.get(net, 0.0) + value
        if la is None or lb is None:
            unclassified_coupling += value
        elif la != lb and la not in quiet and lb not in quiet:
            coupling += value
    extra = {}
    if moment_ports:
        if conflicts:
            raise ParasiticError('ambiguous PEX port correspondence')
        extra['port_moments_s'] = _port_moments(moment_ports, mapping, resistors, caps)
    return {
        **extra,
        'resistance_ohm': resistance,
        'capacitance_f': capacitance,
        'coupling_f': coupling,
        'resistor_count': nr,
        'capacitor_count': nc,
        'per_node_capacitance_f': dict(sorted(per_node.items())),
        'per_net_capacitance_f': dict(sorted(per_net.items())),
        'node_to_net': mapping,
        'per_net_resistance_ohm': dict(sorted(per_net_r.items())),
        'unmapped_resistance_ohm': unmapped_r,
        'mapping_conflicts': conflicts,
        'unclassified_capacitance_f': unclassified_coupling,
        'unmapped_nodes': sorted(set(parent) - set(mapping)),
        'accounting': 'flat primitive extracted R/C; native X-model devices excluded',
        'resistance_note': 'sum of extracted segments, not equivalent circuit resistance',
    }


def _port_moments(ports, mapping, resistors, caps):
    """Worst first moment on each driven wire, including loops and parallel R.

    With the port clamped and its DC gain unity throughout that component,
    solve G*tau = C*1 on the other nodes. Same-net capacitors cancel. No
    transistor, external load or driver model is included in this diagnostic.
    """
    from collections import defaultdict
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.linalg import spsolve

    ports = {p.lower() for p in ports}
    edges = defaultdict(list)
    loads = defaultdict(float)
    for a, b, resistance in resistors:
        port = mapping.get(a)
        if port in ports:
            edges[port].append((a, b, resistance))
    for a, b, capacitance in caps:
        if mapping.get(a) != mapping.get(b):
            loads[a] += capacitance
            loads[b] += capacitance

    moments = {}
    for port in sorted(ports):
        if mapping.get(port) != port:
            raise ParasiticError(f'incomplete signal port RC coverage for {port}')
        # Contract true shorts before constructing the conductance matrix.
        parent = {port: port}

        def root(node):
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for a, b, resistance in edges[port]:
            u, v = root(a), root(b)
            if resistance == 0:
                parent[u] = v
        nodes = sorted({root(n) for n in parent} - {root(port)})
        if not nodes:
            moments[port] = 0.0
            continue
        indices = {n: i for i, n in enumerate(nodes)}
        rhs = np.zeros(len(nodes))
        for n in parent:
            index = indices.get(root(n))
            if index is not None:
                rhs[index] += loads[n]
        rows, cols, data = [], [], []
        for a, b, resistance in edges[port]:
            u, v = indices.get(root(a)), indices.get(root(b))
            if u == v:
                continue
            g = 1.0 / resistance
            for i, j in ((u, v), (v, u)):
                if i is not None:
                    rows.append(i)
                    cols.append(i)
                    data.append(g)
                    if j is not None:
                        rows.append(i)
                        cols.append(j)
                        data.append(-g)
        matrix = coo_matrix((data, (rows, cols)), shape=(len(nodes), len(nodes))).tocsc()
        solution = spsolve(matrix, rhs)
        if not np.all(np.isfinite(solution)) or np.any(solution < 0):
            raise ParasiticError(f'invalid RC moment for {port}')
        moments[port] = float(max(solution))
    return moments
