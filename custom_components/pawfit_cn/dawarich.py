"""Push Pawfit track points to a self-hosted Dawarich instance (fork change).

Dawarich accepts Overland-style GeoJSON locations at POST /api/v1/points and
deduplicates on (lon, lat, timestamp, user), so re-reading an overlapping time
window is safe. Pawfit only serves the last seven days of track points.
"""

import asyncio
import logging
import math
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DAWARICH_API_KEY,
    CONF_DAWARICH_URL,
    DAWARICH_AUTO_WINDOW_SECONDS,
    DAWARICH_BACKFILL_CHUNK_SECONDS,
    DAWARICH_BATCH_SIZE,
    DAWARICH_DEVICE_PREFIX,
    DAWARICH_MAX_RANGE_SECONDS,
    DAWARICH_REQUEST_TIMEOUT_SECONDS,
    DAWARICH_SYNC_INTERVAL_SECONDS,
    DOMAIN,
)
from .exceptions import PawfitAuthenticationError

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=DAWARICH_REQUEST_TIMEOUT_SECONDS)


class DawarichError(Exception):
    """A Dawarich request failed."""


class DawarichInvalidUrlError(DawarichError):
    """The configured Dawarich URL is not a usable http(s) base URL."""


class DawarichConnectError(DawarichError):
    """Dawarich could not be reached."""


class DawarichAuthError(DawarichError):
    """Dawarich rejected the API key."""


def normalize_dawarich_url(url):
    """Return a clean base URL (scheme + host + optional subpath, no /api/v1)."""
    url = (url or "").strip()
    if not url:
        raise DawarichInvalidUrlError("Dawarich URL is empty")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise DawarichInvalidUrlError(
            "Dawarich URL must start with http:// or https://"
        )
    path = parts.path.rstrip("/")
    suffix = "/api/v1"
    if path.endswith(suffix):
        path = path[: -len(suffix)]
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")).rstrip("/")


async def async_validate_dawarich(session, url, api_key):
    """Check that the URL answers and the API key can read the points API."""
    base = normalize_dawarich_url(url)
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with session.get(f"{base}/api/v1/health", timeout=_TIMEOUT) as resp:
            if resp.status != 200:
                raise DawarichError(
                    f"Dawarich health check returned HTTP {resp.status}"
                )
        async with session.get(
            f"{base}/api/v1/users/me", headers=headers, timeout=_TIMEOUT
        ) as resp:
            if resp.status in (401, 403):
                raise DawarichAuthError("Dawarich rejected the API key")
            if resp.status != 200:
                raise DawarichError(f"Dawarich user check returned HTTP {resp.status}")
        async with session.get(
            f"{base}/api/v1/points",
            headers=headers,
            params={"per_page": 1},
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status in (401, 403):
                raise DawarichAuthError("Dawarich rejected the API key")
            if resp.status != 200:
                raise DawarichError(
                    f"Dawarich points check returned HTTP {resp.status}"
                )
    except (aiohttp.ClientError, TimeoutError, OSError):
        raise DawarichConnectError("Cannot connect to Dawarich") from None
    return base


def _number(value, minimum, maximum):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        return None
    return value


def build_locations(points, tracker_id):
    """Convert Pawfit track points (already WGS-84) to Dawarich locations."""
    device_id = f"{DAWARICH_DEVICE_PREFIX}{tracker_id}"
    locations = []
    for point in points or []:
        if not isinstance(point, dict):
            continue
        latitude = _number(point.get("latitude"), -90, 90)
        longitude = _number(point.get("longitude"), -180, 180)
        if latitude is None or longitude is None:
            continue
        if abs(latitude) < 1e-7 and abs(longitude) < 1e-7:
            continue  # Null Island
        stamp = point.get("update_time_ms")
        if stamp is None or isinstance(stamp, bool):
            continue
        try:
            stamp = float(stamp)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(stamp) or stamp <= 0:
            continue
        seconds = int(stamp // 1000)
        if seconds <= 0:
            continue
        properties = {"timestamp": seconds, "device_id": device_id}
        accuracy = _number(point.get("accuracy"), 0, 10_000_000)
        if accuracy is not None:
            properties["horizontal_accuracy"] = accuracy
        locations.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [longitude, latitude]},
                "properties": properties,
            }
        )
    return locations


