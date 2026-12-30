#!/usr/bin/env python3
"""
BuildGuard CSI - Live Visualizer & CSV Data Logger

Reads the serial stream from the ESP32-S3 firmware (main.c v2.1), then:
- saves every valid raw CSI frame to a CSV file (int8 values + metadata + label)
- shows 4 live signal plots (no fault classification):
  1. CSI amplitude heat-map (subcarriers x time)
  2. First principal component (PC1) vibration waveform
  3. FFT frequency spectrum of PC1 (dominant vibration Hz)
  4. Vibration activity score (rolling 1 s RMS amplitude energy)

Install:   pip install pyserial numpy scipy matplotlib
Run:       python csi_live.py -p COM5
           python csi_live.py -p /dev/ttyACM0 --label 0
           python csi_live.py -p /dev/ttyACM0 --raw       (plot unfiltered CSI)

While running, press a digit key 0-9 in the plot window to update the label
written to the CSV file. Press q or close the window to quit.
"""

import argparse
import collections
import csv
import os
import threading
import time
from datetime import datetime

import numpy as np
import serial
import matplotlib
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation

# [UPDATE 1] Optional SciPy Butterworth filter with zero-dependency NumPy FFT fallback
try:
    from scipy.signal import butter, sosfiltfilt
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False


# [UPDATE 2] Vibration pass-band (4-16 Hz) used purely for clean plot visualization
# (removes slow human walking < 4 Hz and high-frequency RF packet noise > 16 Hz)
BP_LOW_HZ = 4.0
BP_HIGH_HZ = 16.0


# --------------------------------------------------------------------------- #
# Shared state between serial reader thread and GUI
# --------------------------------------------------------------------------- #
class Shared:
    def __init__(self, window_s, label):
        maxlen = int(window_s * 250) + 50
        self.lock = threading.Lock()
        self.t = collections.deque(maxlen=maxlen)      # seconds (hardware clock)
        self.amp = collections.deque(maxlen=maxlen)    # np.array per frame
        self.rssi = collections.deque(maxlen=maxlen)
        self.t_acc = 0.0
        self.prev_ts = None
        self.ncols = None
        self.mask = None                               # valid subcarriers
        self.label = label
        self.n_ok = 0
        self.n_bad = 0
        self.n_badlen = 0
        self.last_stat = "waiting for STAT line..."
        self.last_info = ""
        self.rows_saved = 0
        self.csv_path = None
        self.bytes_rx = 0
        self.n_other = 0
        self.last_rx = time.time()


# [UPDATE 3] Signal-conditioning helpers for cleaner live visualization
def hampel_filter_2d(matrix: np.ndarray, half_win: int = 3, n_sigmas: float = 3.0) -> np.ndarray:
    """Vectorized sliding Hampel filter across time (axis 0) to remove RF outlier spikes."""
    n_samples, _ = matrix.shape
    if n_samples < (2 * half_win + 1):
        return matrix.copy()

    win_len = 2 * half_win + 1
    windows = np.lib.stride_tricks.sliding_window_view(matrix, win_len, axis=0)
    windows = np.moveaxis(windows, -1, 1)

    med = np.median(windows, axis=1)
    mad = 1.4826 * np.median(np.abs(windows - med[:, None, :]), axis=1)
    center = matrix[half_win : n_samples - half_win]

    outliers = (mad > 1e-6) & (np.abs(center - med) > n_sigmas * mad)
    out = matrix.copy()
    center_out = out[half_win : n_samples - half_win]
    center_out[outliers] = med[outliers]
    return out


def bandpass_filter_2d(matrix: np.ndarray, fs: float, low_hz: float, high_hz: float) -> np.ndarray:
    """Zero-phase band-pass filter across time (axis 0) for plot visualization."""
    nyq = 0.5 * fs
    if high_hz >= nyq or low_hz <= 0 or matrix.shape[0] < 32:
        return matrix - matrix.mean(axis=0)

    if HAS_SCIPY:
        sos = butter(4, [low_hz, high_hz], btype="bandpass", fs=fs, output="sos")
        return sosfiltfilt(sos, matrix, axis=0)

    freqs = np.fft.rfftfreq(matrix.shape[0], d=1.0 / fs)
    spec = np.fft.rfft(matrix, axis=0)
    mask = (freqs >= low_hz) & (freqs <= high_hz)
    spec[~mask, :] = 0.0
    return np.fft.irfft(spec, n=matrix.shape[0], axis=0)


