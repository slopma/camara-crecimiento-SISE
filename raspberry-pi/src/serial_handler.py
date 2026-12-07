import os
import json
import time
import logging
import threading
import queue
import serial
from typing import Optional
from .config import SERIAL_PORT, SERIAL_BAUD, READ_TIMEOUT, TICK_INTERVAL
from .store import SetpointStore
from .time_service import TimeService

logger = logging.getLogger(__name__)

class SerialHandler:
    """
    Controlador de comunicación serie bidireccional con el ESP32.
    """

    def __init__(
        self,
        data_queue: queue.Queue,
        store: SetpointStore,
        time_service: TimeService,
        running_event: threading.Event,
        port: str = SERIAL_PORT,
        baudrate: int = SERIAL_BAUD,
        read_timeout: float = READ_TIMEOUT,
        tick_interval: float = TICK_INTERVAL,
    ):
        self.data_queue = data_queue
        self.store = store
        self.time_service = time_service
        self.running_event = running_event
        self.port = port
        self.baudrate = baudrate
        self.read_timeout = read_timeout
        self.tick_interval = tick_interval

    def _read_line(self, ser: serial.Serial, timeout: float) -> str:
        ser.timeout = timeout
        line = ser.readline()
        if not line:
            raise TimeoutError("Serial read timeout")
        return line.decode("utf-8", errors="replace").strip()

    def _get_active_port(self) -> str:
        candidates = [self.port, "/dev/ttyUSB1", "/dev/ttyUSB0", "/dev/ttyUSB2", "/dev/ttyACM0", "/dev/ttyACM1"]
        for p in candidates:
            if os.path.exists(p):
                return p
        return self.port

    def _open_serial(self, port: str) -> serial.Serial:
        """Abre el puerto serie evitando en lo posible el pulso DTR/RTS de reinicio."""
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = self.baudrate
        ser.timeout = 1.0
        ser.dsrdtr = False
        ser.rtscts = False
        try:
            ser.dtr = False
            ser.rts = False
        except Exception:
            pass
        ser.open()
        try:
            ser.setDTR(False)
            ser.setRTS(False)
        except Exception:
            pass
        return ser

    def run_session(self, stop_event: threading.Event) -> None:
        """Maneja una sesión de conexión activa con el puerto serie."""
        port = self._get_active_port()
        logger.info("Abriendo puerto serie %s a %d baudios", port, self.baudrate)
        ser = self._open_serial(port)
        last_uptime_ms: Optional[int] = None
        try:
            time.sleep(1.0)
            ser.reset_input_buffer()

            while not stop_event.is_set():
                tick_start = time.time()

                curr_running = self.running_event.is_set()
                active_sp = self.time_service.get_active_setpoints(self.store.snapshot())

                if not curr_running:
                    cmd_payload = {"cmd": 2}
                else:
                    cmd_payload = dict(active_sp)
                    cmd_payload["cmd"] = 1
                    # Mapeo físico verificado de pines en la placa ESP32 (configurable con LED_DIRECT_MAPPING=1):
                    # pin 12 (firmware led1, campo ledr)  -> Luz Ultravioleta (UV)
                    # pin 13 (firmware led2, campo ledg)  -> Luz Roja (R)
                    # pin 14 (firmware led3, campo ledb)  -> Luz Verde (G)
                    # pin 15 (firmware led4, campo leduv) -> Luz Azul (B)
                    if os.getenv("LED_DIRECT_MAPPING", "0") != "1":
                        user_r = active_sp.get("ledr", 0)
                        user_g = active_sp.get("ledg", 0)
                        user_b = active_sp.get("ledb", 0)
                        user_uv = active_sp.get("leduv", 0)

                        cmd_payload["ledr"] = user_uv  # pin 12 -> UV
                        cmd_payload["ledg"] = user_r   # pin 13 -> Rojo
                        cmd_payload["ledb"] = user_g   # pin 14 -> Verde
                        cmd_payload["leduv"] = user_b  # pin 15 -> Azul

                # Limpiar basura previa antes de emitir comando
                ser.reset_input_buffer()

                cmd_json = json.dumps(cmd_payload)
                logger.info("Enviando comando serie: %s", cmd_json)
                ser.write((cmd_json + "\n").encode("utf-8"))
                ser.flush()

                # Intentar leer respuesta válida hasta en 3 intentos
                valid_line: Optional[str] = None
                for attempt in range(1, 4):
                    try:
                        line = self._read_line(ser, self.read_timeout)
                    except TimeoutError:
                        logger.warning("Intento %d: timeout esperando respuesta serie del ESP32", attempt)
                        ser.reset_input_buffer()
                        continue
                    except Exception as e:
                        logger.warning("Intento %d: error al leer serie: %s", attempt, e)
                        ser.reset_input_buffer()
                        continue

                    if not line:
                        continue

                    if not line.startswith("{"):
                        logger.warning("Línea no-JSON recibida: %s", line)
                        ser.reset_input_buffer()
                        continue

                    try:
                        parsed = json.loads(line)
                        uptime_ms = parsed.get("uptime_ms")
                        if isinstance(uptime_ms, (int, float)):
                            uptime_val = int(uptime_ms)
                            if last_uptime_ms is not None and uptime_val < last_uptime_ms:
                                logger.warning(
                                    "¡Reinicio de ESP32 detectado! uptime anterior=%dms, actual=%dms, reset_reason=%s",
                                    last_uptime_ms,
                                    uptime_val,
                                    parsed.get("reset_reason"),
                                )
                            last_uptime_ms = uptime_val
                        valid_line = line
                        break
                    except json.JSONDecodeError:
                        logger.warning("JSON inválido recibido: %s", line)
                        ser.reset_input_buffer()
                        continue

                if valid_line:
                    try:
                        self.data_queue.put_nowait(valid_line)
                    except queue.Full:
                        logger.error("Cola interna de telemetría llena; descartando lectura antigua.")

                # Mantener intervalo periódico
                elapsed = time.time() - tick_start
                sleep_time = max(0.0, self.tick_interval - elapsed)
                if stop_event.wait(sleep_time):
                    break
        finally:
            try:
                ser.close()
            except Exception:
                pass

    def loop(self, stop_event: threading.Event) -> None:
        """Bucle infinito con reconexión automática ante caídas de hardware."""
        while not stop_event.is_set():
            try:
                self.run_session(stop_event)
            except Exception as e:
                if stop_event.is_set():
                    break
                logger.error("Error en comunicación serie: %s", e)

                # Esperar a que el dispositivo USB reaparezca
                while not stop_event.is_set():
                    candidate = self._get_active_port()
                    if os.path.exists(candidate):
                        logger.info("Puerto serie %s detectado. Reanudando...", candidate)
                        time.sleep(2.0)
                        break
                    logger.warning("Esperando que el puerto serie reaparezca...")
                    if stop_event.wait(3.0):
                        break
