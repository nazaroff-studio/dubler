#!/usr/bin/env python3
"""dubler Mac helper — see docs/CONTRACT.md section 2 and docs/CLIENT.md.

Listens on 127.0.0.1:8790 (stdlib only):
  GET  /helper/health
  POST /helper/dub            {video_id, url?, force?}
  GET  /helper/ingest/{video_id}
  *    /api/*                 transparent proxy to the server through the SSH tunnel

Keeps an `ssh -N -L` tunnel to the GPU server alive (key auth only, BatchMode=yes) unless --no-tunnel
(server on this Mac: --no-tunnel --upstream http://127.0.0.1:18765; helper/run.sh picks the mode from
~/.config/dubler/dubler.env).
"""
from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

log = logging.getLogger("dubler.helper")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")            # YouTube
YAHOO_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")  # Yahoo content uuid
ANY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")             # what the server accepts
YOUTUBE_HOSTS = ("www.youtube.com", "youtube.com", "m.youtube.com", "youtu.be")
YAHOO_STREAMS_API = ("https://video-api.yql.yahoo.com/v1/video/sapi/streams/{uuid}"
                     "?protocol=http&format=m3u8&rt=html&devtype=desktop&site=finance&region=US&lang=en-US")
YAHOO_HLS = ("https://video.media.yql.yahoo.com/v1/video/sapi/hlsstreams/{uuid}.m3u8"
             "?site=finance&region=US&lang=en-US&devtype=desktop")
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
AUDIO_EXTS = (".webm", ".opus", ".m4a", ".mp3", ".ogg", ".mka", ".aac", ".wav", ".mp4", ".ts")
RUNNING_STATES = ("checking", "downloading", "uploading")
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailers", "transfer-encoding", "upgrade", "host", "origin", "referer", "cookie",
}
CHUNK = 64 * 1024


def _tool(name: str) -> str:
    """Find an executable: the venv bin dir first, then PATH, then Homebrew."""
    p = Path(sys.executable).parent / name
    if p.exists():
        return str(p)
    found = shutil.which(name)
    if found:
        return found
    for d in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if (d / name).exists():
            return str(d / name)
    return name


def _yt_dlp_cmd() -> list[str]:
    """The venv's yt-dlp (a stale Homebrew yt-dlp on PATH gets 403 from YouTube)."""
    try:
        import importlib.util
        if importlib.util.find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp", *_yt_dlp_extra()]
    except (ImportError, ValueError):
        pass
    return [_tool("yt-dlp"), *_yt_dlp_extra()]


def _yt_dlp_extra() -> list[str]:
    """DUBLER_YTDLP_ARGS (e.g. "--js-runtimes node": YouTube needs a JS runtime for its challenges;
    yt-dlp uses Deno by default, helper/run.sh switches to Node when there is no Deno)."""
    import shlex
    return shlex.split(os.environ.get("DUBLER_YTDLP_ARGS", ""))


# --------------------------------------------------------------------------- tunnel


class Tunnel:
    """Keeps an `ssh -N -L` subprocess alive, restarting it with exponential backoff."""

    def __init__(self, host: str, local_port: int, remote_port: int,
                 ssh_bin: str = "ssh", extra_args: list[str] | None = None):
        self.host = host
        self.local_port = local_port
        self.remote_port = remote_port
        self.ssh_bin = ssh_bin
        self.extra_args = extra_args or []
        self.proc: subprocess.Popen | None = None
        self.restarts = 0
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def command(self) -> list[str]:
        return [
            self.ssh_bin, "-N",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=20",
            "-o", "ServerAliveCountMax=3",
            "-o", "BatchMode=yes",
            *self.extra_args,
            "-L", f"{self.local_port}:127.0.0.1:{self.remote_port}",
            self.host,
        ]

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="tunnel", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                log.info("tunnel: starting %s", " ".join(self.command()))
                self.proc = subprocess.Popen(
                    self.command(), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                _, err = self.proc.communicate()
                rc = self.proc.returncode
                self.last_error = f"ssh exited rc={rc}: {(err or '').strip()[-300:]}"
            except OSError as e:
                self.last_error = f"ssh failed to start: {e}"
            if self._stop.is_set():
                break
            log.warning("tunnel: %s", self.last_error)
            self.restarts += 1
            if time.monotonic() - started > 60:
                backoff = 1.0  # it ran fine for a while: restart quickly
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 60.0)

    def is_up(self) -> bool:
        if not self.proc or self.proc.poll() is not None:
            return False
        return port_open("127.0.0.1", self.local_port)

    def stop(self) -> None:
        self._stop.set()
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------- download


