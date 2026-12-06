import asyncio
import logging
from datetime import timedelta
from time import monotonic

from aiohttp import ClientError, ClientResponseError, ClientTimeout
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .commands import CommandQueue, GRACE_SECONDS

DOMAIN = "magiqtouch_modbus"
_LOGGER = logging.getLogger(__name__)
_TIMEOUT = ClientTimeout(total=20, connect=5, sock_read=15)


class MTMODCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, config_entry):
        super().__init__(hass, logger=_LOGGER, name="MTMOD Coordinator",
                         update_method=self._async_update,
                         update_interval=timedelta(seconds=5))
        self.entry = config_entry
        self.url = config_entry.data["HVAC URL"]
        self.session = aiohttp_client.async_get_clientsession(hass)
        self.lastresult = None
        self.wall_control_requested = False
        self.commands = CommandQueue()
        self._io_lock = asyncio.Lock()
        self._last_success = None
        self._next_attempt = 0
        self._outage_warned = False
        self._connected = False
        self._last_error = None
        self._command_problem = None

    @property
    def status_attributes(self):
        age = None if self._last_success is None else int(monotonic() - self._last_success)
        attributes = {
            "controller_connection": "connected" if self._connected else "reconnecting",
            "status_age_seconds": age,
            "pending_commands": [item.payload for item in self.commands.pending.values()],
            "command_status": "waiting_for_wall_control_release" if (
                self.commands.pending and self.lastresult
                and self.lastresult.get("controller_protocol") == "magiqcool"
                and not self.lastresult.get("magiqcool_override")
                and "override" not in self.commands.pending
            ) else "pending" if self.commands.pending else self._command_problem or (
                "confirmed" if self._connected else "last_known"),
            "last_communication_error": self._last_error,
        }
        # Keep requested mode separate from physical feedback for learning.
        for source, target in {
            "magiqcool_preparing": "controller_preparing",
            "magiqcool_cooling_active": "controller_cooling_active",
            "magiqcool_operating_state": "controller_operating_state",
            "hvac_link_healthy": "hvac_link_healthy",
        }.items():
            if isinstance(self.lastresult, dict) and source in self.lastresult:
                attributes[target] = self.lastresult[source]
        return attributes

    async def async_queue_commands(self, *payloads):
        data = self.lastresult
        if not data:
            raise HomeAssistantError("Wait for the first controller status before sending commands")
        if data.get("controller_protocol") == "magiqcool" and (
            self.wall_control_requested or (
                not data.get("magiqcool_override") and "override" not in self.commands.pending
            )
        ):
            raise HomeAssistantError("Select Home Assistant control first")
        self.commands.put(payloads, monotonic())
        self._command_problem = None
        self.async_update_listeners()
        self.hass.async_create_task(self.async_request_refresh())

    async def async_queue_control_source(self, home_assistant):
        # Local wall selection cancels climate intents even while offline.
        was_wall = self.wall_control_requested
        self.wall_control_requested = not home_assistant
        if not home_assistant:
            self.commands.pending.clear()
            self.commands.generation += 1
        elif not was_wall and self.lastresult and self.lastresult.get("magiqcool_override"):
            return
        self.commands.put(["override=on" if home_assistant else "override=off"], monotonic())
        self._command_problem = None
        self.async_update_listeners()
        self.hass.async_create_task(self.async_request_refresh())

    async def _post(self, payload):
        async with self.session.post(
            self.url.rstrip("/") + "/command", data=payload,
            headers={"Content-Type": "text/plain"}, timeout=_TIMEOUT,
        ) as response:
            response.raise_for_status()
            await response.read()

    def _cached_status(self):
        if self._last_success is None:
            return None
        if monotonic() - self._last_success < GRACE_SECONDS:
            return self.lastresult
        if not self._outage_warned:
            _LOGGER.warning("HVAC controller has not responded for ten minutes; last error: %s",
                            self._last_error)
            self._outage_warned = True
        return None

    async def _async_update(self):
        async with self._io_lock:
            expired = self.commands.expire(monotonic())
            if expired:
                self._command_problem = "expired"
                _LOGGER.warning("HVAC pending commands expired after ten minutes: %s", expired)
            if monotonic() < self._next_attempt:
                return self._cached_status()
            try:
                async with self.session.get(self.url, timeout=_TIMEOUT) as response:
                    response.raise_for_status()
                    result = await response.json(content_type=None)
                    if not isinstance(result, dict) or "system_mode" not in result:
                        raise ValueError("Invalid HVAC status response")
                if self._outage_warned:
                    _LOGGER.info("HVAC controller communication restored")
                self.lastresult = result
                self._last_success = monotonic()
                self._connected = True
                self._outage_warned = False
                self._last_error = None
                self.commands.confirm(result)
            except (ClientError, asyncio.TimeoutError, ValueError) as ex:
                self._connected = False
                self._last_error = str(ex) or type(ex).__name__
                self._next_attempt = monotonic() + 15
                _LOGGER.debug("HVAC temporarily unreachable; retrying: %s", ex)
                return self._cached_status()

            try:
                generation = self.commands.generation
                for key, command in self.commands.ordered():
                    if self.commands.pending.get(key) is not command:
                        continue
                    if monotonic() >= command.expires:
                        continue
                    if key != "override" and result.get("controller_protocol") == "magiqcool":
                        if self.wall_control_requested or not result.get("magiqcool_override"):
                            break
                    try:
                        await self._post(command.payload)
                    except ClientResponseError as ex:
                        # 409 includes temporarily stale plant feedback.
                        if 400 <= ex.status < 500 and ex.status not in (408, 409, 429):
                            if self.commands.pending.get(key) is command:
                                del self.commands.pending[key]
                            self._command_problem = "rejected"
                            _LOGGER.warning("HVAC rejected %s: HTTP %s", key, ex.status)
                        raise
                    # A later status poll, not HTTP 200, confirms each intent.
                    if key == "override" or generation != self.commands.generation:
                        break
                if (result.get("ha_heartbeat_supported") and result.get("magiqcool_override")
                        and not self.wall_control_requested):
                    await self._post("heartbeat=ha")
                self._next_attempt = 0
            except (ClientError, asyncio.TimeoutError) as ex:
                self._last_error = str(ex) or type(ex).__name__
                self._next_attempt = monotonic() + 15
                _LOGGER.debug("HVAC command pending; retrying: %s", ex)
            return self.lastresult
