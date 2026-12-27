"""FastAPI application: HTML pages (POST/redirect/GET forms) plus a few JSON endpoints for live updates."""

import json
import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import (auth, cd_import, config, db, explorer, library, library_check, pipeline, scheduler, services, settings,
                spotify_client)
from ..jobs import LOG_FORMAT, manager
from ..tagging import image_mime

log = logging.getLogger("spotify2repo")
BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")
PUBLIC_PATHS = ("/static/", "/login", "/setup", "/healthz")


def _setup_logging():
    log.setLevel(logging.INFO)
    log.propagate = False
    if not any(isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout for h in log.handlers):
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(LOG_FORMAT)
        log.addHandler(console)


def _register_jobs():
    manager.register("sync_source", lambda ctx, p: asdict(pipeline.sync_source(int(p["source_id"]), ctx)))
    manager.register("sync_all", lambda ctx, p: asdict(pipeline.sync_subscribed(ctx)))
    manager.register("retry_track", lambda ctx, p: asdict(pipeline.retry_track(p["spotify_id"], ctx)))
    manager.register("cd_import", lambda ctx, p: cd_import.apply(
        p["import_id"], {int(k): v for k, v in p["decisions"].items()}, ctx))
    manager.register(library_check.CHECK_JOB, lambda ctx, p: library_check.check(ctx))
    manager.register(library_check.RELOAD_JOB, lambda ctx, p: library_check.reload(p["picks"], ctx))
    manager.on_finished(lambda kind, status: explorer.invalidate())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _setup_logging()
    db.init()
    _register_jobs()
    manager.start()
    scheduler.start()
    log.info(f"Music library: {config.MUSIC_DIR} | data: {config.DATA_DIR}")
    yield


config.ensure_dirs()
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path.startswith(PUBLIC_PATHS):
        return await call_next(request)
    if not auth.user_exists():
        return RedirectResponse("/setup", status_code=303)
    session = request.session
    if session.get("user") and session.get("ver") == auth.session_version():
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return RedirectResponse(f"/login?next={quote(path)}", status_code=303)


# Added after the auth middleware so it wraps it: the session must be decoded first.
app.add_middleware(SessionMiddleware, secret_key=auth.session_secret(), session_cookie="sd_session",
                   max_age=30 * 24 * 3600, same_site="lax", https_only=False)


# --- template helpers ----------------------------------------------------------------------

def _fmt_dt(iso: str | None) -> str:
    if not iso:
        return "–"
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return iso


def _fmt_size(n: int | None) -> str:
    if not n:
        return "–"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _fmt_duration(seconds: int | None) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else "–"


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["size"] = _fmt_size
templates.env.filters["duration"] = _fmt_duration
templates.env.filters["fromjson"] = lambda s: json.loads(s) if s else None


def flash(request: Request, message: str, kind: str = "ok"):
    # Reassign instead of appending in place: Starlette's session only rewrites
    # the cookie when a key is set, not when a nested list is mutated.
    request.session["flash"] = [*request.session.get("flash", []), {"message": message, "kind": kind}]


def _nav_counts() -> dict:
    with db.session() as conn:
        issues = conn.execute("SELECT COUNT(*) FROM issues WHERE resolved = 0 AND category != 'LYRICS'").fetchone()[0]
        cleanup = conn.execute("SELECT COUNT(*) FROM tracks WHERE removal_state = 'suggested'").fetchone()[0]
        imports = conn.execute("SELECT COUNT(*) FROM cd_imports WHERE status IN ('ready', 'failed')").fetchone()[0]
        check = library_check.open_count(conn)
    return {"issues": issues, "cleanup": cleanup, "imports": imports, "check": check}


def render(request: Request, name: str, active: str = "", **ctx):
    messages = request.session.pop("flash", [])
    current = manager.current()
    return templates.TemplateResponse(request, name, {
        "active": active, "messages": messages, "user": request.session.get("user"),
        "nav": _nav_counts() if request.session.get("user") else {},
        "current_job": current.snapshot(0) if current else None, **ctx,
    })


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


