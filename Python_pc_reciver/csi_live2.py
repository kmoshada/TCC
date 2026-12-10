#!/usr/bin/env python3
"""BuildGuard CSI - live visualizer and dual CSV logger.

Reads CSI,id,rssi,rate,noise,channel,ts_us,sig_len,rx_state,len,first_word,d0,...
from the ESP32-S3 firmware. Raw frames are saved unchanged in one CSV. A second
CSV stores processed-signal snapshots (JSON arrays) produced by the live DSP.

Install: pip install pyserial numpy scipy matplotlib
Run:     python buildguard_csi_updated.py -p /dev/ttyACM0 --label 0
         python buildguard_csi_updated.py -p COM5 --out data/raw.csv
         python buildguard_csi_updated.py -p /dev/ttyACM0 --no-derived-save
Press 0-9 in the plot window to change the label. Close the window or Ctrl+C to stop.
"""
import argparse
import collections
import csv
import json
import os
import threading
import time
from datetime import datetime

import numpy as np
import serial
import matplotlib
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation

try:
    from scipy.signal import butter, sosfiltfilt
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False

BP_LOW_HZ = 4.0
BP_HIGH_HZ = 45.0


class Shared:
    def __init__(self, window_s, label):
        maxlen = max(500, int(window_s * 300) + 100)
        self.lock = threading.Lock()
        self.t = collections.deque(maxlen=maxlen)
        self.amp = collections.deque(maxlen=maxlen)
        self.raw = collections.deque(maxlen=maxlen)
        self.rssi = collections.deque(maxlen=maxlen)
        self.label = label
        self.prev_ts = None
        self.t_acc = 0.0
        self.ncols = None
        self.mask = None
        self.n_ok = self.n_bad = self.n_badlen = 0
        self.rows_saved = self.derived_rows_saved = 0
        self.csv_path = self.derived_path = None
        self.last_stat = "waiting for STAT line..."
        self.bytes_rx = self.n_other = 0
        self.last_rx = time.time()
        self.last_derived_save = 0.0
        self.derived_lock = threading.Lock()


def hampel_filter_2d(matrix, half_win=3, n_sigmas=3.0):
    n, _ = matrix.shape
    if n < 2 * half_win + 1:
        return matrix.copy()
    windows = np.lib.stride_tricks.sliding_window_view(matrix, 2 * half_win + 1, axis=0)
    windows = np.moveaxis(windows, -1, 1)
    med = np.median(windows, axis=1)
    mad = 1.4826 * np.median(np.abs(windows - med[:, None, :]), axis=1)
    center = matrix[half_win:n-half_win]
    outliers = (mad > 1e-6) & (np.abs(center - med) > n_sigmas * mad)
    out = matrix.copy()
    out[half_win:n-half_win][outliers] = med[outliers]
    return out


def bandpass_filter_2d(matrix, fs, low_hz=BP_LOW_HZ, high_hz=BP_HIGH_HZ):
    nyq = fs / 2.0
    if matrix.shape[0] < 32 or low_hz <= 0 or high_hz >= nyq:
        return matrix - matrix.mean(axis=0)
    if HAS_SCIPY:
        sos = butter(4, [low_hz, high_hz], btype="bandpass", fs=fs, output="sos")
        try:
            return sosfiltfilt(sos, matrix, axis=0)
        except ValueError:
            return matrix - matrix.mean(axis=0)
    freq = np.fft.rfftfreq(matrix.shape[0], d=1.0/fs)
    spectrum = np.fft.rfft(matrix, axis=0)
    spectrum[(freq < low_hz) | (freq > high_hz), :] = 0
    return np.fft.irfft(spectrum, n=matrix.shape[0], axis=0)


def parse_csi(line):
    parts = line.split(",")
    if len(parts) < 12:
        return None
    try:
        length = int(parts[9])
        vals = np.fromiter((int(x) for x in parts[11:]), dtype=np.int16)
        if vals.size != length or length % 2:
            return None
        return {"id": int(parts[1]), "rssi": int(parts[2]), "rate": int(parts[3]),
                "noise": int(parts[4]), "channel": int(parts[5]), "ts": int(parts[6]),
                "sig_len": int(parts[7]), "rx_state": int(parts[8]), "len": length,
                "first_word": int(parts[10]), "vals": vals}
    except (ValueError, IndexError):
        return None


