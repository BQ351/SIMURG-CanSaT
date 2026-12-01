# Backend de la estación terrena (FastAPI)

Lee la Heltec de la estación terrena por USB, valida cada línea, guarda los datos en RAM y en un CSV,
y los entrega al frontend por REST y por WebSocket.

```
Heltec (USB, 115200) ──► hilo lector ──► EstadoTelemetria (RAM + Lock) ──► GET /api/telemetria
                                         │  deque de 200 paquetes           WS  /ws  (tiempo real)
                                         └► datos/vuelo_<fecha>.csv (append + flush por línea)
```

## Instalar (una sola vez)

Requiere Python 3.10 o más nuevo. Desde la carpeta del repositorio:

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

En Linux/macOS: `python3 -m venv .venv` y `.venv/bin/python -m pip install -r requirements.txt`.

La página de prueba (`static/prueba.html`) se sirve en `/`. Muestra la primaria, la secundaria, el estado
del backend, los botones de órdenes (incluye M2) y los eventos de la misión.

## Ejecutar

| Comando | Para qué |
|---|---|
| `.\.venv\Scripts\python.exe main.py --puerto COM5` | Estación real (cambia COM5 por el tuyo) |
| `.\.venv\Scripts\python.exe main.py` | Busca solo el puerto de la Heltec (chip CP210x) |
| `.\.venv\Scripts\python.exe main.py --simular` | Datos falsos en el formato de 14 campos (el del .ino actual) |
| `.\.venv\Scripts\python.exe main.py --simular 9` | Datos falsos en el formato de 9 campos del contrato |

Luego abrir `http://localhost:8000` (página de prueba) o `http://localhost:8000/docs` (documentación interactiva).
Con `--host 0.0.0.0` (por defecto), otra computadora de la misma red entra con `http://<IP-de-la-laptop>:8000`.

**Cierra el Monitor Serie de Arduino antes de arrancar el backend.** Solo un programa puede abrir el puerto COM.
Si el cable se desconecta, el backend reintenta cada 2 s sin caerse.

Otras opciones: `--baudios 115200`, `--csv ruta.csv`, `--port 8000`.

## El CSV de la misión

Cada arranque del backend crea `datos\vuelo_AAAAMMDD_HHMMSS.csv` (o el nombre que pongas con `--csv`).
Se escribe línea por línea, así que si se cae la laptop no se pierde lo que ya llegó.

Columnas:

```
hora_local,t_mision_s,pkt,alt,temp,lat_prim,lon_prim,az,lat_sec,lon_sec,enlace_sec,evento
```

- `hora_local`: hora de la laptop al recibir, por ejemplo `2026-11-25 08:00:26.128`.
- `t_mision_s`: segundos desde que se encendió el CanSat (campo 2 de la tabla oficial). Va vacío con el formato de 9 campos.
- `evento`: vacío en las filas de paquetes. En las filas de eventos dice qué pasó. Esas filas solo llevan hora, `t_mision_s`, `pkt` y `alt` del último paquete (el resto va vacío).
  Para graficar, filtra las filas con `evento` vacío.

Eventos que se registran:

| Evento | Cuándo |
|---|---|
| `INICIO_GRABACION` | Al arrancar el backend |
| `PRIMER_PAQUETE` | Llega el primer paquete válido |
| `DESPEGUE` | El CanSat pasa de TIERRA a ASCENSO |
| `APOGEO alt_max=98.5 m` | Pasa de ASCENSO a DESCENSO (altura máxima recibida) |
| `LIBERACION_M1` / `BLOQUEO_M1` | El servo M1 se acciona / regresa |
| `ACTIVACION_M2` / `REPOSO_M2` | El servo M2 se acciona / regresa |
| `ATERRIZAJE duracion_vuelo=85.0 s` | Pasa de DESCENSO a ATERRIZADO (duración con el reloj del CanSat) |
| `ORDEN_ENVIADA RELEASE` | Se mandó una orden desde la API o la página |
| `CONFIRMADO ...` / `SIN_CONFIRMACION ...` | La estación confirma (o no) una orden |
| `CANSAT_REINICIADO` | El contador de paquetes volvió a empezar |
| `ESTADO_INICIAL ...`, `M1_YA_LIBERADO al iniciar` | El backend arrancó con el vuelo ya empezado |
| `FIN_GRABACION paquetes=590 duracion=600 s` | Al cerrar el backend con Ctrl+C |

