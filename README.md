<div align="center">

<img src="assets/icon.png" width="96" alt="Resonance Lab icon" />

# Resonance Lab

**Private voice pitch analysis for XFCE — nothing is ever played aloud.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3-3776AB.svg)
![Platform](https://img.shields.io/badge/platform-Linux%20%C2%B7%20XFCE-2f6fe8.svg)

</div>

Resonance Lab is a local, on-device alternative to the Voice Tools app for **monitoring the pitch of a voice**.
Pick a voice or video file and it measures the pitch, graphs it against masculine / androgynous / feminine
ranges, converts the file to MP3 automatically (e.g. **MP4 → MP3**), and saves a **`.png` report** in dark
mode — or light, your choice.

Built for anyone who feels self-conscious about their voice, especially transgender and non-binary people:
you get your own pitch results **without the recording ever being played back out loud**. There is no
playback code in the app at all, nothing leaves your machine, and the temporary output files are
**deleted automatically when you close the app**.

<img src="preview.png" alt="Resonance Lab report: pitch over time across three pitch zones, pitch distribution histogram and voice range stats" width="100%" />

<p align="center"><sub>Example report — an 8-second recording.</sub></p>

## Features

- **Silent analysis** — never plays, previews or outputs audio; no playback code exists anywhere in the app
- **Any input, automatic MP3** — MP4, MOV, MKV, WEBM, MP3, WAV, M4A, OGG, FLAC… decoded with `ffmpeg`;
  video/audio sources are converted to 192 kbps MP3 on their own, no extra steps
- **Dark & light reports** — a 1600×1000 PNG you can keep: pitch-over-time graph, pitch distribution
  histogram, range breakdown and headline stats
- **Two front-ends**
  - **Desktop app** (GTK 3): drop a file, get the report — one click to save a permanent copy
  - **Web interface** (browser on `127.0.0.1` by default): pick a file or **speak into the microphone** →
    **Process** → **Results Finished** → **View results**
- **LAN access (optional, off by default — and off every time the app starts)** — flip **LAN: OFF** to
  **LAN: ON** in the desktop app and an in-app popup shows the addresses your phone or another device can
  open: your LAN IP (`192.168.x.x`),
  Tailscale (`100.x.x.x`), or any other interface. Close the popup with its **✕** button (LAN stays on);
  **Addresses…** brings it back. The same port also speaks HTTPS with a self-signed certificate
  so the browser on the other device allows **microphone recording** (browsers only grant the mic on
  `localhost` or HTTPS)
- **Privacy by default**
  - 100% on-device; the web UI is served on localhost only unless you switch **LAN: ON**, and it uses
    no external assets. While LAN is on, anyone on that network with the address can use the page —
    switch it off (or close the app) to stop the server and wipe its outputs
  - **Temporary outputs are wiped when the app closes**: closing the desktop window (or closing the
    browser tab / stopping the web server) deletes the auto-saved PNG and MP3 from the output folder
  - Only copies you explicitly keep — *Save PNG as…* or the browser's *Download* / *Open PNG* — persist
- **Self-contained** — Python 3 + `numpy` + `pycairo` + GTK 3 + `ffmpeg`; no pip installs

## Install (XFCE)

```bash
git clone https://github.com/katiesoc/resonance-lab.git
cd resonance-lab
./install.sh
```

The installer is per-user (no root) and adds Resonance Lab to the **Applications menu → Sound & Video**
as **Resonance Lab** and **Resonance Lab (Web)**. It also puts the launchers `resonance-lab` and
`resonance-lab-web` in `~/.local/bin`, plus the icon in the hicolor theme.

Remove everything again with `./install.sh --uninstall`.

**Requirements:** Python 3 with `numpy`, `pycairo` and GTK 3 (`python3-gi`), and `ffmpeg`/`ffprobe`.
On Debian/Ubuntu/XFCE:

```bash
sudo apt install python3-numpy python3-gi python3-gi-cairo ffmpeg
```

You can also run it straight from the checkout without installing: `./run.sh` (desktop) or `./run-web.sh` (web).

## Usage

### Desktop app

1. Click **Choose a voice file…** or drag & drop a file onto the window.
2. Resonance Lab decodes it, tracks the pitch, converts it to MP3 if it isn't MP3 already and renders
   `<name>_pitch.png` into the output folder (`~/.local/share/resonance-lab/output/` when installed).
3. **Save PNG as…** keeps a permanent copy anywhere; **Output…** changes the temporary output folder;
   **Dark / Light** switches themes (remembered, and the report is re-rendered to match).
4. **LAN: OFF / LAN: ON** starts (or stops) the built-in web server on all interfaces. Switching it on
   opens an in-app popup (not a separate window) listing the exact addresses to open on another device —
   e.g. `https://192.168.0.8:8765/` for your LAN and `https://100.x.x.x:8765/` for Tailscale — each with
   a **Copy** button (its background flashes green "Copied"). Close the popup with its **✕** button (or
   Esc); LAN stays on and **Addresses…** in the header reopens it. LAN is never remembered: it starts
   **LAN: OFF** every time the app opens. On the other device, accept the browser's one-time self-signed
   certificate warning; the `https://` page can then use that device's microphone. Closing the app (or
   switching LAN: OFF) stops the server and deletes its temporary outputs.
