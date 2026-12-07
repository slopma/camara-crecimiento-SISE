#!/usr/bin/env python3
"""
Servidor MJPEG de Ultra Baja Latencia para Cámara de Crecimiento SISE.
Captura MJPEG una sola vez desde /dev/video0, sirve MJPEG/snapshot por HTTP (puerto 8082),
retransmite por HTTPS a Node-RED y opcionalmente empuja RTMP (leyendo desde el broadcaster en memoria
para no abrir /dev/video0 dos veces).
"""

import os
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse

PORT = int(os.getenv("STREAM_PORT", "8082"))
DEVICE = os.getenv("VIDEO_DEVICE", "/dev/video0")
WIDTH = os.getenv("VIDEO_WIDTH", "1280")
HEIGHT = os.getenv("VIDEO_HEIGHT", "720")
FPS = os.getenv("VIDEO_FPS", "25")
ENABLE_RTMP = os.getenv("ENABLE_RTMP", "0").lower() in ("1", "true", "yes")
RTMP_URL = os.getenv("RTMP_SERVER_URL", "").strip()
BITRATE = os.getenv("VIDEO_BITRATE", "1500k")
CLOUD_FRAME_URL = os.getenv("CLOUD_FRAME_URL", "https://sise-nodered.dis.eafit.edu.co/api/frame").strip()
CLOUD_RELAY_INTERVAL = float(os.getenv("CLOUD_RELAY_INTERVAL", "0.2"))


class FrameBroadcaster:
    def __init__(self):
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.frame = None
        self.frame_seq = 0
        self.running = True

    def push(self, data: bytes):
        with self.condition:
            self.frame = data
            self.frame_seq += 1
            self.condition.notify_all()

    def latest(self, timeout=1.5, last_seq=None):
        with self.condition:
            if last_seq is None or self.frame_seq == last_seq:
                self.condition.wait(timeout)
            return self.frame, self.frame_seq


broadcaster = FrameBroadcaster()


