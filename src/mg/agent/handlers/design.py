"""design.init, design.status — the AGENTS.md experiment workspace."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import load_obj

STAGES = ("netlist_check", "pre_simulation", "layout", "drc", "lvs", "pex", "post_simulation", "flow")


def workspace_name(value: str) -> str:
    """Use the same on-disk experiment identifiers for imports and new projects."""
    from mg.agent.cli import UsageError
    from mg.experiment_manifest import validate_experiment_id

    try:
        name = runio.safe_name(value)
        validate_experiment_id(name)
    except ValueError:
        raise UsageError(
            f"design name {value!r}: use 3-120 lowercase letters, digits "
            f"and '-' (it becomes the experiment id)"
        )
    return name


def write_manifest(ws, name, profile, args, *, created_by, **metadata):
    """Record source inputs without marking any design stage as complete."""
    from mg.config import repo_root
    from mg.experiment_manifest import ExperimentManifest, PromptLevel

    manifest = ExperimentManifest(
        experiment_id=name,
        model=args.get("model") or "NOT AVAILABLE",
        prompt_level=PromptLevel(args.get("prompt_level") or "detailed"),
        pdk=profile.name,
        metadata={"description": args.get("description", ""), "created_by": created_by, **metadata},
    )
    if (ws / "prompt.txt").is_file():
        manifest.set_artifact("prompt", "prompt.txt")
    if (ws / "generated_netlist.spice").is_file():
        manifest.set_artifact("netlist", "generated_netlist.spice")
    manifest.write(ws, repository_root=repo_root(), output_root=ws.parent)


def init(args, ctx) -> Result:
    from mg import pdk_profile

    r = Result(tool="design.init")
    name = workspace_name(args["name"])
    ws = runio.workspace_path(name)
    if ws.exists() and any(ws.iterdir()):
        r.set("FAIL", f"workspace {runio.rel(ws)} already exists; choose another name")
        r.issue(
            "EXISTS",
            f"{runio.rel(ws)} is not empty",
            hint="previous results are never overwritten; use a new name, e.g. " + name + "_v2",
        )
        return r
    from mg.agent.handlers import resolve_router_config

    routing = resolve_router_config(args)
    snapshots = {}
    imported = None
    if any(k in args for k in ("top", "model_map", "spice_units", "components")):
        from mg.agent.handlers.netlist import lower

        if not args.get("netlist") or not args.get("top"):
            return r.set("FAIL", "Hierarchy import requires --netlist and --top (use auto for one root)")
        imported = lower(args, ctx, "design.init", snapshots=snapshots)
        if imported.status != "PASS":
            return imported
    ws.mkdir(parents=True, exist_ok=True)
    (ws / 'design.json').write_text(json.dumps({'router': routing}, indent=2) + '\n')
    prof = pdk_profile.resolve(args.get("pdk"))
    if imported is not None:
        # Preserve the exact bytes that were validated, including nested includes.
        # The workspace consumes a fixed, portable, flattened copy.
        for relative, data in snapshots.items():
            target = ws / "sources" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        shutil.copyfile(imported.artifacts["flat_netlist"], ws / "generated_netlist.spice")
        r.metrics["elaboration"] = imported.metrics["elaboration"]
        r.issues.extend(imported.issues)
    elif args.get("netlist"):
        src = Path(args["netlist"])
        if not src.is_file():
            raise FileNotFoundError(f"netlist {args['netlist']!r} not found")
        shutil.copy2(src, ws / "generated_netlist.spice")
    if args.get("prompt"):
        (ws / "prompt.txt").write_text(args["prompt"] + "\n")
    spec = args.get("spec")
    if spec is not None:
        spec_obj = spec if isinstance(spec, str) and not Path(spec).is_file() else load_obj(spec, "spec")
        (ws / "spec.json").write_text(json.dumps(spec_obj, indent=2))
    write_manifest(ws, name, prof, args, created_by="mg design init")
    r.set("PASS", f"workspace {runio.rel(ws)} for {prof.name}")
    r.artifacts = {
        "workspace": runio.rel(ws),
        "experiment": runio.rel(ws / "experiment.json"),
        "config": runio.rel(ws / "design.json"),
    }
    if imported is not None:
        r.artifacts["sources"] = runio.rel(ws / "sources")
        r.artifacts["netlist"] = runio.rel(ws / "generated_netlist.spice")
        for key in ("hierarchy", "instances", "source_manifest"):
            source = Path(imported.artifacts[key])
            r.artifacts[key] = runio.rel(shutil.copyfile(source, ws / source.name))
    r.next = [
        f"mg netlist check --design {name}",
        f"mg measure vref --design {name}",
        f"mg layout generate --design {name}",
    ]
    if imported is not None:
        import shlex

        options = f"--design {name} --pdk {prof.name}"
        if "components" in args:
            library = args["components"]
            if not isinstance(library, str):
                library = json.dumps(library)
            options += " --components " + shlex.quote(library)
        r.next = [f"mg netlist check {options}", f"mg layout generate {options}"]
    if not args.get("netlist"):
        r.next.insert(0, f"write {runio.rel(ws / 'generated_netlist.spice')}")
    return r


def status(args, ctx) -> Result:
    r = Result(tool="design.status")
    name = runio.safe_name(args["name"])
    ws = runio.source_path(name)
    runs = runio.results_path(name)
    if not ws.is_dir():
        raise FileNotFoundError(f"no workspace {name!r} under {runio.rel(runio.out_root())}")
    stages = {}
    for d in sorted(runs.glob("*")):
        if not d.is_dir():
            continue
        res = runio.read_json(d / runio.RESULT_FILE)
        if res is None:
            job = runio.read_json(d / runio.JOB_FILE)
            stages[d.name] = {"status": "NOT RUN", "job": (job or {}).get("state")}
            continue
        stages[d.name] = {
            "status": res.get("status"),
            "summary": res.get("summary"),
            "elapsed_s": res.get("elapsed_s"),
        }
    r.metrics = {"stages": stages}
    r.artifacts = {"workspace": runio.rel(ws), "runs": runio.rel(runs)}
    if runs != ws and (ws / "result").is_dir() and not (ws / "result").is_symlink():
        r.artifacts["deliverables"] = runio.rel(ws / "result")
    for f in ("generated_netlist.spice", "spec.json", "experiment.json", "prompt.txt", "design.json"):
        path = runs / f if f == "experiment.json" and (runs / f).is_file() else ws / f
        if path.is_file():
            r.artifacts[f.split(".")[0]] = runio.rel(path)
    done = [k for k, v in stages.items() if v["status"] == "PASS"]
    bad = [k for k, v in stages.items() if v["status"] in ("FAIL", "PARTIAL")]
    r.set(
        "PASS" if stages and not bad else ("FAIL" if bad else "NOT RUN"),
        f"{name}: passed {done or '-'}; failing {bad or '-'}",
    )
    return r