def parse_csi(line):
    """CSI,id,rssi,rate,noise,channel,ts_us,sig_len,rx_state,len,first_word,d0,d1,..."""
    parts = line.split(",")
    if len(parts) < 12:
        return None
    try:
        length = int(parts[9])
        vals = np.fromiter((int(x) for x in parts[11:]), dtype=np.int16)
        if vals.size != length or length % 2:
            return None
        return dict(
            id=int(parts[1]), rssi=int(parts[2]), rate=int(parts[3]),
            noise=int(parts[4]), channel=int(parts[5]), ts=int(parts[6]),
            sig_len=int(parts[7]), rx_state=int(parts[8]), len=length,
            first_word=int(parts[10]), vals=vals,
        )
    except ValueError:
        return None


def open_serial(port, baud, dtr=False, reset=False):
    """Open serial port without resetting ESP32-S3 unless --reset is requested."""
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = 0.5
    ser.dtr = dtr
    ser.rts = False
    ser.open()
    ser.dtr = dtr
    ser.rts = False
    if reset:
        ser.dtr = False
        ser.rts = True
        time.sleep(0.2)
        ser.rts = False
        ser.dtr = dtr
    ser.reset_input_buffer()
    return ser


def reader_thread(sh, args, stop):
    fh = None
    writer = None
    ser = None
    first_open = True
    last_warn = 0.0

    while not stop.is_set():
        if ser is None:
            try:
                ser = open_serial(args.port, args.baud, dtr=args.dtr,
                                  reset=(args.reset and first_open))
                first_open = False
                sh.prev_ts = None
                sh.last_rx = time.time()
                print(f"[serial] connected to {args.port}"
                      + (" (chip reset requested)" if args.reset else ""))
            except (serial.SerialException, OSError) as e:
                print(f"[serial] cannot open {args.port}: {e} -- retrying...")
                time.sleep(1.0)
                continue

        try:
            raw = ser.readline()
        except (serial.SerialException, OSError) as e:
            print(f"[serial] lost connection ({e}); reconnecting...")
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            time.sleep(1.0)
            continue

        if not raw:
            now = time.time()
            if now - sh.last_rx > 5 and now - last_warn > 5:
                print(f"[warn] no data from ESP32 for {now - sh.last_rx:.0f} s "
                      f"(bytes={sh.bytes_rx}). Try --reset or --dtr.")
                last_warn = now
            continue

        sh.bytes_rx += len(raw)
        sh.last_rx = time.time()
        line = raw.decode("ascii", errors="ignore").strip()

        if line.startswith("CSI,"):
            rec = parse_csi(line)
            if rec is None:
                sh.n_bad += 1
                continue

            if sh.ncols is None:
                sh.ncols = rec["len"]
                print(f"[info] CSI length = {sh.ncols} values "
                      f"({sh.ncols // 2} subcarriers)")
            if rec["len"] != sh.ncols:
                sh.n_badlen += 1
                continue

            # Hardware timestamp is uint32 microseconds, wrap-safe accumulation
            if sh.prev_ts is not None:
                sh.t_acc += ((rec["ts"] - sh.prev_ts) & 0xFFFFFFFF) * 1e-6
            sh.prev_ts = rec["ts"]

            v = rec["vals"].astype(np.float32)
            amp = np.hypot(v[1::2], v[0::2])           # (imag, real) pairs
            # [UPDATE 4] Zero first 2 subcarriers (4 bytes) only when first_word_invalid == 1
            if rec["first_word"] == 1:
                amp[:2] = 0.0

            with sh.lock:
                sh.t.append(sh.t_acc)
                sh.amp.append(amp)
                sh.rssi.append(rec["rssi"])
                sh.n_ok += 1

            # ---- CSV logging (saves raw int8 values + metadata + label) ----
            if not args.no_save:
                if writer is None:
                    os.makedirs(os.path.dirname(sh.csv_path) or ".", exist_ok=True)
                    fh = open(sh.csv_path, "w", newline="")
                    writer = csv.writer(fh)
                    writer.writerow(
                        ["pc_time", "label", "id", "rssi", "rate", "noise_floor",
                         "channel", "ts_us", "sig_len", "rx_state", "len",
                         "first_word"] + [f"d{i}" for i in range(sh.ncols)]
                    )
                    print(f"[info] saving CSV to {sh.csv_path}")
                writer.writerow(
                    [f"{time.time():.6f}", sh.label, rec["id"], rec["rssi"],
                     rec["rate"], rec["noise"], rec["channel"], rec["ts"],
                     rec["sig_len"], rec["rx_state"], rec["len"],
                     rec["first_word"]] + rec["vals"].tolist()
                )
                sh.rows_saved += 1
                if sh.rows_saved % 100 == 0:
                    fh.flush()

        elif line.startswith("STAT,"):
            sh.last_stat = line
        elif line.startswith("INFO,"):
            sh.last_info = line
            print(f"[{line}]")
        elif line:
            if args.verbose or sh.n_other < 5:
                print(f"[esp] {line[:120]}")
            sh.n_other += 1

    if fh:
        fh.flush()
        fh.close()
    if ser is not None:
        try:
            ser.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Live Signal Visualization (4 Subplots, No Fault Detection)
