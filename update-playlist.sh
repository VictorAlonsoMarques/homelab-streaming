#!/bin/bash
M3U_URL="https://ipfs.io/ipns/k51qzi5uqu5di462t7j4vu4akwfhvtjhy88qbupktvoacqfqe9uforjvhyi4wr/hashes_acestream.m3u"
OUTPUT="/opt/streaming/playlist.m3u"
LOG="/opt/streaming/update.log"
echo "[$(date)] Actualizando playlist desde elcano.top IPFS..." >> "$LOG"
curl -sL --max-time 120 "$M3U_URL" \
  | sed -E "s|acestream://([a-f0-9]+)|http://localhost:6879/ace/getstream?id=\1|g" \
  > "$OUTPUT" \
  && echo "[$(date)] OK - $(grep -c '#EXTINF' "$OUTPUT" 2>/dev/null || echo 0) canales" >> "$LOG" \
  || echo "[$(date)] ERROR descargando M3U" >> "$LOG"
