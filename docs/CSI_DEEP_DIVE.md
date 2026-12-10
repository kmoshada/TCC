# BuildGuard CSI: Technical Deep Dive (`app_main.c` & `csi_live2.py`)

## 1. Deep Dive: `app_main.c` (ESP32-S3 Data Collector)

Its job is to turn the router + ESP32-S3 into a steady, low-jitter wireless vibration sensor:

1. **Forcing a Steady Packet Stream (`ping_trigger_task`):**
   - Wi-Fi CSI can only be measured when a packet arrives. An idle Wi-Fi link sends very few packets, which would miss machine vibrations.
   - After connecting to `WIFI_SSID`, `wifi_event_handler` saves the gateway IP (`ping_target`) and router MAC (`router_bssid`), then `ping_trigger_task` sends ICMP pings every `PING_INTERVAL_MS` (`5` ms → up to ~200 packets/s). Each router reply triggers a CSI measurement.
2. **Keeping CSI Clean & Consistent (`wifi_init_sta`, `csi_init`, `csi_rx_callback`):**
   - `esp_wifi_set_ps(WIFI_PS_NONE)`: Disables Wi-Fi power saving so the radio stays awake and doesn't drop or delay ping replies.
   - `FILTER_BY_ROUTER_MAC = 1`: In `csi_rx_callback`, any frame whose source MAC doesn't match `router_bssid` is ignored (`filtered_frames++`). This prevents phones/laptops nearby from corrupting your machine's signal.
   - `CSI_USE_HTLTF = 0`: Captures L-LTF only, giving a fixed `128`-byte CSI vector (`64` complex I/Q pairs = `64` subcarriers). Fixed length avoids shape mismatches during ML training.
   - `channel_filter_en = false`: Keeps raw per-subcarrier differences intact instead of smoothing across subcarriers.
3. **Non-Blocking Serial Output (`csi_queue` + `csi_print_task`):**
   - `csi_rx_callback` runs inside the Wi-Fi driver context, so it cannot `printf` directly. Instead, it copies the frame into `csi_queue` (32 slots). If the serial port falls behind, `dropped_frames` increments.
   - `csi_print_task` pops frames from `csi_queue`, formats `CSI,id,rssi,...,d0,d1,...` using a fast integer formatter (`append_int`), and writes to `stdout` under `stdout_mutex` so `STAT` and `INFO` lines never split a `CSI` line.

---

## 2. Deep Dive: `csi_live2.py` (DSP, Visualization & ML Logger)

### A. Ingestion & Amplitude Extraction (`reader_thread`, `parse_csi`)
- Reads serial lines at `921600` baud in a background thread so the GUI never stalls serial reads.
- **Timestamp accumulation:** Uses the ESP32 hardware microsecond clock (`ts_us`, 32-bit wrap-safe via `& 0xFFFFFFFF`) to build a continuous time axis `t_acc` in seconds.
- **I/Q to Amplitude:** Each subcarrier has two signed bytes `(I, Q)` in `d0, d1, ...`. `np.hypot(I, Q)` computes amplitude $\sqrt{I^2 + Q^2}$. If `first_word == 1`, the first two subcarriers (`amp[:2]`) are zeroed because ESP-IDF flags them as invalid.

### B. DSP Pipeline for Vibration Frequency Extraction (`run_gui` → `update`)
1. **Uniform Resampling (lines 287–296):**
   - Wi-Fi packets have timing jitter, and FFT/digital filters require evenly spaced samples.
   - It estimates the real frame rate `fs_est = 1 / median(dt)`, clamps `fs` to `20.0–100.0` Hz (line 291), and linearly interpolates (`np.interp`) onto a uniform grid `tu`.
   - **Important for your frequency target:** Because line 291 caps `fs` at `100.0` Hz and `BP_HIGH_HZ = 45.0` Hz, the live visualizer and derived CSV can only resolve vibration frequencies up to **45 Hz** (Nyquist = 50 Hz). If your machine vibrates faster than 45 Hz, you will need to raise the `100.0` cap and `BP_HIGH_HZ`, or compute your FFT offline from the **raw CSV** (which saves every frame with exact `ts_us`).
2. **Hampel Filter (`hampel_filter_2d`, line 297):**
   - Slides a 7-sample window (`half_win=3`) over each subcarrier and replaces any spike exceeding `3.0 * MAD` from the local median. This removes Wi-Fi interference spikes without smearing out vibration peaks.
3. **Band-Pass Filter (`bandpass_filter_2d`, line 298):**
   - Filters each subcarrier between `4.0` and `45.0` Hz (`sosfiltfilt` 4th-order Butterworth, or FFT fallback if `scipy` is missing).
   - Removes DC offset and slow environmental drift (e.g., someone walking past or temperature drift), leaving only machine-band oscillations.
4. **Subcarrier Masking & PCA (lines 300–310):**
   - Drops dead/null subcarriers (`Au.mean(axis=0) > 0.5`).
   - Runs SVD (`np.linalg.svd`) on the remaining band-passed subcarriers and keeps `pc1` (1st Principal Component). Because physical vibration modulates multiple subcarriers together, `pc1` boosts the shared vibration SNR and collapses 64 subcarriers into a single 1D waveform for FFT and RMS.
5. **Frequency & Energy Features (lines 313–320):**
   - **FFT:** Takes the last ~2 seconds of `pc1`, applies a Hanning window, zeroes `< 0.5` Hz, and extracts the dominant vibration frequency (`peak` Hz) and full spectrum (`fft_mag`).
   - **RMS:** Computes $\sqrt{\text{mean}(\text{pc1}^2)}$ over the last 1 second (`rms`) as an overall vibration intensity score.

---

## 3. How the Two CSVs Support Your ML Model

| File | Saved When | Contents | Best ML Use Case |
| :--- | :--- | :--- | :--- |
| `csi_raw_<stamp>.csv` | Every valid CSI frame | `pc_time`, `label`, `rssi`, `ts_us`, `d0..dN` (raw signed I/Q bytes) | **Custom offline DSP:** Train on full subcarriers, phase + amplitude, or higher frequencies (>45 Hz) using exact `ts_us` timestamps. |
| `csi_derived_<stamp>.csv` | Every `--derived-interval` s (default `1` s) | `label`, `sample_rate_hz`, `rssi_mean/std`, `dominant_frequency_hz`, `rms_activity_score`, plus JSON arrays (`bandpass`, `pc1`, `fft_frequency_hz`, `fft_magnitude`) | **Fast ML / Anomaly Detection:** Ready-to-use features (`fft_magnitude_json`, `dominant_frequency_hz`, `rms_activity_score`) for clustering, Autoencoders, Isolation Forest, or classifiers. |

> **Workflow tip for training:** Run `csi_live2.py` with `--label 0` for normal machine operation, then press `1`, `2`, etc. in the plot window (or restart with `--label 1`) when introducing faults/anomalies. Every row in both CSVs is automatically tagged with the active `label`.
