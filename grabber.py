#!/usr/bin/env python3
"""Download documents and export them as one PDF.

Every document ends up as a single PDF: text-layer pages render full text
with real fonts, scanned pages pass through as-is, and mixed documents get
both kinds in page order.

Document pages sit behind a Client Challenge (Fastly + Privacy Pass), so
the first fetch uses headless Chrome through Playwright. Page images and
JSONP text layers come over plain HTTP because the CDN is not challenged.

Usage:
    ./grabber.py                    # read the link from the clipboard
    ./grabber.py <url-or-id>        # pass the link directly

Each document produces one PDF under downloads/<name>-<id>/. The web UI
runs with `python server.py`.

Dependencies:
    pip install playwright pillow
    playwright install chromium       # only when no system Chrome exists
"""

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from html.parser import HTMLParser

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ADD_PAGE_RE = re.compile(
    r'docManager\.addPage\(\s*\{(.*?)\}\s*\)',
    re.S,
)
PAGE_NUM_RE = re.compile(r'pageNum:\s*(\d+)')
CONTENT_URL_RE = re.compile(r'contentUrl:\s*"([^"]+)"')
ORIG_W_RE = re.compile(r'origWidth:\s*(\d+)')
ORIG_H_RE = re.compile(r'origHeight:\s*(\d+)')
PAGE_COUNT_RE = re.compile(r'"page_count"\s*:\s*(\d+)')
FONT_RE = re.compile(
    r'docManager\.addFont\(\s*(\d+)\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,'
    r'\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*\)')

TEXT_PAGE_CSS = """
<style>
  body { margin: 0; background: #fff; }
  .newpage {
    position: relative; background: #fff; overflow: hidden;
    margin: 24px auto; color: #000;
    font-family: Georgia, 'Times New Roman', serif;
  }
  .newpage span.a { position: absolute; white-space: nowrap; }
  .ff2 { font-family: Georgia, serif; }
  .ff3 { font-family: Arial, Helvetica, sans-serif; }
</style>
"""


def http_get(url, cookie=None, timeout=30, extra_headers=None):
    """GET a URL and return (bytes, headers), decompressing gzip when needed."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.scribd.com/",
    }
    if extra_headers:
        headers.update(extra_headers)
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            data = gzip.decompress(data)
        return data, dict(resp.headers)


def extract_doc_id(text):
    """Extract the document ID from a URL or a bare ID."""
    text = text.strip()
    if text.isdigit():
        return text
    for pat in [r"/(?:document|doc|embed|full)/(\d+)", r"[?&]document_id=(\d+)"]:
        m = re.search(pat, text)
        if m:
            return m.group(1)
    raise ValueError(
        f"Could not extract a document ID from: {text!r}\n"
        "Example: https://www.scribd.com/document/123456789/Document-Title"
    )


def looks_like_challenge(text):
    """True when the page is the Client Challenge interstitial."""
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    return bool(m and "Client Challenge" in m.group(1))


def fetch_page_pure(url, cookie=None):
    """Fetch a page with plain HTTP; return None when the challenge blocks it."""
    try:
        data, _ = http_get(url, cookie)
        text = data.decode("utf-8", "replace")
        if looks_like_challenge(text):
            return None
        return text
    except Exception:
        return None


def _new_browser(p):
    try:
        return p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        return p.chromium.launch(headless=True)


def fetch_page_browser(url, cookie=None):
    """Open a page with headless Chrome to pass the Client Challenge."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [!] Playwright is not installed, skipping browser mode.")
        print("      Install: pip install playwright && playwright install chromium")
        return None

    with sync_playwright() as p:
        browser = _new_browser(p)
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1400, "height": 900},
            locale="en-US",
        )
        if cookie:
            cookies = []
            for part in cookie.split(";"):
                if "=" in part:
                    name, _, value = part.partition("=")
                    cookies.append({"name": name.strip(), "value": value.strip(),
                                    "domain": ".scribd.com", "path": "/"})
            if cookies:
                context.add_cookies(cookies)
        page = context.new_page()
        for attempt in range(1, 4):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:  # noqa: BLE001
                print(f"  [!] Attempt {attempt}: {exc}")
                page.wait_for_timeout(1500 * attempt)
                continue
            for _ in range(12):
                page.wait_for_timeout(2000)
                try:
                    html = page.content()
                except Exception:  # noqa: BLE001
                    continue
                if html and not looks_like_challenge(html):
                    browser.close()
                    return html
        browser.close()
        return None