# --- auth ------------------------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/setup")
def setup_page(request: Request):
    if auth.user_exists():
        return redirect("/login")
    return render(request, "setup.html")


@app.post("/setup")
def setup_submit(request: Request, username: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    if auth.user_exists():
        return redirect("/login")
    if len(username.strip()) < 2 or len(password) < 8 or password != password2:
        flash(request, "Benutzername mindestens 2 Zeichen, Passwort mindestens 8 Zeichen, beide Passwörter gleich.", "error")
        return redirect("/setup")
    auth.set_credentials(username, password)
    request.session.update(user=username.strip(), ver=auth.session_version())
    flash(request, "Benutzer angelegt. Willkommen!")
    return redirect("/")


@app.get("/login")
def login_page(request: Request, next: str = "/"):
    if not auth.user_exists():
        return redirect("/setup")
    return render(request, "login.html", next=next)


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    ip = _client_ip(request)
    wait = auth.locked_out(ip)
    if wait:
        flash(request, f"Zu viele Fehlversuche. Bitte in {wait // 60 + 1} Minuten erneut versuchen.", "error")
        return redirect("/login")
    if not auth.check_login(username, password):
        auth.record_failure(ip)
        flash(request, "Benutzername oder Passwort falsch.", "error")
        return redirect(f"/login?next={quote(next)}")
    auth.clear_failures(ip)
    request.session.clear()
    request.session.update(user=username.strip(), ver=auth.session_version())
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    return redirect(safe_next)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login")


# --- dashboard & jobs ----------------------------------------------------------------------------

@app.get("/")
def dashboard(request: Request):
    with db.session() as conn:
        jobs = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 15").fetchall()
        subscriptions = conn.execute("SELECT COUNT(*) FROM sources WHERE subscribed = 1").fetchone()[0]
    origin_counts = explorer.summary_stats()
    return render(request, "dashboard.html", "dashboard", jobs=jobs, subscriptions=subscriptions,
                  origin_counts=origin_counts, total_tracks=sum(origin_counts.values()),
                  spotify_ok=spotify_client.is_authenticated(), spotify_configured=spotify_client.is_configured(),
                  next_run=scheduler.next_run(), interval=settings.get("sync_interval_minutes"))


@app.post("/sync-all")
def sync_all(request: Request):
    job_id = manager.submit("sync_all", "Manual sync")
    flash(request, "Synchronisierung aller Abos gestartet.")
    return redirect(f"/jobs/{job_id}")


@app.get("/jobs/{job_id}")
def job_page(request: Request, job_id: int):
    state = manager.job_state(job_id, log_tail=0)
    if state is None:
        raise HTTPException(404)
    return render(request, "job.html", "dashboard", job=state)


@app.post("/jobs/{job_id}/cancel")
def job_cancel(request: Request, job_id: int):
    manager.cancel(job_id)
    flash(request, "Abbruch angefordert.")
    return redirect(f"/jobs/{job_id}")


@app.get("/api/jobs/current")
def api_current_job():
    current = manager.current()
    with db.session() as conn:
        queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
    return {"job": current.snapshot(30) if current else None, "queued": queued}


@app.get("/api/jobs/{job_id}")
def api_job(job_id: int):
    state = manager.job_state(job_id, log_tail=400)
    if state is None:
        raise HTTPException(404)
    return state


# --- adding links & sources ------------------------------------------------------------------------

def _ensure_source(kind: str, spotify_id: str, subscribe: bool) -> int:
    with db.session() as conn:
        conn.execute("INSERT OR IGNORE INTO sources (kind, spotify_id, name, subscribed, created_at) VALUES (?, ?, ?, ?, ?)",
                     (kind, spotify_id, spotify_client.LIKED_SONGS_LABEL if kind == "liked" else spotify_id,
                      int(subscribe), db.now_iso()))
        if subscribe:
            conn.execute("UPDATE sources SET subscribed = 1 WHERE kind = ? AND spotify_id = ?", (kind, spotify_id))
        return conn.execute("SELECT id FROM sources WHERE kind = ? AND spotify_id = ?", (kind, spotify_id)).fetchone()["id"]


def _enqueue_source(source_id: int) -> int:
    with db.session() as conn:
        name = conn.execute("SELECT name FROM sources WHERE id = ?", (source_id,)).fetchone()["name"]
    return manager.submit("sync_source", name, {"source_id": source_id})


@app.get("/add")
def add_page(request: Request):
    return render(request, "add.html", "add")


@app.post("/add")
def add_submit(request: Request, links: str = Form(""), subscribe: str = Form("")):
    added, invalid, unsupported = 0, [], []
    for line in [l.strip() for l in links.splitlines() if l.strip()]:
        parsed = spotify_client.parse_link(line)
        if parsed is None:
            invalid.append(line)
            continue
        kind, sid = parsed
        if kind == "artist":
            unsupported.append(line)
            continue
        source_id = _ensure_source(kind, sid, bool(subscribe) and kind in ("playlist", "liked"))
        _enqueue_source(source_id)
        added += 1
    if added:
        flash(request, f"{added} Link(s) zur Warteschlange hinzugefügt.")
    if invalid:
        flash(request, "Nicht erkannt: " + ", ".join(invalid[:5]), "error")
    if unsupported:
        flash(request, "Künstler-Links werden nicht unterstützt (bitte Alben einzeln hinzufügen).", "error")
    return redirect("/" if added else "/add")


@app.get("/sources")
def sources_page(request: Request):
    with db.session() as conn:
        sources = conn.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM source_tracks st WHERE st.source_id = s.id) AS track_count "
            "FROM sources s ORDER BY s.subscribed DESC, s.kind = 'liked' DESC, s.name COLLATE NOCASE").fetchall()
    has_liked = any(s["kind"] == "liked" for s in sources)
    return render(request, "sources.html", "sources", sources=sources, has_liked=has_liked,
                  interval=settings.get("sync_interval_minutes"))


