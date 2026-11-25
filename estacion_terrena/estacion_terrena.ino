// ============================================================
// CanSat - ESTACIÓN TERRENA (receptor, Heltec conectada a la compu)
// Placa: Heltec WiFi LoRa 32(V2)  |  Paquete esp32 de Espressif 3.3.x
//
// Librerías:
//   - LoRa (Sandeep Mistry)
//   - ESP8266 and ESP32 OLED driver for SSD1306 (ThingPulse)  [solo si USAR_OLED = 1]
// NO instalar "Heltec ESP32 Dev-Boards".
//
// Salida por USB (115200):
//   - Cada paquete válido se imprime como UNA línea CSV con los 12 campos de la tabla
//     oficial (lista para guardarse directo como .csv).
//   - Las líneas que empiezan con "#" son información: RSSI, estado de vuelo,
//     paquetes perdidos, confirmaciones de comandos y errores.
//
// Para mandar órdenes: escribe en el Monitor Serie (con "Nueva línea" activado)
//   RELEASE | LOCK | ZERO | PING
// La orden se reenvía justo después de cada paquete de telemetría (cuando el CanSat
// está escuchando) hasta que el CanSat la confirma en el campo 15.
// ============================================================

#include <Arduino.h>
#include <SPI.h>
#include <LoRa.h>
#include <string.h>

#define USAR_OLED 1   // pon 0 si no instalaste la librería de la pantalla

#if USAR_OLED
#include <Wire.h>
#include "SSD1306Wire.h"
SSD1306Wire display(0x3c, 4, 15);   // Heltec V2: SDA=4, SCL=15
#define PIN_OLED_RST 16
#define PIN_VEXT     21             // LOW = pantalla alimentada
#endif

// ---------- Identificación ----------
const char* ID_EQUIPO = "Sim1";     // <-- el mismo ID que en la carga primaria

// ---------- Pines LoRa ----------
#define LORA_SCK   5
#define LORA_MISO  19
#define LORA_MOSI  27
#define LORA_SS    18
#define LORA_RST   14
#define LORA_DIO0  26

// ---------- Parámetros de radio (iguales al transmisor) ----------
const long    LORA_FREQ  = 915E6;
const int     LORA_SF    = 9;
const long    LORA_BW    = 125E3;
const int     LORA_CR    = 5;
const int     LORA_POWER = 17;
const uint8_t LORA_SYNC  = 0x5A;
const int     LORA_PREAMBULO = 8;

// ---------- Formato del paquete ----------
const int N_OFICIALES = 12;   // campos de la tabla
const int N_TOTAL     = 16;   // 12 oficiales + 4 extras (estado, liberado, ack, edad carga 2)
const char* ENCABEZADO_CSV =
  "id,tiempo_s,paquete,alt_baro_m,presion_pa,temp_c,"
  "lat1,lon1,alt_gps1_m,lat2,lon2,alt_gps2_m";
const char* NOMBRE_ESTADO[] = {"TIERRA", "ASCENSO", "DESCENSO", "ATERRIZADO"};

// ---------- Comandos con reintento ----------
const int      MAX_INTENTOS          = 8;
const uint32_t PERIODO_REINTENTO_MS  = 2500;  // solo si no llega telemetría
const uint32_t RETRASO_TRAS_PAQUETE  = 50;    // espera a que el CanSat se ponga a escuchar

long     idPendiente = -1;
String   ordenPendiente;
int      intentos = 0;
uint32_t tUltimoEnvio = 0;
bool     envioProgramado = false;
uint32_t tEnvioProgramado = 0;

// ---------- Estadísticas ----------
String   lineaSerial;
uint32_t paquetesRecibidos = 0;
uint32_t paquetesPerdidos  = 0;
long     ultimoContador    = -1;

// ============================================================
// Utilidades
// ============================================================
int separar(char* s, char separador, char** campos, int maximo) {
  int n = 0;
  campos[n++] = s;
  for (char* p = s; *p && n < maximo; p++) {
    if (*p == separador) { *p = '\0'; campos[n++] = p + 1; }
  }
  return n;
}

