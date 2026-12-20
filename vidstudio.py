"""
VidStudio - a multi-clip video editor for YouTube creators
Stack: Python 3.10+, PySide6 (UI / preview / timeline), FFmpeg (export)

Features
  * Open a video, add more videos, split / delete / duplicate / re-order clips
  * Per-clip speed (0.1x - 8x), trim, colour effects, fade in / out
  * Mark In / Out on the timeline -> speed up / slow down / delete just that range
  * Text, image and shape overlays (drag them in the preview to position them)
  * Background music with volume, start offset and looping
  * Undo / Redo, save / load project, export MP4 (1080p, 720p, Shorts ...)
  * YouTube Short editor (shorts_studio.py): vertical / square / horizontal frame,
    crop or blurred-background reframing, Shorts length limit tools
"""
import sys
import os
import re
import json
import copy
import shutil
import tempfile
import subprocess
from collections import deque
from dataclasses import dataclass, asdict

from PySide6.QtCore import Qt, QUrl, QRect, QRectF, QSizeF, QThread, Signal
from PySide6.QtGui import (QAction, QColor, QFont, QFontMetrics, QImage, QPainter, QPen,
                           QBrush, QPainterPath, QKeySequence, QPixmap, QPolygonF)
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QSplitter,
    QToolBar, QPushButton, QLabel, QTabWidget, QScrollArea, QDoubleSpinBox, QSpinBox,
    QComboBox, QListWidget, QFileDialog, QMessageBox, QInputDialog, QDialog,
    QDialogButtonBox, QPlainTextEdit, QFontComboBox, QCheckBox, QLineEdit, QGroupBox,
    QColorDialog, QProgressDialog, QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QAbstractSpinBox, QTextBrowser, QMenu)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VIDEO_FILTER = "Video files (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.flv *.wmv);;All files (*.*)"
AUDIO_FILTER = "Audio files (*.mp3 *.wav *.m4a *.aac *.ogg *.flac *.wma);;All files (*.*)"
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif);;All files (*.*)"


