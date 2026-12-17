// =============================================================
//  main.cpp — ESP32 + MPU6050 Web Dashboard + MQTT Firmware
//
//  Features:
//    - Reads Accelerometer (X/Y/Z), Gyroscope (X/Y/Z), Temperature
//    - EMA low-pass filter to smooth sensor noise
//    - Serves a real-time web dashboard via WiFi
//    - REST API: GET /api/sensor  → JSON data
//    - REST API: GET /api/status  → device health
//    - Publishes 100-sample batches (2s window) to MQTT broker
//    - MQTT LWT on status topic for online/offline detection
//
//  Board: Seeed Studio XIAO ESP32-C3
//
//  Wiring:
//    MPU6050 VCC → XIAO 3V3
//    MPU6050 GND → XIAO GND
//    MPU6050 SDA → XIAO D4 (GPIO 6)
//    MPU6050 SCL → XIAO D5 (GPIO 7)
//    MPU6050 AD0 → 未接続 (GY-521 基板上で Low, I2C addr = 0x68)
//    LiPo 1セル  → XIAO 裏面 BAT+ / BAT- パッド
// =============================================================

#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <ESPAsyncWebServer.h>
#include <Adafruit_MPU6050.h>
#include <Adafruit_Sensor.h>
#include <ArduinoJson.h>
#include <time.h>
#include "config.h"

// WiFi 再接続の試行間隔。既存の config.h に未定義でもビルドできるよう既定値を置く。
#ifndef WIFI_RETRY_INTERVAL_MS
#define WIFI_RETRY_INTERVAL_MS 10000
#endif

// ── 接続先Wi-Fiの一覧 ─────────────────────────────────────────
// config.h の WIFI_NETWORKS に {SSID, パスワード, そのネットワークでのBroker IP} を並べる。
// Broker（Mac）のIPはネットワークごとに違うため、SSIDと組にして持つ。
// WiFiMulti を使わないのは、スキャン結果から選ぶ方式ではステルスSSID（校内）に
// 接続できないため。WiFi.begin() はSSIDを指定してprobeするので非公開SSIDにも届く。
// 旧形式の config.h（WIFI_SSID / WIFI_PASSWORD / MQTT_HOST）でもビルドできるようにする。
struct WifiNetwork {
    const char *ssid;
    const char *password;
    const char *mqttHost;
};
#ifdef WIFI_NETWORKS
static const WifiNetwork kNetworks[] = WIFI_NETWORKS;
#else
static const WifiNetwork kNetworks[] = {{WIFI_SSID, WIFI_PASSWORD, MQTT_HOST}};
#endif
static const size_t kNetworkCount = sizeof(kNetworks) / sizeof(kNetworks[0]);
// 接続中、または直近に接続を試したネットワークの添字
static size_t currentNetwork = 0;

// ── Global Objects ────────────────────────────────────────────
Adafruit_MPU6050 mpu;
AsyncWebServer server(WEB_SERVER_PORT);
WiFiClient   mqttWiFiClient;
PubSubClient mqttClient(mqttWiFiClient);

// ── Sensor Data Structure ─────────────────────────────────────
// Units follow the AI model's training data:
//   accel in g       (resting Z ≈ 1.0 g)
//   gyro  in deg/s
struct SensorData {
    float accel_x, accel_y, accel_z;   // g
    float gyro_x,  gyro_y,  gyro_z;    // deg/s
    float temperature;                  // °C
    unsigned long timestamp;
    bool  valid;
};

SensorData sensorData = {0};

// ── EMA filter state ──────────────────────────────────────────
static bool  filterInitialized = false;
static float f_ax, f_ay, f_az;
static float f_gx, f_gy, f_gz;

// ── Unit conversion (raw -> AI model units) ───────────────────
// ACCEL_G_CONV: m/s² -> g (resting gravity ≈ 1.0)
// GYRO_DPS_CONV: rad/s -> deg/s
static const float ACCEL_G_CONV   = 1.0f / 9.80665f;   // ÷ 9.81
static const float GYRO_DPS_CONV  = 180.0f / PI;       // × 57.2958

// ── Batch buffer for MQTT publish ─────────────────────────────
struct BatchSample {
    unsigned long t;      // ms relative to batch start; first sample is 0
    float ax, ay, az;
    float gx, gy, gz;
};
static BatchSample batch[BATCH_SIZE];
static int batchIndex = 0;

