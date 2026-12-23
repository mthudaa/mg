"""verify.drc, verify.lvs, verify.pex on an existing GDS."""

from __future__ import annotations

import json
from pathlib import Path

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import ensure_pdk, pdk_kwargs, profile_for, record


def _gds(args) -> Path:
    p = Path(args["gds"])
    if not p.is_file():
        raise FileNotFoundError(f"GDS {args['gds']!r} not found")
    return p


#: Layer/datatype pairs that only one process draws. sky130 puts everything on
#: datatype 20 (diff 65, poly 66, met1 68); GF180 on datatype 0 (COMP 22,
#: Poly2 30, Metal1 34).
_SIGNATURE = {
    "sky130": {(65, 20), (66, 20), (68, 20)},
    "gf180": {(22, 0), (30, 0), (34, 0)},
}


def gds_family(gds: Path):
    """Recognize SkyWater, GF180 or IHP layer signatures when possible."""
    import gdstk

    pairs = set()
    try:
        for cell in gdstk.read_gds(str(gds)).cells:
            pairs.update((p.layer, p.datatype) for p in cell.polygons)
    except Exception:
        return None  # unreadable here: the checker reports it, as before
    # IHP Metal3 overlaps GF180 layer 30. Both SG13 variants use the
    # same lower metals, so never infer their stack from those layers.
    if pairs & {(133, 0), (134, 0)} and not pairs & {(22, 0), (34, 0)}:
        return "ihp-sg13g2"
    if pairs & {(8, 0), (10, 0), (126, 0)} and not pairs & {(22, 0), (34, 0)}:
        return "ihp"
    hit = [fam for fam, sig in _SIGNATURE.items() if pairs & sig]
    if len(hit) > 1:
        return "mixed"
    return hit[0] if hit else None


def profile_for_gds(args, gds: Path, netlist_text=None):
    """The PDK profile for a verify call on an existing GDS.

    Without ``--pdk`` the process is read from the GDS layers (and the
    netlist's models for LVS) instead of falling back to ``$PDK`` / GF180, so
    a sky130 layout is never judged against the GF180 decks. A GDS that draws
    neither signature keeps the old behaviour; one that draws both, or one
    that contradicts an explicit ``--pdk``, is a usage error.
    """
    from mg import pdk_profile
    from mg.agent.cli import UsageError

    seen = gds_family(gds)
    explicit = args.get("pdk")
    if seen == "ihp-sg13g2" and (not explicit or pdk_profile.resolve(explicit).name != seen):
        raise UsageError("IHP TopMetal2 or TopVia2 requires --pdk sg13g2")
    if seen == "ihp" and (not explicit or not pdk_profile.resolve(explicit).is_ihp):
        raise UsageError("IHP GDS requires explicit --pdk sg13g2 or --pdk sg13cmos")
    if seen == "mixed" and not explicit:
        raise UsageError(
            f"{gds.name} draws both sky130 and GF180 layers; pass --pdk to say "
            f"which process to verify against"
        )
    if not explicit and seen in _SIGNATURE:
        if netlist_text is not None:
            try:
                from_netlist = pdk_profile.for_netlist(netlist_text)
            except pdk_profile.ProfileError:
                from_netlist = None
            if from_netlist is not None and from_netlist.family != seen:
                raise UsageError(
                    f"the GDS layers are {seen} but the netlist models belong to "
                    f"{from_netlist.family}; pass --pdk to choose"
                )
        args = dict(args, pdk=seen)
    prof = profile_for(args, netlist_text)
    if explicit and seen in _SIGNATURE and prof.family != seen:
        raise UsageError(f"--pdk {explicit} ({prof.family}) but {gds.name} draws {seen} layers")
    return prof


def _top_cell(gds: Path, given) -> str:
    if given:
        return given
    import gdstk

    tops = gdstk.read_rawcells(str(gds))
    lib = gdstk.read_gds(str(gds))
    top = lib.top_level()
    return top[0].name if top else next(iter(tops))


def _bjt_provenance(result, record):
    """Expose evidence for a format translation; never infer verification."""
    if not record or not (record.get("count") or record.get("checked_count")):
        return
    result.metrics["bjt_normalization"] = {
        key: record[key]
        for key in (
            "count",
            "checked_count",
            "transform",
            "models",
            "raw_sha256",
            "normalized_sha256",
            "delivered_sha256",
        )
        if key in record
    }
    result.metrics["pnp_normalization"] = result.metrics["bjt_normalization"]
    for key, field in (("pnp_raw_extraction", "raw_path"), ("pnp_normalization_manifest", "manifest")):
        path = record.get(field)
        if path and Path(path).is_file():
            result.artifacts[key] = runio.rel(path)
            result.artifacts[key.replace('pnp_', 'bjt_', 1)] = runio.rel(path)


