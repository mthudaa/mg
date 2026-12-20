# Isolation, BJT connections and output locations

GF180 layout generation supports two isolation policies. The default is
`dnwell`; choose `auto` to omit optional isolation and retain necessary wells.

```bash
scripts/mg layout generate tests/netlists/inverter.spice --isolation auto
scripts/mg layout generate tests/netlists/ota_5t.spice --isolation dnwell
scripts/mg flow run --design my-ota --recipe ota --isolation auto
```

The `isolation` argument is also exposed by the layout and flow MCP tools.
Python callers use the checked API:

```python
from mg.pipeline import spice_to_gds_with_checks
result = spice_to_gds_with_checks(netlist, isolation="auto")
print(result["isolation"])
```

## What the choices mean

| Policy | NMOS with body on ground | Independently biased NMOS | Native BJT wells |
|---|---|---|---|
| `dnwell` (default) | Deep-nwell isolation | Deep-nwell isolation | Preserved |
| `auto` | Substrate-connected, except matching or explicit device requirements | Necessary isolated islands | Preserved |

Matching groups can require both NMOS devices to be isolated even when only
one has a separately biased body. Only devices on the same body net may
share an island. Matched arrays, dummy gates and body connections are retained.

An ordinary inverter in `auto` mode contains no deep-nwell geometry. A
body-biased OTA can still contain selective islands. A native GF180 NPN uses
deep-nwell as part of its foundry device; its collector connection is not an
NMOS well-bias connection and must not be replaced by a VDD tie.

The result and macro interface report the requested policy, its source, the
effective mode (`substrate`, `selective`, or `dnwell`), actual deep-nwell
presence and per-device reasons. These records describe geometry; successful
DRC, LVS, PEX and extracted specifications remain separate requirements.