// Batch start markers. The MQTT contract defines measured_at = ts_ms + t,
// so ts_ms must be the first sample's wall clock and t must be relative.
static unsigned long batchStartMillis   = 0;
static struct timeval batchStartTv      = {0, 0};

// ── Function Prototypes ───────────────────────────────────────
bool    initMPU6050();
bool    connectWiFi();
void    maintainWiFi();
void    startNetworkServices();
bool    connectMQTT();
void    syncTime();
void    readSensor();
void    setupRoutes();
void    printSensorSerial();
String  buildJsonResponse();
void    publishToMqtt();

extern const char DASHBOARD_HTML[] PROGMEM;

// ─────────────────────────────────────────────────────────────
//  SETUP
// ─────────────────────────────────────────────────────────────
void setup() {
    Serial.begin(115200);
    delay(500);

    Serial.println("\n╔══════════════════════════════════════╗");
    Serial.println("║   ESP32 + MPU6050 Web Dashboard      ║");
    Serial.println("╚══════════════════════════════════════╝");

    Wire.begin(MPU_SDA_PIN, MPU_SCL_PIN);
    Serial.printf("[I2C] SDA=%d  SCL=%d\n", MPU_SDA_PIN, MPU_SCL_PIN);

    if (!initMPU6050()) {
        Serial.println("[ERROR] MPU6050 init failed. Check wiring!");
        while (1) { delay(1000); }
    }

    if (!connectWiFi()) {
        Serial.printf("[WARN]  WiFi unavailable. Sampling continues; retrying every %d ms.\n",
                      WIFI_RETRY_INTERVAL_MS);
    } else {
        syncTime();
        startNetworkServices();
    }

    Serial.println("\n[READY] Reading sensor data...\n");
}

// ─────────────────────────────────────────────────────────────
//  LOOP
// ─────────────────────────────────────────────────────────────
void loop() {
    static unsigned long lastSampleTime = 0;
    unsigned long now = millis();

    // Restore WiFi without blocking sensor sampling
    maintainWiFi();

    // Keep MQTT connection alive; reconnect if the link drops
    // (throttled so retries never starve sensor sampling)
    static unsigned long lastMqttAttempt = 0;
    if (WiFi.status() == WL_CONNECTED) {
        if (!mqttClient.connected()) {
            if (millis() - lastMqttAttempt >= MQTT_RETRY_INTERVAL_MS) {
                lastMqttAttempt = millis();
                connectMQTT();
            }
        }
        mqttClient.loop();
    }

    if (now - lastSampleTime >= SAMPLE_INTERVAL_MS) {
        lastSampleTime = now;
        readSensor();
        printSensorSerial();

        // Add sample to batch buffer
        if (sensorData.valid) {
            if (batchIndex == 0) {
                // First sample of a new batch anchors both markers.
                // batchStartMillis is taken from the sample's own timestamp
                // so t[0] is exactly 0 (the validator requires this).
                batchStartMillis = sensorData.timestamp;
                gettimeofday(&batchStartTv, nullptr);
            }
            batch[batchIndex] = {
                sensorData.timestamp - batchStartMillis,
                sensorData.accel_x, sensorData.accel_y, sensorData.accel_z,
                sensorData.gyro_x,  sensorData.gyro_y,  sensorData.gyro_z
            };
            batchIndex++;

            // When batch is full, publish to broker
            if (batchIndex >= BATCH_SIZE) {
                publishToMqtt();
                batchIndex = 0;
            }
        }
    }
}

// ─────────────────────────────────────────────────────────────
//  MPU6050 INITIALIZATION
// ─────────────────────────────────────────────────────────────
bool initMPU6050() {
    Serial.print("[MPU]  Initializing MPU6050... ");
    if (!mpu.begin(MPU_I2C_ADDR)) {
        Serial.println("FAILED");
        return false;
    }
    Serial.println("OK");
    mpu.setAccelerometerRange(ACCEL_RANGE);
    mpu.setGyroRange(GYRO_RANGE);
    mpu.setFilterBandwidth(FILTER_BANDWIDTH);
    Serial.println("[MPU]  Ranges & filter configured.");
    return true;
}

