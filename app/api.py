"""API JSON de Spotisync (v1).

But : permettre à un agent (ou un script) d'ajouter des pistes et de lancer un
téléchargement, sans passer par les pages HTML.

Authentification : jeton porté par `Authorization: Bearer <jeton>` ou `X-API-Token`.
Il est lu dans /config/api_token (créé au premier appel) ou dans SPOTISYNC_API_TOKEN.

Périmètre volontairement limité : on **cherche**, on **ajoute** et on **lance**.
Aucun point d'entrée ne supprime ni ne remplace un fichier.
"""
from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from . import config, db, metadata, search
from .downloader import manager

router = APIRouter(prefix="/api/v1", tags=["api"])

TOKEN_FILE = Path(config.CONFIG_DIR) / "api_token"
_SP_ENTITY = re.compile(
    r"open\.spotify\.com/(?:intl-[a-z-]+/)?(track|album|playlist)/([A-Za-z0-9]{22})", re.I)
_YT_VIDEO = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([A-Za-z0-9_-]{11})")


# --- authentification -------------------------------------------------------

def ensure_token() -> str:
    """Crée le jeton s'il n'existe pas encore ; appelé au démarrage.

    La création ne doit pas dépendre d'un appel authentifié : sans jeton, la première
    requête est refusée avant d'avoir pu le générer (d'où un fichier introuvable).
    """
    env = (os.environ.get("SPOTISYNC_API_TOKEN", "") or "").strip()
    if env:
        return env
    if not TOKEN_FILE.exists():
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(secrets.token_urlsafe(32), encoding="utf-8")
        try:
            TOKEN_FILE.chmod(0o600)
        except OSError:
            pass
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def expected_token() -> str:
    """Jeton d'API : variable d'environnement prioritaire, sinon fichier /config/api_token."""
    return ensure_token()


def require_token(authorization: str = Header(""), x_api_token: str = Header("")) -> None:
    given = (x_api_token or "").strip() or authorization.removeprefix("Bearer ").strip()
    if not given or not secrets.compare_digest(given, expected_token()):
        raise HTTPException(status_code=401, detail="jeton d'API absent ou invalide")


# --- schémas ----------------------------------------------------------------

class TrackIn(BaseModel):
    title: str = Field(..., min_length=1)
    artists: str = ""
    album: str = ""
    album_artist: str = ""
    duration_ms: int = 0
    spotify_id: str = ""
    isrc: str = ""
    track_no: int = 1
    disc_no: int = 1
    release_date: str = ""
    explicit: int = 0
    url: str = ""


class TracksIn(BaseModel):
    tracks: list[TrackIn]
    playlist: str = ""


class ResolveIn(BaseModel):
    query: str = Field(..., min_length=1)
    limit: int = 8


class DownloadIn(BaseModel):
    action: Literal["start", "stop"] = "start"
    limit: int | None = None
    track_ids: list[int] | None = None


# --- outils -----------------------------------------------------------------

def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _local(query: str, limit: int = 8) -> list[dict]:
    like = f"%{query}%"
    rows = db.q(
        "SELECT id, title, artists, album, status, file_path FROM tracks "
        "WHERE title LIKE ? OR artists LIKE ? OR album LIKE ? "
        "ORDER BY (status='done') DESC, title LIMIT ?",
        (like, like, like, limit))
    return [{"id": r["id"], "title": r["title"], "artists": r["artists"],
             "album": r["album"], "status": r["status"],
             "has_file": bool(r["file_path"])} for r in rows]


_YTM = None       # client YouTube Music, créé au premier usage


def _ytmusic(query: str, limit: int = 8) -> list[dict]:
    """Recherche YouTube Music : titre, artistes, album, durée, vidéo."""
    global _YTM
    if _YTM is None:
        from ytmusicapi import YTMusic
        _YTM = YTMusic()
    out: list[dict] = []
    for r in (_YTM.search(query, filter="songs", limit=limit) or []):
        artists = ", ".join(a.get("name", "") for a in (r.get("artists") or []) if a.get("name"))
        album = r.get("album") or {}
        out.append({
            "title": (r.get("title") or "").strip(),
            "artists": artists,
            "album": album.get("name", "") if isinstance(album, dict) else str(album or ""),
            "duration_ms": int(r.get("duration_seconds") or 0) * 1000,
            "video_id": r.get("videoId") or "",
            "source": "youtube-music",
        })
    return [c for c in out if c["title"]]


