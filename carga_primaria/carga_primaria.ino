// ---------------- PROTOCOLO DE RADIO ----------------
// Telemetría (1 por segundo), texto separado por comas. Campos 1-12 = tabla oficial:
//   ID,TTTTT.T,CCCCC,±AAAA.A,PPPPPP,±TT.T,±LL.LLLLLL,±LLL.LLLLLL,±AAAA.A,±LL.LLLLLL,±LLL.LLLLLL,±AAAA.A
// Campos extra al final (los usa la estación terrena, no son parte de la tabla):
//   13 estado (0 tierra, 1 ascenso, 2 descenso, 3 aterrizado)
//   14 liberado (0/1)
//   15 ack = id del último comando ejecutado (-1 si ninguno)
//   16 edad del último fix de la carga 2 en segundos (-1 si nunca llegó)
//
// Comandos (estación -> CanSat):   CMD|<ID>|<id_comando>|<ORDEN>   (RELEASE, LOCK, ZERO, PING)
// Posición de la carga 2 (carga 2 -> CanSat):   C2|<ID>|<fix 0/1>|<lat>|<lon>|<alt_m>
// ============================================================

#include <Arduino.h>
#include <SPI.h>
#include <Wire.h>
#include <LoRa.h>
#include <TinyGPSPlus.h>
#include <Adafruit_BMP280.h>
#include <math.h>
#include <string.h>

// ---------- Identificación ----------
const char* ID_EQUIPO = "Sim1";   // <-- cambia por el ID de 4 caracteres de tu equipo (igual en la estación)

// ---------- Pines ----------
#define PIN_SDA_IMU   23
#define PIN_SCL_IMU   17
#define PIN_GPS_RX    39   // TX del GPS -> entrada del ESP32 (solo entrada)
#define PIN_SERVO_M1  25   // también es el LED blanco: no usar LED_BUILTIN
#define PIN_SERVO_M2  13

#define LORA_SCK   5
#define LORA_MISO  19
#define LORA_MOSI  27
#define LORA_SS    18
#define LORA_RST   14
#define LORA_DIO0  26

// ---------- Parámetros de radio (deben ser iguales en el receptor) ----------
const long    LORA_FREQ   = 915E6;
const int     LORA_SF     = 9;
const long    LORA_BW     = 125E3;
const int     LORA_CR     = 5;      // 4/5
const int     LORA_POWER  = 17;     // dBm
const uint8_t LORA_SYNC   = 0x5A;
const int     LORA_PREAMBULO = 8;   // valor por defecto de la librería

// ---------- Liberación de la carga secundaria ----------
const float ALT_ARMADO_M       = 230.0;  // se arma al pasar de esta altura
const float ALT_LIBERACION_M   = 200.0;  // suelta al bajar a esta altura
const int   LECTURAS_LIBERAR   = 3;      // lecturas seguidas a 20 Hz
const int   SERVO_LOCK_DEG     = 0;      // sujeta
const int   SERVO_RELEASE_DEG  = 90;     // suelta

// ---------- Estados de vuelo (umbrales ajustables) ----------
const float ALT_ASCENSO_M      = 15.0;   // tierra -> ascenso
const float ALT_MIN_APOGEO_M   = 30.0;   // altura mínima para considerar apogeo
const float CAIDA_APOGEO_M     = 10.0;   // bajar tanto desde el máximo -> descenso
const float ALT_ATERRIZAJE_M   = 10.0;   // abajo de esto y quieto -> aterrizado
const float VEL_QUIETO_MS      = 1.0;
const uint32_t T_QUIETO_MS     = 3000;

// ---------- Tiempos ----------
const uint32_t PERIODO_MUESTREO_MS = 50;    // 20 Hz
const uint32_t PERIODO_TX_MS       = 1000;  // 1 paquete por segundo
const uint32_t GPS_VIGENCIA_MS     = 3000;  // un fix más viejo que esto se manda como 0

// ---------- IMU (MPU9250 / MPU6500 dentro del GY-91) ----------
// Nota: la IMU ya no va en el paquete (no está en la tabla), pero se sigue leyendo
// por si el equipo la usa después.
const uint8_t IMU_ADDR = 0x68;
const float ACC_LSB_POR_G   = 2048.0f;  // rango +-16 g
const float GYRO_LSB_POR_DPS = 32.8f;   // rango +-1000 °/s

