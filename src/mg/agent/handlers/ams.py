"""Agent entry points for typed composition and the GF180 AMS demonstration."""

from mg.compat import schema_id
import json
import subprocess
import sys
from pathlib import Path
from mg.agent.envelope import Result
from mg.agent import runio


def _load(args):
    from mg.config import repo_root
    from mg.composition import local_path

    root = Path(repo_root()).resolve()
    path = local_path(root, args['config'])
    return root, path, json.loads(path.read_text())


def _mixed(args, root, tool, ctx):
    from mg.rtl import read_design
    from mg.agent.handlers.rtl import generate

    if args.get("fixed_geometry") is not None or args.get("tt_power_pins"):
        raise ValueError("fixed geometry and TinyTapeout power pins are unsupported in mg.rtl/1")
    cfg, _ = read_design(root, args["config"])
    if not cfg.get("spice_macros"):
        raise ValueError("mixed integration requires spice_macros")
    stage = args.get("stage", "all")
    if stage not in ("leaves", "electrical", "compose", "all"):
        raise ValueError("supported mixed RTL stages are leaves, electrical, compose and all")
    if tool == "ams.run" and stage in ("electrical", "all") and not cfg.get("testbench"):
        raise ValueError("provide a self-checking testbench, or request stage compose for physical checks")
    result = generate(
        dict(
            config=args["config"],
            prepare_only=args.get("prepare_only") or stage == "leaves",
            electrical_only=stage == "electrical",
            timeout=args.get("timeout", 7200),
        ),
        ctx,
    )
    result.tool = tool
    if result.status == "PASS" and "manifest" in result.artifacts:
        result.artifacts["macro_manifest"] = result.artifacts["manifest"]
    return result


def _check_mixed(root, args, ctx):
    from mg.rtl import read_design

    design, _ = read_design(root, args["config"])
    if not design.get("spice_macros"):
        raise ValueError("expected RTL and at least one SPICE macro")
    from mg import ip_package
    from mg.agent.handlers import ip
    from mg.pdk_profile import by_name
    from mg.netlist_check import validate_layout_netlist
    from mg.composition import local_path

    for entry in design["spice_macros"]:
        if "package" in entry:
            checked = ip.check(entry, ctx)
            if checked.status != "PASS":
                raise ValueError(str(checked.issues))
            meta, _ = ip.views(checked.artifacts["manifest"])
            ip_package.require_compatible(meta, ip_package.installed_pdk(design["pdk"]))
            if ip_package.category(meta) != "analog":
                raise ValueError("spice_macros requires an analog IP")
        else:
            validate_layout_netlist(local_path(root, entry["netlist"]).read_text(), by_name(design["pdk"]))
    return dict(
        pdk=design["pdk"],
        top=design["top"],
        macro_count=len(design["spice_macros"]),
        testbench=bool(design.get("testbench")),
    )


def check(args, ctx):
    root, path, cfg = _load(args)
    if schema_id(cfg.get("schema")) == "mg.rtl/1":
        try:
            metrics = _check_mixed(root, args, ctx)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return Result(tool="ams.check", status="FAIL", summary="Invalid mixed RTL design").issue(
                "AMS_INPUT",
                str(exc),
                hint="Check the PDK, SPICE inputs, package revision and instance bindings",
            )
    elif schema_id(cfg.get('schema')) == 'mg.ams/2':
        from mg.ams_project import validate

        metrics = validate(cfg, root)
    elif schema_id(cfg.get('schema')) == 'mg.composition/1':
        from mg.composition import validate_composition, resolve_floorplan

        c = validate_composition(cfg, root=root)
        resolve_floorplan(c)
        metrics = {'children': len(c['children']), 'physical': 'NOT RUN'}
    else:
        from mg.ams import check_project

        metrics = check_project(cfg, root=root)
    return Result(
        tool='ams.check',
        status='PASS',
        summary='configuration valid; qualification has not run',
        metrics=metrics,
    )


