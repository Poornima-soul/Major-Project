/*     ESP32 Tensile Tester - MAIN CODE    - HC-SR04 ultrasonic sensor with median filtering    - Force simulation (10N start, 2N increments every 300ms)    - Material break detection    - HTTP Server for commands    - HTTP POST to send sensor data to Flask backend */

#include <WiFi.h>
#include <WebServer.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <math.h>

// ============ WiFi Configuration ============
const char* WIFI_SSID = "redmi13pro";
const char* WIFI_PASS = "12345678";
const char* BACKEND_URL = "http://192.168.0.100:5000";  // UPDATE: Your PC IP

// ============ Pins ============
#define TRIG_PIN 12
#define ECHO_PIN 14
#define BUZZER_PIN 27

// ============ Material Parameters ============
float gaugeL0 = 50.0f;      // mm - gauge length
float area_mm2 = 78.54f;    // mm² - cross-sectional area

// ============ Force Simulation ============
float forceN = 10.0f;       // Starting force
const float forceStep = 2.0f;
const unsigned long forceInterval = 300;  // ms
const float maxForce = 1000.0f;

// ============ Ultrasonic Filtering ============
const int DIST_BUF = 7;
float distBuf[DIST_BUF];
int distIdx = 0;
bool distBufFilled = false;
float lastGoodDist = -1.0f;

const float MIN_VALID_DISTANCE = 10.0f;
const float MAX_VALID_DISTANCE = 3000.0f;

// ============ Test State ============
bool running = false;
bool broken = false;
float baselineDist = 0.0f;
int breakCount = 0;
const int BREAK_CONSECUTIVE_N = 8;
float break_strain_limit = 0.80f;

// ============ Web Server ============
WebServer server(80);

// ============ Timing ============
unsigned long lastCheck = 0;
unsigned long lastForceUpdate = 0;
unsigned long lastDataSend = 0;
const unsigned long dataSendInterval = 500;  // Send to backend every 500ms

// ============ Helper Functions ============
void beep(int ms) {
    tone(BUZZER_PIN, 2000, ms);
}

float rawDistanceMM() {
    digitalWrite(TRIG_PIN, LOW);
    delayMicroseconds(4);
    digitalWrite(TRIG_PIN, HIGH);
    delayMicroseconds(10);
    digitalWrite(TRIG_PIN, LOW);

    long duration = pulseIn(ECHO_PIN, HIGH, 40000);
    if (duration == 0) return -1.0f;

    float d = (duration * 0.0343f / 2.0f) * 10.0f;
    return d;
}

void pushDistance(float d) {
    if (d < 0) return;
    distBuf[distIdx++] = d;
    if (distIdx >= DIST_BUF) {
        distIdx = 0;
        distBufFilled = true;
    }
}

float medianOfBuffer() {
    int n = distBufFilled ? DIST_BUF : distIdx;
    if (n == 0) return -1.0f;

    float tmp[DIST_BUF];
    for (int i = 0; i < n; i++) tmp[i] = distBuf[i];

    // Insertion sort
    for (int i = 1; i < n; i++) {
        float v = tmp[i];
        int j = i - 1;
        while (j >= 0 && tmp[j] > v) {
            tmp[j + 1] = tmp[j];
            j--;
        }
        tmp[j + 1] = v;
    }
    return tmp[n / 2];
}

float getFilteredDistanceMM() {
    float rd = rawDistanceMM();
    if (rd < 0) {
        if (lastGoodDist > 0) return lastGoodDist;
        return baselineDist;
    }

    if (rd < MIN_VALID_DISTANCE || rd > MAX_VALID_DISTANCE) {
        Serial.printf("⚠️ Outlier: %.1f mm\n", rd);
        if (lastGoodDist > 0) return lastGoodDist;
        return baselineDist;
    }

    pushDistance(rd);
    float med = medianOfBuffer();
    if (med > 0) lastGoodDist = med;
    return (med > 0) ? med : rd;
}

// ============ Data Building ============
String buildJSON() {
    float dist = getFilteredDistanceMM();
    float elong = dist - baselineDist;
    if (elong < 0) elong = 0.0f;

    // Safety clamp
    float maxElongClamp = gaugeL0 * 3.0f;
    if (elong > maxElongClamp) elong = maxElongClamp;

    // Strain calculations
    float eng_strain = (gaugeL0 > 0.0f) ? (elong / gaugeL0) : 0.0f;
    float eng_stress = (area_mm2 > 0.0f) ? (forceN / area_mm2) : 0.0f;

    // True stress/strain
    float Lc = gaugeL0 + elong;
    float A_true = (Lc > 0.0f) ? (area_mm2 * (gaugeL0 / Lc)) : area_mm2;
    float true_stress = (A_true > 0.0f) ? (forceN / A_true) : eng_stress;
    float true_strain = (eng_strain > 0) ? log(1.0f + eng_strain) : 0.0f;

    StaticJsonDocument<256> doc;
    doc["running"] = running;
    doc["broken"] = broken;
    doc["force_n"] = forceN;
    doc["distance_mm"] = dist;
    doc["elong_mm"] = elong;
    doc["eng_strain"] = eng_strain;
    doc["eng_stress_mpa"] = eng_stress;
    doc["true_stress_mpa"] = true_stress;
    doc["true_strain"] = true_strain;

    String out;
    serializeJson(doc, out);
    return out;
}

