"""Map wide multi-finger schematic MOS instances to legal GF180 model bins."""

import re

from mg.netlist_check import _length_um


def model_fingers(line, profile, *, unit_control=False):
    """Retain W per finger and total gate width in a simulation-only copy.

    ngspice selects a GF180 bin by aggregate W before evaluating nf.
    Only literal schematic geometry is eligible. Extracted junction areas,
    perimeter and layout-dependent stress parameters cannot be redistributed.
    """
    fields = line.split()
    if (
        len(fields) < 9
        or not fields[0].lower().startswith("x")
        or fields[5].lower() not in {"nfet_03v3", "pfet_03v3"}
    ):
        return line
    params = {}
    for field in fields[6:]:
        name, sep, value = field.lower().partition("=")
        if not sep or name not in {"w", "l", "nf", "m"} or name in params:
            return line
        params[name] = value
    if not {"w", "l", "nf"} <= params.keys():
        return line
    if not all(re.fullmatch(r"[1-9][0-9]*", params.get(k, "1")) for k in ("nf", "m")):
        return line
    width, _ = _length_um(params["w"], False)
    model = profile.device(fields[5].lower())
    nf = int(params["nf"])
    if width is None or nf < 2 or (not unit_control and width <= model.w_max_um):
        return line
    finger = width / nf
    if not model.w_min_um <= finger <= model.w_max_um:
        return line
    total = nf * int(params.get("m", "1"))
    return " ".join([*fields[:6], f"w={finger:.14g}u", f"l={params['l']}", "nf=1", f"m={total}"])


def finger_control(text, profile):
    """Build a separate nominal GF180 control for comparison with extracted units.

    Reject partial conversions. A mix of original and unitized multi-finger
    instances could conceal a bias shift in the unconverted devices.
    """
    if profile.family != "gf180" or len(re.findall(r"(?im)^\s*\.subckt\s+", text)) != 1:
        raise ValueError("Finger control requires one flat GF180 schematic.")
    lines = text.splitlines()
    changed = []
    for index, line in enumerate(lines):
        fields = line.split()
        if not fields or line.lstrip().startswith("*"):
            continue
        if fields[0].startswith("+"):
            raise ValueError("Finger control requires one complete instance per line.")
        if not re.search(r"\bnf\s*=", line, re.I):
            continue
        if re.search(r"(?:^|\s)nf=1(?:\s|$)", line, re.I) and len(re.findall(r"\bnf\s*=", line, re.I)) == 1:
            continue
        unit = model_fingers(line, profile, unit_control=True)
        if unit == line:
            raise ValueError(f"Cannot convert {fields[0]} to literal GF180 unit fingers.")
        lines[index] = unit
        changed.append(fields[0])
    if not changed:
        raise ValueError("Finger control needs a multi-finger GF180 MOS instance.")
    return "\n".join(lines) + "\n", changed
