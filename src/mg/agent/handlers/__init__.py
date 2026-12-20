"""Handlers behind the agent tools. Each takes ``(args, ctx)`` and returns a
:class:`mg.agent.envelope.Result`; see :mod:`mg.agent.registry` for the
input schemas. Shared helpers live here."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from mg.agent import runio


def load_obj(value: Any, what: str) -> Any:
    """An inline object, or the JSON file a string names."""
    if value is None or isinstance(value, (dict, list)):
        return value
    p = Path(str(value))
    if p.is_file():
        return json.loads(p.read_text())
    raise FileNotFoundError(f"{what}: {value!r} is neither an object nor a JSON file")


def workspace_netlist(design: Optional[str]) -> Optional[Path]:
    if not design:
        return None
    from mg.output_paths import _contained_path

    root = runio.source_path(design)
    p = _contained_path(root, root / "generated_netlist.spice")
    return p if p.is_file() else None


def read_netlist(args: Dict[str, Any]) -> Tuple[str, Path]:
    """The netlist text and its path, from --netlist or the design workspace."""
    path = args.get("netlist")
    if path:
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"netlist {path!r} not found")
        return p.read_text(), p
    ws = workspace_netlist(args.get("design"))
    if ws:
        return ws.read_text(), ws
    from mg.agent.cli import UsageError

    raise UsageError(
        "no netlist: pass a SPICE file, or --design <name> for a workspace that has generated_netlist.spice"
    )


def subckt_name(text: str) -> str:
    m = re.search(r"^\s*\.subckt\s+(\S+)", text, re.IGNORECASE | re.MULTILINE)
    if not m:
        from mg.agent.cli import UsageError

        raise UsageError("the netlist has no .subckt line")
    return m.group(1)


def subckt_ports(text: str) -> list:
    m = re.search(r"^\s*\.subckt\s+\S+\s+(.*)$", text, re.IGNORECASE | re.MULTILINE)
    return [p for p in (m.group(1).split() if m else []) if "=" not in p]


def pdk_path_arg(args: Dict[str, Any]) -> Optional[str]:
    """The explicit overlay directory, or None for the installed variant."""
    value = args.get("pdk_path")
    return None if value is None else str(value)


def profile_for(args: Dict[str, Any], text: Optional[str] = None):
    from mg import pdk_profile
    from mg.agent.cli import UsageError

    if text is not None:
        profile = pdk_profile.for_netlist(text, args.get("pdk"))
    else:
        profile = pdk_profile.resolve(args.get("pdk"))
    if pdk_path_arg(args) is not None:
        # An overlay must be a complete tree of exactly the requested
        # variant. A bad or mismatched overlay is a usage error, never a
        # silent switch to the installed PDK.
        try:
            profile.validate_path(pdk_path_arg(args))
        except pdk_profile.ProfileError as e:
            raise UsageError(f"--pdk-path: {e}") from e
    return profile


def pdk_kwargs(args: Dict[str, Any]) -> Dict[str, str]:
    """``{"pdk_path": ...}`` only when an overlay was given, so call sites that
    do not use an overlay keep their original call shape."""
    pdk_path = pdk_path_arg(args)
    return {} if pdk_path is None else {"pdk_path": pdk_path}


def pdk_scope(profile, args: Dict[str, Any]):
    """Environment scope for one call: the overlay when given, else unchanged."""
    import contextlib

    pdk_path = pdk_path_arg(args)
    if pdk_path is None:
        return contextlib.nullcontext(profile)
    return profile.env(pdk_path=pdk_path)


def ensure_pdk(profile, result, pdk_path=None) -> bool:
    """Record NOT AVAILABLE on the result when the PDK is not installed."""
    if profile.installed(pdk_path=pdk_path):
        return True
    path = profile.validate_path(pdk_path) if pdk_path is not None else profile.path()
    result.set("NOT AVAILABLE", f"PDK {profile.name} is not installed at {path}")
    result.issue("PDK_MISSING", f"{profile.name} not found at {path}", hint=profile.install_hint)
    return False


def env_note() -> Dict[str, str]:
    return {k: os.environ.get(k, "") for k in ("PDK", "PDK_ROOT")}


# ── experiment.json bookkeeping ───────────────────────────────────────

_STAGE_MAP = {
    "pre_simulation": "pre_simulation",
    "post_simulation": "post_simulation",
    "drc": "drc",
    "lvs": "lvs",
    "pex": "pex",
}


def record(
    design: Optional[str],
    *,
    stage: Optional[str] = None,
    status: Optional[str] = None,
    artifact: Any = None,
    netlist_valid: Optional[bool] = None,
    gds: Any = None,
) -> None:
    """Update ``<output_root>/<design>/experiment.json`` if this run belongs to one.

    Uses :class:`mg.experiment_manifest.ExperimentManifest`, so the record
    keeps the project's schema and its PASS rules. Best effort: an older
    hand-written or invalid record is left alone.
    """
    if not design:
        return
    try:
        from mg.config import repo_root
        from mg.experiment_manifest import ExperimentManifest

        ws = runio.results_path(design)
        path = ws / "experiment.json"
        if not path.is_file():
            return
        m = ExperimentManifest.load(path, repository_root=repo_root(), output_root=runio.out_root())

        def relp(p):
            return Path(p).resolve().relative_to(ws.resolve()).as_posix()

        if netlist_valid is not None:
            m.mark_netlist(valid=netlist_valid)
        if gds is not None:
            m.mark_gds(generated=bool(gds), artifact_path=relp(gds) if gds else None)
        if stage in _STAGE_MAP and status:
            m.set_stage(_STAGE_MAP[stage], status, artifact_path=relp(artifact) if artifact else None)
        final = m.infer_final_status()
        if final.value == "PASS" and m.api_calls < 1:
            # ExperimentManifest reserves PASS for LLM experiments with a
            # recorded API call. A run driven interactively by an agent has
            # none on record, so it stays PARTIAL and says why.
            from mg.experiment_manifest import ExperimentStatus

            final = ExperimentStatus.PARTIAL
            m.metadata["final_status_note"] = (
                "every stage PASS; final PASS also needs >= 1 recorded API "
                "call (api_calls), which an agent-driven run does not log"
            )
        m.final_status = final
        m.write(ws, repository_root=repo_root(), output_root=runio.out_root())
    except Exception as e:  # noqa: BLE001
        print(f"[WORKSPACE] experiment.json not updated: {type(e).__name__}: {e}")


def resolve_router_config(args):
    """Design JSON/workspace defaults, then explicit CLI RouterConfig overrides."""
    from mg.config import repo_root
    from mg.output_paths import _reject_secrets
    from mg.router import RouterConfig

    value = args.get('config')
    if isinstance(value, str):
        path = Path(value)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('design config must be a repository-relative JSON path')
        _reject_secrets(path)
        root = Path(repo_root()).resolve()
        path = (root / path).resolve()
        _reject_secrets(path)
        if not path.is_relative_to(root) or path.suffix.lower() != '.json':
            raise ValueError('design config must be a repository-relative JSON file without secrets')
        value = json.loads(path.read_text())
    elif value is None and args.get('design'):
        workspace = runio.source_path(args['design']).resolve()
        path = workspace / 'design.json'
        if path.exists():
            resolved = path.resolve()
            _reject_secrets(resolved)
            if not resolved.is_relative_to(workspace):
                raise ValueError('workspace design config escapes workspace')
            value = json.loads(resolved.read_text())
    if value is not None and not isinstance(value, dict):
        raise ValueError('design config must be an object')
    layout = (value or {}).get('layout', value or {})
    if not isinstance(layout, dict):
        raise ValueError('design layout config must be an object')
    configured = layout.get('router', {})
    if isinstance(configured, str):
        configured = {'preset': configured}
    if not isinstance(configured, dict):
        raise ValueError('design router config must be an object')
    overrides = args.get('router') or {}
    if isinstance(overrides, str):
        overrides = {'preset': overrides}
    if not isinstance(overrides, dict):
        raise ValueError('router overrides must be an object')
    flat = {key: value for key, value in layout.items() if key in vars(RouterConfig())}
    merged = {**flat, **configured, **overrides}
    profile = _router_profile(args)
    if not merged and (args.get("hints") or args.get("isolation")):
        from mg.unified_layout import isolation_hints, requested

        hints = load_obj(args.get("hints"), "hints")
        if profile is not None:
            hints = isolation_hints(profile, hints, args.get("isolation"))
        if requested(hints):
            return merged
    if profile is not None and profile.is_ihp:
        return merged
    from mg.routing_policy import PresetViolation, preset_violations

    try:
        if merged.get('preset') or (profile is not None and profile.routing_policy):
            # A PDK with a routing policy (sky130A: li1 is local-only) always gets
            # it; whatever the user set above still wins. GF180 has none and takes
            # the unchanged branch below, unless a named preset is requested.
            cfg = RouterConfig.for_profile(profile, **merged)
        else:
            cfg = RouterConfig(**merged)
        if args.get('forbid_metal5') and profile is not None:
            bad = preset_violations(profile, cfg.layer_policy())
            if bad:
                raise PresetViolation('forbid_metal5: ' + '; '.join(bad))
    except PresetViolation as e:
        from mg.agent.cli import UsageError

        raise UsageError(str(e))
    return {**merged, **cfg.layer_policy()}


def _router_profile(args):
    """The PDK profile a router config is for, or None when it cannot be told.

    Never raises: an unreadable netlist or a bad overlay is reported by the
    stage that needs it, and None leaves the GF180 behaviour untouched.
    """
    from mg import pdk_profile

    try:
        try:
            text, _ = read_netlist(args)
        except Exception:
            text = None
        if text is not None:
            return pdk_profile.for_netlist(text, args.get('pdk'))
        if args.get('pdk'):
            return pdk_profile.resolve(args['pdk'])
    except Exception:
        return None
    return None
