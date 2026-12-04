#!/usr/bin/env python3
"""
serve.py - podcast feed + audio server for locally-narrated audiobooks.

Scans ~/Dev/audiobooks for book directories (each containing book.mp3), builds
a podcast feed with per-chapter markers, and serves both the feed and the MP3
files over HTTP. Add the feed URL on your iPhone to listen.

Usage:
    serve.py [--port 8000] [--host 0.0.0.0]

On iPhone: add feed http://<mac-lan-ip>:8000/feed.xml to an audiobook player
(Stitcher, Apple Podcasts, Podcast Addict, etc.). Chapters come from the
book.mp3 marker track.
"""
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.abspath(__file__))
_PARENT = _os.path.dirname(_ROOT)
for _p in (_ROOT, _PARENT, _os.path.join(_PARENT, 'core'), _os.path.join(_PARENT, 'tts')):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

import json
import http.server
import socketserver
import socket
import threading
import xml.etree.ElementTree as ET
from xml.dom import minidom
import argparse
import datetime
import os
import pathlib
import urllib.parse
import time
import shutil
import re
import sys
from queue import Queue, Full, Empty

import socketio
import tts_settings as ts

# Socket.io server (no HTTP wrapper: the client is served locally and speaks
# raw WebSocket, so no engineio WSGI mount is needed).
sio = socketio.Server(async_mode="threading", cors_allowed_origins="*")
SIO_SCOPE = {}  # sid -> set of subscribed scopes, guarded by SIO_LOCK
SIO_LOCK = threading.Lock()


_PUSH_MUTE = {}   # book name -> monotonic deadline while app-driven saves land


def mute_watch_push(book, seconds=2.5):
    """Suppress watcher pushes for one book (the app already re-rendered)."""
    _PUSH_MUTE[book] = time.monotonic() + seconds


def push_library_update(kind="library", book=None):
    """Emit a targeted 'library-changed' event to socket clients."""
    if kind == "book" and book:
        until = _PUSH_MUTE.get(book)
        if until and time.monotonic() < until:
            return   # our own save; the UI already re-rendered
    try:
        sio.emit("library-changed", {"kind": kind, "book": book})
    except Exception as e:
        print(f"[sio] emit failed: {e}", file=sys.stderr)


class LibraryWatcher(threading.Thread):
    """Watch library/ with watchdog; broadcast targeted events.

    Each burst is classified by the changed paths:
      - paths under Inbox/**          -> kind "inbox"
      - paths matching chapter_/seg_/book.(mp3|m4b)/cover/manifest
                                      -> kind "book" (single book dir)
      - anything else (dirs added/removed, meta) -> kind "library"
    Clients subscribe to what they render: UI imports panel -> inbox,
    books list -> library, narration progress -> book:<name>.
    Emitted as ('library-changed', {kind, book?, reason}).
    """

    QUIET = 0.75
    BOOK_FILE_RE = re.compile(
        r"(^|/)(chapter_\d+|seg_\d+(_pause)?)(/|\.|$)|/(book\.(mp3|m4b)|cover\.jpg|manifest\.json|book\.json)$|\.voice_profile\.json$")

    def __init__(self):
        super().__init__(name="library-watcher", daemon=True)
        self._cv = threading.Condition()
        self._events = []   # [(kind, book)] pending in this burst

    def nudge(self, kind, book=None):
        with self._cv:
            self._events.append((kind, book))
            self._cv.notify()

    def run(self):
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler

        watcher_thread = self

        class _H(FileSystemEventHandler):
            def on_any_event(self, event):
                src = getattr(event, "src_path", "") or ""
                rel = str(src).replace(str(BOOKS_DIR), "", 1).lstrip("/")
                parts = [p for p in rel.split("/") if p]
                if parts and parts[0] == "Inbox":
                    watcher_thread.nudge("inbox", None)
                elif len(parts) >= 2 and watcher_thread.BOOK_FILE_RE.search(rel):
                    watcher_thread.nudge("book", parts[0])
                elif len(parts) == 1:
                    watcher_thread.nudge("library", parts[0])
                else:
                    watcher_thread.nudge("structure", None)

        handler = _H()
        obs = Observer(timeout=5)
        obs.schedule(handler, str(BOOKS_DIR), recursive=True)
        obs.daemon_threads = True
        obs.start()
        print(f"[lib-watcher] watching {BOOKS_DIR} recursively")
        # coalescing loop: collapse quiet bursts to a deduped (kind, book) set
        while True:
            with self._cv:
                if not self._events:
                    self._cv.wait(timeout=2.0)
                if not self._events:
                    continue
                batch, self._events = self._events, []
            # keep collecting until QUIET seconds pass with no new events
            while True:
                with self._cv:
                    if not self._events:
                        self._cv.wait(timeout=self.QUIET)
                        if not self._events:
                            break
                        batch.extend(self._events)
                        self._events = []
                    else:
                        batch.extend(self._events)
                        self._events = []
            for key in dict.fromkeys(batch):   # dedupe, preserve order
                push_library_update(*key)

ROOT = pathlib.Path(__file__).resolve().parent.parent  # repo root (server/ is one level down)
BOOKS_DIR = ROOT / "library"   # audiobook dirs live here
SETTINGS_DIR = ROOT / "settings"
STATICS_DIR = ROOT / "static"

# EPUB drop box. Books dropped here (any *.epub) are auto-built into a
# top-level book dir by the watcher below. Success -> moved to .dropped/.
# Failures -> moved to .dropped/<name>.error so a bad file never loops.
INBOX_DIR = BOOKS_DIR / "Inbox"
AWAITING_DIR = INBOX_DIR / ".awaiting"   # epubs held for voice-profile choice
INBOX_DROPPED = INBOX_DIR / ".dropped"
INBOX_POLL_SECONDS = 60

PORT = 8000

# Files serve per book dir: prefer .m4b/.m4a (real chapters + cover)
# over .mp3. .m4b/.m4a are audio/mp4; .mp3 is audio/mpeg.
AUDIO_EXTS = (".m4b", ".m4a", ".mp3")
AUDIO_MIME = {".mp3": "audio/mpeg", ".m4b": "audio/mp4", ".m4a": "audio/mp4"}


def mp3_duration(path):
    import subprocess
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True)
        return float(r.stdout.strip())
    except Exception:
        return 0


def _book_status(entry, in_progress):
    """listening | ready (parsed, no audio yet, awaiting start) | narrating.

    The RENDERING marker file (written by render_book at start, removed at
    end) is authoritative for "narrating" — the old heuristics (no audio +
    narrated flag) misreport whenever a render is in flight.
    """
    if (entry / "RENDERING").is_file():
        # Self-heal: a killed serve process leaves the marker orphaned; a
        # UI Stop against that state looks permanently broken. If no rebook
        # thread for this book is alive in THIS process, the marker is a
        # leftover — clear it and report the real state.
        if not _render_running(entry.name):
            (entry / "RENDERING").unlink(missing_ok=True)
            (entry / "STOP").unlink(missing_ok=True)
        else:
            return "narrating"
    if not in_progress:
        return "listening"
    if (entry / "manifest.json").is_file():
        try:
            flags = [e.name for e in entry.glob("REDO")]
            if not flags and not json.loads(
                    (entry / "book_meta.json").read_text()).get("narrated", False):
                return "ready"
        except Exception:
            pass
    return "narrating"


