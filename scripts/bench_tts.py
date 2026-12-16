#!/usr/bin/env python3
"""Russian TTS bake-off for dubler.

Subcommands (each runs in its own venv on the GPU server; PYTHONPATH must include server/):

  synth   — in $DUBLER_HOME/venvs/tts-<engine>:
            load engine, warm up, synthesize TEST_SET, write wavs + metrics.json + demo.wav
  asr     — in $DUBLER_HOME/venvs/tts-asr (faster-whisper + jiwer):
            back-transcribe outputs in Russian, add WER/CER to metrics.json
  refprep — in tts-asr: transcribe a reference clip in English (prints text)
  report  — any python: markdown table from several metrics.json

Example:
  B=$DUBLER_HOME; export PYTHONPATH=$B/app/server HF_HOME=$B/hf
  $B/venvs/tts-f5ru/bin/python $B/app/scripts/bench_tts.py synth --engine f5ru \
      --ref $B/bench/tts/ref/jobs_ref.wav --ref-text-file $B/bench/tts/ref/jobs_ref.txt \
      --out $B/bench/tts/f5ru
  $B/venvs/tts-asr/bin/python $B/app/scripts/bench_tts.py asr --dir $B/bench/tts/f5ru
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

# Lecture/interview style sentences. Numbers are already spelled out (MT step does that).
# kind: plain | numbers | translit | long | short | homograph (stress marks variants)
TEST_SET: list[dict] = [
    {"id": "s01_plain", "kind": "plain",
     "text": "Сегодня я хочу рассказать вам три истории из своей жизни."},
    {"id": "s02_plain", "kind": "plain",
     "text": "Я так и не окончил колледж, и сегодня я ближе всего к выпускному за всю свою жизнь."},
    {"id": "s03_numbers", "kind": "numbers",
     "text": "В тысяча девятьсот семьдесят шестом году мы с Возом основали компанию в гараже моих родителей."},
    {"id": "s04_numbers", "kind": "numbers",
     "text": "Через десять лет у нас было четыре тысячи сотрудников и оборот в два миллиарда долларов."},
    {"id": "s05_translit", "kind": "translit",
     "text": "Мы выпустили Макинтош, потом я основал стартап НеКСТ и купил студию Пиксар."},
    {"id": "s06_translit", "kind": "translit",
     "text": "Это был первый компьютер с красивой типографикой, и теперь она есть в каждом ноутбуке."},
    {"id": "s07_question", "kind": "plain",
     "text": "Как вы думаете, почему так много людей боятся менять свою работу?"},
    {"id": "s08_long", "kind": "long",
     "text": "Иногда жизнь бьёт вас кирпичом по голове, но не теряйте веры, потому что единственное, "
             "что помогало мне идти дальше, это любовь к тому, что я делал каждый день."},
    {"id": "s09_short", "kind": "short", "text": "Спасибо вам всем."},
    {"id": "s10_zamok_plain", "kind": "homograph", "text": "Он долго смотрел на старый замок."},
    {"id": "s10_zamok_plus_castle", "kind": "homograph", "text": "Он долго смотрел на старый з+амок."},
    {"id": "s10_zamok_acute_castle", "kind": "homograph", "text": "Он долго смотрел на старый за́мок."},
    {"id": "s10_zamok_plus_lock", "kind": "homograph", "text": "Он долго смотрел на старый зам+ок."},
    {"id": "s10_zamok_acute_lock", "kind": "homograph", "text": "Он долго смотрел на старый замо́к."},
    {"id": "s11_muka_plain", "kind": "homograph", "text": "Для него это была настоящая мука."},
    {"id": "s11_muka_plus_torment", "kind": "homograph", "text": "Для него это была настоящая м+ука."},
    {"id": "s11_muka_acute_torment", "kind": "homograph", "text": "Для него это была настоящая му́ка."},
    {"id": "s11_muka_plus_flour", "kind": "homograph", "text": "Для него это была настоящая мук+а."},
]
# Time-fitting probes: same sentence at -15% duration and at speed 1.15.
FIT_SENTENCE = "s02_plain"
FIT_SHRINK = 0.85
FIT_SPEED = 1.15
WARMUP_TEXT = "Это короткая фраза для прогрева модели."


def _clean(text: str) -> str:
    from dubler.tts.common import strip_stress
    return strip_stress(text)


def _nvsmi_mb(pid: int) -> float:
    """GPU memory used by our process tree according to nvidia-smi (MiB)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout
        return float(sum(float(m) for p, m in (l.split(",") for l in out.strip().splitlines() if l)
                         if int(p) == pid))
    except Exception:
        return float("nan")


