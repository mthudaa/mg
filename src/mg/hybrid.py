"""Technology-independent floorplanning. Geometry uses integer nanometres.

The mask adapter supplies transistor pitches, cuts and native passive shapes.
All decisions here use topology, geometry and routing capacity.
"""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from functools import partial
from itertools import product
from math import isfinite, log

import klayout.db as db

from mg.ihp_cells import nm

SIDES = ("left", "right", "top", "bottom")


def options(hints, devices):
    hybrid = hints.get("routing_style") == "hybrid" or hints.get("placement_style") == "hybrid"
    allowed = {"routing_style", "pitch_delta_nm", "placement_order"}
    if hybrid:
        allowed.update(
            {
                "placement_style",
                "target_aspect_ratio",
                "groups",
                "passive_placement",
                "rf_macros",
                "input_landing_nm",
                "composition_pins",
                "resistor_matching",
            }
        )
    if hybrid:
        allowed.add("isolation")
        if hints.get("isolation", "auto") not in ("auto", "dnwell", "unified_dnwell"):
            raise ValueError("Invalid hybrid isolation")
    if set(hints) - allowed or hints.get("placement_style", "hybrid") != "hybrid":
        raise ValueError("Unsupported Unified placement or routing option")
    if not hybrid:
        return
    resistor_matching = hints.get("resistor_matching", "auto")
    if resistor_matching not in ("auto", "series", "matched", "off"):
        raise ValueError("resistor_matching must be auto, series, matched or off")
    ratio = hints.get("target_aspect_ratio", 1)
    if type(ratio) not in (int, float) or not isfinite(ratio) or not 0.1 <= ratio <= 10:
        raise ValueError("target_aspect_ratio requires a width/height ratio between 0.1 and 10")
    if resistor_matching in ("series", "matched") and not any(d["kind"] == "res" for d in devices):
        raise ValueError("Matching requires resistor instances")
    policy = hints.get("passive_placement", {})
    if (
        not isinstance(policy, dict)
        or set(policy) - {"allowed_regions", "mode"}
        or policy.get("mode", "peripheral") != "peripheral"
    ):
        raise ValueError("Expected peripheral placement with allowed_regions")
    sides = policy.get("allowed_regions", list(SIDES))
    if (
        not isinstance(sides, list)
        or not sides
        or any(s not in SIDES for s in sides)
        or len(set(sides)) != len(sides)
    ):
        raise ValueError("allowed_regions requires unique peripheral sides")
    groups = hints.get("groups", [])
    if not isinstance(groups, list):
        raise ValueError("groups must be a list")
    names = {d["name"].lower(): d["name"] for d in devices}
    kinds = {d["name"]: d["kind"] for d in devices}
    mos_groups = []
    matrix_shapes = {}
    used = set()
    constraints = []
    for g in groups:
        if (
            not isinstance(g, dict)
            or set(g) - {"members", "region", "matching", "rows", "cols"}
            or not isinstance(g.get("members"), list)
            or not g["members"]
        ):
            raise ValueError("Expected a nonempty passive group")
        members = []
        for key in g["members"]:
            if not isinstance(key, str) or key.lower() not in names or key.lower() in used:
                raise ValueError("Unknown or repeated group member")
            used.add(key.lower())
            members.append(names[key.lower()])
        if g.get("region") not in [None, *sides] or g.get("matching") not in (
            None,
            "common_centroid",
        ):
            raise ValueError("Invalid group region or matching rule")
        member_kinds = {kinds[n] for n in members}
        if "rows" in g or "cols" in g:
            if member_kinds != {"cap"} or not g.get("matching") or not all(
                type(g.get(key)) is int and g[key] > 0 for key in ("rows", "cols")
            ):
                raise ValueError("rows and cols require an explicit capacitor centroid group")
            matrix_shapes[frozenset(members)] = (g["rows"], g["cols"])
        if member_kinds & {"nmos", "pmos"}:
            if len(member_kinds) != 1 or len(members) < 2 or g.get("region") or not g.get("matching"):
                raise ValueError("MOS groups require one polarity, common_centroid and no peripheral region")
            mos_groups.append(members)
            continue
        constraints.append((members, g.get("region"), bool(g.get("matching"))))
    extensions = hints.get("input_landing_nm", {})
    if not isinstance(extensions, dict) or any(
        type(v) is not int or v < 0 or v > 1800 or v % 10 for v in extensions.values()
    ):
        raise ValueError("Input landing extensions require 0..1800 nm on a 10 nm grid")
    return dict(
        ratio=ratio,
        sides=sides,
        groups=constraints,
        matrix_shapes=matrix_shapes,
        mos_groups=mos_groups,
        extensions=extensions,
        composition="composition_pins" in hints,
        resistor_matching=resistor_matching,
    )


def electrical_levels(devices, vdd, vss):
    """BFS over conducting terminals only. Never propagate distance through gates."""
    edges = defaultdict(set)
    mos = [d for d in devices if d["kind"] in ("nmos", "pmos")]
    for dev in mos:
        d, _, s, _ = dev["nodes"]
        edges[d].add(s)
        edges[s].add(d)

    def distances(rail, stop):
        dist = {rail: 0}
        q = deque([rail])
        while q:
            node = q.popleft()
            for other in edges[node] - dist.keys():
                if other != stop:
                    dist[other] = dist[node] + 1
                    q.append(other)
        return dist

    low, high = distances(vss, vdd), distances(vdd, vss)
    result = {}
    for dev in mos:
        d, _, s, _ = dev["nodes"]
        b = min(low.get(n, len(mos) + 1) for n in (d, s))
        t = min(high.get(n, len(mos) + 1) for n in (d, s))
        result[dev["name"]] = round((b - t) / max(1, b + t), 6)
    return result


@dataclass
class Band:
    kind: str
    items: list
    width: int
    height: int
    nets: tuple
    level: float = 0
    edge: str = ""
    below: tuple = ()
    plate_clearance: int = 0
    input_offset: int = 0
    dummy_pitch: int = 0
    inward: int = 0
    tandem: int = 0
    supply: str = ""
    # Signed M3 escape offsets, indexed by physical tile and electrode.
    escapes: tuple = ()
    exit_edge: str = ""

    @property
    def escape(self):
        if self.kind in ("nmos", "pmos"):
            return 1700
        return max(950, self.plate_clearance)

    @property
    def offset(self):
        """Distance to the first unit from the bottom of the reserved band."""
        if self.inward:
            if self.inward > 0 or self.tandem == -1:
                return 0
            return 3500 + len(self.nets) * 1150
        if self.input_offset:
            return self.input_offset
        if self.edge:
            return self.escape + (len(self.below) - 1) * 1000 if self.below else 0
        if self.kind in ("nmos", "pmos"):
            return 0
        return self.span - self.height - 2000

    @property
    def span(self):
        if self.inward:
            if self.tandem == -1:
                return self.height + (1700 if self.inward > 0 else 0)
            if self.inward < 0:
                return self.offset + self.height + (1700 if self.tandem else 0)
            return self.height + 3500 + len(self.nets) * 1150
        if self.edge:
            # The lower row consumes the gap. No track or body strap is
            # allocated between the two rows of the same centroid.
            gap = 1100 if self.kind in ("nmos", "pmos") else 1300
            if self.edge in ("bottom", "inner"):
                return self.offset + self.height + gap
            return self.offset + self.height + self.escape + 1500 + (len(self.nets) - len(self.below)) * 1000
        # Device, contact escape, horizontal channel, well boundary clearance.
        margin = 4900 if self.kind not in ("nmos", "pmos") else 3350
        return self.height + margin + len(self.nets) * 1150


