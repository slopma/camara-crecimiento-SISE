import os
import sys
import json
import signal
import logging
import threading
import queue
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs
from .config import SUBSTORE_PATH, PUBSTORE_PATH, EXPERIMENTS_DB_PATH
from .store import SetpointStore
from .queue_manager import PersistentQueue
from .time_service import TimeService
from .serial_handler import SerialHandler
from .mqtt_handler import MqttHandler
from .experiment_tracker import ExperimentTracker

INFLUX_URL = os.getenv(
    "INFLUX_URL",
    "https://sise-influxdb.dis.eafit.edu.co/api/v2/write?org=sise&bucket=camara-crecimiento&precision=ms",
)
INFLUX_TOKEN = os.getenv(
    "INFLUX_TOKEN",
    "IOdTXZEN2RV82rQveUNIg7UwhSgm9u4oTmUN2kfyTQ6VPXDoLStkhulei7rlJytTQZTA-vznmyUny6QbKdspow==",
)
HTTP_CONTROL_PORT = int(os.getenv("HTTP_CONTROL_PORT", "8083"))


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def _escape_influx_tag(value: str) -> str:
    """Escapa caracteres especiales para tags en InfluxDB Line Protocol."""
    return str(value).replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def write_to_influx(data: dict, logger: logging.Logger):
    fields = []
    for k, v in data.items():
        if k in ("timestamp", "experiment_name", "experiment_id", "cmd"):
            continue
        # Filtrado de lecturas corruptas de hardware
        if k in ("hum1", "hum2") and (v < 0 or v > 100):
            continue
        if k in ("temp1", "temp2") and (v < -20 or v > 80):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            fields.append(f"{k}={float(v)}")
        elif isinstance(v, bool):
            fields.append(f"{k}={1 if v else 0}")

    if not fields:
        return

    # Asegurar campos esperados por Grafana
    if "running" not in data:
        fields.append("running=1.0")

    tags = ["module=m1"]
    if data.get("experiment_id") is not None:
        tags.append(f"experiment_id={_escape_influx_tag(str(data['experiment_id']))}")
    if data.get("experiment_name"):
        tags.append(f"experiment_name={_escape_influx_tag(str(data['experiment_name']))}")

    line = f"sensors,{','.join(tags)} {','.join(fields)}"
    try:
        req = urllib.request.Request(
            INFLUX_URL,
            data=line.encode("utf-8"),
            headers={
                "Authorization": f"Token {INFLUX_TOKEN}",
                "Content-Type": "text/plain; charset=utf-8",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.5):
            pass
    except Exception as e:
        logger.warning("Error enviando punto a InfluxDB: %s", e)


class ThreadedControlHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class ControlHttpServer:
    def __init__(
        self,
        port: int,
        store: SetpointStore,
        running_event: threading.Event,
        logger: logging.Logger,
        experiment_tracker: ExperimentTracker,
        time_service: TimeService,
    ):
        self.port = port
        self.store = store
        self.running_event = running_event
        self.logger = logger
        self.experiment_tracker = experiment_tracker
        self.time_service = time_service
        self.server = None

    def start(self, stop_event: threading.Event):
        store = self.store
        running_event = self.running_event
        logger = self.logger
        tracker = self.experiment_tracker
        time_service = self.time_service

        def start_experiment(exp_name: str) -> dict:
            now_ms = time_service.get_internet_time_ms()
            exp = tracker.start_experiment(exp_name, now_ms=now_ms)
            store.apply({"running": 1, "experiment_name": exp["name"], "experiment_id": exp["id"]})
            running_event.set()
            return exp

        def stop_experiment() -> dict:
            now_ms = time_service.get_internet_time_ms()
            exp = tracker.stop_current_experiment(now_ms=now_ms)
            store.apply({"running": 0})
            running_event.clear()
            return exp or {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "*")

            def _send_json(self, status_code: int, payload: dict):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self._send_cors()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_bytes(self, status_code: int, content_type: str, data: bytes, filename: str = "", as_attachment: bool = True):
                self.send_response(status_code)
                self._send_cors()
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                if filename:
                    disp = "attachment" if as_attachment else "inline"
                    self.send_header("Content-Disposition", f'{disp}; filename="{filename}"')
                self.end_headers()
                self.wfile.write(data)

            def do_OPTIONS(self):
                self.send_response(200)
                self._send_cors()
                self.end_headers()

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)

                try:
                    if path in ("/api/start", "/start"):
                        exp_name = qs.get("name", ["Cultivo-Prueba-1"])[0]
                        exp = start_experiment(exp_name)
                        logger.info("Experimento iniciado vía HTTP: %s", exp["name"])
                        self._send_json(200, {"ok": 1, "running": 1, "experiment_name": exp["name"], "experiment_id": exp["id"]})

                    elif path in ("/api/stop", "/stop"):
                        stop_experiment()
                        logger.info("Experimento detenido vía HTTP")
                        self._send_json(200, {"ok": 1, "running": 0})

                    elif path in ("/api/status", "/status"):
                        latest = tracker.get_latest_experiment(now_ms=time_service.get_internet_time_ms())
                        self._send_json(
                            200,
                            {
                                "ok": 1,
                                "running": 1 if running_event.is_set() else 0,
                                "store": store.snapshot(),
                                "latest_experiment": latest,
                            },
                        )

                    elif path in ("/api/experiments/latest", "/experiments/latest"):
                        latest = tracker.get_latest_experiment(now_ms=time_service.get_internet_time_ms())
                        if not latest:
                            self._send_json(404, {"ok": 0, "error": "No hay experimentos registrados todavía."})
                        else:
                            self._send_json(200, {"ok": 1, "experiment": latest})

                    elif path in ("/api/export/csv", "/export/csv"):
                        filename, csv_bytes = tracker.export_latest_csv(now_ms=time_service.get_internet_time_ms())
                        self._send_bytes(200, "text/csv; charset=utf-8", csv_bytes, filename=filename, as_attachment=True)

                    elif path in ("/api/export/xlsx", "/export/xlsx"):
                        filename, xlsx_bytes = tracker.export_latest_xlsx(now_ms=time_service.get_internet_time_ms())
                        self._send_bytes(
                            200,
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            xlsx_bytes,
                            filename=filename,
                            as_attachment=True,
                        )

                    elif path in ("/api/export/report", "/export/report"):
                        filename, html_doc = tracker.export_latest_html_report(now_ms=time_service.get_internet_time_ms())
                        as_attach = qs.get("download", ["0"])[0] == "1"
                        self._send_bytes(200, "text/html; charset=utf-8", html_doc.encode("utf-8"), filename=filename, as_attachment=as_attach)

                    else:
                        self._send_json(404, {"ok": 0, "error": "Ruta no encontrada"})
                except ValueError as ve:
                    self._send_json(404, {"ok": 0, "error": str(ve)})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    logger.exception("Error atendiendo GET %s", path)
                    self._send_json(500, {"ok": 0, "error": str(e)})

            def do_POST(self):
                parsed = urlparse(self.path)
                path = parsed.path
                content_len = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"

                try:
                    data = json.loads(body)
                except Exception:
                    data = {}

                try:
                    if path in ("/api/start", "/start"):
                        exp_name = data.get("name", "Cultivo-Prueba-1")
                        exp = start_experiment(exp_name)
                        logger.info("Experimento iniciado vía HTTP POST: %s", exp["name"])
                        self._send_json(200, {"ok": 1, "running": 1, "experiment_name": exp["name"], "experiment_id": exp["id"]})

                    elif path in ("/api/stop", "/stop"):
                        stop_experiment()
                        logger.info("Experimento detenido vía HTTP POST")
                        self._send_json(200, {"ok": 1, "running": 0})

                    elif path in ("/api/sp", "/sp"):
                        if isinstance(data, dict):
                            store.apply(data)
                            logger.info("Setpoints actualizados vía HTTP POST: %s", data)
                        self._send_json(200, {"ok": 1, "store": store.snapshot()})

                    else:
                        self._send_json(404, {"ok": 0, "error": "Ruta no encontrada"})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    logger.exception("Error atendiendo POST %s", path)
                    self._send_json(500, {"ok": 0, "error": str(e)})

        try:
            self.server = ThreadedControlHTTPServer(("0.0.0.0", self.port), Handler)
            self.server.timeout = 1.0
            logger.info("Servidor HTTP de control escuchando en puerto %d", self.port)
            while not stop_event.is_set():
                self.server.handle_request()
        except Exception as e:
            logger.warning("Servidor HTTP de control detenido: %s", e)


