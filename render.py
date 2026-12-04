#!/usr/bin/env python3
"""
render.py - narrate a book from an epub text dump.

Pipeline:
  1. split_chapters.py writes per-chapter .txt files + manifest.json
  2. For each chapter: prepend a "Chapter N" header, normalize numbers,
     split into <=MAX_CHUNK chunks
  3. Narrate each chunk via ollama /v1/audio/speech -> wav -> ffmpeg -> mp3
  4. Concatenate per-chapter mp3s into book.mp3 with a chapter cue track

Flat narration (no inflection): lfm3-omni has no hidden instruction channel
on /v1/audio/speech, so cue tags get read aloud. We narrate clean text;
swap the model later for a version that accepts tone.
"""
import http.client  # ensures urllib.error.IncompleteRead resolves (lazy circular import)
import subprocess, sys, os, re, json, argparse, tempfile, time, urllib.request, urllib.error
import shutil
from pathlib import Path

import tts_settings

_s = tts_settings.get()
VOICE = _s["voice"]
MODEL = _s["model"]
MAX_CHUNK = _s["chunk"]
API = "http://127.0.0.1:11434/v1/audio/speech"


def log(m): print(m, flush=True)
def err(m): print(f"   ! {m}", file=sys.stderr, flush=True)


import prep
def normalize(text): return prep.normalize(text)


def flatten(text):
    """Return text unchanged - flat narration, no tone cues (see module docstring)."""
    return text


def chapter_header(title):
    """Spoken header for the start of a chapter.
    The manifest title already reads naturally ('Chapter Three', 'Prologue',
    'Epilogue'), so we prepend it as a sentence: 'Chapter Three.' Returns
    None for prologue/epilogue so they open straight into the text."""
    t = title.strip()
    if t.upper() in ('PROLOGUE', 'EPILOGUE'):
        return None
    return f"{t}."


def prep_body(n, title, body):
    """Strip leading/trailing chapter-marker junk; return header + normalized body.

    The EPUB body can carry the chapter heading twice (a leading 'Chapter N'
    line and an inline 'CHAPTER N' from the <h1>/<a> markup). chapter_header()
    already speaks the title once, so drop every *leading* line that is blank
    or repeats the chapter marker -- otherwise the title is narrated again.
    """
    t_norm = (title or "").strip().lower()
    marker = re.compile(r"^\s*#?\s*chapter\s+\w", re.IGNORECASE)

    # Trailing "# Chapter N" artifact (belongs to next chapter)
    lines = body.strip().split("\n")
    while lines and marker.match(lines[-1]):
        lines.pop()
    while lines and not lines[-1].strip():
        lines.pop()

    # Leading blank lines + duplicate chapter heading ("Chapter 11", "CHAPTER 11")
    while lines:
        line = lines[0].strip()
        if not line:
            lines.pop(0)
            continue
        if marker.match(line) or line.lower() == t_norm or line.lower() == t_norm + ".":
            lines.pop(0)
            continue
        break

    body = "\n".join(lines).strip()
    header = chapter_header(title)
    return (header + "\n" if header else "") + body


def chunk_for_speech(text, maxc=MAX_CHUNK):
    """Break text into <=maxc-char chunks on sentence breaks."""
    parts = re.split(r'(?<=[.!?])\s+', text.replace("\n", " "))
    chunks, cur = [], ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if not cur:
            cur = p
        elif len(cur) + 1 + len(p) <= maxc:
            cur += " " + p
        else:
            chunks.append(cur)
            if len(p) > maxc:  # long sentence -> hard split by word
                cur = ""
                for w in p.split(" "):
                    if len(cur) + 1 + len(w) > maxc and cur:
                        chunks.append(cur)
                        cur = w
                    else:
                        cur = f"{cur} {w}".strip()
                if cur:
                    chunks.append(cur)
            else:
                cur = p
    if cur:
        chunks.append(cur)
    return chunks


