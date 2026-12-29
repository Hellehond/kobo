"""The part of the Kobo store API that e-readers use for their library."""
from __future__ import annotations

import hmac
import logging
import os
import base64
import uuid as uuidlib
from typing import Any, Dict, List, Optional

import requests
from flask import (Blueprint, abort, current_app, g, jsonify, make_response, redirect,
                   request, send_file)

from . import stats, store
from .resources import NATIVE_KOBO_RESOURCES
from .synctoken import SyncToken
from .util import now, parse_kobo_timestamp, to_kobo_timestamp

log = logging.getLogger(__name__)

bp = Blueprint("kobo", __name__, url_prefix="/kobo/<auth_token>")

SYNC_ITEM_LIMIT = 100
# Bump when the collection JSON changes, so every device gets its folder
# collections again.  2: items are typed "ProductRevisionTagItem".
TAG_FORMAT = "2"
READ_STATUSES = ("ReadyToRead", "Reading", "Finished")
ALL_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH"]


class Context:
    def __init__(self, cfg, db, library):
        self.cfg = cfg
        self.db = db
        self.library = library


def ctx() -> Context:
    return current_app.extensions["kobosync"]


def base_url() -> str:
    return ctx().cfg.public_url or request.url_root.rstrip("/")


def api_prefix() -> str:
    return f"{base_url()}/kobo/{ctx().cfg.auth_token}"


# --------------------------------------------------------------- auth / device

@bp.url_value_preprocessor
def _pull_auth_token(endpoint, values):
    g.auth_token = (values or {}).pop("auth_token", "")


# Requests that are logged anyway or too frequent to log one by one.
_QUIET = ("/v1/library/sync", "/state", "/image.jpg", "/download/")


def _short_path() -> str:
    """The request path without the token."""
    parts = request.path.split("/", 3)
    return "/" + parts[3] if len(parts) > 3 else request.path


@bp.before_request
def _check_auth_token():
    device = request.headers.get("X-Kobo-DeviceId", "?")
    if not hmac.compare_digest(g.get("auth_token", ""), ctx().cfg.auth_token):
        log.warning("Refused %s %s from device %s: wrong token", request.method, _short_path(), device)
        abort(401)
    if "/v1/library/tags" in request.path:
        log.info("Collection request from device %s: %s %s %s", device,
                 request.method, request.path.split("/v1/", 1)[-1], request.get_data(as_text=True)[:500])
    elif not any(part in request.path for part in _QUIET):
        log.info("Request from device %s: %s %s", device, request.method, _short_path())
    device_id = request.headers.get("X-Kobo-DeviceId")
    if device_id:
        try:
            ctx().db.touch_device(device_id, request.headers.get("User-Agent"),
                                  synced=request.path.endswith("/v1/library/sync"))
        except Exception:  # never let bookkeeping break a sync
            log.exception("Could not record device %s", device_id)


# --------------------------------------------------------- JSON serialisation

def book_entitlement(book: Dict[str, Any]) -> Dict[str, Any]:
    archived = bool(book["archived"])
    return {
        "Accessibility": "Full",
        "ActivePeriod": {"From": to_kobo_timestamp(now())},
        "Created": to_kobo_timestamp(book["created"]),
        "CrossRevisionId": book["uuid"],
        "Id": book["uuid"],
        "IsRemoved": archived,
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "LastModified": to_kobo_timestamp(book["modified"]),
        "OriginCategory": "Imported",
        "RevisionId": book["uuid"],
        "Status": "Active",
    }


def download_urls(book: Dict[str, Any]) -> List[Dict[str, Any]]:
    path, fmt = ctx().library.file_for_book(book)
    try:
        size = path.stat().st_size
    except OSError:
        size = book["size"]
    kobo_format = "KEPUB" if fmt == "KEPUB" else "EPUB3"
    return [{
        "Format": kobo_format,
        "Size": size,
        "Url": f"{api_prefix()}/download/{book['id']}/{kobo_format}",
        "Platform": "Generic",
        "DrmType": "None",
    }]


