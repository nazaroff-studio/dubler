#!/usr/bin/env python3
"""Mock of the dubler live endpoint (CONTRACT §5) for testing the tray app without the real server.

    .venv/bin/python macapp/tools/mock_live_server.py --port 18799 [--every 2.0] [--summary out.json]

Checks: first message is `start` with sample_rate 16000; binary frames are s16le, 3200 bytes (100 ms);
received audio seconds vs wall-clock (rate bugs); per-chunk RMS and zero-crossing frequency (is it the tone
we played?). For every `--every` seconds of received audio replies `segment` + `audio` (660 Hz sine, 24 kHz,
1 s) with t0 = chunk start, plus `status`. Answers `ping` with `pong`.
"""
import argparse
import asyncio
import base64
import json
import math
import struct
import time

from websockets.asyncio.server import serve


def rms_and_freq(samples, sr):
    if not samples:
        return 0.0, 0.0
    acc = sum((s / 32768.0) ** 2 for s in samples)
    zc = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return math.sqrt(acc / len(samples)), zc / 2 / (len(samples) / sr)


def sine_pcm(freq=660.0, sr=24000, dur=1.0, amp=0.3):
    n = int(sr * dur)
    return b"".join(struct.pack("<h", int(amp * 32767 * math.sin(2 * math.pi * freq * i / sr))) for i in range(n))


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18799)
    ap.add_argument("--every", type=float, default=2.0)
    ap.add_argument("--summary")
    args = ap.parse_args()
    tone = base64.b64encode(sine_pcm()).decode()
    sessions = []

    async def handler(ws):
        path = ws.request.path
        info = {"path": path, "start": None, "frames": 0, "bad_frames": 0, "samples": 0, "chunks": [],
                "replies": 0, "pings": 0, "stop": False, "t_first": None, "t_last": None}
        sessions.append(info)
        print(f"connect {path}", flush=True)
        if path != "/api/live":
            await ws.close(code=4404, reason="not found")
            return
        first = await ws.recv()
        if not isinstance(first, str) or json.loads(first).get("type") != "start":
            print(f"PROTOCOL ERROR: first message is not start: {first!r:.200}", flush=True)
            await ws.close(code=4400)
            return
        info["start"] = json.loads(first)
        print(f"start {info['start']}", flush=True)
        sr = info["start"].get("sample_rate", 16000)
        await ws.send(json.dumps({"type": "ready", "session": f"l_mock{len(sessions)}"}))
        chunk, chunk_t0, seg = [], 0.0, 0
        async for msg in ws:
            now = time.monotonic()
            if isinstance(msg, str):
                m = json.loads(msg)
                if m.get("type") == "ping":
                    info["pings"] += 1
                    await ws.send(json.dumps({"type": "pong"}))
                elif m.get("type") == "stop":
                    info["stop"] = True
                    print("stop received", flush=True)
                    break
                continue
            if info["t_first"] is None:
                info["t_first"] = now
            info["t_last"] = now
            info["frames"] += 1
            if len(msg) != 3200:
                info["bad_frames"] += 1
            s = list(struct.unpack(f"<{len(msg) // 2}h", msg[: len(msg) // 2 * 2]))
            info["samples"] += len(s)
            chunk += s
            if len(chunk) >= args.every * sr:
                r, f = rms_and_freq(chunk, sr)
                info["chunks"].append({"t0": round(chunk_t0, 2), "rms": round(r, 4), "freq": round(f, 1)})
                print(f"chunk t0={chunk_t0:.1f}s dur={len(chunk) / sr:.2f}s rms={r:.4f} freq~{f:.0f}Hz", flush=True)
                seg += 1
                t1 = chunk_t0 + len(chunk) / sr
                await ws.send(json.dumps({"type": "segment", "id": seg, "t0": chunk_t0, "t1": t1,
                                          "en": f"mock phrase {seg}", "ru": f"тестовая фраза {seg}"}))
                await ws.send(json.dumps({"type": "audio", "id": seg, "t0": chunk_t0, "sr": 24000,
                                          "pcm_b64": tone, "dur": 1.0}))
                await ws.send(json.dumps({"type": "status", "lag": 0.5, "queue": 0}))
                info["replies"] += 1
                chunk_t0 = t1
                chunk = []
        wall = (info["t_last"] - info["t_first"]) if info["t_first"] else 0
        print(f"session end: frames={info['frames']} bad={info['bad_frames']} audio={info['samples'] / sr:.2f}s "
              f"wall={wall:.2f}s replies={info['replies']} stop={info['stop']}", flush=True)
        info["audio_seconds"] = info["samples"] / sr
        info["wall_seconds"] = wall
        if args.summary:
            with open(args.summary, "w") as fh:
                json.dump(sessions, fh, indent=1, default=str)

    async with serve(handler, "127.0.0.1", args.port, max_size=None):
        print(f"mock live server on ws://127.0.0.1:{args.port}/api/live", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