// ============ HTTP Handlers ============
void handle_status() {
    server.send(200, "application/json", buildJSON());
    Serial.println("📡 Status requested");
}

void handle_config_get() {
    StaticJsonDocument<128> doc;
    doc["L0"] = gaugeL0;
    doc["area"] = area_mm2;
    doc["limit_strain"] = break_strain_limit;
    doc["force_start"] = forceN;
    doc["force_step"] = forceStep;
    doc["force_interval_ms"] = forceInterval;
    String out;
    serializeJson(doc, out);
    server.send(200, "application/json", out);
}

void handle_cmd() {
    if (server.method() != HTTP_POST) {
        server.send(405, "text/plain", "Only POST");
        return;
    }

    String body = server.arg("plain");
    StaticJsonDocument<256> doc;
    DeserializationError err = deserializeJson(doc, body);

    if (err) {
        server.send(400, "application/json", "{\"error\":\"invalid json\"}");
        return;
    }

    String cmd = doc["cmd"] | "";

    if (cmd == "START") {
        Serial.println("📢 START command received from backend");
        running = true;
        broken = false;
        breakCount = 0;

        // Compute baseline
        Serial.println("   Computing baseline distance...");
        float s = 0.0f;
        int c = 0;

        for (int i = 0; i < 10; i++) {
            float d = rawDistanceMM();
            if (d > 0 && d >= MIN_VALID_DISTANCE && d <= MAX_VALID_DISTANCE) {
                s += d;
                c++;
            }
            delay(70);
        }

        baselineDist = (c > 0) ? (s / c) : getFilteredDistanceMM();
        lastGoodDist = baselineDist;

        for (int i = 0; i < DIST_BUF; i++) distBuf[i] = baselineDist;
        distIdx = 0;
        distBufFilled = true;

        Serial.printf("   ✅ Baseline: %.2f mm\n", baselineDist);

        if (doc.containsKey("force_start")) forceN = (float)doc["force_start"];
        if (doc.containsKey("limit_strain")) break_strain_limit = (float)doc["limit_strain"];

        beep(200);
        server.send(200, "application/json", "{\"status\":\"started\"}");
    }
    else if (cmd == "STOP") {
        Serial.println("📢 STOP command received from backend");
        running = false;
        server.send(200, "application/json", "{\"status\":\"stopped\"}");
    }
    else if (cmd == "SET_PARAMS") {
        Serial.println("📢 SET_PARAMS command received");

        if (doc.containsKey("L0")) {
            gaugeL0 = (float)doc["L0"];
            Serial.printf("   L0 set to: %.2f mm\n", gaugeL0);
        }
        if (doc.containsKey("area")) {
            area_mm2 = (float)doc["area"];
            Serial.printf("   Area set to: %.2f mm²\n", area_mm2);
        }
        if (doc.containsKey("force_start")) {
            forceN = (float)doc["force_start"];
        }
        if (doc.containsKey("limit_strain")) {
            break_strain_limit = (float)doc["limit_strain"];
        }

        server.send(200, "application/json", "{\"status\":\"updated\"}");
    }
    else {
        server.send(400, "application/json", "{\"error\":\"unknown command\"}");
    }
}

// ============ Backend Communication ============
// Fixed: removed try/catch (exceptions not available). Use HTTPClient safely.
void sendDataToBackend() {
    if (!running) return;

    unsigned long now = millis();
    if (now - lastDataSend < dataSendInterval) return;
    lastDataSend = now;

    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("⚠️ WiFi disconnected, skipping backend send");
        return;
    }

    HTTPClient http;
    String jsonData = buildJSON();
    String url = String(BACKEND_URL) + "/api/sensor/data";

    if (!http.begin(url)) {
        Serial.println("❌ HTTP begin failed");
        return;
    }
    http.addHeader("Content-Type", "application/json");

    int httpResponseCode = http.POST((uint8_t*)jsonData.c_str(), jsonData.length());

    if (httpResponseCode > 0) {
        if (httpResponseCode == 200) {
            float disp = (getFilteredDistanceMM() - baselineDist);
            Serial.printf("📤 Data sent to backend | Force: %.2fN, Disp: %.2fmm\n", forceN, disp);
        } else {
            Serial.printf("⚠️ Backend response: %d\n", httpResponseCode);
        }
    } else {
        Serial.printf("❌ HTTP POST failed, error: %d\n", httpResponseCode);
    }

    http.end();
}