@app.post("/sources/add")
def sources_add(request: Request, kind: str = Form(...), spotify_id: str = Form(...), subscribe: str = Form("1")):
    if kind not in ("liked", "playlist", "album", "track"):
        raise HTTPException(400)
    source_id = _ensure_source(kind, spotify_id, bool(subscribe))
    _enqueue_source(source_id)
    flash(request, "Hinzugefügt und Abgleich gestartet.")
    return redirect("/sources")


@app.post("/sources/{source_id}/toggle")
def sources_toggle(request: Request, source_id: int):
    with db.session() as conn:
        conn.execute("UPDATE sources SET subscribed = 1 - subscribed WHERE id = ?", (source_id,))
    return redirect("/sources")


@app.post("/sources/{source_id}/sync")
def sources_sync(request: Request, source_id: int):
    job_id = _enqueue_source(source_id)
    return redirect(f"/jobs/{job_id}")


@app.post("/sources/{source_id}/delete")
def sources_delete(request: Request, source_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    flash(request, "Quelle entfernt. Bereits heruntergeladene Songs bleiben erhalten.")
    return redirect("/sources")


@app.get("/api/spotify/playlists")
def api_playlists():
    try:
        sp = spotify_client.client()
        playlists = spotify_client.list_user_playlists(sp)
    except spotify_client.SpotifyAuthRequired as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    with db.session() as conn:
        known = {r["spotify_id"]: r["subscribed"] for r in conn.execute("SELECT spotify_id, subscribed FROM sources WHERE kind = 'playlist'")}
    for pl in playlists:
        pl["state"] = "subscribed" if known.get(pl["id"]) else ("known" if pl["id"] in known else "")
    return {"playlists": playlists}


# --- library explorer ---------------------------------------------------------------------------------

@app.get("/library")
def library_page(request: Request, path: str = ""):
    try:
        view = explorer.listing(path)
    except (ValueError, FileNotFoundError):
        flash(request, "Ordner nicht gefunden.", "error")
        return redirect("/library")
    return render(request, "library.html", "library", view=view, tree=explorer.tree())


@app.get("/cover")
def cover(path: str = ""):
    try:
        directory = library.safe_abs(path)
    except ValueError:
        raise HTTPException(404)
    found = library.find_cover(directory) if directory.is_dir() else None
    if not found:
        raise HTTPException(404)
    return FileResponse(found, headers={"Cache-Control": "max-age=3600"})


@app.get("/media")
def media(path: str):
    try:
        target = library.safe_abs(path)
    except ValueError:
        raise HTTPException(404)
    if not target.is_file() or target.suffix.lower() not in (".mp3", ".opus", ".flac", ".ogg", ".m4a"):
        raise HTTPException(404)
    media_type = {".mp3": "audio/mpeg", ".opus": "audio/ogg", ".ogg": "audio/ogg",
                  ".flac": "audio/flac", ".m4a": "audio/mp4"}[target.suffix.lower()]
    return FileResponse(target, media_type=media_type)


# --- CD import ----------------------------------------------------------------------------------------------

@app.get("/cd")
def cd_page(request: Request, album: str = ""):
    return render(request, "cd_list.html", "cd", imports=cd_import.list_imports(), forced_album=album,
                  cd_format=settings.get("cd_format"), bitrate=settings.get("cd_opus_bitrate"))


@app.post("/api/cd")
def api_cd_create():
    return {"id": cd_import.create_import()}


@app.post("/api/cd/{import_id}/file")
def api_cd_file(import_id: str, file: UploadFile = File(...)):
    try:
        stored = cd_import.save_upload(import_id, file.filename or "", file.file)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404)
    return {"stored": stored}


