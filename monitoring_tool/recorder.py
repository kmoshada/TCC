"""Serial recorder. Runs in its own process so the UI can never stall acquisition."""
import json, time, queue
from datetime import datetime
import numpy as np
import serial

HEAD = "pc_time,label,id,rssi,rate,noise_floor,channel,ts_us,sig_len,rx_state,len,first_word"


def offer(q, item):
    try:
        q.put_nowait(item)
    except queue.Full:
        pass  # status and preview may be skipped; recorded data never is


def run(cfg, path, meta, stop, preview, out):
    ser = fh = None
    s = dict(frames=0, lost=0, bad=0, rate=0.0, elapsed=0.0, stat="", countdown=0)
    error = ""
    try:
        ser = serial.Serial()
        ser.port, ser.baudrate, ser.timeout = cfg["port"], cfg["baud"], 0.1
        ser.dtr = ser.rts = False
        ser.open()
        end = time.monotonic() + meta.get("countdown", 0)
        while time.monotonic() < end and not stop.is_set():
            s["countdown"] = int(end - time.monotonic()) + 1
            offer(out, ("status", dict(s)))
            time.sleep(0.2)
        s["countdown"] = 0
        ser.reset_input_buffer()
        ser.readline()  # drop the partial line
        start = tick = last_rx = time.monotonic()
        buf, prev_id, prev_ts, t, ncols, tick_frames, points = b"", None, None, 0.0, None, 0, []
        while not stop.is_set():
            buf += ser.read(ser.in_waiting or 1)
            *lines, buf = buf.split(b"\n")
            now = time.monotonic()
            for raw in lines:
                line = raw.decode("ascii", "ignore").strip()
                if line.startswith("STAT,"):
                    s["stat"] = line
                if not line.startswith("CSI,"):
                    continue
                try:
                    v = [int(x) for x in line.split(",")[1:]]
                    n = v[8]
                    if len(v) != 10 + n or n % 2 or (ncols and n != ncols):
                        raise ValueError
                except (ValueError, IndexError):
                    s["bad"] += 1
                    continue
                if ncols is None:
                    ncols = n
                    if path:
                        fh = open(path, "x", newline="")
                        fh.write(HEAD + "," + ",".join(f"d{i}" for i in range(n)) + "\n")
                fid, ts = v[0], v[5]
                if prev_id is not None and fid > prev_id + 1:
                    s["lost"] += fid - prev_id - 1
                if prev_ts is not None:
                    t += ((ts - prev_ts) & 0xFFFFFFFF) * 1e-6
                prev_id, prev_ts, last_rx = fid, ts, now
                s["frames"] += 1
                if fh:
                    fh.write(f"{time.time():.6f},{meta['label']},{line[4:]}\n")
                if preview.value:
                    iq = np.array(v[10:], dtype=float)
                    amp = np.hypot(iq[0::2], iq[1::2])
                    if v[9]:
                        amp[:2] = 0.0
                    if amp.any():  # scale each frame so level jumps do not hide changes
                        mean = amp[amp > 0].mean()
                        points.append([t, mean, *(amp / mean)])
            s["elapsed"] = now - start
            if now - tick >= 0.5:
                s["rate"] = (s["frames"] - tick_frames) / (now - tick)
                tick, tick_frames = now, s["frames"]
                offer(out, ("status", dict(s)))
                if fh:
                    fh.flush()
            if points and (len(points) >= 20 or not lines):
                offer(out, ("preview", points))
                points = []
            if now - last_rx > 5:
                raise RuntimeError("No CSI data for 5 s. Check the port, baud rate and ESP32.")
            if path and meta.get("duration") and s["elapsed"] >= meta["duration"]:
                break
    except (serial.SerialException, OSError, RuntimeError) as exc:
        error = str(exc)
    finally:
        if ser and ser.is_open:
            ser.close()
        if fh:
            fh.close()
            rate = s["frames"] / max(s["elapsed"], 1e-6)
            loss = 100 * s["lost"] / max(s["frames"] + s["lost"], 1)
            full = not meta.get("duration") or s["elapsed"] >= meta["duration"]
            good = not error and full and rate >= cfg["min_rate"] and loss <= cfg["max_loss"]
            meta.update(created=datetime.now().isoformat(timespec="seconds"),
                        duration_s=round(s["elapsed"], 1), frames=s["frames"], lost=s["lost"],
                        bad_lines=s["bad"], rate_hz=round(rate, 1), loss_pct=round(loss, 2),
                        quality="good" if good else "check", error=error,
                        last_stat=s["stat"], uploaded=False)
            path.with_suffix(".json").write_text(json.dumps(meta, indent=2))
        out.put(("done", {"error": error, "saved": str(path) if fh else None}))