def _bjt_defaults_provenance(result, record):
    if not record or not record.get('checked_count'):
        return
    result.metrics['bjt_lvs_defaults'] = {
        key: record[key] for key in ('count', 'checked_count', 'status') if key in record
    }
    for key, field in (
        ('bjt_lvs_defaults_manifest', 'manifest'),
        ('bjt_lvs_layout', 'layout_path'),
        ('bjt_lvs_schematic', 'schematic_path'),
    ):
        path = record.get(field)
        if path and Path(path).is_file():
            result.artifacts[key] = runio.rel(path)


SIGNOFF_DECK_VARIANT = "SIGNOFF_DECK_VARIANT"


def _patch_names(compat) -> list:
    """Names of the compatibility patches a Magic/netgen/PEX record applied."""
    if not isinstance(compat, dict):
        return []
    names = [p.get("name") for p in compat.get("patches") or [] if isinstance(p, dict)]
    if compat.get("patch"):
        names.append(compat["patch"])
    return [n for n in dict.fromkeys(names) if n]


def _deck_config(drc_signoff) -> dict | None:
    """The KLayout sign-off configuration; another engine's only without KLayout."""
    results = [
        e for e in (drc_signoff or {}).get("results") or [] if isinstance(e, dict) and e.get("deck_config")
    ]
    chosen = [e for e in results if e.get("engine") == "klayout"] or results
    return dict(chosen[0]["deck_config"]) if chosen else None


def signoff_evidence(profile, *, drc_signoff=None, drc_magic=None, lvs=None, pex=None) -> dict:
    """Which deck judged the layout and which patches were applied.

    ``deck_config`` is ``None`` when no foundry deck ran. ``compatibility_patches``
    lists the names over DRC, LVS and PEX, each once. Nothing here changes a status.
    """
    compats = [drc_magic.get("compatibility") if isinstance(drc_magic, dict) else None]
    compats += [
        e.get("compatibility") for e in (drc_signoff or {}).get("results") or [] if isinstance(e, dict)
    ]
    if isinstance(lvs, dict):
        compats += [lvs.get("compatibility"), lvs.get("netgen_compatibility")]
    if isinstance(pex, dict):
        compats.append(pex.get("compatibility"))
    patches = list(dict.fromkeys(n for c in compats for n in _patch_names(c)))
    return {"deck_config": _deck_config(drc_signoff), "compatibility_patches": patches}


def add_deep_discrepancy(r: Result, drc_signoff) -> None:
    """Report KLayout deep-only markers (deep mode reported, flat re-run did not).

    Deep-only markers in the PDK's library cells are a warning and the verdict
    is the flat run's. Deep-only markers in the top cell or any other designer
    cell keep the deep FAIL and are an error issue naming those cells.
    """
    from mg.drc import deep_discrepancy_issues

    for i in deep_discrepancy_issues(drc_signoff):
        i = dict(i)
        r.issue(i.pop("code"), i.pop("message"), severity=i.pop("severity"), **i)


def add_signoff_evidence(r: Result, profile, **sources) -> None:
    """Put :func:`signoff_evidence` into ``r`` and warn when the deck is not the default."""
    add_deep_discrepancy(r, sources.get("drc_signoff"))
    magic = sources.get("drc_magic") or {}
    engines = (sources.get("drc_signoff") or {}).get("results", [])
    decks = magic.get("magic_decks") or next(
        (item["magic_decks"] for item in engines if item.get("magic_decks")), None
    )
    if decks:
        r.metrics["magic_decks"] = decks
        if decks["installed"]["clean"] != decks["compatibility"]["clean"]:
            r.issue(
                "MAGIC_DECK_DISAGREEMENT",
                "Installed Magic and the SKY130 resistor compatibility rule disagree",
                hint="Inspect both reports in metrics.magic_decks before changing any resistor dimensions",
            )
    evidence = signoff_evidence(profile, **sources)
    r.metrics.update({"compatibility_patches": evidence["compatibility_patches"]})
    dc = evidence["deck_config"]
    if dc is None:
        return
    r.metrics["deck_config"] = dc
    default = getattr(profile, "klayout_variant", None)
    variant = dc.get("variant")
    if default and variant and variant != default:
        stacks = dc.get("stacks") or {}
        reason = (
            "the layout contains a Metal2/Metal3 MIM plate, which MIM option B "
            "(variant D) cannot sign off (MIMTM.3)"
            if stacks.get("m2m3")
            else "the deck was selected for this layout"
        )
        r.issue(
            SIGNOFF_DECK_VARIANT,
            f"DRC sign-off was judged by foundry deck variant {variant} "
            f"(MIM option {dc.get('mim_option')}, {dc.get('metal_level')}), not by the "
            f"profile default variant {default} because {reason}",
            severity="warning",
            hint=f"this verdict is a variant {variant} verdict only; it is not a variant "
            f"{default} verdict. Read metrics.deck_config before quoting it as "
            "variant-D sign-off",
        )


