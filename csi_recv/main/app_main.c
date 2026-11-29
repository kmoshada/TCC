/*
 * BuildGuard CSI - Machine Vibration Data Collector (v2.1)
 *
 * Receiver:    ESP32-S3
 * Transmitter: Wi-Fi router (replies to ICMP pings sent by the ESP32)
 * ESP-IDF:     5.x
 */

#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <inttypes.h>
#include <stdlib.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h" /* [UPDATE 1] Added for stdout thread-safety */

#include "esp_system.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "esp_err.h"

#include "lwip/ip4_addr.h"
#include "lwip/ip_addr.h"
#include "ping/ping_sock.h"

/* ===================== USER SETTINGS ===================== */
/* [UPDATE 1] Added for stdout thread-safety */
#define WIFI_SSID               "SLT-ADSL-70049"
#define WIFI_PASSWORD           "370WIFI049"

/* 10 ms = ~100 ping/s. If "dropped" or router replies fall short, use 20. */
#define PING_INTERVAL_MS        10
#define PING_TIMEOUT_MS         1000
#define PING_DATA_SIZE          32

/* 1 = keep only frames sent by the router (recommended) */
#define FILTER_BY_ROUTER_MAC    1

/* 0 = L-LTF only (fixed 128 bytes, recommended). 1 = also HT-LTF (variable length) */
#define CSI_USE_HTLTF           0

#define STAT_PERIOD_MS          2000

/* ========================================================= */

#define CSI_MAX_LEN             384
#define CSI_QUEUE_SIZE          32
#define LINE_BUF_SIZE           (CSI_MAX_LEN * 5 + 160)
#define WIFI_CONNECTED_BIT      BIT0

static const char *TAG = "BUILDGUARD_CSI";

static QueueHandle_t       csi_queue;
static EventGroupHandle_t  wifi_event_group;
static SemaphoreHandle_t   stdout_mutex; /* [UPDATE 1] Prevents CSI/STAT/INFO serial collisions */

static volatile uint32_t   packet_id       = 0;
static volatile uint32_t   rx_count        = 0;
static volatile uint32_t   dropped_frames  = 0;
static volatile uint32_t   filtered_frames = 0;
static volatile bool       wifi_connected  = false;

static uint8_t             router_bssid[6];
static volatile bool       bssid_valid     = false;

static ip_addr_t           ping_target;

typedef struct {
    uint32_t id;
    uint32_t hw_timestamp;      /* microseconds, wraps every ~71.6 min */
    int8_t   rssi;
    uint8_t  rate;
    int8_t   noise_floor;
    uint8_t  channel;
    uint16_t sig_len;
    uint8_t  rx_state;
    uint16_t len;
    bool     first_word_invalid;
    int8_t   data[CSI_MAX_LEN];
} csi_frame_t;

/* ---------------- fast integer formatting ---------------- */

static inline char *append_int(char *p, int v)
{
    if (v < 0) { *p++ = '-'; v = -v; }
    char tmp[12];
    int n = 0;
    do { tmp[n++] = (char)('0' + (v % 10)); v /= 10; } while (v);
    while (n) *p++ = tmp[--n];
    return p;
}

/* ---------------- CSI callback (runs in Wi-Fi task) ---------------- */

static void csi_rx_callback(void *ctx, wifi_csi_info_t *info)
{
    (void)ctx;

    if (info == NULL || info->buf == NULL ||
        info->len == 0 || info->len > CSI_MAX_LEN) {
        return;
    }

#if FILTER_BY_ROUTER_MAC
    if (!bssid_valid || memcmp(info->mac, router_bssid, 6) != 0) {
        filtered_frames++;
        return;
    }
#endif

    csi_frame_t frame;
    frame.id                 = ++packet_id;
    frame.hw_timestamp       = (uint32_t)info->rx_ctrl.timestamp;
    frame.rssi               = info->rx_ctrl.rssi;
    frame.rate               = info->rx_ctrl.rate;
    frame.noise_floor        = info->rx_ctrl.noise_floor;
    frame.channel            = info->rx_ctrl.channel;
    frame.sig_len            = info->rx_ctrl.sig_len;
    frame.rx_state           = info->rx_ctrl.rx_state;
    frame.len                = info->len;
    frame.first_word_invalid = info->first_word_invalid;
    memcpy(frame.data, info->buf, info->len);

    if (xQueueSend(csi_queue, &frame, 0) == pdTRUE) {
        rx_count++;
    } else {
        dropped_frames++;
    }
}

