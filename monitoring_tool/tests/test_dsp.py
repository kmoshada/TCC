import csv
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

import dsp


class DerivedSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.timestamps = np.arange(0.0, 10.0, 0.01)
        signal = np.sin(2 * np.pi * 8 * self.timestamps)
        self.amplitude = np.column_stack([
            10 + signal,
            12 + 0.8 * signal,
            8 + 0.5 * signal,
        ])
        self.rssi = np.full(self.timestamps.size, -42.0)

    def test_build_snapshot_includes_processed_arrays_and_metrics(self):
        payload = dsp.build_snapshot(self.timestamps, self.amplitude, self.rssi)

        self.assertIsNotNone(payload)
        self.assertAlmostEqual(payload["peak"], 8.0, delta=0.6)
        self.assertEqual(len(payload["amp"]), self.amplitude.shape[1])
        self.assertEqual(len(payload["pc1"]), len(payload["amp"][0]))
        self.assertEqual(len(payload["fft_freq"]), len(payload["fft_mag"]))
        self.assertEqual(payload["rssi_latest"], -42.0)

    def test_append_snapshot_writes_header_and_json_arrays(self):
        payload = dsp.build_snapshot(self.timestamps, self.amplitude, self.rssi)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "session_derived.csv"
            dsp.append_snapshot(path, 3, payload)
            dsp.append_snapshot(path, 3, payload)

            with path.open(newline="", encoding="utf-8") as file:
                rows = list(csv.DictReader(file))

        self.assertEqual(len(rows), 2)
        self.assertEqual(len(json.loads(rows[0]["calculated_csi_amplitude_window_json"])),
                         self.amplitude.shape[1])
        self.assertEqual(rows[0]["label"], "3")

    def test_build_snapshot_rejects_too_slow_input(self):
        timestamps = np.arange(100, dtype=float)
        amplitude = np.ones((100, 3))

        self.assertIsNone(dsp.build_snapshot(timestamps, amplitude, np.zeros(100)))


if __name__ == "__main__":
    unittest.main()