def capture_worker():
    """Captura única desde V4L2/MJPEG y distribuye frames al broadcaster."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "warning",
        "-f",
        "v4l2",
        "-input_format",
        "mjpeg",
        "-video_size",
        f"{WIDTH}x{HEIGHT}",
        "-framerate",
        FPS,
        "-i",
        DEVICE,
        "-map",
        "0:v",
        "-c:v",
        "copy",
        "-f",
        "mpjpeg",
        "-boundary_tag",
        "frame",
        "pipe:1",
    ]

    while broadcaster.running:
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            print(f"[MJPEG] Captura iniciada desde {DEVICE} @ {WIDTH}x{HEIGHT}/{FPS}fps", flush=True)

            buf = b""
            chunk_size = 16384
            while broadcaster.running and proc.poll() is None:
                chunk = proc.stdout.read(chunk_size)
                if not chunk:
                    break
                buf += chunk

                while True:
                    s = buf.find(b"\xff\xd8")
                    if s == -1:
                        buf = b""
                        break
                    e = buf.find(b"\xff\xd9", s + 2)
                    if e == -1:
                        buf = buf[s:]
                        break
                    frame = buf[s : e + 2]
                    broadcaster.push(frame)
                    buf = buf[e + 2 :]

            err = proc.stderr.read(2048).decode(errors="replace") if proc.stderr else ""
            if err:
                print(f"[MJPEG ERROR] {err.strip()}", flush=True)
        except Exception as ex:
            print(f"[MJPEG] Excepción: {ex}", flush=True)
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        if broadcaster.running:
            print("[MJPEG] Reiniciando captura en 2s...", flush=True)
            time.sleep(2)


def rtmp_worker():
    """Recodifica frames desde el broadcaster hacia RTMP sin reabrir /dev/video0."""
    if not RTMP_URL:
        print("[RTMP] Deshabilitado (RTMP_SERVER_URL vacío).", flush=True)
        return

    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "warning",
        "-re",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-framerate",
        FPS,
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-b:v",
        BITRATE,
        "-maxrate",
        BITRATE,
        "-bufsize",
        BITRATE,
        "-pix_fmt",
        "yuv420p",
        "-g",
        FPS,
        "-keyint_min",
        FPS,
        "-sc_threshold",
        "0",
        "-flush_packets",
        "1",
        "-an",
        "-f",
        "flv",
        RTMP_URL,
    ]
    while broadcaster.running:
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
            print(f"[RTMP] Stream iniciado hacia {RTMP_URL}", flush=True)
            last_seq = None
            while broadcaster.running and proc.poll() is None:
                frame, seq = broadcaster.latest(timeout=2.0, last_seq=last_seq)
                if not frame or seq == last_seq:
                    continue
                last_seq = seq
                proc.stdin.write(frame)
                proc.stdin.flush()
        except (BrokenPipeError, OSError) as ex:
            print(f"[RTMP] Tubería cerrada: {ex}", flush=True)
        except Exception as ex:
            print(f"[RTMP] Error: {ex}", flush=True)
        finally:
            if proc is not None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                except Exception:
                    pass
        if broadcaster.running:
            print("[RTMP] Reiniciando en 3s...", flush=True)
            time.sleep(3)


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class StreamHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS, HEAD")

    def do_OPTIONS(self):
        self.send_response(200)
        self._send_cors_headers()
        self.end_headers()

    def do_HEAD(self):
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path

        if path in ("/snapshot.jpg", "/camera"):
            frame, _ = broadcaster.latest(timeout=2.0)
            if not frame:
                self.send_response(503)
                self._send_cors_headers()
                self.end_headers()
                return
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            try:
                self.wfile.write(frame)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        self.send_response(200)
        self._send_cors_headers()
        self.send_header(
            "Cache-Control",
            "no-cache, no-store, must-revalidate, pre-check=0, post-check=0, max-age=0",
        )
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()

        last_seq = None
        while broadcaster.running:
            frame, seq = broadcaster.latest(timeout=2.0, last_seq=last_seq)
            if not frame or seq == last_seq:
                continue
            last_seq = seq
            try:
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(frame)}\r\n\r\n".encode()
                )
                self.wfile.write(header)
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                break


def cloud_relay_worker():
    """Retransmite cuadros JPEG por HTTPS hacia Node-RED con registro de errores acotado."""
    if not CLOUD_FRAME_URL:
        print("[CLOUD RELAY] Deshabilitado (CLOUD_FRAME_URL vacío).", flush=True)
        return

    print(f"[CLOUD RELAY] Retransmisión HTTPS activa hacia {CLOUD_FRAME_URL}", flush=True)
    last_error_log = 0.0
    sent_count = 0
    last_seq = None

    while broadcaster.running:
        frame, seq = broadcaster.latest(timeout=2.0, last_seq=last_seq)
        if frame and seq != last_seq:
            last_seq = seq
            try:
                req = urllib.request.Request(
                    CLOUD_FRAME_URL,
                    data=frame,
                    headers={"Content-Type": "image/jpeg"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=1.5):
                    sent_count += 1
                    if sent_count == 1:
                        print("[CLOUD RELAY] Primer frame enviado exitosamente.", flush=True)
            except Exception as ex:
                now = time.time()
                if now - last_error_log >= 30.0:
                    print(f"[CLOUD RELAY WARN] Error enviando frame a {CLOUD_FRAME_URL}: {ex}", flush=True)
                    last_error_log = now
        time.sleep(CLOUD_RELAY_INTERVAL)


def main():
    for _ in range(10):
        try:
            with open(DEVICE, "rb"):
                break
        except (OSError, IOError):
            print(f"[INIT] Esperando a que {DEVICE} quede disponible...", flush=True)
            time.sleep(1)

    t_cap = threading.Thread(target=capture_worker, daemon=True)
    t_cap.start()

    print("[INIT] Esperando primer frame...", flush=True)
    for _ in range(15):
        if broadcaster.frame:
            break
        time.sleep(0.5)

    t_relay = threading.Thread(target=cloud_relay_worker, daemon=True)
    t_relay.start()

    if ENABLE_RTMP and RTMP_URL:
        t_rtmp = threading.Thread(target=rtmp_worker, daemon=True)
        t_rtmp.start()

    server = ThreadedHTTPServer(("0.0.0.0", PORT), StreamHandler)
    print(f"[MJPEG SERVER] Escuchando en 0.0.0.0:{PORT} (/stream.mjpg y /snapshot.jpg)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        broadcaster.running = False


if __name__ == "__main__":
    main()
