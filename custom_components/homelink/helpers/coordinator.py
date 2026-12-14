"""HomeLINK coordinators."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
import logging
import traceback
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import dispatcher_send
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util
from pyhomelink import HomeLINKApi
from pyhomelink.device import Device
from pyhomelink.exceptions import ApiException, AuthException
from pyhomelink.lookup import Lookup, LookupEventType
from pyhomelink.property import Property
from pyhomelink.reading import PropertyReading

from ..const import (
    ATTR_ALARM,
    ATTR_HOMELINK,
    ATTR_PROPERTY,
    ATTR_READINGS,
    CONF_INSIGHTS_ENABLE,
    CONF_PROPERTIES,
    COORD_ALERTS,
    COORD_CONFIG_ENTRY_OPTIONS,
    COORD_DEVICES,
    COORD_GATEWAY_KEY,
    COORD_INSIGHTS,
    COORD_LOOKUP_EVENTTYPE,
    COORD_PROPERTIES,
    COORD_PROPERTY,
    COORD_READINGS,
    DASHBOARD_URL,
    DOMAIN,
    HOMELINK_ADD_DEVICE,
    HOMELINK_ADD_PROPERTY,
    HOMELINK_LOOKUP_EVENTTYPE,
    KNOWN_DEVICES_CHILDREN,
    KNOWN_DEVICES_DEVICEID,
    KNOWN_DEVICES_GRANDCHILDREN,
    KNOWN_DEVICES_ID,
    KNOWN_DEVICES_MODEL,
    MODELTYPE_GATEWAY,
    RETRIEVAL_INTERVAL_READINGS,
)
from .mqtt import HAMQTT, HomeLINKMQTT
from .webhook import HomeLINKWebhook

_LOGGER = logging.getLogger(__name__)

type HLConfigEntry = ConfigEntry[HLData]


@dataclass
class HLData:
    """Data previously stored in hass.data."""

    coordinator: HomeLINKDataCoordinator
    options: MappingProxyType[str, Any]
    mqtt: HAMQTT | HomeLINKMQTT | None
    webhook: HomeLINKWebhook | None


class HomeLINKDataCoordinator(DataUpdateCoordinator):
    """HomeLINK Data object."""

    def __init__(
        self, hass: HomeAssistant, hl_api: HomeLINKApi, entry: HLConfigEntry
    ) -> None:
        """Initialize HomeLINKDataCoordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="HomeLINK",
            update_interval=timedelta(seconds=30),
            always_update=False,
        )
        self._hass = hass
        self._hl_api = hl_api
        self._known_properties: dict = {}
        self._device_registry = dr.async_get(hass)
        self._first_refresh = True
        self._eventtypes: list[Lookup] | list[LookupEventType] = []
        self._error = False
        self._throttle = dt_util.utcnow() - RETRIEVAL_INTERVAL_READINGS
        self.options = self.config_entry.options  # type: ignore[union-attr]

    async def _async_setup(self) -> None:
        # As a one off activity retrieve the eventtypes lookup
        try:
            await self._async_get_eventtypes_lookup()

        except AuthException as auth_err:
            if not self._error:
                _LOGGER.warning("Error authenticating with HL API: %s", auth_err)
                self._error = True
            raise ConfigEntryAuthFailed from auth_err

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from API endpoint."""

        # Retrieve the core data and then check if there are any changes in properties or devices
        try:
            async with asyncio.timeout(10):
                coord_properties = await self._async_get_core_data()

        except AuthException as auth_err:
            if not self._error:
                _LOGGER.warning("Error authenticating with HL API: %s", auth_err)
                self._error = True
            raise ConfigEntryAuthFailed from auth_err
        except ApiException as api_err:
            if not self._error:
                _LOGGER.warning("Error communicating with HL API: %s", str(api_err))
                self._error = True
            raise UpdateFailedUnreachable(
                translation_domain=DOMAIN,
                translation_key="error_communicating_with_api",
                translation_placeholders={
                    "api_err": str(api_err),
                },
            ) from api_err
        except TimeoutError as timeout_err:
            err_traceback = traceback.format_exc()
            if not self._error:
                _LOGGER.warning("Timeout communicating with HL API: %s", err_traceback)
                self._error = True
            raise UpdateFailedUnreachable(
                translation_domain=DOMAIN,
                translation_key="timeout_communicating_with_api",
                translation_placeholders={
                    "err_traceback": err_traceback,
                },
            ) from timeout_err
        await self._async_check_for_changes(coord_properties)

        self._error = False
        return {
            COORD_PROPERTIES: coord_properties,
            COORD_LOOKUP_EVENTTYPE: self._eventtypes,
            COORD_CONFIG_ENTRY_OPTIONS: self.options,
        }

    async def _async_get_core_data(self) -> Any:
        # Use a self built throttle since readings method can be
        # called once for each property and  we need them all to be retrieved
        # - Get all properties
        # - Get all devices
        # - Get all insights
        # - For each property
        #   - Get readings (throttled)
        #   - Get alerts
        throttle = self._check_throttle()
        properties = await self._hl_api.async_get_properties()
        devices = await self._hl_api.async_get_devices()
        insights = (
            await self._hl_api.async_get_insights()
            if self.options.get(CONF_INSIGHTS_ENABLE)
            else []
        )
        coord_properties = {}
        for hl_property in properties:
            if not self.options.get(CONF_PROPERTIES, {}).get(
                hl_property.reference, True
            ):
                continue
            property_devices = {
                device.serialnumber: device
                for device in devices
                if device.rel.hl_property == hl_property.rel.self
            }
            gateway_key = next(
                (
                    device.serialnumber
                    for device in property_devices.values()
                    if device.modeltype == MODELTYPE_GATEWAY
                ),
                None,
            )
            property_insights = [
                insight
                for insight in insights
                if insight.rel.hl_property == hl_property.rel.self
            ]
            readings: list[PropertyReading] = []
            if not throttle:
                readings = await self._async_retrieve_readings(
                    hl_property, property_devices
                )
            coord_properties[hl_property.reference] = {
                COORD_GATEWAY_KEY: gateway_key,
                COORD_PROPERTY: hl_property,
                COORD_DEVICES: property_devices,
                COORD_INSIGHTS: property_insights,
                COORD_ALERTS: await hl_property.async_get_alerts(),
                COORD_READINGS: readings,
            }

        return coord_properties

    async def _async_retrieve_readings(
        self, hl_property: Property, property_devices: dict[str, Device]
    ) -> list[PropertyReading]:
        readings = []
        for device in property_devices.values():
            if hasattr(device.rel, ATTR_READINGS):
                readings = await hl_property.async_get_readings(dt_util.utcnow().date())
                break
        return readings

    async def _async_get_eventtypes_lookup(self) -> None:
        self._eventtypes = await self._hl_api.async_get_lookups(
            HOMELINK_LOOKUP_EVENTTYPE
        )

    def _check_throttle(self) -> bool:
        if dt_util.utcnow() >= self._throttle + RETRIEVAL_INTERVAL_READINGS:
            self._throttle = dt_util.utcnow()
            return False
        return True

    async def _async_check_for_changes(self, coord_properties: dict[str, Any]) -> None:
        if not self._known_properties:
            self._build_known_properties()

        known_properties = deepcopy(self._known_properties)
        await self._async_check_for_deletes(known_properties, coord_properties)
        self._check_for_adds(known_properties, coord_properties)
        # new_properties = self._check_for_adds(known_properties, coord_properties)
        # for new_property in new_properties:
        #     self._create_property_device(new_property)

    def _build_known_properties(self) -> None:
        # Build list of known properties as a one time activity (which is maintained)
        devices = dr.async_entries_for_config_entry(
            self._device_registry,
            self.config_entry.entry_id,  # type: ignore[union-attr]
        )

        for device in devices:
            if device.model == ATTR_PROPERTY.capitalize():
                children = {
                    next(iter(device_child.identifiers))[1]: {
                        KNOWN_DEVICES_DEVICEID: device_child.id,
                        KNOWN_DEVICES_MODEL: device_child.model,
                    }
                    for device_child in devices
                    if device_child.via_device_id == device.id
                }

                grandchildren = {}
                for child in children.values():
                    grandchildren.update(
                        {
                            next(iter(device_grandchild.identifiers))[1]: {
                                KNOWN_DEVICES_DEVICEID: device_grandchild.id,
                                KNOWN_DEVICES_MODEL: device_grandchild.model,
                            }
                            for device_grandchild in devices
                            if device_grandchild.via_device_id
                            == child[KNOWN_DEVICES_DEVICEID]
                        }
                    )

                self._known_properties[next(iter(device.identifiers))[1]] = {
                    KNOWN_DEVICES_ID: device.id,
                    KNOWN_DEVICES_CHILDREN: children,
                    KNOWN_DEVICES_GRANDCHILDREN: grandchildren,
                }

    async def _async_check_for_deletes(
        self, known_properties: dict, coord_properties: dict[str, Any]
    ) -> None:
        # If an existing property is not in the new list then delete its entities and devices
        # If it is in the new list, check its devices are in the new list, if not then delete
        for known_property, device_key in known_properties.items():
            if known_property not in coord_properties:
                await self._async_process_property_children(
                    known_property, KNOWN_DEVICES_GRANDCHILDREN, device_key
                )
                await self._async_process_property_children(
                    known_property, KNOWN_DEVICES_CHILDREN, device_key
                )

                await self._async_delete_device_and_entities(
                    device_key[KNOWN_DEVICES_ID]
                )
                self._known_properties.pop(known_property)
            else:
                await self._async_process_children(
                    known_property,
                    KNOWN_DEVICES_GRANDCHILDREN,
                    coord_properties,
                    device_key,
                )

                await self._async_process_children(
                    known_property,
                    KNOWN_DEVICES_CHILDREN,
                    coord_properties,
                    device_key,
                )

    async def _async_process_property_children(
        self, known_property, attribute, device_key
    ):
        for known_device, child_device in device_key[attribute].items():
            await self._async_delete_device_and_entities(
                child_device[KNOWN_DEVICES_DEVICEID]
            )
            self._known_properties[known_property][attribute].pop(known_device)

    async def _async_process_children(
        self, known_property, attribute, coord_properties, device_key
    ):
        coord_property = coord_properties[known_property]
        for known_device, child_device in device_key[attribute].items():
            if (
                known_device in coord_property[COORD_DEVICES]
                or child_device[KNOWN_DEVICES_MODEL].lower() == ATTR_ALARM
            ):
                continue

            await self._async_delete_device_and_entities(
                child_device[KNOWN_DEVICES_DEVICEID]
            )
            self._known_properties[known_property][attribute].pop(known_device)

    def _check_for_adds(
        self, known_properties: dict, coord_properties: dict[str, Any]
    ) -> list[str]:
        # Don't do this for first refresh, because that will be done by platform setup
        # If a new property is found, create property device
        #   and dispatch out to all platforms to create sensors
        # If property exists, but new devices found, dispatch out to all platforms to create sensors

        # If first refresh, create property devices

        # new_properties = []
        if not self._first_refresh:
            added = False
            for hl_property_key, hl_property in coord_properties.items():
                if hl_property_key not in known_properties:
                    # new_properties.append(hl_property_key)
                    self._create_property_device(
                        hl_property_key, hl_property[COORD_GATEWAY_KEY]
                    )
                    dispatcher_send(self.hass, HOMELINK_ADD_PROPERTY, hl_property_key)
                    added = True
                else:
                    for device_key, device in hl_property[COORD_DEVICES].items():
                        if (
                            device_key
                            not in self._known_properties[hl_property_key][
                                KNOWN_DEVICES_CHILDREN
                            ]
                            and device_key
                            not in self._known_properties[hl_property_key][
                                KNOWN_DEVICES_GRANDCHILDREN
                            ]
                        ):
                            dispatcher_send(
                                self.hass,
                                HOMELINK_ADD_DEVICE,
                                hl_property_key,
                                device_key,
                                device,
                                hl_property[COORD_GATEWAY_KEY],
                            )
                            added = True
            if added:
                self._known_properties = {}
        else:
            # new_properties.extend(iter(coord_properties))
            for key, value in coord_properties.items():
                self._create_property_device(key, value[COORD_GATEWAY_KEY])

            self._first_refresh = False

        # return new_properties

    def _create_property_device(self, property_key, gateway_key):
        device = self._device_registry.async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, property_key)},
            manufacturer=ATTR_HOMELINK,
            name=property_key,
            model=ATTR_PROPERTY.capitalize(),
            configuration_url=DASHBOARD_URL,
        )
        self._device_registry.async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, gateway_key)},
            via_device_id=device.id,
            configuration_url=DASHBOARD_URL,
        )

    async def _async_delete_device_and_entities(self, device: str) -> None:
        entity_registry = er.async_get(self._hass)
        entities = er.async_entries_for_device(entity_registry, device, True)
        for entity in entities:
            entity_registry.async_remove(entity.entity_id)
        self._device_registry.async_remove_device(device)
