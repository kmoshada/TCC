# BuildGuard CSI desktop app guide

December 2026

## What it does

The app records Wi-Fi CSI from the ESP32-S3 receiver, shows a live view, and uploads recordings to the model-training API. Training happens outside this app. It has not yet been verified end to end with the upload API.

## Setup

You need Python 3, the ESP32-S3 flashed with the BuildGuard firmware, and a USB cable.

1. Unzip the app and open a terminal in the `monitoring_tool` folder.
2. On Ubuntu, if creating a virtual environment reports that `venv` is unavailable, install it with `sudo apt install python3-venv`.
3. Create and activate a virtual environment:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

4. Install the app's libraries into the active environment:

   ```bash
   python -m pip install --upgrade pip
   python -m pip install -r requirements.txt
   ```

5. Start the app:

   ```bash
   python app.py
   ```

Activate the environment again with `source .venv/bin/activate` whenever you open a new terminal for the app.

On Linux, your user may need access to the serial port: `sudo usermod -aG dialout $USER`, then log in again. Close any serial monitor that is using the port.

### ESP32 firmware

1. Put `secrets.h` next to the main source file in `main/`, enter the Wi-Fi name and password, and keep it out of Git.
2. Set the FreeRTOS tick rate to 1000 Hz and the console UART baud rate to 921600.
3. Run `idf.py build flash`.

The ping interval is 10 ms (about 100 frames/s). For machine vibration above about 45 Hz, use 5 ms and check for lost frames.

## Record a session

1. Open **Record and monitor** and choose the port.
2. Enter the machine name, label (0 to 9) and a note.
3. Set **Stop after** and **Start delay**. A stop time of 0 records until you press **Stop**.
4. Click **Start recording**.
5. Watch frames/s, lost and bad counts. Tick **Show live view** if you want plots.
6. Optionally tick **Save derived CSV** and choose a snapshot interval. This writes
   processed snapshots beside the raw recording as `<recording>_derived.csv`.
   The checkbox can be toggled while recording; derived snapshots are only saved
   while it is checked.

Use one label per session. Agree what each label number means and write it down here:

| Label | Meaning |
| --- | --- |
| 0 | To be agreed |
| 1 | To be agreed |

**Monitor without saving** shows the live signal only. It does not detect anomalies.

### Live view and buttons

Tick **Show live view**, then choose the graphs:

- **How much the signal is changing:** smoothed change over the last 10 seconds.
- **Change per subcarrier over time:** brighter means more change.
- **Strongest frequencies (Hz):** ignores drift below 1 Hz.
- **Raw mean amplitude:** off by default.

Zoom with the mouse wheel, drag to move, and click **Reset zoom** to go back. **Refresh** reloads ports and sessions and clears the graphs without changing settings.

## Check and upload

Open **Sessions**. A recording is marked **good** when it ran the full time without errors, met the minimum frame rate and stayed within the loss limit. Otherwise it is marked **check**. This does not prove the signal or label is correct.

Select rows and click **Upload selected**.

## Settings

Click **Save settings** after any change.

| Setting | Default | Purpose |
| --- | --- | --- |
| Upload URL | empty | Endpoint from the training team |
| Token header name | Authorization | HTTP header for the token |
| Token value | empty | Sent exactly as typed, so include ` Bearer  ` if required |
| File field name | file | Form field for the CSV |
| Metadata field name | metadata | Form field for the session JSON |
| Upload timeout (s) | 60 | How long to wait for the server |
| Upload good sessions automatically | off | Uploads after a good recording |
| Data folder | BuildGuardData in your home folder | Where recordings go |
| Save in a data folder beside the app | off | Saves to `data/` next to `app.py` |
| Baud rate | 921600 | Must match the ESP32 |
| Minimum frames/s | 80 | Limit for a good session |
| Maximum loss (%) | 2 | Limit for a good session |

Settings, including the token as plain text, are stored in `~/.buildguard/config.json`.

**Reset app**, on the Settings tab, restores all settings and fields after you confirm. It also removes the upload URL and token. Recorded files are not deleted.

## Files and upload format

Each session creates two files named `machine_Llabel_date_time`:

- **CSV:** one row per frame: `pc_time, label, id, rssi, rate, noise_floor, channel, ts_us, sig_len, rx_state, len, first_word, d0, d1, ...`
- **JSON:** machine, label, note, duration, frames, lost frames, frame rate, quality and upload status.
- **Derived CSV** (optional): one processed window per interval, with JSON arrays
  for CSI amplitude, Hampel and band-pass output, PC1 and FFT, plus RSSI, dominant
  frequency and RMS activity. It is not uploaded with the raw session.

The upload is a `multipart/form-data` POST with the CSV in the file field and the JSON text in the metadata field. Any successful HTTP status counts as uploaded.

## Troubleshooting

| Problem | What to try |
| --- | --- |
| Port missing or access denied | Reconnect USB, click **Refresh ports**, check serial permission |
| No CSI data for 5 s | Check baud rate, ESP32 power and its Wi-Fi connection |
| Low frame rate or lost frames | Check router distance and ping interval; turn the live view off |
| Upload failed | Check URL, token and field names against the server’s message |

## For developers

| File | Responsibility | Change it to |
| --- | --- | --- |
| `app.py` | Screens and plots | Add controls or views |
| `recorder.py` | Serial reading and CSV writing, in a separate process | Change the data format or quality rules |
| `uploader.py` | Settings and upload | Match the real API |

To add a setting, add its default to `DEFAULTS` in `uploader.py`, then add it to the list in `build_settings` in `app.py`.

## Not yet built

- Anomaly detection and alerts
- Repeated timed recordings
- Binary serial protocol with checksums
- Confirmed API details: URL, authentication, field names and size limit

## Open issue

The amplitude has been seen jumping between two levels (about 11 and 18). The cause is not yet confirmed; check it by `rate` and `sig_len` before collecting training data. The live view scales each frame to hide the level difference, but the saved CSV keeps the raw values.
