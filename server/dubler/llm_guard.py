"""Watchdog for an Ollama Docker container on a Linux GPU server: keep the translation LLM on the GPU.

Enabled only when DUBLER_LLM_CONTAINER names the container (scripts/gpu_server.sh sets it when Ollama
runs in Docker). A native Ollama, including the Mac app, needs no guard.

Failure seen on our GPU server (2026-11-20): after the model was unloaded for idleness, the reloaded runner
inside the container logged "failed to initialize CUDA: no CUDA-capable device is detected" and
silently ran on 48 CPU threads → every translation timed out. Docker containers can lose GPU device
access after a host cgroup/systemd reload; processes already running keep working, new ones don't.
A container restart restores access.

Checks every INTERVAL s:
  1. `docker exec <container> nvidia-smi -L` must list a GPU (new CUDA processes would work);
  2. any model in /api/ps must have size_vram > 0 (it is not running on the CPU).
On failure: `docker restart <container>` (at most once per COOLDOWN s), then warm the model.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time

import httpx

from .config import settings

log = logging.getLogger("dubler.llm_guard")

CONTAINER = os.environ.get("DUBLER_LLM_CONTAINER", "")
INTERVAL = float(os.environ.get("DUBLER_LLM_GUARD_INTERVAL", "60"))
COOLDOWN = 300.0


class LLMGuard:
    def __init__(self, url: str | None = None, model: str | None = None, container: str = CONTAINER,
                 runner=subprocess.run, http: httpx.Client | None = None):
        self.url = (url or settings.llm_url).rstrip("/")
        self.model = model or settings.llm_model
        self.container = container
        self.run = runner
        self.http = http or httpx.Client(timeout=10)
        self.state = {"ok": None, "on_gpu": None, "last_check": None, "restarts": 0, "last_problem": None}
        self._last_restart = 0.0
        self._stop = threading.Event()

    # ------------------------------------------------------------ checks
    def container_sees_gpu(self) -> bool | None:
        try:
            p = self.run(["docker", "exec", self.container, "nvidia-smi", "-L"],
                         capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("llm guard: docker exec failed: %s", e)
            return None                      # can't tell (no docker access) — don't act on it
        return p.returncode == 0 and "GPU " in (p.stdout or "")

    def model_on_cpu(self) -> bool:
        try:
            models = self.http.get(f"{self.url}/api/ps").json().get("models", [])
        except (httpx.HTTPError, ValueError):
            return False
        return any(m.get("size", 0) > 0 and not m.get("size_vram") for m in models)

    def check(self) -> dict:
        gpu = self.container_sees_gpu()
        cpu = self.model_on_cpu()
        problem = None
        if gpu is False:
            problem = "container cannot see the GPU (new CUDA processes would fall back to CPU)"
        elif cpu:
            problem = "model is loaded on the CPU (size_vram=0)"
        self.state.update(ok=problem is None, on_gpu=(gpu is not False and not cpu),
                          last_check=time.strftime("%Y-%m-%d %H:%M:%S"))
        if problem:
            self.state["last_problem"] = problem
            log.error("llm guard: %s", problem)
            self.heal()
        return self.state

    # ------------------------------------------------------------ healing
    def heal(self) -> bool:
        if time.time() - self._last_restart < COOLDOWN:
            log.warning("llm guard: restart skipped (cooldown)")
            return False
        self._last_restart = time.time()
        log.error("llm guard: restarting container %s", self.container)
        try:
            p = self.run(["docker", "restart", self.container], capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.error("llm guard: restart failed: %s", e)
            return False
        if p.returncode != 0:
            log.error("llm guard: restart failed: %s", (p.stderr or "")[-300:])
            return False
        self.state["restarts"] += 1
        self.warm()
        return True

    def warm(self) -> None:
        for _ in range(30):                   # container needs a few seconds to come up
            try:
                self.http.post(f"{self.url}/api/chat", timeout=120, json={
                    "model": self.model, "messages": [{"role": "user", "content": "ok"}],
                    "stream": False, "think": False, "keep_alive": "30m", "options": {"num_predict": 1}})
                log.info("llm guard: model warmed")
                return
            except httpx.HTTPError:
                time.sleep(2)

    # ------------------------------------------------------------ loop
    def start(self) -> None:
        if not self.container:
            log.info("llm guard off (DUBLER_LLM_CONTAINER not set)")
            return
        threading.Thread(target=self._loop, name="llm-guard", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while True:
            try:
                self.check()
            except Exception:  # noqa: BLE001 — the guard must never die
                log.exception("llm guard check crashed")
            if self._stop.wait(INTERVAL):
                return