def parse_document(html):
    """Extract (title, {page_num: page info}, declared page count) from the HTML."""
    pages = {}
    for block in ADD_PAGE_RE.findall(html):
        m_num = PAGE_NUM_RE.search(block)
        m_url = CONTENT_URL_RE.search(block)
        if not (m_num and m_url):
            continue
        n = int(m_num.group(1))
        w = ORIG_W_RE.search(block)
        h = ORIG_H_RE.search(block)
        pages[n] = {
            "content_url": m_url.group(1).replace("http://", "https://"),
            "width": int(w.group(1)) if w else 900,
            "height": int(h.group(1)) if h else 1200,
        }

    title = None
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    if m:
        title = unescape(m.group(1)).strip()
        title = re.sub(r"\s*\|\s*[^|]*\|[^|]*$", "", title).strip()
        title = re.sub(r"\s*\|\s*(PDF|Docs)\s*$", "", title).strip()
        title = re.sub(r"\s+", " ", title) or m.group(1).strip()

    fonts = {}
    for num, _style, cls, family, _weight, _slant in FONT_RE.findall(html):
        name = family.split(",")[0].strip()
        name = re.sub(r"\d+$", "", name) or name
        fonts[cls] = name

    m = PAGE_COUNT_RE.search(html)
    return title, pages, (int(m.group(1)) if m else None), fonts


def jsonp_to_html(data):
    """Extract the HTML payload from a JSONP response."""
    text = data.decode("utf-8", "replace").strip()
    text = re.sub(r"^\s*window\.\w+\(", "", text)
    text = re.sub(r"\)\s*;?\s*$", "", text)
    try:
        arr = json.loads(text)
        if isinstance(arr, list) and arr:
            return arr[0]
    except (json.JSONDecodeError, ValueError):
        pass
    return text


def sniff_ext(data):
    """Detect an image format from the file header bytes."""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".img"


class TextLayerParser(HTMLParser):
    """Collect positioned text lines from a text-layer page."""

    def __init__(self):
        super().__init__()
        self.lines = []
        self._div_stack = []
        self._span_depth = 0
        self._span_meta = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "div":
            cls = (a.get("class") or "").strip()
            if re.fullmatch(r"ff\d+", cls):
                size = None
                m = re.search(r"font-size:\s*(\d+)px", a.get("style") or "")
                if m:
                    size = int(m.group(1))
                self._div_stack.append((cls, size))
        elif tag == "span":
            classes = (a.get("class") or "").split()
            if "a" in classes:
                style = a.get("style") or ""
                left = re.search(r"left:\s*(\d+)px", style)
                top = re.search(r"top:\s*(\d+)px", style)
                fam, size = self._div_stack[-1] if self._div_stack else ("ff2", None)
                self._span_depth = 1
                self._span_meta = (
                    int(top.group(1)) if top else 0,
                    int(left.group(1)) if left else 0,
                    size or 12,
                    fam,
                )
                self._buf = []
            elif self._span_depth:
                self._span_depth += 1

    def handle_endtag(self, tag):
        if tag == "div":
            if self._div_stack:
                self._div_stack.pop()
        elif tag == "span" and self._span_depth:
            self._span_depth -= 1
            if self._span_depth == 0 and self._span_meta:
                text = re.sub(r"\s+", " ", unescape("".join(self._buf))
                              .replace("\xa0", " ")).strip()
                if text:
                    self.lines.append(self._span_meta + (text,))
                self._span_meta = None

    def handle_data(self, data):
        if self._span_depth and self._span_meta:
            self._buf.append(data)


