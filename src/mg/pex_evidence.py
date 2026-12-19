"""Minimum structural checks on Magic subcircuit output before reporting extraction."""

from pathlib import Path
import re

from mg.pex import modeled_resistor


def inspect_pex(path, cell, mode):
    """Reject missing, truncated, empty or C-only results for requested full RC."""
    counts = {"capacitors": 0, "resistors": 0, "devices": 0}
    inside = complete = False
    if path and Path(path).is_file():
        with Path(path).open(errors="replace") as deck:
            for line in deck:
                words = line.lower().split()
                if not words:
                    continue
                tag = words[0]
                if tag == ".subckt":
                    inside = len(words) > 2 and words[1] == cell.lower()
                elif inside and tag == ".ends":
                    complete = len(words) == 1 or words[1] == cell.lower()
                    break
                elif inside and len(words) >= 4:
                    if modeled_resistor(words):
                        counts["devices"] += 1
                    elif re.fullmatch("[rc][^ ]*", tag):
                        counts["resistors" if tag.startswith("r") else "capacitors"] += 1
                    elif tag[0] in "xmdq":
                        counts["devices"] += 1
    valid = complete and counts["devices"] > 0 and counts["capacitors"] > 0
    if mode == 3:
        valid = valid and counts["resistors"] > 0
    return dict(counts, mode=mode, complete=complete, valid=valid)


def inspect_layout_pex(path, cell, mode, report, schematic):
    """Require independent device LVS for distributed SG13CMOS5L MOM-only RC.

    Magic represents the electrodes with explicit coupled C, without X devices.
    This exception is confined to grounded two-terminal arrays. Ordinary RC-only
    decks without matching physical evidence still fail inspect_pex.
    """
    result = inspect_pex(path, cell, mode)
    if result["valid"] or mode != 3 or result["devices"] or not result["complete"]:
        return result
    lvs = report.get("lvs") or {}
    extraction = report.get("pex") or {}
    inputs = lvs.get("inputs") or {}
    native = inputs.get("native_lvs") or {}
    gds = report.get("verified_gds_sha256")
    if not (
        gds
        and lvs.get("match")
        and native.get("status") == "PASS"
        and all(
            i.get("pdk") == "ihp-sg13cmos5l" and i.get("gds_sha256") == gds
            for i in (inputs, extraction.get("inputs") or {})
        )
    ):
        return result
    from mg.composition import digest

    mesh = extraction.get("mom_mesh") or {}
    if (
        mesh.get("gds_sha256") != gds
        or mesh.get("sha256") != digest(path)
        or mesh.get("ac", {}).get("points") != 31
        or not 0 <= mesh.get("mesh_delta", 1) <= 0.05
    ):
        return result
    try:
        evidence = _mom_array(path, cell, schematic)
    except (ValueError, OSError, OverflowError):
        return result
    if evidence:
        result.update(valid=True, distributed_mom=evidence)
    return result


def _mom_array(path, cell, schematic):
    """Every plate net must have a positive extracted ground load and RC mesh."""
    from collections import Counter, defaultdict
    from mg.ihp_rc import _number

    def body(text):
        lines = [
            line.lower().split()
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("*")
        ]
        if (
            len(lines) < 3
            or lines[0][:2] != [".subckt", cell.lower()]
            or lines[-1] not in ([".ends"], [".ends", cell.lower()])
        ):
            raise ValueError("Invalid array reference")
        pins = lines[0][2:]
        if len(set(pins)) != len(pins) or "vss" not in pins:
            raise ValueError("Expected unique array ports including VSS")
        return set(pins), lines[1:-1]

    pins, units = body(schematic)
    ports, network = body(Path(path).read_text())
    counts = Counter()
    for fields in units:
        if len(fields) < 4 or not fields[0].startswith("x") or fields[2:4] != ["vss", "cap_cmomf"]:
            return
        if fields[0].startswith("xdummy_p") and fields[1] == "vss":
            continue
        counts[fields[1]] += 1
    if pins != ports or set(counts) != pins - {"vss"} or len(counts) < 2:
        return
    adj = defaultdict(set)
    caps = []
    for row in network:
        if len(row) != 4 or row[0][0] not in "rc" or row[1] == row[2] or not _number(row[3]):
            return
        _, a, b, value = row
        if row[0][0] == "r":
            adj[a].add(b)
            adj[b].add(a)
        else:
            caps.append((a, b, _number(value)))
    roots = {}
    for pin in pins:
        if pin not in adj or pin in roots:
            return
        todo = [pin]
        while todo:
            n = todo.pop()
            if n not in roots:
                roots[n] = pin
                todo.extend(adj[n])
    if set(roots) != set(adj):
        return
    loads = Counter()
    unit_counts = Counter()
    for a, b, c in caps:
        if a not in roots or b not in roots:
            return
        x, y = roots[a], roots[b]
        if x != y and "vss" in (x, y):
            if a in pins or b in pins:
                return
            signal = y if x == "vss" else x
            unit_counts[signal] += 1
            loads[signal] += c * 1e15
    if unit_counts != counts:
        return
    return dict(
        units=dict(counts),
        ground_ff=dict(loads),
        scope="KLayout device LVS and Netgen pin match, ITF/GDS resistance to M4 electrode contacts and Magic coupled C.",
    )
