"""BuildGuard CSI desktop app: record, monitor, upload."""
import json, multiprocessing as mp, queue, re, shutil, sys, threading, time
from collections import deque
from datetime import datetime
from pathlib import Path
import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtWidgets as W
from serial.tools import list_ports
import dsp, recorder, uploader


class App(W.QMainWindow):
    uploaded = QtCore.Signal(bool, str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("BuildGuard CSI")
        self.resize(950, 650)
        self.cfg, self.proc = uploader.load(), None
        self.points = deque(maxlen=3000)
        self.preview = mp.Value("b", False)
        self.derived_path = None
        self.derived_rows_saved = 0
        self.last_derived_save = 0.0
        self.derived_error = ""
        self.tabs = W.QTabWidget()
        self.setCentralWidget(self.tabs)
        self.build_record()
        self.build_sessions()
        self.build_settings()
        self.uploaded.connect(self.upload_done)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(200)
        self.refresh_ports()
        self.refresh_sessions()

    def spin(self, lo, hi, val, suffix=""):
        s = W.QSpinBox()
        s.setRange(lo, hi)
        s.setValue(int(val))
        s.setSuffix(suffix)
        return s

    def button(self, text, fn):
        b = W.QPushButton(text)
        b.clicked.connect(fn)
        return b

    def build_record(self):
        page = W.QWidget()
        layout = W.QHBoxLayout(page)
        form = W.QFormLayout()
        self.port = W.QComboBox()
        self.machine = W.QLineEdit("sewing-01")
        self.label = self.spin(0, 9, 0)
        self.note = W.QLineEdit()
        self.note.setPlaceholderText("Sensor positions, fault, operator")
        self.duration = self.spin(0, 86400, 60, " s")
        self.duration.setSpecialValueText("Until I stop")
        self.countdown = self.spin(0, 60, 5, " s")
        self.live = W.QCheckBox("Show live view")
        self.live.toggled.connect(self.toggle_live)
        self.derived_save = W.QCheckBox("Save derived CSV")
        self.derived_save.setToolTip("Save processed signal snapshots beside the raw recording.")
        self.derived_save.toggled.connect(self.derived_toggled)
        self.derived_interval = W.QDoubleSpinBox()
        self.derived_interval.setRange(0.25, 60.0)
        self.derived_interval.setDecimals(2)
        self.derived_interval.setSingleStep(0.25)
        self.derived_interval.setValue(1.0)
        self.derived_interval.setSuffix(" s")
        self.derived_interval.setEnabled(False)
        for name, widget in [("Port", self.port), ("Machine", self.machine), ("Label", self.label),
                             ("Note", self.note), ("Stop after", self.duration),
                             ("Start delay", self.countdown)]:
            form.addRow(name, widget)
        self.inputs = [self.port, self.machine, self.label, self.note, self.duration, self.countdown]
        form.addRow(self.button("Refresh ports", self.refresh_ports))
        form.addRow(self.live)
        form.addRow(self.derived_save)
        form.addRow("Derived snapshot interval", self.derived_interval)
        self.rec_btn = self.button("Start recording", lambda: self.start(True))
        self.mon_btn = self.button("Monitor without saving", lambda: self.start(False))
        self.stop_btn = self.button("Stop", self.stop)
        self.stop_btn.setEnabled(False)
        for b in (self.rec_btn, self.mon_btn, self.stop_btn):
            form.addRow(b)
        self.health = W.QLabel("Ready")
        self.health.setWordWrap(True)
        form.addRow(self.health)
        side = W.QWidget()
        side.setLayout(form)
        side.setFixedWidth(320)
        layout.addWidget(side)
        self.plots = pg.GraphicsLayoutWidget()
        titles = ["How much the signal is changing", "Change per subcarrier over time",
                  "Strongest frequencies (Hz)", "Raw mean amplitude"]
        self.panels = [pg.PlotItem(title=name) for name in titles]
        change, heat, spec, raw = self.panels
        self.signal = change.plot(pen=pg.mkPen("#4fc3f7", width=2))
        self.spectrum = spec.plot(pen=pg.mkPen("#ffb74d", width=2))
        self.raw_line = raw.plot(pen=pg.mkPen("#cccccc"))
        self.image = pg.ImageItem(axisOrder="row-major")
        self.image.setColorMap(pg.colormap.get("viridis"))
        heat.addItem(self.image)
        self.bounds, self.zoomed = {}, set()
        for i, panel in enumerate(self.panels):
            panel.disableAutoRange()
            panel.hideButtons()
            panel.getViewBox().sigRangeChangedManually.connect(lambda *_, i=i: self.zoomed.add(i))
        self.choices = []
        for name, shown in zip(titles, [True, True, True, False]):
            box = W.QCheckBox(name)
            box.setChecked(shown)
            box.toggled.connect(self.arrange_plots)
            form.addRow(box)
            self.choices.append(box)
        form.addRow(self.button("Reset zoom", self.reset_zoom))
        self.refresh_btn = self.button("Refresh", self.refresh_app)
        form.addRow(self.refresh_btn)
        self.arrange_plots()
        self.plots.setVisible(False)
        layout.addWidget(self.plots, 1)
        self.tabs.addTab(page, "Record and monitor")

    def fit(self, i):
        """Set graph i to its data's range. Same data always gives the same view."""
        if i in self.bounds:
            x0, x1, y0, y1 = self.bounds[i]
            self.panels[i].setRange(xRange=(x0, max(x1, x0 + 1e-3)),
                                    yRange=(y0, max(y1, y0 + 1e-3)), padding=0.02)

    def show_range(self, i, x, y):
        self.bounds[i] = (float(np.min(x)), float(np.max(x)), float(np.min(y)), float(np.max(y)))
        if i not in self.zoomed:  # leave a graph alone while the user is zoomed in
            self.fit(i)

    def reset_zoom(self):
        self.zoomed.clear()
        for i in range(len(self.panels)):
            self.fit(i)

    def arrange_plots(self):
        self.plots.clear()
        for box, panel in zip(self.choices, self.panels):
            if box.isChecked():
                self.plots.addItem(panel)
                self.plots.nextRow()

    def refresh_app(self):
        """Reload ports and sessions and clear the graphs. Settings stay as they are."""
        current = self.port.currentText()
        self.refresh_ports()
        if current:
            self.port.setCurrentText(current)
        self.clear_graphs()
        self.refresh_sessions()
        self.message.clear()
        self.saved_note.clear()
        self.health.setText("Refreshed")

    def clear_graphs(self):
        self.points.clear()
        self.signal.clear()
        self.spectrum.clear()
        self.raw_line.clear()
        self.image.clear()
        self.bounds.clear()
        self.zoomed.clear()

    def reset_app(self):
        answer = W.QMessageBox.question(
            self, "Reset app",
            "Restore all settings and fields to their defaults? This also removes the upload "
            "URL and token. Recorded files are not deleted.")
        if answer != W.QMessageBox.Yes:
            return
        try:
            uploader.save(dict(uploader.DEFAULTS))
        except OSError as exc:
            return self.health.setText(f"Reset failed: {exc}")
        self.cfg = dict(uploader.DEFAULTS)
        for key, w in self.fields.items():
            if isinstance(w, W.QCheckBox):
                w.setChecked(self.cfg[key])
            else:
                w.setText(str(self.cfg[key]))
        self.machine.setText("sewing-01")
        self.note.clear()
        self.label.setValue(0)
        self.duration.setValue(60)
        self.countdown.setValue(5)
        self.live.setChecked(False)
        self.derived_save.setChecked(False)
        self.derived_interval.setValue(1.0)
        for box, shown in zip(self.choices, [True, True, True, False]):
            box.setChecked(shown)
        self.refresh_app()
        self.health.setText("App reset to defaults")

    def toggle_live(self, on):
        self.points.clear()
        self.plots.setVisible(on)
        self.sync_preview()

    def derived_toggled(self, on):
        self.derived_interval.setEnabled(on)
        self.sync_preview()

    def derived_active(self):
        return (self.proc is not None and getattr(self, "mode", None) == "Recording"
                and self.derived_save.isChecked() and self.derived_path is not None)

    def sync_preview(self):
        self.preview.value = self.live.isChecked() or self.derived_active()

    def refresh_ports(self):
        self.port.clear()
        self.port.addItems([p.device for p in list_ports.comports()])
        self.port.setEditable(True)
        if self.cfg["port"]:
            self.port.setCurrentText(self.cfg["port"])

    def start(self, save):
        port = self.port.currentText().strip()
        if not port:
            return self.health.setText("Choose a serial port first.")
        path = None
        if save:
            try:
                folder = uploader.data_dir(self.cfg)
                folder.mkdir(parents=True, exist_ok=True)
                if shutil.disk_usage(folder).free < 500e6:
                    return self.health.setText("Less than 500 MB free. Clear space first.")
            except OSError as exc:
                return self.health.setText(f"Cannot use the data folder: {exc}")
            machine = re.sub(r"[^\w-]", "_", self.machine.text().strip()) or "machine"
            path = folder / f"{machine}_L{self.label.value()}_{datetime.now():%Y%m%d_%H%M%S}.csv"
        self.cfg["port"] = port
        uploader.save(self.cfg)
        meta = dict(machine=self.machine.text(), label=self.label.value(), note=self.note.text(),
                    duration=self.duration.value() if save else 0,
                    countdown=self.countdown.value() if save else 0)
        if not save:
            self.live.setChecked(True)
        self.points.clear()
        self.derived_path = path.with_name(f"{path.stem}_derived.csv") if save else None
        self.derived_rows_saved = 0
        self.last_derived_save = 0.0
        self.derived_error = ""
        self.stop_event, self.out = mp.Event(), mp.Queue(maxsize=200)
        self.proc = mp.Process(target=recorder.run, daemon=True,
                               args=(dict(self.cfg), path, meta, self.stop_event, self.preview, self.out))
        self.mode = "Recording" if save else "Monitoring"
        self.proc.start()
        self.set_busy(True)
        self.sync_preview()

    def set_busy(self, busy):
        for w in self.inputs + [self.rec_btn, self.mon_btn, self.refresh_btn, self.reset_btn]:
            w.setEnabled(not busy)
        self.derived_save.setEnabled(not busy or self.mode == "Recording")
        self.derived_interval.setEnabled(
            self.derived_save.isChecked() and (not busy or self.mode == "Recording"))
        self.stop_btn.setEnabled(busy)

    def stop(self):
        if self.proc:
            self.stop_event.set()

    def poll(self):
        if not self.proc:
            return
        alive = self.proc.is_alive()
        try:
            while True:
                kind, data = self.out.get_nowait()
                if kind == "preview":
                    self.points.extend(data)
                elif kind == "status":
                    self.show_status(data)
                else:
                    return self.finish(data)
        except queue.Empty:
            if not alive:
                return self.finish({"error": "Recorder stopped unexpectedly.", "saved": None})
        if self.live.isChecked() or self.derived_active():
            self.draw()

    def show_status(self, s):
        if s["countdown"]:
            return self.health.setText(f"Starting in {s['countdown']} s")
        low = "\nWarning: frame rate is low." if s["rate"] < self.cfg["min_rate"] else ""
        derived_error = f"\nDerived CSV error: {self.derived_error}" if self.derived_error else ""
        self.health.setText(f"{self.mode}: {s['elapsed']:.0f} s\n{s['rate']:.0f} frames/s\n"
                            f"{s['frames']} frames, {s['lost']} lost, {s['bad']} bad{low}"
                            f"{derived_error}")

    def draw(self):
        if len(self.points) < 100:
            return
        data = np.array(self.points)
        data = data[data[:, 0] >= data[-1, 0] - 10]
        t, rssi, raw_amp = data[:, 0], data[:, 2], data[:, 3:]
        amp = raw_amp / data[:, 1, None]
        self.raw_line.setData(t, data[:, 1])
        self.show_range(3, t, data[:, 1])
        if len(t) < 100:
            return
        amp = amp[:, amp.mean(axis=0) > 0.1]
        dev = amp - np.median(amp, axis=0)
        change = np.convolve(np.abs(dev).mean(axis=1), np.ones(25) / 25, mode="valid")
        self.signal.setData(t[24:], change)
        self.show_range(0, t[24:], change)
        self.image.setImage(np.abs(dev).T, levels=(0, max(np.percentile(np.abs(dev), 98), 1e-3)))
        self.image.setRect(QtCore.QRectF(t[0], 0, t[-1] - t[0], amp.shape[1]))
        self.show_range(1, t, [0, amp.shape[1]])
        step = np.median(np.diff(t))
        if step <= 0:
            return
        pc1 = dev @ np.linalg.svd(dev, full_matrices=False)[2][0]
        grid = np.arange(t[0], t[-1], step)
        x = np.interp(grid, t, pc1)
        mag = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x))))
        freq = np.fft.rfftfreq(len(x), step)
        self.spectrum.setData(freq[freq >= 1], mag[freq >= 1])
        self.show_range(2, freq[freq >= 1], mag[freq >= 1])
        now = time.monotonic()
        if (self.derived_active() and self.derived_path is not None
                and now - self.last_derived_save >= self.derived_interval.value()):
            payload = dsp.build_snapshot(t, raw_amp, rssi)
            if payload is not None:
                try:
                    dsp.append_snapshot(self.derived_path, self.label.value(), payload)
                except OSError as exc:
                    self.derived_error = str(exc)
                    self.derived_save.setChecked(False)
                    self.health.setText(f"Derived CSV error: {exc}")
                else:
                    self.last_derived_save = now
                    self.derived_rows_saved += 1

    def finish(self, result):
        self.proc.join(timeout=3)
        self.proc = None
        self.set_busy(False)
        saved = result["saved"]
        message = result["error"] or (f"Saved {Path(saved).name}" if saved else "Stopped")
        if saved and self.derived_path is not None:
            if self.derived_error:
                message += f"\nDerived CSV error: {self.derived_error}"
            elif self.derived_rows_saved:
                message += (f"\nDerived CSV: {self.derived_path.name} "
                            f"({self.derived_rows_saved} snapshots)")
            elif self.derived_save.isChecked():
                message += "\nDerived CSV: no snapshots were ready before recording ended."
        self.health.setText(message)
        self.sync_preview()
        self.refresh_sessions()
        if saved and self.cfg["auto_upload"]:
            meta = json.loads(Path(saved).with_suffix(".json").read_text())
            if meta["quality"] == "good":
                self.send([Path(saved)])

    def build_sessions(self):
        page = W.QWidget()
        layout = W.QVBoxLayout(page)
        self.table = W.QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["File", "Label", "Seconds", "Frames/s", "Quality", "Uploaded"])
        self.table.horizontalHeader().setSectionResizeMode(0, W.QHeaderView.Stretch)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        layout.addWidget(self.table)
        self.upload_btn = self.button("Upload selected", self.upload_selected)
        layout.addWidget(self.upload_btn)
        self.message = W.QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.tabs.addTab(page, "Sessions")

    def refresh_sessions(self):
        self.files = []
        self.table.setRowCount(0)
        for side in sorted(uploader.data_dir(self.cfg).glob("*.json"), reverse=True):
            try:
                m = json.loads(side.read_text())
                values = [side.stem, m["label"], m["duration_s"], m["rate_hz"], m["quality"],
                          "yes" if m["uploaded"] else "no"]
            except (OSError, ValueError, KeyError):
                continue
            row = self.table.rowCount()
            self.table.insertRow(row)
            for col, value in enumerate(values):
                self.table.setItem(row, col, W.QTableWidgetItem(str(value)))
            self.files.append(side.with_suffix(".csv"))

    def upload_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if rows:
            self.send([self.files[r] for r in rows])

    def send(self, paths):
        self.upload_btn.setEnabled(False)
        self.message.setText("Uploading...")
        cfg = dict(self.cfg)

        def work():
            results = [uploader.upload(cfg, p) for p in paths]
            self.uploaded.emit(all(ok for ok, _ in results), "\n".join(m for _, m in results))
        threading.Thread(target=work, daemon=True).start()

    def upload_done(self, ok, text):
        self.upload_btn.setEnabled(True)
        self.message.setText(text)
        self.refresh_sessions()

    def build_settings(self):
        page = W.QWidget()
        form = W.QFormLayout(page)
        self.fields = {}
        for key, name in [("url", "Upload URL"), ("auth_header", "Token header name"),
                          ("token", "Token value"), ("file_field", "File field name"),
                          ("meta_field", "Metadata field name"), ("timeout", "Upload timeout (s)"),
                          ("auto_upload", "Upload good sessions automatically"),
                          ("data_dir", "Data folder"),
                          ("use_script_dir", "Save in a data folder beside the app"), ("baud", "Baud rate"),
                          ("min_rate", "Minimum frames/s"), ("max_loss", "Maximum loss (%)")]:
            value = self.cfg[key]
            if isinstance(value, bool):
                w = W.QCheckBox()
                w.setChecked(value)
            else:
                w = W.QLineEdit(str(value))
            if key == "token":
                w.setEchoMode(W.QLineEdit.Password)
            self.fields[key] = w
            form.addRow(name, w)
        box, folder = self.fields["use_script_dir"], self.fields["data_dir"]
        box.toggled.connect(folder.setDisabled)
        folder.setDisabled(box.isChecked())
        form.addRow(self.button("Save settings", self.save_settings))
        self.reset_btn = self.button("Reset app", self.reset_app)
        form.addRow(self.reset_btn)
        self.saved_note = W.QLabel()
        form.addRow(self.saved_note)
        self.tabs.addTab(page, "Settings")

    def save_settings(self):
        new = dict(self.cfg)
        try:
            for key, w in self.fields.items():
                kind = type(uploader.DEFAULTS[key])
                new[key] = w.isChecked() if kind is bool else kind(w.text().strip())
            uploader.save(new)
        except (ValueError, OSError) as exc:
            return self.saved_note.setText(f"Not saved: {exc}")
        self.cfg = new
        self.saved_note.setText("Settings saved")
        self.refresh_sessions()

    def closeEvent(self, event):
        if self.proc:
            self.stop_event.set()
            while self.proc:
                self.poll()
                QtCore.QThread.msleep(50)
        event.accept()


if __name__ == "__main__":
    mp.freeze_support()
    qt = W.QApplication(sys.argv)
    window = App()
    window.show()
    sys.exit(qt.exec())
