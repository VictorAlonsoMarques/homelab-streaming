#!/usr/bin/env python3
"""
aceproxy v2 - AceStream proxy con pre-buffer, chunks grandes y reconexion
"""
import http.server, socketserver, urllib.request, urllib.error
import uuid, time, logging, socket

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('aceproxy')

ACE_HOST = 'localhost'
ACE_PORT = 6878
PREBUF   = 10      # segundos de pre-buffer antes de empezar
CHUNK    = 188*512 # 96KB - multiplo de 188 bytes (tamano paquete TS)
TIMEOUT  = 120     # timeout conexion AceStream

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info(f"[{self.client_address[0]}] {fmt % args}")

    def do_HEAD(self):
        """Jellyfin/ffmpeg envía HEAD para probar el stream antes de reproducir."""
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp2t')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS')
        self.end_headers()

    def do_GET(self):
        sep = '&' if '?' in self.path else '?'
        pid = uuid.uuid4().hex
        url = f'http://{ACE_HOST}:{ACE_PORT}{self.path}{sep}pid={pid}&prebuf={PREBUF}'
        log.info(f'→ {self.path[:60]} pid={pid[:8]}')

        # Conectar a AceStream con timeout generoso
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={
                    'User-Agent': 'VLC/3.0 LibVLC/3.0',
                    'Icy-MetaData': '0',
                })
                response = urllib.request.urlopen(req, timeout=TIMEOUT)
                break
            except urllib.error.HTTPError as e:
                log.error(f'AceStream HTTP {e.code} (intento {attempt+1}/3)')
                if attempt == 2:
                    self.send_error(502, f'AceStream: {e.code}')
                    return
                time.sleep(3)
            except Exception as e:
                log.error(f'AceStream error: {e} (intento {attempt+1}/3)')
                if attempt == 2:
                    self.send_error(502, str(e))
                    return
                time.sleep(3)

        # Cabeceras - forzar TS, no cache, chunked
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp2t')
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

        sent = 0
        pauses = 0
        try:
            while True:
                try:
                    chunk = response.read(CHUNK)
                except socket.timeout:
                    # Pausa P2P temporal - esperar y continuar
                    pauses += 1
                    log.warning(f'P2P pausa #{pauses} en {sent/1024:.0f}KB')
                    if pauses > 30:
                        log.error('Demasiadas pausas, cerrando stream')
                        break
                    time.sleep(1)
                    continue
                except Exception as e:
                    log.warning(f'Read error: {e}')
                    break

                if not chunk:
                    pauses += 1
                    if pauses > 15:
                        break
                    time.sleep(0.3)
                    continue

                pauses = 0  # reset contador al recibir datos
                self.wfile.write(chunk)
                self.wfile.flush()
                sent += len(chunk)

        except (BrokenPipeError, ConnectionResetError):
            log.info(f'Cliente desconectado tras {sent/1024:.0f}KB')
        except Exception as e:
            log.warning(f'Stream cerrado: {e} (enviado: {sent/1024:.0f}KB)')
        finally:
            try: response.close()
            except: pass
            log.info(f'Stream terminado: {sent/1048576:.1f}MB enviados')

class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 20

if __name__ == '__main__':
    srv = Server(('0.0.0.0', 6879), Handler)
    # Keepalive TCP para evitar cortes silenciosos
    srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    log.info('aceproxy v2 escuchando en :6879 (prebuf=%ds, chunk=%dKB)', PREBUF, CHUNK//1024)
    srv.serve_forever()
