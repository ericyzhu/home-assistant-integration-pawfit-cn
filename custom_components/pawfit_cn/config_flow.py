"""UI setup and credential recovery for Pawfit accounts."""

import logging
import uuid

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DAWARICH_API_KEY,
    CONF_DAWARICH_DEVICES,
    CONF_DAWARICH_ENABLED,
    CONF_DAWARICH_URL,
    DOMAIN,
)
from .dawarich import (
    DawarichAuthError,
    DawarichConnectError,
    DawarichError,
    DawarichInvalidUrlError,
    async_validate_dawarich,
)
from .pawfit_api import PawfitApiClient
from .exceptions import PawfitAuthenticationError, PawfitConnectionError, PawfitError


_LOGGER = logging.getLogger(__name__)


class PawfitConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PawfitOptionsFlow()

    async def _login(self, user_input):
        self._validated_client = None
        client = PawfitApiClient(
            user_input["username"],
            user_input["password"],
            async_get_clientsession(self.hass),
            now_fn=dt_util.now,
            auth_context=(
                "reauth_validation"
                if self.context.get("source") == config_entries.SOURCE_REAUTH
                else "setup_validation"
            ),
        )
        login = await client.async_login()
        self._validated_client = client
        return login

    def _handoff_client(self, user_input, account_id):
        """Pass a validated session to setup once, without persisting its token."""
        client = getattr(self, "_validated_client", None)
        if client is not None:
            _LOGGER.info(
                "Pawfit diagnostic: stage=session_handoff outcome=stored client=%s version=0.5.3",
                client.diagnostic_id,
            )
            self.hass.data[f"{DOMAIN}_pending_client"] = (
                dict(user_input),
                account_id,
                client,
            )
            self._validated_client = None

    async def async_step_user(self, user_input=None):
        return await self._credentials(user_input, False)

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        return await self._credentials(user_input, True)

    async def _credentials(self, user_input, reauth):
        errors = {}
        if user_input is not None:
            try:
                login = await self._login(user_input)
            except PawfitAuthenticationError:
                errors["base"] = "invalid_auth"
            except PawfitConnectionError:
                errors["base"] = "cannot_connect"
            except PawfitError:
                errors["base"] = "invalid_response"
            else:
                account_id = str(login["userId"])
                if reauth:
                    entry = self._get_reauth_entry()
                    previous = entry.unique_id or entry.data.get("userId")
                    if previous is not None and str(previous) != account_id:
                        errors["base"] = "wrong_account"
                    else:
                        self._handoff_client(user_input, account_id)
                        return self.async_update_reload_and_abort(
                            entry,
                            data_updates={**user_input, "userId": account_id},
                            reason="reauth_successful",
                        )
                else:
                    await self.async_set_unique_id(account_id)
                    self._abort_if_unique_id_configured()
                    if any(
                        e.data.get("username", "").strip().casefold()
                        == user_input["username"].strip().casefold()
                        for e in self._async_current_entries()
                    ):
                        return self.async_abort(reason="already_configured")
                    self._handoff_client(user_input, account_id)
                    translations = await async_get_translations(
                        self.hass, self.hass.config.language, "config", {DOMAIN}
                    )
                    title = (
                        translations.get(f"component.{DOMAIN}.config.title")
                        or "Pawfit Account"
                    )
                    return self.async_create_entry(
                        title=title,
                        data={**user_input, "userId": account_id},
                    )
        default_user = (
            self._get_reauth_entry().data.get("username", "") if reauth else ""
        )
        return self.async_show_form(
            step_id="reauth_confirm" if reauth else "user",
            data_schema=vol.Schema(
                {
                    vol.Required("username", default=default_user): str,
                    vol.Required("password"): str,
                }
            ),
            errors=errors,
        )


