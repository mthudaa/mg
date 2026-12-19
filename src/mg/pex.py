"""Inventory of delivered parasitics, separate from requested extraction mode."""

import re


def modeled_resistor(fields):
    """Magic writes the SKY130 M3 resistor as a primitive R with a model."""
    if (
        len(fields) < 6
        or not fields[0].lower().startswith("r")
        or fields[3].lower() != "sky130_fd_pr__res_generic_m3"
    ):
        return False
    dimensions = {
        s[0].lower()
        for s in fields[4:]
        if re.fullmatch(r"[wl]=(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", s, re.I) and float(s[2:]) > 0
    }
    return dimensions == {"w", "l"}


def extraction_inventory(text):
    counts = {'resistors': 0, 'capacitors': 0, 'devices': 0, 'subcircuits': 0}
    for line in text.splitlines():
        fields = line.strip().split()
        if not fields or fields[0].startswith(('*', '+')):
            continue
        first = fields[0].lower()
        if first == '.subckt':
            counts['subcircuits'] += 1
        elif modeled_resistor(fields):
            counts['devices'] += 1
        elif first.startswith('r') and len(fields) >= 4:
            counts['resistors'] += 1
        elif first.startswith('c') and len(fields) >= 4:
            counts['capacitors'] += 1
        elif first[0] in 'xmqbd':
            counts['devices'] += 1
    counts['has_interconnect_rc'] = counts['resistors'] > 0 and counts['capacitors'] > 0
    return counts
