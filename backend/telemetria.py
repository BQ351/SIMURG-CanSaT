"""Telemetry parsing and in-memory state for the CanSat ground station.

No FastAPI dependency: the serial thread, the API and the tests all use this module.

Accepted serial lines
  9 fields (team contract):  pkt,alt,temp,lat_prim,lon_prim,az,lat_sec,lon_sec,enlace_sec
  14 fields (estacion_terrena.ino since az and enlace were added): the 12 official fields below + az + enlace
      id,tiempo_s,pkt,alt,presion,temp,lat1,lon1,alt1,lat2,lon2,alt2,az,enlace   (az in m/s2, enlace 0/1)
      Published as soon as it arrives.
  12 fields (older estacion_terrena.ino):
      id,tiempo_s,pkt,alt,presion,temp,lat1,lon1,alt1,lat2,lon2,alt2
      az is not transmitted (sent as null). enlace_activo comes from the info line the
      station prints right after each packet: "# RSSI=.. SNR=.. | .. c2_edad=Ns | ..".
      The packet is held until that line arrives (or the next packet does).
Lines starting with "#" are information from the ground station, never telemetry.

CSV: one row per packet, plus one row per mission event (column "evento" filled, packet columns empty
except time, pkt and altitude of the latest packet). Events come from the station info line
("| DESCENSO liberado=1 m2=0 ..."): DESPEGUE, APOGEO, LIBERACION_M1, ACTIVACION_M2, ATERRIZAJE...,
plus INICIO_GRABACION / PRIMER_PAQUETE / FIN_GRABACION and the orders sent from the API.
"""
import csv
import math
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

ENCABEZADO_CSV = ["hora_local", "t_mision_s", "pkt", "alt", "temp", "lat_prim", "lon_prim", "az",
                  "lat_sec", "lon_sec", "enlace_sec", "evento"]
EDAD_MAX_ENLACE_S = 5          # 12-field format: link counts as active if the secondary was heard this recently
_RE_EDAD = re.compile(r"c2_edad=(-?\d+)s")
_RE_RSSI = re.compile(r"RSSI=(-?\d+)\s+SNR=(-?[\d.]+)")
_RE_ESTADO = re.compile(r"\|\s*(TIERRA|ASCENSO|DESCENSO|ATERRIZADO)\s+liberado=(-?\d+)(?:\s+m2=(-?\d+))?")
_TRANSICIONES = {("TIERRA", "ASCENSO"): "DESPEGUE",
                 ("ASCENSO", "DESCENSO"): "APOGEO",
                 ("DESCENSO", "ATERRIZADO"): "ATERRIZAJE"}
# other station messages worth keeping in the mission log
_AVISOS = (("# CONFIRMADO ", "CONFIRMADO ", True),          # (prefix, event, keep the rest of the line)
           ("# SIN CONFIRMACION ", "SIN_CONFIRMACION ", True),
           ("# Contador reiniciado", "CANSAT_REINICIADO", False))


def _num(texto):
    v = float(texto)
    if math.isnan(v) or math.isinf(v):
        raise ValueError(texto)
    return v


def _coords_validas(lat, lon):
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _hora_local():
    """Laptop local time with milliseconds, e.g. 2026-11-25 08:00:26.128 (Excel reads it as a date)."""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _vacio(v):
    return "" if v is None else v


def a_json(pkt, alt, temp, lat, lon, az, lat2, lon2, enlace):
    """Build the contract dictionary for the front end."""
    return {
        "pkt": pkt,
        "primaria": {"alt": alt, "temp": temp, "lat": lat, "lon": lon, "az": az},
        "secundaria": {"lat": lat2, "lon": lon2, "enlace_activo": enlace},
    }


def parsear_linea(linea, enlace_12=False):
    """Return (contract dict, number of fields) for one serial line, or None if it is not valid telemetry.

    enlace_12: link state to use for the 12-field format.
    """
    linea = linea.strip()
    if not linea or linea.startswith("#"):
        return None
    c = [x.strip() for x in linea.split(",")]
    try:
        if len(c) == 9:
            pkt = int(c[0])
            alt, temp, lat, lon, az, lat2, lon2 = (_num(x) for x in c[1:8])
            if c[8] not in ("0", "1"):
                return None
            enlace = c[8] == "1"
        elif len(c) in (12, 14):
            pkt = int(c[2])
            alt, temp = _num(c[3]), _num(c[5])
            lat, lon, lat2, lon2 = _num(c[6]), _num(c[7]), _num(c[9]), _num(c[10])
            if len(c) == 14:
                az = _num(c[12])
                if c[13] not in ("0", "1"):
                    return None
                enlace = c[13] == "1"
            else:
                az = None
                enlace = enlace_12
        else:
            return None
    except ValueError:
        return None
    if pkt < 0 or not _coords_validas(lat, lon) or not _coords_validas(lat2, lon2):
        return None
    return a_json(pkt, alt, temp, lat, lon, az, lat2, lon2, enlace), len(c)