// ============================================================
// Pantalla
// ============================================================
void iniciarOled() {
#if USAR_OLED
  pinMode(PIN_VEXT, OUTPUT);
  digitalWrite(PIN_VEXT, LOW);
  pinMode(PIN_OLED_RST, OUTPUT);
  digitalWrite(PIN_OLED_RST, LOW);
  delay(50);
  digitalWrite(PIN_OLED_RST, HIGH);
  delay(50);
  display.init();
  display.flipScreenVertically();
  display.setFont(ArialMT_Plain_10);
  display.clear();
  display.drawString(0, 0, "Estacion terrena");
  display.drawString(0, 12, "Esperando paquetes...");
  display.display();
#endif
}

void mostrarOled(char** c, int estado, int liberado, int rssi) {
#if USAR_OLED
  display.clear();
  display.drawString(0, 0,  "Pkt " + String(atol(c[2])) + "  RSSI " + String(rssi) +
                            "  P " + String((unsigned long)paquetesPerdidos));
  display.drawString(0, 12, "Alt " + String(atof(c[3]), 1) + "m  T " + String(atof(c[5]), 1) + "C");
  display.drawString(0, 24, "Pres " + String(atol(c[4])) + " Pa");
  String est = (estado >= 0 && estado <= 3) ? NOMBRE_ESTADO[estado] : "?";
  display.drawString(0, 36, est + (liberado == 1 ? "  LIBERADA" : ""));
  double lat = atof(c[6]), lon = atof(c[7]);
  if (lat != 0.0 || lon != 0.0) display.drawString(0, 48, String(lat, 5) + "," + String(lon, 5));
  else                          display.drawString(0, 48, "GPS sin fix");
  display.display();
#endif
}

// ============================================================
// LoRa
// ============================================================
void iniciarLoRa() {
  SPI.begin(LORA_SCK, LORA_MISO, LORA_MOSI, LORA_SS);
  LoRa.setPins(LORA_SS, LORA_RST, LORA_DIO0);
  if (!LoRa.begin(LORA_FREQ)) {
    Serial.println("# ERROR: no inicia LoRa (revisa la antena)");
    while (true) delay(1000);
  }
  LoRa.setSpreadingFactor(LORA_SF);
  LoRa.setSignalBandwidth(LORA_BW);
  LoRa.setCodingRate4(LORA_CR);
  LoRa.setPreambleLength(LORA_PREAMBULO);
  LoRa.setTxPower(LORA_POWER);
  LoRa.setSyncWord(LORA_SYNC);
  LoRa.enableCrc();
}

void enviarTexto(const String& texto) {
  LoRa.beginPacket();
  LoRa.print(texto);
  LoRa.endPacket();   // bloqueante (el paquete es corto, ~60 ms)
}

// ============================================================
// Comandos
// ============================================================
void enviarPendiente() {
  if (intentos >= MAX_INTENTOS) {
    Serial.println("# SIN CONFIRMACION de " + ordenPendiente + " (id " + String(idPendiente) + ")");
    idPendiente = -1;
    return;
  }
  String cmd = "CMD|" + String(ID_EQUIPO) + "|" + String(idPendiente) + "|" + ordenPendiente;
  enviarTexto(cmd);
  intentos++;
  tUltimoEnvio = millis();
  Serial.println("# TX " + cmd + " (intento " + String(intentos) + ")");
}

void nuevaOrden(const String& orden) {
  idPendiente = (long)(esp_random() % 90000UL) + 1000;
  ordenPendiente = orden;
  intentos = 0;
  enviarPendiente();   // primer intento inmediato; los demás van tras cada paquete
}

void leerSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\r') continue;
    if (c != '\n') {
      if (lineaSerial.length() < 80) lineaSerial += c;
      continue;
    }
    String l = lineaSerial;
    lineaSerial = "";
    l.trim();
    if (l.length() == 0) continue;
    String u = l;
    u.toUpperCase();
    if (u == "RELEASE" || u == "LOCK" || u == "ZERO" || u == "PING") {
      nuevaOrden(u);
    } else if (l.startsWith("CMD|")) {
      enviarTexto(l);                 // comando crudo, se envía una sola vez
      Serial.println("# TX " + l);
    } else {
      Serial.println("# Ordenes validas: RELEASE, LOCK, ZERO, PING");
    }
  }
}

void revisarReintentos() {
  if (idPendiente < 0) return;
  uint32_t ahora = millis();

  // Reintento sincronizado: poco después de recibir telemetría
  if (envioProgramado && (int32_t)(ahora - tEnvioProgramado) >= 0) {
    envioProgramado = false;
    enviarPendiente();
    return;
  }
  // Respaldo: si no llega telemetría, reintenta por tiempo
  if (ahora - tUltimoEnvio >= PERIODO_REINTENTO_MS) enviarPendiente();
}