def narrate(chunk, instruct="", voice_profile=None):
    """Narrate a text chunk (optionally with emotion instruct).
    Returns WAV bytes or None; engine chosen by settings/profile.
    voice_profile may be a saved-profile slug OR an inline voice dict."""
    import urllib.error
    import tts_engine
    if isinstance(voice_profile, dict):
        voice_profile = tts_engine.ephemeral_voice_profile(
            voice_profile.get("engine") or "ollama",
            voice=voice_profile.get("voice"),
            instruct=voice_profile.get("instruct"),
            qwen_speaker=voice_profile.get("qwen_speaker"),
            model=voice_profile.get("model"),
            tts_url=voice_profile.get("tts_url"),
            seed=voice_profile.get("seed"),
            qwen_language=voice_profile.get("qwen_language"),
            temperature=voice_profile.get("temperature"),
            top_k=voice_profile.get("top_k"),
            top_p=voice_profile.get("top_p"),
            repetition_penalty=voice_profile.get("repetition_penalty"),
            max_new_tokens=voice_profile.get("max_new_tokens"))
    for attempt in range(3):
        try:
            data = tts_engine.narrate(
                chunk, instruct,
                profile=voice_profile if isinstance(voice_profile, dict) else None,
                profile_slug=voice_profile if isinstance(voice_profile, str) else None)
            if not data or len(data) < 100:
                err(f"empty/tiny response ({len(data)} bytes)")
                return None
            return data
        except http.client.IncompleteRead as e:
            err(f"chunk incomplete ({len(e.partial)} bytes), retry {attempt+1}/3")
        except Exception as e:
            err(f"api error: {e}, retry {attempt+1}/3")
        time.sleep(2 * (attempt + 1))
    err("giving up on chunk")
    return None


def to_mp3(wav_bytes, out_mp3):
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", "-", "-c:a", "libmp3lame", "-q:a", "2", out_mp3],
        input=wav_bytes, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc.returncode == 0