class DownloadError(RuntimeError):
    pass


def youtube_download(video_id: str, url: str, out_dir: Path,
                     progress: Callable[[float], None]) -> tuple[Path, dict]:
    """Download best audio with yt-dlp. Returns (path, {title, duration})."""
    return ytdlp_download(video_id, url, out_dir, progress, "ba[acodec^=opus]/ba")


def ytdlp_download(video_id: str, url: str, out_dir: Path,
                   progress: Callable[[float], None], fmt: str) -> tuple[Path, dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_file = out_dir / f"{video_id}.ytdlp-meta.txt"
    meta_file.unlink(missing_ok=True)
    cmd = [
        *_yt_dlp_cmd(), "-f", fmt, "--no-playlist",
        "--newline", "--progress",
        "--progress-template", "download:DUBLERPROG %(progress.downloaded_bytes)s %(progress.total_bytes)s %(progress.total_bytes_estimate)s",
        # NB: not -O/--print — it implies --quiet and, with yt-dlp 2026.10, makes YouTube answer 403
        "--print-to-file", "after_move:%(.{filepath,title,duration})j", str(meta_file),
        "-o", str(out_dir / f"{video_id}.%(ext)s"),
        "--", url,
    ]
    env = dict(os.environ)
    env["PATH"] = env.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"  # deno for yt-dlp-ejs
    log.info("yt-dlp: %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=env, stdin=subprocess.DEVNULL)
    meta: dict | None = None
    tail: list[str] = []
    assert proc.stdout
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("DUBLERPROG "):
            parts = line.split()[1:]
            try:
                done = float(parts[0])
                total = next((float(x) for x in parts[1:] if x not in ("NA", "None")), 0.0)
                if total > 0:
                    progress(min(done / total, 1.0))
            except (ValueError, IndexError):
                pass
        elif line:
            tail = (tail + [line])[-8:]
    rc = proc.wait()
    try:
        meta = json.loads(meta_file.read_text().strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        meta = None
    meta_file.unlink(missing_ok=True)
    if rc != 0 or not meta or not meta.get("filepath"):
        raise DownloadError(f"yt-dlp rc={rc}: " + " | ".join(tail)[-500:])
    return Path(meta["filepath"]), {"title": meta.get("title") or "", "duration": meta.get("duration")}


def ffprobe_duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            [_tool("ffprobe"), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def transcode(src: Path, dst: Path) -> None:
    tmp = dst.with_name(dst.stem + ".tmp.ogg")
    cmd = [_tool("ffmpeg"), "-y", "-v", "error", "-i", str(src), "-vn",
           "-ac", "1", "-ar", "24000", "-c:a", "libopus", "-b:a", "48k", str(tmp)]
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise DownloadError(f"ffmpeg rc={r.returncode}: {r.stderr.strip()[-400:]}")
    tmp.replace(dst)


# --------------------------------------------------------------------------- Yahoo Finance


def yahoo_url_allowed(url: str) -> bool:
    """Strict allow-list: https on finance.yahoo.com or another *.yahoo.com host, default port."""
    try:
        u = urllib.parse.urlsplit(str(url))
        host = (u.hostname or "").lower()
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "https" and port in (None, 443) and not u.username and not u.password
            and (host == "finance.yahoo.com" or host.endswith(".yahoo.com")))


class _YahooOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not yahoo_url_allowed(newurl):
            raise urllib.error.HTTPError(newurl, code, f"redirect off yahoo.com: {newurl}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url: str, timeout: float = 15, limit: int = 8 * 1024 * 1024) -> tuple[int, bytes]:
    """GET an allow-listed Yahoo URL (redirects re-checked). Returns (status, body)."""
    if not yahoo_url_allowed(url):
        raise ValueError(f"URL not allowed: {url}")
    opener = urllib.request.build_opener(_YahooOnlyRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(limit)
    except urllib.error.HTTPError as e:
        return e.code, b""


CONTENT_ID_RE = re.compile(rb'"contentId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')
HLS_PATH_RE = re.compile(r"/hlsstreams/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.m3u8$")


def resolve_yahoo(video_id: str | None, url: str | None,
                  get: Callable[[str], tuple[int, bytes]] = http_get) -> str:
    """Return the Yahoo content uuid. An explicit uuid wins (the inline player may have moved on from the page's
    own video); otherwise it is taken from an hlsstreams URL or from the page HTML ("contentId")."""
    if url is not None and not yahoo_url_allowed(url):
        raise ValueError("url must be https://finance.yahoo.com/… (or another *.yahoo.com host)")
    if video_id:
        if not YAHOO_ID_RE.match(video_id):
            raise ValueError("bad yahoo video_id (expected content uuid)")
        return video_id
    if not url:
        raise ValueError("yahoo: video_id or url required")
    m = HLS_PATH_RE.search(urllib.parse.urlsplit(url).path)
    if m:
        return m.group(1)
    status, html = get(url)
    if status != 200:
        raise LookupError(f"yahoo page HTTP {status}")
    m = CONTENT_ID_RE.search(html)
    if not m:
        raise LookupError("contentId not found on the page")
    return m.group(1).decode()


def yahoo_meta(uuid: str, get: Callable[[str], tuple[int, bytes]] = http_get) -> dict:
    """{title, duration, url, live} from Yahoo's streams API."""
    status, body = get(YAHOO_STREAMS_API.format(uuid=uuid))
    if status != 200:
        raise DownloadError(f"yahoo streams API HTTP {status}")
    try:
        objs = json.loads(body)["query"]["results"]["mediaObj"]
        obj = objs[0]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise DownloadError("yahoo: видео не найдено") from e
    meta = obj.get("meta") or {}
    streams = obj.get("streams") or []
    live = bool(meta.get("uplynk_live") or meta.get("live_with_ads") or any(st.get("live") for st in streams))
    return {"title": meta.get("title") or "", "duration": meta.get("duration"),
            "url": meta.get("url") or "", "live": live}


def yahoo_download(video_id: str, url: str, out_dir: Path, progress: Callable[[float], None],
                   get: Callable[[str], tuple[int, bytes]] = http_get,
                   ytdlp: Callable[..., tuple[Path, dict]] = ytdlp_download) -> tuple[Path, dict]:
    """yt-dlp's [yahoo] extractor is broken (404 on metadata): read metadata from the streams API and download the
    separate audio rendition of the hlsstreams m3u8 with the generic extractor."""
    meta = yahoo_meta(video_id, get)
    if meta["live"]:
        raise DownloadError("прямой эфир не поддерживается")
    path, _ = ytdlp(video_id, YAHOO_HLS.format(uuid=video_id), out_dir, progress, "ba/b")
    return path, {"title": meta["title"], "duration": meta["duration"], "url": meta["url"]}


# --------------------------------------------------------------------------- upstream client


class Upstream:
    def __init__(self, base: str, timeout: float = 15.0):
        self.base = base.rstrip("/")
        u = urllib.parse.urlsplit(self.base)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80
        self.timeout = timeout

    def get_json(self, path: str, timeout: float | None = None) -> tuple[int, dict | None]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=timeout or self.timeout) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read() or b"null")
            except ValueError:
                body = None
            return e.code, body

    def post_multipart(self, path: str, fields: dict[str, str], file_field: str,
                       file_path: Path, filename: str, content_type: str) -> tuple[int, dict | None]:
        boundary = "----dubler" + uuid.uuid4().hex
        head = b""
        for k, v in fields.items():
            head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                     f"{v}\r\n").encode()
        head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        size = len(head) + file_path.stat().st_size + len(tail)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=max(self.timeout, 120))
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(size))
            conn.endheaders()
            conn.send(head)
            with open(file_path, "rb") as f:
                while chunk := f.read(CHUNK):
                    conn.send(chunk)
            conn.send(tail)
            r = conn.getresponse()
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"null")
            except ValueError:
                return r.status, {"raw": raw[:300].decode("utf-8", "replace")}
        finally:
            conn.close()


