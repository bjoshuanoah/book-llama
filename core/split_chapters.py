"""
split_chapters.py - extract book chapters from an EPUB-derived text file.

The EPUB page markers (single digits/numbered lines like '5', '10') are NOT
chapter titles - they're page numbers. Real chapter titles are uppercase headers
like 'PROLOGUE', 'CHAPTER ONE', 'CHAPTER FOUR' scattered throughout the body.
"""
import re
import sys
import json
import pathlib

WORD_TO_NUM = {
    'zero':0,'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,
    'eight':8,'nine':9,'ten':10,'eleven':11,'twelve':12,'thirteen':13,
    'fourteen':14,'fifteen':15,'sixteen':16,'seventeen':17,'eighteen':18,
    'nineteen':19,'twenty':20,'thirty':30,'forty':40,'fifty':50,'sixty':60,
    'seventy':70,'eighty':80,'ninety':90
}

def title_to_num(line):
    s = line.strip()
    m = re.match(r'^(?:CHAPTER|PROLOGUE|EPILOGUE)\s+(.+)$', s, re.IGNORECASE)
    if m:
        word = m.group(1).replace('-', ' ').lower().strip()
        nums = []
        for w in word.split():
            if '-' in w:
                for part in w.split('-'):
                    if part in WORD_TO_NUM: nums.append(WORD_TO_NUM[part])
            elif w in WORD_TO_NUM:
                nums.append(WORD_TO_NUM[w])
        nums = [n for n in nums if n is not None]
        if nums:
            return sum(nums) if len(nums) <= 2 else nums[-1]
        return None
    if re.match(r'^(?:PROLOGUE|EPILOGUE)\s*$', s, re.IGNORECASE):
        return -1 if s.upper() == 'PROLOGUE' else 10**9  # prologue first, epilogue last
    return None

def is_title(line):
    return title_to_num(line) is not None

def main():
    src = pathlib.Path(sys.argv[1])
    outdir = pathlib.Path(sys.argv[2])
    outdir.mkdir(parents=True, exist_ok=True)
    text = src.read_text(encoding='utf-8', errors='replace')
    lines = text.split('\n')

    title_positions = [(i, ln.strip()) for i, ln in enumerate(lines) if is_title(ln.strip())]
    if not title_positions:
        print("No chapter titles detected.")
        return

    blocks = []
    for idx, (pos, title_text) in enumerate(title_positions):
        start = pos + 1
        end = title_positions[idx + 1][0] if idx + 1 < len(title_positions) else len(lines)
        body_lines = lines[start:end]
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        # drop bare page-number line as first body line
        if body_lines and body_lines[0].strip().isdigit() and len(body_lines[0].strip()) <= 4:
            body_lines = body_lines[1:]
        body = '\n'.join(body_lines).strip()
        num = title_to_num(title_text)
        if body:  # skip empty blocks
            blocks.append((num, title_text, body))

    blocks.sort(key=lambda b: (b[0] if b[0] is not None else 10**9))

    manifest = []
    for i, (num, title, body) in enumerate(blocks, start=1):
        display = re.sub(r'[#\*\[\]]', '', title.strip().title()).strip()
        fname = f"{i:03d}_{display[:40].replace(' ', '_').replace('/', '_')}"
        body_path = outdir / f"{fname}.txt"
        body_path.write_text(body, encoding='utf-8')
        manifest.append({'n': i, 'title': display, 'body_file': str(body_path)})
        print(f"Chapter {i:3d}: {display[:45]:45s} ({len(body)} chars)")

    with open(outdir / 'manifest.json', 'w') as f:
        json.dump(manifest, f, indent=2)
    print(f"\n{len(manifest)} chapters written to {outdir}")

if __name__ == '__main__':
    main()