// ─────────────────────────────────────────────────────────────
//  WiFi CONNECTION
// ─────────────────────────────────────────────────────────────
// 起動時だけ使う。登録順に1つずつ試し、最初につながったものを使う。
// まだサンプリング前なので、待ち合わせ（ブロッキング）してよい。
bool connectWiFi() {
    WiFi.mode(WIFI_STA);
    // 切断理由（ESP-IDF の wifi_err_reason_t）を出す。接続失敗の切り分け用。
    // 例: 2=AUTH_EXPIRE 15=4WAY_HANDSHAKE_TIMEOUT 201=NO_AP_FOUND 202=AUTH_FAIL
    WiFi.onEvent([](WiFiEvent_t, WiFiEventInfo_t info) {
        Serial.printf("[WiFi] Disconnect reason=%u\n", info.wifi_sta_disconnected.reason);
    }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
    // 再接続はこのファイル（maintainWiFi）で管理する。ドライバの自動再接続を残すと、
    // 切断直後に同じSSIDへ begin し直され、次のSSIDへの切替が
    // "sta is connecting, cannot set config" で失敗する。
    WiFi.setAutoReconnect(false);
    // 同じSSIDのAPが複数ある環境（校内）では、既定の高速スキャンは最初に見つけたAPへ
    // つなぎに行き、遠くの弱いAPを選ぶことがある。全チャネルを走査し、最も強いAPを選ぶ。
    WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
    WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);

    // 診断用: 見えている登録済みSSIDと電波強度を出す（ステルスSSIDは表示されない）
    int found = WiFi.scanNetworks();
    for (int n = 0; n < found; n++) {
        for (size_t i = 0; i < kNetworkCount; i++) {
            if (WiFi.SSID(n) == kNetworks[i].ssid) {
                Serial.printf("[WiFi] Scan: '%s' ch=%d RSSI=%d dBm\n",
                              kNetworks[i].ssid, WiFi.channel(n), WiFi.RSSI(n));
            }
        }
    }
    WiFi.scanDelete();

    for (size_t i = 0; i < kNetworkCount; i++) {
        Serial.printf("[WiFi] Connecting to '%s' (%u/%u)", kNetworks[i].ssid,
                      (unsigned)(i + 1), (unsigned)kNetworkCount);
        WiFi.begin(kNetworks[i].ssid, kNetworks[i].password);
        unsigned long startTime = millis();
        while (WiFi.status() != WL_CONNECTED && millis() - startTime <= WIFI_TIMEOUT_MS) {
            delay(500);
            Serial.print(".");
        }
        if (WiFi.status() == WL_CONNECTED) {
            currentNetwork = i;
            Serial.printf("\n[WiFi] Connected to '%s'!\n", kNetworks[i].ssid);
            Serial.printf("[WiFi] IP Address: %s\n", WiFi.localIP().toString().c_str());
            Serial.printf("[WiFi] RSSI: %d dBm\n", WiFi.RSSI());
            Serial.printf("[WiFi] MQTT broker for this network: %s\n", kNetworks[i].mqttHost);
            return true;
        }
        Serial.println("\n[WiFi] Timeout!");
        WiFi.disconnect();
    }
    // 次の再試行（maintainWiFi）で先頭から試すよう、最後の添字にしておく
    currentNetwork = kNetworkCount - 1;
    return false;
}

