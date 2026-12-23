"""Explicit flattening of parameterized PDK subcircuits. Never execute SPICE control statements."""

import ast
import hashlib
import math
from pathlib import Path
import operator
import re

from mg.spice_parser import _logical_lines

_SCALE = dict(t=1e12, g=1e9, meg=1e6, k=1e3, m=1e-3, u=1e-6, n=1e-9, p=1e-12, f=1e-15)
_SUFFIX = re.compile(r"(?<![\w.])(\d+(?:\.\d*)?|\.\d+)(meg|[tgkmunpf])\b")
_ASSIGN = re.compile(r"""([a-z_]\w*)\s*=\s*(\{[^{}]*\}|'[^']*'|"[^"]*"|\S+)""")
_OP = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def read_hierarchy(source, *, snapshots=None):
    """Resolve local schematic files only, without delegating includes to SPICE."""
    from mg.output_paths import _contained_path, _reject_secrets

    source = Path(source).expanduser()
    if ".." in source.parts:
        raise ValueError("Parent traversal is not allowed in schematic paths")
    source = source.absolute()
    _reject_secrets(source.resolve())
    root = source.resolve().parent
    files = {}
    remaining = 16 * 1024 * 1024

    def read(path, stack):
        nonlocal remaining
        _reject_secrets(path)
        if path.is_symlink():
            raise ValueError("Symbolic links are not supported in schematic includes")
        path = _contained_path(root, path)
        if path in stack or len(stack) >= 32:
            raise ValueError(f"Cyclic or excessive schematic includes at {path.name}")
        if not path.is_file() or path.suffix.lower() not in {".spice", ".sp", ".spi", ".ckt", ".cir", ".inc"}:
            raise ValueError(f"Missing or unsupported SPICE file {path.name}")
        if path.stat().st_size > remaining:
            raise ValueError("Combined schematic sources exceed 16 MiB")
        data = path.read_bytes()
        remaining -= len(data)
        relative = path.relative_to(root).as_posix()
        fingerprint = hashlib.sha256(data).hexdigest()
        if files.setdefault(relative, fingerprint) != fingerprint:
            raise ValueError(f"Schematic changed while reading {relative}")
        if snapshots is not None:
            snapshots[relative] = data
        lines = []
        for raw in data.decode("utf-8-sig").splitlines():
            if not re.match(r"^\s*\.inc(?:lude)?\b", raw, re.I):
                lines.append(raw)
                continue
            match = re.fullmatch(
                r"""\s*\.inc(?:lude)?\s+(?:"([^"]+)"|'([^']+)'|([^\s'";$]+))\s*(?:[;$].*)?""", raw, re.I
            )
            if not match:
                raise ValueError(f"Invalid include statement in {path.name}")
            child = Path(next(token for token in match.groups() if token))
            if child.is_absolute() or ".." in child.parts or "\\" in str(child):
                raise ValueError("Only relative schematic includes below the source directory are allowed")
            lines.append(read(path.parent / child, (*stack, path)))
        return "\n".join(lines)

    return read(source, ()), files


def evaluate(expression, scope):
    expr = expression.strip().lower()
    if expr and expr[0] in "{'\"" and expr[-1] == {"{": "}", "'": "'", '"': '"'}[expr[0]]:
        expr = expr[1:-1].strip()
    if not expr or len(expr) > 512:
        raise ValueError("invalid parameter expression length")
    expr = _SUFFIX.sub(lambda m: str(float(m[1]) * _SCALE[m[2]]), expr)

    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in scope:
            return scope[node.id]
        if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            return visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if isinstance(node, ast.BinOp) and type(node.op) in _OP:
            return _OP[type(node.op)](visit(node.left), visit(node.right))
        raise ValueError(f"unresolved or unsupported parameter: {expression}")

    try:
        value = visit(ast.parse(expr, mode="eval").body)
    except (SyntaxError, ArithmeticError, RecursionError) as exc:
        raise ValueError("invalid arithmetic in SPICE parameter") from exc
    if not math.isfinite(value):
        raise ValueError("nonfinite parameter")
    return value