def silence_mp3(ms, out_path):
    """Generate an mp3 of silence; returns path or None."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", f"{ms/1000:.3f}",
             "-c:a", "libmp3lame", "-b:a", "64k", str(out_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return out_path if proc.returncode == 0 else None
    except Exception:
        return None


def concat_segments(mp3_segments, out_mp3):
    if len(mp3_segments) == 1:
        import shutil
        shutil.copyfile(mp3_segments[0], out_mp3)
        return True
    tmp = tempfile.mkdtemp(prefix="concat_")
    lst = Path(tmp) / "list.txt"
    lst.write_text("\n".join(f"file '{os.path.abspath(s)}'" for s in mp3_segments))
    proc = subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
         "-c", "copy", out_mp3],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc.returncode == 0


def ffprobe_duration(f):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(f)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except (ValueError, AttributeError):
        return 0.0


def unload_model():
    """Free the Ollama runner: release MLX/KV-cache pages held by the daemon.

    The lfm3-audio MLX runner reserves (and gradually materializes) a huge
    worst-case KV cache for its 128k text context; over a long book the
    daemon accumulates tens of GB and macOS swaps to death. Unloading after
    every chapter forces a clean reset (~14s re-load cost, bounded memory).
    """
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate",
            data=json.dumps({"model": MODEL, "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        err(f"unload_model: {e}")


def write_chapter_markers(chapter_dirs, book_dir):
    """Assemble book.mp3 from per-chapter files, then embed chapter markers."""
    out = book_dir / "book.mp3"
    markers = book_dir / "markers.txt"
    # 1. Read the saved gap duration and concatenate it between chapters.
    try:
        saved_spacing = json.loads((book_dir / "book_meta.json").read_text()).get(
            "chapter_spacing", 0.8)
        gap_seconds = float(saved_spacing)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        gap_seconds = 0.8
    if gap_seconds not in (0.0, 0.4, 0.8, 1.2, 2.0):
        gap_seconds = 0.8
    silence = book_dir / "chapter_gap.mp3"
    chapters = [str(Path(cdir) / "chapter.mp3") for cdir in chapter_dirs]
    gap_duration = 0.0
    if len(chapters) > 1 and gap_seconds:
        if silence_mp3(round(gap_seconds * 1000), silence) is None:
            raise RuntimeError("could not generate configured chapter spacing")
        gap_duration = ffprobe_duration(silence)
    if len(chapters) == 1:
        shutil.copyfile(chapters[0], out)
    else:
        entries = []
        for j, c in enumerate(chapters):
            entries.append(f"file '{os.path.abspath(c)}'")
            if gap_seconds and j < len(chapters) - 1:
                entries.append(f"file '{os.path.abspath(silence)}'")
        cat_file = book_dir / "concat_list.txt"
        cat_file.write_text("\n".join(entries))
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
             "-i", str(cat_file), "-c", "copy", str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        cat_file.unlink()
        silence.unlink(missing_ok=True)

    # 2. Compute durations and write markers, including the inter-chapter gap.
    lines = ["#FFMETADATA1", "Title=FourthOption"]
    offset = 0.0
    for i, cdir in enumerate(chapter_dirs, start=1):
        dur = ffprobe_duration(Path(cdir) / "chapter.mp3")
        lines += [
            f"[Chapter {i}]",
            "TIMEBASE=1/1000",
            f"START={int(offset*1000)}",
            f"END={int((offset+dur)*1000)}",
            f"title=Chapter {i}",
        ]
        offset += dur + (gap_duration if i < len(chapter_dirs) else 0.0)
    markers.write_text("\n".join(lines))
    tmp = out.with_name(out.name.replace(".mp3", ".tmp.mp3"))
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(out),
         "-f", "ffmetadata", "-i", str(markers),
         "-map_metadata", "1", "-c", "copy", str(tmp)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    tmp.replace(out)
    markers.unlink()


def _direct_chunk_cues(chunk_text, url, model, batch_chars=2000):
    """Direct one render chunk in sentence batches; return cues or None.

    Returns a list of {emotion, text} covering the chunk verbatim. Batches
    that drift (integrity gate) are skipped — missing prose is reported by
    the returned coverage, not patched with invented text.
    """
    import re as _re
    # split on sentence enders followed by whitespace; captures the ender via
    # a capture group and rebuilds sentences with it.
    sentences = [s.strip() for s in _re.split(
        r'(?<=[.!?…])\s+', chunk_text.strip()) if s.strip()]
    sentences = [s for s in sentences if s.strip()]
    if not sentences:
        return None
    batches, cur = [], ""
    for s in sentences:
        if cur and len(cur) + 1 + len(s) > batch_chars:
            batches.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip() if cur else s
    if cur:
        batches.append(cur)
    out = []
    for b in batches:
        plan = director_direct_cached(b, url, model)
        if plan:
            out.extend({"emotion": p["emotion"], "text": p["text"]}
                       for p in plan)
    return out or None


_direct_cache = {}


def director_direct_cached(text, url, model):
    """direct_segment with a small result cache (same text -> same plan)."""
    key = (model, hash(text))
    if key not in _direct_cache:
        _direct_cache[key] = director_direct(text, url, model)
    return _direct_cache[key]


def director_direct(text, url, model):
    import director
    return director.direct_segment(text, url, model)


def render_book(book_dir: Path, voice_profile=None):
    manifest = json.loads((book_dir / "manifest.json").read_text())
    log(f"\n== {book_dir.name}: {len(manifest)} chapters ==")
    book_dir.mkdir(parents=True, exist_ok=True)
    # RENDERING marker: lets the UI/server know narration is in flight and
    # offers stop instead of re-render controls. Removed at the end.
    (book_dir / "RENDERING").write_text(
        f"started={time.time()}\n")
    import bookcast  # book.json layer: cast voices + delivery cues
    import voiced_plan
    import tts_engine
    import voiced_plan
    book_data = bookcast.load_book(book_dir)
    if book_data and book_data.get("cast"):
        log(f"  cast: {len(book_data['cast'])} character(s)")

    chapter_dirs = []
    for ch in manifest:
        i = ch["n"]
        title = ch["title"]
        import textprep as _tp  # noqa: E402 (local import keeps module decoupled)
        body = _tp.resolved_text(book_dir, ch["body_file"])
        if body is None:
            body = Path(ch["body_file"]).read_text(encoding="utf-8")
        text = flatten(prep_body(i, title, normalize(body)))
        # voiced plan: quote spans read by the character, tags/narration by
        # the narrator — driven by the scan's per-segment attribution
        parts = voiced_plan.build_voiced_parts(book_data, i, text)
        chunks = voiced_plan.merge_parts(parts, MAX_CHUNK)
        log(f"  Ch {i:2d}/{len(manifest)}: {len(chunks)} voiced parts, {len(text)} chars")

        chdir = book_dir / f"chapter_{i:03d}"
        chapter_target = chdir / "chapter.mp3"
        # A chapter counts as rendered only if chapter.mp3 exists AND no REDO
        # flag was left; a REDO marker means a previous pass failed chunks and
        # the audio is incomplete, so it must be re-rendered.
        # stale-audio invalidation: if book.json marks this chapter's audio
        _stale = False
        if chapter_target.exists():
            try:
                _led = (book_data or {}).get("chapters") or []
                _c = next((c for c in _led if c.get("n") == i), None)
                if _c and _c.get("audioStale") and chapter_target.stat().st_mtime < _c["audioStale"]:
                    _stale = True
                    log(f"  Ch {i:2d}/{len(manifest)}: STALE (voice/text changed) - rebuilding")
            except Exception:
                pass
        if (chapter_target.exists() and chapter_target.stat().st_size > 1000
                and not (chdir / "REDO").exists() and not _stale):
            dur = ffprobe_duration(chapter_target)
            log(f"  Ch {i:2d}/{len(manifest)}: SKIP (already rendered, {dur/60:.1f} min)")
            chapter_dirs.append(chdir)
            continue
        chdir.mkdir(parents=True, exist_ok=True)
        chapter_dirs.append(chdir)

        segs = []
        failed = 0
        plan = None
        # Director batching: a 35B director rewrites prose on ~1.4K-char
        # inputs (drops clauses), but is faithful up to ~2K chars when the
        # input is VERBATIM (verified: 12-sentence batches byte-faithful, 3/3).
        # So per render chunk, re-split into ~2K-char sentence batches, direct
        # each batch, and re-join per batch into {text: emotion} cues. A
        # batch that fails the integrity gate just contributes no cue —
        # prose is never altered; we only lose delivery nuance for it.
        chunk_cues = {}
        if tts_settings.get().get("director_enabled"):
            import director
            directed = 0
            for j, (c, c_spk, c_pause) in enumerate(chunks, start=1):
                cues = _direct_chunk_cues(
                    c, tts_settings.get().get("director_url"),
                    tts_settings.get().get("director_model"))
                if cues:
                    chunk_cues[j] = cues
                    directed += 1
            director.ollama_unload(tts_settings.get().get("director_model"))
            if directed:
                log(f"  Ch {i:2d}: directed {directed}/{len(chunks)} chunks")
            else:
                log(f"  Ch {i:2d}: director failed; flat narration fallback")
        for j, (c, c_spk, c_pause) in enumerate(chunks, start=1):
            # cooperative stop: a STOP flag file ends the render cleanly;
            # rendered chapters stay cached, resume happens on next start
            if (book_dir / "STOP").exists():
                log(f"  Ch {i:2d}: STOP requested — halting render "
                    f"({j-1}/{len(chunks)} chunks done)")
                (book_dir / "STOP").unlink(missing_ok=True)
                (book_dir / "RENDERING").unlink(missing_ok=True)
                return None
            instruct = ""
            voiced_text = c
            chunk_profile = voice_profile
            # voice resolution comes straight from the voiced plan: c_spk is a
            # character cid for quote spans, None for narration/tag spans
            if c_spk:
                prof = bookcast.voice_for_speaker(
                    book_data, c_spk,
                    (voice_profile or {}).get("slug")
                    if isinstance(voice_profile, dict) else voice_profile)
                if isinstance(prof, dict):
                    # inline voice settings carried on the cast entry
                    # (temporary voice, not a saved profile). Normalize
                    # engine defaults (model/tts_url) before narrate().
                    chunk_profile = tts_engine.ephemeral_voice_profile(
                        prof.get("engine") or "ollama",
                        voice=prof.get("voice"),
                        instruct=prof.get("instruct"),
                        qwen_speaker=prof.get("qwen_speaker"),
                        model=prof.get("model"),
                        tts_url=prof.get("tts_url"))
                elif prof and tts_engine.get_voice_profile(prof):
                    chunk_profile = tts_engine.get_voice_profile(prof)
            elif chunk_cues.get(j):
                # chunk was directed: find the cue whose text leads this chunk
                # (the per-chunk plan texts reassemble the chunk verbatim).
                for cue in chunk_cues[j]:
                    head = c.strip()[:40]
                    if head and head in cue["text"]:
                        instruct = cue["emotion"]
                        break
            wav = narrate(bookcast.apply_lexicon(book_data, voiced_text) if book_data else voiced_text,
                          instruct, voice_profile=chunk_profile)
            if wav is None:
                err(f"ch{i}.chunk{j} failed after retries")
                failed += 1
                continue
            seg = chdir / f"seg_{j:03d}.mp3"
            if to_mp3(wav, str(seg)):
                segs.append(str(seg))
                if c_pause:
                    pz = silence_mp3(int(c_pause), chdir / f"seg_{j:03d}_pause.mp3")
                    if pz:
                        segs.append(pz)
        unload_model()
        if failed:
            # Chapter incomplete: never concatenate a partial chapter (it would
            # be cached and skipped on later runs). Remove partial segs and flag
            # for redo via a marker; next render pass retries the whole chapter.
            for seg in segs:
                Path(seg).unlink(missing_ok=True)
            (chdir / "REDO").write_text(f"chunks={len(chunks)} failed={failed}")
            err(f"ch{i}: incomplete ({failed}/{len(chunks)} chunks failed) — flagged REDO, not cached")
            if chdir in chapter_dirs:
                chapter_dirs.remove(chdir)
        elif segs:
            concat_segments(segs, chdir / "chapter.mp3")
            dur = ffprobe_duration(chdir / "chapter.mp3")
            log(f"     -> chapter.mp3 ({dur/60:.1f} min)")
            if book_data:
                for s in book_data.get("segments", []):
                    if s["chapter"] == i:
                        s["audio"] = f"chapter_{i:03d}/chapter.mp3"
                        s["offset"] = None  # per-seg offsets need stream copy timing
                bookcast.save_book(book_dir, book_data)
        else:
            err(f"ch{i}: no segments rendered")

    # Retry pass: chapters flagged REDO (API flake) are re-rendered in full.
    # Chapter render code above stays single-shot; failures persist as REDO so
    # this pass (or a later render_book run) finishes them.
    for _pass in range(3):
        redo = [d for d in book_dir.glob("chapter_*") if (d / "REDO").exists()]
        if not redo:
            break
        log(f"\n== retry pass {_pass+1}: {len(redo)} flagged chapters ==")
        for chdir in redo:
            if chdir in chapter_dirs:
                chapter_dirs.remove(chdir)
            n = int(chdir.name.split("_")[1])
            ch = next(c for c in manifest if c["n"] == n)
            # remove stale partial audio + flag, then re-run the same flow
            (chdir / "chapter.mp3").unlink(missing_ok=True)
            for seg in chdir.glob("seg_*.mp3"):
                seg.unlink()
            (chdir / "REDO").unlink()

        for ch in manifest:
            i = ch["n"]
            chdir = book_dir / f"chapter_{i:03d}"
            if not (chdir / "REDO").exists() and (chdir / "chapter.mp3").exists():
                continue  # done or never attempted; only REDO chapters re-render
            title = ch["title"]
            import textprep as _tp  # noqa: E402
            body = _tp.resolved_text(book_dir, ch["body_file"])
            if body is None:
                body = Path(ch["body_file"]).read_text(encoding="utf-8")
            text = flatten(prep_body(i, title, normalize(body)))
            chunks = chunk_for_speech(text)
            log(f"  Ch {i:2d}/{len(manifest)}: retry ({len(chunks)} chunks, {len(text)} chars)")
            segs = []
            failed = 0
            for j, (c, c_spk, c_pause) in enumerate(chunks, start=1):
                wav = narrate(c)
                if wav is None:
                    err(f"ch{i}.chunk{j} failed after retries")
                    failed += 1
                    continue
                seg = chdir / f"seg_{j:03d}.mp3"
                if to_mp3(wav, str(seg)):
                    segs.append(str(seg))
            unload_model()
            if failed:
                for seg in segs:
                    Path(seg).unlink(missing_ok=True)
                (chdir / "REDO").write_text(f"chunks={len(chunks)} failed={failed}")
                err(f"ch{i}: retry incomplete ({failed}/{len(chunks)} failed) — still REDO")
            elif segs:
                if chdir not in chapter_dirs:
                    chapter_dirs.append(chdir)
                concat_segments(segs, chdir / "chapter.mp3")
                dur = ffprobe_duration(chdir / "chapter.mp3")
                log(f"     -> chapter.mp3 ({dur/60:.1f} min) RETRY OK")

    if chapter_dirs:
        write_chapter_markers(chapter_dirs, book_dir)
        total = ffprobe_duration(book_dir / "book.mp3")
        log(f"\n== {book_dir.name}: book.mp3 ({total/3600:.1f} h, {len(chapter_dirs)} chapters) ==")
        (book_dir / "RENDERING").unlink(missing_ok=True)
        return book_dir / "book.mp3"
    (book_dir / "RENDERING").unlink(missing_ok=True)
    err("no chapters rendered; no book.mp3 produced")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("book_dir")
    ap.add_argument("--voice", default=VOICE)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--chunk", type=int, default=MAX_CHUNK)
    args = ap.parse_args()
    VOICE, MODEL, MAX_CHUNK = args.voice, args.model, args.chunk
    render_book(Path(args.book_dir))
