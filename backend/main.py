"""CanSat ground station backend (FastAPI).

A background thread reads the ground-station Heltec over Serial, keeps the latest packet and the last
200 packets in RAM (behind a Lock), appends every valid packet to a CSV file, and the API serves them:

  GET  /api/telemetria   latest packet (team JSON contract)
  GET  /api/historial    last packets, ?n=50
  GET  /api/estado       serial status, counters, RSSI, CSV path
  GET  /api/eventos      mission log (lift-off, apogee, releases, landing, orders), also in the CSV
  GET  /api/puertos      serial ports seen by the laptop
  POST /api/comando      {"orden": "RELEASE" | "LOCK" | "RELEASE2" | "LOCK2" | "ZERO" | "PING"}  -> written to the Heltec
  WS   /ws               pushes every new packet in real time
  GET  /                 small test page

Run:
  python main.py --puerto COM5          real ground station
  python main.py --puerto auto          first CP210x / CH340 port found
  python main.py --simular              fake data, 14-field format of the current estacion_terrena.ino
  python main.py --simular 9            fake data, 9-field contract format (also 12 = older .ino)
"""
import argparse
import asyncio
import math
import os
import random
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from telemetria import EstadoTelemetria

AQUI = Path(__file__).resolve().parent
ORDENES = {"RELEASE", "LOCK", "RELEASE2", "LOCK2", "ZERO", "PING"}   # *2 = servo M2

# Settings: environment variables (for "uvicorn main:app") or command line flags (python main.py ...)
CONFIG = {
    "puerto": os.getenv("CANSAT_PUERTO", "auto"),
    "baudios": int(os.getenv("CANSAT_BAUDIOS", "115200")),
    "simular": os.getenv("CANSAT_SIMULAR", ""),          # "", "9" or "12"
    "csv": os.getenv("CANSAT_CSV", ""),
    "historial": int(os.getenv("CANSAT_HISTORIAL", "200")),
}


# ---------------------------------------------------------------- serial
def buscar_puerto():
    """First USB-serial port that looks like a Heltec V2 (CP210x) or a CH340 board."""
    from serial.tools import list_ports
    for p in list_ports.comports():
        texto = f"{p.description} {p.manufacturer or ''}".upper()
        if p.vid in (0x10C4, 0x1A86) or "CP210" in texto or "CH340" in texto:
            return p.device
    return None


class LectorSerial(threading.Thread):
    """Reads lines forever; reconnects every 2 s if the cable is unplugged or the port is busy."""

    def __init__(self, estado, puerto, baudios):
        super().__init__(daemon=True, name="lector-serial")
        self.estado, self.puerto, self.baudios = estado, puerto, baudios
        self.estado.fuente = f"serial {puerto} @ {baudios}"
        self._parar = threading.Event()
        self._ser = None
        self._ser_lock = threading.Lock()

    def run(self):
        import serial
        while not self._parar.is_set():
            puerto = buscar_puerto() if self.puerto.lower() == "auto" else self.puerto
            if not puerto:
                self.estado.marcar_conexion(False, "no se encontro ningun puerto CP210x/CH340")
                self._parar.wait(2)
                continue
            try:
                with serial.Serial(puerto, self.baudios, timeout=1) as ser:
                    with self._ser_lock:
                        self._ser = ser
                    self.estado.fuente = f"serial {puerto} @ {self.baudios}"
                    self.estado.marcar_conexion(True, "")
                    while not self._parar.is_set():
                        crudo = ser.readline()
                        if crudo:
                            self.estado.procesar_linea(crudo.decode("utf-8", errors="replace"))
            except (serial.SerialException, OSError) as e:
                self.estado.marcar_conexion(False, f"{puerto}: {e}")
            finally:
                with self._ser_lock:
                    self._ser = None
                self.estado.marcar_conexion(False)
            self._parar.wait(2)

    def escribir(self, texto):
        with self._ser_lock:
            if self._ser is None:
                raise RuntimeError("el puerto serial no esta conectado")
            self._ser.write((texto + "\n").encode())

    def detener(self):
        self._parar.set()


