import asyncio
import csv
import math
import os
import random
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

import serial
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ==========================================
# CONFIGURACIÓN
# ==========================================
SERIAL_PORT = os.getenv("SERIAL_PORT", "/dev/ttyUSB0")
BAUD_RATE = int(os.getenv("BAUD_RATE", "115200"))
SIMULATE_SERIAL = os.getenv("SIMULATE_SERIAL", "false").lower() in ("true", "1", "yes")
HISTORY_MAX_LEN = 200
LOGS_MAX_LEN = 50

os.makedirs("logs", exist_ok=True)
session_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

# CSV 1: Formato oficial de competencia de 12 campos (idéntico a estacion_terrena.ino)
CSV_OFICIAL_FILE = os.getenv("CSV_OFICIAL_FILE", f"logs/simurg_oficial_{session_stamp}.csv")
CSV_OFICIAL_HEADERS = [
    "id",
    "tiempo_s",
    "paquete",
    "alt_baro_m",
    "presion_pa",
    "temp_c",
    "lat1",
    "lon1",
    "alt_gps1_m",
    "lat2",
    "lon2",
    "alt_gps2_m",
]

# CSV 2: Respaldo completo con timestamp UTC y todos los campos
CSV_BACKUP_FILE = os.getenv("CSV_BACKUP_FILE", f"logs/vuelo_{session_stamp}.csv")

# ==========================================
# ESTADO EN MEMORIA (RAM) + SINCRONIZACIÓN
# ==========================================
state_lock = threading.Lock()
latest_telemetry: Optional[Dict[str, Any]] = None
telemetry_history: deque = deque(maxlen=HISTORY_MAX_LEN)
serial_logs: deque = deque(maxlen=LOGS_MAX_LEN)

# Metadatos extra que llegan en las líneas "# RSSI=..." de estacion_terrena.ino
radio_diagnostic: Dict[str, Any] = {
    "rssi": None,
    "snr": None,
    "estado_nombre": "TIERRA",
    "estado_code": 0,
    "liberado": False,
    "c2_edad_s": -1,
    "rx_count": 0,
    "lost_count": 0,
    "loss_pct": 0.0,
    "last_event": "Esperando conexión serial...",
}

# Referencia global al puerto Serial abierto para poder enviar comandos (RELEASE, LOCK, ZERO, PING)
active_serial: Optional[serial.Serial] = None
serial_write_lock = threading.Lock()

stop_event = threading.Event()
main_event_loop: Optional[asyncio.AbstractEventLoop] = None

# Regex para parsear la línea de diagnóstico de estacion_terrena.ino:
# "# RSSI=-65 SNR=9.5 | TIERRA liberado=0 c2_edad=-1s | rx=12 perdidos=0 (0.0%)"
RE_DIAG = re.compile(
    r"#\s*RSSI=(-?\d+)\s+SNR=([-\d.]+)\s*\|\s*(\S+)\s+liberado=(\d+)\s+c2_edad=(-?\d+)s\s*\|\s*rx=(\d+)\s+perdidos=(\d+)\s+\(([\d.]+)%\)"
)


# ==========================================
# GESTOR DE WEBSOCKETS
# ==========================================
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: Dict[str, Any]):
        disconnected = []
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                disconnected.append(connection)
        for conn in disconnected:
            self.disconnect(conn)


ws_manager = ConnectionManager()


