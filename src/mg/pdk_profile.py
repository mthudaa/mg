"""Declarative PDK profiles: one JSON file per supported process variant.

Everything the flow needs to know about a process *beyond* what gLayout
already models (layers, design rules, via stacks) lives in
``src/mg/pdks/<name>.json``: the supply, the device catalogue with the
terminal order and the sizes the layout engine accepts, which ngspice model
sections a device kind needs per corner, and which DRC/LVS decks sign off.

The profiles are data on purpose. An agent can read one with
``mg pdk info`` and know exactly what is legal before it writes a netlist,
and adding a variant is a new JSON file rather than a hunt for hard-coded
``gf180`` strings. This module is pure Python — it never imports gLayout —
so the agent tools that use it start instantly.

    from mg import pdk_profile
    p = pdk_profile.resolve("gf180")         # -> gf180mcuD (the default)
    p.device("pnp_10p00x10p00").terminals    # ['c', 'b', 'e']
    p.lib_sections({"mos", "bjt"}, "ss")     # ['ss', 'bjt_ss']
    with p.env():                            # PDK, PDKPATH, ... for the tools
        ...
"""

from __future__ import annotations

from mg.compat import ihp_revision
import contextlib
import json
import os
import re
import hashlib
import threading
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional

_PROFILE_DIR = Path(__file__).resolve().parent / "pdks"
_PDK_ENV_LOCK = threading.RLock()

#: Device kinds the flow distinguishes. ``sim`` kinds select model sections.
KINDS = ("nmos", "pmos", "res", "cap", "bjt")


class ProfileError(ValueError):
    """An unknown PDK, or a request the profile cannot satisfy."""


class IHPSelectionError(ProfileError):
    """Do not fall back to the default technology for an IHP circuit."""


class AmbiguousIHP(IHPSelectionError):
    """A shared SG13 model does not select a physical metal stack."""


@dataclass(frozen=True)
class DeviceSpec:
    model: str
    kind: str
    terminals: tuple
    layout: bool
    sim: str
    w_min_um: Optional[float] = None
    w_max_um: Optional[float] = None
    l_min_um: Optional[float] = None
    l_max_um: Optional[float] = None
    body_net: Optional[str] = None
    substrate_terminals: tuple = ()
    fixed_cell: Optional[str] = None
    sheet_ohm_sq: Optional[float] = None
    params: tuple = ()
    note: str = ""

    def as_dict(self) -> dict:
        d = {
            "model": self.model,
            "kind": self.kind,
            "terminals": list(self.terminals),
            "layout": self.layout,
            "sim": self.sim,
        }
        for k in (
            "w_min_um",
            "w_max_um",
            "l_min_um",
            "l_max_um",
            "body_net",
            "fixed_cell",
            "sheet_ohm_sq",
            "note",
        ):
            v = getattr(self, k)
            if v not in (None, ""):
                d[k] = v
        if self.substrate_terminals:
            d["substrate_terminals"] = list(self.substrate_terminals)
        if self.params:
            d["params"] = list(self.params)
        return d