def audit(args, ctx):
    """Analog/power-edge policy audit on a composition or a published bundle.

    Runs the same audit the macro-integration flow records in analog_policy.json,
    without LibreLane. It reads logical connectivity only and says nothing about
    layout, timing or extracted function.
    """
    from mg.composite_bundle import audit_bundle, audit_composition

    r = Result(tool='ams.audit')
    config, bundle, rtl = args.get('config'), args.get('bundle'), args.get('rtl')
    if bool(config) == bool(bundle) or (bundle and rtl):
        return r.set('FAIL', 'give exactly one of config or bundle; rtl pairs with config only').issue(
            'AUDIT_INPUT',
            'need exactly one of config (composition JSON) or bundle (.views.json); rtl only with config',
            hint='ams audit --config comp.json [--rtl top.v] | ams audit --bundle <name>.views.json',
        )
    try:
        if config:
            from mg.composition import local_path

            root, path, cfg = _load(args)
            verilog = local_path(root, rtl).read_text() if rtl else None
            out = audit_composition(cfg, root=root, verilog=verilog)
        else:
            from mg.config import repo_root

            out = audit_bundle(bundle, root=Path(repo_root()).resolve())
    except (ValueError, KeyError, OSError, json.JSONDecodeError) as exc:
        return r.set('FAIL', 'analog-policy audit could not be evaluated').issue(
            'AUDIT_UNREADABLE',
            str(exc)[:600],
            hint='fix the composition or bundle (validate with ams check), then rerun the audit',
        )
    r.metrics.update(checked_edges=out['checked_edges'], source=out['source'], physical='NOT RUN')
    r.data = out
    for message in out['violations']:
        r.issue(
            'ANALOG_POLICY_VIOLATION',
            message,
            hint='restore the direct macro-pin-to-net connection; a digital cell, buffer or renamed net on an analog/power edge is forbidden',
        )
    if out['violations']:
        return r.set(
            'FAIL', f"{len(out['violations'])} analog/power edge violation(s) in the {out['source']}"
        )
    return r.set(
        'PASS',
        f"{out['checked_edges']} analog/power edges preserved in the {out['source']}; logical connectivity only, no layout or timing claim",
    )


def harden(args, ctx):
    root, path, cfg = _load(args)
    if schema_id(cfg.get("schema")) == "mg.rtl/1":
        return _mixed(args, root, "macro.harden", ctx)
    from mg.composition import prepare_composition, validate_composition

    validate_composition(cfg, root=root)
    r = Result(tool='macro.harden')
    r.metrics['pdk'] = cfg.get('pdk') or 'gf180mcuD'
    from mg.agent.handlers.layout import resolve_fixed_geometry, apply_fixed_check

    fixed = None
    _tt_msg = (
        'tt_power_pins is not supported by macro.harden: the TinyTapeout power-pin rule needs the '
        'supply shapes to carry their net, and macro.harden refuses net-carrying shapes (the PDN is '
        'LibreLane\'s), so nothing could be checked and a pass would be vacuous. Use layout.generate '
        'or flow.run for the power-pin rule'
    )
    if args.get('tt_power_pins'):
        from mg.agent.cli import UsageError

        raise UsageError(_tt_msg)
    if args.get('fixed_geometry') is not None:
        from mg import pdk_profile, fixed_geometry as fg

        fixed = resolve_fixed_geometry(args, pdk_profile.by_name(r.metrics['pdk']))
        if fixed is not None:
            if fixed['tt_power_pins']:
                from mg.agent.cli import UsageError

                raise UsageError(_tt_msg)
            wired = [e['name'] for e in fixed['entries'] if fg._on_net(e, fixed)]
            if wired:
                from mg.agent.cli import UsageError

                raise UsageError(
                    'fixed_geometry in macro.harden is compared against the final GDS for preservation '
                    'only; net-carrying supply shapes (' + ', '.join(wired[:5]) + ') cannot be verified on '
                    'their net there (the PDN is LibreLane\'s, no layout connection is planned). '
                    'Drop their net to keep them as preserved shapes, or use layout.generate'
                )
    if args.get('prepare_only'):
        data = prepare_composition(cfg, root=root, outdir=ctx.run_dir)
        r.data = data
        r.artifacts.update(config=runio.rel(data['config']), rtl=runio.rel(data['rtl']))
        if fixed is not None:
            r.metrics['fixed_geometry_check'] = {
                'status': 'NOT RUN',
                'entries': len(fixed['entries']),
                'reason': 'manifest valid; no GDS exists to compare',
            }
        return r.set('NOT RUN', 'composition prepared; LibreLane was not executed')
    command = [
        sys.executable,
        str(root / 'scripts/qualify_macro_integration.py'),
        '--composition',
        str(path.relative_to(root)),
        '--outdir',
        str(ctx.run_dir.resolve()),
        '--timeout',
        str(args.get('timeout') or 7200),
    ]
    proc = subprocess.run(
        command, capture_output=True, text=True, timeout=2 * (args.get('timeout') or 7200) + 120, cwd=root
    )
    ctx.path('runner.log').write_text(proc.stdout + proc.stderr)
    report = ctx.path('qualification.json')
    if not report.is_file():
        return r.set('FAIL', 'composition runner did not produce qualification evidence').issue(
            'MACRO_HARDEN_FAILED', proc.stderr[-600:], hint='inspect runner.log'
        )
    data = json.loads(report.read_text())
    r.data = data
    r.artifacts['qualification'] = runio.rel(report)
    r.metrics["digital_sta"] = digital_sta(ctx.run_dir)
    if data.get('macro_manifest'):
        r.artifacts['macro_manifest'] = data['macro_manifest']
    r.set(data['status'], 'hierarchical macro physical qualification ' + data['status'])
    if fixed is not None:
        final = (data.get('final_gds') or {}).get('path')
        gds = (root / final) if final and not Path(final).is_absolute() else (Path(final) if final else None)
        if gds is not None and gds.is_file():
            from mg import fixed_geometry

            check = fixed_geometry.evaluate(fixed, gds)
            apply_fixed_check(r, check)
            report = ctx.path('fixed_geometry.json')
            report.write_text(
                json.dumps({'manifest': fixed, 'check': check, 'gds': final}, indent=1, default=str)
            )
            r.artifacts['fixed_geometry'] = runio.rel(report)
        else:
            r.issue(
                'FIXED_GEOMETRY_NOT_RUN',
                'the flow produced no final GDS, so the fixed-geometry comparison did not run',
                hint='inspect qualification.json and runner.log for the flow failure',
            )
            if r.status in ('PASS', 'PARTIAL'):
                r.set('FAIL', f'{r.summary}; FIXED_GEOMETRY_NOT_RUN')
    return r


