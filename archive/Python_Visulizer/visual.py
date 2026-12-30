#!/usr/bin/env python3
"""
BuildGuard CSI - Offline CSV Visualizer & Spectral Inspector

Reads CSV logs recorded by csi_live.py (from ESP32-S3 main.c v2.1) and plots:
  1. Subcarrier x Time amplitude heat-map (with label-change markers)
  2. PC1 vibration waveform over time (color-shaded by recorded label)
  3. Per-label FFT frequency spectrum (compares dominant Hz across labels 0-9)
  4. Rolling 1-second PC1 RMS vibration energy & RSSI link stability

Install:   pip install numpy scipy matplotlib
Run:       python visualize_csi_csv.py data/csi_20261129_083000.csv
           python visualize_csi_csv.py data/run1.csv --raw
           python visualize_csi_csv.py data/run1.csv --start 5 --end 25 --save out.png
"""

import argparse
import csv
import os
import sys

import numpy as np
import matplotlib.pyplot as plt

# Optional SciPy Butterworth filter with pure-NumPy FFT fallback
try:
    from scipy.signal import butter, sosfiltfilt
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False

BP_LOW_HZ = 4.0   # Strips slow human walking & room drift (< 4 Hz)[cite: 17]
BP_HIGH_HZ = 16.0 # Strips high-frequency RF packet noise (> 16 Hz)[cite: 17]

LABEL_COLORS = [
    "#7f7f7f", "#2ca02c", "#d62728", "#1f77b4", "#ff7f0e",
    "#9467bd", "#8c564b", "#e377c2", "#bcbd22", "#17becf",
]


def hampel_filter_2d(matrix: np.ndarray, half_win: int = 3, n_sigmas: float = 3.0) -> np.ndarray:
    """Vectorized sliding Hampel filter across time (axis 0) to remove RF outlier spikes[cite: 23]."""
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
    """Zero-phase band-pass filter across time (axis 0) to isolate mechanical vibration[cite: 17]."""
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


