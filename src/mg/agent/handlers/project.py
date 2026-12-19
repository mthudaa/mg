"""Create local, manually authored SPICE projects without starting EDA jobs."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from mg import pdk_profile
from mg.agent import runio
from mg.agent.cli import UsageError
from mg.agent.envelope import Result
from mg.agent.handlers.design import workspace_name, write_manifest
from mg.project_templates import TEMPLATES, operating_point, render_spice


def templates(args, ctx) -> Result:
    result = Result(tool="project.templates")
    result.data["templates"] = {
        name: {"ports": spec.ports.split(), "description": spec.description}
        for name, spec in TEMPLATES.items()
    }
    result.next = ["mg project init my-amp --template ota --pdk gf180mcuD"]
    return result.set("PASS", f"{len(TEMPLATES)} manual SPICE templates")


def _cell_name(name: str, explicit: str | None) -> str:
    if explicit is None:
        normalized = name.replace("-", "_")
        return f"cell_{normalized}" if normalized[0].isdigit() else normalized
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,119}", explicit):
        raise UsageError("--cell must start with a letter and use only letters, digits or underscores")
    return explicit


def _commands(directory: Path, name: str, pdk: str) -> list[str]:
    """Use relative paths inside the guide and absolute paths in CLI suggestions."""
    sim = shlex.quote("@" + str(directory / "simulation.json"))
    layout = shlex.quote("@" + str(directory / "layout-args.json"))
    return [
        f"mg netlist check --design {name} --pdk {pdk}",
        f"mg sim run --args {sim}",
        f"mg layout generate --args {layout}",
        f"mg design status {name}",
    ]


def _guide(name, cell, profile, template):
    instruction = (
        "Add your devices and update the example ports and simulation biases before running the checks."
        if template == "blank"
        else "Run the example first, then adjust the circuit and repeat the checks."
    )
    steps = "\n".join(_commands(Path("."), name, profile.name))
    return f"""# {cell}

Project `{name}` uses `{profile.name}` at {profile.supply_v:g} V nominal.
{TEMPLATES[template].description} {instruction}

- Edit `generated_netlist.spice` directly. Every stage reads this same file.
  Keep a single flat `.subckt` and a matching `.ends`.
- Edit `simulation.json` for sources, supplies and probes. Match node names
  to the subcircuit after changing ports. These are initial DC conditions.
- Set placement hints in `layout-args.json` and router options in `design.json`.
- MG records stage results in `experiment.json`. Recheck after every edit.

## Run from this directory

Keep the same MG_OUT setting used to create the project. Use the installed
`mg` command or the absolute path to the repository's `scripts/mg` launcher.
Run one command at a time and inspect each result before continuing.

```bash
{steps}
```

Creating the project does not run simulation or verification. Review DRC,
LVS and extraction results, then simulate the extracted circuit against
your electrical targets.
"""


def init(args, ctx) -> Result:
    name = workspace_name(args["name"])
    cell = _cell_name(name, args.get("cell"))
    template = args.get("template", "inverter")
    if template not in TEMPLATES:
        raise UsageError("Unknown template. Run mg project templates")
    try:
        profile = pdk_profile.resolve(args.get("pdk"))
        workspace = runio.workspace_path(name)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    spice = render_spice(template, cell, profile)
    common = {"design": name, "pdk": profile.name}
    configs = {
        "design.json": {"router": {}},
        "simulation.json": {**common, **operating_point(template, profile.supply_v)},
        "layout-args.json": {**common, "pex_mode": 3, "hints": {}},
    }
    result = Result(tool="project.init")
    # Reserve the workspace in a single operation. Never reuse a directory or alias.
    if workspace != runio.out_root() / name:
        raise UsageError("Project name resolves to another directory")
    try:
        workspace.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        result.issue("EXISTS", f"Project {name!r} already exists", hint="Choose another project name")
        return result.set("FAIL", "Existing project left unchanged")

    (workspace / "generated_netlist.spice").write_text(spice)
    for filename, config in configs.items():
        (workspace / filename).write_text(json.dumps(config, indent=2) + "\n")
    (workspace / "README.md").write_text(_guide(name, cell, profile, template))
    write_manifest(workspace, name, profile, args, created_by="mg project init", template=template, cell=cell)
    result.artifacts = {
        "workspace": runio.rel(workspace),
        "netlist": runio.rel(workspace / "generated_netlist.spice"),
        "config": runio.rel(workspace / "design.json"),
        "simulation": runio.rel(workspace / "simulation.json"),
        "layout_args": runio.rel(workspace / "layout-args.json"),
        "experiment": runio.rel(workspace / "experiment.json"),
        "readme": runio.rel(workspace / "README.md"),
    }
    result.metrics = {"cell": cell, "pdk": profile.name, "template": template, "supply_v": profile.supply_v}
    result.next = _commands(workspace, name, profile.name)
    if template == "blank":
        result.next.insert(0, f"Add devices to {result.artifacts['netlist']} before running checks")
    return result.set("PASS", f"Created {template} project at {runio.rel(workspace)}")
