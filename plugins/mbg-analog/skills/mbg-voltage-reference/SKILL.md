---
name: mbg-voltage-reference
description: Characterize a supplied GF180 voltage-reference netlist across temperature, supply, corners and bias current using the MG measurement recipe.
metadata:
  short-description: Characterize a supplied GF180 voltage-reference netlist across temperature, supply, corners and bias current using the MG measurement recipe.
---
<!-- GENERATED FILE — do not edit by hand. Source: .ai/skills/mbg-voltage-reference/SKILL.md. Regenerate with: python3 scripts/sync_agent_tools.py -->

# Voltage references with MG

Use a supplied voltage-reference SPICE netlist with the bias and
specification provided by the designer. Check the netlist first.

```bash
scripts/mg netlist check --design ref1
```

## Measure — one call per candidate

```bash
scripts/mg measure vref --design ref1 --spec vref_md --quick            # fast: typical, no PSRR/startup
scripts/mg measure vref --design ref1 --spec vref_md --corners all \
    --ibias-sweep 5u 10u 20u 30u 40u                                     # full gate
```

The recipe returns VREF at 27 °C, box-method TC over −40…125 °C, line
regulation and ΔVREF over 3.0–3.6 V, IVDD excluding IBIAS, IBIAS sensitivity,
PSRR at low frequency and startup time on a VDD ramp, per corner; the BJT and
resistor model corners follow the MOS corner. `--spec vref_md` is the
VREF.md gate; `--spec bandgap` the stretch targets (±2 %, 50 ppm/°C, 5 mV/V,
−40 dB, 100 µs). Temperature and line sweeps are written as CSV in the run
directory.

Repeat the measurements on the extracted SPICE using the same conditions
and `--post-layout`. Keep pre-layout and post-layout reports separate.

## Report

State the topology, why, the candidate log, gate and stretch results pre-
and post-layout, the process spread, and what the design does not do (no
trim, no Monte Carlo, BGR above the tested ceiling). A MOS-only reference
that tracks the threshold corner is a threshold reference — say so.
