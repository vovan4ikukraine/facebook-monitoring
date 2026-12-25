from __future__ import annotations

import logging
import shutil
from io import BytesIO
from pathlib import Path

log = logging.getLogger("fbscan")

KEEP_STATUSES = {"ai_passed", "sent"}


def shrink_jpeg(data: bytes, edge: int) -> bytes:
    from PIL import Image

    image = Image.open(BytesIO(data))
    image = image.convert("RGB")
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    out = BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


def save_listing_photos(directory: Path, item_id: str, blobs: list[bytes]) -> list[Path]:
    folder = directory / item_id
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for index, blob in enumerate(blobs, start=1):
        path = folder / f"{index}.jpg"
        path.write_bytes(blob)
        paths.append(path)
    return paths


def load_listing_photos(directory: Path, item_id: str) -> list[bytes]:
    folder = directory / item_id
    if not folder.is_dir():
        return []
    return [path.read_bytes() for path in sorted(folder.glob("*.jpg"))]


def cleanup_photos(
    directory: Path,
    status_of,
    retention_days: int,
    now_ts: float,
) -> None:
    if not directory.is_dir():
        return
    max_age = retention_days * 86400
    for folder in directory.iterdir():
        if not folder.is_dir():
            continue
        status = status_of(folder.name)
        if status not in KEEP_STATUSES:
            shutil.rmtree(folder, ignore_errors=True)
            continue
        if status != "sent":
            continue
        mtimes = [path.stat().st_mtime for path in folder.glob("*") if path.is_file()]
        if not mtimes:
            shutil.rmtree(folder, ignore_errors=True)
            continue
        if now_ts - max(mtimes) > max_age:
            shutil.rmtree(folder, ignore_errors=True)
            log.info("deleted photos for %s after %s days", folder.name, retention_days)
