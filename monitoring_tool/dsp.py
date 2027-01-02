"""Processed CSI snapshots and derived CSV output."""
import csv
import json
import time
from pathlib import Path

import numpy as np

try:
    from scipy.signal import butter, sosfiltfilt
except ImportError:
    butter = sosfiltfilt = None

BP_LOW_HZ = 4.0
BP_HIGH_HZ = 45.0

DERIVED_HEADER = [
    "pc_time", "label", "window_start_s", "window_end_s", "sample_rate_hz",
    "rssi_latest_dbm", "rssi_mean_dbm", "rssi_std_db",
    "calculated_csi_amplitude_window_json", "hampel_amplitude_window_json",
    "bandpass_amplitude_window_json", "pc1_waveform_json",
    "fft_frequency_hz_json", "fft_magnitude_json",
    "dominant_frequency_hz", "rms_activity_score",
]


def hampel_filter_2d(matrix, half_win=3, n_sigmas=3.0):
    n = matrix.shape[0]
    if n < 2 * half_win + 1:
        return matrix.copy()
    windows = np.lib.stride_tricks.sliding_window_view(
        matrix, 2 * half_win + 1, axis=0)
    windows = np.moveaxis(windows, -1, 1)
    med = np.median(windows, axis=1)
    mad = 1.4826 * np.median(np.abs(windows - med[:, None, :]), axis=1)
    center = matrix[half_win:n - half_win]
    outliers = (mad > 1e-6) & (np.abs(center - med) > n_sigmas * mad)
    out = matrix.copy()
    out[half_win:n - half_win][outliers] = med[outliers]
    return out


def bandpass_filter_2d(matrix, fs, low_hz=BP_LOW_HZ, high_hz=BP_HIGH_HZ):
    if matrix.shape[0] < 32 or low_hz <= 0 or high_hz >= fs / 2.0:
        return matrix - matrix.mean(axis=0)
    if butter is not None and sosfiltfilt is not None:
        sos = butter(4, [low_hz, high_hz], btype="bandpass", fs=fs, output="sos")
        try:
            return sosfiltfilt(sos, matrix, axis=0)
        except ValueError:
            return matrix - matrix.mean(axis=0)
    freq = np.fft.rfftfreq(matrix.shape[0], d=1.0 / fs)
    spectrum = np.fft.rfft(matrix, axis=0)
    spectrum[(freq < low_hz) | (freq > high_hz), :] = 0
    return np.fft.irfft(spectrum, n=matrix.shape[0], axis=0)


def build_snapshot(timestamps, amplitude, rssi):
    """Build one processed snapshot from raw CSI amplitude samples."""
    timestamps = np.asarray(timestamps, dtype=float)
    amplitude = np.asarray(amplitude, dtype=float)
    rssi = np.asarray(rssi, dtype=float)
    if timestamps.size < 60 or amplitude.ndim != 2 or amplitude.shape[0] != timestamps.size:
        return None
    if rssi.size != timestamps.size:
        return None

    dt = np.diff(timestamps)
    dt = dt[dt > 0]
    if not dt.size:
        return None
    fs_est = 1.0 / np.median(dt)
    if fs_est <= 10:
        return None
    fs = float(min(100.0, max(20.0, round(fs_est))))
    uniform_t = np.arange(timestamps[0], timestamps[-1], 1.0 / fs)
    if uniform_t.size < 64:
        return None

    uniform_amp = np.column_stack([
        np.interp(uniform_t, timestamps, amplitude[:, column])
        for column in range(amplitude.shape[1])
    ])
    hampel = hampel_filter_2d(uniform_amp)
    bandpass = bandpass_filter_2d(hampel, fs)
    mask = uniform_amp.mean(axis=0) > 0.5
    if mask.sum() < 2:
        mask = np.ones(uniform_amp.shape[1], dtype=bool)
    values = bandpass[:, mask]
    values = values - values.mean(axis=0)
    try:
        _, _, vt = np.linalg.svd(values, full_matrices=False)
    except np.linalg.LinAlgError:
        return None
    pc1 = values @ vt[0]
    if np.sum(vt[0]) < 0:
        pc1 = -pc1

    nfft = min(pc1.size, max(32, int(2.0 * fs)))
    segment = pc1[-nfft:] - np.mean(pc1[-nfft:])
    fft_mag = np.abs(np.fft.rfft(segment * np.hanning(nfft))) / max(nfft / 2.0, 1)
    fft_freq = np.fft.rfftfreq(nfft, d=1.0 / fs)
    fft_mag[fft_freq < 0.5] = 0
    peak = float(fft_freq[np.argmax(fft_mag)]) if fft_mag.size else 0.0
    last_second = uniform_t >= uniform_t[-1] - 1.0
    rms_values = pc1[last_second] if last_second.sum() >= 5 else pc1

    return {
        "t0": float(uniform_t[0]),
        "t1": float(uniform_t[-1]),
        "fs": fs,
        "rssi_latest": float(rssi[-1]),
        "rssi_mean": float(np.mean(rssi)),
        "rssi_std": float(np.std(rssi)),
        "amp": uniform_amp.T.tolist(),
        "hampel": hampel.T.tolist(),
        "bandpass": bandpass.T.tolist(),
        "pc1": pc1.tolist(),
        "fft_freq": fft_freq.tolist(),
        "fft_mag": fft_mag.tolist(),
        "peak": peak,
        "rms": float(np.sqrt(np.mean(rms_values ** 2))),
    }


def append_snapshot(path, label, payload):
    """Append one snapshot, creating the CSV header on the first write."""
    path = Path(path)
    needs_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if needs_header:
            writer.writerow(DERIVED_HEADER)
        writer.writerow([
            f"{time.time():.6f}", label, payload["t0"], payload["t1"], payload["fs"],
            payload["rssi_latest"], payload["rssi_mean"], payload["rssi_std"],
            json.dumps(payload["amp"], separators=(",", ":")),
            json.dumps(payload["hampel"], separators=(",", ":")),
            json.dumps(payload["bandpass"], separators=(",", ":")),
            json.dumps(payload["pc1"], separators=(",", ":")),
            json.dumps(payload["fft_freq"], separators=(",", ":")),
            json.dumps(payload["fft_mag"], separators=(",", ":")),
            payload["peak"], payload["rms"],
        ])
