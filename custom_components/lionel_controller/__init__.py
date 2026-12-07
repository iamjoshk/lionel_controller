"""The Lionel Train Controller integration."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from bleak import BleakClient, BleakError
from bleak_retry_connector import establish_connection, BleakClientWithServiceCache
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from .const import (
    CMD_MASTER_VOLUME,
    CMD_SMOKE,
    CMD_SOUND_VOLUME,
    CONF_MAC_ADDRESS,
    CONF_SERVICE_UUID,
    DEFAULT_RETRY_COUNT,
    DEFAULT_TIMEOUT,
    DEVICE_INFO_SERVICE_UUID,
    DOMAIN,
    FIRMWARE_REVISION_CHAR_UUID,
    HARDWARE_REVISION_CHAR_UUID,
    LIONCHIEF_SERVICE_UUID,
    MANUFACTURER_NAME_CHAR_UUID,
    MODEL_NUMBER_CHAR_UUID,
    NOTIFY_CHARACTERISTIC_UUID,
    SERIAL_NUMBER_CHAR_UUID,
    SOFTWARE_REVISION_CHAR_UUID,
    SOUND_SOURCE_BELL,
    SOUND_SOURCE_ENGINE,
    SOUND_SOURCE_HORN,
    SOUND_SOURCE_SPEECH,
    WRITE_CHARACTERISTIC_UUID,
    build_command,
    build_simple_command,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.NUMBER, Platform.SWITCH, Platform.BUTTON, Platform.BINARY_SENSOR, Platform.SENSOR]

# Minimum seconds between automatic reconnect attempts triggered by advertisements
AUTO_RECONNECT_MIN_INTERVAL = 10.0


@callback
def _async_discovered_device(
    service_info: BluetoothServiceInfoBleak, change: BluetoothChange
) -> bool:
    """Check if discovered device is a Lionel LionChief locomotive."""
    if change != BluetoothChange.ADVERTISEMENT:
        return False
    
    # Check for Lionel LionChief service UUID
    lionel_service_uuid = LIONCHIEF_SERVICE_UUID.lower()
    return any(
        service_uuid.lower() == lionel_service_uuid
        for service_uuid in service_info.service_uuids
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Lionel Train Controller from a config entry."""
    mac_address = entry.data[CONF_MAC_ADDRESS]
    name = entry.data[CONF_NAME]
    service_uuid = entry.data[CONF_SERVICE_UUID]

    coordinator = LionelTrainCoordinator(hass, mac_address, name, service_uuid)
    
    # Don't require initial connection - allow integration to load even if locomotive is off
    try:
        await coordinator.async_setup()
        _LOGGER.info("Successfully connected to Lionel train at %s", mac_address)
    except (BleakError, asyncio.TimeoutError) as err:
        _LOGGER.warning("Could not connect to Lionel train at %s during setup: %s", mac_address, err)
        _LOGGER.info("Integration will load anyway - train will connect when powered on")
        # Don't raise ConfigEntryNotReady - let the integration load anyway

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Reconnect automatically when the locomotive starts advertising again
    # (e.g. after it was powered off and back on).
    entry.async_on_unload(
        bluetooth.async_register_callback(
            hass,
            coordinator.async_handle_advertisement,
            BluetoothCallbackMatcher(address=mac_address.upper(), connectable=True),
            BluetoothScanningMode.ACTIVE,
        )
    )
    # Mark the train disconnected when Home Assistant stops seeing it
    entry.async_on_unload(
        bluetooth.async_track_unavailable(
            hass,
            coordinator.async_handle_unavailable,
            mac_address.upper(),
            connectable=True,
        )
    )
    # Rebuild entities (e.g. announcement names) when options change
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Register services
    async def reload_integration_service(call):
        """Service to reload the integration for better reconnection."""
        _LOGGER.info("Reloading integration via service call")
        await hass.config_entries.async_reload(entry.entry_id)
    
    # Register the service if not already registered
    if not hass.services.has_service(DOMAIN, "reload_integration"):
        hass.services.async_register(DOMAIN, "reload_integration", reload_integration_service)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()

    return unload_ok