/* ---------------- serial output task ---------------- */

static void csi_print_task(void *arg)
{
    (void)arg;

    static char line_buf[LINE_BUF_SIZE];
    csi_frame_t f;

    while (1) {
        if (xQueueReceive(csi_queue, &f, portMAX_DELAY) != pdTRUE) {
            continue;
        }

        int n = snprintf(line_buf, LINE_BUF_SIZE,
                         "CSI,%" PRIu32 ",%d,%u,%d,%u,%" PRIu32 ",%u,%u,%u,%u",
                         f.id,
                         (int)f.rssi,
                         (unsigned)f.rate,
                         (int)f.noise_floor,
                         (unsigned)f.channel,
                         f.hw_timestamp,
                         (unsigned)f.sig_len,
                         (unsigned)f.rx_state,
                         (unsigned)f.len,
                         f.first_word_invalid ? 1u : 0u);

        char *p = line_buf + n;
        for (uint16_t i = 0; i < f.len; i++) {
            *p++ = ',';
            p = append_int(p, f.data[i]);
        }
        *p++ = '\n';

        /* [UPDATE 1] Lock stdout so STAT/INFO lines never split a CSI line */
        if (xSemaphoreTake(stdout_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
            fwrite(line_buf, 1, (size_t)(p - line_buf), stdout);
            fflush(stdout);
            xSemaphoreGive(stdout_mutex);
        }
    }
}

/* ---------------- Wi-Fi events ---------------- */

static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data)
{
    (void)arg;

    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        ESP_LOGI(TAG, "Wi-Fi started, connecting...");
        esp_wifi_connect();
    }
    else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_connected = false;
        bssid_valid    = false;
        xEventGroupClearBits(wifi_event_group, WIFI_CONNECTED_BIT);
        ESP_LOGW(TAG, "Wi-Fi disconnected, reconnecting...");
        esp_wifi_connect();
    }
    else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;

        IP_ADDR4(&ping_target,
                 ip4_addr1(&event->ip_info.gw),
                 ip4_addr2(&event->ip_info.gw),
                 ip4_addr3(&event->ip_info.gw),
                 ip4_addr4(&event->ip_info.gw));

        wifi_ap_record_t ap;
        if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
            memcpy(router_bssid, ap.bssid, 6);
            bssid_valid = true;

            /* [UPDATE 1] Guard INFO print with stdout_mutex */
            if (xSemaphoreTake(stdout_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
                printf("INFO,bssid,%02x:%02x:%02x:%02x:%02x:%02x,channel,%u,rssi,%d\n",
                       ap.bssid[0], ap.bssid[1], ap.bssid[2],
                       ap.bssid[3], ap.bssid[4], ap.bssid[5],
                       (unsigned)ap.primary, (int)ap.rssi);
                fflush(stdout);
                xSemaphoreGive(stdout_mutex);
            }
        } else {
            ESP_LOGW(TAG, "Could not read AP info; router filter inactive");
        }

        wifi_connected = true;
        ESP_LOGI(TAG, "ESP32 IP: " IPSTR "  Gateway: " IPSTR,
                 IP2STR(&event->ip_info.ip), IP2STR(&event->ip_info.gw));
        xEventGroupSetBits(wifi_event_group, WIFI_CONNECTED_BIT);
    }
}

static void wifi_init_sta(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                               &wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                               &wifi_event_handler, NULL));
                                               

    wifi_config_t wifi_config = {0};
    strncpy((char *)wifi_config.sta.ssid, WIFI_SSID,
            sizeof(wifi_config.sta.ssid) - 1);
    strncpy((char *)wifi_config.sta.password, WIFI_PASSWORD,
            sizeof(wifi_config.sta.password) - 1);
    wifi_config.sta.threshold.authmode = WIFI_AUTH_OPEN;

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));

    /* [UPDATE 3] Removed WIFI_PROTOCOL_11B so legacy non-OFDM CCK frames are excluded */
  /* ESP-IDF requires 11B in the bitmask alongside 11G | 11N */
    ESP_ERROR_CHECK(esp_wifi_set_protocol(WIFI_IF_STA,
                    WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N));
    ESP_ERROR_CHECK(esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW20));

    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_start());
}