def open_serial(port, baud, dtr=False, reset=False):
    ser = serial.Serial()
    ser.port, ser.baudrate, ser.timeout = port, baud, 0.5
    ser.dtr, ser.rts = dtr, False
    ser.open()
    ser.dtr, ser.rts = dtr, False
    if reset:
        ser.dtr, ser.rts = False, True
        time.sleep(0.2)
        ser.rts, ser.dtr = False, dtr
    ser.reset_input_buffer()
    return ser


def reader_thread(sh, args, stop):
    fh = writer = ser = None
    first_open = True
    last_warn = 0.0
    while not stop.is_set():
        if ser is None:
            try:
                ser = open_serial(args.port, args.baud, args.dtr, args.reset and first_open)
                first_open = False
                sh.prev_ts = None
                sh.last_rx = time.time()
                print(f"[serial] connected to {args.port}")
            except (serial.SerialException, OSError) as exc:
                print(f"[serial] cannot open {args.port}: {exc}; retrying")
                time.sleep(1)
                continue
        try:
            raw_line = ser.readline()
        except (serial.SerialException, OSError) as exc:
            print(f"[serial] connection lost: {exc}; reconnecting")
            try: ser.close()
            except Exception: pass
            ser = None
            time.sleep(1)
            continue
        if not raw_line:
            now = time.time()
            if now - sh.last_rx > 5 and now - last_warn > 5:
                print(f"[warn] no ESP32 data for {now-sh.last_rx:.0f}s")
                last_warn = now
            continue
        sh.bytes_rx += len(raw_line)
        sh.last_rx = time.time()
        line = raw_line.decode("ascii", errors="ignore").strip()
        if line.startswith("CSI,"):
            rec = parse_csi(line)
            if rec is None:
                sh.n_bad += 1
                continue
            if sh.ncols is None:
                sh.ncols = rec["len"]
                print(f"[info] CSI length={sh.ncols} bytes; {sh.ncols//2} I/Q pairs")
            if rec["len"] != sh.ncols:
                sh.n_badlen += 1
                continue
            if sh.prev_ts is not None:
                sh.t_acc += ((rec["ts"] - sh.prev_ts) & 0xFFFFFFFF) * 1e-6
            sh.prev_ts = rec["ts"]
            raw_vals = rec["vals"].astype(np.float32)
            amp = np.hypot(raw_vals[0::2], raw_vals[1::2])
            if rec["first_word"] == 1:
                amp[:2] = 0.0
            with sh.lock:
                sh.t.append(sh.t_acc)
                sh.amp.append(amp.copy())
                sh.raw.append(raw_vals.copy())
                sh.rssi.append(rec["rssi"])
                sh.n_ok += 1
            if not args.no_save:
                if writer is None:
                    os.makedirs(os.path.dirname(sh.csv_path) or ".", exist_ok=True)
                    fh = open(sh.csv_path, "w", newline="")
                    writer = csv.writer(fh)
                    writer.writerow(["pc_time", "label", "id", "rssi", "rate", "noise_floor",
                                     "channel", "ts_us", "sig_len", "rx_state", "len", "first_word"]
                                    + [f"d{i}" for i in range(sh.ncols)])
                    print(f"[csv] raw frames -> {sh.csv_path}")
                writer.writerow([f"{time.time():.6f}", sh.label, rec["id"], rec["rssi"],
                                 rec["rate"], rec["noise"], rec["channel"], rec["ts"],
                                 rec["sig_len"], rec["rx_state"], rec["len"], rec["first_word"]]
                                + rec["vals"].tolist())
                sh.rows_saved += 1
                if sh.rows_saved % 100 == 0:
                    fh.flush()
        elif line.startswith("STAT,"):
            sh.last_stat = line
        elif line.startswith("INFO,"):
            print(f"[{line}]")
        elif line:
            sh.n_other += 1
            if args.verbose or sh.n_other <= 5:
                print(f"[esp] {line[:120]}")
    if fh:
        fh.flush(); fh.close()
    if ser is not None:
        try: ser.close()
        except Exception: pass