@app.post("/api/cd/{import_id}/analyze")
def api_cd_analyze(import_id: str, album: str = Form("")):
    forced = None
    if album:
        parsed = spotify_client.parse_link(album)
        forced = parsed[1] if parsed and parsed[0] == "album" else None
    try:
        cd_import.analyze(import_id, forced)
    except (ValueError, FileNotFoundError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"url": f"/cd/{import_id}"}


@app.get("/cd/{import_id}")
def cd_review(request: Request, import_id: str):
    record = cd_import.get_import(import_id)
    if record is None:
        raise HTTPException(404)
    if record["analysis"] is None:
        flash(request, "Dieser Import wurde noch nicht analysiert.", "error")
        return redirect("/cd")
    return render(request, "cd_review.html", "cd", rec=record, a=record["analysis"],
                  cd_format=settings.get("cd_format"), bitrate=settings.get("cd_opus_bitrate"))


@app.get("/cd/{import_id}/localcover")
def cd_local_cover(import_id: str):
    record = cd_import.get_import(import_id)
    if record is None or record["analysis"] is None:
        raise HTTPException(404)
    data = cd_import.local_cover_bytes(import_id, record["analysis"]["files"])
    if not data:
        raise HTTPException(404)
    return Response(data, media_type=image_mime(data))


@app.post("/cd/{import_id}/album")
def cd_change_album(request: Request, import_id: str, album: str = Form(...)):
    parsed = spotify_client.parse_link(album)
    if album == "none":
        forced = None
    elif parsed and parsed[0] == "album":
        forced = parsed[1]
    elif len(album) == 22 and album.isalnum():
        forced = album
    else:
        flash(request, "Bitte einen Spotify-Album-Link einfügen.", "error")
        return redirect(f"/cd/{import_id}")
    try:
        if forced is None:
            _analyze_without_spotify(import_id)
        else:
            cd_import.analyze(import_id, forced)
    except Exception as e:
        flash(request, f"Analyse fehlgeschlagen: {e}", "error")
    return redirect(f"/cd/{import_id}")


