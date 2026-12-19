"""Resolve GF180 isolation requests once, without changing the circuit."""

from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy

from mg.macro import MacroConfig


@dataclass(frozen=True)
class IsolationSelection:
    mode: str
    macro: MacroConfig
    source: str


def resolve_isolation(isolation=None, macro_config=None, placement_config=None):
    """Translate old guardring/placement settings into one explicit policy.

    Ordinary framing permits necessary isolation. It never rewires an NMOS
    bulk or strips an intrinsic well from a fixed foundry device.
    """
    if isolation is not None and isolation not in ('dnwell', 'unified_dnwell', 'auto'):
        raise ValueError('isolation must be dnwell, unified_dnwell or auto')
    raw = (
        macro_config.as_dict()
        if isinstance(macro_config, MacroConfig)
        else deepcopy({} if macro_config is None else macro_config)
    )
    if not isinstance(raw, dict):
        raise ValueError('macro configuration must be an object')
    # Validate before interpreting a legacy selector.
    macro = MacroConfig.from_dict(raw)
    ring_mode = None
    if 'guardring' in raw and macro.enabled:
        ring_mode = 'dnwell' if macro.guardring == 'dnwell' else 'auto'
    explicit = getattr(placement_config, '_explicit_isolation_options', set())
    placement_mode = None
    if 'with_dnwell' in explicit:
        placement_mode = 'dnwell' if placement_config.with_dnwell else 'auto'
    choices = [v for v in (isolation, ring_mode, placement_mode) if v is not None]
    norm_choices = {('dnwell' if v == 'unified_dnwell' else v) for v in choices}
    if len(norm_choices) > 1:
        raise ValueError(
            'conflicting isolation choices in isolation, macro guardring or placement.with_dnwell'
        )
    mode = (
        'unified_dnwell'
        if isolation == 'unified_dnwell'
        else next(iter(choices), 'dnwell' if macro.enabled else 'auto')
    )
    raw['guardring'] = 'dnwell' if mode in ('dnwell', 'unified_dnwell') else 'ordinary'
    source = (
        'isolation'
        if isolation is not None
        else 'macro.guardring'
        if ring_mode
        else 'placement.with_dnwell'
        if placement_mode
        else 'default'
    )
    return IsolationSelection(mode, MacroConfig.from_dict(raw), source)


def prepare_device_isolation(ctx, cfg):
    """Set per-run isolation state; keep intrinsic Device flags immutable."""
    mode = getattr(cfg, 'isolation_mode', None) or ('dnwell' if cfg.with_dnwell else 'auto')
    substrate = getattr(cfg, 'substrate_ground', None)
    ground = (
        {substrate.casefold()}
        if substrate
        else ({n.casefold() for n in ctx.ground_nets} or {'0', 'gnd', 'vss'})
    )
    chosen, reasons = set(), {}
    for name, dev in ctx.devices.items():
        if dev.kind != 'nmos':
            continue
        body = (dev.terminals.get('body') or dev.terminals.get('b') or '').casefold()
        if mode in ('dnwell', 'unified_dnwell'):
            reason = 'unified deep-nwell mode' if mode == 'unified_dnwell' else 'deep-nwell mode'
        elif name in cfg.dnwell_devices:
            reason = 'explicit device request'
        elif getattr(dev, 'needs_dnwell', False):
            reason = 'device isolation requirement'
        elif body and body not in ground:
            reason = 'independent NMOS body bias'
        else:
            continue
        chosen.add(name)
        reasons[name] = reason
    for name in cfg.dnwell_devices:
        if name not in ctx.devices or ctx.devices[name].kind != 'nmos':
            raise ValueError(f'dnwell_devices: {name!r} is not an NMOS instance in this design')
    previous = -1
    while previous != len(chosen):
        previous = len(chosen)
        for group in ctx.matching_groups.values():
            if chosen.intersection(group.devices):
                for name in group.devices:
                    if name in ctx.devices and ctx.devices[name].kind == 'nmos' and name not in chosen:
                        chosen.add(name)
                        reasons[name] = f'matching group {group.name}'
    cfg.resolved_dnwell_devices = chosen
    cfg.isolation_reasons = reasons


def isolation_report(ctx, component, pdk, selection, cfg):
    """Measure final geometry rather than infer well presence from a flag."""
    try:
        layer = tuple(pdk.get_glayer('dnwell'))
        polys = component.get_polygons(by_spec=True).get(layer, [])
    except (KeyError, ValueError):
        polys = []
    records = []
    island_of = {name: island['ref'] for island in ctx.islands.values() for name in island['members']}
    for name, dev in ctx.devices.items():
        ref = island_of.get(name) or ctx.references.get(name)
        observed = bool(ref.get_polygons(by_spec=True).get(layer, [])) if polys and ref is not None else False
        fixed_dnw = observed and dev.kind == 'bjt'
        reason = cfg.isolation_reasons.get(name)
        if fixed_dnw:
            reason = 'intrinsic foundry BJT well; collector connection preserved'
        body_net = (
            dev.terminals.get('s') or dev.terminals.get('c')
            if dev.kind == 'bjt'
            else dev.terminals.get('body')
        )
        if dev.kind == 'nmos' and bool(reason) != observed:
            raise ValueError(f'{name}: generated deep-nwell geometry disagrees with isolation policy')
        records.append(
            {
                'device': name,
                'model': dev.model,
                'isolated': observed,
                'contains_dnwell': observed,
                'reason': reason or 'substrate-connected or native Nwell device',
                'body_net': body_net,
            }
        )
    effective = (
        'substrate'
        if not polys
        else 'unified_dnwell'
        if selection.mode == 'unified_dnwell'
        else 'dnwell'
        if selection.mode == 'dnwell'
        else 'selective'
    )
    return {
        'schema': 'mg.isolation/1',
        'requested': selection.mode,
        'source': selection.source,
        'effective': effective,
        'contains_dnwell': bool(polys),
        'dnwell_polygon_count': len(polys),
        'devices': records,
    }
