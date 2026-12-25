"""Tests for Winix component."""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.winix.const import WINIX_AUTH_RESPONSE, WINIX_DOMAIN
from custom_components.winix.device_wrapper import WinixDeviceWrapper
from custom_components.winix.driver import WinixDriver
from custom_components.winix.fan import WinixPurifier
from custom_components.winix.manager import WinixManager
from custom_components.winix.stub import MyWinixDeviceStub
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

TEST_DEVICE_ID = "847207352CE0_364yr8i989"


def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Create a mock config entry."""
    user_input = {
        WINIX_AUTH_RESPONSE: {
            "user_id": "user_id",
            "access_token": "access_token",
            "refresh_token": "refresh_token",
            "id_token": "id_token",
        },
        CONF_USERNAME: "username",
        CONF_PASSWORD: "password",
    }

    entry = MockConfigEntry(
        domain=WINIX_DOMAIN,
        data=user_input,
    )
    entry.add_to_hass(hass)
    return entry


async def init_integration(
    hass: HomeAssistant,
    test_device_stub: MyWinixDeviceStub,
    test_device_json: any,
    aioclient_mock: AiohttpClientMocker,
    connected: bool = True,
    rate_limited_url: str | None = None,
) -> MockConfigEntry:
    """Prepare the integration.

    rate_limited_url ("connsttus" or "sttus") makes that URL return HTTP 429.
    """

    connection_status_json = {
        "statusCode": 200,
        "headers": {"resultCode": "S100", "resultMessage": "device connected"},
        "body": {
            "deviceId": TEST_DEVICE_ID,
            WinixDriver.CONNECTION_STATE_KEY: WinixDriver.CONNECTION_SUCCESS_VALUE
            if connected
            else "N",
            "updateTime": 1795417595898,
            "sessionId": "d9143ecd-ece0-40fe-b657-0db41d1d88d7",
            "utcDatetime": "2026-11-23 07:06:35.035",
            "utcTimestamp": 1795417595,
            "deviceGroup": "Air01",
            "modelId": "C610_US",
        },
    }

    return await _init_integration(
        hass,
        test_device_stub,
        test_device_json,
        aioclient_mock,
        connection_status_json,
        rate_limited_url,
    )


async def init_integration_unregistered_device(
    hass: HomeAssistant,
    test_device_stub: MyWinixDeviceStub,
    test_device_json: any,
    aioclient_mock: AiohttpClientMocker,
) -> MockConfigEntry:
    """Prepare the integration."""

    connection_status_json = {
        "statusCode": 200,
        "headers": {"resultCode": "F300", "resultMessage": "device not registered"},
        "body": {},
    }

    return await _init_integration(
        hass, test_device_stub, test_device_json, aioclient_mock, connection_status_json
    )


async def _init_integration(
    hass: HomeAssistant,
    test_device_stub: MyWinixDeviceStub,
    test_device_json: any,
    aioclient_mock: AiohttpClientMocker,
    connection_status_json,
    rate_limited_url: str | None = None,
) -> MockConfigEntry:
    """Prepare the integration."""

    entry = config_entry(hass)

    for url, json in (
        ("connsttus", connection_status_json),
        ("sttus", test_device_json),
    ):
        response = (
            {"status": 429, "headers": {"Retry-After": "600"}}
            if url == rate_limited_url
            else {"json": json}
        )
        aioclient_mock.get(
            f"https://us.api.winix-iot.com/common/event/{url}/devices/{TEST_DEVICE_ID}",
            **response,
        )

    with (
        patch(
            "custom_components.winix.Helpers.get_device_stubs",
            return_value=[test_device_stub],
        ),
        patch("winix.WinixAccount.get_uuid"),
        patch(
            "custom_components.winix.manager.Helpers.get_identity_id_sync",
            return_value="test_identity_id",
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return entry


def build_mock_wrapper(index: int = 0) -> WinixDeviceWrapper:
    """Return a mocked WinixDeviceWrapper instance."""
    client = Mock()

    device_stub = Mock()

    device_stub.mac = f"f190d35456d{index}"
    device_stub.alias = f"Purifier{index}"

    logger = Mock()
    logger.debug = Mock()
    logger.warning = Mock()

    return WinixDeviceWrapper(client, device_stub, logger, "test_identity_id")


def build_mock_dehumidifier_wrapper(index: int = 0) -> WinixDeviceWrapper:
    """Return a mocked WinixDeviceWrapper instance configured as a dehumidifier."""
    client = Mock()

    device_stub = Mock()
    device_stub.mac = f"f190d35456d{index}"
    device_stub.alias = f"Dehumidifier{index}"
    device_stub.product_group = "Deh01"

    logger = Mock()
    logger.debug = Mock()
    logger.warning = Mock()

    return WinixDeviceWrapper(client, device_stub, logger, "test_identity_id")


def build_mock_air_conditioner_wrapper(index: int = 0) -> WinixDeviceWrapper:
    """Return a mocked WinixDeviceWrapper instance configured as an air conditioner."""
    client = Mock()

    device_stub = Mock()
    device_stub.mac = f"f190d35456d{index}"
    device_stub.alias = f"AirConditioner{index}"
    device_stub.product_group = "Acn01"

    logger = Mock()
    logger.debug = Mock()
    logger.warning = Mock()

    return WinixDeviceWrapper(client, device_stub, logger, "test_identity_id")


def build_fake_manager(wrapper_count: int) -> WinixManager:
    """Return a mocked WinixManager instance."""
    wrappers = []

    # Prepare fake wrappers
    wrappers = {build_mock_wrapper(index) for index in range(wrapper_count)}

    manager = MagicMock()
    manager.get_device_wrappers = Mock(return_value=wrappers)
    # The fake also stands in for each device's coordinator, so tests can
    # check the refreshes an entity requests.
    manager.get_coordinator = Mock(return_value=manager)

    manager.async_request_refresh = AsyncMock()
    return manager


def build_purifier(
    hass: HomeAssistant, device_wrapper: WinixDeviceWrapper
) -> WinixPurifier:
    """Return a WinixPurifier instance."""

    device = WinixPurifier(device_wrapper, build_fake_manager(1))
    device.add_to_platform_start(hass, MagicMock(platform_name="test-platform"), None)

    # Use unique_id as entity_id, this is required for async_update_ha_state
    device.entity_id = device.unique_id
    return device
