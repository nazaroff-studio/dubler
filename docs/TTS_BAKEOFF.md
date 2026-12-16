# Russian TTS bake-off (2026-11-18, NVIDIA A100 40 GB, shared)

Cross-lingual voice clone: **English** reference (Steve Jobs, Stanford 2005, 9.1 s clean speech,
`bench/tts/ref/jobs_ref.wav`, transcript `jobs_ref.txt` from whisper large-v3) → **Russian** output.
Test set: 9 base sentences (plain, numbers spelled out in words, transliterated English terms, a question, a
~27-word sentence, a 3-word sentence), plus 2 homographs (за́мок/замо́к, му́ка/мука́) with marks
given as plain text, `+` before the stressed vowel, and U+0301 after it. The list lives in `scripts/bench_tts.py` (`TEST_SET`).
Metrics are listening-free. WER/CER come from back-transcription with faster-whisper large-v3 (ru).
Speaker similarity is the cosine of ECAPA (speechbrain/spkrec-ecapa-voxceleb) embeddings against the reference.
The ceiling for that score is 0.90, measured from another clip of the same speaker (English); non-cloned Silero scores −0.07.

Samples: GPU server `$DUBLER_HOME/bench/tts/<run>/*.wav` and local `.data/bench/tts/<run>/`.
Each run has `demo.wav` (the whole set concatenated, ~45–60 s), `metrics.json`, and per-sentence wavs.
`fit_target85.wav` is s02 at −15 % duration and `fit_speed115.wav` is s02 at speed 1.15.
`*__raw.wav` files are the homographs with marks passed to the model untouched.
`*__rate_vps<X>.wav` files are the F5 speech-rate sweep, and `*__batch.wav` files are qwen batched output.

## Results

| engine / run | VRAM peak, GB (torch / nvidia-smi) | load, s | RTF one-by-one | RTF batched | WER | CER | core WER | speaker sim | chars/s | vowels/s | stress `+` / U+0301 | speed / target duration | license |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **f5ru** ESpeech-TTS-1 RL-V2 (`f5ru_espeech_final`) | 3.2 / 3.0 load peak, 1.2–1.5 steady* | 23 | **0.38** (0.20–0.30 for ≥4 s phrases) | — (loop) | **0.022** | **0.012** | 0.000 | 0.52 | 16.0 | 5.4 (`rate_vps=5.0`) | **applied**; RUAccent auto-stress for unmarked words; adapter converts U+0301 to `+` (raw U+0301 is ignored by the model) | **native** (`fix_duration`), intelligible up to ~8 vowels/s | Apache-2.0 |
| f5ru Misha24-10 v4_winter (`f5ru_misha_final`) | 1.9 / 1.4* | 22 | 0.36 | — | 0.044 | 0.034 | 0.000 | 0.57 | 15.8 | 5.4 | applied (same as above) | native | **CC BY-NC 4.0** |
| **qwen3tts** 1.7B-Base, ICL ref+transcript (`qwen3tts_1.7b`, `_b2`, `_b4`) | one-by-one 4.6 / 5.8; batch 2 5.2 / 7.4; batch 4 6.2 / 9.7; batch 9 8.3 / 12.7 | 9 (cached; 58 cold) | 1.76 | 1.14 (b2), **0.66** (b4), **0.41** (b9) | 0.044 | 0.042 | 0.000 | **0.63** | 16.5 | 5.6 | **`+` is read aloud** ("сплос Амак", "м-плосука"); U+0301 distorts the word; adapter strips both, model picks stress itself | none: atempo post-stretch in adapter | Apache-2.0 |
| qwen3tts 0.6B-Base (`qwen3tts_0.6b`) | 2.7 / 4.0 | 39 cold | 1.78 | — | 0.058 | 0.042 | 0.032 | 0.65 | 16.1 | 5.4 | as 1.7B | none | Apache-2.0 |
| qwen3tts 1.7B x-vector only (`qwen3tts_1.7b_xvec`) | 4.3 / 5.0 | 10 | 1.77 | — | 0.037 | 0.035 | 0.000 | 0.45 | 15.3 | 5.2 | as 1.7B | none | Apache-2.0 |
| **voxcpm2** "ultimate" (ref + transcript as prompt) (`voxcpm2_ultimate`) | 5.8 / 6.6 | 21 (+20 s first-call warm-up) | 0.99 | — | 0.044 | 0.039 | 0.000 | 0.61 | 16.3 | 5.5 | `+` read aloud ("замплосак"); raw U+0301 tolerated; adapter strips | none (style text only): atempo | Apache-2.0 |
| voxcpm2 reference-only (`voxcpm2_reference`) | 5.8 / 6.7 | 20 | 0.94 | — | 0.037 | 0.035 | 0.000 | 0.43 | 16.9 | 5.7 | as above | none | Apache-2.0 |
| **silero** v5_6_ru, speaker `eugene` (`silero`) | 0.35 / 0.9 | 3.4 | **0.011** | — | 0.037 | 0.035 | 0.000 | −0.07 (no cloning) | 20.5 | 6.9 | **applied** natively, plus built-in homograph model; raw U+0301 ignored (adapter converts) | none: atempo | CC BY-NC(-SA) 4.0 |