// ---------- Objetos y variables ----------
Adafruit_BMP280 bmp(&Wire);
TinyGPSPlus gps;

bool okBmp = false, okImu = false, okLora = false;

float p0 = 101325.0f;             // presión al encender (Pa)
float alt = 0, altMax = 0, vel = 0;
float presion = 0, temp = 0;
float ac[3] = {0, 0, 0};
float gy[3] = {0, 0, 0};
bool primeraMuestra = true;
uint32_t tUltimaMuestra = 0;

int  estado = 0;                  // 0 tierra, 1 ascenso, 2 descenso, 3 aterrizado
bool armado = false, liberado = false;
float altLiberacion = 0;          // altitud (m) a la que se activó el servo de liberación
int  cuentaBajo = 0;
uint32_t quietoDesde = 0;

uint32_t numPaquete = 0;
long     ultimoAck = -1;

// Carga secundaria (última posición válida recibida por radio)
double   c2Lat = 0.0, c2Lon = 0.0, c2Alt = 0.0;
bool     c2Recibido = false;
uint32_t c2Tiempo = 0;

// Transmisión: en lugar de la interrupción onTxDone se calcula cuánto dura el paquete
bool     txBusy = false;
uint32_t txInicio = 0;
uint32_t txDuracion = 0;

// ============================================================
// Servos (LEDC 50 Hz, 16 bits; API del paquete esp32 3.x)
// ============================================================
void servoAngulo(int pin, int grados) {
  grados = constrain(grados, 0, 180);
  uint32_t us = 500 + (uint32_t)grados * 2000 / 180;           // 500..2500 us
  uint32_t duty = (uint32_t)(((uint64_t)us * 65535ULL) / 20000ULL);
  ledcWrite(pin, duty);
}

void liberar() {
  if (!liberado) altLiberacion = alt;   // se guarda solo la primera vez
  servoAngulo(PIN_SERVO_M1, SERVO_RELEASE_DEG);
  liberado = true;
  Serial.printf("# LIBERADA la carga secundaria a %.1f m\n", altLiberacion);
}

void bloquear() {
  servoAngulo(PIN_SERVO_M1, SERVO_LOCK_DEG);
  liberado = false;
  armado = false;     // no se vuelve a soltar solo hasta pasar otra vez de ALT_ARMADO_M
  cuentaBajo = 0;
  Serial.println("# BLOQUEADA (servo M1 en lock)");
}

// ============================================================
// IMU por I2C directo
// ============================================================
bool imuEscribir(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(IMU_ADDR);
  Wire.write(reg);
  Wire.write(val);
  return Wire.endTransmission() == 0;
}

int imuLeerReg(uint8_t reg) {
  Wire.beginTransmission(IMU_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return -1;
  if (Wire.requestFrom(IMU_ADDR, (uint8_t)1) != 1) return -1;
  return Wire.read();
}

bool iniciarImu() {
  int quien = imuLeerReg(0x75);   // WHO_AM_I
  Serial.printf("# IMU WHO_AM_I = 0x%02X\n", quien < 0 ? 0xFF : quien);
  if (quien != 0x68 && quien != 0x70 && quien != 0x71 && quien != 0x73) return false;
  imuEscribir(0x6B, 0x01);        // despertar, reloj PLL
  delay(100);
  imuEscribir(0x1A, 0x03);        // filtro pasa-bajas
  imuEscribir(0x1B, 0x10);        // giroscopio +-1000 °/s
  imuEscribir(0x1C, 0x18);        // acelerómetro +-16 g
  return true;
}

bool imuLeer() {
  Wire.beginTransmission(IMU_ADDR);
  Wire.write(0x3B);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(IMU_ADDR, (uint8_t)14) != 14) return false;
  int16_t raw[7];
  for (int i = 0; i < 7; i++) {
    uint8_t hi = Wire.read();
    uint8_t lo = Wire.read();
    raw[i] = (int16_t)((hi << 8) | lo);
  }
  for (int i = 0; i < 3; i++) {
    ac[i] = raw[i] / ACC_LSB_POR_G;
    gy[i] = raw[4 + i] / GYRO_LSB_POR_DPS;
  }
  return true;
}

