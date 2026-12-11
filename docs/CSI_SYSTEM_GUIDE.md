# BuildGuard CSI: Wi-Fi Channel State Information (CSI) System Guide

Complete beginner-friendly guide and code reference for capturing Wi-Fi CSI between a router and an **ESP32-S3**, visualizing live machine vibrations, expanding the detectable frequency range, and logging labeled datasets for Machine Learning (ML).

---

## 1. What This System Does (Plain-English Overview)

When Wi-Fi radio waves travel from your **Router** to the **ESP32-S3**, they bounce off and pass through objects in the room. If a machine (like a fan, motor, or pump) is vibrating between or near them, those tiny physical movements slightly alter the Wi-Fi signal's amplitude across **64 radio subcarriers** in sync with the vibration.

This measurement is called **CSI (Channel State Information)**.

```
+----------+   Wi-Fi packets (ICMP Ping Replies)   +------------+   USB Serial (921600 baud)   +------------------+
|  Router  | <-----------------------------------> |  ESP32-S3  | ===========================> |  PC (csi_live2)  |
+----------+        [ Vibrating Machine ]          +------------+    CSI,id,rssi,...,d0..dN    +------------------+
                                                                                                 |-> Live 8-Chart GUI
                                                                                                 |-> csi_raw_*.csv
                                                                                                 |-> csi_derived_*.csv
```

1. **ESP32-S3 (`esp32_code/main/app_main.c`)**: Connects to your router, sends rapid `ping` requests so the router replies continuously, extracts CSI from every router reply, and streams the numbers over USB serial.
2. **PC Script (`Python_pc_reciver/csi_live2.py`)**: Reads the serial stream, cleans the signal (Hampel + Band-pass + PCA), calculates the vibration frequency (FFT) and intensity (RMS), displays 8 live charts, and saves **two CSV files** for ML training.

---

## 2. Prerequisites

- **Hardware:**
  - ESP32-S3 development board + USB data cable
  - 2.4 GHz Wi-Fi router (20 MHz channel width)
  - PC (Linux or Windows)
- **ESP32-S3 Toolchain:** ESP-IDF **5.x** installed and sourced (`. $IDF_PATH/export.sh`).
- **Python 3 Packages on PC:**
  ```bash
  pip install pyserial numpy scipy matplotlib
  ```
  *(Note: `scipy` is optional—if missing, `csi_live2.py` falls back to an FFT brick-wall filter, though `scipy` gives cleaner Butterworth filtering.)*

---

## 3. Step-by-Step: How to Use

### Step 1: Configure Wi-Fi in `app_main.c`
Open `esp32_code/main/app_main.c` and update lines 37–38 to match your router:
```c
#define WIFI_SSID               "YOUR_ROUTER_SSID"
#define WIFI_PASSWORD           "YOUR_ROUTER_PASSWORD"
```

### Step 2: Build and Flash the ESP32-S3
From the `esp32_code/` directory:
```bash
cd esp32_code
idf.py set-target esp32s3
idf.py -p /dev/ttyACM0 build flash
```
*(Replace `/dev/ttyACM0` with your actual port, e.g., `/dev/ttyUSB0` on Linux or `COM5` on Windows. **Do not** leave `idf.py monitor` running when starting the Python script, because only one program can open the serial port at a time.)*

### Step 3: Physical Placement
Place the **Router** on one side and the **ESP32-S3** on the other side, with the **machine (e.g., fan)** between them or close to the line-of-sight path. Keep both stationary during data collection so only the machine moves.

### Step 4: Run the Python Visualizer & Logger
From the repository root:
```bash
python3 Python_pc_reciver/csi_live2.py -p /dev/ttyACM0 --label 0
```

