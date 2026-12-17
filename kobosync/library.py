"""Keeps the SQLite catalogue in step with the files in the library folder."""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import threading
import time
import uuid as uuidlib
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .config import Config
from .db import Database
from . import epubfix
from .epubmeta import read_metadata
from .util import parse_loose_date

log = logging.getLogger(__name__)

# Bump when the way books are processed changes, so existing books are
# processed again on the next scan.
PROCESSING_VERSION = 3
COLLECTION_SEPARATOR = " / "


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def detect_format(path: Path) -> Optional[str]:
    name = path.name.lower()
    if name.startswith("."):
        return None
    if name.endswith(".kepub.epub") or name.endswith(".kepub"):
        return "KEPUB"
    if name.endswith(".epub"):
        return "EPUB"
    return None


class Library:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self._lock = threading.Lock()
        self._last_scan = 0.0

    @property
    def proc_key(self) -> str:
        c = self.cfg
        flags = [
            f"v{PROCESSING_VERSION}",
            f"split={int(c.split_authors)}",
            f"css={int(c.fix_styles)}",
            f"front={int(c.move_front_matter)}",
            f"hyph={int(c.hyphenate)}",
            f"start={int(c.open_at_text)}",
            f"kepub={int(bool(c.kepubify))}",
        ]
        return ";".join(flags)

    # ----------------------------------------------------------------- scanning

    def scan_if_due(self) -> None:
        if time.monotonic() - self._last_scan >= self.cfg.scan_interval:
            self.scan()

    def scan(self) -> Dict[str, int]:
        """Import new files, refresh changed ones and archive the ones that disappeared."""
        if not self._lock.acquire(blocking=False):
            # Another thread is scanning; it will pick everything up.
            return {"added": 0, "updated": 0, "restored": 0, "missing": 0}
        try:
            return self._scan()
        finally:
            self._last_scan = time.monotonic()
            self._lock.release()

    def _scan(self) -> Dict[str, int]:
        stats = {"added": 0, "updated": 0, "moved": 0, "restored": 0, "missing": 0}
        root = self.cfg.library_dir
        on_disk: Dict[str, Tuple[Path, str, os.stat_result]] = {}
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            fmt = detect_format(path)
            if fmt is None:
                continue
            try:
                on_disk[path.relative_to(root).as_posix()] = (path, fmt, path.stat())
            except OSError:
                continue

        # Books whose file is no longer where we last saw it.  A new file with
        # the same content is the same book, moved or in a renamed folder.
        gone = [b for b in self.db.all_books() if b["path"] not in on_disk]
        claimed = set()

        for rel, (path, fmt, st) in on_disk.items():
            existing = self.db.book_by_path(rel)
            if existing is None:
                moved = self._find_moved(path, st.st_size, gone, claimed)
                if moved is not None:
                    claimed.add(moved["id"])
                    log.info("%s moved to %s; keeping its reading progress", moved["path"], rel)
                    self._import(path, rel, fmt, st.st_size, st.st_mtime, moved)
                    stats["moved"] += 1
                    if moved["archived"] and moved["archived_reason"] == "missing":
                        self.db.restore_book(moved["id"])
                    continue
                self._import(path, rel, fmt, st.st_size, st.st_mtime, None)
                stats["added"] += 1
                continue
            changed = (existing["size"] != st.st_size or abs(existing["mtime"] - st.st_mtime) > 1e-6
                       or existing.get("proc_key") != self.proc_key)
            if changed:
                self._import(path, rel, fmt, st.st_size, st.st_mtime, existing)
                stats["updated"] += 1
            if existing["archived"] and existing["archived_reason"] == "missing":
                self.db.restore_book(existing["id"])
                stats["restored"] += 1
                log.info("Restored %s (file is back)", rel)

        for book in gone:
            if book["id"] not in claimed and not book["archived"]:
                self.db.archive_book(book["id"], "missing")
                stats["missing"] += 1
                log.info("Archived %s (file removed from library)", book["path"])
        if any(stats.values()):
            log.info("Library scan: %s", ", ".join(f"{k}={v}" for k, v in stats.items()))
        self.reconcile_collections()
        return stats

    @staticmethod
    def _find_moved(path: Path, size: int, gone, claimed) -> Optional[Dict[str, Any]]:
        candidates = [b for b in gone if b["id"] not in claimed and b["size"] == size]
        if not candidates:
            return None
        digest = file_hash(path)
        for book in candidates:
            if book.get("content_hash") == digest:
                return book
        # Books imported before hashes were stored: accept a unique size match.
        legacy = [b for b in candidates if not b.get("content_hash")]
        return legacy[0] if len(legacy) == 1 and len(candidates) == 1 else None

    def _import(self, path: Path, rel: str, fmt: str, size: int, mtime: float,
                existing: Optional[Dict[str, Any]]) -> int:
        meta = read_metadata(path, split=self.cfg.split_authors)
        book_uuid = existing["uuid"] if existing else str(uuidlib.uuid4())
        cover_name = None
        if meta.cover:
            data, ext = meta.cover
            cover_name = f"{book_uuid}{ext}"
            (self.cfg.covers_dir / cover_name).write_bytes(data)

        # A cleaned-up copy, if the book needs one, then KEPUB conversion of
        # whichever version is served.
        processed = self.cfg.processed_dir / f"{book_uuid}.epub"
        report = epubfix.process(path, processed, fix_styles=self.cfg.fix_styles,
                                 move_front_matter=self.cfg.move_front_matter,
                                 hyphenate=self.cfg.hyphenate)
        source = processed if report.changed else path
        log.info("%s: %s", rel, report.summary())

        fields = dict(
            path=rel, format=fmt, size=size, mtime=mtime,
            title=meta.title, authors=meta.authors or ["Onbekend"],
            language=meta.language, publisher=meta.publisher, description=meta.description,
            pubdate=parse_loose_date(meta.pubdate), isbn=meta.isbn,
            series=meta.series, series_index=meta.series_index, cover=cover_name,
            processed_path=processed.name if report.changed else None,
            kepub_path=None, proc_key=self.proc_key, content_hash=file_hash(path),
        )
        if fmt == "EPUB" and self.cfg.kepubify:
            fields["kepub_path"] = self._convert_kepub(source, book_uuid)
        fields["start_source"], fields["start_value"] = self._text_start(fields, source, fmt)
        if existing:
            self.db.update_book(existing["id"], **fields)
            book_id = existing["id"]
            log.info("Updated %s (%s)", meta.title, rel)
        else:
            book_id = self.db.insert_book(uuid=book_uuid, **fields)
            log.info("Added %s by %s (%s)", meta.title, ", ".join(fields["authors"]), rel)
        if fields["start_source"]:
            log.info("%s opens at %s#%s", rel, fields["start_source"], fields["start_value"])
        changed_start = not existing or (existing.get("start_source"), existing.get("start_value")) != (
            fields["start_source"], fields["start_value"])
        if changed_start:
            state = self.db.get_or_create_state(book_id)
            if not state["location_value"]:
                # Unopened book: let the devices pick up the new starting point.
                ts = time.time()
                self.db.update_state(book_id, last_modified=ts, priority_timestamp=ts,
                                     bookmark_last_modified=ts)
        return book_id

    def _text_start(self, fields: Dict[str, Any], source: Path, fmt: str) -> Tuple[Optional[str], Optional[str]]:
        """Where an unopened book should open: the first KoboSpan of the page
        where the story starts.  Only KEPUBs have KoboSpans to point at."""
        if not self.cfg.open_at_text:
            return None, None
        if fields.get("kepub_path"):
            served = self.cfg.kepub_dir / fields["kepub_path"]
        elif fmt == "KEPUB":
            served = source
        else:
            return None, None
        doc = epubfix.find_text_start(served)
        span = epubfix.first_kobo_span(served, doc) if doc else None
        return (doc, span) if span else (None, None)

    def _convert_kepub(self, path: Path, book_uuid: str) -> Optional[str]:
        out = self.cfg.kepub_dir / f"{book_uuid}.kepub.epub"
        try:
            if out.exists():
                out.unlink()
            proc = subprocess.run(
                [self.cfg.kepubify, "-o", str(out), str(path)],
                capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("kepubify failed for %s: %s", path.name, exc)
            return None
        if proc.returncode != 0 or not out.exists():
            log.warning("kepubify failed for %s: %s", path.name, (proc.stderr or proc.stdout).strip())
            return None
        return out.name

    # ------------------------------------------------------------------- files

    def file_for_book(self, book: Dict[str, Any]) -> Tuple[Path, str]:
        """Return (path, kobo format) of the file to hand to the device."""
        if book.get("kepub_path"):
            kepub = self.cfg.kepub_dir / book["kepub_path"]
            if kepub.exists():
                return kepub, "KEPUB"
        if book.get("processed_path"):
            processed = self.cfg.processed_dir / book["processed_path"]
            if processed.exists():
                return processed, book["format"]
        return self.cfg.library_dir / book["path"], book["format"]

    # ------------------------------------------------------------- collections

    @staticmethod
    def collection_name(rel_path: str) -> Optional[str]:
        """"Thrillers/Noors/arr.epub" -> "Thrillers / Noors"; books in the root have none."""
        parts = rel_path.split("/")[:-1]
        return COLLECTION_SEPARATOR.join(parts) if parts else None

    def reconcile_collections(self) -> None:
        """Make the folder collections match the folders the (active) books are in.

        Collections made on a device are left alone, except that books which
        left the library are dropped from them, and that a folder with the same
        name takes the collection over."""
        desired: Dict[str, list] = {}
        if self.cfg.folder_collections:
            for book in self.db.all_books(include_archived=False):
                name = self.collection_name(book["path"])
                if name:
                    desired.setdefault(name, []).append(book["uuid"])
        for items in desired.values():
            items.sort()
        existing = {t["name"]: t for t in self.db.all_tags()}
        for name, items in desired.items():
            tag = existing.get(name)
            if tag is None:
                self.db.insert_tag(str(uuidlib.uuid4()), name, items)
                log.info("Collection '%s' created (%d book(s))", name, len(items))
            elif tag["deleted"]:
                # The folder is back: offer it to the devices as a new collection again.
                self.db.update_tag(tag["id"], items=items, extra_items=[], deleted=0, created=time.time(),
                                   source="folder")
            elif tag["source"] != "folder":
                # The books added on the device stay, next to the folder's.
                log.info("Collection '%s' made on a device is now managed by its folder", name)
                extra = [i for i in tag["items"] if i not in items]
                self.db.update_tag(tag["id"], items=items, extra_items=extra, source="folder")
            elif tag["items"] != items:
                self.db.update_tag(tag["id"], items=items)
        for name, tag in existing.items():
            if tag["source"] == "folder" and name not in desired and not tag["deleted"]:
                if tag["extra_items"]:
                    # Books were added to it on a device: keep it as a device collection.
                    self.db.update_tag(tag["id"], items=tag["extra_items"], extra_items=[], source="device")
                    log.info("Collection '%s' has no folder any more; kept for the books added on a device", name)
                else:
                    self.db.update_tag(tag["id"], items=[], deleted=1)
                    log.info("Collection '%s' removed (folder is empty or gone)", name)
        self._prune_device_collections()

    def _prune_device_collections(self) -> None:
        """Take books that left the library out of what devices added to collections."""
        gone = {b["uuid"] for b in self.db.all_books() if b["archived"]}
        if not gone:
            return
        for tag in self.db.all_tags():
            if tag["deleted"]:
                continue
            key = "items" if tag["source"] == "device" else "extra_items"
            kept = [uuid for uuid in tag[key] if uuid not in gone]
            if kept != tag[key]:
                self.db.update_tag(tag["id"], **{key: kept})
