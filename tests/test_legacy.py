"""iDRAC 6 through the web GUI /data API."""
from datetime import UTC, datetime
from pathlib import Path

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker, AiohttpClientMockResponse
from yarl import URL

from custom_components.idrac_power.const import DOMAIN
from custom_components.idrac_power.legacy import INFO_KEYS, POLL_KEYS, escape_credential, parse_event_log

FIXTURES = Path(__file__).parent / 'fixtures'
IDRAC = 'https://10.0.0.6'


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def idrac6(aioclient_mock: AiohttpClientMocker, login: str | None = None,
           poll: str = 'idrac6_poll_r510_on.xml', sel: str | None = None) -> None:
    # iDRAC 6 has no Redfish
    aioclient_mock.get(f'{IDRAC}/redfish/v1/Chassis/System.Embedded.1', status=404, text='<html>not found</html>')
    aioclient_mock.get(f'{IDRAC}/start.html', text='<html></html>')
    aioclient_mock.post(f'{IDRAC}/data/login', text=login or fixture('idrac6_login.xml'))
    aioclient_mock.post(f'{IDRAC}/data?get={INFO_KEYS}', text=fixture('idrac6_info.xml'))
    aioclient_mock.post(f'{IDRAC}/data?get={POLL_KEYS}', text=fixture(poll))
    for code in (0, 3, 5):
        aioclient_mock.post(f'{IDRAC}/data?set=pwState:{code}', text='<root><status>ok</status></root>')
    aioclient_mock.get(f'{IDRAC}/csvdata?get=eventLogEntriesCSV', text=sel or fixture('idrac6_sel_r710.csv'))
    aioclient_mock.get(f'{IDRAC}/data/logout', text='')


def calls(aioclient_mock: AiohttpClientMocker, path: str) -> list:
    return [call for call in aioclient_mock.mock_calls if call[1].path == path]


def test_credentials_are_escaped_like_the_login_page():
    assert escape_credential('calvin') == 'calvin'
    assert escape_credential('p@ss,w:rd&1+%') == 'p@040ss@02Cw@03Ard@0261@02B@025'
    assert escape_credential('a\\b') == 'a\\\\b'