#### Useful Command-Line Options
| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `-p`, `--port` | *(required)* | Serial port (e.g., `/dev/ttyACM0` or `COM5`) |
| `-b`, `--baud` | `921600` | Serial baud rate |
| `--label` | `0` | Initial integer class label saved into CSVs (e.g., `0` = normal, `1` = anomaly) |
| `--window` | `10.0` | Sliding analysis/plot window length in seconds |
| `--derived-interval` | `1.0` | How often (in seconds) a processed snapshot is saved to the derived CSV |
| `-o`, `--out` | `data/csi_raw_<stamp>.csv` | Custom path for raw CSV |
| `--derived-out` | `data/csi_derived_<stamp>.csv` | Custom path for derived CSV |
| `--no-plot` | `False` | Headless mode (no GUI). Saves **raw CSV only** (derived snapshots require the GUI loop) |
| `--no-save` | `False` | View live charts without saving either CSV |
| `--no-derived-save` | `False` | Save raw CSV only, skip derived CSV |
| `--dtr` / `--reset` | `False` | Assert DTR / pulse RTS on open to reset the ESP32-S3 |
| `--verbose` | `False` | Print all non-CSI ESP32 log lines |

### Step 5: Live Labeling & Timed Auto-Close
- **Change label live:** Click the plot window and press keys **`0`–`9`** to switch `label` on the fly (for example, `0` = machine off, `1` = normal speed, `2` = unbalanced/faulty).
- **Stop manually:** Close the plot window or press `Ctrl+C` in the terminal.
- **Auto-close after a target duration (Linux):**
  `csi_live2.py` does not have a built-in `--duration` flag, so use `timeout -s INT` to send a clean interrupt after *N* seconds:
  ```bash
  timeout -s INT 60s python3 Python_pc_reciver/csi_live2.py -p /dev/ttyACM0 --label 0
  ```
  *(Note: in `--no-plot` mode this exits immediately on `SIGINT`; in GUI mode some Matplotlib backends wait for a UI event before processing `SIGINT`.)*

---

## 4. Live GUI Guide: Charts, Status Bar & How to Use Them

When you run `csi_live2.py` without `--no-plot`, it opens a **4×2 grid of 8 live charts** that refresh every `250 ms` (`4` times per second) over a sliding `--window` (default `10.0` seconds).

### Top Status Bar (Window Header)
At the very top of the window, two status lines show live health and logging stats:
```text
label=0 | estimated frame rate=188.4 Hz | RSSI=-42 dBm | raw rows=1240 derived snapshots=12 | bad=0 bad-length=0
STAT,12000,2400,0,15,189.2
```
- **`label=0`**: Active ML class label (`0–9`). Press `0`–`9` on your keyboard while the window is focused to change it live.
- **`estimated frame rate=... Hz`**: Actual CSI packets/sec arriving from the ESP32-S3 (`fs_est`). Must be `> 10 Hz` for the DSP charts to run. Your maximum detectable frequency is half of this number.
- **`RSSI=... dBm`**: Latest Wi-Fi signal strength (typically `-30` to `-75 dBm` is healthy; `-85 dBm` or lower is weak).
- **`raw rows=...` / `derived snapshots=...`**: Live count of rows written to your two CSV files.
- **`bad=` / `bad-length=`**: Malformed serial lines or packets whose length changed unexpectedly. Both should stay `0` (or very low).
- **`STAT,<ms>,<rx>,<dropped>,<filtered>,<rate>`**: Printed by the ESP32-S3 every 2 s:
  - `rx`: total router CSI frames queued
  - `dropped`: frames lost because the ESP32 serial queue filled up (if rising, increase `PING_INTERVAL_MS` in `app_main.c`)
  - `filtered`: non-router packets ignored (`FILTER_BY_ROUTER_MAC`)
  - `rate`: ESP32-side capture rate (Hz)

---

### Detailed Guide to Each of the 8 Charts

#### 1. Row 1, Left — `Raw CSI bytes (d0...dN)`
- **What it shows:** A symmetric heatmap (`coolwarm`: blue = negative, red = positive) of the uniformly resampled raw signed I/Q bytes (`d0...dN`) over time (x-axis) vs. byte index (y-axis, `0` to `128`).
- **How to use it:**
  - Quick hardware sanity check: you should see steady horizontal bands (colors staying mostly consistent across time).
  - If the entire chart goes blank/flat or flickers randomly with missing columns, check your USB cable, baud rate (`921600`), or Wi-Fi connection.