def write_derived_snapshot(sh, args, payload):
    """Append one analysis snapshot. Array-valued columns are JSON strings."""
    if args.no_save or args.no_derived_save:
        return
    with sh.derived_lock:
        if not os.path.exists(sh.derived_path):
            os.makedirs(os.path.dirname(sh.derived_path) or ".", exist_ok=True)
            with open(sh.derived_path, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["pc_time", "label", "window_start_s", "window_end_s", "sample_rate_hz",
                            "rssi_latest_dbm", "rssi_mean_dbm", "rssi_std_db",
                            "calculated_csi_amplitude_window_json", "hampel_amplitude_window_json",
                            "bandpass_amplitude_window_json", "pc1_waveform_json",
                            "fft_frequency_hz_json", "fft_magnitude_json",
                            "dominant_frequency_hz", "rms_activity_score"])
        with open(sh.derived_path, "a", newline="") as f:
            csv.writer(f).writerow([
                f"{time.time():.6f}", sh.label, payload["t0"], payload["t1"], payload["fs"],
                payload["rssi_latest"], payload["rssi_mean"], payload["rssi_std"],
                json.dumps(payload["amp"], separators=(",", ":")),
                json.dumps(payload["hampel"], separators=(",", ":")),
                json.dumps(payload["bandpass"], separators=(",", ":")),
                json.dumps(payload["pc1"], separators=(",", ":")),
                json.dumps(payload["fft_freq"], separators=(",", ":")),
                json.dumps(payload["fft_mag"], separators=(",", ":")),
                payload["peak"], payload["rms"]])
            sh.derived_rows_saved += 1


