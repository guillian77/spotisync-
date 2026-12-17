"""Écoute dans le navigateur (v0.16.0) : route /library/{id}/audio et bouton ▶.

La lecture HTML5 envoie des requêtes Range ; la route doit donc répondre 206 avec un
Content-Range correct, et ne jamais servir un fichier hors du dossier musique.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db  # noqa: E402
from app.main import app  # noqa: E402

config.ensure_dirs()
db.init()
client = TestClient(app)

CONTENU = b"ID3" + bytes(range(200)) + b"\xff\xfb\x90\x00"


def _track(titre: str, file_path: str, status: str = "done") -> int:
    db.qx("DELETE FROM tracks WHERE spotify_id=?", (f"audio-{titre}",))
    return db.qx(
        "INSERT INTO tracks(spotify_id,title,artists,album,status,file_path,key_norm) "
        "VALUES(?,?,?,?,?,?,?)",
        (f"audio-{titre}", titre, "Test", "Album test", status, file_path,
         f"test|{titre.lower()}"))


def _fichier_musique(nom: str) -> Path:
    root = Path(db.setting("music_dir"))
    root.mkdir(parents=True, exist_ok=True)
    p = root / nom
    p.write_bytes(CONTENU)
    return p


def test_audio_lecture_complete():
    p = _fichier_musique("lecture.mp3")
    tid = _track("Lecture", str(p))
    r = client.get(f"/library/{tid}/audio")
    assert r.status_code == 200, r.text[:200]
    assert r.headers["content-type"].startswith("audio/")
    assert r.content == CONTENU


def test_audio_requete_range():
    p = _fichier_musique("range.mp3")
    tid = _track("Range", str(p))
    r = client.get(f"/library/{tid}/audio", headers={"Range": "bytes=0-3"})
    assert r.status_code == 206, r.text[:200]
    assert r.content == CONTENU[:4]
    assert r.headers["content-range"] == f"bytes 0-3/{len(CONTENU)}"


def test_audio_piste_inconnue_ou_sans_fichier():
    assert client.get("/library/999999/audio").status_code == 404
    tid = _track("SansFichier", "")
    assert client.get(f"/library/{tid}/audio").status_code == 404


def test_audio_fichier_disparu_du_disque():
    root = Path(db.setting("music_dir"))
    p = root / "ephemere.mp3"
    tid = _track("Ephemere", str(p))
    assert client.get(f"/library/{tid}/audio").status_code == 404


def test_audio_refuse_hors_dossier_musique(tmp_path):
    dehors = tmp_path / "ailleurs.mp3"
    dehors.write_bytes(CONTENU)
    tid = _track("Dehors", str(dehors))
    r = client.get(f"/library/{tid}/audio")
    assert r.status_code == 404


def test_library_affiche_le_bouton_ecouter():
    p = _fichier_musique("bouton.mp3")
    _track("BoutonLecture", str(p))
    r = client.get("/library", params={"q": "BoutonLecture", "status": ""})
    assert r.status_code == 200
    assert 'data-play="/library/' in r.text
    assert 'data-title="BoutonLecture"' in r.text


def test_lecteur_present_dans_la_page():
    r = client.get("/library")
    assert r.status_code == 200
    assert 'id="player-audio"' in r.text
    assert 'id="player-close"' in r.text
