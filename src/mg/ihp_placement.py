"""Deterministic IHP unit assignment, matching and physical slot placement."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass

from mg.ihp_cells import MOS, build, dimensions, nm


def _require(ok, reason):
    if not ok:
        raise ValueError("IHP placement: " + reason)


def _match(a, b):
    if a["kind"] not in MOS or a["model"] != b["model"] or a["size"] != b["size"]:
        return False
    d, g, s, bulk = a["nodes"]
    d2, g2, s2, bulk2 = b["nodes"]
    return bulk == bulk2 and s == s2 and d != d2 and (g == g2 and g in (d, d2) or g != g2 and s != bulk)


def _shared(a, b):
    if (
        a["kind"] in MOS
        and a["model"] == b["model"]
        and a["size"] == b["size"]
        and a["nodes"][3] == b["nodes"][3]
    ):
        for i, j in ((2, 2), (0, 0), (2, 0), (0, 2)):
            if a["nodes"][i] == b["nodes"][j]:
                return i, j
    return None


@dataclass
class Tile:
    primitive: object
    units: list
    shared: tuple
    row: int
    x: int = 0
    y: int = 0

    @property
    def bounds(self):
        return self.primitive.cell.bbox().moved(self.x, self.y)


def _expand(a, n):
    if n == a["count"]:
        return
    w, length = a["size"]
    _require(
        a["kind"] in MOS and n == 2 * a["count"] and w >= 1 and nm(w) % 20 == 0,
        "pattern must conserve each instance's finger count or split equal MOS halves",
    )
    a.update(size=(w / 2, length), count=n)


def _groups(devices, hints):
    used, patterns = set(), []
    rows = dict(hints.get("rows", {}))
    for key, order in hints.get("order", {}).items():
        _require(
            str(key).isdigit()
            and isinstance(order, list)
            and all(isinstance(n, str) for n in order)
            and len(set(order)) == len(order),
            "order expects unique device names per row",
        )
        for n in order:
            _require(rows.setdefault(n, int(key)) == int(key), "conflicting rows and order")
    _require(all(type(v) is int and v >= 0 for v in rows.values()), "invalid row")
    _require(set(rows) <= devices.keys(), "unknown device in rows/order")
    arrays = {}
    for rule in hints.get("array", []):
        _require(
            isinstance(rule, dict) and not set(rule) - {"devices", "cols", "gap", "row", "common_centroid"},
            "array expects devices, cols, optional row and horizontal gap",
        )
        seq, cols, row = rule.get("devices"), rule.get("cols"), rule.get("row", 0)
        _require(
            isinstance(seq, list)
            and seq
            and all(isinstance(n, str) for n in seq)
            and len(set(seq)) == len(seq)
            and set(seq) <= devices.keys()
            and type(cols) is int
            and 0 < cols <= len(seq)
            and type(row) is int
            and row >= 0,
            "bad array dimensions or device names",
        )
        if "common_centroid" in rule:
            halves = rule["common_centroid"]
            _require(
                isinstance(halves, list)
                and len(halves) == 2
                and all(
                    isinstance(h, list) and len(h) * 2 == len(seq) and all(isinstance(n, str) for n in h)
                    for h in halves
                )
                and sorted(halves[0] + halves[1]) == sorted(seq),
                "array common_centroid requires two equal partitions of devices",
            )
        gap = nm(rule.get("gap", 1.9))
        _require(
            gap >= 500
            and len({(devices[n]["model"], devices[n]["size"], devices[n]["count"]) for n in seq}) == 1,
            "array needs identical units and at least 0.5 um horizontal gap",
        )
        for i, n in enumerate(seq):
            _require(
                n not in rows and n not in arrays and n not in hints.get("fixed", {}),
                "array conflicts with rows, order or fixed",
            )
            rows[n] = row + i // cols
            arrays[n] = (i % cols, gap)
    for rule in hints.get("row_pattern", []):
        _require(
            isinstance(rule, dict)
            and set(rule) == {"row", "pattern"}
            and isinstance(rule["pattern"], list)
            and type(rule["row"]) is int
            and rule["row"] >= 0,
            "row_pattern needs row and pattern",
        )
        seq = rule["pattern"]
        _require(all(isinstance(n, str) for n in seq), "invalid device name in pattern")
        counts = Counter(seq)
        _require(
            len(counts) == 2
            and counts.keys() <= devices.keys()
            and not used.intersection(seq)
            and not set(seq).intersection(arrays),
            "row_pattern needs two unused devices",
        )
        for n, count in counts.items():
            _require(rows.setdefault(n, rule["row"]) == rule["row"], "pattern conflicts with rows")
            _expand(devices[n], count)
        _require(
            len({(devices[n]["model"], devices[n]["size"]) for n in counts}) == 1,
            "row_pattern requires identical unit geometry",
        )
        used.update(seq)
        patterns.append(seq)
    for rule in hints.get("groups", []):
        _require(
            isinstance(rule, dict)
            and set(rule) == {"kind", "devices"}
            and rule["kind"] in ("common_centroid", "diff_pair", "current_mirror"),
            "groups need kind and devices",
        )
        pair = rule["devices"]
        _require(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(n, str) for n in pair)
            and len(set(pair)) == 2
            and set(pair) <= devices.keys()
            and not used.intersection(pair)
            and not set(pair).intersection(arrays),
            "expected two unused matched devices",
        )
        a, b = (devices[n] for n in pair)
        _require(
            a["model"] == b["model"]
            and a["size"] == b["size"]
            and a["count"] == b["count"]
            and rows.get(pair[0], 0) == rows.get(pair[1], 0),
            "matched devices need identical unit sizes, counts and row",
        )
        if a["count"] % 2:
            for d in [a, b]:
                _expand(d, 2 * d["count"])
        patterns.append([*pair, *reversed(pair)] * (a["count"] // 2))
        used.update(pair)
    auto = hints.get("common_centroid", True)
    _require(type(auto) is bool, "common_centroid must be boolean")
    reserved = set(hints.get("fixed", {})) | set(rows)
    for n, a in devices.items():
        if not auto or n in used or n in reserved or a["kind"] not in MOS:
            continue
        for m, b in devices.items():
            if m == n or m in used or m in reserved or not _match(a, b) or a["count"] != b["count"]:
                continue
            if a["count"] % 2:
                # A narrower PSP finger changes the electrical model even if
                # total W is preserved. Only split fingers on explicit opt-in.
                if "common_centroid" not in hints or a["size"][0] < 1 or nm(a["size"][0]) % 20:
                    continue
                for d in [a, b]:
                    _expand(d, 2 * d["count"])
            patterns.append([n, m, m, n] * (a["count"] // 2))
            used.update((n, m))
            break
    _require(sum(d["count"] for d in devices.values()) <= 256, "over 256 physical units")
    return rows, patterns, arrays


def _edit(hints, anchors, edits):
    _require(isinstance(edits, dict) and not set(edits) - {"move", "lock", "unlock"}, "invalid edits")
    locks = set(hints.get("locked", []))
    moves = edits.get("move", {})
    unlock = set(edits.get("unlock", []))
    _require(unlock <= locks and isinstance(moves, dict), "invalid unlock or move")
    locks -= unlock
    _require(not locks.intersection(moves), "unlock the device before moving it")
    for name, move in moves.items():
        _require(name in anchors and isinstance(move, dict), "unknown move target")
        if set(move) == {"dx", "dy"}:
            _require(all(type(d) in (float, int) for d in move.values()), "invalid translation")
            move = {k: anchors[name][k] + move["d" + k] for k in "xy"}
        _require(set(move) == {"x", "y"}, "move requires x/y or dx/dy")
        anchors[name] = {k: nm(v) / 1000 for k, v in move.items()}
    locks.update(edits.get("lock", []))
    _require(locks <= anchors.keys(), "unknown lock target")
    hints.update(fixed=anchors, locked=sorted(locks))


def floorplan(checked, profile, folder, hints, edits=None):
    hints = deepcopy(hints or {})
    _require(
        isinstance(hints, dict)
        and not set(hints)
        - {
            "rows",
            "order",
            "fixed",
            "locked",
            "row_pattern",
            "groups",
            "array",
            "common_centroid",
            "shared_diffusion",
            "routing_style",
            "shared_drain",
        },
        "unsupported hint, use rows/order/fixed/row_pattern/common_centroid/shared_diffusion",
    )
    _require(
        hints.get("routing_style", "compact") in ("compact", "reference"),
        "routing_style must be compact or reference",
    )
    for k in ("rows", "order", "fixed"):
        _require(isinstance(hints.get(k, {}), dict), f"{k} needs an object")
    for k in ("row_pattern", "groups", "array", "locked"):
        _require(isinstance(hints.get(k, []), list), f"{k} needs a list")
    _require(all(isinstance(n, str) for n in hints.get("locked", [])), "invalid locked names")
    if edits is not None:
        _require(
            isinstance(edits, dict)
            and isinstance(edits.get("move", {}), dict)
            and all(
                isinstance(edits.get(k, []), list) and all(isinstance(n, str) for n in edits.get(k, []))
                for k in ("lock", "unlock")
            ),
            "invalid move or lock",
        )
    share = hints.get("shared_diffusion", True)
    _require(type(share) is bool, "shared_diffusion must be boolean")
    devices, bodies = {}, set()
    for raw in checked["devices"]:
        n = raw["name"]
        _require(n not in devices, f"duplicate {n}")
        w, length_um, count = dimensions(raw)
        d = dict(
            raw,
            model=raw["model"].lower(),
            size=(w, length_um),
            count=count,
            nodes=[s.upper() for s in raw["nodes"]],
        )
        devices[n] = d
        if d["kind"] in ("res", "bjt", "nmos"):
            bodies.add(d["nodes"][0 if d["model"] == "pnpmpa" else -1])
    _require(devices and len(bodies) <= 1, "all substrate contacts must share one net")
    # At an HBT differential pair's tail, keep the high-impedance drain
    # on one diffusion. This also avoids dividing an emitter-connected
    # drain capacitance across multiple extracted FET terminals.
    emitters = Counter(d["nodes"][2] for d in devices.values() if d["model"].startswith("npn13g2"))
    inferred = [
        name
        for name, d in devices.items()
        if share and d["kind"] == "nmos" and d["count"] == 2 and emitters[d["nodes"][0]] == 2
    ]
    drains = hints.get("shared_drain", inferred)
    _require(
        isinstance(drains, list)
        and all(
            isinstance(n, str) and n in devices and devices[n]["kind"] in MOS and devices[n]["count"] >= 2
            for n in drains
        )
        and (not drains or share),
        "shared_drain requires repeated MOS units and shared diffusion",
    )
    fixed = hints.get("fixed", {})
    _require(
        set(fixed) <= devices.keys() and set(hints.get("locked", [])) <= fixed.keys(),
        "invalid fixed/locked device",
    )
    rows, patterns, arrays = _groups(devices, hints)
    groups = {name: seq for seq in patterns for name in seq}
    if "shared_drain" not in hints:
        drains = [n for n in drains if n not in groups]
    by_row, cache, counts = defaultdict(list), {}, Counter()
    # Fixed pitch in arrays is measured from the left boundary of each row.
    array_order = {n: i for i, n in enumerate(arrays)}
    done = set()
    order = {int(key): seq for key, seq in hints.get("order", {}).items()}
    for name in sorted(devices, key=lambda n: devices[n]["kind"]):
        by_row[rows.get(name, 0)].append(name)
    tiles, bands, y = [], [], 1500
    anchors = {}
    for row, names in sorted(by_row.items(), reverse=True):
        first = order.get(row, [])
        seq = first + [n for n in names if n not in first]
        seq.sort(key=lambda n: array_order.get(n, len(arrays)))
        if share and not order and not fixed and edits is None:
            # Pack neighbouring series devices when the intermediate diffusion
            # is private, preserving all logical source/drain connections.
            degrees = Counter(net for d in devices.values() for net in d["nodes"])
            for a, b in zip(seq, seq[1:]):
                if (
                    a in groups
                    or b in groups
                    or a in arrays
                    or b in arrays
                    or devices[a]["count"] != 1
                    or devices[b]["count"] != 1
                ):
                    continue
                common = _shared(devices[a], devices[b])
                if common:
                    net = devices[a]["nodes"][common[0]]
                    if degrees[net] == 2 and net not in {p.upper() for p in checked["metrics"]["ports"]}:
                        groups[a] = groups[b] = [a, b]
        band, x = [], 3800
        for name in seq:
            if name in done:
                continue
            if name in groups:
                name = groups[name][0]
            a = devices[name]
            members = groups.get(name, [name] * a["count"])
            _require(
                not set(members).intersection(drains) or len(set(members)) == 1,
                "shared_drain cannot override a matched group",
            )
            done.update(members)
            _require(
                not (set(members) - {name}).intersection(fixed), "fix only the first slot of a matched group"
            )
            if name in fixed:
                point = fixed[name]
                _require(isinstance(point, dict) and set(point) == {"x", "y"}, "fixed needs {x,y}")
                left, bottom = nm(point["x"]), nm(point["y"])
            else:
                left, bottom = x, y
            anchors[name] = {"x": left / 1000, "y": bottom / 1000}
            i = 0
            # Preserve identical pitch in a matched array. A lone B-B
            # merge in A-B-B-A would bias the cascode pair spacing.
            uniform = len(set(members)) == 1 or (
                len(members) % 2 == 0
                and all(
                    _shared(devices[left_name], devices[right_name])
                    for left_name, right_name in zip(members[::2], members[1::2])
                )
            )
            while i < len(members):
                d = devices[members[i]]
                common = None
                if share and uniform and i + 1 < len(members):
                    common = (0, 0) if name in drains else _shared(d, devices[members[i + 1]])
                take = 2 if common else 1
                key = d["model"], d["size"], take
                if key not in cache:
                    cache[key] = build(profile, d, take, folder / "pcells" / str(len(cache)))
                primitive = cache[key]
                units = []
                for n in members[i : i + take]:
                    units.append((devices[n], counts[n]))
                    counts[n] += 1
                tile = Tile(primitive, units, common, row)
                tile.x = left - tile.bounds.left
                tile.y = bottom - tile.bounds.bottom
                band.append(tile)
                left = tile.bounds.right + arrays.get(name, (0, 1900))[1]
                i += take
            x = max(x, left)
        nets = {net for t in band for d, _ in t.units for net in d["nodes"]}
        low, high = min(t.bounds.bottom for t in band), max(t.bounds.top for t in band)
        _require(not bands or low >= y - 500, "rows overlap or lack a routing channel")
        ordered = sorted(band, key=lambda t: t.bounds.left)
        for a, b in zip(ordered, ordered[1:]):
            _require(
                a.bounds.right + 500 <= b.bounds.left,
                "overlap or blocked vertical access, assign separate rows",
            )
        track = high + 900
        supply = set(profile.conventions["ground_names"] + profile.conventions["supply_names"])
        y = track + len(nets) * 1400 + len(nets & supply) * 1600 + 1600
        tiles.extend(band)
        bands.append((band, track))
    if edits is not None:
        _require(not arrays or not edits, "edit the array definition as a unit")
        if not arrays:
            # Preserve the complete group before freezing the remaining slots.
            aliases = {n: seq[0] for seq in patterns for n in seq}
            if patterns:
                hints["row_pattern"] = [dict(row=rows.get(seq[0], 0), pattern=seq) for seq in patterns]
                hints.pop("groups", None)
            mapped = deepcopy(edits)
            for key in ("lock", "unlock"):
                mapped[key] = [aliases.get(n, n) for n in edits.get(key, [])]
            moves = edits.get("move", {})
            _require(isinstance(moves, dict), "move must be an object")
            mapped["move"] = {aliases.get(n, n): v for n, v in moves.items()}
            _require(len(mapped["move"]) == len(moves), "move a rigid group once")
            _edit(hints, anchors, mapped)
            return floorplan(checked, profile, folder, hints)
    return tiles, bands, patterns, hints
