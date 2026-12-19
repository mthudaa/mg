"""Per-terminal pin-access report on synthetic contexts."""
from types import SimpleNamespace

from mg import pin_access
from mg.design_context import BoundingBox, Device, PinAccessPoint, Zone


class _Rules:
    def min_width(self, layer):
        return 0.4


def _ctx(devs, boxes, aps, zones=()):
    ctx = SimpleNamespace(
        devices={n: Device(n, "nfet_03v3", "nmos", dict(t)) for n, t in devs.items()},
        device_bboxes={n: BoundingBox(*b) for n, b in boxes.items()},
        net_to_access={}, reserved_zones=list(zones), references={}, rules=_Rules(), profile=None)
    for inst, term, net, layer, x, y in aps:
        ctx.net_to_access.setdefault(net, []).append(
            PinAccessPoint(inst, term, net, layer, x, y, 90.0, width=0.5))
    return ctx


def _by(rows):
    return {(r["dev"], r["term"]): r for r in rows}


def test_ok_lower_only_blocked_with_blockers():
    ctx = _ctx(
        {"XM1": {"drain": "a", "gate": "g", "source": "s", "body": "vss"},
         "XM2": {"drain": "b"}},
        {"XM1": (0, 0, 10, 10), "XM2": (8, 0, 18, 10)},
        [("XM1", "drain", "a", "met2", 2, 5),          # ok: routing layer, free
         ("XM1", "gate", "g", "met1", 3, 5),           # lower_only: local layer only
         ("XM1", "source", "s", "met2", 9, 5),         # inside XM2's box -> covered
         ("XM2", "drain", "b", "met3", 15, 5)])
    rows = _by(pin_access.pin_access(ctx, routing_layers=["met2", "met3"]))
    assert rows[("XM1", "drain")]["status"] == "ok"
    assert rows[("XM1", "gate")]["status"] == "lower_only"
    src = rows[("XM1", "source")]
    assert src["status"] == "blocked" and src["blockers"] == ["XM2"] and src["access_points"] == 0
    assert rows[("XM2", "drain")]["status"] == "ok"
    assert ("XM1", "body") not in rows           # body tie without an access point is internal
    s = pin_access.summary(list(rows.values()))
    assert (s["ok"], s["lower_only"], s["blocked"], s["terminals"]) == (2, 1, 1, 4)


def test_no_access_point_blocked_lists_overlapping_device():
    ctx = _ctx({"XM1": {"drain": "a"}, "XM2": {"drain": "b"}},
               {"XM1": (0, 0, 10, 10), "XM2": (5, 0, 15, 10)},
               [("XM2", "drain", "b", "met2", 14, 5)])
    r = _by(pin_access.pin_access(ctx, routing_layers=["met2"]))[("XM1", "drain")]
    assert r["status"] == "blocked" and r["blockers"] == ["XM2"]


def test_zone_blocker_and_same_array_not_foreign():
    zone = Zone(kind="guardring", bbox=BoundingBox(0, 0, 4, 10), owner="GR0")
    ctx = _ctx({"XM1": {"drain": "a"}, "XM2": {"drain": "b"}},
               {"XM1": (0, 0, 10, 10), "XM2": (0, 0, 10, 10)},      # one shared array box
               [("XM1", "drain", "a", "met2", 2, 5), ("XM2", "drain", "b", "met2", 8, 5)],
               zones=[zone])
    rows = _by(pin_access.pin_access(ctx, routing_layers=["met2"]))
    assert rows[("XM1", "drain")]["status"] == "blocked"
    assert rows[("XM1", "drain")]["blockers"] == ["zone:guardring:GR0"]
    assert rows[("XM2", "drain")]["status"] == "ok"      # identical box is not a foreign cover


def test_hint_ref():
    h = {"fixed": {"XM3": {"x": 0, "y": 0}}, "rows": {"XM1": 0},
         "align": [{"devices": ["XM4"], "ref": "XM5", "side": "right"}]}
    assert pin_access.hint_ref(h, "XM3") == "fixed.XM3"
    assert pin_access.hint_ref(h, "XM1") == "rows.XM1"
    assert pin_access.hint_ref(h, "XM4") == "align[0]"
    assert pin_access.hint_ref(h, "XM9") is None
