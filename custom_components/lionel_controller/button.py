"""Button platform for Lionel Train Controller integration."""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LionelTrainCoordinator
from .entity import LionelCoordinatorListenerMixin
from .const import (
    ANNOUNCEMENT_SET_POLAR_EXPRESS,
    ANNOUNCEMENT_SET_STANDARD,
    ANNOUNCEMENTS,
    CONF_ANNOUNCEMENT_SET,
    DOMAIN,
    POLAR_EXPRESS_ANNOUNCEMENT_NAMES,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Lionel Train button platform."""
    coordinator: LionelTrainCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    name = config_entry.data[CONF_NAME]
    
    announcement_set = config_entry.options.get(
        CONF_ANNOUNCEMENT_SET, ANNOUNCEMENT_SET_STANDARD
    )

    buttons = [
        LionelTrainReconnectButton(coordinator, name),
        LionelTrainDisconnectButton(coordinator, name),
        LionelTrainStopButton(coordinator, name),
        LionelTrainForwardButton(coordinator, name),
        LionelTrainReverseButton(coordinator, name),
    ]
    
    # Add announcement buttons
    for announcement_name in ANNOUNCEMENTS:
        display_name = announcement_name
        if announcement_set == ANNOUNCEMENT_SET_POLAR_EXPRESS:
            code = ANNOUNCEMENTS[announcement_name]["code"]
            display_name = POLAR_EXPRESS_ANNOUNCEMENT_NAMES.get(code, announcement_name)
        buttons.append(
            LionelTrainAnnouncementButton(coordinator, name, announcement_name, display_name)
        )
    
    async_add_entities(buttons, True)


class LionelTrainButtonBase(LionelCoordinatorListenerMixin, ButtonEntity):
    """Base class for Lionel Train buttons."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: LionelTrainCoordinator, device_name: str) -> None:
        """Initialize the button."""
        self._coordinator = coordinator
        self._attr_device_info = {
            "identifiers": {(DOMAIN, coordinator.mac_address)},
            "name": device_name,
            **coordinator.device_info,
        }

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self._coordinator.connected


class LionelTrainReconnectButton(LionelTrainButtonBase):
    """Button for forcing a fresh connection to the train."""

    _attr_name = "Reconnect"
    _attr_icon = "mdi:bluetooth-connect"

    def __init__(self, coordinator: LionelTrainCoordinator, device_name: str) -> None:
        """Initialize the reconnect button."""
        super().__init__(coordinator, device_name)
        self._attr_unique_id = f"{coordinator.mac_address}_reconnect"

    @property
    def available(self) -> bool:
        """Always available - this is how you reconnect when disconnected."""
        return True

    async def async_press(self) -> None:
        """Press the button."""
        await self._coordinator.async_force_reconnect()


class LionelTrainDisconnectButton(LionelTrainButtonBase):
    """Button for disconnecting from the train."""

    _attr_name = "Disconnect"
    _attr_icon = "mdi:bluetooth-off"

    def __init__(self, coordinator: LionelTrainCoordinator, device_name: str) -> None:
        """Initialize the disconnect button."""
        super().__init__(coordinator, device_name)
        self._attr_unique_id = f"{coordinator.mac_address}_disconnect"

    async def async_press(self) -> None:
        """Press the button."""
        await self._coordinator.async_disconnect()


class LionelTrainStopButton(LionelTrainButtonBase):
    """Button for stopping the train."""

    _attr_name = "Stop"
    _attr_icon = "mdi:stop"

    def __init__(self, coordinator: LionelTrainCoordinator, device_name: str) -> None:
        """Initialize the stop button."""
        super().__init__(coordinator, device_name)
        self._attr_unique_id = f"{coordinator.mac_address}_stop"

    async def async_press(self) -> None:
        """Press the button."""
        await self._coordinator.async_set_speed(0)


class LionelTrainForwardButton(LionelTrainButtonBase):
    """Button for setting forward direction."""

    _attr_name = "Forward"
    _attr_icon = "mdi:arrow-right"

    def __init__(self, coordinator: LionelTrainCoordinator, device_name: str) -> None:
        """Initialize the forward button."""
        super().__init__(coordinator, device_name)
        self._attr_unique_id = f"{coordinator.mac_address}_forward"

    async def async_press(self) -> None:
        """Press the button."""
        await self._coordinator.async_set_direction(True)


class LionelTrainReverseButton(LionelTrainButtonBase):
    """Button for setting reverse direction."""

    _attr_name = "Reverse"
    _attr_icon = "mdi:arrow-left"

    def __init__(self, coordinator: LionelTrainCoordinator, device_name: str) -> None:
        """Initialize the reverse button."""
        super().__init__(coordinator, device_name)
        self._attr_unique_id = f"{coordinator.mac_address}_reverse"

    async def async_press(self) -> None:
        """Press the button."""
        await self._coordinator.async_set_direction(False)


class LionelTrainAnnouncementButton(LionelTrainButtonBase):
    """Button for playing announcements."""

    _attr_icon = "mdi:bullhorn-variant"

    def __init__(
        self,
        coordinator: LionelTrainCoordinator,
        device_name: str,
        announcement_name: str,
        display_name: str | None = None,
    ) -> None:
        """Initialize the announcement button."""
        super().__init__(coordinator, device_name)
        self._announcement_name = announcement_name
        self._attr_name = f"Announcement {display_name or announcement_name}"
        self._attr_unique_id = f"{coordinator.mac_address}_announcement_{announcement_name.lower().replace(' ', '_')}"

    async def async_press(self) -> None:
        """Press the button."""
        announcement_config = ANNOUNCEMENTS[self._announcement_name]
        announcement_code = announcement_config["code"]
        await self._coordinator.async_play_announcement(announcement_code)