async def async_push_locations(session, base_url, api_key, locations):
    """POST locations in bounded batches; return how many were sent."""
    headers = {"Authorization": f"Bearer {api_key}"}
    pushed = 0
    for start in range(0, len(locations), DAWARICH_BATCH_SIZE):
        chunk = locations[start : start + DAWARICH_BATCH_SIZE]
        try:
            async with session.post(
                f"{base_url}/api/v1/points",
                json={"locations": chunk},
                headers=headers,
                timeout=_TIMEOUT,
            ) as resp:
                if resp.status in (401, 403):
                    raise DawarichAuthError("Dawarich rejected the API key")
                if not 200 <= resp.status < 300:
                    raise DawarichError(f"Dawarich returned HTTP {resp.status}")
        except (aiohttp.ClientError, TimeoutError, OSError):
            raise DawarichConnectError("Cannot connect to Dawarich") from None
        pushed += len(chunk)
    return pushed


def _safe_error(err):
    if isinstance(err, DawarichAuthError):
        return "Dawarich rejected the API key"
    if isinstance(err, DawarichConnectError):
        return "Cannot connect to Dawarich"
    if isinstance(err, PawfitAuthenticationError):
        return "Pawfit rejected the credentials"
    if isinstance(err, DawarichError):
        return "Dawarich returned an unexpected response"
    return "Dawarich sync failed"


