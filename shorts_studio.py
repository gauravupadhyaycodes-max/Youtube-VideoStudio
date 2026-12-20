"""
shorts_studio.py - YouTube Shorts editor for VidStudio

A second editor window that reuses everything from vidstudio.py (timeline, split,
speed, effects, text/image/shape overlays, music, undo/redo ...) and adds what you
need to make a Short:

  * Frame converter: Vertical 9:16 / Square 1:1 / Horizontal 16:9
  * Reframing: crop-to-fill (with a left <-> right crop position per clip),
    fit with blurred background, or fit with black bars
  * Shorts length meter (60 s or 3 min) with a red limit line on the timeline
  * One-click helpers: trim end to limit, speed up to fit, keep marked range only
  * Export that checks the length before rendering

Run it from VidStudio (toolbar button "YouTube Short") or on its own:
    python shorts_studio.py
"""
import os
import sys
import shutil
import tempfile
import subprocess

from PySide6.QtCore import Qt, QSizeF
from PySide6.QtGui import QColor, QPainter, QPen, QBrush
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QPushButton, QLabel,
    QComboBox, QGroupBox, QSlider, QProgressBar, QDialog, QDialogButtonBox, QMessageBox,
    QFileDialog, QProgressDialog, QTabWidget, QToolBar, QGraphicsRectItem, QGraphicsItem,
    QScrollArea, QFrame)

import vidstudio as vs
from vidstudio import MainWindow, Timeline, ExportWorker, render_overlay, atempo_chain, \
    effect_filter, ffmpeg_exe, fmt

# ----------------------------------------------------------------------------
# Presets
# ----------------------------------------------------------------------------
CANVASES = {
    "Vertical 9:16  (1080x1920)": (1080, 1920),
    "Square 1:1  (1080x1080)": (1080, 1080),
    "Horizontal 16:9  (1920x1080)": (1920, 1080),
}
VERTICAL, SQUARE, HORIZONTAL = list(CANVASES)

FIT_FILL = "Fill frame (crop the sides)"
FIT_BLUR = "Fit whole video + blurred background"
FIT_BARS = "Fit whole video + black bars"
FIT_MODES = [FIT_FILL, FIT_BLUR, FIT_BARS]

LIMITS = {"60 seconds": 60.0, "3 minutes (180 s)": 180.0}