class PawfitOptionsFlow(config_entries.OptionsFlow):
    """Configure the optional per-device Dawarich export."""

    def __init__(self):
        self._tracker_id = None

    def _coordinator(self):
        return (self.hass.data.get(DOMAIN) or {}).get(self.config_entry.entry_id)

    def _trackers(self):
        coordinator = self._coordinator()
        if coordinator is None:
            return []
        return list(coordinator.trackers)

    def _devices(self):
        raw = (self.config_entry.options or {}).get(CONF_DAWARICH_DEVICES)
        return dict(raw) if isinstance(raw, dict) else {}

    def _save_options(self, devices):
        options = dict(self.config_entry.options or {})
        options.pop(CONF_DAWARICH_URL, None)
        options.pop(CONF_DAWARICH_API_KEY, None)
        options[CONF_DAWARICH_DEVICES] = devices
        return self.async_create_entry(data=options)

    async def _device_label(self, tracker, devices):
        translations = await async_get_translations(
            self.hass,
            self.hass.config.language,
            "options",
            {DOMAIN},
        )
        configured = (
            translations.get(f"component.{DOMAIN}.options.device.configured")
            or "Configured"
        )
        unconfigured = (
            translations.get(f"component.{DOMAIN}.options.device.unconfigured")
            or "Not configured"
        )
        tid = str(tracker["tracker_id"])
        name = tracker.get("name") or tid
        status = configured if tid in devices else unconfigured
        return f"{name} ({tid}) — {status}"

    async def async_step_init(self, user_input=None):
        trackers = self._trackers()
        if not trackers:
            return self.async_abort(reason="no_devices")
        if user_input is not None:
            self._tracker_id = str(user_input["tracker_id"])
            return await self.async_step_tracker()
        devices = self._devices()
        choices = {}
        for tracker in trackers:
            tid = str(tracker["tracker_id"])
            choices[tid] = await self._device_label(tracker, devices)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("tracker_id"): vol.In(choices),
                }
            ),
        )

    async def async_step_tracker(self, user_input=None):
        if self._tracker_id is None:
            return await self.async_step_init()
        trackers = self._trackers()
        tracker = next(
            (
                item
                for item in trackers
                if str(item["tracker_id"]) == self._tracker_id
            ),
            None,
        )
        if tracker is None:
            self._tracker_id = None
            return await self.async_step_init()
        devices = self._devices()
        current = devices.get(self._tracker_id)
        if not isinstance(current, dict):
            current = {}
        current_url = current.get("url", "")
        current_key = (current.get("api_key") or "").strip()
        errors = {}
        if user_input is not None:
            enabled = bool(user_input.get(CONF_DAWARICH_ENABLED, True))
            url = (user_input.get(CONF_DAWARICH_URL) or "").strip()
            key = (user_input.get(CONF_DAWARICH_API_KEY) or "").strip()
            if not enabled:
                devices.pop(self._tracker_id, None)
                return self._save_options(devices)
            effective_key = key or current_key
            if not url or not effective_key:
                errors["base"] = "incomplete"
            else:
                try:
                    base = await async_validate_dawarich(
                        async_get_clientsession(self.hass), url, effective_key
                    )
                except DawarichInvalidUrlError:
                    errors["base"] = "invalid_url"
                except DawarichAuthError:
                    errors["base"] = "invalid_auth"
                except DawarichConnectError:
                    errors["base"] = "cannot_connect"
                except DawarichError:
                    errors["base"] = "invalid_response"
                else:
                    unchanged = (
                        current.get("url") == base
                        and current_key == effective_key
                        and current.get("config_id")
                    )
                    config_id = (
                        current["config_id"]
                        if unchanged
                        else uuid.uuid4().hex
                    )
                    devices[self._tracker_id] = {
                        "url": base,
                        "api_key": effective_key,
                        "config_id": config_id,
                    }
                    return self._save_options(devices)
            current_url = url
        tid = str(tracker["tracker_id"])
        name = tracker.get("name") or tid
        return self.async_show_form(
            step_id="tracker",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_DAWARICH_URL, default=current_url): str,
                    vol.Optional(CONF_DAWARICH_API_KEY, default=""): str,
                    vol.Optional(CONF_DAWARICH_ENABLED, default=True): bool,
                }
            ),
            errors=errors,
            description_placeholders={"device": f"{name} ({tid})"},
        )
