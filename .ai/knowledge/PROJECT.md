# Microelectronic Block Generator — Project Knowledge

## Confidentiality

MG working material is **CONFIDENTIAL by default** for every agent and
automation surface. Follow `AGENTS.md`'s confidentiality rules: no remote
pushes, publication or external transfer without explicit user authorization
for the content, destination and purpose. Approval to work locally does not
authorize external model/API uploads or sharing. Pass the same restrictions
to delegated agents, keep memory/artifacts local, and never expose secrets.
The user's standing instruction is **do not push to GitHub**.

## Purpose

An analog-layout workflow for the SSCS Chipathon 2026 gLayout
track. MG takes a supplied SPICE subcircuit and produces a
DRC/LVS/PEX-verified GDSII layout, with generated designs preserved as
regression evidence.

## Framework and PDK

- Layout generation: **gLayout** (analog layout generator) on top of
  **gdsfactory** (`gdsfactory` 7.7.0 / `glayout` 0.1.1).
- PDK: **GF180MCU**, identifier `gf180mcuD`, 3.3V single supply,
  `nfet_03v3` / `pfet_03v3` devices only.
- Second PDK: **sky130A** (1.8 V nominal), selected with `--pdk sky130A`. It
  has its own device support, sign-off decks and results; see
  `docs/guides/sky130.md`. Never mix its results with GF180.
- Container PDK path: `/foss/pdks/gf180mcuD`, inside the IIC-OSIC-TOOLS
  Docker container. Required environment:

  ```bash
  export PDK_ROOT=/foss/pdks
  export PDK=gf180mcuD
  export PDKPATH=/foss/pdks/gf180mcuD
  export STD_CELL_LIBRARY=gf180mcu_fd_sc_mcu7t5v0
  ```

  Do not hardcode a personal home-directory PDK path anywhere. If running
  outside the container, detect the real install (check whether
  `$PDK_ROOT/$PDK` exists, or ask) rather than assuming a fixed location.
- MOSFET body rule, enforced everywhere generated SPICE is produced or
  processed: **`pfet_03v3` -> VDD ONLY, `nfet_03v3` -> VSS ONLY.**
- Device instance prefix is `XM1` (not `M1`); prefer `nf=N` (fingers) over
  `m=N` (multipliers) for matching and compactness.

## Installed Environment

MG installs with one script, `./install.sh`, in six stages: `python`, `pdk`,
`eda`, `shell`, `agents`, `global`. No Docker and no root are required; the
only step that asks for sudo is `--deps --yes`, for OS build packages.

Everything it creates lives in three directories, all overridable, none
hard-coded to a particular user:

| Variable | Default | Holds |
| :--- | :--- | :--- |
| `MG_VENV` | `<repo>/.venv` | the Python environment |
| `MG_TOOLS_ROOT` | `$HOME/.local/mg-tools` | Magic, netgen, KLayout builds |
| `MG_HOME` | `$HOME/.mg` | `activate.sh`, `bin/mg`, `bin/mg-python` |

The `shell` stage writes `$MG_HOME/activate.sh` and adds one idempotent block
to the user's rc file, so a new shell already has `MG_HOME`, `MG_ROOT`,
`MG_VENV`, the four GF180 variables, and each EDA tool pinned by **absolute
path** in `MG_MAGIC`, `MG_NETGEN`, `MG_KLAYOUT` and `MG_NGSPICE`. Every
assignment defers to a value the user already exported.

Pinning by absolute path is load-bearing: several distributions ship no
`klayout` package, so the working binary often lives somewhere `PATH` never
looks — and without KLayout there is no foundry-deck DRC and no sign-off.

The virtualenv is deliberately **not** activated by the rc file. `$MG_HOME/bin`
goes on `PATH` instead, with launchers that name MG's interpreter explicitly:
`mg check`, `mg version`, `mg python <script>`, `mg shell`, `mg-python`.

Inside the clone, `source scripts/activate_mg.sh` delegates to
`$MG_HOME/activate.sh` and then activates the venv.

The `global` stage symlinks the `mbg-*` skills and commands into
`~/.claude/` and `~/.config/opencode/`, so `/mbg-*` works from any directory
and a `sync_agent_tools.py` run reaches the global install immediately. Codex
caches its plugin at install time and needs `./install.sh --stage agents`
re-run after a sync.

## Context Economy

How an agent gathers information in this repository decides whether it
finishes the task. A measured Codex session spent 87% of a 1 MB conversation
on tool output: one 1000-line script re-read 22 times (~89,000 tokens),
`src/mg/checks.py` re-read 9 times, git state polled 27+ times, and 33 KB
spent searching `$HOME` for a repository already named by `$MG_ROOT`.

The rules are owned by the `mbg-context-economy` skill and are short enough
to restate: resolve the repo from `$MG_ROOT` rather than searching for it;
index a module (`grep -n '^def '`, ~280 tokens) before reading it (~12,500
tokens); read a span once; do not poll `git status`; run the cheapest check
that can answer the question and read finished artifacts off disk instead of
re-running the flow; cap command output. Reading less is the goal — checking
less is not, and a check skipped for budget must be reported as not run.

## Core Utilities

`src/mg/` — the framework internals:

