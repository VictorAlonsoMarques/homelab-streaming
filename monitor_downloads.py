#!/usr/bin/env python3
"""
Monitor Sonarr/Radarr downloads and auto-fix stalled searches.
Cron: */30 * * * * /usr/bin/python3 /opt/streaming/monitor_downloads.py
"""
import json, urllib.request, logging
from datetime import datetime, timezone, timedelta

SONARR_URL  = "http://localhost:8989"
SONARR_KEY  = "696a177c91c241cba18d20988be79373"
RADARR_URL  = "http://localhost:7878"
RADARR_KEY  = "6d5bbef88bc74382b7dcb61158bc7ad2"
RADARR4K_URL = "http://localhost:7879"
RADARR4K_KEY = "9b1bb43873844431b17b32c9fa27ecaf"
LOG_FILE    = "/opt/streaming/monitor.log"
STALL_HOURS = 2

logging.basicConfig(
    filename=LOG_FILE, level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger()


def api_get(base, key, ep, v=3):
    url = f"{base}/api/v{v}/{ep}?apikey={key}"
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return json.loads(r.read())
    except Exception as e:
        log.error(f"GET {ep}: {e}")
        return None


def api_post(base, key, ep, data, v=3):
    url = f"{base}/api/v{v}/{ep}"
    req = urllib.request.Request(
        url, data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json", "X-Api-Key": key},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except Exception as e:
        log.error(f"POST {ep}: {e}")
        return None


def api_put(base, key, ep, data, v=3):
    url = f"{base}/api/v{v}/{ep}?apikey={key}"
    req = urllib.request.Request(
        url, data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except Exception as e:
        log.error(f"PUT {ep}: {e}")
        return None


def get_any_profile_id(base, key):
    profiles = api_get(base, key, "qualityprofile")
    if not profiles:
        return None
    for p in profiles:
        if p.get("name", "").lower() == "any":
            return p["id"]
    return min(p["id"] for p in profiles) if profiles else None


def had_recent_activity(base, key, param, since_hours):
    """Check history for recent grabs/imports"""
    h = api_get(base, key, f"history?{param}&pageSize=5&sortKey=date&sortDir=desc")
    if not h:
        return False
    now = datetime.now(timezone.utc)
    for rec in h.get("records", []):
        d = rec.get("date", "")
        if d:
            try:
                dt = datetime.fromisoformat(d.replace("Z", "+00:00"))
                if now - dt < timedelta(hours=since_hours):
                    return True
            except Exception:
                pass
    return False


def is_in_queue(base, key, param):
    q = api_get(base, key, f"queue?{param}")
    return bool(q and q.get("totalRecords", 0) > 0)


def check_sonarr():
    log.info("--- Sonarr check ---")
    series_list = api_get(SONARR_URL, SONARR_KEY, "series")
    if not series_list:
        log.warning("Could not reach Sonarr")
        return

    any_id = get_any_profile_id(SONARR_URL, SONARR_KEY)
    fixed = 0

    for s in series_list:
        if not s.get("monitored"):
            continue
        stats = s.get("statistics", {})
        ep_count = stats.get("episodeCount", 0)
        file_count = stats.get("episodeFileCount", 0)
        if ep_count == 0 or file_count >= ep_count:
            continue

        sid = s["id"]
        title = s.get("title", "?")

        # Skip if recently active or in queue
        if had_recent_activity(SONARR_URL, SONARR_KEY, f"seriesId={sid}", STALL_HOURS):
            continue
        if is_in_queue(SONARR_URL, SONARR_KEY, f"seriesId={sid}"):
            continue

        log.warning(f"STALLED: '{title}' ({file_count}/{ep_count} eps)")

        # Switch to Any if not already
        cur = s.get("qualityProfileId")
        if any_id and cur != any_id:
            s["qualityProfileId"] = any_id
            r = api_put(SONARR_URL, SONARR_KEY, f"series/{sid}", s)
            if r:
                log.info(f"  Profile -> Any ({any_id})")

        # Trigger search
        r = api_post(SONARR_URL, SONARR_KEY, "command", {"name": "SeriesSearch", "seriesId": sid})
        if r:
            log.info(f"  Search triggered (cmd={r.get('id')})")
            fixed += 1

    log.info(f"Sonarr: {len(series_list)} series, {fixed} fixed")


def check_radarr(url, key, name):
    log.info(f"--- {name} check ---")
    movies = api_get(url, key, "movie")
    if not movies:
        log.warning(f"Could not reach {name}")
        return

    any_id = get_any_profile_id(url, key)
    fixed = 0

    for m in movies:
        if not m.get("monitored") or m.get("hasFile"):
            continue

        mid = m["id"]
        title = m.get("title", "?")

        if had_recent_activity(url, key, f"movieId={mid}", STALL_HOURS):
            continue
        if is_in_queue(url, key, f"movieId={mid}"):
            continue

        log.warning(f"STALLED: '{title}' (no file)")

        cur = m.get("qualityProfileId")
        if any_id and cur != any_id:
            m["qualityProfileId"] = any_id
            r = api_put(url, key, f"movie/{mid}", m)
            if r:
                log.info(f"  Profile -> Any ({any_id})")

        r = api_post(url, key, "command", {"name": "MoviesSearch", "movieIds": [mid]})
        if r:
            log.info(f"  Search triggered (cmd={r.get('id')})")
            fixed += 1

    log.info(f"{name}: {len(movies)} movies, {fixed} fixed")


if __name__ == "__main__":
    log.info("=" * 40)
    log.info("Monitor run started")
    try:
        check_sonarr()
        check_radarr(RADARR_URL, RADARR_KEY, "Radarr")
        check_radarr(RADARR4K_URL, RADARR4K_KEY, "Radarr4K")
    except Exception as e:
        log.error(f"Fatal: {e}", exc_info=True)
    log.info("Monitor run completed")
    log.info("=" * 40)
