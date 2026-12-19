"""Actionable DRC feedback: violation entries parsed from the KLayout lyrdb and
the Magic report, with bbox in um, rule ids, physical layer, and router net
attribution.  Fixtures only; no EDA tool is run."""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from mg import drc_detail as dd  # noqa: E402
from mg import pdk_profile  # noqa: E402

LYRDB_SKY = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
 <top-cell>blk</top-cell>
 <categories>
  <category><name>m2.2</name>
   <description>met2 spacing &lt; 0.14um</description><categories/></category>
  <category><name>via.4a</name><description>via enclosure</description><categories/></category>
 </categories>
 <items>
  <item><category>'m2.2'</category><cell>blk</cell><visited>false</visited>
   <values><value>edge-pair: (10.0,5.0;10.0,6.0)/(10.1,6.0;10.1,5.0)</value></values></item>
  <item><category>'m2.2'</category><cell>blk</cell>
   <values><value>polygon: (1,1;1,2;2,2;2,1)</value></values></item>
  <item><category>'via.4a'</category><cell>blk</cell>
   <values><value>box: (3,3;3.5,3.5)</value></values></item>
 </items>
</report-database>
"""

LYRDB_GF = LYRDB_SKY.replace("m2.2", "M2.2a").replace(
    "met2 spacing", "Metal2 spacing")

MAGIC = """blk
----------------------------------------
Metal3 spacing < 0.28um (M3.2a)
----------------------------------------
 34.545um 31.605um 34.655um 31.665um
 34.545um 31.495um 34.655um 31.605um
----------------------------------------
met2 spacing < 0.14um (m2.2)
----------------------------------------
 10.0um 5.0um 10.1um 6.0um
