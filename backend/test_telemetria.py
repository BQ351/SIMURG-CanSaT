"""Parser and state checks. Run:  python -m unittest test_telemetria   (no extra packages needed)"""
import csv
import tempfile
import unittest
from pathlib import Path

from telemetria import EstadoTelemetria, parsear_linea

CONTRATO = {"pkt": 12,
            "primaria": {"alt": 450.2, "temp": 24.5, "lat": 25.1932, "lon": -99.8241, "az": 9.81},
            "secundaria": {"lat": 25.1935, "lon": -99.8245, "enlace_activo": True}}


class Parser(unittest.TestCase):
    def test_ejemplo_del_contrato(self):
        dato, n = parsear_linea("12,450.2,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245,1\r\n")
        self.assertEqual(dato, CONTRATO)
        self.assertEqual(n, 9)

    def test_enlace_perdido(self):
        dato, _ = parsear_linea("13,451,24.4,25.1932,-99.8241,9.8,25.1935,-99.8245,0")
        self.assertFalse(dato["secundaria"]["enlace_activo"])

    def test_lineas_corruptas(self):
        for mala in ["12,450.2,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245",       # 8 fields
                     "12,450.2,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245,1,7",   # 10 fields
                     "12,450.2,24.5,25.19x2,-99.8241,9.81,25.1935,-99.8245,1",     # letter in a number
                     "12,450.2,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245,2",     # link is not 0/1
                     "12,450.2,24.5,95.0,-99.8241,9.81,25.1935,-99.8245,1",        # latitude out of range
                     "12.5,450.2,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245,1",   # pkt not an integer
                     "12,nan,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245,1",
                     "12,450.2,24.5,,-99.8241,9.81,25.1935,-99.8245,1",
                     "��,450.2,24.5,25.1932,-99.8241,9.81,25.1935,-99.8245,1",
                     "# RSSI=-80 SNR=9.0", "", "hola"]:
            self.assertIsNone(parsear_linea(mala), mala)

    def test_formato_14_campos_salida_real_de_la_estacion(self):
        dato, n = parsear_linea("Sim1,00040.7,00039,-0000.3,097393,+24.1,+00.000000,+000.000000,+0000.0,"
                                "+00.000000,+000.000000,+0000.0,+009.78,0")
        self.assertEqual(n, 14)
        self.assertEqual(dato, {"pkt": 39,
                                "primaria": {"alt": -0.3, "temp": 24.1, "lat": 0.0, "lon": 0.0, "az": 9.78},
                                "secundaria": {"lat": 0.0, "lon": 0.0, "enlace_activo": False}})
        dato, _ = parsear_linea("Sim1,1.0,7,450.2,96000,24.5,25.1932,-99.8241,452,25.1935,-99.8245,449,9.81,1")
        self.assertTrue(dato["secundaria"]["enlace_activo"])
        self.assertIsNone(parsear_linea("Sim1,1.0,7,450.2,96000,24.5,25.1932,-99.8241,452,25.1935,-99.8245,449,9.81,x"))

    def test_formato_12_campos(self):
        dato, n = parsear_linea("Sim1,35.0,12,450.2,96000,24.5,25.1932,-99.8241,452.0,25.1935,-99.8245,449.0", True)
        self.assertEqual(n, 12)
        self.assertEqual(dato["pkt"], 12)
        self.assertIsNone(dato["primaria"]["az"])
        self.assertTrue(dato["secundaria"]["enlace_activo"])
        # header line printed by the station at boot is not telemetry
        self.assertIsNone(parsear_linea("id,tiempo_s,paquete,alt_baro_m,presion_pa,temp_c,lat1,lon1,alt_gps1_m,lat2,lon2,alt_gps2_m"))


