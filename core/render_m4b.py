#!/usr/bin/env python3
"""
Build a book.m4b audiobook from existing per-chapter chapter.mp3 files.

Pipeline:
  1. Convert each chapter.mp3 to AAC (.m4b) with ffmpeg.
  2. Concatenate the AAC tracks and embed ffmetadata (book title/author/album
     plus real [CHAPTER] markers) in a single ffmpeg pass.
  3. Embed the cover image with mutagen (ffmpeg can't write cover art).

Responsibility split matters: this ffmpeg build does not emit real m4b chapter
atoms from ffmetadata when concatenating, but mutagen's save() never writes the
separate chapters container and only handles the tags dict. Using both tools for
what each does well yields a proper .m4b with navigable chapters, title/author,
and cover art.

Input layout (default): the render.py-style book directory containing
chapter_NNN/chapter.mp3 files and a manifest.json with chapter titles, plus an
optional book_meta.json with title/author and a cover.jpg.

Output: <book_dir>/book.m4b (the existing book.mp3 is left untouched).
"""

import json
import subprocess
import sys
from pathlib import Path

from mutagen.mp4 import MP4, MP4Cover

# AAC bitrate for narration audio (mono source). 96 kbps is plenty.
AAC_BITRATE = "96k"


def ffprobe_duration(f):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(f)],
        capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except (ValueError, AttributeError):
        return 0.0


def encode_chapter(src_mp3, dest_m4b):
    """Convert a chapter.mp3 to an AAC .m4b (single audio track)."""
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(src_mp3),
         "-c:a", "aac", "-b:a", AAC_BITRATE, "-y", str(dest_m4b)],
        capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed for {src_mp3}: {r.stderr[-500:]!r}")


def build_ffmetadata(book_dir, manifest, gap_seconds=0.8):
    """Generate ffmetadata chapter markers with inter-chapter gaps."""
    lines = ["#FFMETADATA1",
             "title=%s" % book_title(book_dir),
             "artist=%s" % book_author(book_dir),
             "album=%s" % book_title(book_dir)]
    offset = 0.0
    for i, ch in enumerate(manifest, start=1):
        dur = ffprobe_duration(book_dir / f"chapter_{i:03d}" / f"chapter{i:03d}.m4b")
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000000000",
            f"START={int(offset*1e9)}",
            f"END={int((offset+dur)*1e9)}",
            f"title={ch['title']}",
        ]
        offset += dur + (gap_seconds if i < len(manifest) else 0.0)
    return "\n".join(lines)


def book_title(book_dir):
    meta = json.loads((book_dir / "book_meta.json").read_text())
    return meta.get("title", "Unknown Title")


def book_author(book_dir):
    meta = json.loads((book_dir / "book_meta.json").read_text())
    return meta.get("author", "Unknown Author")


def concatenate_with_metadata(chapter_m4bs, out_m4b, ffmetadata):
    """Concatenate AAC tracks and write book metadata + chapters in one pass."""
    m4b_path = Path(out_m4b)
    concat_list = m4b_path.with_suffix(".concat_list.txt")
    ffmeta_path = m4b_path.with_suffix(".ffmetadata.txt")
    concat_list.write_text(
        "\n".join(f"file '{Path(c).absolute()}'" for c in chapter_m4bs))
    ffmeta_path.write_text(ffmetadata)
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
             "-i", str(concat_list),
             "-f", "ffmetadata", "-i", str(ffmeta_path),
             "-map_metadata", "1",
             "-c", "copy", str(m4b_path)],
            capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(
                f"ffmpeg concat failed: {r.stderr[-800:]!r}")
    finally:
        concat_list.unlink(missing_ok=True)
        ffmeta_path.unlink(missing_ok=True)


def embed_cover(m4b_path, cover_jpg):
    """Embed cover art with mutagen (ffmpeg can't write cover)."""
    if not cover_jpg or not Path(cover_jpg).exists():
        print(f"warning: cover not found at {cover_jpg}, skipping",
              file=sys.stderr)
        return
    data = Path(cover_jpg).read_bytes()
    if data[:2] != b"\xff\xd8":  # not a JPEG
        print(f"warning: {cover_jpg} is not a JPEG, skipping", file=sys.stderr)
        return
    f = MP4(str(m4b_path))
    f["covr"] = [MP4Cover(data)]
    f.save()


def build(book_dir, cover_jpg=None):
    """Build book.m4b inside book_dir. Returns path to the output .m4b."""
    book_dir = Path(book_dir)
    manifest = json.loads((book_dir / "manifest.json").read_text())

    out_m4b = book_dir / "book.m4b"
    if out_m4b.exists():
        print(f"skipping: {out_m4b.name} already exists", file=sys.stderr)
        return out_m4b

    # Encode chapters once; insert the selected AAC silence track only in the
    # final concat so a spacing change never requires re-encoding narration.
    chapter_m4bs = []
    for i in range(1, len(manifest) + 1):
        src = book_dir / f"chapter_{i:03d}" / "chapter.mp3"
        dst = book_dir / f"chapter_{i:03d}" / f"chapter{i:03d}.m4b"
        if dst.exists():
            print(f"[1/2] Skip {i:3d}/{len(manifest)} (already encoded)")
        else:
            print(f"[1/2] Encoding {i:3d}/{len(manifest)}")
            encode_chapter(src, dst)
        chapter_m4bs.append(str(dst))

    try:
        saved_spacing = json.loads((book_dir / "book_meta.json").read_text()).get(
            "chapter_spacing", 0.8)
        gap_seconds = float(saved_spacing)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        gap_seconds = 0.8
    if gap_seconds not in (0.0, 0.4, 0.8, 1.2, 2.0):
        gap_seconds = 0.8

    gap_track = book_dir / "chapter_gap.m4b"
    tracks = []
    actual_gap = 0.0
    if len(chapter_m4bs) > 1 and gap_seconds:
        gap_track.unlink(missing_ok=True)
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", f"{gap_seconds:.3f}",
             "-c:a", "aac", "-b:a", AAC_BITRATE, "-y", str(gap_track)],
            capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"could not generate chapter gap: {r.stderr[-500:]!r}")
        actual_gap = ffprobe_duration(gap_track)

    for i, chapter in enumerate(chapter_m4bs):
        tracks.append(chapter)
        if actual_gap and i < len(chapter_m4bs) - 1:
            tracks.append(str(gap_track))

    # Concatenate + embed metadata + chapters.
    print(f"[2/2] Concatenating {len(chapter_m4bs)} chapters -> {out_m4b.name}")
    ffmetadata = build_ffmetadata(book_dir, manifest, actual_gap)
    try:
        concatenate_with_metadata(tracks, out_m4b, ffmetadata)
    finally:
        gap_track.unlink(missing_ok=True)

    # Cover art last so the metadata pass is what drives the final file.
    print("[3/3] Embedding cover")
    cover_jpg = Path(cover_jpg) if cover_jpg else book_dir / "cover.jpg"
    embed_cover(out_m4b, cover_jpg)

    dur = ffprobe_duration(out_m4b)
    print(f"Done: {out_m4b} ({dur/3600:.1f} h, {len(manifest)} chapters)")
    return out_m4b


if __name__ == "__main__":
    book_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("FourthOption")
    cover = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    build(book_dir, cover)
