#!/usr/bin/env python3
"""Quick format check for the PDF files grabber.py produces.

For each PDF it prints the page count and file size. Compare these numbers
with the original document to spot files that lost pages.

Usage:
    python check_format.py <file-or-directory> [...]
    python check_format.py            # scan recent doc-* temp directories
"""

import glob
import os
import sys


def check_pdf(path):
    with open(path, "rb") as fh:
        data = fh.read()
    pages = data.count(b"/Type /Page") - data.count(b"/Type /Pages")
    print(f"\n=== {os.path.basename(path)} ({len(data) // 1024} KB) ===")
    print(f"  PDF: {pages} pages")
    if pages == 0:
        print("  [!] could not read the page count")


def collect(paths):
    """Expand arguments into a list of PDF files."""
    out = []
    for p in paths:
        if os.path.isdir(p):
            out.extend(glob.glob(os.path.join(p, "*")))
        else:
            out.append(p)
    return [p for p in out if p.endswith(".pdf")]


def main():
    args = sys.argv[1:]
    if args:
        paths = collect(args)
    else:
        dirs = [d for d in glob.glob("/var/folders/*/*/T/doc-*")
                if os.path.isdir(d)]
        paths = collect(dirs)
    if not paths:
        print("No PDF files found.")
        return
    print(f"found {len(paths)} files")
    for p in paths:
        try:
            check_pdf(p)
        except Exception as exc:  # noqa: BLE001
            print(f"\n=== {os.path.basename(p)} ===\n  [!] error: {exc}")


if __name__ == "__main__":
    main()