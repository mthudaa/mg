"""Bounded annealing with a separate, strictly feasible best-so-far result."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import math
import random


@dataclass(frozen=True)
class SearchConfig:
    max_candidates: int = 40
    seed: int = 0
    max_proposals: int = 400
    objective: str = "rc_first"
    initial_pool_size: int = 16
    device_clustering: bool = True
    cluster_mode: str = "soft"
    workers: int = 1
    rotate_resistors: bool = True
    balance_limits: dict = field(default_factory=dict)
    resistance_limit_ohm: float | None = None
    capacitance_limit_f: float | None = None
    area_prune: bool = True
    # Floorplan aspect ratio (layout width / height) every selectable
    # candidate must satisfy; the baseline is exempt and only reported.
    aspect_ratio_min: float | None = None
    aspect_ratio_max: float | None = None
    # Weight of the layout-quality penalty (mg.layout_quality.penalty: relative
    # active-density shortfall + 1 for a strip) in candidate ranking. 0 keeps
    # the selection exactly as without the term.
    quality_weight: float = 0.0

    def __post_init__(self):
        if self.objective not in ('area', 'area_rc', 'rc_first'):
            raise ValueError('objective must be area, area_rc or rc_first')
        for value in [*self.balance_limits.values(), self.resistance_limit_ohm, self.capacitance_limit_f]:
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError('explicit limits must be finite nonnegative numbers')
        for key in ('max_candidates', 'seed', 'max_proposals', 'initial_pool_size', 'workers'):
            val = getattr(self, key)
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f'{key} must be an integer')
        if self.cluster_mode not in ('soft', 'strict'):
            raise ValueError('cluster_mode must be soft or strict')
        if not 1 <= self.workers <= 16:
            raise ValueError('workers must be between 1 and 16')
        if self.initial_pool_size < 1:
            raise ValueError('initial_pool_size must be positive')
        if (
            not isinstance(self.device_clustering, bool)
            or not isinstance(self.rotate_resistors, bool)
            or not isinstance(self.area_prune, bool)
        ):
            raise ValueError('clustering and rotation options must be boolean')
        if (
            isinstance(self.quality_weight, bool)
            or not isinstance(self.quality_weight, (int, float))
            or not math.isfinite(self.quality_weight)
            or self.quality_weight < 0
        ):
            raise ValueError('quality_weight must be a finite nonnegative number')
        for value in (self.aspect_ratio_min, self.aspect_ratio_max):
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError('aspect ratio limits must be finite positive numbers')
        if (self.aspect_ratio_min or 0) > (self.aspect_ratio_max or math.inf):
            raise ValueError('aspect ratio range must satisfy min <= max')
        if self.max_candidates < 1 or self.max_proposals < self.max_candidates:
            raise ValueError('positive candidate budget must not exceed proposal budget')


TOL = 1e-6


def aspect_ok(candidate, baseline, cfg):
    """Width/height within the configured floorplan range. The baseline
    (index 0) is exempt: it is the fallback, not a search result."""
    if candidate is baseline or candidate.get('index') == 0:
        return True
    ar = candidate.get('aspect_ratio')
    if ar is None:
        return True
    return math.isfinite(ar) and (cfg.aspect_ratio_min or 0) * (1 - TOL) <= ar <= (cfg.aspect_ratio_max or math.inf) * (1 + TOL)


# Disposition an evaluator returns for a plan whose routed area is already at
# or above the baseline: routing ran, verification did not.
OVERSIZED = 'oversized_proposals'
OVERSIZED_REASON = 'larger than baseline after routing'


def _measured(c, objective='area_rc'):
    keys = (
        ('area_um2', 'resistance_ohm', 'capacitance_f')
        if objective in ('area_rc', 'rc_first')
        else ('area_um2',)
    )
    return bool(c.get('valid')) and all(
        isinstance(c.get(k), (int, float)) and not isinstance(c[k], bool) and math.isfinite(c[k]) and c[k] > 0
        for k in keys
    )


def eligible(candidate, baseline, config=None):
    cfg = config or SearchConfig(objective='area_rc')
    if not _measured(candidate, cfg.objective):
        return False
    if not aspect_ok(candidate, baseline, cfg):
        return False
    if cfg.objective == 'rc_first':
        if not _measured(baseline, cfg.objective):
            return False
        if candidate['area_um2'] >= baseline['area_um2'] - 1e-8:
            return False
        if any(candidate[k] > baseline[k] * (1 + TOL) for k in ('resistance_ohm', 'capacitance_f')):
            return False
        if rc_score(candidate, baseline) >= 1 - TOL:
            return False
    keys = ('area_um2', 'resistance_ohm', 'capacitance_f') if cfg.objective == 'area_rc' else ('area_um2',)
    if any(
        candidate[k] > (baseline[k] * (1 + TOL) if cfg.objective == 'area_rc' else baseline[k] + 1e-8)
        for k in keys
    ):
        return False
    limits = dict(cfg.balance_limits)
    if cfg.objective == 'area_rc':
        for key, value in (baseline.get('balance') or {}).items():
            limits[key] = min(value * (1 + TOL), limits.get(key, math.inf))
    for key, value in limits.items():
        got = (candidate.get('balance') or {}).get(key)
        if got is None or not math.isfinite(got) or got > value:
            return False
    for key, limit in (
        ('resistance_ohm', cfg.resistance_limit_ohm),
        ('capacitance_f', cfg.capacitance_limit_f),
    ):
        got = candidate.get(key)
        if limit is not None and (got is None or not math.isfinite(got) or got > limit):
            return False
    return True


def rc_score(c, baseline):
    return 0.5 * (
        c['resistance_ohm'] / baseline['resistance_ohm'] + c['capacitance_f'] / baseline['capacitance_f']
    )


def quality_term(c, cfg_or_weight):
    """quality_weight x the candidate's quality penalty; exactly 0 when the weight is 0."""
    w = getattr(cfg_or_weight, 'quality_weight', cfg_or_weight) or 0.0
    return w * (c.get('quality_penalty') or 0.0) if w else 0.0