// ============================================================
// BMP280
// ============================================================
bool iniciarBmp() {
  if (!bmp.begin(0x76)) {
    if (!bmp.begin(0x77)) return false;
  }
  bmp.setSampling(Adafruit_BMP280::MODE_NORMAL,
                  Adafruit_BMP280::SAMPLING_X2,    // temperatura
                  Adafruit_BMP280::SAMPLING_X4,    // presión
                  Adafruit_BMP280::FILTER_X4,
                  Adafruit_BMP280::STANDBY_MS_1);
  return true;
}

void calibrarPresionBase() {
  delay(200);
  double suma = 0;
  for (int i = 0; i < 20; i++) {
    suma += bmp.readPressure();
    delay(50);
  }
  p0 = (float)(suma / 20.0);
  Serial.printf("# Presion base = %.0f Pa\n", p0);
}

// ============================================================
// Muestreo, estados y liberación (20 Hz)
// ============================================================
void muestrear() {
  uint32_t ahora = millis();

  if (okBmp) {
    temp = bmp.readTemperature();
    presion = bmp.readPressure();
    float altNueva = 44330.0f * (1.0f - powf(presion / p0, 0.190295f));
    if (primeraMuestra) {
      alt = altNueva;
      vel = 0;
      primeraMuestra = false;
    } else {
      float dt = (ahora - tUltimaMuestra) / 1000.0f;
      if (dt > 0.001f) {
        float vRaw = (altNueva - alt) / dt;
        vel = 0.8f * vel + 0.2f * vRaw;
      }
      alt = altNueva;
    }
    tUltimaMuestra = ahora;
    if (alt > altMax) altMax = alt;
  }

  if (okImu) imuLeer();
}

void actualizarEstado() {
  if (!okBmp) return;
  switch (estado) {
    case 0:
      if (alt > ALT_ASCENSO_M) estado = 1;
      break;
    case 1:
      if (altMax > ALT_MIN_APOGEO_M && alt < altMax - CAIDA_APOGEO_M) estado = 2;
      break;
    case 2:
      if (alt < ALT_ATERRIZAJE_M && fabsf(vel) < VEL_QUIETO_MS) {
        if (quietoDesde == 0) quietoDesde = millis();
        if (millis() - quietoDesde > T_QUIETO_MS) estado = 3;
      } else {
        quietoDesde = 0;
      }
      break;
    default:
      break;
  }
}

void logicaLiberacion() {
  if (!okBmp || liberado) return;
  if (!armado && alt > ALT_ARMADO_M) {
    armado = true;
    Serial.println("# ARMADO (paso de 230 m)");
  }
  if (armado) {
    if (alt <= ALT_LIBERACION_M) cuentaBajo++;
    else cuentaBajo = 0;
    if (cuentaBajo >= LECTURAS_LIBERAR) liberar();
  }
}

// ============================================================
// LoRa
// ============================================================

// Tiempo en el aire de un paquete LoRa (fórmula de la hoja de datos del SX127x).
// Sirve para saber cuándo terminó de transmitir sin usar la interrupción onTxDone:
// el callback de la librería hace lecturas SPI dentro de la interrupción y en el
// ESP32 eso puede provocar reinicios ("Guru Meditation").
uint32_t tiempoEnAireMs(int bytes) {
  float tSim = (float)(1UL << LORA_SF) / (float)LORA_BW * 1000.0f;   // ms por símbolo
  int de = (tSim > 16.0f) ? 1 : 0;                                   // low data rate optimize
  int cr = LORA_CR - 4;
  float num = 8.0f * bytes - 4.0f * LORA_SF + 28.0f + 16.0f;         // CRC activo, cabecera explícita
  float den = 4.0f * (LORA_SF - 2 * de);
  float simbolos = 8.0f + fmaxf(ceilf(num / den) * (cr + 4), 0.0f);
  float t = (LORA_PREAMBULO + 4.25f + simbolos) * tSim;
  return (uint32_t)ceilf(t);
}