def tiempo_mision(linea):
    """CanSat mission time in seconds (field 2 of the 12/14-field formats), or None."""
    c = linea.strip().split(",")
    if len(c) not in (12, 14):
        return None
    try:
        return _num(c[1])
    except ValueError:
        return None


class EstadoTelemetria:
    """Latest packet, last N packets, counters and mission events, shared between the serial thread and the API.

    procesar_linea() is meant to be called from a single reader thread; every read method and
    registrar_evento() are thread safe.
    """

    def __init__(self, archivo_csv=None, historial=200, al_recibir=None, mostrar_eventos=False):
        self._lock = threading.Lock()
        self._ultimo = None
        self._historial = deque(maxlen=historial)
        self._al_recibir = al_recibir          # callback(dict), called outside the lock
        self._mostrar_eventos = mostrar_eventos
        self._pendiente = None                 # (dict, t_mision) of a 12-field packet waiting for its info line
        self._enlace_12 = False
        self.recibidos = 0
        self.descartados = 0
        self.ultimo_recibido = None
        self.formato = None                    # 9, 12 or 14, from the last valid line
        self.rssi = None
        self.snr = None
        self.serial_conectado = False
        self.fuente = "?"
        self.ultimo_error = None
        # mission log
        self._eventos = []
        self._ult = {}                         # t_mision, pkt, alt of the latest packet (for event rows)
        self._estado_vuelo = None
        self._liberado = None
        self._m2 = None
        self._alt_max = None
        self._despegue = None                  # (t_mision, monotonic) at DESPEGUE
        self._t0 = time.monotonic()
        self.inicio_grabacion = _hora_local()
        self._csv = None
        self.archivo_csv = None
        if archivo_csv:
            self.archivo_csv = Path(archivo_csv)
            self.archivo_csv.parent.mkdir(parents=True, exist_ok=True)
            if self.archivo_csv.exists() and self.archivo_csv.stat().st_size > 0:
                with self.archivo_csv.open(encoding="utf-8") as fh:
                    if fh.readline().strip() != ",".join(ENCABEZADO_CSV):   # file from an older version
                        self.archivo_csv = self.archivo_csv.with_name(self.archivo_csv.stem + "_v2.csv")
            nuevo = not self.archivo_csv.exists() or self.archivo_csv.stat().st_size == 0
            self._csv_fh = self.archivo_csv.open("a", newline="", encoding="utf-8")
            self._csv = csv.writer(self._csv_fh)
            if nuevo:
                self._csv.writerow(ENCABEZADO_CSV)
                self._csv_fh.flush()
        self.registrar_evento("INICIO_GRABACION")

    # ---------- input (reader thread) ----------
    def procesar_linea(self, linea):
        """Feed one raw serial line. Returns the dict that was published, if any."""
        texto = linea.strip()
        if not texto:
            return None
        if texto.startswith("#"):
            return self._linea_info(texto)
        r = parsear_linea(texto, self._enlace_12)
        if r is None:
            with self._lock:
                self.descartados += 1
            return None
        dato, n = r
        t = tiempo_mision(texto)
        publicado = self._soltar_pendiente()   # a 12-field packet with no info line: publish it as it is
        if n == 12:
            self._pendiente = (dato, t)
            return publicado
        self._publicar(dato, n, t)
        return dato

    def _linea_info(self, texto):
        m = _RE_RSSI.search(texto)
        if m:
            with self._lock:
                self.rssi, self.snr = int(m.group(1)), float(m.group(2))
        publicado = None
        m = _RE_EDAD.search(texto)
        if m:
            edad = int(m.group(1))
            self._enlace_12 = 0 <= edad <= EDAD_MAX_ENLACE_S
            if self._pendiente is not None:
                self._pendiente[0]["secundaria"]["enlace_activo"] = self._enlace_12
            publicado = self._soltar_pendiente()
        m = _RE_ESTADO.search(texto)           # after publishing: the event row refers to this packet
        if m:
            self._revisar_estado(m.group(1), int(m.group(2)), None if m.group(3) is None else int(m.group(3)))
        for prefijo, evento, resto in _AVISOS:
            if texto.startswith(prefijo):
                self.registrar_evento(evento + (texto[len(prefijo):].strip() if resto else ""))
        return publicado

    def _soltar_pendiente(self):
        pendiente, self._pendiente = self._pendiente, None
        if pendiente is None:
            return None
        self._publicar(pendiente[0], 12, pendiente[1])
        return pendiente[0]

    def _publicar(self, dato, n, t_mision=None):
        ahora = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        hora = _hora_local()
        p, s = dato["primaria"], dato["secundaria"]
        with self._lock:
            self._ultimo = dato
            self._historial.append(dato)
            self.recibidos += 1
            primero = self.recibidos == 1
            self.ultimo_recibido = ahora
            self.formato = n
            self._ult = {"t_mision": t_mision, "pkt": dato["pkt"], "alt": p["alt"]}
            if self._alt_max is None or p["alt"] > self._alt_max:
                self._alt_max = p["alt"]
            if self._csv:
                self._csv.writerow([hora, _vacio(t_mision), dato["pkt"], p["alt"], p["temp"], p["lat"], p["lon"],
                                    _vacio(p["az"]), s["lat"], s["lon"], int(s["enlace_activo"]), ""])
                self._csv_fh.flush()
        if primero:
            self.registrar_evento("PRIMER_PAQUETE")
        if self._al_recibir:
            self._al_recibir(dato)

    def _revisar_estado(self, estado, liberado, m2):
        """Compare the CanSat state of this info line with the previous one and log the changes."""
        previo, self._estado_vuelo = self._estado_vuelo, estado
        if previo is None:
            if estado != "TIERRA":
                self.registrar_evento(f"ESTADO_INICIAL {estado}")
        elif estado != previo:
            nombre = _TRANSICIONES.get((previo, estado))
            if nombre == "DESPEGUE":
                with self._lock:
                    self._alt_max = self._ult.get("alt")
                    self._despegue = (self._ult.get("t_mision"), time.monotonic())
                self.registrar_evento("DESPEGUE")
            elif nombre == "APOGEO":
                self.registrar_evento(f"APOGEO alt_max={self._alt_max:.1f} m" if self._alt_max is not None
                                      else "APOGEO")
            elif nombre == "ATERRIZAJE":
                self.registrar_evento("ATERRIZAJE" + self._duracion_vuelo())
            else:
                self.registrar_evento(f"CAMBIO_ESTADO {previo}->{estado}")

        previo, self._liberado = self._liberado, liberado
        if previo is None:
            if liberado == 1:
                self.registrar_evento("M1_YA_LIBERADO al iniciar")
        elif liberado != previo:
            self.registrar_evento("LIBERACION_M1" if liberado == 1 else "BLOQUEO_M1")

        if m2 is None or m2 < 0:               # older firmware without the M2 field
            return
        previo, self._m2 = self._m2, m2
        if previo is None:
            if m2 == 1:
                self.registrar_evento("M2_YA_ACTIVADO al iniciar")
        elif m2 != previo:
            self.registrar_evento("ACTIVACION_M2" if m2 == 1 else "REPOSO_M2")

    def _duracion_vuelo(self):
        if self._despegue is None:
            return ""
        t0, mono0 = self._despegue
        t1 = self._ult.get("t_mision")
        if t0 is not None and t1 is not None and t1 >= t0:     # CanSat clock: not affected by radio delays
            return f" duracion_vuelo={t1 - t0:.1f} s"
        return f" duracion_vuelo={time.monotonic() - mono0:.1f} s"

    def registrar_evento(self, texto):
        """Add one mission event (CSV row + list for the API). Safe from any thread."""
        hora = _hora_local()
        with self._lock:
            u = self._ult
            ev = {"hora_local": hora, "t_mision_s": u.get("t_mision"), "pkt": u.get("pkt"),
                  "alt": u.get("alt"), "evento": texto}
            self._eventos.append(ev)
            if self._csv:
                self._csv.writerow([hora, _vacio(ev["t_mision_s"]), _vacio(ev["pkt"]), _vacio(ev["alt"]),
                                    "", "", "", "", "", "", "", texto])
                self._csv_fh.flush()
        if self._mostrar_eventos:
            print(f"[CanSat] {hora}  EVENTO: {texto}", flush=True)
        return ev

    def marcar_conexion(self, conectado, error=None):
        with self._lock:
            self.serial_conectado = conectado
            if error is not None:
                self.ultimo_error = error

    # ---------- output (API) ----------
    def ultimo(self):
        with self._lock:
            return self._ultimo

    def historial(self, n=None):
        with self._lock:
            datos = list(self._historial)
        return datos if n is None else datos[-n:]

    def eventos(self):
        with self._lock:
            return list(self._eventos)

    def resumen(self):
        with self._lock:
            return {
                "fuente": self.fuente,
                "serial_conectado": self.serial_conectado,
                "ultimo_error": self.ultimo_error,
                "formato_campos": self.formato,
                "recibidos": self.recibidos,
                "descartados": self.descartados,
                "ultimo_recibido": self.ultimo_recibido,
                "rssi": self.rssi,
                "snr": self.snr,
                "en_historial": len(self._historial),
                "archivo_csv": str(self.archivo_csv) if self.archivo_csv else None,
                "inicio_grabacion": self.inicio_grabacion,
                "estado_vuelo": self._estado_vuelo,
                "alt_max": self._alt_max,
            }

    def cerrar(self):
        self._soltar_pendiente()
        if self._csv:
            self.registrar_evento(f"FIN_GRABACION paquetes={self.recibidos} "
                                  f"duracion={time.monotonic() - self._t0:.0f} s")
            with self._lock:
                self._csv_fh.close()
                self._csv = None