class Simulador(threading.Thread):
    """Fake ground station: one packet per second, a corrupt line now and then, secondary link drops."""

    def __init__(self, estado, formato="9"):
        super().__init__(daemon=True, name="simulador")
        self.estado, self.formato = estado, formato
        self.estado.fuente = f"simulador ({formato} campos)"
        self._parar = threading.Event()

    DESPEGUE_S, VUELO_S, APOGEO_M = 10.0, 60.0, 100.0     # simulated flight: 10 s on the ground, 60 s up and down

    def _altitud(self, t):
        if t < self.DESPEGUE_S or t > self.DESPEGUE_S + self.VUELO_S:
            return 0.0
        return self.APOGEO_M * math.sin((t - self.DESPEGUE_S) / self.VUELO_S * math.pi)

    def run(self):
        self.estado.marcar_conexion(True, "")
        lat0, lon0 = 25.1932, -99.8241
        pkt, t0 = 0, time.time()
        lat2, lon2 = lat0, lon0
        fase, alt_max, liberado, m2 = "TIERRA", 0.0, 0, 0     # same rules as carga_primaria.ino
        while not self._parar.wait(1.0):
            pkt += 1
            t = time.time() - t0
            alt = self._altitud(t) + random.uniform(-0.5, 0.5)
            alt_max = max(alt_max, alt)
            if fase == "TIERRA" and alt > 15:
                fase = "ASCENSO"
            elif fase == "ASCENSO" and alt_max > 30 and alt < alt_max - 10:
                fase = "DESCENSO"
            elif fase == "DESCENSO" and t > self.DESPEGUE_S + self.VUELO_S + 3:
                fase = "ATERRIZADO"
            if fase == "DESCENSO" and alt <= 50:
                liberado = m2 = 1
            temp = 24.5 - alt * 0.0065 + random.uniform(-0.1, 0.1)
            lat, lon = lat0 + t * 2e-6, lon0 - t * 3e-6
            az = 9.81 + random.uniform(-0.3, 0.3)
            enlace = (pkt // 15) % 3 != 2              # 10 s with link lost every 45 s
            if enlace:
                lat2, lon2 = lat + 3e-4, lon - 4e-4
            if random.random() < 0.05:
                self.estado.procesar_linea(f"{pkt},{alt:.1f},BASURA")      # must be discarded
            if self.formato == "14":
                edad = random.randint(0, 2) if enlace else -1
                self.estado.procesar_linea(
                    f"Sim1,{t:08.1f},{pkt:05d},{alt:+08.1f},{101325 - alt * 12:06.0f},{temp:+05.1f},"
                    f"{lat:+010.6f},{lon:+011.6f},{alt:+07.1f},{lat2:+010.6f},{lon2:+011.6f},{alt:+07.1f},"
                    f"{az:+07.2f},{int(enlace)}")
                self.estado.procesar_linea(f"# RSSI=-{random.randint(60, 95)} SNR=9.8 | {fase} liberado={liberado} "
                                           f"m2={m2} az={az:+07.2f} enlace={int(enlace)} c2_edad={edad}s | rx={pkt} perdidos=0 (0.0%)")
            elif self.formato == "12":
                self.estado.procesar_linea(
                    f"Sim1,{t:.1f},{pkt},{alt:.1f},{101325 - alt * 12:.0f},{temp:.1f},"
                    f"{lat:.6f},{lon:.6f},{alt:.1f},{lat2:.6f},{lon2:.6f},{alt:.1f}")
                edad = random.randint(0, 2) if enlace else 12
                self.estado.procesar_linea(f"# RSSI=-{random.randint(60, 95)} SNR=9.5 | {fase} liberado={liberado} "
                                           f"c2_edad={edad}s | rx={pkt} perdidos=0 (0.0%)")
            else:
                self.estado.procesar_linea(f"{pkt},{alt:.1f},{temp:.1f},{lat:.6f},{lon:.6f},{az:.2f},"
                                           f"{lat2:.6f},{lon2:.6f},{int(enlace)}")

    def escribir(self, texto):
        self.estado.procesar_linea(f"# (simulador) orden recibida: {texto}")

    def detener(self):
        self._parar.set()


# ---------------------------------------------------------------- WebSocket fan-out
clientes = set()      # one asyncio.Queue per connected WebSocket


def _repartir(dato):
    """Runs in the event loop: hand the packet to every client queue (drop the oldest if a client is slow)."""
    for q in list(clientes):
        if q.full():
            q.get_nowait()
        q.put_nowait(dato)


# ---------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(app):
    loop = asyncio.get_running_loop()

    def al_recibir(dato):          # called from the reader thread
        try:
            loop.call_soon_threadsafe(_repartir, dato)
        except RuntimeError:       # loop already closed (shutting down)
            pass

    archivo = CONFIG["csv"] or AQUI / "datos" / f"vuelo_{datetime.now():%Y%m%d_%H%M%S}.csv"
    estado = EstadoTelemetria(archivo, CONFIG["historial"], al_recibir, mostrar_eventos=True)
    if CONFIG["simular"]:
        lector = Simulador(estado, CONFIG["simular"])
    else:
        lector = LectorSerial(estado, CONFIG["puerto"], CONFIG["baudios"])
    lector.start()
    app.state.estado, app.state.lector = estado, lector
    print(f"[CanSat] fuente: {estado.fuente} | CSV: {estado.archivo_csv}")
    yield
    lector.detener()
    lector.join(timeout=3)
    estado.cerrar()


app = FastAPI(title="CanSat - Estacion terrena", version="1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/api/telemetria")
def telemetria():
    dato = app.state.estado.ultimo()
    if dato is None:
        raise HTTPException(503, "Todavia no llega ningun paquete valido")
    return dato


@app.get("/api/historial")
def historial(n: int = Query(200, ge=1, le=10000)):
    return app.state.estado.historial(n)


@app.get("/api/estado")
def estado():
    return app.state.estado.resumen()


@app.get("/api/eventos")
def eventos():
    """Mission log: start/end of recording, lift-off, apogee, servo releases, landing, orders sent."""
    return app.state.estado.eventos()


@app.get("/api/puertos")
def puertos():
    from serial.tools import list_ports
    return [{"puerto": p.device, "descripcion": p.description,
             "vid": f"{p.vid:04X}" if p.vid else None} for p in list_ports.comports()]


class Comando(BaseModel):
    orden: str


@app.post("/api/comando")
def comando(c: Comando):
    orden = c.orden.strip().upper()
    if orden not in ORDENES:
        raise HTTPException(422, f"Orden no valida. Usa una de: {', '.join(sorted(ORDENES))}")
    try:
        app.state.lector.escribir(orden)
    except Exception as e:
        raise HTTPException(503, str(e))
    app.state.estado.registrar_evento(f"ORDEN_ENVIADA {orden}")
    return {"enviado": orden}


@app.websocket("/ws")
async def ws_telemetria(ws: WebSocket):
    await ws.accept()
    q = asyncio.Queue(maxsize=50)
    clientes.add(q)

    async def vigilar_cierre():
        try:
            while True:
                await ws.receive_text()       # the client does not need to send anything
        except WebSocketDisconnect:
            pass

    cierre = asyncio.create_task(vigilar_cierre())
    try:
        ultimo = app.state.estado.ultimo()
        if ultimo is not None:
            await ws.send_json(ultimo)
        while True:
            siguiente = asyncio.create_task(q.get())
            hecho, _ = await asyncio.wait({siguiente, cierre}, return_when=asyncio.FIRST_COMPLETED)
            if cierre in hecho:
                siguiente.cancel()
                break
            await ws.send_json(siguiente.result())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        clientes.discard(q)
        cierre.cancel()


@app.get("/", include_in_schema=False)
def inicio():
    return FileResponse(AQUI / "static" / "prueba.html")


if __name__ == "__main__":
    import uvicorn

    ap = argparse.ArgumentParser(description="Backend de la estacion terrena CanSat")
    ap.add_argument("--puerto", default=CONFIG["puerto"], help="COM5, /dev/ttyUSB0 o auto (por defecto)")
    ap.add_argument("--baudios", type=int, default=CONFIG["baudios"])
    ap.add_argument("--simular", nargs="?", const="14", choices=["9", "12", "14"], default=CONFIG["simular"] or None,
                    help="datos falsos sin la Heltec (14 = formato del .ino actual, 12 = .ino anterior, 9 = contrato)")
    ap.add_argument("--csv", default=CONFIG["csv"], help="archivo CSV (por defecto datos/vuelo_<fecha>.csv)")
    ap.add_argument("--host", default="0.0.0.0", help="0.0.0.0 = accesible desde otras computadoras de la red")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()
    CONFIG.update(puerto=a.puerto, baudios=a.baudios, simular=a.simular or "", csv=a.csv)
    uvicorn.run(app, host=a.host, port=a.port)