def _merge_runs(lines):
    """Merge adjacent spans of the same font size into reading runs."""
    if not lines:
        return lines
    by_size = {}
    for top, left, size, fam, text in lines:
        by_size.setdefault(size, []).append((top, left, fam, text))

    out = []
    for size, items in by_size.items():
        items.sort(key=lambda t: (t[0], t[1]))
        cur = None
        for top, left, fam, text in items:
            if cur is not None:
                d_top = top - cur[0]
                d_left = left - cur[1]
                same_row = abs(d_top) <= size * 0.6 and 0 <= d_left <= size * 3
                same_col = abs(d_left) <= size * 0.6 and 0 <= d_top <= size * 1.6
                diagonal = 0 <= d_top <= size * 1.6 and 0 <= d_left <= size * 1.6
                if same_row or same_col or diagonal:
                    cur[3] += text
                    cur[0], cur[1] = min(top, cur[0]), min(left, cur[1])
                    continue
            if cur is not None:
                out.append((cur[0], cur[1], size, cur[2], cur[3]))
            cur = [top, left, fam, text]
        if cur is not None:
            out.append((cur[0], cur[1], size, cur[2], cur[3]))
    out.sort(key=lambda t: (t[0], t[1]))
    return out


def _est_width(text, size):
    """Estimate the rendered width of a text run in pixels."""
    return len(text) * size * 0.52


def _join_row(items):
    """Join spans on one line using their real horizontal gaps."""
    items = sorted(items, key=lambda t: t[0])
    parts = []
    prev_right = None
    for left, size, _fam, text in items:
        if prev_right is not None and left - prev_right < size * 0.5:
            parts.append(text)
        else:
            if parts and not parts[-1].endswith((" ", "\xa0")):
                parts.append(" ")
            parts.append(text)
        prev_right = left + _est_width(text, size)
    return "".join(parts).strip(), items[0][0], prev_right or items[0][0]


def _column_lefts(lefts, max_size):
    """Map left-edge positions to column indices."""
    if not lefts:
        return {}
    thr = max(min(max_size * 3.0, 250), 80)
    cols, prev = [], sorted(lefts)[0]
    cols.append(prev)
    for x in sorted(lefts)[1:]:
        if x - prev > thr:
            cols.append(x)
        prev = x

    def col_of(x):
        best, bi = None, 0
        for i, c in enumerate(cols):
            if x >= c - 40 and (best is None or abs(x - c) < abs(x - best)):
                best, bi = c, i
        return bi
    return {x: col_of(x) for x in lefts}


def group_paragraphs(lines):
    """Group positioned lines into paragraphs by column, row, and font size."""
    if not lines:
        return []
    lines = _merge_runs(lines)
    max_size = max(size for _, _, size, _, _ in lines)
    col_map = _column_lefts({left for _, left, _, _, _ in lines}, max_size)
    lines = sorted(lines, key=lambda t: (col_map[t[1]], t[0], t[1]))

    rows = []
    for top, left, size, fam, text in lines:
        if rows and abs(top - rows[-1][0]) <= max(size, rows[-1][2]) * 0.6:
            rows[-1][1].append((left, size, fam, text))
            rows[-1][2] = max(rows[-1][2], size)
            rows[-1][3] = min(rows[-1][3], left)
        else:
            rows.append([top, [(left, size, fam, text)], size, left])

    row_items = []
    for top, items, size, min_left in rows:
        text, _l, _r = _join_row(items)
        if text:
            row_items.append({"top": top, "size": size, "left": min_left,
                              "fam": items[0][2], "text": text})

    paras = []
    cur = None
    for r in row_items:
        if cur is None:
            cur = {"size": r["size"], "fam": r["fam"], "min_size": r["size"],
                   "base_left": r["left"], "last_top": r["top"],
                   "parts": [r["text"]]}
            paras.append(cur)
            continue
        gap = r["top"] - cur["last_top"]
        new_para = (r["size"] > cur["min_size"] * 1.05
                    or r["left"] >= cur["base_left"] + 150
                    or gap > r["size"] * 1.5)
        if not new_para:
            cur["parts"].append(r["text"])
            cur["last_top"] = r["top"]
            cur["min_size"] = min(cur["min_size"], r["size"])
            cur["base_left"] = min(cur["base_left"], r["left"])
        else:
            cur = {"size": r["size"], "fam": r["fam"], "min_size": r["size"],
                   "base_left": r["left"], "last_top": r["top"],
                   "parts": [r["text"]]}
            paras.append(cur)

    return [{"size": p["size"], "family": p["fam"], "text": " ".join(p["parts"])}
            for p in paras]


