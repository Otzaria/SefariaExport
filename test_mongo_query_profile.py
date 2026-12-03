"""mongo_query_profile.py: summaries carry structure, never Sefaria data."""
import json
import os
import tempfile
import unittest

import mongo_query_profile as mqp


def entry(op, ns, command, plan, millis=1, **extra):
    return dict({"op": op, "ns": ns, "command": command, "planSummary": plan,
                 "millis": millis, "ts": 1}, **extra)


CATALOGUE = {
    "links": {(("refs.0", "1"),): "refs.0_1", (("expandedRefs0", "1"),): "expandedRefs0_1",
              (("_id", "1"),): "_id_"},
    "texts": {(("title", "1"),): "title_1", (("_id", "1"),): "_id_"},
    "place": {(("point", "2dsphere"),): "point_2dsphere"},
}


class ShapeTests(unittest.TestCase):
    def test_literals_are_replaced_by_types(self):
        self.assertEqual(
            mqp.shape({"title": "Secret Book", "n": {"$in": ["a", "b", 3]}, "x": [{"y": 1.5}]}),
            {"title": "<str>", "n": {"$in": ["<str>", "<int>"]}, "x": [{"y": "<float>"}]})
        # Field paths are structure and stay readable.
        self.assertEqual(mqp.shape([{"$group": {"_id": "$type", "n": {"$sum": 1}}}]),
                         [{"$group": {"_id": "$type", "n": {"$sum": "<int>"}}}])

    def test_getmore_is_grouped_with_its_originating_find(self):
        find = {"find": "links", "filter": {}, "sort": {"refs.0": 1},
                "projection": {"refs": 1}}
        first = mqp.command_shape(entry("query", "sefaria.links", find, "IXSCAN { refs.0: 1 }"))
        more = mqp.command_shape({"op": "getmore", "command": {"getMore": 5},
                                  "originatingCommand": find})
        self.assertEqual(first, more)
        self.assertEqual(first["sort"], {"refs.0": 1})

    def test_plan_summary_parsing(self):
        self.assertEqual(mqp.parse_plan_summary("IXSCAN { refs.0: 1 }, IXSCAN { a: 1, b.c: -1 }"),
                         [("IXSCAN", (("refs.0", "1"),)), ("IXSCAN", (("a", "1"), ("b.c", "-1")))])
        self.assertEqual(mqp.parse_plan_summary('IXSCAN { point: "2dsphere" }'),
                         [("IXSCAN", (("point", "2dsphere"),))])
        self.assertEqual(mqp.parse_plan_summary("COLLSCAN"), [])


