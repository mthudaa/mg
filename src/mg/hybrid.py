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
BRIDGE_PITCH_NM = 1150
FACING_CLEARANCE_NM = 1500


def options(hints, devices):
    hybrid = (
        hints.get("routing_style") in ("hybrid", "adaptive_hv") or hints.get("placement_style") == "hybrid"
    )
    allowed = {"routing_style", "pitch_delta_nm", "placement_order"}
    if hybrid:
        allowed.update(
            {
                "placement_style",
                "target_aspect_ratio",
                "groups",
                "passive_placement",
                "rotate_passives",
                "resistor_orientation",
                "manual_row_width_nm",
                "unit_centers_nm",
                "antenna_jump_layers",
                "rf_macros",
                "core_access",
                "mim_antenna_relief",
                "input_landing_nm",
                "composition_pins",
                "resistor_matching",
                "compact_placement",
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
    for option in ("core_access", "mim_antenna_relief", "rotate_passives", "compact_placement"):
        if option in hints and not isinstance(hints[option], bool):
            raise ValueError(f"{option} must be boolean")
    orientation = hints.get("resistor_orientation", "auto")
    if orientation not in ("auto", "R0", "prefer_R90"):
        raise ValueError("resistor_orientation must be auto, R0 or prefer_R90")
    if orientation == "prefer_R90" and not hints.get("rotate_passives", True):
        raise ValueError("prefer_R90 conflicts with rotate_passives=false")
    resistor_matching = hints.get("resistor_matching", "auto")
    if resistor_matching not in ("auto", "series", "matched", "off"):
        raise ValueError("resistor_matching must be auto, series, matched or off")
    limit = hints.get("manual_row_width_nm")
    if "manual_row_width_nm" in hints and (
        type(limit) is not int or limit <= 0 or not isinstance(hints.get("placement_order"), list)
    ):
        raise ValueError("manual_row_width_nm requires a positive integer and explicit placement_order")
    if "unit_centers_nm" in hints and (
        not isinstance(hints.get("placement_order"), list)
        or not isinstance(hints["unit_centers_nm"], dict) or not hints["unit_centers_nm"]
    ):
        raise ValueError("unit_centers_nm requires a nonempty map and explicit placement_order")
    ratio = hints.get("target_aspect_ratio", 1)
    if type(ratio) not in (int, float) or not isfinite(ratio) or ratio <= 0:
        raise ValueError("target_aspect_ratio requires a finite positive width/height ratio")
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
            if (
                member_kinds != {"cap"}
                or not g.get("matching")
                or not all(type(g.get(key)) is int and g[key] > 0 for key in ("rows", "cols"))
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
        type(v) is not int or v < 0 or v > 2200 or v % 10 for v in extensions.values()
    ):
        raise ValueError("Input landing extensions require 0..2200 nm on a 10 nm grid")
    return dict(
        ratio=ratio,
        manual_row_width_nm=limit,
        rotate_passives=hints.get("rotate_passives", True),
        resistor_orientation=orientation,
        sides=sides,
        groups=constraints,
        matrix_shapes=matrix_shapes,
        mos_groups=mos_groups,
        extensions=extensions,
        composition="composition_pins" in hints or hints.get("core_access") is True,
        mim_antenna_relief=hints.get("mim_antenna_relief", False),
        core_access=hints.get("core_access") is True,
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
    dummy_pitch: int = 0
    inward: int = 0
    tandem: int = 0
    supply: str = ""
    # Signed M3 escape offsets, indexed by physical tile and electrode.
    escapes: tuple = ()
    exit_edge: str = ""
    dual_slots: bool = False
    opposite: frozenset = frozenset()
    tandem_gap_nm: int = 1700

    @property
    def reverse_space(self):
        # The reflected half shares the routing space of its partner.
        if not self.opposite or self.tandem == 1:
            return 0
        return self.escape + 1150 * len(self.opposite)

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
                return self.reverse_space if self.inward > 0 else 0
            return 3500 + len(self.nets) * 1150
        if self.edge:
            return self.escape + (len(self.below) - 1) * 1000 if self.below else 0
        if self.kind in ("nmos", "pmos"):
            return 0
        return self.span - self.height - 2000

    @property
    def span(self):
        if self.inward:
            if self.tandem == -1:
                return self.height + self.reverse_space + (self.tandem_gap_nm if self.inward > 0 else 0)
            if self.inward < 0:
                return (
                    self.offset
                    + self.height
                    + self.reverse_space
                    + (self.tandem_gap_nm if self.tandem else 0)
                )
            return self.height + self.reverse_space + 3500 + len(self.nets) * 1150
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
            # Limit row width where the farthest diffusion would be
            # beyond the adapter's reach to a contacted perimeter tap.
            row_limit = limit
            for d in devices:
                reach = d.get("tap_reach_nm")
                if reach and nm(d["size"][0]) >= 2 * reach - 2500:
                    row_limit = min(row_limit, 2 * reach - 2000)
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
                if w > row_limit and len(block) > 1:
                    # AB / BA consumes a matched pair of equal-pitch rows.
                    if not chunks[-1]:
                        chunks.pop()
                    half = len(block) // 2
                    chunks.extend((block[:half], block[half:], []))
                    width = 0
                    continue
                if width and width + w > row_limit:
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
    from mg.outline import outline_cost

    area, reserve = outline_cost((w, h))
    return area + reserve + 0.38 * w * h * abs(log(w / h / ratio))


def _choose_active(groups, weights, delta, ratio, margin, plans=(), *, power=False, dense=False, manual_width=None):
    if manual_width is not None:
        # An explicit fold pitch freezes the row breaks, including rigid groups.
        return _active(groups, weights, delta, manual_width, plans), 1
    candidates = {}
    for limit in (7500, 14000, 21000, 28000, 40000, 55000, 80000, 120000, float("inf")):
        rows = _active(groups, weights, delta, limit, plans)
        w, h = _measure(rows)
        candidates[w, h] = rows
    if dense:
        # Sample breaks near the square of the measured active area, not
        # just a fixed set of pitch limits. _active keeps bundles intact.
        side = sum(row.width * row.span for row in rows) ** 0.5
        for step in range(6, 17):
            packed = _active(groups, weights, delta, int(side * step / 10), plans)
            candidates[_measure(packed)] = packed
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
        if dense:
            rows = candidates[dimensions]
            whitespace = w * h - sum(row.width * row.span for row in rows)
            return area + 0.25 * whitespace
        if not power:
            return area
        # Distributed bus delay grows quadratically with span. Penalise
        # incomplete rows which cannot reuse an aligned vertical feed.
        rows = candidates[dimensions]
        unused = 1 - sum(r.width for r in rows) / (len(rows) * w)
        return area * (1 + unused) + 0.18 * w**2

    best = min(candidates, key=cost)
    return candidates[best], len(candidates)


def _face_channel(rows, rail, direction, delta):
    """Face one MOS band toward its slots, including mirrored rows."""
    outer = rows[0]
    paired = outer.edge in ("bottom", "top")
    group = rows[:2] if paired else rows[:1]
    for band in group:
        band.inward = direction
        band.supply = rail
        band.below = band.nets if direction < 0 else ()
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


def _orient_mos_slots(rows, vdd, vss, delta, power_rows):
    """A shared centroid is one band. Its bus faces the complementary network."""
    extents = {}
    for index, band in enumerate(rows):
        for net in band.nets:
            first, _ = extents.setdefault(net, (index, index))
            extents[net] = first, index
    i = 0
    while i < len(rows):
        row = rows[i]
        paired = row.edge == "bottom"
        end = i + (2 if paired else 1)
        group = rows[i:end]
        if paired and (group[-1].edge != "top" or group[-1].kind != row.kind):
            raise ValueError("Missing reflected MOS centroid row")
        up = row.kind == "nmos"
        rail = vss if up else vdd
        boundary = i == 0 if up else end == len(rows)
        if not (power_rows and boundary and rail and row.items[0][0]["nodes"][3] == rail):
            rail = ""
        _face_channel(group if up else group[::-1], rail, 1 if up else -1, delta)
        if i and end < len(rows):
            # An interior band can use either gap. A net that continues
            # exclusively on the other side should face that neighbour.
            # Through nets, local gate pairs and ties keep the native side.
            reverse = set()
            for net in row.nets:
                first, last = extents[net]
                lower, higher = first < i, last >= end
                if (up and lower and not higher) or (not up and higher and not lower):
                    reverse.add(net)
            for band in group:
                band.dual_slots = True
                band.opposite = frozenset(reverse)
        i = end


def _slot_lane(lanes, xs, side, clearance=1150):
    """Fit a finite M2 span into the first disjoint slot on the same side.

    Reserve the full approach to an external spine. Its X position may move
    towards the core during column compaction. Pitch includes two pin pads.
    """
    left = -float("inf") if side == "left" else min(xs)
    right = float("inf") if side == "right" else max(xs)
    for index, occupied in enumerate(lanes):
        if all(right + clearance <= lo or hi + clearance <= left for lo, hi in occupied):
            occupied.append((left, right))
            return index
    lanes.append([(left, right)])
    return len(lanes) - 1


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


def _perimeter_landing(dx, dy, y, rails):
    """Keep the PEX tuning area clear of the nearest standalone supply bar."""
    if not rails:
        return dx, dy
    # Allow for the half-width of the M3 bar and 400 nm of clearance.
    available = (min(abs(y - rail) for rail in rails) - 400 - 400) // 10 * 10
    if available < 400:
        raise ValueError("No space for a gate landing beside the supply rail")
    if dy <= available:
        return dx, dy
    # Transfer excess height into width, keeping the pin centre, grid,
    # via count and route length unchanged. DRC and PEX check each trial.
    return 10 * ((dx * dy + 10 * available - 1) // (10 * available)), available


def _escape_inputs(a, pair, drops, cx, half, y, *, downward=False, standalone=False, rails=()):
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
            if not standalone and not downward:
                # A saturated upper landing has limited vertical room.
                # Extend its sides on the last full-RC search interval.
                widen = max(0, extra - 1800)
            dx, dy = _perimeter_landing(400 + widen, 400 + extra, yy, rails)
            a.pad(a.t.metals[3], px, yy, dx, dy)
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


def _trunk_offsets(trunks, wide, owners=None):
    offset = 0
    result = {}
    for net in trunks:
        if owners and owners[net] != net:
            result[net] = result[owners[net]]
            continue
        extra = 3150 if net in wide else 0
        result[net] = 2300 + offset + extra
        offset += 1150 + 2 * extra
    return result, offset


def _interior_tap(a, ring, devices, *, nwell):
    """Contact a broad reflected bank along its empty diffusion seam."""
    reach = a.t.tap_reach_nm
    if not reach or not a.t.local or min(ring.width(), ring.height()) <= 2 * reach:
        return
    centers = sorted({d["center_nm"][1] for d in devices})
    if len(centers) != 2:
        return
    y = sum(centers) // 2 + (-300 if nwell else 300)
    half = 260 + a.t.enclosure
    # The gate landing projects further than the poly end. Stay
    # away from diffusion, poly, and signal M1. The ends meet the loop.
    channel = db.Box(ring.left + 500, y - 550, ring.right - 500, y + 550)
    for layer in (a.t.active, a.t.poly, a.t.metals[1]):
        if not (db.Region(a.cell.begin_shapes_rec(a.layout.layer(*layer))) & db.Region(channel)).is_empty():
            return
    for layer, size in (
        (a.t.tap, 260),
        (a.t.implants[not nwell], half),
        (a.t.metals[1], 270),
        (a.t.local[0], 210),
    ):
        a.put(layer, db.Box(ring.left, y - size, ring.right, y + size))
    for x in range(ring.left + 500, ring.right - 480, 520):
        a.contact(x, y)
    a.rings[-1]["interior_tap_nm"] = y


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
            ring = db.Box(
                ring.left, device.bottom - a.t.gate_guard_nm, ring.right, device.top + a.t.gate_guard_nm
            )
        if a.domains and kind in ("nmos", "pmos"):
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
        if kind in ("pmos", "nmos") and len(rows) == 2:
            _interior_tap(a, ring, group.values(), nwell=kind == "pmos")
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


def _wide_bridge(plan):
    """Only a net spanning both side spines can carry a wide bridge."""
    wide = set(plan.get("power_banks", ()))
    spines = plan.get("spines_nm", {})
    if not {"left", "right"} <= spines.keys():
        return bool(wide)
    return bool(wide.intersection(spines["left"], spines["right"]))


def _vertical_trims(a, *, bridge_shifts=None):
    """Measure row trims in nm, recording movable bridges for the next render."""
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
        # The last bridge can sit below the lowest occupied PMOS track.
        # Anchor the bridge bundle to the lower bank while the upper bank
        # consumes the empty space. Side devices are re-placed as rigid tiles.
        bridge = a.floorplan["bridges_nm"].get(index)
        clearance = FACING_CLEARANCE_NM
        fixed = (min(lo, bridge) if bridge is not None else lo) - hi - clearance
        count = a.floorplan.get("bridge_tracks", 0)
        bonus = 0
        if (
            bridge is not None
            and count
            and fixed >= 0
            and bridge_shifts is not None
            and not _wide_bridge(a.floorplan)
        ):
            last_bridge = bridge + (count - 1) * BRIDGE_PITCH_NM
            # Round both sides independently. Combining residuals can take
            # a grid step from a gap with less than one step to spare.
            bonus = max(0, lo - last_bridge - clearance) // 20 * 20
        spare = min(fixed + bonus, bottom - top - 2 * a.t.gate_guard_nm - 2000)
        # A south-side passive array can face a wide ground rail. Keep
        # the rail clear of unrelated M3 landings on the array's outer bus.
        if channels[index]["region"] == "center" and index:
            for power, rail in a.floorplan.get("power_rails", {}).items():
                if rail["use"] != "GROUND" or not (top < rail["y_nm"] < bottom):
                    continue
                for net, y in channels[index - 1]["tracks_nm"].items():
                    if net != power:
                        spare = min(spare, rail["y_nm"] - rail["half_width_nm"] - y - 1700)
        if spare >= 20:
            trims[index] = spare // 20 * 20
            if bonus and trims[index] > fixed:
                bridge_shifts[index] = trims[index] - fixed // 20 * 20
    return trims


def draw(a, groups, extras, profile, folder, ports, pins, vdd, vss, delta):
    """Route each level locally on M2 and reserve M3 spines around the core."""
    policy = a.hybrid
    if policy.get("mim_antenna_relief"):
        from mg.passives import mim_model_stack

        caps = [dev for dev in extras if dev["kind"] == "cap"]
        if (
            profile.name != "gf180mcuD"
            or not caps
            or any(mim_model_stack(dev["model"]) != "m4m5" for dev in caps)
        ):
            raise ValueError("Via4 antenna relief requires GF180 M4/M5 MIM capacitors")
        for cap in caps:
            cap["antenna_relief"] = True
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
            device["tap_reach_nm"] = a.t.tap_reach_nm
    from mg import resistor_array

    arrays, pending = resistor_array.select(devices, ports.values(), vss, vdd, policy)
    for plan in arrays:
        if "parents" in plan:
            members = {d["name"] for d in plan["parents"]}
            plan["external"] = {vss, *ports.values()} | {
                net for d in devices if d["name"] not in members for net in d["nodes"]
            }
    policy = dict(policy, groups=pending)
    if len(arrays) == 1 and (
        len(arrays[0]["parents"]) if "parents" in arrays[0] else sum(map(len, arrays[0]["segments"]))
    ) == len(devices):
        dims, match, _ = resistor_array.draw(
            a, arrays[0], profile, folder, vss, standalone=set(ports.values())
        )
        return dims, ["res"] * len(match["grid"]), [match], []
    weights = electrical_levels(devices, vdd, vss)
    if policy.get("pack_neighbours"):
        from mg.compact_placement import signal_order

        groups = {kind: signal_order(row, {vdd, vss, "0"}) for kind, row in groups.items()}
    if policy.get("coalesce_levels"):
        # Preserve the electrical order within each polarity. Only the
        # mandatory row breaks change. Matched bundles remain indivisible.
        if not policy.get("pack_neighbours"):
            groups = {kind: sorted(row, key=lambda d: weights[d["name"]]) for kind, row in groups.items()}
        weights = dict.fromkeys(weights, 0)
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
        dense=policy.get("pack_neighbours", False),
        manual_width=policy.get("manual_row_width_nm"),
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
    pairs = {} if policy.get("core_access") else _input_pairs(active, devices, set(ports.values()))
    power_rows = bool(active) and not (
        len(policy["mos_groups"]) == 1
        and len(active) <= 2
        and not extras
        and all(r.edge for r in active)
        and len({r.kind for r in active}) == 1
    )
    # A standalone matched array already has outward-facing gate escapes.
    # Turning both rows toward one rail routes across the centroid gap
    # and can bridge a PMOS well to the substrate pickup.
    if power_rows:
        _orient_mos_slots(active, vdd, vss, delta, power_rows)
    reach = a.t.tap_reach_nm
    for row in active:
        if (
            reach
            and row.tandem
            and row.height >= reach - 2000
            and row.width + 2 * a.t.active_guard_nm > 2 * reach
        ):
            # Reserve an internal pickup between the gate landing and
            # opposite poly end on broad reflected banks.
            row.tandem_gap_nm = 3100
    if a.domains:
        for row in active:
            _external_sources(row)
    bridge_shifts = {}
    render = partial(
        _render,
        bridge_shifts=bridge_shifts,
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
    if (a.domains and not extras) or policy.get("core_access") or (not active and len(extras) <= 2):
        # Independent wells and the passive RC shield keep their corridors.
        return render(a, {})

    from mg.unified_layout import Array
    from mg.vertical_tracks import inward_offsets, pack_columns

    def measure(trims):
        trial = Array(a.t, "channel_trial")
        trial.hybrid, trial.deep, trial.domains = policy, a.deep, a.domains
        trial.channels = getattr(a, "channels", {})
        trial.ordering = dict(a.ordering)
        taps = defaultdict(list)
        render(trial, trims, taps=taps)
        return trial, taps

    trial, taps = measure({})
    trims = _vertical_trims(trial, bridge_shifts=bridge_shifts) if power_rows and len(active) > 1 else {}
    if a.domains:
        # Keep independent well clearances intact. Only remove the empty
        # bridge pitch between the two polarities, never between islands.
        bridges = trial.floorplan["bridges_nm"]
        return render(a, {i: step for i, step in trims.items() if i in bridges})
    if trims:
        # Trimming a band changes which wire ends face each other.
        del trial
        trial, taps = measure(trims)
    owners = {}
    for side, columns in trial.floorplan["spines_nm"].items():
        windows = {
            net: (min(ys), max(ys))
            for net in columns
            if net not in (vdd, vss) and net not in wide and (ys := taps.get((net, side)))
        }
        # 400 nm at each end covers the M3 pin, single via or end pad.
        # Leave another 350 nm of clear metal between unrelated endpoints.
        owners[side] = pack_columns(columns, windows, 1150)
    offsets = None
    if (
        power_rows
        and not extras
        and not wide
        # With a single interior pair the input pads are already fixed
        # obstacles. Fitting peripheral spines leaves both contacts intact.
        and (not pairs or (len(active) == 3 and set(pairs) == {id(active[1])}))
        and not policy.get("composition")
        and {vdd, vss} == set(trial.floorplan["power_rails"])
    ):
        offsets = inward_offsets(trial, taps, {vdd, vss})
    del trial
    return render(a, trims, owners=owners, offsets=offsets)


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


def _outer_supplies(vss, vdd, height):
    return ((vss, "GROUND", 650), (vdd, "POWER", height - 2400))


def _draw_supply_pins(
    a, spine, taps, rail_y, wide, *, vdd, vss, width, height, core_edges, local_guards, fitted=False
):
    """Connect supply spines and assign physical pins after all rows are routed."""
    policy = a.hybrid
    x0, x1 = core_edges
    for net, use, y in _outer_supplies(vss, vdd, height):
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
            if fitted:
                rings = [r["bounds_nm"] for r in a.rings if r["net"] == net]
                endpoints = [min(r[0] for r in rings) - 400, max(r[2] for r in rings) + 400]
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
            if fitted:
                # A guard edge and an inward spine can be an odd number
                # of 5 nm steps apart. Round the span outward so the bar,
                # LEF pin and label share an on-grid centre.
                high += (low - high) % 10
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


def _render(a, trims, **trial):
    """Draw one placement trial in nm, routing rows before the shared spines."""
    return _TrialRenderer(a, trims, **trial).draw()


class _TrialRenderer:
    """State of one Hybrid placement trial.

    ``draw`` runs the steps in mask order: frame, device rows with their tracks
    (bottom to top within the center, left and right regions), then guards,
    bridges, supplies and spines. All coordinates are nm.
    """

    def __init__(
        self,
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
        owners=None,
        offsets=None,
        taps=None,
        bridge_shifts=None,
    ):
        self.a, self.trims = a, trims
        self.active, self.banks, self.extras = active, banks, extras
        self.pairs, self.passive_matches = pairs, passive_matches
        self.power_rows, self.trials = power_rows, trials
        self.nets, self.ports, self.pins = nets, ports, pins
        self.vdd, self.vss = vdd, vss
        self.delta, self.wide = delta, wide
        self.owners = owners or {}
        self.offsets = offsets
        self.taps = defaultdict(list) if taps is None else taps
        self.bridge_shifts = bridge_shifts or {}
        self.core = banks["bottom"] + active + banks["top"]
        # Nets of an input pair escape locally and never join a shared spine.
        self.local = {n for pair in pairs.values() for n in pair}

        self.rail_y = {}
        self.feeds = defaultdict(set)
        self.supply_drops = defaultdict(list)
        self.local_drops = defaultdict(dict)
        self.bridge_rows = {}
        self.channels = []
        self.counts = Counter()
        self.partners = defaultdict(lambda: defaultdict(list))
        self.blocks = []
        self.roles = []
        self.reinforced = 0
        self.shared_slots = 0
        # Signal drops of the first half of a tandem pair wait for the second.
        self.pending = defaultdict(list)
        # No peripheral M4 escapes in a MOS-only bank. Reinforce the long
        # horizontal buses there, keeping the existing M2 / M3 access pattern.
        self.mesh = bool(wide) and not extras and not a.domains and not any(r.edge for r in active)
        # A metal strap connects both ends of a tall gate without changing
        # channel geometry. Restrict it to single-device, aligned power banks.
        self.dual_gate = (
            self.mesh and len(a.ordering["sequence"]) == 1 and all(r.height >= 3000 for r in active)
        )

    def draw(self):
        a = self.a
        self._plan_frame()
        if not self.local_guards:
            a.ring(self.vss, db.Box(650, 650, self.width - 650, self.height - 650), perimeter=True)
        for location, rows, center in (
            ("center", self.core, self.cx),
            ("left", self.banks["left"], 2400 + self.lw // 2),
            ("right", self.banks["right"], self.width - 2400 - self.rw // 2),
        ):
            self._draw_region(location, rows, center)
        for net, points in self.supply_drops.items():
            for x, (lo, hi) in _column_spans(points, self.rail_y[net]).items():
                a.wire(net, 3, x, lo, hi, 300)
        if self.local_guards:
            _device_guards(a, self.blocks, self.spine, self._attach, self.vdd, self.vss)
        for i, n in enumerate(self.bridges):
            y = self.bridge_base + i * BRIDGE_PITCH_NM
            a.wire(n, 2, self._attach(n, "left", y), y, self._attach(n, "right", y))
        self._draw_spines()
        return self._result()

    # Frame

    def _plan_frame(self):
        """Fix the outline, the guard scope and the x position of every spine."""
        a, active, banks, extras = self.a, self.active, self.banks, self.extras
        kinds = {r.kind for r in active}
        # Preserve the full passive-to-well seam and isolation frame.
        self.seam = 3200 if banks["bottom"] and active else 0
        self.reclaimed = sum(self.trims.values())
        cw, ch = _measure(self.core)
        self.split = 1200 if {"nmos", "pmos"} <= kinds else 0
        # Account for the M3 landing pad facing the upper supply.
        self.top_seam = a.t.passive_top_gap_nm if banks["top"] and active else 0
        self.gaps = {}
        if a.domains:
            from mg.body_domains import spacing

            self.gaps = {i + len(banks["bottom"]): gap for i, gap in spacing(active, self.vss).items()}
            self.split += sum(self.gaps.values())
        ch += self.seam + self.split + self.top_seam - self.reclaimed
        cw = max(cw, 6000)
        self.lw, lh = _measure(banks["left"])
        self.rw, rh = _measure(banks["right"])

        trunks = _spines(
            self.core,
            banks,
            [n for n in self.nets if n not in self.local],
            set(self.ports.values()),
            self.pins,
            self.vdd,
            self.vss,
        )
        if self.power_rows:
            for side in trunks.values():
                side.sort(key=lambda net: net not in (self.vss, self.vdd))
        left, left_span = _trunk_offsets(trunks["left"], self.wide, self.owners.get("left"))
        right, right_span = _trunk_offsets(trunks["right"], self.wide, self.owners.get("right"))
        self.saved_columns = sum(len(side) - len(set(side.values())) for side in (left, right))

        # A compact array has a local contacted guard, independent of bus count.
        # Deep well isolation retains its separate substrate frame.
        edges = [r.edge for r in active]
        matches = self.passive_matches
        standalone = (bool(active) and not extras and all(edges)) or (
            not active
            and len(matches) == 1
            and sum("dummy_of" not in t.device for r in matches[0] for t in r.items) == len(extras)
        )
        self.local_guards = self.power_rows or any(edges) or (standalone and bool(matches))
        self.trim = bool(standalone and self.local_guards)
        side_margin = 7200 if a.domains else 3450 if self.trim else 4800
        self.x0 = self.lw + side_margin + left_span
        self.cx = self.x0 + cw // 2
        self.x1 = self.x0 + cw
        self.width = self.x1 + side_margin + self.rw + right_span

        self.bridges = [n for n in self.nets if all(n in side for side in trunks.values())]
        # With no PMOS bank the bridges run above the core. Keep their
        # headroom below the fallback VDD bar instead of reserving it twice.
        internal_bridge = self.power_rows and "pmos" in kinds
        self.bridge_space = BRIDGE_PITCH_NM * len(self.bridges) if internal_bridge else 0
        self.body = max(lh, rh, ch + self.bridge_space)
        self.origin = (3500 if self.power_rows else 2350) if self.trim else 4900
        headroom = (3500 if self.power_rows else 3100) if self.trim else 5500
        self.height = (
            self.body + self.origin + headroom + BRIDGE_PITCH_NM * len(self.bridges) - self.bridge_space
        )
        self.bridge_base = self.body + self.origin + 400

        if self.offsets:
            self.spine = {
                side: {net: self.cx + dx for net, dx in group.items()} for side, group in self.offsets.items()
            }
        else:
            self.spine = {
                "left": {n: self.x0 - dx for n, dx in left.items()},
                "right": {n: self.x1 + dx for n, dx in right.items()},
            }
        if a.domains:
            for side, nets_at_side in self.spine.items():
                for name in nets_at_side:
                    nets_at_side[name] += -3500 if side == "left" else 3500

    def _attach(self, net, side, y, layer=2):
        """Land a horizontal track on a net's spine and return the spine x."""
        a = self.a
        x = self.spine[side][net]
        self.taps[net, side].append(y)
        if net in self.wide:
            # A continuous landing across nine cuts avoids a single via
            # carrying the aggregate current of all fingers on this row.
            step = a.t.via[min(layer, 3) - 1] + 320
            for k in range(-4, 5):
                a.join(net, min(layer, 3), x + step * k, y, single=True)
            a.pad(a.t.metals[layer], x, y, 4 * step + 230, 230)
        else:
            a.join(net, min(layer, 3), x, y, single=True)
        return x

    # Device rows

    def _draw_region(self, location, rows, center):
        bases = self._row_bases(location, rows)
        if location == "center" and self.power_rows:
            self._place_rails(rows, bases)
        bodies = self._draw_bodies(rows, bases)
        matrix_drops = _place_matrices(self.a, rows, bases, center, len(self.roles))
        previous_drops = {}
        self.pending = defaultdict(list)
        for row, base in zip(rows, bases):
            previous_drops = self._draw_row(
                location, rows, row, base + row.offset, center, bodies, matrix_drops, previous_drops
            )

    def _row_bases(self, location, rows):
        """Stack the rows of a region and return the lower edge of each slot."""
        in_core = location == "center"
        reserved = 0
        if in_core:
            reserved = self.seam + self.split + self.top_seam + self.bridge_space - self.reclaimed
        y = self.origin + ((self.body - _measure(rows)[1] - reserved) // 20) * 10
        first_pmos = next((r for r in self.active if r.kind == "pmos"), None)
        bases = []
        for row in rows:
            index = len(bases)
            if in_core:
                y -= self.trims.get(index, 0)
            if self.bridge_space and in_core and row is first_pmos:
                self.bridge_base = y + self.bridge_shifts.get(index, 0)
                self.bridge_rows[index] = self.bridge_base
                y += self.bridge_space
            if self.top_seam and row is self.banks["top"][0]:
                y += self.top_seam
            if in_core and self.seam and index == len(self.banks["bottom"]):
                y += self.seam
            if row.kind == "pmos" and bases and rows[index - 1].kind == "nmos":
                y += self.split - sum(self.gaps.values())
            if in_core:
                y += self.gaps.get(index, 0)
            bases.append(y)
            y += row.span
        return bases

    def _place_rails(self, rows, bases):
        """Put each supply rail beside the row it feeds. Exterior gates face inward."""
        a = self.a
        for row, base in zip(rows, bases):
            if not row.supply or row.tandem == 1:
                continue
            # The body loop follows the active envelope locally or the full
            # isolated bank.
            margin = max(a.t.active_guard_nm, a.t.poly_guard_nm) if self.local_guards else 2100
            if self.local_guards and not a.t.local:
                # The S/D contact flare can extend past the channel.
                margin += max(0, 250 - row.height // 2)
            top = row.inward < 0
            body_y = base + row.offset + (row.height + margin if top else -margin)
            self.rail_y[row.supply] = a.supply_y(body_y, top, half=600)

    def _draw_bodies(self, rows, bases):
        """Draw one body ring per MOS polarity. Returns the body contact y by kind."""
        a, x0, x1 = self.a, self.x0, self.x1
        bodies = {}
        for kind, net in (("nmos", self.vss), ("pmos", self.vdd)):
            selected = [i for i, r in enumerate(rows) if r.kind == kind]
            if not selected:
                continue
            if self.local_guards:
                bodies[kind] = 0  # Body terminal coordinates resolved after placement.
                continue
            bottom = bases[selected[0]] - 2100
            last = rows[selected[-1]]
            top = bases[selected[-1]] + last.offset + last.height + 2100
            a.ring(net, db.Box(x0 - 800, bottom, x1 + 800, top), kind == "pmos")
            if top - bottom > 28000:
                for i in selected[1:]:
                    if rows[i].edge != "top":
                        _body_strap(a, x0 - 800, x1 + 800, bases[i] - 2100, kind == "pmos")
            bodies[kind] = bottom
            side = next(s for s in self.spine if net in self.spine[s])
            x = x0 - 800 if side == "left" else x1 + 800
            a.join(net, 1, x, bottom, single=True)
            a.wire(net, 2, x, bottom, self._attach(net, side, bottom))
        return bodies

    def _draw_row(self, location, rows, row, base, center, bodies, matrix_drops, previous_drops):
        """Draw one row and its tracks. Returns the points where its nets rise to M3."""
        a = self.a
        drops = defaultdict(list)
        index = len(self.roles)
        self.roles.append(row.kind)
        self._join_guard_block(location, rows, row, index, bodies)
        if row.kind in bodies:
            if self.dual_gate and not row.supply:
                # A boundary row must keep the supply channel empty.
                # Do not mutate devices shared by multiple folded rows.
                row.items = [tuple(dict(dev, dual_gate=True) for dev in tile) for tile in row.items]
            _active_row(
                a,
                row,
                center,
                base + row.height // 2,
                index,
                bodies[row.kind],
                self.delta,
                self.counts,
                self.partners,
                partial(self._launch, row, base, drops),
            )
            if row.tandem and row.tandem == row.inward:
                drops, self.pending = self.pending, defaultdict(list)
        elif row.escapes:
            drops = matrix_drops[id(row)]
        else:
            _place_passives(a, row, center, base, index, partial(self._rise, drops))
        if row.edge == "inner" and not row.escapes:
            self._join_parallel_row(drops, previous_drops)
        tracks, band_bottom = self._route_row(location, row, base, center, drops, row.kind in bodies)
        self._record_channel(location, row, base, index, tracks, band_bottom, row.kind in bodies)
        return drops

    def _join_guard_block(self, location, rows, row, index, bodies):
        """Assign the row to a local guard loop."""
        # A lone side resistor can be tens of microns away from the core
        # substrate pickup. Give it a local VSS loop when its own side has a
        # dedicated return spine.
        side_bulk = (
            location != "center"
            and len(rows) == 1
            and row.kind == "res"
            and self.vss in self.spine[location]
            and sum(self.vss in side for side in self.spine.values()) == 1
        )
        if not self.local_guards or row.kind == "res_array":
            return
        if row.kind in bodies or not self.active or side_bulk:
            if row.edge in ("top", "inner"):
                self.blocks[-1].append(index)
            else:
                self.blocks.append([index])

    def _rise(self, drops, net, x, y, layer=1):
        """Single-cut stack from a terminal to M3."""
        for level in range(layer, 3):
            self.a.join(net, level, x, y, single=True)
        drops[net].append((x, y))

    def _launch(self, row, base, drops, net, x, y):
        """Lift one MOS terminal to M3. The cut count follows its current and free height."""
        a = self.a
        supplies = (self.vss, self.vdd)
        powered = net == row.supply
        diffusion = y == base + row.height // 2  # otherwise a gate contact
        tall = diffusion and row.height >= 1200
        # Reflected rows must use the paired escape below. A direct via array
        # would bypass pending and land on another bus.
        reinforce = (self.mesh and net in self.wide) or (a.domains and net in supplies)
        if reinforce and tall and (not row.tandem or powered):
            self._launch_array(row, net, x, y)
            if powered:
                self.supply_drops[net].append((x, y))
                self.feeds[net].add((x, y))
            else:
                drops[net].append((x, y))
            return
        if not row.supply and not row.tandem:
            if self.power_rows and net in supplies and tall:
                # Parallel cuts on interior supply diffusions. Keep the local
                # gate landing and short fingers compact.
                for level in (1, 2):
                    a.join(net, level, x, y)
                drops[net].append((x, y))
            else:
                self._rise(drops, net, x, y)
            return
        if not powered and a.t.local and diffusion:
            # Keep the 460 nm signal via inside the bank boundary.
            y += row.inward * max(0, 230 - row.height // 2)
        shift = 0
        if row.tandem and not powered:
            # Mirrored signal diffusions need independent tracks.
            # Equal common-gate columns can share a straight riser.
            if y == base + row.height // 2 or row.items[0][0]["paired_escape"] > 1270:
                shift = row.tandem * 430
        # Short diffusion stripes accept the same two cuts across the finger
        # without projecting into the ring.
        double = powered and diffusion
        across = double and row.height < 1200
        a.join(net, 1, x, y, single=not double, horizontal=across)
        if shift:
            a.wire(net, 2, x, y, x + shift)
        x += shift
        a.join(net, 2, x, y, single=not double, horizontal=across)
        if powered:
            self.supply_drops[net].append((x, y))
            if double:
                self.feeds[net].add((x, y))
        elif row.tandem:
            self.pending[net].append((x, y))
        else:
            drops[net].append((x, y))

    def _launch_array(self, row, net, x, y):
        """Distribute M1-to-M3 contact along the entire diffusion."""
        a = self.a
        pitch = max(a.t.via[:2]) + 340
        cut_pairs = 1 + (row.height - 460 - pitch) // (2 * pitch)
        reach = (2 * cut_pairs - 1) * pitch // 2
        a.pad(a.t.metals[1], x, y, 230, reach + 230)
        for level in (1, 2):
            for dy in range(-reach, reach + 1, pitch):
                a.join(net, level, x, y + dy, single=True)
            a.pad(a.t.metals[level + 1], x, y, 230, reach + 230)

    def _join_parallel_row(self, drops, previous_drops):
        """Wire an inner row of a parallel bank to the row below it.

        An identical bank needs one riser per electrode column. This reuses the
        lower outside bus instead of a horizontal channel between every row.
        """
        if drops.keys() != previous_drops.keys():
            raise ValueError("Incompatible parallel passive rows")
        for net, points in drops.items():
            for (x, y), (px, py) in zip(points, previous_drops[net], strict=True):
                if x != px:
                    raise ValueError("Misaligned passive column")
                self.a.wire(net, 3, x, py, y)

    # Tracks

    def _route_row(self, location, row, base, center, drops, is_mos):
        """Give every net of the row a horizontal track. Returns (tracks, lower band edge)."""
        a = self.a
        route_base = base
        if row.tandem == -1 and row.inward < 0:
            route_base = base - row.tandem_gap_nm - row.height
        tracks = {}
        if id(row) in self.pairs and (not row.tandem or drops):
            rails = ()
            if not self.power_rows:
                rails = tuple(y for net, _, y in _outer_supplies(self.vss, self.vdd, self.height) if net)
            tracks = _escape_inputs(
                a,
                self.pairs[id(row)],
                drops,
                center,
                row.width // 2 + (550 if row.edge else 0),
                route_base - 2500 if row.inward < 0 else route_base + row.height + 2500,
                downward=row.inward < 0,
                standalone=self.trim and not self.power_rows,
                rails=rails,
            )
        band_bottom = route_base
        if row.tandem == 1 and row.inward > 0:
            band_bottom -= row.tandem_gap_nm + row.height
        bottom = band_bottom - row.escape
        if tracks and row.inward < 0:
            bottom = min(tracks.values()) - 1150
        upper = base + row.height + row.escape
        if tracks and row.inward > 0:
            upper = max(tracks.values()) + 1000

        lanes = {True: [], False: []}
        for n in row.nets:
            if n in tracks or row.edge == "inner":
                continue
            points = drops[n]
            if not points:
                continue
            xs = {px for px, _ in points}
            side = next((s for s in self.spine if n in self.spine[s] and location in ("center", s)), None)
            if not side and len(points) == 1:
                a.length.setdefault(n, Counter())
                continue
            if row.inward:
                below = (row.inward < 0) != (n in row.opposite)
                lane = self._take_lane(lanes[below], xs, side)
                y = bottom - lane * 1150 if below else upper + lane * 1150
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
                y = base + (row.height + 1850 if is_mos else 900 - row.offset)
            tracks[n] = y
            self._draw_track(n, points, xs, side, y, 2 if location == "center" else 4, is_mos)
        return tracks, band_bottom

    def _take_lane(self, occupied, xs, side):
        """Return a lane index. Nets with disjoint spans may share one lane."""
        if self.wide or self.a.domains:
            occupied.append([])
            return len(occupied) - 1
        lane = _slot_lane(occupied, xs, side)
        self.shared_slots += int(len(occupied[lane]) > 1)
        return lane

    def _draw_track(self, n, points, xs, side, y, layer, is_mos):
        """Connect the drops of one net at height y, and to its spine if it has one."""
        a, wide = self.a, self.wide
        if side:
            xs.add(self._attach(n, side, y, layer))
        for x, (lo, hi) in _column_spans(points, y).items():
            handle = a.wire(n, 3, x, lo, hi)
            if n in wide:
                self.local_drops[n, x][lo, hi] = handle
            a.join(n, min(layer, 3), x, y, single=True)
        if len(xs) < 2:
            return
        if self.mesh:
            for x in xs:
                if side and x == self.spine[side][n] and n in wide:
                    pitch = a.t.via[2] + 320
                    for k in range(-4, 5):
                        a.join(n, 3, x + k * pitch, y, single=True)
                    a.pad(a.t.metals[4], x, y, 4 * pitch + 230, 230)
                else:
                    a.join(n, 3, x, y, single=True)
            a.wire(n, 4, min(xs), y, max(xs), 370)
            self.reinforced += 1
        half = 410 if n in wide and layer == 2 and is_mos else 230
        a.wire(n, layer, min(xs), y, max(xs), half)

    def _record_channel(self, location, row, base, index, tracks, band_bottom, is_mos):
        """Describe the routing channel of the row for the floorplan report."""
        channel = dict(row=index, region=location, level=row.level, tracks_nm=tracks)
        if is_mos:
            channel.update(
                polarity=row.kind,
                slot_side="both" if row.dual_slots else ("above" if row.kind == "nmos" else "below"),
                unit_y_nm=[base, base + row.height],
            )
            if not self.power_rows:
                channel["centroid_perimeter"] = True
                channel["slot_side"] = {"bottom": "below", "top": "above", "split": "both"}[row.edge]
            if row.tandem and row.tandem == row.inward:
                # Pending drops from both halves terminate outside the
                # entire centroid. Attribute each bus to its facing edge.
                self.channels[-1]["tracks_nm"] = {n: y for n, y in tracks.items() if y < band_bottom}
                channel["tracks_nm"] = {n: y for n, y in tracks.items() if y > base + row.height}
            for ch in [self.channels[-1], channel] if row.edge == "top" else [channel]:
                ch["track_sides"] = {
                    n: "below" if y < ch["unit_y_nm"][0] else "above" for n, y in ch["tracks_nm"].items()
                }
        if row.supply:
            channel["inward"] = row.inward
        if row.edge:
            channel.update(edge=row.edge, unit_y_nm=[base, base + row.height])
        self.channels.append(channel)

    # Shared spines and pins

    def _draw_spines(self):
        a, vdd, vss = self.a, self.vdd, self.vss
        _draw_supply_pins(
            a,
            self.spine,
            self.taps,
            self.rail_y,
            self.wide,
            vdd=vdd,
            vss=vss,
            width=self.width,
            height=self.height,
            core_edges=(self.x0, self.x1),
            local_guards=self.local_guards,
            fitted=bool(self.offsets),
        )
        core_access = a.hybrid.get("core_access")
        if core_access:
            self._draw_core_access_pins()
        _draw_signal_spines(a, self.spine, self.taps, self.wide)
        if not core_access:
            for n in self.ports.values():
                if n in (vdd, vss) or n in self.local:
                    continue
                side = next(s for s in self.spine if n in self.spine[s])
                ys = self.taps[n, side]
                if not ys:
                    raise ValueError("Missing terminal on " + n)
                direction = _signal_direction(n, self.pins, self.active, self.extras)
                a.pin(n, self.spine[side][n], sorted(ys)[len(ys) // 2], direction)
        wide_rails = {n: y for n, y in self.rail_y.items() if n in self.wide}
        _extend_supply_columns(a, self.feeds, wide_rails, self.local_drops)

    def _draw_core_access_pins(self):
        """Extend dedicated M3 columns to the clear edge below the device banks.

        The parent changes layers only inside these pin windows.
        """
        a = self.a
        for layer in (a.t.pin, a.t.label):
            a.cell.shapes(a.layout.layer(*layer)).clear()
        for n in self.ports.values():
            side = next(s for s in self.spine if n in self.spine[s])
            if not self.taps[n, side]:
                raise ValueError("Missing core terminal on " + n)
            self.taps[n, side].append(1000)
            if n in a.pins:
                direction, use, _ = a.pins[n]
            else:
                direction, use = _signal_direction(n, self.pins, self.active, self.extras), "SIGNAL"
            a.pin(n, self.spine[side][n], 1000, direction, use)

    def _result(self):
        from mg.unified_groups import _pair_lengths

        a = self.a
        a.ordering.update(structure="weighted_channels", axis_nm=self.cx)
        a.floorplan = dict(
            strategy="weighted_channels",
            column_compaction_nm=1150 * self.saved_columns,
            shared_slot_segments=self.shared_slots,
            fitted_spines=bool(self.offsets),
            channels=self.channels,
            bridges_nm=self.bridge_rows,
            bridge_tracks=len(self.bridges),
            bridge_compaction_nm=sum(self.bridge_shifts.values()),
            vertical_compaction_nm=self.reclaimed,
            trim_before_row_nm=self.trims,
            power_rails={
                net: dict(
                    y_nm=y,
                    direct_feeds=len(self.feeds[net]),
                    half_width_nm=600,
                    use="POWER" if net == self.vdd else "GROUND",
                )
                for net, y in self.rail_y.items()
            },
            spines_nm=self.spine,
            power_banks=sorted(self.wide),
            parallel_m4_buses=self.reinforced,
            guard_scope="devices" if self.local_guards else "perimeter",
            target_aspect_ratio=a.hybrid["ratio"],
            core_candidates=self.trials,
            regions={
                side: [[d.name for d in row.items] for row in rows] for side, rows in self.banks.items()
            },
        )
        matches = (
            _matching(a, self.partners, self.counts)
            + _passive_matching(a, self.passive_matches)
            + getattr(a, "series_matches", [])
        )
        return (
            (self.width, self.height),
            self.roles,
            matches,
            [_pair_lengths(a, pair) for pair in self.pairs.values()],
        )


@dataclass
class Native:
    name: str
    device: dict
    tile: object
    box: object
    access: list


def _square_plate(shapes, tech):
    plate = shapes.get(tech.cap_marker)
    if plate is None or plate.is_empty():
        return False
    box = plate.bbox()
    return box.width() == box.height()


def _native(a, dev, profile, folder, index, *, rotate=False, masks=None):
    """Reuse the verified native masks and local terminal escapes, including
    well labels. A terminal on the global substrate is never translated."""
    from mg.unified_layout import Array, passive_bank

    tile = Array(a.t, "passive")
    access = []

    def drop(net, x, y, layer=1):
        access.append((net, x, y, layer))

    passive_bank(tile, [dev], profile, folder, 0, 0, drop, first=index, rotate=rotate, masks=masks)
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
    masks = getattr(a, "passive_masks", {})
    indices = {d["name"]: i for i, d in enumerate(extras)}
    tiles = {
        d["name"]: _native(a, d, profile, folder, i, masks=masks)
        for i, d in enumerate(extras)
        if d["name"] not in taken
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
            indices[name] = dummy_index
            unit = _native(a, dummy, profile, folder, dummy_index, masks=masks)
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
                for y, row in enumerate(pattern)
                for x, i in enumerate(row)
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
        # A group is rigid: rotate every unit and dummy together or none.
        # M2/M3 MIM needs its own plate keep-out. Series strings and matrix
        # escapes already have directional internal routes.
        resistor = members[0].device["kind"] == "res"
        orientation = policy.get("resistor_orientation", "auto") if resistor else "auto"
        if (
            orientation != "R0"
            and policy.get("rotate_passives", True)
            and not matrix
            and members[0].device["kind"] in ("res", "cap")
            # MIM extractors assign W/L by global axis. Only square
            # plates preserve both original properties after R90.
            and (members[0].device["kind"] != "cap" or _square_plate(masks[indices[ordered[0].name]][0], a.t))
            # Both GF180 stacks use FuseTop. The restricted one has
            # the bottom plate on M2, where the new escapes must run.
            and "_m2m3_" not in members[0].device["model"].lower()
        ):
            rotated = {}
            for t in [*ordered, *dummies.values()]:
                tile = _native(a, t.device, profile, folder, indices[t.name], rotate=True, masks=masks)
                xs = sorted(x for _, x, _, _ in tile.access)
                if any(y - x < 1050 for x, y in zip(xs, xs[1:])):
                    break
                rotated[t.name] = tile
            else:
                from dataclasses import replace

                pitch = max(t.box.width() for t in rotated.values()) + (1300 if compact else 5000)
                pitch += (-pitch) % 20
                height = max(t.box.height() for t in rotated.values())
                # Even if R0 eventually wins, a rotated candidate can
                # displace another native side from the bounded beam.
                a.rotation_considered = True
                rotated_variants = [
                    [
                        replace(
                            b,
                            items=[rotated[t.name] for t in b.items],
                            width=pitch * len(b.items),
                            height=height,
                        )
                        for b in rows
                    ]
                    for rows in variants
                ]
                if orientation == "prefer_R90":
                    variants = rotated_variants
                else:
                    variants.extend(rotated_variants)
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
            # An additional packing trial prioritises perimeter utilisation.
            # Compare the resulting *routed* outline against the normal beam.
            weight = 1800 if policy.get("pack_neighbours") else 12000
            cost = _score(width, total, policy["ratio"]) + length * weight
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
