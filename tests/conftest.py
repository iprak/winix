"""Tests for Winixdevice component."""

from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from custom_components.winix.const import ORDERED_NAMED_FAN_SPEEDS
from custom_components.winix.device_wrapper import WinixDeviceWrapper
from custom_components.winix.driver import (
    AirConditionerDriver,
    AirPurifierDriver,
    DehumidifierDriver,
    WinixDriver,
)
from custom_components.winix.stub import MyWinixDeviceStub

from .common import TEST_DEVICE_ID  # noqa: TID251


@pytest.fixture
async def device_stub() -> MyWinixDeviceStub:
    """Build mocked device stub."""

    return MyWinixDeviceStub(
        id=TEST_DEVICE_ID,
        mac="mac",
        alias="deviceAlias",
        location_code="deviceLocCode",
        filter_replace_date="filterReplaceDate",
        model="modelName",
        model_id="C545",
        sw_version="1.3.0",
        product_group="Air01",
    )


@pytest.fixture
async def air_conditioner_device_stub() -> MyWinixDeviceStub:
    """Build mocked device stub."""

    return MyWinixDeviceStub(
        id=TEST_DEVICE_ID,
        mac="mac",
        alias="deviceAlias",
        location_code="deviceLocCode",
        filter_replace_date="filterReplaceDate",
        model="modelName",
        model_id="AC101",
        sw_version="1.3.0",
        product_group="Acn01",
    )


@pytest.fixture
def device_data() -> any:
    """Get mocked device data."""

    filter_life_hours = "1257"
    air_qvalue = "74"
    aqi = "01"
    pm25 = "12"

    return {
        "statusCode": 200,
        "headers": {"resultCode": "S100", "resultMessage": ""},
        "body": {
            "deviceId": TEST_DEVICE_ID,
            "totalCnt": 1,
            "data": [
                {
                    "apiNo": "A210",
                    "apiGroup": "001",
                    "deviceGroup": "Air01",
                    "modelId": "C545",
                    "attributes": {
                        "A02": "0",
                        "A03": "01",
                        "A04": "01",
                        "A05": aqi,
                        "A07": "0",
                        "A21": filter_life_hours,
                        "S07": "01",
                        "S04": pm25,
                        "S08": air_qvalue,
                        "S14": "121",
                    },
                    "rssi": "-55",
                    "creationTime": 1673449200634,
                    "utcDatetime": "2023-01-11 15:00:00",
                    "utcTimestamp": 1673449200,
                }
            ],
        },
    }


@pytest.fixture
def mock_device_wrapper() -> WinixDeviceWrapper:
    """Return a mocked WinixDeviceWrapper instance."""

    device_wrapper = MagicMock()
    device_wrapper.device_stub.mac = "f190d35456d0"
    device_wrapper.device_stub.alias = "Purifier1"
    device_wrapper.fan_speeds = ORDERED_NAMED_FAN_SPEEDS

    device_wrapper.async_plasmawave_off = AsyncMock()
    device_wrapper.async_plasmawave_on = AsyncMock()
    device_wrapper.async_set_preset_mode = AsyncMock()
    device_wrapper.async_set_speed = AsyncMock()
    device_wrapper.async_turn_off = AsyncMock()
    device_wrapper.async_turn_on = AsyncMock()

    return device_wrapper


@pytest.fixture
def mock_airpurifier_driver() -> AirPurifierDriver:
    """Return a mocked AirPurifierDriver instance."""
    client = Mock()
    device_id = "device_1"
    identity_id = "test_identity_id"
    return AirPurifierDriver(device_id, client, identity_id)


@pytest.fixture
def mock_airpurifier_driver_with_payload(
    request: pytest.FixtureRequest,
) -> AirPurifierDriver:
    """Return a mocked AirPurifierDriver instance."""

    connection_response = Mock()
    connection_response.json = AsyncMock(
        return_value={
            "body": {
                WinixDriver.CONNECTION_STATE_KEY: WinixDriver.CONNECTION_SUCCESS_VALUE
            }
        }
    )
    connection_response.status = 200

    json_value = {"body": {"data": [{"attributes": request.param}]}}

    state_response = Mock()
    state_response.json = AsyncMock(return_value=json_value)
    state_response.status = 200

    client = Mock()  # aiohttp.ClientSession
    client.get = AsyncMock(side_effect=[connection_response, state_response])

    device_id = "device_1"
    identity_id = "test_identity_id"
    return AirPurifierDriver(device_id, client, identity_id)


@pytest.fixture
def mock_dehumidifier_driver() -> DehumidifierDriver:
    """Return a mocked DehumidifierDriver instance."""
    client = Mock()
    device_id = "device_1"
    identity_id = "test_identity_id"
    return DehumidifierDriver(device_id, client, identity_id)


@pytest.fixture
def mock_dehumidifier_driver_with_payload(
    request: pytest.FixtureRequest,
) -> DehumidifierDriver:
    """Return a mocked DehumidifierDriver instance with preset payload."""

    connection_response = Mock()
    connection_response.json = AsyncMock(
        return_value={
            "body": {
                WinixDriver.CONNECTION_STATE_KEY: WinixDriver.CONNECTION_SUCCESS_VALUE
            }
        }
    )
    connection_response.status = 200

    json_value = {"body": {"data": [{"attributes": request.param}]}}

    state_response = Mock()
    state_response.json = AsyncMock(return_value=json_value)
    state_response.status = 200

    client = Mock()  # aiohttp.ClientSession
    client.get = AsyncMock(side_effect=[connection_response, state_response])

    device_id = "device_1"
    identity_id = "test_identity_id"
    return DehumidifierDriver(device_id, client, identity_id)


@pytest.fixture
def mock_air_conditioner_driver() -> AirConditionerDriver:
    """Return a mocked AirConditionerDriver instance."""
    client = Mock()
    device_id = "device_1"
    identity_id = "test_identity_id"
    return AirConditionerDriver(device_id, client, identity_id)


@pytest.fixture
def mock_air_conditioner_driver_with_payload(
    request: pytest.FixtureRequest,
) -> AirConditionerDriver:
    """Return a mocked AirConditionerDriver instance with preset payload."""

    connection_response = Mock()
    connection_response.json = AsyncMock(
        return_value={
            "body": {
                WinixDriver.CONNECTION_STATE_KEY: WinixDriver.CONNECTION_SUCCESS_VALUE
            }
        }
    )
    connection_response.status = 200

    json_value = {"body": {"data": [{"attributes": request.param}]}}

    state_response = Mock()
    state_response.json = AsyncMock(return_value=json_value)
    state_response.status = 200

    client = Mock()  # aiohttp.ClientSession
    client.get = AsyncMock(side_effect=[connection_response, state_response])

    device_id = "device_1"
    identity_id = "test_identity_id"
    return AirConditionerDriver(device_id, client, identity_id)
