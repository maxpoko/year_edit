"""Editorial Recap Studio — desktop app.

Renders a 9:16 beat-synced photo & video collage from a .zip archive using
Pillow + OpenCV + FFmpeg, with a local Liquid Glass UI hosted in pywebview.
"""
import io
import json
import os
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    import webview  # pywebview
    WEBVIEW_SUPPORTED = True
except ImportError:
    WEBVIEW_SUPPORTED = False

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

# Skip absurdly large entries rather than exhausting RAM (e.g. a 4K screen recording).
MAX_ENTRY_BYTES = 1024 * 1024 * 1024  # 1 GiB
# Allow big phone panoramas, but still guard against decompression bombs.
Image.MAX_IMAGE_PIXELS = 250_000_000

DEFAULTS = {
    "bpm": 136,
    "seed": 42,
    "cycles": 2,
    "fps": 30,
    "audio_start": "0:00",
    "intro_text": "this year was",
    "center_text": "this year was SO fun",
    "flash_1": "SO",
    "flash_2": "was",
    "outro_text": "wishing u an even more fun 27",
    "signature": "with love - your name",
    "header_left": "how things have changed",
    "header_right": "but not really",
    "year_footer": "2026",
}
ALLOWED_FPS = (24, 30, 60)


class RenderCancelled(Exception):
    """Raised internally to unwind a render when the user hits Cancel."""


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


_CV2_ROTATIONS = {}
if CV2_SUPPORTED:
    _CV2_ROTATIONS = {
        90: cv2.ROTATE_90_CLOCKWISE,
        180: cv2.ROTATE_180,
        270: cv2.ROTATE_90_COUNTERCLOCKWISE,
    }


def _enable_capture_autorotate(cap) -> int:
    """Ask OpenCV to honour the clip's rotation metadata.

    Returns the rotation (0/90/180/270, clockwise) that still has to be applied
    by hand: 0 when OpenCV rotates frames itself, otherwise the angle stored in
    the container (phones record portrait clips as landscape + a rotate flag).
    """
    meta_prop = getattr(cv2, "CAP_PROP_ORIENTATION_META", None)
    auto_prop = getattr(cv2, "CAP_PROP_ORIENTATION_AUTO", None)
    if meta_prop is None:
        return 0  # Very old OpenCV: no way to read the flag.
    if auto_prop is not None:
        try:
            cap.set(auto_prop, 1)
            if cap.get(auto_prop) > 0:
                return 0  # Backend applies the rotation for us.
        except cv2.error:
            pass
    try:
        angle = int(round(cap.get(meta_prop))) % 360
    except (cv2.error, ValueError, OverflowError):
        return 0
    return angle if angle in _CV2_ROTATIONS else 0


def extract_video_frames(raw_bytes: bytes, ext: str, max_frames: int = 24, rng: random.Random | None = None) -> list[Image.Image]:
    """Decode a short burst of frames from a clip. Never raises: returns [] for
    corrupt, empty, or unsupported files."""
    if not CV2_SUPPORTED or not raw_bytes:
        return []
    rng = rng or random.Random()
    tmp_path = None
    cap = None
    frames: list[Image.Image] = []
    try:
        # delete=False + close before opening: Windows won't let OpenCV open a file
        # that is still held open by NamedTemporaryFile.
        with tempfile.NamedTemporaryFile(suffix=ext or ".mp4", delete=False) as tmp:
            tmp.write(raw_bytes)
            tmp_path = tmp.name

        cap = cv2.VideoCapture(tmp_path)
        if not cap.isOpened():
            return []

        manual_rotation = _enable_capture_autorotate(cap)

        total = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        total = int(total) if total and total == total and total > 0 else 0  # guard NaN / negative
        src_fps = cap.get(cv2.CAP_PROP_FPS)
        if not src_fps or src_fps != src_fps or src_fps <= 0 or src_fps > 1000:
            src_fps = 30.0
        step = 2 if src_fps >= 50 else 1

        needed = max_frames * step
        seeked = False
        if total > needed + 10:
            seeked = bool(cap.set(cv2.CAP_PROP_POS_FRAMES, rng.randint(0, total - needed)))

        grabbed = 0
        failures = 0
        # Bound the loop so a broken stream that keeps returning junk can't spin forever.
        while len(frames) < max_frames and grabbed < needed * 4 + 50:
            ret, bgr = cap.read()
            if not ret or bgr is None or bgr.size == 0:
                if seeked and not frames:
                    # Some containers (e.g. VFR .mov) report a bogus frame count, so
                    # the random seek lands past the end. Retry from the start once.
                    seeked = False
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    continue
                failures += 1
                if failures > 3 or not frames:
                    break
                continue
            if grabbed % step == 0:
                if bgr.ndim == 2:
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_GRAY2RGB)
                elif bgr.shape[2] == 4:
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGRA2RGB)
                else:
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                if manual_rotation:
                    rgb = cv2.rotate(rgb, _CV2_ROTATIONS[manual_rotation])
                img = Image.fromarray(rgb)
                img.thumbnail((720, 720), Image.Resampling.BILINEAR)
                frames.append(img)
            grabbed += 1
    except Exception:
        return []
    finally:
        # Release before unlinking: on Windows the open capture locks the temp file.
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return frames