@dataclass
class PDKProfile:
    name: str
    family: str
    data: dict = field(repr=False)

    # ── identity / process ────────────────────────────────────────────
    @property
    def aliases(self) -> List[str]:
        return list(self.data.get("aliases", []))

    @property
    def description(self) -> str:
        return self.data.get("description", "")

    @property
    def supply_v(self) -> float:
        return float(self.data["supply"]["nominal_v"])

    @property
    def supply_range(self) -> tuple:
        s = self.data["supply"]
        return float(s["min_v"]), float(s["max_v"])

    @property
    def glayout_pdk(self) -> Optional[str]:
        """Attribute name of the mapped PDK in ``glayout`` (``gf180``/``sky130``)."""
        return self.data["glayout_pdk"]

    @property
    def manufacturing_grid_um(self) -> float:
        """Layout manufacturing grid in microns (0.005 when a profile omits it)."""
        return float(self.data.get("manufacturing_grid_um") or 0.005)

    @property
    def std_cell_library(self) -> str:
        return self.data.get("std_cell_library", "")

    @property
    def foundry_cell_prefixes(self) -> tuple:
        """Name prefixes of the PDK's own library cells (standard cell, I/O).

        A cell with one of these prefixes is foundry content, not a designer
        cell. Read from the profile (``foundry_cell_prefixes``); the standard
        cell library name is always included.
        """
        out = list(self.data.get("foundry_cell_prefixes", []))
        if self.std_cell_library:
            out.append(self.std_cell_library)
        return tuple(dict.fromkeys(p for p in out if p))

    @property
    def conventions(self) -> dict:
        return self.data.get("conventions", {})

    @property
    def tested_ceiling(self) -> dict:
        return self.data.get("tested_ceiling", {})

    @property
    def layout_quality(self) -> dict:
        """Layout-quality thresholds and layer sets (mg.layout_quality); ``{}``
        when the profile has none, so callers fall back to code defaults."""
        return {k: v for k, v in self.data.get("layout_quality", {}).items() if not k.startswith("_")}

    # ── devices ───────────────────────────────────────────────────────
    @property
    def devices(self) -> Dict[str, DeviceSpec]:
        out = {}
        for model, d in self.data.get("devices", {}).items():
            out[model] = DeviceSpec(
                model=model,
                kind=d["kind"],
                terminals=tuple(d["terminals"]),
                layout=bool(d.get("layout", False)),
                sim=d.get("sim", d["kind"]),
                w_min_um=d.get("w_min_um"),
                w_max_um=d.get("w_max_um"),
                l_min_um=d.get("l_min_um"),
                l_max_um=d.get("l_max_um"),
                body_net=d.get("body_net"),
                substrate_terminals=tuple(d.get("substrate_terminals", ())),
                fixed_cell=d.get("fixed_cell"),
                sheet_ohm_sq=d.get("sheet_ohm_sq"),
                params=tuple(d.get("params", ())),
                note=d.get("note", ""),
            )
        return out

    def device(self, model: str) -> Optional[DeviceSpec]:
        if not model:
            return None
        devs = self.devices
        if model in devs:
            return devs[model]
        low = model.lower()
        for name, spec in devs.items():
            if name.lower() == low:
                return spec
        return None

    @property
    def model_aliases(self) -> Dict[str, dict]:
        """Extraction-form model names mapped to the catalogue device they wrap.

        ``{"nfet_05v0": {"device": "nfet_06v0", "form": "extracted",
        "sim": "subckt"}}``: names a PEX netlist carries that the PDK
        simulation library defines as ``.subckt`` wrappers. Never layout devices.
        """
        return dict(self.data.get("model_aliases", {}))

    def model_alias(self, model: str) -> Optional[dict]:
        """Alias entry for ``model`` when it is not a catalogue device itself.

        The entry is a copy with its target resolved, or ``None`` when the name
        is a catalogue device, unknown, or aliases a device the catalogue lacks.
        """
        if not model or self.device(model) is not None:
            return None
        low = model.lower()
        for name, entry in self.model_aliases.items():
            if name.lower() == low and self.device(entry.get("device", "")) is not None:
                return {**entry, "model": name}
        return None

    def kind_of(self, model: str) -> Optional[str]:
        spec = self.device(model)
        return spec.kind if spec else None

    def models(self, kind: Optional[str] = None, layout_only: bool = False) -> List[str]:
        return [
            m
            for m, s in self.devices.items()
            if (kind is None or s.kind == kind) and (s.layout or not layout_only)
        ]

    # ── filesystem ────────────────────────────────────────────────────
    @property
    def is_ihp(self) -> bool:
        return self.name in ("ihp-sg13g2", "ihp-sg13cmos5l")

    @property
    def install_hint(self):
        if self.is_ihp:
            return "Run .venv/bin/python scripts/install_ihp.py with openvaf-r on PATH or set PDK_ROOT"
        return f"./install.sh --stage pdk, or set PDK_ROOT to a directory containing {self.name}/"

    def path(self, root: Optional[os.PathLike] = None) -> Path:
        """Installed location of this variant.

        ``PDKPATH`` wins when it names this variant, then ``<root>/<name>``
        with ``root`` defaulting to ``PDK_ROOT`` / the config default.
        """
        env_path = os.environ.get("PDKPATH")
        if root is None and env_path and Path(env_path).name == self.name:
            return Path(env_path).expanduser()
        if root is None:
            from mg import config

            root = os.environ.get("PDK_ROOT") or config._default_pdk_root()
            if self.is_ihp and not (Path(root).expanduser() / self.name).exists():
                bundled = Path(sys.prefix) / "share/mg/ihp" / self.name
                if bundled.is_dir():
                    return bundled
        return Path(root).expanduser() / self.name

    @property
    def tech_file_rel(self) -> str:
        return f"libs.tech/magic/{self.name}.tech"

    @property
    def extraction_file_rel(self) -> str:
        return f"libs.tech/magic/{self.name}.magicrc"

    @property
    def lvs_file_rel(self) -> str:
        return f"libs.tech/netgen/{self.name}_setup.tcl"

    @property
    def foundry_file_rels(self) -> tuple[str, ...]:
        """Foundry sign-off inputs MG may actually select for this variant."""
        configured = self.verification.get("klayout_deck")
        if not configured:
            return ()
        # Current GF180 installs use either a monolithic deck or the split
        # foundry runner. Keep both candidates explicit; provenance records
        # whichever exists and validation requires one complete choice.
        return (configured, "libs.tech/klayout/drc/run_drc.py", "libs.tech/klayout/drc/rule_decks/main.drc")

    @property
    def required_files(self) -> tuple[str, ...]:
        files = [self.tech_file_rel, self.extraction_file_rel, self.lvs_file_rel, self.model_file_rel]
        if self.design_file_rel:
            files.append(self.design_file_rel)
        if self.is_ihp:
            files.extend(
                "libs.tech/ngspice/models/" + d["file"] for d in self.data["ngspice"]["sections"].values()
            )
            files.extend("libs.tech/ngspice/osdi/" + m + ".osdi" for m in self.data["ngspice"]["osdi"])
            files += [self.verification["klayout_deck"]]
        return tuple(dict.fromkeys(files))

    def resolve_overlay(self, path: os.PathLike) -> tuple[Path, dict]:
        """Resolve an explicit overlay to the variant directory and say how.

        Accepted: a directory named like the variant (``form="variant_dir"``), or a
        root that contains exactly that variant directory (``<root>/<variant>``,
        ``form="root_contains_variant"``): the root must not itself be a PDK tree
        and must not hold any other PDK tree, so the variant is never a guess.
        Anything else is refused. The tools resolve the variant from the
        directory basename (PDKPATH, analysis.py, path()), so a differently
        named directory would silently fall back to the installed tree.
        """
        given = str(path)
        resolved = Path(path).expanduser().resolve()
        if resolved.name == self.name:
            return resolved, {
                "requested_as_given": given,
                "requested": str(resolved),
                "used": str(resolved),
                "form": "variant_dir",
            }
        child = resolved / self.name
        expected = (
            f"expected layout: a directory named {self.name!r}, or a root "
            f"directory holding exactly {self.name!r} "
            f"(<root>/{self.name}/libs.tech/...)"
        )
        if child.is_dir() and not (resolved / "libs.tech").exists():
            others = sorted(
                p.name
                for p in resolved.iterdir()
                if p.is_dir() and p.name != self.name and (p / "libs.tech").is_dir()
            )
            if child.resolve().name != self.name:
                # a symlink <root>/<variant> -> <other> would bypass the basename
                # rule that selects the variant
                raise ProfileError(
                    f"PDK overlay {child} resolves to {child.resolve()}, "
                    f"which is not named {self.name!r}; {expected}"
                )
            if not others:
                return child.resolve(), {
                    "requested_as_given": given,
                    "requested": str(resolved),
                    "used": str(child.resolve()),
                    "form": "root_contains_variant",
                }
            raise ProfileError(
                f"PDK overlay root {resolved} holds {self.name!r} and other "
                f"PDK trees ({', '.join(others)}), so the variant is not "
                f"unambiguous; pass {child} directly. {expected}"
            )
        raise ProfileError(
            f"PDK overlay {resolved} must be named {self.name!r} (the "
            f"directory name selects the variant) or contain {self.name!r}; "
            f"{expected}"
        )

    def validate_path(self, path: Optional[os.PathLike] = None) -> Path:
        """Validate a complete, identity-bound PDK tree and return its root.

        An explicit path is exact. It is never interpreted as a search root
        and cannot fall back to an installed PDK.
        """
        if path is None:
            root = self.path().resolve()
        else:
            raw = Path(path).expanduser()
            if not raw.exists():
                raise ProfileError(f"PDK overlay {raw} does not exist")
            if not raw.is_dir():
                raise ProfileError(f"PDK overlay {raw} is not a directory")
            root, _ = self.resolve_overlay(raw)
        # The variant-specific tech filename is the identity marker. A
        # directory holding only another variant's technology is an attempt
        # to change the sign-off variant, not an overlay of this one.
        if not (root / self.tech_file_rel).is_file():
            magic = root / "libs.tech" / "magic"
            others = (
                sorted(p.stem for p in magic.glob("*.tech") if p.stem != self.name) if magic.is_dir() else []
            )
            if others:
                raise ProfileError(
                    f"an overlay cannot change the sign-off variant: {root} "
                    f"contains {', '.join(others)} technology but "
                    f"{self.name} was requested"
                )
        missing = [rel for rel in self.required_files if not (root / rel).is_file()]
        if missing:
            raise ProfileError(f"PDK {self.name} at {root} is incomplete; missing: " + ", ".join(missing))
        if not (root / self.tech_file_rel).is_file():
            raise ProfileError(
                f"PDK identity mismatch: expected {self.name} technology at {root / self.tech_file_rel}"
            )
        if self.foundry_file_rels:
            monolithic, runner, main = (root / rel for rel in self.foundry_file_rels)
            has_foundry_deck = monolithic.is_file() or (runner.is_file() and main.is_file())
            if not has_foundry_deck:
                raise ProfileError(
                    f"PDK {self.name} at {root} has no complete foundry DRC input "
                    f"({monolithic} or {runner} with {main})"
                )
        return root

    def provenance(self, path: Optional[os.PathLike] = None) -> dict:
        """Hash the exact technology, extraction, LVS and foundry inputs."""
        root = self.validate_path(path)
        overlay = self.resolve_overlay(path)[1] if path is not None else None

        def entry(rel):
            p = root / rel
            if not p.is_file():
                return None
            digest = hashlib.sha256()
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    digest.update(chunk)
            return {"path": str(p), "sha256": digest.hexdigest()}

        foundry = [entry(rel) for rel in self.foundry_file_rels]
        foundry = [item for item in foundry if item is not None]
        # A foundry deck is many files: the monolithic gf180mcu.drc pulls in
        # helper .rb files and rule_decks/*.rb, the split runner has
        # rule_decks/*.drc. Hash every source file so edits to a child rule are
        # observable too.
        listed = {item["path"] for item in foundry}
        monolithic = root / self.foundry_file_rels[0] if self.foundry_file_rels else None
        runner = root / "libs.tech/klayout/drc/run_drc.py"
        extra = []
        if monolithic is not None and monolithic.is_file() and monolithic.suffix == ".drc":
            extra += foundry_deck_files(monolithic)
        if runner.is_file():
            extra += foundry_deck_files(runner)
        for p in extra:
            if str(p) in listed:
                continue
            item = entry(p.relative_to(root).as_posix())
            if item:
                listed.add(item["path"])
                foundry.append(item)
        # The Magic technology is split over include files since open_pdks
        # 2fdf40d5 (cifout/cifin/drc/extract); a hash of the entry file alone
        # would not notice an edit to any rule or device declaration.
        tech_includes = []
        tech = root / self.tech_file_rel
        if tech.is_file():
            from mg.magic_compat import tech_sources

            for name in tech_sources(tech):
                if name != tech.name:
                    item = entry((tech.parent / name).relative_to(root).as_posix())
                    if item:
                        tech_includes.append(item)
        return {
            "pdk": self.name,
            "pdk_path": str(root),
            # Explicit overlay selected by the caller. Comparing with self.path()
            # would be wrong inside env(), where PDKPATH already names the overlay.
            "custom_overlay": path is not None,
            "overlay_resolution": overlay,
            "files": {
                "technology": entry(self.tech_file_rel),
                "technology_includes": tech_includes,
                "extraction": entry(self.extraction_file_rel),
                "lvs": entry(self.lvs_file_rel),
                "foundry": foundry,
                "simulation_models": entry(self.model_file_rel),
                "simulation_design": entry(self.design_file_rel) if self.design_file_rel else None,
            },
        }

    def installed(self, root: Optional[os.PathLike] = None, *, pdk_path=None) -> bool:
        try:
            p = self.validate_path(pdk_path) if pdk_path is not None else self.path(root)
        except (ProfileError, OSError):
            return False
        if self.is_ihp:
            return all((p / f).is_file() for f in self.required_files)
        return (p / self.tech_file_rel).is_file()

    @property
    def model_file_rel(self) -> str:
        return self.data["ngspice"]["model_file"]

    @property
    def design_file_rel(self) -> Optional[str]:
        return self.data["ngspice"].get("design_file")

    def model_file(self, root=None) -> Path:
        return self.path(root) / self.model_file_rel

    def design_file(self, root=None) -> Optional[Path]:
        rel = self.design_file_rel
        return self.path(root) / rel if rel else None

    # ── simulation ────────────────────────────────────────────────────
    @property
    def corners(self) -> List[str]:
        return list(self.data["ngspice"]["corners"])

    @property
    def default_corner(self) -> str:
        return self.data["ngspice"]["default_corner"]

    @property
    def spiceinit(self) -> List[str]:
        return self.simulator_init(self.path())

    def simulator_init(self, pdk_dir) -> List[str]:
        if self.is_ihp:
            base = Path(pdk_dir).absolute() / "libs.tech/ngspice"
            if any(c in str(base) for c in "'\n\r"):
                raise ProfileError("ngspice requires a PDK path without quotes or newlines")
            return [
                f"setcs sourcepath = ( $sourcepath '{base}/models' )",
                *(f"osdi '{base}/osdi/{m}.osdi'" for m in self.data["ngspice"]["osdi"]),
            ]
        return list(self.data["ngspice"].get("spiceinit", []))

    def model_sections(self, kinds, corner):
        """Map simulation groups to independent IHP .lib files, including LV and HV."""
        corner = self.canonical_corner(corner)
        if corner not in self.corners:
            raise ProfileError(f"Unknown {self.name} corner {corner!r}. Choose from {self.corners}")
        wanted = {"mos" if kind in ("nmos", "pmos") else kind for kind in kinds}
        wanted = wanted or {"mos"}
        return [
            (d["file"], d["pattern"].format(corner=corner))
            for key, d in self.data["ngspice"]["sections"].items()
            if key in wanted
        ]

    def canonical_corner(self, corner: Optional[str]) -> str:
        if not corner:
            return self.default_corner
        aliases = self.data["ngspice"].get("corner_aliases", {})
        return aliases.get(corner, corner)

    def lib_sections(self, kinds: Iterable[str], corner: Optional[str] = None) -> List[str]:
        """Model-library sections to load for these device kinds at a corner.

        MOS always comes first, so a MOS-only deck is unchanged by the
        multi-section support. A kind with no section at this corner (gf180
        has no ``bjt_fs``) falls back to the profile's ``fallback_corner``.
        Duplicates are dropped — sky130 loads every kind from one section.
        """
        corner = self.canonical_corner(corner)
        if self.is_ihp:
            return [sec for _, sec in self.model_sections(kinds, corner)]
        secs = self.data["ngspice"]["sections"]
        fallback = self.data["ngspice"].get("fallback_corner", self.default_corner)
        sim_kinds = {"nmos": "mos", "pmos": "mos"}
        wanted = {sim_kinds.get(k, k) for k in kinds} | {"mos"}
        out: List[str] = []
        for kind in ("mos", "bjt", "res", "cap", "diode"):
            if kind not in wanted or kind not in secs:
                continue
            spec = secs[kind]
            c = corner if corner in spec["corners"] else fallback
            name = spec["pattern"].format(corner=c)
            if name not in out:
                out.append(name)
        return out

    # ── verification ──────────────────────────────────────────────────
    @property
    def verification(self) -> dict:
        return self.data.get("verification", {})

    @property
    def drc_engines(self) -> List[str]:
        return list(self.verification.get("drc_engines", ["magic"]))

    @property
    def drc_primary(self) -> str:
        return self.verification.get("drc_primary", self.drc_engines[0])

    @property
    def klayout_variant(self) -> Optional[str]:
        return self.verification.get("klayout_variant")

    @property
    def klayout_mim_m2m3(self) -> Optional[dict]:
        """Deck configuration used for layouts that contain a Metal2/Metal3 MIM."""
        cfg = self.verification.get("klayout_mim_m2m3")
        return dict(cfg) if cfg else None

    def klayout_deck(self, root=None) -> Optional[Path]:
        rel = self.verification.get("klayout_deck")
        return self.path(root) / rel if rel else None

    @property
    def lvs_permute_models(self) -> List[str]:
        return list(self.verification.get("lvs_permute_models", []))

    # ── environment ───────────────────────────────────────────────────
    def env_vars(self, root=None, *, pdk_path=None) -> Dict[str, str]:
        p = self.validate_path(pdk_path) if pdk_path is not None else self.path(root)
        return {
            "PDK_ROOT": str(p.parent),
            "PDK": self.name,
            "PDKPATH": str(p),
            "STD_CELL_LIBRARY": self.std_cell_library,
        }

    @contextlib.contextmanager
    def env(self, root=None, *, pdk_path=None) -> Iterator["PDKProfile"]:
        """Point PDK/PDKPATH/PDK_ROOT/STD_CELL_LIBRARY at this variant.

        ``config.ensure_pdk_env`` only fills variables that are unset, so a
        process that started on gf180mcuD would otherwise verify a sky130
        layout against the gf180 techfile. This *overrides*, and restores
        the previous values on exit.
        """
        # Environment variables are process-wide. Serialize whole tool
        # scopes so concurrent threads cannot observe each other's variant.
        with _PDK_ENV_LOCK:
            new = self.env_vars(root, pdk_path=pdk_path)
            old = {k: os.environ.get(k) for k in new}
            try:
                os.environ.update(new)
                yield self
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    # ── layer map, routing policy, rule tables (additive) ──────────────
    @property
    def layer_map(self) -> Dict[str, dict]:
        """glayer name -> ``{"physical", "gds", "kind", ...}``.

        Empty when the profile does not shift names (GF180: glayer ``met2`` is
        physical Metal2). sky130A shifts them, see ``sky130A.json``.
        """
        return {k: dict(v) for k, v in self.data.get("layer_map", {}).items() if not k.startswith("_")}

    def physical_layer(self, glayer: str) -> str:
        """The PDK's own name for a gLayout layer name (identity if unmapped)."""
        return self.layer_map.get(glayer, {}).get("physical", glayer)

    def glayer_for_physical(self, physical: str) -> Optional[str]:
        """The gLayout name of a physical layer, or ``physical`` itself when
        the profile has no layer map. ``None`` if the map lacks it."""
        lm = self.layer_map
        if not lm:
            return physical
        for g, v in lm.items():
            if v.get("physical") == physical:
                return g
        return None

    def layer_gds(self, glayer: str) -> Optional[tuple]:
        """``(layer, datatype)`` recorded in the layer map, or ``None``."""
        gds = self.layer_map.get(glayer, {}).get("gds")
        return tuple(gds) if gds else None

    # ── macro export ───────────────────────────────────────────────────
    @property
    def macro(self) -> dict:
        """The profile's ``macro`` block (boundary layer, orientations, ring
        modes); ``{}`` when the PDK has no qualified macro export."""
        return dict(self.data.get("macro", {}))

    @property
    def macro_boundary_layer(self) -> Optional[tuple]:
        """``(layer, datatype)`` of the PR boundary drawn over a macro."""
        value = self.macro.get("boundary_layer")
        return tuple(value) if value and len(value) == 2 else None

    @property
    def macro_orientations(self) -> List[str]:
        return list(self.macro.get("orientations", ["N", "S", "FN", "FS"]))

    @property
    def macro_guardring_modes(self) -> List[str]:
        """Ring modes qualified for macros. ``[]`` without a macro block; a
        block that does not restrict them keeps both historical modes."""
        if not self.macro:
            return []
        return list(self.macro.get("guardring_modes", ["ordinary", "dnwell"]))

    def lef_layer(self, glayer: str) -> str:
        """Name of a gLayout metal layer in the PDK's own LEF.

        With a layer map the physical name is used (sky130A: glayer ``met3``
        is LEF ``met2``, glayer ``met1`` is ``li1``). Without one the glayer
        number is the physical metal number (GF180: ``Metal<N>``).
        """
        if self.layer_map:
            physical = self.layer_map.get(glayer, {}).get("physical")
            if not physical or self.layer_map[glayer].get("kind") != "metal":
                raise ValueError(f"{glayer!r} is not a metal layer of {self.name}")
            return physical
        match = re.fullmatch(r"met(\d+)", glayer)
        if not match:
            raise ValueError(f"{glayer!r} is not a metal layer of {self.name}")
        return f"Metal{match.group(1)}"

    def glayer_for_lef(self, lef_layer: str) -> Optional[str]:
        """gLayout metal name of a LEF layer name (inverse of ``lef_layer``), or ``None``."""
        if self.layer_map:
            for glayer, spec in self.layer_map.items():
                if spec.get("kind") == "metal" and spec.get("physical") == lef_layer:
                    return glayer
            return None
        match = re.fullmatch(r"Metal(\d+)", lef_layer)
        return f"met{match.group(1)}" if match else None

    # ── LibreLane macro integration ────────────────────────────────────
    @property
    def integration(self) -> dict:
        """The profile's ``integration`` block: LibreLane library/corner/PDN
        settings, PDN layer names, bridge constants and the inverter-suite
        fixture values. ``{}`` when the PDK has no integration flow. A block
        (or sub-block) with ``"calibrated": false`` holds first estimates."""
        import copy

        return copy.deepcopy(self.data.get("integration", {}))

    def integration_section(self, name: str) -> dict:
        """One sub-block of ``integration``; a missing block is a ProfileError, never a default."""
        section = self.integration.get(name)
        if section is None:
            raise ProfileError(f"PDK {self.name} has no integration.{name} block")
        return section

    @property
    def routing_policy(self) -> dict:
        """Default router layer policy in glayer names; ``{}`` = router defaults."""
        return {
            k: (list(v) if isinstance(v, list) else v)
            for k, v in self.data.get("routing_policy", {}).items()
            if not k.startswith("_")
        }

    @property
    def routing_presets(self) -> Dict[str, dict]:
        """Named router presets (glayer names), e.g. ``tinytapeout``."""
        return {k: dict(v) for k, v in self.data.get("routing_presets", {}).items() if not k.startswith("_")}

    def physical_metal_name(self, glayer: str) -> str:
        """The PDK's own metal name for a gLayout layer name: the layer map
        when it shifts names (sky130A), else ``physical_metal_names`` (GF180
        ``Metal2``), else the glayer itself."""
        mapped = self.layer_map.get(glayer, {}).get("physical")
        return mapped or self.data.get("physical_metal_names", {}).get(glayer, glayer)

    def forbidden_metal5(self) -> Optional[dict]:
        """``{"physical", "label", "gds_layer"}`` of the metal TinyTapeout reserves,
        or ``None`` when the profile has no ``tinytapeout`` preset."""
        entry = self.routing_presets.get("tinytapeout", {}).get("forbidden_layer")
        return dict(entry) if entry else None

    @property
    def layer_rules(self) -> Dict[str, dict]:
        """Per-metal deck rules (glayer name -> width/spacing/area/rule ids)."""
        return {k: dict(v) for k, v in self.data.get("rules", {}).get("metals", {}).items()}

    @property
    def via_rules(self) -> Dict[str, dict]:
        """Per-via-cut deck rules (glayer via name -> cut/enclosure values)."""
        return {k: dict(v) for k, v in self.data.get("rules", {}).get("vias", {}).items()}

    # ── reporting ─────────────────────────────────────────────────────
    def summary(self, section: Optional[str] = None, root=None) -> dict:
        """A compact, JSON-ready description — what ``mg pdk info`` prints."""
        full = {
            "name": self.name,
            "family": self.family,
            "description": self.description,
            "installed": self.installed(root),
            "path": str(self.path(root)),
            "supply": self.data["supply"],
            "units": self.data.get("units", ""),
            "conventions": self.conventions,
            "devices": {m: s.as_dict() for m, s in self.devices.items()},
            "sim": {
                "model_file": self.model_file_rel,
                "corners": self.corners,
                "default_corner": self.default_corner,
                "sections": self.data["ngspice"]["sections"],
            },
            "verification": self.verification,
            "tested_ceiling": self.tested_ceiling,
        }
        if self.is_ihp:
            full["standalone"] = (
                "See device list for MOS and planar generators. Flat routing supports LV/HV MOS, resistors, process-specific capacitors and bipolar devices. For G2 L/V NPN DRC see the optional local Magic CIF seed fix in docs/guides/ihp.md."
            )
            full["layer_map"] = self.layer_map
            full["sim"]["osdi"] = self.data["ngspice"]["osdi"]
            revision = ihp_revision(self.path(root).parent)
            if revision.is_file() and re.fullmatch(r"[0-9a-f]{40}", revision.read_text().strip()):
                full["pdk_revision"] = revision.read_text().strip()
        if section is None:
            return full
        if section not in full:
            raise ProfileError(f"unknown section {section!r}; choose from {sorted(full)}")
        return {"name": self.name, section: full[section]}


