// esp32_rs485_bridge.ino
// JK-BD6A24S6P (RS485 Modbus, UART1 protocol 001) -> ESP32 -> HTTPS -> Digital Twin
// Campus Wi-Fi (open SSID + Cloudpath captive portal) with WiFiManager fallback
//
// Wiring:
//   MAX485 RO    -> ESP32 GPIO16 (RX2)  *through divider: 1k series, 2k to GND*
//   MAX485 DI    -> ESP32 GPIO17 (TX2)
//   MAX485 DE+RE -> ESP32 GPIO4
//   MAX485 VCC   -> 5V, GND -> GND
//   MAX485 A/B   -> JK BMS RS485 A/B
//   GPIO2        -> status LED (onboard LED on most DevKit boards)
//
// Libraries (Library Manager): "WiFiManager" by tzapu
// Board: ESP32 Dev Module (Arduino-ESP32 core 3.x)
// ============================================================================
#include <math.h>
#include <time.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>

// ============================================================================
// >>> CONFIGURE
// ============================================================================
#define PACK_ID    "PACK-8S11P-001"
#define SERVER_URL "https://fpu-digital-twin.vercel.app/telemetry/ingest/raw"
#define API_KEY    "a9c613d862383fe5fdf3d1d45030150edb77965ccba85773fc190c281a1e5253"

// Fallback setup hotspot (used if the campus network is unreachable)
#define SETUP_AP_NAME "TwinPack-Setup"
#define SETUP_AP_PASS "ChangeMe1234"

#define SERIES_COUNT 8      // 8 for 8S11P
#define MODBUS_ADDR  1      // "Device address" in the JK app
#define POLL_MS      2000   // ms between samples

// ---- Campus Wi-Fi ----
#define USE_CAMPUS_WIFI 1            // 1 = try campus SSID first, 0 = WiFiManager only
#define CAMPUS_SSID "SU-Student"     // or "Guest" (both are open networks)
#define CAMPUS_JOIN_MS 60000

// ---- Captive portal login ----
#define USE_PORTAL_LOGIN 1                   // 1 = log in automatically, 0 = no portal handling
#define PORTAL_USER "144859"   // use a spare account if possible
#define PORTAL_PASS "Maziwaistop#1"
// Leave "" to read it from the login form. Quick fix if that fails, e.g.:
// "https://sangale.strathmore.edu/enroll/StrathmoreUniversity/Student/submit-credential"
#define PORTAL_SUBMIT_OVERRIDE ""
#define PORTAL_RECHECK_MS 60000      // how often to verify internet access
#define LOGIN_RETRY_MS    30000      // minimum gap between login attempts
#define PAGE_MAX_BYTES    24000      // max page body kept in RAM

// ============================================================================
// Hardware pins & timing
// ============================================================================
#define USE_MAX485 1
#define PIN_RX 16
#define PIN_TX 17
#define PIN_DE_RE 4
#define PIN_LED 2
#define BMS_BAUD 115200
#define LISTEN_MS 1800
#define IDLE_MS 120
#define DUMP_RAW 1                 // 1 = print raw BMS bytes (set to 0 when it works)
#define MAX_POST_FAILS 30
#define WIFI_DOWN_REBOOT_MS 300000

// ============================================================================
// State
// ============================================================================
static uint8_t rx[900];
static size_t rxn = 0;
static uint16_t postFails = 0;
static bool lastPostOk = false;
static bool bmsOk = false;
static uint32_t wifiDownSince = 0;

static bool netOk = false;           // true = verified real internet
static uint32_t lastNetCheck = 0;
static uint32_t lastLoginTry = 0;

// ---------- Modbus CRC16 ----------
static uint16_t crc16(const uint8_t *p, size_t n) {
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < n; i++) {
    crc ^= p[i];
    for (int b = 0; b < 8; b++)
      crc = (crc & 1) ? (crc >> 1) ^ 0xA001 : (crc >> 1);
  }
  return crc;
}

// ---------- request: write 0x0000 to register 0x1620 (FC 0x10) ----------
static size_t buildRequest(uint8_t *o, uint8_t addr) {
  o[0] = addr; o[1] = 0x10; o[2] = 0x16; o[3] = 0x20;
  o[4] = 0x00; o[5] = 0x01; o[6] = 0x02; o[7] = 0x00; o[8] = 0x00;
  uint16_t c = crc16(o, 9);
  o[9] = c & 0xFF;
  o[10] = c >> 8;
  return 11;
}

