"""API JSON v1 : authentification, résolution, ajout et lancement.

Ces routes existent pour qu'un agent puisse ajouter de la musique à Spotisync :
chercher, confirmer, puis lancer. Aucune route destructive n'est exposée.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ["SPOTISYNC_API_TOKEN"] = "jeton-de-test"
os.environ.setdefault("SPOTDL_BIN", "/bin/false")

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, search  # noqa: E402
from app.main import app  # noqa: E402

config.ensure_dirs()
db.init()

client = TestClient(app)
AUTH = {"X-API-Token": "jeton-de-test"}


def test_token_is_required():
    assert client.get("/api/v1/ping").status_code == 401
    assert client.get("/api/v1/ping", headers={"X-API-Token": "faux"}).status_code == 401
    assert client.get("/api/v1/ping", headers=AUTH).status_code == 200
    # les deux formes d'en-tête sont acceptées
    assert client.get("/api/v1/ping",
                      headers={"Authorization": "Bearer jeton-de-test"}).status_code == 200


def test_ping_reports_version():
    body = client.get("/api/v1/ping", headers=AUTH).json()
    assert body["ok"] is True and body["version"] == config.VERSION


def test_status_shape():
    body = client.get("/api/v1/status", headers=AUTH).json()
    assert set(body["library"]) >= {"total", "done", "pending", "error"}
    assert "active" in body["batch"]


def test_resolve_album_uses_spotify_embed_metadata(monkeypatch):
    fake = {"id": "abc", "kind": "album", "name": "Album test", "cover": "",
            "truncated": False,
            "tracks": [{"spotify_id": "t1", "title": "Piste 1", "artists": "Artiste",
                        "duration_ms": 180000, "explicit": 0, "playable": True}]}
    monkeypatch.setattr(search, "fetch_spotify_collection", lambda kind, ident: fake)
    r = client.post("/api/v1/resolve", headers=AUTH,
                    json={"query": "https://open.spotify.com/album/0JGOiO34nwfUdDrD612dOp"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "album" and body["name"] == "Album test"
    assert body["candidates"][0]["title"] == "Piste 1"
    assert body["candidates"][0]["source"] == "spotify-album"


def test_resolve_track_url_is_refused_with_a_hint(monkeypatch):
    r = client.post("/api/v1/resolve", headers=AUTH,
                    json={"query": "https://open.spotify.com/track/4UDmDIqJJbrW0hMBQMFOsM"})
    assert r.status_code == 422
    assert "Artiste - Titre" in r.json()["detail"]


def test_resolve_text_uses_youtube_music(monkeypatch):
    monkeypatch.setattr("app.api._ytmusic", lambda q, limit=8: [
        {"title": "Stayin' Alive", "artists": "Bee Gees", "album": "Saturday Night Fever",
         "duration_ms": 285000, "video_id": "fJ9rUzIMcZQ", "source": "youtube-music"}])
    r = client.post("/api/v1/resolve", headers=AUTH, json={"query": "stayin alive bee gees"})
    assert r.status_code == 200
    cand = r.json()["candidates"][0]
    assert cand["title"] == "Stayin' Alive" and cand["artists"] == "Bee Gees"
    assert cand["duration_ms"] == 285000


def test_add_tracks_then_dedupe():
    payload = {"tracks": [{"title": "Titre API", "artists": "Artiste API",
                           "album": "Album API", "duration_ms": 200000}]}
    first = client.post("/api/v1/tracks", headers=AUTH, json=payload).json()
    assert first["created"] == 1 and len(first["ids"]) == 1
    row = db.q1("SELECT status, wanted, key_norm FROM tracks WHERE id=?", (first["ids"][0],))
    assert row["status"] == "pending" and row["wanted"] == 1 and row["key_norm"]

    second = client.post("/api/v1/tracks", headers=AUTH, json=payload).json()
    assert second["created"] == 0 and second["updated"] == 1
    assert second["ids"] == first["ids"]          # pas de doublon créé


def test_downloads_start_conflict_and_stop(monkeypatch):
    from app.downloader import manager
    monkeypatch.setattr(type(manager), "active", lambda self: False)
    monkeypatch.setattr(type(manager), "start",
                        lambda self, limit=None, track_ids=None, include_errors=True: 7)
    started = client.post("/api/v1/downloads", headers=AUTH, json={"action": "start"})
    assert started.status_code == 200 and started.json()["run_id"] == 7

    def boom(self, **_kw):
        raise RuntimeError("Un téléchargement est déjà en cours")
    monkeypatch.setattr(type(manager), "start", boom)
    busy = client.post("/api/v1/downloads", headers=AUTH, json={"action": "start"})
    assert busy.status_code == 409

    stopped = []
    monkeypatch.setattr(type(manager), "stop", lambda self: stopped.append(True))
    assert client.post("/api/v1/downloads", headers=AUTH,
                       json={"action": "stop"}).json()["stopped"] is True
    assert stopped == [True]


def test_no_destructive_route_is_exposed():
    """On ajoute et on lance ; aucune route ne supprime quoi que ce soit."""
    paths = set(client.get("/openapi.json").json()["paths"])
    assert {"/api/v1/ping", "/api/v1/resolve", "/api/v1/tracks",
            "/api/v1/downloads"} <= paths
    for path in paths:
        methods = set(client.get("/openapi.json").json()["paths"][path])
        if path.startswith("/api/v1"):
            assert "delete" not in methods, f"{path} expose DELETE"


def test_token_file_is_created_at_startup(monkeypatch, tmp_path):
    """Le jeton doit exister sans qu'aucune requête authentifiée n'ait eu lieu."""
    monkeypatch.delenv("SPOTISYNC_API_TOKEN", raising=False)
    monkeypatch.setattr("app.api.TOKEN_FILE", tmp_path / "api_token")
    from app import api as api_module
    token = api_module.ensure_token()
    assert token and (tmp_path / "api_token").read_text() == token
    assert api_module.expected_token() == token        # stable d'un appel à l'autre


def test_patch_track_updates_db_and_file(tmp_path, monkeypatch):
    """Corriger l'album doit mettre à jour la base ET les tags du fichier."""
    tid = db.qx("INSERT INTO tracks(spotify_id,title,artists,album,status,key_norm,file_path) "
                "VALUES('patch1','OHMA TOKITA','GIMS','LE NORD SE SOUVIENT','done','x',NULL)")
    called = {}

    def fake_write(path, info):
        called["path"], called["info"] = str(path), dict(info)

    monkeypatch.setattr("app.api.metadata.write_tags", fake_write)
    monkeypatch.setattr("app.api.metadata.read_tags",
                        lambda p: {"title": "OHMA TOKITA", "artist": "GIMS", "album": "",
                                   "album_artist": "", "track": 1, "disc": 1, "year": ""})

    audio = tmp_path / "ohma.mp3"
    audio.write_bytes(b"x" * 512)
    db.qx("UPDATE tracks SET file_path=? WHERE id=?", (str(audio), tid))

    r = client.patch("/api/v1/tracks/%d" % tid, headers=AUTH,
                     json={"album": "LE NORD SE SOUVIENT : L'ODYSSÉE", "album_artist": "GIMS",
                           "track_no": 11})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["file_tagged"] is True and "album" in body["updated"]

    row = db.q1("SELECT album, album_artist, track_no FROM tracks WHERE id=?", (tid,))
    assert row["album"] == "LE NORD SE SOUVIENT : L'ODYSSÉE"
    assert row["track_no"] == 11
    assert called["info"]["album"] == "LE NORD SE SOUVIENT : L'ODYSSÉE"
    assert called["info"]["track"] == 11


def test_patch_unknown_track_and_empty_payload():
    assert client.patch("/api/v1/tracks/999999", headers=AUTH,
                        json={"album": "X"}).status_code == 404
    tid = db.qx("INSERT INTO tracks(spotify_id,title,artists,status) "
                "VALUES('patch2','T','A','done')")
    assert client.patch(f"/api/v1/tracks/{tid}", headers=AUTH, json={}).status_code == 422