class SummaryTests(unittest.TestCase):
    def summarise(self, entries, counts=None):
        return mqp.summarise(entries, counts or {"links": 5_000_000, "texts": 9_000, "term": 50},
                             CATALOGUE, 10_000, "sefaria")

    def test_indexes_collections_and_flags(self):
        entries = [
            entry("query", "sefaria.links", {"find": "links", "filter": {}, "sort": {"refs.0": 1}},
                  "IXSCAN { refs.0: 1 }", millis=5),
            {"op": "getmore", "ns": "sefaria.links", "command": {"getMore": 1},
             "originatingCommand": {"find": "links", "filter": {}, "sort": {"refs.0": 1}},
             "planSummary": "IXSCAN { refs.0: 1 }", "millis": 7},
            entry("query", "sefaria.texts", {"find": "texts", "filter": {"title": "Genesis"}},
                  "IXSCAN { title: 1 }"),
            entry("query", "sefaria.texts", {"find": "texts", "filter": {"title": "Exodus"}},
                  "IXSCAN { title: 1 }"),
            entry("query", "sefaria.links", {"find": "links", "filter": {"type": "x"}},
                  "COLLSCAN", millis=900),
            entry("query", "sefaria.term", {"find": "term", "filter": {}}, "COLLSCAN"),
            entry("command", "sefaria.texts", {"aggregate": "texts", "pipeline": [{"$sort": {"x": 1}}]},
                  "COLLSCAN", hasSortStage=True),
            entry("query", "sefaria.links", {"find": "links", "filter": {"_id": 1}}, "IDHACK"),
            entry("query", "sefaria.system.js", {"find": "system.js"}, "COLLSCAN"),
        ]
        report = self.summarise(entries)
        self.assertEqual(report["entries"], len(entries))
        self.assertEqual(report["collections_read"], {"links": 4, "term": 1, "texts": 3})
        used = {(i["collection"], i["name"]): i["ops"] for i in report["indexes_used"]}
        self.assertEqual(used, {("links", "refs.0_1"): 2, ("texts", "title_1"): 2, ("links", "_id_"): 1})
        flags = [(f["flag"], f["ns"]) for f in report["flags"]]
        # term is below --collscan-min-docs; links is not.
        self.assertEqual(sorted(flags), [("BLOCKING_SORT", "sefaria.texts"),
                                         ("COLLSCAN", "sefaria.links")])
        # Two titles, one shape: grouped, and no title text in the output.
        title_groups = [g for g in report["groups"] if g["shape"].get("filter") == {"title": "<str>"}]
        self.assertEqual(title_groups[0]["count"], 2)
        dumped = json.dumps(report)
        self.assertNotIn("Genesis", dumped)
        self.assertNotIn("Exodus", dumped)
        # Most expensive first.
        self.assertEqual(report["groups"][0]["planSummary"], "COLLSCAN")

    def test_unknown_index_pattern_is_reported_not_dropped(self):
        report = self.summarise([entry("query", "sefaria.links", {"find": "links"},
                                       "IXSCAN { refs.1: 1 }")])
        self.assertTrue(report["indexes_used"][0]["name"].startswith("?"))
        self.assertEqual(mqp.export_index_set(report)["indexes"], [])

    def test_export_index_set_format_matches_the_index_builder(self):
        report = self.summarise([
            entry("query", "sefaria.links", {"find": "links"}, "IXSCAN { refs.0: 1 }"),
            entry("query", "sefaria.links", {"find": "links"}, "IDHACK"),
            entry("query", "sefaria.place", {"find": "place"}, 'GEO_NEAR_2DSPHERE { point: "2dsphere" }'),
        ])
        index_set = mqp.export_index_set(report)
        self.assertEqual(index_set["indexes"], [{"collection": "links", "name": "refs.0_1"},
                                                {"collection": "place", "name": "point_2dsphere"}])

    def test_reports_are_never_written_inside_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["SEFARIA_EXPORT_PATH"] = os.path.join(tmp, "exports")
            try:
                with self.assertRaises(SystemExit):
                    mqp.write_json(os.path.join(tmp, "exports", "metadata", "p.json"), {})
                mqp.write_json(os.path.join(tmp, "output", "profile", "p.json"), {"a": 1})
            finally:
                del os.environ["SEFARIA_EXPORT_PATH"]


@unittest.skipUnless(os.environ.get("MONGOD_BINARY"), "set MONGOD_BINARY for real MongoDB tests")
class RealProfilerTests(unittest.TestCase):
    """enable → queries → report against a disposable local mongod."""

    def test_round_trip(self):
        import shutil
        import socket
        import subprocess
        import time
        import pymongo

        binary = shutil.which(os.environ["MONGOD_BINARY"])
        tmp = tempfile.TemporaryDirectory(prefix="profile-test-")
        self.addCleanup(tmp.cleanup)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen([binary, "--dbpath", tmp.name, "--bind_ip", "127.0.0.1",
                                    "--port", str(port), "--logpath", os.path.join(tmp.name, "log")],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: (process.terminate(), process.wait(timeout=10)))
        client = pymongo.MongoClient("127.0.0.1", port, serverSelectionTimeoutMS=15000)
        self.addCleanup(client.close)
        client.admin.command("ping")
        db = client.sefaria
        db.links.insert_many([{"refs": [f"Book {i}:1", f"Other {i}:1"]} for i in range(3000)])
        db.links.create_index("refs.0")
        mqp.enable(db, size_mb=16)
        list(db.links.find({}, {"refs": 1}).sort([("refs.0", 1)]))
        list(db.links.find({"refs.1": "Other 7:1"}))
        result = mqp.report(db, collscan_min_docs=1000)
        self.assertFalse(result["possibly_wrapped"])
        self.assertEqual([(i["collection"], i["name"]) for i in result["indexes_used"]],
                         [("links", "refs.0_1")])
        self.assertEqual([(f["flag"], f["ns"]) for f in result["flags"]],
                         [("COLLSCAN", "sefaria.links")])
        self.assertNotIn("Other 7:1", json.dumps(result, default=str))
        self.assertEqual(db.command({"profile": -1})["was"], 0)


if __name__ == "__main__":
    unittest.main()
