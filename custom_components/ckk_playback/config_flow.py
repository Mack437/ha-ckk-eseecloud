"""Config flow: where the bridge add-on playback API lives."""
from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import DOMAIN


class CkkPlaybackConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            host = user_input["host"].strip()
            port = int(user_input["port"])
            session = async_get_clientsession(self.hass)
            try:
                async with session.get(
                        f"http://{host}:{port}/api/health", timeout=5) as resp:
                    ok = resp.status == 200
            except Exception:  # noqa: BLE001 - surface as form error
                ok = False
            if ok:
                await self.async_set_unique_id(f"{host}:{port}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="CKK NVR Recordings",
                    data={"host": host, "port": port})
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required("host"): str,
                vol.Required("port", default=1986): int,
            }),
            errors=errors,
        )