def _energy(c, base, objective='area_rc', quality_weight=0.0):
    q = quality_term(c, quality_weight)
    if objective == 'rc_first':
        return rc_score(c, base) + q
    area = c['area_um2'] / base['area_um2']
    if objective == 'area':
        return area + q
    return (
        area
        + 10 * max(0.0, c['resistance_ohm'] / base['resistance_ohm'] - 1)
        + 10 * max(0.0, c['capacitance_f'] / base['capacitance_f'] - 1)
        + q
    )


def _better(c, best, objective='area_rc'):
    if objective == 'rc_first':
        return (c['rc_score'], c['area_um2'], c.get('index', 0)) < (
            best['rc_score'],
            best['area_um2'],
            best.get('index', 0),
        )
    tolerance = best['area_um2'] * TOL if objective == 'area_rc' else 1e-8
    if c['area_um2'] < best['area_um2'] - tolerance:
        return True
    if abs(c['area_um2'] - best['area_um2']) <= tolerance:
        keys = ('wirelength_um', 'vias') if objective == 'area' else ('capacitance_f', 'resistance_ohm')

        def score(record):
            return tuple(record.get(k) if record.get(k) is not None else math.inf for k in keys)

        return score(c) < score(best)
    return False


def _failed_trial(plan, index, exc):
    """Invalid trial for a batch item whose evaluation itself raised."""
    return {
        'index': index,
        'valid': False,
        'plan': deepcopy(plan),
        'artifacts': {},
        'gates': {},
        'issues': [f'{type(exc).__name__}: {exc}'],
        'wall_time_s': 0.0,
    }


