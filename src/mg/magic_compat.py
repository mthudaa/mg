"""Audited adapters for two known GF180 Magic/PDK representation differences.

Owner: Ahmad. Installed PDK files and raw extracted decks are never modified.
A copied technology fixes only nbase recognition in the existing missing-Nwell
check. Native BJT mappings are checked against active technology/models:
PNP EBC becomes CBE where the technology extracts EBC (open_pdks c6d73a35) and
is left alone where it already extracts CBE (2fdf40d5); NPN CBES is canonical. Wrappers are preserved.

Not patched here: Magic's "unknown CIF layer ndiff_missing_pwell /
mvndiff_missing_pwell" messages come from the stock gf180mcuD.tech itself
(templayer pdiff_missing_pwell near lines 1262/1267 versus the DRC references
near 2546/2548), not from this module. The technology is left as shipped, so
those messages are expected in DRC logs and are not a result of this adapter.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

_OLD_RULE = (
    'templayer missing_nwell *nsd,*mvnsd,*pdiff,*mvpdiff,*pdiode,'
    'pdiffres,mvpdiffres,pfet,mvpfet,mvnvaractor\n and-not dnwell,nwell'
)
_NEW_RULE = _OLD_RULE.replace('and-not dnwell,nwell', 'and-not dnwell,nwell,nbase')
_SKY_RESISTOR = {"poly": (66, 20), "marker": (66, 13), "rpm": (86, 20), "urpm": (79, 20)}
_RESISTOR_WIDTH = '  width {0} 350 "{0} resistor width < %d (P+ poly.1a)"'
_RESISTOR_EDGES = (
    '  edge4way (~({0},xpc))/a {0}/a 350 {0}/a 0 0 \\\n'
    '\t"{0} resistor width < %d (P+ poly.1a)"\n'
    '  edge4way xpc/a {0}/a 340 {0}/a 0 0 \\\n'
    '\t"{0} resistor body < %d (PDK minimum length 0.50um)"'
)
_MARKER = '* MG native vertical-PNP terminal order EBC -> CBE (mg.pnp-order/1)'
_PNP_MODELS = {'pnp_10p00x00p42', 'pnp_05p00x00p42', 'pnp_10p00x10p00', 'pnp_05p00x05p00'}
_NPN_MODELS = {
    'npn_10p00x10p00',
    'npn_05p00x05p00',
    'npn_00p54x16p00',
    'npn_00p54x08p00',
    'npn_00p54x04p00',
    'npn_00p54x02p00',
}
_BJT_MARKER = '* MG BJT order/1 '

# Native Magic declaration forms qualified by extracting the foundry cell with
# that technology and reading the X-instance terminal order, never by assumption
# (the same probe is repeated by tests/test_bjt_order.py when Magic is present):
#   open_pdks c6d73a35 (magic 8.3.4xx techfile): the PNP declaration carries the
#     trailing substrate token `error` and extracts E B C (-> reorder to model CBE).
#   open_pdks 2fdf40d5 (magic 8.3.693 techfile): the PNP declaration has no
#     substrate token and extracts C B E, the model order (identity mapping).
# NPN extracts C B E S under both. Any other form is rejected, not guessed.
_PNP_NATIVE = (
    (('pnp', '*pdiff', 'pwell,space/w', 'error'), ('e', 'b', 'c')),
    (('pnp', '*pdiff', 'pwell,space/w'), ('c', 'b', 'e')),
)
_NPN_NATIVE = ((('npn', '*ndiff', 'dnwell', 'space/w', 'error'), ('c', 'b', 'e', 's')),)


class BJTOrderError(ValueError):
    """A recognized BJT extraction has no unambiguous, qualified mapping."""


_INCLUDE = re.compile(r'^[ \t]*include[ \t]+(\S+)[ \t]*$')


def _include_target(base, name):
    """Path of a techfile ``include`` (Magic accepts the name with or without .tech)."""
    for candidate in (base.parent / name, base.parent / (name + '.tech')):
        if candidate.is_file():
            return candidate
    return None


def read_tech_text(path, _stack=()):
    """Magic techfile text with every ``include`` line replaced by its file.

    Since the open_pdks 2fdf40d5 release gf180mcuD.tech only holds the planes,
    styles and connectivity; the cifoutput, cifinput, drc and extract sections
    live in gf180mcuD-{cifout,cifin,drc,extract}.tech and are pulled in with
    ``include``. Anything that reads or patches technology text, and any run-local
    copy written to another directory, must see the whole technology. A single-file
    technology (the previous release) is returned unchanged.
    """
    path = Path(path).resolve()
    if path in _stack:
        raise ValueError(f'circular techfile include: {path}')
    out = []
    for line in path.read_text().splitlines(keepends=True):
        match = _INCLUDE.match(line)
        if not match:
            out.append(line)
            continue
        target = _include_target(path, match.group(1))
        if target is None:
            raise FileNotFoundError(f'{path}: include {match.group(1)} not found')
        body = read_tech_text(target, _stack + (path,))
        out.append(body if body.endswith('\n') else body + '\n')
    return ''.join(out)


def tech_sources(path):
    """``{file name: sha256}`` of a techfile and everything it includes."""
    path = Path(path).resolve()
    sources = {path.name: _sha(path)}
    for line in path.read_text().splitlines():
        match = _INCLUDE.match(line)
        if match:
            target = _include_target(path, match.group(1))
            if target is not None:
                sources.update(tech_sources(target))
    return sources


def _statements(text):
    """Logical SPICE tokens with original offsets, including continuations."""
    statements = []
    offset = 0
    current = None
    for line in text.splitlines(keepends=True):
        body = re.split(r'[$;]', line, 1)[0]
        stripped = body.lstrip()
        if stripped and not stripped.startswith('*'):
            continuation = stripped.startswith('+')
            start = len(body) - len(stripped) + (1 if continuation else 0)
            tokens = [
                (m.group(), offset + start + m.start(), offset + start + m.end())
                for m in re.finditer(r'\S+', body[start:])
            ]
            if continuation:
                if current is None:
                    raise BJTOrderError('BJT adapter: orphan SPICE continuation')
                current['tokens'].extend(tokens)
            elif tokens:
                current = {'start': offset, 'tokens': tokens}
                statements.append(current)
        offset += len(line)
    return statements


def _positional(tokens):
    """Stop before PARAMS: or an assignment (also accepts 'par = 2')."""
    for i, token in enumerate(tokens):
        if (
            token.lower() == 'params:'
            or '=' in token
            or (i + 1 < len(tokens) and tokens[i + 1].startswith('='))
        ):
            return tokens[:i]
    return tokens


def supported_bjt_mappings(cfg):
    """Qualify native Magic semantics against active model declarations.

    Native probes establish the extraction order per declaration form (PNP EBC
    on the c6d73a35 technology, PNP CBE on 2fdf40d5; NPN CBES on both). Every
    declaration of a model must agree with its canonical interface. This qualifies a format
    mapping, not physical design sign-off.
    """
    if cfg is None or cfg.pdk.lower() != 'gf180mcud':
        return {}, {}
    tech = Path(cfg.magic_techfile)
    models = Path(getattr(cfg, 'ngspice_models', Path(cfg.path) / 'libs.tech/ngspice/sm141064.ngspice'))
    if not tech.is_file() or not models.is_file():
        return {}, {'reason': 'active Magic technology or SPICE model file is unavailable'}
    tt = read_tech_text(tech)
    declarations = {}
    for statement in _statements(models.read_text()):
        tokens = [t[0].lower() for t in statement['tokens']]
        if tokens[0] == '.subckt' and len(tokens) > 1:
            declarations.setdefault(tokens[1], []).append(_positional(tokens[2:]))
    mappings = {}
    rejected = {}
    for model in sorted(_PNP_MODELS | _NPN_MODELS):
        pnp = model in _PNP_MODELS
        target = ['c', 'b', 'e'] if pnp else ['c', 'b', 'e', 's']
        known = _PNP_NATIVE if pnp else _NPN_NATIVE
        native = []
        for line in tt.splitlines():
            tokens = line.lower().split()
            if len(tokens) > 2 and tokens[:3] == ['device', 'msubcircuit', model]:
                native.append(tokens[3:])
        form = None
        if len(native) == 1:
            for semantics, source in known:
                if native[0][: len(semantics)] == list(semantics) and re.fullmatch(
                    r'a1>[\d.]+ a1<[\d.]+', ' '.join(native[0][len(semantics) :])
                ):
                    form = (semantics, source)
                    break
        if form is None:
            rejected[model] = 'unsupported or ambiguous native Magic device declaration'
        elif not declarations.get(model) or any(p != target for p in declarations[model]):
            rejected[model] = 'missing or conflicting active SPICE terminal declaration'
        else:
            mappings[model] = {
                'source_order': list(form[1]),
                'target_order': target,
                'technology_declaration': ' '.join(['device', 'msubcircuit', model] + native[0]),
                'model_declarations': declarations[model],
            }
    return mappings, {
        'technology': str(tech),
        'technology_sha256': _sha(tech),
        'technology_sources': tech_sources(tech),
        'models': str(models),
        'models_sha256': _sha(models),
        'mappings': mappings,
        'rejected': rejected,
        'basis': 'native Magic PNP and NPN extraction probes per declaration form; '
        'active declarations checked',
    }


def normalize_bjt_order(text, mappings, *, strict=True):
    """Normalize native instances only; never reorder wrapper interfaces.

    A transformed instance carries a digest of its delivered logical
    statement. Magic can export a wrapper with the primitive's own name:
    only the cycle-closing native call uses that primitive's mapping.
    """
    mappings = {m.lower(): v for m, v in mappings.items()}
    statements = _statements(text)
    definitions = {}
    graph = {}
    scope = None
    for statement in statements:
        tokens = [t[0] for t in statement['tokens']]
        if tokens[0].lower() == '.subckt' and len(tokens) > 1:
            scope = tokens[1].lower()
            if scope in definitions:
                raise BJTOrderError(f'BJT adapter: duplicate wrapper declaration {scope}')
            definitions[scope] = _positional(tokens[2:])
        statement['scope'] = scope
        if tokens[0].lower() == '.ends':
            scope = None
        if tokens[0].lower().startswith('x'):
            positional = _positional(tokens)
            if len(positional) > 1:
                graph.setdefault(statement['scope'], set()).add(positional[-1].lower())

    def reaches(start, target):
        pending = [start]
        visited = set()
        while pending:
            node = pending.pop()
            if node == target:
                return True
            if node not in visited:
                visited.add(node)
                pending.extend(graph.get(node, ()))
        return False

    edits = []
    instances = []
    count = 0
    for statement in statements:
        spans = statement['tokens']
        tokens = [s[0] for s in spans]
        if tokens[0][0].lower() not in ('x', 'q'):
            continue
        positional = _positional(tokens)
        if len(positional) < 2:
            continue
        model = positional[-1].lower()
        recognized = model in _PNP_MODELS | _NPN_MODELS or model.startswith(('pnp_', 'npn_'))
        if not recognized:
            continue
        # A declared wrapper owns its positional interface. A native Magic
        # name collision is the cycle-closing call from the nested cell.
        if model in definitions and (
            model not in _PNP_MODELS | _NPN_MODELS or not reaches(model, statement['scope'])
        ):
            if len(positional) - 2 != len(definitions[model]):
                raise BJTOrderError(f'BJT wrapper {model}: terminal count mismatch')
            continue
        mapping = mappings.get(model)
        if mapping is None:
            if strict:
                raise BJTOrderError(f'BJT {model}: no qualified active model/technology mapping')
            continue
        source = mapping['source_order']
        target = mapping['target_order']
        if tokens[0][0].lower() != 'x' or len(positional) - 2 != len(target):
            raise BJTOrderError(f'BJT {model}: unsupported extraction representation or terminal count')
        prefix = text[: statement['start']].splitlines()
        marker = prefix[-1] if prefix else ''
        digest = hashlib.sha256(' '.join(tokens).lower().encode()).hexdigest()
        already = marker.startswith(_BJT_MARKER)
        if already and marker != _BJT_MARKER + digest:
            raise BJTOrderError(f'BJT {model}: normalized instance digest changed')
        if _MARKER in text and source != target and not already:
            raise BJTOrderError(
                f'BJT {model}: legacy whole-file PNP marker is ambiguous; use preserved raw deck'
            )
        permutation = [source.index(t) for t in target]
        delivered = list(tokens)
        if source != target and not already:
            for i, j in enumerate(permutation):
                delivered[i + 1] = tokens[j + 1]
                edits.append((spans[i + 1][1], spans[i + 1][2], tokens[j + 1]))
            digest = hashlib.sha256(' '.join(delivered).lower().encode()).hexdigest()
            ending = '\r\n' if '\r\n' in text else '\n'
            edits.append((statement['start'], statement['start'], _BJT_MARKER + digest + ending))
            count += 1
        instances.append(
            {
                'instance': tokens[0],
                'scope': statement['scope'],
                'model': model,
                'source_order': target if already else source,
                'target_order': target,
                'permutation': list(range(len(target))) if already else permutation,
                'already_normalized': already,
            }
        )
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text, {'status': 'PASS', 'count': count, 'checked_count': len(instances), 'instances': instances}


def _transform_label(instances):
    steps = sorted(
        {
            f"{i['model'].split('_')[0].upper()} "
            f"{''.join(i['source_order']).upper()} -> "
            f"{''.join(i['target_order']).upper()}"
            for i in instances
        }
    )
    return '; '.join(steps)


def normalize_bjt_file(path, *, cfg=None, mappings=None, evidence=None):
    """Retain immutable raw bytes and hash-bound evidence, including identity."""
    path = Path(path)
    if mappings is None:
        mappings, evidence = supported_bjt_mappings(cfg)
    original = path.read_bytes()
    normalized, report = normalize_bjt_order(original.decode(), mappings)
    if not report['checked_count']:
        return report
    manifest = path.with_name(path.stem + '.bjt-order.json')
    if manifest.is_file():
        previous = json.loads(manifest.read_text())
        if (
            previous.get('normalized_sha256') == _sha(path)
            and Path(previous.get('raw_path', '')).is_file()
            and previous.get('raw_sha256') == _sha(previous['raw_path'])
            and previous.get('evidence') == (evidence or {})
        ):
            return dict(previous, manifest=str(manifest))
        if any(i['already_normalized'] for i in report['instances']):
            raise BJTOrderError('BJT normalization provenance changed; use preserved raw deck')
    raw = path.with_name(path.stem + '.raw.spice')
    suffix = 1
    while raw.exists() and raw.read_bytes() != original:
        suffix += 1
        raw = path.with_name(path.stem + f'.raw-{suffix}.spice')
    if not raw.exists():
        raw.write_bytes(original)
    path.write_bytes(normalized.encode())
    record = {
        'schema': 'mg.bjt-normalization/1',
        **report,
        'transform': _transform_label(report['instances']),
        'models': sorted({i['model'] for i in report['instances']}),
        'raw_path': str(raw),
        'raw_sha256': _sha(raw),
        'normalized_path': str(path),
        'normalized_sha256': _sha(path),
        'evidence': evidence or {},
        'manifest': str(manifest),
    }
    manifest.write_text(json.dumps(record, indent=2) + '\n')
    return record


def complete_bjt_lvs_defaults(text, *, cfg):
    """Complete semantic defaults on an LVS comparison copy, never on PEX.

    Both sides receive the same missing properties. Native extraction denotes
    one fixed cell; active model headers must confirm literal par=1/dtemp=0.
    Explicit properties, including nonunit par, remain for netgen to compare.
    """
    from decimal import Decimal, InvalidOperation
    from mg.spice_parser import _instance_fields

    mappings, evidence = supported_bjt_mappings(cfg)
    canonical = {
        model: dict(mapping, source_order=mapping['target_order']) for model, mapping in mappings.items()
    }
    # Reuse native-vs-wrapper qualification, but never reorder C/B/E here.
    _, qualified = normalize_bjt_order(text, canonical)
    report = {
        'schema': 'mg.bjt-lvs-defaults/1',
        'status': 'PASS',
        'count': 0,
        'checked_count': qualified['checked_count'],
        'instances': [],
        'evidence': evidence,
    }
    if not qualified['checked_count']:
        return text, report

    headers = {}
    for statement in _statements(Path(evidence['models']).read_text()):
        tokens = [t[0] for t in statement['tokens']]
        if len(tokens) > 1 and tokens[0].lower() == '.subckt':
            _, params = _instance_fields(tokens[2:])
            headers.setdefault(tokens[1].lower(), []).append((tokens[2:], params))
    defaults = {}
    for model in {item['model'] for item in qualified['instances']}:
        declared = []
        for tokens, params in headers.get(model, []):
            header = ' '.join(tokens)
            for key, expected in (('par', 1), ('dtemp', 0)):
                value = params.get(key, '')
                numeric = re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?', value, re.I)
                try:
                    valid = bool(numeric and Decimal(value) == expected)
                except InvalidOperation:
                    valid = False
                if not valid or len(re.findall(r'\b' + key + r'\s*=', header, re.I)) != 1:
                    raise BJTOrderError(
                        f'BJT {model}: active model must declare an unambiguous literal {key}={expected} default for LVS completion'
                    )
            declared.append({key: params[key] for key in ('par', 'dtemp')})
        if not declared:
            raise BJTOrderError(f'BJT {model}: active model defaults unavailable')
        defaults[model] = {'par': '1', 'dtemp': '0'}
        report.setdefault('model_header_defaults', {})[model] = declared

    wanted = {(item['scope'], item['instance'].lower()): item['model'] for item in qualified['instances']}
    edits = []
    scope = None
    for statement in _statements(text):
        spans = statement['tokens']
        tokens = [t[0] for t in spans]
        if tokens[0].lower() == '.subckt' and len(tokens) > 1:
            scope = tokens[1].lower()
        elif tokens[0].lower() == '.ends':
            scope = None
        model = wanted.get((scope, tokens[0].lower()))
        if model is None:
            continue
        _, params = _instance_fields(tokens[1:])
        missing = {key: value for key, value in defaults[model].items() if key not in params}
        if missing:
            extra = [key + '=' + value for key, value in missing.items()]
            edits.append((spans[-1][2], spans[-1][2], ' ' + ' '.join(extra)))
            # Keep a canonical-order marker bound to the modified statement.
            # The original normalized extraction and its hash stay untouched.
            prefix = text[: statement['start']].splitlines()
            if prefix and prefix[-1].startswith(_BJT_MARKER):
                start = text.rfind(_BJT_MARKER, 0, statement['start'])
                end = start + len(prefix[-1])
                digest = hashlib.sha256(' '.join(tokens + extra).lower().encode()).hexdigest()
                edits.append((start, end, _BJT_MARKER + digest))
        report['count'] += len(missing)
        report['instances'].append(
            {
                'scope': scope,
                'instance': tokens[0],
                'model': model,
                'added': missing,
                'explicit': {key: params[key] for key in ('par', 'dtemp') if key in params},
            }
        )
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text, report


def prepare_bjt_lvs_comparison(layout_path, schematic_path, *, workdir, cfg):
    """Preserve inputs and write separate, hash-bound LVS comparison decks."""
    layout_path, schematic_path = Path(layout_path), Path(schematic_path)
    layout, lr = complete_bjt_lvs_defaults(layout_path.read_bytes().decode(), cfg=cfg)
    schematic, sr = complete_bjt_lvs_defaults(schematic_path.read_bytes().decode(), cfg=cfg)
    record = {
        'schema': 'mg.bjt-lvs-comparison/1',
        'status': 'PASS',
        'count': lr['count'] + sr['count'],
        'checked_count': lr['checked_count'] + sr['checked_count'],
        'layout': lr,
        'schematic': sr,
        'layout_path': str(layout_path),
        'schematic_path': str(schematic_path),
    }
    if not record['checked_count']:
        return record
    root = Path(workdir)
    root.mkdir(parents=True, exist_ok=True)
    lp, sp = root / 'bjt_lvs_layout.spice', root / 'bjt_lvs_schematic.spice'
    if {lp.resolve(), sp.resolve()} & {layout_path.resolve(), schematic_path.resolve()}:
        raise BJTOrderError('BJT LVS comparison destinations overlap original inputs')
    lp.write_bytes(layout.encode())
    sp.write_bytes(schematic.encode())
    record.update(
        source_layout_path=str(layout_path),
        source_layout_sha256=_sha(layout_path),
        source_schematic_path=str(schematic_path),
        source_schematic_sha256=_sha(schematic_path),
        layout_path=str(lp),
        layout_sha256=_sha(lp),
        schematic_path=str(sp),
        schematic_sha256=_sha(sp),
    )
    manifest = root / 'bjt_lvs_defaults.json'
    record['manifest'] = str(manifest)
    manifest.write_text(json.dumps(record, indent=2) + '\n')
    return record


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def patch_native_nbase_rule(text):
    """Recognize the PNP base well without removing missing-well detection.

    Match the exact known defective expression. A different deck is left
    untouched, so the normal checker still decides its result.
    """
    if _NEW_RULE in text:
        return text, False
    if text.count(_OLD_RULE) != 1:
        return text, False
    return text.replace(_OLD_RULE, _NEW_RULE, 1), True


def patch_pvar_import(text):
    """Keep the MOSCAP-defined P varactor out of the forced PMOS well.

    Magic imports pvar outside nwelldef but the legacy pfetarea expression
    also creates an N-well on that same gate. Only change the importer.
    """
    old = " templayer pfetarea DIFF\n and-not NPLUS\n and-not DUALGATE\n and POLY"
    new = " templayer pvar_only MOSCAP\n and-not nwelldef\n" + old + "\n and-not pvar_only"
    if (
        text.count(old) != 1
        or "templayer pvar_only" in text
        or "layer pvar POLY\n and DIFF\n and PPLUS\n and-not nwelldef" not in text
        or "layer nwell pfetarea\n grow 310" not in text
    ):
        return text, False
    return text.replace(old, new, 1), True


def narrow_urpm_cell(gds_path, cell):
    """Detect only a standalone narrow SKY resistor with a physical URPM mask."""
    import gdstk

    try:
        if (79, 20) not in gdstk.gds_info(str(gds_path))["layers_and_datatypes"]:
            return False
        lib = gdstk.read_gds(str(gds_path))
    except (OSError, RuntimeError, KeyError):
        return False
    if len(lib.cells) != 1 or (cell and lib.cells[0].name != cell):
        return False
    top = lib.cells[0]
    masks = top.get_polygons(layer=79, datatype=20)
    poly = top.get_polygons(layer=66, datatype=20)
    mark = top.get_polygons(layer=66, datatype=13)
    if len(poly) != 1 or not masks or len(mark) != 1:
        return False
    (left, _), (right, _) = poly[0].bounding_box()
    return round(right - left, 6) in (0.35, 0.69) and not gdstk.boolean(poly, masks, "not")


def short_poly_resistor(gds_path):
    """True when a SKY130 precision resistor is 0.50 um long, the PDK minimum.

    The marker ends lie inside the poly and its sides on the poly edge, so the
    ends give the width in any orientation.
    """
    import klayout.db as db

    layout, options, wanted = db.Layout(), db.LoadLayoutOptions(), db.LayerMap()
    for index, spec in enumerate(_SKY_RESISTOR.values()):
        wanted.map(db.LayerInfo(*spec), index)
    options.set_layer_map(wanted, False)
    try:
        layout.read(str(gds_path), options)
    except RuntimeError:
        return False
    masks = {name: layout.layer(*spec) for name, spec in _SKY_RESISTOR.items()}
    for top in layout.top_cells():
        poly, marker, rpm, urpm = (
            db.Region(top.begin_shapes_rec(masks[n])).merged() for n in ("poly", "marker", "rpm", "urpm")
        )
        for body in (marker & (rpm + urpm)).merged().each():
            ends = db.Region(body).edges().inside_part(poly).length() / 2
            if ends and body.area() / ends * layout.dbu < 0.51 - 1e-9:
                return True
    return False


def patch_poly_resistor_rule(text):
    """Apply the 0.35 um precision resistor rule to the width only.

    Magic counts 0.08 um at each contact as terminal, so a resistor of the PDK
    minimum length, 0.50 um, has a 0.34 um body. ``width`` measures every
    direction and rejects it, including the cell the PDK itself generates.
    The replacement keeps 0.35 um across the body and requires 0.50 um along it.
    """
    for name in ("xhrpoly", "uhrpoly"):
        old = _RESISTOR_WIDTH.format(name)
        if text.count(old) != 1:
            return text, False
        text = text.replace(old, _RESISTOR_EDGES.format(name))
    return text, True


def prepare_magic_technology(workdir, cfg, *, pvar=False, urpm=False, resistor=False):
    """Create a per-run technology/rcfile pair plus complete provenance."""
    if cfg.pdk.lower() != ("sky130a" if urpm or resistor else "gf180mcud"):
        return None
    source = Path(cfg.magic_techfile)
    if not source.is_file():
        return None
    # Resolved text: on the 2fdf40d5 PDK the rule sits in gf180mcuD-cifout.tech
    # (and already reads `and-not dnwell,nwell,pnp`, so no patch is applied).
    text = read_tech_text(source)
    if urpm:
        old = " layer uhrpoly URPM"
        new = " templayer mg_urpm URPM\n mask-hints URPM\n" + old
        applied = text.count(old) == 1 and "mask-hints URPM" in text and "templayer mg_urpm" not in text
        fixed = text.replace(old, new, 1)
        if resistor and applied:
            fixed, applied = patch_poly_resistor_rule(fixed)
    elif resistor:
        fixed, applied = patch_poly_resistor_rule(text)
    else:
        fixed, applied = patch_pvar_import(text) if pvar else patch_native_nbase_rule(text)
    if not applied:
        return None
    root = Path(workdir).resolve() / 'magic_compat'
    root.mkdir(parents=True, exist_ok=True)
    tech = root / source.name
    tech.write_text(fixed)
    # Source the normal rcfile first to preserve installed path setup/device
    # generators, then reload only the technology before importing geometry.
    rc = root / 'macro.magicrc'

    def tcl_quote(path):
        value = str(path)
        if any(c in value for c in '{}\n\r'):
            raise ValueError('unsupported Tcl path in Magic compatibility adapter')
        return '{' + value + '}'

    rc.write_text(
        'source ' + tcl_quote(Path(cfg.magicrc).resolve()) + '\ntech load ' + tcl_quote(tech) + '\n'
    )
    record = {
        'schema': 'mg.magic-compat/1',
        'patch': 'gf180-native-nbase-missing-nwell',
        'original_tech': str(source),
        'original_sha256': _sha(source),
        'original_sources': tech_sources(source),
        'patched_tech': str(tech),
        'patched_sha256': _sha(tech),
        'rcfile': str(rc),
        'original_expression': _OLD_RULE,
        'patched_expression': _NEW_RULE,
        'reason': 'native PNP nbase is an existing Nwell; missing-Nwell check remains enabled',
    }
    if pvar:
        record.update(
            patch="gf180-pvar-import",
            original_expression="pfetarea",
            patched_expression="pfetarea excluding MOSCAP outside nwelldef",
            reason="preserve pvar polarity on GDS import without changing DRC or extraction rules",
            installed_pdk_modified=False,
        )
    if urpm:
        record.update(
            patch="sky130-urpm-import",
            original_expression=old,
            patched_expression=new,
            installed_pdk_modified=False,
            reason="preserve the drawn URPM mask on GDS import for rpm.1",
        )
    if resistor:
        record.update(
            patch="sky130-urpm-import+poly-resistor-length" if urpm else "sky130-poly-resistor-length",
            original_expression=_RESISTOR_WIDTH.format("uhrpoly"),
            patched_expression=_RESISTOR_EDGES.format("uhrpoly"),
            installed_pdk_modified=False,
            reason="0.35 um is a width rule; the PDK allows L = 0.50 um, which Magic reads as a 0.34 um body",
        )
    path = root / 'provenance.json'
    path.write_text(json.dumps(record, indent=2) + '\n')
    record['manifest'] = str(path)
    return record


def _pnp_mappings(models):
    return {
        m.lower(): {'source_order': ['e', 'b', 'c'], 'target_order': ['c', 'b', 'e']}
        for m in models
        if m.lower() in _PNP_MODELS
    }


def normalize_pnp_order(text, models):
    """Legacy PNP-only API; NPN instances can never receive a PNP swap."""
    mappings = _pnp_mappings(models)
    if _MARKER in text:
        # Historical decks have no per-instance markers. Preserve them;
        # strict production normalization requires their preserved raw deck.
        return text, 0
    normalized, report = normalize_bjt_order(text, mappings, strict=False)
    return normalized, report['count']


def normalize_pnp_file(path, *, cfg=None, models=None, evidence=None):
    """Compatibility API; configured calls qualify both PNP and NPN."""
    original = Path(path).read_bytes()
    manifest = Path(path).with_name(Path(path).stem + '.bjt-order.json')
    if models is not None and manifest.is_file():
        previous = json.loads(manifest.read_text())
        if (
            previous.get('normalized_sha256') == _sha(path)
            and Path(previous.get('raw_path', '')).is_file()
            and previous.get('raw_sha256') == _sha(previous['raw_path'])
        ):
            return dict(previous, count=0, manifest=str(manifest))
    if models is None:
        record = normalize_bjt_file(path, cfg=cfg)
    else:
        record = normalize_bjt_file(path, mappings=_pnp_mappings(models), evidence=evidence)
    # Older callers interpret count as changes made by this invocation.
    if Path(path).read_bytes() == original:
        return dict(record, count=0)
    return record