def run_gui(sh, args, stop):
    fig, axes = plt.subplots(4, 2, figsize=(15, 13))
    ax_raw, ax_rssi, ax_amp, ax_hampel, ax_bp, ax_pc, ax_fft, ax_rms = axes.flat
    fig.canvas.manager.set_window_title("BuildGuard CSI - Raw + Processed Live Viewer")
    image_handles = []
    for ax, title, cmap in [
        (ax_raw, "Raw CSI bytes (d0...dN)", "coolwarm"),
        (ax_amp, "Calculated CSI amplitude", "viridis"),
        (ax_hampel, "Hampel-filtered amplitude", "viridis"),
        (ax_bp, f"Band-pass amplitude ({BP_LOW_HZ:g}-{BP_HIGH_HZ:g} Hz)", "viridis")]:
        im = ax.imshow(np.zeros((8, 8)), aspect="auto", origin="lower", cmap=cmap,
                       interpolation="nearest")
        ax.set_title(title); ax.set_xlabel("time / frame"); ax.set_ylabel("CSI byte / subcarrier")
        image_handles.append(im)
    (ln_rssi,) = ax_rssi.plot([], [], lw=1)
    ax_rssi.set_title("RSSI (dBm)"); ax_rssi.set_xlabel("time (s)"); ax_rssi.grid(alpha=.3)
    (ln_pc,) = ax_pc.plot([], [], lw=1)
    ax_pc.set_title("PCA / PC1 waveform"); ax_pc.set_xlabel("time (s)"); ax_pc.grid(alpha=.3)
    (ln_fft,) = ax_fft.plot([], [], lw=1)
    peak_text = ax_fft.text(.98, .92, "", transform=ax_fft.transAxes, ha="right", va="top")
    ax_fft.set_title("FFT frequency spectrum"); ax_fft.set_xlabel("frequency (Hz)"); ax_fft.grid(alpha=.3)
    (ln_rms,) = ax_rms.plot([], [], lw=1, color="tab:red")
    ax_rms.set_title("RMS activity score (last 1 second)"); ax_rms.set_xlabel("time (s)"); ax_rms.grid(alpha=.3)
    rms_history = collections.deque(maxlen=3000)
    last_saved = [0.0]

    def on_key(event):
        if event.key and event.key.isdigit():
            sh.label = int(event.key)
            print(f"[label] -> {sh.label}")
    fig.canvas.mpl_connect("key_press_event", on_key)

    def update(_):
        with sh.lock:
            if len(sh.t) < 80:
                fig.suptitle(f"Waiting for CSI frames... good={sh.n_ok} bad={sh.n_bad}")
                return
            T = np.asarray(sh.t, dtype=float)
            A = np.asarray(sh.amp, dtype=float)
            RAW = np.asarray(sh.raw, dtype=float)
            R = np.asarray(sh.rssi, dtype=float)
        i0 = np.searchsorted(T, T[-1] - args.window)
        T, A, RAW, R = T[i0:], A[i0:], RAW[i0:], R[i0:]
        if len(T) < 60:
            return
        dt = np.diff(T); dt = dt[dt > 0]
        fs_est = 1.0 / np.median(dt) if dt.size else 0.0
        if fs_est <= 10:
            return
        fs = float(min(100.0, max(20.0, round(fs_est))))
        tu = np.arange(T[0], T[-1], 1.0/fs)
        if len(tu) < 64:
            return
        Au = np.column_stack([np.interp(tu, T, A[:, j]) for j in range(A.shape[1])])
        raw_u = np.column_stack([np.interp(tu, T, RAW[:, j]) for j in range(RAW.shape[1])])
        hamp = hampel_filter_2d(Au)
        bp = bandpass_filter_2d(hamp, fs)
        # Select active subcarriers using the amplitude mean, then PCA on band-passed values.
        if sh.mask is None and len(Au) >= 100:
            sh.mask = Au.mean(axis=0) > 0.5
        mask = sh.mask if sh.mask is not None else np.ones(Au.shape[1], dtype=bool)
        if mask.sum() < 2:
            mask = np.ones(Au.shape[1], dtype=bool)
        X = bp[:, mask]
        X = X - X.mean(axis=0)
        try:
            _, _, vt = np.linalg.svd(X, full_matrices=False)
            pc1 = X @ vt[0]
            if np.sum(vt[0]) < 0: pc1 = -pc1
        except np.linalg.LinAlgError:
            return
        nfft = min(len(pc1), max(32, int(2.0*fs)))
        segment = pc1[-nfft:] - np.mean(pc1[-nfft:])
        fft_mag = np.abs(np.fft.rfft(segment*np.hanning(nfft))) / max(nfft/2.0, 1)
        fft_freq = np.fft.rfftfreq(nfft, d=1.0/fs)
        fft_mag[fft_freq < 0.5] = 0
        peak = float(fft_freq[np.argmax(fft_mag)]) if len(fft_mag) else 0.0
        last1 = tu >= tu[-1]-1.0
        rms = float(np.sqrt(np.mean(pc1[last1]**2))) if last1.sum() >= 5 else float(np.sqrt(np.mean(pc1**2)))

        # Heatmaps: raw byte index, amplitude subcarrier, Hampel, and band-pass.
        mats = [raw_u.T, Au.T, hamp.T, bp.T]
        for im, mat in zip(image_handles, mats):
            im.set_data(mat)
            im.set_extent([tu[0], tu[-1], 0, mat.shape[0]])
            lim = max(float(np.nanpercentile(np.abs(mat), 98)), 1e-3)
            im.set_clim(-lim, lim) if mat is mats[0] or mat is mats[3] else im.set_clim(0, lim)
        ln_rssi.set_data(T, R)
        ax_rssi.set_xlim(T[0], T[-1]); rpad = max(2, float(np.ptp(R))*0.1)
        ax_rssi.set_ylim(float(np.min(R))-rpad, float(np.max(R))+rpad)
        ln_pc.set_data(tu, pc1); ax_pc.set_xlim(tu[0], tu[-1])
        ppad = max(float(np.ptp(pc1))*0.15, 1e-3)
        ax_pc.set_ylim(float(np.min(pc1))-ppad, float(np.max(pc1))+ppad)
        ln_fft.set_data(fft_freq, fft_mag); ax_fft.set_xlim(0, fs/2)
        ax_fft.set_ylim(0, max(float(fft_mag.max())*1.2, 1e-3))
        peak_text.set_text(f"dominant: {peak:.2f} Hz")
        rms_history.append((float(tu[-1]), rms))
        rt = np.array([v[0] for v in rms_history]); rv = np.array([v[1] for v in rms_history])
        ln_rms.set_data(rt, rv); ax_rms.set_xlim(max(rt[0], rt[-1]-60), rt[-1]+1e-3)
        ax_rms.set_ylim(0, max(float(rv.max())*1.2, 1e-3))

        # Save one derived snapshot every --derived-interval seconds (not every animation redraw).
        now = time.time()
        if not args.no_save and not args.no_derived_save and now-last_saved[0] >= args.derived_interval:
            payload = {"t0": float(tu[0]), "t1": float(tu[-1]), "fs": fs,
                       "rssi_latest": float(R[-1]), "rssi_mean": float(np.mean(R)),
                       "rssi_std": float(np.std(R)), "amp": Au.T.tolist(),
                       "hampel": hamp.T.tolist(), "bandpass": bp.T.tolist(),
                       "pc1": pc1.tolist(), "fft_freq": fft_freq.tolist(),
                       "fft_mag": fft_mag.tolist(), "peak": peak, "rms": rms}
            write_derived_snapshot(sh, args, payload)
            last_saved[0] = now
        fig.suptitle(f"label={sh.label} | estimated frame rate={fs_est:.1f} Hz | RSSI={R[-1]:.0f} dBm | "
                     f"raw rows={sh.rows_saved} derived snapshots={sh.derived_rows_saved} | "
                     f"bad={sh.n_bad} bad-length={sh.n_badlen}\n{sh.last_stat}", fontsize=9)

    anim = FuncAnimation(fig, update, interval=250, cache_frame_data=False)
    fig.tight_layout(rect=(0, 0, 1, .96))
    plt.show()
    stop.set()
    return anim


