"""IHP-specific extraction adapters, scoped to a run and audited separately."""

from pathlib import Path
import re
import json
import subprocess


def emitter_contact(workdir, cfg, gds):
    """IHP G2 uses gec as emitter terminal but omits its connection to M1."""
    if cfg.pdk.lower() != "ihp-sg13g2":
        return None
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds))
    if layout.find_layer(33, 0) is None:
        return None
    from mg.magic_compat import read_tech_text, tech_sources, _sha

    source = Path(cfg.magic_techfile)
    text = read_tech_text(source)
    old = "  pbc,*m1\tpbc,*m1"
    if old not in text or "gec,*m1" in text or "device msubcircuit npn13g2 npn gec" not in text:
        return None
    root = Path(workdir).resolve() / "ihp_magic"
    root.mkdir(exist_ok=True)
    tech = root / source.name
    new = old + "\n  gec,*m1\tgec,*m1"
    tech.write_text(text.replace(old, new, 1))
    if any(c in str(path) for path in (tech, cfg.magicrc) for c in "{}\n\r"):
        raise ValueError("unsupported Magic rcfile path")
    rc = root / "extract.magicrc"
    rc.write_text(f"source {{{cfg.magicrc}}}\ntech load {{{tech}}}\n")
    record = dict(
        schema="mg.magic-compat/1",
        patch="ihp-g2-emitter-contact",
        original_tech=str(source),
        original_sha256=_sha(source),
        original_sources=tech_sources(source),
        patched_tech=str(tech),
        patched_sha256=_sha(tech),
        rcfile=str(rc),
        original_expression=old,
        patched_expression=new,
        installed_pdk_modified=False,
        reason="Connect G2 emitter window to overlapping Metal1 during extraction only",
    )
    (root / "provenance.json").write_text(json.dumps(record, indent=2) + "\n")
    return record


