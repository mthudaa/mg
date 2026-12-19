# Contributing

Read [AGENTS.md](../../AGENTS.md) for repository safety, ownership and
acceptance rules. The [architecture guide](architecture.md) maps the code.

## Ownership and scope

| Owner | Main areas |
| :--- | :--- |
| Huda | Analog design, sizing, placement, routing, power and simulation |
| Ahmad | DRC, LVS, PEX and verification automation |
| Jabir | AI integration, prompts, experiment metadata and agent adapters |

Ask the relevant owner to review cross-module changes. An AI/documentation
task should record a dependency rather than changing another owner's analog
or verification implementation merely to finish its own scope.

Keep reusable code under `src/mg`, tests under `tests`, project sources
under `projects`, and preserved experiments under `experiments`. New generated
runs belong in ignored `outputs/`. Scientific prompts, netlists and sign-off
reports are evidence; chat transcripts and local handoffs belong in ignored
`.ai-memory/logs/`.

## Branches and review

Use a feature or fix branch for each task; never work directly on `main`.

```bash
git switch -c fix-describe-the-change
```

Keep commits focused and stage individual paths. Do not automatically stage
generated experiment files or discard another person's changes. Before a
commit, review:

```bash
git diff --check
git status --short
git diff --cached
```

Use the existing human Git identity. AI accounts must not become repository
collaborators, authors, committers, co-authors, reviewers or assignees. Do not
append AI attribution trailers or signatures. An agent needs explicit user
authorization before pushing; human contributors can publish their reviewed
feature branch and open a pull request through the usual GitHub workflow.

Describe the concrete behavior change, validation performed and material
limitations in the pull request. Request review from an appropriate teammate.
Only merge after required checks and human review have completed. Fetch and
merge/rebase carefully when updating a branch; preserve uncommitted work.

## Python maintenance

Install the developer dependencies in the project virtual environment with
`python -m pip install -e '.[dev]'`. Run these checks from the repository root.

```bash
python -m ruff format --check src/mg scripts
python -m ruff check src/mg scripts
python -m pytest -q tests/test_netlist_check.py tests/test_hybrid.py tests/test_placement_opt_sky130.py
```

To format an edit, run `python -m ruff format path/to/changed.py` and review
the diff. The pinned formatter version and Python target live in
`pyproject.toml`. Ruff is a development dependency. Running MG does not
require it.

Keep the public entry point short enough to show the order of operations.
Extract a named function when a stage has its own inputs and failure rules.
Use names with units at geometry and simulation boundaries, such as
`width_nm`, `area_um2` and `resistance_ohm`. When changing code that emits
SPICE, Verilog, Tcl or tool results, check the emitted content as well as
the Python tests.

## Validation

Run the cheapest check that answers the change's risk, then expand when
needed. Structural and synthetic tests precede expensive layout regressions.
Physical and electrical claims require their actual artifacts; skipped or
unavailable tools are not passes. See [design flow](../guides/design-flow.md)
and [testing guide](../guides/testing.md).

Agent capabilities are maintained under `.ai/`. After changing canonical
skills, workflows, knowledge or the tool registry, regenerate and validate:

```bash
python3 scripts/sync_agent_tools.py
python3 scripts/sync_agent_tools.py --check
python3 scripts/validate_agent_integrations.py
```

Do not hand-edit generated platform adapters or `docs/TOOLS.md`. Follow
[agent authoring](agent-authoring.md) for extension tests and dependencies.

The existing GitHub Actions support template synchronization. Their presence
does not establish a general analog-regression CI gate. Read the individual
workflow and test reports before relying on them.
