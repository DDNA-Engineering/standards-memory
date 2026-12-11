from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_corpus_volumes.py"


def _load():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("build_corpus_volumes", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _corpus(root: Path, sizes: list[int]) -> tuple[Path, Path]:
    (root / "packs").mkdir(parents=True)
    acquisition = root / "acquisition-manifest.json"
    acquisition.write_text(json.dumps({"records": []}), encoding="utf-8")
    entries = []
    for number, size in enumerate(sizes):
        ident = str(1000 + number)
        data = bytes([number % 251]) * size
        (root / "packs" / f"{ident}.zip").write_bytes(data)
        entries.append({
            "ident_number": ident,
            "document_id": f"MIL-PRF-{ident}",
            "pack_id": f"compiled.dla.mil-prf.ident-{ident}",
            "package_digest": _sha(f"pkg-{ident}".encode()),
            "archive_path": f"packs/{ident}.zip",
            "archive_bytes": size,
            "archive_sha256": _sha(data),
        })
    corpus = root / "corpus.json"
    corpus.write_text(json.dumps({
        "corpus_id": "dla-active-mil-prf-current-page-text",
        "acquisition_manifest_sha256": _sha(acquisition.read_bytes()),
        "failures": [],
        "summary": {"status": "complete", "compiled_record_count": len(entries)},
        "entries": entries,
    }), encoding="utf-8")
    return corpus, acquisition


class CorpusVolumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load()
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _build(self, sizes: list[int], limit: int, out: str = "out") -> list[dict]:
        corpus, acquisition = _corpus(self.root / f"corpus-{out}", sizes)
        return self.module.build_class_volumes(
            version="0.2.0", slug="mil-prf", corpus_index=corpus, acquisition_manifest=acquisition,
            output_dir=self.root / out, limit=limit,
        )

    def test_packs_split_into_volumes_under_the_limit_each_pack_once(self) -> None:
        limit = 200_000
        volumes = self._build([60_000] * 7, limit)
        self.assertGreater(len(volumes), 1)
        seen: list[str] = []
        for volume in volumes:
            path = self.root / "out" / volume["name"]
            self.assertLessEqual(path.stat().st_size, limit)
            self.assertEqual(volume["sha256"], _sha(path.read_bytes()))
            prefix = volume["name"].removesuffix(".zip") + "/"
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read(prefix + "bundle-manifest.json"))
                self.assertEqual(manifest["version"], "0.2.0")
                members = {item["path"] for item in manifest["files"]}
                self.assertIn("corpus/corpus.json", members)
                self.assertIn("provenance/acquisition-manifest.json", members)
                for item in manifest["files"]:
                    self.assertEqual(_sha(archive.read(prefix + item["path"])), item["sha256"])
                seen += sorted(m for m in members if m.startswith("corpus/packs/"))
        self.assertEqual(sorted(seen), [f"corpus/packs/{1000 + n}.zip" for n in range(7)])
        self.assertEqual(len(seen), len(set(seen)))

    def test_volumes_are_deterministic(self) -> None:
        first = self._build([50_000] * 3, 120_000, out="one")
        second = self._build([50_000] * 3, 120_000, out="two")
        self.assertEqual([v["sha256"] for v in first], [v["sha256"] for v in second])

    def test_a_pack_larger_than_a_volume_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "does not fit"):
            self._build([500_000], 200_000)

    def test_release_digest_is_the_canonical_archive_list(self) -> None:
        archives = [{"name": "a.zip", "url": "u", "sha256": "0" * 64, "size_bytes": 1, "corpus_id": "x"}]
        expected = _sha(b'[{"name":"a.zip","sha256":"' + b"0" * 64 + b'","size_bytes":1,"url":"u"}]\n')
        self.assertEqual(self.module.release_digest(archives), expected)


if __name__ == "__main__":
    unittest.main()
