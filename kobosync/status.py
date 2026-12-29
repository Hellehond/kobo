"""Changing the reading status of a book by hand, from the web pages."""
from __future__ import annotations

from typing import Any, Dict, Optional

from .db import Database
from .util import now

STATUSES = ("ReadyToRead", "Reading", "Finished")


def set_status(db: Database, book: Dict[str, Any], status: str, when: Optional[float] = None) -> None:
    """Give a book another status; the devices pick it up with their next sync.

    ``when`` is the moment the book was really finished, for the statistics.
    Unread forgets the position, as "mark as unread" does on a Kobo.
    """
    if status not in STATUSES:
        raise ValueError(f"Unknown status {status!r}")
    ts = now()
    state = db.get_or_create_state(book["id"])
    fields: Dict[str, Any] = {
        "status": status, "status_last_modified": ts, "last_modified": ts, "priority_timestamp": ts,
    }
    if status == "ReadyToRead":
        fields.update(
            times_started_reading=0, last_time_started_reading=None,
            progress_percent=None, content_source_progress_percent=None,
            location_value=None, location_type=None, location_source=None,
            bookmark_last_modified=ts, read_at=ts, read_device=None)
    else:
        fields["times_started_reading"] = max(state["times_started_reading"] or 0, 1)
        if not state["last_time_started_reading"]:
            fields["last_time_started_reading"] = ts
        if status == "Finished":
            fields.update(progress_percent=100, content_source_progress_percent=100, bookmark_last_modified=ts,
                          read_at=ts, read_device=None)
    db.update_state(book["id"], **fields)
    db.add_reading_event(book["id"], "web", min(when, ts) if when else ts, status,
                         fields.get("progress_percent", state["progress_percent"]),
                         state["spent_reading_minutes"], 0)