# ==========================================
# PARSEO DUAL (12/16 CAMPOS SIMURG + 9 CAMPOS)
# ==========================================
def init_csv_files():
    if not os.path.exists(CSV_OFICIAL_FILE):
        with open(CSV_OFICIAL_FILE, mode="w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CSV_OFICIAL_HEADERS)


def parse_diagnostic_comment(line: str):
    """
    Lee las líneas informativas que empiezan con '#' enviadas por estacion_terrena.ino
    (RSSI, SNR, estado de vuelo, liberación, confirmaciones de comandos, etc.)
    """
    global latest_telemetry
    clean = line.strip()
    ts = datetime.now().strftime("%H:%M:%S")

    with state_lock:
        serial_logs.append({"time": ts, "text": clean})

    m = RE_DIAG.search(clean)
    if m:
        estado_map = {"TIERRA": 0, "ASCENSO": 1, "DESCENSO": 2, "ATERRIZADO": 3}
        est_str = m.group(3)
        c2_edad = int(m.group(5))
        with state_lock:
            radio_diagnostic["rssi"] = int(m.group(1))
            radio_diagnostic["snr"] = float(m.group(2))
            radio_diagnostic["estado_nombre"] = est_str
            radio_diagnostic["estado_code"] = estado_map.get(est_str, -1)
            radio_diagnostic["liberado"] = int(m.group(4)) == 1
            radio_diagnostic["c2_edad_s"] = c2_edad
            radio_diagnostic["rx_count"] = int(m.group(6))
            radio_diagnostic["lost_count"] = int(m.group(7))
            radio_diagnostic["loss_pct"] = float(m.group(8))

            # Actualizar también el último paquete en RAM con estos metadatos de radio
            if latest_telemetry is not None:
                latest_telemetry["radio"] = dict(radio_diagnostic)
                # Si c2_edad está entre 0 y 10s, el enlace con la carga secundaria está activo
                if c2_edad >= 0:
                    latest_telemetry["secundaria"]["enlace_activo"] = c2_edad <= 10
                payload_to_push = dict(latest_telemetry)
            else:
                payload_to_push = None

        if payload_to_push and main_event_loop and main_event_loop.is_running():
            asyncio.run_coroutine_threadsafe(ws_manager.broadcast(payload_to_push), main_event_loop)
        return

    # Otros mensajes importantes (# CONFIRMADO, # TX, # PERDIDOS, # C2 directo)
    if any(k in clean for k in ("CONFIRMADO", "SIN CONFIRMACION", "TX CMD|", "PERDIDOS", "C2 directo", "ERROR")):
        with state_lock:
            radio_diagnostic["last_event"] = clean.lstrip("# ").strip()
            if latest_telemetry is not None:
                latest_telemetry["radio"] = dict(radio_diagnostic)
                payload_to_push = dict(latest_telemetry)
            else:
                payload_to_push = None
        if payload_to_push and main_event_loop and main_event_loop.is_running():
            asyncio.run_coroutine_threadsafe(ws_manager.broadcast(payload_to_push), main_event_loop)


def parse_csv_line(line: str) -> Optional[tuple[Dict[str, Any], Optional[List[str]]]]:
    """
    Soporta ambos formatos al 100%:
    A) Formato real SIMURG de estacion_terrena.ino / carga_primaria.ino (12 o 16 campos):
       ID,tiempo_s,paquete,alt_baro_m,presion_pa,temp_c,lat1,lon1,alt_gps1_m,lat2,lon2,alt_gps2_m[,estado,liberado,ack,c2_edad]
    B) Formato corto de 9 campos de la especificación:
       pkt,alt,temp,lat_prim,lon_prim,az,lat_sec,lon_sec,enlace_sec
    """
    parts = [p.strip() for p in line.strip().split(",")]

    # --- CASO A: Formato real del repo SIMURG-CanSaT (12 o 16 campos) ---
    if len(parts) in (12, 16):
        try:
            equipo_id = parts[0]
            tiempo_s = float(parts[1])
            pkt = int(parts[2])
            alt_baro = float(parts[3])
            presion_pa = int(float(parts[4]))
            temp_c = float(parts[5])
            lat1 = float(parts[6])
            lon1 = float(parts[7])
            alt_gps1 = float(parts[8])
            lat2 = float(parts[9])
            lon2 = float(parts[10])
            alt_gps2 = float(parts[11])

            floats = [tiempo_s, alt_baro, temp_c, lat1, lon1, alt_gps1, lat2, lon2, alt_gps2]
            if any(math.isnan(v) or math.isinf(v) for v in floats):
                return None

            estado_nombres = ["TIERRA", "ASCENSO", "DESCENSO", "ATERRIZADO"]
            with state_lock:
                diag = dict(radio_diagnostic)

            if len(parts) == 16:
                est_code = int(parts[12])
                lib_int = int(parts[13])
                ack_id = int(parts[14])
                c2_edad = int(parts[15])
                diag["estado_code"] = est_code
                diag["estado_nombre"] = estado_nombres[est_code] if 0 <= est_code <= 3 else "?"
                diag["liberado"] = lib_int == 1
                diag["c2_edad_s"] = c2_edad
                with state_lock:
                    radio_diagnostic.update(diag)

            # Determinar si el enlace con la secundaria está activo
            c2_edad_val = diag.get("c2_edad_s", -1)
            if c2_edad_val >= 0:
                enlace_activo = c2_edad_val <= 10
            else:
                enlace_activo = (lat2 != 0.0 or lon2 != 0.0 or alt_gps2 != 0.0)

            payload = {
                "id": equipo_id,
                "tiempo_s": tiempo_s,
                "pkt": pkt,
                "primaria": {
                    "alt": alt_baro,
                    "presion_pa": presion_pa,
                    "temp": temp_c,
                    "lat": lat1,
                    "lon": lon1,
                    "alt_gps": alt_gps1,
                    "az": 9.81,  # Compatibilidad con contrato de 9 campos
                },
                "secundaria": {
                    "lat": lat2,
                    "lon": lon2,
                    "alt_gps": alt_gps2,
                    "enlace_activo": bool(enlace_activo),
                },
                "radio": diag,
            }
            oficial_12 = parts[:12]
            return payload, oficial_12
        except ValueError:
            return None

    # --- CASO B: Formato de 9 campos del enunciado ---
    if len(parts) == 9:
        try:
            pkt = int(parts[0])
            alt = float(parts[1])
            temp = float(parts[2])
            lat_prim = float(parts[3])
            lon_prim = float(parts[4])
            az = float(parts[5])
            lat_sec = float(parts[6])
            lon_sec = float(parts[7])
            enlace_sec_int = int(parts[8])

            floats = [alt, temp, lat_prim, lon_prim, az, lat_sec, lon_sec]
            if any(math.isnan(v) or math.isinf(v) for v in floats):
                return None
            if enlace_sec_int not in (0, 1):
                return None

            with state_lock:
                diag = dict(radio_diagnostic)

            payload = {
                "id": "Sim1",
                "tiempo_s": round(pkt * 1.0, 1),
                "pkt": pkt,
                "primaria": {
                    "alt": alt,
                    "presion_pa": 101325,
                    "temp": temp,
                    "lat": lat_prim,
                    "lon": lon_prim,
                    "alt_gps": alt,
                    "az": az,
                },
                "secundaria": {
                    "lat": lat_sec,
                    "lon": lon_sec,
                    "alt_gps": 0.0,
                    "enlace_activo": bool(enlace_sec_int == 1),
                },
                "radio": diag,
            }
            oficial_12 = [
                "Sim1",
                f"{pkt:05d}.0",
                f"{pkt:05d}",
                f"{alt:+07.1f}",
                "101325",
                f"{temp:+05.1f}",
                f"{lat_prim:+010.6f}",
                f"{lon_prim:+011.6f}",
                f"{alt:+07.1f}",
                f"{lat_sec:+010.6f}",
                f"{lon_sec:+011.6f}",
                "+0000.0",
            ]
            return payload, oficial_12
        except ValueError:
            return None

    return None


def process_serial_line(line: str):
    """Clasifica si es comentario '#' de diagnóstico o trama CSV de telemetría."""
    global latest_telemetry

    if line.startswith("#"):
        parse_diagnostic_comment(line)
        return

    parsed = parse_csv_line(line)
    if parsed is None:
        print(f"[WARN] Trama corrupta descartada: {line!r}")
        return

    payload, oficial_12 = parsed

    # 1. Actualizar diccionario en RAM protegido con Lock
    with state_lock:
        latest_telemetry = payload
        telemetry_history.append(payload)

    # 2. Guardar respaldo en el CSV oficial de 12 columnas y en el CSV de vuelo
    try:
        if oficial_12:
            with open(CSV_OFICIAL_FILE, mode="a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(oficial_12)
                f.flush()
        with open(CSV_BACKUP_FILE, mode="a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([datetime.utcnow().isoformat(), line])
            f.flush()
    except Exception as e:
        print(f"[ERROR] No se pudo guardar en CSV: {e}")

    # 3. Empujar por WebSockets en tiempo real
    if main_event_loop and main_event_loop.is_running():
        asyncio.run_coroutine_threadsafe(ws_manager.broadcast(payload), main_event_loop)


# ==========================================
# HILO LECTOR DE SERIAL / SIMULADOR SIMURG
# ==========================================
def serial_worker():
    global active_serial
    init_csv_files()

    if SIMULATE_SERIAL:
        print("[INFO] Modo SIMULACIÓN SIMURG activado (emulando estacion_terrena.ino a 1 Hz)...")
        pkt = 1
        alt = 0.0
        ascending = True
        liberado = 0
        while not stop_event.is_set():
            if ascending:
                alt += random.uniform(18.0, 28.0)
                estado = 1 if alt > 15 else 0
                if alt >= 320.0:
                    ascending = False
            else:
                alt = max(0.0, alt - random.uniform(12.0, 20.0))
                estado = 2 if alt > 10 else 3
                if alt <= 200.0:
                    liberado = 1
                if alt == 0.0:
                    ascending = True
                    liberado = 0

            pres = int(101325 * ((1.0 - alt / 44330.0) ** 5.255))
            temp = 24.5 - (alt * 0.0065) + random.uniform(-0.2, 0.2)
            lat1 = 25.193200 + random.uniform(-0.0003, 0.0003)
            lon1 = -99.824100 + random.uniform(-0.0003, 0.0003)
            lat2 = 25.193500 + random.uniform(-0.0004, 0.0004)
            lon2 = -99.824500 + random.uniform(-0.0004, 0.0004)
            alt2 = max(0.0, alt - 15.0) if liberado else alt
            rssi = random.randint(-85, -55)
            snr = round(random.uniform(6.0, 10.5), 1)
            c2_edad = random.randint(0, 2) if random.random() > 0.1 else 15
            est_str = ["TIERRA", "ASCENSO", "DESCENSO", "ATERRIZADO"][estado]

            # Emular exactamente las 2 líneas que imprime estacion_terrena.ino
            csv_line = (
                f"Sim1,{pkt:05d}.0,{pkt:05d},{alt:+07.1f},{pres:06d},{temp:+05.1f},"
                f"{lat1:+010.6f},{lon1:+011.6f},{alt:+07.1f},"
                f"{lat2:+010.6f},{lon2:+011.6f},{alt2:+07.1f}"
            )
            diag_line = (
                f"# RSSI={rssi} SNR={snr} | {est_str} liberado={liberado} "
                f"c2_edad={c2_edad}s | rx={pkt} perdidos=0 (0.0%)"
            )
            process_serial_line(csv_line)
            process_serial_line(diag_line)
            pkt += 1
            time.sleep(1.0)
        return

    # Modo Serial Real con reconexión automática
    while not stop_event.is_set():
        try:
            print(f"[INFO] Conectando a Estación Terrena en {SERIAL_PORT} @ {BAUD_RATE} baudios...")
            with serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=1.0) as ser:
                active_serial = ser
                print(f"[INFO] Puerto {SERIAL_PORT} conectado exitosamente.")
                process_serial_line(f"# Conectado a puerto serial {SERIAL_PORT}")
                while not stop_event.is_set():
                    raw_bytes = ser.readline()
                    if not raw_bytes:
                        continue
                    line = raw_bytes.decode("utf-8", errors="ignore").strip()
                    if line:
                        process_serial_line(line)
        except serial.SerialException as e:
            active_serial = None
            print(f"[ERROR] Serial ({SERIAL_PORT}): {e}. Reintentando en 3s...")
            time.sleep(3.0)
        except Exception as e:
            active_serial = None
            print(f"[ERROR] Error inesperado en hilo serial: {e}. Reintentando en 3s...")
            time.sleep(3.0)


# ==========================================
# CICLO DE VIDA Y ENDPOINTS FASTAPI
# ==========================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_event_loop
    main_event_loop = asyncio.get_running_loop()
    stop_event.clear()

    reader_thread = threading.Thread(target=serial_worker, daemon=True, name="SerialReaderThread")
    reader_thread.start()
    yield
    stop_event.set()
    reader_thread.join(timeout=2.0)


app = FastAPI(
    title="SIMURG CanSat — Ground Station Backend",
    description="Estación Terrena compatible con feature/lora-telemetria (12/16 campos + comandos LoRa) y contrato JSON de 9 campos",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class CommandRequest(BaseModel):
    command: str


@app.get("/")
def root():
    """Sirve el Dashboard visual de SIMURG CanSat."""
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/telemetria")
def get_latest_telemetry():
    """Devuelve el último paquete válido almacenado en RAM."""
    with state_lock:
        if latest_telemetry is None:
            return {"status": "esperando_datos", "data": None, "radio": radio_diagnostic}
        return latest_telemetry


@app.get("/api/telemetria/historial")
def get_telemetry_history():
    """Devuelve los últimos ~200 paquetes en RAM para recargar gráficas."""
    with state_lock:
        return list(telemetry_history)


@app.get("/api/logs")
def get_serial_logs():
    """Devuelve las últimas líneas '#' de diagnóstico recibidas de la Heltec."""
    with state_lock:
        return list(serial_logs)


@app.post("/api/comando")
def send_command(req: CommandRequest):
    """
    Envía una orden por Serial a la Heltec de la Estación Terrena (estacion_terrena.ino).
    Órdenes soportadas por estacion_terrena.ino: RELEASE, LOCK, ZERO, PING
    """
    cmd = req.command.strip().upper()
    valid_commands = {"RELEASE", "LOCK", "ZERO", "PING"}
    if cmd not in valid_commands and not cmd.startswith("CMD|"):
        raise HTTPException(status_code=400, detail=f"Comando inválido. Usa: {valid_commands}")

    if SIMULATE_SERIAL:
        process_serial_line(f"# [SIM] TX CMD|Sim1|9999|{cmd} -> CONFIRMADO {cmd}")
        return {"ok": True, "modo": "simulacion", "comando": cmd}

    with serial_write_lock:
        if active_serial is None or not active_serial.is_open:
            raise HTTPException(
                status_code=503,
                detail=f"Puerto serial {SERIAL_PORT} no está conectado.",
            )
        try:
            active_serial.write(f"{cmd}\n".encode("utf-8"))
            active_serial.flush()
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error enviando al serial: {e}")

    process_serial_line(f"# Orden enviada a Heltec: {cmd}")
    return {"ok": True, "modo": "serial", "comando": cmd}


@app.websocket("/ws/telemetria")
async def websocket_telemetry(websocket: WebSocket):
    """Canal WebSocket en tiempo real."""
    await ws_manager.connect(websocket)
    try:
        with state_lock:
            current = latest_telemetry
        if current is not None:
            await websocket.send_json(current)

        while True:
            msg = await websocket.receive_text()
            # También permitir enviar comandos por WebSocket si el front lo desea
            if msg.strip().upper() in ("RELEASE", "LOCK", "ZERO", "PING"):
                try:
                    send_command(CommandRequest(command=msg))
                except Exception:
                    pass
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
    except Exception:
        ws_manager.disconnect(websocket)