// ─────────────────────────────────────────────────────────────
//  WiFi RECONNECT (non-blocking, called every loop)
//  起動時の接続失敗・運用中の切断の両方から復旧する。
//  WiFi.begin() は接続完了を待たずに戻るため、50 Hz サンプリングを止めない。
// ─────────────────────────────────────────────────────────────
void maintainWiFi() {
    static bool wasConnected = (WiFi.status() == WL_CONNECTED);
    static unsigned long lastAttempt = 0;

    if (WiFi.status() == WL_CONNECTED) {
        if (!wasConnected) {
            wasConnected = true;
            Serial.printf("[WiFi] Reconnected to '%s'. IP: %s  RSSI: %d dBm  MQTT: %s\n",
                          kNetworks[currentNetwork].ssid,
                          WiFi.localIP().toString().c_str(), WiFi.RSSI(),
                          kNetworks[currentNetwork].mqttHost);
            // Non-blocking: SNTP syncs in the background. Batches carry
            // ts=null until the clock is valid (see publishToMqtt).
            configTime(NTP_GMT_OFFSET_SEC, NTP_DAYLIGHT_OFFSET_SEC, NTP_SERVER);
            startNetworkServices();
        }
        return;
    }

    if (wasConnected) {
        wasConnected = false;
        // ドライバの自動再接続は無効（connectWiFi 参照）。1間隔おいてから再試行する。
        lastAttempt = millis();
        Serial.println("[WiFi] Connection lost.");
        return;
    }

    if (lastAttempt == 0 || millis() - lastAttempt >= WIFI_RETRY_INTERVAL_MS) {
        lastAttempt = millis();
        // 試行ごとに次のネットワークへ進む（1つだけなら同じものを再試行）。
        // 例: 校内→自宅へ移動しても、再起動せずに自宅側へつながる。
        currentNetwork = (currentNetwork + 1) % kNetworkCount;
        Serial.printf("[WiFi] Retrying connection to '%s'...\n",
                      kNetworks[currentNetwork].ssid);
        WiFi.disconnect();
        WiFi.begin(kNetworks[currentNetwork].ssid, kNetworks[currentNetwork].password);
    }
}

// ─────────────────────────────────────────────────────────────
//  WEB SERVER START (idempotent)
//  AsyncWebServer は一度だけ begin() する。再接続のたびに呼んでも安全。
// ─────────────────────────────────────────────────────────────
void startNetworkServices() {
    static bool started = false;
    if (started) return;
    started = true;

    setupRoutes();
    server.begin();
    Serial.println("[WEB]  Server started!");
    Serial.printf("[WEB]  Dashboard: http://%s/\n", WiFi.localIP().toString().c_str());
    Serial.printf("[WEB]  API:       http://%s/api/sensor\n", WiFi.localIP().toString().c_str());
}

// ─────────────────────────────────────────────────────────────
//  NTP TIME SYNC
// ─────────────────────────────────────────────────────────────
void syncTime() {
    configTime(NTP_GMT_OFFSET_SEC, NTP_DAYLIGHT_OFFSET_SEC, NTP_SERVER);
    Serial.print("[NTP]  Syncing time");
    struct tm timeinfo;
    bool ok = false;
    for (int i = 0; i < 20 && !ok; i++) {
        ok = getLocalTime(&timeinfo, 500);
        if (!ok) Serial.print(".");
    }
    if (ok) {
        char buf[32];
        strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S", &timeinfo);
        Serial.printf("\n[NTP]  Time synced: %s\n", buf);
    } else {
        Serial.println("\n[NTP]  Sync failed - batches fall back to uptime only.");
    }
}

// ─────────────────────────────────────────────────────────────
//  READ SENSOR (with EMA filter)
// ─────────────────────────────────────────────────────────────
void readSensor() {
    sensors_event_t accel_event, gyro_event, temp_event;

    if (!mpu.getEvent(&accel_event, &gyro_event, &temp_event)) {
        sensorData.valid = false;
        return;
    }

    float raw_ax = accel_event.acceleration.x;
    float raw_ay = accel_event.acceleration.y;
    float raw_az = accel_event.acceleration.z;
    float raw_gx = gyro_event.gyro.x;
    float raw_gy = gyro_event.gyro.y;
    float raw_gz = gyro_event.gyro.z;

    // Exponential Moving Average filter
    if (!filterInitialized) {
        f_ax = raw_ax; f_ay = raw_ay; f_az = raw_az;
        f_gx = raw_gx; f_gy = raw_gy; f_gz = raw_gz;
        filterInitialized = true;
    } else {
        f_ax = FILTER_ALPHA * raw_ax + (1.0f - FILTER_ALPHA) * f_ax;
        f_ay = FILTER_ALPHA * raw_ay + (1.0f - FILTER_ALPHA) * f_ay;
        f_az = FILTER_ALPHA * raw_az + (1.0f - FILTER_ALPHA) * f_az;
        f_gx = FILTER_ALPHA * raw_gx + (1.0f - FILTER_ALPHA) * f_gx;
        f_gy = FILTER_ALPHA * raw_gy + (1.0f - FILTER_ALPHA) * f_gy;
        f_gz = FILTER_ALPHA * raw_gz + (1.0f - FILTER_ALPHA) * f_gz;
    }

    // Store in AI model units: accel in g, gyro in deg/s
    sensorData.accel_x     = f_ax * ACCEL_G_CONV;
    sensorData.accel_y     = f_ay * ACCEL_G_CONV;
    sensorData.accel_z     = f_az * ACCEL_G_CONV;
    sensorData.gyro_x      = f_gx * GYRO_DPS_CONV;
    sensorData.gyro_y      = f_gy * GYRO_DPS_CONV;
    sensorData.gyro_z      = f_gz * GYRO_DPS_CONV;
    sensorData.temperature = temp_event.temperature;
    sensorData.timestamp   = millis();
    sensorData.valid       = true;
}

