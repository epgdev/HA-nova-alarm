"""Real HA flow, lifecycle, state and availability tests with a fake AVS client."""

from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)

from custom_components.nova_alarm.alarm_control_panel import AvsAlarm
from custom_components.nova_alarm.api import (
    CannotConnect,
    CommandRejected,
    InvalidAuth,
    Plant,
    Sector,
    Snapshot,
    Zone,
)
from custom_components.nova_alarm.binary_sensor import DESCRIPTIONS, AvsZone
from custom_components.nova_alarm.const import DEFAULT_MODE_MAP, DOMAIN
from custom_components.nova_alarm.coordinator import AvsCoordinator


def make_entry(options=None):
    return ConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        source="user",
        title="AVS test",
        data={
            CONF_USERNAME: "user",
            CONF_PASSWORD: "secret",
            "plant_id": "test-plant",
            "plant_name": "Casa",
            "pin": "01234",
            "device_id": "1234567890abcdef",
        },
        options=options or {},
        unique_id="test-plant",
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
    )


def snapshot(flags=1, *, mode=4):
    return Snapshot(
        {"1": Sector("1", 16777232 | mode, "Casa", (0, 1, 2, 3, 4))},
        {"1": Zone("1", flags, "Finestra cucina")},
    )


async def test_entities_and_unknown_data(hass):
    coordinator = AvsCoordinator(hass, make_entry(), AsyncMock())
    coordinator.async_set_updated_data(snapshot())
    alarm = AvsAlarm(coordinator, "1")
    zone = AvsZone(coordinator, "1", DESCRIPTIONS[0])
    assert alarm.alarm_state == AlarmControlPanelState.DISARMED
    assert alarm.extra_state_attributes["avs_mode"] == "OFF"
    assert zone.is_on is True
    coordinator.async_set_updated_data(snapshot(0))
    assert zone.is_on is False
    coordinator.async_set_updated_data(snapshot(None))
    assert zone.is_on is None and not zone.available
    coordinator.async_set_updated_data(Snapshot({}, {}))
    assert not alarm.available and not zone.available


@pytest.mark.parametrize("code", [None, "", "1234", "wrong", "０１２３４"])
async def test_commands_require_exact_pin(hass, code):
    coordinator = AvsCoordinator(hass, make_entry(), AsyncMock())
    coordinator.async_set_updated_data(snapshot())
    alarm = AvsAlarm(coordinator, "1")
    for command in (alarm.async_alarm_disarm, alarm.async_alarm_arm_away):
        with pytest.raises(ServiceValidationError):
            await command(code)
    coordinator.client.async_set_sector_mode.assert_not_awaited()


@pytest.mark.parametrize(
    "method,mode",
    [
        ("async_alarm_arm_away", 0),
        ("async_alarm_arm_home", 1),
        ("async_alarm_arm_custom_bypass", 2),
        ("async_alarm_arm_night", 3),
        ("async_alarm_disarm", 4),
    ],
)
async def test_commands_refresh_actual_state(hass, method, mode):
    client = AsyncMock()
    client.async_snapshot.return_value = snapshot(mode=mode)
    coordinator = AvsCoordinator(hass, make_entry(), client)
    coordinator.async_set_updated_data(snapshot())
    alarm = AvsAlarm(coordinator, "1")
    assert alarm.code_format == CodeFormat.NUMBER
    assert alarm.code_arm_required
    await getattr(alarm, method)("01234")
    client.async_set_sector_mode.assert_awaited_once_with("1", mode)
    client.async_snapshot.assert_awaited_once()
    assert coordinator.data.sectors["1"].mode == mode


async def test_mapping_and_ambiguous_legacy_options(hass):
    entry = make_entry({"mode_on": "armed_vacation"})
    client = AsyncMock()
    client.async_snapshot.return_value = snapshot(mode=0)
    coordinator = AvsCoordinator(hass, entry, client)
    coordinator.async_set_updated_data(snapshot())
    alarm = AvsAlarm(coordinator, "1")
    assert alarm.supported_features & AlarmControlPanelEntityFeature.ARM_VACATION
    assert not alarm.supported_features & AlarmControlPanelEntityFeature.ARM_AWAY
    await alarm.async_alarm_arm_vacation("01234")
    client.async_set_sector_mode.assert_awaited_once_with("1", 0)
    coordinator.config_entry = make_entry({"mode_on": "armed_home"})
    assert not alarm.supported_features & AlarmControlPanelEntityFeature.ARM_HOME
    with pytest.raises(ServiceValidationError):
        await alarm.async_alarm_arm_home("01234")
    assert client.async_set_sector_mode.await_count == 1


