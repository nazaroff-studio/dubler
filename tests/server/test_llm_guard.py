import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from dubler import llm_guard  # noqa: E402


def make(gpu_ok=True, size_vram=8_000_000_000, loaded=True):
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["docker", "exec"]:
            out = "GPU 0: NVIDIA A100-PCIE-40GB (UUID: x)\n" if gpu_ok else ""
            return SimpleNamespace(returncode=0 if gpu_ok else 9, stdout=out, stderr="NVML: Unknown Error")
        return SimpleNamespace(returncode=0, stdout="dubler-ollama\n", stderr="")

    def handler(req: httpx.Request):
        if req.url.path == "/api/ps":
            models = [{"name": "gemma", "size": 8_700_000_000, "size_vram": size_vram}] if loaded else []
            return httpx.Response(200, json={"models": models})
        return httpx.Response(200, json={"message": {"content": "ok"}})

    g = llm_guard.LLMGuard(url="http://ollama.test", model="gemma", runner=runner,
                           http=httpx.Client(transport=httpx.MockTransport(handler)))
    return g, calls


def restarted(calls):
    return any(c[:2] == ["docker", "restart"] for c in calls)


def test_healthy_does_nothing():
    g, calls = make()
    st = g.check()
    assert st["ok"] and st["on_gpu"] and not restarted(calls)


def test_model_on_cpu_triggers_restart_and_warm():
    g, calls = make(size_vram=0)          # the 2026-11-20 incident
    st = g.check()
    assert not st["ok"] and restarted(calls) and st["restarts"] == 1
    assert "CPU" in st["last_problem"]


def test_container_without_gpu_triggers_restart_before_model_reload():
    g, calls = make(gpu_ok=False, loaded=False)
    g.check()
    assert restarted(calls)


def test_cooldown_prevents_restart_loop():
    g, calls = make(size_vram=0)
    g.check(); g.check()
    assert sum(1 for c in calls if c[:2] == ["docker", "restart"]) == 1


def test_no_docker_access_is_not_a_failure():
    def runner(cmd, **kw):
        raise FileNotFoundError("docker")
    g, _ = make()
    g.run = runner
    assert g.check()["ok"]