async def test_flow_falls_back_to_the_web_api(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={'source': config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {
        'host': '10.0.0.6', 'username': 'root', 'password': 'calvin', 'interval': 300})
    assert result['type'] is FlowResultType.CREATE_ENTRY
    assert result['title'] == 'PowerEdge R910 (17JBYX1)'
    assert result['data']['api'] == 'legacy'
    assert result['result'].unique_id == '17JBYX1'
    # The session used for validation is released
    assert len(calls(aioclient_mock, '/data/logout')) == 1
    login = calls(aioclient_mock, '/data/login')[0]
    assert login[2] == b'user=root&password=calvin'


async def test_session_limit_is_reported(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock, login='<root><status>ok</status><authResult>5</authResult></root>')
    result = await hass.config_entries.flow.async_init(DOMAIN, context={'source': config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {
        'host': '10.0.0.6', 'username': 'root', 'password': 'calvin', 'interval': 300})
    assert result['errors'] == {'base': 'session_limit'}


async def test_blocked_address_is_not_a_bad_password(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock, login='<root><status>ok</status><authResult>1</authResult>'
                                 '<blockingTime>60</blockingTime></root>')
    result = await hass.config_entries.flow.async_init(DOMAIN, context={'source': config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {
        'host': '10.0.0.6', 'username': 'root', 'password': 'calvin', 'interval': 300})
    assert result['errors'] == {'base': 'cannot_connect'}


async def setup_idrac6(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={
        'host': '10.0.0.6', 'username': 'root', 'password': 'calvin', 'interval': 300, 'api': 'legacy'})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def friendly_states(hass: HomeAssistant) -> dict[str, str]:
    return {s.attributes.get('friendly_name'): s.state for s in hass.states.async_all()}


async def test_idrac6_entities(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """Real answer of a running PowerEdge R510, iDRAC6 firmware 2.92."""
    idrac6(aioclient_mock)
    entry = await setup_idrac6(hass)
    assert entry.state is ConfigEntryState.LOADED

    states = friendly_states(hass)
    # systemLevel, as on the iDRAC power page; not pmReading/ipowerWatts1 (118 W)
    assert states['PowerEdge R910 Power usage'] == '224'
    assert states['PowerEdge R910 Energy consumption'] == '904.8'
    assert states['PowerEdge R910 Server status'] == 'on'
    assert states['PowerEdge R910 system board ambient'] == '26'
    assert states['PowerEdge R910 system board MOD 1A'] == '3480'
    assert states['PowerEdge R910 system board MOD 5A'] == '3480'
    assert states['PowerEdge R910 PS 1'] == 'off'
    assert states['PowerEdge R910 PS 2'] == 'off'
    assert states['PowerEdge R910 Hardware health'] == 'off'

    registry = er.async_get(hass)
    assert registry.async_get_entity_id('sensor', DOMAIN, '17JBYX1_PowerEdge R910_power')

    # Firmware 2.92 hands out an anti-CSRF token that every query must carry
    queries = calls(aioclient_mock, '/data')
    assert queries and all(c[3]['ST2'] == 'a47f9a0ea441fdd5bf59c63f902c03d2' for c in queries)

    # The same session serves every poll
    await entry.runtime_data.async_refresh()
    assert len(calls(aioclient_mock, '/data/login')) == 1

    await hass.services.async_call('switch', 'turn_off', {'entity_id': 'switch.poweredge_r910_power'},
                                   blocking=True)
    assert [c for c in calls(aioclient_mock, '/data') if c[1].query.get('set') == 'pwState:5']

    # Forced actions skip the operating system: pwState 0 cuts the power, 3 is a hard reset
    for button, code in (('force_power_off', 0), ('force_restart', 3)):
        await hass.services.async_call('button', 'press', {'entity_id': f'button.poweredge_r910_{button}'},
                                       blocking=True)
        assert [c for c in calls(aioclient_mock, '/data') if c[1].query.get('set') == f'pwState:{code}']

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert len(calls(aioclient_mock, '/data/logout')) == 1


async def test_psu_input_current(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """iDRAC 6 reports each PSU's input current in powermonitordata, 0.1 A steps."""
    idrac6(aioclient_mock)
    entry = await setup_idrac6(hass)
    states = friendly_states(hass)
    assert states['PowerEdge R910 PS 1 input current'] == '0.5'
    assert states['PowerEdge R910 PS 2 input current'] == '0.5'
    registry = er.async_get(hass)
    current = registry.async_get(registry.async_get_entity_id(
        'sensor', DOMAIN, '17JBYX1_PowerEdge R910_psu_current_PS 1'))
    assert current.entity_category is er.EntityCategory.DIAGNOSTIC
    assert entry.runtime_data.data.power_supplies['PS 1'].input_amps == 0.5


async def test_no_psu_current_while_the_host_is_off(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """The iDRAC answers "powerOff" instead of a current: no reading, not a zero."""
    idrac6(aioclient_mock, poll='idrac6_poll_r710_off_psu_unknown.xml')
    await setup_idrac6(hass)
    assert not [name for name in friendly_states(hass) if 'input current' in name]


async def test_lost_psu_input_is_a_problem(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock, poll='idrac6_poll_psu_lost.xml')
    await setup_idrac6(hass)
    states = friendly_states(hass)
    assert states['PowerEdge R910 PS 1'] == 'off'
    assert states['PowerEdge R910 PS 2'] == 'on'
    assert states['PowerEdge R910 Hardware health'] == 'on'


async def test_server_added_while_off_gets_its_sensors_at_power_on(
        hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """Real answer of a powered-off R710: no sensors at all, standby power only."""
    idrac6(aioclient_mock, poll='idrac6_poll_r710_off.xml')
    entry = await setup_idrac6(hass)
    states = friendly_states(hass)
    assert states['PowerEdge R910 Server status'] == 'off'
    assert states['PowerEdge R910 Power usage'] == '26'  # pcAveLm
    assert 'PowerEdge R910 system board ambient' not in states

    aioclient_mock.clear_requests()
    idrac6(aioclient_mock)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    states = friendly_states(hass)
    assert states['PowerEdge R910 Server status'] == 'on'
    assert states['PowerEdge R910 system board ambient'] == '26'
    assert states['PowerEdge R910 PS 1'] == 'off'
    assert states['PowerEdge R910 Hardware health'] == 'off'


async def test_expired_session_logs_in_again(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    answers = iter([
        AiohttpClientMockResponse('POST', URL(IDRAC), text=fixture('idrac6_poll_r510_on.xml')),
        # The iDRAC forgot the session and sends the browser to its login page
        AiohttpClientMockResponse('POST', URL(IDRAC), status=302, headers={'Location': '/login.html'}),
        AiohttpClientMockResponse('POST', URL(IDRAC), text=fixture('idrac6_poll_r510_on.xml')),
    ])

    async def poll(method, url, data):
        return next(answers)

    aioclient_mock.post(f'{IDRAC}/data?get={POLL_KEYS}', side_effect=poll)
    idrac6(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, data={
        'host': '10.0.0.6', 'username': 'root', 'password': 'calvin', 'interval': 300, 'api': 'legacy'})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls(aioclient_mock, '/data/login')) == 1

    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert len(calls(aioclient_mock, '/data/login')) == 2


async def test_powered_off_psus_are_unknown_not_a_problem(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """Real answer of a powered-off R710 whose PSUs report "Unknown" ("Present and System is OFF")."""
    idrac6(aioclient_mock, poll='idrac6_poll_r710_off_psu_unknown.xml')
    await setup_idrac6(hass)
    states = friendly_states(hass)
    assert states['PowerEdge R910 Server status'] == 'off'
    assert states['PowerEdge R910 PS 1'] == 'unknown'
    assert states['PowerEdge R910 PS 2'] == 'unknown'
    # Nothing known yet: no health sensor rather than a false alarm
    assert states.get('PowerEdge R910 Hardware health') != 'on'
    # The redundancy sensor listed with the PSUs is not a PSU
    assert not [name for name in states if 'redundancydancy' in name]
    # Powered off, its status is Unknown: no redundancy sensor yet
    assert 'PowerEdge R910 PSU redundancy' not in states


async def test_lost_redundancy_is_a_problem(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """The redundancy sensor says whether a PSU could be lost; it is not a PSU itself."""
    idrac6(aioclient_mock, poll='idrac6_poll_redundancy_lost.xml')
    await setup_idrac6(hass)
    states = friendly_states(hass)
    assert states['PowerEdge R910 PSU redundancy'] == 'on'
    assert not [name for name in states if 'redundancydancy' in name]


async def test_answer_to_another_request_is_rejected(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    """An out-of-step iDRAC 6 hands out earlier answers: never publish them as this poll's data."""
    idrac6(aioclient_mock)
    entry = await setup_idrac6(hass)
    assert friendly_states(hass)['PowerEdge R910 Server status'] == 'on'

    # The poll is answered with the answer to the info request
    aioclient_mock.clear_requests()
    idrac6(aioclient_mock, poll='idrac6_info.xml')
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert not entry.runtime_data.last_update_success
    assert friendly_states(hass)['PowerEdge R910 Server status'] == 'unavailable'


def test_event_log_parses_both_answers():
    """The same /csvdata URL answers CSV or XML; the XML has no usable time."""
    csv_log = parse_event_log(fixture('idrac6_sel_r710.csv'))
    assert [(a.severity, a.message) for a in csv_log] == [('OK', 'Log cleared.'),
                                                          ('Critical', 'Fault detected on Drive 0.')]
    assert csv_log[1].created == datetime(2026, 9, 28, 7, 28, 16, tzinfo=UTC).isoformat()

    xml_log = parse_event_log(fixture('idrac6_sel_r710.xml'))
    assert [(a.severity, a.message) for a in xml_log] == [
        ('OK', 'Log cleared.'), ('Critical', 'The power input for power supply 2 is lost.')]
    assert xml_log[1].created == ''


def test_identical_records_have_distinct_stable_keys():
    line = '"Warning","Mon Sep 28 2026 07:28:16","Fan 3 RPM is less than the lower warning threshold."\n'
    log = parse_event_log(line * 2)
    assert len({alert.key for alert in log}) == 2
    # Older records scrolling out of the log don't renumber the newer ones
    assert parse_event_log(line * 2)[1].key == log[1].key
    assert parse_event_log(line)[0].key == log[0].key


async def test_event_log_feeds_the_alert_entity_and_health(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock)
    entry = await setup_idrac6(hass)

    alert = er.async_get(hass).async_get_entity_id('event', DOMAIN, '17JBYX1_PowerEdge R910_alert')
    assert alert is not None
    # What the log held when the server was added is history, not news
    assert hass.states.get(alert).state == 'unknown'
    health = hass.states.get('binary_sensor.poweredge_r910_hardware_health')
    assert health.attributes['active_problems'] == ['Critical: Fault detected on Drive 0.']

    aioclient_mock.clear_requests()
    idrac6(aioclient_mock, sel=fixture('idrac6_sel_r710.csv')
           + '"Warning","Tue Sep 29 2026 08:00:00","Fan 3 RPM is less than the lower warning threshold."\n')
    # The log is read at most once a minute
    entry.runtime_data.client._alerts_read_at = 0
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(alert)
    assert state.attributes['event_type'] == 'warning'
    assert state.attributes['message'].startswith('Fan 3')


async def test_event_log_is_read_once_a_minute(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock)
    entry = await setup_idrac6(hass)
    await entry.runtime_data.async_refresh()
    assert len(calls(aioclient_mock, '/csvdata')) == 1


async def test_unreadable_event_log_keeps_the_sensors_and_the_last_log(hass: HomeAssistant,
                                                                       aioclient_mock: AiohttpClientMocker):
    idrac6(aioclient_mock)
    entry = await setup_idrac6(hass)
    # The page answers a login form: not a log, and never an empty one
    aioclient_mock.clear_requests()
    idrac6(aioclient_mock, sel='<html><body>login</body></html>')
    entry.runtime_data.client._alerts_read_at = 0
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    health = hass.states.get('binary_sensor.poweredge_r910_hardware_health')
    assert health.attributes['active_problems'] == ['Critical: Fault detected on Drive 0.']
    assert friendly_states(hass)['PowerEdge R910 Power usage'] == '224'
