idf_component_register(
            SRC_DIRS "."
            INCLUDE_DIRS "."
            REQUIRES
            nvs_flash
            esp_wifi
            esp_event
            esp_netif
            esp_timer
            lwip
            )