def cmd_synth(a) -> None:
    import numpy as np
    import torch

    from dubler.tts.common import count_vowels, trim_silence, write_wav16
    from dubler.tts.engines import load_engine

    os.makedirs(a.out, exist_ok=True)
    ref_text = open(a.ref_text_file, encoding="utf-8").read().strip() if a.ref_text_file else None
    cfg = json.loads(a.cfg)
    pid = os.getpid()
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats()
    nv_peak = 0.0
    t0 = time.perf_counter()
    eng = load_engine(a.engine, device=a.device, **cfg)
    load_s = time.perf_counter() - t0
    nv_peak = max(nv_peak, _nvsmi_mb(pid))
    print(f"[bench] {a.engine} loaded in {load_s:.1f}s", flush=True)

    def run(text, **kw):
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t = time.perf_counter()
        wav, sr = eng.synth(text, a.ref, ref_text, seed=a.seed, **kw)
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        return wav, sr, time.perf_counter() - t

    t = time.perf_counter()
    run(WARMUP_TEXT)
    warm_s = time.perf_counter() - t

    def do(item, suffix="", kind=None, **kw):
        nonlocal nv_peak
        wav, sr, el = run(item["text"], **kw)
        nv_peak = max(nv_peak, _nvsmi_mb(pid))
        rid = item["id"] + suffix
        path = os.path.join(a.out, f"{rid}.wav")
        write_wav16(path, wav, sr)
        dur = len(wav) / sr
        speech = len(trim_silence(wav, sr)) / sr
        clean = _clean(item["text"])
        vowels = count_vowels(clean)
        row = {**item, "id": rid, "kind": kind or item["kind"], "wav": os.path.basename(path), "sr": sr,
               "elapsed": round(el, 3), "dur": round(dur, 3), "speech_dur": round(speech, 3),
               "rtf": round(el / max(dur, 1e-6), 3), "chars": len(clean),
               "letters": sum(ch.isalpha() for ch in clean), "vowels": vowels,
               "cps": round(len(clean) / max(speech, 1e-6), 2), "vps": round(vowels / max(speech, 1e-6), 2)}
        print(f"[bench] {rid}: {dur:.2f}s audio in {el:.2f}s", flush=True)
        return row, wav, sr

    rows, demo, demo_sr = [], [], None
    for item in TEST_SET:
        row, wav, sr = do(item)
        rows.append(row)
        demo_sr = demo_sr or sr
        demo += [wav, np.zeros(int(sr * 0.5), dtype=np.float32)]

    extra = []
    # stress marks passed to the model untouched (adapter normalization bypassed)
    if not a.no_raw:
        mode = eng.stress_mode
        eng.stress_mode = "raw"
        for item in TEST_SET:
            if item["kind"] == "homograph" and not item["id"].endswith("_plain"):
                extra.append(do(item, "__raw", kind="homograph_raw")[0])
        eng.stress_mode = mode
    # parameter sweep, e.g. --sweep rate_vps=4.5,5.5,6.5
    if a.sweep:
        attr, vals = a.sweep.split("=")
        old = getattr(eng, attr)
        for v in vals.split(","):
            setattr(eng, attr, float(v))
            for item in TEST_SET:
                if item["kind"] != "homograph":
                    r = do(item, f"__{attr}{v}", kind="sweep")[0]
                    r["sweep"] = {attr: float(v)}
                    extra.append(r)
        setattr(eng, attr, old)

    # batched throughput (engine.synth_batch; qwen3tts batches on GPU, others loop)
    batch = {}
    if a.batch:
        items = [i for i in TEST_SET if i["kind"] != "homograph"]
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t = time.perf_counter()
        outs = eng.synth_batch([dict(text=i["text"], ref_wav=a.ref, ref_text=ref_text, seed=a.seed)
                                for i in items])
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        el = time.perf_counter() - t
        nv_peak = max(nv_peak, _nvsmi_mb(pid))
        tot = 0.0
        for i, (wav, sr) in zip(items, outs):
            rid = i["id"] + "__batch"
            write_wav16(os.path.join(a.out, f"{rid}.wav"), wav, sr)
            tot += len(wav) / sr
            clean = _clean(i["text"])
            extra.append({**i, "id": rid, "kind": "batch", "wav": f"{rid}.wav", "sr": sr,
                          "dur": round(len(wav) / sr, 3), "speech_dur": round(len(wav) / sr, 3),
                          "chars": len(clean), "vowels": count_vowels(clean), "elapsed": None, "rtf": None})
        batch = {"n": len(items), "elapsed": round(el, 2), "audio_s": round(tot, 2), "rtf": round(el / tot, 3)}
        print(f"[bench] batch of {len(items)}: {tot:.1f}s audio in {el:.1f}s", flush=True)

    # time-fitting probes
    fit = {}
    base = next(r for r in rows if r["id"] == FIT_SENTENCE)
    text = next(i["text"] for i in TEST_SET if i["id"] == FIT_SENTENCE)
    if True:  # native if supports_target_duration, else BaseEngine atempo post-stretch
        target = base["dur"] * FIT_SHRINK
        wav, sr, el = run(text, target_dur=target)
        write_wav16(os.path.join(a.out, f"fit_target{int(FIT_SHRINK*100)}.wav"), wav, sr)
        fit["target"] = {"wav": f"fit_target{int(FIT_SHRINK*100)}.wav", "want": round(target, 3),
                         "got": round(len(wav) / sr, 3), "elapsed": round(el, 3), "text": text,
                         "native": eng.supports_target_duration}
    if True:
        wav, sr, el = run(text, speed=FIT_SPEED)
        write_wav16(os.path.join(a.out, "fit_speed115.wav"), wav, sr)
        fit["speed"] = {"wav": "fit_speed115.wav", "speed": FIT_SPEED, "base_dur": base["dur"],
                        "got": round(len(wav) / sr, 3), "ratio": round(len(wav) / sr / base["dur"], 3),
                        "elapsed": round(el, 3), "text": text, "native": eng.supports_speed}

    write_wav16(os.path.join(a.out, "demo.wav"), np.concatenate(demo), demo_sr)
    nonhom = [r for r in rows if r["kind"] != "homograph"]
    tot_el = sum(r["elapsed"] for r in rows)
    tot_dur = sum(r["dur"] for r in rows)
    summary = {
        "engine": a.engine, "cfg": cfg, "sample_rate": eng.sample_rate,
        "caps": {"stress_plus": eng.supports_stress_plus, "speed": eng.supports_speed,
                 "target_duration": eng.supports_target_duration},
        "load_s": round(load_s, 1), "warmup_s": round(warm_s, 2),
        "torch_peak_mb": round(torch.cuda.max_memory_allocated() / 2**20) if torch.cuda.is_available() else None,
        "nvsmi_peak_mb": nv_peak,
        "rtf": round(tot_el / tot_dur, 3),
        "cps": round(sum(r["chars"] for r in nonhom) / sum(r["speech_dur"] for r in nonhom), 2),
        "vps": round(sum(r["vowels"] for r in nonhom) / sum(r["speech_dur"] for r in nonhom), 2),
        "fit": fit, "batch": batch, "rows": rows, "extra": extra, "ref_wav": a.ref, "ref_text": ref_text,
    }
    with open(os.path.join(a.out, "metrics.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in summary.items() if k not in ("rows", "extra")}, ensure_ascii=False))


# ---------------------------------------------------------------- ASR / WER
_NUM_RE = re.compile(r"\d+")


def _norm_ru(s: str) -> str:
    s = _clean(s).lower().replace("ё", "е")
    try:
        from num2words import num2words
        s = _NUM_RE.sub(lambda m: " " + num2words(int(m.group()), lang="ru") + " ", s)
    except Exception:
        pass
    s = re.sub(r"[^\w\s]|_", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _whisper(model_name: str):
    from faster_whisper import WhisperModel
    import ctranslate2
    cuda = ctranslate2.get_cuda_device_count() > 0
    return WhisperModel(model_name, device="cuda" if cuda else "cpu", compute_type="float16" if cuda else "int8")


CORE_EXCLUDE = ("s03_numbers", "s04_numbers", "s05_translit")  # digits / Latin spellings from ASR
STRESS_WORDS = {"s10": "замок", "s11": "мука"}


def _first_half_share(path: str, start: float, end: float) -> float | None:
    """Energy share of the first half of a word: stressed 1st syllable -> higher share."""
    import numpy as np

    from dubler.tts.common import load_wav
    wav, sr = load_wav(path)
    seg = wav[int(start * sr): int(end * sr)]
    if len(seg) < sr * 0.08:
        return None
    e = seg.astype(np.float64) ** 2
    h = len(e) // 2
    return round(float(e[:h].sum() / (e.sum() + 1e-12)), 3)


def cmd_asr(a) -> None:
    import jiwer

    model = _whisper(a.model)
    for d in a.dir:
        mpath = os.path.join(d, "metrics.json")
        m = json.load(open(mpath, encoding="utf-8"))
        fit_items = [dict(v, id=f"fit_{k}", kind="fit") for k, v in m.get("fit", {}).items()]
        for r in m["rows"] + m.get("extra", []) + fit_items:
            segs, _ = model.transcribe(os.path.join(d, r["wav"]), language="ru", beam_size=5,
                                       vad_filter=False, condition_on_previous_text=False,
                                       word_timestamps=True)
            segs = list(segs)
            hyp = " ".join(s.text.strip() for s in segs)
            ref_n, hyp_n = _norm_ru(r["text"]), _norm_ru(hyp)
            r["asr"] = hyp
            r["wer"] = round(jiwer.wer(ref_n, hyp_n), 3) if hyp_n else 1.0
            r["cer"] = round(jiwer.cer(ref_n, hyp_n), 3) if hyp_n else 1.0
            key = r["id"][:3]
            if r["kind"].startswith("homograph") and key in STRESS_WORDS:
                for s in segs:
                    for w in s.words or []:
                        if STRESS_WORDS[key][:3] in w.word.lower():
                            r["stress_word"] = {"asr": w.word.strip(), "start": w.start, "end": w.end,
                                                "first_half_energy": _first_half_share(
                                                    os.path.join(d, r["wav"]), w.start, w.end)}
            print(f"[asr] {m['engine']} {r['id']}: wer={r['wer']} | {hyp}", flush=True)
        for k, v in m.get("fit", {}).items():
            src = next(x for x in fit_items if x["id"] == f"fit_{k}")
            v.update(asr=src["asr"], wer=src["wer"], cer=src["cer"])

        def agg(rows):
            refs = [_norm_ru(r["text"]) for r in rows]
            hyps = [_norm_ru(r["asr"]) or "-" for r in rows]
            return round(jiwer.wer(refs, hyps), 4), round(jiwer.cer(refs, hyps), 4)

        base = [r for r in m["rows"] if r["kind"] != "homograph" or r["id"].endswith("_plain")]
        m["wer"], m["cer"] = agg(base)
        m["wer_core"], m["cer_core"] = agg([r for r in base if r["id"] not in CORE_EXCLUDE])
        sweep = {}
        for r in m.get("extra", []):
            if r["kind"] == "sweep":
                (attr, v), = r["sweep"].items()
                sweep.setdefault(f"{attr}={v}", []).append(r)
        m["sweep_summary"] = {
            k: {"wer": agg(v)[0], "cer": agg(v)[1],
                "wer_core": agg([r for r in v if not r["id"].startswith(CORE_EXCLUDE)])[0],
                "vps": round(sum(r["vowels"] for r in v) / sum(r["speech_dur"] for r in v), 2),
                "cps": round(sum(r["chars"] for r in v) / sum(r["speech_dur"] for r in v), 2)}
            for k, v in sweep.items()}
        brows = [r for r in m.get("extra", []) if r["kind"] == "batch"]
        if brows:
            m.setdefault("batch", {})["wer"], m["batch"]["cer"] = agg(brows)
        allrows = m["rows"] + m.get("extra", [])
        # '+' passed raw: engines that don't understand it pronounce it ("сплос Амак") -> WER > 0
        raw_plus = [r for r in allrows if r["kind"] == "homograph_raw" and "_plus" in r["id"]]
        m["stress_plus_read_aloud"] = (sum(r["wer"] > 0 for r in raw_plus) / len(raw_plus)) if raw_plus else None
        # castle(1st syllable) vs lock(2nd): first-half energy should be higher for castle if applied
        probe = {}
        for r in allrows:
            sw = r.get("stress_word") or {}
            if sw.get("first_half_energy") is not None:
                probe[r["id"]] = sw["first_half_energy"]
        m["stress_probe"] = probe
        m["asr_model"] = a.model
        with open(mpath, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
        print(f"[asr] {m['engine']}: WER={m['wer']} CER={m['cer']} core WER={m['wer_core']} "
              f"sweep={m['sweep_summary']} probe={probe}", flush=True)


def cmd_sim(a) -> None:
    """Speaker similarity: cosine of ECAPA (speechbrain/spkrec-ecapa-voxceleb) embeddings between the
    reference clip and each base-set output (16 kHz). Cross-lingual, so absolute values are lower
    than same-language SIM; use for ranking engines only."""
    import numpy as np
    import torch
    from speechbrain.inference.speaker import EncoderClassifier

    from dubler.tts.common import load_wav
    enc = EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb",
                                         savedir=os.path.join(os.environ.get("HF_HOME", "."), "ecapa"),
                                         run_opts={"device": "cuda" if torch.cuda.is_available() else "cpu"})

    def emb(path):
        w, _ = load_wav(path, 16000)
        e = enc.encode_batch(torch.from_numpy(w)[None]).squeeze().detach().cpu().numpy()
        return e / (np.linalg.norm(e) + 1e-9)

    for d in a.dir:
        mpath = os.path.join(d, "metrics.json")
        m = json.load(open(mpath, encoding="utf-8"))
        ref = emb(m["ref_wav"])
        sims = []
        for r in m["rows"]:
            if r["kind"] != "homograph" or r["id"].endswith("_plain"):
                r["spk_sim"] = round(float(emb(os.path.join(d, r["wav"])) @ ref), 4)
                sims.append(r["spk_sim"])
        m["spk_sim"] = round(float(np.mean(sims)), 4)
        with open(mpath, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
        print(f"[sim] {os.path.basename(d.rstrip('/'))}: {m['spk_sim']}", flush=True)


def cmd_refprep(a) -> None:
    model = _whisper(a.model)
    segs, _ = model.transcribe(a.wav, language=a.lang, beam_size=5, word_timestamps=a.words,
                               vad_filter=False, condition_on_previous_text=False)
    for s in segs:
        print(f"{s.start:7.2f} {s.end:7.2f} {s.text.strip()}")
        if a.words:
            print("    " + " ".join(f"{w.word.strip()}@{w.start:.2f}-{w.end:.2f}" for w in s.words))


def cmd_report(a) -> None:
    ms = [json.load(open(os.path.join(d, "metrics.json"), encoding="utf-8")) for d in a.dir]
    print("| run | torch peak MB | nvidia-smi MB | load s | RTF | WER | CER | core WER | spk sim | chars/s | vowels/s |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for d, m in zip(a.dir, ms):
        print(f"| {os.path.basename(d.rstrip('/'))} | {m['torch_peak_mb']} | {m['nvsmi_peak_mb']:.0f} | {m['load_s']} "
              f"| {m['rtf']} | {m.get('wer')} | {m.get('cer')} | {m.get('wer_core')} | {m.get('spk_sim')} | {m['cps']} | {m['vps']} |")
    for d, m in zip(a.dir, ms):
        print(f"\n### {os.path.basename(d.rstrip('/'))} cfg={m.get('cfg')}")
        if m.get("batch"):
            print(f"- batch: {json.dumps(m['batch'])}")
        for k, v in (m.get("fit") or {}).items():
            print(f"- fit {k}: {json.dumps({x: v.get(x) for x in ('want', 'speed', 'base_dur', 'got', 'wer', 'native')}, ensure_ascii=False)}")
        if m.get("sweep_summary"):
            print(f"- sweep: {json.dumps(m['sweep_summary'], ensure_ascii=False)}")
        print(f"- stress probe (1st-half energy of target word): {m.get('stress_probe')}")
        for r in m["rows"] + m.get("extra", []):
            if r["kind"] == "sweep" and not a.verbose:
                continue
            print(f"  - {r['id']}: dur {r['dur']}s rtf {r['rtf']} wer {r.get('wer')} — {r.get('asr')}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("synth")
    s.add_argument("--engine", required=True)
    s.add_argument("--cfg", default="{}")
    s.add_argument("--device", default="cuda")
    s.add_argument("--ref")
    s.add_argument("--ref-text-file")
    s.add_argument("--out", required=True)
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--batch", action="store_true", help="also time engine.synth_batch on the base set")
    s.add_argument("--no-raw", action="store_true", help="skip the raw stress-mark pass")
    s.add_argument("--sweep", help="engine attribute sweep, e.g. rate_vps=4.5,5.5,6.5")
    s = sub.add_parser("asr")
    s.add_argument("--dir", nargs="+", required=True)
    s.add_argument("--model", default="large-v3")
    s = sub.add_parser("sim")
    s.add_argument("--dir", nargs="+", required=True)
    s = sub.add_parser("refprep")
    s.add_argument("--wav", required=True)
    s.add_argument("--lang", default="en")
    s.add_argument("--words", action="store_true")
    s.add_argument("--model", default="large-v3")
    s = sub.add_parser("report")
    s.add_argument("--dir", nargs="+", required=True)
    s.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    {"synth": cmd_synth, "asr": cmd_asr, "sim": cmd_sim, "refprep": cmd_refprep, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
