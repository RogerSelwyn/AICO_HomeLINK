"""HomeLINK utilities."""

from datetime import datetime
import logging

from dateutil import parser

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntry, DeviceInfo
from pyhomelink.device import Device

from ..const import (
    ATTR_ALARM,
    ATTR_DEVICE,
    ATTR_DEVICE_INFO,
    ATTR_HOMELINK,
    ATTR_PAYLOAD,
    ATTR_PROPERTY,
    ATTR_READING,
    ATTR_SUB_TYPE,
    ATTR_TOPIC,
    DOMAIN,
    MODELLIST_ENERGY,
    MODELTYPE_GATEWAY,
    MQTT_ACTIONTIMESTAMP,
)
from .coordinator import HLConfigEntry

_LOGGER = logging.getLogger(__name__)


def build_device_identifiers(device_id: str) -> set[tuple[str, str]]:
    """Build device identifiers."""
    return (DOMAIN, device_id.upper())


def build_mqtt_device_key(device: Device, key: str, gateway_key: str) -> str:
    """Build the device key gateway-serialnumber."""
    return key if device.modeltype == MODELTYPE_GATEWAY else f"{gateway_key}-{key}"


def get_message_date(payload: dict) -> datetime:
    """Get the action timestamp from the message."""
    return parser.parse(payload[MQTT_ACTIONTIMESTAMP])


def property_device_info(key: str) -> DeviceInfo:
    """Property device information."""
    return DeviceInfo(
        identifiers={(DOMAIN, key)},
    )


def alarm_device_info(
    hass: HomeAssistant, entry: HLConfigEntry | None, key: str, alarm_type: str
) -> DeviceInfo:
    """Property device information."""

    return DeviceInfo(
        identifiers={(DOMAIN, f"{key} {alarm_type}")},
        name=f"{key} {alarm_type}",
        via_device_id=_get_via_device_id(hass, entry, (DOMAIN, key)).id,
        manufacturer=ATTR_HOMELINK,
        model=ATTR_ALARM.capitalize(),
    )


def device_device_info(
    hass: HomeAssistant,
    entry: HLConfigEntry | None,
    identifiers: set[tuple[str, str]],
    parent_key: str,
    device: Device,
    gateway_key: str,
) -> DeviceInfo:
    """Device device information."""
    via_key = (
        parent_key
        if device.modeltype == MODELTYPE_GATEWAY or device.modeltype in MODELLIST_ENERGY
        else gateway_key
    )
    return DeviceInfo(
        identifiers=identifiers,
        name=f"{parent_key} {device.location} {device.modeltype}",
        via_device_id=_get_via_device_id(hass, entry, (DOMAIN, via_key)).id,
        manufacturer=device.manufacturer,
        model=device.modeltype,
        model_id=device.model,
    )


def raise_property_alarm_event(
    hass: HomeAssistant, event_type: str, topic: str, payload: dict
) -> None:
    """Raise a property event."""
    hass.bus.fire(
        f"{DOMAIN}_{event_type}",
        {
            ATTR_SUB_TYPE: ATTR_PROPERTY,
            ATTR_TOPIC: topic.split("/"),
            ATTR_PAYLOAD: payload,
        },
    )
    _LOGGER.debug("%s - %s_%s - %s", ATTR_PROPERTY, DOMAIN, event_type, payload)


def raise_device_event(
    hass: HomeAssistant,
    device_info: DeviceInfo,
    event_type: str,
    topic: str,
    payload: dict,
) -> None:
    """Raise a device event."""
    hass.bus.fire(
        f"{DOMAIN}_{event_type}",
        {
            ATTR_SUB_TYPE: ATTR_DEVICE,
            ATTR_TOPIC: topic.split("/"),
            ATTR_DEVICE_INFO: dict(device_info),
            ATTR_PAYLOAD: payload,
        },
    )
    _LOGGER.debug(
        "%s - %s_%s - %s - %s",
        ATTR_DEVICE,
        DOMAIN,
        event_type,
        device_info,
        payload,
    )


def raise_reading_event(
    hass: HomeAssistant, event_type: str, readingtype: str, topic: str, payload: dict
) -> None:
    """Raise a reading event."""
    hass.bus.fire(
        f"{DOMAIN}_{event_type}",
        {
            ATTR_SUB_TYPE: ATTR_READING,
            ATTR_TOPIC: topic.split("/"),
            ATTR_PAYLOAD: payload,
        },
    )
    _LOGGER.debug(
        "%s - %s_%s - %s - %s",
        ATTR_READING,
        DOMAIN,
        event_type,
        readingtype,
        payload,
    )


def _get_via_device_id(
    hass: HomeAssistant, entry: HLConfigEntry | None, identifiers
) -> DeviceEntry:
    dev_reg = dr.async_get(hass)
    return dev_reg.async_get_device_by_identifier(identifiers, entry.entry_id)  # type: ignore[union-attr, return-value]
