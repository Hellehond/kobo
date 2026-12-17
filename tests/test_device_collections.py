"""Collections that are made or filled on a Kobo (issues #22 and #9)."""
import pytest

from kobosync.app import create_app
from kobosync.config import Config

from test_improvements import STORY, build_epub, sync, tags_in

TOKEN = "testtoken"
STORE_BOOK = "11111111-2222-3333-4444-555555555555"  # a book bought from Kobo: not ours


@pytest.fixture
def server(tmp_path):
    library = tmp_path / "library"
    (library / "Romans").mkdir(parents=True)
    build_epub(library / "Romans" / "tetris.epub", [("ch1", STORY)])
    build_epub(library / "los.epub", [("ch1", STORY)])
    build_epub(library / "ander.epub", [("ch1", STORY)])
    cfg = Config(library_dir=library, data_dir=tmp_path / "data", auth_token=TOKEN,
                 proxy_store=False, scan_interval=0, kepubify="none")
    app = create_app(cfg)
    app.extensions["kobosync"].library.scan()
    return app, app.test_client(), library


def uuid_of(app, path):
    return app.extensions["kobosync"].db.book_by_path(path)["uuid"]


def items_payload(*uuids):
    return {"Items": [{"RevisionId": u, "Type": "ProductRevisionTagItem"} for u in uuids]}


def create_tag(client, name, *uuids):
    resp = client.post(f"/kobo/{TOKEN}/v1/library/tags", json={"Name": name, **items_payload(*uuids)})
    assert resp.status_code == 201
    return resp.get_json()


def test_collection_made_on_a_device_is_kept_and_sent_to_the_others(server):
    app, client, _ = server
    _, token_b = sync(client)  # the second device is up to date
    los = uuid_of(app, "los.epub")
    tag_id = create_tag(client, "Te lezen", los)
    assert isinstance(tag_id, str) and len(tag_id) == 36

    items, token_b = sync(client, token_b)
    kind, tag = tags_in(items)["Te lezen"]
    assert kind == "NewTag" and tag["Id"] == tag_id and tag["Type"] == "UserTag"
    assert [i["RevisionId"] for i in tag["Items"]] == [los]
    assert sync(client, token_b)[0] == []


def test_adding_and_removing_books_on_a_device(server):
    app, client, _ = server
    los, ander = uuid_of(app, "los.epub"), uuid_of(app, "ander.epub")
    tag_id = create_tag(client, "Te lezen")
    _, token = sync(client)

    assert client.post(f"/kobo/{TOKEN}/v1/library/tags/{tag_id}/items", json=items_payload(los, ander)).status_code == 201
    items, token = sync(client, token)
    kind, tag = tags_in(items)["Te lezen"]
    assert kind == "ChangedTag" and [i["RevisionId"] for i in tag["Items"]] == [los, ander]

    # Adding the same book twice changes nothing.
    client.post(f"/kobo/{TOKEN}/v1/library/tags/{tag_id}/items", json=items_payload(los))
    assert app.extensions["kobosync"].db.tag_by_uuid(tag_id)["items"] == [los, ander]

    assert client.post(f"/kobo/{TOKEN}/v1/library/tags/{tag_id}/items/delete", json=items_payload(los)).status_code == 200
    items, token = sync(client, token)
    assert [i["RevisionId"] for i in tags_in(items)["Te lezen"][1]["Items"]] == [ander]


def test_books_from_the_kobo_store_stay_in_a_device_collection(server):
    app, client, _ = server
    los = uuid_of(app, "los.epub")
    tag_id = create_tag(client, "Te lezen", los, STORE_BOOK)
    items, _ = sync(client)
    assert [i["RevisionId"] for i in tags_in(items)["Te lezen"][1]["Items"]] == [los, STORE_BOOK]
    assert tag_id


def test_rename_and_delete_on_a_device(server):
    app, client, _ = server
    tag_id = create_tag(client, "Te lezen", uuid_of(app, "los.epub"))
    items, token = sync(client)
    assert client.put(f"/kobo/{TOKEN}/v1/library/tags/{tag_id}", json={"Name": "Binnenkort"}).status_code == 200
    items, token = sync(client, token)
    kind, tag = tags_in(items)["Binnenkort"]
    assert kind == "ChangedTag" and tag["Id"] == tag_id

    assert client.delete(f"/kobo/{TOKEN}/v1/library/tags/{tag_id}").status_code == 200
    items, token = sync(client, token)
    assert tags_in(items)[tag_id][0] == "DeletedTag"
    assert sync(client, token)[0] == []


def test_a_name_in_use_by_a_folder_collection_is_not_duplicated(server):
    app, client, _ = server
    items, _ = sync(client)
    romans = tags_in(items)["Romans"][1]
    assert create_tag(client, "Romans", uuid_of(app, "los.epub")) == romans["Id"]
    assert len(app.extensions["kobosync"].db.all_tags()) == 1


def test_a_removed_device_collection_can_be_made_again(server):
    app, client, _ = server
    first = create_tag(client, "Te lezen")
    client.delete(f"/kobo/{TOKEN}/v1/library/tags/{first}")
    _, token = sync(client)
    second = create_tag(client, "Te lezen", uuid_of(app, "los.epub"))
    items, _ = sync(client, token)
    kind, tag = tags_in(items)["Te lezen"]
    assert kind == "NewTag" and tag["Id"] == second and len(tag["Items"]) == 1


