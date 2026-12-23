"""Verification support for the Metal2/Metal3 MIM (foundry MIM option A).

The installed ``gf180mcuD`` Magic technology and netgen setup describe only the
Metal4/Metal5 MIM (option B), and the KLayout foundry deck is run as variant D
(MIM option B), whose MIMTM.3 requires FuseTop to be enclosed by Metal4. A
layout with an M2/M3 MIM therefore needs three adaptations, applied *only* when
the GDS contains such a capacitor and *never* to the installed PDK:

* a run-local Magic technology (``gf180-mim-m2m3``): extra types on the Metal2
  plane so the plate extracts as ``cap_mim_*_m2m3_noshield``. It is written
  next to the existing ``gf180-native-nbase-missing-nwell`` patch, in the same
  ``magic_compat/`` directory, with the same ``mg.magic-compat/1`` provenance
  record (original/patched SHA-256, rcfile, manifest). It also carries the
  option-A MIM design rules Magic can express (MIM.1-6, 8a, 10; see
  ``_patch_drc`` for the ones it cannot);
* a run-local netgen setup line registering the device class;
* a KLayout deck configuration (:func:`deck_config`) that names the MIM option
  the verdict was produced with.

The three models ``cap_mim_{1f0,1f5,2f0}_m2m3_noshield`` share one drawing: the
layout carries no density marker, and the foundry LVS deck selects the density
per run with its ``MIM_CAP`` switch
(``klayout/tech/lvs/rule_decks/mimcap_extraction.lvs``). The same is done here:
the extracted device is named after the model the schematic uses, and a design
may use only one of them.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

PATCH_NAME = "gf180-mim-m2m3"
DEFAULT_MODEL = "cap_mim_2f0_m2m3_noshield"
M2M3_MODELS = ("cap_mim_1f0_m2m3_noshield", "cap_mim_1f5_m2m3_noshield", "cap_mim_2f0_m2m3_noshield")

#: GDS (layer, datatype), from the Magic techfile `calma` statements
_CAPM, _CAPDEF, _MET2, _VIA2, _VIA4 = (75, 0), (117, 5), (36, 0), (38, 0), (41, 0)

_MODEL_RE = re.compile(r"\bcap_mim_\dF\d_m2m3_noshield\b", re.I)


class MimPatchError(RuntimeError):
    """The installed technology does not have the text the patch expects."""


# ── what is in the layout ──────────────────────────────────────────────


def detect_cap_stacks(gds_path: str, cell: Optional[str] = None, *, include_pvar=False) -> Dict[str, int]:
    """Count the MIM plates of each stack in a GDS.

    A FuseTop (75/0) polygon is an ``m2m3`` plate when Via2 sits inside it and
    a Metal2 polygon covers it (the bottom plate), an ``m4m5`` plate when Via4
    sits inside it, and ``other`` otherwise. Geometry only: the same read a
    foundry deck does, independent of any netlist.
    """
    import gdstk
    import numpy as np

    out = {"m2m3": 0, "m4m5": 0, "other": 0}
    try:
        lib = gdstk.read_gds(str(gds_path))
    except OSError:
        # Unreadable here means unreadable for every engine: the sign-off
        # tools then report the read failure themselves, so no verdict can
        # pass on it. Treat it as carrying no M2/M3 plate.
        return out
    cells = {c.name: c for c in lib.cells}
    top = cells.get(cell) if cell else None
    if top is None:
        tops = lib.top_level()
        if not tops:
            return out
        top = (
            tops[0]
            if len(tops) == 1
            else max(tops, key=lambda c: len(c.get_polygons(depth=0)) + len(c.references))
        )

    def boxes(layer):
        polys = top.get_polygons(depth=None, layer=layer[0], datatype=layer[1])
        if not polys:
            return np.zeros((0, 4))
        return np.array([[*p.bounding_box()[0], *p.bounding_box()[1]] for p in polys])

    plates = boxes(_CAPM)
    if include_pvar and not len(plates) and not top.references:
        # Restrict the import workaround to a single P-varactor primitive.
        caps = top.get_polygons(layer=166, datatype=5)
        if len(caps) == 1 and not top.get_polygons(layer=12, datatype=0):
            wells = top.get_polygons(layer=21, datatype=0)
            active = top.get_polygons(layer=22, datatype=0)
            gate = top.get_polygons(layer=30, datatype=0)
            implant = top.get_polygons(layer=31, datatype=0)
            if (
                len(gate) == 1
                and wells
                and active
                and implant
                and not gdstk.boolean(caps, wells, "and")
                and not gdstk.boolean(caps, implant, "not")
                and not gdstk.boolean(caps, gdstk.boolean(active, gate, "and"), "xor")
            ):
                out["pvar"] = 1
    if not len(plates):
        return out
    via2, via4, m2 = boxes(_VIA2), boxes(_VIA4), boxes(_MET2)
    eps = 1e-6
    for x0, y0, x1, y1 in plates:

        def inside(b):
            if not len(b):
                return False
            cx, cy = (b[:, 0] + b[:, 2]) / 2, (b[:, 1] + b[:, 3]) / 2
            return bool(((cx > x0) & (cx < x1) & (cy > y0) & (cy < y1)).any())

        covered = bool(
            len(m2)
            and (
                (m2[:, 0] <= x0 + eps)
                & (m2[:, 1] <= y0 + eps)
                & (m2[:, 2] >= x1 - eps)
                & (m2[:, 3] >= y1 - eps)
            ).any()
        )
        if inside(via4):
            out["m4m5"] += 1
        elif inside(via2) and covered:
            out["m2m3"] += 1
        else:
            out["other"] += 1
    return out


def models_in_text(text: str) -> list:
    """Distinct M2/M3 MIM model names a SPICE text instantiates (lower case)."""
    return sorted({m.group(0).lower() for m in _MODEL_RE.finditer(text or "")})


def preflight_issues(models) -> list:
    """Netlist-level rules; ``models`` are the cap model names of one design.

    Returns ``(code, message)`` pairs.
    """
    from mg.passives import mim_model_stack

    low = [m.lower() for m in models]
    stacks = {mim_model_stack(m) or "m4m5" for m in low}
    m2m3 = sorted({m for m in low if mim_model_stack(m) == "m2m3"})
    issues = []
    if "m2m3" in stacks and "m4m5" in stacks:
        issues.append(
            (
                "MIM_MIXED_STACKS",
                "this netlist uses both Metal2/Metal3 and Metal4/Metal5 MIM "
                "capacitors; no single KLayout deck configuration signs off "
                "both (MIM option A needs variant F, option B variant D)",
            )
        )
    if len(m2m3) > 1:
        issues.append(
            (
                "MIM_MIXED_DENSITY",
                f"M2/M3 MIM models {m2m3} are drawn identically; the layout "
                "cannot tell the densities apart, so LVS could not verify "
                "which one each plate is. Use one model per layout",
            )
        )
    return issues


# ── Magic technology ───────────────────────────────────────────────────


def _once(text: str, old: str, new: str, what: str) -> str:
    n = text.count(old)
    if n != 1:
        raise MimPatchError(
            f"{PATCH_NAME}: anchor for {what} found {n}x (expected 1) in the installed Magic technology"
        )
    return text.replace(old, new)


# Option-A design rules (mim_a.drc), as far as Magic can express them. Every
# number is the foundry value; Magic's contact types are 0.01 um larger per side
# than the drawn Via2 (cifinput grow 260/shrink 250 and grow 140/shrink 130), so
# a contact enclosure/spacing is checked 0.01 um tighter than the drawn one, the
# same convention as the installed M4/M5 rules (390/480 for 0.4/0.5).
#
# Not checked by Magic (KLayout's variant-F deck is the only checker):
#   MIM.7   CAPM must lie inside CAPDEF: a plate outside it is simply not
#           recognised as a capacitor, so there is no type to check.
#   MIM.8b  maximum FuseTop area (10000 um^2): no area-maximum rule exists.
#   MIM.9   Via2 spacing inside the top plate: cifinput merges Via2 closer than
#           0.52 um into one contact, so no pair can be seen closer than 0.5.
#   MIM.11  shared bottom-plate area limit.
_CIF_DRC_OPTION_A = """\
 # Option A (Metal2/Metal3 MIM, mim_a.drc). Virtual bottom plate (mim_a.drc:26):
 # the Metal2 polygon that carries a plate, within 1.06 um of FuseTop.
 templayer mim2_poly
 bloat-all *mimcap2 *m2

 templayer mim2_virtual *mimcap2
 grow 1060
 and mim2_poly

 # MIM.1: other Metal2 within 1.2 um of the virtual plate
 templayer mim2_bottom_plate_space mim2_virtual
 grow 1200
 and allm2
 and-not mim2_poly
 # If anything remains, unrelated Metal2 is too close

 # MIM.2: Metal2 encloses a bottom-plate Via2 by 0.4 um
 templayer mim2_bot_cont_surround via2
 and mim2_virtual
 squares-grid 10 260 500
 grow 400
 and-not mim2_poly
 # If anything remains, not enough surround

 # MIM.10: no Via1 on the bottom plate under FuseTop (Metal2 is joined to the
 # rest of the circuit only through Via2)
 templayer mim2_via1_on_plate via1
 and *mimcap2
 # If anything remains, a Via1 touches the bottom plate
