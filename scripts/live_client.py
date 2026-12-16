"""Stream an audio file to /api/live in real time and measure dub latency.
python scripts/live_client.py AUDIO [--url ws://127.0.0.1:8765/api/live] [--seconds 120] [--save out.wav]

Latency per phrase = wall time when the audio arrived − wall time when the phrase ENDED in the stream
(and − when it STARTED: that is what the listener perceives as delay)."""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import statistics
import subprocess
import time

import numpy as np
import websockets


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--url", default="ws://127.0.0.1:8765/api/live")
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--speed", type=float, default=1.0, help=">1 streams faster than real time")
    ap.add_argument("--save", default="")
    a = ap.parse_args()
    pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", a.audio, "-t", str(a.seconds), "-ac", "1",
                          "-ar", "16000", "-f", "s16le", "-"], capture_output=True, check=True).stdout
    frame = 3200  # 100 ms of s16 @16k
    lat_end, lat_start, rows, clips = [], [], [], []
    async with websockets.connect(a.url, max_size=50 * 2**20) as ws:
        await ws.send(json.dumps({"type": "start", "sample_rate": 16000, "title": "live test", "app": "cli"}))
        msg = json.loads(await ws.recv())
        assert msg["type"] == "ready", msg
        t_start = time.time()

        async def sender():
            for i in range(0, len(pcm), frame):
                await ws.send(pcm[i:i + frame])
                target = t_start + (i + frame) / 32000 / a.speed
                await asyncio.sleep(max(0, target - time.time()))
            await ws.send(json.dumps({"type": "stop"}))

        task = asyncio.create_task(sender())
        texts = {}
        async for raw in ws:
            m = json.loads(raw)
            now = time.time() - t_start
            if m["type"] == "segment":
                texts[m["id"]] = m
            elif m["type"] == "audio":
                s = texts.get(m["id"], {})
                t1 = s.get("t1", m["t0"]) / a.speed
                le, ls = now - t1, now - m["t0"] / a.speed
                lat_end.append(le); lat_start.append(ls)
                rows.append(f"#{m['id']:3d} {s.get('speaker') or '?'} t0={m['t0']:6.1f} dur_src={s.get('t1', 0) - m['t0']:4.1f} "
                            f"dub={m['dur']:4.1f} after_end={le:4.1f}s after_start={ls:4.1f}s | {s.get('ru', '')[:70]}")
                print(rows[-1], flush=True)
                y = np.frombuffer(base64.b64decode(m["pcm_b64"]), "<i2")
                clips.append((now, m["sr"], y))
            elif m["type"] == "error":
                print("ERROR", m)
            elif m["type"] == "stopped":
                break
        await task
    if lat_end:
        q = lambda v, p: sorted(v)[min(len(v) - 1, int(p * len(v)))]  # noqa: E731
        print(json.dumps({"phrases": len(lat_end),
                          "after_phrase_end_s": {"p50": round(statistics.median(lat_end), 2), "p90": round(q(lat_end, .9), 2), "max": round(max(lat_end), 2)},
                          "after_phrase_start_s": {"p50": round(statistics.median(lat_start), 2), "p90": round(q(lat_start, .9), 2), "max": round(max(lat_start), 2)}}, indent=1))
    if a.save and clips:  # place clips at arrival time → what a listener would hear
        sr = clips[0][1]
        total = int((max(t for t, _, _ in clips) + 15) * sr)
        out = np.zeros(total, np.float32)
        cursor = 0
        for t, _, y in clips:
            st = max(int(t * sr), cursor)
            out[st:st + y.size] += y[: max(0, total - st)] / 32768
            cursor = st + y.size
        import soundfile as sf
        sf.write(a.save, out, sr)


if __name__ == "__main__":
    asyncio.run(main())
