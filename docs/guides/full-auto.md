# Bounded SPICE optimization and sign-off

Start with one SPICE subcircuit, bias conditions and numerical targets.
The designer supplies the topology. MG measures the supplied circuit, runs
the configured tuning hooks and checks layout and extraction evidence.

For an existing circuit, run the one-pass CLI recipe with its measurement
options. For the bounded Python flow, try the included OTA example from the
repository root with the MG environment active.

```bash
PYTHONPATH=src python examples/run_full_auto_ota5t.py
```

## Python interface

Use `make_hooks` with the supply, bias, input and output nodes of your circuit.
Share the same targets and output directory between the hooks and the wrapper.
The following call assumes those hooks are already configured.

```python
from mg import Spec
from mg.full_auto import FullAutoConfig, run_full_auto

targets = [Spec("gain_db", ">=", 25.0, " dB")]
config = FullAutoConfig.for_effort("normal", outdir=run_dir)
result = run_full_auto(hooks, netlist=spice_text, specs=targets, config=config)
print(result.status, result.report_path)
```

The first argument is a `FlowHooks` instance. Both `netlist` and `specs` are
required keyword arguments. Select a PDK explicitly with `pdk` or allow MG
to infer it from the SPICE models. A conflicting PDK or subcircuit name fails
before simulation. `FullAutoConfig` controls the iteration budgets, patience,
candidate count, isolation policy and required sign-off checks.

The pre-layout loop measures and tunes the original circuit. The post-layout
loop regenerates layout, verifies it and evaluates extracted performance.
Check `full_auto_result.json`, `final_design_report.md` and the recorded
iteration history. The gate checks the selected iteration, dual DRC, LVS,
extraction, required artifacts and specification results. Required analyses
without evidence block success. PVT and Monte Carlo require separate evidence.

## Migration

Replace free-text design requests with a supplied netlist and a sequence of
`Spec` objects. Remove reviewer configuration from callers. The CLI and MCP
operate on supplied inputs. Existing experiment records remain readable.
