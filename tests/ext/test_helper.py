"""Unit tests for helper/dubler_helper.py with a fake upstream and a stubbed downloader.

Run: .venv/bin/python -m pytest tests/ext/test_helper.py -q
"""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "helper"))
import dubler_helper as dh  # noqa: E402

EXT_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
VID = "UF8uR6Z6KLc"


# ---------------------------------------------------------------- fake upstream server

class FakeUpstream:
    def __init__(self):
        self.videos: dict[str, dict] = {}
        self.jobs_posted: list[dict] = []
        self.requests: list[tuple[str, str, dict, bytes]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body: bytes, ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                outer.requests.append(("GET", self.path, dict(self.headers), b""))
                if self.path == "/api/health":
                    return self._send(200, json.dumps({"ok": True, "version": "fake"}).encode())
                if self.path.startswith("/api/videos/"):
                    vid = self.path.rsplit("/", 1)[1]
                    if vid in outer.videos:
                        return self._send(200, json.dumps(outer.videos[vid]).encode())
                    return self._send(404, b'{"error":"nf"}')
                if self.path.startswith("/api/jobs/j1/clips/"):
                    return self._send(200, b"OggS" + b"\x00" * 200_000, "audio/ogg")
                if self.path.startswith("/api/jobs/j1/manifest"):
                    return self._send(200, json.dumps({"job_id": "j1", "rev": 3, "segments": [],
                                                       "q": self.path}).encode())
                if self.path == "/api/teapot":
                    return self._send(418, b"short and stout", "text/plain")
                self._send(404, b'{"error":"nf"}')

            def do_POST(self):
                body = self._read()
                outer.requests.append(("POST", self.path, dict(self.headers), body))
                if self.path == "/api/jobs":
                    outer.jobs_posted.append({"ctype": self.headers.get("Content-Type"), "body": body})
                    return self._send(200, b'{"job_id":"j_new","status":"queued"}')
                if self.path.endswith("/focus"):
                    return self._send(200, json.dumps({"ok": True, "echo": json.loads(body)}).encode())
                self._send(404, b"{}")

            def do_DELETE(self):
                outer.requests.append(("DELETE", self.path, dict(self.headers), b""))
                self._send(200, b'{"deleted":true}')

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def upstream():
    u = FakeUpstream()
    yield u
    u.close()


class StubDownloader:
    def __init__(self, src: Path | None = None, delay: float = 0.0, fail: bool = False):
        self.calls = 0
        self.src = src
        self.delay = delay
        self.fail = fail

    def __call__(self, video_id, url, out_dir, progress):
        self.calls += 1
        self.url = url
        progress(0.5)
        time.sleep(self.delay)
        if self.fail:
            raise dh.DownloadError("boom")
        dst = out_dir / f"{video_id}.webm"
        if self.src:
            shutil.copy(self.src, dst)
        else:
            dst.write_bytes(b"raw")
        progress(1.0)
        return dst, {"title": "Stub title", "duration": 12.5}


def fake_transcode(src: Path, dst: Path):
    dst.write_bytes(b"OggS-fake-" + src.read_bytes()[:10])


@pytest.fixture
def make_helper(upstream, tmp_path):
    servers = []

    def _make(downloader=None, transcoder=fake_transcode, tunnel=None, allowed=None):
        up = dh.Upstream(f"http://127.0.0.1:{upstream.port}")
        ingest = dh.IngestManager(up, tmp_path / "cache", downloader or StubDownloader(), transcoder)
        helper = dh.Helper(up, ingest, tunnel, allowed)
        srv = dh.build_server("127.0.0.1", 0, helper)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return helper, srv.server_address[1]

    yield _make
    for s in servers:
        s.shutdown()
        s.server_close()


def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    h = {"Content-Type": "application/json"} if isinstance(body, dict) else {}
    h.update(headers or {})
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return r.status, hdrs, raw


def jreq(*a, **kw):
    s, h, raw = req(*a, **kw)
    return s, h, json.loads(raw)


def wait_state(port, vid, states=("done", "error"), timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s, _, b = jreq(port, "GET", f"/helper/ingest/{vid}")
        if s == 200 and b["state"] in states:
            return b
        time.sleep(0.05)
    raise AssertionError("ingest did not finish")


# ---------------------------------------------------------------- tests

def test_health_reports_server_and_tunnel(make_helper):
    _, port = make_helper()
    s, _, b = jreq(port, "GET", "/helper/health")
    assert s == 200 and b["ok"] is True
    assert b["tunnel"] == "up"  # no tunnel object → reachability of upstream
    assert b["server"]["version"] == "fake"


def test_health_when_upstream_down(make_helper, upstream):
    _, port = make_helper()
    upstream.close()
    s, _, b = jreq(port, "GET", "/helper/health")
    assert s == 200 and b["tunnel"] == "down" and b["server"] is None


def test_dub_rejects_bad_video_id(make_helper):
    _, port = make_helper()
    for bad in ["short", "../../etc/pa", "UF8uR6Z6KLc1", "UF8uR6Z6KL;", None, 123]:
        s, _, _ = jreq(port, "POST", "/helper/dub", {"video_id": bad})
        assert s == 400, bad
    assert jreq(port, "GET", "/helper/ingest/..%2F..%2Fxx")[0] in (400, 404)
    assert jreq(port, "GET", "/helper/ingest/bad")[0] == 400


def test_ingest_skips_when_video_exists(make_helper, upstream):
    dl = StubDownloader()
    _, port = make_helper(downloader=dl)
    upstream.videos[VID] = {"job_id": "j_exist", "status": "synthesizing"}
    s, _, b = jreq(port, "POST", "/helper/dub", {"video_id": VID})
    assert s == 200 and b["video_id"] == VID
    done = wait_state(port, VID)
    assert done["state"] == "done" and done["job_id"] == "j_exist"
    assert dl.calls == 0 and upstream.jobs_posted == []


def test_ingest_downloads_transcodes_and_uploads(make_helper, upstream, tmp_path):
    dl = StubDownloader()
    _, port = make_helper(downloader=dl)
    jreq(port, "POST", "/helper/dub", {"video_id": VID, "url": "https://www.youtube.com/watch?v=UF8uR6Z6KLc&t=5"})
    done = wait_state(port, VID)
    assert done["state"] == "done", done
    assert done["job_id"] == "j_new" and done["title"] == "Stub title"
    assert dl.calls == 1 and "t=5" in dl.url
    assert len(upstream.jobs_posted) == 1
    p = upstream.jobs_posted[0]
    assert p["ctype"].startswith("multipart/form-data; boundary=")
    body = p["body"]
    for frag in [b'name="video_id"\r\n\r\nUF8uR6Z6KLc', b'name="title"\r\n\r\nStub title',
                 b'name="duration"\r\n\r\n12.500', b'name="source_url"\r\n\r\nhttps://www.youtube.com/watch?v=UF8uR6Z6KLc&t=5',
                 b'name="audio"; filename="UF8uR6Z6KLc.ogg"', b"OggS-fake-raw"]:
        assert frag in body, frag
    assert b'name="force"' not in body
    assert (tmp_path / "cache" / f"{VID}.dub.ogg").exists()


def test_non_youtube_url_is_replaced_by_canonical(make_helper):
    dl = StubDownloader()
    _, port = make_helper(downloader=dl)
    jreq(port, "POST", "/helper/dub", {"video_id": VID, "url": "file:///etc/passwd"})
    wait_state(port, VID)
    assert dl.url == f"https://www.youtube.com/watch?v={VID}"


def test_force_reuploads_with_cache_and_force_field(make_helper, upstream):
    dl = StubDownloader()
    _, port = make_helper(downloader=dl)
    upstream.videos[VID] = {"job_id": "j_exist", "status": "done"}
    jreq(port, "POST", "/helper/dub", {"video_id": VID, "force": True})
    assert wait_state(port, VID)["job_id"] == "j_new"
    jreq(port, "POST", "/helper/dub", {"video_id": VID, "force": "1"})
    wait_state(port, VID)
    assert dl.calls == 1, "second run must reuse the cached audio"
    assert len(upstream.jobs_posted) == 2
    assert all(b'name="force"\r\n\r\n1' in p["body"] for p in upstream.jobs_posted)


def test_concurrent_requests_are_deduped(make_helper, upstream):
    dl = StubDownloader(delay=0.5)
    _, port = make_helper(downloader=dl)
    results = []
    ths = [threading.Thread(target=lambda: results.append(jreq(port, "POST", "/helper/dub", {"video_id": VID})))
           for _ in range(5)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert all(r[0] == 200 and r[2]["video_id"] == VID for r in results)
    # progress from the downloader is reported while downloading (0.5 × 0.95)
    b = wait_state(port, VID, states=("downloading",))
    t0 = time.time()
    while b["progress"] == 0 and time.time() - t0 < 2:
        b = jreq(port, "GET", f"/helper/ingest/{VID}")[2]
    assert b["state"] == "downloading" and b["progress"] == pytest.approx(0.475)
    wait_state(port, VID)
    assert dl.calls == 1 and len(upstream.jobs_posted) == 1


def test_download_error_is_reported(make_helper, upstream):
    _, port = make_helper(downloader=StubDownloader(fail=True))
    b = wait_state(port, VID) if jreq(port, "POST", "/helper/dub", {"video_id": VID}) else None
    assert b["state"] == "error" and "boom" in b["error"]
    assert upstream.jobs_posted == []


def test_ingest_unknown_is_404(make_helper):
    _, port = make_helper()
    assert jreq(port, "GET", f"/helper/ingest/{VID}")[0] == 404


def test_proxy_get_post_delete_and_status(make_helper, upstream):
    _, port = make_helper()
    s, h, b = jreq(port, "GET", "/api/jobs/j1/manifest?since_rev=2")
    assert s == 200 and b["q"] == "/api/jobs/j1/manifest?since_rev=2"
    assert h["content-type"] == "application/json"
    s, h, raw = req(port, "GET", "/api/jobs/j1/clips/12.ogg")
    assert s == 200 and h["content-type"] == "audio/ogg" and len(raw) == 200_004
    s, _, b = jreq(port, "POST", "/api/jobs/j1/focus", {"t": 42.5})
    assert s == 200 and b["echo"] == {"t": 42.5}
    s, _, b = jreq(port, "DELETE", "/api/jobs/j1")
    assert s == 200 and b["deleted"] is True
    s, h, raw = req(port, "GET", "/api/teapot")
    assert s == 418 and raw == b"short and stout" and h["content-type"] == "text/plain"
    assert jreq(port, "GET", "/api/nope")[0] == 404
    # origin/cookie headers are not forwarded upstream
    req(port, "GET", "/api/health", headers={"Origin": EXT_ORIGIN, "Cookie": "a=b"})
    fwd = [r for r in upstream.requests if r[1] == "/api/health"][-1][2]
    assert "Origin" not in fwd and "Cookie" not in fwd


def test_proxy_upstream_down_is_502(make_helper, upstream):
    _, port = make_helper()
    upstream.close()
    s, _, b = jreq(port, "GET", "/api/health")
    assert s == 502 and "upstream" in b["error"]


def test_cors_extension_origin_allowed(make_helper):
    _, port = make_helper()
    s, h, _ = req(port, "OPTIONS", "/helper/dub", headers={
        "Origin": EXT_ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    assert s == 204 and h["access-control-allow-origin"] == EXT_ORIGIN
    assert "POST" in h["access-control-allow-methods"]
    s, h, _ = req(port, "GET", "/helper/health", headers={"Origin": EXT_ORIGIN})
    assert s == 200 and h["access-control-allow-origin"] == EXT_ORIGIN
    s, h, _ = req(port, "GET", "/api/jobs/j1/manifest", headers={"Origin": EXT_ORIGIN})
    assert h["access-control-allow-origin"] == EXT_ORIGIN


def test_cors_web_origin_rejected(make_helper, upstream):
    _, port = make_helper()
    s, h, _ = req(port, "OPTIONS", "/helper/dub", headers={"Origin": "https://evil.example"})
    assert s == 403 and "access-control-allow-origin" not in h
    s, _, _ = req(port, "POST", "/helper/dub", body=json.dumps({"video_id": VID}).encode(),
                  headers={"Origin": "https://www.youtube.com", "Content-Type": "text/plain"})
    assert s == 403
    s, _, _ = req(port, "DELETE", "/api/jobs/j1", headers={"Origin": "https://evil.example"})
    assert s == 403
    assert not any(r[0] == "DELETE" for r in upstream.requests)


def test_allowed_origin_pinning(make_helper):
    _, port = make_helper(allowed=["chrome-extension://pinned"])
    assert req(port, "GET", "/helper/health", headers={"Origin": EXT_ORIGIN})[0] == 403
    assert req(port, "GET", "/helper/health", headers={"Origin": "chrome-extension://pinned"})[0] == 200


def test_dns_rebinding_host_rejected(make_helper):
    _, port = make_helper()
    assert req(port, "GET", "/helper/health", headers={"Host": "evil.example:8790"})[0] == 403
    assert req(port, "GET", "/helper/health", headers={"Host": f"localhost:{port}"})[0] == 200


def test_tunnel_restarts_with_backoff(tmp_path):
    # a fake "ssh" that exits immediately: the manager must keep restarting it
    fake = tmp_path / "fakessh"
    fake.write_text("#!/bin/sh\necho \"$@\" >> \"%s\"\nexit 255\n" % (tmp_path / "calls"))
    fake.chmod(0o755)
    t = dh.Tunnel("user@host", 18999, 8765, ssh_bin=str(fake))
    cmd = t.command()
    assert "BatchMode=yes" in cmd and "ExitOnForwardFailure=yes" in cmd
    assert cmd[-3:] == ["-L", "18999:127.0.0.1:8765", "user@host"]
    t.start()
    time.sleep(1.8)  # backoff 1 s → at least 2 starts
    t.stop()
    calls = (tmp_path / "calls").read_text().strip().splitlines()
    assert len(calls) >= 2 and t.restarts >= 2
    assert not t.is_up() and "rc=255" in t.last_error


def test_tunnel_stop_kills_process(tmp_path):
    fake = tmp_path / "fakessh"
    fake.write_text("#!/bin/sh\nexec sleep 30\n")
    fake.chmod(0o755)
    t = dh.Tunnel("user@host", 18998, 8765, ssh_bin=str(fake))
    t.start()
    time.sleep(0.3)
    assert t.proc and t.proc.poll() is None
    assert not t.is_up()  # process alive but nothing listens on the port
    t.stop()
    assert t.proc.wait(5) is not None


@pytest.mark.skipif(not shutil.which("ffmpeg") and not Path("/opt/homebrew/bin/ffmpeg").exists(),
                    reason="ffmpeg missing")
def test_real_transcode(tmp_path):
    src = tmp_path / "tone.wav"
    subprocess.run([dh._tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=2", "-ac", "2",
                    "-ar", "44100", str(src)], check=True)
    dst = tmp_path / "out.dub.ogg"
    dh.transcode(src, dst)
    info = subprocess.run([dh._tool("ffprobe"), "-v", "error", "-show_entries",
                           "stream=codec_name,channels,sample_rate", "-of", "json", str(dst)],
                          capture_output=True, text=True, check=True).stdout
    st = json.loads(info)["streams"][0]
    assert st["codec_name"] == "opus" and st["channels"] == 1
    assert abs(dh.ffprobe_duration(dst) - 2.0) < 0.1


# ---------------------------------------------------------------- Yahoo Finance

YUUID = "fc228d3b-c478-46fe-9536-e05caaa88902"
YPAGE = "https://finance.yahoo.com/video/amd-ceo-dr-lisa-su-reflects-on-her-biggest-lessons-of-2026-153656562.html"


def streams_json(uuid=YUUID, live=False, title="AMD CEO", duration=95):
    return json.dumps({"query": {"results": {"mediaObj": [{
        "id": uuid, "meta": {"title": title, "duration": duration, "url": YPAGE, "uplynk_live": False},
        "streams": [{"host": "https://edge.api.brightcove.com", "live": live, "format": "m3u8"}]}]}}}).encode()


class FakeYahooGet:
    def __init__(self, pages=None):
        self.pages = pages or {}
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        assert dh.yahoo_url_allowed(url), url
        for prefix, (status, body) in self.pages.items():
            if url.startswith(prefix):
                return status, body
        return 404, b""


def test_yahoo_url_allow_list():
    ok = [YPAGE, "https://finance.yahoo.com/videos/", "https://video.media.yql.yahoo.com/v1/x.m3u8",
          "https://uk.finance.yahoo.com/video/x.html"]
    bad = ["http://finance.yahoo.com/video/x.html", "https://finance.yahoo.com.evil.com/x",
           "https://evilyahoo.com/x", "https://yahoo.com@evil.com/x", "https://finance.yahoo.com:8443/x",
           "file:///etc/passwd", "https://www.youtube.com/watch?v=x", "javascript:alert(1)", ""]
    assert all(dh.yahoo_url_allowed(u) for u in ok)
    assert not any(dh.yahoo_url_allowed(u) for u in bad)
    # redirects off yahoo.com are refused
    h = dh._YahooOnlyRedirect()
    with pytest.raises(dh.urllib.error.HTTPError):
        h.redirect_request(None, None, 302, "Found", {}, "https://evil.example/x")


def test_resolve_yahoo_variants():
    page = b'<html>..."contentId":"' + YUUID.encode() + b'","x":1 ...<script>"contentId":"00000000-0000-0000-0000-000000000000"'
    get = FakeYahooGet({YPAGE: (200, page)})
    assert dh.resolve_yahoo(None, YPAGE, get) == YUUID          # first contentId on the page
    other = "94cca8b6-d8be-45ab-afa9-cd753f35eec9"
    assert dh.resolve_yahoo(other, YPAGE, get) == other         # explicit uuid wins (inline player moved on)
    assert len(get.calls) == 1
    hls = f"https://video.media.yql.yahoo.com/v1/video/sapi/hlsstreams/{YUUID}.m3u8?site=finance"
    assert dh.resolve_yahoo(None, hls, get) == YUUID and len(get.calls) == 1
    with pytest.raises(ValueError):
        dh.resolve_yahoo("../../etc/passwd", None, get)
    with pytest.raises(ValueError):
        dh.resolve_yahoo(None, "https://evil.example/video/x.html", get)
    with pytest.raises(LookupError):
        dh.resolve_yahoo(None, "https://finance.yahoo.com/video/missing.html", get)
    with pytest.raises(LookupError):
        dh.resolve_yahoo(None, "https://finance.yahoo.com/videos/", FakeYahooGet({"https://finance.yahoo.com/videos/": (200, b"<html>no id</html>")}))


def test_yahoo_meta_and_download(tmp_path):
    get = FakeYahooGet({"https://video-api.yql.yahoo.com/v1/video/sapi/streams/" + YUUID: (200, streams_json())})
    assert dh.yahoo_meta(YUUID, get) == {"title": "AMD CEO", "duration": 95, "url": YPAGE, "live": False}
    seen = {}

    def fake_ytdlp(vid, url, out_dir, progress, fmt):
        seen.update(vid=vid, url=url, fmt=fmt)
        f = out_dir / f"{vid}.mp4"
        f.write_bytes(b"x")
        return f, {}

    path, meta = dh.yahoo_download(YUUID, YPAGE, tmp_path, lambda f: None, get, fake_ytdlp)
    assert seen["url"] == dh.YAHOO_HLS.format(uuid=YUUID) and seen["fmt"] == "ba/b" and seen["vid"] == YUUID
    assert meta == {"title": "AMD CEO", "duration": 95, "url": YPAGE} and path.name == f"{YUUID}.mp4"
    live = FakeYahooGet({"https://video-api.yql.yahoo.com/": (200, streams_json(live=True))})
    with pytest.raises(dh.DownloadError, match="прямой эфир"):
        dh.yahoo_download(YUUID, "", tmp_path, lambda f: None, live, fake_ytdlp)
    empty = FakeYahooGet({"https://video-api.yql.yahoo.com/": (200, b'{"query":{"results":{"mediaObj":[]}}}')})
    with pytest.raises(dh.DownloadError, match="не найдено"):
        dh.yahoo_meta(YUUID, empty)


@pytest.fixture
def yahoo_helper(make_helper):
    calls = []

    def ydl(video_id, url, out_dir, progress):
        calls.append((video_id, url))
        f = out_dir / f"{video_id}.mp4"
        f.write_bytes(b"yahoo-raw")
        return f, {"title": "Yahoo title", "duration": 95, "url": YPAGE}

    helper, port = make_helper()
    helper.ingest.downloaders["yahoo"] = ydl
    helper.yahoo_get = FakeYahooGet({YPAGE: (200, b'"contentId":"' + YUUID.encode() + b'"')})
    return helper, port, calls


def test_dub_yahoo_from_page_url(yahoo_helper, upstream):
    helper, port, calls = yahoo_helper
    s, _, b = jreq(port, "POST", "/helper/dub", {"url": YPAGE, "source": "yahoo"})
    assert s == 200 and b["video_id"] == YUUID and b["source"] == "yahoo"
    done = wait_state(port, YUUID)
    assert done["state"] == "done" and done["job_id"] == "j_new" and done["title"] == "Yahoo title"
    assert calls == [(YUUID, YPAGE)]
    body = upstream.jobs_posted[0]["body"]
    assert f'name="video_id"\r\n\r\n{YUUID}'.encode() in body
    assert f'name="source_url"\r\n\r\n{YPAGE}'.encode() in body
    assert b'name="duration"\r\n\r\n95.000' in body


def test_dub_yahoo_uuid_inferred_source_and_skip_existing(yahoo_helper, upstream):
    helper, port, calls = yahoo_helper
    other = "94cca8b6-d8be-45ab-afa9-cd753f35eec9"
    upstream.videos[other] = {"job_id": "j_y", "status": "synthesizing"}
    s, _, b = jreq(port, "POST", "/helper/dub", {"video_id": other, "url": YPAGE})  # no source → inferred
    assert s == 200 and b["source"] == "yahoo"
    assert wait_state(port, other)["job_id"] == "j_y"
    assert calls == [] and helper.yahoo_get.calls == []  # explicit uuid: no page fetch, existing job reused
    assert jreq(port, "GET", f"/helper/ingest/{other}")[0] == 200


def test_dub_yahoo_rejects_bad_input(yahoo_helper):
    _, port, _ = yahoo_helper
    for body in [{"url": "https://evil.example/video/x.html", "source": "yahoo"},
                 {"video_id": "UF8uR6Z6KLc", "source": "yahoo"},
                 {"video_id": "not-a-uuid-at-all-xxxxxxxxxxxxxxxxxx", "source": "yahoo"},
                 {"source": "yahoo"},
                 {"video_id": YUUID, "source": "vimeo"},
                 {"video_id": YUUID, "source": "youtube"}]:
        assert jreq(port, "POST", "/helper/dub", body)[0] == 400, body
    s, _, b = jreq(port, "POST", "/helper/dub", {"url": "https://finance.yahoo.com/video/missing.html"})
    assert s == 502 and "HTTP 404" in b["error"]