----------------------------------------
[INFO] COUNT: 3
[INFO] Should be divided by 3 or 4
"""

SNAP = {
    "cell": "blk",
    "devices": {"XM1": {"x": 20.0, "y": 0.0, "w": 5.0, "h": 5.0}},
    "segments": [
        {"id": "s0", "net": "OUT", "layer": "met3", "x1": 9.9, "y1": 5.0,
         "x2": 9.9, "y2": 6.0, "width": 0.2},
        {"id": "s1", "net": "VDD", "layer": "met3", "x1": 40.0, "y1": 40.0,
         "x2": 50.0, "y2": 40.0, "width": 0.3},
        {"id": "s2", "net": "IN", "layer": "met2", "x1": 9.9, "y1": 5.0,
         "x2": 9.9, "y2": 6.0, "width": 0.2},
    ],
    "vias": [{"id": "v0", "net": "OUT", "x": 3.2, "y": 3.2, "lower": "met3",
              "upper": "met4", "size": 0.4}],
}


def _w(d, name, text):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        f.write(text)
    return p


class ParseLyrdb(unittest.TestCase):
    def test_items_rule_description_bbox(self):
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_lyrdb_items(_w(d, "a.lyrdb", LYRDB_SKY))
        self.assertEqual(len(items), 3)
        e = items[0]
        self.assertEqual((e["engine"], e["rule"]), ("klayout", "m2.2"))
        self.assertIn("met2 spacing", e["description"])
        # edge-pair bbox is the union of both edges, in um
        self.assertEqual(e["bbox_um"], [10.0, 5.0, 10.1, 6.0])
        self.assertEqual(items[1]["bbox_um"], [1.0, 1.0, 2.0, 2.0])
        self.assertEqual(items[2]["rule"], "via.4a")
        self.assertEqual(items[2]["bbox_um"], [3.0, 3.0, 3.5, 3.5])

    def test_gf180_rule_ids(self):
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_lyrdb_items(_w(d, "a.lyrdb", LYRDB_GF))
        self.assertEqual(items[0]["rule"], "M2.2a")

    def test_nested_category_uses_leaf(self):
        xml = LYRDB_SKY.replace("'m2.2'", "'grp/m2.2'", 1)
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_lyrdb_items(_w(d, "a.lyrdb", xml))
        self.assertEqual(items[0]["rule"], "m2.2")

    def test_malformed_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(dd.parse_lyrdb_items(_w(d, "a.lyrdb", "<nope")), [])
        self.assertEqual(dd.parse_lyrdb_items("/nonexistent/x.lyrdb"), [])


class ParseMagic(unittest.TestCase):
    def test_entries(self):
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_magic_report(_w(d, "blk.magic.drc.rpt", MAGIC))
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["engine"], "magic")
        self.assertEqual(items[0]["rule"], "M3.2a")
        self.assertEqual(items[0]["description"], "Metal3 spacing < 0.28um")
        self.assertEqual(items[0]["bbox_um"], [34.545, 31.605, 34.655, 31.665])
        self.assertEqual(items[2]["rule"], "m2.2")
        self.assertEqual(items[2]["bbox_um"], [10.0, 5.0, 10.1, 6.0])

    def test_info_lines_are_not_rules(self):
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_magic_report(_w(d, "r.rpt", MAGIC))
        self.assertTrue(all("INFO" not in e["rule"] for e in items))

    def test_clean_report_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            p = _w(d, "r.rpt", "blk\n----------\n[INFO] COUNT: 0\n")
            self.assertEqual(dd.parse_magic_report(p), [])
        self.assertEqual(dd.parse_magic_report(None), [])


class Layer(unittest.TestCase):
    def test_layer_from_description_then_id(self):
        self.assertEqual(dd.violation_layer("m2.2", "met2 spacing < 0.14um"), "met2")
        self.assertEqual(dd.violation_layer("M3.2a", "Metal3 spacing"), "Metal3")
        self.assertEqual(dd.violation_layer("m1.2", ""), "met1")
        self.assertEqual(dd.violation_layer("li.3", ""), "li1")
        self.assertEqual(dd.violation_layer("M2.2a", ""), "Metal2")
        self.assertIsNone(dd.violation_layer("weird", "no layer here"))


class Attribution(unittest.TestCase):
    def setUp(self):
        self.prof = pdk_profile.resolve("sky130A")

    def _entry(self, **kw):
        e = {"engine": "klayout", "rule": "m2.2", "description": "met2 spacing",
             "bbox_um": [10.0, 5.0, 10.1, 6.0], "layer": "met2"}
        e.update(kw)
        return e

    def test_net_by_intersection_and_layer(self):
        # sky130 gLayout met3 is physical met2; s2 (gLayout met2 = met1) is
        # excluded by layer, s1 is far away.
        e = dd.attribute(self._entry(), SNAP, self.prof)
        self.assertEqual(e["nets"], ["OUT"])
        self.assertEqual(e["owner"], "router")
        self.assertEqual(e["segments"][0]["id"], "s0")
        self.assertEqual(e["segments"][0]["from"], [9.9, 5.0])
        self.assertEqual(e["segments"][0]["to"], [9.9, 6.0])

    def test_unknown_layer_matches_all_layers(self):
        e = dd.attribute(self._entry(layer=None, description="", rule="odd.1"), SNAP, self.prof)
        self.assertEqual(sorted(e["nets"]), ["IN", "OUT"])

    def test_via_attribution(self):
        e = dd.attribute(self._entry(rule="via.4a", layer=None,
                                     bbox_um=[3.0, 3.0, 3.5, 3.5]), SNAP, self.prof)
        self.assertEqual(e["nets"], ["OUT"])
        self.assertEqual(e["vias"][0]["id"], "v0")

    def test_device_geometry_when_nothing_routed(self):
        e = dd.attribute(self._entry(bbox_um=[21.0, 1.0, 22.0, 2.0], layer=None),
                         SNAP, self.prof)
        self.assertEqual(e["nets"], [])
        self.assertEqual(e["owner"], "device/placement geometry")
        self.assertEqual(e["devices"], ["XM1"])

    def test_no_snapshot_is_labelled_unavailable(self):
        e = dd.attribute(self._entry(), None, self.prof)
        self.assertIn("unavailable", e["owner"])
        self.assertNotIn("nets", e)

    def test_magic_metal_spelling_matches_sky130_physical_name(self):
        # Magic writes "Metal2"; the sky130 profile calls the same layer "met2".
        e = dd.attribute(self._entry(layer=None, engine="magic", rule="met2.2",
                                     description="Metal2 spacing < 0.14um"),
                         SNAP, self.prof)
        self.assertEqual(e["layer"], "met2")
        self.assertEqual(e["nets"], ["OUT"])

    def test_spacing_halo_finds_the_neighbour_of_the_offending_shape(self):
        # The tile sits on the added shape (x 10.1-10.2); the routed neighbour
        # (x ~9.8-10.0) is within the 0.14 um rule distance.
        tile = self._entry(bbox_um=[10.1, 5.0, 10.2, 6.0],
                           description="met2 spacing < 0.14um")
        self.assertEqual(dd.attribute(tile, SNAP, self.prof)["nets"], ["OUT"])
        far = dict(tile, description="met2 width < 0.14um")     # not a spacing rule
        self.assertEqual(dd.attribute(far, SNAP, self.prof)["nets"], [])

    def test_gf180_physical_layer_names(self):
        gf = pdk_profile.resolve("gf180mcuD")
        snap = {"cell": "blk", "devices": {}, "vias": [],
                "segments": [{"id": "s0", "net": "A", "layer": "met2",
                              "x1": 0, "y1": 0, "x2": 5, "y2": 0, "width": 0.4},
                             {"id": "s1", "net": "B", "layer": "met3",
                              "x1": 0, "y1": 0, "x2": 5, "y2": 0, "width": 0.4}]}
        e = dd.attribute({"engine": "magic", "rule": "M2.2a", "layer": "Metal2",
                          "description": "Metal2 spacing",
                          "bbox_um": [1, -0.1, 2, 0.1]}, snap, gf)
        self.assertEqual(e["nets"], ["A"])


class Collect(unittest.TestCase):
    def _signoff(self, d, verdict="FAIL"):
        k = _w(d, "blk.klayout.lyrdb", LYRDB_SKY)
        m = _w(d, "blk.magic.drc.rpt", MAGIC)
        return {"verdict": verdict, "results": [
            {"engine": "magic", "status": "FAIL", "violations": 3,
             "rules": {"x": 3}, "report_path": m},
            {"engine": "klayout", "status": "FAIL", "violations": 3,
             "rules": {"m2.2": 2}, "report_path": k, "reports": [k]}]}

    def test_limit_totals_and_file(self):
        prof = pdk_profile.resolve("sky130A")
        with tempfile.TemporaryDirectory() as d:
            so = self._signoff(d)
            before = json.dumps(so, sort_keys=True)
            out = dd.collect(so, d, snapshot=SNAP, profile=prof, limit=2)
            self.assertEqual(json.dumps(so, sort_keys=True), before)  # no verdict change
            self.assertEqual(len(out["drc_violations"]), 2)
            # both engines represented under the limit
            self.assertEqual({e["engine"] for e in out["drc_violations"]},
                             {"magic", "klayout"})
            self.assertEqual(out["drc_violation_count"], 6)
            self.assertEqual(out["drc_violation_totals"]["klayout"]["m2.2"], 2)
            self.assertEqual(out["drc_violation_totals"]["magic"]["M3.2a"], 2)
            self.assertTrue(out["drc_violations_truncated"])
            full = json.load(open(out["drc_violations_file"]))
            self.assertEqual(len(full["violations"]), 6)
            self.assertEqual(os.path.basename(out["drc_violations_file"]),
                             "drc_violations.json")

    def test_default_limit_20_and_zero(self):
        with tempfile.TemporaryDirectory() as d:
            so = self._signoff(d)
            out = dd.collect(so, d)
            self.assertEqual(len(out["drc_violations"]), 6)
            self.assertFalse(out["drc_violations_truncated"])
            out0 = dd.collect(so, d, limit=0)
            self.assertEqual(out0["drc_violations"], [])
            self.assertEqual(out0["drc_violation_count"], 6)

    def test_clean_is_empty_and_writes_nothing_misleading(self):
        with tempfile.TemporaryDirectory() as d:
            k = _w(d, "c.lyrdb", LYRDB_SKY.split("<items>")[0] + "<items></items></report-database>")
            m = _w(d, "c.rpt", "blk\n----------\n[INFO] COUNT: 0\n")
            so = {"verdict": "PASS", "results": [
                {"engine": "magic", "status": "CLEAN", "report_path": m},
                {"engine": "klayout", "status": "CLEAN", "report_path": k}]}
            out = dd.collect(so, d)
            self.assertEqual(out["drc_violations"], [])
            self.assertEqual(out["drc_violation_count"], 0)

    def test_missing_reports_do_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            out = dd.collect({"results": [{"engine": "magic", "report_path": "/no/x"}]}, d)
            self.assertEqual(out["drc_violations"], [])


class LayoutSnapshotBinding(unittest.TestCase):
    """verify.drc names nets only from a layout.json provably made for this GDS."""

    def _setup(self, d, snap_extra):
        from mg.drc import _digest
        gds = os.path.join(d, "blk.gds")
        with open(gds, "wb") as f:
            f.write(b"gds-bytes-A")
        snap = dict(SNAP, **snap_extra(_digest(gds)))
        with open(os.path.join(d, "layout.json"), "w") as f:
            json.dump(snap, f)
        return gds

    def _call(self, gds, **args):
        from pathlib import Path
        from mg.agent.handlers.verify import _layout_snapshot
        return _layout_snapshot(args, Path(gds), "blk")

    def test_hash_match_gives_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            gds = self._setup(d, lambda h: {"gds_sha256": h})
            snap, why, warn = self._call(gds)
            self.assertIsNone(why)
            self.assertEqual(snap["segments"][0]["id"], "s0")

    def test_hash_mismatch_is_unavailable_with_reason(self):
        with tempfile.TemporaryDirectory() as d:
            gds = self._setup(d, lambda h: {"gds_sha256": h})
            with open(gds, "wb") as f:            # GDS edited after layout.json
                f.write(b"gds-bytes-B")
            snap, why, warn = self._call(gds)
            self.assertIsNone(snap)
            self.assertIn("different GDS", why)
            # explicit --layout is the caller's assertion: used, but flagged
            snap2, why2, warn2 = self._call(gds, layout=os.path.join(d, "layout.json"))
            self.assertIsNotNone(snap2)
            self.assertIsNone(why2)
            self.assertIn("different GDS", warn2)
            out = dd.collect({"results": [{"engine": "magic", "report_path": _w(
                d, "r.rpt", MAGIC)}]}, d, snapshot=snap, reason=why)
            self.assertTrue(all(e["owner"].startswith("unavailable (")
                                and "different GDS" in e["owner"]
                                and "nets" not in e for e in out["drc_violations"]))

    def test_legacy_without_hash_is_unavailable(self):
        with tempfile.TemporaryDirectory() as d:
            gds = self._setup(d, lambda h: {})
            snap, why, warn = self._call(gds)
            self.assertIsNone(snap)
            self.assertIn("no GDS hash", why)

    def test_wrong_cell_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            gds = self._setup(d, lambda h: {"gds_sha256": h, "cell": "other"})
            self.assertIn("not 'blk'", self._call(gds)[1])
            os.remove(os.path.join(d, "layout.json"))
            self.assertIn("no layout.json", self._call(gds)[1])


class NoVerdictChange(unittest.TestCase):
    def test_as_dict_additive_only(self):
        from mg.drc import DRCResult
        r = DRCResult(engine="klayout")
        r.raw["reports"] = ["/a.lyrdb", "/b.lyrdb"]
        d = r.as_dict()
        self.assertEqual(d["reports"], ["/a.lyrdb", "/b.lyrdb"])
        for key in ("engine", "status", "violations", "rules", "report_path"):
            self.assertIn(key, d)


if __name__ == "__main__":
    unittest.main()


LYRDB_HIER = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
 <top-cell>top</top-cell>
 <categories>
  <category><name>DF.6_MV</name><description>overhang</description><categories/></category>
 </categories>
 <items>
  <item><category>'DF.6_MV'</category><cell>stdc:1</cell>
   <values><value>box: (1,1;2,2)</value></values></item>
  <item><category>'DF.6_MV'</category><cell>stdc:r90</cell>
   <values><value>box: (1,1;2,2)</value></values></item>
  <item><category>'DF.6_MV'</category><cell>stdc:r90</cell>
   <values><value>box: (1,1;2,2)</value></values></item>
  <item><category>'DF.6_MV'</category><cell>top</cell>
   <values><value>box: (50,50;51,51)</value></values></item>
 </items>
</report-database>
"""