# --------------------------------------------------------------------------- #
def run_gui(sh, args, stop):
    fig, ((ax_hm, ax_pc), (ax_sp, ax_ac)) = plt.subplots(2, 2, figsize=(13, 7))
    mode_str = "RAW" if args.raw else f"Filtered {BP_LOW_HZ:.0f}-{BP_HIGH_HZ:.0f} Hz"
    fig.canvas.manager.set_window_title(f"BuildGuard CSI Live Viewer ({mode_str})")

    hm = ax_hm.imshow(np.zeros((10, 10)), aspect="auto", origin="lower",
                      cmap="viridis", interpolation="nearest")
    ax_hm.set_title(f"CSI Amplitude Change per Subcarrier ({mode_str})")
    ax_hm.set_xlabel("time (s)")
    ax_hm.set_ylabel("subcarrier")

    (ln_pc,) = ax_pc.plot([], [], lw=1.0)
    ax_pc.set_title(f"PC1 of Amplitude ({mode_str})")
    ax_pc.set_xlabel("time (s)")
    ax_pc.grid(alpha=0.3)

    (ln_sp,) = ax_sp.plot([], [], lw=1.1)
    pk_txt = ax_sp.text(0.98, 0.92, "", transform=ax_sp.transAxes,
                        ha="right", va="top", fontsize=11)
    ax_sp.set_title("Frequency Spectrum of PC1 (FFT)")
    ax_sp.set_xlabel("frequency (Hz)")
    ax_sp.grid(alpha=0.3)

    (ln_ac,) = ax_ac.plot([], [], lw=1.1, color="tab:red")
    ax_ac.set_title("Activity Score (PC1 RMS Energy, Last 1 s)")
    ax_ac.set_xlabel("time (s)")
    ax_ac.grid(alpha=0.3)

    act_t = collections.deque(maxlen=3000)
    act_v = collections.deque(maxlen=3000)

    def on_key(event):
        if event.key and event.key.isdigit():
            sh.label = int(event.key)
            print(f"[label] -> {sh.label}")

    fig.canvas.mpl_connect("key_press_event", on_key)

    def update(_):
        with sh.lock:
            if len(sh.t) < 80:
                fig.suptitle(f"Waiting for data...  ok={sh.n_ok} bad={sh.n_bad}")
                return
            T = np.array(sh.t)
            A = np.array(sh.amp)
            R = np.array(sh.rssi)

        # One-time mask to exclude null/guard subcarriers
        if sh.mask is None and len(A) >= 100:
            sh.mask = A.mean(axis=0) > 0.5
        if sh.mask is None or sh.mask.sum() < 4:
            return

        i0 = np.searchsorted(T, T[-1] - args.window)
        T, A, R = T[i0:], A[i0:, sh.mask], R[i0:]
        if len(T) < 60:
            return

        dt = np.diff(T)
        dt = dt[dt > 0]
        fs_est = 1.0 / np.median(dt) if dt.size else 0.0
        if fs_est <= 10.0:
            return

        # [UPDATE 5] Resample all valid subcarriers onto uniform grid before SVD/FFT
        fs_u = float(min(100.0, max(20.0, round(fs_est))))
        tu = np.arange(T[0], T[-1], 1.0 / fs_u)
        if len(tu) < 64:
            return

        Au = np.column_stack([np.interp(tu, T, A[:, col]) for col in range(A.shape[1])])

        # [UPDATE 5] Apply Hampel + 4-16 Hz band-pass unless --raw flag is set
        if args.raw:
            X = Au - Au.mean(axis=0)
        else:
            Au_clean = hampel_filter_2d(Au, half_win=3, n_sigmas=3.0)
            X = bandpass_filter_2d(Au_clean, fs=fs_u, low_hz=BP_LOW_HZ, high_hz=BP_HIGH_HZ)

        # --- 1. Subcarrier heat-map ---
        lim = max(3.0 * float(X.std()), 1e-3)
        hm.set_data(X.T)
        hm.set_extent([tu[0], tu[-1], 0, X.shape[1]])
        hm.set_clim(-lim, lim)

        # --- 2. PC1 waveform (sign-stabilized so plot does not flip between frames) ---
        _, _, Vt = np.linalg.svd(X, full_matrices=False)
        pc1 = X @ Vt[0]
        if np.sum(Vt[0]) < 0:
            pc1 = -pc1

        ln_pc.set_data(tu, pc1)
        ax_pc.set_xlim(tu[0], tu[-1])
        pad = 0.15 * (pc1.max() - pc1.min() + 1e-6)
        ax_pc.set_ylim(pc1.min() - pad, pc1.max() + pad)

        # --- 3. FFT Spectrum of recent PC1 ---
        n_fft = min(len(pc1), int(2.0 * fs_u))
        seg = pc1[-n_fft:] - np.mean(pc1[-n_fft:])
        spec = np.abs(np.fft.rfft(seg * np.hanning(n_fft))) / (n_fft / 2.0)
        fr = np.fft.rfftfreq(n_fft, d=1.0 / fs_u)
        spec[fr < 0.5] = 0.0

        peak_hz = float(fr[np.argmax(spec)])
        ln_sp.set_data(fr, spec)
        ax_sp.set_xlim(0, fs_u / 2.0)
        ax_sp.set_ylim(0, max(spec.max() * 1.25, 1e-3))
        pk_txt.set_text(f"peak: {peak_hz:.1f} Hz")

        # --- 4. Activity score (1-second RMS energy) ---
        last_1s = tu >= tu[-1] - 1.0
        if last_1s.sum() >= 5:
            act_t.append(tu[-1])
            act_v.append(float(np.sqrt(np.mean(pc1[last_1s] ** 2))))
        if act_t:
            at, av = np.array(act_t), np.array(act_v)
            sel = at >= at[-1] - 60.0
            ln_ac.set_data(at[sel], av[sel])
            ax_ac.set_xlim(at[sel][0], at[sel][-1] + 1e-3)
            ax_ac.set_ylim(0, max(av[sel].max() * 1.25, 1e-3))

        fig.suptitle(
            f"label={sh.label} | rate~{fs_est:.0f} Hz | ok={sh.n_ok} "
            f"bad={sh.n_bad} badlen={sh.n_badlen} | RSSI={R[-1]} dBm | "
            f"saved={sh.rows_saved}\n{sh.last_stat}",
            fontsize=9,
        )

    anim = FuncAnimation(fig, update, interval=200, cache_frame_data=False)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    plt.show()
    stop.set()
    return anim


