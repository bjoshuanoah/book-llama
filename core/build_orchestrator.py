#!/usr/bin/env python3
"""
build_orchestrator.py - turn an .epub into a rendered book.m4b in one shot.

Pipeline:
  1. Parse the EPUB (a zip): OPF gives us title/author; the nav TOC gives us
     chapter order and titles; the body files give us the text.
  2. Extract one clean text file per "chapterish" TOC entry
     (Prologue / Epilogue / Chapter N). The epub TOC is the source of truth for
     order; the <h2> header inside each entry is the source of truth for the
     title (the <title> tag is frequently wrong in produced epubs).
  3. Write the manifest.json and per-chapter txt files that render.py expects.
  4. Run render.py's render_book() -> book.mp3 (uses the active voice model).
  5. Build book.m4b with render_m4b's build() -> AAC, chapter markers, cover.

This module is the thin orchestration layer the user asked for: it owns the EPUB
decode and reuses the existing renderers, so their contracts don't change.

Usage:
    python3 build_orchestrator.py <input.epub> [output_dir]

<output_dir> defaults to <input_stem> at the repo root. render_m4b needs mutagen;
if it is unavailable the mp3 (book.mp3) is still produced and the caller logs it.
"""
import json
import posixpath
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

LOCALNAME = lambda tag: tag.split("}")[-1]
CHP_RE = re.compile(r"^(?:CHAPTER|PROLOGUE|EPILOGUE)\b", re.IGNORECASE)


def slugify(name):
    """URL-safe directory name: lowercase, single dashes, alphanumerics only.

    Used for book dirs so LAN feed URLs stay clean (no spaces or HTML
    escapes). Example: 'James Patterson - Eruption' -> 'james-patterson-eruption'.
    """
    s = re.sub(r"[^\w\s-]", "", name.lower())
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s



def _chapterish(title):
    return bool(CHP_RE.match((title or "").strip()))


def _text(el):
    return (el.text or "").strip() if el is not None and el.text else ""


# --- EPUB parsing -----------------------------------------------------------

def parse_metadata(z, opf):
    """Return {title, author} from the OPF metadata section.

    Some produced epubs carry duplicate dc:title/dc:creator entries (the second
    is often junk); only the first is authoritative.
    """
    meta = {}
    for el in opf:
        if LOCALNAME(el.tag) == "metadata":
            for c in el:
                tag = LOCALNAME(c.tag)
                if tag == "title" and "title" not in meta:
                    meta["title"] = _text(c)
                elif tag == "creator" and "author" not in meta:
                    meta["author"] = _text(c)
                elif tag == "date" and "date" not in meta:
                    meta["date"] = _text(c)
    return meta


def _extract_cover(z, opf, out_dir):
    """Extract cover art from the OPF manifest into out_dir/cover.jpg. Returns path or None.

    Resolution order (EPUB 2/3 conventions):
      1. manifest item with properties containing "cover-image"/"cover"
      2. <meta name="cover" content="..."> pointing at a manifest item id
      3. manifest item whose id is "cover" / starts with "cover"
      4. last resort: first image item (some epubs ship a lone interior image)
    """
    manifest = next((e for e in opf if LOCALNAME(e.tag) == "manifest"), None)
    if manifest is None:
        return None

    def _item_href(pred):
        for it in manifest:
            if LOCALNAME(it.tag) == "item" and pred(it):
                return it.get("href")
        return None

    cover_href = _item_href(
        lambda it: "cover" in (it.get("properties") or "").split())
    if not cover_href:
        meta_cover = None
        for el in opf:
            if LOCALNAME(el.tag) == "metadata":
                for m in el:
                    if m.get("name") == "cover":
                        meta_cover = m.get("content")
        if meta_cover:
            cover_href = _item_href(lambda it: it.get("id") == meta_cover)
    if not cover_href:
        cover_href = _item_href(
            lambda it: (it.get("id") or "").lower().startswith("cover"))
    if not cover_href:
        cover_href = _item_href(
            lambda it: "image" in (it.get("media-type") or ""))

    if not cover_href:
        return None
    target = [n for n in z.namelist() if Path(n).name == Path(cover_href).name]
    if not target:
        return None
    data = z.read(target[0])
    if data[:2] != b"\xff\xd8":  # render_m4b requires JPEG
        return None
    out_path = out_dir / "cover.jpg"
    out_path.write_bytes(data)
    return out_path


