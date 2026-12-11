"""Split compiled DLA corpora into release volumes under GitHub's 2 GiB asset limit.

One release of the MIL-STD, MIL-DTL and MIL-PRF libraries is far larger than one GitHub
release asset. Each volume is a zip named ``standardsforge-ready-<version>-<class>-<n>.zip``
whose single top folder holds:

- ``bundle-manifest.json``: the version, the volume, and the SHA-256 and size of every file;
- ``corpus/corpus.json`` and ``provenance/acquisition-manifest.json`` of its class, identical
  in every volume of that class, so a reader verifies each pack against the whole corpus;
- a share of the class's ``corpus/packs/*.zip``, each pack in exactly one volume.

The volumes are deterministic: packs are assigned in identifier order and every entry has a
fixed timestamp. ``volumes.json`` lists them with the ``release`` section of a DDNA
``ddna.standardsforge-lock.v2`` (its ``sha256`` is the digest of the archive list).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_prepared_distribution import (  # noqa: E402
    _load_acquisition_snapshot,
    _sha256,
    _validate_corpus,
    _write_bytes,
    _write_file,
)


VOLUME_LIMIT_BYTES = int(1.9 * 1024**3)
# Corpus content is released apart from the runtime package: tag corpus-v<version>.
RELEASE_URL = "https://github.com/DDNA-Engineering/standards-memory/releases/download/corpus-v{version}/{name}"
VERSION_RE = re.compile(r"^[0-9A-Za-z.+-]{1,40}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# Room for the central directory, local headers and bundle-manifest.json of a volume.
ENTRY_OVERHEAD_BYTES = 512


def _canonical(payload: object) -> bytes:
    return (json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def release_digest(archives: list[dict]) -> str:
    """The DDNA lock v2 release identity: SHA-256 of the canonical archive list, in order."""
    listed = [{key: item[key] for key in ("name", "url", "sha256", "size_bytes")} for item in archives]
    return hashlib.sha256(_canonical(listed)).hexdigest()


def plan_volumes(entries: list[dict], payloads: list[tuple[Path, str]], fixed_bytes: int, limit: int) -> list[list[tuple[Path, str]]]:
    """Assign packs to volumes in identifier order, each volume's payload at most ``limit`` bytes."""
    by_member = dict((member, path) for path, member in payloads)
    ordered = sorted(entries, key=lambda entry: int(entry["ident_number"]))
    volumes: list[list[tuple[Path, str]]] = [[]]
    used = fixed_bytes
    for entry in ordered:
        member = "corpus/" + str(entry["archive_path"]).replace("\\", "/")
        path = by_member[member]
        size = path.stat().st_size + ENTRY_OVERHEAD_BYTES
        if fixed_bytes + size > limit:
            raise ValueError(f"{entry.get('document_id')}: one pack does not fit in a volume ({size} bytes)")
        if used + size > limit:
            volumes.append([])
            used = fixed_bytes
        volumes[-1].append((path, member))
        used += size
    return volumes


def build_class_volumes(
    *,
    version: str,
    slug: str,
    corpus_index: Path,
    acquisition_manifest: Path,
    output_dir: Path,
    limit: int = VOLUME_LIMIT_BYTES,
) -> list[dict]:
    if VERSION_RE.fullmatch(version) is None or SLUG_RE.fullmatch(slug) is None:
        raise ValueError("version or class slug is malformed")
    index, payloads = _validate_corpus(corpus_index)
    _load_acquisition_snapshot(acquisition_manifest, index)
    shared = [(corpus_index, "corpus/corpus.json"), (acquisition_manifest, "provenance/acquisition-manifest.json")]
    fixed = sum(path.stat().st_size + ENTRY_OVERHEAD_BYTES for path, _ in shared) + 64 * 1024
    plan = plan_volumes(index["entries"], payloads, fixed, limit)
    built = []
    for number, packs in enumerate(plan, start=1):
        name = f"standardsforge-ready-{version}-{slug}-{number}.zip"
        prefix = name.removesuffix(".zip") + "/"
        files = shared + packs
        manifest = {
            "schema_version": "standardsforge-corpus-volume.1",
            "product": "StandardsForge corpus volume",
            "version": version,
            "volume": prefix.rstrip("/"),
            "corpus_id": index.get("corpus_id"),
            "volume_number": number,
            "volume_count": len(plan),
            "pack_count": len(packs),
            "files": [{"path": member, "sha256": _sha256(path), "bytes": path.stat().st_size} for path, member in files],
        }
        output_dir.mkdir(parents=True, exist_ok=True)
        output = output_dir / name
        partial = output.with_suffix(".zip.partial")
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                for path, member in files:
                    _write_file(archive, path, prefix + member)
                _write_bytes(archive, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                             prefix + "bundle-manifest.json")
            if partial.stat().st_size > limit:
                raise ValueError(f"{name} is {partial.stat().st_size} bytes, over the {limit} byte limit")
            partial.replace(output)
        except Exception:
            partial.unlink(missing_ok=True)
            raise
        built.append({
            "name": name,
            "url": RELEASE_URL.format(version=version, name=name),
            "sha256": _sha256(output),
            "size_bytes": output.stat().st_size,
            "corpus_id": index.get("corpus_id"),
            "pack_count": len(packs),
        })
    return built


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", required=True)
    parser.add_argument(
        "--corpus",
        nargs=3,
        action="append",
        required=True,
        metavar=("CLASS_SLUG", "CORPUS_JSON", "ACQUISITION_MANIFEST"),
        help="One compiled class, e.g. mil-std path/corpus.json path/acquisition-manifest.json; repeat per class",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    archives: list[dict] = []
    for slug, corpus_json, acquisition in args.corpus:
        archives.extend(
            build_class_volumes(
                version=args.version,
                slug=slug,
                corpus_index=Path(corpus_json),
                acquisition_manifest=Path(acquisition),
                output_dir=args.output_dir,
            )
        )
    summary = {
        "release": {
            "version": args.version,
            "sha256": release_digest(archives),
            "archives": [{key: item[key] for key in ("name", "url", "sha256", "size_bytes")} for item in archives],
        },
        "volumes": archives,
    }
    (args.output_dir / "volumes.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"volumes": len(archives), "release_sha256": summary["release"]["sha256"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