def main():
    setup_logging()
    logger = logging.getLogger("GatewayMain")
    logger.info("Iniciando Gateway SISE Cámara de Crecimiento (Python)...")

    stop_event = threading.Event()

    def signal_handler(sig, frame):
        logger.info("Señal de terminación recibida (%s). Deteniendo servicios...", sig)
        stop_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # 1. Inicializar Almacén de Setpoints y Tracker de Experimentos
    store = SetpointStore(SUBSTORE_PATH)
    experiment_tracker = ExperimentTracker(EXPERIMENTS_DB_PATH)

    # 2. Inicializar Cola Persistente WAL
    pub_queue = PersistentQueue(PUBSTORE_PATH)
    logger.info("Cola persistente cargada con %d elementos pendientes.", len(pub_queue))

    # 3. Inicializar Servicio de Tiempo
    time_service = TimeService()

    # 4. Estado de Ejecución (iniciar activo por defecto)
    running_event = threading.Event()
    if store.snapshot().get("running", 1) == 1:
        running_event.set()
        default_name = store.snapshot().get("experiment_name") or "Cultivo-Prueba-1"
        exp = experiment_tracker.ensure_active_experiment(default_name, now_ms=time_service.get_internet_time_ms())
        store.apply({"running": 1, "experiment_name": exp["name"], "experiment_id": exp["id"]})
        logger.info("Experimento en marcha activo: %s (id=%s)", exp["name"], exp["id"])

    # 5. Cola interna serie -> procesamiento
    data_queue = queue.Queue(maxsize=128)

    # 6. Inicializar Manejador Serie
    serial_handler = SerialHandler(
        data_queue=data_queue,
        store=store,
        time_service=time_service,
        running_event=running_event,
    )

    # 7. Inicializar Manejador MQTT
    mqtt_handler = MqttHandler(
        pub_queue=pub_queue,
        store=store,
        running_event=running_event,
        experiment_tracker=experiment_tracker,
        time_service=time_service,
    )

    # 8. Servidor HTTP de Control y Exportación
    control_server = ControlHttpServer(
        HTTP_CONTROL_PORT,
        store,
        running_event,
        logger,
        experiment_tracker=experiment_tracker,
        time_service=time_service,
    )

    # Iniciar hilos de trabajo
    threads = [
        threading.Thread(
            target=store.periodic_save_loop,
            args=(10.0, stop_event),
            name="StorePeriodicSave",
            daemon=True,
        ),
        threading.Thread(
            target=time_service.time_loop,
            args=(stop_event, 600.0),
            name="TimeSyncLoop",
            daemon=True,
        ),
        threading.Thread(
            target=serial_handler.loop,
            args=(stop_event,),
            name="SerialLoop",
            daemon=True,
        ),
        threading.Thread(
            target=mqtt_handler.loop,
            args=(stop_event,),
            name="MqttLoop",
            daemon=True,
        ),
        threading.Thread(
            target=control_server.start,
            args=(stop_event,),
            name="ControlHttpLoop",
            daemon=True,
        ),
    ]

    for t in threads:
        t.start()
        logger.info("Hilo iniciado: %s", t.name)

    # Bucle principal de ingesta y enriquecimiento
    logger.info("Bucle principal de ingesta activo.")
    while not stop_event.is_set():
        try:
            line = data_queue.get(timeout=1.0)
        except queue.Empty:
            continue

        try:
            payload_dict = json.loads(line)
        except Exception as e:
            logger.warning("No se pudo decodificar JSON de telemetría: %s", e)
            continue

        # Enriquecer con timestamp y estado actual
        ts_ms = time_service.get_internet_time_ms()
        payload_dict["timestamp"] = ts_ms
        payload_dict["running"] = 1 if running_event.is_set() else 0
        payload_dict["profile"] = int(time_service.get_current_time_profile())

        # Incorporar snapshot de setpoints actuales (incluye experiment_name / experiment_id)
        snap = store.snapshot()
        payload_dict.update(snap)

        # 1. Guardar muestra en historial local del experimento activo
        if running_event.is_set():
            exp_id = snap.get("experiment_id")
            if not exp_id:
                exp = experiment_tracker.ensure_active_experiment(
                    snap.get("experiment_name") or "Cultivo-Prueba-1",
                    now_ms=ts_ms,
                )
                exp_id = exp["id"]
                store.apply({"experiment_id": exp_id, "experiment_name": exp["name"]})
                payload_dict["experiment_id"] = exp_id
                payload_dict["experiment_name"] = exp["name"]
            experiment_tracker.record_telemetry(exp_id, ts_ms, payload_dict)

        # 2. Escribir directamente a InfluxDB para Grafana
        write_to_influx(payload_dict, logger)

        # 3. Empujar a cola persistente para MQTT
        timed_json = json.dumps(payload_dict)
        pub_queue.push(timed_json)

    # Guardar estado final antes de salir
    store.save()
    logger.info("Gateway finalizado limpiamente.")


if __name__ == "__main__":
    main()
