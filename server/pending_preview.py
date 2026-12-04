"""pending preview: inspect an epub fast (metadata + chapter census)."""
import io
import re
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET

def LOCALNAME(tag):
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag

def inspect_epub(path):
    """Light metadata+TOC census on an epub; no extraction. Returns dict."""
    path = Path(path)
    out = {"file": path.name, "title": None, "author": None,
           "chapters": 0, "words": 0, "bytes": path.stat().st_size,
           "error": None}
    try:
        with zipfile.ZipFile(path) as z:
            # container -> opf
            root = ET.fromstring(z.read("META-INF/container.xml"))
            rootfile = next((e for e in root.iter()
                             if LOCALNAME(e.tag) == "rootfile"), None)
            opf_path = rootfile.get("full-path")
            opf = ET.fromstring(z.read(opf_path))
            meta = {}
            for el in opf:
                if LOCALNAME(el.tag) == "metadata":
                    for m in el:
                        n = LOCALNAME(m.tag)
                        if n in ("title", "creator") and m.text:
                            meta.setdefault(n, m.text.strip())
            out["title"] = meta.get("title")
            out["author"] = meta.get("creator")
            # spine census: count spine doc sections + visible text words
            words = 0
            sections = 0
            for el in opf:
                if LOCALNAME(el.tag) != "spine":
                    continue
                idrefs = [it.get("idref") for it in el
                          if LOCALNAME(it.tag) == "itemref"]
                ids = {}
                for e2 in opf:
                    if LOCALNAME(e2.tag) == "manifest":
                        for it in e2:
                            ids[it.get("id")] = (it.get("href"),
                                                 it.get("media-type", ""))
                for idref in idrefs:
                    href, mt = ids.get(idref, (None, ""))
                    if not href or "html" not in mt:
                        continue
                    target = [n for n in z.namelist()
                              if Path(n).name == Path(href).name]
                    if not target:
                        continue
                    body = z.read(target[0]).decode("utf-8", "replace")
                    # only count real prose blocks
                    body_text = re.sub(r"(?is)<(script|style)[^>]*>.*?"
                                       "</\\1>", "", body)
                    body_text = re.sub(r"<[^>]+>", " ", body_text)
                    w = len(body_text.split())
                    if w >= 12:   # skip cover/nav stubs
                        sections += 1
                        words += w
            out["chapters"] = sections
            out["words"] = words
    except Exception as e:
        out["error"] = str(e)
    return out