# --------------------------------------------------------------------------- ingest


class IngestManager:
    def __init__(self, upstream: Upstream, cache_dir: Path,
                 downloader: Callable[[str, str, Path, Callable[[float], None]], tuple[Path, dict]] = youtube_download,
                 transcoder: Callable[[Path, Path], None] = transcode,
                 yahoo_downloader: Callable[[str, str, Path, Callable[[float], None]], tuple[Path, dict]] = yahoo_download):
        self.upstream = upstream
        self.cache_dir = cache_dir
        self.downloaders = {"youtube": downloader, "yahoo": yahoo_downloader}
        self.transcoder = transcoder
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}
        self._threads: dict[str, threading.Thread] = {}

    def get(self, video_id: str) -> dict | None:
        with self._lock:
            item = self._items.get(video_id)
            return dict(item) if item else None

    def _set(self, video_id: str, **kw) -> None:
        with self._lock:
            self._items[video_id].update(kw)

    def start(self, video_id: str, url: str | None = None, force: bool = False, source: str = "youtube") -> dict:
        """`url` is the page the user watches (sent to the server as source_url)."""
        if source not in self.downloaders:
            raise ValueError(f"unknown source {source!r}")
        with self._lock:
            cur = self._items.get(video_id)
            if cur and cur["state"] in RUNNING_STATES:
                return dict(cur)  # dedupe concurrent requests
            item = {"video_id": video_id, "state": "checking", "job_id": None, "source": source,
                    "error": None, "progress": 0.0, "title": (cur or {}).get("title")}
            self._items[video_id] = item
            t = threading.Thread(target=self._run, name=f"ingest-{video_id}",
                                 args=(video_id, url or (f"https://www.youtube.com/watch?v={video_id}"
                                                         if source == "youtube" else ""), force, source),
                                 daemon=True)
            self._threads[video_id] = t
            t.start()
            return dict(item)

    def wait(self, video_id: str, timeout: float = 30) -> None:  # for tests
        t = self._threads.get(video_id)
        if t:
            t.join(timeout)

    def _run(self, video_id: str, url: str, force: bool, source: str = "youtube") -> None:
        try:
            self._ingest(video_id, url, force, source)
        except Exception as e:  # noqa: BLE001 — report any failure to the client
            log.exception("ingest %s failed", video_id)
            self._set(video_id, state="error", error=str(e)[:500])

    def _ingest(self, video_id: str, url: str, force: bool, source: str = "youtube") -> None:
        if not force:
            try:
                status, body = self.upstream.get_json(f"/api/videos/{video_id}", timeout=10)
            except OSError as e:
                raise RuntimeError(f"сервер недоступен: {e}") from e
            if status == 200 and body and body.get("job_id") and body.get("status") != "error":
                self._set(video_id, state="done", job_id=body["job_id"], progress=1.0)
                log.info("ingest %s: already on server as %s", video_id, body["job_id"])
                return
            if status not in (200, 404):
                raise RuntimeError(f"сервер ответил {status} на /api/videos/{video_id}")

        self._set(video_id, state="downloading", progress=0.0)
        ogg, meta = self._prepare_audio(video_id, url, source)
        self._set(video_id, title=meta.get("title") or None)

        self._set(video_id, state="uploading", progress=0.0)
        fields = {
            "video_id": video_id,
            "title": meta.get("title") or "",
            "duration": f"{float(meta.get('duration') or 0):.3f}",
            # yahoo: the uuid's canonical page (the tab may show another video after autoplay-next / inline switch)
            "source_url": (meta.get("url") if source == "yahoo" else None) or url or "",
        }
        if force:
            fields["force"] = "1"
        status, body = self.upstream.post_multipart(
            "/api/jobs", fields, "audio", ogg, f"{video_id}.ogg", "audio/ogg")
        if status >= 300 or not body or not body.get("job_id"):
            raise RuntimeError(f"POST /api/jobs → {status}: {json.dumps(body)[:300]}")
        self._set(video_id, state="done", job_id=body["job_id"], progress=1.0)
        log.info("ingest %s: uploaded, job %s", video_id, body["job_id"])

    def _prepare_audio(self, video_id: str, url: str, source: str = "youtube") -> tuple[Path, dict]:
        """Return (mono 24 kHz opus .ogg, meta), using the per-video cache."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        ogg = self.cache_dir / f"{video_id}.dub.ogg"
        meta_path = self.cache_dir / f"{video_id}.json"
        meta: dict = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
            except ValueError:
                meta = {}
        if ogg.exists() and ogg.stat().st_size > 0:
            log.info("ingest %s: using cached %s", video_id, ogg)
        else:
            raw = next((p for p in sorted(self.cache_dir.glob(f"{video_id}.*"))
                        if p.suffix in AUDIO_EXTS and not p.name.endswith(".dub.ogg")
                        and ".tmp." not in p.name), None)
            if raw is None:
                def prog(f: float) -> None:
                    self._set(video_id, progress=round(f * 0.95, 3))
                raw, dl_meta = self.downloaders[source](video_id, url, self.cache_dir, prog)
                meta.update({k: v for k, v in dl_meta.items() if v})
            else:
                log.info("ingest %s: using cached raw %s", video_id, raw)
            self.transcoder(raw, ogg)
            self._set(video_id, progress=1.0)
        if not meta.get("duration"):
            meta["duration"] = ffprobe_duration(ogg) or 0.0
        meta_path.write_text(json.dumps(meta, ensure_ascii=False))
        return ogg, meta


# --------------------------------------------------------------------------- HTTP


class Helper:
    def __init__(self, upstream: Upstream, ingest: IngestManager, tunnel: Tunnel | None,
                 allowed_origins: list[str] | None = None):
        self.upstream = upstream
        self.ingest = ingest
        self.tunnel = tunnel
        self.allowed_origins = allowed_origins  # None → any chrome-extension:// origin
        self.yahoo_get: Callable[[str], tuple[int, bytes]] = http_get  # stubbed in tests

    def origin_allowed(self, origin: str) -> bool:
        if self.allowed_origins is not None:
            return origin in self.allowed_origins
        return origin.startswith("chrome-extension://")

    def tunnel_state(self) -> str:
        if self.tunnel is not None:
            return "up" if self.tunnel.is_up() else "down"
        return "up" if port_open(self.upstream.host, self.upstream.port) else "down"


def make_handler(helper: Helper):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "dubler-helper/1"

        def log_message(self, fmt, *args):  # noqa: D401
            log.info("%s %s", self.address_string(), fmt % args)

        # ---- plumbing
        def _cors(self) -> None:
            origin = self.headers.get("Origin")
            if origin and helper.origin_allowed(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")

        def _json(self, code: int, obj) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(data)

        def _guard(self) -> bool:
            """Reject DNS-rebinding hosts and foreign (web page) origins."""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if host not in ("127.0.0.1", "localhost", "::1"):
                self._json(403, {"error": "bad host"})
                return False
            origin = self.headers.get("Origin")
            if origin and not helper.origin_allowed(origin):
                self._json(403, {"error": "origin not allowed"})
                return False
            return True

        def _body_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 64 * 1024:
                raise ValueError("body too large")
            raw = self.rfile.read(n) if n else b""
            obj = json.loads(raw or b"{}")
            if not isinstance(obj, dict):
                raise ValueError("expected JSON object")
            return obj

        # ---- verbs
        def do_OPTIONS(self):
            origin = self.headers.get("Origin")
            if not origin or not helper.origin_allowed(origin):
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def _dispatch(self, method: str) -> None:
            if not self._guard():
                return
            path = urllib.parse.urlsplit(self.path).path
            try:
                if path.startswith("/api/"):
                    return self._proxy(method)
                if method == "GET" and path == "/helper/health":
                    return self._health()
                if method == "POST" and path == "/helper/dub":
                    return self._dub()
                m = re.fullmatch(r"/helper/ingest/([^/]+)", path)
                if method == "GET" and m:
                    vid = m.group(1)
                    if not ANY_ID_RE.match(vid):
                        return self._json(400, {"error": "bad video_id"})
                    item = helper.ingest.get(vid)
                    return self._json(200, item) if item else self._json(404, {"error": "unknown video_id"})
                self._json(404, {"error": "not found"})
            except (ValueError, json.JSONDecodeError) as e:
                self._json(400, {"error": str(e)})
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _health(self) -> None:
            server = None
            try:
                status, body = helper.upstream.get_json("/api/health", timeout=3)
                if status == 200:
                    server = body
            except OSError:
                pass
            self._json(200, {"ok": True, "tunnel": helper.tunnel_state(), "server": server,
                                 "backend": "remote" if helper.tunnel is not None else "local"})

        def _dub(self) -> None:
            body = self._body_json()
            vid = body.get("video_id")
            url = body.get("url")
            if vid is not None and not isinstance(vid, str) or url is not None and not isinstance(url, str):
                return self._json(400, {"error": "bad video_id/url"})
            source = body.get("source")
            if source is None:  # infer: uuid or yahoo URL → yahoo, otherwise youtube
                source = "yahoo" if (vid and YAHOO_ID_RE.match(vid)) or (url and yahoo_url_allowed(url)) else "youtube"
            force = body.get("force") in (True, 1, "1", "true")
            if source == "yahoo":
                try:
                    vid = resolve_yahoo(vid, url, helper.yahoo_get)
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except (LookupError, OSError) as e:
                    return self._json(502, {"error": f"yahoo: {e}"})
                return self._json(200, helper.ingest.start(vid, url, force, "yahoo"))
            if source != "youtube":
                return self._json(400, {"error": "source must be youtube|yahoo"})
            if not isinstance(vid, str) or not VIDEO_ID_RE.match(vid):
                return self._json(400, {"error": "bad video_id"})
            if url is not None:
                u = urllib.parse.urlsplit(str(url))
                if u.scheme != "https" or u.hostname not in YOUTUBE_HOSTS:
                    url = None  # only ever download from YouTube; fall back to canonical URL
            if url is None:
                url = f"https://www.youtube.com/watch?v={vid}"
            self._json(200, helper.ingest.start(vid, url, force, "youtube"))

        def _proxy(self, method: str) -> None:
            up = helper.upstream
            conn = http.client.HTTPConnection(up.host, up.port, timeout=60)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                conn.putrequest(method, self.path, skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", f"{up.host}:{up.port}")
                for k, v in self.headers.items():
                    if k.lower() not in HOP_BY_HOP and k.lower() != "content-length":
                        conn.putheader(k, v)
                if length or method == "POST":
                    conn.putheader("Content-Length", str(length))
                conn.endheaders()
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    conn.send(chunk)
                    remaining -= len(chunk)
                resp = conn.getresponse()
            except OSError as e:
                conn.close()
                return self._json(502, {"error": f"upstream unavailable: {e}"})
            try:
                self.send_response(resp.status)
                clen = resp.getheader("Content-Length")
                for k, v in resp.getheaders():
                    if k.lower() in HOP_BY_HOP or k.lower().startswith("access-control-"):
                        continue
                    self.send_header(k, v)
                self._cors()
                if clen is None:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if method == "HEAD":
                    return
                while chunk := resp.read(CHUNK):
                    self.wfile.write(chunk)
            finally:
                conn.close()

    return Handler


# --------------------------------------------------------------------------- main


def build_server(listen_host: str, listen_port: int, helper: Helper) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((listen_host, listen_port), make_handler(helper))
    srv.daemon_threads = True
    return srv


def main(argv: list[str] | None = None) -> int:
    env = os.environ
    p = argparse.ArgumentParser(description="dubler Mac helper")
    p.add_argument("--listen-host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(env.get("DUBLER_LISTEN_PORT", 8790)))
    p.add_argument("--ssh-host", default=env.get("DUBLER_SSH_HOST", ""),
                   help="GPU server for the SSH tunnel, e.g. user@gpu.example.com or a Host alias from ~/.ssh/config")
    p.add_argument("--remote-port", type=int, default=int(env.get("DUBLER_REMOTE_PORT", 8765)))
    p.add_argument("--tunnel-port", type=int, default=int(env.get("DUBLER_TUNNEL_PORT", 18765)))
    p.add_argument("--no-tunnel", action="store_true", help="do not start ssh; use --upstream")
    p.add_argument("--upstream", default=None, help="server base URL (default http://127.0.0.1:<tunnel-port>)")
    p.add_argument("--cache-dir", default=env.get("DUBLER_CACHE_DIR", str(Path.home() / "Library" / "Caches" / "Dubler" / "audio")))
    p.add_argument("--allowed-origin", action="append", default=None,
                   help="restrict CORS to these exact origins (default: any chrome-extension://)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    if a.ssh_host and (a.ssh_host.startswith("-") or any(c.isspace() for c in a.ssh_host)):
        p.error("bad --ssh-host / DUBLER_SSH_HOST: one destination, e.g. user@host or a ~/.ssh/config alias")
    if not a.no_tunnel and not a.ssh_host:
        p.error("no GPU server: set DUBLER_SSH_HOST (or --ssh-host user@host), "
                "or run the server on this Mac and pass --no-tunnel (see README)")

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    upstream = Upstream(a.upstream or f"http://127.0.0.1:{a.tunnel_port}")
    tunnel = None
    if not a.no_tunnel:
        tunnel = Tunnel(a.ssh_host, a.tunnel_port, a.remote_port)
        tunnel.start()
    helper = Helper(upstream, IngestManager(upstream, Path(a.cache_dir).expanduser()), tunnel,
                    a.allowed_origin)
    srv = build_server(a.listen_host, a.port, helper)
    log.info("listening on http://%s:%d, upstream %s, tunnel %s, cache %s",
             a.listen_host, a.port, upstream.base, "off" if tunnel is None else tunnel.host, a.cache_dir)

    def shutdown(signum, _frame):
        log.info("signal %s: shutting down", signum)
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        srv.server_close()
        if tunnel:
            tunnel.stop()
        log.info("bye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