def _clean_body(body):
    """Strip markup and normalize punctuation for TTS."""
    # strip script/style, tags, collapse whitespace, normalize quotes
    body = re.sub(r"(?s)<script.*?</script>", "", body)
    body = re.sub(r"(?s)<style.*?</style>", "", body)
    # Block-level tags -> newline boundaries; inline tags removed WITHOUT
    # inserting spaces so words split across inline markup rejoin
    # (dropcap "<span>R</span>ain" -> "Rain"); quotes -> ASCII for TTS.
    body = re.sub(r"(?i)<(?:br|p|div|section|h[1-6]|blockquote|li|ul|ol|tr)[^>]*/?>", "\n", body)
    body = re.sub(r"<[^>]+>", "", body)
    # Unicode quotes -> ASCII (TTS-safe); okina U+2018 used as apostrophe
    body = (body
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("&#8217;", "'")
        .replace("&#8216;", "'")
        .replace("&#8211;", "\u2014")
        .replace("&#8220;", '"')
        .replace("&#8221;", '"')
        .replace("&#8212;", "\u2014")
        .replace("&amp;", "&")
        .replace("&#160;", " ")
        .replace("\u00a0", " ")
    )
    body = re.sub(r"\n{3,}", "\n\n", body)
    body = "\n".join(line.strip() for line in body.split("\n")).strip()
    return body


_NCX_CHAPTER_RE = re.compile(r"^(?:CHAPTER|PROLOGUE|EPILOGUE)\b|\d+\s*[.:]\s|\d+$", re.IGNORECASE)


def _ncx_anchor_fallback(z, opf_path):
    """Split part-file bodies at NCX anchor points.

    Some epubs (e.g. Scholastic) render chapter headings as images (no <h1>/<h2>
    anywhere), so spine-file parsing can't name chapters. The .ncx still labels
    each chapter ("1".."27") and points at an in-file anchor
    (e.g. OEBPS/X.html#toc_marker-5-1). Split each referenced file at its
    anchors; emit the chunks whose label is chapterish.
    """
    ncx_name = next((n for n in z.namelist() if n.lower().endswith(".ncx")), None)
    if not ncx_name:
        return []
    ncx = ET.fromstring(z.read(ncx_name))
    base = posixpath.dirname(opf_path)

    # (anchor_id -> label) per resolved file path, plus per-file nav order.
    per_file = {}   # zentry -> {anchor_id: label or None}
    order = []      # zentry, in ncx order of first appearance
    for np in ncx.iter():
        if LOCALNAME(np.tag) != "navPoint":
            continue
        label = None
        src = None
        for c in np:
            if LOCALNAME(c.tag) == "navLabel":
                for t in c:
                    if LOCALNAME(t.tag) == "text":
                        label = _text(t)
            elif LOCALNAME(c.tag) == "content":
                src = c.get("src")
        if not label or not src:
            continue
        path, _, anchor = src.partition("#")
        zentry = posixpath.normpath(posixpath.join(base, path)) if base else path
        target = [n for n in z.namelist() if n == zentry]
        if not target:  # href may already be zip-absolute
            target = [n for n in z.namelist() if Path(n).name == Path(path).name]
            if not target:
                continue
            zentry = target[0]
        if zentry not in per_file:
            per_file[zentry] = {}
            order.append(zentry)
        per_file[zentry][anchor] = label

    toc = []
    for zentry in order:
        anchors = per_file[zentry]
        body = z.read(zentry).decode("utf-8", "replace")
        # split positions: start index of each element carrying a known id
        cuts = []
        for anchor in anchors:
            if anchor:
                m = re.search(rf'(?is)(<[a-z]+[0-9]?\b[^>]*\bid=["\']{re.escape(anchor)}["\'][^>]*>)', body)
                if not m:
                    continue
                cuts.append((m.start(), anchor))
            else:
                cuts.append((0, anchor))  # whole-file nav target
        cuts.append((len(body), "__end_marker__"))
        cuts.sort()
        for i, (start, anchor) in enumerate(cuts):
            label = anchors[anchor] if anchor in anchors else None
            if label is None:
                continue
            if not _NCX_CHAPTER_RE.match(label.strip()):
                continue
            end = cuts[i + 1][0] if i + 1 < len(cuts) else len(body)
            chunk = _clean_body(body[start:end])
            if not chunk:
                continue
            title = label.strip()
            if re.fullmatch(r"\d+", title):
                title = f"Chapter {title}"
            else:
                title = title.title()
            toc.append((Path(zentry).name, title, chunk))
    return toc


