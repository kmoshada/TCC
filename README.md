# BuildGuard CSI

BuildGuard collects Wi-Fi Channel State Information (CSI) with an ESP32-S3 for
machine-vibration experiments. The repository includes the ESP-IDF firmware,
PC-side receiver and visualizer scripts, a desktop recording/monitoring app,
and project documentation.

## Repository layout

| Path | Description |
| --- | --- |
| [`esp32_code/`](esp32_code/) | ESP32-S3 firmware (ESP-IDF) |
| [`Python_pc_reciver/`](Python_pc_reciver/) | PC-side CSI receiver scripts |
| [`Python_Visulizer/`](Python_Visulizer/) | CSI visualization script |
| [`monitoring_tool/`](monitoring_tool/) | Desktop recording and monitoring app |
| [`docs/`](docs/) | CSI system guides and research papers |

## Set up and flash the ESP32-S3

You need an ESP32-S3 board, a USB data cable, and ESP-IDF 5.x installed with
its environment exported in your terminal. Use the ESP-IDF terminal on Windows
or the corresponding exported ESP-IDF environment on Linux/macOS.

1. Change to the firmware directory:

   ```bash
   cd esp32_code
   ```

2. Create the local Wi-Fi secrets header at `main/secrets.h`. The firmware
   expects these two macros; replace the placeholders with the 2.4 GHz Wi-Fi
   network name and password the ESP32 should join:

   ```c
   #ifndef SECRETS_H
   #define SECRETS_H

   #define WIFI_SSID     "YOUR_WIFI_SSID"
   #define WIFI_PASSWORD "YOUR_WIFI_PASSWORD"

   #endif
   ```

   Keep this file private. The root `.gitignore` excludes files named
   `secrets.h`; do not force-add it or put real credentials in source files or
   documentation.

3. Configure the target and required firmware settings:

   ```bash
   idf.py set-target esp32s3
   idf.py menuconfig
   ```

   In `menuconfig`, set the FreeRTOS tick rate (`CONFIG_FREERTOS_HZ`) to
   `1000` and the console UART baud rate (`CONFIG_ESP_CONSOLE_UART_BAUDRATE`)
   to `921600`. The firmware checks the tick-rate setting at compile time.

4. Build and flash. Replace `PORT` with the board's serial port (for example,
   `/dev/ttyUSB0` on Linux or `COM3` on Windows):

   ```bash
   idf.py build
   idf.py -p PORT flash monitor
   ```

   To leave the serial monitor, press `Ctrl+]`. The firmware's default ping
   interval is 10 ms; its source documents the interval option for faster
   vibration measurements.

## Set up the desktop monitoring app

Follow the [monitoring tool guide](monitoring_tool/README.md) for installing
Python dependencies, starting the app, recording sessions, and troubleshooting.
It also explains the expected ESP32 baud rate and how to configure uploads.

## More information

- [CSI system guide](docs/CSI_SYSTEM_GUIDE.md)
- [CSI deep dive](docs/CSI_DEEP_DIVE.md)
- [ESP32 firmware notes](esp32_code/README.md)