FALLBACK_FONTS = {
    "serif": "Times New Roman", "sans-serif": "Arial", "cursive": "Comic Sans MS",
}


def family_of(fam, fonts):
    """Resolve a font class like ff2880 to a real font name."""
    if fam in fonts:
        return fonts[fam]
    for suffix, name in FALLBACK_FONTS.items():
        if fam.endswith(suffix):
            return name
    return "Times New Roman"


PDF_FONTS = {
    "Times New Roman": ("/System/Library/Fonts/Supplemental/Times New Roman.ttf",
                        "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman.ttf"),
    "Arial": ("/System/Library/Fonts/Supplemental/Arial.ttf",
              "/usr/share/fonts/truetype/msttcorefonts/Arial.ttf"),
    "Georgia": ("/System/Library/Fonts/Supplemental/Georgia.ttf",
                "/usr/share/fonts/truetype/msttcorefonts/Georgia.ttf"),
    "Courier New": ("/System/Library/Fonts/Supplemental/Courier New.ttf",
                    "/usr/share/fonts/truetype/msttcorefonts/Courier_New.ttf"),
    "Comic Sans MS": ("/System/Library/Fonts/Supplemental/Comic Sans MS.ttf",
                      "/usr/share/fonts/truetype/comicneue/ComicSansMS.ttf"),
    "Verdana": ("/System/Library/Fonts/Supplemental/Verdana.ttf",
                "/usr/share/fonts/truetype/msttcorefonts/Verdana.ttf"),
    "Trebuchet MS": ("/System/Library/Fonts/Supplemental/Trebuchet MS.ttf",
                     "/usr/share/fonts/truetype/msttcorefonts/Trebuchet_MS.ttf"),
}


def _pdf_font(name, size):
    """Load a real font for PDF rendering, falling back to the default."""
    from PIL import ImageFont
    for path in PDF_FONTS.get(name, ()):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _wrap_text(text, font, max_w, draw):
    """Split text into lines that fit max_w pixels."""
    words = text.split()
    lines, cur = [], ""
    for w in words:
        cand = (cur + " " + w).strip()
        if draw.textlength(cand, font=font) <= max_w or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def paragraphs_to_pdf(items, title, pdf_path, fonts=None):
    """Render pages (text and/or images) to a PDF with Pillow."""
    fonts = fonts or {}
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False

    all_paras = [p for it in items if it["kind"] == "text" for p in it["paras"]]
    sizes = sorted({p["size"] for p in all_paras}, reverse=True) if all_paras else []
    max_s = sizes[0] if sizes else 12
    min_s = sizes[-1] if sizes else 12

    def pt_of(s):
        if max_s == min_s:
            return 13
        return int(round(11 + (s - min_s) / (max_s - min_s) * 5))

    pages = []
    margin, width, height = 50, 1000, 1400
    for it in items:
        if it["kind"] == "image":
            try:
                img = Image.open(it["img"]).convert("RGB")
            except Exception:  # noqa: BLE001
                continue
            pages.append(img)
            continue

        img = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(img)
        y = margin
        for p in it["paras"]:
            pt = pt_of(p["size"])
            font = _pdf_font(family_of(p["family"], fonts), max(12, int(pt * 3)))
            for line in _wrap_text(p["text"], font, width - 2 * margin, draw):
                if y + int(font.size * 1.35) > height - margin:
                    pages.append(img)
                    img = Image.new("RGB", (width, height), "white")
                    draw = ImageDraw.Draw(img)
                    y = margin
                draw.text((margin, y), line, font=font, fill="black")
                y += int(font.size * 1.35)
        pages.append(img)

    try:
        pages[0].save(pdf_path, save_all=True, append_images=pages[1:])
    except Exception:  # noqa: BLE001
        return False
    return True


