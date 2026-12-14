"""Async AVS cloud client, reconstructed from the supplied Android APK.

Commands target a single sector, with the same zone checks as the Android app.
Zone exclusion targets a single inactive zone. Device replacement is not implemented.
"""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from time import monotonic
from urllib.parse import quote_plus, unquote_plus, urlencode

import aiohttp

MAX_RESPONSE = 2 * 1024 * 1024
DISCOVERY_RETRY_SECONDS = 60
PIN_RECOVERY_DELAY = 5
LOGGER = logging.getLogger(__name__)
ALLOWED_ENDPOINTS = frozenset(
    {
        "/avs/felist",
        "/avs/portal_auth",
        "/avs/auth_ex",
        "/avs/get_sectors",
        "/avs/get_zones",
        "/avs/get_desc",
        "/avs/set_sectors",
        "/avs/set_zones",
        "/avs/logout",
    }
)


class AvsError(Exception):
    """A sanitized error; never include server response bodies or credentials."""

    def __init__(self, message: str = "", *, reason: str = "unknown", operation: str = "unknown"):
        super().__init__(message)
        self.reason = reason
        self.operation = operation


class CannotConnect(AvsError):
    """Transient network, server or equipment communication failure."""


class InvalidAuth(AvsError):
    """Credentials or PIN must be checked by the user."""


class AccountError(AvsError):
    """Subscription, consent or device limit requires user intervention."""


class SessionExpired(AvsError):
    """The cloud session must be renewed."""


class ProtocolError(CannotConnect):
    """The response does not match the reconstructed protocol."""


class CommandUnconfirmed(CannotConnect):
    """A write was attempted but AVS did not return a definitive result."""


class CommandRejected(AvsError):
    """A command is not permitted or was refused by the central panel."""


@dataclass(frozen=True)
class Plant:
    id: str
    name: str


@dataclass(frozen=True)
class Sector:
    id: str
    flags: int | None
    name: str = ""
    allowed_modes: tuple[int, ...] = ()
    alarm_active: bool | None = None

    @property
    def mode(self) -> int | None:
        return None if self.flags is None else self.flags & 15


@dataclass(frozen=True)
class Zone:
    id: str
    flags: int | None
    name: str = ""

    def bit(self, bit: int) -> bool | None:
        return None if self.flags is None else bool(self.flags & (1 << bit))


@dataclass(frozen=True)
class Snapshot:
    sectors: dict[str, Sector]
    zones: dict[str, Zone]


def elements(root: ET.Element, name: str) -> list[ET.Element]:
    return [item for item in root.iter() if item.tag.rsplit("}", 1)[-1] == name]


def required_element(root: ET.Element, name: str, *, operation: str = "unknown") -> ET.Element:
    matches = elements(root, name)
    if len(matches) != 1:
        raise ProtocolError(
            "Unexpected XML structure", reason="unexpected_xml_structure", operation=operation
        )
    return matches[0]


def optional_int(value: str | None) -> int | None:
    try:
        number = int(value) if value is not None else None
    except ValueError:
        return None
    return number if number is None or number >= 0 else None


def parse_xml(data: bytes, *, authenticating: bool = False) -> ET.Element:
    if len(data) > MAX_RESPONSE:
        raise ProtocolError("Response exceeds size limit")
    upper = data.replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ProtocolError("Unsupported XML declarations")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise ProtocolError("Invalid XML response", reason="invalid_xml") from None
    errors = elements(root, "ERROR")
    if not errors:
        return root
    cause = errors[0].get("cause", "")
    if cause in {
        "SUBSCRIPTION-NOT-FOUND",
        "SUBSCRIPTION-NOT-ACTIVE",
        "MAX-SUBSCRIPTION-DEVICES",
        "DISCLAIMER-NOT-ACCEPTED",
        "DISCLAIMER_REQUIRED",
        "DISCLAIMER-REQUIRED",
    }:
        raise AccountError(cause, reason=cause)
    if cause in {"HTTP_UNAUTHORIZED", "SESSION_EXPIRED"} and not authenticating:
        raise SessionExpired("Cloud session expired", reason=cause)
    if cause == "BAD-ARGUMENT":
        raise ProtocolError("AVS rejected request parameters", reason="BAD-ARGUMENT")
    if cause in {
        "COMMUNICATION-ERROR",
        "EQUIPMENT-NOT-FOUND",
        "DB-ERROR",
        "SERVICE_UPDATING",
        "SERVICE-UPDATING",
        "TOO-MANY-USERS",
        "TIMEOUT",
    }:
        raise CannotConnect("AVS service or equipment unavailable", reason=cause)
    if authenticating:
        raise InvalidAuth(
            "AVS refused authentication; check account and PIN in the app",
            reason="authentication_refused",
        )
    raise ProtocolError("AVS returned an unrecognized error", reason="unrecognized_server_error")