def gui_available():
    backend = matplotlib.get_backend().lower()
    if backend in ("agg", "pdf", "ps", "svg", "cairo", "template", "pgf"):
        print(f"[gui] backend '{backend}' cannot open a window; use --no-plot or install Tk/Qt")
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description="BuildGuard CSI live visualizer + raw/derived CSV logger")
    ap.add_argument("-p", "--port", required=True, help="COM5 or /dev/ttyACM0")
    ap.add_argument("-b", "--baud", type=int, default=921600)
    ap.add_argument("-o", "--out", default=None, help="raw CSV path")
    ap.add_argument("--derived-out", default=None, help="derived snapshot CSV path")
    ap.add_argument("--derived-interval", type=float, default=1.0,
                    help="seconds between derived CSV snapshots (default: 1)")
    ap.add_argument("--label", type=int, default=0)
    ap.add_argument("--window", type=float, default=10.0)
    ap.add_argument("--no-plot", action="store_true", help="serial logging only; no GUI")
    ap.add_argument("--no-save", action="store_true", help="disable both raw and derived CSV saving")
    ap.add_argument("--no-derived-save", action="store_true", help="save raw CSV only")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--dtr", action="store_true")
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    if args.derived_interval <= 0:
        ap.error("--derived-interval must be greater than zero")
    sh = Shared(args.window, args.label)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    sh.csv_path = args.out or os.path.join("data", f"csi_raw_{stamp}.csv")
    sh.derived_path = args.derived_out or os.path.join("data", f"csi_derived_{stamp}.csv")
    stop = threading.Event()
    th = threading.Thread(target=reader_thread, args=(sh, args, stop), daemon=True)
    th.start()
    try:
        if args.no_plot or not gui_available():
            print("[info] GUI disabled. Derived DSP snapshots require the live plot; raw CSI logging continues.")
            while not stop.is_set():
                time.sleep(2)
                print(f"bytes={sh.bytes_rx} good={sh.n_ok} bad={sh.n_bad} raw_saved={sh.rows_saved} | {sh.last_stat}")
        else:
            run_gui(sh, args, stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set(); th.join(timeout=3)
        if not args.no_save:
            print(f"[done] raw frames: {sh.rows_saved} -> {sh.csv_path}")
            if not args.no_derived_save:
                print(f"[done] derived snapshots: {sh.derived_rows_saved} -> {sh.derived_path}")

if __name__ == "__main__":
    main()