def build_document(link, workers=12):
    """Download a document and return (path, mime) as .pdf.

    Text-layer pages render to full text pages, image pages pass through as
    scan pages, and the result is one PDF either way.

    The file lands in a temporary directory created by this function; call
    cleanup_result() when done with it. Raises RuntimeError on failure.
    """
    doc_id = extract_doc_id(link)
    doc_url = f"https://www.scribd.com/document/{doc_id}"

    html = fetch_page_pure(doc_url)
    if html is None:
        html = fetch_page_browser(doc_url)
    if html is None:
        raise RuntimeError(
            "Could not fetch the document page. Check the link, or install "
            "Playwright: pip install playwright && playwright install chromium")

    title, pages, _, fonts = parse_document(html)
    if not pages:
        raise RuntimeError(
            "No pages found in the HTML. The site may have changed its structure")

    tmp = tempfile.mkdtemp(prefix="doc-")
    base = slugify(title) if title else f"doc-{doc_id}"
    loaded = load_pages(pages, workers, tmp)
    if not loaded:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError("Could not download any pages from the document")

    if any(r["kind"] == "text" and r["paras"] for r in loaded):
        items = []
        for r in loaded:
            if r["kind"] == "text" and r["paras"]:
                items.append({"kind": "text", "paras": r["paras"]})
            elif r["kind"] == "image":
                items.append({"kind": "image", "img": r["img"]})
        pdf = os.path.join(tmp, f"{base}-{doc_id}.pdf")
        if not paragraphs_to_pdf(items, title, pdf, fonts):
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError("Pillow is required to render the PDF: pip install Pillow")
        return pdf, "application/pdf"

    imgs = [r["img"] for r in loaded if r["kind"] == "image"]
    pdf = os.path.join(tmp, f"{base}-{doc_id}.pdf")
    if not images_to_pdf(imgs, pdf):
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError("Pillow is required to merge the PDF: pip install Pillow")
    return pdf, "application/pdf"


def cleanup_result(path):
    """Remove the temporary directory created by build_document()."""
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)


def download_image(url, dest, retries=3):
    for attempt in range(1, retries + 1):
        try:
            data, _ = http_get(url)
            if not data:
                raise ValueError("empty content")
            with open(dest, "wb") as fh:
                fh.write(data)
            return True
        except Exception as exc:  # noqa: BLE001
            if attempt < retries:
                time.sleep(1.2 * attempt)
            else:
                print(f"  [!] Could not download {url}: {exc}")
    return False


def raster_image_url(content_url):
    """Convert a JSONP page URL to the raster image URL."""
    return re.sub(r"/pages/([^.]+)\.jsonp$", r"/images/\1.jpg", content_url)


