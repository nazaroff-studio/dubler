"""Client for the TTS worker process (its own venv; see dubler.tts.worker and CONTRACT §4).

If DUBLER_TTS_PYTHON is set, the server spawns and supervises the worker itself.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path

import httpx

from .config import settings

log = logging.getLogger("dubler.tts")


class TTSClient:
    def __init__(self, url: str | None = None, engine: str | None = None, python: str | None = None):
        self.url = (url or settings.tts_url).rstrip("/")
        self.engine = engine or settings.tts_engine
        self.python = settings.tts_python if python is None else python
        self.proc: subprocess.Popen | None = None
        self.client = httpx.Client(timeout=httpx.Timeout(settings.tts_timeout, connect=5.0))
        self._lock = threading.Lock()
        self.caps: dict = {}

    # ---------------------------------------------------------------- process mgmt
    def start(self) -> None:
        if not self.python or self.healthy():
            return
        port = self.url.rsplit(":", 1)[-1]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        env.setdefault("HF_HOME", str(settings.home / "hf"))
        logf = open(settings.home / "logs" / f"tts-{self.engine}.log", "ab") \
            if (settings.home / "logs").is_dir() else subprocess.DEVNULL
        log.info("spawning TTS worker %s on :%s", self.engine, port)
        self.proc = subprocess.Popen([self.python, "-m", "dubler.tts.worker", "--engine", self.engine,
                                      "--port", port, "--device", settings.tts_device],
                                     env=env, stdout=logf, stderr=subprocess.STDOUT)

    def wait_ready(self, timeout: float = 600) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.healthy():
                return True
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(f"TTS worker exited with code {self.proc.returncode}")
            time.sleep(2)
        return False

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def healthy(self) -> bool:
        try:
            r = self.client.get(f"{self.url}/health", timeout=3)
            if r.status_code == 200:
                self.caps = r.json()
                return True
        except httpx.HTTPError:
            pass
        return False

    # ---------------------------------------------------------------- synthesis
    def synth(self, text: str, out_path: str, *, ref_wav: str | None, ref_text: str | None,
              speed: float = 1.0, target_dur: float | None = None, seed: int = 0) -> dict:
        body = {"text": text, "ref_wav": ref_wav, "ref_text": ref_text, "speed": speed,
                "target_dur": target_dur, "seed": seed, "out_path": out_path}
        last = None
        for attempt in range(3):
            try:
                with self._lock:
                    r = self.client.post(f"{self.url}/synth", json=body)
                r.raise_for_status()
                return r.json()
            except httpx.HTTPError as e:
                last = e
                log.warning("TTS synth failed (attempt %d): %s", attempt + 1, e)
                if self.proc and self.proc.poll() is not None:  # worker died → respawn
                    self.start(); self.wait_ready(300)
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"TTS failed: {last}")

    def synth_batch(self, items: list[dict]) -> list[dict]:
        """items: [{text, out_path, ref_wav, ref_text, speed, target_dur, seed}] → results in order.
        Falls back to sequential /synth if the worker has no /synth_batch."""
        last = None
        for attempt in range(3):
            try:
                with self._lock:
                    r = self.client.post(f"{self.url}/synth_batch", json={"items": items})
                if r.status_code == 404:
                    break
                r.raise_for_status()
                return r.json()["results"]
            except httpx.HTTPError as e:
                last = e
                log.warning("TTS batch failed (attempt %d): %s", attempt + 1, e)
                if self.proc and self.proc.poll() is not None:
                    self.start(); self.wait_ready(300)
                time.sleep(2 * (attempt + 1))
        if last is not None and len(items) == 1:
            raise RuntimeError(f"TTS failed: {last}")
        return [self.synth(it["text"], it["out_path"], ref_wav=it.get("ref_wav"),
                           ref_text=it.get("ref_text"), speed=it.get("speed", 1.0),
                           target_dur=it.get("target_dur"), seed=it.get("seed", 0)) for it in items]

    def gender(self, wav: str) -> str | None:
        """'m' / 'f' / None via the worker's /gender classifier (None on any failure)."""
        try:
            r = self.client.post(f"{self.url}/gender", json={"wav": wav}, timeout=30)
            if r.status_code == 200:
                return r.json().get("gender")
        except httpx.HTTPError as e:
            log.warning("gender failed: %s", e)
        return None

    @property
    def supports_stress(self) -> bool:
        return bool(self.caps.get("caps", {}).get("stress_plus"))