void iniciarLoRa() {
  SPI.begin(LORA_SCK, LORA_MISO, LORA_MOSI, LORA_SS);
  LoRa.setPins(LORA_SS, LORA_RST, LORA_DIO0);
  if (!LoRa.begin(LORA_FREQ)) {
    Serial.println("# ERROR: no inicia LoRa (revisa antena/placa). El servo sigue funcionando.");
    okLora = false;
    return;
  }
  LoRa.setSpreadingFactor(LORA_SF);
  LoRa.setSignalBandwidth(LORA_BW);
  LoRa.setCodingRate4(LORA_CR);
  LoRa.setPreambleLength(LORA_PREAMBULO);
  LoRa.setTxPower(LORA_POWER);
  LoRa.setSyncWord(LORA_SYNC);
  LoRa.enableCrc();
  okLora = true;
}

// Limita un valor de 1 decimal al ancho de su campo y evita imprimir "-0000.0"
double acotar1(double x, double limite) {
  if (isnan(x)) return 0.0;
  if (x > limite)  x = limite;
  if (x < -limite) x = -limite;
  if (fabs(x) < 0.05) x = 0.0;
  return x;
}

// Arma el paquete con el formato de la tabla. Regresa el número de caracteres.
int armarPaquete(char* buf, size_t tam) {
  uint32_t decimas = millis() / 100;                       // resolución 0.1 s
  unsigned long seg = (unsigned long)((decimas / 10) % 100000UL);
  unsigned long dec = (unsigned long)(decimas % 10);
  unsigned long cont = (unsigned long)(numPaquete % 100000UL);

  bool fix1 = gps.location.isValid() && gps.location.age() < GPS_VIGENCIA_MS;
  double lat1 = fix1 ? gps.location.lat() : 0.0;
  double lon1 = fix1 ? gps.location.lng() : 0.0;
  double alt1 = (fix1 && gps.altitude.isValid()) ? gps.altitude.meters() : 0.0;

  long pres = lroundf(presion);
  if (pres < 0) pres = 0;
  if (pres > 999999) pres = 999999;

  long c2Edad = c2Recibido ? (long)((millis() - c2Tiempo) / 1000) : -1;

  return snprintf(buf, tam,
    "%s,%05lu.%01lu,%05lu,%+07.1f,%06ld,%+05.1f,"      // 1-6
    "%+010.6f,%+011.6f,%+07.1f,"                      // 7-9   carga 1
    "%+010.6f,%+011.6f,%+07.1f,"                      // 10-12 carga 2
    "%d,%d,%ld,%ld",                                  // extras
    ID_EQUIPO, seg, dec, cont,
    acotar1(alt, 9999.9), pres, acotar1(temp, 99.9),
    lat1, lon1, acotar1(alt1, 9999.9),
    c2Lat, c2Lon, acotar1(c2Alt, 9999.9),
    estado, liberado ? 1 : 0, ultimoAck, c2Edad);
}

void enviarTelemetria() {
  if (!okLora) return;

  char buf[200];
  int n = armarPaquete(buf, sizeof(buf));
  if (n <= 0 || n >= (int)sizeof(buf)) {
    Serial.println("# ERROR: paquete demasiado largo, descartado");
    return;
  }

  if (!LoRa.beginPacket()) return;    // el radio sigue ocupado; se intenta en el siguiente ciclo
  LoRa.write((const uint8_t*)buf, n);
  LoRa.endPacket(true);               // asíncrono: sigue muestreando a 20 Hz mientras transmite
  txBusy = true;
  txInicio = millis();
  txDuracion = tiempoEnAireMs(n) + 10;   // 10 ms de margen
  numPaquete++;

  Serial.println(buf);
}

// Separa un texto por '|'. Regresa cuántos campos encontró.
int separar(char* s, char** campos, int maximo) {
  int n = 0;
  campos[n++] = s;
  for (char* p = s; *p && n < maximo; p++) {
    if (*p == '|') { *p = '\0'; campos[n++] = p + 1; }
  }
  return n;
}