def _check_overlay_deck(args) -> None:
    from mg import pdk_profile
    from mg.agent.cli import UsageError
    from mg.agent.handlers import pdk_path_arg

    try:
        pdk_profile.check_deck_override(pdk_path_arg(args))
    except pdk_profile.ProfileError as e:
        raise UsageError(str(e)) from e


def add_drc_detail(r: Result, ctx, prof, signoff: dict, args, snapshot=None, reason=None) -> None:
    """Per-violation entries (engine, rule, layer, bbox um, nets) in ``r.metrics``.

    Additive only: the verdict and the per-rule counts are untouched.
    """
    from mg import drc_detail

    limit = args.get("drc_detail_limit")
    try:
        detail = drc_detail.collect(
            signoff,
            ctx.run_dir,
            snapshot=snapshot,
            profile=prof,
            limit=drc_detail.DEFAULT_LIMIT if limit is None else int(limit),
            reason=reason,
        )
    except Exception as e:  # noqa: BLE001
        r.issue("DRC_DETAIL_UNAVAILABLE", f"{type(e).__name__}: {e}", severity="warning")
        return
    path = detail.pop("drc_violations_file", None)
    r.metrics.update(detail)
    unavailable = [
        v for v in detail.get("drc_violations") or [] if str(v.get("owner", "")).startswith("unavailable")
    ]
    if unavailable:
        r.issue(
            "DRC_ATTRIBUTION_UNAVAILABLE",
            f"{len(unavailable)} listed violation(s) carry no net attribution: {unavailable[0]['owner']}",
            severity="info",
            hint="pass --layout <layout.json> (the layout.json that layout generate "
            "wrote for this exact GDS); it is used only when its recorded "
            "gds_sha256 and cell match the GDS being checked",
        )
    if path:
        r.artifacts["drc_violations"] = runio.rel(path)


def _layout_snapshot(args, gds: Path, cell: str):
    """``(snapshot, reason, warning)``: layout.json with the router's segment records.

    ``--layout`` names it, else the one beside the GDS.  Nets are only named
    when the file provably describes *this* GDS: same cell and the recorded
    ``gds_sha256`` equals the GDS's digest.  Otherwise ``(None, why)`` and the
    violations are reported with owner "unavailable (why)" - a layout.json left
    over from an earlier or different layout would name the wrong nets.

    An explicit ``--layout`` is the caller's assertion that the file applies
    (e.g. a GDS edited after layout.generate, to study one violation): the
    snapshot is used and the third element carries a warning that the GDS hash
    could not be confirmed.
    """
    cand = args.get("layout")
    p = Path(cand) if cand else gds.parent / "layout.json"
    if p.is_dir():
        p = p / "layout.json"
    if not p.is_file():
        return None, "no layout.json beside the GDS (pass --layout)", None
    try:
        snap = json.loads(p.read_text())
    except (OSError, ValueError):
        return None, f"{p.name} is unreadable", None
    if snap.get("cell") != cell:
        return None, f"{p.name} describes cell {snap.get('cell')!r}, not {cell!r}", None
    if "segments" not in snap:
        return None, f"{p.name} has no router segment records (written by an older mg)", None
    want = snap.get("gds_sha256")
    from mg.drc import _digest

    if not want:
        why = f"{p.name} records no GDS hash (legacy file), so it cannot be tied to this GDS"
    elif want != _digest(str(gds)):
        why = f"{p.name} was written for a different GDS (sha256 mismatch)"
    else:
        return snap, None, None
    if cand:
        return snap, None, why + "; used because --layout was given explicitly"
    return None, why, None