// ============================================================
// Paquetes recibidos
// ============================================================
void procesarTelemetria(char* s, int rssi, float snr) {
  char copia[200];
  strncpy(copia, s, sizeof(copia) - 1);
  copia[sizeof(copia) - 1] = '\0';

  char* c[N_TOTAL];
  int n = separar(copia, ',', c, N_TOTAL);
  if (n < N_OFICIALES || strcmp(c[0], ID_EQUIPO) != 0) {
    Serial.printf("# Paquete desconocido (%d campos, RSSI=%d): %s\n", n, rssi, s);
    return;
  }
  paquetesRecibidos++;

  // Línea oficial: solo los 12 campos de la tabla
  for (int i = 0; i < N_OFICIALES; i++) {
    if (i) Serial.print(',');
    Serial.print(c[i]);
  }
  Serial.println();

  // Paquetes perdidos a partir del contador (campo 3)
  long cont = atol(c[2]);
  if (ultimoContador >= 0) {
    long dif = cont - ultimoContador;
    if (dif > 1) {
      paquetesPerdidos += (uint32_t)(dif - 1);
      Serial.printf("# PERDIDOS %ld paquete(s): del %ld al %ld\n", dif - 1, ultimoContador + 1, cont - 1);
    } else if (dif <= 0) {
      Serial.println("# Contador reiniciado (¿se reinició el CanSat?)");
    }
  }
  ultimoContador = cont;

  // Campos extra
  int  estado = -1, liberado = -1;
  long ack = -1, c2Edad = -1;
  if (n >= N_TOTAL) {
    estado   = atoi(c[12]);
    liberado = atoi(c[13]);
    ack      = atol(c[14]);
    c2Edad   = atol(c[15]);
  }

  float pct = 100.0f * paquetesPerdidos / (float)(paquetesRecibidos + paquetesPerdidos);
  Serial.printf("# RSSI=%d SNR=%.1f | %s liberado=%d c2_edad=%lds | rx=%lu perdidos=%lu (%.1f%%)\n",
                rssi, snr,
                (estado >= 0 && estado <= 3) ? NOMBRE_ESTADO[estado] : "?",
                liberado, c2Edad,
                (unsigned long)paquetesRecibidos, (unsigned long)paquetesPerdidos, pct);

  // Confirmación de comandos
  if (idPendiente >= 0) {
    if (ack == idPendiente) {
      Serial.println("# CONFIRMADO " + ordenPendiente + " (id " + String(idPendiente) + ")");
      idPendiente = -1;
      envioProgramado = false;
    } else {
      // El CanSat acaba de terminar de transmitir: es el mejor momento para reenviar
      envioProgramado = true;
      tEnvioProgramado = millis() + RETRASO_TRAS_PAQUETE;
    }
  }

  mostrarOled(c, estado, liberado, rssi);
}

void procesarPaquete(char* s, int rssi, float snr) {
  if (strncmp(s, "C2|", 3) == 0) {
    // La carga 2 también se escucha directo: sirve de respaldo si la primaria no la retransmite
    Serial.printf("# C2 directo (RSSI=%d): %s\n", rssi, s);
    return;
  }
  if (strncmp(s, "CMD|", 4) == 0) return;   // comando de otra estación
  procesarTelemetria(s, rssi, snr);
}

// ============================================================
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\n# === Estacion terrena CanSat ===");
  iniciarOled();
  iniciarLoRa();
  Serial.printf("# LoRa OK (915 MHz). ID del equipo: %s\n", ID_EQUIPO);
  Serial.println("# Escribe RELEASE, LOCK, ZERO o PING para mandar ordenes.");
  Serial.print("# ");
  Serial.println(ENCABEZADO_CSV);
}

void loop() {
  int tam = LoRa.parsePacket();
  if (tam > 0) {
    char buf[200];
    int i = 0;
    while (LoRa.available()) {
      char ch = (char)LoRa.read();
      if (i < (int)sizeof(buf) - 1) buf[i++] = ch;
    }
    buf[i] = '\0';
    procesarPaquete(buf, LoRa.packetRssi(), LoRa.packetSnr());
  }

  leerSerial();
  revisarReintentos();
}