# ── foundry KLayout deck files (provenance) ───────────────────────────


def foundry_deck_files(deck: os.PathLike) -> List[Path]:
    """Every source file a GF180 KLayout deck run reads, in a stable order.

    open_pdks 2fdf40d5 ships one monolithic entry point,
    ``klayout/tech/drc/gf180mcu.drc``, that ``require_relative``s helper ``.rb``
    files next to it and ``load``s every ``rule_decks/*.rb``; hashing only the
    entry point would leave the rules themselves out of the provenance. Earlier
    releases ship a split runner (``klayout/drc/run_drc.py`` with
    ``rule_decks/*.drc``): its runner and rule tables are returned instead.
    Test fixtures (``testing/``) and documentation are not part of a run.
    """
    deck = Path(deck)
    base = deck.parent
    files: List[Path] = []
    if deck.suffix == ".py":  # split runner
        files.append(deck)
        files += sorted(p for p in (base / "rule_decks").rglob("*.drc") if p.is_file())
        return files
    files.append(deck)
    if not (base / "rule_decks").is_dir():  # a stand-alone deck file
        return files
    files += sorted(p for p in base.iterdir() if p.is_file() and p.suffix in (".rb", ".drc") and p != deck)
    files += sorted(
        p for p in (base / "rule_decks").rglob("*") if p.is_file() and p.suffix in (".rb", ".drc")
    )
    return files


