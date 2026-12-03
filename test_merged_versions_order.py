"""merged.json `versions` order must not depend on the process hash seed."""
import json
import os
import subprocess
import sys
import unittest

from run_exports import merged_versions_rank, order_merged_versions


class FakeCursor:
    def __init__(self, docs):
        self.docs = docs
        self.sort_spec = None

    def sort(self, spec):
        self.sort_spec = spec
        return self

    def __iter__(self):
        return iter(self.docs)


class FakeTexts:
    def __init__(self, docs):
        self.docs = docs
        self.calls = []

    def find(self, filt, projection):
        self.calls.append((filt, projection))
        self.cursor = FakeCursor([d for d in self.docs if d["title"] == filt["title"]])
        return self.cursor


class FakeDb:
    def __init__(self, docs):
        self.texts = FakeTexts(docs)


DOCS = [  # already in the (priority desc, _id asc) order mongod returns
    {"title": "T", "versionTitle": "Vilna", "versionSource": "https://a"},
    {"title": "T", "versionTitle": "Warsaw", "versionSource": None},
    {"title": "T", "versionTitle": "Venice", "versionSource": "https://c"},
]


class MergedVersionsOrderTest(unittest.TestCase):
    def test_rank_uses_upstreams_exact_merge_sort(self):
        db = FakeDb(DOCS)
        rank = merged_versions_rank(db, "T")
        self.assertEqual(db.texts.calls, [({"title": "T", "language": "he"},
                                           {"versionTitle": 1, "versionSource": 1})])
        self.assertEqual(db.texts.cursor.sort_spec, [["priority", -1], ["_id", 1]])
        self.assertEqual(rank, {("Vilna", "https://a"): 0, ("Warsaw", None): 1,
                                ("Venice", "https://c"): 2})

    def test_every_permutation_lands_in_merge_order(self):
        import itertools
        rank = merged_versions_rank(FakeDb(DOCS), "T")
        pairs = [("Venice", "https://c"), ("Vilna", "https://a"), ("Warsaw", None)]
        for perm in itertools.permutations(pairs):
            doc = {"versions": list(perm)}
            order_merged_versions(doc, "T", lambda _t: rank)
            self.assertEqual(doc["versions"], [("Vilna", "https://a"), ("Warsaw", None),
                                               ("Venice", "https://c")])

    def test_contents_are_never_changed_and_unranked_go_last(self):
        doc = {"versions": [("Z", "z"), ("Vilna", "https://a"), ("A", "a")]}
        order_merged_versions(doc, "T", lambda _t: {("Vilna", "https://a"): 0})
        self.assertEqual(doc["versions"], [("Vilna", "https://a"), ("A", "a"), ("Z", "z")])

    def test_single_version_docs_are_not_queried(self):
        calls = []
        doc = {"versions": [("Only", "x")]}
        order_merged_versions(doc, "T", lambda t: calls.append(t) or {})
        order_merged_versions({}, "T", lambda t: calls.append(t) or {})
        self.assertEqual(calls, [])
        self.assertEqual(doc["versions"], [("Only", "x")])

    def test_output_is_identical_under_different_hash_seeds(self):
        """The bug itself: list(set(...)) differs between processes."""
        script = (
            "import json, sys\n"
            "sys.path.insert(0, %r)\n"
            "from run_exports import order_merged_versions\n"
            "pairs = [('V%%d' %% i, 'https://s/%%d' %% i) for i in range(12)]\n"
            "rank = {p: i for i, p in enumerate(pairs)}\n"
            "doc = {'versions': list(set(pairs))}\n"
            "raw = json.dumps(list(set(pairs)))\n"
            "order_merged_versions(doc, 'T', lambda _t: rank)\n"
            "print(raw); print(json.dumps(doc['versions']))\n"
        ) % os.path.dirname(os.path.abspath(__file__))
        outputs = []
        for seed in ("1", "2", "3", "4"):
            env = dict(os.environ, PYTHONHASHSEED=seed)
            out = subprocess.run([sys.executable, "-c", script], env=env, text=True,
                                 capture_output=True, check=True).stdout.splitlines()
            outputs.append(out)
        self.assertGreater(len({o[0] for o in outputs}), 1, "unordered set should vary")
        self.assertEqual(len({o[1] for o in outputs}), 1)
        self.assertEqual(json.loads(outputs[0][1])[0], ["V0", "https://s/0"])


if __name__ == "__main__":
    unittest.main()
