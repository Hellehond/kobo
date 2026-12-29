"""A device that was offline must not overwrite a position read later elsewhere."""
import pytest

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
                 proxy_store=False, scan_interval=0, kepubify="none")
    app = create_app(cfg)
    app.extensions["kobosync"].library.scan()
    return app, app.test_client(), app.extensions["kobosync"].db.book_by_path("los.epub")


def report(client, book, device, when, percent, status="Reading", **extra):
    resp = client.put(f"/kobo/{TOKEN}/v1/library/{book['uuid']}/state", json={"ReadingStates": [{
        "EntitlementId": book["uuid"], "LastModified": when,
        "StatusInfo": {"LastModified": when, "Status": status, "TimesStartedReading": 1},
        "CurrentBookmark": {"LastModified": when, "ProgressPercent": percent, "Location": {
            "Value": f"kobo.{percent}.1", "Type": "KoboSpan", "Source": "ch1.xhtml"}},
        **extra}]}, headers={"X-Kobo-DeviceId": device})
    assert resp.status_code == 200
    return resp.get_json()


def stored(app, book):
    state = app.extensions["kobosync"].db.get_or_create_state(book["id"])
    return state["status"], state["progress_percent"], state["location_value"]


def test_an_older_report_from_another_device_is_ignored(server):
    app, client, book = server
    report(client, book, "kobo-B", "2026-01-20T20:00:00Z", 100, status="Finished")
    answer = report(client, book, "kobo-A", "2026-01-10T20:00:00Z", 20)
    assert stored(app, book) == ("Finished", 100, "kobo.100.1")
    # Accepted all the same, or the device would keep sending it.
    assert answer["UpdateResults"][0]["CurrentBookmarkResult"] == {"Result": "Success"}


def test_the_device_that_was_behind_gets_the_newer_position(server):
    _, client, book = server
    report(client, book, "kobo-B", "2026-01-20T20:00:00Z", 80)
    _, token = sync(client)
    report(client, book, "kobo-A", "2026-01-10T20:00:00Z", 20)
    items, _ = sync(client, token)
    assert items[0]["ChangedReadingState"]["ReadingState"]["CurrentBookmark"]["ProgressPercent"] == 80


def test_a_newer_report_wins_even_when_it_goes_back(server):
    app, client, book = server
    report(client, book, "kobo-B", "2026-01-10T20:00:00Z", 80)
    report(client, book, "kobo-A", "2026-01-20T20:00:00Z", 20)
    assert stored(app, book) == ("Reading", 20, "kobo.20.1")


def test_one_device_is_followed_even_if_its_clock_was_set_back(server):
    app, client, book = server
    report(client, book, "kobo-A", "2026-01-20T20:00:00Z", 20)
    report(client, book, "kobo-A", "2026-01-10T20:00:00Z", 30)
    assert stored(app, book)[1] == 30


def test_a_clock_in_the_future_does_not_block_the_other_devices(server):
    app, client, book = server
    report(client, book, "kobo-A", "2999-01-01T00:00:00Z", 20)
    report(client, book, "kobo-B", "2998-01-01T00:00:00Z", 30)
    assert stored(app, book)[1] == 30


def test_reading_time_in_an_older_report_still_counts(server):
    app, client, book = server
    report(client, book, "kobo-B", "2026-01-20T20:00:00Z", 80, Statistics={"SpentReadingMinutes": 30})
    report(client, book, "kobo-A", "2026-01-10T20:00:00Z", 20, Statistics={"SpentReadingMinutes": 34})
    events = app.extensions["kobosync"].db.reading_events()
    assert events[-1]["minutes_added"] == 4
    assert (events[-1]["status"], events[-1]["progress"]) == ("Reading", 80)


@pytest.mark.parametrize("status, percent", [("Finished", 100), ("ReadyToRead", None)])
def test_an_older_report_does_not_undo_a_status_set_by_hand(server, status, percent):
    app, client, book = server
    client.post(f"/kobo/{TOKEN}/boek/{book['id']}/status", data={"status": status})
    report(client, book, "kobo-A", "2026-01-10T20:00:00Z", 20)
    assert stored(app, book)[:2] == (status, percent)