def encode_form(params: dict[str, str]) -> bytes:
    # The APK encodes credentials before joining the form, but SetSectorsJob
    # and SetZonesJob pass their numeric comma-separated arguments verbatim.
    # Preserve only that validated delimiter; keep escaping all other values.
    fields = []
    for key, raw in params.items():
        value = raw.strip()
        command_pair = (key == "sectors" and re.fullmatch(r"[0-9]+,[0-4]", value)) or (
            key == "zones" and re.fullmatch(r"[0-9]+,[01]", value)
        )
        fields.append(
            urlencode({key: value}, quote_via=quote_plus, safe="*," if command_pair else "*")
        )
    value = "&".join(fields)
    return value.replace("+", "%20").replace("~", "%7E").encode("utf-8")


def parse_snapshot(
    sector_xml: ET.Element, zone_xml: ET.Element, *, cbu_alarm_enabled: bool = False
) -> Snapshot:
    sectors: dict[str, Sector] = {}
    zones: dict[str, Zone] = {}
    for item in elements(
        required_element(sector_xml, "GET_SECTORS", operation="/avs/get_sectors"), "ITEM"
    ):
        item_id = item.get("id", "")
        if not item_id or item_id in sectors:
            raise ProtocolError("Invalid or duplicate sector identifier")
        flags = optional_int(item.get("type"))
        sectors[item_id] = Sector(
            item_id,
            flags,
            allowed_modes=tuple(
                mode
                for mode, field in enumerate(("on", "ho", "ar", "pe", "off"))
                if item.get(field) == "1"
            ),
            alarm_active=bool(flags & 0x40) if cbu_alarm_enabled and flags is not None else None,
        )
    for item in elements(
        required_element(zone_xml, "GET_ZONES", operation="/avs/get_zones"), "ITEM"
    ):
        item_id = item.get("id", "")
        if not item_id or item_id in zones:
            raise ProtocolError("Invalid or duplicate zone identifier")
        zones[item_id] = Zone(item_id, optional_int(item.get("flags")))
    if not sectors:
        raise ProtocolError("No sectors returned")
    return Snapshot(sectors, zones)


