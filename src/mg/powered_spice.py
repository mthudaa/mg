"""Strict structural powered-Verilog to logical-SPICE export.

Named instance pins are ordered by authoritative schematic library headers.
Unsupported behavioral expressions, missing definitions and incomplete pins
are errors. Layout-extracted SPICE is never an input to this translation.
"""

from __future__ import annotations
import re

ID = r'(?:\\[^\s]+|[A-Za-z_$][A-Za-z0-9_$]*)'
NET = r'(?:\\[^\s]+|[A-Za-z_$][A-Za-z0-9_$]*(?:\[\d+\])?)'


def _clean(text):
    return re.sub(r'/\*.*?\*/|//[^\n]*', '', text, flags=re.S)


def _name(text):
    value = text.strip().removeprefix('\\')
    if not value or any(c.isspace() for c in value):
        raise ValueError('invalid structural identifier')
    return value


def subcircuits(text):
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith('+') and lines:
            lines[-1] += ' ' + line.lstrip()[1:].strip()
        else:
            lines.append(line)
    result = {}
    current = None
    body = []
    for line in lines:
        f = line.strip().split()
        if f and f[0].lower() == '.subckt':
            if current is not None:
                raise ValueError('nested SPICE definitions')
            current = f[1]
            ports = []
            for token in f[2:]:
                if '=' in token or token.lower() == 'params:':
                    break
                ports.append(token)
            body = [line]
        elif current is not None:
            body.append(line)
            if f and f[0].lower() == '.ends':
                result[current.lower()] = dict(name=current, ports=ports, text='\n'.join(body))
                current = None
    if current is not None:
        raise ValueError('unterminated SPICE definition')
    return result


def verilog_to_spice(verilog, libraries, *, top, pin_defaults=None, port_directions=None):
    text = _clean(verilog)
    modules = list(re.finditer(r'\bmodule\s+(' + ID + r')\s*\((.*?)\)\s*;(.*?)\bendmodule\b', text, re.S))
    if len(modules) != 1 or _name(modules[0][1]) != top:
        raise ValueError('expected exactly one powered logical top module')
    match = modules[0]
    header = [_name(x) for x in match[2].split(',') if x.strip()]
    definitions = {}
    for lib in libraries:
        for k, d in subcircuits(lib).items():
            if k in definitions and re.sub(r'\s+', ' ', definitions[k]['text']) != re.sub(
                r'\s+', ' ', d['text']
            ):
                raise ValueError(f'conflicting schematic definition {k}')
            definitions[k] = d
    widths = {}
    instances = []
    aliases = []
    omitted = []
    for statement in match[3].split(';'):
        s = statement.strip()
        if not s:
            continue
        decl = re.fullmatch(
            r'(input|output|inout|wire|tri)\s+(?:wire\s+)?(?:\[(\d+)\s*:\s*(\d+)\]\s*)?(.+)', s, re.S
        )
        if decl:
            for value in decl[4].split(','):
                n = _name(value)
                widths[n] = (int(decl[2]), int(decl[3])) if decl[2] is not None else None
            continue
        assignment = re.fullmatch(r'assign\s+(' + NET + r')\s*=\s*(' + NET + r')', s, re.S)
        if assignment:
            aliases.append((_name(assignment[1]), _name(assignment[2])))
            continue
        instance = re.fullmatch('(' + ID + r')\s+(' + ID + r')\s*\((.*)\)', s, re.S)
        if not instance:
            raise ValueError('unsupported powered-netlist statement: ' + s[:120])
        cell, inst = _name(instance[1]), _name(instance[2])
        args = instance[3].strip()
        connections = {}
        position = 0
        while position < len(args):
            m = re.match(r'\s*\.\s*(' + ID + r')\s*\(\s*(' + NET + r')\s*\)\s*(?:,|$)', args[position:], re.S)
            if not m:
                raise ValueError(
                    f'{inst}: unsupported connection expression near ' + args[position : position + 80]
                )
            pin, node = _name(m[1]), _name(m[2])
            if pin in connections:
                raise ValueError(f'{inst}: duplicate named port')
            connections[pin] = node
            position += m.end()
        definition = definitions.get(cell.lower())
        if definition is None:
            raise ValueError(f'missing schematic definition {cell}')
        for missing, related in (pin_defaults or {}).get(cell, {}).items():
            if missing not in connections:
                # A cell that does not declare the well pin (e.g. an endcap
                # with only VDD/VSS) has nothing to connect: skip the alias.
                if missing not in definition['ports']:
                    continue
                if related not in connections:
                    raise ValueError(f'{inst}: invalid explicit well pin alias')
                connections[missing] = connections[related]
        for missing in set(definition['ports']) - set(connections):
            if (port_directions or {}).get(cell, {}).get(missing) == 'output':
                connections[missing] = f'_mbg_nc_{inst}_{missing}'
                omitted.append(inst + '.' + missing)
        if set(connections) != set(definition['ports']):
            raise ValueError(f'{inst}: named ports differ from schematic definition')
        instances.append((cell, inst, definition, connections))
    ports = []
    for name in header:
        if name not in widths:
            raise ValueError('undeclared top port ' + name)
        width = widths[name]
        if width is None:
            ports.append(name)
        else:
            a, b = width
            ports += [f'{name}[{i}]' for i in range(a, b + (-1 if a > b else 1), -1 if a > b else 1)]
    parent = {}

    def find(n):
        while n in parent:
            n = parent[n]
        return n

    for a, b in aliases:
        a, b = find(a), find(b)
        if a == b:
            continue
        if a in ports and b in ports:
            raise ValueError('aliased external ports need an explicit interface adapter')
        preferred = a if a in ports else b if b in ports else min(a, b)
        parent[b if preferred == a else a] = preferred
    body = []
    for cell, inst, d, connections in instances:
        body.append('X' + inst + ' ' + ' '.join(find(connections[p]) for p in d['ports']) + ' ' + d['name'])
    # Include all provided schematic definitions, including transitive DUTs and
    # official empty physical filler cells. Never invent an unknown definition.
    output = '* Logical schematic exported from powered Verilog and source libraries.\n'
    output += '\n\n'.join(d['text'] for d in definitions.values())
    output += f'\n\n.subckt {top} ' + ' '.join(ports) + '\n' + '\n'.join(body) + f'\n.ends {top}\n'
    return output, dict(
        origin='powered logical Verilog + schematic libraries',
        instances=len(instances),
        explicit_well_aliases=pin_defaults or {},
        omitted_outputs=omitted,
        node_aliases={n: find(n) for n in parent},
        top=top,
        ports=ports,
        library_definitions=len(definitions),
    )
