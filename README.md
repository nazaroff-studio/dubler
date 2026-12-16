<p align="center"><img src="docs/media/youtube-en.png" alt="Dubler on YouTube: the RU button in the player and the dub status chip over an English interview" width="100%"></p>

# Dubler

**Russian voice-over for English videos, made on your own hardware.**

Dubler translates the speech of an English YouTube video into Russian and voices it in the speaker's own voice, in sync with the picture: the original is turned down under the dub, like a TV voice-over. It runs speech recognition, translation and voice cloning on models you host: on your own GPU server, which keeps your Mac cool and silent, or directly on an Apple Silicon Mac, which needs no server but makes the Mac warm and loud while it dubs. Nothing goes to a cloud service, and there are no API keys.

**[Download Dubler.dmg](https://github.com/nazaroff-studio/dubler/releases/latest/download/Dubler.dmg)** · macOS 14.4 or later · Chrome extension included · free, MIT · [Читать по-русски](README.ru.md)

## What it does

| | |
|---|---|
| **YouTube in Chrome** | A **RU** button appears in the YouTube player. Press it, and the dub starts after 15–25 seconds while the rest is made ahead of playback. Phrases start at their place on the video timeline; pause, seek and speed changes are followed; ads pause the dub. Watching the same video again is instant: the dub is cached. Yahoo Finance videos work too. |
| **Live dubbing of any Mac app** | The menu-bar app captures the sound of one app (a browser tab with a live stream, Zoom, a podcast player) through a macOS audio tap, and plays the Russian dub 5–10 seconds behind the speech, with optional subtitles. |
| **The speaker's voice** | Each phrase is voiced with a clone of the voice that said it, taken from the same video, so two speakers keep two voices. Grammatical gender in Russian follows the speaker's voice. |
| **Fits the timing** | Russian is longer than English. The translation is written to a length budget for each phrase, a phrase that still comes out too long is shortened by the model, and only the rest is sped up (pitch kept), at most 1.6× and usually not at all. |

<p align="center"><img src="docs/media/tray-en.png" alt="Dubler menu-bar app: choose where the models run (GPU server or This Mac), the app to dub live, volumes and subtitles" width="46%"> &nbsp; <img src="docs/media/popup-en.png" alt="Dubler Chrome extension popup: helper address, volumes, wait or skip when the dub is not ready" width="38%"></p>

## Where the models run

Dubler needs three models working together: Whisper large-v3-turbo for speech recognition, Gemma 4 12B in Ollama for translation, and F5-TTS (ESpeech RL-V2, Russian) for the voice. About 12 GB of GPU memory in all. You choose where they run in the Dubler menu; everything else stays the same.

| | **GPU server** (recommended) | **This Mac** |
|---|---|---|
| Where the models run | a Linux machine with an NVIDIA GPU (16 GB+), at home, in a rack or rented | the Mac itself: voice on the Apple GPU (Metal), translation in Ollama (Metal), recognition on the CPU |
| The Mac while dubbing | cool and silent: it only fetches audio and plays the dub | busy for the whole video, warm, fans audible; about 13 GB of memory in use |
| Speed | 14-minute interview ready in 7.5 min, first phrase after 25 s (A100) | 15-minute talk ready in 18 min, first phrase after about a minute (M5 Max): start watching ~4 min after pressing RU, or the player pauses now and then to wait |
| Needs | SSH access by key | Apple Silicon, 32 GB of memory or more, ~20 GB of disk |
| Works offline | no | yes, once the models are downloaded |

### GPU server: SSH tunnel, nothing exposed

```mermaid
flowchart LR
  subgraph MAC["Mac"]
    EXT["Chrome extension<br/>RU button, WebAudio player"] -->|HTTP 127.0.0.1:8790| H["Dubler helper<br/>yt-dlp + ffmpeg"]
    TRAY["Menu-bar app<br/>live audio tap"] -->|WebSocket 127.0.0.1:18765| T(("SSH tunnel<br/>local end :18765"))
    H -->|/api/* proxy| T
  end
  T ==>|"ssh -N -L 18765:127.0.0.1:8765<br/>key only"| S
  subgraph SRV["GPU server"]
    S["Dubler API 127.0.0.1:8765"] --> ASR["Whisper<br/>large-v3-turbo"] --> MT["Gemma 4 12B<br/>Ollama"] --> TTS["F5-TTS<br/>voice clone"]
  end
```

- **The Mac downloads, the server computes.** YouTube refuses datacenter IP addresses (HTTP 403, "Sign in to confirm you're not a bot"), so the helper on your Mac fetches the audio with yt-dlp from your home connection, compresses it to Opus at 48 kbit/s (about 5 MB for 15 minutes) and sends it to the server. The server never talks to YouTube.
- **No open ports.** The server listens on 127.0.0.1 only and refuses to bind anything else. The Mac reaches it through an SSH tunnel that the helper keeps alive and restarts on a dropped connection (`ssh -N -L 18765:127.0.0.1:8765`, `BatchMode=yes`, `ExitOnForwardFailure=yes`, keep-alive every 20 s). Nothing about Dubler is visible from the internet.
- **Keys, not passwords.** The tunnel uses your SSH key and your `~/.ssh/config`; Dubler never asks for, stores or sends a password. The only setting is the host name, best given as an alias from `~/.ssh/config`.
- **Quiet by design.** All the heavy work, about 12 GB of GPU memory, happens away from you. The Mac does a few seconds of audio compression per video and plays sound. The server can sit in another room, a rack or a data centre.

### This Mac: no server, but heat and noise

Choose **This Mac** in the menu and press **Install the models**. A Terminal window downloads Python environments, the translation model and the voice model, about 20 GB in all. From then on the helper starts the server on the Mac itself at 127.0.0.1:18765 when needed, and the menu-bar app stops it when you quit, to give the memory back.

Expect the Mac to work hard while a video is being dubbed. On an M5 Max with 48 GB the voice model on the GPU takes 6–8 seconds per phrase, which makes the dub a little slower than real time (a 15-minute talk takes 18 minutes), and macOS raised its thermal state from nominal to “fair” 1.5 minutes in and kept it there until the end. On a MacBook the fans are audible and the case gets warm; a Mac mini or Mac Studio copes more quietly. When nothing is being dubbed the server idles and the translation model unloads itself 30 minutes after the last phrase.

## Install

**On the Mac**

1. Download [Dubler.dmg](https://github.com/nazaroff-studio/dubler/releases/latest/download/Dubler.dmg), open it and drag Dubler to Applications. Dubler lives in the menu bar.
2. The app is not notarized by Apple yet, so the first launch is blocked. Open **System Settings → Privacy & Security** and click **Open Anyway** (or run `xattr -dr com.apple.quarantine /Applications/Dubler.app`).
3. Copy the **Chrome extension** folder from the disk image to a permanent place, then in Chrome open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and choose that folder.
4. Install [Homebrew](https://brew.sh) tools the helper uses: `brew install ffmpeg deno uv` (Deno solves YouTube's player challenges; Node.js works too). For **This Mac** also install and start [Ollama](https://ollama.com/download) (`brew install --cask ollama`), which runs the translation model.
5. In the Dubler menu choose **GPU server** and enter the SSH host, or choose **This Mac** and press **Install the models**.

The helper keeps its own copy of yt-dlp in `~/.dubler/helper-venv` and updates it once a week, because YouTube changes often.

<a id="gpu-server"></a>
**On the GPU server** (Linux, NVIDIA driver with CUDA 12.x, 16 GB+ of GPU memory, ~25 GB of disk)

```bash
# on the server: Ollama (https://ollama.com), ffmpeg, tmux and uv
curl -fsSL https://ollama.com/install.sh | sh
sudo apt install -y ffmpeg tmux && curl -LsSf https://astral.sh/uv/install.sh | sh
```

```bash
# on the Mac, from a clone of this repository
git clone https://github.com/nazaroff-studio/dubler.git && cd dubler
mkdir -p ~/.config/dubler && cp config/dubler.env.example ~/.config/dubler/dubler.env && chmod 600 ~/.config/dubler/dubler.env
#   set DUBLER_SSH_HOST to your server (a Host alias from ~/.ssh/config is best)
scripts/deploy.sh install    # copies server/ and scripts/ to ~/dubler on the server, installs the venvs, pulls the model
scripts/deploy.sh            # starts the API in tmux on 127.0.0.1:8765
scripts/deploy.sh status
```

Check from the Mac: `curl -s 127.0.0.1:18765/api/health` once the menu shows **Tunnel: ok · Server: ok**.

Settings live in one file on the Mac, `~/.config/dubler/dubler.env`, outside the repository; see [config/dubler.env.example](config/dubler.env.example) for the main options. `scripts/deploy.sh` passes the server-side ones (port, Ollama address and model) to the server on every call. If Ollama runs in Docker on the server, set `DUBLER_LLM_URL` and `DUBLER_LLM_CONTAINER`: a watchdog then restarts the container when it loses the GPU.

## No secrets in this repository

- No passwords, tokens or API keys anywhere: there is nothing to sign in to. The SSH tunnel authenticates with your own key, and `BatchMode=yes` makes ssh fail rather than ask for a password.
- Your server address and other settings sit in `~/.config/dubler/dubler.env` (mode 600), never in the code; `.gitignore` refuses `.env` files and private keys.
- The helper listens on `127.0.0.1` only and refuses web pages (any `Origin` other than a Chrome extension gets 403), and never forwards cookies, `Origin` or `Referer` to the server. YouTube is accessed without your cookies or account.
- Audio and dubs stay on your machines: `~/Library/Caches/Dubler` on the Mac, `~/dubler/jobs_v1` on the server.

## How it works

1. **Audio.** The helper downloads the audio track with yt-dlp and compresses it to Opus, 48 kbit/s mono.
2. **Recognition.** faster-whisper large-v3-turbo with word timestamps and voice activity detection; words stream out as they are recognised, so translation starts before recognition ends.
3. **Phrases.** Words are grouped into sentences (English and Russian word order differ too much to translate fragments), long ones split at a comma or pause, short ones joined. Each phrase gets a time slot: its own length plus up to 1.5 s of the following pause.
4. **Translation.** Gemma 4 12B translates 8 phrases at a time with the previous ones as context, a glossary and a character limit per phrase taken from its slot and the measured speech rate of the voice. It writes text ready to be read aloud: numbers as words in the right case, names in Cyrillic.
5. **Voice.** F5-TTS clones the speaker from 6–12 seconds of the same video and voices the phrase with a target duration; RUAccent places the stress.
6. **Fitting.** The real duration is measured. Over 1.15× the slot, the model shortens the line (twice at most); what remains is sped up with pitch kept, up to 1.6×. The speech rate is re-estimated as the video goes and tightens the next budgets.
7. **Playback.** Clips are Opus files with a manifest; the extension schedules them on the video's timeline with WebAudio and turns the original down while a phrase plays.

The interfaces are documented in [docs/CONTRACT.md](docs/CONTRACT.md) (API) and [docs/CLIENT.md](docs/CLIENT.md) (helper and extension); the choice of voice model in [docs/TTS_BAKEOFF.md](docs/TTS_BAKEOFF.md).

## Measured

| Case | Result |
|---|---|
| 14-minute interview, GPU server (A100, shared) | ready in 452 s (0.54 of real time); first dub after 24.6 s; 149 of 149 phrases; speed-up median 1.00×, p90 1.11×, max 1.21×; no phrase overlaps the next; start offset 0.00 s at minute 1 and at minute 14 |
| 15-minute talk, all on a Mac (M5 Max, 48 GB) | ready in 1093 s (1.2× real time); first dub after about 55 s; 139 of 139 phrases; speed-up median 1.00×, p90 1.06×, max 1.19×; to watch without pauses, start about 4 minutes after pressing RU |
| 4-minute video, full chain Mac → tunnel → server | first dub after 13.5 s, all done in 87 s |
| Live, 180 s interview with two speakers | dub starts 4.0 s after the end of a phrase (median; p90 4.8 s) |
| GPU memory on the server | about 12.6 GB (Gemma ~8, Whisper ~2, F5 1.5–3) |

## Limitations

- Live dubbing is 5–10 seconds behind the speech (whole phrases are translated), so it is not in sync with the picture.
- A new video starts after 15–25 seconds; the second viewing is instant.
- Music is not separated from speech, and two people talking at once share one voice.
- Playback speed other than 1× shifts the pitch of the dub.
- English to Russian only.

## FAQ

**Is Dubler free? Does it need an API key or a subscription?**
Free and open source (MIT). It uses only open models that run on your own hardware, so there is no key, account or per-minute fee.

**Can I run it without a GPU server?**
Yes. Choose **This Mac** in the menu: on an Apple Silicon Mac with 32 GB of memory everything runs locally. The Mac will be busy and audible while it dubs; a GPU server keeps it quiet.

**Is my server exposed to the internet?**
No. The Dubler server binds 127.0.0.1 only; the Mac reaches it through your SSH connection. You open no ports and add no firewall rules.

**Why does the Mac download the video and not the server?**
YouTube blocks most datacenter IP addresses. Your home connection is not blocked, and the audio of a 15-minute video is only about 5 MB after compression.

**Which GPU is enough?**
16 GB of GPU memory runs all three models (they take about 12.6 GB). We use an NVIDIA A100; an RTX 4090 or any 16 GB+ card with CUDA 12 works the same way.

**Does it clone voices? Is it the same voice as in the video?**
Yes, each phrase is voiced with a clone of the voice that said it, taken from the same video. The similarity is good but not perfect; F5-TTS was picked for intelligibility and speed (see the bake-off).

**Can it dub into other languages?**
Not yet: prompts, number spelling and the voice model are Russian-specific.

**Is the interface in English?**
The menu-bar app and the Chrome extension speak English and Russian, following the language of macOS and of Chrome.

## Licence

MIT. Made by [NAZAROFF.STUDIO](https://nazaroff.studio). The models keep their own licences: Whisper (MIT), Gemma (Gemma Terms of Use), ESpeech F5-TTS (Apache 2.0), RUAccent (see its repository).
