#!/usr/bin/env python3
"""Redeem a Libby .acsm loan into a DRM-free .epub.

Usage:
    python redeem_acsm.py /path/to/book.acsm [--outdir <dir>]

The .epub is written to --outdir (default: alongside the .acsm).

Runs from the repo root: Adobe decryption keys live in ./keys/.
The LibbyDL/DeDRM vendored code imports as LibbyDL.DeDRM, so the repo root
must be on sys.path.
"""
import argparse
import os
import sys
import time

# Make LibbyDL/DeDRM importable as LibbyDL.DeDRM.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from LibbyDL.DeDRM.dedrm_acsm import dedrm


def find_latest_epub(directory):
    """Return the most recently created .epub in directory."""
    epubs = [
        os.path.join(directory, f)
        for f in os.listdir(directory)
        if f.lower().endswith(".epub")
    ]
    if not epubs:
        return None
    return max(epubs, key=os.path.getctime)


def redeem(acsm_path, out_dir):
    if not os.path.exists(acsm_path):
        sys.exit(f"error: acsm file not found: {acsm_path}")
    os.makedirs(out_dir, exist_ok=True)
    out_dir = os.path.abspath(out_dir)
    print(f"[redeem] redeeming {acsm_path}")
    print(f"[redeem] writing to {out_dir}")
    dedrm(acsm_path, out=out_dir + os.sep)
    # The epub may not drop instantly; wait for it.
    epub = find_latest_epub(out_dir)
    if not epub:
        for _ in range(30):
            time.sleep(1)
            epub = find_latest_epub(out_dir)
            if epub:
                break
    if not epub:
        sys.exit("error: no .epub produced by redemption")
    print(f"[redeem] produced {os.path.join(out_dir, os.path.basename(epub))}")
    return epub


def main():
    parser = argparse.ArgumentParser(description="Redeem a Libby .acsm into a DRM-free .epub.")
    parser.add_argument("acsm", help="Path to the .acsm loan file")
    parser.add_argument("--outdir", default=None,
                        help="Directory to redeem into (defaults: the .acsm's directory)")
    args = parser.parse_args()

    if args.outdir is not None:
        out = args.outdir
    else:
        out = os.path.dirname(os.path.abspath(args.acsm))

    # dedrm_acsm looks up ./keys relative to cwd; run from repo root.
    repo_root = os.path.dirname(os.path.abspath(__file__))
    os.chdir(repo_root)
    redeem(args.acsm, out)


if __name__ == "__main__":
    main()