def foundry_deck_digest(deck: os.PathLike) -> Optional[str]:
    """One sha256 over the relative names and bytes of :func:`foundry_deck_files`."""
    deck = Path(deck)
    if not deck.is_file():
        return None
    base = deck.parent
    files = foundry_deck_files(deck)
    if files == [deck]:  # stand-alone deck: plain file hash
        return hashlib.sha256(deck.read_bytes()).hexdigest()
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(base).as_posix().encode())
        h.update(hashlib.sha256(p.read_bytes()).hexdigest().encode())
    return h.hexdigest()


# ── loading ───────────────────────────────────────────────────────────

_CACHE: Dict[str, PDKProfile] = {}


def check_deck_override(root: Optional[os.PathLike]) -> None:
    """An explicit overlay must sign off with the deck inside it.

    ``MG_KLAYOUT_DECK`` replaces the KLayout deck wherever it is read, so an
    overlay run combined with an outside deck would silently mix trees.
    """
    override = os.environ.get("MG_KLAYOUT_DECK")
    if root is None or not override:
        return
    base = str(Path(root).expanduser().resolve())
    if not os.path.realpath(override).startswith(base + os.sep):
        raise ProfileError(
            "pdk_path conflicts with MG_KLAYOUT_DECK: the deck override "
            "lies outside the selected overlay; unset one of them"
        )


