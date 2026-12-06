"""Admin routes: queue review, filing, rejection, undo."""
from __future__ import annotations

from flask import Flask, abort, make_response, redirect, render_template, request, send_file, url_for

from . import notify
from .config import Config
from .filing import (Classification, TrackEdit, allowed_types, FilingError, apply_plan, build_plan, existing_artists, existing_authors,
                     existing_shows, next_episode, show_exists, undo_filing, video_folders)
from .usage import disk_usage, human
from .media import QueueItem, UploadRejected, get_item, list_items, reject

TYPES = [("show", "Show episode"), ("movie", "Movie"), ("video", "Video"), ("music", "Music"),
         ("audiobook", "Audiobook"), ("book", "Book")]
TYPE_NAMES = {name for name, _ in TYPES}


def _int(value: str | None) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise FilingError(f"Not a whole number: {value!r}") from exc


def _season_arg(value: str | None) -> int:
    """Season for suggestions only: blank or junk falls back to 1."""
    try:
        season = _int(value)
    except FilingError:
        return 1
    return 1 if season is None or season < 0 else season


def _year_arg(value: str | None) -> int | None:
    try:
        return _int(value)
    except FilingError:
        return None


def register(app: Flask, cfg: Config) -> None:
    db, write_lock = app.db, app.write_lock

    @app.before_request
    def admin_only():
        if request.endpoint in ADMIN_ENDPOINTS:
            app.require_admin()

    def queued_item(item_id: str) -> QueueItem:
        item = get_item(db(), item_id)
        if item is None or item.state != "queued":
            abort(404)
        return item

    def field_context(item: QueueItem, kind: str) -> dict:
        if item.album:
            return {"item": item, "kind": "album", "album": item.album, "artists": existing_artists(cfg),
                    "naming": cfg.music_naming}
        kind = kind if kind in allowed_types(item.kind) else item.suggestion.type
        s = item.suggestion
        ctx = {"item": item, "kind": kind, "title": s.title or item.path.stem, "year": s.year}
        if kind == "show":
            shows = existing_shows(cfg, db())
            name = _match_show(s.show, shows)
            season = s.season if s.season is not None else 1
            ctx.update(show=name, shows=shows, season=season,
                       next_episode=s.episode or next_episode(cfg, db(), name, season) if name else 1,
                       new_show=not show_exists(cfg, db(), name) if name else True, show_year=s.year)
        elif kind == "music":
            ctx.update(artists=existing_artists(cfg), artist=s.artist, album=s.album, track=s.track)
        elif kind in ("audiobook", "book"):
            ctx.update(authors=existing_authors(cfg, kind), author=s.author)
        elif kind == "video":
            ctx.update(folders=video_folders(cfg), videos_prefix=cfg.videos_dir.name)
        return ctx

    def from_form(item: QueueItem) -> Classification:
        form = request.form
        kind = form.get("type", "")
        if kind not in TYPE_NAMES:
            raise FilingError("Choose a type.")
        text = lambda key: (form.get(key) or "").strip() or None
        if item.album:
            count = min(_int(form.get("track_count")) or 0, 1000)
            tracks = [TrackEdit(rel=(form.get(f"rel-{i}") or ""), disc=_int(form.get(f"disc-{i}")),
                                track=_int(form.get(f"track-{i}")), title=(form.get(f"title-{i}") or "").strip(),
                                artist=text(f"tartist-{i}")) for i in range(count)]
            return Classification(type="music", artist=text("artist"), album=text("album"),
                                  year=_int(form.get("year")), medium=text("medium"), tracks=tracks)
        return Classification(
            type=kind, title=(form.get("title") or item.title).strip(), year=_int(form.get("year")),
            show=text("show"), season=_int(form.get("season")) if form.get("season") else 1,
            episode=_int(form.get("episode")), show_plot=text("show_plot"), show_year=_int(form.get("show_year")),
            name=text("name"), folder=text("folder"), artist=text("artist"), album=text("album"),
            track=_int(form.get("track")), author=text("author"))

    def run_plan(item: QueueItem, apply: bool):
        """Shared preview and file handler; htmx swaps the returned fragment."""
        try:
            pairs = [(item, from_form(item))]
            with write_lock:
                plan = build_plan(cfg, db(), pairs)
                if apply and plan.ok and not cfg.dry_run:
                    apply_plan(cfg, db(), plan)
                    notify.spawn(notify.notify_added, cfg, plan)
                    response = make_response(render_template("_filed_notice.html", plan=plan))
                    response.headers["HX-Retarget"] = f"#card-{item.item_id}"
                    response.headers["HX-Reswap"] = "outerHTML"
                    return response
        except FilingError as exc:
            return render_template("_plan.html", plan=None, errors=[str(exc)], applied=False,
                                   requested=apply, dry_run=cfg.dry_run)
        return render_template("_plan.html", plan=plan, errors=plan.errors, applied=False,
                               requested=apply, dry_run=cfg.dry_run)

    @app.get("/queue")
    def queue():
        return render_template("queue.html", items=list_items(db(), "queued"), types=TYPES,
                               usage=disk_usage(db()), human=human,
                               allowed_types=allowed_types, field_context=field_context)

    @app.get("/item/<item_id>/fields")
    def fields(item_id: str):
        return render_template("_fields_inner.html",
                               ctx=field_context(queued_item(item_id), request.args.get("type", "")))

    @app.get("/item/<item_id>/episode")
    def episode_field(item_id: str):
        """Re-suggest the episode number, and ask for a year if the show is new."""
        item = queued_item(item_id)
        show = (request.args.get("show") or "").strip() or item.suggestion.show
        season = _season_arg(request.args.get("season"))
        return render_template("_episode.html", item=item,
                               next_episode=next_episode(cfg, db(), show, season) if show else 1,
                               new_show=not show_exists(cfg, db(), show) if show else True,
                               show_year=_year_arg(request.args.get("show_year")) or item.year)

    @app.get("/thumb/<item_id>")
    def thumb(item_id: str):
        item = queued_item(item_id)
        if not item.thumb:
            abort(404)
        return send_file(item.thumb, max_age=3600)

    @app.get("/item/<item_id>/stream")
    @app.get("/item/<item_id>/stream/<int:track>")
    def stream(item_id: str, track: int | None = None):
        """Serve a queued file to the browser's own player. send_file answers Range requests, so seeking works."""
        item = queued_item(item_id)
        if item.album:
            if track is None or not 0 <= track < len(item.album.tracks):
                abort(404)
            path = item.path / item.album.tracks[track].rel
        elif item.kind in ("video", "audio") and track is None:
            path = item.path
        else:
            abort(404)
        if not path.is_file():
            abort(404)
        response = send_file(path, conditional=True, max_age=0)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/item/<item_id>/preview")
    def preview(item_id: str):
        return run_plan(queued_item(item_id), False)

    @app.post("/item/<item_id>/file")
    def file_item(item_id: str):
        return run_plan(queued_item(item_id), True)

    def reject_error(message: str):
        """htmx does not swap 4xx responses, so a refusal is a 200 whose fragment lands in the card's result box."""
        return render_template("_plan.html", plan=None, errors=[message], applied=False, requested=False,
                               dry_run=cfg.dry_run, what="rejected")

    @app.post("/item/<item_id>/reject")
    def reject_item(item_id: str):
        item = queued_item(item_id)
        reason = (request.form.get("reason") or "").strip()
        if not reason:
            return reject_error("Give a reason; the uploader will see it.")
        if cfg.dry_run:
            return reject_error("Dry-run mode is on, so nothing was rejected. Set DRY_RUN=0 to allow rejecting.")
        try:
            with write_lock:
                reject(cfg, db(), item.item_id, reason)
        except UploadRejected as exc:
            return reject_error(str(exc))
        response = make_response('<div class="filed-notice" role="status">Rejected and deleted. '
                                 'The uploader can see your reason under My uploads.</div>')
        response.headers["HX-Retarget"] = f"#card-{item.item_id}"
        response.headers["HX-Reswap"] = "outerHTML"
        return response

    def filed_rows():
        return db().execute(
            "SELECT f.*, s.name AS show_name FROM filings f LEFT JOIN shows s ON s.id = f.show_id"
            " ORDER BY f.filed_at DESC, f.item_id").fetchall()

    @app.get("/filed")
    def filed():
        return render_template("filed.html", rows=filed_rows(), error=None, kept=None)

    @app.post("/filed/<item_id>/undo")
    def undo(item_id: str):
        error, kept = None, None
        if cfg.dry_run:
            error = "Dry-run mode is on, so nothing was undone."
        else:
            try:
                with write_lock:
                    kept = undo_filing(cfg, db(), item_id)
            except FilingError as exc:
                error = str(exc)
        if not error and request.form.get("then") == "reclassify":
            return redirect(url_for("queue") + f"#card-{item_id}", code=303)
        return render_template("filed.html", rows=filed_rows(), error=error, kept=kept)


ADMIN_ENDPOINTS = {"queue", "fields", "episode_field", "thumb", "stream", "preview", "file_item", "reject_item",
                   "filed", "undo"}


def _match_show(name: str, shows: list[str]) -> str:
    """Prefer an existing show folder such as 'Vsauce (2015)' over a bare name."""
    import re
    if not name:
        return ""
    pattern = re.compile(re.escape(name) + r"( \(\d{4}\))?", re.I)
    return next((show for show in shows if pattern.fullmatch(show)), name)
