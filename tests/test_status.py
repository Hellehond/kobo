"""Changing the reading status by hand (issue #21)."""
from datetime import datetime

import pytest

from kobosync import stats
from kobosync.app import create_app
from kobosync.config import Config

from test_improvements import STORY, build_epub, sync

TOKEN = "testtoken"


@pytest.fixture
def server(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    build_epub(library / "los.epub", [("ch1", STORY)])
    cfg = Config(library_dir=library, data_dir=tmp_path / "data", auth_token=TOKEN,
                 proxy_store=False, scan_interval=0, kepubify="none", timezone="Europe/Amsterdam")
    app = create_app(cfg)
    app.extensions["kobosync"].library.scan()
    book = app.extensions["kobosync"].db.book_by_path("los.epub")
    return app, app.test_client(), book


def post_status(client, book, status, **extra):
    return client.post(f"/kobo/{TOKEN}/boek/{book['id']}/status", data={"status": status, **extra})


def state_in(items, book):
    for item in items:
        for kind in ("NewEntitlement", "ChangedEntitlement"):
            if kind in item and "ReadingState" in item[kind]:
                return item[kind]["ReadingState"]
        if "ChangedReadingState" in item:
            return item["ChangedReadingState"]["ReadingState"]
    return None


def test_status_page_offers_the_choice(server):
    _, client, book = server
    page = client.get(f"/kobo/{TOKEN}/status").get_data(as_text=True)
    assert f'action="/kobo/{TOKEN}/boek/{book["id"]}/status"' in page
    assert '<option value="Finished" >Uitgelezen</option>' in page


def test_marking_a_book_finished_reaches_the_devices(server):
    app, client, book = server
    _, token = sync(client)
    resp = post_status(client, book, "Finished")
    assert resp.status_code == 303 and resp.headers["Location"].endswith(f"/status#boek-{book['id']}")

    items, token = sync(client, token)
    state = state_in(items, book)
    assert state["StatusInfo"]["Status"] == "Finished"
    assert state["StatusInfo"]["TimesStartedReading"] >= 1
    assert state["CurrentBookmark"]["ProgressPercent"] == 100
    assert sync(client, token)[0] == []


def test_a_finished_date_in_the_past_counts_in_that_year(server):
    app, client, book = server
    assert post_status(client, book, "Finished", datum="2021-03-15").status_code == 303
    s = stats.year_stats(app.extensions["kobosync"].db, 2021, 0, "Europe/Amsterdam")
    assert [b["title"] for b in s.finished] == ["Boek"]
    assert s.finished[0]["finished"].strftime("%Y-%m-%d") == "2021-03-15"
    assert s.months[2].finished == 1
    assert stats.year_stats(app.extensions["kobosync"].db, datetime.now().year, 0, "Europe/Amsterdam").finished == []


def test_a_finished_date_in_the_future_is_clamped_to_now(server):
    app, client, book = server
    post_status(client, book, "Finished", datum="2999-01-01")
    s = stats.year_stats(app.extensions["kobosync"].db, None, 0, "Europe/Amsterdam")
    assert len(s.finished) == 1


def test_unread_forgets_the_position(server):
    app, client, book = server
    items, token = sync(client)
    uuid = book["uuid"]
    client.put(f"/kobo/{TOKEN}/v1/library/{uuid}/state", json={"ReadingStates": [{
        "StatusInfo": {"Status": "Reading", "TimesStartedReading": 1},
        "CurrentBookmark": {"ProgressPercent": 40, "Location": {"Value": "kobo.3.1", "Type": "KoboSpan", "Source": "ch1.xhtml"}},
    }]})
    items, token = sync(client, token)
    assert state_in(items, book)["CurrentBookmark"]["ProgressPercent"] == 40

    post_status(client, book, "ReadyToRead")
    items, token = sync(client, token)
    state = state_in(items, book)
    assert state["StatusInfo"]["Status"] == "ReadyToRead"
    assert state["StatusInfo"]["TimesStartedReading"] == 0
    assert "ProgressPercent" not in state["CurrentBookmark"] and "Location" not in state["CurrentBookmark"]


def test_reading_status_is_kept_apart_from_the_position(server):
    app, client, book = server
    post_status(client, book, "Reading")
    state = app.extensions["kobosync"].db.get_or_create_state(book["id"])
    assert state["status"] == "Reading" and state["times_started_reading"] == 1
    assert state["progress_percent"] is None


def test_bad_requests_are_refused(server):
    app, client, book = server
    assert post_status(client, book, "Gelezen").status_code == 400
    assert post_status(client, book, "Finished", datum="gisteren").status_code == 400
    assert client.post(f"/kobo/{TOKEN}/boek/999/status", data={"status": "Finished"}).status_code == 400
    assert client.post("/kobo/verkeerd/boek/1/status", data={"status": "Finished"}).status_code == 401
    app.extensions["kobosync"].db.archive_book(book["id"], "file")
    assert post_status(client, book, "Finished").status_code == 400
