"""
prep.py - clean a chapter body for TTS.

Fixes applied:
- Number normalization:
  * 4-digit numbers 1000-1999 read as "nineteen eleven" style
    (e.g. 1911 -> "nineteen eleven", 1985 -> "nineteen eighty-five")
  * 3+ digit numbers spelled out ("2001" -> "two thousand one")
  * Phone numbers "555-0199" -> "five hundred fifty-five, zero one nine nine"
  * Plain years: "2005" -> "two thousand five"
- Strip markdown artifacts (#, *, backticks, image syntax)
- Drop standalone tokens that break narration ("CLICK HERE TO SIGN UP" etc.)
- Collapse whitespace
"""
import re
import sys

# ---- number spell-out ----
ONES = ['zero','one','two','three','four','five','six','seven','eight','nine',
        'ten','eleven','twelve','thirteen','fourteen','fifteen','sixteen',
        'seventeen','eighteen','nineteen']
TENS = ['','','twenty','thirty','forty','fifty','sixty','seventy','eighty','ninety']

def small(n):
    """0-99."""
    if n < 20:
        return ONES[n]
    return TENS[n // 10] + ('' if n % 10 == 0 else '-' + ONES[n % 10])

def hundreds(n):
    """100-999."""
    q, r = divmod(n, 100)
    if r == 0:
        return f"{small(q)} hundred"
    return f"{small(q)} hundred {small(r)}"

def thousands(n):
    """1000-999999."""
    q, r = divmod(n, 1000)
    base = (small(q) if q < 100 else hundreds(q)) if q > 0 else ""
    if r == 0:
        return f"{base} thousand" if q else "thousand"
    tail = hundreds(r) if r < 1000 else small(r)
    return f"{base} thousand {tail}" if q else tail

def num(n):
    n = int(n)
    if n < 1000000:
        return thousands(n)
    q, r = divmod(n, 1000000)
    m = hundreds(q) if q < 100 else thousands(q)
    if r == 0:
        return f"{m} million"
    return f"{m} million {thousands(r)}"

def year_words(y):
    """Spoken form of a calendar year 1000-2999.

    1995 -> 'nineteen ninety-five'; 1911 -> 'nineteen eleven'; 1900 -> 'nineteen hundred'
    (pair reading; centuries named as 'eighteen hundred');
    2000-2009 -> 'two thousand one' ... 'two thousand nine' (also 2100 -> 'two
    thousand one hundred'? no: 21xx -> 'twenty-one hundred'); 2010 -> 'twenty ten'.
    """
    if y == 1000:
        return "one thousand"
    if 1000 <= y <= 1999:
        century, rest = divmod(y, 100)
        if rest == 0:
            return f"{small(century)} hundred"
        return f"{small(century)} {small(rest)}"
    if 2000 <= y <= 2999:
        century, rest = divmod(y, 100)
        if y < 2010:
            return f"two thousand {small(rest)}" if rest else "two thousand"
        if rest == 0:
            return f"{small(century)} hundred"
        return f"{small(century)} {small(rest)}"
    return num(y)


def vehicle_model(maker, number):
    """Vehicle model readings: F-350 -> 'F three fifty', F-150 -> 'F one fifty'.

    A leading letter prefix followed by a 3-digit number reads as
    letter + (hundreds digit as word) + tens-pair.
    """
    hundreds_d, rest = divmod(number, 100)
    if hundreds_d == 0:
        return f"{maker} {small(rest)}"
    return f"{maker} {ONES[hundreds_d]} {small(rest)}"


def normalize(text):
    # Vehicle-style letter model numbers: "F-350" / "F 350" -> "F three fifty"
    # (single letter, hyphen or space, 1-3 digit number)
    text = re.sub(r"\b([A-Za-z])[- ](\d{1,3})\b",
                  lambda m: vehicle_model(m.group(1).upper(), int(m.group(2))),
                  text)
    # phone-style with separators first (so '0199' isn't eaten by the year rule)
    text = re.sub(r"\b(\d{3})-(\d{4})\b",
                  lambda m: (small(int(m.group(1))) if int(m.group(1)) < 100
                             else hundreds(int(m.group(1)))) + ", " +
                            " ".join(ONES[int(d)] for d in m.group(2)),
                  text)
    # years 1000-2999: pair/'twenty ten' readings
    text = re.sub(r"\b(\d{4})\b", lambda m: year_words(int(m.group(1))), text)
    # remaining 3+ digit numbers
    text = re.sub(r"\b(\d{3,})\b", lambda m: num(int(m.group(1))), text)
    return text

# ---- cleaning ----
def clean_chapter(body):
    # remove markdown headers/titles lines starting with #
    lines = []
    for raw in body.split('\n'):
        line = raw.strip()
        # strip leading # headings
        line = re.sub(r'^\s*#{1,6}\s*', '', line)
        # drop standalone ALL-CAPS promo / dead tokens
        if line in ('CLICK HERE TO SIGN UP', 'ALREADY A SUBSCRIBER?', 'DOWNLOAD'):
            continue
        # strip image/markdown noise
        line = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', line)
        line = re.sub(r'\*+', '', line)
        line = line.strip()
        if line:
            lines.append(line)
    joined = '\n'.join(lines)
    # collapse whitespace
    joined = re.sub(r'[ \t]+', ' ', joined)
    joined = normalize(joined)
    return joined

def main():
    import pathlib
    src = pathlib.Path(sys.argv[1])
    dst = pathlib.Path(sys.argv[2])
    body = src.read_text(encoding='utf-8', errors='replace')
    out = clean_chapter(body)
    dst.write_text(out, encoding='utf-8')
    print(f"{len(out)} chars written to {dst}")

if __name__ == '__main__':
    main()