# --------------------------------------------------------------------------- #
def gui_available():
    backend = matplotlib.get_backend().lower()
    if backend in ("agg", "pdf", "ps", "svg", "cairo", "template", "pgf"):
        print(f"[gui] matplotlib backend is '{backend}', so no window can open.")
        print("[gui] install one of:  sudo dnf install python3-tkinter   |   pip install PyQt5")
        print("[gui] continuing in console mode (data is still saved to CSV).")
        return False
    print(f"[gui] matplotlib backend: {backend} | scipy_filter={HAS_SCIPY}")
    return True


def main():
    ap = argparse.ArgumentParser(description="BuildGuard CSI live viewer & CSV logger")
    ap.add_argument("-p", "--port", required=True, help="e.g. COM5 or /dev/ttyACM0")
    ap.add_argument("-b", "--baud", type=int, default=921600)
    ap.add_argument("-o", "--out", default=None, help="CSV path (default data/csi_<time>.csv)")
    ap.add_argument("--label", type=int, default=0, help="initial label written to CSV")
    ap.add_argument("--window", type=float, default=10.0, help="seconds shown in plots")
    ap.add_argument("--raw", action="store_true", help="plot unfiltered CSI instead of 4-16 Hz band-pass")
    ap.add_argument("--no-plot", action="store_true", help="log CSV only, no GUI")
    ap.add_argument("--no-save", action="store_true", help="plot only, no CSV")
    ap.add_argument("--verbose", action="store_true", help="print non-CSI ESP log lines")
    ap.add_argument("--dtr", action="store_true", help="assert DTR when opening the port")
    ap.add_argument("--reset", action="store_true", help="reboot the ESP32 once after opening the port")
    args = ap.parse_args()

    sh = Shared(args.window, args.label)
    sh.csv_path = args.out or os.path.join(
        "data", datetime.now().strftime("csi_%Y%m%d_%H%M%S.csv"))

    stop = threading.Event()
    th = threading.Thread(target=reader_thread, args=(sh, args, stop), daemon=True)
    th.start()

    try:
        if args.no_plot or not gui_available():
            while not stop.is_set():
                time.sleep(2)
                print(f"bytes={sh.bytes_rx} ok={sh.n_ok} bad={sh.n_bad} "
                      f"saved={sh.rows_saved} | {sh.last_stat}")
        else:
            run_gui(sh, args, stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        th.join(timeout=2)
        if not args.no_save and sh.rows_saved:
            print(f"[done] {sh.rows_saved} frames saved to {sh.csv_path}")


if __name__ == "__main__":
    main()