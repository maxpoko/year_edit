# Editorial Recap Studio

A 9:16 (1080×1920) beat-synced photo & short-video collage generator with an Apple-style Liquid Glass UI. Drop in a `.zip` archive from iCloud Photos (or any folder of photos), pick a song and drop timestamp, and render an editorial year-in-review video ready for Reels, TikTok, or Stories.

It comes in two flavours that share the same editorial engine:

| | **Web App** (`index.html`) | **Desktop App** (`recap_studio.py`) |
| :--- | :--- | :--- |
| Install | Nothing — open the GitHub Pages link | Python 3.10+, FFmpeg, `pip install -r requirements.txt` |
| Photos | `.jpg`, `.png`, `.webp`, `.gif`, `.avif` (`.heic` only where the browser supports it, e.g. Safari) | All of those **plus `.heic` / `.heif`** via `pillow-heif` |
| Video clips | Ignored | `.mp4`, `.mov`, `.m4v`, `.avi`, `.webm` — plays a live ~0.8s burst inside the cards |
| Output | `.mp4` (H.264) on Chrome/Edge/Safari, `.webm` on Firefox — recorded in real time | Native H.264 `.mp4` via FFmpeg, faster than real time |
| Best for | Quick edits, up to ~250 photos | Heavy archives (200+ items), HEIC libraries, clips |

---

## Features