// CMD|<ID>|<id_comando>|<ORDEN>
void procesarComando(char* s) {
  char* c[4];
  if (separar(s, c, 4) != 4) return;
  if (strcmp(c[1], ID_EQUIPO) != 0) return;   // orden de otro equipo

  long id = atol(c[2]);
  String orden(c[3]);
  orden.trim();
  orden.toUpperCase();

  if (id == ultimoAck) return;     // reintento de una orden que ya ejecuté

  if (orden == "RELEASE") {
    liberar();
  } else if (orden == "LOCK") {
    bloquear();
  } else if (orden == "ZERO") {
    if (estado == 0 && okBmp) {
      calibrarPresionBase();
      altMax = 0;
      alt = 0;
      vel = 0;
    } else {
      Serial.println("# ZERO ignorado: solo se permite en tierra");
    }
  } else if (orden == "PING") {
    // solo confirmar
  } else {
    Serial.println("# Orden desconocida: " + orden);
    return;
  }
  ultimoAck = id;                  // se envía en el campo 15 de los siguientes paquetes
  Serial.printf("# ACK id=%ld orden=%s\n", id, orden.c_str());
}

// C2|<ID>|<fix>|<lat>|<lon>|<alt>
void procesarCarga2(char* s) {
  char* c[6];
  if (separar(s, c, 6) != 6) return;
  if (strcmp(c[1], ID_EQUIPO) != 0) return;
  if (atoi(c[2]) != 1) return;     // la carga 2 está viva pero sin fix: se conserva la última posición
  c2Lat = atof(c[3]);
  c2Lon = atof(c[4]);
  c2Alt = atof(c[5]);
  c2Recibido = true;
  c2Tiempo = millis();
}

void revisarRadio() {
  int tam = LoRa.parsePacket();
  if (tam <= 0) return;
  char buf[96];
  int i = 0;
  while (LoRa.available()) {
    char ch = (char)LoRa.read();
    if (i < (int)sizeof(buf) - 1) buf[i++] = ch;
  }
  buf[i] = '\0';

  if (strncmp(buf, "CMD|", 4) == 0)      procesarComando(buf);
  else if (strncmp(buf, "C2|", 3) == 0)  procesarCarga2(buf);
}

// ============================================================
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\n# === CanSat carga primaria ===");

  // Servos primero: en bloqueo desde el encendido
  ledcAttach(PIN_SERVO_M1, 50, 16);
  ledcAttach(PIN_SERVO_M2, 50, 16);
  servoAngulo(PIN_SERVO_M1, SERVO_LOCK_DEG);
  servoAngulo(PIN_SERVO_M2, SERVO_LOCK_DEG);   // M2 se queda en bloqueo

  Wire.begin(PIN_SDA_IMU, PIN_SCL_IMU);
  Wire.setClock(400000);

  okBmp = iniciarBmp();
  Serial.println(okBmp ? "# BMP280 OK" : "# ERROR: BMP280 no responde (sin altitud ni liberacion automatica)");
  okImu = iniciarImu();
  Serial.println(okImu ? "# IMU OK" : "# ERROR: IMU no responde");
  if (okBmp) calibrarPresionBase();

  Serial2.begin(9600, SERIAL_8N1, PIN_GPS_RX, -1);

  iniciarLoRa();
  Serial.println(okLora ? "# LoRa OK (915 MHz)" : "# LoRa FALLO");
  Serial.printf("# ID del equipo: %s\n", ID_EQUIPO);
}

void loop() {
  while (Serial2.available()) gps.encode(Serial2.read());

  static uint32_t tMuestra = 0, tTx = 0, tRx = 0;
  uint32_t ahora = millis();

  if (ahora - tMuestra >= PERIODO_MUESTREO_MS) {
    tMuestra = ahora;
    muestrear();
    actualizarEstado();
    logicaLiberacion();
  }

  if (txBusy && ahora - txInicio >= txDuracion) txBusy = false;   // ya terminó de transmitir

  if (okLora && !txBusy && ahora - tTx >= PERIODO_TX_MS) {
    tTx = ahora;
    enviarTelemetria();
  }

  // Entre transmisiones el radio escucha comandos y la posición de la carga 2
  if (okLora && !txBusy && ahora - tRx >= 5) {
    tRx = ahora;
    revisarRadio();
  }
}