def mom_lvs(profile, gds, cell, text, workdir, timeout):
    """Magic extracts MOM as distributed C. Use native IHP KLayout device recognition."""
    from mg.config import resolve_klayout
    from mg.netlist_check import validate_layout_netlist
    from mg.macro import validate_identifier

    validate_identifier(cell)
    checked = validate_layout_netlist(text, profile)
    src = [f".subckt {cell} " + " ".join(checked["metrics"]["ports"])]
    for i, d in enumerate(checked["devices"]):
        prefix = {"res": "R", "cap": "C", "bjt": "Q", "pmos": "M", "nmos": "M"}[d["kind"]]
        src.append(
            " ".join([f"{prefix}{i}", *d["nodes"], d["model"], *(f"{k}={v}" for k, v in d["params"].items())])
        )
    src.append(f".ends {cell}")
    root = Path(workdir).resolve() / "ihp_lvs"
    root.mkdir(exist_ok=True)
    schematic = root / "reference.cir"
    schematic.write_text("\n".join(src) + "\n")
    deck = profile.path() / "libs.tech/klayout/tech/lvs" / f"{profile.family}.lvs"
    report = root / "report.lvsdb"
    log = root / "lvs.log"
    target = root / "extracted.cir"
    params = dict(
        input=Path(gds).resolve(),
        schematic=schematic,
        topcell=cell,
        log=root / "deck.log",
        report=report,
        target_netlist=target,
    )
    binary = resolve_klayout()
    if not binary.ok or not deck.is_file():
        raise ValueError("IHP MOM comparison requires KLayout and the foundry LVS deck")
    cmd = [binary.path, "-b", "-r", str(deck.resolve())]
    for key, value in params.items():
        cmd.extend(["-rd", f"{key}={value}"])
    with log.open("w") as out:
        result = subprocess.run(cmd, cwd=root, stdout=out, stderr=subprocess.STDOUT, timeout=timeout)
    messages = log.read_text()
    ok = (
        result.returncode == 0
        and "Congratulations! Netlists match." in messages
        and "Netlists don't match" not in messages
        and report.is_file()
        and report.stat().st_size
        and target.is_file()
        and re.search(r"(?im)^C\S+\s+\S+\s+\S+\s+cap_cmomf\b", target.read_text())
    )
    evidence = dict(
        tool="KLayout",
        status="PASS" if ok else "FAIL",
        report_path=str(report),
        log_path=str(log),
        schematic=str(schematic),
        extracted=str(target),
        deck=str(deck),
    )
    if not ok:
        return evidence, None
    # Translate KLayout's primitive syntax for a second, Netgen comparison.
    # Keep the extracted topology, device type and dimensions throughout.
    converted = []
    extracted = re.sub(r"\n[ \t]*\+[ \t]*", " ", target.read_text())
    # KLayout escapes anonymous internal nodes. Netgen treats '$' as
    # a comment delimiter on some decks. Use collision-free local names.
    prefix = "ihp_internal_"
    while prefix in extracted.lower():
        prefix += "_"
    extracted = re.sub(r"(?<!\S)\\\$(\d+)(?=\s)", lambda m: prefix + m[1], extracted)
    for line in extracted.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("*"):
            continue
        if fields[0].startswith("."):
            fields[0] = fields[0].lower()
        else:
            if fields[0][0].upper() not in "QRCM":
                raise ValueError("unexpected IHP KLayout extraction format")
            fields[0] = "X" + fields[0].replace("$", "_")
            fields = [f for f in fields if f.lower() not in {"ps=0u", "b=0", "m=1", "a=0p", "p=0u"}]
        # KLayout combines identical MOM plates. Netgen treats this PDK
        # primitive as a black box, so restore its physical multiplicity.
        if len(fields) > 4 and fields[3].lower() == "cap_cmomf":
            multiplicity = [x for x in fields[4:] if x.lower().startswith("m=")]
            if multiplicity:
                count = int(multiplicity[0].split("=")[1])
                if len(multiplicity) != 1 or not 1 <= count <= 256:
                    raise ValueError("Invalid extracted MOM multiplicity")
                fields.remove(multiplicity[0])
                for k in range(count):
                    converted.append(" ".join([f"{fields[0]}_unit{k}", *fields[1:]]))
                continue
        converted.append(" ".join(fields))
    path = root / f"{cell}_native.spice"
    path.write_text("\n".join(converted) + "\n")
    return evidence, str(path)


def hbt_drc_engine(gds, stock, workdir):
    """Use an explicitly installed CIF seed-search fix only for G2 HBT DRC.

    The PDK deck and all input polygons stay unchanged. A different stock
    executable pin, or MG_IHP_HBT_MAGIC=stock, selects the original engine.
    """
    import os
    import sys
    import klayout.db as db
    from mg.magic_compat import _sha

    root = Path(sys.prefix) / "share/mg/ihp-magic"
    manifest = root / "build.json"
    if not manifest.is_file() or os.environ.get("MG_IHP_HBT_MAGIC") == "stock":
        return None
    layout = db.Layout()
    layout.read(str(gds))
    if not any(layout.find_layer(i, 0) is not None for i in (33, 156)):
        return None
    record = json.loads(manifest.read_text())
    if _sha(Path(stock).resolve()) != record["stock_sha256"]:
        return None
    engine = root / "bin/magic"
    library = root / "lib/magic/tcl/tclmagic.so"
    if (
        record["patched_sha256"] != "827a2f5df8237c11a78087febec3479d3c283d090a37ba7eaf158ebe55ffe50f"
        or _sha(engine) != record["binary_sha256"]
        or _sha(library) != record["library_sha256"]
    ):
        raise ValueError("Invalid SG13G2 HBT Magic build identity")
    path = Path(workdir) / "ihp_hbt_drc.json"
    record.update(
        manifest=str(path),
        engine=str(engine),
        stock=str(stock),
        installed_pdk_modified=False,
        deck_modified=False,
    )
    path.write_text(json.dumps(record, indent=2) + "\n")
    return record