5. Closing the window deletes the temporary PNG/MP3 it generated.

```bash
resonance-lab                              # open the desktop app
resonance-lab --open ~/Videos/clip.mp4     # open and analyse a file straight away
resonance-lab --theme light                # light theme for this session
```

### Web interface

`resonance-lab-web` (or **Resonance Lab (Web)** in the menu) starts a small server on
`http://127.0.0.1:8765` and opens it in your browser:

1. Drop a voice/video file on the page, click **browse files**, or press **Speak into the microphone** —
   the browser asks for microphone permission, records (with a timer), and **Stop & use recording** turns
   the clip into the selected file. Recording needs a secure context: `http://127.0.0.1` on this computer,
   or the `https://` address shown by **LAN: ON** on a phone/other device.
2. Press **Process** — live stages: *Uploading… → Reading file… → Analysing pitch… → Converting to MP3… → Rendering graph…*
3. **Results Finished** appears; click **View results →** for the PNG report with **Open PNG**,
   **Download PNG**, **Download MP3**, **Analyze another file** and a **Show raw track** switch that
   overlays the uncleaned frames in faint grey. Short clips and mostly-unvoiced clips show a small
   warning note under the stats and on the PNG.
4. **Close the tab** and the local server shuts itself down and wipes the temporary outputs. A reload
   keeps it alive; Ctrl+C in the terminal does the same cleanup.

```bash
python3 resonance_lab.py web [--port 8765] [--no-browser] [--out DIR] [--theme dark|light] [--remote|--local]
```

LAN access is off by default: without flags the server listens on `127.0.0.1` only. `--remote` serves
on all interfaces and prints the LAN/Tailscale addresses for this run; `--local` makes the default
explicit. With LAN access on the server stays up until Ctrl+C — closing one browser tab does not stop it.

### Command line

```bash
python3 resonance_lab.py analyze clip.mp4 [--theme dark|light] [--out DIR] [--no-mp3] [--no-png] [--json]
```

Explicit CLI runs keep their outputs (they are your deliberate export). `--json` prints
machine-readable results; exit code 2 means the file could not be analysed.

## What the report shows

| Panel | Meaning |
|---|---|
| **Median pitch** | The middle pitch of all voiced frames — the main number to track. |
| **Voice range** | Which pitch zone the median lands in. |
| **Typical spread** | 10th–90th percentile of voiced pitch. |
| **Voiced time** | How much of the recording actually contained voiced speech. |
| **Pitch over time** | Cleaned pitch contour at 10 ms resolution, coloured by pitch zone, with the median as a dashed line; gaps mark dropped frames (the web page's **Show raw track** switch adds the uncleaned track in faint grey). |
| **Pitch distribution** | Histogram of voiced frames in 10 Hz bins. |
| **Where your voice sits** | Percentage of voiced time spent in each pitch zone. |

### Pitch zones (Hz)

| Zone | Range | Colour |
|---|---|---|
| Masculine | 80 – 160 Hz | blue |
| Androgynous | 160 – 180 Hz | violet |
| Feminine | 180 – 310 Hz | pink |

The ranges follow the colour coding commonly attributed to the Voice Tools app and are easy to change in
`rl_core/pitch.py` (`ZONES` and `ZONE_EDGES`).

> Pitch is only one part of how a voice is perceived — resonance, intonation and articulation matter
> too. Resonance Lab is a self-monitoring tool, not a medical diagnosis or a substitute for a voice
> therapist.

## How it works

### How the cleanup works

Raw pitch tracking can briefly lock onto half or double the real pitch, which is why the graph used to
show short vertical plunges. To clean the track, Resonance Lab searches only 75–400 Hz, drops frames
whose YIN aperiodicity is above 0.20 (less than 80% voicing confidence), and drops any voiced frame that
is more than 35% away from the median of its voiced neighbours within ±10 frames (100 ms each side) or
within 8% of half or double that median; this octave check runs for up to 4 passes, voiced islands
shorter than 3 frames are discarded, and a 5-frame median filter then smooths the remaining voiced
frames. After that, any voiced segment shorter than 60 ms is dropped, and any segment shorter than
300 ms whose median is more than 35% away from the median of the whole cleaned track is dropped too;
dropped frames stay as gaps and are never joined by a line, and the median, mean, min, max, 10th–90th
percentile spread, histogram, range percentages and voiced time are all computed from the frames that
remain. The zone ranges themselves are unchanged: masculine 80–160 Hz, androgynous 160–180 Hz and
feminine 180–310 Hz. The report shows a single block of warning text under the stat cards when voiced
time is under 5 seconds or under 30% of the clip, and the web page's **Show raw track** switch overlays
the uncleaned frames in faint grey while the exported PNG uses the cleaned track, with every threshold
kept as a named constant at the top of `rl_core/pitch.py`.

- **Pitch tracking** — YIN (de Cheveigné & Kawahara, 2002) in pure numpy: 16 kHz mono, 40 ms integration
  window, 10 ms hop, 75–400 Hz search, CMNDF threshold 0.15, noise/silence gating, confidence and
  octave-error rejection, a 5-frame median filter and short-segment cleanup. Steady tones from
  80–390 Hz are tracked to within ~0.3 Hz.
- **Decoding & conversion** — `ffmpeg` pipes raw mono samples for analysis (no temp files) and converts
  non-MP3 inputs to 192 kbps MP3 with the video track stripped.
- **Rendering** — the report is drawn with cairo on a 1600×1000 canvas and written as PNG; the on-screen
  previews (desktop and web) are that same image.
- **Privacy** — `SessionFiles` tracks every output the app generates; the desktop app purges it when the
  window is destroyed, and the web server purges it on shutdown (triggered by closing the tab via a
  beacon, or by Ctrl+C / SIGTERM). User-supplied source files are never tracked.

## Project layout

```
resonance-lab/
├── resonance_lab.py          entry point: desktop GUI by default; `web` and `analyze` subcommands
├── install.sh                XFCE / per-user installer (and --uninstall)
├── run.sh · run-web.sh       launchers for running straight from the checkout
├── preview.png               example report
├── assets/icon.png           app icon
├── rl_core/
│   ├── pitch.py              YIN tracker, cleaning, statistics, pitch zones
│   ├── media.py              ffprobe/ffmpeg helpers, MP4 → MP3 conversion
│   ├── pipeline.py           decode → analyse → MP3 → PNG, and SessionFiles (wipe-on-close)
│   ├── render.py             cairo report renderer, dark/light themes
│   ├── settings.py           theme + output folder + LAN access (~/.config/resonance-lab/settings.json)
│   ├── network.py            LAN / Tailscale address discovery, Host checks, self-signed cert
│   ├── gui.py                GTK 3 desktop interface (incl. LAN: OFF/ON toggle + address popup)
│   ├── web.py                HTTP/HTTPS server + JSON/upload API (127.0.0.1 or LAN)
│   └── webui/                index.html · style.css · app.js (no external assets)
└── tests/test_resonance_lab.py
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests synthesise their own voice-like signals (no real recordings needed) and cover pitch accuracy
across the range, silence/noise handling, MP4 → MP3 conversion, PNG rendering in both themes, the CLI,
the web API (upload → job → PNG/MP3 download, guards, theme re-rendering, error reporting), and the
privacy wipe (tracked outputs purged on close, close-the-tab shutdown).

## License

[MIT](LICENSE) © 2026 katiesoc
