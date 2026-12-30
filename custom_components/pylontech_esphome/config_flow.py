"""Config flow for the Pylontech (ESPHome bridge) integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.usb import async_scan_serial_ports
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from serial.tools import list_ports
from yarl import URL

from .bridge import PylontechBridge, PylontechConnectionError
from .dashboard import async_create_dashboard, request_dashboard
from .const import (
    CONF_CELL_SENSORS,
    CONF_CONNECTION_TYPE,
    CONF_CREATE_DASHBOARD,
    CONF_ENCRYPTION_KEY,
    CONF_PROXY_NAME,
    CONF_SERIAL_PORT,
    CONF_SYNC_TIME,
    CONNECTION_RS232,
    CONNECTION_TCP,
    DEFAULT_PORT,
    DEFAULT_PROXY_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    MIN_SCAN_INTERVAL,
)
from .serial_bridge import PylontechSerialBridge

# ESPHome exposes each serial_proxy port to the `usb` integration as
# `esphome-hass://esphome/<esphome_entry_id>?port_name=<name>` (HA >= 2026.9).
ESPHOME_DOMAIN = "esphome"
ESPHOME_URL_SCHEME = "esphome-hass"
MANUAL_CHOICE = "__manual__"

STEP_MANUAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_ENCRYPTION_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.Coerce(int),
        vol.Optional(CONF_PROXY_NAME, default=DEFAULT_PROXY_NAME): str,
        vol.Optional(CONF_CREATE_DASHBOARD, default=False): bool,
    }
)

STEP_CONNECTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CONNECTION_TYPE, default=CONNECTION_TCP): SelectSelector(
            SelectSelectorConfig(
                options=[CONNECTION_TCP, CONNECTION_RS232],
                translation_key=CONF_CONNECTION_TYPE,
            )
        ),
    }
)


class PylontechConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI setup: TCP ESPHome bridge or a local RS232 port."""

    VERSION = 1

    def __init__(self) -> None:
        self._ports: dict[str, str] | None = None
        self._local_ports: dict[str, str] | None = None
        self._local_port_serials: dict[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the connection type; TCP stays the default."""
        if user_input is not None:
            if user_input[CONF_CONNECTION_TYPE] == CONNECTION_RS232:
                return await self.async_step_rs232()
            return await self.async_step_tcp()
        return self.async_show_form(
            step_id="user",
            data_schema=STEP_CONNECTION_SCHEMA,
        )

    async def async_step_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the discovered ESPHome serial ports, or fall back to manual entry."""
        if self._ports is None:
            self._ports = await self._scan_esphome_ports()
        if not self._ports:
            return await self.async_step_manual()

        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input[CONF_DEVICE]
            if choice == MANUAL_CHOICE:
                return await self.async_step_manual()
            resolved = self._resolve_esphome(choice)
            if resolved is None:
                errors["base"] = "cannot_connect"
            else:
                host, api_port, port_name = resolved
                result, error = await self._validate_and_create(
                    host,
                    api_port,
                    user_input.get(CONF_ENCRYPTION_KEY, ""),
                    port_name,
                    device_url=choice,
                    create_dashboard=user_input.get(CONF_CREATE_DASHBOARD, False),
                )
                if result is not None:
                    return result
                errors["base"] = error

        options = {**self._ports, MANUAL_CHOICE: "Enter connection details manually..."}
        return self.async_show_form(
            step_id="tcp",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DEVICE): vol.In(options),
                    vol.Optional(CONF_ENCRYPTION_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_CREATE_DASHBOARD, default=False): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter the ESP host, API encryption key and serial port name by hand."""
        errors: dict[str, str] = {}

        if user_input is not None:
            result, error = await self._validate_and_create(
                user_input[CONF_HOST],
                user_input[CONF_PORT],
                user_input[CONF_ENCRYPTION_KEY],
                user_input[CONF_PROXY_NAME],
                device_url=None,
                create_dashboard=user_input.get(CONF_CREATE_DASHBOARD, False),
            )
            if result is not None:
                return result
            errors["base"] = error

        return self.async_show_form(
            step_id="manual",
            data_schema=STEP_MANUAL_SCHEMA,
            errors=errors,
        )

    async def async_step_rs232(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a local RS232 port from the ports offered by the system."""
        if self._local_ports is None:
            self._local_ports = await self._scan_local_serial_ports()
        if not self._local_ports:
            return await self.async_step_rs232_manual()

        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input[CONF_SERIAL_PORT]
            if choice == MANUAL_CHOICE:
                return await self.async_step_rs232_manual()
            result, error = await self._validate_and_create_serial(
                choice,
                self._local_port_serials.get(choice),
                create_dashboard=user_input.get(CONF_CREATE_DASHBOARD, False),
            )
            if result is not None:
                return result
            errors["base"] = error

        options = {**self._local_ports, MANUAL_CHOICE: "Enter serial port path manually..."}
        return self.async_show_form(
            step_id="rs232",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SERIAL_PORT): vol.In(options),
                    vol.Optional(CONF_CREATE_DASHBOARD, default=False): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_rs232_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter a serial port path directly (e.g. /dev/ttyUSB0)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            serial_port = user_input[CONF_SERIAL_PORT].strip()
            result, error = await self._validate_and_create_serial(
                serial_port,
                None,
                create_dashboard=user_input.get(CONF_CREATE_DASHBOARD, False),
            )
            if result is not None:
                return result
            errors["base"] = error

        return self.async_show_form(
            step_id="rs232_manual",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SERIAL_PORT): str,
                    vol.Optional(CONF_CREATE_DASHBOARD, default=False): bool,
                }
            ),
            errors=errors,
        )

    # --- helpers ------------------------------------------------------

    async def _scan_esphome_ports(self) -> dict[str, str]:
        """Return ``{esphome-hass URL: label}`` for unclaimed ESPHome serial ports."""
        try:
            ports = await async_scan_serial_ports(self.hass)
        except Exception:  # noqa: BLE001 - `usb` not set up, scan failed, etc.
            LOGGER.debug("serial port scan unavailable", exc_info=True)
            return {}

        used = {
            entry.data.get(CONF_DEVICE)
            for entry in self._async_current_entries(include_ignore=False)
        }
        out: dict[str, str] = {}
        for port in ports:
            url = port.device
            if not url.startswith(f"{ESPHOME_URL_SCHEME}://") or url in used:
                continue
            label = port.description or port.serial_number or url
            esp = self.hass.config_entries.async_get_entry(
                URL(url).path.lstrip("/")
            )
            if esp is not None:
                label = f"{esp.title}: {label}"
            out[url] = label
        return out

    async def _scan_local_serial_ports(self) -> dict[str, str]:
        """Return ``{device path: label}`` for all local serial ports on the host."""
        out: dict[str, str] = {}
        self._local_port_serials = {}

        def add_port(
            device: str | None,
            description: str | None = None,
            serial_number: str | None = None,
        ) -> None:
            if not device or device.startswith(f"{ESPHOME_URL_SCHEME}://"):
                return
            desc = (description or "").strip()
            label = f"{desc} ({device})" if desc and desc != device else device
            out.setdefault(device, label)
            if serial_number:
                self._local_port_serials.setdefault(device, serial_number)

        # Home Assistant's USB discovery knows friendly names and serial numbers.
        try:
            ha_ports = await async_scan_serial_ports(self.hass)
        except Exception:  # noqa: BLE001 - `usb` not set up, scan failed, etc.
            LOGGER.debug("Home Assistant serial port scan unavailable", exc_info=True)
            ha_ports = []
        for port in ha_ports:
            add_port(port.device, port.description, port.serial_number)

        # Also ask the OS directly (pyserial) so every serial interface present
        # on the host is selectable, not only those registered by HA's USB scan.
        try:
            host_ports = await self.hass.async_add_executor_job(list_ports.comports)
        except Exception:  # noqa: BLE001 - OS scan failed
            LOGGER.debug("pyserial port scan failed", exc_info=True)
            host_ports = []
        for port in host_ports:
            description = getattr(port, "description", None) or getattr(
                port, "product", None
            )
            add_port(
                getattr(port, "device", None),
                description,
                getattr(port, "serial_number", None),
            )
        return out

    def _resolve_esphome(
        self, url: str
    ) -> tuple[str, int, str] | None:
        """Turn an ``esphome-hass://`` URL into (host, api port, port name)."""
        parsed = URL(url)
        entry_id = parsed.path.lstrip("/")
        port_name = parsed.query.get("port_name")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != ESPHOME_DOMAIN or not port_name:
            return None
        return (
            entry.data[CONF_HOST],
            entry.data.get(CONF_PORT, DEFAULT_PORT),
            port_name,
        )

    async def _validate_and_create(
        self,
        host: str,
        api_port: int,
        encryption_key: str | None,
        proxy_name: str,
        *,
        device_url: str | None,
        create_dashboard: bool = False,
    ) -> tuple[ConfigFlowResult | None, str]:
        """Open the bridge once to check it, then create the entry.

        Returns ``(entry_result, "")`` on success or ``(None, error_key)``.
        Raises ``AbortFlow`` if the ESP is already configured.
        """
        bridge = PylontechBridge(host, api_port, encryption_key or "", proxy_name)
        device_info = None
        try:
            await bridge.async_start()
            device_info = bridge.esphome_device_info
        except PylontechConnectionError:
            return None, "cannot_connect"
        except Exception:  # noqa: BLE001
            LOGGER.exception("Unexpected error validating Pylontech bridge")
            return None, "unknown"
        finally:
            await bridge.async_stop()

        mac = getattr(device_info, "mac_address", None)
        if mac:
            await self.async_set_unique_id(format_mac(mac))
            self._abort_if_unique_id_configured()
        else:
            self._async_abort_entries_match({CONF_HOST: host})

        data: dict[str, Any] = {
            CONF_CONNECTION_TYPE: CONNECTION_TCP,
            CONF_HOST: host,
            CONF_PORT: api_port,
            CONF_ENCRYPTION_KEY: encryption_key or "",
            CONF_PROXY_NAME: proxy_name,
        }
        if device_url is not None:
            data[CONF_DEVICE] = device_url
        if create_dashboard:
            # built in async_setup_entry, once the entities exist
            request_dashboard(self.hass, host)
        return (
            self.async_create_entry(title=f"Pylontech ({host})", data=data),
            "",
        )

    async def _validate_and_create_serial(
        self,
        serial_port: str,
        serial_number: str | None,
        *,
        create_dashboard: bool = False,
    ) -> tuple[ConfigFlowResult | None, str]:
        """Open the local serial port once to check it, then create the entry."""
        if not serial_port:
            return None, "cannot_connect"
        bridge = PylontechSerialBridge(serial_port)
        try:
            await bridge.async_start()
        except PylontechConnectionError:
            return None, "cannot_connect"
        except Exception:  # noqa: BLE001
            LOGGER.exception("Unexpected error validating Pylontech RS232 port")
            return None, "unknown"
        finally:
            await bridge.async_stop()

        unique_part = (serial_number or "").strip() or serial_port
        await self.async_set_unique_id(f"rs232:{unique_part}")
        self._abort_if_unique_id_configured()
        self._async_abort_entries_match({CONF_SERIAL_PORT: serial_port})

        data: dict[str, Any] = {
            CONF_CONNECTION_TYPE: CONNECTION_RS232,
            CONF_SERIAL_PORT: serial_port,
        }
        if create_dashboard:
            request_dashboard(self.hass, serial_port)
        return (
            self.async_create_entry(title=f"Pylontech ({serial_port})", data=data),
            "",
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> PylontechOptionsFlow:
        return PylontechOptionsFlow()


class PylontechOptionsFlow(OptionsFlow):
    """Adjust the poll interval, per-cell sensors and clock sync; (re)build the dashboard."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            if user_input.pop(CONF_CREATE_DASHBOARD, False):
                # The entities already exist, and saving unchanged options does
                # not reload the entry, so build it right away.
                self.hass.async_create_task(
                    async_create_dashboard(self.hass, self.config_entry)
                )
            return self.async_create_entry(data=user_input)

        opts = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default=opts.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                    ): vol.All(
                        vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=3600)
                    ),
                    vol.Optional(
                        CONF_CELL_SENSORS,
                        default=opts.get(CONF_CELL_SENSORS, False),
                    ): bool,
                    vol.Optional(
                        CONF_SYNC_TIME,
                        default=opts.get(CONF_SYNC_TIME, False),
                    ): bool,
                    vol.Optional(CONF_CREATE_DASHBOARD, default=False): bool,
                }
            ),
        )