class Estado(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.csv = Path(self.dir.name) / "vuelo.csv"
        self.recibidos = []
        self.e = EstadoTelemetria(self.csv, historial=3, al_recibir=self.recibidos.append)

    def tearDown(self):
        self.e.cerrar()
        self.dir.cleanup()

    def test_ram_csv_y_contadores(self):
        for i in range(5):
            self.e.procesar_linea(f"{i},10,20,25.1,-99.8,9.8,25.2,-99.9,1")
        self.e.procesar_linea("basura,1,2")
        self.assertEqual(self.e.ultimo()["pkt"], 4)
        self.assertEqual([d["pkt"] for d in self.e.historial()], [2, 3, 4])     # deque keeps the last 3
        r = self.e.resumen()
        self.assertEqual((r["recibidos"], r["descartados"]), (5, 1))
        self.assertEqual(len(self.recibidos), 5)
        with self.csv.open(encoding="utf-8") as fh:
            filas = list(csv.reader(fh))
        self.assertEqual(filas[0], ["hora_local", "t_mision_s", "pkt", "alt", "temp", "lat_prim", "lon_prim", "az",
                                    "lat_sec", "lon_sec", "enlace_sec", "evento"])
        self.assertEqual(filas[1][-1], "INICIO_GRABACION")
        self.assertEqual(filas[2][2], "0")
        self.assertEqual(filas[3][-1], "PRIMER_PAQUETE")
        self.assertEqual(len(filas), 1 + 2 + 5)                       # header + 2 events + 5 packets
        # 9-field format has no mission time
        self.assertEqual(filas[-1][1:], ["", "4", "10.0", "20.0", "25.1", "-99.8", "9.8", "25.2", "-99.9", "1", ""])
        self.assertRegex(filas[-1][0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}$")

    def _eventos(self):
        return [e["evento"] for e in self.e.eventos()]

    def test_eventos_de_un_vuelo_completo(self):
        vuelo = [("TIERRA", 0.2, 0, 0), ("ASCENSO", 20, 0, 0), ("ASCENSO", 98.5, 0, 0), ("DESCENSO", 85, 0, 0),
                 ("DESCENSO", 49.8, 1, 1), ("DESCENSO", 5, 1, 1), ("ATERRIZADO", 0.4, 1, 1)]
        for i, (fase, alt, lib, m2) in enumerate(vuelo):
            t = 100.0 + i * 10
            self.e.procesar_linea(f"Sim1,{t:.1f},{i},{alt},99000,24,25.1,-99.8,100,25.2,-99.9,100,9.8,1")
            self.e.procesar_linea(f"# RSSI=-70 SNR=9.0 | {fase} liberado={lib} m2={m2} az=+009.80 enlace=1 c2_edad=0s | rx=1")
        self.assertEqual(self._eventos(), ["INICIO_GRABACION", "PRIMER_PAQUETE", "DESPEGUE", "APOGEO alt_max=98.5 m",
                                           "LIBERACION_M1", "ACTIVACION_M2", "ATERRIZAJE duracion_vuelo=50.0 s"])
        ev = {e["evento"]: e for e in self.e.eventos()}
        self.assertEqual((ev["LIBERACION_M1"]["pkt"], ev["LIBERACION_M1"]["alt"]), (4, 49.8))
        self.assertEqual(ev["DESPEGUE"]["t_mision_s"], 110.0)
        self.e.cerrar()
        with self.csv.open(encoding="utf-8") as fh:
            filas = list(csv.reader(fh))
        self.assertEqual(filas[2][1], "100.0")                          # mission time of the first packet
        self.assertTrue(filas[-1][-1].startswith("FIN_GRABACION paquetes=7 "))
        eventos_csv = [f[-1] for f in filas[1:] if f[-1]]
        self.assertEqual(len(eventos_csv), 8)

    def test_eventos_si_arranca_a_medio_vuelo_y_ordenes(self):
        self.e.procesar_linea("Sim1,50.0,1,60,99000,24,25.1,-99.8,100,25.2,-99.9,100,9.8,1")
        self.e.procesar_linea("# RSSI=-70 SNR=9.0 | DESCENSO liberado=1 m2=-1 az=+009.80 enlace=1 c2_edad=0s | rx=1")
        self.e.procesar_linea("# CONFIRMADO RELEASE (id 3)")
        self.e.procesar_linea("# Contador reiniciado (¿se reinició el CanSat?)")
        self.e.registrar_evento("ORDEN_ENVIADA RELEASE")
        self.assertEqual(self._eventos()[2:], ["ESTADO_INICIAL DESCENSO", "M1_YA_LIBERADO al iniciar",
                                               "CONFIRMADO RELEASE (id 3)", "CANSAT_REINICIADO",
                                               "ORDEN_ENVIADA RELEASE"])

    def test_csv_viejo_no_se_mezcla(self):
        viejo = Path(self.dir.name) / "viejo.csv"
        viejo.write_text("recibido,pkt,alt,temp,lat_prim,lon_prim,az,lat_sec,lon_sec,enlace_sec\n", encoding="utf-8")
        e = EstadoTelemetria(viejo)
        self.assertEqual(e.archivo_csv.name, "viejo_v2.csv")
        e.cerrar()

    def test_salida_pegada_de_la_estacion(self):
        salida = """# RSSI=-83 SNR=10.0 | TIERRA liberado=0 az=+010.60 enlace=0 c2_edad=-1s | rx=88 perdidos=3 (3.3%)
Sim1,00040.7,00039,-0000.3,097393,+24.1,+00.000000,+000.000000,+0000.0,+00.000000,+000.000000,+0000.0,+009.78,0
# RSSI=-76 SNR=9.8 | TIERRA liberado=0 az=+009.78 enlace=0 c2_edad=-1s | rx=89 perdidos=3 (3.3%)
Sim1,00041.7,00040,-0000.3,097393,+24.1,+00.000000,+000.000000,+0000.0,+00.000000,+000.000000,+0000.0,+007.94,0
# RSSI=-67 SNR=9.5 | TIERRA liberado=0 az=+007.94 enlace=0 c2_edad=-1s | rx=90 perdidos=3 (3.2%)
Sim1,00042.7,00041,-0000.5,097395,+24.1,+00.000000,+000.000000,+0000.0,+00.000000,+000.000000,+0000.0,+009.29,0
# RSSI=-62 SNR=10.0 | TIERRA liberado=0 az=+009.29 enlace=0 c2_edad=-1s | rx=91 perdidos=3 (3.2%)
Sim1,00043.7,00042,-0000.5,097396,+24.1,+00.000000,+000.000000,+0000.0,+00.000000,+000.000000,+0000.0,+009.89,0
# RSSI=-61 SNR=9.8 | TIERRA liberado=0 az=+009.89 enlace=0 c2_edad=-1s | rx=92 perdidos=3 (3.2%)
Sim1,00044.7,00043,-0000.6,097396,+24.1,+00.000000,+000.000000,+0000.0,+00.000000,+000.000000,+0000.0,+009.91,0
# RSSI=-62 SNR=9.8 | TIERRA liberado=0 az=+009.91 enlace=0 c2_edad=-1s | rx=93 perdidos=3 (3.1%)"""
        for linea in salida.splitlines():
            self.e.procesar_linea(linea + "\r\n")
        self.assertEqual([d["pkt"] for d in self.recibidos], [39, 40, 41, 42, 43])
        self.assertEqual([d["primaria"]["az"] for d in self.recibidos], [9.78, 7.94, 9.29, 9.89, 9.91])
        r = self.e.resumen()
        self.assertEqual((r["recibidos"], r["descartados"], r["formato_campos"], r["rssi"]), (5, 0, 14, -62))

    def test_12_campos_toma_el_enlace_de_su_linea_info(self):
        p = "Sim1,1.0,{},100,99000,24,25.1,-99.8,100,25.2,-99.9,100"
        self.assertIsNone(self.e.procesar_linea(p.format(1)))            # held until its info line
        self.assertIsNone(self.e.ultimo())
        d = self.e.procesar_linea("# RSSI=-71 SNR=9.5 | VUELO liberado=0 c2_edad=1s | rx=1 perdidos=0 (0.0%)")
        self.assertTrue(d["secundaria"]["enlace_activo"])
        self.e.procesar_linea(p.format(2))
        d = self.e.procesar_linea("# RSSI=-90 SNR=2.0 | VUELO liberado=0 c2_edad=12s | rx=2 perdidos=0 (0.0%)")
        self.assertFalse(d["secundaria"]["enlace_activo"])
        self.e.procesar_linea(p.format(3))
        d = self.e.procesar_linea("# RSSI=-90 SNR=2.0 | VUELO liberado=0 c2_edad=-1s | rx=3 perdidos=0 (0.0%)")
        self.assertFalse(d["secundaria"]["enlace_activo"])                # never heard
        self.assertEqual(self.e.resumen()["rssi"], -90)
        # a packet without info line is published when the next packet arrives
        self.e.procesar_linea(p.format(4))
        self.e.procesar_linea(p.format(5))
        self.assertEqual(self.e.ultimo()["pkt"], 4)
        self.assertEqual([d["pkt"] for d in self.recibidos], [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