static void sendRequest() {
  uint8_t req[11];
  size_t n = buildRequest(req, MODBUS_ADDR);
  while (Serial2.available()) Serial2.read();
#if USE_MAX485
  digitalWrite(PIN_DE_RE, HIGH);
  delayMicroseconds(100);
#endif
  Serial2.write(req, n);
  Serial2.flush();
#if USE_MAX485
  delayMicroseconds(100);
  digitalWrite(PIN_DE_RE, LOW);
#endif
  Serial.printf("[RS485] sent Modbus FC16 request (%u bytes)\n", (unsigned)n);
}

static void collectAnswer() {
  rxn = 0;
  uint32_t t0 = millis(), lastByte = 0;
  while (millis() - t0 < LISTEN_MS) {
    while (Serial2.available()) {
      int c = Serial2.read();
      if (rxn < sizeof(rx)) rx[rxn++] = (uint8_t)c;
      lastByte = millis();
    }
    if (rxn && millis() - lastByte > IDLE_MS) break;
    delay(1);
  }
}

static void dumpHex(size_t maxBytes) {
  size_t n = rxn < maxBytes ? rxn : maxBytes;
  for (size_t i = 0; i < n; i++) {
    Serial.printf("%02X ", rx[i]);
    if ((i & 31) == 31) Serial.println();
  }
  Serial.println();
}

// ---------- little-endian helpers ----------
static inline uint16_t u16(const uint8_t *p) { return p[0] | (p[1] << 8); }
static inline int16_t  s16(const uint8_t *p) { return (int16_t)u16(p); }
static inline uint32_t u32(const uint8_t *p) { return u16(p) | ((uint32_t)u16(p + 2) << 16); }
static inline int32_t  s32(const uint8_t *p) { return (int32_t)u32(p); }

struct Layout {
  const char *name;
  uint8_t maxCells;
  uint16_t offTotalV, offCurrent, offMosT, offT1, offT2;
  uint16_t offBalCurrent, offSoc, offRemCap, offCycles;
};

static const Layout L24 = {"24S layout", 24, 118, 126, 112, 130, 132, 134, 139, 140, 148};
static const Layout L32 = {"32S layout", 32, 150, 158, 144, 162, 164, 170, 173, 174, 182};

static float sumCells(const uint8_t *f, uint8_t maxCells, uint8_t &count,
                      float &vmin, float &vmax) {
  float s = 0;
  count = 0; vmin = 99; vmax = 0;
  for (uint8_t i = 0; i < maxCells; i++) {
    uint16_t mv = u16(f + 6 + 2 * i);
    if (mv >= 1500 && mv <= 5000) {
      float v = mv / 1000.0f;
      s += v; count++;
      if (v < vmin) vmin = v;
      if (v > vmax) vmax = v;
    }
  }
  return s;
}

// ============================================================================
// Captive portal support: small raw HTTP client with a cookie jar
// ============================================================================
struct Resp { int code; String location; String body; };

static String jN[8], jV[8];
static int jCount = 0;
static String jarHost;               // cookies are only sent to / stored from this host

static void jarSet(const String &n, const String &v) {
  for (int i = 0; i < jCount; i++) if (jN[i] == n) { jV[i] = v; return; }
  if (jCount < 8) { jN[jCount] = n; jV[jCount++] = v; }
}
static String jarGet(const String &name) {
  for (int i = 0; i < jCount; i++) if (jN[i] == name) return jV[i];
  return "";
}
static String jarHeader() {
  String s;
  for (int i = 0; i < jCount; i++) { if (i) s += "; "; s += jN[i] + "=" + jV[i]; }
  return s;
}
static String urlEnc(const String &s) {
  String o; char b[4];
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.' || c == '~') o += c;
    else { snprintf(b, sizeof(b), "%%%02X", (uint8_t)c); o += b; }
  }
  return o;
}
static bool splitUrl(String u, bool &tls, String &host, uint16_t &port, String &path) {
  if (u.startsWith("https://")) { tls = true; u = u.substring(8); port = 443; }
  else if (u.startsWith("http://")) { tls = false; u = u.substring(7); port = 80; }
  else return false;
  int s = u.indexOf('/');
  String hp = s < 0 ? u : u.substring(0, s);
  path = s < 0 ? "/" : u.substring(s);
  int c = hp.indexOf(':');
  if (c >= 0) { port = hp.substring(c + 1).toInt(); host = hp.substring(0, c); }
  else host = hp;
  return true;
}
static String originOf(const String &u) {
  int p = u.indexOf("://") + 3;
  int s = u.indexOf('/', p);
  return s < 0 ? u : u.substring(0, s);
}
static String hostOf(const String &u) {
  bool t; String h, p; uint16_t pt;
  return splitUrl(u, t, h, pt, p) ? h : String("");
}
// Resolves a (possibly relative) URL against the page it came from
static String absUrl(const String &loc, const String &base) {
  if (loc.startsWith("http://") || loc.startsWith("https://")) return loc;
  if (loc.startsWith("/")) return originOf(base) + loc;
  String b = base;
  int q = b.indexOf('?');
  if (q > 0) b = b.substring(0, q);
  int s = b.lastIndexOf('/');
  if (s > 8) return b.substring(0, s + 1) + loc;
  return originOf(base) + "/" + loc;
}

