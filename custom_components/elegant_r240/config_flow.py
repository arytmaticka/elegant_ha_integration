"""Config flow for Elegant LED Controller integration."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithConfigEntry,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_PIN,
    CONF_DEBOUNCE_ENABLED,
    CONF_EXTERNAL_CHANGE_DEBOUNCE,
    CONF_POLL_ENABLED,
    CONF_POLL_INTERVAL,
    CONF_TIME_SYNC_ENABLED,
    CONF_TIME_SYNC_THRESHOLD,
    DEFAULT_DEBOUNCE_ENABLED,
    DEFAULT_EXTERNAL_CHANGE_DEBOUNCE,
    DEFAULT_HOST,
    DEFAULT_POLL_ENABLED,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_TIME_SYNC_ENABLED,
    DEFAULT_TIME_SYNC_THRESHOLD,
    DOMAIN,
    EXTERNAL_CHANGE_DEBOUNCE_STEP,
    MAX_EXTERNAL_CHANGE_DEBOUNCE,
    MAX_POLL_INTERVAL,
    MAX_TIME_SYNC_THRESHOLD,
    MIN_EXTERNAL_CHANGE_DEBOUNCE,
    MIN_POLL_INTERVAL,
    MIN_TIME_SYNC_THRESHOLD,
)
from .coordinator import ElegantApiClient, ElegantAuthError

_LOGGER = logging.getLogger(__name__)

ZEROCONF_API_PATH = "/zeroconfig"
ZEROCONF_API_TIMEOUT = 10


def _text_value(value: Any) -> str:
    """Return a normalized text value from a Zeroconf/API field."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="ignore").strip()
    return str(value).strip()


def _zeroconfig_identity(info: Any) -> tuple[str, str]:
    """Read both the flat API and the firmware 217+ response."""
    if not isinstance(info, dict) or info.get("err"):
        return "", ""
    data = info.get("results", info)
    if not isinstance(data, dict):
        return "", ""
    return _text_value(data.get("id")), _text_value(
        data.get("serial_number") or data.get("sn")
    )


def _last_four_chars(value: Any) -> str:
    """Return the last four characters from a serial-like value."""
    return _text_value(value)[-4:]


def _controller_label(
    serial: Any = None,
    fallback_id: Any = None,
    default: str = "Elegant",
) -> str:
    """Return the short label shown next to an Elegant controller."""
    suffix = _last_four_chars(serial) or _last_four_chars(fallback_id)
    return f"Elegant-{suffix}" if suffix else default


STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
    }
)


class ElegantConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Elegant LED Controller."""

    VERSION = 1
    
    def __init__(self) -> None:
        """Initialize."""
        self._host: str = ""
        self._port: int | None = None
        self._name: str = ""
        self._device_id: str = ""
        self._reauth_entry: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return ElegantOptionsFlow(config_entry)

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle discovery via Zeroconf (mDNS)."""
        host = discovery_info.host.rstrip(".")
        port = discovery_info.port
        properties = discovery_info.properties

        _LOGGER.debug(
            "Zeroconf discovered device: host=%s port=%s properties=%s",
            host,
            port,
            properties,
        )

        device_id = _text_value(properties.get("id"))
        serial = _text_value(properties.get("sn"))
        # Elegant firmware advertises the decimal serial as the TXT id.
        if not serial and device_id.isdecimal():
            serial = device_id

        if not device_id or not serial:
            _LOGGER.debug(
                "Missing 'id' or 'sn' in TXT records for %s, fetching from HTTP API",
                host,
            )
            try:
                session = async_get_clientsession(self.hass)
                async with session.get(
                    f"http://{host}{ZEROCONF_API_PATH}",
                    timeout=aiohttp.ClientTimeout(total=ZEROCONF_API_TIMEOUT),
                ) as resp:
                    resp.raise_for_status()
                    api_id, api_serial = _zeroconfig_identity(await resp.json())
                    device_id = device_id or api_id
                    serial = serial or api_serial
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                _LOGGER.debug(
                    "Failed to fetch Zeroconf details from %s%s: %s",
                    host,
                    ZEROCONF_API_PATH,
                    err,
                )

        if not device_id or not serial:
            client = ElegantApiClient(self.hass, host)
            try:
                await client.connect()
                settings = await client.get_user_settings()
            except (ConnectionError, TimeoutError, OSError) as err:
                _LOGGER.debug("Failed to fetch serial from %s: %s", host, err)
            else:
                serial = serial or _text_value(settings.get("sn"))
                if not device_id:
                    device_id = (
                        _text_value(settings.get("mac")).replace(":", "").lower()
                    )
            finally:
                await client.disconnect()

        if not device_id:
            _LOGGER.error("Could not determine device ID for %s", host)
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})

        # Zamiast od razu tworzyć wpis, zapisz dane i pokaż formularz potwierdzenia
        self._host = host
        self._port = port
        self._name = _controller_label(serial, device_id, discovery_info.name)
        self._device_id = device_id
        self.context["title_placeholders"] = {"name": self._name}

        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm zeroconf discovery."""
        if user_input is not None:
            return await self._validate_controller("zeroconf_confirm")

        self._set_confirm_only()
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                "name": self._name,
                "host": self._host,
            },
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            self._host = user_input[CONF_HOST]
            return await self._validate_controller("user")
        return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Request a replacement PIN without deleting the existing entry."""
        self._reauth_entry = self._get_reauth_entry()
        self._host = self._reauth_entry.data[CONF_HOST]
        self.context["title_placeholders"] = {"name": self._reauth_entry.title}
        return await self.async_step_pin()

    async def async_step_pin(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Keep leading zeroes and never prefill a rejected PIN."""
        if user_input is None:
            return self._pin_form()
        pin = user_input.get(CONF_PIN)
        if not (isinstance(pin, str) and len(pin) == 4 and pin.isascii() and pin.isdigit()):
            return self._pin_form("invalid_pin_format")
        return await self._validate_controller("pin", pin)

    def _pin_form(self, error: str | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="pin",
            data_schema=vol.Schema({
                vol.Required(CONF_PIN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                )
            }),
            description_placeholders={"host": self._host},
            errors={"base": error} if error else {},
        )

    async def _validate_controller(
        self, step: str, pin: str | None = None
    ) -> ConfigFlowResult:
        client = ElegantApiClient(self.hass, self._host)
        try:
            await client.connect()
            settings = await client.session_settings(pin)
        except ElegantAuthError:
            return self._pin_form("invalid_pin" if pin else None)
        except (ConnectionError, TimeoutError, OSError) as err:
            _LOGGER.warning("Cannot connect to %s: %s", self._host, err)
            if step == "pin":
                return self._pin_form("cannot_connect")
            if step == "zeroconf_confirm":
                return self.async_abort(reason="cannot_connect")
            return self.async_show_form(
                step_id="user", data_schema=STEP_USER_DATA_SCHEMA,
                errors={"base": "cannot_connect"},
            )
        finally:
            await client.disconnect()

        mac = _text_value(settings["mac"]).replace(":", "").lower()
        serial = _text_value(settings.get("sn"))
        if self._reauth_entry is not None:
            entry = self._reauth_entry
            if entry.unique_id and entry.unique_id not in (serial, mac):
                return self.async_abort(reason="wrong_device")
            return self.async_update_reload_and_abort(
                entry, data_updates={CONF_PIN: pin}, reason="reauth_successful"
            )

        data: dict[str, Any] = {CONF_HOST: self._host}
        if pin:
            data[CONF_PIN] = pin
        if self._device_id:
            data[CONF_PORT] = self._port
        else:
            existing = {entry.unique_id for entry in self._async_current_entries()}
            use_serial = (
                serial.isdecimal() and bool(serial.strip("0")) and mac not in existing
            )
            await self.async_set_unique_id(serial if use_serial else mac)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._name or _controller_label(serial, default=f"Elegant {self._host}"),
            data=data,
        )


class ElegantOptionsFlow(OptionsFlowWithConfigEntry):
    """Handle options for Elegant LED Controller."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            # Store enabled flags; if disabled, keep the numeric value but it
            # won't be used by the coordinator (coordinator checks *_enabled).
            return self.async_create_entry(title="", data=user_input)

        # Current values (with backwards compat for old "0 = disabled" format)
        cur_ts_enabled = self.options.get(
            CONF_TIME_SYNC_ENABLED, DEFAULT_TIME_SYNC_ENABLED
        )
        cur_ts_value = self.options.get(
            CONF_TIME_SYNC_THRESHOLD, DEFAULT_TIME_SYNC_THRESHOLD
        )
        # Backwards compat: old config stored 0 as "disabled"
        if isinstance(cur_ts_value, (int, float)) and cur_ts_value == 0:
            cur_ts_enabled = False
            cur_ts_value = DEFAULT_TIME_SYNC_THRESHOLD

        cur_poll_enabled = self.options.get(
            CONF_POLL_ENABLED, DEFAULT_POLL_ENABLED
        )
        cur_poll_value = self.options.get(
            CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL
        )
        if isinstance(cur_poll_value, (int, float)) and cur_poll_value == 0:
            cur_poll_enabled = False
            cur_poll_value = DEFAULT_POLL_INTERVAL

        cur_deb_enabled = self.options.get(
            CONF_DEBOUNCE_ENABLED, DEFAULT_DEBOUNCE_ENABLED
        )
        cur_deb_value = self.options.get(
            CONF_EXTERNAL_CHANGE_DEBOUNCE, DEFAULT_EXTERNAL_CHANGE_DEBOUNCE
        )
        if isinstance(cur_deb_value, (int, float)) and cur_deb_value == 0:
            cur_deb_enabled = False
            cur_deb_value = DEFAULT_EXTERNAL_CHANGE_DEBOUNCE

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TIME_SYNC_ENABLED,
                        default=cur_ts_enabled,
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_TIME_SYNC_THRESHOLD,
                        default=cur_ts_value,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_TIME_SYNC_THRESHOLD,
                            max=MAX_TIME_SYNC_THRESHOLD,
                            step=1,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_POLL_ENABLED,
                        default=cur_poll_enabled,
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_POLL_INTERVAL,
                        default=cur_poll_value,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_POLL_INTERVAL,
                            max=MAX_POLL_INTERVAL,
                            step=1,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_DEBOUNCE_ENABLED,
                        default=cur_deb_enabled,
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_EXTERNAL_CHANGE_DEBOUNCE,
                        default=cur_deb_value,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_EXTERNAL_CHANGE_DEBOUNCE,
                            max=MAX_EXTERNAL_CHANGE_DEBOUNCE,
                            step=EXTERNAL_CHANGE_DEBOUNCE_STEP,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )
