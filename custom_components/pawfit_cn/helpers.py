"""Validate the tracker encodings before exposing them to HA."""

import math
import time

from .const import MODE_DURATION_SECONDS


def battery_code(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return int(number) if math.isfinite(number) and number.is_integer() else None
    except (ValueError, TypeError, OverflowError):
        return None


def battery_level(value, model):
    value = battery_code(value)
    if value is None:
        return None
    if model == "TR2A":
        return round(value / 3 * 100) if 0 <= value <= 3 else None
    return abs(value) if -100 <= value <= 100 else None


def charging(value, model):
    value = battery_code(value)
    if (
        value is None
        or (model == "TR2A" and value < 0)
        or (model != "TR2A" and abs(value) > 100)
    ):
        return None
    return value > 4 if model == "TR2A" else value < 0


def mode_remaining(timer_ms):
    """Remaining seconds in a valid ten-minute mode; malformed/future clocks are off."""
    if isinstance(timer_ms, bool):
        return 0
    try:
        elapsed = time.time() - float(timer_ms) / 1000
        return (
            MODE_DURATION_SECONDS - elapsed
            if math.isfinite(elapsed) and 0 <= elapsed < MODE_DURATION_SECONDS
            else 0
        )
    except (TypeError, ValueError, OverflowError):
        return 0


# --- Coordinate systems ---------------------------------------------------
# The CN backend (api.mypawfit.cn, used by the 珀飞 app with AMap) reports
# GCJ-02 coordinates. Home Assistant (and its map, OSM or ha_cnmaps with
# 纠偏 on) works in WGS-84, so the fix has to be converted back.
_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


def _out_of_china(lat, lng):
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _gcj_dlat(x, y):
    ret = (
        -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    )
    ret += (
        (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi))
        * 2.0
        / 3.0
    )
    ret += (
        (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    )
    ret += (
        (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0))
        * 2.0
        / 3.0
    )
    return ret


def _gcj_dlng(x, y):
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (
        (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi))
        * 2.0
        / 3.0
    )
    ret += (
        (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    )
    ret += (
        (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi))
        * 2.0
        / 3.0
    )
    return ret


def wgs84_to_gcj02(lat, lng):
    """WGS-84 -> GCJ-02 (China only; elsewhere unchanged)."""
    if _out_of_china(lat, lng):
        return lat, lng
    dlat = _gcj_dlat(lng - 105.0, lat - 35.0)
    dlng = _gcj_dlng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = 1 - _GCJ_EE * math.sin(radlat) ** 2
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / (((_GCJ_A * (1 - _GCJ_EE)) / (magic * sqrtmagic)) * math.pi)
    dlng = (dlng * 180.0) / ((_GCJ_A / sqrtmagic) * math.cos(radlat) * math.pi)
    return lat + dlat, lng + dlng


def gcj02_to_wgs84(lat, lng):
    """GCJ-02 -> WGS-84 by fixed-point iteration (sub-metre accuracy)."""
    if _out_of_china(lat, lng):
        return lat, lng
    w_lat, w_lng = lat, lng
    for _ in range(4):
        g_lat, g_lng = wgs84_to_gcj02(w_lat, w_lng)
        w_lat += lat - g_lat
        w_lng += lng - g_lng
    return w_lat, w_lng