// Decodes JS string escapes: \/ -> /, \x26 -> &, \- -> -
static String jsUnescape(const String &s) {
  String o;
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '\\' && i + 1 < s.length()) {
      char n = s[i + 1];
      if (n == 'x' && i + 3 < s.length()) {
        o += (char)strtol(s.substring(i + 2, i + 4).c_str(), nullptr, 16);
        i += 3;
      } else { o += n; i++; }
    } else o += c;
  }
  return o;
}

// Finds  window.location='...'  in a page and returns the decoded URL
static String jsRedirect(const String &html) {
  int p = html.indexOf("window.location");
  if (p < 0) return "";
  int q = html.indexOf('\'', p);
  char quote = '\'';
  int q2 = html.indexOf('"', p);
  if (q < 0 || (q2 >= 0 && q2 < q)) { q = q2; quote = '"'; }
  if (q < 0) return "";
  int e = html.indexOf(quote, q + 1);
  if (e < 0) return "";
  return jsUnescape(html.substring(q + 1, e));
}

// Finds  <meta http-equiv="refresh" content="0;url=...">
static String metaRefreshUrl(const String &html) {
  String low = html;
  low.toLowerCase();
  int m = low.indexOf("http-equiv=\"refresh\"");
  if (m < 0) m = low.indexOf("http-equiv='refresh'");
  if (m < 0) return "";
  int u = low.indexOf("url=", m);
  if (u < 0) return "";
  int e = u + 4;
  while (e < (int)html.length() && html[e] != '"' && html[e] != '\'' && html[e] != '>') e++;
  return html.substring(u + 4, e);
}

static Resp request(const String &url, const char *method, const String &body,
                    bool keepBody, const String &referer = "") {
  Resp r{-1, "", ""};
  bool tls; String host, path; uint16_t port;
  if (!splitUrl(url, tls, host, port, path)) return r;

  WiFiClient plain;
  WiFiClientSecure sec;
  sec.setInsecure();                 // campus portals often use internal certificates
  WiFiClient &c = tls ? (WiFiClient &)sec : plain;
  if (!c.connect(host.c_str(), port, 8000)) {
    Serial.println("[Portal] connect fail: " + host);
    return r;
  }

  String req = String(method) + " " + path + " HTTP/1.0\r\nHost: " + host +
               "\r\nUser-Agent: Mozilla/5.0\r\nAccept: text/html,*/*\r\nConnection: close\r\n";
  if (jarHost.length() && host == jarHost && jCount) req += "Cookie: " + jarHeader() + "\r\n";
  if (referer.length()) req += "Referer: " + referer + "\r\nOrigin: " + originOf(referer) + "\r\n";
  if (body.length())
    req += "Content-Type: application/x-www-form-urlencoded\r\nContent-Length: " +
           String(body.length()) + "\r\n";
  req += "\r\n" + body;
  c.print(req);

  uint32_t t0 = millis();
  while (!c.available() && c.connected() && millis() - t0 < 8000) delay(10);
  String line = c.readStringUntil('\n');
  if (line.length() < 12) { c.stop(); return r; }
  r.code = line.substring(9, 12).toInt();

  while (c.connected() || c.available()) {
    line = c.readStringUntil('\n');
    if (line == "\r" || line.length() == 0) break;
    String low = line;
    low.toLowerCase();
    if (low.startsWith("location:")) {
      r.location = line.substring(9);
      r.location.trim();
    } else if (low.startsWith("set-cookie:") && jarHost.length() && host == jarHost) {
      String kv = line.substring(11);
      kv.trim();
      int sc = kv.indexOf(';');
      if (sc > 0) kv = kv.substring(0, sc);
      int eq = kv.indexOf('=');
      if (eq > 0) jarSet(kv.substring(0, eq), kv.substring(eq + 1));
    }
  }
  if (keepBody) {
    t0 = millis();
    while ((c.connected() || c.available()) && r.body.length() < PAGE_MAX_BYTES &&
           millis() - t0 < 8000) {
      while (c.available() && r.body.length() < PAGE_MAX_BYTES) r.body += (char)c.read();
      delay(1);
    }
  }
  c.stop();
  return r;
}