/* ---------------- ping trigger ---------------- */

static void ping_trigger_task(void *arg)
{
    (void)arg;

    xEventGroupWaitBits(wifi_event_group, WIFI_CONNECTED_BIT,
                        pdFALSE, pdTRUE, portMAX_DELAY);

    esp_ping_config_t ping_config = ESP_PING_DEFAULT_CONFIG();
    ping_config.target_addr = ping_target;
    ping_config.count       = ESP_PING_COUNT_INFINITE;
    ping_config.interval_ms = PING_INTERVAL_MS;
    ping_config.timeout_ms  = PING_TIMEOUT_MS;
    ping_config.data_size   = PING_DATA_SIZE;

    esp_ping_handle_t ping_handle = NULL;
    ESP_ERROR_CHECK(esp_ping_new_session(&ping_config, NULL, &ping_handle));
    ESP_ERROR_CHECK(esp_ping_start(ping_handle));

    ESP_LOGI(TAG, "Ping trigger running, interval %d ms", PING_INTERVAL_MS);
    vTaskDelete(NULL);
}

/* ---------------- CSI init ---------------- */

static void csi_init(void)
{
    wifi_csi_config_t csi_config = {0};

    csi_config.lltf_en           = true;
#if CSI_USE_HTLTF
    csi_config.htltf_en          = true;
    csi_config.stbc_htltf2_en    = true;
#else
    csi_config.htltf_en          = false;
    csi_config.stbc_htltf2_en    = false;
#endif
    csi_config.ltf_merge_en      = true;
    csi_config.channel_filter_en = false;   /* keep per-subcarrier detail */
    csi_config.manu_scale        = false;
    csi_config.shift             = 0;

    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(&csi_rx_callback, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi_config));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));
}

/* ---------------- main ---------------- */

void app_main(void)
{
    /* Keep the serial stream clean for the Python parser */
    esp_log_level_set("*", ESP_LOG_WARN);
    esp_log_level_set(TAG, ESP_LOG_INFO);

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
        ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    } else {
        ESP_ERROR_CHECK(ret);
    }

    csi_queue = xQueueCreate(CSI_QUEUE_SIZE, sizeof(csi_frame_t));
    wifi_event_group = xEventGroupCreate();
    stdout_mutex = xSemaphoreCreateMutex(); /* [UPDATE 1] Initialize serial mutex */

    if (csi_queue == NULL || wifi_event_group == NULL || stdout_mutex == NULL) {
        ESP_LOGE(TAG, "Out of memory creating FreeRTOS primitives");
        abort();
    }

    if (xTaskCreate(csi_print_task, "csi_print", 6144, NULL, 5, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Failed to create output task");
        abort();
    }

    wifi_init_sta();
    csi_init();

    if (xTaskCreate(ping_trigger_task, "ping_trigger", 4096, NULL, 4, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Failed to create ping task");
        abort();
    }

    uint32_t last_rx = 0;
    int64_t  last_us = esp_timer_get_time();

    while (1) {
        vTaskDelay(pdMS_TO_TICKS(STAT_PERIOD_MS));

        int64_t  now_us = esp_timer_get_time();
        uint32_t rx     = rx_count;
        float    rate   = (float)(rx - last_rx) * 1e6f / (float)(now_us - last_us);
        last_rx = rx;
        last_us = now_us;

        /* [UPDATE 1] Guard STAT print with stdout_mutex */
        if (xSemaphoreTake(stdout_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
            printf("STAT,%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%.1f\n",
                   (uint32_t)(now_us / 1000), rx, dropped_frames, filtered_frames, rate);
            fflush(stdout);
            xSemaphoreGive(stdout_mutex);
        }
    }
}