"""
Config flow for BACnet IP integration.

Provides a multi-step GUI configuration:
  Step 1 (user)          – Network settings: local IP/port, BBMD/Foreign Device config
  Step 2 (discovery)     – Who-Is device discovery, user selects one device
  Step 3 (select_objects)– Read object list from device, user picks objects with "Select All"
  reconfigure            – Change network settings / device address of an entry
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from bacpypes3.pdu import Address
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_BBMD_ADDRESS,
    CONF_BBMD_TTL,
    CONF_DEVICE_ADDRESS,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_FIRMWARE_VERSION,
    CONF_LOCAL_DEVICE_INSTANCE,
    CONF_LOCAL_IP,
    CONF_LOCAL_PORT,
    CONF_MODEL_NAME,
    CONF_SELECT_ALL,
    CONF_SELECT_TYPES,
    CONF_SELECTED_OBJECTS,
    CONF_SHARE_USAGE,
    CONF_SOFTWARE_VERSION,
    CONF_TARGET_ADDRESS,
    CONF_TARGET_DEVICE_ID,
    CONF_USE_BBMD,
    CONF_VENDOR_NAME,
    DEFAULT_BBMD_TTL,
    DEFAULT_PORT,
    DOMAIN,
    LOCAL_DEVICE_INSTANCE_MAX,
    LOCAL_DEVICE_INSTANCE_MIN,
    MAX_BBMD_TTL,
    MAX_LOCAL_PORT,
    MIN_BBMD_TTL,
    MIN_LOCAL_PORT,
    SITE_URL,
)
from .helpers import async_local_interface, bbmd_key, port_bbmds, port_device_instance
from .helpers import mask_address as _mask_address
from .helpers import object_key as _object_key
from .helpers import object_label as _object_label
from .helpers import object_picker as _object_picker
from .helpers import object_type_options as _object_type_options
from .helpers import select_objects_by_key as _select_objects_by_key

_LOGGER = logging.getLogger(__name__)

# A TTL outside this range cannot be registered at all: BACpypes3 raises on
# zero or less, and the two-byte BVLL field truncates anything above 65535
# (65536 would register with a TTL of 0).
_BBMD_TTL = vol.All(vol.Coerce(int), vol.Range(min=MIN_BBMD_TTL, max=MAX_BBMD_TTL))
# Port 0 lets the OS pick a different port at every start, so nothing can be
# configured to reach us and no second entry ever shares the client; above
# 65535 the bind raises OverflowError, which reads as "cannot connect".
_LOCAL_PORT = vol.All(
    vol.Coerce(int), vol.Range(min=MIN_LOCAL_PORT, max=MAX_LOCAL_PORT)
)


def _validate_ip(ip_string: str) -> bool:
    """Return True if *ip_string* is a valid IPv4 address (or empty for auto)."""
    if not ip_string:
        return True  # empty = auto-detect
    try:
        ipaddress.IPv4Address(ip_string)
        return True
    except ValueError:
        return False


def _validate_local_ip(ip_string: str) -> bool:
    """Return True if *ip_string* is a valid local address (or empty for auto).

    Accepts an optional CIDR prefix, e.g. "192.168.10.11/24". BACpypes3 derives
    the broadcast address from that prefix; without it the address is an implicit
    /32 whose broadcast address is itself, so no broadcast socket is opened and
    every Who-Is raises RuntimeError("no broadcast").
    """
    if not ip_string:
        return True  # empty = auto-detect
    try:
        ipaddress.IPv4Interface(ip_string)
        return True
    except ValueError:
        return False


def _validate_target_address(addr: str) -> bool:
    """Return True if *addr* is empty (auto-detect) or a syntactically valid
    BACnet address for a target device.

    Delegates to bacpypes3's own Address parser instead of reimplementing its
    address-format rules, so this accepts anything the client can actually
    address — a local station (IP or IP:port) as well as a remote-station
    address behind a router (e.g. "20000:1"), which a plain-IPv4 validator
    rejects outright.
    """
    if not addr:
        return True  # empty = auto-detect / broadcast discovery
    try:
        Address(addr)
        return True
    except (ValueError, RuntimeError):
        return False


def _validate_bbmd_address(addr: str) -> bool:
    """Validate a BBMD address in 'IP:port' or plain 'IP' format."""
    if not addr:
        return False
    parts = addr.rsplit(":", 1)
    ip_part = parts[0]
    if not _validate_ip(ip_part):
        return False
    if len(parts) == 2:
        try:
            port = int(parts[1])
            return 1 <= port <= 65535
        except ValueError:
            return False
    return True


def _network_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Validate the network fields shared by the user and reconfigure steps."""
    errors: dict[str, str] = {}
    local_ip = user_input.get(CONF_LOCAL_IP, "").strip()
    if local_ip and not _validate_local_ip(local_ip):
        errors["base"] = "invalid_ip"

    # Accepts IP[:port] or a remote-station "network:instance" address
    # behind a router (issue #22).
    target_address = user_input.get(CONF_TARGET_ADDRESS, "").strip()
    if target_address and not _validate_target_address(target_address):
        errors[CONF_TARGET_ADDRESS] = "invalid_ip"

    bbmd_address = user_input.get(CONF_BBMD_ADDRESS, "").strip()
    if user_input.get(CONF_USE_BBMD, False) and not _validate_bbmd_address(
        bbmd_address
    ):
        errors[CONF_BBMD_ADDRESS] = "invalid_ip"
    return errors


