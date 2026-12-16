"""MT bake-off on real segments: python scripts/bench_mt.py AUDIO --models gemma4:12b-it-qat qwen3.5:9b-q8_0
Runs ASR once (cached), then translates the first N segments with each model.
Reports JSON validity, budget compliance, leftover Latin/digits, speed; writes a side-by-side .md."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

from dubler import audio  # noqa: E402
from dubler.config import settings  # noqa: E402
from dubler.normalize_ru import has_problems  # noqa: E402
from dubler.segment import Word, assign_slots, build_segments  # noqa: E402
from dubler.translate import Translator  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--models", nargs="+", required=True)
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--out", default=str(settings.home / "bench" / "mt"))
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    cache = out / (Path(a.audio).stem + ".words.json")
    if cache.exists():
        words = [Word(**w) for w in json.loads(cache.read_text())]
    else:
        from dubler.asr import transcribe_words
        wav = out / (Path(a.audio).stem + ".16k.wav")
        audio.decode(a.audio, wav, 16000)
        t0 = time.time()
        words = list(transcribe_words(str(wav)))
        print(f"ASR {time.time() - t0:.1f}s, {len(words)} words")
        cache.write_text(json.dumps([w.__dict__ for w in words]))
    segs = build_segments(words)
    assign_slots(segs, audio.probe_duration(a.audio) or segs[-1].src_end + 5, borrow_max=1.5,
                 borrow_frac=0.7, gap_guard=0.08, vowel_rate=settings.vowel_rate, accept=1.15)
    segs = segs[: a.n]
    results = {}
    for m in a.models:
        tr = Translator(model=m)
        res, ctx, t0 = {}, [], time.time()
        for i in range(0, len(segs), settings.mt_batch):
            b = segs[i:i + settings.mt_batch]
            items = [{"id": s.id, "en": s.text_en, "max_chars": s.max_chars,
                      "dur": s.slot_end - s.src_start} for s in b]
            r = tr.translate_batch(items, ctx[-settings.mt_context:], title="Steve Jobs Stanford commencement")
            res.update(r)
            ctx += [(s.text_en, r.get(s.id, "")) for s in b]
        el = time.time() - t0
        over = [s.id for s in segs if len(res.get(s.id, "")) > s.max_chars]
        bad = [s.id for s in segs if has_problems(res.get(s.id, ""))]
        miss = [s.id for s in segs if not res.get(s.id)]
        results[m] = {"seconds": round(el, 1), "over_budget": len(over), "latin_or_digits": len(bad),
                      "missing": len(miss), "n": len(segs), "stats": tr.stats,
                      "len_ratio": round(sum(len(res.get(s.id, "")) for s in segs) /
                                         max(1, sum(s.max_chars for s in segs)), 3), "res": res}
        print(m, {k: v for k, v in results[m].items() if k != "res"})
    md = ["| # | sec | max | EN | " + " | ".join(a.models) + " |",
          "|---|---|---|---|" + "---|" * len(a.models)]
    for s in segs:
        md.append(f"| {s.id} | {s.slot_end - s.src_start:.1f} | {s.max_chars} | {s.text_en} | " +
                  " | ".join(f"{results[m]['res'].get(s.id, '')} ({len(results[m]['res'].get(s.id, ''))})"
                             for m in a.models) + " |")
    (out / "side_by_side.md").write_text("\n".join(md))
    (out / "summary.json").write_text(json.dumps({m: {k: v for k, v in r.items() if k != "res"}
                                                  for m, r in results.items()}, indent=2))
    print("wrote", out / "side_by_side.md")


if __name__ == "__main__":
    main()