Existing `macro_config={"guardring":"ordinary"}` selects `auto`, and
`{"guardring":"dnwell"}` selects `dnwell`. Conflicting explicit selectors
are rejected. Disabling macro framing without selecting a policy preserves
the compatibility flow; necessary device wells still need connected contacts.
These DesignContext policies apply to GF180. For complementary MOS cores
on GF180, SKY130A and SG13G2 see [Hybrid deep N-well](multi-pdk.md#hybrid-deep-n-well).

## BJT terminal order

Use the installed model's declared terminals, not the pin numbers of a
generic schematic symbol:

```spice
* PNP: collector, base, emitter. Collector is the p-substrate.
XQ1 vss base emitter pnp_05p00x05p00 par=1
* NPN: collector, base, emitter, substrate. Substrate is a separate pin.
XQ2 collector base emitter vss npn_05p00x05p00 par=1
```

The installed Magic PNP primitive emits E/B/C; MG translates verified
instances to the model's C/B/E order. The installed NPN primitive emits
C/B/E/S already, and its connections are retained. Wrapper subcircuits have
their own declared port order, which MG preserves. There is no general
collector/emitter permutation to force LVS success.

Raw extraction and the normalized netlist are preserved with model/technology
evidence and file hashes. Unknown or incompatible extraction formats produce
an explicit diagnostic. The original schematic is not rewritten to match a
wrongly connected layout.

LVS also compares separate copies with missing `par=1` and `dtemp=0`
completed on both sides, after checking those defaults in the active model
headers. Explicit values remain unchanged, so `par=2` against one physical
cell still fails. Original sources, extraction and PEX retain their contents;
the comparison copies and their hashes are archived separately.

All four PNP and six NPN fixed-cell sizes in the GF180 catalogue are exposed.
Use one native instance per cell (`par=1`). Unsupported multiplicities or
unresolved multiplicity expressions are rejected rather than silently drawn
as a single device. BJT-only netlists also select the GF180 profile.

## Generated files

The default output root is `~/mg`, independent of the current directory:

```text
~/mg/<design>/                 design workspaces
~/mg/runs/<unique-run>/        CLI and MCP calls
~/mg/runs/layouts/<unique-run>/     checked Python layout calls
~/mg/runs/experiments/<name>/<run>/  experiment results
~/mg/runs/qualification/<run>/      sequential physical qualification
```

Setting `MG_OUT` keeps the existing custom tree with CLI runs in
`$MG_OUT/runs` and API categories directly under `$MG_OUT`. Explicit output-directory arguments remain
authoritative. Existing checkout `outputs/` folders are not moved; use
`MG_OUT="$MG_ROOT/outputs"` to work with an old workspace. Stage reruns keep
their prior artifacts, and experiment records continue updating under the
new root.

AMS composition, co-simulation, routed-controller derivation and container
transport accept these generated paths. Repository source inputs retain their
separate containment checks. Container execution still requires its configured
tools and PDK; path support alone does not qualify a physical integration.

## Qualification

```bash
.venv/bin/python scripts/qualify_isolation.py --suite reference
.venv/bin/python scripts/qualify_isolation.py --suite bjt
```

The runner executes cases sequentially in both modes, checks available RAM,
and records physical verification, actual isolation and nominal extracted
operating-point simulation. It requires a configured KLayout deck and writes
new evidence under `~/mg/runs/qualification/`. Operating-point convergence alone
does not establish circuit performance or tapeout readiness.

For the native terminal-polarity checks, which require correct connections to
match and intentional collector/emitter swaps to fail:

```bash
MG_BJT_PHYSICAL=1 .venv/bin/python -m pytest tests/test_bjt_lvs_physical.py -q
```

## Independent MOS body terminals

For a MOS-only circuit, specify each body as the fourth MOS node in
drain, gate, source, body order. Expose named supply and ground ports.
With no placement overrides, a non-rail body selects Hybrid automatically.
The same selection applies to CLI and MCP layout generation. For example,
try the [SKY130A body-bias inverter](../../examples/spice/body_bias.spice) from the repository root.

```bash
scripts/mg netlist check examples/spice/body_bias.spice --pdk sky130A
scripts/mg layout generate examples/spice/body_bias.spice --pdk sky130A --layout-profile professional --pex-mode 3 --inline > result.json
```

On a hierarchical input, add `--top auto` for one root, or supply an explicit
top name. A subcircuit literally named `auto` takes precedence. This step
flattens local subcircuits and records the instance mapping. Expansion
safety budgets still apply.

Hybrid separates rows by body net. Each PMOS bank has a contacted N-well.
A biased NMOS bank requires an isolated P-well with a supply-biased deep
N-well and a grounded substrate contact. GF180MCU-D, SKY130A and SG13G2
support this arrangement. SG13CMOS5L rejects independent NMOS wells.
A shared DNW override and matched blocks spanning multiple body voltages
are incompatible with this mode. Verify the actual junction bias over
the operating range, including startup. A BODY_TIE warning calls for
electrical review even when the intended connection passes LVS.

## Current and resistance screening

Hybrid can distribute several cuts over a diffusion, reinforce horizontal
buses with M4, and contact interior gates from both ends in wide parallel
banks. A second contact can reduce gate resistance while increasing
capacitance. Supply-facing edges remain clear. Compare extracted loads
and transient response for the actual circuit.

Use a successful full-RC layout result to estimate a DC drop. Supply the
design current in mA. This example assumes 0.2 mA at VDD.

```bash
python3 scripts/mg_current_screen.py --port VDD --current-ma 0.2 < result.json
```

The solver grounds one port and divides the current equally among its
resistively connected MOS conduction terminals. It excludes fully shorted
dummies. Reported branch currents belong to the extracted resistor graph.
Use `--drop-mv` to check a voltage budget. Optional `--via-ma` and
`--metal-ma-um` accept user-supplied DC ratings for the unsplit feed and
report the required cut count and wire width. Consult the process rules for
temperature, lifetime and current waveform. This estimate cannot qualify
individual metal segments or replace EM analysis and biased PEX simulation.