static String extractCsrf(const String &html) {
  int p = html.indexOf("_csrf");
  while (p >= 0) {
    int v = html.indexOf("value=\"", p);
    if (v >= 0 && v - p < 200) {
      int e = html.indexOf('"', v + 7);
      if (e > v) return html.substring(v + 7, e);
    }
    p = html.indexOf("_csrf", p + 5);
  }
  return "";
}

// Reads the URL that contains "submit-credential" out of the form (quote to quote)
static String extractSubmitUrl(const String &html) {
  int a = html.indexOf("submit-credential");
  if (a < 0) return "";
  int s = -1, e = -1;
  for (int i = a; i >= 0 && a - i < 300; i--)
    if (html[i] == '"' || html[i] == '\'') { s = i; break; }
  for (int i = a; i < (int)html.length() && i - a < 100; i++)
    if (html[i] == '"' || html[i] == '\'') { e = i; break; }
  if (s < 0 || e <= s) return "";
  return html.substring(s + 1, e);
}

// true only if we can really reach the internet (a portal answers 302/200)
static bool hasInternet() {
  Resp r = request("http://connectivitycheck.gstatic.com/generate_204", "GET", "", false);
  return r.code == 204;
}

static bool campusLogin() {
  jCount = 0;
  jarHost = "";
  Resp r = request("http://connectivitycheck.gstatic.com/generate_204", "GET", "", false);
  if (r.code == 204) { Serial.println("[Portal] already online"); return true; }
  if (!r.location.length()) { Serial.printf("[Portal] no redirect (code %d)\n", r.code); return false; }

  String url = r.location;
  jarHost = hostOf(url);             // cookies belong to the portal host

  // 1. Follow HTTP and JavaScript redirects until we reach the page with the login form.
  Resp page;
  String loginPage = "";
  for (int i = 0; i < 8; i++) {
    page = request(url, "GET", "", true);
    if (page.body.indexOf("_csrf") >= 0 || page.body.indexOf("submit-credential") >= 0) {
      loginPage = url;               // this is the form: stop here, ignore scripts inside it
      break;
    }
    String next;
    if (page.code >= 300 && page.code < 400 && page.location.length())
      next = absUrl(page.location, url);
    else {
      String js = jsRedirect(page.body);
      if (js.length()) next = absUrl(js, url);
    }
    if (!next.length()) break;
    Serial.println("[Portal] page -> " + next.substring(0, 80));
    url = next;
  }
  if (!loginPage.length()) {
    Serial.println("[Portal] login form not found on: " + url.substring(0, 100));
    Serial.println(page.body.substring(0, 1500));
    return false;
  }

  // 2. CSRF token: form field first, XSRF-TOKEN cookie as fallback
  String csrf = extractCsrf(page.body);
  String csrfSrc = "form";
  if (!csrf.length()) { csrf = jarGet("XSRF-TOKEN"); csrfSrc = "cookie"; }
  Serial.printf("[Portal] login page %d (%u bytes), csrf %s%s, cookies %d\n",
                page.code, (unsigned)page.body.length(),
                csrf.length() ? "found from " : "MISSING", csrf.length() ? csrfSrc.c_str() : "",
                jCount);
  if (!csrf.length()) {
    Serial.println(page.body.substring(0, 1500));
    return false;
  }

  // 3. Submit URL: override, else the form's own action, else same folder as the login page
  String submit = PORTAL_SUBMIT_OVERRIDE;
  if (!submit.length()) {
    String act = extractSubmitUrl(page.body);
    if (act.length()) submit = absUrl(act, loginPage);
  }
  if (!submit.length()) {
    String base = loginPage;
    int q = base.indexOf('?');
    if (q > 0) base = base.substring(0, q);
    int s = base.lastIndexOf('/');
    if (s > 8) submit = base.substring(0, s) + "/submit-credential";
  }
  if (!submit.length()) { Serial.println("[Portal] cannot derive submit URL"); return false; }
  Serial.println("[Portal] submit URL: " + submit);

  // 4. POST credentials, then follow every hop (HTTP, JavaScript, meta refresh)
  //    until the controller's hotspotlogin step has been reached.
  String body = "username=" + urlEnc(PORTAL_USER) + "&password=" + urlEnc(PORTAL_PASS) +
                "&captcha=&_csrf=" + urlEnc(csrf) + "&gReCaptchaResponse=";
  r = request(submit, "POST", body, false, loginPage);
  Serial.printf("[Portal] submit -> %d\n", r.code);

  url = submit;
  for (int i = 0; i < 10; i++) {
    String next;
    if (r.code >= 300 && r.code < 400 && r.location.length()) {
      next = absUrl(r.location, url);                      // HTTP redirect
    } else if (i > 0 && r.body.length()) {
      if (r.body.indexOf("_csrf") >= 0 || r.body.indexOf("submit-credential") >= 0) {
        Serial.println("[Portal] login form shown again: credentials rejected?");
        Serial.println(r.body.substring(0, 800));
        break;
      }
      String js = jsRedirect(r.body);                      // JavaScript redirect
      if (!js.length()) js = metaRefreshUrl(r.body);       // <meta http-equiv="refresh">
      if (js.length()) next = absUrl(js, url);
      else {
        Serial.println("[Portal] no further redirect; page content:");
        Serial.println(r.body.substring(0, 1500));
        break;
      }
    } else break;
    Serial.println("[Portal] -> " + next.substring(0, 110));
    url = next;
    r = request(url, "GET", "", true, loginPage);          // keep the body this time
  }
  delay(1500);
  bool ok = hasInternet();
  Serial.println(ok ? "[Portal] LOGIN OK" : "[Portal] still blocked");
  return ok;
}