def parse_toc(z):
    """Return list of chapter entries [(href_basename, title, body_text)].

    Reading order comes from the OPF spine (itemref idrefs). Per-file titles come
    from the <h2> header inside each body (the authoritative source); <title> is a
    fallback when no <h2> is present. Only "chapterish" entries
    (Prologue / Epilogue / Chapter N) are kept. If the spine pass yields nothing
    (image-only headings, anchor-split epubs), fall back to .ncx anchors.
    """
    root = ET.fromstring(z.read("META-INF/container.xml"))
    rootfile = next((e for e in root.iter() if LOCALNAME(e.tag) == "rootfile"), None)
    opf_path = rootfile.get("full-path")
    opf = ET.fromstring(z.read(opf_path))

    # spine order -> idrefs
    idrefs = []
    for el in opf:
        if LOCALNAME(el.tag) == "spine":
            idrefs = [it.get("idref") for it in el if LOCALNAME(it.tag) == "itemref"]
            break
    # idref -> href from manifest
    items = {}
    for el in opf:
        if LOCALNAME(el.tag) == "manifest":
            for it in el:
                if LOCALNAME(it.tag) == "item":
                    items[it.get("id")] = it.get("href")

    toc = []
    for idref in idrefs:
        href = items.get(idref)
        if not href:
            continue
        target = [n for n in z.namelist() if Path(n).name == Path(href).name]
        if not target:
            continue
        body = z.read(target[0]).decode("utf-8", "replace")
        # title: prefer <h2> (authoritative), fall back to <title>
        h2 = re.search(r"(?si)<h2[^>]*>(.*?)</h2>", body)
        if h2 and _chapterish(h2.group(1)):
            title = re.sub(r"<[^>]+>", "", h2.group(1)).strip().title()
        else:
            title_el = re.search(r"(?si)<title>(.*?)</title>", body)
            title = re.sub(r"<[^>]+>", "", title_el.group(1)).strip().title() if title_el else ""
        if not _chapterish(title):
            continue
        # strip script/style, tags, collapse whitespace, normalize quotes
        body = re.sub(r"(?s)<script.*?</script>", "", body)
        body = re.sub(r"(?s)<style.*?</style>", "", body)
        # Block-level tags -> newline boundaries; inline tags removed WITHOUT
        # inserting spaces so words split across inline markup rejoin
        # (dropcap "<span>R</span>ain" -> "Rain"); quotes -> ASCII for TTS.
        body = re.sub(r"(?i)<(?:br|p|div|section|h[1-6]|blockquote|li|ul|ol|tr)[^>]*/?>", "\n", body)
        body = re.sub(r"<[^>]+>", "", body)
        # Unicode quotes -> ASCII (TTS-safe); okina U+2018 used as apostrophe
        body = (body
            .replace("\u2018", "'")
            .replace("\u2019", "'")
            .replace("\u201c", '"')
            .replace("\u201d", '"')
            .replace("&#8217;", "'")
            .replace("&#8216;", "'")
            .replace("&#8211;", "\u2014")
            .replace("&#8220;", '"')
            .replace("&#8221;", '"')
            .replace("&#8212;", "\u2014")
            .replace("&amp;", "&")
            .replace("&#160;", " ")
            .replace("\u00a0", " ")
        )
        body = re.sub(r"\n{3,}", "\n\n", body)
        body = "\n".join(line.strip() for line in body.split("\n")).strip()
        if not body:
            continue
        toc.append((Path(href).name, title, body))

    if not toc:
        toc = _ncx_anchor_fallback(z, opf_path)
    return toc, opf_path