// ============ Setup ============
void setup() {
    Serial.begin(115200);
    delay(1000);

    Serial.println("\n\n");
    Serial.println("╔════════════════════════════════════════════════════════╗");
    Serial.println("║   ESP32 TENSILE TESTER - Starting Up                   ║");
    Serial.println("╚════════════════════════════════════════════════════════╝");

    pinMode(TRIG_PIN, OUTPUT);
    pinMode(ECHO_PIN, INPUT);
    pinMode(BUZZER_PIN, OUTPUT);
    digitalWrite(BUZZER_PIN, LOW);

    // ===== WiFi Connection =====
    Serial.printf("\n🔌 Connecting to WiFi: %s\n", WIFI_SSID);
    WiFi.begin(WIFI_SSID, WIFI_PASS);

    int attempts = 0;
    while (WiFi.status() != WL_CONNECTED && attempts < 20) {
        delay(500);
        Serial.print(".");
        attempts++;
    }

    Serial.println();
    if (WiFi.status() == WL_CONNECTED) {
        Serial.println("✅ WiFi Connected!");
        Serial.print("   ESP32 IP: ");
        Serial.println(WiFi.localIP());
        Serial.print("   Backend: ");
        Serial.println(BACKEND_URL);
    } else {
        Serial.println("❌ WiFi Connection Failed!");
    }

    // ===== Distance Buffer Init =====
    for (int i = 0; i < DIST_BUF; i++) distBuf[i] = 0.0f;

    // ===== Initial Baseline =====
    Serial.println("\n📏 Computing initial baseline...");
    float s = 0.0f;
    int c = 0;
    for (int i = 0; i < 8; i++) {
        float d = rawDistanceMM();
        if (d > 0 && d >= MIN_VALID_DISTANCE && d <= MAX_VALID_DISTANCE) {
            s += d;
            c++;
        }
        delay(70);
    }
    baselineDist = (c > 0) ? (s / c) : 100.0f;
    lastGoodDist = baselineDist;
    Serial.printf("   Baseline: %.2f mm\n", baselineDist);

    // ===== HTTP Server =====
    server.on("/status", HTTP_GET, handle_status);
    server.on("/config", HTTP_GET, handle_config_get);
    server.on("/cmd", HTTP_POST, handle_cmd);
    server.begin();

    Serial.println("\n🌐 HTTP Server started on port 80");
    Serial.println("   /status   - Get current readings");
    Serial.println("   /config   - Get configuration");
    Serial.println("   /cmd      - Send command (POST)");

    Serial.println("\n📡 Backend Communication:");
    Serial.println("   Pushing sensor data every 500ms");

    Serial.println("\n⏩ System ready!\n");
    beep(100);
}

// ============ Loop ============
void loop() {
    server.handleClient();

    unsigned long now = millis();

    // ===== Smooth Force Increment =====
    if (running && !broken && (now - lastForceUpdate >= forceInterval)) {
        lastForceUpdate = now;
        forceN += forceStep;
        if (forceN > maxForce) forceN = maxForce;

        Serial.printf("📈 Force: %.2f N\n", forceN);
    }

    // ===== Break Detection =====
    if (running && !broken && (now - lastCheck >= 250)) {
        lastCheck = now;

        float dist = getFilteredDistanceMM();
        float elong = dist - baselineDist;
        if (elong < 0) elong = 0;

        float eng_strain = (gaugeL0 > 0.0f) ? (elong / gaugeL0) : 0.0f;

        // Debug: Print every 1 second
        static unsigned long lastPrint = 0;
        if (now - lastPrint > 1000) {
            Serial.printf("   Distance: %.2f mm, Elong: %.2f mm, Strain: %.4f\n",
                          dist, elong, eng_strain);
            lastPrint = now;
        }

        // Check break condition
        if (elong > 1.0f && eng_strain > break_strain_limit) {
            breakCount++;
            if (breakCount == 1) {
                Serial.printf("⚠️ High strain detected: %.4f (count=%d/%d)\n",
                              eng_strain, breakCount, BREAK_CONSECUTIVE_N);
            }
        } else {
            if (breakCount > 0) breakCount = 0;
        }

        // Material break detected
        if (breakCount >= BREAK_CONSECUTIVE_N) {
            broken = true;
            running = false;
            Serial.println("\n╔════════════════════════════════════════════════════════╗");
            Serial.println("║  🔴 SPECIMEN BROKEN DETECTED!                          ║");
            Serial.printf("║  Strain at break: %.4f                                ║\n", eng_strain);
            Serial.printf("║  Force at break: %.2f N                               ║\n", forceN);
            Serial.println("╚════════════════════════════════════════════════════════╝");
            beep(800);
        }
    }

    // ===== Send Data to Backend =====
    sendDataToBackend();

    delay(10);
}