// Verifies internet access, logging in to the portal if needed.
static void ensureInternet(bool force) {
  if (WiFi.status() != WL_CONNECTED) { netOk = false; return; }
#if USE_PORTAL_LOGIN
  if (!force && netOk && millis() - lastNetCheck < PORTAL_RECHECK_MS) return;
  lastNetCheck = millis();
  netOk = hasInternet();
  if (!netOk && (lastLoginTry == 0 || millis() - lastLoginTry > LOGIN_RETRY_MS)) {
    lastLoginTry = millis();
    Serial.println("[Portal] no internet, attempting login");
    netOk = campusLogin();
  }
#else
  netOk = true;
#endif
}

// ---------- Wi-Fi supervision ----------
static void wifiMaintain() {
  static uint32_t lastTry = 0;
  if (WiFi.status() == WL_CONNECTED) {
    wifiDownSince = 0;
    return;
  }
  netOk = false;                       // after a drop the portal session must be re-checked
  if (wifiDownSince == 0) wifiDownSince = millis();
  if (millis() - wifiDownSince > WIFI_DOWN_REBOOT_MS) {
    Serial.println("[WiFi] down too long, rebooting");
    ESP.restart();
  }
  if (millis() - lastTry < 15000) return;
  lastTry = millis();
  Serial.println("[WiFi] lost, reconnecting...");
  WiFi.disconnect();
  WiFi.reconnect();
}

// ---------- Status LED ----------
// Fast blink (150 ms) = Wi-Fi not connected
// Slow blink (1 s)    = Wi-Fi OK but no internet, BMS silent, or last POST failed
// Solid on            = everything OK
static void updateLed() {
  static uint32_t t = 0;
  static bool st = false;
  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - t > 150) { t = millis(); st = !st; digitalWrite(PIN_LED, st); }
  } else if (!netOk || !bmsOk || !lastPostOk) {
    if (millis() - t > 1000) { t = millis(); st = !st; digitalWrite(PIN_LED, st); }
  } else {
    digitalWrite(PIN_LED, HIGH);
  }
}

