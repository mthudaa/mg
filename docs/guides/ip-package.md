# MG IP package v2

The [four-PDK generator](multi-pdk.md) uses one directory layout for analog, clocked digital
and hierarchical IP. Run from the checkout with local PDK and EDA tools.
Use a different release for each change to delivered views.

## Generate a package

Choose one input per call. The analog flow starts from a SPICE subcircuit.
The digital flow uses a single-clock RTL design and the hierarchical flow
qualifies a composition with real child manifests. The manifest option
packages previously verified views or migrates an existing package.

```bash
scripts/mg ip generate --netlist tests/netlists/inverter.spice --ip-version 2.1.3 --wait-s 600
scripts/mg ip generate --rtl-config examples/rtl/divider.json --ip-version 1.2.0 --wait-s 600
scripts/mg ip generate --composition project/parent.json --ip-version 1.1.1 --wait-s 900
scripts/mg ip generate --manifest path/to/manifest.json --ip-version 1.0.1 --wait-s 120
```

Replace the last two paths with the actual inputs. See [RTL and composition
examples](rtl.md). The `rtl generate` command exports the same package and
accepts `--ip-version`. Use repository-relative design inputs. Generated
manifests can also reside under the configured output root.

A successful command returns `artifacts.package` for integrity checking
and `artifacts.manifest` for instantiation. Output defaults to
`~/mg/runs/<run-id>/`. The IP name includes the PDK variant, the first
12 characters of its recorded revision and the IP release. For example,

```text
inverter-gf180mcuD-2fdf40d57364-v2.1.3-ip/
├── manifest.json
├── inverter.views.json
├── README.md
├── CHANGELOG.md
├── SHA256SUMS
├── source/{rtl,spice,schematic,constraints}/
├── views/{gds,lef,verilog,spice,spef,sdf,sdc,def}/
├── views/lib/<corner-or-interface>/
├── physical/pdk.json
├── characterization/timing.json
├── verification/{drc,lvs,pex,sta,simulation,pvt}/
├── integration/{librelane,openroad,ipxact}/
├── specs/ports.json
├── docs/datasheet.md
├── revisions/version.json
├── dependencies/<child-manifest-sha256>/
├── evidence/
└── examples/
```

Directories without corresponding evidence can be empty. Use the manifest
file map to locate the actual delivered files. Paths are relative to the
views manifest. Retain the entire package when relocating it.

## Version metadata

Use the [JSON Schema](../schemas/mg.ip-2.schema.json) to validate the
package index offline. The CLI additionally checks agreement across files.

| Field | Meaning |
| --- | --- |
| `schema` | `mg.ip/2` package index. The design manifest retains `mg.views/2`. |
| `version` | IP release in MAJOR.MINOR.PATCH format. Defaults to 1.0.0 for a new design. |
| `pdk` and `pdk_version` | Variant and complete recorded open_pdks or IHP-Open-PDK revision. |
| `pdk_build` | Variant, revision source and SHA-256 of the PDK SOURCES file or IHP revision record. |

The build is captured from the PDK's `SOURCES` file when generating the
design. If the file has no open_pdks commit, its SHA-256 identifies that
source record. This digest covers the record only. Local PDK modifications
can require additional evidence. A missing record is `unknown`. Migrating
a legacy design never assigns the currently installed revision to it.
Check the child revisions individually. In particular a newly qualified
parent may include a legacy child whose original revision is unknown.

## Inspect and reuse

```bash
scripts/mg ip catalog --pdk gf180mcuD
scripts/mg ip check --package path/to/manifest.json
scripts/mg ip qualify --package path/to/manifest.json --config project/parent.json --wait-s 900
```

The local catalog lists indexes in the run directory. Run `ip check`
before use. It verifies manifest consistency, hashes, the v2 inventory,
and design-specific evidence. Legacy `mg.ip/1` remains readable.
Use the new package's `<cell>.views.json` when migrating a composition.
Known build conflicts block reuse in a composition. An unknown revision
requires independent review. Integrity checks do not authenticate the
author or replace a physical run.

Analog packages require full-RC evidence. Digital packages include the
STA results for the implemented corners and the implementation recipe. Hierarchical packages
carry hashed child snapshots so checking a copied package does not depend
on the original child locations. Evidence reports may retain historical run
paths. Keep these files local.

The generated OpenROAD Tcl reads the LEF and uses a timing library only
when the view has a timing model. Load the technology LEF first. The
IP-XACT 2014 XML describes component identity and logical ports. It has
no inferred bus protocols and has not been qualified against an external
schema validator. Use only delivered timing corners and observed electrical
results for design decisions.