#### 2. Row 1, Right — `RSSI (dBm)`
- **What it shows:** A line plot of Received Signal Strength Indicator (in dBm) across the current `10 s` window.
- **How to use it:**
  - **Check link stability:** A stationary setup should stay within ±1–2 dBm.
  - **Spot obstructions:** If someone walks between the router and ESP32-S3, RSSI drops sharply. Use this to know if a recording was disturbed by people walking past rather than the machine itself.

#### 3. Row 2, Left — `Calculated CSI amplitude`
- **What it shows:** A heatmap (`viridis`: dark purple = low, yellow/green = high) of per-subcarrier amplitude $\sqrt{I^2 + Q^2}$ over time (x-axis) vs. subcarrier index (y-axis, `0` to `64`).
- **How to use it:**
  - **Verify active subcarriers:** Some guard/null subcarriers (and the first 2 when `first_word == 1`) are dark (`0`), while active Wi-Fi subcarriers are bright.
  - **Spot sudden Wi-Fi interference spikes:** Occasional bright/dark single-frame vertical glitches here are normal Wi-Fi noise—compare this chart against Chart 4 (`Hampel-filtered`) to confirm they are cleaned up.

#### 4. Row 2, Right — `Hampel-filtered amplitude`
- **What it shows:** The exact same CSI amplitude heatmap after running the 7-sample Hampel outlier filter (`hampel_filter_2d`).
- **How to use it:**
  - Compare directly with Chart 3 (`Calculated CSI amplitude`): single-frame impulse spikes should vanish while real signal trends remain intact.
  - This confirms your signal is clean before frequency filtering.

#### 5. Row 3, Left — `Band-pass amplitude (4-45 Hz)`
- **What it shows:** A symmetric heatmap (`viridis`, centered around `0`) of the Hampel-filtered amplitude after `4–45 Hz` band-pass filtering (`BP_LOW_HZ` to `BP_HIGH_HZ`).
- **How to use it:**
  - **Remove slow drift:** Slow walking or temperature drift (`< 4 Hz`) and static DC offsets (`0 Hz`) are removed.
  - **See vibration across subcarriers:** When a machine (like a fan) vibrates, you will see repeating vertical ripples/stripes across many subcarriers at once. When the machine is OFF, this heatmap looks faint and uniform.

#### 6. Row 3, Right — `PCA / PC1 waveform`
- **What it shows:** A 1D time-domain waveform of the **1st Principal Component (`pc1`)** extracted via SVD across all active band-passed subcarriers.
- **How to use it:**
  - **Inspect vibration shape in time:** Combining all subcarriers into one line cancels out random per-subcarrier noise.
  - **Normal vs. Anomaly:**
    - *Machine OFF:* small, noisy squiggles near `0`.
    - *Normal running:* smooth, regular periodic wave.
    - *Anomaly (e.g., loose screw, unbalanced fan blade, bearing knock):* larger amplitude, irregular beats, or sudden spikes in the wave.

#### 7. Row 4, Left — `FFT frequency spectrum`
- **What it shows:** The frequency spectrum (`0` to `fs/2` Hz) computed over the last ~2 seconds of `pc1`, with frequencies `< 0.5 Hz` zeroed out. The top-right corner prints **`dominant: X.XX Hz`**.
- **How to use it:**
  - **Read the machine's working frequency:** When a fan or motor runs in the Wi-Fi path, a clear spike appears at its fundamental vibration or blade-passing frequency, and `dominant: X.XX Hz` reports that exact frequency (which is also saved as `dominant_frequency_hz` in the derived CSV).
  - **Detect mechanical faults:** Watch for **new harmonic peaks** (e.g., 2× or 3× the main frequency), **frequency shifts** (motor slowing down/speeding up), or **broadband noise** (wobbly/rubbing parts) that were not present during healthy operation.
  - *Tip:* If you know the machine is vibrating faster than `45 Hz` and no peak appears here, see **Section 6** to expand the frequency range.

#### 8. Row 4, Right — `RMS activity score (last 1 second)`
- **What it shows:** A red scrolling line plot (showing up to the last `60` seconds) of the Root-Mean-Square (RMS) energy of `pc1` over the trailing 1-second window.
- **How to use it:**
  - **Track vibration intensity over time:** Unlike the 10-second plots, this gives you a 1-minute timeline of how strong the vibration is.
  - **Use during data collection:**
    - Check that the baseline (machine OFF) stays flat and low before you start recording a fault.
    - Watch it step up cleanly when you turn the machine ON, and jump higher if you introduce an imbalance/anomaly.
    - This exact value is saved as `rms_activity_score` in the derived CSV.

