"""Push Pawfit track points to a self-hosted Dawarich instance (fork change).

Dawarich accepts Overland-style GeoJSON locations at POST /api/v1/points and
deduplicates on (lon, lat, timestamp, user), so re-reading an overlapping time
window is safe. Pawfit only serves the last seven days of track points.
"""

import asyncio
import hashlib
import logging
import math
import uuid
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
    CONF_DAWARICH_DEVICES,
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


def migrate_legacy_options(hass, entry, trackers):
    """Move account-level Dawarich credentials to per-tracker options once."""
    options = dict(entry.options or {})
    if CONF_DAWARICH_DEVICES in options:
        return
    if CONF_DAWARICH_URL not in options and CONF_DAWARICH_API_KEY not in options:
        return
    url = (options.get(CONF_DAWARICH_URL) or "").strip().rstrip("/")
    key = (options.get(CONF_DAWARICH_API_KEY) or "").strip()
    devices = {}
    if url and key:
        for tracker in trackers:
            tid = str(tracker["tracker_id"])
            devices[tid] = {
                "url": url,
                "api_key": key,
                "config_id": uuid.uuid4().hex,
            }
    new_options = {
        k: v
        for k, v in options.items()
        if k not in (CONF_DAWARICH_URL, CONF_DAWARICH_API_KEY)
    }
    new_options[CONF_DAWARICH_DEVICES] = devices
    hass.config_entries.async_update_entry(entry, options=new_options)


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

    STATE_VERSION = 2

    def __init__(self, hass, entry, coordinator):
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._store = Store(hass, 1, f"{DOMAIN}.dawarich.{entry.entry_id}")
        self._state = self._empty_state()
        self._unsub = None
        self._tick_task = None
        self._lock = asyncio.Lock()
        self._auth_paused = set()
        self._stopped = False

    @classmethod
    def _empty_state(cls):
        return {"version": cls.STATE_VERSION, "trackers": {}}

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
    def device_configs(self):
        raw = (self.entry.options or {}).get(CONF_DAWARICH_DEVICES)
        if not isinstance(raw, dict):
            return {}
        configs = {}
        for tracker_id, cfg in raw.items():
            if not isinstance(cfg, dict):
                continue
            url = (cfg.get("url") or "").strip().rstrip("/")
            key = (cfg.get("api_key") or "").strip()
            if not url or not key:
                continue
            configs[str(tracker_id)] = {
                "url": url,
                "api_key": key,
                "config_id": cfg.get("config_id"),
            }
        return configs

    @property
    def has_config(self):
        configs = self.device_configs
        return any(str(t["tracker_id"]) in configs for t in self.trackers)

    def _tracker(self, tracker_id):
        for tracker in self.trackers:
            if str(tracker["tracker_id"]) == str(tracker_id):
                return tracker
        return {}

    def tracker_name(self, tracker_id):
        tracker = self._tracker(tracker_id)
        return tracker.get("name") or str(tracker.get("tracker_id", tracker_id))

    @staticmethod
    def _config_token(cfg):
        if cfg.get("config_id"):
            return str(cfg["config_id"])
        return hashlib.sha256(
            f"{cfg['url']}\0{cfg['api_key']}".encode()
        ).hexdigest()

    def _tracker_state(self, tracker_id, cfg):
        states = self._state.setdefault("trackers", {})
        state = states.get(tracker_id)
        if not isinstance(state, dict):
            state = {}
        token = self._config_token(cfg)
        if state.get("config_token") != token:
            state = {"config_token": token}
            states[tracker_id] = state
        return state

    async def async_start(self):
        if not self.has_config:
            # Disabled: drop old sync progress so the next successful setup
            # counts as a first setup and backfills the last seven days.
            await self._store.async_remove()
            self._state = self._empty_state()
            return
        stored = await self._store.async_load()
        if isinstance(stored, dict) and isinstance(stored.get("trackers"), dict):
            self._state = {
                "version": self.STATE_VERSION,
                "trackers": stored["trackers"],
            }
        else:
            self._state = self._empty_state()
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
        configs = self.device_configs
        if not configs or self._stopped:
            return
        async with self._lock:
            now = dt_util.utcnow()
            for tracker in self.trackers:
                if self._stopped:
                    return
                tracker_id = str(tracker["tracker_id"])
                cfg = configs.get(tracker_id)
                if cfg is None or tracker_id in self._auth_paused:
                    continue
                await self._async_tick_tracker(tracker_id, cfg, now)

    async def _async_tick_tracker(self, tracker_id, cfg, now):
        state = self._tracker_state(tracker_id, cfg)
        name = self.tracker_name(tracker_id)
        try:
            if not state.get("backfill_done"):
                # A failed backfill chunk must not block the live window:
                # the cursor resumes on the next tick.
                await self._async_backfill_tracker(tracker_id, cfg, state, now)
                if self._stopped:
                    return
            start = now - timedelta(seconds=DAWARICH_AUTO_WINDOW_SECONDS)
            last = state.get("last_success")
            if isinstance(last, (int, float)):
                gap = dt_util.utc_from_timestamp(last) - timedelta(seconds=60)
                earliest = now - timedelta(seconds=DAWARICH_MAX_RANGE_SECONDS)
                if earliest < gap < start:
                    start = gap
            result = await self._async_sync_range(tracker_id, cfg, start, now)
            await self._record_result(tracker_id, state, result, end=now)
        except DawarichAuthError:
            self._auth_paused.add(tracker_id)
            state["last_error"] = "Dawarich rejected the API key"
            await self._save()
            _LOGGER.warning(
                "Dawarich sync paused for %s (%s): the API key was rejected",
                name,
                tracker_id,
            )
        except Exception as err:  # noqa: BLE001 - background task must not crash
            state["last_error"] = _safe_error(err)
            await self._save()
            _LOGGER.warning(
                "Dawarich sync failed for %s (%s): %s",
                name,
                tracker_id,
                type(err).__name__,
            )

    async def _record_result(self, tracker_id, state, result, end=None):
        if result["ok"]:
            if end is not None:
                state["last_success"] = end.timestamp()
            state["last_error"] = None
            state["last_pushed"] = result["pushed"]
            if result["pushed"]:
                _LOGGER.debug(
                    "Dawarich sync pushed %d of %d points for %s (%s)",
                    result["pushed"],
                    result["fetched"],
                    self.tracker_name(tracker_id),
                    tracker_id,
                )
        else:
            state["last_error"] = result.get("error") or "Dawarich sync failed"
            _LOGGER.warning(
                "Dawarich sync failed for %s (%s): %s",
                self.tracker_name(tracker_id),
                tracker_id,
                state["last_error"],
            )
        await self._save()

    async def _async_backfill_tracker(self, tracker_id, cfg, state, now):
        end_ms = state.get("backfill_end")
        if not isinstance(end_ms, (int, float)):
            end_ms = int(now.timestamp() * 1000)
            start_ms = end_ms - DAWARICH_MAX_RANGE_SECONDS * 1000
            state["backfill_start"] = start_ms
            state["backfill_end"] = end_ms
            state["backfill_cursor"] = start_ms
            state["backfill_done"] = False
            await self._save()
        cursor = int(state.get("backfill_cursor") or state["backfill_start"])
        end_ms = int(end_ms)
        chunk = DAWARICH_BACKFILL_CHUNK_SECONDS * 1000
        name = self.tracker_name(tracker_id)
        while cursor < end_ms:
            if self._stopped:
                return False
            chunk_end = min(cursor + chunk, end_ms)
            start = dt_util.utc_from_timestamp(cursor / 1000)
            end = dt_util.utc_from_timestamp(chunk_end / 1000)
            result = await self._async_sync_range(
                tracker_id, cfg, start, end, retries=3
            )
            if not result["ok"]:
                state["last_error"] = result.get("error") or "Dawarich sync failed"
                await self._save()
                _LOGGER.warning(
                    "Dawarich backfill paused for %s (%s) at %s: %s",
                    name,
                    tracker_id,
                    start.isoformat(),
                    state["last_error"],
                )
                return False
            cursor = chunk_end
            state["backfill_cursor"] = cursor
            state["last_success"] = cursor / 1000
            state["last_error"] = None
            await self._save()
        state["backfill_done"] = True
        await self._save()
        return True

    async def _async_sync_range(
        self, tracker_id, cfg, start, end, retries=1
    ):
        url = cfg["url"]
        api_key = cfg["api_key"]
        start_ms = max(0, int(start.timestamp() * 1000))
        end_ms = int(end.timestamp() * 1000)
        if end_ms <= start_ms:
            return {"ok": True, "fetched": 0, "pushed": 0, "error": None}
        fetched = 0
        pushed = 0
        error = None
        tracker = self._tracker(tracker_id)
        for attempt in range(retries):
            if self._stopped:
                error = "Dawarich sync stopped"
                break
            try:
                async with self.coordinator._command_lock:
                    points = await self.client.async_get_coordinates(
                        tracker_id, start_ms, end_ms, sign=tracker.get("sign")
                    )
                locations = build_locations(points, tracker_id)
                chunk_pushed = await async_push_locations(
                    self.session, url, api_key, locations
                )
                fetched += len(points or [])
                pushed += chunk_pushed
                error = None
                break
            except DawarichAuthError:
                raise
            except Exception as err:  # noqa: BLE001 - classify and retry
                error = _safe_error(err)
                _LOGGER.debug(
                    "Dawarich sync attempt %d/%d failed for %s (%s): %s",
                    attempt + 1,
                    retries,
                    self.tracker_name(tracker_id),
                    tracker_id,
                    type(err).__name__,
                )
        return {
            "ok": error is None,
            "fetched": fetched,
            "pushed": pushed,
            "error": error,
        }

    async def async_manual_sync(self, start, end):
        """Sync an explicit UTC range for every configured tracker."""
        configs = self.device_configs
        if not self.has_config:
            raise HomeAssistantError("Dawarich sync is not configured")
        start = dt_util.as_utc(start)
        end = dt_util.as_utc(end)
        results = []
        total_fetched = 0
        total_pushed = 0
        chunk = timedelta(seconds=DAWARICH_BACKFILL_CHUNK_SECONDS)
        async with self._lock:
            for tracker in self.trackers:
                tracker_id = str(tracker["tracker_id"])
                name = self.tracker_name(tracker_id)
                cfg = configs.get(tracker_id)
                if cfg is None:
                    results.append(
                        {
                            "tracker_id": tracker_id,
                            "name": name,
                            "skipped": True,
                            "ok": True,
                            "fetched": 0,
                            "pushed": 0,
                            "error": None,
                        }
                    )
                    continue
                cursor = start
                fetched = 0
                pushed = 0
                error = None
                while cursor < end:
                    if self._stopped:
                        raise HomeAssistantError("Pawfit integration is unloading")
                    chunk_end = min(cursor + chunk, end)
                    try:
                        result = await self._async_sync_range(
                            tracker_id, cfg, cursor, chunk_end, retries=3
                        )
                    except DawarichAuthError:
                        self._auth_paused.add(tracker_id)
                        error = "Dawarich rejected the API key"
                        _LOGGER.warning(
                            "Dawarich manual sync rejected the API key for %s (%s)",
                            name,
                            tracker_id,
                        )
                        break
                    if not result["ok"]:
                        error = result.get("error") or "Dawarich sync failed"
                        break
                    fetched += result["fetched"]
                    pushed += result["pushed"]
                    cursor = chunk_end
                total_fetched += fetched
                total_pushed += pushed
                results.append(
                    {
                        "tracker_id": tracker_id,
                        "name": name,
                        "skipped": False,
                        "ok": error is None,
                        "fetched": fetched,
                        "pushed": pushed,
                        "error": error,
                    }
                )
                if error:
                    _LOGGER.warning(
                        "Dawarich manual sync failed for %s (%s): %s",
                        name,
                        tracker_id,
                        error,
                    )
        return {
            "trackers": results,
            "fetched": total_fetched,
            "pushed": total_pushed,
        }