- **Direct `.zip` Archive Support:** Reads photos (and, on desktop, short clips) straight from a `.zip` file — automatically ignoring `__MACOSX` and hidden dotfiles.
- **Live Moving Video Clips (desktop):** Extracts a random ~0.8s burst from each clip (respecting the phone's rotation metadata) and plays it in motion inside the 3×3 grid cards and scrapbook overlays.
- **Fair Shuffle Deck:** Deals every item once before reshuffling so large archives (170–250+ items) all get screen time. The **Shuffle Seed** makes the order reproducible.
- **Beat-Synced Pacing:** Syncs grid pop-ins, photo swaps, color flashes, and collage collapses to your song's BPM, with a **Song Start Time** (`MM:SS` or seconds) to hit the exact drop.
- **Custom Editorial Typography:** Edit the intro flash words, center title, green/orange interstitial flashes, outro message, signature, and card micro-headers. Load your own monospace `.ttf`/`.otf`.
- **1080×1920 Export:** 30 fps or 60 fps.

---

## Web App (GitHub Pages)

**Zero install, zero backend.** Everything runs locally in your browser — your photos and music are never uploaded anywhere.

👉 **Live:** https://maxpoko.github.io/year_edit/ (once Pages is enabled — see [Deploying to GitHub Pages](#deploying-to-github-pages))

You can also just double-click `index.html` to open it from disk.

### Using it

1. **Add photos:** drag a `.zip` onto the page (or click the drop zone to pick a ZIP or select individual images). You can add several batches; **Clear** resets the library.
2. **Add music (optional):** click **Browse** next to *Audio Track* and set the **Song Start Time** (e.g. `0:42` or `42.5`).
3. **Tune pacing & text:** BPM, Shuffle Seed, Cycles, FPS, and all typography fields match the desktop app. The preview updates live — press **▶** (or Space) to play it with the song, or scrub the timeline.
4. Click **Export 9:16 Video**. The video is recorded **in real time** (an 18-second recap takes about 18 seconds), then downloads as `year_recap.mp4` or `year_recap.webm`. **Keep the tab visible while it records** — browsers pause drawing in background tabs.

### Browser trade-offs

- **Memory:** each photo is downscaled to ≤1080px on import and only a small working set is kept decoded, so 170–250 photo archives work fine on a desktop browser. However, JSZip has to read the **whole `.zip` into memory**, so very large archives (multiple GB, e.g. ones full of videos) can exhaust a tab — select the photos directly instead, or use the desktop app.
- **Formats:** most browsers can't decode `.HEIC` (Safari can). In iCloud, download with **Most Compatible** to get JPEGs, or use the desktop app. Video clips in the ZIP are skipped.
- **Output codec:** depends on the browser's `MediaRecorder` — Chrome/Edge (recent versions) and Safari produce H.264 `.mp4`; Firefox produces `.webm` (VP8/VP9). The header badge shows which format you'll get. If an app won't accept `.webm`, convert it with `ffmpeg -i year_recap.webm -c:v libx264 -c:a aac year_recap.mp4` or use the desktop app.
- **Requires:** a recent Chrome, Edge, Firefox, or Safari 14.1+. ZIP support loads JSZip from the jsDelivr CDN, so the first load needs internet.

---

## Desktop App (`recap_studio.py`)

The local Python + FFmpeg + OpenCV version for heavy archives: 200+ items, `.HEIC` photos, `.mov`/`.mp4` clips, and native H.264 `.mp4` output rendered faster than real time.

### Prerequisites

1. **Python 3.10+**
2. **FFmpeg** installed and available on your system `PATH`:
   - **Windows:**
     ```bash
     winget install Gyan.FFmpeg
     ```
     *(Restart your terminal after installing so `ffmpeg` is detected.)*
   - **macOS:**
     ```bash
     brew install ffmpeg
     ```
   - **Linux (Debian/Ubuntu):**
     ```bash
     sudo apt install ffmpeg python3-tk
     ```
     *(`python3-tk` provides the native file pickers.)*

Check it's working with `ffmpeg -version`.

### Installation

```bash
git clone https://github.com/maxpoko/year_edit.git
cd year_edit

# optional but recommended: a virtual environment
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux:  source .venv/bin/activate

pip install -r requirements.txt
```

| Package | Purpose |
| :--- | :--- |
| `pillow` | Image cropping, resizing, and editorial typography rendering |
| `pillow-heif` | Native `.HEIC` / `.HEIF` support for iPhone photos |
| `opencv-python` | Decoding short `.MP4` / `.MOV` video clips |
| `pywebview` | Native desktop window hosting the Liquid Glass UI (if it's missing, the app opens in your default browser instead) |

### Usage

```bash
python recap_studio.py
```

The UI is served on a random `127.0.0.1` port (never exposed to your network) and shown in a native window.

1. **Media & Audio**
   - Click **Browse** next to **Photos & Videos Archive (.zip)** and select your `.zip` file.
   - Toggle **Include short video clips** on or off depending on whether you want `.mp4`/`.mov` files mixed in.
   - Optionally select an **Audio Track** (`.mp3`, `.wav`, `.m4a`, `.aac`) and set the **Song Start Time** (e.g., `0:42` or `42.5`).
   - Choose where to save your output `.mp4` (defaults to `Downloads/year_recap.mp4`).
   - Optionally load a custom `.ttf`/`.otf` monospace font (like *JetBrains Mono* or *Space Mono*).

2. **Beat Sync & Pacing**
   - **Song BPM:** Match this to your track's tempo so every cut lands on the beat.
   - **Cycles:** Controls the total length and how many media slots appear:
     - `1 cycle` — ~12s (best for 30–80 items)
     - `2 cycles` — ~18s (best for 100–180 items)
     - `3 cycles` — ~25s (best for 180–250+ items)
   - **Shuffle Seed:** Change this number to generate a different random order.
   - **FPS:** Choose `30` (faster render) or `60` (smoother motion).

3. **Typography & Overlays**
   - Customize the intro words, center grid title, green/orange flash words, card headers, year tag, and outro signature.

4. Click **Render 9:16 Video** and wait for the progress bar to complete. **Cancel** stops FFmpeg and removes the partial file.

Corrupt, truncated, or unsupported files inside the ZIP are skipped rather than aborting the render.

---

## Video Structure

Each render follows a beat-synced editorial sequence:

1. **Intro Flash (3 beats):** Large centered words flashing on white.
2. **Main Cycles (15 beats per cycle):**
   - **3×3 Editorial Grid:** Cards pop in around the multi-colored center title with micro-headers and month stamps.
   - **Green Interstitial:** Full-screen color flash on the beat.
   - **Layered Scrapbook:** Larger photos and clips overlap the background grid.
   - **Orange Interstitial:** Full-screen color flash punctuation.
3. **Rapid Collapse (4 beats):** Grid cards clear away on quarter-beats.
4. **Outro Typography (4.5 beats):** Center title followed by your closing message and signature.

---

## Deploying to GitHub Pages

`index.html` is fully self-contained, so no build step is needed:

1. Push this repo to GitHub.
2. Go to **Settings → Pages**.
3. Under **Build and deployment**, set **Source** to *Deploy from a branch*, then choose **Branch: `main`** and folder **`/ (root)`** and click **Save**.
4. After a minute your app is live at `https://<your-username>.github.io/<repo-name>/` (for this repo: https://maxpoko.github.io/year_edit/). Forks get their own URL the same way.

---

## Tips

- **Downloading from iCloud.com:** Click the `...` next to the download button and select **Most Compatible** to get `.JPG` files — faster to decode on desktop and required for most browsers. (`.HEIC` still works in the desktop app via `pillow-heif`.)
- **Large Video Archives (desktop):** If your `.zip` contains 30–50+ video clips, the initial unpacking phase (0–25%) may take 30–60 seconds while OpenCV samples frames.
- **Privacy:** `.gitignore` excludes `*.zip`, audio, video, and `media/` so your personal photos and exports never end up in a commit.