---

### Interactive GUI Controls
- **Press `0`–`9`:** Instantly changes `sh.label` (shown in the top title and written to every subsequent row in both CSVs). Useful for recording multiple machine states in one continuous session.
- **Matplotlib Toolbar (bottom/top of window):** Use the magnifying glass to zoom into a specific frequency peak in the FFT chart or a spike in `PC1`, and the home icon to reset the view.
- **Close Window (`X`) or `Ctrl+C`:** Cleanly stops the serial thread, flushes both CSV files, and prints `[done]` with the final row counts and file paths.

---

## 5. Output CSV Files (For Machine Learning)

Every run (unless `--no-save` is used) creates two files in `data/`:

### 1. Raw CSV (`data/csi_raw_<YYYYMMDD_HHMMSS>.csv`)
Saves **every valid CSI packet** as one row:
- `pc_time`: PC Unix timestamp (seconds)
- `label`: Current integer label (`0–9`)
- `id`, `rssi`, `rate`, `noise_floor`, `channel`, `ts_us`, `sig_len`, `rx_state`, `len`, `first_word`: ESP32-S3 packet metadata (`ts_us` is the hardware microsecond timestamp)
- `d0` … `dN`: Raw signed 8-bit I/Q values (for `len = 128`, this is 64 I/Q pairs)

**When to use:** Best if you want to train deep learning models on raw subcarriers, use phase information, or run custom offline FFTs above the live GUI's frequency limit.

### 2. Derived CSV (`data/csi_derived_<YYYYMMDD_HHMMSS>.csv`)
Saves **one processed window snapshot** every `--derived-interval` seconds:
- `pc_time`, `label`, `window_start_s`, `window_end_s`, `sample_rate_hz`
- `rssi_latest_dbm`, `rssi_mean_dbm`, `rssi_std_db`
- `calculated_csi_amplitude_window_json`, `hampel_amplitude_window_json`, `bandpass_amplitude_window_json`: 2D matrices stored as JSON strings
- `pc1_waveform_json`: 1D PCA waveform for the window
- `fft_frequency_hz_json`, `fft_magnitude_json`: Full FFT spectrum arrays
- `dominant_frequency_hz`: Strongest FFT peak frequency (Hz) — **the primary working frequency**
- `rms_activity_score`: Vibration energy over the last 1 second

**When to use:** Ready-to-use feature vectors for ML (e.g., Anomaly Detection with Isolation Forest / Autoencoders, or Classification with Random Forest / XGBoost on `fft_magnitude_json`, `dominant_frequency_hz`, and `rms_activity_score`).

---

## 6. How to Expand the Detection Frequency Range

### Why the Default Range Is 4–45 Hz
By the **Nyquist Sampling Theorem**, a digital system sampling at rate $f_s$ (Hz) can only detect frequencies up to:
$$f_{\max} = \frac{f_s}{2}$$

Even though `app_main.c` sends pings every `5 ms` (**200 Hz**):
1. `csi_live2.py` **line 291** caps the resampled rate `fs` at `100.0` Hz:
   ```python
   fs = float(min(100.0, max(20.0, round(fs_est))))
   ```
   So Nyquist is $100 / 2 = 50\text{ Hz}$.
2. `csi_live2.py` **line 36** sets the band-pass high cutoff to `45.0` Hz:
   ```python
   BP_HIGH_HZ = 45.0
   ```

> **Example with a fan:** A 1500 RPM fan with 3 blades has a blade-passing frequency of $(1500 / 60) \times 3 = 75\text{ Hz}$. With the default `4–45 Hz` limit, `75 Hz` is filtered out/missed.

### How to Expand to 4–90 Hz (Using the Existing 200 Hz ESP32 Rate)

1. **Check your actual frame rate first:**
   Look at `estimated frame rate=... Hz` in the plot window title (or the last number in the `STAT,...` line). Suppose your router gives ~`185–200 Hz`.
