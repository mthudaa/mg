# Testing GF180MCU circuits

A layout can match an incorrect schematic. DRC checks geometry; LVS compares
connectivity. Neither establishes correct bias, startup, gain or clock behavior.
Use all three levels below with `gf180mcuD`; keep SKY130 results separate.

## 1. Static validity and explicit stimulus

```bash
source scripts/activate_mg.sh
scripts/mg netlist check tests/netlists/ota_5t.spice
```

Unconnected internal terminals and unanchored gate-only nets are blocking errors.
The checked pipeline rejects these before generating geometry. Simulation rejects
unknown stimulus-node names, undriven input/body-bias ports, floating internal
controls and missing requested probes. Internal probes remain supported; an
internal node cannot be driven by accidentally naming an unrelated top-level source.
An ideal current source alone does not establish a DC voltage on an insulated
gate; current injection remains supported for conductive IBIAS/IREF inputs.

The OTA-5T fixture now has **six ports**: `vdd vss inn inp out vb`. `vb` is an
external tail-bias voltage input, not an internally generated bias. Existing
layouts/macros from the old five-port fixture must be regenerated.

```bash
scripts/mg measure ota tests/netlists/ota_5t.spice \
  --out out --inp inp --inn inn --vcm 1.65 --bias '{"vb":0.8}'
```

The 0.8 V bias is an explicit nominal regression condition, not a universal
bias setting. The body-biased OTA additionally needs `vbb`; its nominal test
uses 0 V. Tests preserve each schematic's differential polarity.

## 2. Nominal electrical behavior

```bash
python -m pytest tests/test_fixture_electrical.py \
  tests/test_dynamic_fixture_electrical.py -v
```

| Fixture | Behavior actually asserted |
|---|---|
| inverter | High/low output for low/high input. |
| ota_5t | Driven VB, nonzero tail current, branch-current balance/KCL, differential response and AC gain. |
| ota_bb | Explicit gate/body bias, current balance and differential response. |
| rc_filter | DC continuity and transient lag; explicit resistor substrate and native dimensions. |
| ring_osc_3 | Sustained transitions after startup with declared initialization. |
| strongarm | Reset/precharge and reversed decisions for opposite input polarity. |
| cmp_2stage_clk | Clocked reset/evaluation and reversed decisions. |
| vref_1v2 | Correct beta-multiplier feedback, balanced branches, settling under fast/slow supply ramps. |
| vref_cmos_1v2 | Startup and finite current with explicit 20 µA IBIAS. |
| vref_bgr_1v2 | Biased PNP operation, startup and interior reference voltage. |

These are functional smoke checks at nominal conditions. They do not establish
all-corner performance, offset, mismatch, precision reference accuracy or
unconditional startup. The repaired beta-multiplier is approximately 1.17 V at
nominal 3.3 V; its filename is not a precision 1.200 V specification.

## 3. Layout, extraction and post-layout checks

```bash
python tests/test_complexity_ladder.py --mode full
python -m pytest tests/test_pex_regression.py -v
python -m pytest tests/ -q
```

The physical ladder checks every current GF180 fixture for internal connectivity,
Magic/KLayout DRC, LVS and PEX extraction. It saves a fresh per-run `summary.json`
under `outputs/ladder/`, with per-design artifact paths. A missing checker,
missing artifact, failed circuit or incomplete fixture inventory cannot be PASS.

The PEX regression generates and verifies a fresh inverter when no explicit
`MG_PEX_REGRESSION_DIR` is supplied. It compares schematic and extracted behavior;
it no longer silently skips because a historical output folder is absent.

Macro qualification scripts now use explicit per-fixture input/bias/current
sources from `tests/fixtures.py`. Their operating-point check is labelled as
solver evidence only; transient functional qualification is separate.

A previous OTA fixture had an unexposed floating `bias` gate. Its earlier DRC/LVS
results remain historical evidence of layout-to-schematic agreement, not a
functional OTA qualification. Scientific archives are preserved; current tests
use the corrected source and new outputs. Historical wrapper GDS inputs are
assembly fixtures and carry their own provenance, not a fresh analog qualification.

For a quick structural inventory use `--mode metrics`. It explicitly reports
physical verification NOT RUN. Full-suite opt-in/skipped tests must be reported
separately from the ten-circuit physical and functional regressions above.
