"""Run with python3 -m unittest discover -s tests -v (no HA install needed)."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
import aiohttp  # Keep one ClientTimeout class across the temporary HA stubs.

ROOT = Path(__file__).resolve().parents[1] / "custom_components/magiqtouch_modbus"


def load(name):
    spec = importlib.util.spec_from_file_location("hvac_test." + name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sys.modules["hvac_test"] = types.ModuleType("hvac_test")
commands = load("commands")


class BaseCoordinator:
    def __init__(self, hass, **kwargs):
        self.hass = hass
        self.data = None

    def async_update_listeners(self):
        pass

    async def async_request_refresh(self):
        pass


class HAError(Exception):
    pass


stubs = {
    "homeassistant": types.ModuleType("homeassistant"),
    "homeassistant.helpers": types.ModuleType("homeassistant.helpers"),
    "homeassistant.helpers.aiohttp_client": types.SimpleNamespace(
        async_get_clientsession=lambda hass: hass.session),
    "homeassistant.helpers.update_coordinator": types.SimpleNamespace(
        DataUpdateCoordinator=BaseCoordinator),
    "homeassistant.exceptions": types.SimpleNamespace(HomeAssistantError=HAError),
}
with patch.dict(sys.modules, stubs):
    coordinator = load("coordinator")


class Response:
    def __init__(self, data=None, error=None):
        self.data, self.error = data, error

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    async def json(self, **kwargs):
        return dict(self.data)

    async def read(self):
        return b"OK"


class Session:
    def __init__(self):
        self.status = {"system_mode": 0, "controller_protocol": "magiqcool",
                       "magiqcool_override": True, "magiqcool_requested_power": False,
                       "magiqcool_requested_fan_speed": 0, "ha_heartbeat_supported": True}
        self.get_error = None
        self.post_error = None
        self.sent = []

    def get(self, *args, **kwargs):
        return Response(self.status, self.get_error)

    def post(self, *args, data, **kwargs):
        self.sent.append(data)
        return Response(error=self.post_error)


class Hass:
    def __init__(self):
        self.session = Session()

    def async_create_task(self, coroutine):
        # Tests explicitly drive polling to control time and network outcomes.
        coroutine.close()


class QueueTests(unittest.TestCase):
    def test_latest_value_and_fixed_expiry(self):
        q = commands.CommandQueue()
        q.put(["mode=2", "power=on", "fanspeed=5"], 0)
        q.put(["fanspeed=5"], 500)
        self.assertEqual(q.pending["fanspeed"].expires, 600)
        q.put(["fanspeed=7"], 501)
        self.assertEqual(len(q.pending), 3)
        self.assertEqual([x.payload for _, x in q.ordered()], ["mode=2", "fanspeed=7", "power=on"])
        self.assertEqual(q.expire(600), ["mode", "power"])
        self.assertEqual(q.pending["fanspeed"].payload, "fanspeed=7")

    def test_power_uses_requested_state_not_ambiguous_system_power(self):
        self.assertFalse(commands.matches("power=on", {
            "controller_protocol": "magiqcool", "system_power": 1,
            "magiqcool_requested_power": False}))


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 1000
        self.clock = patch.object(coordinator, "monotonic", lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.hass = Hass()
        self.c = coordinator.MTMODCoordinator(self.hass, types.SimpleNamespace(data={"HVAC URL": "http://test"}))
        await self.c._async_update()
        self.hass.session.sent.clear()

    async def test_physical_cooling_feedback_is_separate_from_requested_mode(self):
        self.c.lastresult.update(magiqcool_preparing=True, magiqcool_cooling_active=False,
                                 magiqcool_operating_state=2, hvac_link_healthy=True)
        attrs = self.c.status_attributes
        self.assertTrue(attrs['controller_preparing'])
        self.assertFalse(attrs['controller_cooling_active'])
        self.assertTrue(attrs['hvac_link_healthy'])
        self.assertEqual(attrs['controller_operating_state'], 2)

    async def test_offline_ten_minute_grace_then_recovery(self):
        self.hass.session.get_error = asyncio.TimeoutError()
        self.now += 1
        self.assertIsNotNone(await self.c._async_update())
        await self.c.async_queue_commands("mode=2", "fanspeed=5", "power=on")
        self.now += 599
        self.assertIsNone(await self.c._async_update())
        self.hass.session.get_error = None
        self.now += 16
        self.assertIsNotNone(await self.c._async_update())
        self.assertTrue(self.c._connected)

    async def test_lost_ack_retries_and_only_status_confirms(self):
        await self.c.async_queue_commands("mode=2", "fanspeed=5", "power=on")
        self.hass.session.post_error = asyncio.TimeoutError()
        await self.c._async_update()
        self.assertEqual(len(self.c.commands.pending), 3)
        self.hass.session.post_error = None
        self.now += 16
        await self.c._async_update()
        self.assertEqual(self.hass.session.sent[-4:], ["mode=2", "fanspeed=5", "power=on", "heartbeat=ha"])
        self.assertEqual(len(self.c.commands.pending), 3)
        self.hass.session.status.update(system_mode=2, magiqcool_requested_fan_speed=5,
                                        magiqcool_requested_power=True)
        await self.c._async_update()
        self.assertFalse(self.c.commands.pending)

    async def test_wall_selection_cancels_queue_and_blocks_climate(self):
        await self.c.async_queue_commands("mode=2", "power=on")
        await self.c.async_queue_control_source(False)
        self.assertEqual(list(self.c.commands.pending), ["override"])
        with self.assertRaises(HAError):
            await self.c.async_queue_commands("power=on")
        await self.c._async_update()
        self.assertEqual(self.hass.session.sent, ["override=off"])

    async def test_firmware_wall_fallback_is_not_silently_reclaimed(self):
        await self.c.async_queue_commands("power=on")
        self.hass.session.status["magiqcool_override"] = False
        await self.c._async_update()
        self.assertEqual(self.hass.session.sent, [])
        self.assertIn("power", self.c.commands.pending)
        self.assertEqual(self.c.status_attributes["command_status"], "waiting_for_wall_control_release")

    async def test_repeated_ha_selection_preserves_pending_climate(self):
        await self.c.async_queue_commands("fanspeed=5")
        await self.c.async_queue_control_source(True)
        self.assertIn("fanspeed", self.c.commands.pending)

    async def test_backoff_prevents_request_storm(self):
        self.hass.session.get_error = asyncio.TimeoutError()
        await self.c._async_update()
        self.hass.session.get_error = None
        await self.c._async_update()
        self.assertFalse(self.c._connected)
        self.now += 16
        await self.c._async_update()
        self.assertTrue(self.c._connected)

    async def test_new_request_during_send_stops_old_sequence(self):
        await self.c.async_queue_commands("mode=2", "power=on")
        sent = []

        async def post(payload):
            sent.append(payload)
            if payload == "mode=2":
                await self.c.async_queue_commands("power=off")

        self.c._post = post
        await self.c._async_update()
        self.assertNotIn("power=on", sent)
        self.assertEqual(self.c.commands.pending["power"].payload, "power=off")

    async def test_http_acceptance_is_not_confirmation(self):
        from aiohttp import ClientSession, web
        received = []
        status = dict(self.hass.session.status)

        async def get_status(request):
            return web.json_response(status)

        async def command(request):
            received.append(await request.text())
            self.assertEqual(request.content_type, "text/plain")
            return web.Response(text="OK")

        app = web.Application()
        app.router.add_get("/", get_status)
        app.router.add_post("/command", command)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as session:
                self.c.session = session
                self.c.url = f"http://127.0.0.1:{port}/"
                await self.c.async_queue_commands("mode=2", "fanspeed=5", "power=on")
                await self.c._async_update()
                self.assertEqual(received[:3], ["mode=2", "fanspeed=5", "power=on"])
                self.assertEqual(len(self.c.commands.pending), 3)
                status.update(system_mode=2, magiqcool_requested_fan_speed=5,
                              magiqcool_requested_power=True)
                received.clear()
                await self.c._async_update()
                self.assertFalse(self.c.commands.pending)
                self.assertEqual(received, ["heartbeat=ha"])
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