def fields(line):
    marker = re.search(r"\bparams\s*:|\b[a-z_]\w*\s*=", line)
    if not marker:
        return line.split(), {}
    rest = re.sub(r"^params\s*:\s*", "", line[marker.start() :])
    params = {}
    while rest:
        match = _ASSIGN.match(rest)
        if not match or match[1] in params:
            raise ValueError("invalid or duplicate assignment: " + rest[:80])
        params[match[1]] = match[2]
        rest = rest[match.end() :].strip()
    return line[: marker.start()].split(), params


def flatten(
    text,
    top,
    models,
    *,
    aliases=None,
    micron_output=False,
    micron_input=False,
    fingers=None,
    kinds=None,
    hierarchy=None,
):
    """Expand the selected design, preserving leaf connectivity and instance origins.

    A model alias is an explicit translation to a technology device, never
    an inference from the name of the circuit. Pin order stays positional.
    """
    models = {name.lower(): name for name in models}
    aliases = aliases or {}
    if aliases.keys() & models.keys():
        raise ValueError("model aliases cannot override PDK devices")
    if any(target.lower() not in models for target in aliases.values()):
        raise ValueError("model alias targets an unknown device")

    def numeric(expr, scope):
        if micron_input and _SUFFIX.search(expr.lower()):
            raise ValueError("use --spice-units si for dimensions with SI suffixes")
        return evaluate(expr, scope)

    cells, globals_, headers = {}, {}, {}
    current = None
    ended = False
    for line in _logical_lines(text):
        fields_, params = fields(line.lower())
        if ended or not fields_:
            raise ValueError("misplaced assignment or content after .end")
        op = fields_[0]
        if op == ".subckt" and current is None and len(fields_) >= 3:
            current = fields_[1]
            if (
                current in cells
                or current in models
                or current in aliases
                or len(set(fields_[2:])) != len(fields_[2:])
            ):
                raise ValueError("duplicate subcircuit, model collision or repeated port")
            if any("__" in pin or pin == "0" for pin in fields_[2:]):
                raise ValueError("reserved hierarchy separator or ground in formal port")
            headers[current] = line.split()[1 : len(fields_)]
            cells[current] = (fields_[2:], params, [])
        elif op == ".ends" and current and not params and fields_[1:] in ([], [current]):
            current = None
        elif op == ".param" and len(fields_) == 1 and params:
            target = cells[current][1] if current else globals_
            for key, value in params.items():
                if key in target:
                    raise ValueError("duplicate parameter " + key)
                target[key] = value if current else numeric(value, target)
        elif op.startswith(("x", "m", "q", "r", "c")) and current and len(fields_) >= 3:
            cells[current][2].append((fields_, params))
        elif fields_ == [".end"] and not current and not params:
            ended = True
        else:
            raise ValueError("unsupported statement or misplaced directive: " + op)
    top = top.lower()
    if top == "auto" and top not in cells:
        children = {
            args[-1] for _, _, instances in cells.values() for args, _ in instances if args[0].startswith("x")
        }
        roots = cells.keys() - children
        if len(roots) != 1:
            raise ValueError("Expected one top-level subcircuit. Specify --top explicitly.")
        top = next(iter(roots))
    if current or top not in cells:
        raise ValueError("unterminated or unknown top")
    header = headers[top] if kinds else [top, *cells[top][0]]
    output = [".subckt " + " ".join(header)]
    origins = {}
    budget = 10000

    def expand(cell, actual, overrides, stack, path):
        nonlocal budget
        if cell in stack or len(stack) >= 32:
            raise ValueError("recursive or excessive hierarchy")
        pins, defaults, instances = cells[cell]
        if len(pins) != len(actual) or overrides.keys() - defaults.keys():
            raise ValueError("bad port count or parameter override for " + cell)
        scope = dict(globals_)
        for name, expr in defaults.items():
            scope[name] = overrides[name] if name in overrides else numeric(expr, scope)
        mapping = dict(zip(pins, actual))
        if hierarchy is not None:
            record = dict(
                cell=cell,
                path="/".join(path),
                pins=mapping,
                parameters=scope,
                ports=headers[cell][1:],
                children=[],
                leaves=[],
            )
            hierarchy.append(record)
        seen = set()
        for args, params in instances:
            budget -= 1
            if budget < 0:
                raise ValueError("instance expansion budget exceeded")
            inst, *nodes, model = args
            if inst in seen or any("__" in n for n in [inst, *nodes]):
                raise ValueError("duplicate instance or reserved hierarchy separator")
            seen.add(inst)
            nets = [mapping.get(n, "__".join([*path, n]) if n != "0" else n) for n in nodes]
            values = {k: numeric(v, scope) for k, v in params.items()}
            if not inst.startswith("x") and model in cells:
                raise ValueError("subcircuit calls require an X instance")
            if model in cells:
                if hierarchy is not None:
                    record["children"].append(dict(instance=inst, path="/".join([*path, inst]), nodes=nodes))
                expand(model, nets, values, stack + [cell], path + [inst])
            elif model in models or model in aliases:
                model = models[aliases.get(model, model).lower()]
                if not inst.startswith("x"):
                    allowed = {"m": ("nmos", "pmos"), "q": ("bjt",), "r": ("res",), "c": ("cap",)}
                    if not kinds or kinds.get(model) not in allowed[inst[0]]:
                        raise ValueError(f"{inst} incompatible with physical device {model}")
                    if inst.startswith("m") and len(nodes) != 4:
                        raise ValueError(f"{inst} requires four MOS terminals")
                if fingers and model in fingers:
                    canonical = fingers[model]
                    other = "ng" if canonical == "nf" else "nf"
                    if other in values:
                        if canonical in values:
                            raise ValueError(f"{inst} has both nf and ng")
                        values[canonical] = values.pop(other)
                leaf = inst if inst.startswith("x") else "x" + inst
                name = "__".join([leaf, *path])
                if name in origins:
                    raise ValueError("duplicate instance after model translation: " + name)
                origins[name] = "/".join([*path, inst])
                tokens = [name, *nets, model]
                for key, value in values.items():
                    if key in ("w", "l", "r_width", "r_length", "c_width", "c_length"):
                        um = value if micron_input else value * 1e6
                        suffix = "" if micron_output else "u"
                        tokens.append(f"{key}={um:.14g}{suffix}")
                    else:
                        tokens.append(f"{key}={value:.14g}")
                output.append(" ".join(tokens))
                if hierarchy is not None:
                    record["leaves"].append(
                        dict(instance=leaf, nodes=nodes, model=model, params=tokens[2 + len(nets) :])
                    )
            else:
                raise ValueError("unknown model or subcircuit " + model)

    expand(top, header[1:], {}, [], [])
    if not origins:
        raise ValueError("hierarchy contains no physical devices")
    return "\n".join([*output, ".ends", ""]), origins


