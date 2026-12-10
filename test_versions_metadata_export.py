"""versions.json: the raw metadata (license included) of every Hebrew version.

Runs without Sefaria or Mongo: `run_version_metadata_export` imports
`sefaria.system.database` lazily, so a stub module is enough.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

from run_exports import VERSIONS_METADATA_FILENAME, run_version_metadata_export


class FakeTexts:
    def __init__(self, docs):
        self.docs = docs
        self.queries = []

    def find(self, query, projection=None):
        self.queries.append((query, projection))
        matched = [d for d in self.docs if all(d.get(k) == v for k, v in query.items())]
        keep = {k for k, v in (projection or {}).items() if v and k != "_id"}
        return iter([{k: v for k, v in d.items() if k in keep} for d in matched])


def version(title, version_title, **extra):
    return {"language": "he", "title": title, "versionTitle": version_title, **extra}


class VersionMetadataExportTest(unittest.TestCase):
    def _run(self, docs):
        texts = FakeTexts(docs)
        mod = types.ModuleType("sefaria.system.database")
        mod.db = types.SimpleNamespace(texts=texts)
        for name, m in (("sefaria", types.ModuleType("sefaria")),
                        ("sefaria.system", types.ModuleType("sefaria.system")),
                        ("sefaria.system.database", mod)):
            self.addCleanup(sys.modules.pop, name, None)
            sys.modules[name] = m
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("SEFARIA_EXPORT_PATH")
            os.environ["SEFARIA_EXPORT_PATH"] = tmp
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    run_version_metadata_export()
                raw = (Path(tmp) / VERSIONS_METADATA_FILENAME).read_bytes()
            finally:
                if old is None:
                    os.environ.pop("SEFARIA_EXPORT_PATH", None)
                else:
                    os.environ["SEFARIA_EXPORT_PATH"] = old
        return json.loads(raw), raw, texts, buf.getvalue()

    def test_upstream_fields_and_license_are_written_as_is(self):
        out, _, texts, _ = self._run([
            version("Genesis", "Miqra", versionTitleInHebrew="מקרא", versionSource="https://x",
                    license="CC-BY-SA", actualLanguage="he", digitizedBySefaria=True,
                    chapter=[["ignored"]]),
            {"language": "en", "title": "Genesis", "versionTitle": "JPS", "license": "CC0"},
        ])
        query, projection = texts.queries[0]
        self.assertEqual({"language": "he"}, query)
        self.assertEqual(0, projection["_id"])
        self.assertEqual([{
            "title": "Genesis", "versionTitle": "Miqra", "versionTitleInHebrew": "מקרא",
            "versionSource": "https://x", "license": "CC-BY-SA", "actualLanguage": "he",
            "digitizedBySefaria": True,
        }], out)

    def test_copyright_versions_are_kept(self):
        """The reader joins every version merged.json names; none may be missing."""
        out, _, _, _ = self._run([version("A", "v1", license="Copyright: X")])
        self.assertEqual("Copyright: X", out[0]["license"])

    def test_output_is_sorted_and_byte_stable(self):
        docs = [version("B", "v1"), version("A", "v2", license="b"), version("A", "v2", license="a"),
                version("A", "v1")]
        out, raw, _, _ = self._run(docs)
        self.assertEqual([("A", "v1"), ("A", "v2"), ("A", "v2"), ("B", "v1")],
                         [(r["title"], r["versionTitle"]) for r in out])
        _, raw_reversed, _, _ = self._run(list(reversed(docs)))
        self.assertEqual(raw, raw_reversed)
        self.assertTrue(raw.endswith(b"\n"))

    def test_unjoinable_records_are_named_and_skipped(self):
        out, _, _, log = self._run([
            version("A", "v1"),
            version({"en": "embedded"}, "v1"),
            version("B", None),
            version("", "v1"),
        ])
        self.assertEqual([("A", "v1")], [(r["title"], r["versionTitle"]) for r in out])
        self.assertIn("3 Hebrew version(s) without a usable title/versionTitle", log)

    def test_non_json_values_become_null(self):
        out, _, _, _ = self._run([version("A", "v1", license=object(), versionSource=["x"])])
        self.assertIsNone(out[0]["license"])
        self.assertIsNone(out[0]["versionSource"])

    def test_no_hebrew_version_fails_loudly(self):
        with self.assertRaisesRegex(RuntimeError, "refusing to write an empty versions.json"):
            self._run([{"language": "en", "title": "A", "versionTitle": "v1"}])


if __name__ == "__main__":
    unittest.main()
