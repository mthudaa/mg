# Macro feature qualification

## Implemented behavior

- Connected ordinary and device-aware DNW rings; common VSS and explicit VDD
  domain mapping. DNW mode retains inner VSS/outer VDD plus required substrate
  rings. Existing PNP substrate and MOS body-bias semantics are preserved.
- Automatic, fixed and hybrid physical pins; grouping and symmetry constraints;
  wide automatic M5 power bands; explicit normalized boundary and safe names.
- Per-attempt perimeter generation, full routing bounds and verified pin/ring
  terminals; original DUT retained with explicit wrapper-only supply/bulk ties.
- Required macro views, GDS-derived LEF obstructions, strict geometry/name/hash
  checks, auditable verification artifacts, portable integration recipes and
  a pinned LibreLane runner. AI logs and experiments stay Git-ignored.

## Reproduce the checks

Follow the [macro guide](macros.md) to build a checked analog layout. Use
[IP packaging](ip-package.md) to preserve its views, provenance and checksums.
Run the integration cases with the [LibreLane setup](librelane.md).
Report the PDK revision, input manifest, floorplan, supply mapping and the
individual DRC, LVS, routing and timing results. Keep electrical measurements
separate from physical integration results.