def list_books():
    """Return list of book dicts sorted by name.

    Each book dir holds one audio file (book.m4b, book.m4a, or book.mp3).
    Prefer the rich versions (.m4b/.m4a have chapter markers + cover).
    """
    books = []
    if not BOOKS_DIR.is_dir():
        return books
    for entry in sorted(BOOKS_DIR.iterdir()):
        if not entry.is_dir():
            continue
        audio = None
        ext = None
        for candidate_ext in AUDIO_EXTS:
            candidate = entry / f"book{candidate_ext}"
            if candidate.is_file():
                audio, ext = candidate, candidate_ext
                break
        in_progress = False
        if audio is None:
            if not (entry / "manifest.json").is_file():
                continue
            in_progress = True
            title_candidate = resolve_title(entry)
        title = resolve_title(entry)
        dur = mp3_duration(audio) if audio else 0
        book_meta = resolve_book_meta(entry)
        cover = entry / "cover.jpg"
        books.append({
            "name": entry.name,
            "title": title,
            "path": audio.name if audio else None,
            "ext": ext,
            "mime": AUDIO_MIME[ext] if ext else None,
            "cover": (f"/{entry.name}/cover.jpg?v={int(cover.stat().st_mtime)}"
                      if cover and cover.is_file() else None),
            "date": book_meta.get("date"),
            "author": (book_meta.get("author") or "").strip(),
            "voiceProfile": book_meta.get("voice_profile") or None,
            "profiles": book_meta.get("profiles") or [],
            "renderMode": book_meta.get("render_mode") or "full",
            "chapterSpacing": book_meta.get("chapter_spacing", 0.8),
            "size": audio.stat().st_size if audio else 0,
            "status": _book_status(entry, in_progress),
            "chapterCount": (json.loads((entry / "manifest.json").read_text()).__len__()
                             if (entry / "manifest.json").is_file() else None),
            "added": __import__("datetime").datetime.fromtimestamp(
                entry.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "duration": dur,
        })
    return books


def get_lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def resolve_book_meta(book_dir):
    """Load {title, date, author, profiles, voice_profile} from book_meta.json."""
    meta = {}
    p = book_dir / "book_meta.json"
    if p.is_file():
        try:
            data = json.loads(p.read_text())
            for k in ("title", "date", "author", "profiles",
                      "voice_profile", "render_mode"):
                if data.get(k):
                    meta[k] = data[k]
            if "chapter_spacing" in data:
                try:
                    meta["chapter_spacing"] = float(data["chapter_spacing"])
                except (TypeError, ValueError):
                    pass
        except Exception:
            pass
    return meta


PROFILES_FILE = SETTINGS_DIR / "profiles.json"
SETTINGS_ROUTES_ENABLED = True


def load_profiles():
    """Load profiles.json -> {slug: {name, voice}}; {} if absent."""
    if PROFILES_FILE.is_file():
        try:
            return json.loads(PROFILES_FILE.read_text())
        except Exception:
            pass
    return {}


def resolve_title(book_dir):
    """Load the book title from book_meta.json if present, else derive
    a readable title from the directory name."""
    meta = book_dir / "book_meta.json"
    if meta.is_file():
        try:
            data = json.loads(meta.read_text())
            title = data.get("title") or data.get("name")
            if title:
                return title
        except (ValueError, OSError):
            pass
    return book_dir.name.replace("-", " ").replace("_", " ").title()


def _entry(name, path, extra=None):
    """One file entry for inbox_state: name + size + mtime."""
    import os
    e = {"file": name, "size": os.path.getsize(path),
         "mtime": int(os.path.getmtime(path))}
    if extra:
        e.update(extra)
    return e


def inbox_state():
    """Everything sitting in the epub drop box, split by stage.

    Returns {"inbox": [...fresh epubs...], "staging": [...queued/in-flight...],
    "awaiting": [...held for voice-profile choice...],
    "dropped": [...finished: ok/error entries...]}.
    Error entries carry the archived message in "error".
    """
    staging_d = INBOX_DIR / ".staging"
    awaiting_d = AWAITING_DIR

    inbox = [_entry(p.name, p) for p in sorted(INBOX_DIR.iterdir())
             if p.is_file() and p.suffix.lower() == ".epub"]
    staging = [_entry(p.name, p) for p in sorted(staging_d.glob("*.epub"))] \
        if staging_d.is_dir() else []
    awaiting = [_entry(p.name, p) for p in sorted(awaiting_d.glob("*.epub"))] \
        if awaiting_d.is_dir() else []

    dropped = []
    if INBOX_DROPPED.is_dir():
        # Archive taxonomy per stem:
        #   "<stem>.epub.ok"      -> epub bytes, watcher success
        #   "<stem>.epub.error"   -> epub bytes, watcher failure (no message)
        #   "<stem>.error"        -> small text message, upload-path failure
        #   "<stem>.epub" (bare)  -> epub bytes, upload-path failure archive
        groups = {}
        for p in sorted(INBOX_DROPPED.iterdir()):
            n = p.name
            if not p.is_file() or n.startswith("."):
                continue
            if n.endswith(".epub.ok"):
                groups.setdefault(n[:-8], {})["ok_epub"] = p
            elif n.endswith(".epub.error"):
                groups.setdefault(n[:-11], {})["err_epub"] = p
            elif n.endswith(".error"):
                groups.setdefault(n[:-6], {})["err_msg"] = p
            elif n.lower().endswith(".epub"):
                groups.setdefault(n[:-5], {})["bare_epub"] = p
        for name, g in sorted(groups.items()):
            if "err_msg" in g:
                err = (g["err_msg"].read_text(
                    encoding="utf-8", errors="replace").strip() or None)
                status, size_p = "error", g["err_msg"]
            elif "err_epub" in g:
                status, err, size_p = "error", None, g["err_epub"]
            elif "bare_epub" in g:
                status, err, size_p = "error", None, g["bare_epub"]
            elif "ok_epub" in g:
                status, err, size_p = "ok", None, g["ok_epub"]
            else:
                continue
            dropped.append({"file": name, "status": status, "error": err,
                            "size": size_p.stat().st_size,
                            "mtime": int(size_p.stat().st_mtime)})

    return {"inbox": inbox, "staging": staging, "awaiting": awaiting,
            "dropped": dropped}


def mark_audio_stale(book_dir, chapters=None):
    """Flag affected chapters' audio as stale after a voice/text change.
    chapters=None marks all chapters with attributed speakers. Never
    deletes audio; render decides what to rebuild based on these."""
    import bookcast
    import time as _t
    try:
        book = bookcast.load_book(book_dir)
    except Exception as e:
        # unreadable store: bail out rather than persisting an empty
        # skeleton that would erase cast/lexicon/labels.
        print(f"[stale-mark] {book_dir.name}: load failed ({e}); skipped",
              file=sys.stderr)
        return 0
    if book is None:
        return 0
    ledger = book.setdefault("chapters", [])
    by_n = {c.get("n"): c for c in ledger if isinstance(c, dict)}
    seg_chs = {s.get("chapter") for s in book.get("segments", []) if s.get("speaker")}
    targets = chapters if chapters is not None else (seg_chs | set(by_n.keys()))
    now = _t.time()
    marked = 0
    for n in targets:
        if n is None:
            continue
        c = dict(by_n.get(n) or {})
        c["n"] = n
        c["audioStale"] = now
        for ch in ledger:
            if ch.get("n") == n:
                ch.update(c)
                break
        else:
            ledger.append(c)
        marked += 1
    bookcast.save_book(book_dir, book)
    return marked


def build_feed(host=None, port=None, profile=None):
    all_books = list_books()
    books = all_books
    title = "Book Llama"
    desc = "Audiobooks narrated locally with Book Llama"
    if profile is not None:
        books = [b for b in all_books if profile in b["profiles"]]
        pname = load_profiles().get(profile, {}).get("name", profile)
        title = f"Book Llama — {pname}"
        desc = f"{pname}'s audiobook feed"
    port = port or PORT
    host = host or get_lan_ip()

    nsmap = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
    rss = ET.Element("rss", {
        "version": "2.0",
        "xmlns:itunes": nsmap["itunes"],
    })
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = title
    ET.SubElement(channel, "link").text = f"http://{host}:{port}/"
    ET.SubElement(channel, "description").text = (
        "Audiobooks narrated locally with Ollama + lfm3-omni")
    ET.SubElement(channel, "language").text = "en-us"
    ET.SubElement(channel, "copyright").text = f"\u00a9 {datetime.date.today().year}"
    it_author = ET.SubElement(channel, "itunes:author")
    it_author.text = "Local Narrator"
    it_type = ET.SubElement(channel, "itunes:type")
    it_type.text = "episodic"
    it_summary = ET.SubElement(channel, "itunes:summary")
    it_summary.text = desc
    it_explicit = ET.SubElement(channel, "itunes:explicit")
    # Channel-level artwork (podcast cover shown in the app's library)
    img = ET.SubElement(channel, "itunes:image", {"href": f"http://{host}:{port}/podcast-cover.jpg"})
    it_explicit.text = "no"

    # Podcast apps order/filter on pubDate and itunes:episode; duplicate
    # episode numbers make Apple Podcasts treat later books as the same show.
    rendered = [b for b in books if b.get("path")]  # skip books still narrating
    for i, book in enumerate(rendered, start=1):
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = book["title"]
        pub_date = None
        if book.get("date"):
            d = book["date"]
            for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
                try:
                    pub_date = datetime.datetime.strptime(d, fmt)
                    break
                except ValueError:
                    continue
        if pub_date is None:
            pub_date = datetime.datetime.now(datetime.timezone.utc)
        ET.SubElement(item, "pubDate").text = pub_date.strftime(
            "%a, %d %b %Y %H:%M:%S GMT")
        desc_text = f"Audiobook: {book['title']}"
        if book.get("author"):
            desc_text = f"{book['title']} by {book['author']}"
        ET.SubElement(item, "description").text = desc_text
        if book.get("author"):
            ET.SubElement(item, "itunes:author").text = book["author"]
        name = book["name"]
        url = f"http://{host}:{port}/{name}/book{book['ext']}"
        ET.SubElement(item, "guid").text = url
        enc = ET.SubElement(item, "enclosure", {
            "url": url,
            "type": book["mime"],
            "length": str(book["size"]),
        })
        # itunes cover art for the episode
        if book["cover"]:
            cover_url = f"http://{host}:{port}/{name}/cover.jpg"
            img = ET.SubElement(item, "itunes:image", {"href": cover_url})
        # itunes episode metadata (one episode = whole book)
        it_ep = ET.SubElement(item, "itunes:episode")
        it_ep.text = str(i)
        it_se = ET.SubElement(item, "itunes:season")
        it_se.text = "1"

    pretty = minidom.parseString(ET.tostring(rss, encoding="utf-8")).toprettyxml(
        indent="  ")
    return pretty.encode("utf-8")


def save_profiles(profiles):
    PROFILES_FILE.write_text(json.dumps(profiles, indent=2))


def api_voice_preview(body):
    """Synthesize a short sample: preset voice, designed voice, or raw instruct.

    body: {voice} or {designed: slug} or {instruct, seed?} or
          an adhoc profile {engine, voice?, qwen_speaker?, instruct?, seed?}
          (preview a voice without saving a profile).
    """
    if not body:
        raise ValueError("empty request")
    if body.get("designed"):
        import voices as voices_store
        import tts_engine as eng
        v = voices_store.get(body["designed"])
        if not v:
            raise ValueError("unknown designed voice")
        return eng.narrate(voices_store.DESIGN_TEST_TEXT,
                           voice_slug=body["designed"])
    if body.get("engine"):
        import tts_engine as eng
        import voices as voices_store
        engine = body["engine"]
        prof = eng.ephemeral_voice_profile(
            engine,
            voice=body.get("voice"),
            qwen_speaker=body.get("qwen_speaker"),
            instruct=body.get("instruct") or "",
            seed=body.get("seed") if body.get("seed") is not None else None,
            model=body.get("model"),
            tts_url=body.get("tts_url"),
            qwen_language=body.get("qwen_language"),
            temperature=body.get("temperature"),
            top_k=body.get("top_k"),
            top_p=body.get("top_p"),
            repetition_penalty=body.get("repetition_penalty"),
            max_new_tokens=body.get("max_new_tokens"))
        text = body.get("text") or voices_store.DESIGN_TEST_TEXT
        return eng.narrate(text, instruct="", profile=prof,
                           seed=body.get("seed"))
    if body.get("instruct") is not None:
        import tts_engine as eng
        import voices as voices_store
        text = body.get("text") or voices_store.DESIGN_TEST_TEXT
        return eng.narrate(text, instruct=body["instruct"],
                           seed=body.get("seed"))
    import voices as voices_store
    import tts_engine as eng
    text = body.get("text") or voices_store.DESIGN_TEST_TEXT
    return eng.narrate(text, profile_slug=body.get("slug"))


def _apply_fixes_with_director(book_dir, fixes, settings, progress=None):
    """Selective prep-apply where director-mode findings get an LLM rewrite.

    Auto-mode findings run through one mechanical pass per affected chapter;
    director-mode ones get an individual LLM rewrite per line (streamed via
    progress callbacks, since those are the slow, watched steps).
    progress(finding, status) fires: queued|done|failed per finding.
    """
    import textprep as tp
    s = settings
    dir_fixes = [f for f in fixes if f.get("mode") == "director"]
    auto_fixes = [f for f in fixes if f.get("mode") != "director"]
    res = {"written": 0, "applied": 0, "failed": 0}

    # 1. mechanical pass over affected chapters (auto part)
    chs = sorted({f["chapter"] for f in auto_fixes})
    if chs:
        r = tp.apply_fixes(book_dir, findings=[{**f, "mode": "auto"}
                                               for f in auto_fixes])
        res["written"] += r.get("written", 0)
        res["applied"] += r.get("applied", 0)
        res["failed"] += r.get("failed", 0)
        if progress:
            for f in auto_fixes:
                progress(f, "done")

    # 2. director fixes: one LLM call per line, streamed
    if dir_fixes:
        manifest = json.loads((pathlib.Path(book_dir) / "manifest.json").read_text())
        by_ch = {}
        for f in dir_fixes:
            by_ch.setdefault(f["chapter"], []).append(f)
        for ch, chfixes in by_ch.items():
            p = tp._resolve(book_dir, next((c["body_file"] for c in manifest
                                            if c["n"] == ch), None))
            if not p:
                for f in chfixes:
                    if progress: progress(f, "failed", "file missing")
                    res["failed"] += 1
                continue
            lines = (tp.resolved_text(book_dir, p.name) or "").split("\n")
            side = p.with_suffix(".clean")
            out_lines = lines
            for f in chfixes:
                if progress: progress(f, "working")
                ln = (f.get("line_no") or 0) - 1
                override = (f.get("override") or "").strip()
                if override:
                    # human-overridden text replaces the line verbatim; the
                    # director LLM is not called for this finding.
                    new = override
                    note = "human override"
                else:
                    new = tp.fix_with_director(
                        lines[ln] if 0 <= ln < len(lines) else "", f.get("kind"),
                        "", url=s.get("director_url"),
                        model=s.get("director_model"))
                    note = None
                if new and 0 <= ln < len(out_lines) and new != out_lines[ln]:
                    out_lines[ln] = new
                    if progress: progress(f, "done", note or new)
                    res["applied"] += 1
                else:
                    if progress: progress(f, "failed", "no safe change")
                    res["failed"] += 1
            side.parent.mkdir(parents=True, exist_ok=True)
            side.write_text("\n".join(out_lines), encoding="utf-8")
            res["written"] += 1
    return res


_RENDER_THREADS = {}  # book name -> rebook Thread (for liveness checks)


def _render_running(book):
    t = _RENDER_THREADS.get(book)
    return bool(t and t.is_alive())


def rebook(book_dir_name, profile_hint=None):
    """(Re)render one book dir: audio then m4b, using its voice profile.

    profile_hint (optional): profile slug passed by the API caller, taking
    precedence over the stored book_meta voice_profile. The effective profile
    is stamped back into book_meta.json so the UI (and the feed) always show
    the profile the audio was actually narrated with.
    """
    import render, render_m4b
    book_dir = BOOKS_DIR / book_dir_name
    prof = profile_hint
    meta_path = book_dir / "book_meta.json"
    try:
        meta = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
    except Exception:
        meta = {}
    if prof is None:
        prof = meta.get("voice_profile")
    if prof:
        meta["voice_profile"] = prof
        try:
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            meta_path.write_text(json.dumps(meta, indent=2))
        except Exception:
            pass
    # Invalidate rendered audio so it rebuilds under the new settings.
    for mp3 in book_dir.glob("chapter_*/chapter.mp3"):
        mp3.unlink()
    (book_dir / "book.mp3").unlink(missing_ok=True)
    (book_dir / "book.m4b").unlink(missing_ok=True)
    try:
        render.render_book(book_dir, voice_profile=prof)
    finally:
        (book_dir / "RENDERING").unlink(missing_ok=True)
        (book_dir / "STOP").unlink(missing_ok=True)
        _RENDER_THREADS.pop(book_dir_name, None)
    if not (book_dir / "book.mp3").exists():
        # render was stopped mid-run: keep cached chapters, report stopped
        print(f"[rebook] {book_dir_name}: render stopped — partial progress kept",
              file=sys.stderr)
        return None
    # mark narrated so the book stops showing as "awaiting start"
    try:
        meta["narrated"] = True
        meta_path.write_text(json.dumps(meta, indent=2))
    except Exception:
        pass
    return render_m4b.build(book_dir, book_dir / "cover.jpg") or "book.mp3"


def voice_profile_preview(slug):
    """Short sample rendered under a voice profile."""
    import tts_engine as eng
    import voices as voices_store
    try:
        return eng.narrate(voices_store.DESIGN_TEST_TEXT, profile_slug=slug)
    except Exception as e:
        raise ValueError(f"preview failed: {e}")


def _ollama_voice(voice, text):
    import urllib.request
    payload = json.dumps({"model": ts.get()["model"], "voice": voice,
                          "input": text}).encode("utf-8")
    req = urllib.request.Request(
        ts.get()["tts_url"], data=payload,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _voices_api(body):
    """CRUD for designed voices."""
    import voices as voices_store
    action = body.get("action")
    if action == "create":
        _, slug = voices_store.create(
            body.get("instruct", ""), body.get("seed"),
            body.get("name") or body.get("slug"))
        return {"slug": slug, **voices_store.get(slug)}
    if action == "delete":
        voices = voices_store.load()
        voices.pop(body.get("slug"), None)
        voices_store.save(voices)
        return {"deleted": body.get("slug")}
    if action == "list":
        return voices_store.load()
    return {}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "AudiobookServe/1.0"

    def _send(self, code, body, ctype, length=None, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length if length is not None else len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f"[serve] {self.address_string()} - {fmt % args}", flush=True)

    def _socketio_transport(self):
        """Bridge this BaseHTTPRequestHandler request into socketio's WSGI
        handler. Long-polling GETs block this handler thread (fine: the
        server is threaded); WebSocket upgrades are refused by returning
        400 for the upgrade request, so the client falls back to polling.
        """
        environ = {
            "REQUEST_METHOD": self.command,
            "PATH_INFO": urllib.parse.urlparse(self.path).path,
            "QUERY_STRING": urllib.parse.urlparse(self.path).query,
            "SERVER_NAME": "localhost",
            "SERVER_PORT": str(PORT),
            "SERVER_PROTOCOL": self.request_version,
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.input": self.rfile,
            "wsgi.errors": sys.stderr,
            "wsgi.multithread": True,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
            "CONTENT_LENGTH": self.headers.get("Content-Length") or "0",
            "CONTENT_TYPE": self.headers.get("Content-Type") or "",
        }
        for k, v in self.headers.items():
            key = "HTTP_" + k.upper().replace("-", "_")
            if key not in environ:
                environ[key] = v

        response = {}

        def start_response(status, headers, exc_info=None):
            response["status"] = int(status.split()[0])
            response["headers"] = dict(headers)

        try:
            body_iter = sio.handle_request(environ, start_response)
            body = b"".join(body_iter)
            if hasattr(body_iter, "close"):
                body_iter.close()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return
        except Exception as e:
            print(f"[sio] transport error: {e}", file=sys.stderr)
            self._send(500, "socketio error", "text/plain")
            return
        self._send(response.get("status", 200), body or b"",
                   response.get("headers", {}).get(
                       "Content-Type", "text/plain"),
                   len(body or b""),
                   extra_headers={"Cache-Control": "no-store",
                                  **{k: v for k, v in
                                     response.get("headers", {}).items()
                                     if k.lower() != "content-type"}})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/socketio/"):
            self._socketio_transport()
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = {}
        if raw:
            try:
                body = json.loads(raw)
            except Exception:
                body = None

        if path == "/api/upload":
            # raw epub bytes; ?name= sets the drop-box filename.
            # Prepare-only: parse chapters + cover into the book dir now so the
            # user sees what they dropped; narration waits for explicit start.
            name = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("name", [None])[0]
            fname = name or "book.epub"
            fname = fname if fname.endswith(".epub") else fname + ".epub"
            INBOX_DIR.mkdir(parents=True, exist_ok=True)
            staging = INBOX_DIR / ".prepare"
            staging.mkdir(parents=True, exist_ok=True)
            dest = staging / fname
            dest.write_bytes(raw)
            import build_orchestrator as bo
            try:
                out_dir = BOOKS_DIR / bo.slugify(pathlib.Path(fname).stem)
                bo.build(dest, out_dir=out_dir,
                         do_m4b=False, do_render=False)
                self._send(202, json.dumps({"prepared": fname}).encode("utf-8"),
                           "application/json")
            except Exception as e:
                dropped = INBOX_DROPPED / fname
                shutil.move(str(dest), str(dropped))
                (INBOX_DROPPED / (dest.stem + ".error")).write_text(str(e))
                self._send(422, json.dumps({"error": str(e)}).encode("utf-8"),
                           "application/json")
            return

        if path == "/api/voice-preview":
            try:
                wav = api_voice_preview(body)
                self._send(200, wav, "audio/wav", len(wav))
            except Exception as e:
                self._send(502, f"preview failed: {e}", "text/plain")
            return

        if path == "/api/character-preview":
            import bookcast as _bookcast
            # A character's actual words spoken through a chosen voice profile.
            # body: {book, cid, profile?} -> picks 1-2 real dialogue snippets
            # and renders them with the requested profile (narrator default
            # when none given).
            slug = (body.get("book") or "").strip("/")
            cid = (body.get("cid") or "").strip()
            book_dir = BOOKS_DIR / slug
            if not (book_dir / "book.json").is_file():
                self._send(404, "unknown book/character", "text/plain")
                return
            try:
                book = _bookcast.load_book(book_dir) or {}
            except Exception as e:
                # unreadable store: never treat as an empty book — a preview
                # here must not observe (or trigger writes against) a state
                # that would erase the cast.
                self._send(500, "book.json unreadable", "text/plain")
                print(f"[preview] {slug}: load failed ({e})", file=sys.stderr)
                return
            if cid:
                mine = [s for s in book.get("segments", [])
                        if s.get("speaker") == cid and (s.get("text") or "").strip()]
                if not mine:
                    self._send(404, "no dialogue for that character", "text/plain")
                    return
                picks = [mine[i] for i in sorted({0, len(mine) - 1})]
                text = " ".join((s.get("text") or "").strip() for s in picks)
            else:
                # cid-less narration preview: first narration lines of ch 1
                mine = [s for s in book.get("segments", [])
                        if not s.get("speaker") and s.get("chapter") == 1
                        and (s.get("text") or "").strip()]
                text = " ".join(s.get("text") or "" for s in mine[:3])
            if len(text) > 300:
                text = text[:300]
            try:
                import tts_engine as eng
                if body.get("profile_inline"):
                    # temporary voice: preview straight from inline settings,
                    # normalized through ephemeral_voice_profile so engine
                    # model defaults apply (lfm3-audio for ollama, etc.)
                    _pi = body["profile_inline"]
                    prof = eng.ephemeral_voice_profile(
                        _pi.get("engine") or "ollama",
                        voice=_pi.get("voice"),
                        instruct=_pi.get("instruct"),
                        qwen_speaker=_pi.get("qwen_speaker"),
                        model=_pi.get("model"),
                        tts_url=_pi.get("tts_url"),
                        seed=_pi.get("seed"),
                        qwen_language=_pi.get("qwen_language"),
                        temperature=_pi.get("temperature"),
                        top_k=_pi.get("top_k"),
                        top_p=_pi.get("top_p"),
                        repetition_penalty=_pi.get("repetition_penalty"),
                        max_new_tokens=_pi.get("max_new_tokens"))
                    _use_seed = _pi.get("seed")
                else:
                    prof = eng.get_voice_profile(body["profile"]) \
                        if body.get("profile") else None
                    _use_seed = None
                wav = eng.narrate(text, profile=prof, seed=_use_seed)
                self._send(200, wav, "audio/wav", len(wav))
            except Exception as e:
                print(f"[character-preview] {cid}: {e}", file=sys.stderr)
                self._send(502, f"preview failed: {e}", "text/plain")
            return

        if path == "/api/book-cover":
            # Raw image bytes (any common format); ?book=<name> targets it.
            # Overwrites book_dir/cover.jpg (converted to JPEG) and re-embeds
            # it into any existing book.m4b.
            name = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("book", [None])[0]
            book_dir = BOOKS_DIR / (name or "")
            if not name or not book_dir.is_dir():
                self._send(404, "unknown book", "text/plain")
                return
            try:
                from PIL import Image
                import io
                img = Image.open(io.BytesIO(raw))
                img = img.convert("RGB")
                img.thumbnail((1600, 1600), Image.LANCZOS)
                img.save(book_dir / "cover.jpg", "JPEG", quality=88)
            except Exception as e:
                self._send(400, f"cannot process image: {e}", "text/plain")
                return
            m4b = book_dir / "book.m4b"
            if m4b.is_file():
                try:
                    import render_m4b
                    render_m4b.embed_cover(m4b, book_dir / "cover.jpg")
                except Exception as e:
                    print(f"[book-cover] m4b re-embed failed: {e}",
                          file=sys.stderr)
            data = json.dumps({"ok": True}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return


        if body is None:
            self._send(400, "invalid JSON", "text/plain")
            return

        if path == "/api/settings":
            merged = ts.update(**body)
            self._send(200, json.dumps(merged).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/profiles":
            profiles = load_profiles()
            action = body.get("action")
            slug = re.sub(r"[^\w-]", "", (body.get("slug") or "").lower())
            name = (body.get("name") or "").strip()
            if action == "create" and slug and name:
                profiles[slug] = {"name": name}
                save_profiles(profiles)
            elif action == "rename" and slug and name:
                if slug in profiles:
                    profiles[slug]["name"] = name
                    save_profiles(profiles)
            elif action == "delete" and body.get("slug"):
                profiles.pop(body["slug"], None)
                save_profiles(profiles)
                # un-assign the deleted profile from every book
                for meta_path in ROOT.glob("*/book_meta.json"):
                    try:
                        meta = json.loads(meta_path.read_text())
                        p = meta.get("profiles") or []
                        if body["slug"] in p:
                            meta["profiles"] = [x for x in p if x != body["slug"]]
                            meta_path.write_text(json.dumps(meta, indent=2))
                    except Exception:
                        pass
            self._send(200, json.dumps(profiles).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/voice-profiles":
            import tts_engine
            action = body.get("action")
            slug = re.sub(r"[^\w-]", "", (body.get("slug") or "").lower())
            if action == "save":
                prof = body.get("profile") or {}
                tts_engine.save_voice_profile(slug, prof)
                self._send(200, json.dumps(
                    {"saved": slug, "profile": prof}).encode("utf-8"),
                    "application/json")
            elif action == "delete":
                tts_engine.delete_voice_profile(slug)
                self._send(200, json.dumps({"deleted": slug}).encode("utf-8"),
                           "application/json")
            elif action == "preview":
                try:
                    wav = voice_profile_preview(slug)
                    self._send(200, wav, "audio/wav", len(wav))
                except Exception as e:
                    self._send(502, f"preview failed: {e}", "text/plain")
            else:
                self._send(400, "bad action", "text/plain")
            return

        if path == "/api/start-book":
            file = (body or {}).get("file") or ""
            slug = (body or {}).get("profile") or ""
            import tts_engine
            fn = re.sub(r"[^\w .\-'()]", "_", file)
            src_path = AWAITING_DIR / fn
            if not src_path.is_file() or slug not in tts_engine.list_voice_profiles():
                self._send(404, "unknown pending file or profile",
                           "text/plain")
                return
            INBOX_DIR.mkdir(parents=True, exist_ok=True)
            dest = INBOX_DIR / fn
            shutil.move(str(src_path), str(dest))
            # the watcher's build reads book_meta.json for the voice profile
            (dest.parent / (str(dest.stem) + ".voice_profile.json")).write_text(
                json.dumps({"voice_profile": slug}, indent=2))
            print(f"[serve] queued {fn} with voice profile '{slug}'", flush=True)
            self._send(202, json.dumps({"queued": fn,
                                        "profile": slug}).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/voices":
            import voices as voices_store
            if body.get("action"):
                out = _voices_api(body)
                self._send(200, json.dumps(out).encode("utf-8"),
                           "application/json")
            else:
                self._send(200, json.dumps(
                    voices_store.load()).encode("utf-8"), "application/json")
            return

        if path == "/api/book-profile":
            book = (body.get("book") or "").strip("/")
            profile = body.get("profile")
            meta_path = BOOKS_DIR / book / "book_meta.json"
            if not meta_path.is_file():
                self._send(404, "unknown book", "text/plain")
                return
            meta = json.loads(meta_path.read_text())
            meta["voice_profile"] = profile or None
            meta_path.write_text(json.dumps(meta, indent=2))
            try:
                _n = mark_audio_stale(BOOKS_DIR / book, None)
                print(f"[stale-mark] {book}: default narrator changed, {_n} chapter(s) marked", file=sys.stderr)
            except Exception as e:
                print(f"[stale-mark] {e}", file=sys.stderr)
            self._send(200, json.dumps(meta).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/book-meta":
            book = (body.get("book") or "").strip("/")
            meta_path = BOOKS_DIR / book / "book_meta.json"
            if not meta_path.is_file():
                self._send(404, "unknown book", "text/plain")
                return
            meta = json.loads(meta_path.read_text())
            if "render_mode" in body:
                v = str(body["render_mode"] or "").strip().lower()
                if v in ("single", "full"):
                    meta["render_mode"] = v
            if "chapter_spacing" in body:
                try:
                    spacing = float(body["chapter_spacing"])
                except (TypeError, ValueError):
                    self._send(400, "invalid chapter spacing", "text/plain")
                    return
                if spacing not in (0.0, 0.4, 0.8, 1.2, 2.0):
                    self._send(400, "unsupported chapter spacing", "text/plain")
                    return
                meta["chapter_spacing"] = spacing
            meta_path.write_text(json.dumps(meta, indent=2))
            self._send(200, json.dumps(meta).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/assign":
            book = body.get("book","").strip("/")
            profile = (body.get("profile") or "").strip()
            meta_path = BOOKS_DIR / book / "book_meta.json"
            if not meta_path.is_file() or profile not in load_profiles():
                self._send(404, "unknown book or profile", "text/plain")
                return
            meta = json.loads(meta_path.read_text())
            p = meta.get("profiles") or []
            if body.get("assign", True) and profile not in p:
                p.append(profile)
            elif not body.get("assign", True) and profile in p:
                p.remove(profile)
            meta["profiles"] = p
            meta_path.write_text(json.dumps(meta, indent=2))
            self._send(200, json.dumps(meta).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/book-delete":
            book = (body.get("book") or "").strip("/")
            book_dir = BOOKS_DIR / book
            if not book_dir.is_dir():
                self._send(404, "unknown book", "text/plain")
                return
            if _render_running(book):
                self._send(409, "render in progress", "text/plain")
                return
            import shutil as _shutil
            _shutil.rmtree(book_dir)
            _RENDER_THREADS.pop(book, None)
            push_library_update("structure", None)
            self._send(200, b'{"deleted": true}', "application/json")
            return

        if path == "/api/rebook":
            book = (body.get("book") or "").strip("/")
            full_cast = bool(body.get("full_cast"))
            profile = body.get("profile")
            book_dir = BOOKS_DIR / book
            if not book_dir.is_dir():
                self._send(404, "unknown book", "text/plain")
                return
            readiness = {"ok": True, "unresolved": [], "missing_profile": []}
            if full_cast:
                import bookcast
                try:
                    book_json = bookcast.load_book(book_dir)
                except Exception as e:
                    self._send(500, "book.json unreadable", "text/plain")
                    print(f"[rebook] {book}: load failed ({e})", file=sys.stderr)
                    return
                if not book_json:
                    self._send(400, "no book.json — attribute the cast first",
                               "text/plain")
                    return
                readiness = bookcast.cast_readiness(book_json)
                if not readiness["ok"]:
                    data = json.dumps({"blocked": "unresolved cast",
                                       **readiness}).encode("utf-8")
                    self._send(409, data, "application/json", len(data))
                    return
                # persist cast mode so render knows and re-runs keep it
                bookcast.save_book(book_dir, dict(book_json,
                                                  full_cast=True))
            self._send(202, json.dumps({"started": book,
                                        "full_cast": full_cast}).encode("utf-8"),
                       "application/json")
            _t = threading.Thread(target=rebook, args=(book, profile),
                                  daemon=True)
            _RENDER_THREADS[book] = _t
            _t.start()
            return

        if path == "/api/choose-profile":
            book = (body.get("book") or "").strip("/")
            profile = body.get("profile")
            book_dir = BOOKS_DIR / book
            meta_path = book_dir / "book_meta.json"
            if not meta_path.is_file():
                self._send(404, "unknown book", "text/plain")
                return
            meta = json.loads(meta_path.read_text())
            if profile:
                meta["voice_profile"] = profile
            else:
                meta.pop("voice_profile", None)
            meta_path.write_text(json.dumps(meta, indent=2))
            self._send(200, b'{"ok": true}', "application/json")
            return

        if path == "/api/stop-render":
            book = (body.get("book") or "").strip("/")
            book_dir = BOOKS_DIR / book
            if not book_dir.is_dir():
                self._send(404, "unknown book", "text/plain")
                return
            (book_dir / "STOP").write_text(f"requested={time.time()}\n")
            push_library_update("render-stopping", book)
            self._send(202, json.dumps({"stopping": book}).encode("utf-8"),
                       "application/json")
            return

        if path == "/api/start-render":
            book = (body.get("book") or "").strip("/")
            book_dir = BOOKS_DIR / book
            if not book_dir.is_dir():
                self._send(404, "unknown book", "text/plain")
                return
            profile = body.get("profile")
            self._send(202, json.dumps({"started": book}).encode("utf-8"),
                       "application/json")
            _t = threading.Thread(target=rebook, args=(book, profile),
                                  daemon=True)
            _RENDER_THREADS[book] = _t
            _t.start()
            return

        if path.startswith("/api/book-cast/"):
            slug = path[len("/api/book-cast/"):].strip("/")
            import bookcast, textprep
            book_dir = BOOKS_DIR / slug
            if not (book_dir / "manifest.json").is_file():
                self._send(404, "unknown book", "text/plain")
                return
            try:
                book = bookcast.load_book(book_dir)
            except Exception as e:
                self._send(500, "book.json unreadable", "text/plain")
                print(f"[book-cast] {slug}: load failed ({e})", file=sys.stderr)
                return
            if book is None:
                book = bookcast.init_book(book_dir)
            action = body.get("action")
            if action == "describe":
                # generate the spoiler-free dossier for one cast member
                import tts_settings as _ts
                s = _ts.get()
                if not s.get("director_enabled"):
                    self._send(400, "voice director disabled", "text/plain")
                    return
                entry = bookcast.character_dossier(
                    book, body.get("cid"), s.get("director_url"),
                    s.get("director_model"))
                if not entry:
                    self._send(502, "dossier failed — try again", "text/plain")
                    return
                bookcast.save_book(book_dir, book)
                push_library_update("cast-synced", slug)
                data = json.dumps({"cid": body.get("cid"),
                                   "description": entry.get("description"),
                                   "gender": entry.get("gender")}).encode("utf-8")
                self._send(200, data, "application/json", len(data))
                return
            elif action == "meta":
                # {cid, gender?, description?}: manual overrides on a cast
                # entry. gender accepts female|male|ambiguous|'' (clear).
                entry = (book.get("cast") or {}).get(body.get("cid"))
                if entry is None:
                    self._send(404, "unknown cast member", "text/plain")
                    return
                g = body.get("gender")
                if g is not None:
                    g = (g or "").strip().lower()
                    if g and g not in ("female", "male", "ambiguous"):
                        self._send(400, "invalid gender", "text/plain")
                        return
                    entry["gender"] = g or None
                desc = body.get("description")
                if desc is not None:
                    entry["description"] = (desc or "").strip() or None
                mute_watch_push(slug)
                bookcast.save_book(book_dir, book)
                self._send(200, json.dumps({"ok": True,
                    "cid": body.get("cid"),
                    "gender": entry.get("gender")}).encode("utf-8"),
                    "application/json")
                return
            elif action == "assign":
                # {name, profile} upsert; or {cid, profile} to re-voice an
                # existing member without touching name/aliases.
                # Temporary voice: {cid, profile_inline:{engine, voice,
                # model, instruct, seed}} stores voice settings on the cast
                # entry WITHOUT creating a saved voice profile. Clearing it:
                # profile_inline:null (falls back to profile/default).
                inline = body.get("profile_inline")
                if inline is not None and not isinstance(inline, dict):
                    self._send(400, "profile_inline must be an object",
                               "text/plain")
                    return
                if inline:
                    allowed = {"engine", "voice", "model", "instruct", "seed",
                               "qwen_speaker", "qwen_model", "tts_model",
                               "tts_url", "qwen_language", "temperature",
                               "top_k", "top_p", "repetition_penalty",
                               "max_new_tokens"}
                    inline = {k: v for k, v in inline.items()
                              if k in allowed and v not in (None, "")}
                    if not inline.get("engine"):
                        self._send(400, "profile_inline needs an engine",
                                   "text/plain")
                        return
                explicit_inline = "profile_inline" in body
                if body.get("cid") and body.get("name") is None:
                    entry = (book.get("cast") or {}).get(body["cid"])
                    if entry is None:
                        self._send(404, "unknown cast member", "text/plain")
                        return
                    if inline is not None:
                        entry["profile_inline"] = inline or None
                        if inline:
                            entry["profile"] = None
                    elif body.get("profile"):
                        entry["profile"] = body["profile"]
                        entry["profile_inline"] = None
                    elif explicit_inline and body.get("profile") is None:
                        entry["profile"] = None
                        entry["profile_inline"] = None
                    else:
                        entry["profile"] = body.get("profile") or None
                else:
                    cid = bookcast.upsert_cast(book, body.get("name") or "",
                                               body.get("aliases") or [],
                                               body.get("profile"))
                    if inline:
                        book["cast"][cid]["profile_inline"] = inline
                mute_watch_push(slug)
                bookcast.save_book(book_dir, book)
                # affected chapters -> marked stale; render rebuilds them
                try:
                    affected = None
                    if body.get("cid"):
                        affected = list({s.get("chapter") for s in (book.get("segments") or [])
                                         if s.get("speaker") == body.get("cid")})
                    _n = mark_audio_stale(book_dir, affected)
                    if _n:
                        print(f"[stale-mark] {slug}: {_n} chapter(s) marked", file=sys.stderr)
                except Exception as e:
                    print(f"[stale-mark] {e}", file=sys.stderr)
            elif action == "cast-delete":
                book.get("cast", {}).pop(body.get("cid"), None)
                bookcast.save_book(book_dir, book)
            elif action == "lex-delete":
                book.get("lexicon", {}).pop(body.get("term"), None)
                bookcast.save_book(book_dir, book)
            elif action == "pronounce":
                term = (body.get("term") or "").strip()
                if term:
                    book.setdefault("lexicon", {})[term] = {
                        "pron": body.get("pron") or "",
                        "approved": bool(body.get("approved")),
                    }
                    bookcast.save_book(book_dir, book)
            elif action == "split":
                """{segment_id, parts:[{text, speaker|null}]}: split one
                segment into per-speaker pieces (multi-quote exchanges).
                Each piece becomes a new segment right after the original;
                the original is removed. Order preserved, ids stable."""
                sid = body.get("segment_id")
                parts = body.get("parts") or []
                idx = next((i for i, s in enumerate(book["segments"])
                            if s["id"] == sid), None)
                if idx is None:
                    self._send(404, "unknown segment", "text/plain")
                    return
                src = book["segments"][idx]
                if not parts or any(not (p.get("text") or "").strip()
                                    or p.get("speaker") is None
                                    for p in parts):
                    self._send(400, "split requires text+speaker for every part (null speaker = narration)", "text/plain")
                    return
                ch = src["chapter"]
                new_id_base = time.time()
                new_segs = []
                for j, p in enumerate(parts, start=1):
                    new_segs.append({
                        "id": f"{sid}s{j}",
                        "chapter": ch,
                        "text": (p.get("text") or "").strip(),
                        "hash": bookcast.seg_hash((p.get("text") or "").strip()),
                        "speaker": p.get("speaker") or None,
                        "uncertain": False,
                        "emotion": src.get("emotion") or "calm",
                        "intensity": None, "pause_after": 0,
                        "audio": None, "offset": None, "duration": None,
                    })
                book["segments"] = (book["segments"][:idx]
                                    + new_segs
                                    + book["segments"][idx+1:])
                mute_watch_push(slug)
                bookcast.save_book(book_dir, book)
                self._send(200, json.dumps({"ok": True,
                    "created": len(new_segs)}).encode("utf-8"),
                    "application/json")
                return
            elif action == "review":
                # {segment_id, speaker|null, uncertain=false}
                for s in book["segments"]:
                    if s["id"] == body.get("segment_id"):
                        s["speaker"] = body.get("speaker")
                        s["uncertain"] = False
                        break
                mute_watch_push(slug)
                bookcast.save_book(book_dir, book)
            elif action == "review-decide":
                # record Apply/Keep decisions so kept items never reappear as
                # unresolved on rescan. body: {decisions:[{key, decision}]}
                decisions = (body.get("decisions") or [])
                ledger = book.setdefault("review_decisions", {})
                for d in decisions:
                    if not d.get("key"):
                        continue
                    if d.get("decision") == "undo":
                        ledger.pop(d["key"], None)
                    elif d.get("decision") in ("kept", "applied"):
                        ledger[d["key"]] = d["decision"]
                bookcast.save_book(book_dir, book)
                self._send(200, json.dumps({"ok": True,
                    "decisions": len(ledger)}).encode("utf-8"),
                    "application/json")
                return
            elif action == "prep-apply":
                # body: {fixes:[{chapter,line_no,kind,mode}]} (selective) or
                # {} for legacy "all auto fixes". Director fixes use the
                # configured director LLM to rewrite the single flagged line.
                # With stream=true, emits prep-progress socket events per fix
                # so the UI can show exactly which change is being applied.
                import tts_settings as _ts
                s = _ts.get()
                fixes = body.get("fixes") or None
                streaming = bool(body.get("stream")) and fixes
                if fixes and any(f.get("mode") == "director" for f in fixes):
                    res = _apply_fixes_with_director(
                        book_dir, fixes, s,
                        progress=(lambda f, status, detail=None:
                                  sio.emit("prep-progress", {
                                      "book": slug, "fix": f,
                                      "status": status, "detail": detail})
                                  if streaming else None))
                elif fixes:
                    res = textprep.apply_fixes(
                        book_dir,
                        findings=[{**f, "mode": f.get("mode") or "auto"}
                                  for f in fixes])
                else:
                    res = textprep.apply_fixes(book_dir)
                if res.get("written"):
                    affected = sorted({f.get("chapter") for f in fixes
                                       if f.get("chapter") is not None}) if fixes else None
                    try:
                        mark_audio_stale(book_dir, affected)
                    except Exception as e:
                        print(f"[stale-mark] {e}", file=sys.stderr)
                res["findings"] = textprep.find_issues(book_dir)
                data = json.dumps(res).encode("utf-8")
                self._send(200, data, "application/json", len(data))
                return
            elif action == "prep-proposal":
                # Director proposal for ONE finding: LLM rewrite of the line
                # without writing anything. Returns {original, proposal}.
                import tts_settings as _ts
                s = _ts.get()
                f = body.get("fix") or {}
                if not s.get("director_enabled"):
                    self._send(400, "voice director disabled", "text/plain")
                    return
                ch = f.get("chapter") or 0
                ln = (f.get("line_no") or 0) - 1
                manifest = json.loads(
                    (book_dir / "manifest.json").read_text())
                body_file = next((c["body_file"] for c in manifest
                                  if c["n"] == ch), None)
                p = textprep._resolve(book_dir, body_file)
                original = ""
                if p:
                    lines = (textprep.resolved_text(book_dir, p.name)
                             or "").split("\n")
                    original = lines[ln] if 0 <= ln < len(lines) else ""
                proposal = textprep.fix_with_director(
                    original, f.get("kind"), "",
                    url=s.get("director_url"),
                    model=s.get("director_model"))
                data = json.dumps({"original": original,
                                   "proposal": proposal}).encode("utf-8")
                self._send(200, data, "application/json", len(data))
                return
            elif action == "scan-stop":
                if (book.get("attribution") or {}).get("running"):
                    stop_scan(slug)
                    self._send(202, b'{"stopping": true}',
                               "application/json")
                else:
                    self._send(200, b'{"stopping": false}',
                               "application/json")
                return
            elif action == "cast-sync":
                # consolidate already-scanned speakers into the cast
                import tts_settings as _ts
                s = _ts.get()
                if not s.get("director_enabled"):
                    self._send(400, "voice director disabled", "text/plain")
                    return
                counts = bookcast.speaker_counts(book)
                if not counts:
                    self._send(400, "no attributed speakers — run character scan first",
                               "text/plain")
                    return
                merged = bookcast.merge_speakers_via_llm(
                    book, s.get("director_url"), s.get("director_model"))
                if not merged or not merged.get("characters"):
                    self._send(502, "merge failed — try again", "text/plain")
                    return
                nchars, remapped, unmatched = bookcast.sync_cast_from_merge(
                    book, merged["characters"])
                bookcast.save_book(book_dir, book)
                if not remapped and not unmatched:
                    print(f"[cast-sync] {slug}: nothing to reconcile "
                          f"({nchars} characters already claimed)")
                else:
                    print(f"[cast-sync] {slug}: {nchars} characters, "
                          f"{remapped} speakers remapped, "
                          f"{len(unmatched)} unclaimed labels")
                # dossiers: generate for members missing one (best effort)
                for cid, entry in book.get("cast", {}).items():
                    if not entry.get("description"):
                        bookcast.character_dossier(
                            book, cid, s.get("director_url"),
                            s.get("director_model"))
                bookcast.save_book(book_dir, book)
                push_library_update("cast-synced", slug)
                data = json.dumps({"characters": nchars,
                                   "remapped": remapped,
                                   "unmatched": unmatched}).encode("utf-8")
                self._send(200, data, "application/json", len(data))
                return
            elif action == "attribute":
                # background pass; progress tracked in book.json (attribution)
                import tts_settings as _ts
                s = _ts.get()
                if not s.get("director_enabled"):
                    self._send(400, "voice director disabled", "text/plain")
                    return
                if (book.get("attribution") or {}).get("running"):
                    self._send(200, b'{"already": true}',
                               "application/json")
                    return
                chapters = body.get("chapters")
                chs = [sg["chapter"] for sg in book["segments"]
                       if not chapters or sg["chapter"] in chapters]
                book["attribution"] = {"running": True, "done": 0,
                                       "total": len(book["segments"])}
                bookcast.save_book(book_dir, book)
                threading.Thread(
                    target=run_attribution_pass,
                    args=(book_dir, tuple(chs), True),
                    daemon=True).start()
                self._send(202, b'{"started": true}', "application/json")
                return
            else:
                self._send(400, "bad action", "text/plain")
                return
            data = json.dumps({"ok": True}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/tts-models":
            action = body.get("action")
            reg = dict(ts.get().get("tts_models") or {})
            if action == "save":
                slug = (body.get("slug") or "").strip()
                name = (body.get("name") or "").strip()
                if not slug or not name:
                    self._send(400, "slug and name required", "text/plain")
                    return
                reg[slug] = {"name": name,
                              "engine": body.get("engine") or "ollama",
                              "model": body.get("model") or "",
                              "tts_url": body.get("tts_url") or ""}
            elif action == "delete":
                reg.pop(body.get("slug"), None)
            else:
                self._send(400, "bad action", "text/plain")
                return
            merged = ts.update(tts_models=reg)
            data = json.dumps(merged.get("tts_models") or {}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return


        if path == "/api/tts-model-voices":
            import subprocess
            model = body.get("model") or ""
            try:
                out = subprocess.run(["ollama", "show", model],
                                     capture_output=True, text=True, timeout=20).stdout
                voices, in_block = [], False
                for line in out.splitlines():
                    s = line.strip()
                    if s == "Voices":
                        in_block = True
                        continue
                    if in_block:
                        if not s or not line.startswith("    "):
                            break
                        voices.append(s)
            except Exception:
                voices = []
            data = json.dumps({"model": model, "voices": voices}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return


    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/socketio/"):
            self._socketio_transport()
            return
        if path == "/socketio.js":
            client = STATICS_DIR / "socket.io.min.js"
            if client.is_file():
                data = client.read_bytes()
                self._send(200, data, "application/javascript", len(data),
                           extra_headers={"Cache-Control": "max-age=86400"})
            else:
                self._send(404, "socketio client missing", "text/plain")
            return

        if path == "/api/state":
            import voices as voices_store
            import tts_engine as _te
            state = {
                "settings": ts.get(),
                "voices": ts.VOICES,
                "designed_voices": voices_store.load(),
                "voice_profiles": _te.list_voice_profiles(),
                "profiles": load_profiles(),
                "books": list_books(),
                "pending": sorted(p.name for p in (
                    AWAITING_DIR.glob("*.epub") if AWAITING_DIR.is_dir() else [])),
            }
            data = json.dumps(state).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/voices" and self.command == "GET":
            import voices as voices_store
            data = json.dumps(voices_store.load()).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/tts-models" and self.command == "GET":
            models = dict(ts.get().get("tts_models") or {})
            # Qwen3-TTS depends on a separate optional venv
            # (qwen_tts_venv: torch + qwen-tts + soundfile). Hide the entry
            # when that interpreter or the package isn't present, so users
            # never see a broken engine option.
            if "qwen3-tts" in models:
                import os as _os
                import subprocess as _sp
                venv_py = pathlib.Path(__file__).resolve().parent.parent / \
                    "qwen_tts_venv" / "bin" / "python"
                if not venv_py.is_file():
                    models.pop("qwen3-tts", None)
                else:
                    probe = _sp.run(
                        [str(venv_py), "-c", "import qwen_tts"],
                        stdout=-3, stderr=-3)
                    if probe.returncode != 0:
                        models.pop("qwen3-tts", None)
            data = json.dumps(models).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/llm-models" and self.command == "GET":
            import urllib.request as _u
            try:
                with _u.urlopen(ts.get().get("director_url", "").replace(
                        "/api/chat", "/api/tags"), timeout=10) as resp:
                    tags = json.loads(resp.read())
                models = [m["name"] for m in tags.get("models", [])]
            except Exception:
                models = []
            data = json.dumps({"models": models}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/phonon-voices" and self.command == "GET":
            import subprocess
            reg = ts.get().get("tts_models") or {}
            model = ts.get().get("phonon_model") or (reg.get("phonon") or {}).get("model") \
                or next((m.get("model") for m in reg.values()
                         if m.get("engine") == "phonon"), None) or "phonon:40m-en"
            try:
                out = subprocess.run(["ollama", "show", model],
                                     capture_output=True, text=True, timeout=20).stdout
                voices, in_block = [], False
                for line in out.splitlines():
                    s = line.strip()
                    if s == "Voices":
                        in_block = True
                        continue
                    if in_block:
                        if not s or not line.startswith("    "):
                            break
                        voices.append(s)
            except Exception:
                voices = []
            data = json.dumps({"model": model, "voices": voices}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return


        if path.startswith("/api/book-samples/") and self.command == "GET":
            import bookcast as _bookcast
            slug = path[len("/api/book-samples/"):].split("?")[0].strip("/")
            book_dir = BOOKS_DIR / slug
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cid = q.get("cid", [None])[0]
            sid = q.get("segment", [None])[0]      # context lookup for one segment
            has_book = (book_dir / "book.json").is_file()
            if not has_book or (not cid and not sid):
                self._send(404, "no samples", "text/plain")
                return
            try:
                book = _bookcast.load_book(book_dir) or {}
            except Exception:
                self._send(500, "book.json unreadable", "text/plain")
                return
            samples = []
            if sid:
                # context window around one segment: N before, target, M after
                segs = book.get("segments", [])
                idx = next((i for i, s in enumerate(segs)
                            if s.get("id") == sid), None)
                if idx is None:
                    self._send(404, "unknown segment", "text/plain")
                    return
                for j in range(max(0, idx - 2), min(len(segs), idx + 3)):
                    s = segs[j]
                    samples.append({
                        "chapter": s["chapter"],
                        "speaker": s.get("speaker"),
                        "target": j == idx,
                        "text": (s.get("text") or "")[:240]})
            else:
                mine = [s for s in book.get("segments", [])
                        if s.get("speaker") == cid]
                picks = [mine[i] for i in
                         sorted({0, len(mine) // 2, len(mine) - 1})] \
                    if mine else []
                samples = [{"chapter": s["chapter"],
                            "target": True,
                            "speaker": s.get("speaker"),
                            "text": (s.get("text") or "")[:200]}
                           for s in picks]
            data = json.dumps({"samples": samples}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path.startswith("/api/book-cast/"):
            slug = path[len("/api/book-cast/"):].strip("/")
            book_dir = BOOKS_DIR / slug
            import bookcast, textprep
            if not (book_dir / "manifest.json").is_file():
                self._send(404, "unknown book", "text/plain")
                return
            # init_book only when the file is missing (first touch); a plain
            # GET must not rewrite book.json — every read used to write, which
            # raced the scan threads' progress writes.
            try:
                book = bookcast.load_book(book_dir)
            except Exception as e:
                self._send(500, "book.json unreadable", "text/plain")
                print(f"[book-cast] {slug}: GET load failed ({e})",
                      file=sys.stderr)
                return
            if book is None:
                book = bookcast.init_book(book_dir)
            data = json.dumps({
                "cast": book.get("cast") or {},
                "lexicon": book.get("lexicon") or {},
                "segments": book.get("segments") or [],
                "profiles": list(load_profiles().keys()) + list(
                    __import__("tts_engine").list_voice_profiles().keys()),
                "voice_profiles": __import__("tts_engine").list_voice_profiles(),
                "findings": [f for f in textprep.find_issues(book_dir)
                    if (book.get("review_decisions") or {}).get(
                        f.get("kind") + ":" + str(f.get("chapter")) + ":" + str(f.get("line_no"))
                    ) != "kept"],
                "attribution": book.get("attribution") or {},
                "readiness": bookcast.cast_readiness(book),
            }).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/voice-profiles" and self.command == "GET":
            import tts_engine
            data = json.dumps(tts_engine.list_voice_profiles()).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/narration-overview" and self.command == "GET":
            out = []
            dirs = [e for e in BOOKS_DIR.iterdir() if e.is_dir() and (e / "manifest.json").is_file()]
            for e in sorted(dirs, key=lambda p: p.stat().st_mtime, reverse=True):
                mp = e / "manifest.json"
                try:
                    manifest = json.loads(mp.read_text())
                except Exception:
                    continue
                try:
                    import bookcast as _bc
                    bk = _bc.load_book(e) or {}
                    stale_by_chapter = {
                        c.get("n"): c.get("audioStale")
                        for c in (bk.get("chapters") or [])
                        if c.get("audioStale")
                    }
                except Exception:
                    stale_by_chapter = {}
                chapters = []
                for ch in manifest:
                    cdir = e / ("chapter_%03d" % ch["n"])
                    segs = len(list(cdir.glob("seg_*.mp3"))) if cdir.is_dir() else 0
                    chapter_audio = cdir / "chapter.mp3"
                    stale_at = stale_by_chapter.get(ch["n"])
                    stale = bool(stale_at and chapter_audio.is_file()
                                 and chapter_audio.stat().st_mtime < stale_at)
                    chapters.append({
                        "n": ch["n"], "title": ch.get("title"),
                        "done": chapter_audio.is_file(),
                        "redo": (cdir / "REDO").is_file(),
                        "segs": segs,
                        "audioStale": stale,
                    })
                total = len(chapters)
                done = sum(1 for c in chapters if c["done"])
                redos = sum(1 for c in chapters if c["redo"])
                narrating = sum(1 for c in chapters
                                if not c["done"] and not c["redo"] and c["segs"] > 0)
                meta = resolve_book_meta(e)
                out.append({
                    "book": e.name,
                    "title": resolve_title(e),
                    "author": (meta.get("author") or "").strip(),
                    "added": __import__("datetime").datetime.fromtimestamp(
                        e.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "total": total, "done": done, "redo": redos,
                    "narrating": narrating,
                    "waiting": total - done - redos - narrating,
                    "segments": chapters,
                    "finished": (e / "book.m4b").is_file() or (e / "book.mp3").is_file(),
                })
            data = json.dumps(out).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/build-status" and self.command == "GET":
            book = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("book", [None])[0]
            book_dir = BOOKS_DIR / (book or "")
            if not book_dir.is_dir():
                self._send(404, "unknown book", "text/plain")
                return
            manifest = []
            mp = book_dir / "manifest.json"
            if mp.is_file():
                try:
                    manifest = json.loads(mp.read_text())
                except Exception:
                    manifest = []
            chapters = []
            for ch in manifest:
                cdir = book_dir / ("chapter_%03d" % ch["n"])
                done = (cdir / "chapter.mp3").is_file()
                redo = (cdir / "REDO").is_file()
                segs = len(list(cdir.glob("seg_*.mp3"))) if cdir.is_dir() else 0
                chapters.append({"n": ch["n"], "title": ch.get("title"),
                                 "done": done, "redo": redo, "segs": segs})
            data = json.dumps({
                "title": book_dir.name,
                "chapters": chapters,
                "done": sum(1 for c in chapters if c["done"]),
                "redos": sum(1 for c in chapters if c["redo"]),
                "total": len(chapters),
                "finished": ((book_dir / "book.m4b").is_file()
                             or (book_dir / "book.mp3").is_file()),
                "staged": (AWAITING_DIR.is_dir() and
                           any(AWAITING_DIR.glob("*.epub"))),
            }).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/pending-details" and self.command == "GET":
            import pending_preview
            AWAITING_DIR.mkdir(parents=True, exist_ok=True)
            out = []
            for p in sorted(AWAITING_DIR.glob("*.epub")):
                info = pending_preview.inspect_epub(p)
                out.append(info)
            data = json.dumps({"pending": out}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/inbox-state" and self.command == "GET":
            data = json.dumps(inbox_state()).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/queue-remove":
            fn = (body.get("file") or "").strip("/").split("/")[-1]
            p = AWAITING_DIR / fn
            if p.is_file():
                p.unlink()
                sidecar = AWAITING_DIR / (pathlib.Path(fn).stem + ".voice_profile.json")
                sidecar.unlink(missing_ok=True)
                self._send(200, b'{"removed": true}', "application/json")
            else:
                self._send(404, "not queued", "text/plain")
            return

        if path == "/api/pending" and self.command == "GET":
            AWAITING_DIR.mkdir(parents=True, exist_ok=True)
            data = json.dumps({"pending": sorted(
                p.name for p in AWAITING_DIR.glob("*.epub"))}).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path == "/api/voice-profiles" and self.command == "GET":
            import voices as voices_store
            state = {
                "settings": ts.get(),
                "voices": ts.VOICES,
                "designed_voices": voices_store.load(),
                "pending": sorted(p.name for p in (
                    AWAITING_DIR.glob("*.epub") if AWAITING_DIR.is_dir() else [])),
                "voice_profiles": __import__("tts_engine").list_voice_profiles(),
                "profiles": load_profiles(),
                "books": list_books(),
            }
            data = json.dumps(state).encode("utf-8")
            self._send(200, data, "application/json", len(data))
            return

        if path in ("/", "/index.html", "/ui", "/ui/index.html") or path in \
                ("/library", "/create", "/narration", "/feeds", "/settings"):
            # SPA routes: every app page resolves to /<page> for real URLs.
            # The first paint shows the requested page: stamp `active` server-side.
            ui_file = pathlib.Path(__file__).resolve().parent / "ui.html"  # lives next to serve.py
            if ui_file.is_file():
                SPA_PAGES = ("library", "create", "narration", "feeds", "settings")
                req_page = path.strip("/") if path.strip("/") in SPA_PAGES else "library"
                html = ui_file.read_text()
                titles = {"library": "Library", "create": "Create audiobook",
                          "narration": "Narration progress", "feeds": "Podcast feeds",
                          "settings": "Studio settings"}
                html = html.replace('<strong id="breadcrumb-text">Library</strong>',
                                    f'<strong id="breadcrumb-text">{titles[req_page]}</strong>', 1)
                if req_page != "library":
                    html = html.replace(
                        f'<!--active-->', '')
                    html = html.replace(
                        f'class="page" id="page-{req_page}">',
                        f'class="page active" id="page-{req_page}">', 1)
                else:
                    html = html.replace(
                        f'class="page" id="page-library">',
                        f'class="page active" id="page-library">', 1)
                data = html.encode("utf-8")
                self._send(200, data, "text/html; charset=utf-8", len(data),
                           extra_headers={"Cache-Control": "no-store"})
            else:
                self._send(404, "ui missing", "text/plain")
            return

        if path in ("/feed.xml", "/feed"):
            xml = build_feed()
            self._send(200, xml, "text/xml; charset=utf-8", len(xml))
            return

        if path.startswith("/feed/") and path.endswith(".xml"):
            profile = path[len("/feed/"):-len(".xml")]
            if profile not in load_profiles():
                self._send(404, "unknown profile", "text/plain")
                return
            xml = build_feed(profile=profile)
            self._send(200, xml, "text/xml; charset=utf-8", len(xml))
            return

        if path.startswith("/show/"):
            profile = path[len("/show/"):].strip("/")
            profiles = load_profiles()
            if profile not in profiles:
                self._send(404, "unknown profile", "text/plain")
                return
            pname = profiles[profile].get("name", profile)
            host, port = get_lan_ip(), PORT
            html = (f"<!doctype html><html><head><meta charset=\"utf-8\">"
                    f"<title>{pname}</title></head><body style='font-family:-apple-system,sans-serif;max-width:560px;margin:40px auto'>"
                    f"<h1>{pname}</h1>"
                    f"<p>Add this feed to a podcast app on your device:</p>"
                    f"<p class=\"feed\" style='background:#f6f6f6;padding:12px;font-family:monospace;word-break:break-all'>"
                    f"http://{host}:{port}/feed/{profile}.xml</p>"
                    f"<p><a href=\"http://{host}:{port}/feed/{profile}.xml\">Open feed URL</a></p>"
                    f"</body></html>")
            html = html.encode("utf-8")
            self._send(200, html, "text/html; charset=utf-8", len(html))
            return

        if path in ("/podcast-cover.jpg", "/libraryCover.jpg"):
            new_cover = STATICS_DIR / "podcast-cover.jpg"
            legacy_cover = STATICS_DIR / "myLibraryCover.jpg"
            cover = new_cover if new_cover.is_file() else legacy_cover
            if cover.is_file():
                data = cover.read_bytes()
                self._send(200, data, "image/jpeg", len(data))
                return
            self._send(404, "not found", "text/plain")
            return

        if path in ("/app-icon.png", "/apple-touch-icon.png"):
            icon = STATICS_DIR / "app-icon-180.png"
            if icon.is_file():
                data = icon.read_bytes()
                self._send(200, data, "image/png", len(data))
            else:
                self._send(404, "not found", "text/plain")
            return

        if path.endswith(".png"):
            # static pngs (icons) straight from STATICS_DIR
            png_file = STATICS_DIR / path.strip("/")
            if png_file.is_file():
                data = png_file.read_bytes()
                self._send(200, data, "image/png", len(data))
                return
            self._send(404, "not found", "text/plain")
            return

        if path.endswith(".jpg") or path.endswith(".jpeg"):
            # per-book cover art for <itunes:image>
            name = path.strip("/").split("/")[0]
            cover_path = BOOKS_DIR / name / "cover.jpg"
            if not cover_path.is_file():
                cover_path = None
                for candidate in ("cover.jpg", "cover.jpeg", "artwork.jpg",
                                  "cover.png"):
                    c = BOOKS_DIR / name / candidate
                    if c.is_file():
                        cover_path = c
                        break
            if cover_path is None:
                self._send(404, "not found", "text/plain")
                return
            data = cover_path.read_bytes()
            ctype = "image/jpeg"
            if cover_path.suffix.lower() == ".png":
                ctype = "image/png"
            self._send(200, data, ctype, len(data))
            return

        if any(path.endswith(ext) for ext in AUDIO_EXTS):
            # audio: serve book.m4b/.m4a/.mp3 from the first path segment,
            # supporting byte ranges for seeking.
            name = path.strip("/").split("/")[0]
            book_path = None
            ext = None
            mime = None
            for candidate_ext in AUDIO_EXTS:
                candidate = BOOKS_DIR / name / f"book{candidate_ext}"
                if candidate.is_file():
                    book_path, ext, mime = candidate, candidate_ext, AUDIO_MIME[candidate_ext]
                    break
            if book_path is None:
                self._send(404, "not found", "text/plain")
                return
            size = book_path.stat().st_size
            headers = {
                "Content-Type": mime,
                "Accept-Ranges": "bytes",
                "Content-Length": str(size),
                "Cache-Control": "no-cache",
            }
            # range request
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                try:
                    start, end = rng.split("=")[1].split("-")
                    start = int(start)
                    end = int(end) if end else size - 1
                    part = end - start + 1
                    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                    headers["Content-Length"] = str(part)
                    self.send_response(206)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.end_headers()
                    with open(book_path, "rb") as f:
                        f.seek(start)
                        self.wfile.write(f.read(part))
                    return
                except (ValueError, IndexError):
                    pass
            self.send_response(200)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            with open(book_path, "rb") as f:
                data = f.read()
            self.wfile.write(data)
            return

        self._send(404, "not found", "text/plain")


class EPUBBuildWatcher(threading.Thread):
    """Watch INBOX_DIR for dropped *.epub files and build them into book dirs.

    Polls INBOX_POLL_SECONDS. Builds are serialized by a single worker: when a
    build is running, newly dropped epubs queue and start when the running one
    finishes. Success -> epub moved to .dropped/. Failure -> .dropped/<name>.error.
    Each book dir is the epub filename stem; if a dir already exists the epub is
    moved to .dropped/ (can't overwrite an existing book).
    """

    def __init__(self, poll_seconds=INBOX_POLL_SECONDS):
        super().__init__(name="epub-watcher", daemon=True)
        self.poll_seconds = poll_seconds
        self._lock = threading.Lock()
        self._queue = Queue()
        self._building = False

    def _stage_from_inbox(self):
        """Return next staged epub path if one is pending, else None.

        A new epub in INBOX_DIR is moved to a .staging/ subdir so a file that's
        still being written isn't picked up mid-copy, then enqueued.
        """
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
        INBOX_DROPPED.mkdir(parents=True, exist_ok=True)
        staging = INBOX_DIR / ".staging"
        staging.mkdir(parents=True, exist_ok=True)
        for entry in sorted(INBOX_DIR.iterdir()):
            if entry.suffix.lower() != ".epub":
                continue
            staging_dest = staging / entry.name
            shutil.move(str(entry), str(staging_dest))
            # the voice-profile sidecar travels with the epub
            sidecar = entry.parent / ((entry.stem) + ".voice_profile.json")
            if sidecar.is_file():
                shutil.move(str(sidecar), str(staging / sidecar.name))
            self._queue.put(staging_dest)
            print(f"[epub-watcher] staged: {entry.name}")
            return staging_dest
        return None

    def _build(self, epub_path):
        """Build one epub -> book dir via build_orchestrator.build().

        Delegates the full pipeline (epub -> manifest.txt chapters -> audio ->
        book.m4b with cover + chapter markers) to build_orchestrator.build(),
        which owns all of that logic. Returns (ok, book_dir).
        """
        import build_orchestrator
        book_dir = BOOKS_DIR / build_orchestrator.slugify(epub_path.stem)
        # A non-empty book dir is NOT a failure: the per-chapter caches in
        # render_book skip finished chapters and resume the remainder. Only
        # treat it as complete if a final audio output exists.
        if book_dir.is_dir() and ((book_dir / "book.m4b").exists() or (book_dir / "book.mp3").exists()):
            print(f"[epub-watcher] skipping {epub_path.name}: {book_dir.name} already complete")
            return True, book_dir
        print(f"[epub-watcher] building: {epub_path.name} -> {book_dir.name}")
        try:
            out = build_orchestrator.build(epub_path, out_dir=book_dir,
                                           do_m4b=True, do_render=True)
        except Exception as e:
            print(f"[epub-watcher] FAILED: {epub_path.name}: {e}", file=sys.stderr)
            return False, None
        if not (book_dir / "book.m4b").exists():
            print(f"[epub-watcher] FAILED: {epub_path.name}: no book.m4b produced", file=sys.stderr)
            return False, None
        print(f"[epub-watcher] built: {book_dir.name}")
        return True, book_dir

    def _drain_queue(self):
        """Process all staged epubs one at a time (serialized)."""
        while True:
            try:
                item = self._queue.get(block=False)
            except (Empty, ValueError):
                self._building = False
                return
            ok, book_dir = self._build(item)
            sidecar_src = item.parent / ((item.stem) + ".voice_profile.json")
            if sidecar_src.is_file():
                shutil.move(str(sidecar_src), str(
                    INBOX_DROPPED / sidecar_src.name))
            if ok:
                dest = INBOX_DROPPED / f"{item.name}.ok"
            else:
                dest = INBOX_DROPPED / f"{item.name}.error"
            shutil.move(str(item), str(dest))
            print(f"[epub-watcher] archived: {item.name} -> {dest.name}")

    def run(self):
        while True:
            self._stage_from_inbox()
            if not self._building and not self._queue.empty():
                self._building = True
                self._drain_queue()
            time.sleep(self.poll_seconds)


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


_SCAN_CANCEL = set()          # book_dir names asked to stop (guarded by lock)
_SCAN_LOCK = threading.Lock()


def scan_stop_requested(book_name):
    with _SCAN_LOCK:
        return book_name in _SCAN_CANCEL


def stop_scan(book_name, persist=True):
    """Ask a running scan to stop at its next window boundary + persist."""
    with _SCAN_LOCK:
        _SCAN_CANCEL.add(book_name)
    if persist:
        import bookcast as bc
        book_dir = BOOKS_DIR / book_name
        try:
            book = bc.load_book(book_dir)
        except Exception as e:
            print(f"[scan-stop] {book_name}: load failed ({e}); stop flag "
                  f"not persisted", file=sys.stderr)
            return
        if book is not None:
            att = book.get("attribution") or {}
            att["running"] = False
            att["stopped"] = True
            book["attribution"] = att
            bc.save_book(book_dir, book)
            push_library_update("scan-stopped", book_name)


def was_scan_stopped(book_name):
    """True if the book's last scan ended via stop (don't auto-resume those)."""
    import bookcast as bc
    book = bc.load_book(BOOKS_DIR / book_name)
    att = (book or {}).get("attribution") or {}
    return bool(att.get("stopped"))


def run_attribution_pass(book_dir, chs, emit_progress=False):
    """Run the character-scan (attribution) LLM pass over the given chapters.

    Progress is persisted continuously to book.json (done = segments processed
    by this pass, not the current count of speaker labels); pushes scan-progress/
    scan-finished events over socket.io.
    Honors stop_scan(): exits at the next window boundary and marks
    attribution={"running": False, "stopped": True}. Clean end writes
    {"running": False, "finished": True}.
    """
    import bookcast as bc

    WIN = 40
    # Callers may derive chapters from each segment, which repeats chapter
    # numbers. Scan each chapter once; otherwise labels and progress oscillate.
    chs = tuple(dict.fromkeys(chs))

    name = pathlib.Path(book_dir).name
    total = None
    done = 0
    stopped = False
    for ch_n in chs:
        if scan_stop_requested(name):
            stopped = True
            break
        try:
            book = bc.load_book(book_dir)
        except Exception as e:
            # unreadable mid-scan: stop rather than saving an empty/partial
            # book over user data.
            print(f"[scan] {name}: load failed ({e}); aborting scan", file=sys.stderr)
            stopped = True
            break
        if total is None:
            att = book.get("attribution") or {}
            total = att.get("total") or len(book["segments"])
            done = att.get("done") or 0
        group = [sg for sg in book["segments"] if sg["chapter"] == ch_n]
        CTX = 6   # trailing + future context sentences around each window
        for w0 in range(0, len(group), WIN):
            if scan_stop_requested(name):
                stopped = True
                break
            win = group[w0:w0 + WIN]
            prev_tail = group[max(0, w0 - CTX):w0]
            next_head = group[w0 + len(win):w0 + len(win) + CTX]
            ctx_prev = "\n".join(sg["text"] for sg in prev_tail)
            ctx_next = "\n".join(sg["text"] for sg in next_head)
            wtext = "\n".join(
                f"{i2+1}. {sg['text']}"
                for i2, sg in enumerate(win))
            out = bc.attribute_chapter(
                wtext, bc.ledger_text(book, ch_n),
                ts.get().get("director_url"),
                ts.get().get("director_model"),
                prev_context=ctx_prev, next_context=ctx_next)
            if out and out.get("segments"):
                bc.apply_labels(book, ch_n, win, out["segments"])
            done = min(total, done + len(win))
            book["attribution"] = {"running": True,
                                   "done": done,
                                   "total": total}
            bc.save_book(book_dir, book)
        if stopped:
            break
        book["attribution"] = {"running": True,
                               "done": done,
                               "total": total}
        bc.save_book(book_dir, book)
        push_library_update("scan-progress", book_dir.name)
    with _SCAN_LOCK:
        _SCAN_CANCEL.discard(name)
    book = bc.load_book(book_dir)
    if book is not None:
        if stopped:
            att = book.get("attribution") or {}
            att.update({"running": False, "stopped": True})
            book["attribution"] = att
            bc.save_book(book_dir, book)
            push_library_update("scan-stopped", name)
        else:
            book["attribution"] = {"running": False, "finished": True}
            bc.save_book(book_dir, book)
            push_library_update("scan-finished", name)
            # consolidate raw speaker labels into the cast, then remap
            if ts.get().get("director_enabled"):
                push_library_update("cast-syncing", name)
                merged = bc.merge_speakers_via_llm(
                    book, ts.get().get("director_url"),
                    ts.get().get("director_model"))
                if merged and merged.get("characters"):
                    nchars, remapped, unmatched = bc.sync_cast_from_merge(
                        book, merged["characters"])
                    bc.save_book(book_dir, book)
                    print(f"[cast-sync] {name}: {nchars} characters, "
                          f"{remapped} speakers remapped, "
                          f"{len(unmatched)} unclaimed labels")
                    push_library_update("cast-synced", name)
                else:
                    print(f"[cast-sync] {name}: merge unavailable — cast left "
                          f"empty; run 'Scan for characters' again",
                          file=sys.stderr)
                    push_library_update("cast-sync-failed", name)
    try:
        import director
        director.ollama_unload(ts.get().get("director_model"))
    except Exception:
        pass


def resume_interrupted_scans():
    """Resume character scans that were running when the server last stopped.

    A scan's progress (segment labels done) is persisted to book.json; on
    startup any book left with attribution.running=true is resumed over the
    chapters that still have unlabeled-or-uncertain segments. Terminal flag
    reset first so a crash during resume doesn't wedge the book.
    """
    import bookcast as bc

    resumed = 0
    for entry in sorted(BOOKS_DIR.iterdir()):
        if not (entry / "book.json").is_file():
            continue
        try:
            book = bc.load_book(entry)
        except Exception:
            # corrupt store: rotate it aside (same policy as init_book) so a
            # resume pass can never overwrite it with an empty skeleton.
            p = entry / bc.BOOK_JSON
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                (entry / f"{p.name}.corrupt-{stamp}").write_bytes(p.read_bytes())
                print(f"[scan-resume] {entry.name}: book.json corrupt; saved "
                      f"copy as {p.name}.corrupt-{stamp}", file=sys.stderr)
            except Exception as inner:
                print(f"[scan-resume] {entry.name}: corrupt book.json and "
                      f"backup failed ({inner})", file=sys.stderr)
            continue
        att = (book or {}).get("attribution") or {}
        if not att.get("running"):
            continue
        if was_scan_stopped(entry.name):
            # user explicitly stopped this book's scan before; don't resurrect
            continue
        if not att.get("total"):
            # legacy stale flag with no metadata: nothing to resume on
            book["attribution"] = {"running": False}
            bc.save_book(entry, book)
            continue
        # remaining = chapters that still have a non-null, uncertain speaker OR
        # with null speaker. Labeled+settled chapters are skipped entirely.
        remaining = sorted({sg["chapter"] for sg in book["segments"]
                            if sg.get("speaker") is None or sg.get("uncertain")})
        labeled = sum(1 for sg in book["segments"] if sg.get("speaker"))
        book["attribution"] = {"running": True,
                               "done": labeled,
                               "total": len(book["segments"]),
                               "resumed": True}
        bc.save_book(entry, book)
        resumed += 1
        print(f"[scan-resume] {entry.name}: resuming over "
              f"{len(remaining)} chapter(s)")
        threading.Thread(
            target=run_attribution_pass,
            args=(entry, tuple(remaining), True),
            daemon=True).start()
    if resumed:
        print(f"[scan-resume] resumed {resumed} interrupted scan(s)")


def main():
    @sio.on("connect")
    def _on_connect(sid, environ):
        print(f"[sio] client connected: {sid}")

    @sio.on("disconnect")
    def _on_disconnect(sid):
        print(f"[sio] client disconnected: {sid}")

    global PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    global PORT
    PORT = args.port

    # Ensure the epub drop box exists.
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    INBOX_DROPPED.mkdir(parents=True, exist_ok=True)

    books = list_books()
    print(f"[serve] Found {len(books)} book(s)")
    for b in books:
        print(f"        - {b['title']} ({b['duration']/60:.0f} min)")

    watcher = EPUBBuildWatcher()
    watcher.start()
    lib_watcher = LibraryWatcher()
    lib_watcher.start()
    resume_interrupted_scans()
    print(f"[epub-watcher] watching {INBOX_DIR} for *.epub (polls every {INBOX_POLL_SECONDS}s)")
    print("[epub-watcher] successfully built epubs move to .dropped/; failures to .dropped/*.error")

    with ThreadedHTTPServer((args.host, PORT), Handler) as httpd:
        ip = get_lan_ip()
        print(f"[serve] HTTP on {args.host}:{PORT}")
        print(f"[serve] LAN feed: http://{ip}:{PORT}/feed.xml")
        print(f"[serve] Press Ctrl+C to stop")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n[serve] stopped")


if __name__ == "__main__":
    main()
