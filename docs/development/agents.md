<!-- Maintained guide; generated adapters live outside docs/. -->
# Agent setup and development

MG is an EDA you drive by text: every stage of the analog flow is one tool
call that returns one small JSON document. The tools live in one registry
(`src/mg/agent/registry.py`) and are served two ways:

* **Command line** — `scripts/mg <group> <action>` (or `mg …` after
  `./install.sh`, or `python -m mg …`). Works in any agent harness with a
  shell.
* **MCP server** — `scripts/mg mcp` (stdio, no extra dependencies), with
  project configs for Claude Code (`.mcp.json`), Codex
  (`.codex/config.toml`), OpenCode (`opencode.jsonc`), Cursor
  (`.cursor/mcp.json`) and Gemini CLI (`.gemini/settings.json`).

```bash
scripts/mg doctor                                  # tools, versions, PDKs
scripts/mg pdk info --pdk gf180mcuD                # legal devices and limits
scripts/mg design init ref1 --netlist ref.spice    # workspace outputs/ref1/
scripts/mg netlist check --design ref1
scripts/mg measure vref --design ref1 --spec vref_md --corners all
scripts/mg layout generate --design ref1           # layout + DRC + LVS + PEX
scripts/mg layout view --design ref1               # ASCII floorplan
```

Every call prints `{"schema": "mg.result/1", "status": …, "summary", "metrics",
"artifacts", "issues", "next"}` with `status` one of PASS, FAIL, PARTIAL,
NOT RUN, NOT AVAILABLE; logs go to the run directory. Placement is steered
with an editable hints file (rows, order, matching groups, arrays, fixed
positions) instead of drag-and-drop. Long runs become background jobs
(`scripts/mg job wait`).

