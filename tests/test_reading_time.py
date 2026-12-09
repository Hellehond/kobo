"""Reading time reported by the Android app (issue #23): statistics without a position."""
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
                 proxy_store=False, scan_interval=0, kepubify="none")
    app = create_app(cfg)
    app.extensions["kobosync"].library.scan()
    return app, app.test_client(), app.extensions["kobosync"].db.book_by_path("los.epub")


def put(client, book, state, device="app"):
    return client.put(f"/kobo/{TOKEN}/v1/library/{book['uuid']}/state",
                      json={"ReadingStates": [{"EntitlementId": book["uuid"], **state}]},
                      headers={"X-Kobo-DeviceId": device})


def test_minutes_alone_leave_position_and_status_alone(server):
    app, client, book = server
    db = app.extensions["kobosync"].db
    put(client, book, {"StatusInfo": {"Status": "Reading", "TimesStartedReading": 1},
                       "CurrentBookmark": {"ProgressPercent": 40, "Location": {
                           "Value": "kobo.3.1", "Type": "KoboSpan", "Source": "ch1.xhtml"}}})
    before = db.get_or_create_state(book["id"])

    resp = put(client, book, {"Statistics": {"SpentReadingMinutes": 12}})
    assert resp.status_code == 200
    after = db.get_or_create_state(book["id"])
    assert after["spent_reading_minutes"] == 12
    assert (after["status"], after["progress_percent"], after["location_value"]) == ("Reading", 40, "kobo.3.1")
    assert after["bookmark_last_modified"] == before["bookmark_last_modified"]
    assert after["last_modified"] > before["last_modified"]  # other devices pick up the new total


def test_minutes_from_the_app_show_in_the_statistics(server):
    app, client, book = server
    db = app.extensions["kobosync"].db
    put(client, book, {"StatusInfo": {"Status": "Reading", "TimesStartedReading": 1},
                       "Statistics": {"SpentReadingMinutes": 30}})
    put(client, book, {"Statistics": {"SpentReadingMinutes": 35}})
    s = stats.year_stats(db, None, 0, "Europe/Amsterdam")
    assert s.minutes == 35
    assert [e["minutes_added"] for e in db.reading_events() if e["device_id"] == "app"][-1] == 5


def test_a_total_from_a_kobo_is_the_base_for_the_app(server):
    app, client, book = server
    db = app.extensions["kobosync"].db
    put(client, book, {"Statistics": {"SpentReadingMinutes": 30}}, device="kobo")
    items, _ = sync(client)
    assert items[0]["NewEntitlement"]["ReadingState"]["Statistics"]["SpentReadingMinutes"] == 30
    state = client.get(f"/kobo/{TOKEN}/v1/library/{book['uuid']}/state").get_json()[0]
    assert state["Statistics"]["SpentReadingMinutes"] == 30  # what the app adds its minutes to
    put(client, book, {"Statistics": {"SpentReadingMinutes": 35}})
    assert stats.year_stats(db, None, 0, "Europe/Amsterdam").minutes == 35