def _analyze_without_spotify(import_id: str):
    record = cd_import.get_import(import_id)
    analysis = record["analysis"]
    analysis.update(album=None, spotify_tracks=[], mapping=[{"spotify_id": None, "confidence": 0.0, "via": None}
                                                             for _ in analysis["files"]])
    analysis["library"] = cd_import.inspect_library(None, [], analysis["mapping"])
    analysis["cover_source"] = cd_import.cover_source(import_id, None, analysis["files"], analysis["cd"])
    with db.session() as conn:
        conn.execute("UPDATE cd_imports SET analysis = ? WHERE id = ?", (json.dumps(analysis), import_id))


@app.post("/cd/{import_id}/apply")
async def cd_apply(request: Request, import_id: str):
    form = await request.form()
    record = await run_in_threadpool(cd_import.get_import, import_id)
    if record is None or record["analysis"] is None:
        raise HTTPException(404)
    files = record["analysis"]["files"]
    valid_ids = {t["spotify_id"] for t in record["analysis"]["spotify_tracks"]}
    decisions: dict[str, str] = {}
    for i in range(len(files)):
        choice = str(form.get(f"map_{i}", "skip"))
        decisions[str(i)] = choice if choice in valid_ids or choice in ("bonus", "skip") else "skip"
    chosen = [c for c in decisions.values() if c not in ("bonus", "skip")]
    if len(chosen) != len(set(chosen)):
        flash(request, "Ein Spotify-Song ist mehreren Dateien zugeordnet. Bitte korrigieren.", "error")
        return redirect(f"/cd/{import_id}")
    if all(c == "skip" for c in decisions.values()):
        flash(request, "Es ist keine Datei zum Import ausgewählt.", "error")
        return redirect(f"/cd/{import_id}")
    title = record["label"] or import_id
    job_id = manager.submit("cd_import", title, {"import_id": import_id, "decisions": decisions}, dedupe=False)
    with db.session() as conn:
        conn.execute("UPDATE cd_imports SET status = 'queued', job_id = ? WHERE id = ?", (job_id, import_id))
    return redirect(f"/jobs/{job_id}")


@app.post("/cd/{import_id}/delete")
def cd_delete(request: Request, import_id: str):
    try:
        cd_import.delete_import(import_id)
    except ValueError:
        raise HTTPException(404)
    flash(request, "Import verworfen.")
    return redirect("/cd")


# --- issues & cleanup ----------------------------------------------------------------------------------------

