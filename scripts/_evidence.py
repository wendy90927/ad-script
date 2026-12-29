"""Reusable local evidence. Cache hits never certify that a human or model watched it."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from _common import sha256


def cache_key(media: Path, tool: str, options: dict) -> dict:
    source = media.stat()
    exe = Path(tool).stat()
    return dict(version=1, media=str(media), size=source.st_size, modified=source.st_mtime_ns,
                file_id=source.st_ino, ffmpeg=tool, tool_modified=exe.st_mtime_ns, options=options)


def manifest(output: Path) -> Path:
    return output.with_name(output.name + ".adcache.json")


def reuse(output: Path, key: dict) -> dict | None:
    try:
        record = json.loads(manifest(output).read_text(encoding="utf-8"))
        if record["key"] != key or not record["files"]:
            return None
        for name, digest in record["files"].items():
            if Path(name).name != name:
                return None
            path = output.with_name(name)
            if not path.is_file() or path.is_symlink() or sha256(path) != digest:
                return None
        if output.name in record["files"] and isinstance(record["details"], dict):
            return record
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        pass
    return None


def remember(output: Path, key: dict, files: list[Path], details: dict) -> dict:
    record = dict(key=key, files={p.name: sha256(p) for p in files}, details=details)
    dest = manifest(output)
    with NamedTemporaryFile("w", encoding="utf-8", dir=dest.parent, delete=False) as stream:
        temp = Path(stream.name)
        json.dump(record, stream, ensure_ascii=False, indent=2)
    try:
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)
    return record