def _hier_gds(d):
    import gdstk
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    std = lib.new_cell("stdc")
    std.add(gdstk.rectangle((0, 0), (4, 3)))
    mid = lib.new_cell("mid")
    mid.add(gdstk.Reference(std, origin=(10, 20)))
    top = lib.new_cell("top")
    top.add(gdstk.Reference(mid, origin=(100, 0)))
    top.add(gdstk.Reference(std, origin=(0, 0), rotation=3.141592653589793 / 2))
    path = os.path.join(d, "x_iter14.gds")
    lib.write_gds(path)
    return path


class CellLocalMarkers(unittest.TestCase):
    def test_cell_local_markers_are_never_top_level_coordinates(self):
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_lyrdb_items(_w(d, "h.lyrdb", LYRDB_HIER))
        local = [e for e in items if e["frame"] == "cell-local"]
        self.assertEqual(len(local), 3)
        for e in local:
            self.assertEqual(e["cell"], "stdc")
            self.assertIsNone(e["bbox_um"])
            self.assertEqual(e["bbox_cell_um"], [1.0, 1.0, 2.0, 2.0])
        self.assertEqual({e["cell_variant"] for e in local}, {"1", "r90"})
        top = [e for e in items if e["frame"] == "top"]
        self.assertEqual(top[0]["bbox_um"], [50.0, 50.0, 51.0, 51.0])
        self.assertEqual(top[0]["cell"], "top")

    def test_placements_from_the_gds_hierarchy(self):
        with tempfile.TemporaryDirectory() as d:
            gds = _hier_gds(d)
            items = dd.parse_lyrdb_items(_w(d, "h.lyrdb", LYRDB_HIER))
            dd.locate_cell_markers(items, gds)
        plain = next(e for e in items if e.get("cell_variant") == "1")
        self.assertEqual(plain["placement_count"], 2)
        self.assertNotIn("placement_count_capped", plain)

        paths = {p["instance_path"] for p in plain["placements"]}
        self.assertTrue(any(p.startswith("top > mid@(100.000,0.000) > stdc@(10.000,20.000)")
                            for p in paths))
        boxes = [p["bbox_um"] for p in plain["placements"]]
        self.assertIn([111.0, 21.0, 112.0, 22.0], boxes)       # via mid
        self.assertIn([-2.0, 1.0, -1.0, 2.0], boxes)           # rotated 90 deg
        self.assertNotIn("bbox_top_um", plain)                  # two placements
        self.assertIsNone(plain["bbox_um"])
        # an orientation-named variant keeps only that orientation (the
        # rotated placement); a single placement yields one top-level box
        r90 = next(e for e in items if e.get("cell_variant") == "r90")
        self.assertEqual(r90["placement_count"], 1)
        self.assertEqual(r90["bbox_top_um"], [-2.0, 1.0, -1.0, 2.0])
        self.assertEqual(r90["frame"], "cell-local")

    def test_walk_stops_and_is_labelled_when_the_cap_is_hit(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            gds = _hier_gds(d)
            items = dd.parse_lyrdb_items(_w(d, "h.lyrdb", LYRDB_HIER))
            with mock.patch.object(dd, "_PLACEMENT_CAP", 1):
                found, why = dd._placements(gds, "top", {"stdc"})
                dd.locate_cell_markers(items, gds)
        self.assertIsNone(why)
        self.assertEqual(len(found["stdc"]), 1)             # stopped at the cap
        plain = next(e for e in items if e.get("cell_variant") == "1")
        self.assertEqual(plain["placement_count"], 1)
        self.assertTrue(plain["placement_count_capped"])

    def test_unresolvable_hierarchy_says_why(self):
        with tempfile.TemporaryDirectory() as d:
            items = dd.parse_lyrdb_items(_w(d, "h.lyrdb", LYRDB_HIER))
            dd.locate_cell_markers(items, os.path.join(d, "missing.gds"))
        local = next(e for e in items if e["frame"] == "cell-local")
        self.assertIn("placements_unavailable", local)
        e = dd.attribute(local, SNAP)
        self.assertTrue(e["owner"].startswith("unavailable (marker is cell-local in stdc"))

    def test_identical_markers_in_one_report_are_all_counted(self):
        with tempfile.TemporaryDirectory() as d:
            k = _w(d, "h.lyrdb", LYRDB_HIER)
            so = {"results": [{"engine": "klayout", "report_path": k, "reports": [k]}]}
            out = dd.collect(so, d)
        self.assertEqual(out["drc_violation_count"], 4)
        self.assertEqual(out["drc_violation_totals"]["klayout"]["DF.6_MV"], 4)

    def test_the_same_marker_in_two_reports_counts_once(self):
        with tempfile.TemporaryDirectory() as d:
            k1 = _w(d, "deep.lyrdb", LYRDB_HIER)
            k2 = _w(d, "flat.lyrdb", LYRDB_HIER)
            so = {"results": [{"engine": "klayout", "report_path": k1,
                               "reports": [k1, k2]}]}
            out = dd.collect(so, d)
        self.assertEqual(out["drc_violation_count"], 4)

    def test_info_issue_names_layout_flag_and_hash(self):
        from mg.agent.envelope import Result
        from mg.agent.handlers import verify
        from pathlib import Path

        class Ctx:
            run_dir = None

        with tempfile.TemporaryDirectory() as d:
            Ctx.run_dir = Path(d)
            k = _w(d, "h.lyrdb", LYRDB_HIER)
            so = {"results": [{"engine": "klayout", "report_path": k, "reports": [k]}]}
            r = Result(tool="verify.drc")
            verify.add_drc_detail(r, Ctx, None, so, {}, None, "no layout.json")
        issue = [i for i in r.issues if i["code"] == "DRC_ATTRIBUTION_UNAVAILABLE"]
        self.assertEqual(len(issue), 1)
        self.assertEqual(issue[0]["severity"], "info")
        self.assertIn("--layout", issue[0]["hint"])
        self.assertIn("gds_sha256", issue[0]["hint"])