def test_a_book_that_leaves_the_library_leaves_the_collection(server):
    app, client, library = server
    los = uuid_of(app, "los.epub")
    tag_id = create_tag(client, "Te lezen", los, STORE_BOOK)
    _, token = sync(client)
    (library / "los.epub").unlink()
    items, token = sync(client, token)
    assert [i["RevisionId"] for i in tags_in(items)["Te lezen"][1]["Items"]] == [STORE_BOOK]
    assert tag_id


def test_a_folder_that_takes_over_a_device_collection_name(server):
    app, client, library = server
    create_tag(client, "Thrillers", uuid_of(app, "los.epub"))
    _, token = sync(client)
    (library / "Thrillers").mkdir()
    (library / "ander.epub").rename(library / "Thrillers" / "ander.epub")
    items, token = sync(client, token)  # must not crash on the shared name
    kind, tag = tags_in(items)["Thrillers"]
    assert kind == "ChangedTag"
    # The folder's book first; the one added on the device stays.
    assert [i["RevisionId"] for i in tag["Items"]] == [uuid_of(app, "Thrillers/ander.epub"), uuid_of(app, "los.epub")]


def test_unknown_collections_still_go_to_the_store(server):
    _, client, _ = server
    for method, url in (("put", "tags/00000000-0000-0000-0000-000000000000"),
                        ("post", "tags/00000000-0000-0000-0000-000000000000/items")):
        resp = getattr(client, method)(f"/kobo/{TOKEN}/v1/library/{url}", json={"Name": "x"})
        assert resp.status_code in (200, 201) and resp.get_json() in ({}, None)


# ------------------------------------------- books added to folder collections

def folder_tag(client, token=None):
    items, token = sync(client, token)
    return tags_in(items)["Romans"][1], token


def test_books_added_on_a_device_to_a_folder_collection_stay(server):
    app, client, _ = server
    romans, token = folder_tag(client)
    tetris, los = uuid_of(app, "Romans/tetris.epub"), uuid_of(app, "los.epub")
    resp = client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/Items", json=items_payload(los, STORE_BOOK))
    assert resp.status_code == 201
    items, token = sync(client, token)
    kind, tag = tags_in(items)["Romans"]
    assert kind == "ChangedTag"
    assert [i["RevisionId"] for i in tag["Items"]] == [tetris, los, STORE_BOOK]
    assert sync(client, token)[0] == []


def test_an_added_book_can_be_taken_out_again_but_a_folder_book_comes_back(server):
    app, client, _ = server
    romans, token = folder_tag(client)
    tetris, los = uuid_of(app, "Romans/tetris.epub"), uuid_of(app, "los.epub")
    client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/items", json=items_payload(los))
    _, token = sync(client, token)

    client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/items/delete", json=items_payload(los))
    items, token = sync(client, token)
    assert [i["RevisionId"] for i in tags_in(items)["Romans"][1]["Items"]] == [tetris]

    client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/items/delete", json=items_payload(tetris))
    items, token = sync(client, token)
    assert [i["RevisionId"] for i in tags_in(items)["Romans"][1]["Items"]] == [tetris]


def test_added_books_survive_changes_to_the_folder(server):
    app, client, library = server
    romans, token = folder_tag(client)
    los = uuid_of(app, "los.epub")
    client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/items", json=items_payload(los))
    build_epub(library / "Romans" / "nieuw.epub", [("ch1", STORY + "<p>nieuw</p>")])
    items, token = sync(client, token)
    ids = [i["RevisionId"] for i in tags_in(items)["Romans"][1]["Items"]]
    assert los in ids and len(ids) == 3


def test_a_folder_that_goes_away_leaves_the_added_books_as_a_collection(server):
    app, client, library = server
    romans, token = folder_tag(client)
    los = uuid_of(app, "los.epub")
    client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/items", json=items_payload(los))
    (library / "Romans" / "tetris.epub").unlink()
    items, token = sync(client, token)
    kind, tag = tags_in(items)["Romans"]
    assert kind == "ChangedTag" and [i["RevisionId"] for i in tag["Items"]] == [los]
    assert app.extensions["kobosync"].db.tag_by_uuid(romans["Id"])["source"] == "device"


def test_an_added_book_that_leaves_the_library_leaves_the_folder_collection(server):
    app, client, library = server
    romans, token = folder_tag(client)
    tetris, los = uuid_of(app, "Romans/tetris.epub"), uuid_of(app, "los.epub")
    client.post(f"/kobo/{TOKEN}/v1/library/tags/{romans['Id']}/items", json=items_payload(los))
    _, token = sync(client, token)
    (library / "los.epub").unlink()
    items, token = sync(client, token)
    assert [i["RevisionId"] for i in tags_in(items)["Romans"][1]["Items"]] == [tetris]


def test_making_a_collection_with_a_folder_name_adds_the_books_to_it(server):
    app, client, _ = server
    romans, token = folder_tag(client)
    los = uuid_of(app, "los.epub")
    assert create_tag(client, "Romans", los) == romans["Id"]
    items, _ = sync(client, token)
    assert los in [i["RevisionId"] for i in tags_in(items)["Romans"][1]["Items"]]


def test_requests_are_logged_without_the_token(server, caplog):
    _, client, _ = server
    caplog.set_level("INFO", logger="kobosync.kobo")
    client.get(f"/kobo/{TOKEN}/v1/user/profile", headers={"X-Kobo-DeviceId": "dev"})
    client.post("/kobo/verkeerd/v1/library/tags/x/items", headers={"X-Kobo-DeviceId": "dev"})
    text = caplog.text
    assert "GET /v1/user/profile" in text
    assert "Refused POST /v1/library/tags/x/items from device dev: wrong token" in text
    assert TOKEN not in text and "verkeerd" not in text
