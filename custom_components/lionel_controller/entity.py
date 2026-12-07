"""Shared entity helpers for Lionel Train Controller integration."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback

if TYPE_CHECKING:
    from . import LionelTrainCoordinator


class LionelCoordinatorListenerMixin:
    """Refresh an entity whenever the coordinator's state changes.

    Every entity's availability depends on the connection, so every entity must
    re-render when the train connects or disconnects. Put this mixin before the
    Home Assistant entity base class.
    """

    _coordinator: LionelTrainCoordinator

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator updates once the entity is in Home Assistant."""
        await super().async_added_to_hass()
        self._coordinator.add_update_callback(self._handle_coordinator_update)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from coordinator updates."""
        self._coordinator.remove_update_callback(self._handle_coordinator_update)
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write the latest state (including availability) to Home Assistant."""
        self.async_write_ha_state()