2. **Raise the `fs` cap in `Python_pc_reciver/csi_live2.py` (line 291):**
   ```python
   fs = float(min(200.0, max(20.0, round(fs_est))))
   ```
3. **Raise `BP_HIGH_HZ` (line 36):**
   ```python
   BP_HIGH_HZ = 90.0
   ```
4. **Add a dynamic Nyquist guard (line 298):**
   In `bandpass_filter_2d()` (line 79), if `high_hz >= fs / 2`, the filter **disables itself** and only subtracts the mean. Protect against temporary Wi-Fi rate dips by clamping `high_hz` at call time:
   ```python
   bp = bandpass_filter_2d(hamp, fs, high_hz=min(BP_HIGH_HZ, 0.45 * fs))
   ```

### Going Even Higher (> 100 Hz)
To detect frequencies above `90–100 Hz`, you must increase the ESP32-S3 packet rate in `esp32_code/main/app_main.c` (line 41):
```c
#define PING_INTERVAL_MS        2   /* 2 ms = up to 500 Hz (router & serial permitting) */
```
And raise `min(200.0, ...)` and `BP_HIGH_HZ` in `csi_live2.py` to match the achieved `fs_est`. Watch `dropped_frames` in `STAT,...`—if it starts increasing, the router or serial port cannot keep up and you should increase `PING_INTERVAL_MS` back up.

---

## 7. Full Code Walkthrough

### A. Firmware: `esp32_code/main/app_main.c`