def render_text_pages(pages, outdir, fonts=None):
    """Render text-layer pages to PNG with headless Chrome."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[!] Playwright is required to render text-layer documents: "
              "pip install playwright && playwright install chromium")
        return {}

    fonts = fonts or {}
    bodies = []
    for n in sorted(pages):
        info = pages[n]
        try:
            data, _ = http_get(info["content_url"])
        except Exception as exc:  # noqa: BLE001
            print(f"  [!] Could not fetch JSONP for page {n}: {exc}")
            continue
        body = jsonp_to_html(data)
        parser = TextLayerParser()
        parser.feed(body)
        parser.close()
        if parser.lines:
            w = int(max(l + len(t) * s * 0.62
                        for _, l, s, _, t in parser.lines)) + 200
            h = int(max(tp + s for tp, _, s, _, _ in parser.lines)) + 160
        else:
            w, h = info["width"], info["height"]
        body = re.sub(
            r'<div\s+class="newpage"[^>]*>',
            f'<div class="newpage" id="pg{n}" '
            f'style="width:{w}px;height:{h}px">',
            body, count=1)
        body = re.sub(
            r'<div class="ff(\d+)"',
            lambda m: '<div class="ff%s" style="font-family:%s"' % (
                m.group(1), family_of("ff" + m.group(1), fonts)),
            body)
        bodies.append(body)

    if not bodies:
        return {}

    html = ("<html><head><meta charset='utf-8'>" + TEXT_PAGE_CSS +
            "</head><body>" + "".join(bodies) + "</body></html>")

    result = {}
    with sync_playwright() as p:
        browser = _new_browser(p)
        page = browser.new_page(viewport={"width": 1200, "height": 900})
        page.set_content(html, wait_until="load")
        page.wait_for_timeout(1500)
        for i, body in enumerate(bodies, start=1):
            m = re.search(r'id="(pg\d+)"', body)
            sel = f"#{m.group(1)}" if m else f".newpage >> nth={i - 1}"
            try:
                path = os.path.join(outdir, f"page_{i:04d}.png")
                page.locator(sel).first.screenshot(path=path)
                result[i] = path
            except Exception as exc:  # noqa: BLE001
                print(f"  [!] Could not screenshot page {i}: {exc}")
        browser.close()
    return result


def download_raster_pages(pages, outdir, workers):
    """Download page images in parallel."""
    result = {}
    errors = []

    def fetch_one(n):
        url = raster_image_url(pages[n]["content_url"])
        dest_base = os.path.join(outdir, f"page_{n:04d}")
        for attempt in range(1, 3):
            try:
                data, headers = http_get(url)
                ext = sniff_ext(data)
                dest = dest_base + ext
                with open(dest, "wb") as fh:
                    fh.write(data)
                return (n, dest)
            except Exception:
                if attempt == 2:
                    return (n, None)
                time.sleep(1.0 * attempt)

    nums = sorted(pages)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(fetch_one, n) for n in nums]
        done = 0
        for fut in as_completed(futures):
            n, path = fut.result()
            done += 1
            if path:
                result[n] = path
                print(f"  [{done}/{len(nums)}] Page {n} -> {os.path.basename(path)}")
            else:
                errors.append(n)
    if errors:
        print(f"  [!] Skipped {len(errors)} failed pages: {sorted(errors)}")
    return result


def load_pages(pages, workers=12, img_dir=None):
    """Fetch each page's JSONP and classify it as text or image."""
    tmp = img_dir or tempfile.mkdtemp(prefix="doc-pages-")
    nums = sorted(pages)
    results = [None] * len(nums)

    def work(i_n):
        i, n = i_n
        info = pages[n]
        try:
            data, _ = http_get(info["content_url"])
            body = jsonp_to_html(data)
        except Exception as exc:  # noqa: BLE001
            print(f"  [!] Page {n}: JSONP fetch failed ({exc})")
            return (i, {"n": n, "kind": "error"})

        if "text_layer" in body:
            parser = TextLayerParser()
            parser.feed(body)
            parser.close()
            return (i, {"n": n, "kind": "text",
                        "paras": group_paragraphs(parser.lines)})

        dest = None
        for attempt in range(1, 3):
            for url in (raster_image_url(info["content_url"]),
                        *(re.findall(r'orig="(http[^"]+)"', body) or [])):
                try:
                    data, _ = http_get(url.replace("http://", "https://"))
                    if not data:
                        raise ValueError("empty content")
                    dest = os.path.join(tmp, f"page_{n:04d}") + sniff_ext(data)
                    with open(dest, "wb") as fh:
                        fh.write(data)
                    break
                except Exception:  # noqa: BLE001
                    continue
            if dest:
                break
            time.sleep(0.8 * attempt)
        if not dest:
            print(f"  [!] Page {n}: image download failed")
            return (i, {"n": n, "kind": "error"})
        return (i, {"n": n, "kind": "image", "img": dest})

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(work, (i, n)) for i, n in enumerate(nums)]
        done = 0
        for fut in as_completed(futures):
            i, res = fut.result()
            results[i] = res
            done += 1
            if res["kind"] != "error":
                print(f"  [{done}/{len(nums)}] Page {res['n']} -> {res['kind']}")
    return [r for r in results if r and r["kind"] != "error"]