def available() -> List[str]:
    """Names of every profile shipped with the package."""
    return sorted(p.stem for p in _PROFILE_DIR.glob("*.json"))


def _load_file(name: str) -> PDKProfile:
    if name not in _CACHE:
        data = json.loads((_PROFILE_DIR / f"{name}.json").read_text())
        _CACHE[name] = PDKProfile(name=data["name"], family=data["family"], data=data)
    return _CACHE[name]


def all_profiles() -> List[PDKProfile]:
    return [_load_file(n) for n in available()]


def by_name(name: str) -> PDKProfile:
    """The profile with exactly this canonical name (no alias, family or environment lookup)."""
    if name not in available():
        raise ProfileError(f"unknown PDK {name!r}; supported: {available()}")
    return _load_file(name)


def load(name: str) -> PDKProfile:
    """A profile by exact name or alias (case-insensitive)."""
    if not name:
        raise ProfileError("empty PDK name")
    low = name.lower()
    for prof in all_profiles():
        if low == prof.name.lower() or low in (a.lower() for a in prof.aliases):
            if low == prof.family.lower():
                # A bare family name: prefer the variant the environment names.
                return resolve(prof.family)
            return prof
    raise ProfileError(f"unknown PDK {name!r}; supported: {available()}")


def family_default(family: str) -> PDKProfile:
    cands = [p for p in all_profiles() if p.family == family]
    if not cands:
        raise ProfileError(f"unknown PDK family {family!r}")
    for p in cands:
        if p.data.get("default"):
            return p
    return cands[0]