| Section | Lines | What It Does |
| :--- | :--- | :--- |
| **User Settings** | `37–51` | Sets `WIFI_SSID`, `WIFI_PASSWORD`, `PING_INTERVAL_MS` (`5` ms), `FILTER_BY_ROUTER_MAC` (`1`), `CSI_USE_HTLTF` (`0` = fixed 128-byte L-LTF), and `STAT_PERIOD_MS` (`2000` ms). |
| **`csi_frame_t`** | `77–89` | Struct holding one captured frame: `id`, `hw_timestamp` (µs), `rssi`, `rate`, `noise_floor`, `channel`, `sig_len`, `rx_state`, `len`, `first_word_invalid`, and `data[384]`. |
| **`append_int()`** | `93–101` | Fast custom integer-to-ASCII formatter (faster than calling `snprintf` 128 times per packet). |
| **`csi_rx_callback()`** | `105–139` | Wi-Fi driver callback. Validates buffer, checks `info->mac == router_bssid` if `FILTER_BY_ROUTER_MAC == 1`, copies metadata + CSI bytes into `csi_frame_t`, and sends to `csi_queue` (non-blocking; increments `dropped_frames` if full). |
| **`csi_print_task()`** | `143–182` | Dedicated FreeRTOS task (priority 5) that pops frames from `csi_queue`, builds the `CSI,...` CSV line, and writes it to `stdout` under `stdout_mutex`. |
| **`wifi_event_handler()`** | `186–234` | Connects/reconnects STA Wi-Fi. On `IP_EVENT_STA_GOT_IP`, saves the gateway IP as `ping_target`, reads `ap.bssid` into `router_bssid`, prints `INFO,bssid,...`, and sets `WIFI_CONNECTED_BIT`. |
| **`wifi_init_sta()`** | `236–269` | Initializes netif/Wi-Fi in STA mode (`11B \| 11G \| 11N`, `WIFI_BW20`) and disables power saving (`WIFI_PS_NONE`) for consistent packet timing. |
| **`ping_trigger_task()`** | `273–293` | Waits for `WIFI_CONNECTED_BIT`, starts an infinite ICMP ping session to the router at `PING_INTERVAL_MS`, then deletes itself. |
| **`csi_init()`** | `297–317` | Enables L-LTF CSI (`lltf_en = true`), disables `channel_filter_en` to preserve per-subcarrier detail, registers `csi_rx_callback`, and turns CSI on. |
| **`app_main()`** | `321–378` | Sets log levels (`ESP_LOG_WARN` globally so logs don't break the parser), initializes NVS, creates `csi_queue` (32), `wifi_event_group`, and `stdout_mutex`, starts tasks, and prints `STAT,<ms>,<rx>,<dropped>,<filtered>,<rate>` every `2` s. |

### B. Python Receiver & DSP: `Python_pc_reciver/csi_live2.py`

| Section | Lines | What It Does |
| :--- | :--- | :--- |
| **`Shared`** | `39–59` | Thread-safe container holding bounded `deque` buffers (`t`, `amp`, `raw`, `rssi`), `label`, `mask`, packet counters, and locks. |
| **`hampel_filter_2d()`** | `62–74` | Vectorized 2D Hampel filter (`half_win=3`, `n_sigmas=3.0`). Uses `sliding_window_view` to compute local median and MAD per subcarrier and replaces impulse outliers. |
| **`bandpass_filter_2d()`** | `77–90` | 4th-order Butterworth zero-phase band-pass filter (`scipy.signal.butter` + `sosfiltfilt`) between `low_hz` and `high_hz`. Falls back to `rfft`/`irfft` zeroing if `scipy` is unavailable, or mean-subtraction if `high_hz >= fs/2`. |
| **`parse_csi()`** | `93–107` | Splits a `CSI,...` line, verifies at least 12 fields, checks `len` is even and matches the number of `d*` values, and returns a dict with `vals` as `np.int16`. |
| **`open_serial()`** | `110–121` | Configures `pyserial` (`timeout=0.5`), optional DTR/RTS reset pulse, and flushes the input buffer. |
| **`reader_thread()`** | `124–210` | Background loop with auto-reconnect. Parses `CSI,` lines, accumulates continuous time `t_acc` from 32-bit `ts_us` deltas, computes `amp = hypot(I, Q)` (zeroing `amp[:2]` if `first_word == 1`), appends to `Shared`, and writes raw rows to `csi_raw_*.csv`. |
| **`write_derived_snapshot()`** | `213–239` | Appends one processed analysis window (scalars + JSON arrays) to `csi_derived_*.csv` under `derived_lock`. |
| **`run_gui()` & `update()`** | `242–362` | Creates the 4×2 Matplotlib figure, binds `0–9` key presses (`on_key`), and runs `FuncAnimation` every `250 ms`. `update()` slices the last `--window` s, resamples onto `tu`, runs Hampel → Band-pass → subcarrier mask (`mean > 0.5`) → SVD (`pc1`) → Hanning FFT (`>= 0.5 Hz`) → 1 s RMS, updates all 8 plots, and saves a derived snapshot every `--derived-interval` s. |
| **`gui_available()`** | `365–370` | Checks if the Matplotlib backend is non-interactive (e.g., `agg`) and falls back to headless logging if no display is available. |
| **`main()`** | `373–415` | Parses CLI arguments, initializes `Shared` and CSV paths, starts `reader_thread` as a daemon, runs either the headless loop or `run_gui()`, and cleanly stops/joins the thread on exit. |

---

## 8. Quick Troubleshooting

- **`[serial] cannot open /dev/ttyACM0` (Permission denied or Busy):**
  - Close `idf.py monitor` or any other serial terminal.
  - On Linux, add your user to the `dialout` (or `uucp`) group, or check permissions on `/dev/ttyACM0`.
- **`Waiting for CSI frames...` stays stuck:**
  - Verify `WIFI_SSID` and `WIFI_PASSWORD` in `app_main.c` are for a **2.4 GHz** network (ESP32-S3 does not support 5 GHz Wi-Fi).
  - Run with `--verbose` to see ESP32 connection logs.
- **`dropped` count rising in `STAT,...`:**
  - Lower the ping rate by increasing `PING_INTERVAL_MS` in `app_main.c` (e.g., from `5` to `10` ms).
- **Peak frequency missing in `dominant_frequency_hz`:**
  - Check that the machine's vibration frequency is inside `[BP_LOW_HZ, BP_HIGH_HZ]` and below `fs / 2` (see Section 6).

---

## 9. Choosing Your ML Model: Binary Classifier vs. CNN (and Research Context)

### First: Clearing Up a Common Mix-Up
- **Binary Classification** is the **problem type** (2 classes: `label = 0` Normal vs. `label = 1` Anomaly).
- **CNN (Convolutional Neural Network)** is a **model architecture**—which can *itself* be used as a binary classifier (by ending with 1 sigmoid output), a multi-class classifier (e.g., Off / Normal / Unbalance / Bearing fault), or an autoencoder.

So the real choice is **Classical Tabular Binary Classifier** vs. **CNN (Deep Learning)** vs. **One-Class Anomaly Detection**, depending on your dataset size and which CSV features you feed in.

### Comparison for Your BuildGuard CSI Data

| Approach | Input from Your CSVs | Best When | Pros & Cons |
| :--- | :--- | :--- | :--- |
| **1. Classical Binary Classifier** *(Random Forest, XGBoost, SVM, Logistic Regression)* | `csi_derived_*.csv` scalar & spectral features (`dominant_frequency_hz`, `rms_activity_score`, `fft_magnitude_json`, `rssi_mean_dbm`, `rssi_std_db`) | **Small–medium datasets** (a few minutes to a few hours of recording) and clear frequency/energy differences. | **Pros:** Fast to train on CPU, works well with small data, easy to interpret which frequencies matter.<br>**Cons:** Relies on your DSP pipeline (`4–45/90 Hz` band-pass + PCA) already capturing the fault. |
| **2. 1D / 2D CNN Binary Classifier** | `bandpass_amplitude_window_json` or `calculated_csi_amplitude_window_json` (2D `subcarriers × time` matrix), or `pc1_waveform_json` / STFT spectrograms | **Larger datasets** with multiple environments, subtle fault shapes, or raw/multi-subcarrier patterns. | **Pros:** Learns spatial patterns across all subcarriers and time automatically without manual peak picking.<br>**Cons:** Needs more labeled data to avoid overfitting to a single room/router placement; slower to train. |
| **3. Unsupervised / One-Class Anomaly Detection** *(Isolation Forest, One-Class SVM, Autoencoder)* | `csi_derived_*.csv` recorded **only** during Normal (`label = 0`) operation | You **cannot** safely break or simulate every possible machine fault in advance. | **Pros:** Only needs normal data; flags *any* unexpected frequency or RMS deviation as an anomaly.<br>**Cons:** Sensitive to environmental changes (e.g., people walking past) unless filtered out. |

### Recommended Path for This Project
1. **Start with a Classical Binary Classifier** (e.g., **Random Forest** or **XGBoost**) on `csi_derived_*.csv` using `dominant_frequency_hz`, `rms_activity_score`, and `fft_magnitude_json`. It is the fastest way to verify that your ESP32-S3 setup separates Normal (`0`) from Anomaly (`1`).
2. **Move to a 1D/2D CNN** (with a binary sigmoid output) once you collect larger multi-session datasets and want the model to learn directly from `bandpass_amplitude_window_json` (subcarriers × time) or time-frequency spectrograms.
3. **Always split train/test by time or recording session** (not random row shuffle!), because adjacent `1 s` windows from `csi_derived_*.csv` overlap by 9 seconds (`--window 10.0` with `--derived-interval 1.0`). Random splitting causes data leakage and fake 99% accuracy.

### Research Context & References
- **SenseFi Benchmark:** Jianfei Yang, Xinyan Chen, Han Zou, Dazhuo Wang, Chris Xiaoxuan Lu, Sumei Sun, and Lihua Xie, *"SenseFi: A Library and Benchmark on Deep-Learning-Empowered WiFi Human Sensing"* (`arXiv:2207.07859`, published in *Patterns*). Provides open-source PyTorch implementations and benchmarks comparing MLPs, CNNs, RNNs/LSTMs, and Transformers on Wi-Fi CSI matrices (`xyanchen/WiFi-CSI-Sensing-Benchmark`).
- **Wi-Fi CSI Industrial Vibration & Fault Sensing Literature:** Prior studies on contactless Wi-Fi CSI vibration monitoring commonly apply band-pass/high-pass filtering (to remove slow human motion) and PCA/STFT spectrograms, then compare classical classifiers (SVM, Random Forest) against 1D/2D CNNs and CNN-LSTM hybrids for motor imbalance, misalignment, and anomaly detection.
