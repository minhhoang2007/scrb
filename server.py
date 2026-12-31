#!/usr/bin/env python3
"""Web UI for the document downloader.

Run `python server.py` (port 8765 by default), open the page, paste a
document link, and press Download. The result is always one PDF (text pages
render full text, scan pages pass through) and downloads straight to the
browser.

Standard library only on the server side; grabber.py does the downloading:
    pip install playwright pillow
"""

import argparse
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grabber as sd

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Grabber</title>
<style>
  :root {
    --bg: #f4f6fb; --card: #ffffff; --ink: #101828; --muted: #667085;
    --line: #e4e7ec; --brand: #4f46e5; --brand-2: #7c3aed;
    --brand-soft: #eef2ff; --ok: #067647; --ok-bg: #ecfdf3; --ok-line: #abefc6;
    --err: #b42318; --err-bg: #fef3f2; --err-line: #fecdca;
    --shadow: 0 1px 2px rgba(16,24,40,.06), 0 12px 32px rgba(16,24,40,.10);
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; display: flex; align-items: center; justify-content: center;
    padding: 24px; color: var(--ink);
    font-family: "Inter", -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    -webkit-font-smoothing: antialiased;
    background:
      radial-gradient(900px 420px at 12% -10%, #e0e7ff 0%, transparent 60%),
      radial-gradient(820px 420px at 108% 8%, #ede9fe 0%, transparent 55%),
      var(--bg);
  }
  .card {
    width: 100%; max-width: 640px; background: var(--card);
    border: 1px solid var(--line); border-radius: 20px;
    box-shadow: var(--shadow); padding: 36px 36px 26px;
  }
  @media (max-width: 520px) { .card { padding: 26px 20px 20px; } }

  .field { display: flex; gap: 10px; }
  .inputwrap { position: relative; flex: 1; min-width: 0; }
  input {
    width: 100%; padding: 13px 16px; font-size: 15px;
    border: 1.5px solid var(--line); border-radius: 12px; background: #fcfcfd;
    color: var(--ink); outline: none; transition: border-color .15s, box-shadow .15s;
  }
  input::placeholder { color: #98a2b3; }
  input:focus {
    border-color: var(--brand); background: #fff;
    box-shadow: 0 0 0 4px rgba(79,70,229,.12);
  }
  button.go {
    padding: 13px 22px; font-size: 15px; font-weight: 600; border: 0;
    border-radius: 12px; cursor: pointer; color: #fff; white-space: nowrap;
    background: linear-gradient(135deg, var(--brand), var(--brand-2));
    box-shadow: 0 6px 16px rgba(79,70,229,.30);
    transition: transform .12s, box-shadow .12s, filter .12s;
    display: inline-flex; align-items: center; gap: 8px;
  }
  button.go:hover:not(:disabled) { filter: brightness(1.08); transform: translateY(-1px);
    box-shadow: 0 8px 20px rgba(79,70,229,.38); }
  button.go:active:not(:disabled) { transform: translateY(0); }
  button.go:disabled { opacity: .6; cursor: default; }
  .spin {
    width: 15px; height: 15px; border-radius: 50%; flex: none;
    border: 2px solid rgba(255,255,255,.35); border-top-color: #fff;
    animation: spin .7s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .status {
    margin-top: 16px; padding: 12px 14px; border-radius: 12px; font-size: 13.5px;
    line-height: 1.5; display: flex; align-items: flex-start; gap: 10px;
    border: 1px solid transparent; animation: fadein .18s ease;
  }
  @keyframes fadein { from { opacity: 0; transform: translateY(-3px); } }
  .status .ic { width: 17px; height: 17px; flex: none; margin-top: 1px; }
  .status.info { background: var(--brand-soft); border-color: #e0e7ff; color: #3538cd; }
  .status.info .spin { border-color: rgba(53,56,205,.25); border-top-color: #3538cd; }
  .status.ok { background: var(--ok-bg); border-color: var(--ok-line); color: var(--ok); }
  .status.err { background: var(--err-bg); border-color: var(--err-line); color: var(--err); }
  .status b { font-weight: 600; }

</style>
</head>
<body>
<main class="card">
  <form class="field" id="form">
    <div class="inputwrap">
      <input id="link" type="text" autofocus autocomplete="off" spellcheck="false"
             placeholder="Paste your link here"
             aria-label="Document link">
    </div>
    <button class="go" id="go" type="submit">
      <span id="goLabel">Download</span>
    </button>
  </form>

  <div class="status" id="status" role="status" aria-live="polite" hidden></div>
</main>

<script>
const $form = document.getElementById('form');
const $link = document.getElementById('link');
const $go = document.getElementById('go');
const $goLabel = document.getElementById('goLabel');
const $status = document.getElementById('status');

const ICONS = {
  info: '<span class="spin"></span>',
  ok: '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6L9 17l-5-5"/></svg>',
  err: '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>',
};

let timer = null, t0 = 0;
function setStatus(kind, html) {
  $status.className = 'status ' + kind;
  $status.innerHTML = (ICONS[kind] || '') + '<span>' + html + '</span>';
  $status.hidden = false;
}
function startTimer() {
  t0 = Date.now();
  setStatus('info', 'Downloading document… <b>0s</b>');
  timer = setInterval(() => {
    const s = Math.round((Date.now() - t0) / 1000);
    setStatus('info', 'Downloading document… <b>' + s + 's</b>');
  }, 1000);
}
function stopTimer() { clearInterval(timer); timer = null; }
function setLoading(on) {
  $go.disabled = on;
  $goLabel.textContent = on ? 'Downloading…' : 'Download';
  $go.querySelector('.spin')?.remove();
  if (on) $go.prepend(Object.assign(document.createElement('span'), { className: 'spin' }));
}

async function download() {
  const url = $link.value.trim();
  if (!url) { setStatus('err', 'Please paste a document link first.'); return; }
  setLoading(true); startTimer();
  try {
    const resp = await fetch('/api/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    if (!resp.ok) {
      let msg = 'Server error (' + resp.status + ').';
      try { msg = (await resp.json()).error || msg; } catch (_) {}
      setStatus('err', msg);
      return;
    }
    const cd = resp.headers.get('Content-Disposition') || '';
    let name = 'document-download';
    const m = /filename\\*?=(?:UTF-8''|")?([^\";]+)/i.exec(cd);
    if (m) name = decodeURIComponent(m[1].replace(/"/g, ''));
    const blob = await resp.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    const size = blob.size > 1048576
      ? (blob.size / 1048576).toFixed(1) + ' MB'
      : Math.max(1, Math.round(blob.size / 1024)) + ' KB';
    setStatus('ok', 'Downloaded <b>' + name + '</b> (' + size + ').');
  } catch (err) {
    setStatus('err', 'Error: ' + err.message);
  } finally {
    stopTimer(); setLoading(false);
  }
}

$form.addEventListener('submit', e => { e.preventDefault(); download(); });
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "DocGrab/1.0"

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404, "Not found")

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/download":
            self.send_error(404, "Not found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            link = (body.get("url") or "").strip()
            if not link:
                raise ValueError("No document link in the request.")

            path, mime = sd.build_document(link)
            try:
                size = os.path.getsize(path)
                name = os.path.basename(path)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(size))
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{urllib.parse.quote(name)}"')
                self.end_headers()
                with open(path, "rb") as fh:
                    while True:
                        chunk = fh.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            finally:
                sd.cleanup_result(path)
        except Exception as exc:  # noqa: BLE001
            payload = json.dumps({"error": str(exc)}).encode("utf-8")
            try:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception:  # noqa: BLE001
                pass

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


def main():
    sd._ensure_deps()
    ap = argparse.ArgumentParser(description="Web UI for the document downloader")
    ap.add_argument("--port", type=int, default=8765,
                    help="Port for the server (default 8765)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="Address to bind (default 127.0.0.1)")
    args = ap.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[*] Document Grabber running at http://{args.host}:{args.port}")
    print("[*] Open the page, paste a document link, press Download. Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Server stopped.")


if __name__ == "__main__":
    main()