def has_text_layer(pages):
    """Sample three pages to decide between the text and image paths."""
    nums = sorted(pages)
    sample = [nums[0]]
    if len(nums) > 2:
        sample.append(nums[len(nums) // 2])
    if nums[-1] not in sample:
        sample.append(nums[-1])
    for n in sample:
        try:
            data, _ = http_get(pages[n]["content_url"])
            if "text_layer" in jsonp_to_html(data):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def slugify(title, max_len=60):
    title = re.sub(r"[^\w\s-]", "", title or "", flags=re.UNICODE).strip()
    title = re.sub(r"[\s_]+", "-", title)
    return title[:max_len].strip("-") or "document"


def parse_pages_spec(spec, total):
    """Parse a page spec like '1-5,8' into page numbers."""
    if not spec:
        return list(range(1, total + 1))
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return [p for p in out if 1 <= p <= total]


def images_to_pdf(image_paths, pdf_path):
    """Merge images into a PDF with Pillow, converting to JPEG in flight."""
    try:
        from PIL import Image
    except ImportError:
        return False
    try:
        with Image.open(image_paths[0]) as first:
            if first.mode != "RGB":
                first = first.convert("RGB")
            first.save(pdf_path, save_all=True,
                       append_images=[Image.open(p).convert("RGB")
                                      for p in image_paths[1:]])
    except Exception:  # noqa: BLE001
        return False
    return True


def _remove_files(paths):
    """Delete files if they still exist."""
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


def _ensure_deps():
    """Re-exec with the adjacent .venv interpreter when a dependency is missing."""
    missing = []
    for mod in ("playwright", "PIL"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if not missing:
        return
    venv_py = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           ".venv", "bin", "python")
    if (os.path.exists(venv_py)
            and os.path.realpath(sys.executable) != os.path.realpath(venv_py)):
        os.execv(venv_py, [venv_py, os.path.abspath(__file__)] + sys.argv[1:])


def read_clipboard():
    """Read the clipboard, trying pbpaste, wl-paste, xclip, then xsel."""
    for cmd in (["pbpaste"],
                ["wl-paste"],
                ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--output"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=3).stdout.strip()
            if out:
                return out
        except Exception:  # noqa: BLE001
            continue
    return None


def resolve_link(args):
    """Resolve the document ID from the argument, clipboard, or a prompt."""
    if args.url:
        return extract_doc_id(args.url)

    clip = read_clipboard()
    if clip:
        m = re.search(r"https?://\S*\.com/\S*", clip)
        cand = m.group(0) if m else clip
        try:
            doc_id = extract_doc_id(cand)
            print(f"[*] Using link from clipboard: {cand[:80]}")
            return doc_id
        except ValueError:
            pass

    while True:
        try:
            typed = input("Paste a document link (Enter on empty to quit): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not typed:
            return None
        try:
            return extract_doc_id(typed)
        except ValueError as exc:
            print(f"  [!] {exc}")


def main():
    _ensure_deps()
    ap = argparse.ArgumentParser(
        description="Download any document (no argument reads the "
                    "clipboard or asks for a link).")
    ap.add_argument("url", nargs="?",
                    help="Document URL or ID, e.g. "
                         "https://www.scribd.com/document/123456789/Title "
                         "(omit to read from the clipboard)")
    ap.add_argument("-o", "--output", default=None,
                    help="Output directory (default: downloads/<name>-<id>/)")
    ap.add_argument("--pdf", action="store_true",
                    help="Merge the pages into a single PDF (requires Pillow)")
    ap.add_argument("--format", default="auto",
                    choices=["auto", "pdf", "images"],
                    help="Output format: auto = one PDF (text pages render "
                         "full text, scanned pages pass through, default); "
                         "pdf = page images merged into a PDF; images = page "
                         "images only")
    ap.add_argument("--no-images", action="store_true",
                    help="Delete the page images after a successful PDF merge")
    ap.add_argument("--pages", help="Choose pages, e.g. '1-5,8' (default: all)")
    ap.add_argument("--workers", type=int, default=12,
                    help="Parallel download threads for page fetches (default 8)")
    ap.add_argument("--cookie", default=None,
                    help="Cookie for documents that require login, "
                         "e.g. 'session_id=abc; user=xyz'")
    ap.add_argument("--no-browser", action="store_true",
                    help="Use plain HTTP only (skip headless Chrome)")
    args = ap.parse_args()

    doc_id = resolve_link(args)
    if not doc_id:
        print("[!] No document link found, exiting.")
        sys.exit(0)
    doc_url = f"https://www.scribd.com/document/{doc_id}"
    print(f"[*] Document ID: {doc_id}")

    html = fetch_page_pure(doc_url, args.cookie)
    if html is None and not args.no_browser:
        print("[*] Page uses the Client Challenge, opening with headless Chrome...")
        html = fetch_page_browser(doc_url, args.cookie)
    if html is None:
        print("[!] Could not fetch the document page. Check the URL/ID, or "
              "install Playwright: pip install playwright && playwright install chromium")
        sys.exit(1)

    title, pages, declared_count, fonts = parse_document(html)
    if not pages:
        print("[!] No pages found in the HTML. The site may have changed its structure.")
        sys.exit(1)
    if title:
        print(f"[*] Title: {title}")
    if declared_count and declared_count != len(pages):
        print(f"[*] Note: HTML declares {declared_count} pages, found {len(pages)} URLs.")

    all_nums = sorted(pages)
    if args.pages:
        wanted = set(parse_pages_spec(args.pages, max(all_nums)))
        todo = [n for n in all_nums if n in wanted]
    else:
        todo = all_nums
    pages = {n: pages[n] for n in todo}

    if args.output:
        outdir = os.path.abspath(args.output)
    else:
        base = slugify(title) if title else "document"
        outdir = os.path.abspath(os.path.join("downloads", f"{base}-{doc_id}"))
    os.makedirs(outdir, exist_ok=True)
    print(f"[*] Output directory: {outdir}")

    fmt = args.format
    if fmt == "auto" and args.pdf:
        fmt = "pdf"
    print(f"[*] Processing {len(todo)}/{len(all_nums)} pages...")

    made = []

    def make_pdf(image_paths):
        """Merge images into a PDF and return True on success."""
        pdf_name = f"{slugify(title)}-{doc_id}.pdf" if title else f"doc-{doc_id}.pdf"
        pdf_path = os.path.join(outdir, pdf_name)
        if images_to_pdf(image_paths, pdf_path):
            print(f"[*] Merged PDF: {pdf_path}")
            made.append(pdf_path)
            return True
        print("[!] Pillow is required to merge the PDF: pip install Pillow "
              "(pages are still saved as images).")
        return False

    if not has_text_layer(pages):
        print("[*] Raster mode: downloading images directly from the CDN.")
        downloaded = download_raster_pages(pages, outdir, args.workers)
        if not downloaded:
            print("[!] Could not download any pages.")
            sys.exit(1)
        ordered = [downloaded[n] for n in sorted(downloaded)]
        if fmt == "images":
            made.extend(ordered)
        else:
            make_pdf(ordered)
            if fmt == "auto" or args.no_images:
                _remove_files(ordered)
                if args.no_images:
                    print("[*] Deleted temporary images (--no-images).")
    else:
        want_pdf = fmt in ("auto", "pdf")
        want_shots = fmt in ("pdf", "images")

        if want_pdf:
            loaded = load_pages(pages, args.workers, outdir)
            all_paras = [p for r in loaded if r["kind"] == "text"
                         for p in r["paras"]]
            if all_paras:
                items = []
                for r in loaded:
                    if r["kind"] == "text" and r["paras"]:
                        items.append({"kind": "text", "paras": r["paras"]})
                    elif r["kind"] == "image":
                        items.append({"kind": "image", "img": r["img"]})
                base = slugify(title) if title else f"doc-{doc_id}"
                pdf_path = os.path.join(outdir, f"{base}-{doc_id}.pdf")
                if paragraphs_to_pdf(items, title, pdf_path, fonts):
                    print(f"[*] Wrote PDF: {pdf_path}")
                    made.append(pdf_path)
                    if fmt == "auto":
                        _remove_files([r["img"] for r in loaded
                                       if r["kind"] == "image"])
                else:
                    print("[!] Pillow is required to render the PDF: "
                          "pip install Pillow")
                    want_shots = True
            else:
                print("[*] No text extracted, rendering pages with headless Chrome.")
                want_shots = True

        if want_shots:
            downloaded = render_text_pages(pages, outdir, fonts)
            if not downloaded:
                print("[!] Could not render any pages.")
                sys.exit(1)
            if fmt != "images":
                make_pdf([downloaded[n] for n in sorted(downloaded)])
                if args.no_images:
                    _remove_files([downloaded[n] for n in sorted(downloaded)])
                    print("[*] Deleted temporary images (--no-images).")

    if not made:
        print("[!] No files were created.")
        sys.exit(1)
    total_mb = sum(os.path.getsize(p) for p in made) / (1024 * 1024)
    print(f"[✓] Done: {len(made)} files, {total_mb:.1f} MB, in {outdir}")
    for p in made:
        print(f"    - {os.path.basename(p)}")


if __name__ == "__main__":
    main()