def _decode_photo(raw: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(raw))
    # JPEG fast path: let libjpeg decode at a reduced scale instead of full 12-48MP.
    img.draft("RGB", (2160, 2160))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, "#FFFFFF")
        bg.paste(img, mask=img.getchannel("A"))
        img = bg
    else:
        img = img.convert("RGB")
    img.thumbnail((1080, 1080), Image.Resampling.LANCZOS)
    return img


def load_media_from_zip(zip_path: str, include_videos: bool = True, progress_cb=None, cancel_event: threading.Event | None = None, seed: int = 0):
    allowed_exts = IMAGE_EXTS + (VIDEO_EXTS if include_videos else ())
    media_items, photo_count, video_count = [], 0, 0
    clip_rng = random.Random(seed)

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile:
        raise ValueError("That file isn't a valid ZIP archive (it may be incomplete or corrupt).")
    except OSError as exc:
        raise ValueError(f"Could not open the ZIP file: {exc}")

    with zf:
        entries = [
            info for info in zf.infolist()
            if not info.is_dir()
            and "__MACOSX" not in info.filename
            and not os.path.basename(info.filename).startswith(".")
            and info.filename.lower().endswith(allowed_exts)
        ]
        if not entries:
            raise ValueError("No supported photos or videos found inside that ZIP file.")

        total = len(entries)
        for idx, info in enumerate(sorted(entries, key=lambda i: i.filename)):
            if cancel_event is not None and cancel_event.is_set():
                raise RenderCancelled()
            ext = os.path.splitext(info.filename)[1].lower()
            try:
                if info.file_size > MAX_ENTRY_BYTES:
                    raise ValueError("entry too large")
                raw = zf.read(info)
                if ext in IMAGE_EXTS:
                    media_items.append([_decode_photo(raw)])
                    photo_count += 1
                elif ext in VIDEO_EXTS and include_videos:
                    v_frames = extract_video_frames(raw, ext, max_frames=24, rng=clip_rng)
                    if v_frames:
                        media_items.append(v_frames)
                        video_count += 1
            except Exception:
                # Corrupt / encrypted / unsupported entry: skip it and keep going.
                pass
            finally:
                raw = None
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
def _ffmpeg_install_hint() -> str:
    if sys.platform == "win32":
        return "winget install Gyan.FFmpeg (then restart your terminal)"
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    return "sudo apt install ffmpeg (or your distro's equivalent)"