// ─────────────────────────────────────────────────────────────
//  SERIAL PRINT
// ─────────────────────────────────────────────────────────────
void printSensorSerial() {
    if (!sensorData.valid) { Serial.println("[SENSOR] Read failed!"); return; }
    Serial.printf(
        "[t=%lums] Accel(g):    X=%7.3f  Y=%7.3f  Z=%7.3f  | "
        "Gyro(deg/s): X=%7.3f  Y=%7.3f  Z=%7.3f  | Temp: %.1f°C\n",
        sensorData.timestamp,
        sensorData.accel_x, sensorData.accel_y, sensorData.accel_z,
        sensorData.gyro_x,  sensorData.gyro_y,  sensorData.gyro_z,
        sensorData.temperature
    );
}

// ─────────────────────────────────────────────────────────────
//  BUILD JSON RESPONSE
// ─────────────────────────────────────────────────────────────
String buildJsonResponse() {
    JsonDocument doc;
    doc["timestamp"] = sensorData.timestamp;
    doc["valid"]     = sensorData.valid;

    JsonObject accel = doc["accelerometer"].to<JsonObject>();
    accel["x"]    = serialized(String(sensorData.accel_x, 4));
    accel["y"]    = serialized(String(sensorData.accel_y, 4));
    accel["z"]    = serialized(String(sensorData.accel_z, 4));
    accel["unit"] = "g";

    JsonObject gyro = doc["gyroscope"].to<JsonObject>();
    gyro["x"]    = serialized(String(sensorData.gyro_x, 4));
    gyro["y"]    = serialized(String(sensorData.gyro_y, 4));
    gyro["z"]    = serialized(String(sensorData.gyro_z, 4));
    gyro["unit"] = "deg/s";

    doc["temperature"]["value"] = serialized(String(sensorData.temperature, 2));
    doc["temperature"]["unit"]  = "°C";

    doc["device"]["ssid"] = WiFi.SSID();
    doc["device"]["ip"]   = WiFi.localIP().toString();
    doc["device"]["rssi"] = WiFi.RSSI();

    String output;
    serializeJson(doc, output);
    return output;
}

// ─────────────────────────────────────────────────────────────
//  MQTT CONNECTION (with Last Will & Testament)
// ─────────────────────────────────────────────────────────────
bool connectMQTT() {
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("[MQTT] WiFi not connected, cannot reach broker.");
        return false;
    }

    // 接続中のWi-Fiに対応するBrokerを使う（ネットワークが変わると接続先も変わる）
    const char *host = kNetworks[currentNetwork].mqttHost;
    if (host == nullptr || host[0] == '\0') {
        Serial.printf("[MQTT] No broker set for '%s'. Skipping.\n",
                      kNetworks[currentNetwork].ssid);
        return false;
    }
    mqttClient.setServer(host, MQTT_PORT);

    // Batches are ~10 KB; PubSubClient's default 256 B buffer is too small.
    mqttClient.setBufferSize(MQTT_BUFFER_SIZE);

    Serial.printf("[MQTT] Connecting to broker %s:%d ...\n", host, MQTT_PORT);
    bool ok;
    if (strlen(MQTT_USER) > 0) {
        ok = mqttClient.connect(DEVICE_ID, MQTT_USER, MQTT_PASS,
                                MQTT_TOPIC_STATUS, 1, true, "offline");
    } else {
        ok = mqttClient.connect(DEVICE_ID, MQTT_TOPIC_STATUS, 1, true, "offline");
    }

    if (ok) {
        Serial.println("[MQTT] Connected!");
        mqttClient.publish(MQTT_TOPIC_STATUS, "online", true);
        Serial.printf("[MQTT] Publishing data to: %s\n", MQTT_TOPIC_DATA);
        return true;
    }

    Serial.printf("[MQTT] Connect failed (rc=%d). Retrying in a few seconds...\n",
                  mqttClient.state());
    return false;
}