def run(args, ctx):
    root, path, cfg = _load(args)
    if schema_id(cfg.get("schema")) == "mg.rtl/1":
        return _mixed(args, root, "ams.run", ctx)
    if schema_id(cfg.get("schema")) == "mg.ams/2":
        from mg.ams_project import validate
        from mg.agent.handlers.flow import _call

        status = validate(cfg, root)
        stage = args.get("stage", "all")
        if stage not in ("all", "compose", "electrical", "leaves"):
            raise ValueError("mg.ams/2 supports leaves, electrical, compose and all")
        status["electrical"] = "NOT RUN"
        status["leaves_status"] = "PASS"
        r = Result(tool="ams.run")
        if stage in ("all", "electrical") and cfg.get("bench"):
            from mg.ams_project import electrical

            key = {"serdes8": "loopback", "dac8": "converter", "sar8": "sar", "pll": "pll"}[cfg["bench"]]
            status[key] = electrical(cfg, root, ctx.run_dir)
            status["electrical"] = status[key]["status"]
        if stage in ("all", "compose"):
            child = _call("macro.harden", {"config": cfg["composition"]}, ctx, "physical")
            status["physical"] = child.status
            status["digital_sta"] = child.metrics.get("digital_sta", {"status": "NOT RUN"})
            r.artifacts.update(child.artifacts)
            r.issues.extend(child.issues)
        gates = (status["electrical"], status["physical"], status.get("digital_sta", {}).get("status"))
        outcome = "FAIL" if "FAIL" in gates else "PARTIAL"
        ctx.path("ams.json").write_text(json.dumps(status, indent=2))
        r.artifacts["report"] = runio.rel(ctx.path("ams.json"))
        r.metrics = status
        return r.set(
            outcome,
            f"AMS {stage}: electrical {status['electrical']}, "
            f"physical {status['physical']}, timing {status['timing']}",
        )
    from mg.ams import run_project

    data = run_project(cfg, root=root, outdir=ctx.run_dir, stage=args.get('stage') or 'all')
    return Result(
        tool='ams.run',
        status=data['status'],
        summary=data['summary'],
        data=data,
        artifacts={'report': runio.rel(ctx.path('ams.json'))},
    )


def digital_sta(run_dir):
    """Read actual per-corner reports for constrained paths, keeping IP timing separate."""
    return sta_report(Path(run_dir) / "runs" / "qualification" / "final" / "metrics.json")


def sta_report(path):
    """Check the setup and hold evidence for each reported constraint corner."""
    import math
    from hashlib import sha256

    report = dict(status="NOT RUN", corners={}, macro_timing="NOT RUN")
    if not path.is_file():
        return report
    raw = path.read_bytes()
    metrics = json.loads(raw)
    report.update(source_sha256=sha256(raw).hexdigest(), source=runio.rel(path))
    prefix = "timing__"
    required = [kind + "__" + metric for kind in ("setup", "hold") for metric in ("ws", "wns", "tns")]
    required += ["setup_vio__count", "hold_vio__count"]
    corners = sorted(
        {
            k.split("__corner:", 1)[1]
            for k in metrics
            if k.startswith(prefix) and "__corner:" in k and "__group:" not in k
        }
    )
    for corner in corners:
        fields = {k: metrics.get(f"{prefix}{k}__corner:{corner}") for k in required}
        valid = all(type(v) in (int, float) and math.isfinite(v) for v in fields.values())
        clean = valid and all(v == 0 if "_vio" in k else v >= 0 for k, v in fields.items())
        state = "PARTIAL" if not valid else "PASS" if clean else "FAIL"
        report["corners"][corner] = dict(status=state, metrics=fields if valid else {})
    if corners:
        states = {c["status"] for c in report["corners"].values()}
        report["status"] = "FAIL" if "FAIL" in states else "PARTIAL" if "PARTIAL" in states else "PASS"
    return report