class AvsClient:
    """One account/plant session, with serialized requests and bounded renewal."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        device_id: str,
        *,
        pin: str = "",
        plant: Plant | None = None,
        keep_session: bool = False,
        recover_pin_login: bool = False,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._pin = pin
        self._device_id = device_id
        self.plant = plant
        self._keep_session = keep_session
        self._recover_pin_login = recover_pin_login
        self._pin_recheck_at: float | None = None
        self._pin_rejected = False
        self._server = "https://fe1.myavsalarm.com:443"
        self._discovered = False
        self._next_discovery_at = 0.0
        self._auth = ""
        self._token = ""
        self._logout_pending = False
        self._cbu_alarm_enabled = False
        self._lock = asyncio.Lock()
        self._names: dict[tuple[str, str], str] = {}

    def _common(self) -> dict[str, str]:
        return {"devtype": "3", "appfev": "43", "mac": self._device_id, "systype": "1"}

    async def _post(
        self,
        endpoint: str,
        params: dict[str, str],
        *,
        server: str | None = None,
        authenticating: bool = False,
    ) -> ET.Element:
        try:
            return await self._post_request(
                endpoint, params, server=server, authenticating=authenticating
            )
        except AvsError as error:
            # Record only the allowlisted endpoint, never URLs, bodies or form fields.
            error.operation = endpoint if endpoint in ALLOWED_ENDPOINTS else "unsupported_endpoint"
            if endpoint != "/avs/felist" and (
                error.reason in {"timeout", "connection_error", "transport_error"}
                or error.reason in {"http_500", "http_502", "http_503", "http_504"}
            ):
                # Refresh discovery on a later operation, never replay this request.
                self._discovered = False
            raise

    async def _post_request(
        self,
        endpoint: str,
        params: dict[str, str],
        *,
        server: str | None = None,
        authenticating: bool = False,
    ) -> ET.Element:
        if endpoint not in ALLOWED_ENDPOINTS:
            raise ProtocolError("Endpoint is not supported by this client")
        try:
            async with self._session.post(
                (server or self._server) + endpoint,
                data=encode_form(params),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=aiohttp.ClientTimeout(total=45),
                allow_redirects=False,
            ) as response:
                if response.status in (401, 403):
                    if authenticating:
                        raise InvalidAuth(
                            "Account or PIN refused", reason=f"http_{response.status}"
                        )
                    raise SessionExpired("Cloud session expired", reason=f"http_{response.status}")
                if response.status == 429:
                    raise CannotConnect("AVS request rate exceeded", reason="http_429")
                if response.status not in (200, 412):
                    raise CannotConnect("AVS HTTP request failed", reason=f"http_{response.status}")
                chunks = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > MAX_RESPONSE:
                        raise ProtocolError("Response exceeds size limit")
                try:
                    root = parse_xml(bytes(chunks), authenticating=authenticating)
                except ProtocolError as error:
                    if error.reason == "invalid_xml":
                        # Only fixed classifications and numeric sizes, never server
                        # content, headers, credentials, tokens or parser messages.
                        head = bytes(chunks[:256]).lstrip(b"\xef\xbb\xbf \t\r\n").lower()
                        kind = "empty" if not chunks else "other"
                        if head.startswith((b"<!doctype html", b"<html")):
                            kind = "html"
                        elif head.startswith((b"<?xml", b"<avs")):
                            kind = "xml_like"
                        elif head.startswith((b"{", b"[")):
                            kind = "json_like"
                        LOGGER.warning(
                            "AVS invalid XML response: operation=%s http_status=%d "
                            "response_bytes=%d response_kind=%s",
                            endpoint,
                            response.status,
                            len(chunks),
                            kind,
                        )
                    raise
                if response.status != 200:
                    raise ProtocolError("Unexpected AVS HTTP response")
                return root
        except TimeoutError:
            raise CannotConnect("Connection to AVS timed out", reason="timeout") from None
        except aiohttp.ClientSSLError:
            raise CannotConnect("TLS connection to AVS failed", reason="tls_error") from None
        except aiohttp.ClientConnectorError:
            raise CannotConnect("Connection to AVS failed", reason="connection_error") from None
        except aiohttp.ClientError:
            raise CannotConnect("Connection to AVS failed", reason="transport_error") from None

    async def _discover(self) -> None:
        if self._discovered or monotonic() < self._next_discovery_at:
            return
        self._next_discovery_at = monotonic() + DISCOVERY_RETRY_SECONDS
        try:
            root = await self._post(
                "/avs/felist", self._common(), server="https://dr.myavsalarm.com:443"
            )
            hosts = [e.get("hostname", "") for e in elements(root, "SERVER")]
            hosts = [h for h in hosts if re.fullmatch(r"fe\d+\.myavsalarm\.com", h)]
            if not hosts:
                raise ProtocolError("No trusted AVS discovery hosts", reason="invalid_discovery")
            self._server = "https://" + hosts[0] + ":443"
        except AvsError:
            return  # Keep the current/fallback host; retry discovery after cooldown.
        self._discovered = True

    async def async_list_plants(self) -> list[Plant]:
        async with self._operation():
            await self._discover()
            root = await self._post(
                "/avs/portal_auth",
                {
                    **self._common(),
                    "username": self._username,
                    "password": self._password,
                    "lang": "IT",
                },
                authenticating=True,
            )
            plants = [
                Plant(unquote_plus(e.get("idavs", "")), unquote_plus(e.get("name", "")))
                for e in elements(root, "PLANT")
                if e.get("idavs")
            ]
            if not plants:
                raise AccountError("No plants are associated with this account")
            return plants

    async def _login(self) -> None:
        if self._logout_pending:
            raise CannotConnect(
                "Previous AVS logout is unconfirmed",
                reason="logout_pending",
                operation="/avs/logout",
            )
        if self.plant is None:
            raise ProtocolError("No plant selected")
        await self._discover()
        root = await self._post(
            "/avs/auth_ex",
            {
                **self._common(),
                "username": self._username,
                "password": self._password,
                "aid": self.plant.id,
                "tokenid": self._device_id,
                "aux": "",
                "name": self.plant.name,
                "devicename": "Home Assistant AVS",
                "pin": self._pin,
                "localaid": self.plant.id,
            },
            authenticating=True,
        )
        login = required_element(root, "LOGIN", operation="/avs/auth_ex")
        status = login.get("status")
        # A rejected LOGIN can still include auth/session fields. Do not adopt or
        # close those tokens: they are not evidence of a session owned by us.
        if status == "2":
            raise self._invalid_pin()
        rejected = {
            "4": "user_already_connected",
            "5": "TOO-MANY-USERS",
            "7": "panel_access_inhibited",
            "100": "panel_programming",
            "101": "panel_busy",
        }
        if status in rejected:
            raise CannotConnect(
                "AVS panel login unavailable", reason=rejected[status], operation="/avs/auth_ex"
            )
        if status != "0":
            raise ProtocolError(
                "Unrecognized AVS login status",
                reason="invalid_login_status",
                operation="/avs/auth_ex",
            )
        auth = required_element(root, "AUTH_EX", operation="/avs/auth_ex").get("auth", "")
        token = login.get("session", "")
        if not auth or not token:
            raise ProtocolError(
                "Missing session credentials",
                reason="missing_session_credentials",
                operation="/avs/auth_ex",
            )
        capabilities = elements(root, "USER_CAPS")
        self._cbu_alarm_enabled = (
            len(capabilities) == 1 and capabilities[0].get("enableCBUAlarm") == "1"
        )
        self._auth, self._token = auth, token

    @staticmethod
    def _invalid_pin() -> InvalidAuth:
        return InvalidAuth("Panel PIN refused", reason="invalid_pin", operation="/avs/auth_ex")

    async def _login_with_pin_recovery(self) -> None:
        """Confirm an ambiguous saved PIN rejection under the operation lock."""
        if self._pin_rejected:
            raise self._invalid_pin()
        if self._pin_recheck_at is None:
            try:
                await self._login()
                return
            except InvalidAuth as error:
                if not self._recover_pin_login or error.reason != "invalid_pin":
                    raise
            self._pin_recheck_at = monotonic() + PIN_RECOVERY_DELAY
            self._discovered = False

        delay = self._pin_recheck_at - monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            await self._login()
        except InvalidAuth as error:
            if error.reason == "invalid_pin":
                self._pin_rejected = True
            raise
        # A transport failure leaves the rejection pending for the next poll.
        self._pin_recheck_at = None

    async def _read(self, endpoint: str, extra: dict[str, str] | None = None) -> ET.Element:
        return await self._post(
            endpoint,
            {
                "auth": self._auth,
                "session": self._token,
                **(extra or {}),
            },
        )

    async def _description(self, item_id: str, kind: str) -> str:
        key = (kind, item_id)
        if key not in self._names:
            try:
                root = await self._read(
                    "/avs/get_desc",
                    {
                        "id": item_id,
                        "type": kind,
                        "appfev": "43",
                    },
                )
                name = unquote_plus(required_element(root, "GET_DESC").get("desc", ""))
            except CannotConnect, AccountError:
                name = ""  # Optional metadata; don't retry for every poll.
            self._names[key] = name
        return self._names[key]

    async def _snapshot(self) -> Snapshot:
        # No parallel requests to a central alarm session.
        sector_xml = await self._read("/avs/get_sectors")
        zone_xml = await self._read("/avs/get_zones")
        snapshot = parse_snapshot(sector_xml, zone_xml, cbu_alarm_enabled=self._cbu_alarm_enabled)
        sectors = {}
        for item_id, sector in snapshot.sectors.items():
            sectors[item_id] = replace(sector, name=await self._description(item_id, "4"))
        zones = {}
        for item_id, zone in snapshot.zones.items():
            zones[item_id] = replace(zone, name=await self._description(item_id, "1"))
        return Snapshot(sectors, zones)

    async def async_snapshot(self) -> Snapshot:
        async with self._operation():
            return await self._snapshot_with_renewal()

    @asynccontextmanager
    async def _operation(self):
        """Serialize the whole operation, including release of its AVS session."""
        async with self._lock:
            if self._logout_pending and not await self._logout():
                raise CannotConnect(
                    "Previous AVS logout is unconfirmed",
                    reason="logout_pending",
                    operation="/avs/logout",
                )
            try:
                yield
            finally:
                if not self._keep_session or self._logout_pending:
                    await self._logout()

    async def _snapshot_with_renewal(self) -> Snapshot:
        """Read under the caller's lock; only reads may be retried automatically."""
        if not self._token:
            await self._login_with_pin_recovery()
        try:
            return await self._snapshot()
        except SessionExpired:
            self._auth = self._token = ""
            await self._login_with_pin_recovery()
            try:
                return await self._snapshot()
            except SessionExpired:
                self._auth = self._token = ""
                raise CannotConnect(
                    "Session was rejected after renewal", reason="session_rejected_after_renewal"
                ) from None

    async def async_set_sector_mode(self, sector_id: str, mode: int) -> None:
        """Send one checked command, never automatically replay a write."""
        if not re.fullmatch(r"[0-9]+", sector_id) or int(sector_id) == 0:
            raise CommandRejected("A single nonzero sector is required")
        if type(mode) is not int or mode not in range(5):
            raise CommandRejected("Unsupported AVS mode")
        async with self._operation():
            snapshot = await self._snapshot_with_renewal()
            sector = snapshot.sectors.get(sector_id)
            if sector is None or mode not in sector.allowed_modes:
                raise CommandRejected("This mode is not permitted for the sector")
            await self._write(
                "/avs/set_sectors",
                {"sectors": f"{sector_id},{mode}", "check": "1", "checkzone": "1"},
                "SET_SECTORS",
            )

    async def async_set_zone_excluded(self, zone_id: str, excluded: bool) -> None:
        """Exclude/include a single inactive zone, as in the Android zone detail page."""
        if not re.fullmatch(r"[0-9]+", zone_id) or int(zone_id) == 0:
            raise CommandRejected("A single nonzero zone is required")
        if type(excluded) is not bool:
            raise CommandRejected("Exclusion must be a boolean")
        async with self._operation():
            snapshot = await self._snapshot_with_renewal()
            zone = snapshot.zones.get(zone_id)
            if zone is None or zone.flags is None:
                raise CommandRejected("Zone state is unavailable")
            if zone.bit(3):
                raise CommandRejected("An active zone cannot be excluded or included")
            if zone.bit(2) == excluded:
                return
            await self._write(
                "/avs/set_zones", {"zones": f"{zone_id},{int(excluded)}"}, "SET_ZONES"
            )

    async def _write(self, endpoint: str, params: dict[str, str], response_tag: str) -> None:
        try:
            root = await self._read(endpoint, params)
            status = required_element(root, response_tag, operation=endpoint).get("status")
            if status is None or not re.fullmatch(r"-?[0-9]+", status):
                raise ProtocolError("Invalid AVS command status", reason="invalid_command_status")
        except SessionExpired:
            self._auth = self._token = ""
            raise CannotConnect(
                "Command session expired; refresh before trying again",
                reason="command_session_expired",
                operation=endpoint,
            ) from None
        except CannotConnect as error:
            if error.reason in {"BAD-ARGUMENT", "http_429"}:
                raise CommandRejected(
                    "AVS refused the command", reason=error.reason, operation=endpoint
                ) from None
            raise CommandUnconfirmed(
                "AVS command result is unknown", reason=error.reason, operation=endpoint
            ) from None
        if status != "0":
            # Never expose errstr or retry with relaxed checks.
            raise CommandRejected("Panel refused the command", operation=endpoint)

    async def async_close(self) -> None:
        async with self._lock:
            await self._logout()

    async def _logout(self) -> bool:
        """Release our session only; the caller holds the operation lock."""
        if not self._token:
            self._auth = ""
            self._logout_pending = False
            return True
        # Retain our credentials on failure/cancellation so the next operation
        # can retry closing this session before it attempts a fresh login.
        self._logout_pending = True
        try:
            async with asyncio.timeout(10):
                root = await self._read("/avs/logout")
                required_element(root, "LOGOUT", operation="/avs/logout")
        except SessionExpired:
            pass  # Already expired; there is no valid session to close.
        except AvsError as error:
            LOGGER.warning(
                "AVS logout unconfirmed: category=%s reason=%s; server session may persist",
                type(error).__name__,
                error.reason,
            )
            return False
        except TimeoutError:
            LOGGER.warning("AVS logout unconfirmed: reason=timeout; server session may persist")
            return False
        self._auth = self._token = ""
        self._logout_pending = False
        return True