# ----------------------------------------------------------------------------
# FFmpeg helpers
# ----------------------------------------------------------------------------
def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def probe(path):
    """Read duration / size / audio presence of a media file using ffmpeg."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", path], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
    txt = p.stderr or ""
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    w = h = 0
    for line in txt.splitlines():
        if "Video:" in line and "attached pic" not in line:
            mm = re.search(r",\s*(\d{2,5})x(\d{2,5})", line)
            if mm:
                w, h = int(mm[1]), int(mm[2])
                break
    rot = re.search(r"rotation of (-?[\d.]+) degrees", txt)
    if rot and abs(round(float(rot[1]))) % 180 == 90:
        w, h = h, w
    return {"duration": dur, "w": w, "h": h, "audio": "Audio:" in txt}


def atempo_chain(s):
    parts = []
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    parts.append(f"atempo={s:.5f}")
    return ",".join(parts)


EFFECTS = {
    "None": "",
    "Black & White": "hue=s=0",
    "Sepia": "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131:0",
    "Vivid": "eq=saturation=1.5:contrast=1.1",
    "Warm": "colorbalance=rs=.15:bs=-.15",
    "Cool": "colorbalance=rs=-.15:bs=.15",
    "Blur": "gblur=sigma=8",
    "Negative": "negate",
    "Mirror": "hflip",
    "Vignette": "vignette",
    "Fade In": None,
    "Fade Out": None,
}


def effect_filter(name, dur):
    if name == "Fade In":
        return f"fade=t=in:st=0:d={min(1.0, dur / 2):.2f}"
    if name == "Fade Out":
        d = min(1.0, dur / 2)
        return f"fade=t=out:st={max(0.0, dur - d):.2f}:d={d:.2f}"
    return EFFECTS.get(name) or ""


# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------
@dataclass
class Clip:
    path: str
    start: float
    end: float
    speed: float = 1.0
    effect: str = "None"
    src_dur: float = 0.0
    audio: bool = True
    w: int = 0
    h: int = 0
    pan: float = 50.0           # Shorts: crop position 0 = left ... 100 = right

    @property
    def length(self):
        return (self.end - self.start) / self.speed


@dataclass
class Overlay:
    kind: str = "text"          # text | image | shape
    start: float = 0.0
    end: float = 3.0
    x: float = 50.0             # 0-100 % of free space
    y: float = 50.0
    size: float = 8.0           # text: % of video height; image/shape: % of video width
    text: str = "Your text"
    font: str = "Segoe UI"
    color: str = "#ffffff"
    bg: bool = False
    path: str = ""
    shape: str = "Rectangle"
    filled: bool = True
    opacity: float = 1.0


@dataclass
class Music:
    path: str
    volume: float = 0.6
    loop: bool = True
    offset: float = 0.0
    dur: float = 0.0


class Project:
    def __init__(self):
        self.clips = []
        self.overlays = []
        self.music = None
        self.orig_vol = 1.0

    def total(self):
        return sum(c.length for c in self.clips)

    def starts(self):
        out, acc = [], 0.0
        for c in self.clips:
            out.append(acc)
            acc += c.length
        return out

    def locate(self, t):
        """timeline time -> (clip index, source time, clip timeline start)"""
        acc = 0.0
        for i, c in enumerate(self.clips):
            if t < acc + c.length or i == len(self.clips) - 1:
                local = max(0.0, min(t - acc, c.length))
                return i, c.start + local * c.speed, acc
            acc += c.length
        return -1, 0.0, 0.0

    def split_at(self, t):
        i, src_t, t0 = self.locate(t)
        if i < 0:
            return False
        c = self.clips[i]
        if src_t - c.start < 0.05 or c.end - src_t < 0.05:
            return False
        a, b = copy.copy(c), copy.copy(c)
        a.end = src_t
        b.start = src_t
        self.clips[i:i + 1] = [a, b]
        return True

    def snapshot(self):
        return copy.deepcopy((self.clips, self.overlays, self.music, self.orig_vol))

    def restore(self, s):
        self.clips, self.overlays, self.music, self.orig_vol = copy.deepcopy(s)

    def to_json(self):
        return json.dumps({"clips": [asdict(c) for c in self.clips],
                           "overlays": [asdict(o) for o in self.overlays],
                           "music": asdict(self.music) if self.music else None,
                           "orig_vol": self.orig_vol}, indent=2)

    def from_json(self, txt):
        d = json.loads(txt)
        self.clips = [Clip(**c) for c in d["clips"]]
        self.overlays = [Overlay(**o) for o in d["overlays"]]
        self.music = Music(**d["music"]) if d.get("music") else None
        self.orig_vol = d.get("orig_vol", 1.0)


def fmt(t):
    t = max(0.0, t)
    m = int(t // 60)
    return f"{m:02d}:{t - m * 60:04.1f}"


# ----------------------------------------------------------------------------
# Overlay rendering (text / image / shape -> transparent QImage)
# Used both for the live preview and for the exported video, so they match.
# ----------------------------------------------------------------------------
SHAPES = ["Rectangle", "Rounded Box", "Ellipse", "Triangle", "Star", "Arrow", "Underline Bar"]
FMT = QImage.Format.Format_ARGB32_Premultiplied


def shape_path(name, w, h):
    p = QPainterPath()
    if name == "Rectangle" or name == "Underline Bar":
        p.addRect(0, 0, w, h)
    elif name == "Rounded Box":
        p.addRoundedRect(0, 0, w, h, min(w, h) * 0.2, min(w, h) * 0.2)
    elif name == "Ellipse":
        p.addEllipse(0, 0, w, h)
    elif name == "Triangle":
        p.addPolygon(QPolygonF([QPointF(w / 2, 0), QPointF(w, h), QPointF(0, h)]))
        p.closeSubpath()
    elif name == "Star":
        import math
        cx, cy, R = w / 2, h / 2, min(w, h) / 2
        pts = []
        for k in range(10):
            r = R if k % 2 == 0 else R * 0.4
            a = -math.pi / 2 + k * math.pi / 5
            pts.append(QPointF(cx + r * math.cos(a), cy + r * math.sin(a)))
        p.addPolygon(QPolygonF(pts))
        p.closeSubpath()
    elif name == "Arrow":
        pts = [(0, .3), (.6, .3), (.6, 0), (1, .5), (.6, 1), (.6, .7), (0, .7)]
        p.addPolygon(QPolygonF([QPointF(a * w, b * h) for a, b in pts]))
        p.closeSubpath()
    return p


def render_overlay(ov, W, H):
    """Return a QImage for the overlay, sized relative to a W x H video frame."""
    if ov.kind == "text":
        px = max(8, int(H * ov.size / 100))
        font = QFont(ov.font)
        font.setPixelSize(px)
        font.setBold(True)
        fm = QFontMetrics(font)
        text = ov.text or " "
        flags = Qt.AlignmentFlag.AlignCenter
        r = fm.boundingRect(QRect(0, 0, 20000, 20000), flags, text)
        pad = int(px * 0.35)
        w, h = r.width() + pad * 2, r.height() + pad * 2
        img = QImage(w, h, FMT)
        img.fill(0)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setOpacity(ov.opacity)
        if ov.bg:
            p.setBrush(QColor(0, 0, 0, 160))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(0, 0, w, h, pad * 0.6, pad * 0.6)
        p.setFont(font)
        rect = QRect(pad, pad, r.width(), r.height())
        if not ov.bg:
            o = max(1, px // 18)
            p.setPen(QColor(0, 0, 0, 180))
            p.drawText(rect.translated(o, o), flags, text)
        p.setPen(QColor(ov.color))
        p.drawText(rect, flags, text)
        p.end()
        return img

    if ov.kind == "image":
        src = QImage(ov.path)
        if src.isNull():
            return None
        img = src.scaledToWidth(max(8, int(W * ov.size / 100)), Qt.TransformationMode.SmoothTransformation)
        out = QImage(img.size(), FMT)
        out.fill(0)
        p = QPainter(out)
        p.setOpacity(ov.opacity)
        p.drawImage(0, 0, img)
        p.end()
        return out

    # shape
    w = max(10, int(W * ov.size / 100))
    h = {"Rectangle": int(w * 0.6), "Arrow": int(w * 0.6), "Underline Bar": max(4, int(w * 0.06))}.get(ov.shape, w)
    lw = max(3, int(w * 0.02))
    m = lw
    img = QImage(w + 2 * m, h + 2 * m, FMT)
    img.fill(0)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setOpacity(ov.opacity)
    p.translate(m, m)
    path = shape_path(ov.shape, w, h)
    if ov.filled or ov.shape == "Underline Bar":
        p.setBrush(QColor(ov.color))
        p.setPen(Qt.PenStyle.NoPen)
    else:
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(ov.color), lw))
    p.drawPath(path)
    p.end()
    return img


# ----------------------------------------------------------------------------
# Export
# ----------------------------------------------------------------------------
RESOLUTIONS = {
    "Same as source": None,
    "1080p  (1920x1080)": (1920, 1080),
    "720p  (1280x720)": (1280, 720),
    "480p  (854x480)": (854, 480),
    "YouTube Shorts / Reels  (1080x1920)": (1080, 1920),
    "Square  (1080x1080)": (1080, 1080),
}


def build_command(proj, W, H, fps, crf, out_path, ov_files):
    """Build the full ffmpeg command. ov_files = [(Overlay, png_path, img_w, img_h)]"""
    cmd = [ffmpeg_exe(), "-y", "-hide_banner"]
    n = len(proj.clips)
    for c in proj.clips:
        cmd += ["-i", c.path]
    idx = n
    mus_idx = None
    m = proj.music
    if m:
        if m.loop:
            cmd += ["-stream_loop", "-1"]
        cmd += ["-i", m.path]
        mus_idx = idx
        idx += 1
    ov_idx = []
    for _, png, _, _ in ov_files:
        cmd += ["-i", png]
        ov_idx.append(idx)
        idx += 1

    f = []
    for i, c in enumerate(proj.clips):
        dur = c.length
        fx = effect_filter(c.effect, dur)
        fx = ("," + fx) if fx else ""
        f.append(f"[{i}:v:0]trim=start={c.start:.3f}:end={c.end:.3f},setpts=(PTS-STARTPTS)/{c.speed:.5f},"
                 f"fps={fps},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                 f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1{fx}[v{i}]")
        if c.audio:
            f.append(f"[{i}:a:0]atrim=start={c.start:.3f}:end={c.end:.3f},asetpts=PTS-STARTPTS,"
                     f"{atempo_chain(c.speed)},aresample=44100,"
                     f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
        else:
            f.append(f"anullsrc=r=44100:cl=stereo,atrim=duration={dur:.3f},asetpts=PTS-STARTPTS[a{i}]")
    f.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vc][ac]")

    cur = "vc"
    for k, ((ov, _, iw, ih), ii) in enumerate(zip(ov_files, ov_idx)):
        x = int((W - iw) * ov.x / 100)
        y = int((H - ih) * ov.y / 100)
        f.append(f"[{ii}:v]format=rgba[o{k}]")
        f.append(f"[{cur}][o{k}]overlay=x={x}:y={y}:enable='between(t,{ov.start:.3f},{ov.end:.3f})'[vo{k}]")
        cur = f"vo{k}"
    f.append(f"[{cur}]format=yuv420p[vout]")

    f.append(f"[ac]volume={proj.orig_vol:.3f}[ao]")
    if m:
        delay = f",adelay={int(m.offset * 1000)}|{int(m.offset * 1000)}" if m.offset > 0 else ""
        f.append(f"[{mus_idx}:a]volume={m.volume:.3f}{delay},aresample=44100[mu]")
        f.append("[ao][mu]amix=inputs=2:duration=first:dropout_transition=0[am]")
        f.append("[am]volume=2,alimiter=limit=0.95[aout]")
    else:
        f.append("[ao]anull[aout]")

    cmd += ["-filter_complex", ";".join(f), "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-r", str(fps),
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats", out_path]
    return cmd


class ExportWorker(QThread):
    progress = Signal(float)
    done = Signal(bool, str)

    def __init__(self, cmd, total):
        super().__init__()
        self.cmd, self.total = cmd, max(total, 0.01)
        self.proc = None
        self._cancel = False

    def cancel(self):
        self._cancel = True
        if self.proc:
            try:
                self.proc.kill()
            except Exception:
                pass

    def run(self):
        try:
            self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, encoding="utf-8", errors="replace",
                                         creationflags=NOWIN)
            tail = deque(maxlen=25)
            for line in self.proc.stdout:
                line = line.strip()
                if line.startswith("out_time_ms="):
                    try:
                        self.progress.emit(min(1.0, int(line.split("=")[1]) / 1e6 / self.total))
                    except ValueError:
                        pass
                else:
                    tail.append(line)
            rc = self.proc.wait()
            if self._cancel:
                self.done.emit(False, "Cancelled")
            elif rc == 0:
                self.done.emit(True, "")
            else:
                self.done.emit(False, "\n".join(tail))
        except Exception as e:
            self.done.emit(False, str(e))


# ----------------------------------------------------------------------------
# Dialogs
# ----------------------------------------------------------------------------
class OverlayDialog(QDialog):
    def __init__(self, ov, parent=None):
        super().__init__(parent)
        self.ov = copy.deepcopy(ov)
        self.setWindowTitle({"text": "Text", "image": "Image", "shape": "Shape"}[ov.kind] + " overlay")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)

        # --- text group
        self.g_text = QGroupBox("Text")
        f = QFormLayout(self.g_text)
        self.t_text = QPlainTextEdit(ov.text)
        self.t_text.setFixedHeight(70)
        self.t_font = QFontComboBox()
        self.t_font.setCurrentFont(QFont(ov.font))
        self.t_bg = QCheckBox("Dark box behind text")
        self.t_bg.setChecked(ov.bg)
        f.addRow("Text", self.t_text)
        f.addRow("Font", self.t_font)
        f.addRow("", self.t_bg)
        # --- image group
        self.g_img = QGroupBox("Image")
        f = QFormLayout(self.g_img)
        self.i_path = QLineEdit(ov.path)
        b = QPushButton("Browse...")
        b.clicked.connect(self.browse)
        row = QHBoxLayout()
        row.addWidget(self.i_path)
        row.addWidget(b)
        f.addRow("File", row)
        # --- shape group
        self.g_shape = QGroupBox("Shape")
        f = QFormLayout(self.g_shape)
        self.s_shape = QComboBox()
        self.s_shape.addItems(SHAPES)
        self.s_shape.setCurrentText(ov.shape)
        self.s_fill = QCheckBox("Filled (untick for outline / highlight box)")
        self.s_fill.setChecked(ov.filled)
        f.addRow("Shape", self.s_shape)
        f.addRow("", self.s_fill)

        self.g_text.setVisible(ov.kind == "text")
        self.g_img.setVisible(ov.kind == "image")
        self.g_shape.setVisible(ov.kind == "shape")
        for g in (self.g_text, self.g_img, self.g_shape):
            lay.addWidget(g)

        # --- common
        common = QGroupBox("Appearance & timing")
        f = QFormLayout(common)
        self.color = ov.color
        self.btn_color = QPushButton()
        self.btn_color.clicked.connect(self.pick_color)
        self.paint_color()
        self.size = self.spin(1, 100, ov.size, 1, " %")
        self.x = self.spin(0, 100, ov.x, 1, " %")
        self.y = self.spin(0, 100, ov.y, 1, " %")
        self.opac = self.spin(10, 100, ov.opacity * 100, 5, " %")
        self.start = self.spin(0, 99999, ov.start, 0.1, " s")
        self.end = self.spin(0, 99999, ov.end, 0.1, " s")
        if ov.kind != "image":
            f.addRow("Colour", self.btn_color)
        f.addRow("Size (text: % of height, others: % of width)", self.size)
        f.addRow("Position X (0 = left, 100 = right)", self.x)
        f.addRow("Position Y (0 = top, 100 = bottom)", self.y)
        f.addRow("Opacity", self.opac)
        f.addRow("Appears at", self.start)
        f.addRow("Disappears at", self.end)
        lay.addWidget(common)
        lay.addWidget(QLabel("Tip: after adding, you can also drag the overlay in the preview."))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.check)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    @staticmethod
    def spin(lo, hi, val, step, suffix):
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setDecimals(2 if step < 1 else 0)
        s.setSingleStep(step)
        s.setSuffix(suffix)
        s.setValue(val)
        return s

    def paint_color(self):
        self.btn_color.setText(self.color)
        self.btn_color.setStyleSheet(f"background:{self.color}; color:{'#000' if QColor(self.color).lightness() > 128 else '#fff'};")

    def pick_color(self):
        c = QColorDialog.getColor(QColor(self.color), self)
        if c.isValid():
            self.color = c.name()
            self.paint_color()

    def browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "Choose image", "", IMAGE_FILTER)
        if p:
            self.i_path.setText(p)

    def check(self):
        if self.ov.kind == "image" and QImage(self.i_path.text()).isNull():
            QMessageBox.warning(self, "Image", "Please choose a valid image file.")
            return
        if self.end.value() <= self.start.value():
            QMessageBox.warning(self, "Timing", "'Disappears at' must be later than 'Appears at'.")
            return
        self.accept()

    def result_overlay(self):
        o = self.ov
        o.text = self.t_text.toPlainText()
        o.font = self.t_font.currentFont().family()
        o.bg = self.t_bg.isChecked()
        o.path = self.i_path.text()
        o.shape = self.s_shape.currentText()
        o.filled = self.s_fill.isChecked()
        o.color = self.color
        o.size, o.x, o.y = self.size.value(), self.x.value(), self.y.value()
        o.opacity = self.opac.value() / 100
        o.start, o.end = self.start.value(), self.end.value()
        return o


class ExportDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export video")
        f = QFormLayout(self)
        self.res = QComboBox()
        self.res.addItems(list(RESOLUTIONS))
        self.res.setCurrentIndex(1)
        self.fps = QComboBox()
        self.fps.addItems(["24", "25", "30", "50", "60"])
        self.fps.setCurrentText("30")
        self.q = QComboBox()
        self.q.addItems(["High (bigger file)", "Balanced", "Small file"])
        self.q.setCurrentIndex(1)
        f.addRow("Resolution", self.res)
        f.addRow("Frame rate", self.fps)
        f.addRow("Quality", self.q)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def values(self):
        return RESOLUTIONS[self.res.currentText()], int(self.fps.currentText()), [18, 22, 27][self.q.currentIndex()]


# ----------------------------------------------------------------------------
# Preview + Timeline widgets
# ----------------------------------------------------------------------------
class PreviewView(QGraphicsView):
    def __init__(self, scene):
        super().__init__(scene)
        self.setFrameShape(QGraphicsView.Shape.NoFrame)
        self.setBackgroundBrush(QBrush(QColor("#000000")))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)


class OverlayItem(QGraphicsPixmapItem):
    """Draggable overlay inside the preview."""

    def __init__(self, pm, ov, on_press, on_release):
        super().__init__(pm)
        self.ov, self.on_press, self.on_release = ov, on_press, on_release
        self.setFlag(QGraphicsPixmapItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsPixmapItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setZValue(10)

    def mousePressEvent(self, e):
        self.on_press()
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        super().mouseReleaseEvent(e)
        self.on_release(self)


CLIP_COLORS = ["#3b6ea8", "#a8573b", "#4f8f5b", "#8a4fa0", "#a08a2f", "#3b8f8f"]


class Timeline(QWidget):
    """Interactive multi-track timeline.

    Drag a clip           -> re-order it            Drag a clip edge   -> trim it
    Drag text/photo/shape -> move it in time        Drag its edges     -> change its duration
    Drag the music bar    -> change where it starts
    Right-click anything  -> context menu           Double-click       -> edit
    Edges snap to the playhead / other items (hold Alt to turn snapping off)
    """
    seekRequested = Signal(float)
    clipClicked = Signal(int)
    overlayClicked = Signal(int)
    RULER, CLIP_Y, CLIP_H, OV_Y, LANE = 26, 34, 58, 100, 22
    EDGE, SNAP_PX, MIN_LEN = 7, 8, 0.1

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.pps = 60.0
        self.pad = 10.0
        self.playhead = 0.0
        self.drag = None
        self.snap_t = None
        self.hint = None
        self._alt = False
        self._thumbs = {}
        self.setFixedHeight(232)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.fit()

    # ------------------------------------------------------------ geometry
    @property
    def MUS_Y(self):
        return self.OV_Y + 4 * self.LANE + 8

    def fit(self):
        pr = self.win.proj
        span = pr.total()
        for o in pr.overlays:
            span = max(span, o.end)
        if pr.music:
            span = max(span, pr.music.offset + (pr.music.dur if pr.music.dur else 0))
        self.setFixedWidth(int((span + self.pad) * self.pps))

    def fit_all(self):
        """Zoom so the whole project fits in the visible area."""
        vw = self.win.scroll.viewport().width()
        span = max(self.win.proj.total(), 1.0)
        self.pad = 1.0
        self.pps = max(5.0, min(800.0, (vw - 20) / (span + self.pad)))
        self.fit()
        self.update()

    def lanes(self):
        ovs = self.win.proj.overlays
        ends, res = [], {}
        for i in sorted(range(len(ovs)), key=lambda k: ovs[k].start):
            o = ovs[i]
            for l, e in enumerate(ends):
                if e <= o.start + 1e-6:
                    ends[l] = o.end
                    res[i] = l
                    break
            else:
                ends.append(o.end)
                res[i] = len(ends) - 1
        return {i: min(l, 3) for i, l in res.items()}

    def clip_rect(self, i):
        cl = self.win.proj.clips
        t0 = sum(c.length for c in cl[:i])
        return QRectF(t0 * self.pps, self.CLIP_Y, cl[i].length * self.pps, self.CLIP_H)

    def ov_rect(self, i, lanes):
        o = self.win.proj.overlays[i]
        return QRectF(o.start * self.pps, self.OV_Y + lanes[i] * self.LANE,
                      max(4.0, (o.end - o.start) * self.pps), self.LANE - 3)

    def music_rect(self):
        pr, m = self.win.proj, self.win.proj.music
        end = pr.total() if m.loop or not m.dur else min(pr.total(), m.offset + m.dur)
        return QRectF(m.offset * self.pps, self.MUS_Y, max(5, (end - m.offset) * self.pps), 24)

    def bounds(self):
        out, acc = [0.0], 0.0
        for c in self.win.proj.clips:
            acc += c.length
            out.append(acc)
        return out

    def part(self, r, x):
        e = min(self.EDGE, r.width() / 4)
        if x - r.left() < e:
            return "left"
        if r.right() - x < e:
            return "right"
        return "body"

    def hit(self, x, y):
        pr = self.win.proj
        pt = QPointF(x, y)
        if pr.music and self.music_rect().contains(pt):
            return ("music", 0, "body")
        lanes = self.lanes()
        for i in reversed(range(len(pr.overlays))):
            r = self.ov_rect(i, lanes)
            if r.adjusted(0, 0, 0, 3).contains(pt):
                return ("overlay", i, self.part(r, x))
        if self.CLIP_Y <= y <= self.CLIP_Y + self.CLIP_H:
            for i in range(len(pr.clips)):
                r = self.clip_rect(i)
                if r.left() <= x < r.right():
                    return ("clip", i, self.part(r, x))
        return None

    def snap(self, t, skip_ov=-1, bounds=None):
        self.snap_t = None
        if self._alt:
            return t
        win = self.win
        cands = [0.0, self.playhead] + list(bounds if bounds is not None else self.bounds())
        for k, o in enumerate(win.proj.overlays):
            if k != skip_ov:
                cands += [o.start, o.end]
        mk = win.marks()
        if mk:
            cands += list(mk)
        lim = getattr(win, "limit_s", 0)
        if lim:
            cands.append(lim)
        best = min(cands, key=lambda c: abs(c - t))
        if abs(best - t) <= self.SNAP_PX / self.pps:
            self.snap_t = best
            return best
        return t

    def thumb(self, path, size):
        key = (path, size)
        if key not in self._thumbs:
            img = QImage(path)
            self._thumbs[key] = None if img.isNull() else QPixmap.fromImage(
                img.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                           Qt.TransformationMode.SmoothTransformation).copy(0, 0, size, size))
        return self._thumbs[key]

    # --------------------------------------------------------------- paint
    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#1b1d23"))
        pr, pps, win = self.win.proj, self.pps, self.win
        fm = p.fontMetrics()
        # lane stripes
        p.fillRect(0, self.OV_Y - 2, self.width(), 4 * self.LANE + 2, QColor("#20232b"))
        p.fillRect(0, self.MUS_Y - 3, self.width(), 30, QColor("#1e2a28"))
        # ruler
        step = next((s for s in (0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600) if s * pps >= 70), 600)
        t = 0.0
        p.setPen(QColor("#8a8f9c"))
        while t * pps < self.width():
            x = int(t * pps)
            p.drawLine(x, self.RULER - 8, x, self.RULER)
            p.drawText(x + 3, self.RULER - 10, fmt(t))
            t += step
        p.drawLine(0, self.RULER, self.width(), self.RULER)
        d = self.drag if self.drag and self.drag.get("moved") else None
        # clips
        sources = {}
        for i, c in enumerate(pr.clips):
            col = QColor(CLIP_COLORS[sources.setdefault(c.path, len(sources)) % len(CLIP_COLORS)])
            r = self.clip_rect(i)
            ghosted = bool(d and d["kind"] == "clip" and d["part"] == "body" and d["i"] == i)
            if ghosted:
                col.setAlpha(90)
            p.fillRect(r, col)
            sel = i == win.sel_clip and win.sel_kind == "clip"
            p.setPen(QPen(QColor("#ffffff") if sel else QColor("#11131a"), 2 if sel else 1))
            p.drawRect(r.adjusted(1, 1, -1, -1))
            tags = []
            if abs(c.speed - 1) > 1e-6:
                tags.append(f"{c.speed:g}x")
            if c.effect != "None":
                tags.append(c.effect)
            p.setPen(QColor("#ffffff"))
            tr = r.adjusted(8, 4, -8, -4)
            p.drawText(tr, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop),
                       fm.elidedText(os.path.basename(c.path), Qt.TextElideMode.ElideRight, int(tr.width())))
            p.drawText(tr, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom),
                       fm.elidedText(f"{fmt(c.length)}  " + " | ".join(tags), Qt.TextElideMode.ElideRight, int(tr.width())))
            if sel:                                   # trim grips
                p.fillRect(QRectF(r.left() + 1, r.top() + 14, 4, r.height() - 28), QColor("#ffffff"))
                p.fillRect(QRectF(r.right() - 5, r.top() + 14, 4, r.height() - 28), QColor("#ffffff"))
        # overlays (text / photos / shapes)
        lanes = self.lanes()
        kc = {"text": "#c9893a", "image": "#9a5fc0", "shape": "#c05f7a"}
        ic = {"text": "T ", "image": "", "shape": "⬣ "}
        for i, o in enumerate(pr.overlays):
            r = self.ov_rect(i, lanes)
            p.fillRect(r, QColor(kc[o.kind]))
            x_text = 4
            if o.kind == "image" and r.width() > 36:
                th = self.thumb(o.path, int(self.LANE - 5))
                if th:
                    p.drawPixmap(int(r.left()) + 1, int(r.top()) + 1, th)
                    x_text = int(self.LANE - 2)
            sel = i == win.sel_ov and win.sel_kind == "overlay"
            if sel:
                p.setPen(QPen(QColor("#fff"), 2))
                p.drawRect(r)
                p.fillRect(QRectF(r.left(), r.top(), 3, r.height()), QColor("#fff"))
                p.fillRect(QRectF(r.right() - 3, r.top(), 3, r.height()), QColor("#fff"))
            p.setPen(QColor("#fff"))
            name = o.text.replace("\n", " ") if o.kind == "text" else (os.path.basename(o.path) if o.kind == "image" else o.shape)
            p.drawText(r.adjusted(x_text, 0, -2, 0), int(Qt.AlignmentFlag.AlignVCenter),
                       fm.elidedText(ic[o.kind] + name, Qt.TextElideMode.ElideRight, int(max(10, r.width() - x_text - 4))))
        # music
        if pr.music:
            r = self.music_rect()
            p.fillRect(r, QColor("#2f8f7a"))
            if win.sel_kind == "music":
                p.setPen(QPen(QColor("#fff"), 2))
                p.drawRect(r)
            p.setPen(QColor("#fff"))
            p.drawText(r.adjusted(6, 0, -2, 0), int(Qt.AlignmentFlag.AlignVCenter),
                       fm.elidedText("♪ " + os.path.basename(pr.music.path), Qt.TextElideMode.ElideRight,
                                     int(max(10, r.width() - 8))))
        # marks
        mk = win.marks()
        if mk:
            r = QRectF(mk[0] * pps, 0, (mk[1] - mk[0]) * pps, self.height())
            p.fillRect(r, QColor(255, 220, 0, 40))
            p.setPen(QPen(QColor("#ffd400"), 1, Qt.PenStyle.DashLine))
            p.drawLine(int(r.left()), 0, int(r.left()), self.height())
            p.drawLine(int(r.right()), 0, int(r.right()), self.height())
        elif win.mark_in is not None or win.mark_out is not None:
            x = int((win.mark_in if win.mark_in is not None else win.mark_out) * pps)
            p.setPen(QPen(QColor("#ffd400"), 1, Qt.PenStyle.DashLine))
            p.drawLine(x, 0, x, self.height())
        # re-order ghost + drop marker
        if d and d["kind"] == "clip" and d["part"] == "body":
            c = pr.clips[d["i"]]
            g = QRectF(d["gx"], self.CLIP_Y, c.length * pps, self.CLIP_H)
            p.fillRect(g, QColor(255, 255, 255, 60))
            p.setPen(QPen(QColor("#ffffff"), 1, Qt.PenStyle.DashLine))
            p.drawRect(g)
            others = [cl for k, cl in enumerate(pr.clips) if k != d["i"]]
            dx = int(sum(cl.length for cl in others[:d["target"]]) * pps)
            p.setPen(QPen(QColor("#00e5ff"), 3))
            p.drawLine(dx, self.CLIP_Y - 4, dx, self.CLIP_Y + self.CLIP_H + 4)
        # snap guide
        if self.snap_t is not None:
            x = int(self.snap_t * pps)
            p.setPen(QPen(QColor("#00e5ff"), 1))
            p.drawLine(x, 0, x, self.height())
        # playhead
        x = int(self.playhead * pps)
        p.setPen(QPen(QColor("#ff3b3b"), 2))
        p.drawLine(x, 0, x, self.height())
        p.setBrush(QColor("#ff3b3b"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPolygon(QPolygonF([QPointF(x - 6, 0), QPointF(x + 6, 0), QPointF(x, 10)]))
        # drag hint
        if self.hint and d:
            hx, text = self.hint
            w = fm.horizontalAdvance(text) + 12
            p.setBrush(QColor(0, 0, 0, 200))
            p.drawRoundedRect(QRectF(hx + 12, self.RULER + 2, w, 20), 4, 4)
            p.setPen(QColor("#ffffff"))
            p.drawText(QRectF(hx + 12, self.RULER + 2, w, 20), int(Qt.AlignmentFlag.AlignCenter), text)

    # --------------------------------------------------------------- mouse
    def update_cursor(self, x, y):
        h = self.hit(x, y)
        if h is None:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        elif h[2] in ("left", "right"):
            self.setCursor(Qt.CursorShape.SplitHCursor)
        elif h[0] == "clip":
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.SizeAllCursor)

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        self.setFocus()                      # so Delete / shortcuts work after a click here
        x, y = e.position().x(), e.position().y()
        t = max(0.0, x / self.pps)
        win, pr = self.win, self.win.proj
        h = self.hit(x, y)
        self.drag = None
        if h is None:
            self.seekRequested.emit(t)
            self.drag = {"kind": "scrub"}
            return
        kind, i, part = h
        d = {"kind": kind, "i": i, "part": part, "x0": x, "moved": False}
        if kind == "clip":
            self.seekRequested.emit(t)
            self.clipClicked.emit(i)
            c = pr.clips[i]
            r = self.clip_rect(i)
            d.update(c0=(c.start, c.end), ts=r.left() / self.pps, bounds=self.bounds(),
                     grab=x - r.left(), target=i, gx=r.left())
        elif kind == "overlay":
            self.seekRequested.emit(t)
            self.overlayClicked.emit(i)
            o = pr.overlays[i]
            d.update(o0=(o.start, o.end))
        else:
            win.select_music()
            d.update(off0=pr.music.offset)
        self.drag = d
        self.update()

    def mouseMoveEvent(self, e):
        x, y = e.position().x(), e.position().y()
        d = self.drag
        if not (e.buttons() & Qt.MouseButton.LeftButton) or d is None:
            self.update_cursor(x, y)
            return
        self._alt = bool(e.modifiers() & Qt.KeyboardModifier.AltModifier)
        t = max(0.0, x / self.pps)
        if d["kind"] == "scrub":
            self.seekRequested.emit(t)
            return
        if not d["moved"]:
            if abs(x - d["x0"]) < 4:
                return
            d["moved"] = True
            if not (d["kind"] == "clip" and d["part"] == "body"):
                self.win.push()                       # one undo step per drag
        getattr(self, "_drag_" + d["kind"])(d, x, t)
        self.fit()
        self.update()

    def _drag_clip(self, d, x, t):
        win = self.win
        c = win.proj.clips[d["i"]]
        s0, e0 = d["c0"]
        sp = c.speed
        if d["part"] == "body":
            tc = (x - d["grab"]) / self.pps + ((e0 - s0) / sp) / 2
            others = [cl for k, cl in enumerate(win.proj.clips) if k != d["i"]]
            acc, tgt = 0.0, 0
            for k, cl in enumerate(others):
                if tc > acc + cl.length / 2:
                    tgt = k + 1
                acc += cl.length
            d["target"], d["gx"] = tgt, x - d["grab"]
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif d["part"] == "right":
            tt = self.snap(t, bounds=d["bounds"])
            ne = s0 + max(self.MIN_LEN, tt - d["ts"]) * sp
            if c.src_dur > 0:
                ne = min(ne, c.src_dur)
            c.end = max(s0 + self.MIN_LEN * sp, ne)
            self.hint = (x, f"length {fmt(c.length)}")
        else:
            tt = self.snap(t, bounds=d["bounds"])
            c.start = max(0.0, min(s0 + (tt - d["ts"]) * sp, e0 - self.MIN_LEN * sp))
            self.hint = (x, f"length {fmt(c.length)}")

    def _drag_overlay(self, d, x, t):
        win = self.win
        i = d["i"]
        o = win.proj.overlays[i]
        s0, e0 = d["o0"]
        if d["part"] == "body":
            L = e0 - s0
            ns = max(0.0, s0 + (x - d["x0"]) / self.pps)
            a = self.snap(ns, i)
            if self.snap_t is not None:
                ns = a
            else:
                b = self.snap(ns + L, i)
                if self.snap_t is not None:
                    ns = max(0.0, b - L)
            o.start, o.end = ns, ns + L
            self.hint = (x, f"{fmt(o.start)} – {fmt(o.end)}")
        elif d["part"] == "left":
            o.start = max(0.0, min(self.snap(t, i), e0 - self.MIN_LEN))
            self.hint = (x, f"starts {fmt(o.start)}  ({fmt(o.end - o.start)})")
        else:
            o.end = max(s0 + self.MIN_LEN, self.snap(t, i))
            self.hint = (x, f"ends {fmt(o.end)}  ({fmt(o.end - o.start)})")
        win.fill_overlay_list()

    def _drag_music(self, d, x, t):
        m = self.win.proj.music
        m.offset = max(0.0, self.snap(d["off0"] + (x - d["x0"]) / self.pps))
        self.hint = (x, f"music starts {fmt(m.offset)}")
        self.win.fill_audio_panel()

    def mouseReleaseEvent(self, e):
        d, self.drag = self.drag, None
        self.snap_t = None
        self.hint = None
        if d and d["kind"] != "scrub" and d["moved"]:
            win = self.win
            if d["kind"] == "clip" and d["part"] == "body":
                i, tgt = d["i"], d["target"]
                if tgt != i:
                    win.push()
                    cl = win.proj.clips
                    cl.insert(tgt, cl.pop(i))
                    win.sel_clip = tgt
                    win.T = win.proj.starts()[tgt]
            win.commit()
        self.update_cursor(e.position().x(), e.position().y())
        self.update()

    def mouseDoubleClickEvent(self, e):
        h = self.hit(e.position().x(), e.position().y())
        if not h:
            return
        if h[0] == "overlay":
            self.win.edit_overlay(h[1])
        elif h[0] == "music":
            self.win.show_tab("Audio")
        else:
            self.win.show_tab("Clip")

    def contextMenuEvent(self, e):
        self.setFocus()
        win = self.win
        x, y = e.pos().x(), e.pos().y()
        t = max(0.0, x / self.pps)
        h = self.hit(x, y)
        menu = QMenu(self)

        def add(m, text, fn):
            m.addAction(text).triggered.connect(lambda _=False, f=fn: f())

        def at_t(fn):
            def go():
                self.seekRequested.emit(t)
                fn()
            return go

        if h and h[0] == "clip":
            i = h[1]
            win.select_clip(i)
            add(menu, "✂  Split here", at_t(win.do_split))
            add(menu, "⧉  Duplicate", win.do_dup)
            add(menu, "◀  Move earlier", lambda: win.do_move(-1))
            add(menu, "▶  Move later", lambda: win.do_move(1))
            sm = menu.addMenu("⏩  Speed")
            for s in (0.25, 0.5, 1, 1.5, 2, 4):
                add(sm, f"{s:g}x", lambda v=s: win.set_speed(v))
            em = menu.addMenu("🎨  Effect")
            for name in EFFECTS:
                add(em, name, lambda n=name: (win.c_effect.setCurrentText(n), win.apply_clip()))
            menu.addSeparator()
            add(menu, "🗑  Delete clip", win.delete_selected)
        elif h and h[0] == "overlay":
            i = h[1]
            win.select_overlay(i)
            add(menu, "✏  Edit…", lambda: win.edit_overlay(i))
            add(menu, "⧉  Duplicate", lambda: win.dup_overlay(i))
            add(menu, "⇤  Start at playhead", lambda: win.set_ov_edge(i, "start"))
            add(menu, "⇥  End at playhead", lambda: win.set_ov_edge(i, "end"))
            add(menu, "⬆  Bring forward", lambda: win.ov_layer(i, 1))
            add(menu, "⬇  Send backward", lambda: win.ov_layer(i, -1))
            menu.addSeparator()
            add(menu, "🗑  Delete", win.delete_selected)
        elif h and h[0] == "music":
            win.select_music()
            m = win.proj.music
            add(menu, "✏  Edit in Audio tab", lambda: win.show_tab("Audio"))
            add(menu, "⇤  Start at playhead", win.music_to_playhead)
            add(menu, ("✔  " if m.loop else "    ") + "Loop to fill video", win.music_toggle_loop)
            vm = menu.addMenu("🔊  Volume")
            for v in (0.2, 0.4, 0.6, 0.8, 1.0):
                add(vm, f"{int(v * 100)} %", lambda val=v: win.music_volume(val))
            menu.addSeparator()
            add(menu, "🗑  Remove music", win.delete_selected)
        else:
            if not win.proj.clips:
                return
            add(menu, "🅣  Add text here", at_t(lambda: win.add_overlay("text")))
            add(menu, "🖼  Add photo here", at_t(lambda: win.add_overlay("image")))
            add(menu, "⬣  Add shape here", at_t(lambda: win.add_overlay("shape")))
            add(menu, "♪  Add / change music…", win.choose_music)
            menu.addSeparator()
            add(menu, "[  Mark In here", at_t(win.set_in))
            add(menu, "]  Mark Out here", at_t(win.set_out))
            add(menu, "Clear marks", win.clear_marks)
        menu.exec(e.globalPos())

    def wheelEvent(self, e):
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.2 if e.angleDelta().y() > 0 else 1 / 1.2)
            e.accept()
        else:                                  # plain wheel scrolls the timeline sideways
            bar = self.win.scroll.horizontalScrollBar()
            bar.setValue(bar.value() - e.angleDelta().y())
            e.accept()

    def zoom(self, f):
        self.pad = 10.0
        self.pps = max(5.0, min(800.0, self.pps * f))
        self.fit()
        self.update()


# ----------------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------------
HELP_HTML = """
<h3>Quick start</h3>
<ol>
<li><b>Open Video</b> (Ctrl+O) - loads your video as the first clip.</li>
<li>Move the red playhead (click the timeline or press <b>Space</b> to play).</li>
<li><b>Split</b> (S) cuts the clip at the playhead. Select a piece and press <b>Delete</b> to remove it,
or use <b>◀ Move / Move ▶</b> to re-arrange pieces.</li>
<li>Select a clip, then use the <b>Clip</b> tab for trim, speed and effects.</li>
<li><b>Highlight a section:</b> press <b>I</b> at the start, <b>O</b> at the end, then
<i>Speed Range</i> to make only that part fast or slow, or <i>Delete Range</i> to remove it.</li>
<li><b>Add Text / Image / Shape</b> at the playhead (or over the marked range). Drag it in the preview to place it.</li>
<li><b>Add Video</b> inserts another video after the selected clip.</li>
<li><b>Music</b> is in the Audio tab. Then <b>Export</b> (Ctrl+E).</li>
</ol>
<h3>Shortcuts</h3>
Space play/pause · S split · Del delete clip · I / O mark in / out · Ctrl+Z / Ctrl+Y undo / redo ·
Ctrl+Wheel on timeline = zoom · Ctrl+S save project<br><br>
<h3>Timeline editing</h3>
<b>Drag</b> a clip to re-order it · drag a clip's <b>edge</b> to trim it · drag text / photos / shapes to move them in time,
or their <b>edges</b> to change how long they show · drag the green music bar to change where it starts ·
<b>right-click</b> anything for more options · <b>double-click</b> to edit · <b>Delete</b> removes what is selected ·
<b>Ctrl+D</b> duplicates · edges snap to the playhead and other items (hold <b>Alt</b> for free movement) ·
mouse wheel scrolls, <b>Ctrl+wheel</b> zooms.<br><br>
<b>Note:</b> colour effects are applied in the exported file (not shown in the live preview).
Overlays are placed by timeline time, so if you delete or move clips, check their timing.
"""


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.resize(1500, 920)
        self.proj = Project()
        self.undo, self.redo = [], []
        self.sel_clip = -1
        self.sel_ov = -1
        self.sel_kind = "clip"          # what Delete / Duplicate act on: clip | overlay | music
        self.mark_in = self.mark_out = None
        self.T = 0.0
        self.playing = False
        self.cur_idx = -1
        self.cur_path = None
        self.pending = None
        self.music_wait = False
        self.proj_file = None
        self.pw, self.ph = 1280, 720
        self.ov_items = []
        self.worker = None

        # ---- players
        self.scene = QGraphicsScene(self)
        self.scene.setSceneRect(0, 0, self.pw, self.ph)
        self.view = PreviewView(self.scene)
        self.vitem = QGraphicsVideoItem()
        self.vitem.setSize(QSizeF(self.pw, self.ph))
        self.scene.addItem(self.vitem)
        self.player = QMediaPlayer(self)
        self.aout = QAudioOutput(self)
        self.player.setAudioOutput(self.aout)
        self.player.setVideoOutput(self.vitem)
        self.player.positionChanged.connect(self.on_pos)
        self.player.mediaStatusChanged.connect(self.on_status)
        self.mplayer = QMediaPlayer(self)
        self.maout = QAudioOutput(self)
        self.mplayer.setAudioOutput(self.maout)
        self.mplayer.mediaStatusChanged.connect(self.on_music_status)

        self.build_ui()
        self.refresh()

    # ------------------------------------------------------------------ UI
    def act(self, bar, text, fn, key=None, tip=None):
        a = QAction(text, self)
        if key:
            a.setShortcut(QKeySequence(key))
        a.setToolTip(tip or text)
        a.triggered.connect(lambda _=False: fn())
        bar.addAction(a)
        return a

    def build_ui(self):
        # toolbars
        tb = QToolBar("Main")
        tb.setMovable(False)
        self.addToolBar(tb)
        self.act(tb, "📂 Open Video", self.open_video, "Ctrl+O", "Open a video (starts a new project)")
        self.act(tb, "➕ Add Video", self.add_video, None, "Insert another video after the selected clip")
        tb.addSeparator()
        self.act(tb, "✂ Split", self.do_split, "S", "Cut the clip at the playhead (S)")
        self.act(tb, "🗑 Delete", self.do_delete, "Delete", "Delete selected clip (Del)")
        self.act(tb, "◀ Move", lambda: self.do_move(-1), None, "Move selected clip earlier")
        self.act(tb, "Move ▶", lambda: self.do_move(1), None, "Move selected clip later")
        self.act(tb, "⧉ Duplicate", self.do_dup, "Ctrl+D", "Duplicate the selected clip or overlay (Ctrl+D)")
        tb.addSeparator()
        self.act(tb, "[ In", self.set_in, "I", "Mark In at playhead (I)")
        self.act(tb, "Out ]", self.set_out, "O", "Mark Out at playhead (O)")
        self.act(tb, "⏩ Speed Range", self.range_speed, None, "Change speed of just the marked range")
        self.act(tb, "✖ Delete Range", self.range_delete, None, "Remove the marked range")
        self.act(tb, "Clear Marks", self.clear_marks)
        tb2 = QToolBar("Add")
        tb2.setMovable(False)
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self.addToolBar(tb2)
        self.act(tb2, "🅣 Add Text", lambda: self.add_overlay("text"))
        self.act(tb2, "🖼 Add Image", lambda: self.add_overlay("image"))
        self.act(tb2, "⬣ Add Shape", lambda: self.add_overlay("shape"))
        self.act(tb2, "♪ Music", self.choose_music)
        tb2.addSeparator()
        self.act(tb2, "↶ Undo", self.do_undo, "Ctrl+Z")
        self.act(tb2, "↷ Redo", self.do_redo, "Ctrl+Y")
        tb2.addSeparator()
        self.act(tb2, "💾 Save Project", self.save_project, "Ctrl+S")
        self.act(tb2, "📁 Load Project", self.load_project)
        tb2.addSeparator()
        self.act(tb2, "📱 YouTube Short", self.open_shorts, None,
                 "Open the YouTube Shorts editor (vertical frame, length limit)")
        self.act(tb2, "🎬 EXPORT", self.export, "Ctrl+E", "Render the final MP4")
        self.addAction(self._shortcut_only("Space", self.toggle_play))

        # transport
        tr = QHBoxLayout()
        for text, fn in (("⏮", lambda: self.seek(0, False, True)), ("▶ / ⏸", self.toggle_play)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, f=fn: f())
            b.setFixedWidth(80)
            tr.addWidget(b)
        self.time_lbl = QLabel("00:00.0 / 00:00.0")
        self.time_lbl.setStyleSheet("font-size:15px; font-weight:bold;")
        tr.addWidget(self.time_lbl)
        tr.addStretch()
        self.mark_lbl = QLabel("")
        tr.addWidget(self.mark_lbl)
        for text, f in (("Zoom −", 1 / 1.3), ("Zoom +", 1.3)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, ff=f: self.timeline.zoom(ff))
            tr.addWidget(b)
        bfit = QPushButton("Fit")
        bfit.setToolTip("Zoom so the whole project is visible")
        bfit.clicked.connect(lambda _=False: self.timeline.fit_all())
        tr.addWidget(bfit)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(self.view, 1)
        lv.addLayout(tr)

        # right tabs
        tabs = QTabWidget()
        tabs.addTab(self.build_clip_tab(), "Clip")
        tabs.addTab(self.build_overlay_tab(), "Overlays")
        tabs.addTab(self.build_audio_tab(), "Audio")
        hb = QTextBrowser()
        hb.setHtml(HELP_HTML)
        tabs.addTab(hb, "Help")
        tabs.setMinimumWidth(340)
        tabs.setMaximumWidth(420)

        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(left)
        top.addWidget(tabs)
        top.setStretchFactor(0, 1)

        # timeline
        self.timeline = Timeline(self)
        self.timeline.seekRequested.connect(self.user_seek)
        self.timeline.clipClicked.connect(self.select_clip)
        self.timeline.overlayClicked.connect(self.select_overlay)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.timeline)
        self.scroll.setWidgetResizable(False)
        self.scroll.setFixedHeight(256)

        central = QWidget()
        cv = QVBoxLayout(central)
        cv.addWidget(top, 1)
        cv.addWidget(self.scroll)
        self.setCentralWidget(central)

    def _shortcut_only(self, key, fn):
        a = QAction(self)
        a.setShortcut(QKeySequence(key))
        a.triggered.connect(lambda _=False: fn())
        return a

    @staticmethod
    def dspin(lo, hi, step, suffix, dec=2):
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setSingleStep(step)
        s.setDecimals(dec)
        s.setSuffix(suffix)
        s.setKeyboardTracking(False)
        return s

    def build_clip_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.c_info = QLabel("No clip selected")
        self.c_info.setWordWrap(True)
        v.addWidget(self.c_info)
        self.c_box = QGroupBox("Selected clip")
        f = QFormLayout(self.c_box)
        self.c_start = self.dspin(0, 99999, 0.1, " s")
        self.c_end = self.dspin(0, 99999, 0.1, " s")
        self.c_speed = self.dspin(0.1, 8, 0.25, " x")
        self.c_effect = QComboBox()
        self.c_effect.addItems(list(EFFECTS))
        self.c_len = QLabel("")
        f.addRow("Start (in source)", self.c_start)
        f.addRow("End (in source)", self.c_end)
        f.addRow("Speed", self.c_speed)
        row = QHBoxLayout()
        for s in (0.25, 0.5, 1, 2, 4):
            b = QPushButton(f"{s:g}x")
            b.clicked.connect(lambda _=False, val=s: self.set_speed(val))
            row.addWidget(b)
        f.addRow("Presets", row)
        f.addRow("Effect", self.c_effect)
        f.addRow("Length on timeline", self.c_len)
        v.addWidget(self.c_box)
        v.addWidget(QLabel("Type a value and press Enter to apply.\nTo change only part of a clip, use Split\nor Mark In / Out → Speed Range."))
        v.addStretch()
        for s in (self.c_start, self.c_end, self.c_speed):
            s.editingFinished.connect(self.apply_clip)
        self.c_effect.activated.connect(lambda _=0: self.apply_clip())
        return w

    def build_overlay_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.ov_list = QListWidget()
        self.ov_list.itemClicked.connect(lambda it: self.select_overlay(self.ov_list.row(it), True))
        self.ov_list.itemDoubleClicked.connect(lambda it: self.edit_overlay(self.ov_list.row(it)))
        v.addWidget(self.ov_list)
        row = QHBoxLayout()
        b1, b2 = QPushButton("Edit"), QPushButton("Delete")
        b1.clicked.connect(lambda: self.edit_overlay(self.ov_list.currentRow()))
        b2.clicked.connect(self.delete_overlay)
        row.addWidget(b1)
        row.addWidget(b2)
        v.addLayout(row)
        v.addWidget(QLabel("Double-click to edit. Drag overlays in the preview to reposition."))
        return w

    def build_audio_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        g = QGroupBox("Background music")
        f = QFormLayout(g)
        self.m_lbl = QLabel("(none)")
        self.m_lbl.setWordWrap(True)
        b = QPushButton("Choose music...")
        b.clicked.connect(self.choose_music)
        rb = QPushButton("Remove music")
        rb.clicked.connect(self.remove_music)
        self.m_vol = self.dspin(0, 100, 5, " %", 0)
        self.m_off = self.dspin(0, 99999, 0.5, " s")
        self.m_loop = QCheckBox("Loop to fill the video")
        f.addRow(self.m_lbl)
        f.addRow(b, rb)
        f.addRow("Music volume", self.m_vol)
        f.addRow("Start at (timeline)", self.m_off)
        f.addRow(self.m_loop)
        v.addWidget(g)
        g2 = QGroupBox("Original video sound")
        f2 = QFormLayout(g2)
        self.o_vol = self.dspin(0, 100, 5, " %", 0)
        f2.addRow("Volume", self.o_vol)
        v.addWidget(g2)
        v.addStretch()
        self.m_vol.editingFinished.connect(self.apply_audio)
        self.m_off.editingFinished.connect(self.apply_audio)
        self.o_vol.editingFinished.connect(self.apply_audio)
        self.m_loop.clicked.connect(lambda _=False: self.apply_audio())
        return w

    # ----------------------------------------------------- history / refresh
    def push(self):
        self.undo.append(self.proj.snapshot())
        self.redo.clear()
        if len(self.undo) > 100:
            self.undo.pop(0)

    def commit(self):
        """call after mutating the project"""
        self.refresh()
        self.sync_music_source()
        self.seek(self.T, False)

    def do_undo(self):
        if self.undo:
            self.redo.append(self.proj.snapshot())
            self.proj.restore(self.undo.pop())
            self.commit()

    def do_redo(self):
        if self.redo:
            self.undo.append(self.proj.snapshot())
            self.proj.restore(self.redo.pop())
            self.commit()

    def base_size(self):
        if self.proj.clips:
            c = self.proj.clips[0]
            w, h = (c.w or 1280), (c.h or 720)
            return w - w % 2, h - h % 2
        return 1280, 720

    def refresh(self):
        pr = self.proj
        self.sel_clip = min(self.sel_clip, len(pr.clips) - 1)
        self.sel_ov = min(self.sel_ov, len(pr.overlays) - 1)
        self.T = min(self.T, pr.total())
        W, H = self.base_size()
        if (W, H) != (self.pw, self.ph):
            self.pw, self.ph = W, H
            self.scene.setSceneRect(0, 0, W, H)
            self.vitem.setSize(QSizeF(W, H))
            self.view.fitInView(self.scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        self.timeline.fit()
        self.timeline.update()
        self.fill_clip_panel()
        self.fill_overlay_list()
        self.fill_audio_panel()
        self.rebuild_overlays()
        self.apply_volumes()
        name = os.path.basename(self.proj_file) if self.proj_file else "Untitled"
        self.setWindowTitle(f"VidStudio - {name}")

    def fill_clip_panel(self):
        i = self.sel_clip
        ok = 0 <= i < len(self.proj.clips)
        self.c_box.setEnabled(ok)
        if not ok:
            self.c_info.setText("No clip selected. Click a clip on the timeline.")
            self.c_len.setText("")
            return
        c = self.proj.clips[i]
        widgets = (self.c_start, self.c_end, self.c_speed, self.c_effect)
        for x in widgets:
            x.blockSignals(True)
        self.c_start.setMaximum(max(c.src_dur, c.end))
        self.c_end.setMaximum(max(c.src_dur, c.end))
        self.c_start.setValue(c.start)
        self.c_end.setValue(c.end)
        self.c_speed.setValue(c.speed)
        self.c_effect.setCurrentText(c.effect)
        for x in widgets:
            x.blockSignals(False)
        self.c_info.setText(f"Clip {i + 1} of {len(self.proj.clips)}: {os.path.basename(c.path)}")
        self.c_len.setText(fmt(c.length))

    def fill_overlay_list(self):
        self.ov_list.blockSignals(True)
        self.ov_list.clear()
        icon = {"text": "🅣", "image": "🖼", "shape": "⬣"}
        for o in self.proj.overlays:
            nm = o.text.replace("\n", " ")[:24] if o.kind == "text" else (os.path.basename(o.path) if o.kind == "image" else o.shape)
            self.ov_list.addItem(f"{icon[o.kind]} {nm}   [{fmt(o.start)} – {fmt(o.end)}]")
        if 0 <= self.sel_ov < self.ov_list.count():
            self.ov_list.setCurrentRow(self.sel_ov)
        self.ov_list.blockSignals(False)

    def fill_audio_panel(self):
        m = self.proj.music
        for x in (self.m_vol, self.m_off, self.m_loop, self.o_vol):
            x.blockSignals(True)
        self.m_lbl.setText(os.path.basename(m.path) if m else "(none)")
        self.m_vol.setValue((m.volume if m else 0.6) * 100)
        self.m_off.setValue(m.offset if m else 0)
        self.m_loop.setChecked(m.loop if m else True)
        self.o_vol.setValue(self.proj.orig_vol * 100)
        for x in (self.m_vol, self.m_off, self.m_loop, self.o_vol):
            x.blockSignals(False)

    def apply_volumes(self):
        self.aout.setVolume(self.proj.orig_vol)
        self.maout.setVolume(self.proj.music.volume if self.proj.music else 0)

    def marks(self):
        if self.mark_in is not None and self.mark_out is not None:
            a, b = sorted((self.mark_in, self.mark_out))
            if b - a > 0.05:
                return a, b
        return None

    # --------------------------------------------------------------- playback
    def open_media(self, path):
        info = probe(path)
        if info["duration"] <= 0 or info["w"] <= 0:
            QMessageBox.warning(self, "Cannot open", f"Could not read this file as a video:\n{path}")
            return None
        return Clip(path, 0.0, info["duration"], 1.0, "None", info["duration"], info["audio"], info["w"], info["h"])

    def load_clip_for_time(self, T, play):
        idx, src_t, _ = self.proj.locate(T)
        if idx < 0:
            return
        c = self.proj.clips[idx]
        self.cur_idx = idx
        pos = int(src_t * 1000)
        if self.cur_path != c.path:
            self.cur_path = c.path
            self.pending = (pos, play)
            self.player.setSource(QUrl.fromLocalFile(c.path))
        else:
            self.player.setPosition(pos)
            self.player.play() if play else self.player.pause()
        self.player.setPlaybackRate(c.speed)

    def seek(self, T, play=False, select=False):
        total = self.proj.total()
        if not self.proj.clips:
            self.T = 0.0
            self.playing = False
            self.player.stop()
            self.cur_path = None
            self.update_playhead()
            return
        self.T = max(0.0, min(T, total))
        if play and self.T >= total - 0.02:
            self.T = 0.0
        self.playing = play
        self.load_clip_for_time(self.T, play)
        self.sync_music(play)
        if select:
            i, _, _ = self.proj.locate(self.T)
            self.sel_clip = i
            self.fill_clip_panel()
            self.timeline.update()
        self.update_playhead()

    def user_seek(self, t):
        self.seek(t, self.playing, True)

    def toggle_play(self):
        if not self.proj.clips:
            return
        if self.playing:
            self.playing = False
            self.player.pause()
            self.mplayer.pause()
        else:
            self.seek(self.T, True)

    def advance(self):
        nxt = self.cur_idx + 1
        clips = self.proj.clips
        if nxt >= len(clips):
            self.playing = False
            self.player.pause()
            self.mplayer.pause()
            self.T = self.proj.total()
            self.update_playhead()
            return
        c = clips[nxt]
        self.cur_idx = nxt
        if c.path != self.cur_path:
            self.cur_path = c.path
            self.pending = (int(c.start * 1000), True)
            self.player.setSource(QUrl.fromLocalFile(c.path))
        else:
            self.player.setPosition(int(c.start * 1000))
            self.player.play()
        self.player.setPlaybackRate(c.speed)
        self.T = self.proj.starts()[nxt]
        self.update_playhead()

    def on_pos(self, ms):
        if self.pending or not (0 <= self.cur_idx < len(self.proj.clips)):
            return
        c = self.proj.clips[self.cur_idx]
        s = ms / 1000.0
        if self.playing and s >= c.end - 0.03:
            self.advance()
            return
        t0 = self.proj.starts()[self.cur_idx]
        self.T = t0 + max(0.0, min((s - c.start) / c.speed, c.length))
        if self.music_wait and self.playing and self.proj.music and self.T >= self.proj.music.offset:
            self.music_wait = False
            self.mplayer.setPosition(0)
            self.mplayer.play()
        self.update_playhead()

    def on_status(self, st):
        S = QMediaPlayer.MediaStatus
        if st in (S.LoadedMedia, S.BufferedMedia) and self.pending:
            pos, play = self.pending
            self.pending = None
            if 0 <= self.cur_idx < len(self.proj.clips):
                self.player.setPlaybackRate(self.proj.clips[self.cur_idx].speed)
            self.player.setPosition(pos)
            self.player.play() if play else self.player.pause()
        elif st == S.EndOfMedia and self.playing and not self.pending:
            self.advance()

    def update_playhead(self):
        self.timeline.playhead = self.T
        self.timeline.update()
        self.time_lbl.setText(f"{fmt(self.T)} / {fmt(self.proj.total())}")
        for it in self.ov_items:
            it.setVisible(it.ov.start <= self.T <= it.ov.end)
        if self.playing:
            self.scroll.ensureVisible(int(self.T * self.timeline.pps), 0, 80, 0)
        mk = self.marks()
        if mk:
            self.mark_lbl.setText(f"Range: {fmt(mk[0])} → {fmt(mk[1])}")
        elif self.mark_in is not None:
            self.mark_lbl.setText(f"In: {fmt(self.mark_in)}")
        elif self.mark_out is not None:
            self.mark_lbl.setText(f"Out: {fmt(self.mark_out)}")
        else:
            self.mark_lbl.setText("")

    # ------------------------------------------------------------------ music
    def sync_music_source(self):
        m = self.proj.music
        if m:
            self.mplayer.setSource(QUrl.fromLocalFile(m.path))
        else:
            self.mplayer.stop()
            self.mplayer.setSource(QUrl())

    def sync_music(self, play):
        m = self.proj.music
        self.music_wait = False
        if not m:
            return
        if play and self.T >= m.offset:
            rel = self.T - m.offset
            if m.loop and m.dur > 0:
                rel %= m.dur
            self.mplayer.setPosition(int(rel * 1000))
            self.mplayer.play()
        else:
            self.mplayer.pause()
            if play:
                self.music_wait = True

    def on_music_status(self, st):
        if st == QMediaPlayer.MediaStatus.EndOfMedia and self.playing and self.proj.music and self.proj.music.loop:
            self.mplayer.setPosition(0)
            self.mplayer.play()

    def choose_music(self):
        p, _ = QFileDialog.getOpenFileName(self, "Choose music", "", AUDIO_FILTER)
        if not p:
            return
        info = probe(p)
        self.push()
        old = self.proj.music
        self.proj.music = Music(p, old.volume if old else 0.6, old.loop if old else True,
                                old.offset if old else 0.0, info["duration"])
        self.commit()

    def remove_music(self):
        if self.proj.music:
            self.push()
            self.proj.music = None
            self.commit()

    def apply_audio(self):
        self.push()
        self.proj.orig_vol = self.o_vol.value() / 100
        m = self.proj.music
        if m:
            m.volume = self.m_vol.value() / 100
            m.offset = self.m_off.value()
            m.loop = self.m_loop.isChecked()
        self.refresh()

    # ------------------------------------------------------------- overlays
    def rebuild_overlays(self):
        for it in self.ov_items:
            self.scene.removeItem(it)
        self.ov_items = []
        W, H = self.pw, self.ph
        for o in self.proj.overlays:
            img = render_overlay(o, W, H)
            if img is None:
                continue
            it = OverlayItem(QPixmap.fromImage(img), o, self.push, self.overlay_moved)
            it.setPos(max(0, (W - img.width())) * o.x / 100, max(0, (H - img.height())) * o.y / 100)
            it.setVisible(o.start <= self.T <= o.end)
            self.scene.addItem(it)
            self.ov_items.append(it)

    def overlay_moved(self, it):
        pm = it.pixmap()
        fw, fh = self.pw - pm.width(), self.ph - pm.height()
        it.ov.x = max(0.0, min(100.0, it.pos().x() / fw * 100)) if fw > 0 else 50.0
        it.ov.y = max(0.0, min(100.0, it.pos().y() / fh * 100)) if fh > 0 else 50.0
        self.fill_overlay_list()

    def add_overlay(self, kind):
        if not self.proj.clips:
            QMessageBox.information(self, "VidStudio", "Open a video first.")
            return
        mk = self.marks()
        a = mk[0] if mk else self.T
        b = mk[1] if mk else a + 3
        ov = Overlay(kind=kind, start=a, end=b)
        if kind == "shape":
            ov.size, ov.color, ov.filled = 20, "#ffcc00", False
        elif kind == "image":
            ov.size = 25
        else:
            ov.y = 85
        dlg = OverlayDialog(ov, self)
        if dlg.exec():
            self.push()
            self.proj.overlays.append(dlg.result_overlay())
            self.sel_ov = len(self.proj.overlays) - 1
            self.commit()

    def edit_overlay(self, i):
        if 0 <= i < len(self.proj.overlays):
            dlg = OverlayDialog(self.proj.overlays[i], self)
            if dlg.exec():
                self.push()
                self.proj.overlays[i] = dlg.result_overlay()
                self.commit()

    def delete_overlay(self):
        i = self.ov_list.currentRow()
        if 0 <= i < len(self.proj.overlays):
            self.push()
            del self.proj.overlays[i]
            self.sel_ov = -1
            self.commit()

    def select_overlay(self, i, seek=False):
        self.sel_ov = i
        self.sel_kind = "overlay"
        self.ov_list.blockSignals(True)
        self.ov_list.setCurrentRow(i)
        self.ov_list.blockSignals(False)
        if seek and 0 <= i < len(self.proj.overlays):
            self.seek(self.proj.overlays[i].start + 0.01, False)
        self.timeline.update()

    # ------------------------------------------------- timeline helpers
    def select_music(self):
        self.sel_kind = "music"
        self.timeline.update()

    def show_tab(self, name):
        tabs = self.findChild(QTabWidget)
        for k in range(tabs.count() if tabs else 0):
            if tabs.tabText(k) == name:
                tabs.setCurrentIndex(k)
                break

    def dup_overlay(self, i):
        if 0 <= i < len(self.proj.overlays):
            self.push()
            o = copy.deepcopy(self.proj.overlays[i])
            d = o.end - o.start
            o.start, o.end = o.end, o.end + d
            self.proj.overlays.insert(i + 1, o)
            self.sel_ov, self.sel_kind = i + 1, "overlay"
            self.commit()

    def set_ov_edge(self, i, which):
        o = self.proj.overlays[i]
        if which == "start" and self.T < o.end - 0.1:
            self.push()
            o.start = self.T
        elif which == "end" and self.T > o.start + 0.1:
            self.push()
            o.end = self.T
        else:
            return
        self.commit()

    def ov_layer(self, i, d):
        j = i + d
        ovs = self.proj.overlays
        if 0 <= i < len(ovs) and 0 <= j < len(ovs):
            self.push()
            ovs[i], ovs[j] = ovs[j], ovs[i]
            self.sel_ov = j
            self.commit()

    def music_to_playhead(self):
        if self.proj.music:
            self.push()
            self.proj.music.offset = self.T
            self.commit()

    def music_toggle_loop(self):
        if self.proj.music:
            self.push()
            self.proj.music.loop = not self.proj.music.loop
            self.refresh()

    def music_volume(self, v):
        if self.proj.music:
            self.push()
            self.proj.music.volume = v
            self.refresh()

    # ------------------------------------------------------------- clip edits
    def select_clip(self, i):
        self.sel_clip = i
        self.sel_kind = "clip"
        self.fill_clip_panel()
        self.timeline.update()

    def focus_in_text_field(self):
        return isinstance(self.focusWidget(), (QAbstractSpinBox, QLineEdit, QPlainTextEdit))

    def open_video(self):
        if self.proj.clips and QMessageBox.question(self, "New project", "Replace the current project with a new video?") \
                != QMessageBox.StandardButton.Yes:
            return
        p, _ = QFileDialog.getOpenFileName(self, "Open video", "", VIDEO_FILTER)
        if not p:
            return
        c = self.open_media(p)
        if not c:
            return
        self.player.stop()
        self.cur_path = None
        self.proj = Project()
        self.proj.clips = [c]
        self.undo, self.redo = [], []
        self.sel_clip, self.sel_ov = 0, -1
        self.mark_in = self.mark_out = None
        self.proj_file = None
        self.T = 0.0
        self.commit()

    def add_video(self):
        if not self.proj.clips:
            return self.open_video()
        files, _ = QFileDialog.getOpenFileNames(self, "Add video(s)", "", VIDEO_FILTER)
        new = [c for c in (self.open_media(f) for f in files) if c]
        if not new:
            return
        self.push()
        pos = self.sel_clip + 1 if self.sel_clip >= 0 else len(self.proj.clips)
        self.proj.clips[pos:pos] = new
        self.sel_clip = pos
        self.T = self.proj.starts()[pos]
        self.commit()

    def do_split(self):
        if self.focus_in_text_field():
            return
        self.push()
        if self.proj.split_at(self.T):
            self.commit()
            self.sel_clip = self.proj.locate(self.T + 0.01)[0]
            self.fill_clip_panel()
            self.timeline.update()
        else:
            self.undo.pop()

    def do_delete(self):
        if self.focus_in_text_field():
            return
        self.delete_selected()

    def delete_selected(self):
        """Delete whatever is selected on the timeline: overlay, music or clip."""
        if self.sel_kind == "overlay" and 0 <= self.sel_ov < len(self.proj.overlays):
            self.push()
            del self.proj.overlays[self.sel_ov]
            self.sel_ov = -1
            self.sel_kind = "clip"
            self.commit()
            return
        if self.sel_kind == "music" and self.proj.music:
            self.remove_music()
            self.sel_kind = "clip"
            return
        i = self.sel_clip
        if 0 <= i < len(self.proj.clips):
            self.push()
            del self.proj.clips[i]
            self.sel_clip = min(i, len(self.proj.clips) - 1)
            self.cur_path = None if not self.proj.clips else self.cur_path
            self.commit()

    def do_move(self, d):
        i, j = self.sel_clip, self.sel_clip + d
        cl = self.proj.clips
        if 0 <= i < len(cl) and 0 <= j < len(cl):
            self.push()
            cl[i], cl[j] = cl[j], cl[i]
            self.sel_clip = j
            self.T = self.proj.starts()[j]
            self.commit()

    def do_dup(self):
        if self.sel_kind == "overlay" and 0 <= self.sel_ov < len(self.proj.overlays):
            return self.dup_overlay(self.sel_ov)
        i = self.sel_clip
        if 0 <= i < len(self.proj.clips):
            self.push()
            self.proj.clips.insert(i + 1, copy.copy(self.proj.clips[i]))
            self.sel_clip = i + 1
            self.commit()

    def set_speed(self, v):
        self.c_speed.setValue(v)
        self.apply_clip()

    def apply_clip(self):
        i = self.sel_clip
        if not (0 <= i < len(self.proj.clips)):
            return
        c = self.proj.clips[i]
        s, e = max(0.0, self.c_start.value()), self.c_end.value()
        if c.src_dur > 0:
            e = min(e, c.src_dur)
        sp, fx = self.c_speed.value(), self.c_effect.currentText()
        if e - s < 0.1:
            self.fill_clip_panel()
            return
        if (round(s, 3), round(e, 3), round(sp, 3), fx) == (round(c.start, 3), round(c.end, 3), round(c.speed, 3), c.effect):
            return
        self.push()
        c.start, c.end, c.speed, c.effect = s, e, sp, fx
        self.commit()

    # ------------------------------------------------------------- range ops
    def set_in(self):
        if self.focus_in_text_field():
            return
        self.mark_in = self.T
        self.update_playhead()

    def set_out(self):
        if self.focus_in_text_field():
            return
        self.mark_out = self.T
        self.update_playhead()

    def clear_marks(self):
        self.mark_in = self.mark_out = None
        self.update_playhead()
        self.timeline.update()

    def _split_range(self, a, b):
        self.proj.split_at(b)
        self.proj.split_at(a)
        inside, t0 = [], 0.0
        for i, c in enumerate(self.proj.clips):
            if t0 >= a - 0.02 and t0 + c.length <= b + 0.02:
                inside.append(i)
            t0 += c.length
        return inside

    def range_speed(self):
        mk = self.marks()
        if not mk:
            QMessageBox.information(self, "Speed Range", "Set a range first: move the playhead and press I (In), then move and press O (Out).")
            return
        v, ok = QInputDialog.getDouble(self, "Speed Range", "Speed for the marked part\n(0.25 = slow motion, 2 = double speed):",
                                       2.0, 0.1, 8.0, 2)
        if not ok:
            return
        self.push()
        inside = self._split_range(*mk)
        for i in inside:
            self.proj.clips[i].speed = v
        if inside:
            self.sel_clip = inside[0]
        self.mark_in = self.mark_out = None
        self.commit()

    def range_delete(self):
        mk = self.marks()
        if not mk:
            QMessageBox.information(self, "Delete Range", "Set a range first: press I (In) and O (Out) at the section to remove.")
            return
        self.push()
        inside = self._split_range(*mk)
        for i in reversed(inside):
            del self.proj.clips[i]
        self.T = mk[0]
        self.mark_in = self.mark_out = None
        self.sel_clip = -1
        self.commit()

    # ---------------------------------------------------------------- project
    def save_project(self):
        p = self.proj_file
        if not p:
            p, _ = QFileDialog.getSaveFileName(self, "Save project", "", "VidStudio project (*.vsp)")
            if not p:
                return
            if not p.endswith(".vsp"):
                p += ".vsp"
        with open(p, "w", encoding="utf-8") as f:
            f.write(self.proj.to_json())
        self.proj_file = p
        self.refresh()

    def load_project(self):
        p, _ = QFileDialog.getOpenFileName(self, "Load project", "", "VidStudio project (*.vsp)")
        if not p:
            return
        try:
            pr = Project()
            with open(p, encoding="utf-8") as f:
                pr.from_json(f.read())
        except Exception as e:
            QMessageBox.warning(self, "Load project", f"Could not load project:\n{e}")
            return
        missing = [c.path for c in pr.clips if not os.path.exists(c.path)]
        if missing:
            QMessageBox.warning(self, "Missing files", "These files were not found:\n" + "\n".join(missing))
            return
        self.player.stop()
        self.cur_path = None
        self.proj, self.proj_file = pr, p
        self.undo, self.redo = [], []
        self.sel_clip, self.sel_ov, self.T = 0, -1, 0.0
        self.commit()

    # ----------------------------------------------------------------- export
    def export(self):
        if not self.proj.clips:
            QMessageBox.information(self, "Export", "Nothing to export yet. Open a video first.")
            return
        dlg = ExportDialog(self)
        if not dlg.exec():
            return
        res, fps, crf = dlg.values()
        out, _ = QFileDialog.getSaveFileName(self, "Export video", "my_video.mp4", "MP4 video (*.mp4)")
        if not out:
            return
        if not out.lower().endswith(".mp4"):
            out += ".mp4"
        self.playing = False
        self.player.pause()
        self.mplayer.pause()
        W, H = res or self.base_size()
        tmp = tempfile.mkdtemp(prefix="vidstudio_")
        ov_files = []
        for k, o in enumerate(self.proj.overlays):
            img = render_overlay(o, W, H)
            if img is None:
                continue
            png = os.path.join(tmp, f"ov{k}.png")
            img.save(png)
            ov_files.append((o, png, img.width(), img.height()))
        cmd = build_command(self.proj, W, H, fps, crf, out, ov_files)
        total = self.proj.total()

        dlgp = QProgressDialog("Rendering video...", "Cancel", 0, 1000, self)
        dlgp.setWindowTitle("Exporting")
        dlgp.setWindowModality(Qt.WindowModality.WindowModal)
        dlgp.setMinimumDuration(0)
        dlgp.setValue(0)
        self.worker = ExportWorker(cmd, total)
        self.worker.progress.connect(lambda f: dlgp.setValue(int(f * 1000)))
        dlgp.canceled.connect(self.worker.cancel)

        def finished(ok, msg):
            dlgp.close()
            shutil.rmtree(tmp, ignore_errors=True)
            if ok:
                if QMessageBox.question(self, "Done", f"Saved:\n{out}\n\nShow it in the folder?") == QMessageBox.StandardButton.Yes:
                    if os.name == "nt":
                        subprocess.Popen(["explorer", "/select,", os.path.normpath(out)])
            elif msg != "Cancelled":
                QMessageBox.critical(self, "Export failed", msg[-1500:])

        self.worker.done.connect(finished)
        self.worker.start()

    def open_shorts(self):
        """Open the YouTube Shorts editor with a copy of the current project."""
        sys.modules.setdefault("vidstudio", sys.modules[__name__])   # share these classes
        try:
            from shorts_studio import ShortsWindow
        except ImportError as e:
            QMessageBox.critical(self, "YouTube Short", f"Could not load shorts_studio.py:\n{e}")
            return
        self.playing = False
        self.player.pause()
        self.mplayer.pause()
        self.shorts_win = ShortsWindow(self.proj.to_json() if self.proj.clips else None)
        self.shorts_win.show()

    def closeEvent(self, e):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.worker.wait(2000)
        super().closeEvent(e)


DARK = """
QWidget { background:#23262e; color:#e6e8ee; font-size:13px; }
QMainWindow, QToolBar { background:#1b1d23; }
QToolBar { spacing:4px; padding:4px; border:0; }
QToolButton { background:#2f333d; border:1px solid #3a3f4b; border-radius:5px; padding:6px 10px; }
QToolButton:hover { background:#3c4250; }
QPushButton { background:#2f333d; border:1px solid #3a3f4b; border-radius:5px; padding:5px 10px; }
QPushButton:hover { background:#3c4250; }
QGroupBox { border:1px solid #3a3f4b; border-radius:6px; margin-top:10px; padding-top:8px; }
QGroupBox::title { subcontrol-origin:margin; left:8px; padding:0 4px; }
QLineEdit, QPlainTextEdit, QDoubleSpinBox, QSpinBox, QComboBox, QListWidget, QTextBrowser, QFontComboBox
  { background:#1b1d23; border:1px solid #3a3f4b; border-radius:4px; padding:3px; }
QTabBar::tab { background:#2a2d36; padding:7px 14px; border:1px solid #3a3f4b; }
QTabBar::tab:selected { background:#3b6ea8; }
QScrollArea { border:0; }
"""


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(DARK)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()