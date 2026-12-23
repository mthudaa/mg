"""Local checked layout/RC evaluations and resumable evidence reporting.

No LLM or network calls. Every candidate is built through the primary checked
pipeline, never by manually calling placement/routing/power implementations.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import sys
import time

from .parasitics import ParasiticError, summarize_pex
from .planning import (
    channel_compactions,
    propose_plan,
    pack_plan as pack_plan,
    expand_clearance,
    movable_units_exist,
    area_gate_reason,
    body_area_bound,
)
from .search import SearchConfig, run_search, eligible, rc_score as rc_score, OVERSIZED


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_memory(workers=1):
    """Require >=2 GiB available (not merely free) RAM per concurrent EDA run."""
    try:
        available = next(
            int(s.split()[1]) * 1024
            for s in Path('/proc/meminfo').read_text().splitlines()
            if s.startswith('MemAvailable:')
        )
    except (OSError, StopIteration, ValueError) as exc:
        raise RuntimeError('cannot establish available RAM before EDA launch') from exc
    if available < 2 * 1024**3 * max(1, workers):
        raise RuntimeError(
            'less than 2 GiB RAM available; EDA launch stopped'
            if workers <= 1
            else f'less than {2 * workers} GiB RAM available for {workers} concurrent EDA runs; launch stopped'
        )


# --------------------------------------------------------------- fork pool
_FORK_FN = None


def _worker_init():
    """Children are stopped by the parent; they must not die on a group SIGINT.

    Line-buffered output keeps lines written to the shared log (fds 1/2 are
    O_APPEND) from interleaving mid-line.
    """
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError, OSError):
            pass


def _fork_call(args):
    try:
        return 'ok', _FORK_FN(*args)
    except Exception as exc:  # the item fails; the pool and its siblings go on
        return 'err', f'{type(exc).__name__}: {exc}'


def _descendants(pid):
    """All descendant pids of ``pid`` (EDA tools run in their own sessions)."""
    children = {}
    try:
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            try:
                stat = Path('/proc', entry, 'stat').read_text()
                children.setdefault(int(stat[stat.rindex(')') + 2 :].split()[1]), []).append(int(entry))
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        return []
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def _signal_tree(pid, sig):
    for target in [*_descendants(pid), pid]:
        try:
            group = os.getpgid(target)
            if group != os.getpgrp():
                os.killpg(group, sig)
            else:
                os.kill(target, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _terminate_workers(executor):
    procs = list(getattr(executor, '_processes', {}).values())
    for proc in procs:
        if proc.pid:
            _signal_tree(proc.pid, signal.SIGTERM)
    for proc in procs:
        proc.join(5)
        if proc.is_alive():
            _signal_tree(proc.pid, signal.SIGKILL)
            proc.join(5)


def fork_batch(fn, items, workers):
    """Run ``fn(*item)`` for every item in forked worker processes.

    ``fn`` may be a closure: it is parked in a module global before the pool
    forks, so the children inherit it together with a snapshot of the parent's
    memory taken at that moment. Results come back in item order; an item whose
    call raised (or whose worker died, or whose result could not be pickled) is
    represented by an exception instance in its slot. KeyboardInterrupt cancels
    pending items, terminates the workers and their EDA descendants, and is
    re-raised. Changes ``fn`` makes to the parent's objects stay in the child.
    """
    global _FORK_FN
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    items = [tuple(i) for i in items]
    if not items:
        return []
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()  # a forked copy of unflushed output would be written twice
        except (OSError, ValueError):
            pass
    previous, _FORK_FN = _FORK_FN, fn
    executor = ProcessPoolExecutor(
        max_workers=max(1, min(int(workers), len(items))),
        mp_context=multiprocessing.get_context('fork'),
        initializer=_worker_init,
    )
    try:
        futures = [executor.submit(_fork_call, item) for item in items]
        out = []
        try:
            for future in futures:
                try:
                    status, value = future.result()
                except Exception as exc:
                    out.append(exc)
                    continue
                out.append(value if status == 'ok' else RuntimeError(value))
        except BaseException:
            for future in futures:
                future.cancel()
            _terminate_workers(executor)
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        executor.shutdown(wait=True)
        return out
    finally:
        _FORK_FN = previous


def provenance(profile):
    from mg import config

    tools = {}
    for name in ('magic', 'netgen', 'klayout', 'ngspice'):
        try:
            info = getattr(config, f'resolve_{name}')()
            tools[name] = {
                'path': info.path,
                'version': info.version_string,
                'status': 'PASS' if info.ok else 'NOT AVAILABLE',
                'reason': info.reason,
            }
        except (AttributeError, RuntimeError, OSError) as exc:
            tools[name] = {'status': 'NOT AVAILABLE', 'reason': str(exc)}
    pdk = profile.path()
    revision = 'NOT AVAILABLE'
    # volare installs carry the PDK revision in their immutable version path.
    resolved = str(Path(pdk).resolve())
    import re

    match = re.search(r'/versions/([0-9a-f]{40})/', resolved)
    if match:
        revision = match[1]
    return {
        'pdk': profile.name,
        'pdk_path': str(pdk),
        'pdk_resolved': resolved,
        'pdk_commit': revision,
        'tools': tools,
        'llm_calls': 0,
        'extraction_mode': 'full-RC',
        'klayout_threads': 1,
    }


def area_gate(model, baseline_area, cfg):
    """Pre-evaluation area bound for the search, with the status to report.

    Returns ``(bound_function_or_None, status)``. The gate runs only for rc_first,
    which needs area strictly below the baseline. It is disabled, with the reason
    recorded, whenever the body bound cannot be justified for this design: a
    missing pad, arrays or islands, or a baseline bound above its measured area.
    """
    if not cfg.area_prune:
        return None, 'off'
    if cfg.objective != 'rc_first':
        return None, 'not applicable: objective does not require area below baseline'
    reason = area_gate_reason(model)
    if reason is not None:
        return None, reason
    snapshot = deepcopy({k: model[k] for k in ('placements', 'sizes', 'pads', 'slot_model_exact')})
    bound = body_area_bound(snapshot, snapshot['placements'])
    if bound is None:
        return None, 'disabled: bound unavailable for baseline plan'
    if bound > baseline_area + 1e-6:
        return None, 'disabled: bound exceeds baseline area'
    return (lambda plan: body_area_bound(snapshot, plan)), 'enabled'


def plan_aspect_ok(model, plan, cfg, slack=1.25):
    """Cheap pre-route filter on the slot bounding box. Routing margins and
    rings move the final ratio, so the window is widened by ``slack``; the
    routed layout is checked exactly by ``search.aspect_ok``."""
    from .planning import _plan_bounds

    x0, y0, x1, y1 = _plan_bounds(model, plan)
    if y1 - y0 <= 0:
        return False
    ar = (x1 - x0) / (y1 - y0)
    return (cfg.aspect_ratio_min or 0) / slack <= ar <= (cfg.aspect_ratio_max or float('inf')) * slack


def _layout_area(r):
    """Reported layout area: the frozen macro outline, else the component bbox."""
    bbox = getattr(r['context'], 'macro_bbox', None)
    if bbox is not None:
        return bbox.width * bbox.height
    box = r['component'].bbox
    return float(box[1][0] - box[0][0]) * float(box[1][1] - box[0][1])


def _write(path, value):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')
    temp.replace(path)


def _report(root, report):
    report['report_json'] = str(root / 'optimization.json')
    report['report_md'] = str(root / 'optimization.md')
    _write(root / 'optimization.json', report)
    lines = [
        '# Placement optimization',
        '',
        f"Status: **{report['status']}**",
        '',
        f"Objective: {report.get('config', {}).get('objective', 'rc_first')}; explicit specifications and limits are mandatory.",
        'R is the sum of extracted segments, not equivalent circuit resistance.',
        'Simulation/extraction evidence is not silicon qualification.',
        '',
        '| Candidate | Area (um²) | R sum (ohm) | C sum (F) | Eligible | Rejection / limitation |',
        '|---|---:|---:|---:|---|---|',
    ]
    for c in [report.get('baseline')] + report.get('candidates', []):
        if c:
            lines.append(
                f"| {c['index']} | {c.get('area_um2', '')} | {c.get('resistance_ohm', '')} | {c.get('capacitance_f', '')} | {c.get('eligible', c.get('valid'))} | {'; '.join(c.get('issues', []))} |"
            )
    lines += [
        '',
        f"Evaluations: {report.get('evaluations', 0)}; proposals: {report.get('proposals', 0)}.",
        f"Proposals: {report.get('proposals', 0)} (evaluated {report.get('evaluated_proposals', 0)}, "
        f"duplicate {report.get('duplicate_proposals', 0)}, illegal {report.get('illegal_proposals', 0)}, "
        f"pruned {report.get('pruned_proposals', 0)}, oversized {report.get('oversized_proposals', 0)}); "
        f"stopped: {report.get('termination_reason', 'NOT RUN')}.",
        f"Area prune: {report.get('area_prune', 'NOT RUN')}.",
        f"Selected candidate: {(report.get('best') or {}).get('index', 'none')}.",
        f"Reason: {report.get('reason', '')}",
        '',
        'Exact gates, measurement conditions, hashes and tool/PDK provenance are in optimization.json.',
    ]
    selected = report.get('best') or {}
    footprint = selected.get('footprint') or {}
    if footprint:
        lines += ['', 'Selected footprint:', '', '| Metric | Value |', '|---|---:|']
        for key in (
            'width_um',
            'height_um',
            'core_area_um2',
            'physical_block_area_um2',
            'physical_block_utilization',
            'perimeter_overhead_um2',
            'required_slot_reserve_um2',
        ):
            lines.append(f"| {key} | {footprint.get(key, 'NOT AVAILABLE')} |")
        lines += ['', footprint.get('reserve_note', ''), footprint.get('pocket_note', '')]
    for name, path in report.get('comparisons', {}).items():
        lines.append(f"[{name}]({Path(path).name})")
    (root / 'optimization.md').write_text('\n'.join(lines) + '\n')
    return report


#: PDKs the placement optimizer is qualified on (evidence: docs/guides and tests).
QUALIFIED_PDKS = ('gf180mcuD', 'sky130A')


def _record_geometry(candidate, layout, ctx, base_model, cfg):
    """Record routing and area metrics, rejecting geometry outside a frozen macro."""
    bbox = getattr(ctx, 'macro_bbox', None)
    area = _layout_area(layout)
    if not math.isfinite(area) or area <= 0:
        raise ValueError('layout area is not finite and positive')
    candidate['area_um2'] = area
    if bbox is not None:
        bw, bh = bbox.width, bbox.height
    else:
        cb = layout['component'].bbox
        bw, bh = float(cb[1][0] - cb[0][0]), float(cb[1][1] - cb[0][1])
    candidate['aspect_ratio'] = bw / bh if bh > 0 else math.inf
    if cfg.quality_weight:
        # opt-in ranking term (quality_weight > 0): never computed otherwise
        from mg import layout_quality

        q = layout_quality.compute(ctx)
        candidate['quality'] = {k: v for k, v in q.items() if k != 'active_by_device'}
        candidate['quality_penalty'] = layout_quality.penalty(q)
    routing = ctx.routing_summary() if hasattr(ctx, 'routing_summary') else {}
    candidate['wirelength_um'] = routing.get('wire_length')
    candidate['vias'] = routing.get('via_count')
    from .evidence import footprint

    box = layout['component'].bbox
    actual = [float(box[0][0]), float(box[0][1]), float(box[1][0]), float(box[1][1])]
    bounds = [bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax] if bbox is not None else actual
    if bbox is not None and any(
        (
            actual[0] < bounds[0] - 1e-6,
            actual[1] < bounds[1] - 1e-6,
            actual[2] > bounds[2] + 1e-6,
            actual[3] > bounds[3] + 1e-6,
        )
    ):
        raise ValueError('actual output geometry extends outside frozen macro bounds')
    device_boxes = {n: [b.xmin, b.ymin, b.xmax, b.ymax] for n, b in getattr(ctx, 'device_bboxes', {}).items()}
    physical_boxes = deepcopy(device_boxes)
    for island in getattr(ctx, 'islands', {}).values():
        ib = island['bbox']  # shared with the normalized device-local zone
        for member in island['members']:
            physical_boxes[member] = [ib.xmin, ib.ymin, ib.xmax, ib.ymax]
    from .planning import oriented_size

    slot_boxes = [
        [
            p.x,
            p.y,
            p.x + oriented_size(base_model, n, candidate['plan'])[0],
            p.y + oriented_size(base_model, n, candidate['plan'])[1],
        ]
        for n, p in getattr(ctx, 'placements', {}).items()
    ]
    candidate['footprint'] = footprint(
        bounds,
        device_boxes,
        base_model,
        physical_boxes=physical_boxes,
        slot_boxes=slot_boxes if slot_boxes else None,
    )
    candidate['preservation'] = {
        key: deepcopy(ctx.metrics.get(key))
        for key in ('matched_arrays', 'shared_islands', 'isolation', 'optimization_local_axes')
    }
    candidate['clusters'] = deepcopy(base_model.get('clusters', []))
    candidate['protected_groups'] = deepcopy(base_model.get('groups', []))
    candidate['orientations'] = {n: p.get('orientation', 'R0') for n, p in candidate['plan'].items()}
    candidate['macro_interface'] = deepcopy(getattr(ctx, 'macro_interface', {}))


def _record_pex(candidate, layout, ctx, gates, workdir, netlist, cfg):
    """Bind full RC data to this candidate and compare only identified net pairs."""
    pex = layout.get('pex') or {}
    if pex.get('status') != 'PASS' or pex.get('mode') != 'full-RC' or not pex.get('pex_path'):
        raise ParasiticError('fresh full RC extraction did not complete')
    pex_path = Path(pex['pex_path'])
    if pex_path.resolve().parent != workdir.resolve():
        raise ParasiticError('extracted netlist is not owned by this candidate')
    candidate['pex_sha256'] = digest(pex_path)
    candidate['artifacts']['pex'] = str(pex_path)
    try:
        metrics = summarize_pex(
            pex_path.read_text(),
            netlist,
            supplies=set(ctx.power_nets) | set(ctx.ground_nets) | {'0', 'gnd'},
            known_nets=getattr(ctx, 'nets', {}),
        )
    except ParasiticError as exc:
        if cfg.objective in ('area_rc', 'rc_first'):
            raise
        metrics = {'resistance_ohm': None, 'capacitance_f': None, 'per_net_capacitance_f': {}}
        candidate['rc_summary_status'] = 'NOT AVAILABLE'
        candidate['issues'].append(f'RC summaries unavailable: {exc}')
    candidate.update(metrics)
    gates['pex'] = 'PASS'
    candidate['balance'] = {}
    # Do not infer correspondence for internal extraction-generated names.
    per_net = metrics['per_net_capacitance_f']
    candidate['balance_not_compared'] = []
    for a, b in (ctx.metrics.get('symmetry_plan') or {}).get('net_pairs', []):
        av, bv = per_net.get(a.lower()), per_net.get(b.lower())
        if av is None or bv is None:
            candidate['balance_not_compared'].append([a, b])
        else:
            mean = (av + bv) / 2
            candidate['balance'][':'.join(sorted((a, b)))] = abs(av - bv) / mean if mean else 0.0
    return pex_path


def _finish_search(root, report, result, baseline, cfg, hints, started):
    """Explain the selected plan and retain comparison failures in the report."""
    report.update(result)
    if (hints or {}).get('interactive'):
        from .interactive import selected_hints

        path = root / 'selected-hints.json'
        _write(path, selected_hints(hints, baseline['plan'], report['best']['plan']))
        report['selected_hints'] = str(path)
    for key in (
        'evaluated_proposals',
        'duplicate_proposals',
        'illegal_proposals',
        'pruned_proposals',
        'oversized_proposals',
        'proposals',
        'termination_reason',
    ):
        report[key] = result[key]
    report['reason'] = (
        f'smaller verified layout satisfying {cfg.objective} policy and explicit limits'
        if result['improved']
        else 'no qualifying area improvement; baseline retained'
    )
    if not result['improved'] and report['best']['plan'] != baseline['plan']:
        report['reason'] = 'equal-area verified result selected for shorter routing or fewer vias'
    if result['interrupted']:
        report['reason'] = 'search interrupted; best verified result retained'
    report['wall_time_s'] = time.monotonic() - started
    for k in ('area_um2', 'resistance_ohm', 'capacitance_f'):
        report.setdefault('change_pct', {})[k] = (
            100 * (report['best'][k] / baseline[k] - 1)
            if report['best'].get(k) is not None and baseline.get(k)
            else None
        )
    try:
        from .evidence import comparison

        report['comparisons'] = comparison(root, baseline, report['best'])
    except Exception as exc:
        report['comparison_status'] = 'NOT AVAILABLE'
        report['comparison_issue'] = f'{type(exc).__name__}: {exc}'
    return _report(root, report)


def _apply_net_weights(model, weights):
    """Index feedback by device membership to survive extracted net renaming."""
    model["net_weights"] = {
        "|".join(sorted(members)): weights.get(net.lower(), 1.0)
        for net, members in model.get("net_connections", {}).items()
    }


def optimize(
    netlist,
    *,
    pdk='gf180mcuD',
    outdir=None,
    config=None,
    hints=None,
    placement=None,
    router=None,
    macro_config=None,
    isolation=None,
    measure=None,
    measurement_config=None,
    pdk_path=None,
):
    """Optimize one flat circuit (gf180mcuD or sky130A); retain the baseline on no improvement.

    ``measure(pex_path, workdir)`` must return a JSON-safe status/metrics record
    and evaluate the supplied electrical specs on that exact extracted file.
    If absent, electrical_specs is explicitly NOT RUN.
    """
    from mg import pdk_profile

    cfg = config if isinstance(config, SearchConfig) else SearchConfig(**(config or {}))
    profile = pdk_profile.for_netlist(netlist, pdk)
    if profile.name not in QUALIFIED_PDKS:
        return {
            'status': 'NOT AVAILABLE',
            'reason': f'placement optimization is qualified only for {", ".join(QUALIFIED_PDKS)}',
            'best': None,
            'baseline': None,
            'candidates': [],
            'improved': False,
        }
    if macro_config is not None:
        from mg.macro import MacroConfig

        macro_config = MacroConfig.from_dict(macro_config).as_dict()
    from mg.output_paths import new_run_directory, _output_destination
    from mg.config import repo_root

    root = Path(outdir) if outdir is not None else new_run_directory('placement-optimization')
    root = _output_destination(root, repository=repo_root())
    for frozen in ('mbg-toplevel', 'projects/chipathon2026/submission'):
        if root.is_relative_to(repo_root() / frozen):
            raise ValueError('optimization cannot write into a frozen submission directory')
    # An evaluation never overwrites an existing run or a submission directory.
    if root.exists() and any(root.iterdir()):
        raise ValueError('optimization output directory must be empty')
    root.mkdir(parents=True, exist_ok=True)
    (root / 'source.spice').write_text(netlist)
    started = time.monotonic()
    try:
        check_memory()  # the batch checks 2 GiB per worker itself
    except RuntimeError as exc:
        return _report(
            root,
            {
                'status': 'NOT AVAILABLE',
                'reason': str(exc),
                'baseline': None,
                'best': None,
                'candidates': [],
                'improved': False,
                'config': asdict(cfg),
            },
        )
    with profile.env():
        metadata = provenance(profile)
    metadata['eda_workers'] = cfg.workers
    metadata['source_sha256'] = digest(root / 'source.spice')
    metadata['settings'] = {
        'placement': placement or {},
        'hints': hints or {},
        'router': router or {},
        'macro': macro_config,
        'isolation': isolation,
    }
    source_files = sorted((repo_root() / 'src' / 'mg').rglob('*.py')) + sorted(
        (repo_root() / 'src' / 'mg' / 'pdks').glob('*.json')
    )
    metadata['implementation_sha256'] = hashlib.sha256(
        ''.join(str(p.relative_to(repo_root())) + digest(p) for p in source_files).encode()
    ).hexdigest()
    metadata['configuration_sha256'] = hashlib.sha256(
        json.dumps(
            {'search': asdict(cfg), 'settings': metadata['settings'], 'measurements': measurement_config},
            sort_keys=True,
            allow_nan=False,
        ).encode()
    ).hexdigest()
    from mg import drc as _drc

    with profile.env():
        # sky130A ignores MG_KLAYOUT_DECK (it points at a GF180 deck).
        deck = _drc.sky130_klayout_deck() if profile.name == 'sky130A' else _drc.klayout_deck()
    if deck:
        # Monolithic gf180mcu.drc: the rules live in helper and rule_decks/*.rb
        # files, so the entry point alone would not notice a rule edit.
        # sky130A_mr.drc is one file; the digest then equals that file's hash.
        from mg.pdk_profile import foundry_deck_digest

        metadata['deck_sha256'] = foundry_deck_digest(deck) if profile.name != 'sky130A' else digest(deck)
    else:
        foundry_root = profile.path() / 'libs.tech' / 'klayout' / 'drc'
        runner = foundry_root / 'run_drc.py'
        from mg.pdk_profile import foundry_deck_digest

        metadata['deck_sha256'] = (
            foundry_deck_digest(runner)
            if runner.is_file() and (foundry_root / 'rule_decks/main.drc').is_file()
            else None
        )
    metadata['measurement_config'] = deepcopy(measurement_config)
    metadata['monte_carlo'] = 'NOT RUN'
    report = {
        'status': 'NOT RUN',
        'baseline': None,
        'best': None,
        'candidates': [],
        'improved': False,
        'config': asdict(cfg),
        'provenance': metadata,
    }
    base_model = None
    base_cfg = deepcopy(placement or {})

    gate_area = None

    def evaluate(plan, index):
        nonlocal base_model, base_cfg
        from mg.pipeline import spice_to_gds_with_checks
        from mg.placement_engine import PlacementConfig
        from mg.router import RouterConfig
        import os

        wd = root / f'candidate-{index:03d}'
        wd.mkdir(exist_ok=False)
        when = time.monotonic()
        c = {
            'index': index,
            'valid': False,
            'plan': deepcopy(plan),
            'issues': [],
            'artifacts': {},
            'gates': {
                k: 'NOT RUN'
                for k in ('internal', 'magic', 'klayout', 'lvs', 'macro', 'pex', 'electrical_specs')
            },
        }
        try:
            check_memory()
            pcfg = PlacementConfig(hints=deepcopy(hints or {}), **deepcopy(base_cfg))
            pcfg.optimization_objective = cfg.objective
            pcfg.optimization_device_clustering = cfg.device_clustering
            pcfg.optimization_cluster_mode = cfg.cluster_mode
            pcfg.optimization_rotate_resistors = cfg.rotate_resistors
            pcfg.optimization_global_symmetry = bool((placement or {}).get("symmetric_floorplan", False))
            pcfg.optimization_capture = True
            pcfg.optimization_plan = deepcopy(plan)
            pcfg.optimization_model = deepcopy(base_model)
            if plan is not None and cfg.objective in ('area', 'rc_first'):
                # Replaying the same coordinates cannot respond to channel
                # widening. The checked pipeline still performs its final
                # real route; failed nets instead guide the next proposal.
                pcfg.trial_route = False
            # Both the baseline and each candidate get independent state.
            rcfg = RouterConfig(**deepcopy(router or {}))
            previous_threads = os.environ.get('MG_KLAYOUT_THREADS')
            os.environ['MG_KLAYOUT_THREADS'] = '1'
            try:
                call = {
                    'pdk': profile.name,
                    'outdir': str(wd),
                    'placement_config': pcfg,
                    'router_config': rcfg,
                    'macro_config': deepcopy(macro_config),
                    'isolation': isolation,
                    'pex_mode': 3,
                    'verbosity': 0,
                    'resource_guard': check_memory,
                }
                routed = {}
                if index and gate_area is not None:
                    # Larger than baseline after routing: rc_first can never
                    # select it, so sign-off and extraction are not spent on it.
                    def after_route(r, routed=routed):
                        routed['area'] = _layout_area(r)
                        return math.isfinite(routed['area']) and routed['area'] >= gate_area - 1e-8

                    call['after_route'] = after_route
                if pdk_path is not None:
                    call['pdk_path'] = pdk_path
                r = spice_to_gds_with_checks(netlist, **call)
            finally:
                if previous_threads is None:
                    os.environ.pop('MG_KLAYOUT_THREADS', None)
                else:
                    os.environ['MG_KLAYOUT_THREADS'] = previous_threads
            if r.get('stopped_after_route'):
                c.update(disposition=OVERSIZED, routed_area_um2=routed['area'], baseline_area_um2=gate_area)
                c['issues'].append('larger than baseline after routing; verification not run')
                return {'index': index, 'disposition': OVERSIZED, 'routed_area_um2': routed['area']}
            ctx = r['context']
            c['routing_policy'] = deepcopy(ctx.metrics.get('routing_policy', rcfg.layer_policy()))
            failed_nets = getattr(ctx, 'unresolved_nets', [])
            c['routing_failed_devices'] = (
                sorted(
                    {
                        name
                        for net in failed_nets
                        if net in getattr(ctx, 'nets', {})
                        for name, terminal in ctx.nets[net].terminals
                        if name in ctx.devices
                    }
                )
                if failed_nets
                else []
            )
            gates = c['gates']
            signoff = r.get('drc_signoff') or {}
            c['availability'] = (
                'NOT AVAILABLE'
                if (
                    signoff.get('verdict') in ('CONFIGURATION_FAILURE', 'NOT_CONFIGURED')
                    or any(e.get('status') == 'NOT_CONFIGURED' for e in signoff.get('results', []))
                )
                else 'PASS'
            )
            c['physical_evidence'] = {
                'drc_signoff': signoff,
                'magic_summary': (r.get('drc') or {}).get('summary'),
                'lvs_summary': (r.get('lvs') or {}).get('summary'),
            }
            c['macro_enabled'] = bool(r.get('macro_config', {}).get('enabled'))
            gates.update(
                internal='PASS' if (r.get('verification') or {}).get('clean') else 'FAIL',
                magic='PASS' if (r.get('drc') or {}).get('clean') else 'FAIL',
                klayout='PASS' if (r.get('drc_signoff') or {}).get('verdict') == 'PASS' else 'FAIL',
                lvs='PASS' if (r.get('lvs') or {}).get('match') else 'FAIL',
                macro=('PASS' if (r.get('macro') or {}).get('status') == 'PASS' else 'FAIL')
                if c['macro_enabled']
                else 'NOT RUN',
            )
            gds = Path(r['gds_path'])
            c['artifacts']['gds'] = str(gds)
            c['gds_sha256'] = digest(gds)
            for key, path in (
                ('drc_summary', wd / 'verification' / 'drc_summary.json'),
                ('lvs_report', (r.get('lvs') or {}).get('report_path')),
                ('matching_report', (r.get('matching_report') or {}).get('json')),
            ):
                if path and Path(path).is_file():
                    c['artifacts'][key] = str(path)
            if index == 0:
                base_model = deepcopy(ctx.metrics.get('optimization_model'))
                if base_model is None:
                    raise ValueError('baseline did not deliver a legal optimization floorplan')
                base_cfg.update(base_model.get('effective_config', {}))
                c['plan'] = deepcopy(base_model['placements'])
                _write(root / 'placement-model.json', base_model)
            required = ['internal', 'magic', 'klayout', 'lvs'] + (['macro'] if c['macro_enabled'] else [])
            if any(gates[k] != 'PASS' for k in required):
                failed = {k: gates[k] for k in required if gates[k] != 'PASS'}
                detail = signoff.get('reason', '') if gates['klayout'] != 'PASS' else ''
                raise ValueError(f'physical gate failed; candidate is not selectable: {failed} {detail}')

            _record_geometry(c, r, ctx, base_model, cfg)
            pex_path = _record_pex(c, r, ctx, gates, wd, netlist, cfg)
            if measure is not None:
                check_memory()
                electrical = measure(str(pex_path), wd / 'electrical')
                c['electrical'] = electrical
                gates['electrical_specs'] = electrical.get('status', 'NOT RUN')
                if digest(pex_path) != c['pex_sha256']:
                    raise ValueError('measurement changed the hash-bound extracted netlist')
                if gates['electrical_specs'] != 'PASS':
                    raise ValueError('post-layout electrical specifications did not pass')
            c['valid'] = True
        except Exception as exc:
            c['issues'].append(f'{type(exc).__name__}: {exc}')
        finally:
            c['wall_time_s'] = time.monotonic() - when
            _write(wd / 'candidate.json', c)
        return c

    baseline = evaluate(None, 0)
    report['baseline'] = baseline
    if not baseline['valid']:
        report.update(
            status='NOT AVAILABLE'
            if baseline.get('availability') == 'NOT AVAILABLE'
            or any('ParasiticError' in s or 'RAM' in s for s in baseline['issues'])
            else 'FAIL',
            reason='baseline cannot support verified full RC optimization',
            wall_time_s=time.monotonic() - started,
        )
        return _report(root, report)
    from dataclasses import replace

    baseline_cfg = replace(cfg, objective='area') if cfg.objective == 'rc_first' else cfg
    if not eligible(baseline, baseline, baseline_cfg):
        report.update(
            status='FAIL',
            reason='baseline does not satisfy explicit optimization limits',
            wall_time_s=time.monotonic() - started,
        )
        return _report(root, report)
    # Persist a valid fallback before starting any experimental trial.
    report['best'] = deepcopy(baseline)
    report['status'] = 'PARTIAL'
    _report(root, report)

    def checkpoint(trial, best):
        if not trial.get('eligible'):
            trial['issues'].append(
                'not eligible: area, configured limits or required physical/electrical evidence'
            )
        if cfg.objective == 'rc_first':
            trial['feedback_net_weights'] = {}
            if trial.get('valid'):
                for field, total in (
                    ('per_net_resistance_ohm', 'resistance_ohm'),
                    ('per_net_capacitance_f', 'capacitance_f'),
                ):
                    for net, value in trial.get(field, {}).items():
                        delta = max(0.0, value - baseline.get(field, {}).get(net, value)) / baseline[total]
                        trial['feedback_net_weights'][net] = (
                            trial['feedback_net_weights'].get(net, 1.0) + delta
                        )
            # Device membership keys avoid extraction-generated node names.
            _apply_net_weights(base_model, trial['feedback_net_weights'])
        _write(root / f"candidate-{trial['index']:03d}" / 'candidate.json', trial)
        report['candidates'].append(deepcopy(trial))
        report['best'] = deepcopy(best)
        _report(root, report)

    proposal_count = 0
    guided_trial = None
    compact = channel_compactions(base_model, baseline["plan"])

    def propose(current, rng, phase='refine'):
        nonlocal proposal_count, guided_trial
        proposal_count += 1
        if cfg.objective == 'rc_first':
            parent = next((r for r in report['candidates'] if r.get('plan') == current), None)
            weights = (parent or {}).get('feedback_net_weights', {})
            _apply_net_weights(base_model, weights)
        if report['candidates']:
            last = report['candidates'][-1]
            if last['index'] != guided_trial and last.get('routing_failed_devices'):
                expand_clearance(base_model, last['routing_failed_devices'])
                guided_trial = last['index']
        # Failed routing trials expand group clearance instead of reusing routes.
        if proposal_count % 10 == 0 and report['candidates'] and not report['candidates'][-1]['valid']:
            base_model['clearance'] = base_model.get('clearance', 1.5) + 0.5
        plan = None
        if phase == 'pool' and proposal_count <= min(6, max(2, cfg.initial_pool_size // 2)):
            plan = next(compact, None)
        if plan is None:
            plan = propose_plan(base_model, current, rng, phase=phase)
        if plan is not None and not plan_aspect_ok(base_model, plan, cfg):
            return None
        return plan

    def evaluate_batch(items):
        # Called once, after the baseline: forked children inherit base_model
        # and base_cfg as they are now. Fewer workers if RAM cannot carry all.
        workers = min(cfg.workers, len(items))
        while workers > 1:
            try:
                check_memory(workers)
                break
            except RuntimeError:
                workers -= 1
        metadata.setdefault('parallel_batches', []).append({'items': len(items), 'workers': workers})
        return fork_batch(evaluate, items, workers)

    # None (unknown) lets the search run; False means no unit can ever move.
    movable = movable_units_exist(base_model, base_model['placements']) if base_model is not None else None
    area_bound, report['area_prune'] = area_gate(base_model, baseline['area_um2'], cfg)
    if cfg.objective == 'rc_first' and cfg.area_prune:
        gate_area = baseline['area_um2']
    result = run_search(
        baseline,
        propose,
        evaluate,
        cfg,
        on_record=checkpoint,
        on_pool=lambda plans: _write(root / 'initial-pool.json', plans),
        evaluate_batch=evaluate_batch if cfg.workers > 1 else None,
        movable_units=movable,
        area_bound=area_bound,
    )
    return _finish_search(root, report, result, baseline, cfg, hints, started)