def render_recap_video(cfg: dict, status_cb, progress_cb, cancel_event: threading.Event):
    """Render the recap. Returns True on success, False if cancelled."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError(f"FFmpeg not found on PATH. Install it with: {_ffmpeg_install_hint()}")

    out_dir = os.path.dirname(os.path.abspath(cfg["output_path"]))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    status_cb("Unpacking photos & videos from ZIP...")
    try:
        media_items, p_cnt, v_cnt = load_media_from_zip(
            cfg["zip_path"],
            include_videos=cfg["include_videos"],
            progress_cb=lambda cur, tot: progress_cb((cur / tot) * 25.0),
            cancel_event=cancel_event,
            seed=cfg["seed"],
        )
    except RenderCancelled:
        return False
    if cancel_event.is_set():
        return False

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
        ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(FPS),
        "-i", "-",
    ]
    has_audio = bool(cfg["audio_path"] and os.path.exists(cfg["audio_path"]))
    if has_audio:
        if cfg["audio_start"] > 0:
            cmd += ["-ss", f"{cfg['audio_start']:.3f}"]
        cmd += ["-i", cfg["audio_path"]]

    cmd += ["-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "1:a:0?"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "fast",
            "-movflags", "+faststart"]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-t", f"{duration:.3f}", cfg["output_path"]]

    with tempfile.TemporaryFile() as stderr_file:
        popen_kwargs = {"stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL, "stderr": stderr_file}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **popen_kwargs)
        cancelled = False
        pipe_broken = False

        try:
            for frame_idx in range(total_frames):
                if cancel_event.is_set():
                    cancelled = True
                    break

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

                try:
                    proc.stdin.write(canvas.tobytes())
                except (BrokenPipeError, OSError):
                    # FFmpeg exited early (bad audio file, unwritable path, ...).
                    # Its stderr is reported below.
                    pipe_broken = True
                    break

                if frame_idx % 5 == 0 or frame_idx == total_frames - 1:
                    pct = 25.0 + ((frame_idx + 1) / total_frames) * 75.0
                    progress_cb(pct)
                    status_cb(f"Rendering frame {frame_idx + 1} / {total_frames}  ({p_cnt} pics, {v_cnt} vids)")
        except BaseException:
            cancelled = True  # Unexpected Python error: kill FFmpeg, drop the partial file.
            raise
        finally:
            if cancelled:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                if proc.stdin:
                    proc.stdin.close()
            except (BrokenPipeError, OSError):
                pipe_broken = True
            try:
                proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if cancelled:
                _remove_quietly(cfg["output_path"])

        if cancelled:
            return False
        if pipe_broken or proc.returncode != 0:
            stderr_file.seek(0)
            err_txt = stderr_file.read().decode(errors="ignore").strip()
            _remove_quietly(cfg["output_path"])
            raise RuntimeError(f"FFmpeg error (exit code {proc.returncode}):\n{err_txt[-800:] or 'no details'}")
    return True


def _remove_quietly(path: str):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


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
    # Force UTF-8 so non-ASCII paths (e.g. "Café 2026.zip") survive the round trip
    # on Windows, where the default console code page would mangle or crash on them.
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    kwargs = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "env": env}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    res = subprocess.run([sys.executable, "-c", script], **kwargs)
    if res.returncode != 0:
        detail = (res.stderr or "").strip().splitlines()
        hint = detail[-1] if detail else f"exit code {res.returncode}"
        if "tkinter" in (res.stderr or "").lower():
            hint += " (install Tk for Python, e.g. 'sudo apt install python3-tk', or paste the path manually)"
        raise RuntimeError(hint)
    return res.stdout.strip()


def _clean_text(value, default: str, max_len: int = 80) -> str:
    if value is None:
        return default
    return str(value).replace("\r", " ").replace("\n", " ")[:max_len]


def _build_render_config(raw_cfg: dict) -> dict:
    """Validate the UI payload. Raises ValueError with a user-facing message."""
    zip_path = str(raw_cfg.get("zip_path") or "").strip().strip('"')
    out_path = str(raw_cfg.get("output_path") or "").strip().strip('"')
    audio_path = str(raw_cfg.get("audio_path") or "").strip().strip('"') or None
    font_path = str(raw_cfg.get("font_path") or "").strip().strip('"') or None

    if not zip_path or not os.path.isfile(zip_path):
        raise ValueError("Please select a valid .zip file containing your media.")
    if not out_path:
        raise ValueError("Please choose where to save the output .mp4.")
    out_path = os.path.abspath(os.path.expanduser(out_path))
    if os.path.isdir(out_path):
        out_path = os.path.join(out_path, "year_recap.mp4")
    if not os.path.splitext(out_path)[1]:
        out_path += ".mp4"
    if audio_path and not os.path.isfile(audio_path):
        raise ValueError(f"Audio file not found:\n{audio_path}")
    if font_path and not os.path.isfile(font_path):
        raise ValueError(f"Font file not found:\n{font_path}")
    for p in (zip_path, audio_path):
        if p and os.path.normcase(os.path.abspath(p)) == os.path.normcase(out_path):
            raise ValueError("The output path would overwrite one of your input files.")

    try:
        bpm = float(raw_cfg.get("bpm", DEFAULTS["bpm"]))
        if bpm != bpm:  # NaN
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("BPM must be a number between 40 and 240.")
    bpm = max(40.0, min(240.0, bpm))

    try:
        seed = int(float(raw_cfg.get("seed", DEFAULTS["seed"])))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Shuffle seed must be a whole number.")

    try:
        cycles = max(1, min(6, int(raw_cfg.get("cycles", DEFAULTS["cycles"]))))
        fps = int(raw_cfg.get("fps", DEFAULTS["fps"]))
    except (TypeError, ValueError):
        raise ValueError("Cycles and FPS must be whole numbers.")
    if fps not in ALLOWED_FPS:
        fps = DEFAULTS["fps"]

    audio_start = parse_time_to_seconds(raw_cfg.get("audio_start", DEFAULTS["audio_start"]))

    cfg = {
        "zip_path": zip_path,
        "include_videos": bool(raw_cfg.get("include_videos", True)),
        "audio_path": audio_path,
        "audio_start": audio_start,
        "output_path": out_path,
        "font_path": font_path,
        "bpm": bpm,
        "cycles": cycles,
        "fps": fps,
        "seed": seed,
    }
    for key in ("intro_text", "center_text", "flash_1", "flash_2", "outro_text",
                "signature", "header_left", "header_right", "year_footer"):
        cfg[key] = _clean_text(raw_cfg.get(key), DEFAULTS[key])
    return cfg


_RENDER_THREAD: threading.Thread | None = None
_SESSION_TOKEN = secrets.token_urlsafe(24)


class StudioHandler(BaseHTTPRequestHandler):
    server_version = "RecapStudio/1.0"

    def log_message(self, format, *args):
        pass  # Keep terminal clean

    def _send_json(self, data: dict, code: int = 200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 1_000_000:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _host_ok(self) -> bool:
        # Blocks DNS-rebinding: only accept requests addressed to our loopback port.
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _api_authorized(self) -> bool:
        # Custom header => cross-origin pages can't call the API without a CORS
        # preflight, which this server never approves.
        return self._host_ok() and secrets.compare_digest(
            self.headers.get("X-Studio-Token", ""), _SESSION_TOKEN
        )

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self._host_ok():
            self.send_error(403)
            return
        if path == "/":
            body = LIQUID_GLASS_HTML.replace("__STUDIO_TOKEN__", _SESSION_TOKEN).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif not self._api_authorized():
            self.send_error(403)
        elif path == "/api/defaults":
            self._send_json({
                "output_path": get_default_output_path(),
                "cv2_supported": CV2_SUPPORTED,
                "heif_supported": HEIF_SUPPORTED,
                "ffmpeg_found": bool(shutil.which("ffmpeg")),
            })
        elif path == "/api/status":
            with _STATE_LOCK:
                self._send_json(dict(_RENDER_STATE))
        else:
            self.send_error(404)

    def do_POST(self):
        global _RENDER_THREAD
        path = urlsplit(self.path).path
        if not self._api_authorized():
            self.send_error(403)
            return

        if path == "/api/pick":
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

        elif path == "/api/render":
            with _STATE_LOCK:
                busy = _RENDER_STATE["running"]
            if busy:
                self._send_json({"ok": False, "error": "A render is already in progress."})
                return
            try:
                cfg = _build_render_config(self._read_json())
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)})
                return

            out_path = cfg["output_path"]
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
                    finished = render_recap_video(
                        cfg,
                        status_cb=lambda m: _set_state(status=m),
                        progress_cb=lambda p: _set_state(progress=p),
                        cancel_event=_CANCEL_EVENT,
                    )
                    if not finished:
                        _set_state(running=False, progress=0.0, status="Render cancelled.", cancelled=True)
                    else:
                        _set_state(running=False, progress=100.0, status=f"Done! Saved to {out_path}", done_path=out_path)
                except MemoryError:
                    _set_state(running=False, status="Error during render.",
                               error="Ran out of memory. Try turning off video clips or splitting the ZIP.")
                except Exception as exc:
                    _set_state(running=False, status="Error during render.", error=str(exc) or exc.__class__.__name__)

            _RENDER_THREAD = threading.Thread(target=worker, name="recap-render", daemon=True)
            _RENDER_THREAD.start()
            self._send_json({"ok": True, "output_path": out_path})

        elif path == "/api/cancel":
            with _STATE_LOCK:
                running = _RENDER_STATE["running"]
            if running:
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
    overflow-y: auto;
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
      <div class="pill-badge" id="estBadge">⏱ ~18.3s • 41.5 beats</div>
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
            <input type="number" id="bpm" class="mono" value="136" min="40" max="240" step="any" oninput="updateEst()" />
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
            <input type="text" id="signature" class="mono" value="with love - your name" />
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
  const TOKEN = '__STUDIO_TOKEN__';
  let pollTimer = null;

  function api(path, body) {
    const opts = { headers: { 'X-Studio-Token': TOKEN } };
    if (body !== undefined) {
      opts.method = 'POST';
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(res => {
      if (!res.ok && res.status !== 400 && res.status !== 500) throw new Error('HTTP ' + res.status);
      return res.json();
    });
  }

  async function initDefaults() {
    updateEst();
    try {
      const defs = await api('/api/defaults');
      document.getElementById('outputPath').value = defs.output_path;
      if (!defs.ffmpeg_found) {
        document.getElementById('statusText').textContent = '⚠ FFmpeg not found on PATH — install it before rendering.';
      }
      if (!defs.cv2_supported) {
        const t = document.getElementById('includeVideos');
        t.checked = false;
        t.disabled = true;
      }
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
    let bpm = parseFloat(document.getElementById('bpm').value);
    if (!isFinite(bpm)) bpm = 136;
    bpm = Math.max(40, Math.min(240, bpm));
    const beats = 3 + state.cycles * 15 + 4 + 4.5;
    const sec = (beats * (60 / bpm)).toFixed(1);
    document.getElementById('estBadge').textContent = `⏱ ~${sec}s • ${beats} beats`;
  }

  async function pick(kind) {
    try {
      const data = await api('/api/pick', { kind });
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
      const data = await api('/api/render', cfg);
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
    document.getElementById('cancelBtn').disabled = true;
    document.getElementById('statusText').textContent = 'Cancelling...';
    try {
      await api('/api/cancel', {});
    } catch (e) {
      console.error(e);
    }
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
        const st = await api('/api/status');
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
    }, 250);
  }
</script>
</body>
</html>
"""


def _shutdown_render(timeout: float = 10.0):
    """Cancel any in-flight render so FFmpeg is terminated and partial files removed."""
    _CANCEL_EVENT.set()
    thread = _RENDER_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout)


def main():
    # Bind to loopback only, on a random free port: the API is never exposed to the network.
    server = ThreadingHTTPServer(("127.0.0.1", 0), StudioHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    server_thread = threading.Thread(target=server.serve_forever, name="recap-http", daemon=True)
    server_thread.start()

    try:
        if WEBVIEW_SUPPORTED:
            webview.create_window(
                "Editorial Recap Studio",
                url=url,
                width=980,
                height=690,
                min_size=(920, 660),
                background_color="#090A12",
            )
            webview.start()
        else:
            print("pywebview is not installed — opening the studio in your browser instead.")
            print(f"  {url}\nPress Ctrl+C here to quit.")
            webbrowser.open(url)
            while server_thread.is_alive():
                server_thread.join(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown_render()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