Full reference: [`docs/TOOLS.md`](../TOOLS.md) (generated) and
[`docs/development/ai-interface.md`](ai-interface.md) (which harness reads what).
gf180mcuD is the default PDK; sky130A (`--pdk sky130A`) has its own
support matrix in [`docs/guides/sky130.md`](../guides/sky130.md). See the [inverter walkthrough](../../README.md#quick-start).

## 🤖 AI Coding Agent Integrations

The project ships a **canonical agent layer** under `.ai/` that is the single
source of truth for every domain skill and workflow (SPICE→GDS, DRC/LVS/PEX,
placement/routing debug, design regression, experiment audit, extension
authoring). A sync script regenerates matching, platform-native adapters for
three coding agents — **OpenCode**, **Claude Code**, and **Codex** — so the
same `mbg-` skill behaves the same way no matter which agent you're driving.

All project-specific extensions use the `mbg-` prefix.

### ⚡ Quick install

```bash
git clone <this-repo> && cd Microelectronic-Block-Generator
./install.sh          # everything
```

Then open a new shell and check it:

```bash
mg check
```

`install.sh` is the only command you need. It runs six stages in order, each
of which is a script under `scripts/` that also works standalone:

| Stage | Does | Required |
| :--- | :--- | :--- |
| `python` | `.venv` + pinned dependencies + `pip install -e .` | yes |
| `pdk` | GF180MCU via volare | yes |
| `eda` | Magic, netgen, KLayout — reused if already compatible | yes |
| `shell` | `~/.mg/activate.sh` + one line in `~/.bashrc` | yes |
| `agents` | repo-scoped adapters + the Codex plugin | optional |
| `global` | `/mbg-*` skills for the whole user account | optional |

```bash
./install.sh --check          # verify every layer, install nothing
./install.sh --stage eda      # run one stage
./install.sh --list           # what each stage does
./install.sh --uninstall      # remove shell + agent integration
```

An optional stage that does not complete is reported but does not fail the
install — MG itself still works without the agent integrations.

`--uninstall` deliberately leaves the venv, the PDK and the built tools
alone. Those take a long time to rebuild, so removing them stays a
deliberate manual act.

### Shell integration

The `shell` stage writes one generated file, `~/.mg/activate.sh`, and adds
**one** line to `~/.bashrc` (and `~/.zshrc` if present):

```bash
# >>> Microelectronic Block Generator >>>
[ -f "$HOME/.mg/activate.sh" ] && . "$HOME/.mg/activate.sh"
# <<< Microelectronic Block Generator <<<
```

After that a fresh shell has, from any directory:

| Variable | Purpose |
| :--- | :--- |
| `MG_HOME`, `MG_ROOT`, `MG_VENV` | install root, checkout, interpreter |
| `PDK_ROOT`, `PDK`, `PDKPATH`, `STD_CELL_LIBRARY` | GF180 |
| `MG_MAGIC`, `MG_NETGEN`, `MG_KLAYOUT`, `MG_NGSPICE` | **resolved absolute paths** |
| `MG_TOOLS_ROOT`, `PATH` | MG-built tools and launchers |

Tools are pinned by absolute path rather than left to `PATH` order. That
matters here: Fedora has no `klayout` package and the working binary lives in
a nix store outside `PATH`, so a `PATH`-only setup silently loses DRC
sign-off. Verified by running `mg check` in a shell with `/usr/local/bin`
stripped — all four tools still resolve.

Every assignment defers to a value you already exported, so your own settings
win.

**The virtualenv is deliberately not activated.** Doing that in `.bashrc`
changes what `python` and `pip` mean in every shell, including ones opened
for unrelated projects. Instead `~/.mg/bin` goes on `PATH` with launchers
that use MG's interpreter explicitly:

```bash
mg check          # environment preflight
mg version
mg python x.py    # run with MG's interpreter
mg-python -c ...
```

Pass `--with-venv` if you would rather have it active everywhere.

```bash
./install.sh --check --stage shell      # exactly one block? tools pinned?
./install.sh --uninstall --stage shell  # removes the line and ~/.mg/activate.sh
```

Re-running is safe: the block is replaced, never appended. Verified over five
install/uninstall cycles — one block, and the original `.bashrc` lines
byte-identical.

Step 2 makes `/mbg-*` work when the agent is started **inside this checkout**;
Codex is registered per machine because it has no repo-scoped skills.

Step 3 installs for the **current user**, so setup tools are available from
anywhere:

| Platform | Installed to |
| :--- | :--- |
| Claude Code | `~/.claude/skills/mbg-*`, `~/.claude/commands/mbg-*.md` |
| OpenCode | `~/.config/opencode/skills/mbg-*`, `~/.config/opencode/commands/mbg-*.md` |
| Codex | plugin registered by the `agents` stage |

It uses **symlinks**, so a `sync_agent_tools.py` run reaches the global
install immediately — a copied skill silently goes stale and the slash
command ends up invoking last week's instructions. Use `--copy` if your setup
cannot follow symlinks, and re-run it after every sync.

Only `mbg-*` entries are created or removed; other projects' skills in those
directories are never touched.

```bash
./install.sh --check --stage global      # is the global install current?
./install.sh --uninstall --stage global  # remove only the mbg-* entries
```

That is the whole setup. Every stage is idempotent, discovers the repository
root itself, and performs no git operations. If you only want the agent
layer and already have a working environment, step 2 alone is enough.

Inside an agent you can run the same thing as a slash command:

```text
/mbg-install      # both steps, then verification
/mbg-setup-env    # Python environment only
```

Codex has no slash commands — ask for the skill by name instead:
*"use the mbg-setup skill to install this repository"*.

**As a Python package**

```bash
pip install -e ".[dev,notebooks]"   # editable, from a clone
pip install -r requirements-lock.txt # exact known-good versions
```

This installs the `mg` package plus two console commands, `mg-sync` and
`mg-validate`.

```python
from mg import spice_to_gds_with_checks
r = spice_to_gds_with_checks(netlist)
r["gds_path"], r["drc"], r["lvs"], r["pex"], r["all_pass"]
```

**Requirements.** Python 3.10–3.12 — gdsfactory 7 and numpy 1 have no wheels
for 3.13+, and `install.sh` picks a supported interpreter automatically. The
EDA tools (ngspice, Magic, netgen) and the GF180MCU PDK come from the
IIC-OSIC-TOOLS container; the setup script reports whether it can see them but
does not install them.

| | Per-machine step? | What the installer does |
| :--- | :--- | :--- |
| **Python** | yes | creates `.venv`, installs `mg` editable |
| **OpenCode** | no — reads `.opencode/` from the clone | `npm install` for the custom `.ts` tools |
| **Claude Code** | no — reads `.claude/` from the clone | nothing to register |
| **Codex** | **yes** — no repo-scoped skills exist | registers the local plugin marketplace |

Useful variants:

```bash
./install.sh --check        # report status, install nothing
./install.sh --stage python       # exact pinned versions
./install.sh --stage python       # rewrite requirements-lock.txt
./install.sh --check --stage agents   # report status, change nothing
./install.sh --stage agents
./install.sh --uninstall --stage agents
```

### Canonical architecture: source vs. generated

```text
                         SOURCE OF TRUTH (hand-edited)
        .ai/manifest.json  +  .ai/skills/*/SKILL.md  +  .ai/workflows/*.md
                                        │
                                        │  python3 scripts/sync_agent_tools.py
                                        ▼
        ┌───────────────────────────────────────────────────────────────┐
        │                                                               │
        ▼                              ▼                                ▼
  .opencode/skills/**            .claude/skills/**              plugins/mbg-analog/skills/**
  .opencode/commands/**          .claude/commands/**             plugins/mbg-analog/.codex-plugin/plugin.json
        (OpenCode)               CLAUDE.md (@AGENTS.md import)   .agents/plugins/marketplace.json
                                        (Claude Code)                    (Codex)

                                        +  .ai/project-index.json  (repo map used by all three)

  AGENTS.md — shared rules — is NOT generated. OpenCode and Codex read it
  natively; CLAUDE.md imports it with a single `@AGENTS.md` line so Claude
  Code shares the exact same rules instead of a forked copy.
```

Every generated file opens with an HTML comment banner naming its source and
the regeneration command — if a file doesn't have that banner, it's
hand-maintained and safe to edit directly; if it does, edit the source under
`.ai/` instead and resync.

### Source of truth vs. generated vs. platform-specific

| Layer | Files | Rule |
| :--- | :--- | :--- |
| **Source of truth** (hand-edited) | `.ai/manifest.json`, `.ai/skills/<name>/SKILL.md`, `.ai/workflows/<name>.md`, `.ai/knowledge/PROJECT.md`, `AGENTS.md` | Edit these directly. Everything else flows from them. |
| **Generated** (never hand-edit) | `.opencode/skills/**`, `.opencode/commands/**`, `.claude/skills/**`, `.claude/commands/**`, `CLAUDE.md`, `plugins/mbg-analog/skills/**`, `plugins/mbg-analog/.codex-plugin/plugin.json`, `.agents/plugins/marketplace.json`, `.ai/project-index.json` | Overwritten by `scripts/sync_agent_tools.py`. Hand edits are silently lost on the next sync. |
| **Platform-specific, maintained by hand** | `opencode.jsonc` (OpenCode permissions), `.claude/settings.json` (Claude Code permissions), `.opencode/tools/*.ts` (OpenCode custom code tools — only OpenCode supports repo-scoped code tools) | Not derived from `.ai/`; edit in place for the platform in question. |

> ℹ️ There is exactly **one** copy of the engine: `src/mg/`. Earlier
> revisions also carried a `.opencode/tools/core/` mirror that silently
> drifted weeks behind; it has been removed, and the OpenCode tools now
> **fail loudly** if `src/mg/pipeline.py` is missing rather than falling
> back to anything.

### Capability matrix

Sourced directly from `.ai/manifest.json` (15 capabilities as of this writing
— re-run `python3 scripts/sync_agent_tools.py --check` to confirm the count
hasn't moved since). All of them currently
ship to all three platforms as skills — the gaps between platforms show up
one level up, in *workflows* (see next table), not in raw capabilities.

| Capability | OpenCode | Claude Code | Codex | Canonical skill |
| :--- | :---: | :---: | :---: | :--- |
| `inspect_repository` | ✅ | ✅ | ✅ | `mbg-repo-analysis` |
| `analyze_spice` | ✅ | ✅ | ✅ | `mbg-repo-analysis` |
| `spice_to_gds` | ✅ | ✅ | ✅ | `mbg-spice-to-gds` |
| `run_simulation` | ✅ | ✅ | ✅ | `mbg-spice-sim` |
| `debug_placement` | ✅ | ✅ | ✅ | `mbg-placement-debug` |
| `debug_routing` | ✅ | ✅ | ✅ | `mbg-routing-debug` |
| `verify_connectivity` | ✅ | ✅ | ✅ | `mbg-routing-debug` |
| `run_drc` | ✅ | ✅ | ✅ | `mbg-ic-verify` |
| `run_lvs` | ✅ | ✅ | ✅ | `mbg-ic-verify` |
| `run_pex` | ✅ | ✅ | ✅ | `mbg-ic-verify` |
| `inspect_generated_designs` | ✅ | ✅ | ✅ | `mbg-design-regression` |
| `compare_layout_results` | ✅ | ✅ | ✅ | `mbg-design-regression` |
| `audit_ai_experiment` | ✅ | ✅ | ✅ | `mbg-ai-experiment-audit` |
| `author_extension` | ✅ | ✅ | ✅ | `mbg-extension-authoring` |
| `sync_agent_metadata` | ✅ | ✅ | ✅ | `scripts/sync_agent_tools.py` (a command, not a skill) |

Each skill file is at `.ai/skills/<skill-name>/SKILL.md`.

### Workflows (slash commands)

Workflows are where the platforms genuinely diverge — Codex has no
repo-scoped slash-command mechanism at all.

| Workflow | Agent mode | OpenCode | Claude Code | Codex | Canonical source |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `/mbg-review-ai-experiment` | `plan` | ✅ | ✅ | n/a¹ | `.ai/workflows/mbg-review-ai-experiment.md` |
| `/mbg-review-extension` | `plan` | ✅ | ✅ | n/a¹ | `.ai/workflows/mbg-review-extension.md` |
| `/mbg-new-skill` | `build` | ✅ | ✅ | n/a¹ | `.ai/workflows/mbg-new-skill.md` |
| `/mbg-new-command` | `build` | ✅ | ✅ | n/a¹ | `.ai/workflows/mbg-new-command.md` |
| `/mbg-new-tool` | `build` | ✅ | n/a² | n/a¹ | `.ai/workflows/mbg-new-tool.md` |

¹ Codex has no repo-scoped commands or subagents (`.ai/manifest.json` →
`platforms.codex.unsupported`). Use the CLI or MCP tool names listed in `docs/TOOLS.md`.
² `mbg-new-tool` only targets OpenCode — Claude Code has no repo-scoped
code-tool runtime, so there's nothing for it to generate there.

### OpenCode

**Prerequisites:** OpenCode CLI (tested against `1.18.18`); Node.js on `PATH`
(OpenCode's custom tools in `.opencode/tools/*.ts` run under Node — confirmed
via `.opencode/package.json`'s `@opencode-ai/plugin` dependency); the repo
opened as the OpenCode workspace root so `opencode.jsonc` is picked up.

**Where it lives:** `.opencode/skills/<name>/SKILL.md`,
`.opencode/commands/<name>.md`, `.opencode/tools/*.ts` (hand-maintained,
OpenCode-only), permissions in `opencode.jsonc`.

**Setup:** nothing to install — the generated skills/commands are already
committed. Just open the repo in OpenCode.

**Sync command:**

```bash
python3 scripts/sync_agent_tools.py           # regenerate all adapters
python3 scripts/sync_agent_tools.py --check   # exit 1 if anything is stale
```

**Validation:** run the dedicated validator, which is the authoritative check:

```bash
python3 scripts/validate_agent_integrations.py
```

It runs ten checks (F1-F9): repository-root discovery, canonical frontmatter
parsing, adapter completeness, broken references, sync determinism, capability
parity, documented-command existence, absence of hardcoded home directories,
and a phantom-API check that every `core.*` symbol named in a skill actually
exists in `src/mg/`. It exits non-zero on any
failure. `python3 scripts/sync_agent_tools.py --check` remains the fast
staleness-only check.

**Quick start**

```bash
scripts/mg netlist check tests/netlists/strongarm.spice
scripts/mg layout plan tests/netlists/strongarm.spice
```

**Troubleshooting:**

- *A shell command hangs waiting for approval.* `opencode.jsonc` defaults
  `bash: "*"` to `"ask"` and only allow-lists a short list of read-only
  commands (`pwd`, `ls`, `find`, `grep`, `git status|diff|log|branch`,
  `docker ps`). Anything else — including a brand-new script — pauses for
  approval by design; add a narrowly-scoped entry to `opencode.jsonc` rather
  than widening the wildcard.
- *You edited a skill and nothing changed.* Skills under `.opencode/skills/`
  are generated — a hand-edit there is either overwritten on the next
  `sync_agent_tools.py` run, or has no effect at all if another contributor
  syncs first. Edit `.ai/skills/<name>/SKILL.md` and resync.
- *A pipeline tool can't find the engine.* `mbg-spice-to-gds.ts` resolves
  the canonical package at `src/mg` and throws if `src/mg/pipeline.py` is
  absent. This is deliberate: the tool used to fall back to a bundled mirror
  and run weeks-old placement/routing code. Run the tool from inside a full
  clone.

### Claude Code

**Prerequisites:** Claude Code CLI (tested against `2.1.235`), launched from
the repo root (the `@AGENTS.md` import in `CLAUDE.md` is a relative path).

**Where it lives:** `.claude/skills/<name>/SKILL.md`,
`.claude/commands/<name>.md`, instructions in `CLAUDE.md` (which imports
`AGENTS.md` — Claude Code does not read `AGENTS.md` natively, hence the
import), permissions in `.claude/settings.json`. This repo defines no
`.claude/agents/` subagents.

**Setup:** nothing to install — `CLAUDE.md`, `.claude/skills/`, and
`.claude/commands/` are already committed and generated. Just open the repo.

**Sync command:** the same sync script regenerates the Claude Code adapter
too — there's no separate Claude-specific generator:

```bash
python3 scripts/sync_agent_tools.py
python3 scripts/sync_agent_tools.py --check
```

**Validation:** same as OpenCode — `python3 scripts/validate_agent_integrations.py`
for the full ten-check run, `python3 scripts/sync_agent_tools.py --check` for a
fast staleness check. `.claude/settings.json` pre-approves both so neither
prompts for permission.

**Quick start**

```bash
scripts/mg layout plan tests/netlists/strongarm.spice
```

**Troubleshooting:**

- *`AGENTS.md` rules don't seem to apply.* The `@AGENTS.md` import in
  `CLAUDE.md` is resolved relative to where Claude Code was launched — start
  the session from the repository root, not a subdirectory.
- *A command you expect to be pre-approved still prompts.* `.claude/settings.json`
  allow-lists exact patterns (`Bash(python3 scripts/sync_agent_tools.py:*)`,
  read-only git/docker inspection, etc.) — a different script or a bare
  `python3` invocation outside that list still asks for approval every time.
- *You expect a generated OpenCode-style code tool and there isn't one.*
  Claude Code has no repo-scoped code-tool runtime (see the workflow table's
  footnote ²) — `.opencode/tools/*.ts` logic has no Claude Code equivalent;
  it has to be re-expressed as skill instructions plus ordinary Bash/Python.

### Codex

**Prerequisites:** Codex CLI (tested against `codex-cli 0.148.0`) with the
`codex plugin` subcommand family available.

**Where it lives:** `AGENTS.md` is read natively at the repo root — no
import shim needed, unlike Claude Code. Repo skills ship as a **local
plugin**: `plugins/mbg-analog/skills/<name>/SKILL.md`, plugin manifest
`plugins/mbg-analog/.codex-plugin/plugin.json`, discovered through a local
marketplace descriptor `.agents/plugins/marketplace.json` (marketplace name
`mg-local`) that points at `./plugins/mbg-analog`. Codex has **no**
repo-scoped commands, **no** repo-scoped subagents, and **no** repo-scoped
`config.toml` — normal Codex skills otherwise live user-level under
`$CODEX_HOME/skills`, which is exactly why this repo needs its own local
marketplace/plugin instead.

**Setup / install** (syntax verified against `codex plugin marketplace add --help`
and `codex plugin add --help` on `0.148.0`; this is a one-time, per-machine
step, not something `git clone` gives you for free):

```bash
./install.sh --stage agents     # does both steps below for you
```

or manually:

```bash
cd <repo-root>
codex plugin marketplace add .          # the DIRECTORY, not the .json file
codex plugin add mbg-analog@mg-local
# equivalently: codex plugin add mbg-analog --marketplace mg-local
```

The marketplace source must be the **directory** that contains
`.agents/plugins/marketplace.json` — pass the repo root (`.`). Pointing at the
JSON file itself fails with *"local marketplace source must be a directory,
not a file"*.

This registers the marketplace and installs the plugin into your user-level
`~/.codex/config.toml` (under `[marketplaces.mg-local]` and
`[plugins."mbg-analog@mg-local"]`) — every teammate runs it once, locally.

**Refreshing after a sync:** Codex copies the plugin into
`~/.codex/plugins/cache/` at install time, so regenerating the adapters does
**not** reach Codex on its own. Re-run `./install.sh --stage agents`
— it does a `remove` + `add`, which refreshes the copy without needing a
version bump. OpenCode and Claude Code read the repository directly and need
no refresh step.

**Sync command:** the same script regenerates the Codex adapter (the plugin
skills, `plugin.json`, and `marketplace.json`) from `.ai/`:

```bash
python3 scripts/sync_agent_tools.py
python3 scripts/sync_agent_tools.py --check
```

**Validation:** `python3 scripts/validate_agent_integrations.py` as above, plus,
once the plugin is installed,
`codex plugin list --marketplace mg-local` (a real, `--help`-confirmed
read-only command) to confirm Codex itself now sees all the `mbg-` skills
(9 as of this writing — count varies as skills are added; re-run
`python3 scripts/sync_agent_tools.py --check` for the current total).

**Quick start:** there is no slash command on Codex — after installing the
plugin, just ask directly:

```text
Using the mbg-spice-to-gds skill, convert this SPICE netlist to a
DRC-clean GDSII layout for the gf180mcuD PDK: <netlist>
```

**Troubleshooting:**

- *`codex plugin marketplace add` fails with "local marketplace source must
  be a directory, not a file".* You passed the manifest path. Pass the
  directory that contains it — the repo root: `codex plugin marketplace add .`
- *Codex still shows old skills after you edited `.ai/`.* The plugin is cached
  at install time. Run `./install.sh --stage agents` to refresh it.
- *A teammate says the skills "aren't there" after pulling your change.*
  Marketplace/plugin registration lives in `~/.codex/config.toml`, which is
  per-user and per-machine, not part of the repo — each person who wants the
  `mbg-` skills on Codex has to run both `codex plugin marketplace add` and
  `codex plugin add` themselves.

### Contributor workflow: adding or changing a capability

1. Edit the canonical definition — a new/changed `.ai/skills/<name>/SKILL.md`
   or `.ai/workflows/<name>.md`. Frontmatter is validated by the sync script:
   skills require `name`, `description`, `class`, `owner`, `capabilities`,
   `platforms`; workflows require `name`, `description`, `agent`, `platforms`
   (and workflows may not target `codex` — Codex doesn't support repo-scoped
   commands).
2. Add the implementation, if the capability needs one, under
   `src/mg/`.
3. Register the capability (and/or workflow) in `.ai/manifest.json`.
4. Regenerate every adapter:
   ```bash
   python3 scripts/sync_agent_tools.py
   ```
5. Confirm nothing drifted:
   ```bash
   python3 scripts/sync_agent_tools.py --check
   ```
6. Commit the canonical `.ai/` change together with every regenerated file
   in the **same** commit — never split a source change from its generated
   output across commits, and never hand-edit a generated file directly.

---