async def test_missing_permissions_and_unavailable_block_commands(hass):
    client = AsyncMock()
    coordinator = AvsCoordinator(hass, make_entry(), client)
    coordinator.async_set_updated_data(Snapshot({"1": Sector("1", 4)}, {}))
    alarm = AvsAlarm(coordinator, "1")
    assert alarm.supported_features == 0
    with pytest.raises(ServiceValidationError):
        await alarm.async_alarm_disarm("01234")
    coordinator.async_set_updated_data(snapshot())
    coordinator.async_set_update_error(CannotConnect("offline"))
    with pytest.raises(ServiceValidationError):
        await alarm.async_alarm_arm_away("01234")
    client.async_set_sector_mode.assert_not_awaited()


@pytest.mark.parametrize("error", [CommandRejected("secret"), CannotConnect("secret")])
async def test_command_errors_are_redacted_and_state_refreshed(hass, error):
    client = AsyncMock()
    client.async_set_sector_mode.side_effect = error
    client.async_snapshot.return_value = snapshot()
    coordinator = AvsCoordinator(hass, make_entry(), client)
    coordinator.async_set_updated_data(snapshot())
    with pytest.raises(HomeAssistantError) as caught:
        await AvsAlarm(coordinator, "1").async_alarm_disarm("01234")
    assert "secret" not in str(caught.value)
    client.async_set_sector_mode.assert_awaited_once()
    client.async_snapshot.assert_awaited_once()


async def test_accepted_command_with_failed_refresh_is_unconfirmed(hass):
    client = AsyncMock()
    client.async_snapshot.side_effect = CannotConnect("offline")
    coordinator = AvsCoordinator(hass, make_entry(), client)
    coordinator.async_set_updated_data(snapshot())
    with pytest.raises(HomeAssistantError) as caught:
        await AvsAlarm(coordinator, "1").async_alarm_disarm("01234")
    assert caught.value.translation_key == "command_unconfirmed"
    assert not coordinator.last_update_success


async def test_bad_credentials_start_reauthentication(hass):
    client = AsyncMock()
    client.async_snapshot.side_effect = InvalidAuth("Authentication refused")
    coordinator = AvsCoordinator(hass, make_entry(), client)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize("require_pin", [True, False])
async def test_flow_through_manager(hass, require_pin):
    with (
        patch("custom_components.nova_alarm.config_flow.AvsClient") as cls,
        patch(
            "custom_components.nova_alarm.config_flow.async_get_clientsession",
            return_value=MagicMock(),
        ),
    ):
        client = cls.return_value
        client.async_list_plants = AsyncMock(return_value=[Plant("test-plant", "Casa")])
        client.async_snapshot = AsyncMock(return_value=snapshot())
        client.async_close = AsyncMock()
        with patch("custom_components.nova_alarm.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
            assert result["type"] is FlowResultType.FORM
            assert result["step_id"] == "user"
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    "username": "user",
                    "password": "secret",
                    "device_id": "1234567890abcdef",
                },
            )
            assert result["step_id"] == "plant"
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    "plant_id": "test-plant",
                    "pin": "01234",
                    "require_command_pin": require_pin,
                },
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["data"]["pin"] == "01234"
            assert result["result"].options["require_command_pin"] is require_pin
            assert result["data"]["device_id"] == "1234567890abcdef"
            client.async_close.assert_awaited_once()
            await hass.async_block_till_done()