// ---------- HTTPS POST to Digital Twin ----------
static bool sendTelemetry(float packVoltage, float currentA, float t1, float t2,
                          float mosT, uint8_t soc, float balCur, float remCap,
                          const float *cellV, uint8_t numCells) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[WiFi] not connected, skipping POST");
    return false;
  }

  // Never POST (and never send the API key) while a portal may be intercepting
  ensureInternet(false);
  if (!netOk) {
    Serial.println("[Net] no verified internet, skipping POST");
    return false;
  }

  time_t now = time(nullptr);
  unsigned long ts = (now > 1700000000) ? (unsigned long)now : 0;  // 0 = clock not synced

  char json[1024];
  int n = snprintf(json, sizeof(json),
                   "{\"pack_id\":\"%s\",\"bms_protocol\":\"RS485_JK_MODBUS\","
                   "\"timestamp\":%lu,"
                   "\"pack_voltage_v\":%.3f,\"pack_current_a\":%.3f,\"soc_percent\":%u,"
                   "\"balancing_current_a\":%.3f,\"remaining_capacity_ah\":%.3f,"
                   "\"mos_temperature_c\":%.1f,\"temperatures_c\":[%.1f,%.1f],"
                   "\"cell_count\":%u,\"cell_voltages_v\":[",
                   PACK_ID, ts, packVoltage, currentA, soc, balCur, remCap,
                   mosT, t1, t2, numCells);
  for (uint8_t i = 0; i < numCells && n < (int)sizeof(json) - 16; i++)
    n += snprintf(json + n, sizeof(json) - n, i ? ",%.3f" : "%.3f", cellV[i]);
  snprintf(json + n, sizeof(json) - n, "]}");

  WiFiClientSecure client;
  client.setInsecure();   // OK for testing; pin Vercel's root CA for production
  HTTPClient http;
  http.setConnectTimeout(5000);
  http.setTimeout(8000);
  http.begin(client, SERVER_URL);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-Key", API_KEY);

  int code = http.POST(json);
  http.end();

  if (code >= 200 && code < 300) {
    postFails = 0;
    Serial.printf("[HTTP] telemetry OK (%d)\n", code);
    return true;
  }
  postFails++;
  netOk = false;          // force an internet/portal re-check before the next POST
  Serial.printf("[HTTP] POST failed: %d (%u in a row)\n", code, postFails);
  if (postFails >= MAX_POST_FAILS) {
    Serial.println("[HTTP] too many failures, rebooting");
    ESP.restart();
  }
  return false;
}

// ---------- Decode BMS frame ----------
static bool decode(const uint8_t *f, size_t n) {
  if (n < 300) {
    Serial.printf("Frame too short (%u bytes) - decoding skipped\n", (unsigned)n);
    return false;
  }

  const Layout *lay = nullptr;
  float best = 1e9;
  const Layout *cands[2] = {&L24, &L32};
  for (int k = 0; k < 2; k++) {
    const Layout *L = cands[k];
    uint8_t cnt; float vmin, vmax;
    float s = sumCells(f, L->maxCells, cnt, vmin, vmax);
    float pv = u32(f + L->offTotalV) / 1000.0f;
    float err = fabsf(s - pv);
    if (cnt >= 3 && err < best) { best = err; lay = L; }
  }
  if (!lay || best > 2.0f) {
    Serial.println("Could not match pack voltage to cell sum - skipping frame.");
    return false;
  }

  uint8_t cnt = 0;
  float vmin = 99.0f, vmax = 0.0f;
  float s = sumCells(f, lay->maxCells, cnt, vmin, vmax);
  float pv   = u32(f + lay->offTotalV) / 1000.0f;
  float cur  = s32(f + lay->offCurrent) / 1000.0f;
  float t1   = s16(f + lay->offT1) / 10.0f;
  float t2   = s16(f + lay->offT2) / 10.0f;
  float mosT = s16(f + lay->offMosT) / 10.0f;
  uint8_t soc  = f[lay->offSoc];
  float balCur = s16(f + lay->offBalCurrent) / 1000.0f;
  float remCap = u32(f + lay->offRemCap) / 1000.0f;

  Serial.printf("---- decoded (%s, frame type 0x%02X) ----\n", lay->name, f[4]);
  Serial.printf("Pack: %.3f V (cell sum %.3f V)  Current: %.3f A  Power: %.1f W  SOC: %u%%\n",
                pv, s, cur, pv * cur, soc);
  Serial.printf("Balancing: %.3f A  Remaining: %.3f Ah\n", balCur, remCap);

  float voltages[32];
  uint8_t validCells = 0;
  for (uint8_t i = 0; i < lay->maxCells; i++) {
    uint16_t mv = u16(f + 6 + 2 * i);
    if (mv >= 1500 && mv <= 5000) {
      voltages[validCells++] = mv / 1000.0f;
      Serial.printf("Series Bank %2u: %u mV\n", validCells, mv);
    }
  }
  Serial.printf("Series Banks: %u  min %.3fV  max %.3fV  delta %.0f mV\n",
                validCells, vmin, vmax, (vmax - vmin) * 1000);
  Serial.printf("Temps: MOS %.1f C  T1 %.1f C  T2 %.1f C\n", mosT, t1, t2);

  if (validCells != SERIES_COUNT)
    Serial.printf("WARNING: expected %d cells, BMS reports %u\n", SERIES_COUNT, validCells);

  lastPostOk = sendTelemetry(pv, cur, t1, t2, mosT, soc, balCur, remCap,
                             voltages, validCells);
  return true;
}