class LionelTrainCoordinator:
    """Coordinator for managing the Lionel train connection."""

    def __init__(
        self,
        hass: HomeAssistant,
        mac_address: str,
        name: str,
        service_uuid: str,
    ) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.mac_address = mac_address
        self.name = name
        self.service_uuid = service_uuid
        self._client: BleakClientWithServiceCache | None = None
        self._connected = False
        self._lock = asyncio.Lock()
        self._retry_count = 0
        self._update_callbacks = set()
        self._connect_task: asyncio.Task | None = None
        self._last_auto_connect = 0.0
        self._shutting_down = False
        self._user_disconnected = False  # Disconnect button pressed: don't auto-reconnect
        
        # State tracking
        self._speed = 0
        self._direction_forward = True
        self._lights_on = True  # Default to on since locomotive lights are on when reconnected
        self._horn_on = False
        self._bell_on = False
        
        # Advanced feature state tracking
        self._master_volume = 5  # Default mid-range volume
        self._horn_volume = 5
        self._bell_volume = 5
        self._speech_volume = 5
        self._engine_volume = 5
        self._horn_pitch = 0
        self._bell_pitch = 0
        self._speech_pitch = 0
        self._engine_pitch = 0
        
        self._smoke_on = False
        
        # Device information
        self._model_number = None
        self._serial_number = None
        self._firmware_revision = None
        self._hardware_revision = None
        self._software_revision = None
        self._manufacturer_name = None
        
        # Dynamic characteristic discovery
        self._discovered_write_char = None
        self._discovered_notify_char = None
        self._discovered_lionchief_service = None
        
        # Status information
        self._last_notification_hex = None

    @property
    def connected(self) -> bool:
        """Return True if connected to the train."""
        return self._connected and self._client is not None and self._client.is_connected

    @property
    def speed(self) -> int:
        """Return current speed (0-100)."""
        return self._speed

    @property
    def direction_forward(self) -> bool:
        """Return True if direction is forward."""
        return self._direction_forward

    @property
    def lights_on(self) -> bool:
        """Return True if lights are on."""
        return self._lights_on

    @property
    def horn_on(self) -> bool:
        """Return True if horn is on."""
        return self._horn_on

    @property
    def bell_on(self) -> bool:
        """Return True if bell is on."""
        return self._bell_on

    # Advanced feature properties
    @property
    def master_volume(self) -> int:
        """Return master volume (0-7)."""
        return self._master_volume

    @property
    def horn_volume(self) -> int:
        """Return horn volume (0-7)."""
        return self._horn_volume

    @property
    def bell_volume(self) -> int:
        """Return bell volume (0-7)."""
        return self._bell_volume

    @property
    def speech_volume(self) -> int:
        """Return speech volume (0-7)."""
        return self._speech_volume

    @property
    def engine_volume(self) -> int:
        """Return engine volume (0-7)."""
        return self._engine_volume

    @property
    def smoke_on(self) -> bool:
        """Return True if smoke unit is on."""
        return self._smoke_on

    @property
    def last_notification_hex(self) -> str | None:
        """Return the last notification hex string."""
        return self._last_notification_hex

    @property
    def device_info(self) -> dict:
        """Return device information."""
        return {
            "model": self._model_number or "LionChief Locomotive",
            "manufacturer": self._manufacturer_name or "Lionel",
            "sw_version": self._software_revision or "Unknown",
            "hw_version": self._hardware_revision or "Unknown", 
            "serial_number": self._serial_number,
        }

    def add_update_callback(self, callback):
        """Add a callback to be called when the state changes."""
        self._update_callbacks.add(callback)

    def remove_update_callback(self, callback):
        """Remove a callback."""
        self._update_callbacks.discard(callback)

    def _notify_state_change(self):
        """Notify all registered callbacks of state changes."""
        for callback in self._update_callbacks:
            try:
                callback()
            except Exception as err:
                _LOGGER.error("Error calling update callback: %s", err)

    async def async_setup(self) -> None:
        """Set up the coordinator."""
        try:
            await self._async_connect()
        except (BleakError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Initial connection failed during setup: %s", err)
            # Don't raise - let the integration load anyway
            # Connection will be attempted when entities try to communicate

    async def async_shutdown(self) -> None:
        """Shut down the coordinator."""
        self._shutting_down = True
        if self._connect_task and not self._connect_task.done():
            self._connect_task.cancel()
        await self._async_teardown_client()

    @callback
    def async_handle_advertisement(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        """Reconnect when the train advertises and we are not connected."""
        if self._shutting_down or self._user_disconnected or self.connected or self._lock.locked():
            return
        if self._connect_task and not self._connect_task.done():
            return
        now = time.monotonic()
        if now - self._last_auto_connect < AUTO_RECONNECT_MIN_INTERVAL:
            return
        self._last_auto_connect = now
        _LOGGER.debug("Saw advertisement from %s while disconnected; reconnecting", self.mac_address)
        self._connect_task = self.hass.async_create_background_task(
            self._async_auto_connect(), f"lionel_controller reconnect {self.mac_address}"
        )

    @callback
    def async_handle_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Handle Home Assistant no longer seeing the train."""
        if self._client is not None and self._client.is_connected:
            # A connected train usually stops advertising, so Home Assistant
            # stops "seeing" it even though our link is fine. Ignore that;
            # the BLE disconnect callback reports real link loss.
            _LOGGER.debug(
                "Bluetooth reports %s unavailable but the link is up; ignoring",
                self.mac_address,
            )
            return
        _LOGGER.debug("Train %s is no longer being seen by Bluetooth", self.mac_address)
        if self._connected:
            self._connected = False
            self._notify_state_change()

    async def _async_auto_connect(self) -> None:
        """Background reconnect attempt."""
        try:
            await self._async_connect()
        except (BleakError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Automatic reconnect to %s failed: %s", self.mac_address, err)

    def _on_disconnect(self, client: BleakClient) -> None:
        """Handle the BLE link dropping (train powered off, out of range, etc.)."""
        if client is not self._client:
            return  # A stale client we already replaced
        _LOGGER.info("Disconnected from Lionel train at %s", self.mac_address)
        self._connected = False
        self._notify_state_change()

    async def _async_teardown_client(self) -> None:
        """Drop the current client, disconnecting it if needed."""
        client, self._client = self._client, None
        self._connected = False
        if client is not None:
            try:
                if client.is_connected:
                    await client.disconnect()
            except Exception as err:  # noqa: BLE001 - expected if the train is gone
                _LOGGER.debug("Error disconnecting stale client: %s", err)

    def _has_write_characteristic(self) -> bool:
        """Return True if the connected client exposes the command characteristic."""
        try:
            return (
                self._client is not None
                and self._client.services.get_characteristic(WRITE_CHARACTERISTIC_UUID)
                is not None
            )
        except BleakError:
            return False  # Services not resolved

    async def _async_clear_cache_and_teardown(self) -> None:
        """Forget cached GATT services for this train, then drop the client."""
        client = self._client
        if isinstance(client, BleakClientWithServiceCache):
            try:
                await client.clear_cache()
            except Exception as err:  # noqa: BLE001 - best effort
                _LOGGER.debug("Error clearing service cache: %s", err)
        await self._async_teardown_client()

    async def _async_connect(self) -> None:
        """Connect to the train (acquires the lock)."""
        async with self._lock:
            await self._async_connect_locked()

    async def _async_connect_locked(self) -> None:
        """Connect to the train. Caller must hold self._lock."""
        if self.connected:
            return

        # Throw away any stale client left over from before a power cycle
        await self._async_teardown_client()

        # Get a fresh BLE device reference
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.mac_address, connectable=True
        )

        if not ble_device:
            _LOGGER.debug("Device not found in cache, attempting fresh lookup")
            await asyncio.sleep(0.5)
            ble_device = bluetooth.async_ble_device_from_address(
                self.hass, self.mac_address, connectable=True
            )

        if not ble_device:
            raise BleakError(f"Could not find Bluetooth device with address {self.mac_address}")

        try:
            _LOGGER.debug("Establishing connection to %s", self.mac_address)
            self._client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self.mac_address,
                disconnected_callback=self._on_disconnect,
                max_attempts=3,
            )

            # The service list may come from a cache that went stale (e.g. after
            # the train was power cycled). If the command characteristic is
            # missing, clear the cache and reconnect with fresh service discovery.
            if not self._has_write_characteristic():
                _LOGGER.warning(
                    "Command characteristic missing on %s (stale service cache); "
                    "clearing cache and reconnecting",
                    self.mac_address,
                )
                await self._async_clear_cache_and_teardown()
                self._client = await establish_connection(
                    BleakClientWithServiceCache,
                    ble_device,
                    self.mac_address,
                    disconnected_callback=self._on_disconnect,
                    max_attempts=3,
                    use_services_cache=False,
                )
                if not self._has_write_characteristic():
                    raise BleakError(
                        f"Characteristic {WRITE_CHARACTERISTIC_UUID} not found on "
                        f"{self.mac_address} even after refreshing services"
                    )

            # Read device information if available
            await self._read_device_info()

            # Log all BLE services and characteristics for debugging
            await self._log_ble_characteristics()

            # Set up notification handler for status updates
            try:
                await self._client.start_notify(
                    NOTIFY_CHARACTERISTIC_UUID, self._notification_handler
                )
                _LOGGER.info("📡 Set up notifications on %s", NOTIFY_CHARACTERISTIC_UUID)
            except BleakError as err:
                _LOGGER.debug("Could not set up notifications (train may not support them): %s", err)

            self._connected = True
            self._retry_count = 0
            _LOGGER.info("Connected to Lionel train at %s", self.mac_address)
            self._notify_state_change()

        except (BleakError, asyncio.TimeoutError) as err:
            _LOGGER.error("Failed to connect to train: %s", err)
            await self._async_teardown_client()
            raise

    async def _notification_handler(self, sender: int, data: bytearray) -> None:
        """Handle notifications from the train."""
        _LOGGER.debug("Received notification: %s", data.hex())

        # Data arriving proves the link is up; recover if we had marked it down
        if not self._connected and self._client is not None and self._client.is_connected:
            _LOGGER.debug("Notification received while marked disconnected; restoring")
            self._connected = True
        
        # Store the raw notification hex string
        self._last_notification_hex = data.hex()
        
        # Parse locomotive status data based on protocol analysis
        if len(data) >= 8 and data[0] == 0x00 and data[1] == 0x81 and data[2] == 0x02:
            # This is train status data: [0x00, 0x81, 0x02, speed, direction, 0x03, 0x0C, flags]
            try:
                self._speed = int((data[3] / 31) * 100)  # Convert 0-31 to 0-100%
                self._direction_forward = data[4] == 0x01
                
                # Parse flags byte (data[7])
                flags = data[7]
                self._lights_on = (flags & 0x04) != 0
                self._bell_on = (flags & 0x02) != 0
                
                _LOGGER.debug("Parsed train status: speed=%d%%, forward=%s, lights=%s, bell=%s", 
                             self._speed, self._direction_forward, self._lights_on, self._bell_on)
                
                # Notify entities of state change
                self._notify_state_change()
                
            except (IndexError, ValueError) as err:
                _LOGGER.debug("Error parsing train status: %s", err)
        else:
            # For any notification, notify state change to update the hex sensor
            self._notify_state_change()

    async def _read_device_info(self) -> None:
        """Read device information characteristics."""
        device_info_chars = {
            MODEL_NUMBER_CHAR_UUID: "_model_number",
            SERIAL_NUMBER_CHAR_UUID: "_serial_number", 
            FIRMWARE_REVISION_CHAR_UUID: "_firmware_revision",
            HARDWARE_REVISION_CHAR_UUID: "_hardware_revision",
            SOFTWARE_REVISION_CHAR_UUID: "_software_revision",
            MANUFACTURER_NAME_CHAR_UUID: "_manufacturer_name",
        }
        
        for char_uuid, attr_name in device_info_chars.items():
            try:
                result = await self._client.read_gatt_char(char_uuid)
                value = result.decode('utf-8', errors='ignore').strip()
                if value:
                    setattr(self, attr_name, value)
                    _LOGGER.debug("Read %s: %s", attr_name, value)
            except BleakError:
                _LOGGER.debug("Could not read characteristic %s", char_uuid)

    async def _log_ble_characteristics(self) -> None:
        """Log all BLE services and characteristics for debugging and discover dynamic characteristics."""
        try:
            _LOGGER.debug("=== BLE Service Discovery for %s ===", self.mac_address)
            
            services = self._client.services
            # Convert to list to get length safely
            service_list = list(services)
            _LOGGER.debug("Found %d services", len(service_list))
            
            # Store discovered characteristics for dynamic usage
            self._discovered_write_char = None
            self._discovered_notify_char = None
            self._discovered_lionchief_service = None
            
            service_count = 0
            for service in service_list:
                service_count += 1
                _LOGGER.debug("Service %d: %s (UUID: %s)", service_count, service.description, service.uuid)
                
                # Check if this might be the LionChief control service
                # Look for services with writable characteristics that aren't standard BLE services
                is_potential_lionchief = (
                    str(service.uuid).lower() not in [
                        "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
                        "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
                        "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
                        "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute
                    ]
                )
                
                char_count = 0
                for char in service.characteristics:
                    char_count += 1
                    properties = []
                    has_write = False
                    has_notify = False
                    
                    if "read" in char.properties:
                        properties.append("READ")
                    if "write" in char.properties:
                        properties.append("WRITE")
                        has_write = True
                    if "write-without-response" in char.properties:
                        properties.append("WRITE-NO-RESP")
                        has_write = True
                    if "notify" in char.properties:
                        properties.append("NOTIFY")
                        has_notify = True
                    if "indicate" in char.properties:
                        properties.append("INDICATE")
                        has_notify = True
                    
                    _LOGGER.debug("  Char %d: %s (UUID: %s) [%s]", 
                               char_count, char.description, char.uuid, ", ".join(properties))
                    
                    # Identify potential LionChief characteristics
                    if is_potential_lionchief:
                        if has_write and not self._discovered_write_char:
                            self._discovered_write_char = str(char.uuid)
                            _LOGGER.debug("    *** POTENTIAL LIONCHIEF WRITE CHARACTERISTIC ***")
                        if has_notify and not self._discovered_notify_char:
                            self._discovered_notify_char = str(char.uuid)
                            _LOGGER.debug("    *** POTENTIAL LIONCHIEF NOTIFY CHARACTERISTIC ***")
                        
                        if has_write or has_notify:
                            self._discovered_lionchief_service = str(service.uuid)
                    
                    # Try to read characteristics that support reading (with better error handling)
                    if "read" in char.properties:
                        try:
                            _LOGGER.debug("    Attempting to read characteristic value...")
                            value = await self._client.read_gatt_char(char.uuid)
                            if value and len(value) <= 50:  # Increased limit and null check
                                try:
                                    # Try to decode as string first
                                    decoded = value.decode('utf-8').strip('\x00')
                                    _LOGGER.debug("    Value (text): '%s'", decoded)
                                except UnicodeDecodeError:
                                    # Fall back to hex
                                    _LOGGER.debug("    Value (hex): %s", value.hex())
                            elif value:
                                _LOGGER.debug("    Value: <large data, %d bytes>", len(value))
                        except Exception as err:
                            _LOGGER.debug("    Could not read value: %s", err)
                
                _LOGGER.debug("  Found %d characteristics in this service", char_count)
                            
            _LOGGER.debug("=== End BLE Service Discovery ===")
            
            # Log discovered LionChief characteristics at debug level
            if self._discovered_lionchief_service:
                _LOGGER.debug("🎯 DISCOVERED LIONCHIEF SERVICE: %s", self._discovered_lionchief_service)
            if self._discovered_write_char:
                _LOGGER.debug("🎯 DISCOVERED WRITE CHARACTERISTIC: %s", self._discovered_write_char)
            if self._discovered_notify_char:
                _LOGGER.debug("🎯 DISCOVERED NOTIFY CHARACTERISTIC: %s", self._discovered_notify_char)
                
            # Update constants if we found better characteristics
            if self._discovered_write_char and self._discovered_write_char != WRITE_CHARACTERISTIC_UUID:
                _LOGGER.info("💡 Consider updating WRITE_CHARACTERISTIC_UUID to: %s", self._discovered_write_char)
            if self._discovered_notify_char and self._discovered_notify_char != NOTIFY_CHARACTERISTIC_UUID:
                _LOGGER.info("💡 Consider updating NOTIFY_CHARACTERISTIC_UUID to: %s", self._discovered_notify_char)
            
        except Exception as err:
            _LOGGER.error("Error during BLE service discovery: %s", err)
            import traceback
            _LOGGER.error("Full traceback: %s", traceback.format_exc())

    async def async_send_command(self, command_data: list[int]) -> bool:
        """Send a command to the train."""
        self._user_disconnected = False
        async with self._lock:
            # Try to connect if not connected
            if not self.connected:
                try:
                    await self._async_connect_locked()
                except (BleakError, asyncio.TimeoutError) as err:
                    _LOGGER.error("Failed to connect before sending command: %s", err)
                    return False

            # Always use the known-good write characteristic UUID
            write_char_uuid = WRITE_CHARACTERISTIC_UUID
            
            # Retry command sending with better error handling
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    await self._client.write_gatt_char(
                        write_char_uuid, bytearray(command_data)
                    )
                    hex_string = ''.join(f'{b:02x}' for b in command_data)
                    _LOGGER.info("✅ Sent command successfully to %s: %s (hex: %s)", 
                               write_char_uuid, command_data, hex_string)
                    
                    # Update the status sensor with the sent command
                    self._last_notification_hex = hex_string
                    self._notify_state_change()
                    
                    return True

                except (BleakError, asyncio.TimeoutError, AttributeError) as err:
                    _LOGGER.warning("Failed to send command to %s (attempt %d/%d): %s", 
                                  write_char_uuid, attempt + 1, max_retries, err)
                    self._connected = False
                    if "not found" in str(err).lower():
                        # Stale service cache: make the reconnect rediscover services
                        await self._async_clear_cache_and_teardown()

                    # Try to reconnect on subsequent attempts
                    if attempt < max_retries - 1:
                        try:
                            await asyncio.sleep(0.5 * (attempt + 1))  # Exponential backoff
                            await self._async_connect_locked()
                        except (BleakError, asyncio.TimeoutError):
                            _LOGGER.debug("Reconnection attempt %d failed", attempt + 1)
                            continue
                    else:
                        _LOGGER.error("Failed to send command after %d attempts: %s", max_retries, err)
                        
            return False

    async def async_set_speed(self, speed: int) -> bool:
        """Set train speed (0-100)."""
        if not 0 <= speed <= 100:
            raise ValueError("Speed must be between 0 and 100")
        
        # Convert 0-100 to 0-31 (0x00-0x1F) hex scale
        hex_speed = int((speed / 100) * 31)
        command = build_simple_command(0x45, [hex_speed])
        
        success = await self.async_send_command(command)
        if success:
            self._speed = speed
            self._notify_state_change()
        return success

    async def async_set_direction(self, forward: bool) -> bool:
        """Set train direction."""
        direction_value = 0x01 if forward else 0x02
        command = build_simple_command(0x46, [direction_value])
        
        success = await self.async_send_command(command)
        if success:
            self._direction_forward = forward
        return success

    async def async_set_lights(self, on: bool) -> bool:
        """Set train lights."""
        command = build_simple_command(0x51, [0x01 if on else 0x00])
        success = await self.async_send_command(command)
        if success:
            self._lights_on = on
        return success

    async def async_set_horn(self, on: bool) -> bool:
        """Set train horn."""
        command = build_simple_command(0x48, [0x01 if on else 0x00])
        success = await self.async_send_command(command)
        if success:
            self._horn_on = on
        return success

    async def async_set_bell(self, on: bool) -> bool:
        """Set train bell."""
        command = build_simple_command(0x47, [0x01 if on else 0x00])
        success = await self.async_send_command(command)
        if success:
            self._bell_on = on
        return success

    async def async_play_announcement(self, announcement_code: int) -> bool:
        """Play announcement sound."""
        command = build_simple_command(0x4D, [announcement_code, 0x00])
        return await self.async_send_command(command)

    async def async_disconnect(self) -> bool:
        """Disconnect from train."""
        command = build_simple_command(0x4B, [0x00, 0x00])
        success = await self.async_send_command(command)
        if success:
            # Stay disconnected (e.g. to hand the train to the LionChief app)
            # until Reconnect is pressed or another command is sent.
            self._user_disconnected = True
        return success

    async def async_force_reconnect(self) -> bool:
        """Drop any existing connection and connect again from scratch."""
        _LOGGER.info("Force reconnecting to Lionel train at %s", self.mac_address)
        self._user_disconnected = False
        if self._connect_task and not self._connect_task.done():
            self._connect_task.cancel()

        async with self._lock:
            await self._async_teardown_client()
        self._notify_state_change()
        await asyncio.sleep(1.0)

        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                async with self._lock:
                    await self._async_connect_locked()
                _LOGGER.info("Successfully reconnected to train")
                return True
            except (BleakError, asyncio.TimeoutError) as err:
                _LOGGER.debug("Connection attempt %d/%d failed: %s", attempt + 1, max_attempts, err)
                if attempt < max_attempts - 1:
                    await asyncio.sleep((attempt + 1) * 2.0)  # 2s, 4s, 6s, 8s

        _LOGGER.error("Failed to reconnect to %s after %d attempts", self.mac_address, max_attempts)
        return False

    # Advanced feature control methods
    async def async_set_master_volume(self, volume: int) -> bool:
        """Set master volume (0-7)."""
        if not 0 <= volume <= 7:
            raise ValueError("Volume must be between 0 and 7")
        
        command = build_simple_command(CMD_MASTER_VOLUME, [volume])
        success = await self.async_send_command(command)
        if success:
            self._master_volume = volume
            self._notify_state_change()
        return success

    async def async_set_sound_volume(self, sound_source: int, volume: int, pitch: int = None) -> bool:
        """Set volume and optionally pitch for specific sound source."""
        if not 0 <= volume <= 7:
            raise ValueError("Volume must be between 0 and 7")
        if pitch is not None and not -2 <= pitch <= 2:
            raise ValueError("Pitch must be between -2 and 2")
        
        # Use simple command for better compatibility
        if pitch is not None:
            command = build_simple_command(CMD_SOUND_VOLUME, [sound_source, volume, pitch & 0xFF])
        else:
            command = build_simple_command(CMD_SOUND_VOLUME, [sound_source, volume])
        
        success = await self.async_send_command(command)
        
        if success:
            # Update state tracking based on sound source
            if sound_source == SOUND_SOURCE_HORN:
                self._horn_volume = volume
                if pitch is not None:
                    self._horn_pitch = pitch
            elif sound_source == SOUND_SOURCE_BELL:
                self._bell_volume = volume
                if pitch is not None:
                    self._bell_pitch = pitch
            elif sound_source == SOUND_SOURCE_SPEECH:
                self._speech_volume = volume
                if pitch is not None:
                    self._speech_pitch = pitch
            elif sound_source == SOUND_SOURCE_ENGINE:
                self._engine_volume = volume
                if pitch is not None:
                    self._engine_pitch = pitch
            
            self._notify_state_change()
        return success

    async def async_set_smoke(self, on: bool) -> bool:
        """Set smoke unit on/off."""
        command = build_simple_command(CMD_SMOKE, [0x01 if on else 0x00])
        success = await self.async_send_command(command)
        if success:
            self._smoke_on = on
            self._notify_state_change()
        return success