async def test_real_entry_setup_states_options_and_unload(hass):
    client = AsyncMock()
    client.async_snapshot.return_value = snapshot()

    async def apply_sector_command(sector_id, mode):
        client.async_snapshot.return_value = snapshot(mode=mode)

    client.async_set_sector_mode.side_effect = apply_sector_command

    with (
        patch("custom_components.nova_alarm.AvsClient", return_value=client),
        patch("custom_components.nova_alarm.async_get_clientsession", return_value=MagicMock()),
    ):
        entry = make_entry()
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        states = hass.states.async_all()
        alarms = [state for state in states if state.domain == "alarm_control_panel"]
        openings = [
            state
            for state in states
            if state.domain == "binary_sensor" and state.attributes.get("device_class") == "opening"
        ]
        assert len(alarms) == 1
        assert alarms[0].state == "disarmed"
        assert len(openings) == 1
        assert openings[0].state == "on"
        assert "Finestra cucina" in openings[0].name
        assert alarms[0].attributes["code_format"] == "number"
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_away",
            {"entity_id": alarms[0].entity_id, "code": "01234"},
            blocking=True,
        )
        client.async_set_sector_mode.assert_awaited_once_with("1", 0)
        client.async_set_sector_mode.reset_mock()
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_disarm",
            {"entity_id": alarms[0].entity_id, "code": "01234"},
            blocking=True,
        )
        client.async_set_sector_mode.assert_awaited_once_with("1", 4)
        switches = [state for state in hass.states.async_all() if state.domain == "switch"]
        assert len(switches) == 1
        from homeassistant.helpers import entity_registry as er

        registry_entry = er.async_get(hass).async_get(switches[0].entity_id)
        assert registry_entry.entity_category is None
        client.async_snapshot.return_value = snapshot(4)
        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": switches[0].entity_id},
            blocking=True,
        )
        await hass.async_block_till_done()
        client.async_set_zone_excluded.assert_awaited_once_with("1", True)
        assert hass.states.get(switches[0].entity_id).state == "on"
        client.async_snapshot.return_value = snapshot(0)
        client.async_set_zone_excluded.reset_mock()
        await hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": switches[0].entity_id},
            blocking=True,
        )
        await hass.async_block_till_done()
        client.async_set_zone_excluded.assert_awaited_once_with("1", False)
        assert hass.states.get(switches[0].entity_id).state == "off"
        coordinator = entry.runtime_data
        coordinator.async_set_updated_data(snapshot(0))
        await hass.async_block_till_done()
        assert hass.states.get(openings[0].entity_id).state == "off"
        coordinator.async_set_updated_data(snapshot(None))
        await hass.async_block_till_done()
        assert hass.states.get(openings[0].entity_id).state == "unavailable"
        options = await hass.config_entries.options.async_init(entry.entry_id)
        assert options["type"] is FlowResultType.FORM
        assert options["step_id"] == "init"
        duplicate = {**DEFAULT_MODE_MAP, "scan_interval": 60, "mode_on": "armed_home"}
        result = await hass.config_entries.options.async_configure(options["flow_id"], duplicate)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "duplicate_modes"}
        result = await hass.config_entries.options.async_configure(
            options["flow_id"],
            {**duplicate, "enabled_modes": ["ON"], "require_command_pin": False},
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["enabled_modes"] == ["ON"]
        assert entry.options["require_command_pin"] is False
        await hass.async_block_till_done()
        assert entry.runtime_data is not coordinator
        client.async_close.assert_awaited_once()
        client.async_close.reset_mock()
        entry.runtime_data.async_set_updated_data(snapshot(0))
        await hass.async_block_till_done()
        # The actual registered services accept no code when the option is disabled.
        client.async_set_sector_mode.reset_mock()
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_home",
            {"entity_id": alarms[0].entity_id},
            blocking=True,
        )
        client.async_set_sector_mode.assert_awaited_once_with("1", 0)
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_disarm",
            {"entity_id": alarms[0].entity_id},
            blocking=True,
        )
        assert client.async_set_sector_mode.call_args.args == ("1", 4)
        await hass.async_block_till_done()
        alarm_state = hass.states.get(alarms[0].entity_id)
        assert alarm_state.attributes["code_format"] is None
        assert alarm_state.attributes["code_arm_required"] is False
        assert await hass.config_entries.async_unload(entry.entry_id)
        client.async_close.assert_awaited_once()