def drc(args, ctx) -> Result:
    r = Result(tool="verify.drc")
    gds = _gds(args)
    prof = profile_for_gds(args, gds)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    cell = _top_cell(gds, args.get("cell"))
    from mg.drc import run_dual_drc

    ctx.stage(f"DRC with {', '.join(prof.drc_engines)}")
    _check_overlay_deck(args)
    with prof.env(**pdk_kwargs(args)):
        s = run_dual_drc(
            str(gds),
            cell_name=cell,
            workdir=str(ctx.run_dir),
            engines=prof.drc_engines,
            primary=prof.drc_primary,
        )
    d = s.as_dict()
    from mg.checks import input_provenance

    inputs = input_provenance(str(gds), cell)
    inputs["pdk"] = prof.name
    inputs["gds_sha256_short"] = next(
        (e.get("gds_sha256") for e in d.get("results") or [] if e.get("gds_sha256")), None
    )
    r.metrics = {
        "verdict": d.get("verdict"),
        "pdk": prof.name,
        "cell": cell,
        "inputs": inputs,
        "engines": {
            e.get("engine"): {"status": e.get("status"), "violations": e.get("violations")}
            for e in d.get("results") or []
        },
    }
    for e in d.get("results") or []:
        compatibility = e.get("compatibility")
        if e.get("engine") == "magic" and compatibility:
            r.metrics["magic_compatibility"] = {
                key: compatibility[key]
                for key in ("patch", "original_sha256", "patched_sha256")
                if key in compatibility
            }
            for key, field in (
                ("magic_compatibility_manifest", "manifest"),
                ("magic_patched_technology", "patched_tech"),
                ("magic_rcfile", "rcfile"),
            ):
                path = compatibility.get(field)
                if path and Path(path).is_file():
                    r.artifacts[key] = runio.rel(path)
        for rule, n in sorted((e.get("rules") or {}).items(), key=lambda kv: -kv[1])[:10]:
            r.issue("DRC_RULE", f"{e.get('engine')}: {rule} x{n}", rule=rule, engine=e.get("engine"))
        if e.get("status") in ("NOT_CONFIGURED", "ERROR"):
            r.issue(
                "DRC_ENGINE_" + e.get("status"), f"{e.get('engine')}: {e.get('message')}", hint="mg doctor"
            )
        # a KLayout run that died half way (deep or flat) is reported as such,
        # also when the deep FAIL stands because its flat re-run did not finish
        for err in (e.get("deck_error"), (e.get("flat_run") or {}).get("deck_error")):
            if err:
                r.issue(
                    err.get("code", "KLAYOUT_DECK_ERROR"),
                    f"{e.get('engine')} {err.get('mode')}: {err.get('error')}"
                    + (f" (last rule executed: {err['last_rule']})" if err.get("last_rule") else ""),
                    severity="error",
                    mode=err.get("mode"),
                    exit=err.get("exit"),
                    last_rule=err.get("last_rule"),
                    log=err.get("log"),
                    hint="the deck did not finish, so this run is not a verdict; see the log",
                )
        if e.get("report_path"):
            r.artifacts[f"{e.get('engine')}_report"] = runio.rel(e["report_path"])
    add_signoff_evidence(r, prof, drc_signoff=d)
    snap, why, warn = _layout_snapshot(args, gds, cell)
    add_drc_detail(r, ctx, prof, d, args, snap, why)
    if warn:
        r.issue(
            "DRC_ATTRIBUTION_UNVERIFIED",
            warn,
            severity="warning",
            hint="net names come from a layout.json that is not provably this GDS",
        )
    r.artifacts["summary"] = runio.rel(ctx.run_dir / "verification" / "drc_summary.json")
    ok = d.get("verdict") == "PASS"
    r.set("PASS" if ok else "FAIL", f"{cell}: DRC sign-off {d.get('verdict')} — {d.get('reason', '')}"[:300])
    record(
        args.get("design"),
        stage="drc",
        status=r.status,
        artifact=ctx.run_dir / "verification" / "drc_summary.json",
    )
    return r