def for_profile(text, top, profile, model_map=None, units="native", *, components=None, hierarchy=None):
    """Lower a local hierarchy into the validated physical SPICE dialect."""
    if units not in ("native", "si", "um"):
        raise ValueError("spice_units must be native, si or um")
    if not isinstance(model_map, (dict, type(None))):
        raise ValueError("model_map must be an object")
    aliases = {}
    for key, value in (model_map or {}).items():
        if not isinstance(key, str) or not isinstance(value, str) or not key or key.lower() in aliases:
            raise ValueError("invalid or duplicate model mapping")
        if value in ("@nmos", "@pmos"):
            from mg.unified_layout import ADAPTERS

            value = ADAPTERS[profile.name].models[int(value == "@pmos")]
        aliases[key.lower()] = value
    micron_output = "unitless" in profile.data.get("units", "")
    fingers = {
        key: "ng" if profile.is_ihp else "nf"
        for key, spec in profile.devices.items()
        if spec.kind in ("nmos", "pmos")
    }
    models = list(profile.devices)
    if components is not None:
        from mg.component_library import _catalogue

        generated = _catalogue(components)
        if generated.keys() & {name.lower() for name in models}:
            raise ValueError("Generated components cannot override PDK models")
        models.extend(generated)
    return flatten(
        text,
        top,
        models,
        hierarchy=hierarchy,
        aliases=aliases,
        micron_output=micron_output,
        micron_input=units == "um" or (units == "native" and micron_output),
        fingers=fingers,
        kinds={key: spec.kind for key, spec in profile.devices.items()},
    )