@pytest.mark.parametrize(
    "error,key",
    [
        (
            CannotConnect("secret", reason="TOO-MANY-USERS", operation="/avs/auth_ex"),
            "too_many_users",
        ),
        (CannotConnect("secret", reason="timeout"), "timeout"),
        (CannotConnect("secret", reason="http_429"), "rate_limited"),
        (CannotConnect("secret", reason="tls_error"), "tls_error"),
        (CannotConnect("secret", reason="COMMUNICATION-ERROR"), "panel_unreachable"),
        (CannotConnect("secret", reason="session_rejected_after_renewal"), "session_error"),
    ],
)
def test_setup_reports_specific_safe_diagnostics(error, key, caplog):
    from custom_components.nova_alarm.config_flow import error_key

    assert error_key(error) == key
    assert error.reason in caplog.text
    assert "secret" not in caplog.text


async def test_command_log_never_includes_error_message(hass, caplog):
    client = AsyncMock()
    client.async_set_sector_mode.side_effect = CannotConnect(
        "secret-password", reason="timeout", operation="/avs/set_sectors"
    )
    client.async_snapshot.return_value = snapshot()
    coordinator = AvsCoordinator(hass, make_entry(), client)
    coordinator.async_set_updated_data(snapshot())
    with pytest.raises(HomeAssistantError):
        await AvsAlarm(coordinator, "1").async_alarm_arm_away("01234")
    assert "reason=timeout" in caplog.text
    assert "operation=/avs/set_sectors" in caplog.text
    assert "secret-password" not in caplog.text
    assert "01234" not in caplog.text
    client.async_set_sector_mode.assert_awaited_once()


@pytest.mark.parametrize(
    "method,mode",
    [
        ("async_alarm_arm_away", 0),
        ("async_alarm_arm_home", 1),
        ("async_alarm_arm_custom_bypass", 2),
        ("async_alarm_arm_night", 3),
        ("async_alarm_disarm", 4),
    ],
)
async def test_optional_command_pin_and_reenable(hass, method, mode):
    client = AsyncMock()
    client.async_snapshot.return_value = snapshot(mode=mode)
    coordinator = AvsCoordinator(hass, make_entry({"require_command_pin": False}), client)
    coordinator.async_set_updated_data(snapshot())
    alarm = AvsAlarm(coordinator, "1")
    assert alarm.code_format is None
    assert alarm.code_arm_required is False
    await getattr(alarm, method)()
    client.async_set_sector_mode.assert_awaited_once_with("1", mode)
    coordinator.config_entry = make_entry({"require_command_pin": True})
    assert alarm.code_format == CodeFormat.NUMBER
    assert alarm.code_arm_required is True
    with pytest.raises(ServiceValidationError):
        await getattr(alarm, method)()
    assert client.async_set_sector_mode.await_count == 1
    await getattr(alarm, method)("01234")
    assert client.async_set_sector_mode.await_count == 2


@pytest.mark.parametrize(
    "reason",
    [
        "user_already_connected",
        "panel_access_inhibited",
        "panel_programming",
        "panel_busy",
        "logout_pending",
    ],
)
def test_login_and_cleanup_errors_have_specific_setup_messages(reason):
    from custom_components.nova_alarm.config_flow import error_key

    assert error_key(CannotConnect("unavailable", reason=reason)) == reason


@pytest.mark.parametrize("password", ["secret", "updated"])
async def test_reauth_reloads_once_with_or_without_changed_credentials(hass, password):
    client = AsyncMock()
    client.async_list_plants.return_value = [Plant("test-plant", "Casa")]
    client.async_snapshot.return_value = snapshot()

    with (
        patch("custom_components.nova_alarm.AvsClient", return_value=client) as runtime_client,
        patch("custom_components.nova_alarm.config_flow.AvsClient", return_value=client),
        patch("custom_components.nova_alarm.async_get_clientsession", return_value=MagicMock()),
        patch(
            "custom_components.nova_alarm.config_flow.async_get_clientsession",
            return_value=MagicMock(),
        ),
    ):
        entry = make_entry()
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        initial_coordinator = entry.runtime_data
        assert runtime_client.call_args.kwargs["recover_pin_login"]
        assert not entry.update_listeners

        flow = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reauth", "entry_id": entry.entry_id},
            data=entry.data,
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_USERNAME: "user", CONF_PASSWORD: password, "pin": "01234"}
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reauth_successful"
        await hass.async_block_till_done()
        assert entry.data[CONF_PASSWORD] == password
        assert entry.runtime_data is not initial_coordinator
        assert runtime_client.call_count == 2