@app.get("/issues")
def issues_page(request: Request, category: str = ""):
    with db.session() as conn:
        counts = {r["category"]: r["n"] for r in conn.execute(
            "SELECT category, COUNT(*) AS n FROM issues WHERE resolved = 0 GROUP BY category")}
        if category:
            rows = conn.execute("SELECT * FROM issues WHERE resolved = 0 AND category = ? ORDER BY updated_at DESC LIMIT 500",
                                (category,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM issues WHERE resolved = 0 AND category != 'LYRICS' "
                                "ORDER BY updated_at DESC LIMIT 500").fetchall()
        overrides = {r["spotify_id"]: r["youtube_url"] for r in conn.execute("SELECT * FROM overrides")}
    return render(request, "issues.html", "issues", issues=rows, counts=counts, category=category, overrides=overrides)


@app.post("/issues/{issue_id}/resolve")
def issue_resolve(request: Request, issue_id: int, category: str = Form("")):
    with db.session() as conn:
        conn.execute("UPDATE issues SET resolved = 1, updated_at = ? WHERE id = ?", (db.now_iso(), issue_id))
    return redirect(f"/issues?category={quote(category)}")


@app.post("/issues/resolve-category")
def issue_resolve_category(request: Request, category: str = Form(...)):
    with db.session() as conn:
        n = conn.execute("UPDATE issues SET resolved = 1, updated_at = ? WHERE resolved = 0 AND category = ?",
                         (db.now_iso(), category)).rowcount
    flash(request, f"{n} Einträge als erledigt markiert.")
    return redirect("/issues")


@app.post("/issues/{issue_id}/override")
def issue_override(request: Request, issue_id: int, youtube_url: str = Form(...), category: str = Form("")):
    youtube_url = youtube_url.strip()
    if not youtube_url.startswith(("https://www.youtube.com/", "https://youtube.com/", "https://music.youtube.com/",
                                   "https://youtu.be/", "https://m.youtube.com/")):
        flash(request, "Bitte einen YouTube- oder YouTube-Music-Link angeben.", "error")
        return redirect(f"/issues?category={quote(category)}")
    with db.session() as conn:
        issue = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if issue is None or not issue["spotify_id"]:
            raise HTTPException(404)
        conn.execute("INSERT OR REPLACE INTO overrides (spotify_id, youtube_url, created_at) VALUES (?, ?, ?)",
                     (issue["spotify_id"], youtube_url, db.now_iso()))
    job_id = manager.submit("retry_track", f"{issue['artist']} – {issue['title']}", {"spotify_id": issue["spotify_id"]})
    flash(request, "YouTube-Link gespeichert, Song wird neu geladen.")
    return redirect(f"/jobs/{job_id}")


@app.get("/cleanup")
def cleanup_page(request: Request):
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM tracks WHERE removal_state = 'suggested' ORDER BY artist, album, track_number").fetchall()
    return render(request, "cleanup.html", "cleanup", tracks=rows)


@app.post("/cleanup/{track_id}/delete")
def cleanup_delete(request: Request, track_id: str):
    pipeline.delete_track(track_id)
    explorer.invalidate()
    if settings.get("navidrome_rescan") and config.navidrome_configured():
        services.navidrome_start_scan()
    flash(request, "Song gelöscht.")
    return redirect("/cleanup")


@app.post("/cleanup/{track_id}/keep")
def cleanup_keep(request: Request, track_id: str):
    with db.session() as conn:
        conn.execute("UPDATE tracks SET removal_state = 'kept' WHERE spotify_id = ?", (track_id,))
    flash(request, "Song wird behalten und nicht mehr vorgeschlagen.")
    return redirect("/cleanup")


@app.post("/cleanup/delete-all")
def cleanup_delete_all(request: Request):
    with db.session() as conn:
        ids = [r["spotify_id"] for r in conn.execute("SELECT spotify_id FROM tracks WHERE removal_state = 'suggested'")]
    for track_id in ids:
        pipeline.delete_track(track_id)
    explorer.invalidate()
    if ids and settings.get("navidrome_rescan") and config.navidrome_configured():
        services.navidrome_start_scan()
    flash(request, f"{len(ids)} Songs gelöscht.")
    return redirect("/cleanup")


# --- library check ----------------------------------------------------------------------------------------------

def _active_job(kind: str) -> int | None:
    with db.session() as conn:
        row = conn.execute("SELECT id FROM jobs WHERE kind = ? AND status IN ('queued', 'running') ORDER BY id LIMIT 1",
                           (kind,)).fetchone()
    return row["id"] if row else None


@app.get("/check")
def check_page(request: Request):
    return render(request, "check.html", "check", overview=library_check.overview(),
                  mismatches=library_check.results("mismatch"), no_match=library_check.results("no_match"),
                  rejected=library_check.results("rejected"), check_job=_active_job(library_check.CHECK_JOB),
                  reload_job=_active_job(library_check.RELOAD_JOB))


@app.post("/check/start")
def check_start(request: Request):
    job_id = manager.submit(library_check.CHECK_JOB, "Songs von YouTube")
    return redirect(f"/jobs/{job_id}")


async def _picks(request: Request) -> list[tuple[str, str]]:
    # One checkbox per track; Starlette's default limit of 1000 fields is too low for "select all".
    form = await request.form(max_fields=100_000)
    return [(track_id, url) for track_id, _, url in (str(p).partition("|") for p in form.getlist("pick")) if url]


@app.post("/check/reload")
async def check_reload(request: Request):
    picks = await _picks(request)
    if not picks:
        flash(request, "Es ist kein Song ausgewählt.", "error")
        return redirect("/check")
    title = "1 bestätigter Song" if len(picks) == 1 else f"{len(picks)} bestätigte Songs"
    job_id = await run_in_threadpool(manager.submit, library_check.RELOAD_JOB, title, {"picks": picks})
    return redirect(f"/jobs/{job_id}")


@app.post("/check/reject")
async def check_reject(request: Request):
    picks = await _picks(request)
    if not picks:
        flash(request, "Es ist kein Song ausgewählt.", "error")
        return redirect("/check")
    count = await run_in_threadpool(library_check.reject, picks)
    flash(request, f"{count} Vorschläge abgelehnt. Sie werden nicht erneut gemeldet." if count != 1
          else "Vorschlag abgelehnt. Er wird nicht erneut gemeldet.")
    return redirect("/check")


@app.post("/check/{track_id}/restore")
def check_restore(request: Request, track_id: str):
    library_check.restore(track_id)
    flash(request, "Ablehnung zurückgenommen.")
    return redirect("/check")


# --- settings & spotify -----------------------------------------------------------------------------------------

@app.get("/settings")
def settings_page(request: Request):
    return render(request, "settings.html", "settings", s=settings.all_settings(), choices=settings.CHOICES,
                  navidrome=config.navidrome_configured(), navidrome_url=config.NAVIDROME_URL,
                  music_dir=config.MUSIC_DIR, data_dir=config.DATA_DIR, username=auth.username())


@app.post("/settings")
async def settings_submit(request: Request):
    form = await request.form()
    try:
        await run_in_threadpool(settings.update, dict(form))
        flash(request, "Einstellungen gespeichert.")
    except ValueError as e:
        flash(request, f"Ungültiger Wert: {e}", "error")
    return redirect("/settings")


@app.post("/settings/navidrome-test")
def settings_navidrome_test(request: Request):
    if services.navidrome_ping():
        flash(request, "Navidrome ist erreichbar und die Zugangsdaten stimmen.")
    else:
        flash(request, "Navidrome nicht erreichbar oder Zugangsdaten falsch (siehe .env).", "error")
    return redirect("/settings")


@app.post("/settings/password")
def settings_password(request: Request, current: str = Form(...), username: str = Form(...),
                      password: str = Form(...), password2: str = Form(...)):
    if not auth.check_login(auth.username(), current):
        flash(request, "Aktuelles Passwort ist falsch.", "error")
    elif len(username.strip()) < 2 or len(password) < 8 or password != password2:
        flash(request, "Benutzername mindestens 2 Zeichen, Passwort mindestens 8 Zeichen, beide gleich.", "error")
    else:
        auth.set_credentials(username, password)
        request.session.update(user=username.strip(), ver=auth.session_version())
        flash(request, "Zugangsdaten geändert. Andere angemeldete Browser wurden abgemeldet.")
    return redirect("/settings")


@app.get("/spotify")
def spotify_page(request: Request):
    configured = spotify_client.is_configured()
    logged_in = spotify_client.is_authenticated()
    user_name = None
    if logged_in:
        try:
            user_name = spotify_client.current_user_name(spotify_client.client())
        except Exception as e:
            log.warning(f"Could not read Spotify profile: {e}")
    return render(request, "spotify.html", "spotify", configured=configured, logged_in=logged_in, user_name=user_name,
                  authorize_url=spotify_client.get_authorize_url() if configured else None,
                  redirect_uri=config.SPOTIFY_REDIRECT_URI)


@app.post("/spotify")
def spotify_login(request: Request, redirected_url: str = Form(...)):
    try:
        spotify_client.complete_login(redirected_url)
        flash(request, "Spotify-Anmeldung erfolgreich.")
    except Exception as e:
        flash(request, f"Anmeldung fehlgeschlagen: {e}", "error")
    return redirect("/spotify")


@app.post("/spotify/logout")
def spotify_logout(request: Request):
    spotify_client.logout()
    flash(request, "Spotify-Token gelöscht.")
    return redirect("/spotify")