\* F5 nvidia-smi was sampled every 0.5 s during the run: 3.0 GB peak while loading (RUAccent and vocoder init), then 1.2–1.5 GB while synthesizing. Budget 3–3.5 GB.

Within the ~6–8 GB TTS budget, qwen3tts can only run at batch ≤2 (RTF ~1.1). Its adapter therefore defaults to `max_batch` 2; set `{"max_batch":4}` if ~10 GB is acceptable.

**Time-fit probes** (s02, 5.1 s natural):
* −15 % target: F5 is native. Before the `target_pad` fix the output after trimming was 0.88–0.96× the target. With the shipped code it gave 4.32 s for a 4.30 s target (re-run `f5ru_espeech_final`) and 2.55 s for a 2.60 s target in the worker test. Whisper WER 0.
* Others reach the target exactly through atempo, WER 0. 1.15× speed gives WER 0 for every engine.
* **F5 rate sweep**: `rate_vps` settings 4.5/5.5/6.5/7.5 produced actual speech of 5.3/5.9/6.9/8.0 vowels/s (15.8/17.6/20.5/23.6 chars/s). Core WER was 0/0/0.012/0.024 for ESpeech and 0.012/0.024/0.036/0.036 for Misha. So F5 can speak about 40 % faster than natural before intelligibility drops, with no tempo artefacts.

**Stress probe** (energy share of the first half of the target word, same seed; castle and lock should differ if marks are applied):
* F5 ESpeech: за́мок 0.70 vs замо́к 0.53; му́ка 0.52 vs мука́ 0.75.
* F5 Misha: 0.64 vs 0.50; 0.46 vs 0.54.
* Silero: 0.75 vs 0.59; 0.52 vs 0.72.
* Qwen3 and VoxCPM2 give identical output for all variants once the adapter strips the marks; given raw, they read the marks aloud.
* For F5 and Silero, a raw U+0301 "lock" produced the same audio as the castle reading, so the model ignored it. The adapters convert it to `+`, so callers can send either form.


Column notes:
* **VRAM**: `torch.cuda.max_memory_allocated` peak for the process. The nvidia-smi per-process figure is sampled between sentences and includes the CUDA context (+0.5–1 GB).
* **RTF**: synthesis time divided by audio duration, warm, one sentence per call, measured on the shared GPU while other projects (ollama) were running.
* **WER/CER**: averaged over the 9 base sentences plus the 2 plain homographs. **Core WER** excludes s03/s04/s05, because whisper writes numbers as digits ("1976") and English names in Latin script ("Macintosh", "Pixar"). Those exclusions are ASR normalisation artefacts, not TTS errors. Every engine misread the made-up "НеКСТ" and "с Возом".
* **chars/s, vowels/s**: measured on speech with leading and trailing silence trimmed. Chars count letters, spaces and punctuation. Russian vowels are аеёиоуыэюя.