def book_metadata(book: Dict[str, Any]) -> Dict[str, Any]:
    authors = book["authors"] or ["Onbekend"]
    pubdate = book["pubdate"] if book["pubdate"] else book["created"]
    metadata = {
        "Categories": ["00000000-0000-0000-0000-000000000001"],
        "CoverImageId": book["uuid"],
        "CrossRevisionId": book["uuid"],
        "CurrentDisplayPrice": {"CurrencyCode": "EUR", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": book["description"] or "",
        "DownloadUrls": download_urls(book),
        "EntitlementId": book["uuid"],
        "ExternalIds": [],
        "Genre": "00000000-0000-0000-0000-000000000001",
        "IsEligibleForKoboLove": False,
        "IsInternetArchive": False,
        "IsPreOrder": False,
        "IsSocialEnabled": True,
        "Language": book["language"] or "en",
        "PhoneticPronunciations": {},
        "PublicationDate": to_kobo_timestamp(pubdate),
        "Publisher": {"Imprint": "", "Name": book["publisher"] or ""},
        "RevisionId": book["uuid"],
        "Title": book["title"],
        "WorkId": book["uuid"],
        "ContributorRoles": [{"Name": name} for name in authors],
        "Contributors": list(authors),
    }
    if book["isbn"]:
        metadata["Isbn"] = book["isbn"]
    if book["series"]:
        index = book["series_index"]
        metadata["Series"] = {
            "Name": book["series"],
            "Number": int(index) if index is not None and float(index).is_integer() else index,
            "NumberFloat": index,
            # Stable id derived from the series name, so all volumes share it.
            "Id": str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, "kobosync:series:" + book["series"])),
        }
    return metadata


