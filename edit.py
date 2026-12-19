import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import webview
from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:
    HEIF_SUPPORTED = False

try:
    import cv2
    CV2_SUPPORTED = True
except ImportError:
    CV2_SUPPORTED = False

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".webm")


# ==============================================================================
# HELPERS & MEDIA LOADER
# ==============================================================================
def get_default_output_path() -> str:
    home = os.path.expanduser("~")
    for folder in (
        os.path.join(home, "Downloads"),
        os.path.join(home, "OneDrive", "Desktop"),
        os.path.join(home, "Desktop"),
        home,
    ):
        if os.path.isdir(folder):
            return os.path.join(folder, "year_recap.mp4")
    return "year_recap.mp4"


def parse_time_to_seconds(val: str) -> float:
    s = str(val or "").strip()
    if not s:
        return 0.0
    parts = s.split(":")
    try:
        if len(parts) == 1:
            sec = float(parts[0])
        elif len(parts) == 2:
            sec = int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 3:
            sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        else:
            raise ValueError
        if sec < 0:
            raise ValueError
        return sec
    except ValueError:
        raise ValueError(f"Invalid song start time '{val}'. Use MM:SS (e.g. 0:45) or seconds (e.g. 45).")


def load_font(size: int, custom_path: str | None = None) -> ImageFont.FreeTypeFont:
    candidates = [custom_path] if custom_path else []
    candidates += [
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/cour.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Supplemental/Courier New.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def extract_video_frames(raw_bytes: bytes, ext: str, max_frames: int = 24) -> list[Image.Image]:
    if not CV2_SUPPORTED:
        return []
    tmp_path = None
    frames = []
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(raw_bytes)
            tmp_path = tmp.name

        cap = cv2.VideoCapture(tmp_path)
        if not cap.isOpened():
            return []

        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        step = 2 if src_fps >= 50 else 1

        needed = max_frames * step
        if total > needed + 10:
            cap.set(cv2.CAP_PROP_POS_FRAMES, random.randint(0, total - needed))

        grabbed = 0
        while len(frames) < max_frames:
            ret, bgr = cap.read()
            if not ret:
                break
            if grabbed % step == 0:
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                img = Image.fromarray(rgb)
                img.thumbnail((720, 720), Image.Resampling.BILINEAR)
                frames.append(img)
            grabbed += 1
        cap.release()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return frames


def load_media_from_zip(zip_path: str, include_videos: bool = True, progress_cb=None):
    allowed_exts = IMAGE_EXTS + (VIDEO_EXTS if include_videos else ())
    media_items, photo_count, video_count = [], 0, 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = [
            name for name in zf.namelist()
            if not name.endswith("/")
            and "__MACOSX" not in name
            and not os.path.basename(name).startswith(".")
            and name.lower().endswith(allowed_exts)
        ]
        if not entries:
            raise ValueError("No supported photos or videos found inside that ZIP file.")

        total = len(entries)
        for idx, name in enumerate(sorted(entries)):
            ext = os.path.splitext(name)[1].lower()
            try:
                raw = zf.read(name)
                if ext in IMAGE_EXTS:
                    img = Image.open(io.BytesIO(raw))
                    img = ImageOps.exif_transpose(img).convert("RGB")
                    img.thumbnail((1080, 1080), Image.Resampling.LANCZOS)
                    media_items.append([img])
                    photo_count += 1
                elif ext in VIDEO_EXTS and include_videos:
                    v_frames = extract_video_frames(raw, ext, max_frames=24)
                    if v_frames:
                        media_items.append(v_frames)
                        video_count += 1
            except Exception:
                continue
            if progress_cb:
                progress_cb(idx + 1, total)

    if not media_items:
        msg = "Could not decode any media from the ZIP."
        if not HEIF_SUPPORTED:
            msg += " (For .HEIC photos: pip install pillow-heif)"
        if include_videos and not CV2_SUPPORTED:
            msg += " (For .MP4/.MOV videos: pip install opencv-python)"
        raise ValueError(msg)
    return media_items, photo_count, video_count


class MediaDeck:
    def __init__(self, count: int, seed: int):
        self.count = count
        self.rng = random.Random(seed)
        self.deck = []
        self._refill()

    def _refill(self):
        self.deck = list(range(self.count))
        self.rng.shuffle(self.deck)

    def next_idx(self) -> int:
        if not self.deck:
            self._refill()
        return self.deck.pop()


def get_fitted_frame(media_items, idx, start_frame, current_frame, size, fit_cache):
    frames = media_items[idx]
    if len(frames) == 1:
        key = (idx, size[0], size[1])
        if key not in fit_cache:
            fit_cache[key] = ImageOps.fit(frames[0], size, method=Image.Resampling.LANCZOS)
        return fit_cache[key]
    sub_idx = (current_frame - start_frame) % len(frames)
    return ImageOps.fit(frames[sub_idx], size, method=Image.Resampling.BILINEAR)


def colorize_words(text: str, palette: list[str]):
    words = [w for w in text.strip().split() if w]
    return [(w, palette[i % len(palette)]) for i, w in enumerate(words)] if words else [("", palette[0])]


def draw_multicolor_sentence(draw, words, center_xy, font):
    space_w = draw.textlength(" ", font=font)
    widths = [draw.textlength(w, font=font) for w, _ in words]
    total_w = sum(widths) + space_w * max(0, len(words) - 1)
    bbox = draw.textbbox((0, 0), "Ag", font=font)
    text_h = bbox[3] - bbox[1]
    x = center_xy[0] - total_w / 2
    y = center_xy[1] - text_h / 2
    for (word, color), w in zip(words, widths):
        draw.text((x, y), word, font=font, fill=color)
        x += w + space_w


def draw_centered_word(draw, text, center_xy, font, color):
    bbox = draw.textbbox((0, 0), text, font=font)
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text((center_xy[0] - w / 2 - bbox[0], center_xy[1] - h / 2 - bbox[1]), text, font=font, fill=color)


def get_grid_rects(W: int, H: int, margin_x=28, margin_y=120, gap_x=24, gap_y=60):
    cell_w = (W - 2 * margin_x - 2 * gap_x) // 3
    cell_h = (H - 2 * margin_y - 2 * gap_y) // 3
    return [
        (margin_x + c * (cell_w + gap_x), margin_y + r * (cell_h + gap_y), cell_w, cell_h)
        for r in range(3)
        for c in range(3)
    ]


def draw_editorial_card(canvas, draw, rect, photo, micro_font, label_font, month_label, header_left, header_right, year_footer):
    x, y, w, h = rect
    draw.text((x, y), header_left, font=micro_font, fill="#333333")
    right_w = draw.textlength(header_right, font=micro_font)
    draw.text((x + w - right_w, y), header_right, font=micro_font, fill="#333333")
    photo_y = y + 36
    photo_h = h - 72
    canvas.paste(photo, (x, photo_y))
    if month_label:
        draw_centered_word(draw, month_label, (x + w // 2, photo_y + photo_h // 2), label_font, "#FFFFFF")
    draw.text((x, y + h - 22), year_footer, font=micro_font, fill="#777777")


# ==============================================================================
# RENDER ENGINE
# ==============================================================================
def render_recap_video(cfg: dict, status_cb, progress_cb, cancel_event: threading.Event):
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg not found on PATH. Install with 'winget install Gyan.FFmpeg' and restart.")

    out_dir = os.path.dirname(os.path.abspath(cfg["output_path"]))
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir, exist_ok=True)

    status_cb("Unpacking photos & videos from ZIP...")
    media_items, p_cnt, v_cnt = load_media_from_zip(
        cfg["zip_path"],
        include_videos=cfg["include_videos"],
        progress_cb=lambda cur, tot: progress_cb((cur / tot) * 25.0),
    )
    if cancel_event.is_set():
        return

    status_cb(f"Loaded {p_cnt} photos & {v_cnt} videos. Encoding...")

    W, H, FPS = 1080, 1920, cfg["fps"]
    beat_sec = 60.0 / cfg["bpm"]
    cycles = cfg["cycles"]

    cycle_len = 15.0
    intro_end = 3.0
    cycles_end = intro_end + cycles * cycle_len
    collapse_end = cycles_end + 4.0
    total_beats = collapse_end + 4.5

    duration = total_beats * beat_sec
    total_frames = int(duration * FPS)

    deck = MediaDeck(len(media_items), cfg["seed"])
    fit_cache = {}

    palette = ["#3B82F6", "#8B5CF6", "#FF4D00", "#38D200", "#1F2937", "#06B6D4"]
    intro_words = colorize_words(cfg["intro_text"], palette)
    center_words = colorize_words(cfg["center_text"], palette)
    outro_words = colorize_words(cfg["outro_text"], palette)

    font_huge = load_font(180, cfg["font_path"])
    font_title = load_font(34, cfg["font_path"])
    font_sig = load_font(30, cfg["font_path"])
    font_micro = load_font(12, cfg["font_path"])
    font_month = load_font(22, cfg["font_path"])

    grid_rects = get_grid_rects(W, H)
    outer_cells = [0, 8, 2, 5, 6, 1, 7, 3]
    collapse_order = [0, 2, 1, 8, 5, 7, 3, 6, 4]
    month_labels = ["jan - feb", "mar - apr", "may - jun", "jul - aug", "sep - oct", "nov - dec"]
    scrapbook_slots = [
        (460, 560, 560, 380), (110, 860, 420, 440),
        (480, 1020, 480, 340), (360, 740, 420, 480),
        (60, 1400, 440, 340), (540, 420, 460, 360),
        (300, 620, 520, 560), (180, 1220, 460, 400),
    ]

    cell_media = {i: deck.next_idx() for i in range(9)}
    cell_start = {i: 0 for i in range(9)}
    scrap_media = {k: deck.next_idx() for k in range(len(scrapbook_slots))}
    scrap_start = {k: 0 for k in range(len(scrapbook_slots))}
    last_half_beat = -1
    last_quarter_beat = -1

    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(FPS),
        "-i", "-",
    ]
    has_audio = bool(cfg["audio_path"] and os.path.exists(cfg["audio_path"]))
    if has_audio:
        if cfg["audio_start"] > 0:
            cmd += ["-ss", f"{cfg['audio_start']:.3f}"]
        cmd += ["-i", cfg["audio_path"]]

    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "fast"]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.3f}"]
    cmd += [cfg["output_path"]]

    with tempfile.TemporaryFile() as stderr_file:
        popen_kwargs = {"stdin": subprocess.PIPE, "stderr": stderr_file}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **popen_kwargs)

        try:
            for frame_idx in range(total_frames):
                if cancel_event.is_set():
                    proc.terminate()
                    return

                t = frame_idx / FPS
                b = t / beat_sec
                half_beat = int(b * 2)
                quarter_beat = int(b * 4)

                if half_beat != last_half_beat:
                    last_half_beat = half_beat
                    for i in range(9):
                        cell_media[i] = deck.next_idx()
                        cell_start[i] = frame_idx
                    for k in range(len(scrapbook_slots)):
                        scrap_media[k] = deck.next_idx()
                        scrap_start[k] = frame_idx

                if cycles_end <= b < collapse_end and quarter_beat != last_quarter_beat:
                    last_quarter_beat = quarter_beat
                    for i in range(9):
                        cell_media[i] = deck.next_idx()
                        cell_start[i] = frame_idx

                canvas = Image.new("RGB", (W, H), "#FFFFFF")
                draw = ImageDraw.Draw(canvas)

                if b < intro_end:
                    idx = min(int(b / intro_end * len(intro_words)), len(intro_words) - 1)
                    word, color = intro_words[idx]
                    draw_centered_word(draw, word, (W // 2, H // 2), font_huge, color)

                elif b < cycles_end:
                    cb = (b - intro_end) % cycle_len

                    if cb < 8.0:
                        step = int(cb * 2)
                        active_count = min(step + 2, len(outer_cells))

                        if cb < 6.0:
                            draw_multicolor_sentence(draw, center_words, (W // 2, H // 2), font_title)
                        else:
                            rect = grid_rects[4]
                            photo = get_fitted_frame(media_items, cell_media[4], cell_start[4], frame_idx, (rect[2], rect[3] - 72), fit_cache)
                            draw_editorial_card(canvas, draw, rect, photo, font_micro, font_month, "", cfg["header_left"], cfg["header_right"], cfg["year_footer"])

                        for i in range(active_count):
                            c_idx = outer_cells[i]
                            rect = grid_rects[c_idx]
                            photo = get_fitted_frame(media_items, cell_media[c_idx], cell_start[c_idx], frame_idx, (rect[2], rect[3] - 72), fit_cache)
                            month = month_labels[c_idx % len(month_labels)] if (i == active_count - 1 and cb < 4.5) else ""
                            draw_editorial_card(canvas, draw, rect, photo, font_micro, font_month, month, cfg["header_left"], cfg["header_right"], cfg["year_footer"])

                    elif cb < 9.0:
                        canvas = Image.new("RGB", (W, H), "#38D200")
                        draw = ImageDraw.Draw(canvas)
                        draw_centered_word(draw, cfg["flash_1"], (W // 2, H // 2), font_huge, "#FFFFFF")

                    elif cb < 13.5:
                        for c_idx, rect in enumerate(grid_rects):
                            photo = get_fitted_frame(media_items, cell_media[c_idx], cell_start[c_idx], frame_idx, (rect[2], rect[3] - 72), fit_cache)
                            draw_editorial_card(canvas, draw, rect, photo, font_micro, font_month, "", cfg["header_left"], cfg["header_right"], cfg["year_footer"])

                        num_overlays = min(int((cb - 9.0) * 2) + 1, len(scrapbook_slots))
                        for k in range(num_overlays):
                            ox, oy, ow, oh = scrapbook_slots[k]
                            photo = get_fitted_frame(media_items, scrap_media[k], scrap_start[k], frame_idx, (ow, oh), fit_cache)
                            canvas.paste(photo, (ox, oy))

                    else:
                        canvas = Image.new("RGB", (W, H), "#FF4D00")
                        draw = ImageDraw.Draw(canvas)
                        draw_centered_word(draw, cfg["flash_2"], (W // 2, H // 2), font_huge, "#FFFFFF")

                elif b < collapse_end:
                    removed = int((b - cycles_end) * 2.5)
                    for c_idx in collapse_order[removed:]:
                        rect = grid_rects[c_idx]
                        photo = get_fitted_frame(media_items, cell_media[c_idx], cell_start[c_idx], frame_idx, (rect[2], rect[3] - 72), fit_cache)
                        draw_editorial_card(canvas, draw, rect, photo, font_micro, font_month, "", cfg["header_left"], cfg["header_right"], cfg["year_footer"])

                elif b < collapse_end + 2.0:
                    draw_multicolor_sentence(draw, center_words, (W // 2, H // 2), font_title)
                else:
                    draw_multicolor_sentence(draw, outro_words, (W // 2, H // 2 - 40), font_title)
                    draw_centered_word(draw, cfg["signature"], (W // 2, H // 2 + 110), font_sig, "#FF4D00")

                proc.stdin.write(canvas.tobytes())

                if frame_idx % 5 == 0 or frame_idx == total_frames - 1:
                    pct = 25.0 + ((frame_idx + 1) / total_frames) * 75.0
                    progress_cb(pct)
                    status_cb(f"Rendering frame {frame_idx + 1} / {total_frames}  ({p_cnt} pics, {v_cnt} vids)")

        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait()
            if not cancel_event.is_set() and proc.returncode != 0:
                stderr_file.seek(0)
                err_txt = stderr_file.read().decode(errors="ignore")
                raise RuntimeError(f"FFmpeg error:\n{err_txt[-500:]}")


# ==============================================================================
# NATIVE FILE DIALOG & LOCAL HTTP API (100% RELIABLE ON WINDOWS)
# ==============================================================================
_CANCEL_EVENT = threading.Event()
_STATE_LOCK = threading.Lock()
_RENDER_STATE = {
    "running": False,
    "progress": 0.0,
    "status": "Ready — drop in your ZIP, pick a start time, and render.",
    "done_path": None,
    "error": None,
    "cancelled": False,
}


def _set_state(**kwargs):
    with _STATE_LOCK:
        _RENDER_STATE.update(kwargs)


def _native_dialog(kind: str) -> str:
    specs = {
        "zip": ("open", "Select Photos/Videos ZIP", [("ZIP Archives", "*.zip"), ("All files", "*.*")], ""),
        "audio": ("open", "Select Audio Track", [("Audio", "*.mp3 *.wav *.m4a *.aac"), ("All files", "*.*")], ""),
        "font": ("open", "Select Font", [("Fonts", "*.ttf *.otf *.ttc"), ("All files", "*.*")], ""),
        "output": ("save", "Save Video As", [("MP4 Video", "*.mp4")], ".mp4"),
    }
    mode, title, filetypes, default_ext = specs[kind]
    script = (
        "import tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); r.update(); "
        f"ft = {filetypes!r}; "
        + (
            f"p = filedialog.asksaveasfilename(title={title!r}, defaultextension={default_ext!r}, filetypes=ft); "
            if mode == "save"
            else f"p = filedialog.askopenfilename(title={title!r}, filetypes=ft); "
        )
        + "print(p or ''); r.destroy()"
    )
    kwargs = {"capture_output": True, "text": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    res = subprocess.run([sys.executable, "-c", script], **kwargs)
    return res.stdout.strip()


class StudioHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Keep terminal clean

    def _send_json(self, data: dict, code: int = 200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        if self.path == "/":
            body = LIQUID_GLASS_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/defaults":
            self._send_json({
                "output_path": get_default_output_path(),
                "cv2_supported": CV2_SUPPORTED,
            })
        elif self.path == "/api/status":
            with _STATE_LOCK:
                self._send_json(dict(_RENDER_STATE))
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/api/pick":
            data = self._read_json()
            kind = data.get("kind", "")
            if kind not in ("zip", "audio", "font", "output"):
                self._send_json({"path": "", "error": "Unknown picker kind"}, 400)
                return
            try:
                path = _native_dialog(kind)
                self._send_json({"path": path})
            except Exception as exc:
                self._send_json({"path": "", "error": str(exc)}, 500)

        elif self.path == "/api/render":
            raw_cfg = self._read_json()
            zip_path = (raw_cfg.get("zip_path") or "").strip()
            out_path = (raw_cfg.get("output_path") or "").strip()
            if not zip_path or not os.path.exists(zip_path):
                self._send_json({"ok": False, "error": "Please select a valid .zip file containing your media."})
                return
            if not out_path:
                self._send_json({"ok": False, "error": "Please choose where to save the output .mp4."})
                return

            try:
                bpm = max(40, min(240, int(raw_cfg.get("bpm", 136))))
                seed = int(raw_cfg.get("seed", 42))
                audio_start = parse_time_to_seconds(raw_cfg.get("audio_start", "0:00"))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)})
                return

            cfg = {
                "zip_path": zip_path,
                "include_videos": bool(raw_cfg.get("include_videos", True)),
                "audio_path": (raw_cfg.get("audio_path") or "").strip() or None,
                "audio_start": audio_start,
                "output_path": out_path,
                "font_path": (raw_cfg.get("font_path") or "").strip() or None,
                "bpm": bpm,
                "cycles": int(raw_cfg.get("cycles", 2)),
                "fps": int(raw_cfg.get("fps", 30)),
                "seed": seed,
                "intro_text": raw_cfg.get("intro_text", "this year was"),
                "center_text": raw_cfg.get("center_text", "this year was SO fun"),
                "flash_1": raw_cfg.get("flash_1", "SO"),
                "flash_2": raw_cfg.get("flash_2", "was"),
                "outro_text": raw_cfg.get("outro_text", "wishing u an even more fun 27"),
                "signature": raw_cfg.get("signature", "with love - max"),
                "header_left": raw_cfg.get("header_left", "how things have changed"),
                "header_right": raw_cfg.get("header_right", "but not really"),
                "year_footer": raw_cfg.get("year_footer", "2026"),
            }

            _CANCEL_EVENT.clear()
            _set_state(
                running=True,
                progress=0.0,
                status="Starting render...",
                done_path=None,
                error=None,
                cancelled=False,
            )

            def worker():
                try:
                    render_recap_video(
                        cfg,
                        status_cb=lambda m: _set_state(status=m),
                        progress_cb=lambda p: _set_state(progress=p),
                        cancel_event=_CANCEL_EVENT,
                    )
                    if _CANCEL_EVENT.is_set():
                        _set_state(running=False, progress=0.0, status="Render cancelled.", cancelled=True)
                    else:
                        _set_state(running=False, progress=100.0, status=f"Done! Saved to {out_path}", done_path=out_path)
                except Exception as exc:
                    _set_state(running=False, status="Error during render.", error=str(exc))

            threading.Thread(target=worker, daemon=True).start()
            self._send_json({"ok": True})

        elif self.path == "/api/cancel":
            _CANCEL_EVENT.set()
            _set_state(status="Cancelling...")
            self._send_json({"ok": True})

        else:
            self.send_error(404)


# ==============================================================================
# APPLE LIQUID GLASS UI (BALANCED 2-COLUMN LAYOUT)
# ==============================================================================
LIQUID_GLASS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<style>
  :root {
    --glass-border: rgba(255, 255, 255, 0.22);
    --glass-inner: rgba(255, 255, 255, 0.35);
    --input-bg: rgba(10, 12, 22, 0.40);
    --input-border: rgba(255, 255, 255, 0.14);
    --text: rgba(255, 255, 255, 0.95);
    --muted: rgba(255, 255, 255, 0.62);
    --accent-glow: rgba(255, 94, 26, 0.45);
  }

  * { box-sizing: border-box; margin: 0; padding: 0; user-select: none; }

  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", system-ui, sans-serif;
    color: var(--text);
    height: 100vh;
    width: 100vw;
    overflow: hidden;
    background: #090A12;
  }

  .mesh {
    position: fixed; inset: 0; z-index: 0; overflow: hidden;
    background: radial-gradient(circle at 15% 15%, rgba(66, 133, 244, 0.38), transparent 45%),
                radial-gradient(circle at 85% 20%, rgba(168, 85, 247, 0.34), transparent 45%),
                radial-gradient(circle at 50% 90%, rgba(255, 94, 26, 0.28), transparent 50%),
                radial-gradient(circle at 80% 75%, rgba(16, 185, 129, 0.22), transparent 42%);
    filter: blur(40px);
    transform: scale(1.1);
    animation: drift 16s ease-in-out infinite alternate;
  }
  @keyframes drift {
    0%   { transform: scale(1.1) translate(0, 0); }
    100% { transform: scale(1.18) translate(-18px, 14px); }
  }

  .app {
    position: relative; z-index: 1;
    height: 100vh;
    display: grid;
    grid-template-rows: auto 1fr auto;
    gap: 12px;
    padding: 16px 20px;
  }

  .glass {
    background: linear-gradient(145deg, rgba(255,255,255,0.13) 0%, rgba(255,255,255,0.05) 100%);
    backdrop-filter: blur(28px) saturate(185%);
    -webkit-backdrop-filter: blur(28px) saturate(185%);
    border: 1px solid var(--glass-border);
    box-shadow:
      0 14px 36px rgba(0, 0, 0, 0.35),
      inset 0 1px 0.5px var(--glass-inner),
      inset 0 -1px 0 rgba(255, 255, 255, 0.06);
    border-radius: 20px;
  }

  .header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 18px;
    border-radius: 18px;
  }
  .brand { display: flex; align-items: center; gap: 11px; }
  .logo-orb {
    width: 30px; height: 30px; border-radius: 10px;
    background: linear-gradient(135deg, #FF6B2B, #A855F7 65%, #3B82F6);
    box-shadow: 0 4px 14px rgba(168, 85, 247, 0.45), inset 0 1px 1px rgba(255,255,255,0.6);
  }
  .brand h1 { font-size: 15px; font-weight: 600; letter-spacing: -0.01em; }
  .brand p  { font-size: 11px; color: var(--muted); }

  .pill-badge {
    font-family: "SF Mono", Consolas, monospace;
    font-size: 11.5px; font-weight: 600;
    padding: 6px 13px; border-radius: 999px;
    background: rgba(255, 255, 255, 0.11);
    border: 1px solid rgba(255, 255, 255, 0.22);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.3);
    color: #A7F3D0;
  }

  .grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 14px;
    min-height: 0;
  }

  .card {
    padding: 15px 18px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    gap: 8px;
    min-height: 0;
  }

  .section-title {
    font-size: 10px; font-weight: 700; letter-spacing: 0.09em;
    text-transform: uppercase; color: rgba(255,255,255,0.52);
  }

  .field { display: flex; flex-direction: column; gap: 4px; }
  .field label { font-size: 11.5px; color: var(--muted); font-weight: 500; }

  .file-row { display: flex; gap: 7px; }

  input[type="text"], input[type="number"] {
    width: 100%; height: 32px;
    padding: 0 11px;
    border-radius: 10px;
    border: 1px solid var(--input-border);
    background: var(--input-bg);
    color: var(--text);
    font-size: 12px;
    font-family: inherit;
    outline: none;
    transition: border-color 0.15s, background 0.15s, box-shadow 0.15s;
    user-select: text;
  }
  input.mono { font-family: "SF Mono", Consolas, monospace; font-size: 12px; }
  input:focus {
    border-color: rgba(255, 255, 255, 0.45);
    background: rgba(15, 18, 32, 0.55);
    box-shadow: 0 0 0 3px rgba(255, 255, 255, 0.08);
  }

  .btn-glass {
    height: 32px; padding: 0 13px;
    border-radius: 10px;
    border: 1px solid rgba(255, 255, 255, 0.22);
    background: rgba(255, 255, 255, 0.12);
    color: var(--text); font-size: 11.5px; font-weight: 600;
    cursor: pointer; white-space: nowrap;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.28);
    transition: all 0.15s ease;
  }
  .btn-glass:hover { background: rgba(255, 255, 255, 0.22); }
  .btn-glass:active { transform: scale(0.97); }

  .row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .row-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 9px; }
  .inline-between { display: flex; align-items: center; justify-content: space-between; gap: 10px; }

  .toggle-wrap { display: flex; align-items: center; justify-content: space-between; padding: 2px 0; }
  .toggle-wrap span { font-size: 12px; color: var(--text); }
  .switch { position: relative; width: 40px; height: 22px; display: inline-block; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute; inset: 0; cursor: pointer;
    background: rgba(255, 255, 255, 0.16);
    border: 1px solid rgba(255,255,255,0.2);
    border-radius: 999px; transition: 0.2s;
  }
  .slider:before {
    content: ""; position: absolute; height: 16px; width: 16px; left: 2px; top: 2px;
    background: #fff; border-radius: 50%;
    box-shadow: 0 2px 5px rgba(0,0,0,0.3); transition: 0.2s;
  }
  input:checked + .slider { background: #34C759; border-color: rgba(255,255,255,0.35); }
  input:checked + .slider:before { transform: translateX(18px); }

  .seg {
    display: flex; padding: 3px; border-radius: 10px;
    background: var(--input-bg); border: 1px solid var(--input-border);
    height: 32px;
  }
  .seg button {
    flex: 1; border: none; background: transparent; color: var(--muted);
    font-size: 11.5px; font-weight: 600; border-radius: 7px; cursor: pointer;
    transition: all 0.15s;
  }
  .seg button.active {
    background: rgba(255, 255, 255, 0.20);
    color: #fff;
    box-shadow: 0 2px 8px rgba(0,0,0,0.25), inset 0 1px 0 rgba(255,255,255,0.35);
  }

  .divider { height: 1px; background: rgba(255,255,255,0.12); margin: 2px 0; }
  .dot-green  { color: #4ADE80; }
  .dot-orange { color: #FB923C; }

  .footer {
    padding: 12px 18px;
    border-radius: 18px;
    display: flex;
    flex-direction: column;
    gap: 9px;
  }
  .status-line {
    display: flex; justify-content: space-between; align-items: center;
    font-size: 11.5px; color: var(--muted);
  }
  .status-line .pct { font-family: "SF Mono", Consolas, monospace; color: var(--text); font-weight: 600; }

  .progress-track {
    height: 6px; width: 100%; border-radius: 999px;
    background: rgba(255, 255, 255, 0.10); overflow: hidden;
  }
  .progress-fill {
    height: 100%; width: 0%; border-radius: 999px;
    background: linear-gradient(90deg, #3B82F6, #A855F7, #FF5E1A);
    box-shadow: 0 0 12px rgba(168, 85, 247, 0.6);
    transition: width 0.15s ease;
  }

  .actions { display: flex; gap: 10px; }
  .btn-primary {
    flex: 1; height: 38px; border-radius: 12px; border: 1px solid rgba(255,255,255,0.32);
    background: linear-gradient(135deg, rgba(255, 94, 26, 0.92), rgba(236, 72, 153, 0.88));
    color: #fff; font-size: 13px; font-weight: 600; cursor: pointer;
    box-shadow: 0 6px 20px var(--accent-glow), inset 0 1px 0 rgba(255,255,255,0.45);
    transition: all 0.15s ease;
  }
  .btn-primary:hover:not(:disabled) { filter: brightness(1.08); transform: translateY(-1px); }
  .btn-primary:disabled { opacity: 0.55; cursor: not-allowed; }

  .btn-cancel {
    width: 105px; height: 38px; border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.2);
    background: rgba(255,255,255,0.08); color: var(--text);
    font-size: 12.5px; font-weight: 600; cursor: pointer;
    transition: all 0.15s;
  }
  .btn-cancel:hover:not(:disabled) { background: rgba(239, 68, 68, 0.28); border-color: rgba(239,68,68,0.5); }
  .btn-cancel:disabled { opacity: 0.35; cursor: not-allowed; }
</style>
</head>
<body>
  <div class="mesh"></div>
  <div class="app">

    <div class="glass header">
      <div class="brand">
        <div class="logo-orb"></div>
        <div>
          <h1>Editorial Recap Studio</h1>
          <p>9:16 beat-synced photo &amp; video collage</p>
        </div>
      </div>
      <div class="pill-badge" id="estBadge">⏱ ~18.3s • 41 beats</div>
    </div>

    <div class="grid">

      <!-- Left Card: Media & Audio -->
      <div class="glass card">
        <div class="section-title">Media &amp; Audio</div>

        <div class="field">
          <label>Photos &amp; Videos Archive (.zip)</label>
          <div class="file-row">
            <input type="text" id="zipPath" placeholder="Select iCloud ZIP..." />
            <button class="btn-glass" onclick="pick('zip')">Browse</button>
          </div>
        </div>

        <div class="toggle-wrap">
          <span>Include short video clips (.mp4 / .mov)</span>
          <label class="switch">
            <input type="checkbox" id="includeVideos" checked />
            <span class="slider"></span>
          </label>
        </div>

        <div class="field">
          <label>Audio Track (.mp3 / .wav)</label>
          <div class="file-row">
            <input type="text" id="audioPath" placeholder="Optional music track..." />
            <button class="btn-glass" onclick="pick('audio')">Browse</button>
          </div>
        </div>

        <div class="inline-between">
          <label style="font-size:11.5px; color:var(--muted);">Song Start Time (MM:SS or sec)</label>
          <input type="text" id="audioStart" class="mono" value="0:00" style="width:96px; text-align:center;" />
        </div>

        <div class="divider"></div>

        <div class="field">
          <label>Save Output Video As</label>
          <div class="file-row">
            <input type="text" id="outputPath" placeholder="Output .mp4 path..." />
            <button class="btn-glass" onclick="pick('output')">Browse</button>
          </div>
        </div>

        <div class="field">
          <label>Custom Monospace Font (optional)</label>
          <div class="file-row">
            <input type="text" id="fontPath" placeholder="Default: Consolas / Menlo" />
            <button class="btn-glass" onclick="pick('font')">Browse</button>
          </div>
        </div>
      </div>

      <!-- Right Card: Pacing & Typography -->
      <div class="glass card">
        <div class="section-title">Beat Sync &amp; Pacing</div>

        <div class="row-2">
          <div class="field">
            <label>Song BPM</label>
            <input type="number" id="bpm" class="mono" value="136" min="40" max="240" oninput="updateEst()" />
          </div>
          <div class="field">
            <label>Shuffle Seed</label>
            <input type="number" id="seed" class="mono" value="42" />
          </div>
        </div>

        <div class="row-2">
          <div class="field">
            <label>Cycles (2–3 = ideal for ~230)</label>
            <div class="seg" id="cyclesSeg">
              <button onclick="setSeg('cycles',1,this)">1</button>
              <button class="active" onclick="setSeg('cycles',2,this)">2</button>
              <button onclick="setSeg('cycles',3,this)">3</button>
              <button onclick="setSeg('cycles',4,this)">4</button>
            </div>
          </div>
          <div class="field">
            <label>Frame Rate (FPS)</label>
            <div class="seg" id="fpsSeg">
              <button class="active" onclick="setSeg('fps',30,this)">30</button>
              <button onclick="setSeg('fps',60,this)">60</button>
            </div>
          </div>
        </div>

        <div class="divider"></div>
        <div class="section-title">Typography &amp; Overlays</div>

        <div class="row-2">
          <div class="field">
            <label>Intro Flash Words</label>
            <input type="text" id="introText" class="mono" value="this year was" />
          </div>
          <div class="field">
            <label>Center Grid Title</label>
            <input type="text" id="centerText" class="mono" value="this year was SO fun" />
          </div>
        </div>

        <div class="row-2">
          <div class="field">
            <label>Outro Main Line</label>
            <input type="text" id="outroText" class="mono" value="wishing u an even more fun 27" />
          </div>
          <div class="field">
            <label>Outro Signature</label>
            <input type="text" id="signature" class="mono" value="with love - max" />
          </div>
        </div>

        <div class="row-3">
          <div class="field">
            <label><span class="dot-green">●</span> Green Flash</label>
            <input type="text" id="flash1" class="mono" value="SO" />
          </div>
          <div class="field">
            <label><span class="dot-orange">●</span> Orange Flash</label>
            <input type="text" id="flash2" class="mono" value="was" />
          </div>
          <div class="field">
            <label>Year Tag</label>
            <input type="text" id="yearFooter" class="mono" value="2026" />
          </div>
        </div>

        <div class="row-2">
          <div class="field">
            <label>Card Header Left</label>
            <input type="text" id="headerLeft" class="mono" value="how things have changed" />
          </div>
          <div class="field">
            <label>Card Header Right</label>
            <input type="text" id="headerRight" class="mono" value="but not really" />
          </div>
        </div>
      </div>
    </div>

    <div class="glass footer">
      <div class="status-line">
        <span id="statusText">Ready — drop in your ZIP, pick a start time, and render.</span>
        <span class="pct" id="pctText">0%</span>
      </div>
      <div class="progress-track">
        <div class="progress-fill" id="progressFill"></div>
      </div>
      <div class="actions">
        <button class="btn-primary" id="renderBtn" onclick="startRender()">Render 9:16 Video</button>
        <button class="btn-cancel" id="cancelBtn" onclick="cancelRender()" disabled>Cancel</button>
      </div>
    </div>

  </div>

<script>
  const state = { cycles: 2, fps: 30 };
  let pollTimer = null;

  async function initDefaults() {
    try {
      const res = await fetch('/api/defaults');
      const defs = await res.json();
      document.getElementById('outputPath').value = defs.output_path;
      updateEst();
    } catch (e) {
      console.error(e);
    }
  }
  window.addEventListener('DOMContentLoaded', initDefaults);

  function setSeg(key, val, btn) {
    state[key] = val;
    btn.parentElement.querySelectorAll('button').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    if (key === 'cycles') updateEst();
  }

  function updateEst() {
    const bpm = Math.max(40, parseInt(document.getElementById('bpm').value || 136, 10));
    const beats = 3 + state.cycles * 15 + 4 + 4.5;
    const sec = (beats * (60 / bpm)).toFixed(1);
    document.getElementById('estBadge').textContent = `⏱ ~${sec}s • ${Math.round(beats)} beats`;
  }

  async function pick(kind) {
    try {
      const res = await fetch('/api/pick', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind }),
      });
      const data = await res.json();
      if (data.error) {
        alert('File dialog error: ' + data.error);
        return;
      }
      if (!data.path) return;
      const map = { zip: 'zipPath', audio: 'audioPath', output: 'outputPath', font: 'fontPath' };
      document.getElementById(map[kind]).value = data.path;
    } catch (e) {
      alert('File dialog error: ' + e);
    }
  }

  async function startRender() {
    const cfg = {
      zip_path: document.getElementById('zipPath').value,
      include_videos: document.getElementById('includeVideos').checked,
      audio_path: document.getElementById('audioPath').value,
      audio_start: document.getElementById('audioStart').value,
      output_path: document.getElementById('outputPath').value,
      font_path: document.getElementById('fontPath').value,
      bpm: document.getElementById('bpm').value,
      seed: document.getElementById('seed').value,
      cycles: state.cycles,
      fps: state.fps,
      intro_text: document.getElementById('introText').value,
      center_text: document.getElementById('centerText').value,
      outro_text: document.getElementById('outroText').value,
      signature: document.getElementById('signature').value,
      flash_1: document.getElementById('flash1').value,
      flash_2: document.getElementById('flash2').value,
      year_footer: document.getElementById('yearFooter').value,
      header_left: document.getElementById('headerLeft').value,
      header_right: document.getElementById('headerRight').value,
    };

    try {
      const res = await fetch('/api/render', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cfg),
      });
      const data = await res.json();
      if (!data.ok) {
        alert(data.error);
        return;
      }
      document.getElementById('renderBtn').disabled = true;
      document.getElementById('renderBtn').textContent = 'Rendering...';
      document.getElementById('cancelBtn').disabled = false;
      setProgress(0);
      startPolling();
    } catch (e) {
      alert('Failed to start render: ' + e);
    }
  }

  async function cancelRender() {
    await fetch('/api/cancel', { method: 'POST' });
    document.getElementById('statusText').textContent = 'Cancelling...';
  }

  function setProgress(pct) {
    const clamped = Math.max(0, Math.min(100, pct));
    document.getElementById('progressFill').style.width = clamped + '%';
    document.getElementById('pctText').textContent = Math.round(clamped) + '%';
  }

  function resetBtns() {
    document.getElementById('renderBtn').disabled = false;
    document.getElementById('renderBtn').textContent = 'Render 9:16 Video';
    document.getElementById('cancelBtn').disabled = true;
  }

  function startPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(async () => {
      try {
        const res = await fetch('/api/status');
        const st = await res.json();
        document.getElementById('statusText').textContent = st.status;
        setProgress(st.progress);

        if (!st.running) {
          clearInterval(pollTimer);
          pollTimer = null;
          resetBtns();
          if (st.done_path) {
            alert('Export complete!\\n\\nSaved to:\\n' + st.done_path);
          } else if (st.error) {
            alert('Render Failed:\\n\\n' + st.error);
          }
        }
      } catch (e) {
        console.error(e);
      }
    }, 200);
  }
</script>
</body>
</html>
"""


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), StudioHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    webview.create_window(
        "Editorial Recap Studio",
        url=f"http://127.0.0.1:{port}",
        width=980,
        height=690,
        min_size=(920, 660),
        background_color="#090A12",
    )
    webview.start()
    server.shutdown()