# ----------------------------------------------------------------------------
# FFmpeg command for Shorts (same as vidstudio.build_command, but with reframing)
# ----------------------------------------------------------------------------
def build_shorts_command(proj, W, H, fps, crf, out_path, ov_files, fit_mode):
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

    # small size used to build a cheap blurred background
    sw, sh = max(2, W // 4), max(2, H // 4)
    sw -= sw % 2
    sh -= sh % 2

    f = []
    for i, c in enumerate(proj.clips):
        dur = c.length
        fx = effect_filter(c.effect, dur)
        fx = ("," + fx) if fx else ""
        head = (f"[{i}:v:0]trim=start={c.start:.3f}:end={c.end:.3f},"
                f"setpts=(PTS-STARTPTS)/{c.speed:.5f},fps={fps}")
        if fit_mode == FIT_FILL:
            pan = max(0.0, min(100.0, getattr(c, "pan", 50.0))) / 100.0
            f.append(f"{head},scale={W}:{H}:force_original_aspect_ratio=increase,"
                     f"crop={W}:{H}:(iw-ow)*{pan:.4f}:(ih-oh)/2,setsar=1{fx}[v{i}]")
        elif fit_mode == FIT_BLUR:
            f.append(f"{head},split=2[s1_{i}][s2_{i}]")
            f.append(f"[s1_{i}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                     f"scale={sw}:{sh},boxblur=10:2,scale={W}:{H},eq=brightness=-0.08[bg{i}]")
            f.append(f"[s2_{i}]scale={W}:{H}:force_original_aspect_ratio=decrease[fg{i}]")
            f.append(f"[bg{i}][fg{i}]overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2,"
                     f"setsar=1{fx}[v{i}]")
        else:  # black bars
            f.append(f"{head},scale={W}:{H}:force_original_aspect_ratio=decrease,"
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


# ----------------------------------------------------------------------------
# Timeline with a red "Shorts limit" line
# ----------------------------------------------------------------------------
class ShortsTimeline(Timeline):
    def fit(self):
        super().fit()
        lim = getattr(self.win, "limit_s", 0)
        if lim:
            self.setFixedWidth(max(self.width(), int((lim + 5) * self.pps)))

    def paintEvent(self, e):
        super().paintEvent(e)
        lim = getattr(self.win, "limit_s", 0)
        if not lim:
            return
        x = int(lim * self.pps)
        p = QPainter(self)
        p.setPen(QPen(QColor("#ff4d4d"), 2, Qt.PenStyle.DashLine))
        p.drawLine(x, 0, x, self.height())
        p.setPen(QColor("#ff4d4d"))
        p.drawText(x + 5, 40, f"Shorts limit {fmt(lim)}")
        p.end()


# ----------------------------------------------------------------------------
# Export dialog
# ----------------------------------------------------------------------------
class ShortsExportDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export Short")
        f = QFormLayout(self)
        self.fps = QComboBox()
        self.fps.addItems(["24", "25", "30", "50", "60"])
        self.fps.setCurrentText("30")
        self.q = QComboBox()
        self.q.addItems(["High (bigger file)", "Balanced", "Small file"])
        self.q.setCurrentIndex(1)
        f.addRow("Frame rate", self.fps)
        f.addRow("Quality", self.q)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def values(self):
        return int(self.fps.currentText()), [18, 22, 27][self.q.currentIndex()]


# ----------------------------------------------------------------------------
# Shorts window
# ----------------------------------------------------------------------------
class ShortsWindow(MainWindow):
    # class-level defaults: MainWindow.__init__ calls refresh() before our __init__ finishes
    canvas_key = VERTICAL
    fit_mode = FIT_FILL
    limit_s = 60.0
    clipper = None

    def __init__(self, project_json=None):
        super().__init__()
        self.resize(1500, 940)

        # clip the video to the canvas so a "fill" crop never spills outside the frame
        self.clipper = QGraphicsRectItem(0, 0, self.pw, self.ph)
        self.clipper.setPen(QPen(Qt.PenStyle.NoPen))
        self.clipper.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        self.clipper.setFlag(QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape, True)
        self.scene.addItem(self.clipper)
        self.vitem.setParentItem(self.clipper)
        self.vitem.nativeSizeChanged.connect(lambda *_: self.apply_reframe())

        if project_json:
            self.proj.from_json(project_json)
            self.sel_clip = 0 if self.proj.clips else -1
            self.commit()
        else:
            self.refresh()

    # ------------------------------------------------------------------ UI
    def build_ui(self):
        original = vs.Timeline
        vs.Timeline = ShortsTimeline          # base build_ui creates its timeline from this name
        try:
            super().build_ui()
        finally:
            vs.Timeline = original

        # third toolbar row with the Shorts tools
        tb = QToolBar("Shorts")
        tb.setMovable(False)
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self.addToolBar(tb)
        self.act(tb, "🔄 Rotate Frame", self.flip_frame, None,
                 "Switch between vertical 9:16 and horizontal 16:9")
        self.act(tb, "✂ Trim End to Limit", self.trim_to_limit, None,
                 "Cut everything after the Shorts time limit")
        self.act(tb, "⏩ Speed Up to Fit", self.speed_to_fit, None,
                 "Speed the whole video up just enough to fit the limit")
        self.act(tb, "🎯 Keep Marked Range", self.keep_range, None,
                 "Keep only the part between Mark In (I) and Mark Out (O)")
        tb.addSeparator()
        self.act(tb, "📱 EXPORT SHORT", self.export, None, "Render the Short as MP4")

        tabs = self.findChild(QTabWidget)
        tabs.insertTab(0, self.build_shorts_tab(), "Shorts")
        tabs.setCurrentIndex(0)

    def build_shorts_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)

        # length meter
        g = QGroupBox("Shorts length")
        gl = QVBoxLayout(g)
        self.s_len = QLabel("")
        self.s_len.setStyleSheet("font-size:15px; font-weight:bold;")
        self.s_bar = QProgressBar()
        self.s_bar.setRange(0, 1000)
        self.s_bar.setTextVisible(False)
        self.s_bar.setFixedHeight(10)
        self.s_limit = QComboBox()
        self.s_limit.addItems(list(LIMITS))
        self.s_limit.currentTextChanged.connect(self.on_limit)
        row = QFormLayout()
        row.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        row.addRow("Maximum length", self.s_limit)
        gl.addWidget(self.s_len)
        gl.addWidget(self.s_bar)
        gl.addLayout(row)
        v.addWidget(g)

        # canvas
        g = QGroupBox("Frame")
        f = QFormLayout(g)
        f.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        self.s_canvas = QComboBox()
        self.s_canvas.addItems(list(CANVASES))
        self.s_canvas.currentTextChanged.connect(self.on_canvas)
        self.s_fit = QComboBox()
        self.s_fit.addItems(FIT_MODES)
        self.s_fit.currentTextChanged.connect(self.on_fit)
        self.s_note = QLabel("")
        self.s_note.setWordWrap(True)
        f.addRow("Shape", self.s_canvas)
        f.addRow("Reframe", self.s_fit)
        f.addRow(self.s_note)
        v.addWidget(g)

        # crop position
        self.s_pan_box = QGroupBox("Crop position of the selected clip")
        pl = QVBoxLayout(self.s_pan_box)
        self.s_pan = QSlider(Qt.Orientation.Horizontal)
        self.s_pan.setRange(0, 100)
        self.s_pan.setValue(50)
        self.s_pan.sliderPressed.connect(self.push)
        self.s_pan.valueChanged.connect(self.on_pan)
        lab = QHBoxLayout()
        lab.addWidget(QLabel("◀ left"))
        lab.addStretch()
        lab.addWidget(QLabel("right ▶"))
        pl.addWidget(self.s_pan)
        pl.addLayout(lab)
        r = QHBoxLayout()
        b1 = QPushButton("Centre")
        b1.clicked.connect(lambda: self.s_pan.setValue(50))
        b2 = QPushButton("Apply to all clips")
        b2.clicked.connect(self.pan_all)
        r.addWidget(b1)
        r.addWidget(b2)
        pl.addLayout(r)
        v.addWidget(self.s_pan_box)

        # tools
        g = QGroupBox("Make it fit")
        tl = QVBoxLayout(g)
        for text, fn in (("✂ Trim end to limit", self.trim_to_limit),
                         ("⏩ Speed up to fit limit", self.speed_to_fit),
                         ("🎯 Keep only marked range (I … O)", self.keep_range)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, ff=fn: ff())
            tl.addWidget(b)
        tl.addWidget(QLabel("To cut out a few parts instead: mark them with I / O,\n"
                            "then use ✖ Delete Range in the top toolbar."))
        v.addWidget(g)
        v.addStretch()

        # Never let Qt squash the controls: fixed minimum heights + a scroll area
        for combo in w.findChildren(QComboBox):
            combo.setMinimumHeight(30)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(18)
        for btn in w.findChildren(QPushButton):
            btn.setMinimumHeight(32)
        self.s_pan.setMinimumHeight(24)
        self.s_bar.setMinimumHeight(12)
        for lab in w.findChildren(QLabel):
            lab.setWordWrap(True)
            lab.setMinimumHeight(lab.sizeHint().height())
        for box in w.findChildren(QGroupBox):
            box.setMinimumHeight(box.sizeHint().height())
        w.setMinimumWidth(310)
        w.setMinimumHeight(w.sizeHint().height())

        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setWidget(w)
        return sa

    # ------------------------------------------------------------ canvas state
    def base_size(self):
        return CANVASES[self.canvas_key]

    def refresh(self):
        super().refresh()
        self.apply_reframe()
        self.update_shorts_panel()
        name = os.path.basename(self.proj_file) if self.proj_file else "Untitled"
        self.setWindowTitle(f"VidStudio Shorts - {name}")

    def on_canvas(self, text):
        if text and text != self.canvas_key:
            self.canvas_key = text
            self.refresh()

    def on_fit(self, text):
        if text and text != self.fit_mode:
            self.fit_mode = text
            self.refresh()

    def on_limit(self, text):
        self.limit_s = LIMITS.get(text, 60.0)
        self.timeline.fit()
        self.timeline.update()
        self.update_shorts_panel()

    def flip_frame(self):
        self.s_canvas.setCurrentText(HORIZONTAL if self.canvas_key != HORIZONTAL else VERTICAL)

    def cur_pan(self):
        i = self.sel_clip if 0 <= self.sel_clip < len(self.proj.clips) else self.cur_idx
        if 0 <= i < len(self.proj.clips):
            return getattr(self.proj.clips[i], "pan", 50.0)
        return 50.0

    def apply_reframe(self):
        """Position / scale the live preview the same way the export will."""
        if self.clipper is None:
            return
        W, H = self.pw, self.ph
        self.clipper.setRect(0, 0, W, H)
        ns = self.vitem.nativeSize()
        nw, nh = ns.width(), ns.height()
        self.vitem.setAspectRatioMode(Qt.AspectRatioMode.IgnoreAspectRatio)
        if nw <= 0 or nh <= 0:
            self.vitem.setSize(QSizeF(W, H))
            self.vitem.setPos(0, 0)
            return
        fill = self.fit_mode == FIT_FILL
        s = max(W / nw, H / nh) if fill else min(W / nw, H / nh)
        sw, sh = nw * s, nh * s
        pan = 0.5
        if 0 <= self.cur_idx < len(self.proj.clips):
            pan = getattr(self.proj.clips[self.cur_idx], "pan", 50.0) / 100.0
        x = (W - sw) * pan if fill else (W - sw) / 2
        self.vitem.setSize(QSizeF(sw, sh))
        self.vitem.setPos(x, (H - sh) / 2)

    def load_clip_for_time(self, T, play):
        super().load_clip_for_time(T, play)
        self.apply_reframe()

    def advance(self):
        super().advance()
        self.apply_reframe()

    # ------------------------------------------------------------ side panel
    def update_shorts_panel(self):
        if not hasattr(self, "s_len"):
            return
        total = self.proj.total()
        lim = self.limit_s
        over = total > lim + 0.05
        colour = "#ff6b6b" if over else "#6fd18a"
        self.s_len.setText(f"{fmt(total)} / {fmt(lim)}")
        self.s_len.setStyleSheet(f"font-size:15px; font-weight:bold; color:{colour};")
        self.s_bar.setValue(min(1000, int(total / lim * 1000)))
        self.s_bar.setStyleSheet(f"QProgressBar::chunk {{ background:{colour}; }}")
        if over:
            self.s_len.setToolTip(f"{fmt(total - lim)} too long - use Trim End or Speed Up to Fit")

        horizontal = self.canvas_key == HORIZONTAL
        self.s_note.setText(
            "⚠ A horizontal video is uploaded as a normal video, not a Short. "
            "Use Vertical or Square for Shorts." if horizontal else
            ("Blurred background is drawn in the exported file; the preview shows black bars."
             if self.fit_mode == FIT_BLUR else ""))
        self.s_note.setStyleSheet("color:#ffcc66;")

        for combo, val in ((self.s_canvas, self.canvas_key), (self.s_fit, self.fit_mode)):
            if combo.currentText() != val:
                combo.blockSignals(True)
                combo.setCurrentText(val)
                combo.blockSignals(False)

        ok = 0 <= self.sel_clip < len(self.proj.clips)
        self.s_pan_box.setEnabled(ok and self.fit_mode == FIT_FILL)
        self.s_pan.blockSignals(True)
        self.s_pan.setValue(int(self.cur_pan()))
        self.s_pan.blockSignals(False)

    def select_clip(self, i):
        super().select_clip(i)
        self.update_shorts_panel()

    def fill_clip_panel(self):
        super().fill_clip_panel()
        self.update_shorts_panel()

    def on_pan(self, val):
        i = self.sel_clip
        if not (0 <= i < len(self.proj.clips)):
            return
        if not self.s_pan.isSliderDown():
            self.push()                      # keyboard / click on the groove
        self.proj.clips[i].pan = float(val)
        self.apply_reframe()

    def pan_all(self):
        if not self.proj.clips:
            return
        self.push()
        val = float(self.s_pan.value())
        for c in self.proj.clips:
            c.pan = val
        self.apply_reframe()

    # --------------------------------------------------------- length helpers
    def trim_to_limit(self):
        lim, total = self.limit_s, self.proj.total()
        if not self.proj.clips:
            return
        if total <= lim + 0.01:
            QMessageBox.information(self, "Trim", f"Already within the limit ({fmt(total)} of {fmt(lim)}).")
            return
        self.push()
        keep, t0 = [], 0.0
        for c in self.proj.clips:
            if t0 >= lim - 0.1:
                break
            if t0 + c.length > lim:
                c.end = c.start + (lim - t0) * c.speed
            keep.append(c)
            t0 += c.length
        self.proj.clips = keep
        self.sel_clip = min(self.sel_clip, len(keep) - 1)
        self.T = min(self.T, self.proj.total())
        self.commit()

    def speed_to_fit(self):
        lim, total = self.limit_s, self.proj.total()
        if not self.proj.clips:
            return
        if total <= lim + 0.01:
            QMessageBox.information(self, "Speed up", f"Already within the limit ({fmt(total)} of {fmt(lim)}).")
            return
        factor = total / lim
        if factor > 2.0 and QMessageBox.question(
                self, "Speed up to fit",
                f"The video is {factor:.1f}x too long, so it would play {factor:.1f}x faster.\n"
                "That may look unnatural. Continue?") != QMessageBox.StandardButton.Yes:
            return
        self.push()
        for c in self.proj.clips:
            c.speed = min(8.0, round(c.speed * factor * 1.001, 3))
        self.commit()
        left = self.proj.total() - lim
        if left > 0.05:
            QMessageBox.information(self, "Speed up",
                                    f"Speed is capped at 8x, so it is still {fmt(left)} too long.\n"
                                    "Use Trim End to Limit or delete a range as well.")

    def keep_range(self):
        mk = self.marks()
        if not mk:
            QMessageBox.information(self, "Keep range",
                                    "Set a range first: move the playhead and press I (In), "
                                    "then move and press O (Out).")
            return
        self.push()
        inside = set(self._split_range(*mk))
        self.proj.clips = [c for i, c in enumerate(self.proj.clips) if i in inside]
        self.sel_clip = 0 if self.proj.clips else -1
        self.mark_in = self.mark_out = None
        self.T = 0.0
        self.commit()

    # ---------------------------------------------------------------- export
    def export(self):
        if not self.proj.clips:
            QMessageBox.information(self, "Export", "Nothing to export yet. Open a video first.")
            return
        total, lim = self.proj.total(), self.limit_s
        if total > lim + 0.05:
            box = QMessageBox(self)
            box.setWindowTitle("Too long for a Short")
            box.setText(f"Your video is {fmt(total)} but the limit is {fmt(lim)}.")
            b_trim = box.addButton("Trim end and export", QMessageBox.ButtonRole.AcceptRole)
            b_any = box.addButton("Export anyway", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is b_trim:
                self.trim_to_limit()
            elif box.clickedButton() is not b_any:
                return
        dlg = ShortsExportDialog(self)
        if not dlg.exec():
            return
        fps, crf = dlg.values()
        out, _ = QFileDialog.getSaveFileName(self, "Export Short", "my_short.mp4", "MP4 video (*.mp4)")
        if not out:
            return
        if not out.lower().endswith(".mp4"):
            out += ".mp4"
        self.playing = False
        self.player.pause()
        self.mplayer.pause()
        W, H = CANVASES[self.canvas_key]
        tmp = tempfile.mkdtemp(prefix="vidstudio_")
        ov_files = []
        for k, o in enumerate(self.proj.overlays):
            img = render_overlay(o, W, H)
            if img is None:
                continue
            png = os.path.join(tmp, f"ov{k}.png")
            img.save(png)
            ov_files.append((o, png, img.width(), img.height()))
        cmd = build_shorts_command(self.proj, W, H, fps, crf, out, ov_files, self.fit_mode)

        dlgp = QProgressDialog("Rendering Short...", "Cancel", 0, 1000, self)
        dlgp.setWindowTitle("Exporting")
        dlgp.setWindowModality(Qt.WindowModality.WindowModal)
        dlgp.setMinimumDuration(0)
        dlgp.setValue(0)
        self.worker = ExportWorker(cmd, self.proj.total())
        self.worker.progress.connect(lambda fr: dlgp.setValue(int(fr * 1000)))
        dlgp.canceled.connect(self.worker.cancel)

        def finished(ok, msg):
            dlgp.close()
            shutil.rmtree(tmp, ignore_errors=True)
            if ok:
                if QMessageBox.question(self, "Done", f"Saved:\n{out}\n\nShow it in the folder?") \
                        == QMessageBox.StandardButton.Yes and os.name == "nt":
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(out)])
            elif msg != "Cancelled":
                QMessageBox.critical(self, "Export failed", msg[-1500:])

        self.worker.done.connect(finished)
        self.worker.start()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(vs.DARK)
    w = ShortsWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()