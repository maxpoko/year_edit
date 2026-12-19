# Editorial Recap Studio

A 9:16 (1080×1920) beat-synced photo & short-video collage generator with a Liquid Glass desktop UI. Drop in a `.zip` archive from iCloud Photos (or any folder of photos and clips), pick a song and drop timestamp, and render an editorial year-in-review video ready for Reels, TikTok, or Stories.

---

## Features

- **Direct `.zip` Archive Support:** Reads photos (`.jpg`, `.png`, `.webp`, `.heic`) and short video clips (`.mp4`, `.mov`, `.m4v`, `.avi`, `.webm`) straight from a `.zip` file—automatically ignoring `__MACOSX` and hidden dotfiles.
- **Live Moving Video Clips:** Extracts a random ~0.8s burst from each video clip and plays it in motion inside the 3×3 grid cards and scrapbook overlays.
- **Fair Shuffle Deck:** Deals every photo and video once before reshuffling so large archives (170–250+ items) all get screen time.
- **Beat-Synced Pacing:** Syncs grid pop-ins, photo swaps, color flashes, and collage collapses to your song's BPM, with a **Song Start Time** (`MM:SS` or seconds) to hit the exact drop.
- **Custom Editorial Typography:** Edit the intro flash words, center title, green/orange interstitial flashes, outro message, signature, and card micro-headers directly in the app.
- **1080×1920 H.264 Export:** Renders crisp 30fps or 60fps `.mp4` videos via FFmpeg.

---

## Prerequisites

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
     sudo apt install ffmpeg
     ```

---

## Installation

Install the required Python packages:

```bash
pip install pillow pillow-heif opencv-python pywebview
```

| Package | Purpose |
| :--- | :--- |
| `pillow` | Image cropping, resizing, and editorial typography rendering |
| `pillow-heif` | Native `.HEIC` / `.HEIF` support for iPhone photos |
| `opencv-python` | Decoding short `.MP4` / `.MOV` video clips |
| `pywebview` | Native desktop window hosting the Liquid Glass UI |

---

## Usage

Run the studio app from your terminal:

```bash
python recap_studio.py
```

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

4. Click **Render 9:16 Video** and wait for the progress bar to complete.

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

## Tips

- **Downloading from iCloud.com:** Click the `...` next to the download button and select **Most Compatible** for faster `.JPG` decoding, though `.HEIC` files are also supported via `pillow-heif`.
- **Large Video Archives:** If your `.zip` contains 30–50+ video clips, the initial unpacking phase (0–25%) may take 30–60 seconds while OpenCV samples frames.