Los estados, `liberado` y `m2` salen de la línea `# RSSI=... | DESCENSO liberado=1 m2=0 ...` que imprime la estación.
Con el formato de 9 campos esa línea no existe, así que solo se registran inicio, primer paquete, órdenes y fin.

Si con `--csv` apuntas a un archivo de una versión anterior (otras columnas), se crea `<nombre>_v2.csv` en lugar de mezclarlos.

## API

| Método | Ruta | Respuesta |
|---|---|---|
| GET | `/api/telemetria` | Último paquete (contrato JSON). 503 si todavía no llega ninguno |
| GET | `/api/historial?n=50` | Últimos *n* paquetes (máx. 200 en RAM), del más viejo al más nuevo |
| GET | `/api/estado` | Puerto, conectado sí/no, recibidos, descartados, RSSI, SNR, archivo CSV |
| GET | `/api/eventos` | Eventos de la misión (despegue, apogeo, liberación, aterrizaje, órdenes), los mismos del CSV |
| GET | `/api/puertos` | Puertos serie que ve la laptop |
| POST | `/api/comando` | Cuerpo `{"orden": "RELEASE"}`. Órdenes: RELEASE, LOCK (servo M1), RELEASE2, LOCK2 (servo M2), ZERO, PING |
| WS | `/ws` | Al conectar manda el último paquete y luego uno por cada paquete nuevo |

Contrato JSON (igual en REST y WebSocket):

```json
{"pkt":12,
 "primaria":{"alt":450.2,"temp":24.5,"lat":25.1932,"lon":-99.8241,"az":9.81},
 "secundaria":{"lat":25.1935,"lon":-99.8245,"enlace_activo":true}}
```

Ejemplo de frontend con WebSocket:

```js
const ws = new WebSocket("ws://localhost:8000/ws");
ws.onmessage = e => { const d = JSON.parse(e.data); console.log(d.pkt, d.primaria.alt); };
```

## Formatos de línea aceptados

1. **14 campos (lo que imprime hoy `estacion_terrena.ino`):** los 12 oficiales + `az` + `enlace`
   - Ejemplo: `Sim1,00040.7,00039,-0000.3,097393,+24.1,+00.000000,+000.000000,+0000.0,+00.000000,+000.000000,+0000.0,+009.78,0`
   - `az` está en m/s². `enlace` debe ser 0 o 1.
   - Lat/Lon = 0 quiere decir "sin fix de GPS": el frontend no debe dibujarlo en el mapa.
2. **9 campos (contrato):** `pkt,alt,temp,lat_prim,lon_prim,az,lat_sec,lon_sec,enlace_sec`
   - `enlace_sec` debe ser 0 o 1.
3. **12 campos (`estacion_terrena.ino` anterior):**
   `id,tiempo_s,paquete,alt_baro_m,presion_pa,temp_c,lat1,lon1,alt_gps1_m,lat2,lon2,alt_gps2_m`
   - Ese formato no trae `az`, así que se manda `null`.
   - `enlace_activo` sale de la línea `# RSSI=... c2_edad=Ns` que la estación imprime justo después de cada paquete. Es verdadero si la secundaria se escuchó hace 5 s o menos.

Se descarta (y se cuenta en `descartados`) toda línea que cumpla alguna de estas condiciones:
- Otro número de campos.
- Números ilegibles, `nan` o campos vacíos.
- `pkt` no entero o negativo.
- Latitud fuera de ±90 o longitud fuera de ±180.

Las líneas que empiezan con `#` son informativas: no se cuentan como paquetes.

## Archivos

- `main.py`: app FastAPI, hilo lector serial y simulador.
- `telemetria.py`: validación de líneas, estado en RAM con Lock, deque y CSV. No depende de FastAPI.
- `test_telemetria.py`: pruebas. Se corren con `.\.venv\Scripts\python.exe test_telemetria.py`.
- `static/prueba.html`: página mínima para ver que todo llega.
- `datos/`: un CSV por cada arranque del backend.
