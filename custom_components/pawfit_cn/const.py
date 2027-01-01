# Domain constant for the Pawfit integration
DOMAIN = "pawfit_cn"

# Mainland China backend used by the 珀飞/Pawfit中文版 app (com.latsen.pawfitcn).
BASE_URL = "https://api.mypawfit.cn:9000/api/v1/"
# The CN WAF blocks any request that does not look like the Android app's OkHttp client.
USER_AGENT = "okhttp/5.0.0-alpha.14"

# Rate limiting (fork change). Location is fetched on a fixed 60 s schedule,
# and requests for an extra refresh (homeassistant.update_entity etc.) are
# ignored until 60 s have passed. MIN_FETCH_SPACING is a second, hard floor
# on any two fetches, a little under 60 s only so that the scheduler's
# rounding (up to 1 s) never makes a scheduled fetch get skipped.
UPDATE_INTERVAL_SECONDS = 60
MIN_FETCH_SPACING_SECONDS = 55
# Daily activity (steps, calories, active time) changes slowly: fetch it at
# most every 15 minutes, and again straight after midnight.
ACTIVITY_INTERVAL_SECONDS = 15 * 60
# If Pawfit stops answering, keep showing the last known data (entities stay
# available) until this long after the last good fetch.
KEEP_LAST_DATA_SECONDS = 15 * 60
# Give up on a single Pawfit request after this long.
REQUEST_TIMEOUT_SECONDS = 30
# Locate: Find mode is turned on, then off again for each tracker as soon as
# it reports a position newer than the press; give up after this long.
MODE_DURATION_SECONDS = 10 * 60
LOCATE_TIMEOUT_SECONDS = 3 * 60
# A position up to this much older than the press still counts (clock skew).
LOCATE_CLOCK_SLACK_SECONDS = 10
# A tracker's position counts as stale (attribute on the device tracker) when
# it last reported more than this long ago.
STALE_AFTER_SECONDS = 15 * 60

# --- Dawarich export (fork change) ---------------------------------------
CONF_DAWARICH_URL = "dawarich_url"
CONF_DAWARICH_API_KEY = "dawarich_api_key"
CONF_DAWARICH_DEVICES = "dawarich_devices"
CONF_DAWARICH_ENABLED = "dawarich_enabled"
SERVICE_SYNC_DAWARICH = "sync_dawarich"
# Automatic sync re-reads the last hour every 15 minutes. The overlap absorbs
# late-arriving points, failed runs and short outages; Dawarich deduplicates
# points on (lon, lat, timestamp, user).
DAWARICH_SYNC_INTERVAL_SECONDS = 15 * 60
DAWARICH_AUTO_WINDOW_SECONDS = 60 * 60
# Pawfit only serves the last 7 days of track points.
DAWARICH_MAX_RANGE_SECONDS = 7 * 24 * 60 * 60
DAWARICH_BACKFILL_CHUNK_SECONDS = 24 * 60 * 60
DAWARICH_BATCH_SIZE = 1000
DAWARICH_REQUEST_TIMEOUT_SECONDS = 30
DAWARICH_DEVICE_PREFIX = "pawfit-cn-"
DAWARICH_MANAGERS = f"{DOMAIN}_dawarich_managers"
