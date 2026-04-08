#!/usr/bin/env python3
"""
aceproxy v3 - AceStream proxy con fallback automático de IDs
Si el ID principal falla, prueba los backups en orden hasta encontrar uno que funcione.
"""
import http.server, socketserver, urllib.request, urllib.error
import uuid, time, logging, socket, json, os, re

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('aceproxy')

ACE_HOST   = 'localhost'
ACE_PORT   = 6878
PREBUF     = 0        # sin pre-buffer (Jellyfin gestiona su propio buffer)
CHUNK      = 188*512  # 96KB
TIMEOUT    = 120      # timeout stream
TRY_TIMEOUT = 8       # segundos máx para probar un ID antes de pasar al backup

# ── Cargar mapa de fallback ────────────────────────────────────────────────
# channel_map: { "hash_primario": ["backup1", "backup2", ...], ... }
CHANNEL_MAP_PATH = '/opt/streaming/channel_map.json'

def load_channel_map():
    """Carga el mapa hash_primario -> [backups] desde JSON o genera desde tdt_backup.m3u"""
    if os.path.exists(CHANNEL_MAP_PATH):
        try:
            with open(CHANNEL_MAP_PATH) as f:
                return json.load(f)
        except Exception as e:
            log.warning(f'Error cargando channel_map.json: {e}')

    # Generar desde tdt_backup.m3u
    m3u_path = '/opt/streaming/tdt_backup.m3u'
    if not os.path.exists(m3u_path):
        return {}

    channel_ids = {}  # canal -> [ids]
    current_channel = None

    with open(m3u_path) as f:
        for line in f:
            line = line.strip()
            if line.startswith('#EXTINF'):
                # Extraer nombre del canal (después de la coma)
                m = re.search(r',(.+)$', line)
                if m:
                    # Normalizar: "La 1 backup1" -> "La 1"
                    name = m.group(1).strip()
                    name = re.sub(r'\s+(backup\d+|\d+080p|\d+720p|1080p|backup)$', '', name, flags=re.I)
                    current_channel = name
                    if current_channel not in channel_ids:
                        channel_ids[current_channel] = []
            elif line.startswith('http') and current_channel:
                m = re.search(r'id=([a-f0-9]{40})', line)
                if m:
                    h = m.group(1)
                    if h not in channel_ids[current_channel]:
                        channel_ids[current_channel].append(h)

    # Construir mapa: primary_hash -> [all_hashes_including_primary]
    channel_map = {}
    for channel, ids in channel_ids.items():
        if len(ids) > 1:
            # El primero es principal, el resto son backups
            primary = ids[0]
            channel_map[primary] = ids  # includes primary as first
            # También mapear backups al mismo grupo (para que desde cualquier hash se pueda hacer fallback)
            for backup_id in ids[1:]:
                if backup_id not in channel_map:
                    channel_map[backup_id] = ids

    log.info(f'Channel map cargado: {len(channel_map)} hashes mapeados ({len(channel_ids)} canales)')

    # Guardar para próximas veces
    try:
        with open(CHANNEL_MAP_PATH, 'w') as f:
            json.dump(channel_map, f, indent=2)
    except Exception as e:
        log.warning(f'No se pudo guardar channel_map.json: {e}')

    return channel_map

CHANNEL_MAP = load_channel_map()

# ── Helper: probar si un hash de AceStream responde ───────────────────────
def try_acestream_id(ace_id, pid=None):
    """
    Intenta conectar a AceStream con el hash dado.
    Devuelve (response_object, url) si ok, o (None, None) si falla.
    """
    if pid is None:
        pid = uuid.uuid4().hex
    url = f'http://{ACE_HOST}:{ACE_PORT}/ace/getstream?id={ace_id}&pid={pid}&prebuf={PREBUF}'
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'VLC/3.0 LibVLC/3.0',
            'Icy-MetaData': '0',
        })
        response = urllib.request.urlopen(req, timeout=TRY_TIMEOUT)
        # Intentar leer un chunk inicial para verificar que hay datos
        first_chunk = response.read(CHUNK)
        if first_chunk:
            log.info(f'✓ ID {ace_id[:12]}... activo ({len(first_chunk)} bytes primer chunk)')
            return response, url, first_chunk
        else:
            log.warning(f'✗ ID {ace_id[:12]}... sin datos')
            response.close()
            return None, None, None
    except urllib.error.HTTPError as e:
        log.warning(f'✗ ID {ace_id[:12]}... HTTP {e.code}')
        return None, None, None
    except Exception as e:
        log.warning(f'✗ ID {ace_id[:12]}... {type(e).__name__}: {str(e)[:60]}')
        return None, None, None


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info(f"[{self.client_address[0]}] {fmt % args}")

    def do_HEAD(self):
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
        pid = uuid.uuid4().hex

        # Extraer hash del ID de la URL
        ace_id_match = re.search(r'id=([a-f0-9]{40})', self.path)

        if ace_id_match:
            requested_id = ace_id_match.group(1)
            fallback_ids = CHANNEL_MAP.get(requested_id, [requested_id])

            # Garantizar que el ID pedido sea el primero
            if requested_id not in fallback_ids:
                fallback_ids = [requested_id] + fallback_ids
            elif fallback_ids[0] != requested_id:
                fallback_ids = [requested_id] + [x for x in fallback_ids if x != requested_id]

            log.info(f'→ hash={requested_id[:12]}... ({len(fallback_ids)} IDs disponibles)')
        else:
            # URL sin hash específico (getstream por PID u otros), pasar directamente
            fallback_ids = None
            log.info(f'→ {self.path[:80]}')

        # ── Modo fallback: probar IDs en orden ─────────────────────────────
        if fallback_ids and len(fallback_ids) > 1:
            response = None
            first_chunk = None
            used_id = None

            for idx, ace_id in enumerate(fallback_ids):
                label = 'principal' if idx == 0 else f'backup#{idx}'
                log.info(f'  Probando {label}: {ace_id[:12]}...')
                response, _, first_chunk = try_acestream_id(ace_id, pid)
                if response and first_chunk:
                    used_id = ace_id
                    if idx > 0:
                        log.info(f'  → Usando backup#{idx} ({ace_id[:12]}...) en lugar del principal')
                    break

            if not response:
                log.error(f'Todos los IDs fallaron para hash {requested_id[:12]}...')
                self.send_error(502, 'AceStream: todos los IDs disponibles fallaron')
                return

        # ── Modo directo: sin fallback o solo 1 ID ─────────────────────────
        else:
            sep = '&' if '?' in self.path else '?'
            url = f'http://{ACE_HOST}:{ACE_PORT}{self.path}{sep}pid={pid}&prebuf={PREBUF}'
            first_chunk = None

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

        # ── Stream al cliente ───────────────────────────────────────────────
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp2t')
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

        sent = 0
        pauses = 0

        try:
            # Enviar el primer chunk si ya lo tenemos (del test de fallback)
            if first_chunk:
                self.wfile.write(first_chunk)
                self.wfile.flush()
                sent += len(first_chunk)

            while True:
                try:
                    chunk = response.read(CHUNK)
                except socket.timeout:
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

                pauses = 0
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
    srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    log.info('aceproxy v3 escuchando en :6879 (prebuf=%ds, fallback=%d canales)',
             PREBUF, len(CHANNEL_MAP))
    srv.serve_forever()