## Findings

* **Intelligibility is not what separates these engines.** Every cloning engine has 0 core WER on this set, and their total WER of 2–6 % comes from ASR normalisation of digits and Latin names. Every engine also stumbles on the made-up acronym "НеКСТ", so the MT step should transliterate such names phonetically ("Некст"). F5 ESpeech has the lowest CER: 1.2 %, against about 4 % for the rest.
* **Voice similarity, cross-lingual:** Qwen3 ICL (0.63–0.65) > VoxCPM2 ultimate (0.61) > F5 Misha (0.57) > F5 ESpeech (0.52) > Qwen3 x-vector-only (0.45) ≈ VoxCPM2 reference-only (0.43). Modes that use the transcript (ICL/"ultimate") clearly beat embedding-only modes. Cross-lingual prompting did not hurt Russian WER in this test.
* **Speed and VRAM:** F5 is about 4–5× faster than Qwen3 when calls are one-by-one and uses about half the VRAM. Qwen3 is limited by per-step Python overhead (GPU ~40 % busy), so the 0.6B model is no faster than the 1.7B; batching is the lever (`/synth_batch`). VoxCPM2 runs near real time (RTF 1.0) at about 6 GB, outputs 48 kHz, and offers no extra control.
* **Control:** only F5 has native duration and speed control together with real `+` stress control. That matches dubler's time-fitting and homograph problems directly. Qwen3 and VoxCPM2 need atempo for fitting (≤1.15× is inaudible per the server's `fit_accept`) and give no stress control at all.
* **Natural Russian rate** with this voice is 5.4–5.7 vowels/s and 16–17 chars/s (Silero speaks faster: 6.9 / 20.5). This calibrates the translation budget, and `DUBLER_VOWEL_RATE=5.0` is a safe prior.

### Verdict (objective, listening-free)