def resolve(spec: Optional[str] = None) -> PDKProfile:
    """Turn a variant name, an alias, a family, or nothing into a profile.

    * a variant name (``sky130A``) or alias -> that profile;
    * a family (``gf180``, as the netlist parser reports it) -> the variant
      ``$PDK`` names if it belongs to that family, else the family default;
    * ``None`` -> ``$PDK`` if it is a known variant, else the project default.
    """
    env_pdk = os.environ.get("PDK", "")
    if spec is None:
        if env_pdk and env_pdk in available():
            return _load_file(env_pdk)
        for p in all_profiles():
            if p.data.get("default"):
                return p
        return all_profiles()[0]
    families = {p.family for p in all_profiles()}
    if spec in families:
        if env_pdk in available() and _load_file(env_pdk).family == spec:
            return _load_file(env_pdk)
        return family_default(spec)
    return load(spec)


def for_netlist(text: str, requested: Optional[str] = None) -> PDKProfile:
    """The profile a netlist targets, checked against an explicit request.

    The parser infers the family from ``.lib`` lines or model names. When the
    caller also names a PDK, the two must agree — laying out ``nfet_03v3``
    with the sky130 rules is never what anyone meant.
    """
    from mg.spice_parser import parse_netlist_with_pdk

    parsed = parse_netlist_with_pdk(text, assign_placement=False)
    fam = parsed["metadata"]["pdk"]
    models = {c.get("model", "").lower() for c in parsed["components"] if c.get("model")}
    matches = [p for p in all_profiles() if p.is_ihp]
    ihp_models = models.intersection(m.lower() for p in matches for m in p.data["devices"])
    if ihp_models or fam == "ihp" or (requested and resolve(requested).is_ihp):
        if any(p.device(m) for m in models for p in all_profiles() if not p.is_ihp):
            raise IHPSelectionError("Cannot mix IHP and non-IHP devices")
        candidates = [p for p in matches if all(p.device(m) for m in ihp_models)]
        if requested:
            prof = resolve(requested)
            if prof not in candidates or fam in ("gf180", "sky130"):
                raise IHPSelectionError(f"Netlist is incompatible with {prof.name}")
            return prof
        if len(candidates) == 1:
            return candidates[0]
        raise AmbiguousIHP("Shared IHP model names require --pdk sg13g2 or --pdk sg13cmos")
    detected = fam if fam in {p.family for p in all_profiles()} else None
    if requested:
        prof = resolve(requested)
        if detected and detected != prof.family:
            raise ProfileError(
                f"netlist models belong to {detected!r} but PDK {prof.name!r} ({prof.family}) was requested"
            )
        return prof
    if detected is None:
        raise ProfileError(
            "could not tell which PDK this netlist targets: no .lib/.include "
            "and no recognised device model. Pass a PDK explicitly."
        )
    return resolve(detected)


_LIB_RE = re.compile(r"^\s*\.lib\s+(\S+)\s*$", re.IGNORECASE)


def scan_lib_sections(model_file: os.PathLike) -> List[str]:
    """Section names a SPICE model library defines (``.lib <name>`` lines)."""
    names = []
    with open(model_file, errors="replace") as f:
        for line in f:
            m = _LIB_RE.match(line)
            if m:
                names.append(m.group(1))
    return names
