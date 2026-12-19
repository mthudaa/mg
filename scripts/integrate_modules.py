#!/usr/bin/env python3
"""Assemble three analog GDS blocks in a chip wrapper, on gf180mcuD or sky130A.

``--pdk gf180mcuD`` (the default) places the three historical standalone
submission layouts selected by the portable wrapper configuration files under
``projects/chipathon2026/designs/reference_wrapper/blocks``, preserved
byte-for-byte with provenance; they are assembly inputs, not validated analog IP.

``--pdk sky130A`` places three freshly generated sky130A macros (the sky130
equivalents of the same OTA, comparator and voltage-reference blocks) selected by
``examples/wrapper/sky130A/blocks``. Generate them first with
``--prepare-blocks --pdk sky130A``: each is produced by
``spice_to_gds_with_checks(..., pdk="sky130A", macro_config=...)`` into the shared
output root and is accepted only when its four sign-off legs and its macro
bundle validation PASS.

The generated wrapper is intentionally an assembly/layout container:
it imports the existing child cells, places them inside a 500 um x 1000 um
outline, and creates boundary pin allocation markers.  It does not claim to
route the child pins or to make the resulting wrapper LVS-clean.

Examples
--------
From the repository root::

    python3 scripts/integrate_modules.py
    python3 scripts/integrate_modules.py --output outputs/integration/chip.gds
    python3 scripts/integrate_modules.py --pdk sky130A --prepare-blocks   # once, then:
    python3 scripts/integrate_modules.py --pdk sky130A
    python3 scripts/integrate_modules.py --librelane --run --pdk sky130A --search <macro dir>

The default output is a unique run under the shared output root, containing
``mg_analog_wrapper.gds`` and ``integration_manifest.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


WRAPPER_WIDTH_UM = 500.0
WRAPPER_HEIGHT_UM = 1000.0

# These are the eleven unique external nets documented in the superseded
# standalone pin list in docs/chipathon/submission.md. The
# request specifies eleven right-side allocation slots, so these names are
# useful defaults for that side. That pin list does not assign names to the five
# additional top-side slots; those remain explicit allocation placeholders.
DEFAULT_TOP_PINS = tuple(f"top_pin_{i}" for i in range(1, 6))
DEFAULT_RIGHT_PINS = (
    "vdd",
    "vss",
    "ota_inp",
    "ota_inm",
    "ota_out",
    "ota_vb",
    "cmp_inp",
    "cmp_inm",
    "cmp_out",
    "cmp_vb",
    "vref_out",
)


@dataclass(frozen=True)
class ModuleSpec:
    """One config-driven child GDS and its desired lower-left placement."""

    name: str
    config: Path
    lower_left: tuple[float, float]


DEFAULT_PDK = "gf180mcuD"
SUPPORTED_PDKS = ("gf180mcuD", "sky130A")

REFERENCE_BLOCKS = Path("projects/chipathon2026/designs/reference_wrapper/blocks")
MODULE_SPECS = (
    ModuleSpec("comparator_core", REFERENCE_BLOCKS / "comparator_core.json", (50.0, 100.0)),
    ModuleSpec("ota_5t", REFERENCE_BLOCKS / "ota_5t.json", (250.0, 100.0)),
    ModuleSpec("vref_1v2", REFERENCE_BLOCKS / "vref_1v2.json", (150.0, 350.0)),
)

SKY130_BLOCKS = Path("examples/wrapper/sky130A/blocks")
SKY130_MODULE_SPECS = (
    ModuleSpec("strongarm_sky130", SKY130_BLOCKS / "strongarm_sky130.json", (50.0, 100.0)),
    ModuleSpec("ota_5t_sky130", SKY130_BLOCKS / "ota_5t_sky130.json", (250.0, 100.0)),
    ModuleSpec("vref_bgr_sky130", SKY130_BLOCKS / "vref_bgr_sky130.json", (150.0, 350.0)),
)
MODULE_SPECS_BY_PDK = {"gf180mcuD": MODULE_SPECS, "sky130A": SKY130_MODULE_SPECS}


@dataclass(frozen=True)
class BlockSource:
    """One macro the wrapper needs: its netlist and the macro configuration it is generated with."""

    cell: str
    netlist: Path
    macro_config: dict


#: Where ``--prepare-blocks`` writes macros, below the shared output root (never inside the checkout).
PREPARED_BLOCKS_DIR = Path("wrapper-blocks")
SKY130_BLOCK_SOURCES = (
    BlockSource(
        "strongarm_sky130",
        Path("tests/netlists/sky130/strongarm.spice"),
        {"guardring": "ordinary", "supplies": {"power": "vdd", "ground": "vss"}},
    ),
    BlockSource(
        "ota_5t_sky130",
        Path("tests/netlists/sky130/ota_5t.spice"),
        {"guardring": "ordinary", "supplies": {"power": "VDD", "ground": "VSS"}},
    ),
    BlockSource(
        "vref_bgr_sky130",
        Path("tests/netlists/sky130/vref_bgr_sky130.spice"),
        {"guardring": "ordinary", "supplies": {"power": "VDD", "ground": "VSS"}},
    ),
)
BLOCK_SOURCES_BY_PDK = {"sky130A": SKY130_BLOCK_SOURCES}


def repository_root() -> Path:
    """Return the worktree root without embedding a machine-specific path."""

    return Path(__file__).resolve().parents[1]


def _expand_config_path(value: str, root: Path) -> Path:
    """Expand config variables, including the repo-local ``UPRJ_ROOT``."""

    variables = {
        "UPRJ_ROOT": str(root),
        "PDK_ROOT": os.environ.get("PDK_ROOT", ""),
        "PDK": os.environ.get("PDK", "gf180mcuD"),
    }
    if "$MG_OUT" in value:
        # The shared output root (MG_OUT or ~/mg), where --prepare-blocks writes generated macros.
        sys.path.insert(0, _repo_src())
        from mg.output_paths import output_root

        variables["MG_OUT"] = str(output_root())
    expanded = value
    for key, replacement in variables.items():
        expanded = expanded.replace(f"${key}", replacement)
    return Path(os.path.expandvars(expanded)).expanduser()


def _load_config(config_path: Path) -> dict[str, Any]:
    try:
        with config_path.open(encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Layout config not found: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in layout config {config_path}: {exc}") from exc

    layout_file = config.get("LAYOUT_FILE")
    top_layout = config.get("TOP_LAYOUT")
    if not isinstance(layout_file, str) or not layout_file:
        raise ValueError(f"{config_path} does not define a usable LAYOUT_FILE")
    if not isinstance(top_layout, str) or not top_layout:
        raise ValueError(f"{config_path} does not define TOP_LAYOUT")
    return config


def _resolve_top_layout(config: dict[str, Any]) -> str:
    """Resolve the Chipathon ``$TOP_SOURCE`` alias to a GDS cell name."""

    top_layout = str(config["TOP_LAYOUT"])
    top_source = config.get("TOP_SOURCE")
    if "$TOP_SOURCE" in top_layout:
        if not isinstance(top_source, str) or not top_source:
            raise ValueError("TOP_LAYOUT references $TOP_SOURCE but TOP_SOURCE is missing")
        top_layout = top_layout.replace("$TOP_SOURCE", top_source)
    return top_layout


def _fallback_gds_candidates(config: dict[str, Any], root: Path) -> list[Path]:
    """Find preserved GDS alternatives when a historical config path is stale."""

    result_root = root / "experiments" / "results"
    top = _resolve_top_layout(config)
    candidates = [result_root / top / f"{top}.gds"]
    if result_root.is_dir():
        candidates.extend(sorted(result_root.glob(f"*/{top}.gds")))

    # Prefer the original/generated result over a DesignContext regression
    # result when both exist.  This keeps a stale historical config tied to
    # the closest matching experiment while still making the choice visible.
    return sorted(
        dict.fromkeys(candidates),
        key=lambda path: ("designcontext" in path.parent.name.lower(), str(path)),
    )


def resolve_gds(config_path: Path, root: Path, *, allow_fallback: bool = True) -> tuple[Path, dict[str, Any]]:
    """Resolve GDS from a wrapper or historical LVS config.

    ``allow_fallback=False`` (used for generated blocks) never substitutes a same-named preserved result
    for a missing configured GDS.
    """

    config = _load_config(config_path)
    configured = _expand_config_path(config["LAYOUT_FILE"], root)
    if configured.is_file():
        return configured.resolve(), {
            "configured_layout": str(configured),
            "resolved_layout": str(configured.resolve()),
            "fallback_used": False,
        }

    if not allow_fallback:
        raise FileNotFoundError(
            f"Generated block GDS not found: {configured}. Generate it with "
            f"`scripts/integrate_modules.py --prepare-blocks --pdk <pdk>`."
        )
    for candidate in _fallback_gds_candidates(config, root):
        if candidate.is_file():
            return candidate.resolve(), {
                "configured_layout": str(configured),
                "resolved_layout": str(candidate.resolve()),
                "fallback_used": True,
                "fallback_reason": "configured LAYOUT_FILE does not exist",
            }

    raise FileNotFoundError(
        f"No GDS found for {config_path}. Configured path: {configured}. "
        f"Checked fallbacks: {_fallback_gds_candidates(config, root)}"
    )


def _top_cell(lib: Any, requested_name: str, gds_path: Path) -> Any:
    """Return the configured top cell, rejecting ambiguous imports."""

    matches = [cell for cell in lib.cells if cell.name == requested_name]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        names = [cell.name for cell in lib.cells]
        raise ValueError(f"TOP_LAYOUT={requested_name!r} is absent from {gds_path}; cells={names}")
    raise ValueError(f"Duplicate top-cell name {requested_name!r} in {gds_path}")


def _bbox_size(cell: Any) -> tuple[float, float]:
    bbox = cell.bounding_box()
    if bbox is None:
        raise ValueError(f"Imported cell {cell.name!r} has no geometry")
    return (bbox[1][0] - bbox[0][0], bbox[1][1] - bbox[0][1])


def _place_at_lower_left(cell: Any, lower_left: tuple[float, float]) -> tuple[float, float]:
    bbox = cell.bounding_box()
    if bbox is None:
        raise ValueError(f"Imported cell {cell.name!r} has no geometry")
    return (lower_left[0] - bbox[0][0], lower_left[1] - bbox[0][1])


def _pdk_pin_layers(pdk: str = DEFAULT_PDK) -> tuple[tuple[int, int], tuple[int, int]]:
    """Resolve the top-metal and pin-label layers of ``pdk`` from its profile's gLayout PDK.

    GF180: glayer met5 / met5_label (Metal5). sky130A: glayer met5 is physical met4, the metal the macro
    supply pins use (gLayout cannot draw physical met5).
    """

    try:
        import glayout

        sys.path.insert(0, _repo_src())
        from mg import pdk_profile

        glayout_pdk = getattr(glayout, pdk_profile.by_name(pdk).glayout_pdk)
        return glayout_pdk.get_glayer("met5"), glayout_pdk.get_glayer("met5_label")
    except Exception as exc:  # pragma: no cover - depends on external PDK env
        raise RuntimeError(
            f"The {pdk} gLayout PDK is required to create wrapper pins. "
            "Run this in the GLdev/IIC-OSIC-TOOLS environment or the project .venv."
        ) from exc


def _add_boundary_pins(
    wrapper: Any,
    top_pins: Iterable[str],
    right_pins: Iterable[str],
    pin_layer: tuple[int, int],
    label_layer: tuple[int, int],
    pin_width: float = 2.0,
    edge_depth: float = 10.0,
) -> list[dict[str, Any]]:
    """Add physical metal-5 edge stubs and labels for the requested slots."""

    import gdstk

    top = tuple(top_pins)
    right = tuple(right_pins)
    if len(top) != 5:
        raise ValueError(f"Expected exactly 5 top pins, got {len(top)}")
    if len(right) != 11:
        raise ValueError(f"Expected exactly 11 right pins, got {len(right)}")
    if len(set(top + right)) != len(top) + len(right):
        raise ValueError("Boundary pin names must be unique")

    allocations: list[dict[str, Any]] = []
    top_pitch = WRAPPER_WIDTH_UM / (len(top) + 1)
    for index, name in enumerate(top, start=1):
        x = top_pitch * index
        wrapper.add(
            gdstk.rectangle(
                (x - pin_width / 2, WRAPPER_HEIGHT_UM - edge_depth),
                (x + pin_width / 2, WRAPPER_HEIGHT_UM),
                layer=pin_layer[0],
                datatype=pin_layer[1],
            )
        )
        wrapper.add(gdstk.Label(name, (x, WRAPPER_HEIGHT_UM), layer=label_layer[0], texttype=label_layer[1]))
        allocations.append({"name": name, "side": "top", "position_um": [x, WRAPPER_HEIGHT_UM]})

    right_pitch = WRAPPER_HEIGHT_UM / (len(right) + 1)
    for index, name in enumerate(right, start=1):
        y = right_pitch * index
        wrapper.add(
            gdstk.rectangle(
                (WRAPPER_WIDTH_UM - edge_depth, y - pin_width / 2),
                (WRAPPER_WIDTH_UM, y + pin_width / 2),
                layer=pin_layer[0],
                datatype=pin_layer[1],
            )
        )
        wrapper.add(gdstk.Label(name, (WRAPPER_WIDTH_UM, y), layer=label_layer[0], texttype=label_layer[1]))
        allocations.append({"name": name, "side": "right", "position_um": [WRAPPER_WIDTH_UM, y]})
    return allocations


def build_wrapper(
    output_gds: Path,
    output_manifest: Path | None = None,
    *,
    root: Path | None = None,
    top_pins: Iterable[str] = DEFAULT_TOP_PINS,
    right_pins: Iterable[str] = DEFAULT_RIGHT_PINS,
    pdk: str = DEFAULT_PDK,
) -> dict[str, Any]:
    """Build and write the integrated wrapper for ``pdk``; return its manifest."""

    if pdk not in MODULE_SPECS_BY_PDK:
        raise ValueError(f"unsupported PDK {pdk!r}; supported: {sorted(MODULE_SPECS_BY_PDK)}")

    try:
        import gdstk
    except ImportError as exc:  # pragma: no cover - external EDA dependency
        raise RuntimeError("gdstk is required to assemble GDS files") from exc

    root = (root or repository_root()).resolve()
    output_gds = output_gds.resolve()
    output_gds.parent.mkdir(parents=True, exist_ok=True)
    if output_manifest is None:
        output_manifest = output_gds.with_name("integration_manifest.json")
    output_manifest = output_manifest.resolve()
    output_manifest.parent.mkdir(parents=True, exist_ok=True)

    pin_layer, label_layer = _pdk_pin_layers(pdk)
    library = gdstk.Library(name="mg_analog_integration", unit=1e-6, precision=5e-9)
    wrapper = gdstk.Cell("mg_analog_wrapper")
    library.add(wrapper)

    # Layer 0 is used only for a non-manufacturing outline annotation.  The
    # actual wrapper pin stubs below are resolved GF180 met5 geometry.
    wrapper.add(gdstk.rectangle((0, 0), (WRAPPER_WIDTH_UM, WRAPPER_HEIGHT_UM), layer=0, datatype=0))

    modules: list[dict[str, Any]] = []
    imported_names: set[str] = set()
    for spec in MODULE_SPECS_BY_PDK[pdk]:
        config_path = (root / spec.config).resolve()
        config = _load_config(config_path)
        gds_path, resolution = resolve_gds(config_path, root, allow_fallback=pdk == DEFAULT_PDK)
        source_lib = gdstk.read_gds(str(gds_path))
        source_top = _top_cell(source_lib, _resolve_top_layout(config), gds_path)
        source_cells = list(source_lib.cells)
        duplicate_names = imported_names.intersection(cell.name for cell in source_cells)
        if duplicate_names:
            raise ValueError(f"Cell-name collision while importing {gds_path}: {sorted(duplicate_names)}")
        library.add(*source_cells)
        imported_names.update(cell.name for cell in source_cells)

        origin = _place_at_lower_left(source_top, spec.lower_left)
        wrapper.add(gdstk.Reference(source_top, origin=origin))
        size = _bbox_size(source_top)
        max_x = spec.lower_left[0] + size[0]
        max_y = spec.lower_left[1] + size[1]
        if (
            spec.lower_left[0] < 0
            or spec.lower_left[1] < 0
            or max_x > WRAPPER_WIDTH_UM
            or max_y > WRAPPER_HEIGHT_UM
        ):
            raise ValueError(
                f"{spec.name} does not fit in the requested wrapper: bbox={(spec.lower_left, (max_x, max_y))}"
            )
        entry = {
            "name": spec.name,
            "config": str(config_path),
            "configured_layout": resolution["configured_layout"],
            "resolved_layout": resolution["resolved_layout"],
            "fallback_used": resolution["fallback_used"],
            "top_cell": source_top.name,
            "lower_left_um": list(spec.lower_left),
            "size_um": list(size),
            "reference_origin_um": list(origin),
        }
        if "PROVENANCE" in config:
            # Only configs that declare provenance (the generated sky130A macros) add these keys, so the
            # historical GF180 manifest is unchanged.
            entry["provenance"] = config["PROVENANCE"]
            entry["layout_sha256"] = hashlib.sha256(gds_path.read_bytes()).hexdigest()
        modules.append(entry)

    allocations = _add_boundary_pins(wrapper, top_pins, right_pins, pin_layer, label_layer)
    library.write_gds(str(output_gds))

    # Re-open the output so the manifest records what was actually emitted.
    written = gdstk.read_gds(str(output_gds))
    written_wrapper = _top_cell(written, wrapper.name, output_gds)
    bbox = written_wrapper.bounding_box()
    if bbox is None:
        raise ValueError("Generated wrapper has no geometry")
    emitted_size = [bbox[1][0] - bbox[0][0], bbox[1][1] - bbox[0][1]]
    if emitted_size != [WRAPPER_WIDTH_UM, WRAPPER_HEIGHT_UM]:
        raise ValueError(f"Generated wrapper size is {emitted_size}, expected [500.0, 1000.0]")

    manifest: dict[str, Any] = {
        "wrapper_cell": wrapper.name,
        "wrapper_size_um": {"width": WRAPPER_WIDTH_UM, "height": WRAPPER_HEIGHT_UM},
        "gds_path": str(output_gds),
        "manifest_path": str(output_manifest),
        "pdk": pdk,
        "pin_layers": {"metal": list(pin_layer), "label": list(label_layer)},
        "pin_allocations": allocations,
        "modules": modules,
        "electrical_routing": "NOT RUN",
        "lvs_status": "NOT RUN",
        "notes": [
            "Historical standalone layouts are assembly inputs, not validated analog IP."
            if pdk == DEFAULT_PDK
            else "Child macros are freshly generated sky130A layouts (see each module's provenance); the "
            "wrapper itself is an assembly container and is not signed off by this script.",
            "Existing child GDS cells and labels were imported unchanged.",
            "The layer-0 rectangle is a wrapper-size annotation, not signoff geometry.",
            "Child-to-wrapper interconnect routing is not generated by this assembly script.",
        ],
    }
    output_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def prepare_blocks(pdk: str, *, root: Path | None = None) -> dict[str, Any]:
    """(Re)generate the macros the ``pdk`` wrapper places, into the shared output root.

    Each block is generated with ``spice_to_gds_with_checks(netlist, pdk=..., macro_config=...)`` and accepted
    only when ``all_pass`` (DRC, KLayout sign-off, LVS, internal connectivity) is true and the macro bundle
    status is PASS. Returns a record, also written to ``<output root>/wrapper-blocks/<pdk>/prepare_blocks.json``;
    its ``status`` is PASS only when every block was accepted and landed where its block config points.
    """

    sources = BLOCK_SOURCES_BY_PDK.get(pdk)
    if not sources:
        raise ValueError(
            f"--prepare-blocks has no block sources for {pdk!r}; available: {sorted(BLOCK_SOURCES_BY_PDK)}"
        )
    root = (root or repository_root()).resolve()
    sys.path.insert(0, _repo_src())
    from mg.output_paths import output_root
    from mg.pipeline import spice_to_gds_with_checks

    destination = output_root() / PREPARED_BLOCKS_DIR / pdk
    destination.mkdir(parents=True, exist_ok=True)
    specs = {spec.name: spec for spec in MODULE_SPECS_BY_PDK[pdk]}
    blocks: list[dict[str, Any]] = []
    for source in sources:
        netlist = (root / source.netlist).resolve()
        outdir = destination / source.cell
        record: dict[str, Any] = {
            "cell": source.cell,
            "source_netlist": str(source.netlist),
            "source_netlist_sha256": hashlib.sha256(netlist.read_bytes()).hexdigest(),
            "macro_config": source.macro_config,
            "outdir": str(outdir),
            "status": "FAIL",
        }
        blocks.append(record)
        try:
            result = spice_to_gds_with_checks(
                netlist.read_text(encoding="utf-8"),
                pdk=pdk,
                macro_config=source.macro_config,
                outdir=str(outdir),
                verbosity=0,
            )
        except Exception as exc:
            record["reason"] = f"{type(exc).__name__}: {exc}"
            continue
        macro = result.get("macro") or {}
        gds = Path(result["gds_path"]).resolve()
        block_config = root / specs[source.cell].config
        expected = (
            _expand_config_path(_load_config(block_config)["LAYOUT_FILE"], root).resolve()
            if block_config.is_file()
            else None
        )
        record.update(
            all_pass=bool(result.get("all_pass")),
            macro_status=macro.get("status"),
            gds_path=str(gds),
            gds_sha256=hashlib.sha256(gds.read_bytes()).hexdigest(),
            drc_signoff=(result.get("drc_signoff") or {}).get("verdict"),
            lvs_match=bool((result.get("lvs") or {}).get("match")),
            views=str(result.get("views") or ""),
        )
        if expected is not None and expected != gds:
            record["reason"] = f"generated GDS {gds} is not where the block config points ({expected})"
        elif record["all_pass"] and record["macro_status"] == "PASS":
            record["status"] = "PASS"
        else:
            record["reason"] = f"all_pass={record['all_pass']} macro_status={record['macro_status']}"
    summary = {
        "pdk": pdk,
        "status": "PASS" if all(block["status"] == "PASS" for block in blocks) else "FAIL",
        "blocks": blocks,
    }
    (destination / "prepare_blocks.json").write_text(
        json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8"
    )
    return summary


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--librelane",
        action="store_true",
        help="collect generated modules into a LibreLane macro "
        "integration (Verilog, config.json, info.yaml, "
        "lvs_config.json) instead of building a GDS wrapper",
    )
    parser.add_argument(
        "--pdk",
        choices=SUPPORTED_PDKS,
        default=DEFAULT_PDK,
        help="PDK of the wrapper blocks / integrated macros (default: gf180mcuD)",
    )
    parser.add_argument(
        "--prepare-blocks",
        action="store_true",
        help="generate the macros the --pdk wrapper places (sky130A) into the output root "
        "and exit; each must pass its sign-off legs and macro validation",
    )
    parser.add_argument(
        "--supply-map",
        default=None,
        metavar="JSON_OR_FILE",
        help="--librelane: explicit macro supplies, {instance: {macro supply pin: top net}}; "
        "required for macros with an mg.views/2 manifest (inline JSON or a .json file)",
    )
    parser.add_argument("--top", default="mg_top", help="top-level module name")
    parser.add_argument("--search", action="append", help="directory to search for *.views.json (repeatable)")
    parser.add_argument("--outdir", help="where to write the integration files")
    parser.add_argument(
        "--run", action="store_true", help="invoke LibreLane after generating the configuration"
    )
    parser.add_argument("--title", default="AI-generated analog blocks")
    parser.add_argument("--team", default="D08 Microelectronic Block Generator")
    parser.add_argument("--description", default="")
    parser.add_argument("--discord", default="")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output GDS path (default: a unique integration run under output_root)",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional manifest path (default: beside the output GDS)",
    )
    parser.add_argument(
        "--top-pins",
        nargs=5,
        metavar="PIN",
        default=DEFAULT_TOP_PINS,
        help="Exactly five top allocation names",
    )
    parser.add_argument(
        "--right-pins",
        nargs=11,
        metavar="PIN",
        default=DEFAULT_RIGHT_PINS,
        help="Exactly eleven right allocation names",
    )
    return parser.parse_args(argv)


def _repo_src() -> str:
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(8):
        cand = os.path.join(d, "src")
        if os.path.isdir(os.path.join(cand, "mg")):
            return cand
        d = os.path.dirname(d)
    raise RuntimeError("could not locate src/mg")


def _load_supply_map(value):
    """Inline JSON object or a JSON file path (no parent traversal, no secret files); None when unset."""
    if value is None:
        return None
    text = value.strip()
    if not text.startswith("{"):
        path = Path(value)
        if (
            path.is_absolute()
            or ".." in path.parts
            or path.name.lower().startswith(".env")
            or path.suffix != ".json"
        ):
            raise ValueError(
                f"--supply-map file must be a repository-relative .json path "
                f"(no absolute path, no parent traversal): {value}"
            )
        text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("--supply-map must be an object of {instance: {pin: net}} objects")
    return data


def _librelane_mode(args) -> int:
    """Collect generated modules into a LibreLane macro integration."""
    import sys as _sys

    _sys.path.insert(0, _repo_src())
    from mg.integrate import integrate
    from mg.output_paths import output_root, new_run_directory

    root = str(repository_root())
    roots = args.search or [os.path.join(root, "experiments", "results"), str(output_root())]
    outdir = args.outdir if args.outdir is not None else str(new_run_directory("integration", args.top))
    res = integrate(
        args.top,
        roots,
        outdir,
        title=args.title,
        team=args.team,
        description=args.description,
        discord=args.discord,
        pdk=args.pdk,
        repo_root=root,
        run=args.run,
        supply_map=_load_supply_map(args.supply_map),
    )
    if not res.get("modules"):
        print(f"[INTEGRATE] {res.get('reason')}")
        return 1
    print(f"\n[INTEGRATE] wrote {outdir}/")
    for key in ("top_verilog", "config", "info_yaml", "macros"):
        if res.get(key):
            print(f"    {os.path.basename(res[key])}")
    for c in res.get("lvs_configs", []):
        print(f"    {os.path.basename(c)}")
    ll = res.get("librelane", {})
    print(
        f"[INTEGRATE] LibreLane: {ll.get('status')}" + (f" — {ll.get('reason')}" if ll.get("reason") else "")
    )
    if ll.get("qualification"):
        print(f"[INTEGRATE] qualification: {ll['qualification']}")
    if ll.get("status") == "NOT AVAILABLE":
        return 3
    return 0 if ll.get("status") in ("PASS", "NOT RUN") else 1


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if getattr(args, "prepare_blocks", False):
        try:
            summary = prepare_blocks(args.pdk)
        except (FileNotFoundError, ImportError, RuntimeError, ValueError) as exc:
            print(f"prepare-blocks failed: {exc}", file=sys.stderr)
            return 1
        for block in summary["blocks"]:
            print(
                f"{block['cell']:20s} {block['status']}  all_pass={block.get('all_pass')} "
                f"macro={block.get('macro_status')}  {block.get('gds_path', block.get('reason', ''))}"
            )
        print(f"prepare-blocks {args.pdk}: {summary['status']}")
        return 0 if summary["status"] == "PASS" else 1
    if getattr(args, "librelane", False):
        return _librelane_mode(args)
    if args.output is None:
        sys.path.insert(0, _repo_src())
        from mg.output_paths import new_run_directory

        args.output = new_run_directory("integration", "wrapper") / "mg_analog_wrapper.gds"
    try:
        manifest = build_wrapper(
            args.output,
            args.manifest,
            top_pins=args.top_pins,
            right_pins=args.right_pins,
            pdk=args.pdk,
        )
    except (FileNotFoundError, ImportError, RuntimeError, ValueError) as exc:
        print(f"integration failed: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote wrapper GDS: {manifest['gds_path']}")
    print(f"Wrote manifest:    {manifest['manifest_path']}")
    print("Imported modules:  " + ", ".join(module["name"] for module in manifest["modules"]))
    print("Boundary pins:     5 top + 11 right")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
