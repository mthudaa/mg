"""Catch a layout extraction that lost devices.

Magic is deterministic, but on 2026-12-22 one of about 150 batch runs wrote a
netlist without 4 of its 146 transistors. The same GDS then extracted correctly
138 times. Such a netlist fails LVS for no reason in the layout, or, during RC
extraction, silently removes transistors from post-layout simulation.

Nothing here turns a repeatable mismatch into a pass.
"""

import os
import re
import shutil
from collections import Counter

_MOS = re.compile(r"\b\S*(?:fet|mos)\S*\b", re.I)


def _lines(path):
    with open(path) as f:
        return re.sub(r"\n\+", " ", f.read()).splitlines()


def devices(path):
    """Devices of an extracted netlist without instance names, or None."""
    if not path or not os.path.isfile(path):
        return None
    return Counter(" ".join(line.split()[1:]) for line in _lines(path) if line[:1].isalpha())


def mos_count(path):
    """Number of extracted transistors, or None when there is no netlist."""
    if not path or not os.path.isfile(path):
        return None
    return sum(line[:1] in "XxMm" and bool(_MOS.search(line)) for line in _lines(path))


def confirm_mismatch(compare, result, cell, workdir):
    """Repeat a failed comparison and keep it unless its extraction was a one-off.

    ``compare(folder)`` extracts and compares again in ``folder``. The first
    result stands when the second extraction equals it. Otherwise a third one
    decides, so a pass needs two identical extractions.
    """
    name = f"{cell}_extracted.spice"
    first = devices(os.path.join(workdir, name))
    if first is None:
        return result
    folders = [os.path.join(workdir, f"lvs-repeat-{i}") for i in (1, 2)]
    second = compare(folders[0])
    seen = [first, devices(os.path.join(folders[0], name))]
    if seen[1] is None or seen[1] == first:
        result["extraction_repeats"] = {"runs": 2, "reproducible": seen[1] == first}
        return result
    compare(folders[1])
    seen.append(devices(os.path.join(folders[1], name)))
    counts = [sum(d.values()) if d is not None else None for d in seen]
    print(f"  [LVS] extraction is not reproducible: {counts} devices in three runs")
    if seen[2] == seen[1]:
        published = os.path.join(workdir, name)
        shutil.copy2(published, os.path.join(workdir, f"{cell}_extracted.rejected.spice"))
        shutil.copy2(os.path.join(folders[0], name), published)
        result = second
    result["extraction_repeats"] = {"runs": 3, "reproducible": False, "devices": counts}
    return result


def confirm_pex(extract, result, reference):
    """Repeat an RC extraction whose transistor count differs from LVS."""
    expected, found = mos_count(reference), mos_count(result.get("pex_path"))
    if expected is None or found is None or expected == found:
        return result
    print(f"  [PEX] {found} transistors, but LVS extracted {expected}; extracting again")
    again = extract()
    counts = {"lvs": expected, "pex": [found, mos_count(again.get("pex_path"))]}
    again["mos_count"] = counts
    if counts["pex"][1] != expected and counts["pex"][1] != found:
        again.update(pex_path=None, status="FAIL", summary=f"PEX is not reproducible: {counts}")
    return again