- `pipeline.py` — the two SPICE-to-GDS flows (see below).
- `spice_parser.py` — `parse_netlist_with_pdk`, `build_design_context`.
- `design_context.py` — the `DesignContext` data model (devices, nets,
  matching groups, placements, access points, routes, violations).
- `placement.py` (legacy) / `placement_engine.py` (active, DesignContext-
  aware) — device placement.
- `routing.py` (legacy shape router) / `router.py` (active, A* grid maze
  router with rip-up/reroute) — routing.
- `connectivity.py` — internal open/short/spacing/via-legality checks
  ahead of external signoff.
- `checks.py` — `run_drc`, `run_lvs`, `run_pex`, netlist extraction.
- `pdk_rules.py`, `pdk_devices.py` — PDK geometry rules and device catalog.
- `simulation.py` — ngspice simulation helpers.

Two implementations coexist for placement and for routing (legacy +
active); neither is dead by default. Confirm which one a given design
script calls before assuming either is safe to remove — see
`mbg-repo-analysis`.

## Experiments and outputs

`experiments/results/` contains preserved AI-generated circuit runs, reports,
layouts and scientific inputs. `experiments/prompts/` contains the reference
requests. Inspect the actual per-experiment files rather than assuming one
legacy directory naming convention. New work defaults to `~/mg` (or `MG_OUT`),
including `~/mg/experiments/<experiment-id>/<run-id>/` for experiment drivers.
Driver path maintenance is distinct from a new scientific qualification; never
overwrite archived measurements or interpret relocated evidence as a fresh run.

## Primary Pipeline API

Always use the single documented entry point for SPICE-to-GDS generation:

```python
from mg.pipeline import spice_to_gds_with_checks
r = spice_to_gds_with_checks(netlist)
# r["outdir"], r["gds_path"], r["drc"], r["lvs"], r["pex"], r["all_pass"]
```

Never call placement, power, or routing functions individually to produce
a "final" layout. A second, newer flow (`spice_to_gds_ctx` /
`spice_to_gds_with_checks_ctx`) exists using the `DesignContext`/
`GridRouter` engine, but it is not what current design scripts call — see
`mbg-repo-analysis` before assuming which one produced a given result.

## Tapeout Gate

A design passing DRC + LVS + PEX, with post-layout simulation within
tolerance of pre-layout, is ready for tapeout. Never claim any of these
stages passed without the actual report/evidence.

## Team Ownership

- **Huda** — analog circuit design, device selection/sizing, placement,
  routing, power, simulation implementation.
- **Ahmad** — DRC, LVS, PEX, physical-verification automation.
- **Jabir** — AI/LLM integration, prompt engineering, experiment metadata,
  AI metrics, agent-extension authoring.

Do not modify another member's owned implementation for an unrelated task
— record it as a dependency instead.

## Standing Rules

1. **Inspect the active implementation before modifying it.** Two
   generations of placement/routing code coexist (`placement_engine.py`,
   `router.py` vs. legacy `placement.py`, `routing.py`) — confirm which
   path is live for the case at hand before changing anything.
2. **Do not create a parallel, unused placement or router implementation.**
   Extend or replace one of the two existing engines deliberately, with
   the design-script call graph updated to match.
3. **Preserve the gLayout / gdsfactory integration** — do not bypass it
   with ad hoc geometry generation.
4. **Treat `experiments/results/` as regression evidence.** Existing
   design directories are preserved comparison baselines, not scratch
   space.
5. **Never destructively overwrite a previous result.** New runs get a
   new, distinctly-named directory.
6. **`.ai/` is the source of truth for skills and workflows.** Adapters are
   generated from `.ai/skills/`, `.ai/workflows/`, and `.ai/manifest.json`
   by `python3 scripts/sync_agent_tools.py`. Never hand-edit a generated
   adapter file (`.opencode/skills/*`, `.claude/skills/*`,
   `plugins/mbg-analog/skills/*`, `.opencode/commands/*`,
   `.claude/commands/*`) — the only exception is `.opencode/tools/*.ts`
   (OpenCode-only, not generated).
7. **Prefer dynamic inspection over static memorization.** Read the current
   source and run the tests (`tests/`)
   before asserting behavior — this document is a map, not a snapshot.
8. **Use only these status labels:** `PASS`, `FAIL`, `PARTIAL`, `NOT RUN`,
   `NOT AVAILABLE`. Avoid unsupported absolute-success language.
9. **Protect secrets and personal paths.** Never read, display, or commit
   `.env`; never write a user-specific absolute filesystem path into
   checked-in code, examples, or generated scripts.


## Circuit validity before physical verification

A matching layout can reproduce a faulty schematic. Internal single-terminal
nets and insulated gate nets without a bias path are errors. Run static netlist
validation and provide explicit external input/bias/body sources before simulation.
Never create a source named after an internal node and assume it drives the DUT.
`ota_5t` now exports external `vb`; its nominal functional test drives 0.8 V.
Current injection alone does not establish the voltage of an insulated gate.
GF180 fixture functional regressions are in `tests/test_fixture_electrical.py`
and `tests/test_dynamic_fixture_electrical.py`; physical coverage is separate.
Use `docs/guides/testing.md` for commands and scope. PEX extraction and nominal
simulation are not PVT or tapeout qualification, and older archived evidence
must not be relabelled as current corrected-circuit qualification.