// ─────────────────────────────────────────────────────────────
//  PUBLISH BATCH TO MQTT BROKER
// ─────────────────────────────────────────────────────────────
void publishToMqtt() {
    if (WiFi.status() != WL_CONNECTED || !mqttClient.connected()) {
        Serial.println("[MQTT] Not connected, skipping publish.");
        return;
    }

    // Build JSON payload
    JsonDocument doc;
    doc["device_id"] = DEVICE_ID;

    // Absolute wall-clock time (NTP) of the batch START, so that
    // measured_at = ts_ms + sample.t lands on the real sample instants.
    // ts = ISO-8601 (local, ms precision), ts_ms = Unix epoch milliseconds.
    // Falls back to null if time is unsynced.
    const struct timeval tv = batchStartTv;
    if (tv.tv_sec > 1600000000L) {          // sanity: later than Sep 2020
        struct tm timeinfo;
        time_t secs = tv.tv_sec;
        localtime_r(&secs, &timeinfo);
        char iso[32], full[40];
        strftime(iso, sizeof(iso), "%Y-%m-%dT%H:%M:%S", &timeinfo);
        snprintf(full, sizeof(full), "%s.%03ld", iso, tv.tv_usec / 1000);
        doc["ts"]    = full;
        doc["ts_ms"] = (uint64_t)tv.tv_sec * 1000ULL + tv.tv_usec / 1000;
    } else {
        doc["ts"]    = nullptr;
        doc["ts_ms"] = nullptr;
    }
    doc["boot_ms"] = millis();
    doc["tz_offset_sec"] = NTP_GMT_OFFSET_SEC;

    JsonArray samples = doc["samples"].to<JsonArray>();

    for (int i = 0; i < BATCH_SIZE; i++) {
        JsonObject s = samples.add<JsonObject>();
        s["t"]  = batch[i].t;
        s["ax"] = serialized(String(batch[i].ax, 4));
        s["ay"] = serialized(String(batch[i].ay, 4));
        s["az"] = serialized(String(batch[i].az, 4));
        s["gx"] = serialized(String(batch[i].gx, 4));
        s["gy"] = serialized(String(batch[i].gy, 4));
        s["gz"] = serialized(String(batch[i].gz, 4));
    }

    String payload;
    serializeJson(doc, payload);

    // Publish to broker (PubSubClient uses QoS 0, not retained)
    bool ok = mqttClient.publish(MQTT_TOPIC_DATA, payload.c_str());
    if (ok) {
        Serial.printf("[MQTT] Published %d samples (%d bytes) to %s\n",
                      BATCH_SIZE, payload.length(), MQTT_TOPIC_DATA);
    } else {
        Serial.println("[MQTT] Publish FAILED.");
    }
}

// ─────────────────────────────────────────────────────────────
//  WEB SERVER ROUTES
// ─────────────────────────────────────────────────────────────
void setupRoutes() {
    server.on("/", HTTP_GET, [](AsyncWebServerRequest *request) {
        request->send(200, "text/html", DASHBOARD_HTML);
    });

    server.on("/api/sensor", HTTP_GET, [](AsyncWebServerRequest *request) {
        String json = buildJsonResponse();
        AsyncWebServerResponse *response = request->beginResponse(200, "application/json", json);
        response->addHeader("Access-Control-Allow-Origin", "*");
        response->addHeader("Cache-Control", "no-cache");
        request->send(response);
    });

    server.on("/api/status", HTTP_GET, [](AsyncWebServerRequest *request) {
        JsonDocument doc;
        doc["status"]       = "ok";
        doc["uptime_ms"]    = millis();
        doc["free_heap"]    = ESP.getFreeHeap();
        doc["chip_model"]   = ESP.getChipModel();
        doc["wifi_rssi"]    = WiFi.RSSI();
        doc["sensor_valid"] = sensorData.valid;
        String json;
        serializeJson(doc, json);
        request->send(200, "application/json", json);
    });

    server.onNotFound([](AsyncWebServerRequest *request) {
        request->send(404, "application/json", "{\"error\":\"Not found\"}");
    });
}

#include "dashboard.h"