def _bbmd_conflict(
    hass: Any, user_input: dict[str, Any], exclude_entry_id: str | None = None
) -> bool:
    """True if the port's shared client would not use this BBMD (#286)."""
    if not user_input.get(CONF_USE_BBMD, False):
        return False
    found, bbmds = port_bbmds(
        hass,
        user_input.get(CONF_LOCAL_PORT, DEFAULT_PORT),
        exclude_entry_id=exclude_entry_id,
    )
    return found and bbmd_key(user_input.get(CONF_BBMD_ADDRESS, "")) not in bbmds


# ---------------------------------------------------------------------------
# Config Flow
# ---------------------------------------------------------------------------


class BACnetConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the BACnet IP config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialise flow-level state used across steps."""
        self._network_config: dict[str, Any] = {}
        self._discovered_devices: list[dict[str, Any]] = []
        self._selected_device: dict[str, Any] = {}
        self._discovered_objects: list[dict[str, Any]] = []
        self._client: Any | None = None  # BACnetClient instance during flow
        self._borrowed_client: bool = (
            False  # True when reusing an existing entry's client
        )
        self._removed = False  # set by async_remove()
        # Device instance drawn for a port no entry uses yet (#264), so the
        # flow's own client and the entry it creates announce the same one.
        self._drawn_instances: dict[int, int] = {}

    async def async_step_unignore(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle flow cancellation / cleanup.

        Ensures the BACnet client is disconnected if the user abandons
        the config flow mid-way (e.g. closes the browser tab).
        """
        await self._cleanup_client()
        return self.async_abort(reason="already_configured")

    @callback
    def async_remove(self) -> None:
        """Clean up resources when the flow is removed/aborted.

        Called by HA when the user closes the config flow dialog,
        navigates away, or the flow is otherwise garbage-collected.
        Without this, the UDP socket stays bound for the lifetime of
        the HA process, blocking any subsequent config flow attempt.

        NOTE: HA calls this synchronously (not awaited), so we must
        schedule the async cleanup as a background task.
        """
        _LOGGER.debug("Config flow removed — scheduling BACnet client cleanup")
        self._removed = True
        self.hass.async_create_task(self._cleanup_client())

    async def _cleanup_client(self) -> None:
        """Disconnect the BACnet client if it was created during the flow.

        Borrowed clients (reused from an existing config entry) are NOT
        disconnected — they belong to the running entry's coordinator.
        """
        if self._client is not None:
            if not self._borrowed_client:
                try:
                    await self._client.disconnect()
                except Exception:  # noqa: BLE001 — best-effort cleanup, must not raise
                    _LOGGER.debug("Client cleanup error (ignored)")
            else:
                _LOGGER.debug("Releasing borrowed client (not disconnecting)")
            self._client = None
            self._borrowed_client = False

    def _local_device_instance(self, local_port: int) -> int | None:
        """The device instance a new entry on *local_port* gets (#264).

        Entries on one port share a client, so a new one takes over what is
        already in use there — including nothing stored, the instance derived
        from local IP and port that entries from before #264 keep. Only the
        first entry on a port draws a number of its own: a random one, since
        deriving it from an empty local IP gave every default installation
        the same instance.
        """
        found, instance = port_device_instance(self.hass, local_port)
        if found:
            return instance
        return self._drawn_instances.setdefault(
            local_port,
            random.randint(LOCAL_DEVICE_INSTANCE_MIN, LOCAL_DEVICE_INSTANCE_MAX),
        )

    def _find_existing_client(self, local_port: int):
        """Return an already-connected BACnetClient bound to *local_port*, if any.

        Loaded config entries share one client per local port (see
        ``hass.data[DOMAIN]["_port_clients"]`` in __init__.py). Reusing it
        for discovery / object reads avoids a duplicate UDP bind.
        """
        shared = self.hass.data.get(DOMAIN, {}).get("_port_clients", {}).get(local_port)
        client = shared["client"] if shared else None
        if client is not None and getattr(client, "_app", None) is not None:
            _LOGGER.debug("Reusing existing BACnet client (port %d)", local_port)
            return client
        return None

    # ------------------------------------------------------------------
    # Step 1: Network / BBMD configuration
    # ------------------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 — configure the BACnet/IP network interface and optional BBMD."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # --- Validate inputs ---
            errors = _network_errors(user_input)
            local_ip = user_input.get(CONF_LOCAL_IP, "").strip()
            target_address = user_input.get(CONF_TARGET_ADDRESS, "").strip()
            use_bbmd = user_input.get(CONF_USE_BBMD, False)
            bbmd_address = user_input.get(CONF_BBMD_ADDRESS, "").strip()

            if not errors and _bbmd_conflict(self.hass, user_input):
                errors["base"] = "port_bbmd_conflict"

            if not errors:
                # Store network config and move to discovery
                self._network_config = {
                    CONF_LOCAL_IP: local_ip,
                    CONF_LOCAL_PORT: user_input.get(CONF_LOCAL_PORT, DEFAULT_PORT),
                    CONF_TARGET_ADDRESS: target_address,
                    CONF_TARGET_DEVICE_ID: user_input.get(CONF_TARGET_DEVICE_ID, 0)
                    or 0,
                    CONF_USE_BBMD: use_bbmd,
                    CONF_BBMD_ADDRESS: bbmd_address if use_bbmd else "",
                    CONF_BBMD_TTL: user_input.get(CONF_BBMD_TTL, DEFAULT_BBMD_TTL)
                    if use_bbmd
                    else DEFAULT_BBMD_TTL,
                }
                return await self.async_step_discovery()

        # --- Build the form schema ---
        schema = vol.Schema(
            {
                vol.Optional(CONF_LOCAL_IP, default=""): str,
                vol.Optional(CONF_LOCAL_PORT, default=DEFAULT_PORT): _LOCAL_PORT,
                vol.Optional(CONF_TARGET_ADDRESS, default=""): str,
                vol.Optional(CONF_TARGET_DEVICE_ID, default=0): vol.Coerce(int),
                vol.Optional(CONF_USE_BBMD, default=False): bool,
                vol.Optional(CONF_BBMD_ADDRESS, default=""): str,
                vol.Optional(CONF_BBMD_TTL, default=DEFAULT_BBMD_TTL): _BBMD_TTL,
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Step 2: Device discovery via Who-Is
    # ------------------------------------------------------------------

    async def async_step_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2 — discover BACnet devices and let the user pick one."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # User selected a device — store it and move to object selection
            selected_key = user_input[CONF_DEVICE_ID]
            for dev in self._discovered_devices:
                if str(dev["device_id"]) == selected_key:
                    self._selected_device = dev
                    break
            else:
                errors["base"] = "unknown"

            if not errors:
                # Check if this device is already configured
                await self.async_set_unique_id(str(self._selected_device["device_id"]))
                self._abort_if_unique_id_configured()
                return await self.async_step_select_objects()

        # --- Perform discovery ---
        if not self._discovered_devices:
            # Clean up any client from a previous attempt so the UDP
            # port is released before we try to bind it again.
            await self._cleanup_client()

            # Try to borrow an already-connected client on the same port
            # to avoid a duplicate UDP bind error.
            local_port = self._network_config[CONF_LOCAL_PORT]
            existing = self._find_existing_client(local_port)

            if existing is not None:
                client = existing
                borrowed = True
                _LOGGER.debug(
                    "Borrowed existing BACnet client for discovery (port %d)",
                    local_port,
                )
            else:
                from .bacnet_client import BACnetClient  # noqa: WPS433

                local_ip = self._network_config[CONF_LOCAL_IP]
                client = BACnetClient(
                    local_ip=local_ip,
                    local_port=local_port,
                    device_instance=self._local_device_instance(local_port),
                    interface=await async_local_interface(self.hass, local_ip),
                )
                borrowed = False

            try:
                if not borrowed:
                    # connect() creates Normal or ForeignApplication depending
                    # on whether a BBMD address is provided.
                    bbmd_addr = None
                    if self._network_config[CONF_USE_BBMD]:
                        bbmd_addr = self._network_config[CONF_BBMD_ADDRESS]
                    await client.connect(
                        bbmd_address=bbmd_addr,
                        bbmd_ttl=self._network_config.get(CONF_BBMD_TTL, 900),
                    )

                # Check if user specified a target address (manual entry)
                target = self._network_config.get(CONF_TARGET_ADDRESS, "")
                if target:
                    # Manual device entry — skip broadcast, unicast to device
                    # Append default BACnet port if not specified
                    if ":" not in target:
                        target = f"{target}:47808"
                    target_dev_id = self._network_config.get(CONF_TARGET_DEVICE_ID, 0)
                    _LOGGER.debug(
                        "Manual device entry: target=%s, device_id=%s",
                        _mask_address(target),
                        target_dev_id,
                    )
                    device_info = await client.read_device_info(
                        target, device_id=target_dev_id or None
                    )
                    if device_info:
                        self._discovered_devices = [device_info]
                        _LOGGER.info(
                            "Found device: id=%s, name=%s, address=%s",
                            device_info.get("device_id"),
                            device_info.get("device_name"),
                            _mask_address(device_info.get("address", "")),
                        )
                    else:
                        _LOGGER.warning(
                            "Device unreachable at %s (device_id=%s)",
                            _mask_address(target),
                            target_dev_id,
                        )
                        errors["base"] = "device_unreachable"
                else:
                    # Who-Is discovery — targeted if a device ID was provided,
                    # global broadcast otherwise.
                    target_dev_id = self._network_config.get(CONF_TARGET_DEVICE_ID, 0)
                    self._discovered_devices = await client.discover_devices(
                        timeout=5,
                        target_device_id=target_dev_id or None,
                    )
                    _LOGGER.debug(
                        "Who-Is discovery (device_id=%s) found %d device(s)",
                        target_dev_id or "any",
                        len(self._discovered_devices),
                    )
            except asyncio.CancelledError:
                _LOGGER.warning("Discovery was cancelled")
                errors["base"] = "timeout"
                if not borrowed and client is not None:
                    await client.disconnect()
                client = None
                borrowed = False
            except Exception as exc:
                _LOGGER.exception("Discovery failed (%s)", type(exc).__name__)
                errors["base"] = "cannot_connect"
                # Connection failed — disconnect immediately so the port
                # is released for the next retry (only own clients).
                if not borrowed:
                    await client.disconnect()
                client = None
                borrowed = False
            finally:
                self._client = client  # keep for object reads (may be None)
                self._borrowed_client = borrowed
                # Client stays open until flow ends or we close it. Closed
                # during discovery, async_remove() found no client to clean up.
                if self._removed:
                    await self._cleanup_client()

        if not errors and not self._discovered_devices:
            errors["base"] = "no_devices_found"

        if errors:
            # Go back to network step on hard errors
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema(
                    {
                        vol.Optional(
                            CONF_LOCAL_IP,
                            default=self._network_config.get(CONF_LOCAL_IP, ""),
                        ): str,
                        vol.Optional(
                            CONF_LOCAL_PORT,
                            default=self._network_config.get(
                                CONF_LOCAL_PORT, DEFAULT_PORT
                            ),
                        ): _LOCAL_PORT,
                        vol.Optional(
                            CONF_TARGET_ADDRESS,
                            default=self._network_config.get(CONF_TARGET_ADDRESS, ""),
                        ): str,
                        vol.Optional(
                            CONF_TARGET_DEVICE_ID,
                            default=self._network_config.get(CONF_TARGET_DEVICE_ID, 0),
                        ): vol.Coerce(int),
                        vol.Optional(
                            CONF_USE_BBMD,
                            default=self._network_config.get(CONF_USE_BBMD, False),
                        ): bool,
                        vol.Optional(
                            CONF_BBMD_ADDRESS,
                            default=self._network_config.get(CONF_BBMD_ADDRESS, ""),
                        ): str,
                        vol.Optional(
                            CONF_BBMD_TTL,
                            default=self._network_config.get(
                                CONF_BBMD_TTL, DEFAULT_BBMD_TTL
                            ),
                        ): _BBMD_TTL,
                    }
                ),
                errors=errors,
            )

        # --- If only one device found (e.g. manual entry), auto-select it ---
        if len(self._discovered_devices) == 1 and user_input is None:
            self._selected_device = self._discovered_devices[0]
            await self.async_set_unique_id(str(self._selected_device["device_id"]))
            self._abort_if_unique_id_configured()
            return await self.async_step_select_objects()

        # --- Build device selection dropdown ---
        device_options = {
            str(
                dev["device_id"]
            ): f"{dev.get('device_name', 'Device')} (ID {dev['device_id']}, {dev.get('address', '?')})"
            for dev in self._discovered_devices
        }

        schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_ID): vol.In(device_options),
            }
        )

        return self.async_show_form(
            step_id="discovery",
            data_schema=schema,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Step 3: Object selection with "Select All"
    # ------------------------------------------------------------------

    async def async_step_select_objects(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 3 — read objects from the selected device, let user pick which to import."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # --- Process selection ---
            # Use user-provided name or fall back to discovered name
            device_name = user_input.get(CONF_DEVICE_NAME) or self._selected_device.get(
                "device_name", "BACnet Device"
            )
            select_all = user_input.get(CONF_SELECT_ALL, False)
            if select_all:
                selected_keys = [_object_key(obj) for obj in self._discovered_objects]
            else:
                types = {int(t) for t in user_input.get(CONF_SELECT_TYPES, [])}
                selected_keys = [
                    *user_input.get(CONF_SELECTED_OBJECTS, []),
                    *(
                        _object_key(obj)
                        for obj in self._discovered_objects
                        if obj["object_type"] in types
                    ),
                ]

            if not selected_keys:
                errors["base"] = "no_objects_selected"
            else:
                # Build the final object list with full metadata
                selected_objects = _select_objects_by_key(
                    self._discovered_objects, selected_keys
                )

                # Clean up the client used during flow
                await self._cleanup_client()

                # The user saw the usage checkbox: no Repairs question later
                reporter = self.hass.data.get(DOMAIN, {}).get("_telemetry")
                if reporter is not None:
                    await reporter.async_mark_asked()

                # --- Create the config entry ---
                device_instance = self._local_device_instance(
                    self._network_config.get(CONF_LOCAL_PORT, DEFAULT_PORT)
                )
                return self.async_create_entry(
                    title=device_name,
                    data={
                        **self._network_config,
                        # Absent when the port's entries predate #264.
                        **(
                            {}
                            if device_instance is None
                            else {CONF_LOCAL_DEVICE_INSTANCE: device_instance}
                        ),
                        CONF_DEVICE_ID: self._selected_device["device_id"],
                        CONF_DEVICE_NAME: device_name,
                        CONF_DEVICE_ADDRESS: self._selected_device.get("address", ""),
                        CONF_VENDOR_NAME: self._selected_device.get("vendor_name", ""),
                        CONF_MODEL_NAME: self._selected_device.get("model_name", ""),
                        CONF_FIRMWARE_VERSION: self._selected_device.get(
                            "firmware_version", ""
                        ),
                        CONF_SOFTWARE_VERSION: self._selected_device.get(
                            "software_version", ""
                        ),
                        CONF_SELECTED_OBJECTS: selected_objects,
                    },
                    options={
                        CONF_SHARE_USAGE: bool(user_input.get(CONF_SHARE_USAGE, False))
                    },
                )

        # --- Read object list from device (first visit to this step) ---
        if not self._discovered_objects:
            if self._client is None:
                _LOGGER.error("Cannot read objects — BACnet client is None")
                errors["base"] = "cannot_connect"
            else:
                try:
                    _LOGGER.debug(
                        "Reading object list from device %s at %s",
                        self._selected_device.get("device_id"),
                        _mask_address(self._selected_device.get("address")),
                    )
                    self._discovered_objects = await self._client.read_object_list(
                        device_address=self._selected_device.get("address", ""),
                        device_id=self._selected_device["device_id"],
                    )
                    _LOGGER.debug(
                        "Object list read complete: %d objects found",
                        len(self._discovered_objects),
                    )
                    if self._discovered_objects:
                        _LOGGER.debug(
                            "First object sample: %s", self._discovered_objects[0]
                        )
                except asyncio.CancelledError:
                    _LOGGER.warning(
                        "Object list read was cancelled for device %s",
                        self._selected_device.get("device_id"),
                    )
                    errors["base"] = "timeout"
                except Exception as exc:
                    _LOGGER.exception(
                        "Failed to read object list from device %s (%s)",
                        self._selected_device.get("device_id"),
                        type(exc).__name__,
                    )
                    errors["base"] = "no_objects_found"

        if not errors and not self._discovered_objects:
            errors["base"] = "no_objects_found"

        # Without objects there is nothing to pick; with them, an empty
        # selection shows its error above the list so the user can retry
        if errors and not self._discovered_objects:
            return self.async_show_form(
                step_id="select_objects",
                data_schema=vol.Schema({}),
                errors=errors,
            )

        # --- Build multi-select checkbox list ---
        try:
            object_options: dict[str, str] = {
                _object_key(obj): _object_label(obj) for obj in self._discovered_objects
            }
            _LOGGER.debug(
                "Building select_objects form with %d options: %s",
                len(object_options),
                list(object_options.keys()),
            )

            default_name = self._selected_device.get("device_name", "BACnet Device")

            schema = vol.Schema(
                {
                    vol.Optional(CONF_DEVICE_NAME, default=default_name): str,
                    vol.Optional(CONF_SELECT_ALL, default=False): bool,
                    vol.Optional(CONF_SELECT_TYPES, default=[]): cv.multi_select(
                        _object_type_options(self._discovered_objects)
                    ),
                    # A searchable dropdown with nothing preselected: devices
                    # can have hundreds of objects (issue #90)
                    vol.Optional(CONF_SELECTED_OBJECTS, default=[]): _object_picker(
                        object_options
                    ),
                    vol.Optional(CONF_SHARE_USAGE, default=False): bool,
                }
            )
        except Exception as exc:
            _LOGGER.exception(
                "Failed to build object selection form (%s)", type(exc).__name__
            )
            errors["base"] = "unknown"
            return self.async_show_form(
                step_id="select_objects",
                data_schema=vol.Schema({}),
                errors=errors,
            )

        return self.async_show_form(
            step_id="select_objects",
            data_schema=schema,
            errors=errors,
            description_placeholders={"site_url": SITE_URL},
        )

    # ------------------------------------------------------------------
    # Reconfigure: change network settings / device address in place
    # ------------------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Change local IP/port, BBMD and the device address without re-adding.

        Entities, their history and all options are kept; the entry reloads
        with the new settings.
        """
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = _network_errors(user_input)
            device_address = user_input.get(CONF_DEVICE_ADDRESS, "").strip()
            if not device_address or not _validate_target_address(device_address):
                errors[CONF_DEVICE_ADDRESS] = "invalid_ip"
            # An entry that already uses a BBMD on this port may change it:
            # entries sharing one can only be moved one at a time.
            own_bbmd = entry.data.get(CONF_USE_BBMD) and entry.data.get(
                CONF_LOCAL_PORT, DEFAULT_PORT
            ) == user_input.get(CONF_LOCAL_PORT, DEFAULT_PORT)
            if (
                not errors
                and not own_bbmd
                and _bbmd_conflict(self.hass, user_input, entry.entry_id)
            ):
                errors["base"] = "port_bbmd_conflict"
            if not errors:
                use_bbmd = user_input.get(CONF_USE_BBMD, False)
                local_port = user_input.get(CONF_LOCAL_PORT, DEFAULT_PORT)
                data = dict(entry.data)
                # Moving to a port other entries use: take over their device
                # instance (or their lack of one), as a new entry would. On a
                # port of its own the entry keeps what it has.
                found, instance = port_device_instance(
                    self.hass, local_port, exclude_entry_id=entry.entry_id
                )
                if found:
                    data.pop(CONF_LOCAL_DEVICE_INSTANCE, None)
                    if instance is not None:
                        data[CONF_LOCAL_DEVICE_INSTANCE] = instance
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **data,
                        CONF_LOCAL_IP: user_input.get(CONF_LOCAL_IP, "").strip(),
                        CONF_LOCAL_PORT: local_port,
                        CONF_USE_BBMD: use_bbmd,
                        CONF_BBMD_ADDRESS: user_input.get(CONF_BBMD_ADDRESS, "").strip()
                        if use_bbmd
                        else "",
                        CONF_BBMD_TTL: user_input.get(CONF_BBMD_TTL, DEFAULT_BBMD_TTL),
                        CONF_DEVICE_ADDRESS: device_address,
                    },
                    reason="reconfigure_successful",
                )

        current = {**entry.data, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_LOCAL_IP, default=current.get(CONF_LOCAL_IP, "")
                ): str,
                vol.Optional(
                    CONF_LOCAL_PORT, default=current.get(CONF_LOCAL_PORT, DEFAULT_PORT)
                ): _LOCAL_PORT,
                vol.Required(
                    CONF_DEVICE_ADDRESS, default=current.get(CONF_DEVICE_ADDRESS, "")
                ): str,
                vol.Optional(
                    CONF_USE_BBMD, default=current.get(CONF_USE_BBMD, False)
                ): bool,
                vol.Optional(
                    CONF_BBMD_ADDRESS, default=current.get(CONF_BBMD_ADDRESS, "")
                ): str,
                vol.Optional(
                    CONF_BBMD_TTL, default=current.get(CONF_BBMD_TTL, DEFAULT_BBMD_TTL)
                ): _BBMD_TTL,
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )

    # ------------------------------------------------------------------
    # Options flow hook
    # ------------------------------------------------------------------

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow handler."""
        from .options_flow import BACnetOptionsFlow  # noqa: WPS433

        return BACnetOptionsFlow(config_entry)
