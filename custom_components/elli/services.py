"""Actions of the Elli Charger integration."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_CONFIG_ENTRY_ID
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from ._vendor.ellieebus import PauseMethod
from .const import CONF_EXPERIMENTAL_WRITES, DOMAIN
from .eebus import EebusCoordinator

SERVICE_TEST_PAUSE = "test_pause"
ATTR_METHOD = "method"
ATTR_PAUSE = "pause"

TEST_PAUSE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_METHOD): vol.In([str(m) for m in PauseMethod]),
        vol.Optional(ATTR_PAUSE, default=120): vol.All(vol.Coerce(int), vol.Range(min=30, max=600)),
    }
)


async def _test_pause(call: ServiceCall) -> ServiceResponse:
    entry = call.hass.config_entries.async_get_entry(call.data[ATTR_CONFIG_ENTRY_ID])
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED \
            or not isinstance(entry.runtime_data, EebusCoordinator):
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_eebus_entry")
    if not entry.options.get(CONF_EXPERIMENTAL_WRITES):
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="experimental_writes_off")
    return await entry.runtime_data.async_test_pause(call.data[ATTR_METHOD], call.data[ATTR_PAUSE])


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    hass.services.async_register(DOMAIN, SERVICE_TEST_PAUSE, _test_pause, TEST_PAUSE_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