// ============================================================================
void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println("\n[ESP32] JK-BD6A24S6P RS485 -> Digital Twin bridge starting");

  pinMode(PIN_LED, OUTPUT);
#if USE_MAX485
  pinMode(PIN_DE_RE, OUTPUT);
  digitalWrite(PIN_DE_RE, LOW);
#endif
  Serial2.setRxBufferSize(1024);
  Serial2.begin(BMS_BAUD, SERIAL_8N1, PIN_RX, PIN_TX);

  digitalWrite(PIN_LED, HIGH);

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.setMinSecurity(WIFI_AUTH_OPEN);   // REQUIRED to join open networks
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
  WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);

  bool connected = false;

#if USE_CAMPUS_WIFI
  // ---- 1. Campus Wi-Fi (open SSID) ----
  Serial.printf("[WiFi] Trying campus network '%s'\n", CAMPUS_SSID);
  WiFi.begin(CAMPUS_SSID);
  delay(300);
  Serial.println("[WiFi] MAC: " + WiFi.macAddress());   // give THIS MAC to campus IT
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < CAMPUS_JOIN_MS) delay(500);
  connected = (WiFi.status() == WL_CONNECTED);
  if (connected) Serial.println("[WiFi] Campus connected, IP: " + WiFi.localIP().toString());
  else Serial.printf("[WiFi] Campus join failed (status %d), falling back to setup portal\n",
                     WiFi.status());
#endif

  // ---- 2. Fallback: WiFiManager setup portal (stays open until configured) ----
  if (!connected) {
    WiFiManager wm;
    wm.setRestorePersistent(false);
    wm.resetSettings();
    wm.setConnectTimeout(20);
    wm.setConfigPortalTimeout(0);
    if (!wm.autoConnect(SETUP_AP_NAME, SETUP_AP_PASS)) {
      Serial.println("[WiFi] setup failed, restarting");
      ESP.restart();
    }
    Serial.println("[WiFi] Connected, IP: " + WiFi.localIP().toString());
  }

  // ---- 3. Internet / captive portal ----
  ensureInternet(true);
  Serial.println(netOk ? "[Net] internet OK" : "[Net] no internet yet, will keep retrying");

  configTime(0, 0, "pool.ntp.org", "time.google.com");   // UTC timestamps
}

void loop() {
  wifiMaintain();
  updateLed();

  // Keep the portal session alive; retry NTP until the clock is set
  static uint32_t lastNtp = 0;
  ensureInternet(false);
  if (netOk && time(nullptr) < 1700000000 && millis() - lastNtp > 30000) {
    lastNtp = millis();
    configTime(0, 0, "pool.ntp.org", "time.google.com");
  }

  static uint32_t last = 0;
  if (millis() - last < POLL_MS) {
    delay(5);
    return;
  }
  last = millis();

  sendRequest();
  collectAnswer();

  if (!rxn) {
    Serial.println("[no bytes received from JK BMS]");
    bmsOk = false;
    return;
  }

  Serial.printf("[RS485] received %u bytes\n", (unsigned)rxn);
#if DUMP_RAW
  dumpHex(rxn < 64 ? rxn : 64);       // first 64 bytes are enough to see the header
#endif

  // locate frame header 55 AA EB 90
  for (size_t i = 0; i + 4 <= rxn; i++) {
    if (rx[i] == 0x55 && rx[i + 1] == 0xAA && rx[i + 2] == 0xEB && rx[i + 3] == 0x90) {
      bmsOk = decode(rx + i, rxn - i);
      return;
    }
  }
  Serial.println("No 55 AA EB 90 header found. First bytes received:");
  dumpHex(32);
  bmsOk = false;
}