async def test_read_freshness_updates_even_with_equal_snapshots(hass):
    from datetime import UTC, datetime, timedelta

    client = AsyncMock()
    client.async_snapshot.side_effect = [
        snapshot(),
        snapshot(),
        CannotConnect("busy", reason="panel_busy"),
        CannotConnect("offline", reason="timeout"),
        snapshot(),
    ]
    first_read = datetime(2026, 12, 9, tzinfo=UTC)
    with (
        patch("custom_components.nova_alarm.AvsClient", return_value=client),
        patch("custom_components.nova_alarm.async_get_clientsession", return_value=MagicMock()),
        patch(
            "homeassistant.helpers.update_coordinator.utcnow",
            side_effect=[first_read + timedelta(minutes=i) for i in range(3)],
        ),
    ):
        entry = make_entry({"automatic_updates": False})
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        entity_id = next(
            state.entity_id
            for state in hass.states.async_all("sensor")
            if state.attributes.get("device_class") == "timestamp"
        )
        coordinator = entry.runtime_data
        assert hass.states.get(entity_id).state == first_read.isoformat()

        await coordinator.async_refresh()
        last_good = (first_read + timedelta(minutes=1)).isoformat()
        assert hass.states.get(entity_id).state == last_good

        for reason in ("panel_busy", "timeout"):
            await coordinator.async_refresh()
            state = hass.states.get(entity_id)
            assert state.state == last_good
            assert state.attributes["last_read_error"] == reason
            assert not coordinator.last_update_success

        await coordinator.async_refresh()
        state = hass.states.get(entity_id)
        assert state.state == (first_read + timedelta(minutes=2)).isoformat()
        assert "last_read_error" not in state.attributes
        assert coordinator.last_update_success


@pytest.mark.parametrize("capability", ["enableCBUAlarm", "enableCBUTamper", None])
async def test_active_sector_alarm_follows_avs_polls(hass, capability):
    from test_api import make_client, xml

    client = make_client()
    fields = f'<USER_CAPS {capability}="1"/>' if capability else ""
    client._discover = AsyncMock()
    flags = 0

    async def post(endpoint, params, **kwargs):
        if endpoint == "/avs/auth_ex":
            return xml(f'<AVS><AUTH_EX auth="a"/><LOGIN status="0" session="s"/>{fields}</AVS>')
        if endpoint == "/avs/get_sectors":
            return xml(
                f'<AVS><GET_SECTORS><ITEM id="1" type="{flags}" on="1"/></GET_SECTORS></AVS>'
            )
        if endpoint == "/avs/get_zones":
            return xml('<AVS><GET_ZONES><ITEM id="1" flags="128"/></GET_ZONES></AVS>')
        if endpoint == "/avs/get_desc":
            return xml('<AVS><GET_DESC desc="Test"/></AVS>')
        pytest.fail(f"Unexpected AVS operation: {endpoint}")

    client._post = AsyncMock(side_effect=post)
    coordinator = AvsCoordinator(hass, make_entry(), client)
    await coordinator.async_refresh()
    panel = AvsAlarm(coordinator, "1")
    assert panel.alarm_state == AlarmControlPanelState.ARMED_AWAY

    flags = 0x40
    await coordinator.async_refresh()
    expected = (
        AlarmControlPanelState.TRIGGERED
        if capability == "enableCBUAlarm"
        else AlarmControlPanelState.ARMED_AWAY
    )
    assert panel.alarm_state == expected

    flags = 0x80
    await coordinator.async_refresh()
    assert panel.alarm_state == AlarmControlPanelState.ARMED_AWAY
    assert coordinator.data.zones["1"].bit(7)