def _accepts_phase(fn):
    """True when a propose callback takes a ``phase`` keyword (or **kwargs)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return 'phase' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _propose(propose, plan, rng, phase, keyword):
    return propose(plan, rng, phase=phase) if keyword else propose(plan, rng)


def _plan_hash(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, allow_nan=False).encode()).hexdigest()


def run_search(
    baseline,
    propose,
    evaluate,
    config=None,
    on_record=None,
    on_pool=None,
    evaluate_batch=None,
    movable_units=None,
    area_bound=None,
    on_oversized=None,
):
    """Callbacks receive (current_plan, rng) and (proposed_plan, index). A propose
    callback that accepts a ``phase`` keyword receives ``phase='pool'`` for the
    initial pool (generated from the baseline) and ``phase='refine'`` otherwise.

    ``evaluate_batch(items)`` (optional, used only when ``config.workers > 1``)
    receives ``[(plan, index), ...]`` and returns one result per item in the
    same order, an exception instance standing for a failed item. The initial
    pool does not depend on any evaluation result and is consumed first with
    consecutive indices 1..len(pool), so those evaluations can run
    concurrently; the loop below then uses the cached results and is otherwise
    unchanged, which keeps the selection identical to a sequential run for
    deterministic evaluations.

    ``area_bound(plan)`` (optional) returns a lower bound of the final area of
    ``plan`` computed without evaluation, or None when unknown. Under
    ``rc_first`` with ``config.area_prune`` a proposal whose bound is at least
    the baseline area cannot be eligible, so it is counted as ``pruned`` and
    never evaluated. The gate is deterministic and consumes no random numbers.

    Post-routing gate: ``evaluate`` may return ``{'disposition': OVERSIZED,
    'routed_area_um2': a, 'index': i}`` instead of a record, for a plan that was
    routed but whose routed area is at least ``baseline - 1e-8`` (the eligibility
    boundary), and was therefore not verified. Such a result is only allowed
    under ``rc_first`` with ``config.area_prune``; it is stored as a light record
    in ``oversized_records``, consumes a proposal but not an evaluation, is never
    a candidate, never becomes the current state and never the best. Refinement
    therefore never steps from it. Pool members keep their labels 1..P from pool
    generation, and refinement plans are labelled P+1, P+2, ... only when they
    are evaluated (or found oversized), so labels do not depend on ``workers``.

    Search state can temporarily exceed baseline R/C; only eligible results
    can replace best. All physically/electrically invalid results are rejected.
    The caller persists evidence as it evaluates, including failed trials.
    """
    cfg = config or SearchConfig()
    if not _measured(baseline, cfg.objective):
        raise ValueError('baseline lacks verified finite area and full RC evidence')
    rng = random.Random(cfg.seed)
    baseline = deepcopy(baseline)
    if cfg.objective == 'rc_first':
        baseline['rc_score'] = 1.0 + quality_term(baseline, cfg)
    best = current = deepcopy(baseline)
    seen = {json.dumps(baseline['plan'], sort_keys=True)}
    records = []
    proposals = evaluations = duplicate_proposals = illegal_proposals = pruned_proposals = 0
    gate = cfg.objective == 'rc_first' and cfg.area_prune and area_bound is not None
    route_gate = cfg.objective == 'rc_first' and cfg.area_prune
    area_limit = baseline['area_um2'] - 1e-8
    oversized_proposals = 0
    oversized_records = []

    def pruned(plan):
        # Strict rc_first eligibility: area must be below the baseline area.
        if not gate:
            return False
        bound = area_bound(plan)
        return bound is not None and bound >= area_limit

    def oversized(plan, index, trial):
        nonlocal oversized_proposals
        if not route_gate:
            raise ValueError('evaluator reported an oversized routed plan with the routed-area gate off')
        routed = trial.get('routed_area_um2')
        if (
            isinstance(routed, bool)
            or not isinstance(routed, (int, float))
            or not math.isfinite(routed)
            or routed < area_limit
        ):
            raise ValueError('oversized disposition requires a finite routed area at or above baseline')
        oversized_proposals += 1
        record = {
            'index': index,
            'disposition': OVERSIZED,
            'plan_sha256': _plan_hash(plan),
            'routed_area_um2': float(routed),
            'baseline_area_um2': baseline['area_um2'],
            'reason': OVERSIZED_REASON,
        }
        oversized_records.append(record)
        if on_oversized:
            on_oversized(dict(record))

    interrupted = False
    pool = []  # (plan, label)
    cached = {}
    propose_takes_phase = _accepts_phase(propose)
    try:
        if cfg.objective == 'rc_first':
            # Pool generation stops after a run of non-new proposals, so a
            # model whose restarts saturate early still leaves budget for
            # refinement instead of spending every proposal on duplicates.
            patience = 2 * cfg.initial_pool_size
            stale = 0
            while (
                movable_units is not False
                and len(pool) < min(cfg.initial_pool_size, cfg.max_candidates)
                and proposals < cfg.max_proposals
                and stale < patience
            ):
                proposals += 1
                plan = _propose(propose, deepcopy(baseline['plan']), rng, 'pool', propose_takes_phase)
                if plan is None:
                    illegal_proposals += 1
                    stale += 1
                    continue
                try:
                    key = json.dumps(plan, sort_keys=True, allow_nan=False)
                except (TypeError, ValueError):
                    illegal_proposals += 1
                    stale += 1
                    continue
                if key not in seen:
                    seen.add(key)
                    if pruned(plan):
                        pruned_proposals += 1
                        stale += 1
                        continue
                    pool.append((deepcopy(plan), len(pool) + 1))
                    stale = 0
                else:
                    duplicate_proposals += 1
                    stale += 1
            if on_pool:
                on_pool([deepcopy(plan) for plan, _ in pool])
            if evaluate_batch is not None and cfg.workers > 1 and pool:
                # Pool plans carry labels 1..P, fixed before any result is known.
                items = [
                    (deepcopy(plan), index)
                    for plan, index in pool[: max(0, cfg.max_candidates - evaluations)]
                ]
                try:
                    results = list(evaluate_batch(items))
                    if len(results) != len(items):
                        raise RuntimeError(f'batch returned {len(results)} results for {len(items)} items')
                except Exception as exc:  # KeyboardInterrupt still reaches the handler below
                    results = [exc] * len(items)
                cached = {index: result for (_, index), result in zip(items, results)}
        labels = len(pool)
        while (
            movable_units is not False
            and evaluations < cfg.max_candidates
            and (pool or proposals < cfg.max_proposals)
        ):
            initial = bool(pool)
            if initial:
                plan, index = pool.pop(0)
            else:
                proposals += 1
                plan = _propose(propose, deepcopy(current['plan']), rng, 'refine', propose_takes_phase)
                if plan is None:
                    illegal_proposals += 1
                    continue
                try:
                    key = json.dumps(plan, sort_keys=True, allow_nan=False)
                except (TypeError, ValueError):
                    illegal_proposals += 1
                    continue
                if key in seen:
                    duplicate_proposals += 1
                    continue
                seen.add(key)
                if pruned(plan):
                    pruned_proposals += 1
                    continue
                labels += 1
                index = labels
            if index in cached:
                trial = cached.pop(index)
                if isinstance(trial, BaseException):
                    trial = _failed_trial(plan, index, trial)
            else:
                trial = evaluate(plan, index)
            if trial.get('disposition') == OVERSIZED:
                # Routed but not verified: a proposal, not an evaluation.
                oversized(plan, index, trial)
                continue
            evaluations += 1
            trial['phase'] = 'initial_pool' if initial else 'feedback'
            if cfg.objective == 'rc_first' and _measured(trial, cfg.objective):
                trial['rc_score'] = rc_score(trial, baseline) + quality_term(trial, cfg)
            trial['eligible'] = eligible(trial, baseline, cfg)
            accepted = False
            temperature = 0.1 * (0.005 / 0.1) ** ((evaluations - 1) / max(1, cfg.max_candidates - 1))
            if _measured(trial, cfg.objective):
                delta = _energy(current, baseline, cfg.objective, cfg.quality_weight) - _energy(
                    trial, baseline, cfg.objective, cfg.quality_weight
                )
                accepted = delta >= 0 or rng.random() < math.exp(max(-745.0, delta / temperature))
                if accepted:
                    current = deepcopy(trial)
                if trial['eligible'] and _better(trial, best, cfg.objective):
                    best = deepcopy(trial)
            trial['search_accepted'] = accepted
            trial['temperature'] = temperature
            records.append(trial)
            if on_record:
                on_record(trial, best)
            if cfg.objective == 'rc_first':
                measured = [r for r in records if _measured(r, 'rc_first')]
                qualifying = sorted(
                    [r for r in measured if r['eligible']],
                    key=lambda r: (r['rc_score'], r['area_um2'], r.get('index', 0)),
                )
                elites = (
                    qualifying
                    or sorted(measured, key=lambda r: (r['area_um2'], r['rc_score'], r.get('index', 0)))
                )[:4]
                if elites:
                    current = deepcopy(elites[(evaluations - 1) % len(elites)])
    except KeyboardInterrupt:
        interrupted = True
    tolerance = baseline['area_um2'] * TOL if cfg.objective == 'area_rc' else 1e-8
    improved = best['area_um2'] < baseline['area_um2'] - tolerance
    if not improved and cfg.objective in ('area_rc', 'rc_first'):
        best = deepcopy(baseline)
    if interrupted:
        termination_reason = 'interrupted'
    elif movable_units is False:
        termination_reason = 'no_movable_units'
    elif evaluations >= cfg.max_candidates:
        termination_reason = 'evaluation_budget'
    elif proposals and illegal_proposals == proposals and evaluations == 0:
        # Checked before the proposal budget: every attempt was illegal.
        termination_reason = 'no_legal_proposals'
    else:
        termination_reason = 'proposal_budget'
    return {
        'status': 'PASS' if improved and not interrupted else 'PARTIAL',
        'improved': improved,
        'interrupted': interrupted,
        'best': best,
        'baseline': baseline,
        'candidates': records,
        'evaluations': evaluations,
        'evaluated_proposals': evaluations,
        'duplicate_proposals': duplicate_proposals,
        'illegal_proposals': illegal_proposals,
        'pruned_proposals': pruned_proposals,
        'oversized_proposals': oversized_proposals,
        'oversized_records': oversized_records,
        'proposals': proposals,
        'termination_reason': termination_reason,
        'config': cfg.__dict__,
    }