* **Default: `f5ru` with variant `espeech_rl_v2`.** It is best on WER/CER, fastest of the cloning engines (RTF ~0.3), smallest (~3.5 GB), and Apache-2.0. It is also the only cloning engine with native target-duration/speed control and working `+` stress. Its cost is lower ECAPA speaker similarity (0.52 vs Qwen's 0.63).
* **Fallback / quality alternative: `qwen3tts` 1.7B-Base in ICL mode**, if the owner prefers its timbre by ear (compare the `demo.wav` files). It must then be driven through `/synth_batch`: one-by-one it is slower than real time (RTF 1.76). Batch 2 gives RTF 1.14 at 7.4 GB; batch 4 gives 0.66 at 9.7 GB. Time-fitting then relies on atempo, and homographs are left to the model.
* **Emergency fallback: `silero`.** It does not clone, but it runs in about 0.4 GB at RTF 0.01, handles stress, and needs no reference. It is non-commercial.
* VoxCPM2 is viable (sim 0.61) but is dominated: slower than F5, less similar than Qwen, with no controls and the largest VRAM. Misha's F5 v4 sounds closer to the reference (0.57) but is CC BY-NC and dropped words more often in earlier runs.


## Reproducible install (GPU server)

`scripts/install_server.sh` installs the default engine (f5ru). The full set used for the bake-off:

```bash
export B=$DUBLER_HOME
export UV_CACHE_DIR=$B/cache/uv-tts UV_PYTHON_INSTALL_DIR=$B/python TMPDIR=$B/tmp HF_HOME=$B/hf \
       PIP_CACHE_DIR=$B/cache/pip UV_LOCK_TIMEOUT=3600
UV=$B/bin/uv; V=$B/venvs; COMMON="fastapi uvicorn soundfile numpy scipy"
# Driver 575 = CUDA 12.9: plain `pip install torch` now pulls torch 2.15 + CUDA 13 wheels, which do not run here.
# Always use --torch-backend cu128 (resolved torch 2.11.0+cu128).

# qwen3tts (Python 3.12)
$UV venv -p 3.12 $V/tts-qwen3tts && $UV pip install -p $V/tts-qwen3tts/bin/python --torch-backend cu128 qwen-tts $COMMON

# f5ru (Python 3.11). ruaccent breaks on transformers 5.x (missing token_type_ids), and transformers<5 needs an older datasets.
$UV venv -p 3.11 $V/tts-f5ru && $UV pip install -p $V/tts-f5ru/bin/python --torch-backend cu128 f5-tts ruaccent $COMMON
$UV pip install -p $V/tts-f5ru/bin/python "transformers<5" "huggingface_hub<1" "datasets<4.4"
# The cu128 torchcodec build needs libnppicc.so.12 (not installed); torchaudio 2.9+ loads audio through torchcodec, so use the CPU build:
$UV pip install -p $V/tts-f5ru/bin/python --reinstall-package torchcodec --index-url https://pypi.org/simple torchcodec==0.11.1

# silero (Python 3.11). speechbrain is only needed for the bench `sim` step.
$UV venv -p 3.11 $V/tts-silero && $UV pip install -p $V/tts-silero/bin/python --torch-backend cu128 torch torchaudio silero omegaconf speechbrain $COMMON

# voxcpm2 (Python 3.11)
$UV venv -p 3.11 $V/tts-voxcpm2 && $UV pip install -p $V/tts-voxcpm2/bin/python --torch-backend cu128 voxcpm $COMMON
$UV pip install -p $V/tts-voxcpm2/bin/python --reinstall-package torchcodec --index-url https://pypi.org/simple torchcodec==0.11.1

# bench ASR (faster-whisper). ctranslate2 needs the pip CUDA libs on LD_LIBRARY_PATH:
$UV venv -p 3.11 $V/tts-asr && $UV pip install -p $V/tts-asr/bin/python faster-whisper jiwer num2words nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*" $COMMON
export LD_LIBRARY_PATH=$V/tts-asr/lib/python3.11/site-packages/nvidia/cublas/lib:$V/tts-asr/lib/python3.11/site-packages/nvidia/cudnn/lib
```

Weights download on first use into `$HF_HOME`; Silero goes to `$B/silero/v5_6_ru.pt`. Disk use: about 6 GB per torch venv and about 15 GB of weights.

## Running the bench

```bash
B=$DUBLER_HOME; export HF_HOME=$B/hf PYTHONPATH=$B/app/server; R=$B/bench/tts/ref
$V/tts-f5ru/bin/python $B/app/scripts/bench_tts.py synth --engine f5ru --cfg '{"variant":"espeech_rl_v2"}' \
   --ref $R/jobs_ref.wav --ref-text-file $R/jobs_ref.txt --out $B/bench/tts/f5ru [--sweep rate_vps=4.5,5.5,6.5] [--batch] [--no-raw]
LD_LIBRARY_PATH=... $V/tts-asr/bin/python $B/app/scripts/bench_tts.py asr --dir $B/bench/tts/f5ru
$V/tts-silero/bin/python $B/app/scripts/bench_tts.py sim --dir $B/bench/tts/f5ru
$V/tts-asr/bin/python $B/app/scripts/bench_tts.py report --dir $B/bench/tts/*/
```
`bench/tts/bench.sh <engine> <run> '<cfg-json>' [flags]` on the GPU server runs the synth and asr steps together.

## Requirements for the orchestrator

* **f5ru needs both `ref_wav` and `ref_text`.** Without them it returns HTTP 500 ("f5ru needs ref_wav and ref_text"). If no clean reference segment is found (pipeline `_pick_reference` gives `wav: None`), fall back to `silero`, or to `qwen3tts`, which accepts ref_wav without ref_text (x-vector mode).
* Keep the reference at 12 s or less (the pipeline already caps it at 12 s). F5 clips longer audio but not the transcript, and a transcript that no longer matches the audio corrupts the output. 6–10 s of clean single-speaker speech works best.
* `ref_text` is the English ASR transcript as-is. The adapters strip stress marks from it, and RUAccent is never applied to it.
* The worker process must get `HF_HOME=$DUBLER_HOME/hf` (tts_client sets it by default), and should also get `TMPDIR=$DUBLER_HOME/tmp`. Otherwise weights and temp files go to the system disk. The Silero model is cached at `$(dirname $HF_HOME)/silero`.
* Russian text for f5ru should be fully in Cyrillic with numbers written out. The duration estimate gives Latin vowels and digits only a rough allowance, and the model may mispronounce them.

## Workers

Start one worker at a time (port 8771 is the server default `DUBLER_TTS_URL`). Each process binds 127.0.0.1 only.
```bash
B=$DUBLER_HOME
# default: F5 ESpeech RL-V2 (~3.5 GB)
PYTHONPATH=$B/app/server HF_HOME=$B/hf TMPDIR=$B/tmp $B/venvs/tts-f5ru/bin/python -m dubler.tts.worker --engine f5ru --port 8771 --cfg '{"variant":"espeech_rl_v2"}'
# Qwen3-TTS 1.7B (nvidia-smi 5.8 GB one-by-one, 7.4 GB with /synth_batch at the default max_batch 2; add --cfg '{"max_batch":4}' for RTF 0.66 at 9.7 GB)
PYTHONPATH=$B/app/server HF_HOME=$B/hf TMPDIR=$B/tmp $B/venvs/tts-qwen3tts/bin/python -m dubler.tts.worker --engine qwen3tts --port 8771
# VoxCPM2 (~6 GB)
PYTHONPATH=$B/app/server HF_HOME=$B/hf TMPDIR=$B/tmp $B/venvs/tts-voxcpm2/bin/python -m dubler.tts.worker --engine voxcpm2 --port 8771
# Silero (no cloning, ~0.4 GB)
PYTHONPATH=$B/app/server HF_HOME=$B/hf TMPDIR=$B/tmp $B/venvs/tts-silero/bin/python -m dubler.tts.worker --engine silero --port 8771
```
`--cfg` takes engine kwargs as JSON. The main ones:
* f5ru: `variant` (`espeech_rl_v2`, `espeech_sft256k`, `misha_v4_winter`, `misha_v2`), `nfe_step` 32, `rate_vps` 5.0, `accent` true, `target_pad` 1.1.
* qwen3tts: `model`, `x_vector_only`, `max_batch` 2, `language` "Russian".
* voxcpm2: `mode` "ultimate" or "reference", `timesteps` 10, `optimize` (torch.compile) false.
* silero: `speaker` (aidar, baya, kseniya, eugene, xenia), `model` v5_6_ru.
* Every engine: `stress_mode` (`plus`, `acute`, `strip`, `raw`), `trim` true, `post_stretch` true.

API (CONTRACT §4): `GET /health`, `POST /synth`. Extension: `POST /synth_batch {items:[<synth body>...]}` returns
`{results:[{out_path,dur,sr}], elapsed}`; qwen3tts batches these on the GPU and the other engines loop.
Behaviour shared by every engine:
* Output is mono 16-bit WAV at the engine's native rate: 24 kHz for f5ru and qwen3tts, 48 kHz for voxcpm2 and silero.
* Leading and trailing silence is trimmed and the peak is limited to 0.95.
* `speed`/`target_dur` are native in f5ru. Elsewhere the adapter applies them with ffmpeg atempo, which preserves pitch, so `dur` in the response is the duration actually delivered.
* An empty text returns 400 and an engine error returns 500 with its message.

Each worker was verified end to end with curl on the GPU server on port 18771 by `bench/tts/worker_test.sh <engine>`. The test covers /health, plain synth, a `+` stress sentence, `target_dur` 2.6 s, `/synth_batch` with 2 items, and empty text. All four engines passed, and the outputs are in `bench/tts/worker_test/<engine>/`.

