"""The export benchmark's own tools (tools/benchmark/)."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.benchmark.normalized_hashes import normalize_versions

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / "tools" / "benchmark"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_leg(base: Path, name: str, files: dict, normalized: dict | None = None,
              archive: dict | None = None, sefaria="a" * 40, gen="1", size=100):
    leg = base / name
    leg.mkdir()
    listing = lambda m: "".join(f"{v}  ./{k}\n" for k, v in sorted(m.items()))
    (leg / "tree.sha256").write_text(listing(files))
    (leg / "tree.normalized.sha256").write_text(listing(normalized or files))
    (leg / "archive.sha256").write_text(listing(archive if archive is not None else files))
    (leg / "archive_bytes").write_text(f"{size}\n")
    (leg / "stages.json").write_text(json.dumps({"links": 400.0, "compress": 700.0}))
    (leg / "identity.json").write_text(json.dumps({
        "leg": name, "exporter_sha": "b" * 40, "sefaria_project_sha": sefaria,
        "dump_generation_start": gen, "dump_generation_end": gen, "job_seconds": 2000}))
    return leg


class CompareRunsTest(unittest.TestCase):
    def run_compare(self, base, *legs):
        summary = base / "summary.md"
        result = subprocess.run(
            [sys.executable, str(TOOLS / "compare_runs.py"), *map(str, legs), "--summary", str(summary)],
            text=True, capture_output=True)
        return result.returncode, summary.read_text()

    def test_identical_runs_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            files = {"json/a/merged.json": "1" * 64, "links/links0.csv": "2" * 64}
            code, text = self.run_compare(base, write_leg(base, "baseline", files),
                                          write_leg(base, "candidate", files),
                                          write_leg(base, "candidate-profiled", files))
            self.assertEqual(code, 0, text)
            self.assertIn("✅ passed", text)

    def test_versions_order_difference_vs_baseline_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            norm = {"json/a/merged.json": "merged-normalized:" + "9" * 64}
            code, text = self.run_compare(
                base,
                write_leg(base, "baseline", {"json/a/merged.json": "1" * 64}, norm),
                write_leg(base, "candidate", {"json/a/merged.json": "3" * 64}, norm))
            self.assertEqual(code, 0, text)
            self.assertIn("1 merged.json differ only in `versions` order", text)

    def test_nondeterministic_candidates_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            norm = {"json/a/merged.json": "merged-normalized:" + "9" * 64}
            code, text = self.run_compare(
                base,
                write_leg(base, "baseline", {"json/a/merged.json": "1" * 64}, norm),
                write_leg(base, "candidate", {"json/a/merged.json": "3" * 64}, norm),
                write_leg(base, "candidate-extra-1", {"json/a/merged.json": "4" * 64}, norm))
            self.assertEqual(code, 1)
            self.assertIn("❌ 1 differing paths", text)

    def test_content_difference_missing_file_bad_archive_and_inputs_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            code, _ = self.run_compare(base, write_leg(base, "baseline", {"x": "1" * 64}),
                                       write_leg(base, "candidate", {"x": "2" * 64}))
            self.assertEqual(code, 1)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            code, _ = self.run_compare(base, write_leg(base, "baseline", {"x": "1" * 64, "y": "1" * 64}),
                                       write_leg(base, "candidate", {"x": "1" * 64}))
            self.assertEqual(code, 1)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            code, text = self.run_compare(base, write_leg(base, "baseline", {"x": "1" * 64}),
                                          write_leg(base, "candidate", {"x": "1" * 64}, archive={}))
            self.assertEqual(code, 1)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            code, text = self.run_compare(base, write_leg(base, "baseline", {"x": "1" * 64}),
                                          write_leg(base, "candidate", {"x": "1" * 64}, gen="2"))
            self.assertEqual(code, 1)
            self.assertIn("did NOT see identical inputs", text)

    def test_live_textimages_differences_are_reported_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            code, text = self.run_compare(
                base, write_leg(base, "baseline", {"textimages/ab": "1" * 64}),
                write_leg(base, "candidate", {"textimages/ab": "2" * 64}))
            self.assertEqual(code, 0, text)
            self.assertIn("live textimages differences: 1", text)

    def test_merged_formatting_changes_fail_the_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            documents = [b'{"text":["same"],"versions":[["v","s"]]}\n',
                         b'{\n  "versions": [["v", "s"]],\n  "text": ["same"]\n}\n']
            legs = []
            for name, data in zip(("baseline", "candidate"), documents):
                path = "json/a/merged.json"
                norm = "merged-normalized:" + sha(normalize_versions(data))
                legs.append(write_leg(base, name, {path: sha(data)}, {path: norm}))
            code, text = self.run_compare(base, *legs)
            self.assertEqual(code, 1, text)
            self.assertIn("1 differing paths", text)


class NormalizedHashesTest(unittest.TestCase):
    def test_only_raw_array_elements_move(self):
        import itertools
        elements = [b'["Z", null]', b'["A", "brackets ], \\\"versions\\\": ["]',
                    '["א", "מקור"]'.encode()]
        prefix = b'{\r\n "nested": {"versions": [2, 1]},\r\n "versions": [\r\n  '
        separator = b',\r\n  '
        suffix = b'\r\n ], "text": ["unchanged"]\r\n}\r\n'
        expected = prefix + separator.join(sorted(elements)) + suffix
        for order in itertools.permutations(elements):
            self.assertEqual(expected, normalize_versions(prefix + separator.join(order) + suffix))

    def test_formatting_key_order_and_escapes_remain_significant(self):
        baseline = b'{"versions": [["b", "s"], ["a", "s"]], "meta": {"x": 1, "y": 2}}\n'
        variants = [
            baseline.replace(b'"meta":', b' "meta":'),
            baseline.replace(b'{"x": 1, "y": 2}', b'{"y": 2, "x": 1}'),
            b'{"meta": {"x": 1, "y": 2}, "versions": [["b", "s"], ["a", "s"]]}\n',
            baseline.replace(b'\n', b'\r\n'),
            baseline.rstrip(b'\n'),
            baseline.replace(b'["b", "s"]', b'["b","s"]'),
            baseline.replace(b'"a"', b'"\\u0061"'),
            baseline.replace(b'"versions"', b'"ver\\u0073ions"'),
            baseline.replace(b'], [', b'],  ['),
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                self.assertEqual(json.loads(baseline), json.loads(variant))
                self.assertNotEqual(normalize_versions(baseline), normalize_versions(variant))

    def test_documents_without_a_reorderable_top_level_array_stay_verbatim(self):
        for data in (b'{ "versions": [] }\r\n', b'{"versions": [["v","s"]]}\n',
                     b'{"nested": {"versions": [2,1]}}', b'{"versions": null}', b'[2,1]'):
            self.assertEqual(data, normalize_versions(data))

    def test_duplicate_keys_and_invalid_json_fail(self):
        for data in (b'{"versions": [2,1], "versions": [1,2]}',
                     b'{"versions": [2,1], "text": {"x": 1, "x": 2}}',
                     b'{"versions": [2,1],}', b'{"versions": [2,1]} trailing'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                normalize_versions(data)

    def test_only_merged_versions_order_is_normalised(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for root, versions, text in ((a, [["V1", "s1"], ["V2", None]], "x"),
                                         (b, [["V2", None], ["V1", "s1"]], "x")):
                book = Path(root, "json", "Cat", "Book")
                book.mkdir(parents=True)
                (book / "merged.json").write_text(json.dumps(
                    {"title": "Book", "versions": versions, "text": [text]}, indent=4), encoding="utf-8")
                (book / "V1.json").write_text(json.dumps({"versions": versions}), encoding="utf-8")
            out = lambda r: subprocess.run([sys.executable, str(TOOLS / "normalized_hashes.py"), r],
                                           text=True, capture_output=True, check=True).stdout
            la, lb = out(a).splitlines(), out(b).splitlines()
            merged = [l for l in la if l.endswith("merged.json")]
            self.assertTrue(merged[0].startswith("merged-normalized:"))
            self.assertIn(merged[0], lb)
            other = [l for l in la if l.endswith("V1.json")][0]
            self.assertNotIn(other, lb, "non-merged files stay raw byte hashes")
            book = Path(b, "json", "Cat", "Book", "merged.json")
            book.write_text(json.dumps({"title": "Book", "versions": [["V1", "s1"], ["V2", None]],
                                        "text": ["changed"]}), encoding="utf-8")
            self.assertNotIn(merged[0], out(b).splitlines(), "text changes still show")


class StageTimesTest(unittest.TestCase):
    def test_spans_between_markers(self):
        log = (
            "2026-12-03T15:20:35.000Z Starting export pipeline...\n"
            "2026-12-03T15:23:34.500Z Sefaria-Project at " + "c" * 40 + "\n"
            "2026-12-03T15:33:56.000Z ▶️  Running export_links (extended)...\n"
            "2026-12-03T15:41:10.000Z ✅ links export done in 7m14s: links=1\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "log")
            path.write_text(log, encoding="utf-8")
            out = Path(tmp, "out.json")
            subprocess.run([sys.executable, str(TOOLS / "stage_times.py"), str(path), "--output", str(out)],
                           check=True, capture_output=True)
            times = json.loads(out.read_text())
        self.assertEqual(times["dump_download_extract"], 179.5)
        self.assertEqual(times["links"], 434.0)
        self.assertIsNone(times["compress"])


if __name__ == "__main__":
    unittest.main()