def load_csi_csv(path: str) -> dict:
    """Load metadata and complex CSI amplitudes from a csi_live.py CSV file."""
    labels, rssi, ts_us, first_words, raw_rows = [], [], [], [], []
    ncols = None

    with open(path, "r", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header or "d0" not in header:
            raise ValueError(f"Invalid CSI CSV header in {path}")

        idx_label = header.index("label")
        idx_rssi = header.index("rssi")
        idx_ts = header.index("ts_us")
        idx_fw = header.index("first_word")
        idx_d0 = header.index("d0")

        for row in reader:
            if len(row) <= idx_d0:
                continue
            try:
                vals = np.array([int(x) for x in row[idx_d0:]], dtype=np.float32)
                if ncols is None:
                    ncols = vals.size
                if vals.size != ncols or vals.size % 2 != 0:
                    continue

                labels.append(int(row[idx_label]))
                rssi.append(int(row[idx_rssi]))
                ts_us.append(int(row[idx_ts]))
                first_words.append(int(row[idx_fw]))
                raw_rows.append(vals)
            except ValueError:
                continue

    if len(raw_rows) < 40:
        raise ValueError(f"Too few valid CSI rows ({len(raw_rows)}) in {path}")

    raw_mat = np.vstack(raw_rows)  # Shape: (N_frames, 2 * N_subcarriers)
    imag = raw_mat[:, 0::2]
    real = raw_mat[:, 1::2]
    amp = np.hypot(real, imag)

    # Zero out first 2 subcarriers (4 bytes) on frames where first_word_invalid == 1
    fw_arr = np.array(first_words, dtype=np.int32)
    amp[fw_arr == 1, :2] = 0.0

    # Reconstruct wrap-safe hardware timestamp axis in seconds
    ts_arr = np.array(ts_us, dtype=np.uint64)
    dt_us = (ts_arr[1:] - ts_arr[:-1]) & 0xFFFFFFFF
    t_sec = np.concatenate([[0.0], np.cumsum(dt_us) * 1e-6])

    return {
        "t": t_sec,
        "amp": amp,
        "label": np.array(labels, dtype=np.int32),
        "rssi": np.array(rssi, dtype=np.int32),
    }


def main():
    ap = argparse.ArgumentParser(description="Visualize BuildGuard CSI CSV recordings")
    ap.add_argument("csv_file", help="Path to CSV file generated by csi_live.py")
    ap.add_argument("--raw", action="store_true", help="Plot unfiltered CSI instead of 4-16 Hz band-pass")
    ap.add_argument("--start", type=float, default=None, help="Start time in seconds to display")
    ap.add_argument("--end", type=float, default=None, help="End time in seconds to display")
    ap.add_argument("--save", default=None, help="Optional path to save figure (e.g. plot.png)")
    args = ap.parse_args()

    if not os.path.isfile(args.csv_file):
        sys.exit(f"[error] File not found: {args.csv_file}")

    data = load_csi_csv(args.csv_file)
    T = data["t"]
    A = data["amp"]
    L = data["label"]
    R = data["rssi"]

    # Exclude null/guard subcarriers
    valid_sc = A.mean(axis=0) > 0.5
    if valid_sc.sum() < 4:
        sys.exit("[error] Fewer than 4 active subcarriers found in CSV.")
    A = A[:, valid_sc]

    dt = np.diff(T)
    dt = dt[dt > 0]
    fs_est = 1.0 / np.median(dt)
    drop_count = int(np.sum(dt > (2.5 / fs_est)))

    # Resample onto uniform time grid for accurate filtering & FFT
    fs_u = float(min(100.0, max(20.0, round(fs_est))))
    tu = np.arange(T[0], T[-1], 1.0 / fs_u)
    Au = np.column_stack([np.interp(tu, T, A[:, col]) for col in range(A.shape[1])])

    # Map nearest recorded label and RSSI onto uniform grid
    nearest_idx = np.clip(np.searchsorted(T, tu, side="left"), 0, len(T) - 1)
    Lu = L[nearest_idx]
    Ru = R[nearest_idx]

    # Condition full continuous trace first (avoids filter edge artifacts when slicing)
    if args.raw:
        X = Au - Au.mean(axis=0)
        mode_str = "RAW (Mean-Centered)"
    else:
        Au_clean = hampel_filter_2d(Au, half_win=3, n_sigmas=3.0)
        X = bandpass_filter_2d(Au_clean, fs=fs_u, low_hz=BP_LOW_HZ, high_hz=BP_HIGH_HZ)
        mode_str = f"Filtered ({BP_LOW_HZ:.0f}-{BP_HIGH_HZ:.0f} Hz)"

    # Optional time-window slice (--start / --end)
    t_min = args.start if args.start is not None else tu[0]
    t_max = args.end if args.end is not None else tu[-1]
    sel = (tu >= t_min) & (tu <= t_max)
    if sel.sum() < 32:
        sys.exit("[error] Selected time range contains too few samples.")

    tu, X, Lu, Ru = tu[sel], X[sel], Lu[sel], Ru[sel]

    # Extract PC1 vibration waveform via SVD
    _, _, Vt = np.linalg.svd(X, full_matrices=False)
    pc1 = X @ Vt[0]
    if np.sum(Vt[0]) < 0:
        pc1 = -pc1

    # Rolling 1-second RMS energy
    win_1s = max(5, int(round(fs_u)))
    rms_1s = np.sqrt(np.convolve(pc1 ** 2, np.ones(win_1s) / win_1s, mode="same"))

    # Print console summary
    print(f"\n=== CSI Recording Summary: {os.path.basename(args.csv_file)} ===")
    print(f"Frames: {len(T)} | Duration: {T[-1]:.1f} s | Median Rate: {fs_est:.1f} Hz | "
          f"Est. Drops: {drop_count} | Active Subcarriers: {A.shape[1]}")

    # ----------------------------------------------------------------------- #
    # Build 4-Panel Diagnostic Figure
    # ----------------------------------------------------------------------- #
    fig, ((ax_hm, ax_pc), (ax_sp, ax_rms)) = plt.subplots(2, 2, figsize=(14, 8))
    fig.canvas.manager.set_window_title(f"BuildGuard CSI Offline - {os.path.basename(args.csv_file)}")

    # Find contiguous label segments for shading and boundary lines
    change_idx = np.where(np.diff(Lu) != 0)[0] + 1
    seg_bounds = np.concatenate([[0], change_idx, [len(tu)]])

    # 1. Subcarrier Amplitude Heatmap
    lim = max(3.0 * float(X.std()), 1e-3)
    im = ax_hm.imshow(
        X.T, aspect="auto", origin="lower", cmap="viridis",
        extent=[tu[0], tu[-1], 0, X.shape[1]], vmin=-lim, vmax=lim, interpolation="nearest"
    )
    for idx in change_idx:
        ax_hm.axvline(tu[idx], color="white", linestyle="--", lw=1.0, alpha=0.85)
    fig.colorbar(im, ax=ax_hm, fraction=0.046, pad=0.02)
    ax_hm.set_title(f"1. Subcarrier Amplitude Heatmap [{mode_str}]")
    ax_hm.set_xlabel("Time (s)")
    ax_hm.set_ylabel("Active Subcarrier Index")

    # 2. PC1 Vibration Waveform with Label Shading
    ax_pc.plot(tu, pc1, color="#1f77b4", lw=0.8)
    seen_labels = set()
    for s_i in range(len(seg_bounds) - 1):
        i0, i1 = seg_bounds[s_i], seg_bounds[s_i + 1]
        lbl = int(Lu[i0])
        col = LABEL_COLORS[lbl % len(LABEL_COLORS)]
        legend_lbl = f"Label {lbl}" if lbl not in seen_labels else None
        seen_labels.add(lbl)
        ax_pc.axvspan(tu[i0], tu[i1 - 1], color=col, alpha=0.16, label=legend_lbl)
    ax_pc.set_title("2. PC1 Vibration Waveform (Shaded by Label)")
    ax_pc.set_xlabel("Time (s)")
    ax_pc.set_ylabel("PC1 Amplitude")
    ax_pc.legend(loc="upper right", fontsize=8)
    ax_pc.grid(alpha=0.3)

    # 3. Per-Label FFT Frequency Spectrum Comparison
    unique_labels = sorted(np.unique(Lu))
    max_spec = 1e-3
    for lbl in unique_labels:
        seg_pc1 = pc1[Lu == lbl]
        if len(seg_pc1) < 32:
            continue
        seg_pc1 = seg_pc1 - np.mean(seg_pc1)
        spec = np.abs(np.fft.rfft(seg_pc1 * np.hanning(len(seg_pc1)))) / (len(seg_pc1) / 2.0)
        fr = np.fft.rfftfreq(len(seg_pc1), d=1.0 / fs_u)
        spec[fr < 0.5] = 0.0

        peak_hz = float(fr[np.argmax(spec)])
        rms_lbl = float(np.sqrt(np.mean(seg_pc1 ** 2)))
        print(f"  -> Label {lbl}: samples={len(seg_pc1):4d} ({len(seg_pc1)/fs_u:5.1f} s) | "
              f"RMS={rms_lbl:6.3f} | Dominant Peak={peak_hz:5.2f} Hz")

        col = LABEL_COLORS[int(lbl) % len(LABEL_COLORS)]
        ax_sp.plot(fr, spec, lw=1.2, color=col, label=f"Label {lbl} (peak {peak_hz:.1f} Hz)")
        max_spec = max(max_spec, float(spec.max()))

    ax_sp.set_xlim(0, min(25.0, fs_u / 2.0))
    ax_sp.set_ylim(0, max_spec * 1.2)
    ax_sp.set_title("3. Vibration Frequency Spectrum per Label (FFT)")
    ax_sp.set_xlabel("Frequency (Hz)")
    ax_sp.set_ylabel("Spectral Magnitude")
    ax_sp.legend(loc="upper right", fontsize=8)
    ax_sp.grid(alpha=0.3)

    # 4. Rolling 1s RMS Vibration Energy + RSSI Overlay
    ax_rms.plot(tu, rms_1s, color="tab:red", lw=1.1, label="PC1 RMS Energy (1 s)")
    ax_rms.set_title("4. Rolling 1 s Vibration RMS Energy & RSSI")
    ax_rms.set_xlabel("Time (s)")
    ax_rms.set_ylabel("RMS Energy", color="tab:red")
    ax_rms.tick_params(axis="y", labelcolor="tab:red")
    ax_rms.grid(alpha=0.3)

    ax_rssi = ax_rms.twinx()
    ax_rssi.plot(tu, Ru, color="tab:gray", lw=0.7, alpha=0.55, label="RSSI (dBm)")
    ax_rssi.set_ylabel("RSSI (dBm)", color="tab:gray")
    ax_rssi.tick_params(axis="y", labelcolor="tab:gray")

    fig.suptitle(
        f"{os.path.basename(args.csv_file)}  |  {mode_str}  |  "
        f"Rate: {fs_est:.1f} Hz  |  Active Subcarriers: {A.shape[1]}",
        fontsize=10,
    )
    fig.tight_layout(rect=(0, 0, 1, 0.95))

    if args.save:
        fig.savefig(args.save, dpi=200)
        print(f"[saved] Figure exported to {args.save}")

    plt.show()


if __name__ == "__main__":
    main()