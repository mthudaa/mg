# RTL to GDS and digital hard IP

MG implements one synchronous Verilog or synthesizable SystemVerilog top
using LibreLane, Yosys and OpenROAD. See the [four-PDK guide](multi-pdk.md) for SKY130, IHP and mixed projects.
The GF180 example below targets `gf180mcuD` with
`gf180mcu_fd_sc_mcu7t5v0` and its 3.3 V Liberty at 25 °C. The IP uses
Metal1–Metal4 so the parent can run Metal5 power straps across its Metal4
supply columns. The parent must provide those connections.

## Inputs and execution

Use the [complete installation](../setup/installation.md). The installer pins
the LibreLane image by ID and builds a compatible Magic version. For Docker
runs that invoke LibreLane, add `--librelane` immediately after `mg`.

Run from the checkout. [divider.json](../../examples/rtl/divider.json) defines
a 20 MHz example.

```json
{
  "schema": "mg.rtl/1",
  "pdk": "gf180mcuD",
  "top": "mbg_divider",
  "sources": ["examples/rtl/mbg_divider.v"],
  "clock": {"port": "clk", "period_ns": 50},
  "die_area": [0, 0, 160, 160]
}
```

Paths are repository-relative. List synthesis files in compilation order
with unique basenames. Supply self-contained files without external includes,
memory-file reads or testbenches. Use a scalar clock input, zero-based
descending vectors up to 256 bits and a die outline in micrometres.
LibreLane supplies the default I/O timing constraints. Review the emitted
SDC before relying on the results for a particular application.

```bash
scripts/mg rtl generate --config examples/rtl/divider.json --prepare-only
scripts/mg rtl generate --config examples/rtl/divider.json --wait-s 600
scripts/mg ip generate --rtl-config examples/rtl/ramp.json --wait-s 600
```

Preparation returns `NOT RUN` (exit 3) with a source snapshot and a
LibreLane config. Both implementation commands export GDS and IP.
The CLI and MCP share `rtl.generate` (MCP name `rtl_generate`) and
`ip.generate`. The default run directory is under `~/mg/runs`. Respect
`MG_OUT` when resolving generated paths. For a background job (exit 4)
use `scripts/mg job wait <id>` and read the completed result.

## Checking and integrating the IP

Use the returned `artifacts.package` for integrity checks and
`artifacts.manifest` for a child of an `mg.composition/1` project.
The [v2 package](ip-package.md) contains the RTL snapshot, relative LibreLane config, GDS, LEF,
black-box Verilog, mapped and powered netlists, logical and LVS-extracted
SPICE, nominal SPEF, Liberty, SDC, SDF, physical evidence and SHA-256 sums.
The checker revalidates view hashes, physical counters, STA and LEF access
against GDS. The timing model comes from OpenSTA. The LVS extraction and
routed SPEF cover different checks. No transistor-level RC simulation,
electrical performance or PVT qualification is implied.

Set `PACKAGE` to the returned package path. Create a working copy of the
parent template with the actual digital child. The example keeps it under
a temporary directory in the repository because composition input paths
are repository-relative.

```bash
work=$(mktemp -d .rtl-demo.XXXXXXXX)
python3 - "$PACKAGE" "$work/parent.json" <<'PY'
from pathlib import Path
import json, sys
package = Path(sys.argv[1]).resolve()
cfg = json.loads(Path("examples/rtl/parent.json").read_text())
cfg["children"][0]["manifest"] = str(package.parent / json.loads(package.read_text())["views"])
Path(sys.argv[2]).write_text(json.dumps(cfg, indent=2))
PY
scripts/mg ip check --package "$PACKAGE"
scripts/mg ams check --config "$work/parent.json"
scripts/mg ip qualify --package "$PACKAGE" --config "$work/parent.json" --wait-s 900
```

For a mixed-signal parent, use [ramp_dac.json](../../examples/rtl/ramp_dac.json)
as the template. Replace both manifest placeholders with the divider and
the checked `r2r8` analog IP views. The divider drives a standard-cell RTL
counter. The eight code bits drive the resistor ladder, with `vout` declared
analog. Check the supply map and placement for your actual macro dimensions.
Check top physical status, the analog edge audit and digital timing
individually. Verify DAC voltages, loading and linearity separately.

## Functional tests

With Icarus Verilog available, use these self-checking tests.

```bash
iverilog -g2012 -s divider_tb -o "$work/monitor" examples/rtl/{mbg_divider.v,monitor.v,divider_tb.sv}
vvp "$work/monitor"
iverilog -g2012 -s ramp_tb -o "$work/ramp" examples/rtl/{mbg_divider.v,ramp.v,ramp_tb.sv}
vvp "$work/ramp"
```

The ramp test checks all 256 codes and rollover. For a functional gate-level
run, replace both design sources with the two returned `nl` views, compile
the PDK's `primitives.v` and standard-cell Verilog first and use
`-DFUNCTIONAL`. This test does not annotate delays.

## Failure handling

A missing image returns `NOT AVAILABLE`. Inspect `runner.log`, the phase logs
and `qualification.json` for flow failures. Publication requires a clean route,
power grid, antenna, Magic and KLayout DRC, stream-out XOR, LVS and nominal
setup and hold evidence. A failed package check blocks reuse through
`ip qualify`. No default analog timing arcs are inferred. Interface ownership
is shared with the MG CLI maintainer, physical checks depend on the verification
flow and device-level behavior depends on the analog IP owner.