def reading_state_response(book: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    status_info = {
        "LastModified": to_kobo_timestamp(state["status_last_modified"]),
        "Status": state["status"] if state["status"] in READ_STATUSES else "ReadyToRead",
        "TimesStartedReading": state["times_started_reading"] or 0,
    }
    if state["last_time_started_reading"]:
        status_info["LastTimeStartedReading"] = to_kobo_timestamp(state["last_time_started_reading"])

    statistics = {"LastModified": to_kobo_timestamp(state["statistics_last_modified"])}
    if state["spent_reading_minutes"] is not None:
        statistics["SpentReadingMinutes"] = state["spent_reading_minutes"]
    if state["remaining_time_minutes"] is not None:
        statistics["RemainingTimeMinutes"] = state["remaining_time_minutes"]

    bookmark = {"LastModified": to_kobo_timestamp(state["bookmark_last_modified"])}
    if state["progress_percent"] is not None:
        bookmark["ProgressPercent"] = state["progress_percent"]
    if state["content_source_progress_percent"] is not None:
        bookmark["ContentSourceProgressPercent"] = state["content_source_progress_percent"]
    if state["location_value"]:
        bookmark["Location"] = {
            "Value": state["location_value"],
            "Type": state["location_type"],
            "Source": state["location_source"],
        }
    elif book.get("start_value") and not state["times_started_reading"]:
        # Never opened: start at the story rather than at the cover.
        bookmark["Location"] = {
            "Value": book["start_value"],
            "Type": "KoboSpan",
            "Source": book["start_source"],
        }

    return {
        "EntitlementId": book["uuid"],
        "Created": to_kobo_timestamp(state["created"]),
        "LastModified": to_kobo_timestamp(state["last_modified"]),
        "PriorityTimestamp": to_kobo_timestamp(state["priority_timestamp"]),
        "StatusInfo": status_info,
        "Statistics": statistics,
        "CurrentBookmark": bookmark,
    }


def tag_items(tag: Dict[str, Any]) -> List[str]:
    """The books in a collection: the folder's, then those added on a device."""
    items = list(tag["items"])
    return items + [i for i in tag.get("extra_items") or [] if i not in items]


def tag_response(tag: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "Created": to_kobo_timestamp(tag["created"]),
        "Id": tag["uuid"],
        "Items": [{"RevisionId": uuid, "Type": "ProductRevisionTagItem"} for uuid in tag_items(tag)],
        "LastModified": to_kobo_timestamp(tag["modified"]),
        "Name": tag["name"],
        "Type": "UserTag",
    }


def collection_results(token: SyncToken, new_token: SyncToken) -> List[Dict[str, Any]]:
    results = []
    for tag in ctx().db.changed_tags(token.tags_last_modified):
        new_token.tags_last_modified = max(new_token.tags_last_modified, tag["modified"])
        device_knows_it = tag["created"] <= token.tags_last_modified
        if tag["deleted"]:
            if not device_knows_it:
                continue
            kind = "DeletedTag"
            body = {"Id": tag["uuid"], "LastModified": to_kobo_timestamp(tag["modified"])}
        else:
            kind = "ChangedTag" if device_knows_it else "NewTag"
            body = tag_response(tag)
        results.append({kind: {"Tag": body}})
        log.info("Collection '%s' sent as %s with %d book(s)", tag["name"], kind, len(tag_items(tag)))
    return results


# ------------------------------------------------------------------- sync

@bp.route("/v1/library/sync")
def library_sync():
    c = ctx()
    c.library.scan_if_due()
    c.library.reconcile_collections()  # a device may have removed a book
    token = SyncToken.from_headers(request.headers)
    new_token = token.copy()
    results: List[Dict[str, Any]] = []
    entitled_ids: List[int] = []
    states_from_entitlements = token.reading_state_last_modified

    books = c.db.changed_books(token.books_last_modified, token.books_last_id, SYNC_ITEM_LIMIT + 1)
    more = len(books) > SYNC_ITEM_LIMIT
    for book in books[:SYNC_ITEM_LIMIT]:
        new_token.books_last_modified = book["modified"]
        new_token.books_last_id = book["id"]
        new_token.books_last_created = max(new_token.books_last_created, book["created"])
        is_new = book["created"] > token.books_last_created
        if is_new and book["archived"]:
            continue  # the device never had it; nothing to remove
        entitlement = {
            "BookEntitlement": book_entitlement(book),
            "BookMetadata": book_metadata(book),
        }
        state = c.db.get_or_create_state(book["id"])
        if state["last_modified"] > token.reading_state_last_modified:
            entitlement["ReadingState"] = reading_state_response(book, state)
            states_from_entitlements = max(states_from_entitlements, state["last_modified"])
        entitled_ids.append(book["id"])
        results.append({"NewEntitlement" if is_new else "ChangedEntitlement": entitlement})

    states = c.db.changed_states(token.reading_state_last_modified, entitled_ids, SYNC_ITEM_LIMIT + 1)
    states_truncated = len(states) > SYNC_ITEM_LIMIT
    more = more or states_truncated
    states_high_water = token.reading_state_last_modified
    for state in states[:SYNC_ITEM_LIMIT]:
        states_high_water = max(states_high_water, state["last_modified"])
        book = c.db.book_by_id(state["book_id"])
        if book is None or book["archived"]:
            continue
        results.append({"ChangedReadingState": {"ReadingState": reading_state_response(book, state)}})
    # When this page of states is incomplete, do not skip past states that
    # fall between its last entry and the ones delivered inside entitlements.
    new_token.reading_state_last_modified = (
        states_high_water if states_truncated else max(states_high_water, states_from_entitlements))
    new_token.archive_last_modified = new_token.books_last_modified

    headers: Dict[str, str] = {}
    if more:
        headers["x-kobo-sync"] = "continue"
    else:
        # Collections only once all their books have been delivered.
        results.extend(collection_results(token, new_token))
    # The Android app identifies itself: it reads only our own books, and has
    # no Kobo account to ask the store with.
    from_app = bool(request.headers.get("X-Kobosync-Client"))
    if not more and c.cfg.proxy_store and not from_app:
        # Our own page is complete, so merge in whatever the real store has.
        try:
            upstream = store.forward(c.cfg.auth_token, c.cfg.store_timeout, sync_token=token)
            upstream.raise_for_status()
            store_items = upstream.json()
            if isinstance(store_items, list):
                results.extend(store_items)
            new_token.raw_kobo_store_token = upstream.headers.get("x-kobo-synctoken", token.raw_kobo_store_token)
            for name in ("x-kobo-sync", "x-kobo-sync-mode", "x-kobo-recent-reads"):
                if name in upstream.headers:
                    headers[name] = upstream.headers[name]
        except (requests.RequestException, ValueError) as exc:
            log.warning("Kobo store sync failed, returning local results only: %s", exc)

    new_token.to_headers(headers)
    log.info("Sync for device %s: %d item(s)%s", request.headers.get("X-Kobo-DeviceId", "?"),
             len(results), " (more to come)" if more else "")
    return make_response(jsonify(results), 200, headers)


# ------------------------------------------------------- per-book endpoints

@bp.route("/v1/library/<book_uuid>/metadata")
def library_metadata(book_uuid):
    book = ctx().db.book_by_uuid(book_uuid)
    if book is None:
        return store.redirect_or_proxy(ctx().cfg)
    return jsonify([book_metadata(book)])


def reported_read_at(incoming: Dict[str, Any], ts: float) -> float:
    """When the reported position or status changed on the device, at most ``ts``."""
    sections = [incoming.get("CurrentBookmark") or {}, incoming.get("StatusInfo") or {}]
    times = [parse_kobo_timestamp(s.get("LastModified")) for s in sections]
    known = [t for t in times if t is not None]
    read_at = max(known) if known else parse_kobo_timestamp(incoming.get("LastModified"))
    return ts if read_at is None else min(read_at, ts)


def is_outdated(state: Dict[str, Any], read_at: float, device: Optional[str]) -> bool:
    """Whether another device reported something read later than ``read_at``.

    Reports of one device are taken in the order they arrive, so that a clock
    that was set back does not shut it out.
    """
    if state["read_at"] is None or (device and device == state["read_device"]):
        return False
    return read_at < state["read_at"]


@bp.route("/v1/library/<book_uuid>/state", methods=["GET", "PUT"])
def library_state(book_uuid):
    c = ctx()
    book = c.db.book_by_uuid(book_uuid)
    if book is None:
        return store.redirect_or_proxy(c.cfg)
    if request.method == "GET":
        return jsonify([reading_state_response(book, c.db.get_or_create_state(book["id"]))])

    payload = request.get_json(force=True, silent=True) or {}
    reading_states = payload.get("ReadingStates") or []
    if not reading_states:
        abort(400, "ReadingStates missing")
    incoming = reading_states[0]
    ts = now()
    fields: Dict[str, Any] = {"last_modified": ts, "priority_timestamp": ts}
    result: Dict[str, Any] = {"EntitlementId": book["uuid"]}

    bookmark = incoming.get("CurrentBookmark")
    status_info = incoming.get("StatusInfo")
    device = request.headers.get("X-Kobo-DeviceId")
    previous = c.db.get_or_create_state(book["id"])
    read_at = reported_read_at(incoming, ts)
    # An outdated position and status are dropped but acknowledged, or the
    # device would keep sending them.  Because last_modified does change, the
    # newer position goes out again with the next sync.
    outdated = bool(bookmark or status_info) and is_outdated(previous, read_at, device)
    if (bookmark or status_info) and not outdated:
        fields.update(read_at=read_at, read_device=device)

    if bookmark and not outdated:
        location = bookmark.get("Location") or {}
        fields.update(
            progress_percent=bookmark.get("ProgressPercent"),
            content_source_progress_percent=bookmark.get("ContentSourceProgressPercent"),
            location_value=location.get("Value"),
            location_type=location.get("Type"),
            location_source=location.get("Source"),
            bookmark_last_modified=ts,
        )
    if bookmark:
        result["CurrentBookmarkResult"] = {"Result": "Success"}

    statistics = incoming.get("Statistics")
    if statistics:
        fields.update(
            spent_reading_minutes=statistics.get("SpentReadingMinutes"),
            remaining_time_minutes=statistics.get("RemainingTimeMinutes"),
            statistics_last_modified=ts,
        )
        result["StatisticsResult"] = {"Result": "Success"}

    if status_info and not outdated:
        status = status_info.get("Status")
        if status in READ_STATUSES:
            fields["status"] = status
        fields["times_started_reading"] = int(status_info.get("TimesStartedReading") or 0)
        started = parse_kobo_timestamp(status_info.get("LastTimeStartedReading"))
        if started:
            fields["last_time_started_reading"] = started
        fields["status_last_modified"] = ts
    if status_info:
        result["StatusInfoResult"] = {"Result": "Success"}

    last = c.db.last_event(book["id"])
    spent = fields.get("spent_reading_minutes") if statistics else None
    added = stats.minutes_added(previous["spent_reading_minutes"], spent,
                                ts - last["ts"] if last else None) if statistics else 0
    c.db.update_state(book["id"], **fields)
    c.db.add_reading_event(book["id"], device, ts,
                           fields.get("status") or previous["status"],
                           fields.get("progress_percent", previous["progress_percent"]), spent, added)
    if outdated:
        log.info("Position of '%s' from device %s ignored: read at %s, but device %s read on at %s", book["title"],
                 device or "?", to_kobo_timestamp(read_at), previous["read_device"] or "?",
                 to_kobo_timestamp(previous["read_at"]))
        return jsonify({"RequestResult": "Success", "UpdateResults": [result]})
    log.info("Reading state for '%s' from device %s: %s %s%% at %s#%s (%s)", book["title"],
             device or "?", fields.get("status", ""),
             fields.get("progress_percent", ""), fields.get("location_source"),
             fields.get("location_value"), fields.get("location_type"))
    return jsonify({"RequestResult": "Success", "UpdateResults": [result]})


@bp.route("/v1/library/<book_uuid>", methods=["DELETE"])
def library_delete(book_uuid):
    c = ctx()
    book = c.db.book_by_uuid(book_uuid)
    if book is None:
        return store.redirect_or_proxy(c.cfg)
    c.db.archive_book(book["id"], "device")
    log.info("'%s' removed from the library by device %s", book["title"],
             request.headers.get("X-Kobo-DeviceId", "?"))
    return "", 204


# -------------------------------------------------------------- collections
#
# Folder collections are managed through the library folders.  A device may
# add books to one ("extra_items"); those stay.  When a device renames or
# deletes one, or takes out a book that is in the folder, the request is
# acknowledged and the collection is re-sent on the next sync, so all devices
# stay in line with the folders.
#
# Collections made on a device ("source" = device) are kept here, with any
# book in them: our own, or one from the Kobo store.  That is the only way to
# get our own books into them, because the store does not know those books.
# Requests about collections we do not know, made before kobosync or by the
# store itself, go to the Kobo store.

def _tag_for_change(tag_id: str):
    """(tag, None) for a collection we keep, (None, response) for the store's."""
    tag = ctx().db.tag_by_uuid(tag_id)
    if tag is None:
        return None, store.redirect_or_proxy(ctx().cfg)
    return tag, None


def _folder_tag_restored(tag: Dict[str, Any]) -> None:
    if not tag["deleted"]:
        # Put the folder's version back on the next sync.
        ctx().db.update_tag(tag["id"])
        log.info("Device %s tried to change folder collection '%s'; it will be restored on the next sync",
                 request.headers.get("X-Kobo-DeviceId", "?"), tag["name"])


def _add_to_folder_tag(tag: Dict[str, Any], items: List[str]) -> None:
    """Books added on a device to a folder collection stay, next to the folder's."""
    extra = tag["extra_items"] + [i for i in items if i not in tag["items"] and i not in tag["extra_items"]]
    if extra != tag["extra_items"]:
        ctx().db.update_tag(tag["id"], extra_items=extra)
        log.info("%d book(s) added on device %s to folder collection '%s'", len(extra) - len(tag["extra_items"]),
                 request.headers.get("X-Kobo-DeviceId", "?"), tag["name"])


def _payload_items() -> List[str]:
    """The book ids in the body of a collection request, in order and without repeats."""
    payload = request.get_json(force=True, silent=True) or {}
    found: List[str] = []
    for item in payload.get("Items") or []:
        revision = item.get("RevisionId") if isinstance(item, dict) else None
        if isinstance(revision, str) and revision and revision not in found:
            found.append(revision)
    return found


@bp.route("/v1/library/tags", methods=["POST"])
def tag_create():
    c = ctx()
    payload = request.get_json(force=True, silent=True) or {}
    name = str(payload.get("Name") or "").strip()
    if not name:
        abort(400, "Name missing")
    items = _payload_items()
    device = request.headers.get("X-Kobo-DeviceId", "?")
    tag = c.db.tag_by_name(name)
    if tag is None:
        tag_id = str(uuidlib.uuid4())
        c.db.insert_tag(tag_id, name, items, source="device")
        log.info("Collection '%s' made on device %s (%d book(s))", name, device, len(items))
    elif tag["deleted"]:
        tag_id = tag["uuid"]
        c.db.update_tag(tag["id"], items=items, deleted=0, created=now(), source="device")
        log.info("Collection '%s' made again on device %s (%d book(s))", name, device, len(items))
    elif tag["source"] == "folder":
        tag_id = tag["uuid"]
        log.info("Device %s made collection '%s', which a folder already provides", device, name)
        _add_to_folder_tag(tag, items)
    else:
        tag_id = tag["uuid"]
        merged = tag["items"] + [i for i in items if i not in tag["items"]]
        if merged != tag["items"]:
            c.db.update_tag(tag["id"], items=merged)
    return make_response(jsonify(tag_id), 201)


@bp.route("/v1/library/tags/<tag_id>", methods=["DELETE", "PUT"])
def tag_change(tag_id):
    tag, fallback = _tag_for_change(tag_id)
    if fallback is not None:
        return fallback
    if tag["source"] == "folder":
        _folder_tag_restored(tag)
        return "", 200
    if tag["deleted"]:
        return "", 200
    if request.method == "DELETE":
        ctx().db.update_tag(tag["id"], items=[], deleted=1)
        log.info("Collection '%s' deleted on device %s", tag["name"], request.headers.get("X-Kobo-DeviceId", "?"))
    else:
        payload = request.get_json(force=True, silent=True) or {}
        name = str(payload.get("Name") or "").strip()
        other = ctx().db.tag_by_name(name) if name else None
        if name and name != tag["name"] and (other is None or other["id"] == tag["id"]):
            ctx().db.update_tag(tag["id"], name=name)
        elif name and name != tag["name"]:
            log.info("Collection '%s' not renamed to '%s': that name is taken", tag["name"], name)
    return "", 200


@bp.route("/v1/library/tags/<tag_id>/items", methods=["POST"])
@bp.route("/v1/library/tags/<tag_id>/Items", methods=["POST"])
def tag_items_add(tag_id):
    tag, fallback = _tag_for_change(tag_id)
    if fallback is not None:
        return fallback
    if tag["source"] == "folder":
        if not tag["deleted"]:
            _add_to_folder_tag(tag, _payload_items())
    elif not tag["deleted"]:
        merged = tag["items"] + [i for i in _payload_items() if i not in tag["items"]]
        if merged != tag["items"]:
            ctx().db.update_tag(tag["id"], items=merged)
    return "", 201


@bp.route("/v1/library/tags/<tag_id>/items/delete", methods=["POST"])
@bp.route("/v1/library/tags/<tag_id>/Items/delete", methods=["POST"])
def tag_items_delete(tag_id):
    tag, fallback = _tag_for_change(tag_id)
    if fallback is not None:
        return fallback
    if tag["source"] == "folder":
        if tag["deleted"]:
            return "", 201
        removed = set(_payload_items())
        extra = [i for i in tag["extra_items"] if i not in removed]
        if extra != tag["extra_items"]:
            ctx().db.update_tag(tag["id"], extra_items=extra)
        if removed & set(tag["items"]):
            _folder_tag_restored(ctx().db.tag_by_uuid(tag["uuid"]))  # books of the folder go back in
        return "", 201
    if not tag["deleted"]:
        removed = set(_payload_items())
        kept = [i for i in tag["items"] if i not in removed]
        if kept != tag["items"]:
            ctx().db.update_tag(tag["id"], items=kept)
    return "", 200


@bp.route("/download/<int:book_id>/<fmt>")
def download(book_id, fmt):
    c = ctx()
    book = c.db.book_by_id(book_id)
    if book is None:
        abort(404)
    path, actual = c.library.file_for_book(book)
    if not path.exists():
        abort(404)
    name = f"{book['title']}.kepub.epub" if actual == "KEPUB" else f"{book['title']}.epub"
    name = "".join(ch for ch in name if ch not in '\\/:*?"<>|')
    return send_file(path, mimetype="application/epub+zip", as_attachment=True, download_name=name,
                     conditional=True)


@bp.route("/<book_uuid>/<int:width>/<int:height>/<quality>/<is_greyscale>/image.jpg")
@bp.route("/<book_uuid>/<int:width>/<int:height>/<is_greyscale>/image.jpg")
def cover_image(book_uuid, width, height, is_greyscale, quality=None):
    c = ctx()
    book = c.db.book_by_uuid(book_uuid)
    if book is None or not book["cover"] or not (c.cfg.covers_dir / book["cover"]).exists():
        if c.cfg.proxy_store and book is None:
            return redirect(f"{store.IMAGE_HOST_URL}/{book_uuid}/{width}/{height}/false/image.jpg", code=307)
        abort(404)
    return send_file(c.cfg.covers_dir / book["cover"], conditional=True)


# ---------------------------------------------------- bootstrap / auth stubs

@bp.route("/v1/initialization")
def initialization():
    c = ctx()
    resources: Optional[Dict[str, Any]] = None
    if c.cfg.proxy_store:
        try:
            upstream = store.forward(c.cfg.auth_token, c.cfg.store_timeout)
            upstream.raise_for_status()
            resources = upstream.json().get("Resources")
        except (requests.RequestException, ValueError, AttributeError) as exc:
            log.warning("Could not fetch initialization data from Kobo, using built-in copy: %s", exc)
    if not resources:
        resources = dict(NATIVE_KOBO_RESOURCES)
    prefix = api_prefix()
    # Route collection requests through us, so changes to folder collections
    # are seen here; requests about Kobo's own collections are passed on.
    for key in ("tags", "tag_items", "delete_tag", "delete_tag_items", "rename_tag"):
        value = resources.get(key)
        if isinstance(value, str) and value.startswith(store.STORE_API_URL):
            resources[key] = prefix + value[len(store.STORE_API_URL):]
    resources["image_host"] = base_url()
    resources["image_url_quality_template"] = (
        prefix + "/{ImageId}/{Width}/{Height}/{Quality}/isGreyscale/image.jpg")
    resources["image_url_template"] = prefix + "/{ImageId}/{Width}/{Height}/false/image.jpg"
    response = make_response(jsonify({"Resources": resources}))
    response.headers["x-kobo-apitoken"] = "e30="
    return response


@bp.route("/v1/auth/device", methods=["POST"])
@bp.route("/v1/auth/refresh", methods=["POST"])
def auth():
    c = ctx()
    if c.cfg.proxy_store:
        try:
            return store.proxy_response(c.cfg.auth_token, c.cfg.store_timeout)
        except requests.RequestException as exc:
            log.warning("Kobo auth endpoint unreachable, answering locally: %s", exc)
    content = request.get_json(silent=True) or {}
    return jsonify({
        "AccessToken": base64.b64encode(os.urandom(24)).decode("ascii"),
        "RefreshToken": base64.b64encode(os.urandom(24)).decode("ascii"),
        "TokenType": "Bearer",
        "TrackingId": str(uuidlib.uuid4()),
        "UserKey": content.get("UserKey", ""),
    })


@bp.route("/v1/analytics/gettests", methods=["GET", "POST"])
def get_tests():
    c = ctx()
    if c.cfg.proxy_store:
        return store.redirect_or_proxy(c.cfg)
    return jsonify({"Result": "Success", "TestKey": request.headers.get("X-Kobo-userkey", ""), "Tests": {}})


@bp.route("/v1/user/loyalty/benefits")
def loyalty_benefits():
    c = ctx()
    if c.cfg.proxy_store:
        return store.redirect_or_proxy(c.cfg)
    return jsonify({"Benefits": {}})


# ------------------------------------------------------------- everything else

@bp.route("/", defaults={"path": ""}, methods=ALL_METHODS)
@bp.route("/<path:path>", methods=ALL_METHODS)
def catch_all(path):
    return store.redirect_or_proxy(ctx().cfg)