def lvs(args, ctx) -> Result:
    r = Result(tool="verify.lvs")
    net_path = Path(args["netlist"])
    if not net_path.is_file():
        raise FileNotFoundError(f"netlist {args['netlist']!r} not found")
    text = net_path.read_text()
    gds = _gds(args)
    prof = profile_for_gds(args, gds, text)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    from mg.agent.handlers import subckt_name

    cell = args.get("cell") or subckt_name(text)
    from mg.checks import run_lvs
    from mg.pipeline import _canonical_passive_params

    sch = ctx.run_dir / f"{cell}.spice"
    sch.write_text(_canonical_passive_params(text, prof))
    ctx.stage("extraction + netgen")
    with prof.env(**pdk_kwargs(args)):
        res = run_lvs(str(gds), str(sch), cell_name=cell, workdir=str(ctx.run_dir))
    summ = res.get("summary") or {}
    inputs = dict(res.get("inputs") or {})
    inputs["pdk"] = prof.name
    r.metrics = {
        "match": bool(res.get("match")),
        "pdk": prof.name,
        "cell": cell,
        "inputs": inputs,
        "device_mismatch": summ.get("device_mismatch"),
        "net_mismatch": summ.get("net_mismatch"),
        "mismatch_counts_reason": summ.get("mismatch_counts_reason"),
        "device_counts": summ.get("device_counts"),
        "net_counts": summ.get("net_counts"),
        "property_errors": summ.get("property_errors"),
    }
    add_signoff_evidence(r, prof, lvs=res)
    _bjt_provenance(r, res.get("bjt_normalization") or res.get("pnp_normalization"))
    _bjt_defaults_provenance(r, res.get('bjt_lvs_defaults'))
    if res.get("report_path"):
        r.artifacts["report"] = runio.rel(res["report_path"])
    r.artifacts["schematic"] = runio.rel(sch)
    if res.get("match"):
        r.set("PASS", f"{cell}: LVS match ({summ.get('message', '')})")
    else:
        r.set("FAIL", f"{cell}: {summ.get('message', 'LVS mismatch')}")
        r.issue(
            "LVS_MISMATCH",
            str(summ.get("message")),
            hint="see artifacts.report; missing devices or split nets are the usual causes",
        )
    record(args.get("design"), stage="lvs", status=r.status, artifact=res.get("report_path"))
    return r


def pex(args, ctx) -> Result:
    r = Result(tool="verify.pex")
    gds = _gds(args)
    prof = profile_for_gds(args, gds)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    cell = _top_cell(gds, args.get("cell"))
    from mg.checks import run_pex

    mode = args.get("mode", 2)
    if type(mode) is not int or mode not in (1, 2, 3):
        raise ValueError("PEX mode must be 1, 2 or 3")
    ctx.stage("Magic PEX")
    with prof.env(**pdk_kwargs(args)):
        res = run_pex(str(gds), cell_name=cell, mode=mode, workdir=str(ctx.run_dir))
    path = res.get("pex_path")
    pex_inputs = dict(res.get("inputs") or {})
    pex_inputs["pdk"] = prof.name
    from mg.pex_evidence import inspect_pex

    evidence = inspect_pex(path, cell, mode)
    if evidence["valid"]:
        caps, ress = evidence["capacitors"], evidence["resistors"]
        r.metrics = {
            "pdk": prof.name,
            "cell": cell,
            "inputs": pex_inputs,
            "parasitic_caps": caps,
            "parasitic_res": ress,
        }
        r.artifacts["pex"] = runio.rel(path)
        if res.get("provenance"):
            r.metrics["provenance"] = res["provenance"]
            prov_file = Path(path).parent / "pex_provenance.json"
            if prov_file.is_file():
                r.artifacts["pex_provenance"] = runio.rel(prov_file)
        _bjt_provenance(r, res.get("bjt_normalization") or res.get("pnp_normalization"))
        r.set("PASS", f"{cell}: extracted {caps} C and {ress} R parasitics")
        r.next = [f"mg sim run {runio.rel(path)} --analysis op --post-layout"]
    else:
        r.metrics["inputs"] = pex_inputs
        r.set("FAIL", f"{cell}: incomplete PEX {evidence}")
        r.issue("PEX_FAILED", str(res.get("summary")), log=(res.get("log") or "")[-800:])
    r.metrics["pex_evidence"] = evidence
    add_signoff_evidence(r, prof, pex=res)
    record(
        args.get("design"),
        stage="pex",
        status=r.status,
        artifact=path if path and Path(path).is_file() else None,
    )
    return r