def _tile(tile, delta):
    length = nm(tile[0]["size"][1])
    if tile[0].get("paired_escape"):
        # Two M3 tracks beside each other pass through the reflected row.
        reach = max(1270, length // 2 + 550, tile[0]["paired_escape"])
        pitch = 2 * reach + delta
        return pitch, reach, 2 * reach + (pitch if len(tile) == 2 else 0) + 1780
    if tile[0].get("compact_gap_nm"):
        # Contact escape on M3 limits pitch even for short gates. Adjacent
        # islands include the adapter gap outside two 250 nm end caps.
        pitch = max(1860, length + 1100) + delta
        pitch += (-pitch) % 20
        reach = max(930, length // 2 + 550)
        clearance = 500 + tile[0]["compact_gap_nm"]
        return pitch, reach, 2 * reach + (pitch if len(tile) == 2 else 0) + clearance
    pitch = max(2200, length + 1600) + delta
    pitch += (-pitch) % 20
    reach = max(1100, length // 2 + 600)
    return pitch, reach, 2 * reach + (pitch if len(tile) == 2 else 0) + 2000


def _stitch(previous, tile):
    """Only two adjacent, identical-footprint pairs may share an outer drain."""
    return (
        len(previous) == len(tile) == 2
        and not tile[0].get("paired_escape")
        and "compact_gap_nm" in tile[0]
        and previous[1]["nodes"][0] == tile[0]["nodes"][0]
    )


def _bundle(members, pattern, delta, level):
    """Share common-source pairs while preserving the reflected coordinates."""
    names = tuple(members)
    devices = {
        k: dict(d, matched=names, compact_gap_nm=d.get("island_gap_nm", 600)) for k, d in members.items()
    }
    first = next(iter(devices.values()))
    share = len({d["nodes"][2:] for d in devices.values()}) == 1
    nets = tuple(dict.fromkeys(net for d in devices.values() for net in d["nodes"][:3]))
    for i, row in enumerate(pattern):
        # An odd row needs a singleton. Put it on opposite edges in the
        # reflected rows. A single odd band must stay symmetric by itself.
        if share and len(row) % 2 and len(pattern) == 1:
            tiles = [(devices[k],) for k in row]
        else:
            step = 2 if share else 1
            reflect = i == 1 and len(row) % 2
            sequence = row[::-1] if reflect else row
            tiles = [tuple(devices[k] for k in sequence[j : j + step]) for j in range(0, len(sequence), step)]
            if reflect:
                tiles = [t[::-1] for t in tiles[::-1]]
        if len(pattern) == 2:
            edge = "top" if i else "bottom"
            below = () if i else nets
        else:
            # A single ABBA strip sends gates up and conduction nets down.
            gates = {d["nodes"][1] for d in devices.values()}
            edge = "split"
            below = tuple(n for n in nets if n not in gates)
        width = sum(_tile(t, delta)[2] for t in tiles)
        for left, right in zip(tiles, tiles[1:]):
            if _stitch(left, right):
                width -= 500 + right[0]["compact_gap_nm"]
        yield Band(
            first["kind"],
            tiles,
            width,
            nm(first["size"][0]),
            nets,
            level,
            edge,
            below,
        )


def _active(groups, weights, delta, limit, plans=()):
    from mg.unified_layout import units

    rows = []
    for kind in ("nmos", "pmos"):
        by_level = defaultdict(list)
        remaining = {d["name"]: d for d in groups.get(kind, [])}
        bundles = defaultdict(list)
        for plan in plans:
            if "grid" not in plan or plan["members"][0] not in remaining:
                continue
            names = plan["members"]
            level = sum(weights[n] for n in names) / len(names)
            members = {n: remaining.pop(n) for n in names}
            bundles[level].extend(_bundle(members, plan["grid"], delta, level))
        for dev in remaining.values():
            by_level[weights[dev["name"]]].append(dev)
        for level in sorted(by_level.keys() | bundles.keys()):
            rows.extend(bundles[level])
            devices = by_level[level]
            blocks = []
            # Keep reflected AB/BA pairs intact when folding. A shared source
            # stripe or a matched pair is an indivisible placement unit.
            # Symmetric cascodes can have different sources. Keep the two
            # active islands separate even when their gate nets coincide.
            by_gate = defaultdict(list)
            for d in devices:
                by_gate[d["nodes"][1], d["size"]].append(d)
            independent = set()
            for (_, size), pair in by_gate.items():
                if len(pair) != 2 or size[2] % 2:
                    continue
                left, right = pair
                if left["nodes"][0] == right["nodes"][0] or left["nodes"][2] == right["nodes"][2]:
                    continue
                names = tuple(sorted(d["name"] for d in pair))
                independent.update(names)
                # Annotate copies only. No GDS diffusion is shared across nets.
                left_tile, right_tile = [(dict(d, matched=names),) for d in pair]
                blocks.extend(
                    (names, [left_tile, right_tile, right_tile, left_tile]) for _ in range(size[2] // 2)
                )
            for tile in units([d for d in devices if d["name"] not in independent]):
                names = tuple(sorted(d["name"] for d in tile))
                if len(set(names)) == 2 and blocks and blocks[-1][0] == names and len(blocks[-1][1]) == 1:
                    blocks[-1][1].append(tile)
                else:
                    blocks.append((names, [tile]))
            chunks = [[]]
            width = 0
            for _, block in blocks:
                w = sum(_tile(t, delta)[2] for t in block)
                if w > limit and len(block) > 1:
                    # AB / BA consumes a matched pair of equal-pitch rows.
                    if not chunks[-1]:
                        chunks.pop()
                    half = len(block) // 2
                    chunks.extend((block[:half], block[half:], []))
                    width = 0
                    continue
                if width and width + w > limit:
                    chunks.append([])
                    width = 0
                chunks[-1].extend(block)
                width += w
            for chunk in chunks:
                if not chunk:
                    continue
                nets = tuple(dict.fromkeys(n for tile in chunk for d in tile for n in d["nodes"][:3]))
                rows.append(
                    Band(
                        kind,
                        chunk,
                        sum(_tile(t, delta)[2] for t in chunk),
                        max(nm(t[0]["size"][0]) for t in chunk),
                        nets,
                        level,
                    )
                )
    return rows


def _measure(rows):
    return max((r.width for r in rows), default=0), sum(r.span for r in rows)


def _score(w, h, ratio):
    return w * h * (1 + 0.38 * abs(log(w / h / ratio)))


def _choose_active(groups, weights, delta, ratio, margin, plans=(), *, power=False):
    candidates = {}
    for limit in (7500, 14000, 21000, 28000, 40000, 55000, 80000, 120000, float("inf")):
        rows = _active(groups, weights, delta, limit, plans)
        w, h = _measure(rows)
        candidates[w, h] = rows
    if power and not plans:
        # Equal row widths align the distributed supply feeds. Include
        # balanced folds missed by the coarse geometric width sweep.
        longest = max(candidates.values(), key=lambda rows: _measure(rows)[0])
        if len(longest) == 1:
            row = longest[0]
            pitch = _tile(row.items[0], delta)[2]
            for count in {len(rows) for rows in candidates.values()}:
                limit = ((len(row.items) + count - 1) // count) * pitch
                rows = _active(groups, weights, delta, limit, plans)
                candidates[_measure(rows)] = rows

    def cost(dimensions):
        w, h = dimensions
        area = _score(w + margin, h + 9000, ratio)
        if not power:
            return area
        # Distributed bus delay grows quadratically with span. Penalise
        # incomplete rows which cannot reuse an aligned vertical feed.
        rows = candidates[dimensions]
        unused = 1 - sum(r.width for r in rows) / (len(rows) * w)
        return area * (1 + unused) + 0.18 * w ** 2

    best = min(candidates, key=cost)
    return candidates[best], len(candidates)


def _face_channel(rows, rail, direction, delta):
    """Face an entire boundary group into the circuit, including mirrored rows."""
    outer = rows[0]
    paired = outer.edge in ("bottom", "top")
    group = rows[:2] if paired else rows[:1]
    for band in group:
        band.inward = direction
        band.supply = rail
        band.below = band.nets if direction < 0 else ()
        band.input_offset = 0
    if not paired:
        return
    # Pair sources only when both rows have the same tile boundaries.
    # For an odd number of fingers a singleton at opposite ends breaks
    # alignment. Use equal single-finger islands in that case.
    singles = any(len(tile) == 1 for band in group for tile in band.items)
    shared = len({d["nodes"][1:3] for b in group for t in b.items for d in t}) == 1
    for i, band in enumerate(group):
        band.tandem = 1 if i else -1
        if singles:
            band.items = [(d,) for tile in band.items for d in tile]
        for tile in band.items:
            for d in tile:
                d["paired_escape"] = 1270 if shared else 1740
        if band.dummy_pitch:
            band.dummy_pitch += 400
        band.width = sum(_tile(t, delta)[2] for t in band.items) + 2 * band.dummy_pitch


def _external_sources(row):
    """For one folded symmetric MOS, share the signal and expose both supply ends."""
    if not row.supply or row.edge or len(row.items) != 1:
        return
    tile = row.items[0]
    if len(tile) != 2 or tile[0]["name"] != tile[1]["name"]:
        return
    drain, gate, source, bulk = tile[0]["nodes"]
    if drain != source and source == bulk == row.supply:
        row.items = [tuple(dict(d, nodes=(source, gate, drain, bulk), swapped=True) for d in tile)]


def _active_row(a, row, cx, y, index, body_y, delta, counts, partners, drop):
    x = cx - row.width // 2
    if row.dummy_pitch:
        for side, dev in ((-1, row.items[0][0]), (1, row.items[-1][-1])):
            dx = (row.width - row.dummy_pitch) // 2
            a.edge_dummy(
                dev,
                cx + side * dx,
                y,
                index,
                side,
                body_y,
                None,
                down=dev["nodes"][1] in row.below,
            )
        x += row.dummy_pitch
    previous = ()
    right_uid = None
    for tile in row.items:
        join_left = _stitch(previous, tile)
        if join_left:
            x -= 500 + tile[0]["compact_gap_nm"]
        pitch, reach, span = _tile(tile, delta)
        c = x + span // 2
        unit = {dev["name"]: counts[dev["name"]] for dev in tile}
        d, gy = a.row(
            tile,
            c,
            y,
            index,
            pitch,
            unit,
            body_y,
            clearance=reach,
            lower=row.below,
            join_left=join_left,
        )
        for side, dev in zip((-1, 1), tile):
            counts[dev["name"]] += 1
            if join_left and side == -1:
                current_uid = f"{dev['name']}[{unit[dev['name']]}]"
                a.shared.append(
                    dict(
                        members=[right_uid, current_uid],
                        net=dev["nodes"][0],
                        center_nm=[c - d, y],
                    )
                )
                # Split the two overlapping 250 nm active end caps at the
                # shared contact, so device boxes meet at the actual seam.
                a.devices[right_uid]["w"] -= 0.25
                a.devices[current_uid]["w"] -= 0.25
                a.devices[current_uid]["x"] += 0.25
            else:
                drop(dev["nodes"][0], c + side * d, y)
            drop(
                dev["nodes"][1],
                c + (side * pitch // 2 if len(tile) == 2 else 0),
                y - gy if dev["nodes"][1] in row.below else y + gy,
            )
        drop(tile[0]["nodes"][2], c if len(tile) == 2 else c + d, y)
        names = tuple(dev["name"] for dev in tile)
        if tile[0].get("matched"):
            partners[tile[0]["matched"]][index].extend(names)
        elif len(set(names)) == 2:
            partners[tuple(sorted(names))][index].extend(names)
        previous = tile
        right = tile[-1]["name"]
        right_uid = f"{right}[{counts[right] - 1}]"
        x += span


def _matching(a, partners, counts):
    results = []
    for names, patterns in partners.items():
        grid = list(patterns.values())
        centers = []
        for name in names:
            points = [a.devices[f"{name}[{i}]"]["center_nm"] for i in range(counts[name])]
            centers.append([sum(v) / len(points) for v in zip(*points)])
        if any(center != centers[0] for center in centers):
            raise ValueError(f"Centroid mismatch on {names}")
        results.append(
            dict(
                devices=list(names),
                grid=grid,
                pattern=sum(grid, []),
                centroids_nm=centers,
                common_centroid=True,
            )
        )
    return results


def _input_pairs(active, devices, ports):
    # Only dedicated inputs of a common-source pair occupying an entire
    # band are eligible for symmetric local escapes without global spines.
    users = defaultdict(set)
    for d in devices:
        for n in d["nodes"]:
            users[n].add(d["name"])
    pairs = {}
    for row in active:
        units = [d for tile in row.items for d in tile]
        if len(units) not in (2, 4):
            continue
        first, second = units[:2]
        left, right = first["nodes"], second["nodes"]
        if (
            first["size"] != second["size"]
            or left[2:] != right[2:]
            or left[0] == right[0]
            or left[1] == right[1]
            or first["size"][2] * 2 != len(units)
        ):
            continue
        if len(units) == 4 and (units[2:] != [second, first] or first["size"][1] > 1.6):
            continue
        if all(
            d["nodes"][1] in ports
            and users[d["nodes"][1]] == {d["name"]}
            and d["nodes"].count(d["nodes"][1]) == 1
            for d in units
        ):
            pairs[id(row)] = (left[1], right[1])
    return pairs


def _escape_inputs(a, pair, drops, cx, half, y, *, downward=False, standalone=False):
    # In an ABBA row the inner net has a shorter M2 span. Use its saved
    # length for two equal M3 extensions. Both pins share the same axis.
    tracks = {}
    first = sorted(drops[pair[0]])
    second = sorted(drops[pair[1]])
    step = (first[-1][0] - second[-1][0]) // 2 if len(first) == 2 else 0
    for i, net in enumerate(pair):
        yy = y - i * step if downward else y + i * step
        px = cx + (1 if i else -1) * half
        xs = [px]
        for x, py in drops[net]:
            xs.append(x)
            a.wire(net, 3, x, py, yy)
            a.join(net, 2, x, yy, single=True)
        a.wire(net, 2, min(xs), yy, max(xs))
        a.join(net, 2, px, yy, single=True)
        a.pin(net, px, yy)
        # Standalone arrays have space beyond the end dummy. Widen the
        # landing there to balance coupling to the substrate loop without
        # adding signal path length, vias or extending into the supply rail.
        extra = a.hybrid["extensions"].get(net, 0)
        if extra:
            widen = 10 * (extra // 36) if standalone else 10 * (extra // 80) if downward else 0
            a.pad(a.t.metals[3], px, yy, 400 + widen, 400 + extra)
        tracks[net] = yy
    return tracks


def _spines(active, banks, nets, ports, pins, vdd, vss):
    """Use one vertical M3 spine for a net spanning bands. A second is
    required only if the same net enters the core from both sides."""
    needs = defaultdict(set)
    for side in ("left", "right"):
        for row in banks[side]:
            for net in row.nets:
                needs[net].add(side)
    hits = Counter(n for row in active for n in row.nets)
    trunks = {"left": [], "right": []}
    for n in nets:
        if not needs[n]:
            if n in (vss, vdd) or n in ports or "B" in pins[n]:
                side = "left" if pins[n] == {"G"} or n == vss else "right"
            elif hits[n] > 1:
                side = min(trunks, key=lambda s: len(trunks[s]))
            else:
                continue
            needs[n].add(side)
        for side in trunks:
            if side in needs[n]:
                trunks[side].append(n)
    return trunks


def _power_banks(devices, ports, vdd, vss):
    """Find wide parallel pass banks from their actual conduction paths."""
    banks = Counter()
    for d in devices:
        if d["kind"] not in ("pmos", "nmos"):
            continue
        drain, gate, source, bulk = d["nodes"]
        if drain in (vdd, vss):
            source, drain = drain, source
        if source in (vdd, vss) and drain in ports and drain not in (vdd, vss):
            width, length, count = d["size"]
            banks[drain, source, gate, bulk, d["model"], length] += nm(width) * count
    # Geometry heuristic only. An EM/current-density limit requires a load spec.
    return {n for key, total in banks.items() if total >= 384000 for n in key[:2]}


def _trunk_offsets(trunks, wide):
    offset = 0
    result = {}
    for net in trunks:
        extra = 3150 if net in wide else 0
        result[net] = 2300 + offset + extra
        offset += 1150 + 2 * extra
    return result, offset


def _guard_bounds(devices, tech, gate_ys):
    """Use physical device edges and local contacts. No global wire coordinates."""
    box = db.Box()
    for d in devices:
        x, y = nm(d["x"]), nm(d["y"])
        box += db.Box(x, y, x + nm(d["w"]), y + nm(d["h"]))
    if box.empty():
        raise ValueError("Empty local guard group")
    if not gate_ys:
        # Keep the entire implant outside the capacitor footprint. A
        # resistor may have its own implant with an additional spacing rule.
        margin = 260 + tech.enclosure
        if any(d["kind"] == "res" for d in devices):
            margin = tech.resistor_guard_nm
        return box, box.enlarged(margin)
    side = tech.active_guard_nm
    end = max(side, tech.poly_guard_nm)
    bottom = min(box.bottom - end, min(gate_ys) - (tech.gate_guard_nm - 730))
    top = max(box.top + end, max(gate_ys) + (tech.gate_guard_nm - 730))
    return box, db.Box(box.left - side, bottom, box.right + side, top)


def _guard_tap_y(metal, box, x, target, preferred):
    """Find the nearest clear M2 path from a side ring to its power spine."""
    # Reserve a 230 nm half-pad plus 420 nm spacing along the whole strap.
    for distance in range(0, box.height() + 1, 100):
        for y in (preferred - distance, preferred + distance):
            if not box.bottom + 300 <= y <= box.top - 300:
                continue
            path = db.Box(x, y, target, y).enlarged(650)
            if (db.Region(path) & metal).is_empty():
                return y
    raise ValueError("No clear M2 tap for the peripheral resistor guard")


def _device_guards(a, blocks, spine, attach, vdd, vss):
    """Contact each local body at its side, outside the active island."""
    gates = {uid[:-2]: y for uid, _, _, _, y in a.terminals if uid.endswith(".G")}
    body_points = {}
    substrate = None
    wells = []

    def connect(net, box, y, *, well=False, perimeter=False, resistor=False, collar=False):
        a.ring(net, box, well, perimeter=perimeter, collar=collar)
        side = next(s for s in spine if net in spine[s])
        x = box.left if side == "left" else box.right
        target = spine[side][net]
        if a.domains or (resistor and (target > box.right if side == "left" else target < box.left)):
            x = min((box.left, box.right), key=lambda edge: abs(edge - target))
            layer = a.layout.layer(*a.t.metals[2])
            y = _guard_tap_y(db.Region(a.cell.begin_shapes_rec(layer)), box, x, target, y)
        a.join(net, 1, x, y, single=True)
        a.wire(net, 2, x, y, attach(net, side, y))
        return x, y

    for rows in blocks:
        group = {k: d for k, d in a.devices.items() if d["row"] in rows}
        kind = next(iter(group.values()))["kind"]
        device, ring = _guard_bounds(group.values(), a.t, [gates[k] for k in group if k in gates])
        net = vdd if kind == "pmos" else vss
        if any(d.get("dual_gate") for d in group.values()):
            ring = db.Box(ring.left, device.bottom - a.t.gate_guard_nm,
                          ring.right, device.top + a.t.gate_guard_nm)
        if a.domains:
            bodies = {d["terminals"]["B"] for d in group.values()}
            if len(bodies) != 1:
                raise ValueError("A guarded block cannot contain multiple body voltages")
            net = bodies.pop()
        y = min(d["center_nm"][1] for d in group.values())
        contact = connect(net, ring, y, well=kind == "pmos", resistor=kind == "res")
        a.rings[-1].update(
            scope="devices",
            polarity=kind,
            rows=sorted(rows),
            device_bounds_nm=[device.left, device.bottom, device.right, device.top],
        )
        if kind == "pmos":
            wells.append(ring)
        elif kind == "nmos" and net != vss:
            from mg.body_domains import surround
            substrate = surround(a, ring, net, vdd, vss, connect)
        elif kind == "nmos" or substrate is None:
            substrate = contact
        for k, dev in group.items():
            body_points[k] = contact
            if dev.get("dummy") and kind in ("nmos", "pmos"):
                # Local M1 end strap to the body loop. Never connect a
                # dummy to the signal diffusion of the neighbouring unit.
                x, y = dev["center_nm"]
                edge = ring.left if x < ring.center().x else ring.right
                a.put(a.t.metals[1], db.Box(min(x, edge), y - 200, max(x, edge), y + 200))

    # Adjacent PMOS banks have the same well bias. Continue that well
    # across the narrower shared span without extending either M1 loop.
    # Leave distant, independently tapped wells separate. Running a large
    # resistive well under a routing channel adds unnecessary coupling.
    for lower, upper in zip(wells, wells[1:]):
        if a.domains:
            continue
        if upper.bottom - lower.top >= 2 * 850 + 2000:
            continue
        left, right = max(lower.left, upper.left), min(lower.right, upper.right)
        if left < right:
            a.put(a.t.nwell, db.Box(left - 850, lower.top, right + 850, upper.bottom))

    if substrate is None:
        # A PMOS-only bank still needs a VSS substrate pickup outside N-well.
        # On SG13 the adapter slots the tap to avoid an unintended PNP.
        well = db.Box()
        for ring in wells:
            well += ring
        outer = well.enlarged(a.t.substrate_guard_nm)
        substrate = connect(vss, outer, well.top, perimeter=True)
        a.rings[-1]["scope"] = "substrate"

    for i, (uid, net, layer, x, y) in enumerate(a.terminals):
        name, _, terminal = uid.rpartition(".")
        if terminal == "B" and name in gates:
            x, y = body_points[name]
        elif terminal == "BN" and (x, y) == (650, 650):
            x, y = body_points.get(name, substrate)
        else:
            continue
        a.terminals[i] = (uid, net, layer, x, y)


def _column_spans(points, track):
    """One continuous M3 run per x coordinate, retaining all device vias."""
    spans = {}
    for x, y in points:
        lo, hi = spans.get(x, (track, track))
        spans[x] = min(lo, y), max(hi, y)
    return spans


def _extend_supply_columns(a, feeds, rail_y, local_drops):
    """Carry the edge feed through aligned supply contacts of folded rows.

    Only extend an existing stripe. Check the completed M3 geometry, including
    pin pads, on both sides of the candidate and stop at unrelated metal.
    """
    layer = a.layout.layer(*a.t.metals[3])
    for net, y_rail in rail_y.items():
        if not feeds[net]:
            continue
        rows = defaultdict(set)
        for uid, n, _, x, y in a.terminals:
            if n == net and uid.endswith((".D", ".S")) and not a.devices[uid[:-2]].get("dummy"):
                rows[x].add(y)
        for x in sorted({x for x, _ in feeds[net]}):
            served = [y for px, y in feeds[net] if px == x]
            if len(rows[x]) <= len(served):
                continue
            start = max(served, key=lambda y: abs(y - y_rail))
            # Every signal is an obstacle. Supply pads on this column can
            # be merged only where a supply terminal physically exists.
            metal = db.Region(a.cell.begin_shapes_rec(layer)).merged()
            contacts = db.Region()
            for y in rows[x]:
                contacts.insert(db.Box(x - 1, y - 1, x + 1, y + 1))
            other = metal.not_interacting(contacts)
            for y in sorted(rows[x] - set(served), key=lambda yy: abs(yy - start)):
                track = db.Box(x, start, x, y).enlarged(700)
                if not (db.Region(track) & other).is_empty():
                    break
                # A wider power stripe can cover an earlier local drop.
                # Replace only the fully contained rectangle and its length.
                # Its existing via stacks must remain in the cell.
                bottom, top = sorted((start, y))
                for (lo, hi), (route, shape) in list(local_drops[net, x].items()):
                    if bottom <= lo <= hi <= top:
                        shape.delete()
                        a.routes.remove(route)
                        a.length[net][3] -= hi - lo
                        del local_drops[net, x][lo, hi]
                a.wire(net, 3, x, start, y, 300)
                feeds[net].add((x, y))
                start = y


def _vertical_trims(a):
    """Reclaim slack between rigid MOS blocks using the routed trial, in nm."""
    channels = a.floorplan["channels"]
    extensions = a.hybrid["extensions"]
    windows = []
    for ring in a.rings:
        rows = ring.get("rows", ())
        if not rows or channels[rows[0]]["region"] != "center":
            continue
        _, bottom, _, top = ring["device_bounds_nm"]
        _, lo, _, hi = ring["bounds_nm"]
        # Include every horizontal track, even a single-point via landing.
        # Balanced input pins can project well past the nominal track pitch.
        for i in rows:
            for net, y in channels[i]["tracks_nm"].items():
                extra = extensions.get(net, 0)
                lo, hi = min(lo, y - extra), max(hi, y + extra)
        windows.append((rows[0], bottom, top, lo, hi))
    trims = {}
    for lower, upper in zip(windows, windows[1:]):
        index, bottom, _, lo, _ = upper
        _, _, top, _, hi = lower
        # Bridges move with the first PMOS band. Keep the adapter's guard
        # clearance and at least one pitch for facing pin pads and vias.
        lo = min(lo, a.floorplan["bridges_nm"].get(index, lo))
        spare = min(lo - hi - 1500, bottom - top - 2 * a.t.gate_guard_nm - 2000)
        if spare >= 20:
            trims[index] = spare // 20 * 20
    return trims


def draw(a, groups, extras, profile, folder, ports, pins, vdd, vss, delta):
    """Route each level locally on M2 and reserve M3 spines around the core."""
    policy = a.hybrid
    if not a.domains and not extras and a.ordering["method"] == "connectivity" and vdd:
        n, p = groups.get("nmos", []), groups.get("pmos", [])
        if len(n) == len(p) == 1 and n[0]["size"][2] == p[0]["size"][2] == 1:
            terminals = n[0]["nodes"][::2]
            if (
                terminals == p[0]["nodes"][::2]
                and len(set(terminals)) == 2
                and not set(terminals) & {vdd, vss}
                and all(d["nodes"][1] not in {*terminals, vdd, vss} for d in n + p)
            ):
                from mg.unified_groups import draw_columns

                return draw_columns(
                    a,
                    ([((n[0],), (p[0],))], set(terminals)),
                    set(ports.values()),
                    vdd,
                    vss,
                    delta,
                )
    devices = [d for row in groups.values() for d in row] + extras
    for group in groups.values():
        for device in group:
            device["island_gap_nm"] = a.t.island_gap_nm
    from mg import resistor_array

    arrays, pending = resistor_array.select(devices, ports.values(), vss, vdd, policy)
    policy = dict(policy, groups=pending)
    if len(arrays) == 1 and (
        len(arrays[0]["parents"]) if "parents" in arrays[0] else sum(map(len, arrays[0]["segments"]))
    ) == len(devices):
        dims, match, _ = resistor_array.draw(
            a, arrays[0], profile, folder, vss, standalone=set(ports.values())
        )
        return dims, ["res"] * len(match["grid"]), [match], []
    weights = electrical_levels(devices, vdd, vss)
    if a.domains:
        from mg.body_domains import partition
        partition(groups, weights, policy["plans"], vdd, vss)
    nets = list(dict.fromkeys(n for d in devices for n in d["nodes"]))
    for rail in (vss, vdd):
        if rail and rail not in nets:
            nets.append(rail)
    wide = _power_banks(devices, set(ports.values()), vdd, vss)
    active, trials = _choose_active(
        groups,
        weights,
        delta,
        policy["ratio"],
        9000 + 1100 * len(nets),
        policy.get("plans", ()),
        power=bool(wide) and len(devices) == 1,
    )
    # Keep the functional centroid fixed. Only reserve the two edge
    # footprints once the folding search has chosen the actual rows.
    for row in active:
        if row.edge:
            first = row.items[0][0]
            row.dummy_pitch = nm(first["size"][1]) + 2 * a.t.gap + a.t.island_gap_nm
            row.width += 2 * row.dummy_pitch
    banks = {side: [] for side in SIDES}
    passive_matches = []
    if extras:
        banks, passive_matches = _periphery(a, extras, profile, folder, active, policy, vss, arrays)
    # A two-terminal series resistor and shunt capacitor need a grounded
    # shield between input and output, including across bank boundaries.
    if not active and len(extras) == 2 and {d["kind"] for d in extras} == {"cap", "res"}:
        resistor = next(d for d in extras if d["kind"] == "res")
        cap = next(d for d in extras if d["kind"] == "cap")
        series, shunt = set(resistor["nodes"][:2]), set(cap["nodes"][:2])
        if vss in shunt and vss not in series and len(series - shunt) == len(series & shunt) == 1:
            shield = (*sorted(series - shunt), vss, *sorted(series & shunt))
            for rows in banks.values():
                for row in rows:
                    if row.kind in ("res", "res_array"):
                        row.nets = shield
            nets = list(shield)
    pairs = _input_pairs(active, devices, set(ports.values()))
    for i, row in enumerate(active):
        if row.edge != "split" or id(row) not in pairs:
            continue
        if i + 1 == len(active) or active[i + 1].kind != row.kind:
            # The upper tap runs across the last active row. Escape both
            # sensitive gates away from that tap to reduce asymmetric coupling.
            row.below = pairs[id(row)]
            row.input_offset = 2500 + _tile(row.items[0], delta)[0] // 2
    # An explicit standalone matching primitive keeps its two-sided pin
    # interface. Circuit rails, in contrast, terminate at active diffusion.
    power_rows = bool(active) and not (
        policy["mos_groups"]
        and not extras
        and all(r.edge for r in active)
        and len({r.kind for r in active}) == 1
    )
    if power_rows:
        if active[0].kind == "nmos" and active[0].items[0][0]["nodes"][3] == vss:
            _face_channel(active, vss, 1, delta)
        if active[-1].kind == "pmos" and vdd and active[-1].items[0][0]["nodes"][3] == vdd:
            _face_channel(active[::-1], vdd, -1, delta)
    if a.domains:
        for row in active:
            _external_sources(row)
    render = partial(
        _render,
        active=active,
        banks=banks,
        extras=extras,
        pairs=pairs,
        passive_matches=passive_matches,
        power_rows=power_rows,
        trials=trials,
        nets=nets,
        ports=ports,
        pins=pins,
        vdd=vdd,
        vss=vss,
        delta=delta,
        wide=wide,
    )
    trims = {}
    if power_rows and len(active) > 1 and not a.domains:
        # Reuse native tiles and MOS channels. Only the final array is
        # emitted, so wires, guards, pins and extraction all use one grid.
        from mg.unified_layout import Array

        trial = Array(a.t, "channel_trial")
        trial.hybrid, trial.deep = policy, a.deep
        trial.channels = a.channels
        trial.ordering = dict(a.ordering)
        render(trial, {})
        trims = _vertical_trims(trial)
    return render(a, trims)


def _signal_direction(net, pins, active, extras):
    """Infer analog macro pin direction from device usage and passive endpoints."""
    if not active and extras and all(d["kind"] == "cap" for d in extras):
        return "INOUT"
    if not active and any(d["kind"] == "res" and net in d["nodes"] for d in extras):
        is_loaded = any(d["kind"] == "cap" and net in d["nodes"] for d in extras)
        return "OUTPUT" if is_loaded else "INPUT"
    if pins[net] == {"G"}:
        return "INPUT"
    return "INOUT" if "S" in pins[net] else "OUTPUT"


def _draw_signal_spines(a, spine, taps, wide):
    """Span the extreme taps, using a landing pad for a single tap."""
    for (net, side), positions in taps.items():
        x = spine[side][net]
        low, high = min(positions), max(positions)
        if low == high:
            a.pad(a.t.metals[3], x, low, 2700 if net in wide else 260, 260)
            continue
        if net in wide:
            a.pad(a.t.metals[3], x, (low + high) // 2, 2700, (high - low) // 2 + 230)
        a.wire(net, 3, x, low, high)


def _draw_supply_pins(a, spine, taps, rail_y, wide, *, vdd, vss, width, height, core_edges, local_guards):
    """Connect supply spines and assign physical pins after all rows are routed."""
    policy = a.hybrid
    x0, x1 = core_edges
    for net, use, y in ((vss, "GROUND", 650), (vdd, "POWER", height - 2400)):
        if not net:
            continue
        side = next(s for s in spine if net in spine[s])
        x = spine[side][net]
        ys = taps[net, side]
        if net in rail_y:
            y = rail_y[net]
            # Keep the M3 bar inside the power spines. This leaves the
            # vertical signal spines free to reach peripheral passives.
            endpoints = [x0 - 900, x1 + 900]
            if len({vss, vdd} & set(spine[side])) > 1:
                # A side passive can put both supply spines on the
                # same edge. Cross the nearer one on the other layer.
                end = endpoints[0 if side == "left" else 1]
                a.wire(net, 2, x, y, end)
                for px in (x, end):
                    a.join(net, 2, px, y)
            else:
                endpoints.append(x)
            low, high = min(endpoints), max(endpoints)
            if net in wide and ys:
                # Keep the external load pin on the wide vertical trunk.
                a.pin(net, x, sorted(ys)[len(ys) // 2], "INOUT", use, 2700)
            else:
                a.pin(net, (low + high) // 2, y, "INOUT", use, (high - low) // 2)
            a.pad(a.t.metals[3], (low + high) // 2, y, (high - low) // 2, 600)
        elif net in wide and ys:
            a.pin(net, x, sorted(ys)[len(ys) // 2], "INOUT", use, 2700)
            a.pad(a.t.metals[3], width // 2, y, width // 2 - 650, 400)
        elif local_guards and policy.get("composition"):
            # No active bank on this edge. Terminate the spine directly
            # at the composition feed instead of drawing an unused bar.
            a.pin(net, x, y, "INOUT", use)
        else:
            a.pin(net, width // 2, y, "INOUT", use, width // 2 - 650)
            # A passive bank has no diffusion feeds. Check the M3 spine
            # landing and the pin centre as two access points on the same bar.
            if local_guards and x != width // 2:
                a.terminals.append((net + ".rail_feed", net, 3, x, y))
        ys.append(y)
        if net == vss and not local_guards:
            if net in rail_y:
                a.wire(net, 3, x, y, 650)
                y = 650
            for level in (1, 2):
                a.join(net, level, x, y, horizontal=True)


def _render(
    a,
    trims,
    *,
    active,
    banks,
    extras,
    pairs,
    passive_matches,
    power_rows,
    trials,
    nets,
    ports,
    pins,
    vdd,
    vss,
    delta,
    wide,
):
    """Draw one placement trial in nm, routing rows before the shared spines."""
    policy = a.hybrid
    core = banks["bottom"] + active + banks["top"]
    # Preserve the full passive-to-well seam and isolation frame.
    seam = 3200 if banks["bottom"] and active else 0
    reclaimed = sum(trims.values())
    cw, ch = _measure(core)
    split = 1200 if any(r.kind == "nmos" for r in active) and any(r.kind == "pmos" for r in active) else 0
    top_seam = 3500 if banks["top"] and active else 0
    gaps = {}
    if a.domains:
        from mg.body_domains import spacing
        gaps = spacing(active, vss)
        split += sum(gaps.values())
    ch += seam + split + top_seam - reclaimed
    cw = max(cw, 6000)
    lw, lh = _measure(banks["left"])
    rw, rh = _measure(banks["right"])
    local = {n for pair in pairs.values() for n in pair}
    trunks = _spines(
        core,
        banks,
        [n for n in nets if n not in local],
        set(ports.values()),
        pins,
        vdd,
        vss,
    )
    if power_rows:
        for side in trunks.values():
            side.sort(key=lambda net: net not in (vss, vdd))
    left, left_span = _trunk_offsets(trunks["left"], wide)
    right, right_span = _trunk_offsets(trunks["right"], wide)
    # A compact array has a local contacted guard, independent of bus count.
    # Deep well isolation retains its separate substrate frame.
    standalone = (bool(active) and not extras and all(r.edge for r in active)) or (
        not active
        and len(passive_matches) == 1
        and sum("dummy_of" not in t.device for r in passive_matches[0] for t in r.items) == len(extras)
    )
    local_guards = power_rows or any(r.edge for r in active) or (standalone and bool(passive_matches))
    trim = bool(standalone and local_guards)
    side_margin = 7200 if a.domains else 3450 if trim else 4800
    x0 = lw + side_margin + left_span
    cx = x0 + cw // 2
    x1 = x0 + cw
    width = x1 + side_margin + rw + right_span
    bridges = [n for n in nets if all(n in side for side in trunks.values())]
    bridge_space = 1150 * len(bridges) if power_rows else 0
    ch += bridge_space
    body = max(lh, rh, ch)
    origin = (3500 if power_rows else 2350) if trim else 4900
    if trim and any(r.input_offset for r in active):
        # Reserve the largest balanced input landing below the gate pin.
        # The supply rail is on M3, independent of the M1 device guard.
        origin = 3700
    headroom = (3500 if power_rows else 3100) if trim else 5500
    height = body + origin + headroom + 1150 * len(bridges) - bridge_space
    rail_y = {}
    feeds = defaultdict(set)
    supply_drops = defaultdict(list)
    local_drops = defaultdict(dict)
    bridge_rows = {}
    bridge_base = body + origin + 400
    spine = {
        "left": {n: x0 - dx for n, dx in left.items()},
        "right": {n: x1 + dx for n, dx in right.items()},
    }
    if a.domains:
        for side, nets_at_side in spine.items():
            for name in nets_at_side:
                nets_at_side[name] += -3500 if side == "left" else 3500
    taps = defaultdict(list)
    channels = []
    counts = Counter()
    partners = defaultdict(lambda: defaultdict(list))
    blocks = []
    if not local_guards:
        a.ring(vss, db.Box(650, 650, width - 650, height - 650), perimeter=True)

    def attach(net, side, y, layer=2):
        x = spine[side][net]
        taps[net, side].append(y)
        if net in wide:
            # A continuous landing across nine cuts avoids a single via
            # carrying the aggregate current of all fingers on this row.
            step = a.t.via[min(layer, 3) - 1] + 320
            for k in range(-4, 5):
                a.join(net, min(layer, 3), x + step * k, y, single=True)
            a.pad(a.t.metals[layer], x, y, 4 * step + 230, 230)
        else:
            a.join(net, min(layer, 3), x, y, single=True)
        return x

    # No peripheral M4 escapes in a MOS-only bank. Reinforce the long
    # horizontal buses there, keeping the existing M2 / M3 access pattern.
    mesh = bool(wide) and not extras and not a.domains and not any(r.edge for r in active)
    # A metal strap connects both ends of a tall gate without changing
    # channel geometry. Restrict it to single-device, aligned power banks.
    dual_gate = mesh and len(a.ordering["sequence"]) == 1 and all(r.height >= 3000 for r in active)
    reinforced = 0

    def via(net, x, y, layer=1):
        for i in range(layer, 3):
            a.join(net, i, x, y, single=True)
        drops[net].append((x, y))

    roles = []
    for location, rows, center in (
        ("center", core, cx),
        ("left", banks["left"], 2400 + lw // 2),
        ("right", banks["right"], width - 2400 - rw // 2),
    ):
        y0 = (
            origin
            + (
                (
                    body
                    - _measure(rows)[1]
                    - (seam + split + top_seam + bridge_space - reclaimed if location == "center" else 0)
                )
                // 20
            )
            * 10
        )
        bases = []
        for row in rows:
            if location == "center":
                y0 -= trims.get(len(bases), 0)
            if (
                bridge_space
                and location == "center"
                and row is next((r for r in active if r.kind == "pmos"), None)
            ):
                bridge_base = y0
                bridge_rows[len(bases)] = y0
                y0 += bridge_space
            if top_seam and row is banks["top"][0]:
                y0 += top_seam
            if location == "center" and seam and len(bases) == len(banks["bottom"]):
                y0 += seam
            if row.kind == "pmos" and bases and rows[len(bases) - 1].kind == "nmos":
                y0 += split - sum(gaps.values())
            y0 += gaps.get(len(bases), 0)
            bases.append(y0)
            y0 += row.span
        if location == "center" and power_rows:
            for row, base in zip(rows, bases):
                if row.inward and row.tandem != 1:
                    # The exterior gates face inward. The body loop follows
                    # the active envelope locally or the full isolated bank.
                    margin = max(a.t.active_guard_nm, a.t.poly_guard_nm) if local_guards else 2100
                    if local_guards and not a.t.local:
                        # The S/D contact flare can extend past the channel.
                        margin += max(0, 250 - row.height // 2)
                    top = row.inward < 0
                    body_y = base + row.offset + (row.height + margin if top else -margin)
                    rail_y[row.supply] = a.supply_y(body_y, top, half=600)
        bodies = {}
        for kind, net in (("nmos", vss), ("pmos", vdd)):
            selected = [i for i, r in enumerate(rows) if r.kind == kind]
            if not selected:
                continue
            if local_guards:
                bodies[kind] = 0  # Body terminal coordinates resolved after placement.
                continue
            bottom = bases[selected[0]] - 2100
            last = rows[selected[-1]]
            top = bases[selected[-1]] + last.offset + last.height + 2100
            a.ring(net, db.Box(x0 - 800, bottom, x1 + 800, top), kind == "pmos")
            if top - bottom > 28000:
                for i in selected[1:]:
                    if rows[i].edge == "top":
                        continue
                    _body_strap(a, x0 - 800, x1 + 800, bases[i] - 2100, kind == "pmos")
            bodies[kind] = bottom
            side = next(s for s in spine if net in spine[s])
            x = x0 - 800 if side == "left" else x1 + 800
            a.join(net, 1, x, bottom, single=True)
            a.wire(net, 2, x, bottom, attach(net, side, bottom))
        matrix_drops = _place_matrices(a, rows, bases, center, len(roles))
        previous_drops = {}
        pending = defaultdict(list)
        for row, base in zip(rows, bases):
            drops = defaultdict(list)
            index = len(roles)
            roles.append(row.kind)
            # A lone side resistor can be tens of microns away from the
            # core substrate pickup. Give it a local VSS loop when its
            # own side has a dedicated return spine.
            side_bulk = (
                location != "center"
                and len(rows) == 1
                and row.kind == "res"
                and vss in spine[location]
                and sum(vss in side for side in spine.values()) == 1
            )
            if local_guards and row.kind != "res_array" and (row.kind in bodies or not active or side_bulk):
                if row.edge in ("top", "inner"):
                    blocks[-1].append(index)
                else:
                    blocks.append([index])
            base += row.offset
            if row.kind in bodies:

                def launch(net, x, y):
                    reinforce = (mesh and net in wide) or (a.domains and net in (vss, vdd))
                    if reinforce and row.height >= 1200 and y == base + row.height // 2:
                        # Distribute M1-to-M3 contact along the entire diffusion.
                        pitch = max(a.t.via[:2]) + 340
                        pairs = 1 + (row.height - 460 - pitch) // (2 * pitch)
                        reach = (2 * pairs - 1) * pitch // 2
                        a.pad(a.t.metals[1], x, y, 230, reach + 230)
                        for level in (1, 2):
                            for dy in range(-reach, reach + 1, pitch):
                                a.join(net, level, x, y + dy, single=True)
                            a.pad(a.t.metals[level + 1], x, y, 230, reach + 230)
                        if net == row.supply:
                            supply_drops[net].append((x, y))
                            feeds[net].add((x, y))
                        else:
                            drops[net].append((x, y))
                        return
                    if not row.inward:
                        # Parallel cuts on interior supply diffusions. Keep
                        # the local gate landing and short fingers compact.
                        if (
                            power_rows
                            and net in (vss, vdd)
                            and row.height >= 1200
                            and y == base + row.height // 2
                        ):
                            for level in (1, 2):
                                a.join(net, level, x, y)
                            drops[net].append((x, y))
                            return
                        return via(net, x, y)
                    powered = net == row.supply
                    if not powered and a.t.local and y == base + row.height // 2:
                        # Keep the 460 nm signal via inside the bank boundary.
                        y += row.inward * max(0, 230 - row.height // 2)
                    shift = 0
                    if row.tandem and not powered:
                        # Mirrored signal diffusions need independent tracks.
                        # Equal common-gate columns can share a straight riser.
                        if y == base + row.height // 2 or row.items[0][0]["paired_escape"] > 1270:
                            shift = row.tandem * 430
                    # Short diffusion stripes accept the same two cuts
                    # across the finger without projecting into the ring.
                    double = powered and y == base + row.height // 2
                    across = double and row.height < 1200
                    a.join(net, 1, x, y, single=not double, horizontal=across)
                    if shift:
                        a.wire(net, 2, x, y, x + shift)
                    x += shift
                    a.join(net, 2, x, y, single=not double, horizontal=across)
                    if powered:
                        supply_drops[net].append((x, y))
                        if double:
                            feeds[net].add((x, y))
                    elif row.tandem:
                        pending[net].append((x, y))
                    else:
                        drops[net].append((x, y))

                if dual_gate and not row.inward:
                    # A boundary row must keep the supply channel empty.
                    # Do not mutate devices shared by multiple folded rows.
                    row.items = [tuple(dict(dev, dual_gate=True) for dev in tile)
                                 for tile in row.items]
                _active_row(
                    a,
                    row,
                    center,
                    base + row.height // 2,
                    index,
                    bodies[row.kind],
                    delta,
                    counts,
                    partners,
                    launch,
                )
                if row.tandem and (row.tandem == row.inward):
                    drops = pending
                    pending = defaultdict(list)
            elif row.escapes:
                drops = matrix_drops[id(row)]
            else:
                _place_passives(a, row, center, base, index, via)
            if row.edge == "inner" and not row.escapes:
                # An identical parallel bank needs one riser per electrode
                # column. Reuse the lower outside bus instead of adding a
                # horizontal channel between every pair of adjacent rows.
                if drops.keys() != previous_drops.keys():
                    raise ValueError("Incompatible parallel passive rows")
                for net, points in drops.items():
                    for (x, y), (px, py) in zip(points, previous_drops[net], strict=True):
                        if x != px:
                            raise ValueError("Misaligned passive column")
                        a.wire(net, 3, x, py, y)
            previous_drops = drops
            tracks = {}
            route_base = base
            if row.tandem and row.inward < 0 and row.tandem == -1:
                route_base = base - 1700 - row.height
            if id(row) in pairs and (not row.tandem or drops):
                tracks = _escape_inputs(
                    a,
                    pairs[id(row)],
                    drops,
                    center,
                    row.width // 2 + (550 if row.edge else 0),
                    route_base - 2500
                    if row.input_offset or row.inward < 0
                    else route_base + row.height + 2500,
                    downward=bool(row.input_offset or row.inward < 0),
                    standalone=trim and not power_rows,
                )
            bottom = route_base - row.escape
            if tracks and row.inward < 0:
                bottom = min(tracks.values()) - 1150
            upper = base + row.height + row.escape
            if tracks and not row.input_offset:
                upper = max(tracks.values()) + 1000
            for n in row.nets:
                if n in tracks or row.edge == "inner":
                    continue
                points = drops[n]
                if not points:
                    continue
                xs = {px for px, py in points}
                side = next(
                    (s for s in spine if n in spine[s] and location in ("center", s)),
                    None,
                )
                if not side and len(points) == 1:
                    a.length.setdefault(n, Counter())
                    continue
                if row.inward:
                    if row.inward < 0:
                        y = bottom
                        bottom -= 1150
                    else:
                        y = upper
                        upper += 1150
                elif row.edge:
                    if n in row.below:
                        y = bottom
                        bottom -= 1000
                    else:
                        y = upper
                        upper += 1000
                elif tracks:
                    y = max(tracks.values()) + 1150
                else:
                    y = base + (row.height + 1850 if row.kind in bodies else 900 - row.offset)
                layer = 2 if location == "center" else 4
                tracks[n] = y
                if side:
                    xs.add(attach(n, side, y, layer))
                for x, (lo, hi) in _column_spans(points, y).items():
                    handle = a.wire(n, 3, x, lo, hi)
                    if n in wide:
                        local_drops[n, x][lo, hi] = handle
                    a.join(n, min(layer, 3), x, y, single=True)
                if mesh and len(xs) > 1:
                    for x in xs:
                        if side and x == spine[side][n] and n in wide:
                            pitch = a.t.via[2] + 320
                            for k in range(-4, 5):
                                a.join(n, 3, x + k * pitch, y, single=True)
                            a.pad(a.t.metals[4], x, y, 4 * pitch + 230, 230)
                        else:
                            a.join(n, 3, x, y, single=True)
                    a.wire(n, 4, min(xs), y, max(xs), 370)
                    reinforced += 1
                if len(xs) > 1:
                    half = 410 if n in wide and layer == 2 and row.kind in bodies else 230
                    a.wire(n, layer, min(xs), y, max(xs), half)
            channel = dict(row=index, region=location, level=row.level, tracks_nm=tracks)
            if row.inward:
                channel["inward"] = row.inward
            if row.edge:
                channel.update(edge=row.edge, unit_y_nm=[base, base + row.height])
            channels.append(channel)
    for net, points in supply_drops.items():
        for x, (lo, hi) in _column_spans(points, rail_y[net]).items():
            a.wire(net, 3, x, lo, hi, 300)
    if local_guards:
        _device_guards(a, blocks, spine, attach, vdd, vss)
    for i, n in enumerate(bridges):
        y = bridge_base + i * 1150
        a.wire(n, 2, attach(n, "left", y), y, attach(n, "right", y))

    _draw_supply_pins(
        a,
        spine,
        taps,
        rail_y,
        wide,
        vdd=vdd,
        vss=vss,
        width=width,
        height=height,
        core_edges=(x0, x1),
        local_guards=local_guards,
    )
    _draw_signal_spines(a, spine, taps, wide)
    for n in ports.values():
        if n in (vdd, vss) or n in local:
            continue
        side = next(s for s in spine if n in spine[s])
        ys = taps[n, side]
        if not ys:
            raise ValueError("Missing terminal on " + n)
        direction = _signal_direction(n, pins, active, extras)
        a.pin(n, spine[side][n], sorted(ys)[len(ys) // 2], direction)
    _extend_supply_columns(a, feeds, {n: y for n, y in rail_y.items() if n in wide}, local_drops)
    a.ordering.update(structure="weighted_channels", axis_nm=cx)
    a.floorplan = dict(
        strategy="weighted_channels",
        channels=channels,
        bridges_nm=bridge_rows,
        vertical_compaction_nm=reclaimed,
        trim_before_row_nm=trims,
        power_rails={
            net: dict(
                y_nm=y,
                direct_feeds=len(feeds[net]),
                half_width_nm=600,
                use="POWER" if net == vdd else "GROUND",
            )
            for net, y in rail_y.items()
        },
        spines_nm=spine,
        power_banks=sorted(wide),
        parallel_m4_buses=reinforced,
        guard_scope="devices" if local_guards else "perimeter",
        target_aspect_ratio=policy["ratio"],
        core_candidates=trials,
        regions={side: [[d.name for d in row.items] for row in rows] for side, rows in banks.items()},
    )
    from mg.unified_groups import _pair_lengths

    return (
        (width, height),
        roles,
        _matching(a, partners, counts)
        + _passive_matching(a, passive_matches)
        + getattr(a, "series_matches", []),
        [_pair_lengths(a, pair) for pair in pairs.values()],
    )


@dataclass
class Native:
    name: str
    device: dict
    tile: object
    box: object
    access: list


def _native(a, dev, profile, folder, index):
    """Reuse the verified native masks and local terminal escapes, including
    well labels. A terminal on the global substrate is never translated."""
    from mg.unified_layout import Array, passive_bank

    tile = Array(a.t, "passive")
    access = []

    def drop(net, x, y, layer=1):
        access.append((net, x, y, layer))

    passive_bank(tile, [dev], profile, folder, 0, 0, drop, first=index)
    box = tile.cell.bbox()
    for _, x, y, _ in access:
        box += db.Box(x - 250, y - 250, x + 250, y + 250)
    return Native(dev["name"], dev, tile, box, access)


def _place_passives(a, row, center, base, index, via):
    pitch = row.width // len(row.items)
    for i, t in enumerate(row.items):
        tx = center - row.width // 2 + i * pitch + pitch // 2 - t.box.center().x
        ty = base - t.box.bottom
        tr = db.Trans(tx, ty)
        for layer in t.tile.layout.layer_indexes():
            info = t.tile.layout.get_info(layer)
            dest = a.cell.shapes(a.layout.layer(info))
            for shape in t.tile.cell.shapes(layer).each():
                dest.insert(shape, tr)
        if row.kind == "res_array":
            from mg.resistor_array import transfer

            transfer(a, t.tile, index, tx, ty)
        if "dummy_of" in t.device:
            a.dummies.append(
                {
                    "name": t.name,
                    "kind": t.device["kind"],
                    "model": t.device["model"],
                    "net": t.device["nodes"][0],
                    "for": t.device["dummy_of"],
                }
            )
        for uid, d in t.tile.devices.items():
            cx, cy = d["center_nm"]
            a.devices[uid] = dict(
                d,
                row=index,
                x=d["x"] + tx / 1000,
                y=d["y"] + ty / 1000,
                center_nm=[cx + tx, cy + ty],
                dummy=d.get("dummy", False) or "dummy_of" in t.device,
            )
        for key, net, metal, x, y in t.tile.terminals:
            if key.endswith(".BN") and (x, y) == (650, 650):
                a.terminals.append((key, net, metal, x, y))
            else:
                a.terminals.append((key, net, metal, x + tx, y + ty))
        for route in t.tile.routes:
            coords = {k: [route[k][0] + tx, route[k][1] + ty] for k in ("start_nm", "end_nm")}
            a.routes.append(dict(route, **coords))
        a.vias.update(t.tile.vias)
        for net, counts in t.tile.length.items():
            a.length[net].update(counts)
        for net, x, y, layer in t.access:
            via(net, x + tx, y + ty, layer)


def _plan_matrix_escapes(bands, pitch, tech):
    """Each half exits toward the closest edge, with one M3 lane per column net."""
    count = len(bands[0].items)
    # The M3 pad extends 0.8 um beyond each low-stack MIM access.
    spacing = 1600 if tech.local else 1400 if bands[0].plate_clearance else 1200
    split = (len(bands) + 1) // 2
    extra = 0
    for side in (bands[:split], bands[split:][::-1]):
        edge = side[0]
        lanes = defaultdict(dict)
        first_net = {}
        nets = {}
        for row in side:
            offsets = []
            row.exit_edge = edge.edge
            for column, tile in enumerate(row.items):
                for net, x, _, _ in tile.access:
                    direction = -1 if x < tile.box.center().x else 1
                    key = column, direction
                    options = lanes[key]
                    # A riser on the original pin track may only cross
                    # consecutive contacts belonging to the same net.
                    if not options and first_net.setdefault(key, net) == net:
                        lane = 0
                    else:
                        lane = options.setdefault(net, len(options) + 1)
                    offsets.append(direction * lane * spacing)
                    nets[net] = None
            row.escapes = tuple(offsets)
            row.nets = ()
        edge.nets = tuple(nets)
        for column in range(count - 1):
            extra = max(extra, len(lanes[column, 1]) + len(lanes[column + 1, -1]))
    for row in bands:
        row.width = (pitch + extra * spacing) * count
    bands[0].below = bands[0].nets


def _place_matrices(a, rows, bases, center, first_index):
    """Collect all internal contacts before routing the two exterior buses."""
    endpoints = {}
    lower = upper = None
    for index, (row, base) in enumerate(zip(rows, bases, strict=True)):
        if not row.escapes:
            continue
        if row.edge == "bottom":
            lower, upper = defaultdict(list), defaultdict(list)
        target = lower if row.exit_edge == "bottom" else upper
        offsets = iter(row.escapes)

        def contact(net, x, y, layer):
            shift = next(offsets)
            if not shift:
                for level in range(layer, 3):
                    a.join(net, level, x, y, single=True)
            else:
                # Use M4 over low-stack capacitors, M2 under high stacks.
                horizontal = 4 if row.plate_clearance else 2
                # SKY130's native MIM has a four-cut M2/M3 landing. Reuse
                # its M2 pad instead of inserting a conflicting central cut.
                start = 2 if a.t.local and layer == 3 else layer
                for level in range(min(start, horizontal), max(start, horizontal)):
                    a.join(net, level, x, y, single=True)
                a.wire(net, horizontal, x, y, x + shift)
                a.join(net, min(3, horizontal), x + shift, y, single=True)
            target[net].append((x + shift, y))

        _place_passives(a, row, center, base + row.offset, first_index + index, contact)
        endpoints[id(row)] = target if row.edge != "inner" else {}
    return endpoints


def _passive_grid(tiles, strict):
    # Classify equal units by their ordered electrical terminals. Reflect the
    # second half so every class has the same geometric centroid in 1D or 2D.
    classes = defaultdict(list)
    for t in tiles:
        classes[t.device["nodes"]].append(t)
    odd = [key for key, v in classes.items() if len(v) % 2]
    if len(odd) > 1 or len(classes) == 1:
        if strict:
            raise ValueError("Common centroid needs distinct unit groups and at most one odd count")
        return tiles, False
    first, second = [], []
    for members in classes.values():
        first.extend(members[: len(members) // 2])
        second.extend(members[len(members) - len(members) // 2 :])
    middle = [classes[odd[0]][len(classes[odd[0]]) // 2]] if odd else []
    return first + middle + second[::-1], True


def _periphery(a, extras, profile, folder, active, policy, vss, arrays=()):
    from mg import resistor_array
    from mg.unified_layout import Array

    # A string is one rigid bank. Only taps and substrate need an external channel.
    taken = {d["name"] for plan in arrays for chain in plan["segments"] for d, _, _ in chain}
    taken.update(d["name"] for plan in arrays for d in plan.get("parents", []))
    tiles = {
        d["name"]: _native(a, d, profile, folder, i) for i, d in enumerate(extras) if d["name"] not in taken
    }

    from mg.centroid import capacitor_key

    unitless = "unitless" in (profile.data.get("units") or "")

    def signature(t):
        d = t.device
        if d["kind"] == "cap":
            key = capacitor_key(d, unitless)
            if key:
                return ("cap", key)
        return d["kind"], d["model"], tuple(sorted(d["params"].items()))

    def extract(names):
        return [tiles.pop(n) for n in names]

    clusters = [(extract(names), side, strict) for names, side, strict in policy["groups"]]
    common_plates = {}
    for bank in policy.get("capacitor_banks", ()):
        if bank["status"] == "NOT AVAILABLE":
            continue
        switched = extract(bank["members"])
        common_plates[len(clusters)] = switched[0].device["nodes"][bank["plate_index"]]
        clusters.append((switched, None, True))
        if bank["termination"]:
            clusters.append((extract(bank["termination"]), None, False))
    automatic = defaultdict(list)
    for tile in tiles.values():
        key = signature(tile)
        # Identical geometry alone cannot establish capacitor matching intent.
        if tile.device["kind"] == "cap":
            key = key, tile.device["nodes"]
        automatic[key].append(tile)
    clusters.extend((items, None, False) for items in automatic.values())
    for i, plan in enumerate(arrays):
        tile = Array(a.t, f"string_{i}")
        dims, tile.series_match, access = resistor_array.draw(tile, plan, profile, folder, vss, index=i)
        label = plan["segments"][0][0][0]["name"]
        device = dict(kind="res_array", nodes=tuple(net for net, *_ in access), params={}, model="series")
        clusters.append(
            ([Native(label, device, tile, db.Box(0, 0, *dims), access)], plan.get("region"), False)
        )
    cw, ch = _measure(active)
    # Bound the search even when every resistor has a different value.
    candidates = [(0, {side: [] for side in SIDES}, [], 0)]
    dummy_index = len(extras)
    for cluster_idx, (members, fixed, strict) in enumerate(clusters):
        if len({signature(t) for t in members}) != 1:
            raise ValueError("A passive group must use identical physical units")
        ordered, matched = _passive_grid(members, strict)
        required_cols = None
        matrix = False

        def make_dummy(row, side):
            nonlocal dummy_index
            parent = members[0].device
            name = f"XDUMMY_P{cluster_idx}_{row}_{side}"
            dummy = dict(parent, name=name, dummy_of=parent["name"], nodes=(vss,) * len(parent["nodes"]))
            unit = _native(a, dummy, profile, folder, dummy_index)
            dummy_index += 1
            return unit

        if matched and (strict or len(members) >= 6) and members[0].device["kind"] in ("res", "cap"):
            from mg.centroid import capacitor_grid, grid

            classes = defaultdict(list)
            for t in members:
                classes[t.device["nodes"]].append(t)
            cells = list(classes.values())
            counts = [len(c) for c in cells]
            if members[0].device["kind"] == "cap":
                shape = policy.get("matrix_shapes", {}).get(frozenset(t.name for t in members), ())
                pattern = capacitor_grid(counts, *shape)
                matrix = len(pattern) > 2
            else:
                pattern = grid(counts)
            required_cols = len(pattern[0])
            ordered = [
                cells[i].pop(0) if i is not None else make_dummy(y, f"F{x}")
                for y, row in enumerate(pattern) for x, i in enumerate(row)
            ]
        compact = len(members) > 1 and members[0].device["kind"] in ("res", "cap")
        parallel = len({t.device["nodes"] for t in members}) == 1
        pitch = max(t.box.width() for t in ordered) + (1300 if compact else 5000)
        pitch += (-pitch) % 20
        height = max(t.box.height() for t in ordered)
        variants = []
        n = len(ordered)
        dummies = {}
        if compact and matched:
            # The native cell and its local accesses are identical to those
            # of a functional unit. Both plates/ends are tied to substrate.
            row_count = n // required_cols if required_cols else 2
            for row_idx, side in product(range(row_count), ("L", "R")):
                dummies[row_idx, side] = make_dummy(row_idx, side)
        for cols in range(1, n + 1):
            if n % cols or (required_cols and required_cols != cols):
                continue
            if compact and not parallel and not matrix and n // cols > 2:
                continue
            bands = []
            for start in range(0, n, cols):
                part = ordered[start : start + cols]
                if dummies:
                    part = [dummies[start // cols, "L"], *part, dummies[start // cols, "R"]]
                nets = tuple(dict.fromkeys(net for tile in part for net, *_ in tile.access))
                bands.append(Band(part[0].device["kind"], part, pitch * len(part), height, nets))
            if members[0].device["kind"] == "res_array":
                bands[0].edge = "top"
            # A low-level MIM bottom plate needs 1.2 µm of free space
            # to unrelated metal, measured from the edge of the wire.
            mask = a.t.mim_m2m3_plate
            if compact and mask and ordered[0].tile.cell.shapes(ordered[0].tile.layout.layer(*mask)).size():
                for band in bands:
                    band.plate_clearance = 1500
            if compact and len(bands) >= 2:
                lo, hi = bands[0], bands[-1]
                for band in bands[1:-1]:
                    band.edge = "inner"
                lo.edge, hi.edge = "bottom", "top"
                lo.below = lo.nets
                if matrix:
                    _plan_matrix_escapes(bands, pitch, a.t)
            elif compact and len(bands) == 1:
                band = bands[0]
                band.edge = "split"
                band.below = band.nets[::2]
                if cluster_idx in common_plates:
                    # Keep the sensitive common plate away from the bit buses.
                    band.below = tuple(n for n in band.nets if n != common_plates[cluster_idx])

            variants.append(bands)
        trials = []
        for (_, banks, patterns, wire), rows, side in product(
            candidates, variants, [fixed] if fixed else policy["sides"]
        ):
            new = {**banks, side: banks[side] + rows}
            w, h = _measure(new["bottom"] + active + new["top"])
            lw, lh = _measure(new["left"])
            rw, rh = _measure(new["right"])
            width = max(w, 6000) + lw + rw + 18000
            total = max(h, lh, rh) + 10400
            # Estimate distance from the peripheral channel to each connected
            # active row, before committing to a side or a column count.
            length = wire
            y = 0
            related = {net for row in rows for net in row.nets}
            for r in active:
                y += r.span
                distance = {
                    "left": abs(y - lh),
                    "right": abs(y - rh),
                    "top": ch - y,
                    "bottom": y,
                }[side]
                length += len(related.intersection(r.nets)) * (distance + cw // 2)
            # A wide array stacked over the core lengthens every horizontal
            # breakout, including both power feeds and body straps.
            if side in ("top", "bottom"):
                extension = max(0, w - cw)
                length += extension * sum(len(r.nets) for r in active) // 2
            cost = _score(width, total, policy["ratio"]) + length * 12000
            trials.append((cost, new, patterns + ([rows] if matched else []), length))
        candidates = sorted(trials, key=lambda v: v[0])[:32]
    _, banks, patterns, _ = candidates[0]
    return banks, patterns


def _passive_matching(a, patterns):
    result = []
    for rows in patterns:
        classes = defaultdict(list)
        grid = []
        for row in rows:
            functional = [t for t in row.items if "dummy_of" not in t.device]
            sites = row.items[1:-1] if "dummy_of" in row.items[0].device else row.items
            grid.append([t.name if "dummy_of" not in t.device else None for t in sites])
            for t in functional:
                classes[t.device["nodes"]].append(t.name)
        centers = []
        for names in classes.values():
            points = [a.devices[name + "[0]"]["center_nm"] for name in names]
            centers.append([sum(v) / len(points) for v in zip(*points)])
        if any(c != centers[0] for c in centers):
            raise ValueError("Passive centroid mismatch")
        names = [name for line in grid for name in line if name is not None]
        if not names:
            raise ValueError("Centroid group contains no functional units")
        result.append(
            dict(
                devices=names,
                grid=grid,
                pattern=names,
                rows=len(grid),
                cols=len(grid[0]),
                filler_units=sum(line.count(None) for line in grid),
                edge_dummies=sum(len(row.items) - len(line) for row, line in zip(rows, grid)),
                centroids_nm=centers,
                common_centroid=True,
                unit_groups=list(classes.values()),
            )
        )
    return result


def _body_strap(a, left, right, y, well):
    # Carry the body loop through long arrays, under the signal tracks.
    for layer, half in (
        (a.t.tap, 260),
        (a.t.implants[not well], 260 + a.t.enclosure),
        (a.t.metals[1], 270),
    ):
        a.put(layer, db.Box(left, y - half, right, y + half))
    if a.t.local:
        a.put(a.t.local[0], db.Box(left, y - 210, right, y + 210))
    for x in range(left + 520, right - 480, 520):
        a.contact(x, y)