def _insert_track(t: TrackIn) -> tuple[int | None, bool]:
    """Insère (ou complète) une piste ; renvoie (id, créée)."""
    key = metadata.norm_key(t.title, t.artists)
    now = _now()
    existing = None
    if t.spotify_id:
        existing = db.q1("SELECT id FROM tracks WHERE spotify_id=?", (t.spotify_id,))
    if existing is None and key:
        existing = db.q1("SELECT id FROM tracks WHERE key_norm=? AND title=?", (key, t.title))
    if existing:
        db.qx("UPDATE tracks SET album=COALESCE(NULLIF(?,''),album), "
              "album_artist=COALESCE(NULLIF(?,''),album_artist), "
              "duration_ms=COALESCE(NULLIF(?,''),duration_ms), "
              "url=COALESCE(NULLIF(?,''),url), updated_at=? WHERE id=?",
              (t.album, t.album_artist or t.artists, t.duration_ms, t.url, now,
               existing["id"]))
        return existing["id"], False
    tid = db.qx(
        "INSERT INTO tracks(spotify_id,isrc,title,artists,album,album_artist,disc_no,"
        "track_no,release_date,duration_ms,explicit,popularity,cover_url,url,added_at,"
        "status,wanted,key_norm,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,0,'',?,?,'pending',1,?,?)",
        (t.spotify_id or None, t.isrc, t.title, t.artists, t.album,
         t.album_artist or t.artists, t.disc_no, t.track_no, t.release_date,
         t.duration_ms, t.explicit, t.url, now, key, now))
    return tid, True


# --- routes -----------------------------------------------------------------

@router.get("/ping")
def ping(_: None = Depends(require_token)):
    return {"ok": True, "app": config.APP_NAME, "version": config.VERSION}


@router.get("/status")
def status(_: None = Depends(require_token)):
    counts = {r["status"]: r["c"] for r in db.q(
        "SELECT status, COUNT(*) c FROM tracks GROUP BY status")}
    return {
        "version": config.VERSION,
        "library": {
            "total": sum(counts.values()),
            "done": counts.get("done", 0),
            "pending": counts.get("pending", 0) + counts.get("queued", 0),
            "error": counts.get("error", 0),
            "dupe": counts.get("dupe", 0),
        },
        "batch": manager.status(),
    }


@router.get("/search")
def search_tracks(q: str = Query(..., min_length=1), limit: int = 8,
                  _: None = Depends(require_token)):
    return {"query": q, "results": _local(q, min(max(limit, 1), 50))}


@router.post("/resolve")
def resolve(body: ResolveIn, _: None = Depends(require_token)):
    """Prépare une demande : renvoie des candidats à confirmer avant tout téléchargement."""
    query = body.query.strip()
    limit = min(max(body.limit, 1), 25)

    m = _SP_ENTITY.search(query)
    if m:
        kind, sid = m.group(1), m.group(2)
        if kind == "track":
            raise HTTPException(
                status_code=422,
                detail="Lien de piste Spotify non pris en charge : donnez « Artiste - Titre » "
                       "ou un lien d'album/playlist.")
        collection = search.fetch_spotify_collection(kind, sid)
        rows = search.spotify_embed_tracks(collection)
        return {
            "kind": kind,
            "name": collection["name"],
            "truncated": collection.get("truncated", False),
            "candidates": [{"title": r["title"], "artists": r["artists"], "album": r["album"],
                            "duration_ms": r["duration_ms"], "spotify_id": r["spotify_id"],
                            "url": r["url"], "source": f"spotify-{kind}"} for r in rows],
            "already": _local(collection["name"], 5),
        }

    video = _YT_VIDEO.search(query)
    if video:
        return {"kind": "youtube-video", "name": "", "candidates": [{
            "title": query, "artists": "", "album": "", "duration_ms": 0,
            "video_id": video.group(1), "source": "youtube"}], "already": []}

    try:
        cands = _ytmusic(query, limit)
        kind = "text"
    except Exception as exc:  # noqa: BLE001 - la recherche ne doit pas casser l'API
        raise HTTPException(status_code=503,
                            detail=f"Recherche indisponible : {exc}") from exc
    return {"kind": kind, "name": "", "candidates": cands, "already": _local(query, 5)}


@router.post("/tracks")
def add_tracks(body: TracksIn, _: None = Depends(require_token)):
    if not body.tracks:
        raise HTTPException(status_code=422, detail="Aucune piste fournie")
    ids, created = [], 0
    for t in body.tracks:
        tid, new = _insert_track(t)
        if tid:
            ids.append(tid)
            created += 1 if new else 0
    return {"received": len(body.tracks), "ids": ids, "created": created,
            "updated": len(ids) - created, "playlist": body.playlist}


@router.post("/downloads")
def downloads(body: DownloadIn, _: None = Depends(require_token)):
    if body.action == "stop":
        manager.stop()
        return {"stopped": True}
    try:
        run_id = manager.start(limit=body.limit, track_ids=body.track_ids)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"started": True, "run_id": run_id, "total": manager.total}