"""

_DRC_OPTION_A = """\
 # Option A (Metal2/Metal3 MIM, mim_a.drc)
 area *mimcap2 25000000 5000 "MiM cap area < %a (MIM.8a)"
 spacing *mimcap2 *mimcap2 600 touching_ok \\
	"MiM cap top plate spacing < %d (MIM.6)"
 surround mimcc2 mimcap2 390 absence_illegal \\
	"MiM cap must surround MiM cap contact by %d (MIM.4)"
 spacing *mimcap2 via2/m3 390 touching_illegal \\
	"MiM cap spacing to bottom plate via < %d (MIM.5)"
 surround *mimcap2 *m2 600 absence_illegal \\
	"Bottom plate overlap of MiM cap < %d (MIM.3)"
"""

_DRC_OPTION_A_FULL = """\
 cifmaxwidth mim2_bottom_plate_space 0 bend_illegal \\
	"MiM bottom plate to unrelated metal < 1.2um (MIM.1)"
 cifmaxwidth mim2_bot_cont_surround 0 bend_illegal \\
	"MiM bottom plate surrounds contact < 0.4um (MIM.2)"
 cifmaxwidth mim2_via1_on_plate 0 bend_illegal \\
	"Via1 on the MiM bottom plate under FuseTop (MIM.10)"