class DawarichSyncManager:
    """Periodic + manual export of Pawfit track points to Dawarich."""

    def __init__(self, hass, entry, coordinator):
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._store = Store(hass, 1, f"{DOMAIN}.dawarich.{entry.entry_id}")
        self._state = {}
        self._unsub = None
        self._tick_task = None
        self._lock = asyncio.Lock()
        self._auth_paused = False
        self._stopped = False

    @property
    def trackers(self):
        return self.coordinator.trackers

    @property
    def client(self):
        return self.coordinator.client

    @property
    def session(self):
        return async_get_clientsession(self.hass)

    @property
    def config(self):
        options = self.entry.options or {}
        url = (options.get(CONF_DAWARICH_URL) or "").strip().rstrip("/")
        key = (options.get(CONF_DAWARICH_API_KEY) or "").strip()
        return (url, key) if url and key else None

    async def async_start(self):
        if self.config is None:
            # Disabled: drop old sync progress so the next successful setup
            # counts as a first setup and backfills the last seven days.
            await self._store.async_remove()
            return
        stored = await self._store.async_load()
        self._state = stored if isinstance(stored, dict) else {}
        self._unsub = async_track_time_interval(
            self.hass,
            self._handle_interval,
            timedelta(seconds=DAWARICH_SYNC_INTERVAL_SECONDS),
        )
        self._schedule_tick()

    @callback
    def _handle_interval(self, _now):
        self._schedule_tick()

    def _schedule_tick(self):
        if self._stopped:
            return
        if self._tick_task is not None and not self._tick_task.done():
            return
        self._tick_task = self.hass.async_create_task(self._async_tick())

    async def async_shutdown(self):
        self._stopped = True
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        if self._tick_task is not None and not self._tick_task.done():
            self._tick_task.cancel()
            await asyncio.gather(self._tick_task, return_exceptions=True)
        self._tick_task = None

    async def _save(self):
        try:
            await self._store.async_save(self._state)
        except Exception:  # noqa: BLE001 - persistence must not break syncing
            _LOGGER.debug("Could not save Dawarich sync state")

    async def _async_tick(self):
        cfg = self.config
        if cfg is None or self._auth_paused or self._stopped:
            return
        async with self._lock:
            now = dt_util.utcnow()
            try:
                if not self._state.get("backfill_done"):
                    # A failed backfill chunk must not block the live window:
                    # the cursor resumes on the next tick.
                    await self._async_backfill(cfg, now)
                    if self._stopped:
                        return
                start = now - timedelta(seconds=DAWARICH_AUTO_WINDOW_SECONDS)
                last = self._state.get("last_success")
                if isinstance(last, (int, float)):
                    gap = dt_util.utc_from_timestamp(last) - timedelta(seconds=60)
                    earliest = now - timedelta(seconds=DAWARICH_MAX_RANGE_SECONDS)
                    if earliest < gap < start:
                        start = gap
                result = await self._async_sync_range(cfg, start, now)
                await self._record_result(result, end=now)
            except DawarichAuthError:
                self._auth_paused = True
                self._state["last_error"] = "Dawarich rejected the API key"
                await self._save()
                _LOGGER.warning("Dawarich sync paused: the API key was rejected")
            except Exception as err:  # noqa: BLE001 - background task must not crash
                self._state["last_error"] = _safe_error(err)
                await self._save()
                _LOGGER.warning("Dawarich sync failed: %s", type(err).__name__)

    async def _record_result(self, result, end=None):
        if result["ok"]:
            if end is not None:
                self._state["last_success"] = end.timestamp()
            self._state["last_error"] = None
            self._state["last_pushed"] = result["pushed"]
            if result["pushed"]:
                _LOGGER.debug(
                    "Dawarich sync pushed %d of %d points",
                    result["pushed"],
                    result["fetched"],
                )
        else:
            self._state["last_error"] = result.get("error") or "Dawarich sync failed"
            _LOGGER.warning("Dawarich sync failed: %s", self._state["last_error"])
        await self._save()

    async def _async_backfill(self, cfg, now):
        end_ms = self._state.get("backfill_end")
        if not isinstance(end_ms, (int, float)):
            end_ms = int(now.timestamp() * 1000)
            start_ms = end_ms - DAWARICH_MAX_RANGE_SECONDS * 1000
            self._state["backfill_start"] = start_ms
            self._state["backfill_end"] = end_ms
            self._state["backfill_cursor"] = start_ms
            self._state["backfill_done"] = False
            await self._save()
        cursor = int(
            self._state.get("backfill_cursor") or self._state["backfill_start"]
        )
        end_ms = int(end_ms)
        chunk = DAWARICH_BACKFILL_CHUNK_SECONDS * 1000
        while cursor < end_ms:
            if self._stopped:
                return False
            chunk_end = min(cursor + chunk, end_ms)
            start = dt_util.utc_from_timestamp(cursor / 1000)
            end = dt_util.utc_from_timestamp(chunk_end / 1000)
            result = await self._async_sync_range(cfg, start, end, retries=3)
            if not result["ok"]:
                self._state["last_error"] = (
                    result.get("error") or "Dawarich sync failed"
                )
                await self._save()
                _LOGGER.warning(
                    "Dawarich backfill paused at %s: %s",
                    start.isoformat(),
                    self._state["last_error"],
                )
                return False
            cursor = chunk_end
            self._state["backfill_cursor"] = cursor
            self._state["last_success"] = cursor / 1000
            self._state["last_error"] = None
            await self._save()
        self._state["backfill_done"] = True
        await self._save()
        return True

    async def _async_sync_range(self, cfg, start, end, retries=1):
        url, api_key = cfg
        start_ms = max(0, int(start.timestamp() * 1000))
        end_ms = int(end.timestamp() * 1000)
        if end_ms <= start_ms:
            return {"ok": True, "fetched": 0, "pushed": 0, "error": None}
        fetched = 0
        pushed = 0
        error = None
        for tracker in self.trackers:
            tid = str(tracker["tracker_id"])
            tracker_error = None
            for attempt in range(retries):
                if self._stopped:
                    tracker_error = "Dawarich sync stopped"
                    break
                try:
                    async with self.coordinator._command_lock:
                        points = await self.client.async_get_coordinates(
                            tid, start_ms, end_ms, sign=tracker.get("sign")
                        )
                    locations = build_locations(points, tid)
                    chunk_pushed = await async_push_locations(
                        self.session, url, api_key, locations
                    )
                    fetched += len(points or [])
                    pushed += chunk_pushed
                    tracker_error = None
                    break
                except DawarichAuthError:
                    raise
                except Exception as err:  # noqa: BLE001 - classify and retry
                    tracker_error = _safe_error(err)
                    _LOGGER.debug(
                        "Dawarich sync attempt %d/%d failed for %s: %s",
                        attempt + 1,
                        retries,
                        tid,
                        type(err).__name__,
                    )
            if tracker_error:
                error = tracker_error
        return {
            "ok": error is None,
            "fetched": fetched,
            "pushed": pushed,
            "error": error,
        }

    async def async_manual_sync(self, start, end):
        """Sync an explicit (validated) UTC range; raise on failure."""
        cfg = self.config
        if cfg is None:
            raise HomeAssistantError("Dawarich sync is not configured")
        start = dt_util.as_utc(start)
        end = dt_util.as_utc(end)
        total_fetched = 0
        total_pushed = 0
        chunk = timedelta(seconds=DAWARICH_BACKFILL_CHUNK_SECONDS)
        cursor = start
        async with self._lock:
            while cursor < end:
                if self._stopped:
                    raise HomeAssistantError("Pawfit integration is unloading")
                chunk_end = min(cursor + chunk, end)
                try:
                    result = await self._async_sync_range(
                        cfg, cursor, chunk_end, retries=3
                    )
                except DawarichAuthError:
                    self._auth_paused = True
                    raise HomeAssistantError("Dawarich rejected the API key") from None
                if not result["ok"]:
                    raise HomeAssistantError(
                        result.get("error") or "Dawarich sync failed"
                    )
                total_fetched += result["fetched"]
                total_pushed += result["pushed"]
                cursor = chunk_end
        return {
            "trackers": len(self.trackers),
            "fetched": total_fetched,
            "pushed": total_pushed,
        }