# --- orchestration ----------------------------------------------------------

def build(epub_path, out_dir=None, do_m4b=True, do_render=True):
    epub_path = Path(epub_path)
    sidecar = epub_path.parent / (epub_path.stem + ".voice_profile.json")
    chosen_profile = None
    if sidecar.is_file():
        try:
            chosen_profile = json.loads(sidecar.read_text()).get("voice_profile")
        except Exception:
            chosen_profile = None
    out_dir = Path(out_dir or slugify(epub_path.stem))
    out_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(epub_path) as z:
        root = ET.fromstring(z.read("META-INF/container.xml"))
        rootfile = next(e for e in root.iter() if LOCALNAME(e.tag) == "rootfile")
        opf_path = rootfile.get("full-path")
        opf = ET.fromstring(z.read(opf_path))
        meta = parse_metadata(z, opf)
        toc, _ = parse_toc(z)
        # cover art: extract the first image referenced in the OPF manifest into out_dir
        cover = _extract_cover(z, opf, out_dir)

    if not toc:
        raise ValueError(f"no chapterish entries found in {epub_path}")

    title = meta.get("title") or epub_path.stem
    author = meta.get("author") or "Unknown Author"
    print(f"== {title} — {author} — {len(toc)} chapters ==")
    print(f"cover: {'present' if cover else 'none'}")

    # write per-chapter txt + manifest.json + book_meta.json
    manifest = []
    for i, (_fname, ch_title, body) in enumerate(toc, start=1):
        safe = re.sub(r"[^\w\s-]", "", ch_title)[:40].strip().replace(" ", "_")
        body_path = out_dir / f"{i:03d}_{safe}.txt"
        body_path.write_text(body, encoding="utf-8")
        manifest.append({"n": i, "title": ch_title, "body_file": str(body_path)})
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    book_meta = {"title": title, "author": author, "narrated": do_render}
    if chosen_profile:
        book_meta["voice_profile"] = chosen_profile
    if meta.get("date"):
        book_meta["date"] = meta["date"]
    (out_dir / "book_meta.json").write_text(
        json.dumps(book_meta, indent=2), encoding="utf-8"
    )
    print(f"wrote {len(manifest)} chapters to {out_dir}")

    # auto text review: apply the safe mechanical cleanups (page numbers,
    # repeated headers, first-line repeats, HTML residue, entities) to
    # .clean sidecars right away, so the Text Review tab on first load only
    # shows director/manual items instead of hundreds of page-number rows.
    # Originals are preserved; findings are recomputed from sidecars.
    try:
        import textprep
        res = textprep.apply_fixes(out_dir)
        findings = textprep.find_issues(out_dir)
        n_dir = sum(1 for f in findings
                    if f.get("kind") in ("html_entity", "allcaps_run"))
        print(f"text review: {res.get('written', 0)} chapters cleaned, "
              f"{res.get('applied', 0)} auto fixes applied; "
              f"{len(findings)} findings left "
              f"({n_dir} director, {len(findings) - n_dir} manual)")
    except Exception as e:
        print(f"text review skipped: {e}", file=sys.stderr)

    # render audio -> book.mp3
    book_mp3 = None
    if do_render:
        import render
        book_mp3 = render.render_book(out_dir, voice_profile=chosen_profile)
        if book_mp3 is None:
            raise RuntimeError("render failed: no book.mp3 produced")

    # build book.m4b (cover + chapter markers) via render_m4b
    book_m4b = None
    if do_m4b:
        import render_m4b
        cover_path = str(cover) if cover is not None else None
        book_m4b = render_m4b.build(out_dir, cover_path)
        if book_m4b is None:
            raise RuntimeError("render_m4b failed: no book.m4b produced")

    print(f"== DONE: {book_m4b or book_mp3} ==")
    return book_m4b or book_mp3


def main(argv):
    if len(argv) < 2:
        print(f"usage: {argv[0]} <input.epub> [output_dir]", file=sys.stderr)
        return 2
    epub = Path(argv[1])
    out = Path(argv[2]) if len(argv) > 2 else None
    build(epub, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
