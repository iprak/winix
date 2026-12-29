"""Test component setup."""

import dataclasses
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.winix import async_unload_entry
from custom_components.winix.const import WINIX_DOMAIN
from custom_components.winix.helpers import WinixException
from custom_components.winix.stub import MyWinixDeviceStub
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .common import config_entry, init_integration  # noqa: TID251

UPPERCASE_MAC = "847207352CE0"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_deprecated_sensors_removed_for_uppercase_mac(
    hass: HomeAssistant,
    device_stub: MyWinixDeviceStub,
    device_data,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Deprecated sensors are removed when the API reports an uppercase MAC."""

    device_stub = dataclasses.replace(device_stub, mac=UPPERCASE_MAC)
    entity_registry = er.async_get(hass)

    # v1.x registered these with the lowercased MAC.
    unique_ids = [
        f"{SENSOR_DOMAIN}.{WINIX_DOMAIN}_{prefix}_{UPPERCASE_MAC.lower()}"
        for prefix in ("air_qvalue", "aqi")
    ]
    for unique_id in unique_ids:
        entity_registry.async_get_or_create(SENSOR_DOMAIN, WINIX_DOMAIN, unique_id)

    await init_integration(hass, device_stub, device_data, aioclient_mock)

    for unique_id in unique_ids:
        assert (
            entity_registry.async_get_entity_id(SENSOR_DOMAIN, WINIX_DOMAIN, unique_id)
            is None
        )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ClientError()])
@pytest.mark.parametrize(
    "previous_errors",
    [[], [WinixException({"message": "multi login", "result_code": "900"})]],
    ids=["first_attempt", "after_login"],
)
async def test_setup_retries_on_network_error(
    hass: HomeAssistant, previous_errors: list[Exception], error: Exception
) -> None:
    """Network errors while getting the devices leave the entry to be retried."""

    entry = config_entry(hass)
    with (
        patch(
            "custom_components.winix.WinixManager.prepare_devices_wrappers",
            side_effect=[*previous_errors, error],
        ),
        patch("custom_components.winix.Helpers.login"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("unload_ok", [True, False])
async def test_unload_shuts_down_manager_after_platforms(
    hass: HomeAssistant, unload_ok: bool
) -> None:
    """Only a successful platform unload shuts down its coordinator manager."""
    entry = config_entry(hass)
    manager = Mock()
    manager.async_shutdown = AsyncMock()
    entry.runtime_data = manager

    with (
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            new=AsyncMock(return_value=unload_ok),
        ) as unload_platforms,
        patch.object(hass.config_entries, "async_loaded_entries", return_value=[entry]),
    ):
        assert await async_unload_entry(hass, entry) is unload_ok

    unload_platforms.assert_awaited_once()
    if unload_ok:
        manager.async_shutdown.assert_awaited_once()
    else:
        manager.async_shutdown.assert_not_awaited()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("rate_limited_url", "expected_state"),
    [
        ("connsttus", ConfigEntryState.LOADED),
        ("sttus", ConfigEntryState.SETUP_RETRY),
    ],
    ids=["connection_check", "status_read"],
)
async def test_setup_with_rate_limited_url(
    hass: HomeAssistant,
    device_stub: MyWinixDeviceStub,
    device_data,
    aioclient_mock: AiohttpClientMocker,
    rate_limited_url: str,
    expected_state: ConfigEntryState,
) -> None:
    """A blocked connection check doesn't stop setup; a blocked status read waits."""

    entry = await init_integration(
        hass,
        device_stub,
        device_data,
        aioclient_mock,
        rate_limited_url=rate_limited_url,
    )

    assert entry.state is expected_state
    if expected_state is ConfigEntryState.SETUP_RETRY:
        assert f"`{device_stub.alias}`" in entry.reason