"""


def _patch_drc(t: str) -> str:
    """Add the option-A MIM design rules (cif layers, then the drc rules)."""
    a = " # If anything remains, not enough surround\n"
    t = _once(t, a, a + "\n" + _CIF_DRC_OPTION_A, "drc cif layers")
    b = '\t"Bottom plate overlap of MiM cap < %d (MIMTM.3)"\n'
    t = _once(t, b, b + "\n" + _DRC_OPTION_A, "drc rules")
    c = '\t"MiM bottom plate surrounds contact < 0.4um (MIMTM.2)"\n'
    t = _once(t, c, c + _DRC_OPTION_A_FULL, "drc full rules")
    return t


def patch_magic_tech(text: str, model: str = DEFAULT_MODEL) -> str:
    """Add the M2/M3 MIM to the gf180mcuD Magic technology text.

    * types ``mimcap2``/``mimcc2`` on the Metal2 plane (CAPM over Metal2, Via2
      inside CAPM), joined to Metal3 through the ``mimcc2`` contact;
    * cifinput: Via2 inside the plate becomes the plate contact instead of an
      ordinary via; the M4/M5 ``mimcap`` is restricted to plates over Metal4
      and not over Metal2, so the two never alias;
    * extract: ``device csubcircuit <model> *mimcap2 *m2`` (same terminal order
      as the M4/M5 device: top plate first).
    """
    if model not in M2M3_MODELS:
        raise MimPatchError(f"{model!r} is not an M2/M3 MIM model")
    t = text
    t = _once(
        t,
        " -metal2 obsv2\n",
        " -metal2 obsv2\n  metal2 mimcap2,mim2,capm2\n  metal2 mimcapcontact2,mimcapc2,mimcc2,capmc2\n",
        "plane types",
    )
    t = _once(t, "  mimcc mimcap metal5\n", "  mimcc mimcap metal5\n  mimcc2 mimcap2 metal3\n", "contact")
    t = _once(t, "allm2\t\t   *m2,rm2\n", "allm2\t\t   *m2,rm2,*mimcap2\n", "allm2 alias")
    t = _once(
        t,
        "  mimcc     metal4         contact_X'es mems\n",
        "  mimcc     metal4         contact_X'es mems\n"
        "  mimcap2   metal2         mems\n"
        "  mimcc2    metal2         contact_X'es mems\n",
        "styles",
    )
    t = _once(
        t,
        "  paint  mimcapc m4     mimcapc\n",
        "  paint  mimcapc m4     mimcapc\n  paint  mimcap2 m2     mimcap2\n"
        "  paint  mimcapc2 m2    mimcapc2\n",
        "compose/paint",
    )
    t = _once(t, "  *mimcap     *mimcap\n", "  *mimcap     *mimcap\n  *mimcap2    *mimcap2\n", "connect")
    t = _once(
        t,
        " layer m3c VIA2\n grow 140\n shrink 130\n",
        " templayer mim2area CAPDEF\n and MET2\n\n"
        " layer m3c VIA2\n and-not mim2area\n grow 140\n shrink 130\n\n"
        " layer mimcc2 VIA2\n and MET3\n and CAPM\n and CAPDEF\n and MET2\n"
        " grow 260\n shrink 250\n\n"
        " layer mimcap2 CAPM\n and CAPDEF\n and MET2\n",
        "cifinput via2",
    )
    t = _once(
        t,
        " layer mimcap CAPM\n and CAPDEF\n labels CAPM\n",
        " layer mimcap CAPM\n and CAPDEF\n and MET4\n and-not MET2\n labels CAPM\n",
        "cifinput mimcap",
    )
    t = _patch_drc(t)
    old = " device csubcircuit cap_mim_2f0_m4m5_noshield *mimcap  *m4   l=c_length w=c_width\n"
    t = _once(
        t, old, old + f" device csubcircuit {model} *mimcap2 *m2   l=c_length w=c_width\n", "extract device"
    )
    t, n = re.subn(
        r"^( contact mimcc\s+)(\d+)\n",
        lambda m: f"{m.group(0)} contact mimcc2{' ' * 12}{m.group(2)}\n",
        t,
        flags=re.M,
    )
    if n != 3:
        raise MimPatchError(f"{PATCH_NAME}: expected 3 'contact mimcc' lines, found {n}")
    return t


def patch_netgen_setup(text: str, model: str = DEFAULT_MODEL) -> str:
    """Register the M2/M3 device class next to the M4/M5 one (parallel merge)."""
    anchor = "lappend devices cap_mim_2f0_m4m5_noshield\n"
    return _once(text, anchor, anchor + f"lappend devices {model}\n", "netgen devices")


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def resolve_model(model: Optional[str] = None, netlist_text: Optional[str] = None) -> Tuple[str, str]:
    """``(model, source)``: explicit, then the schematic, then the default."""
    if model:
        return model.lower(), "explicit"
    found = models_in_text(netlist_text or "")
    if len(found) == 1:
        return found[0], "netlist"
    if len(found) > 1:
        raise MimPatchError(f"schematic mixes M2/M3 MIM models {found}")
    return DEFAULT_MODEL, "default"


def prepare_compat(
    workdir,
    gds_path,
    cfg,
    *,
    cell: Optional[str] = None,
    model: Optional[str] = None,
    netlist_text: Optional[str] = None,
    m2m3_only: bool = False,
):
    """Per-run technology for a layout, or ``None`` when no patch is needed.

    Without an M2/M3 MIM this is exactly
    :func:`mg.magic_compat.prepare_magic_technology` (the nbase patch, or
    nothing). With one, the M2/M3 patch is applied on top of whatever that
    produced and the record lists every patch applied. ``m2m3_only`` makes the
    no-capacitor case return ``None`` (extraction and PEX never used the nbase
    patch and must not start to).
    """
    from mg.magic_compat import prepare_magic_technology, narrow_urpm_cell, short_poly_resistor

    if cfg.pdk.lower() == "sky130a" and not m2m3_only:
        urpm, short = narrow_urpm_cell(gds_path, cell), short_poly_resistor(gds_path)
        return prepare_magic_technology(workdir, cfg, urpm=urpm, resistor=short) if urpm or short else None
    stacks = detect_cap_stacks(gds_path, cell, include_pvar=True) if cfg.pdk.lower() == "gf180mcud" else {}
    if stacks.get("pvar"):
        return prepare_magic_technology(workdir, cfg, pvar=True)
    if not stacks.get("m2m3"):
        return None if m2m3_only else prepare_magic_technology(workdir, cfg)
    if stacks.get("m4m5"):
        raise MimPatchError(
            "layout mixes M2/M3 and M4/M5 MIM capacitors; no single technology/deck configuration covers both"
        )
    from mg.magic_compat import read_tech_text, tech_sources

    mdl, source = resolve_model(model, netlist_text)
    base = prepare_magic_technology(workdir, cfg)
    original = Path(cfg.magic_techfile)
    # The run-local technology is one self-contained file: the installed one is
    # split over include files since open_pdks 2fdf40d5, and a copy written to
    # another directory could not find them. read_tech_text inlines them, so the
    # anchors below see the whole technology.
    start_text = Path(base["patched_tech"]).read_text() if base else read_tech_text(original)
    root = Path(workdir).resolve() / "magic_compat"
    root.mkdir(parents=True, exist_ok=True)
    tech = root / original.name
    pre_sha = hashlib.sha256(start_text.encode()).hexdigest()
    tech.write_text(patch_magic_tech(start_text, mdl))
    rc = root / "macro.magicrc"
    for p in (cfg.magicrc, tech):
        if any(c in str(p) for c in "{}\n\r"):
            raise ValueError("unsupported Tcl path in Magic compatibility adapter")
    rc.write_text("source {" + str(Path(cfg.magicrc).resolve()) + "}\ntech load {" + str(tech) + "}\n")
    patches = [{"name": base["patch"], "output_sha256": base["patched_sha256"]}] if base else []
    patches.append(
        {
            "name": PATCH_NAME,
            "input_sha256": pre_sha,
            "output_sha256": _sha(tech),
            "model": mdl,
            "model_source": source,
            "plates": stacks["m2m3"],
            "reason": "extract the Metal2/Metal3 MIM (FuseTop over Metal2) as "
            f"{mdl}; the installed technology knows only the M4/M5 MIM",
        }
    )
    record = dict(base or {})
    record.update(
        {
            "schema": "mg.magic-compat/1",
            "patch": PATCH_NAME,
            "patches": patches,
            "original_tech": str(original),
            "original_sha256": _sha(original),
            "original_sources": tech_sources(original),
            "patched_tech": str(tech),
            "patched_sha256": _sha(tech),
            "rcfile": str(rc),
            "model": mdl,
            "model_source": source,
            "plates": stacks["m2m3"],
            "installed_pdk_modified": False,
            "reason": "layout contains a Metal2/Metal3 MIM",
        }
    )
    manifest = root / "provenance.json"
    manifest.write_text(json.dumps(record, indent=2) + "\n")
    record["manifest"] = str(manifest)
    return record


def netgen_setup_compat(setup_text: str, workdir, *, model: str, original_path: str):
    """Patched netgen setup text plus a provenance record written to the run dir."""
    patched = patch_netgen_setup(setup_text, model)
    root = Path(workdir).resolve() / "magic_compat"
    root.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": "mg.netgen-compat/1",
        "patch": PATCH_NAME,
        "model": model,
        "original_setup": str(original_path),
        "original_sha256": hashlib.sha256(setup_text.encode()).hexdigest(),
        "patched_sha256": hashlib.sha256(patched.encode()).hexdigest(),
        "added": f"lappend devices {model}",
        "installed_pdk_modified": False,
    }
    manifest = root / "netgen_provenance.json"
    manifest.write_text(json.dumps(record, indent=2) + "\n")
    record["manifest"] = str(manifest)
    return patched, record


# ── KLayout deck configuration ─────────────────────────────────────────

_VARIANT_D = {"variant": "D", "metal_top": "11K", "mim_option": "B", "metal_level": "5LM"}


def deck_config(profile, stacks: Dict[str, int]) -> Optional[dict]:
    """The deck configuration a layout must be signed off with.

    ``None`` means the ordinary one (variant D, MIM option B, deep mode):
    nothing changes for a layout without an M2/M3 MIM. For one that has it, the
    profile's ``klayout_mim_m2m3`` entry (variant F: MIM option A, deep and
    flat). A mixed layout has no valid configuration.
    """
    if not stacks.get("m2m3"):
        return None
    if stacks.get("m4m5"):
        raise MimPatchError(
            "layout mixes M2/M3 and M4/M5 MIM capacitors; no single deck configuration signs off both"
        )
    cfg = profile.klayout_mim_m2m3 if profile is not None else None
    if not cfg:
        raise MimPatchError(
            f"profile {getattr(profile, 'name', '?')} defines no klayout_mim_m2m3 deck configuration"
        )
    return dict(cfg)


def ordinary_deck_config(variant: str) -> dict:
    cfg = dict(_VARIANT_D) if variant == "D" else {"variant": variant}
    cfg["modes"] = ["deep"]
    return cfg
