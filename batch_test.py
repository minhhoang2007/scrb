#!/usr/bin/env python3
"""Run build_document() over many links to surface errors in bulk.

Each line of the input file is a document URL or ID. Results go to a
file (batch_results.txt by default), one line per link: status, URL, detail.

Usage:
    python batch_test.py urls.txt
    python batch_test.py urls.txt -o results.txt
"""

import argparse
import os
import time

import grabber as sd


def run_batch(url_file, output):
    with open(url_file, encoding="utf-8") as fh:
        urls = [line.strip() for line in fh if line.strip()]

    results = []
    for i, url in enumerate(urls, 1):
        started = time.time()
        try:
            path, mime = sd.build_document(url)
        except Exception as exc:  # noqa: BLE001
            results.append((url, "FAIL", f"{type(exc).__name__}: {exc}"))
            print(f"[{i}/{len(urls)}] FAIL  {url}")
            print(f"         {type(exc).__name__}: {exc}")
            continue
        size_kb = os.path.getsize(path) / 1024
        elapsed = time.time() - started
        results.append((url, "OK", f"{os.path.basename(path)} | {mime} "
                                   f"| {size_kb:.0f} KB | {elapsed:.1f}s"))
        print(f"[{i}/{len(urls)}] OK    {url} -> {os.path.basename(path)} "
              f"({size_kb:.0f} KB, {elapsed:.1f}s)")

    with open(output, "w", encoding="utf-8") as fh:
        for url, status, detail in results:
            fh.write(f"{status}\t{url}\t{detail}\n")

    ok = sum(1 for _, status, _ in results if status == "OK")
    print(f"\n{o}/{len(results)} links downloaded successfully. Results in {output}")


def main():
    ap = argparse.ArgumentParser(
        description="Run build_document() over a list of links and write the "
                    "results to a file.")
    ap.add_argument("urls", help="file with one document URL or ID per line")
    ap.add_argument("-o", "--output", default="batch_results.txt",
                    help="results file (default batch_results.txt)")
    args = ap.parse_args()
    run_batch(args.urls, args.output)


if __name__ == "__main__":
    main()