"""Tests unitaires pour modules/homeassistant.py — client REST Home Assistant."""

import threading
from unittest.mock import MagicMock, patch

import pytest

import modules.homeassistant as ha


CFG = {
    "enabled": True, "url": "http://ha.local:8123/", "token": "tok",
    "poele_entity_id": "climate.poele", "clim_entity_id": "climate.clim",
    "shelly_temp_entity_id": "sensor.temp", "shelly_humidity_entity_id": "sensor.hum",
}
STATES = [
    {"entity_id": "climate.poele", "state": "heat"},
    {"entity_id": "climate.clim", "state": "off"},
    {"entity_id": "sensor.temp", "state": "19.5"},
    {"entity_id": "sensor.hum", "state": "unavailable"},
    {"entity_id": "person.a", "state": "not_home"},
    {"entity_id": "person.b", "state": "Nearby"},
]


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


@pytest.fixture
def session(monkeypatch):
    ha.invalidate_states()
    s = MagicMock()
    s.request.side_effect = lambda method, url, **kw: _resp(STATES if method == "GET" else [])
    monkeypatch.setattr(ha, "_session", s)
    return s


def _gets(session):
    return [c for c in session.request.call_args_list if c.args[0] == "GET"]


def test_one_http_call_for_many_reads(session):
    assert ha.get_state(CFG)["state"] == "heat"
    assert ha.get_clim_state(CFG)["state"] == "off"
    assert ha.get_indoor_climate(CFG) == {"temperature": 19.5, "humidity": None}
    assert ha.get_presence_extended(CFG, ["person.a", "person.b"], "nearby") == "nearby"
    assert len(_gets(session)) == 1
    assert _gets(session)[0].args[1] == "http://ha.local:8123/api/states"


def test_snapshot_expires(session):
    with patch("time.monotonic", return_value=1000.0):
        ha.get_state(CFG)
    with patch("time.monotonic", return_value=1000.0 + ha.STATES_TTL_SECONDS + 1):
        ha.get_state(CFG)
    assert len(_gets(session)) == 2


def test_command_invalidates_snapshot(session):
    ha.get_state(CFG)
    assert ha.turn_off(CFG) is True
    ha.get_state(CFG)
    assert len(_gets(session)) == 2
    post = [c for c in session.request.call_args_list if c.args[0] == "POST"][0]
    assert post.args[1] == "http://ha.local:8123/api/services/climate/turn_off"
    assert post.kwargs["json"] == {"entity_id": "climate.poele"}
    assert post.kwargs["timeout"] == ha.SERVICE_TIMEOUT


class TestTurnOffClimRepeats:
    """Extinction de la clim envoyée 3 fois (ordre infrarouge non confirmé)."""

    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(ha, "CLIM_OFF_REPEAT_SECONDS", 0.01)
        yield
        self._join()

    @staticmethod
    def _join():
        for t in threading.enumerate():
            if t.name == "clim-off-repeat":
                t.join(5)
                assert not t.is_alive()

    @staticmethod
    def _services(session):
        return [c.args[1].rsplit("/", 1)[1] for c in session.request.call_args_list if c.args[0] == "POST"]

    def test_sent_three_times(self, session):
        assert ha.turn_off_clim(CFG) is True
        self._join()
        posts = [c for c in session.request.call_args_list if c.args[0] == "POST"]
        assert self._services(session) == ["turn_off"] * 3
        assert all(c.kwargs["json"] == {"entity_id": "climate.clim"} for c in posts)

    def test_first_send_does_not_wait_for_repeats(self, session, monkeypatch):
        monkeypatch.setattr(ha, "CLIM_OFF_REPEAT_SECONDS", 60)
        assert ha.turn_off_clim(CFG) is True
        assert self._services(session) == ["turn_off"]
        ha._cancel_clim_off_repeats()

    def test_turn_on_cancels_repeats(self, session, monkeypatch):
        monkeypatch.setattr(ha, "CLIM_OFF_REPEAT_SECONDS", 0.3)
        ha.turn_off_clim(CFG)
        assert ha.turn_on_clim(CFG, 22.0) is True
        self._join()
        assert self._services(session) == ["turn_off", "set_hvac_mode", "set_temperature"]

    def test_stops_when_clim_turned_back_on_elsewhere(self, session):
        states = [{"entity_id": "climate.clim", "state": "heat"}]
        session.request.side_effect = lambda method, url, **kw: _resp(states if method == "GET" else [])
        ha.turn_off_clim(CFG)
        self._join()
        assert self._services(session) == ["turn_off"]

    def test_failed_repeat_keeps_success_and_next_send(self, session):
        sent = []

        def request(method, url, **kw):
            if method == "GET":
                return _resp(STATES)
            sent.append(url)
            if len(sent) == 2:
                raise OSError("coupure")
            return _resp([])
        session.request.side_effect = request
        assert ha.turn_off_clim(CFG) is True
        self._join()
        assert len(sent) == 3

    def test_first_failure_returns_false_without_repeat(self, session):
        session.request.side_effect = OSError("HA injoignable")
        assert ha.turn_off_clim(CFG) is False
        self._join()
        assert session.request.call_count == 1


class TestTurnOnEntity:
    """Rallumage d'un radiateur : en programmation (« auto ») plutôt qu'en manuel (« heat »)."""

    def _posts(self, session):
        return [(c.args[1], c.kwargs["json"]) for c in session.request.call_args_list if c.args[0] == "POST"]

    def _states(self, session, attributes):
        states = STATES + [{"entity_id": "climate.radiateur", "state": "off", "attributes": attributes}]
        session.request.side_effect = lambda method, url, **kw: _resp(states if method == "GET" else [])

    def test_climate_with_auto_resumes_programming(self, session):
        self._states(session, {"hvac_modes": ["off", "heat", "auto"]})
        assert ha.turn_on_entity(CFG, "climate.radiateur") is True
        assert self._posts(session) == [("http://ha.local:8123/api/services/climate/set_hvac_mode",
                                         {"entity_id": "climate.radiateur", "hvac_mode": "auto"})]

    def test_calissia_presets_keep_hvac_auto(self, session):
        """Radiateur Atlantic : presets Confort/Eco (créneau en cours) et « prog » — « auto » = Programmation."""
        self._states(session, {"hvac_modes": ["heat", "off", "auto"],
                               "preset_modes": ["none", "frost_protection", "eco", "comfort", "auto", "prog"]})
        assert ha.turn_on_entity(CFG, "climate.radiateur") is True
        assert self._posts(session) == [("http://ha.local:8123/api/services/climate/set_hvac_mode",
                                         {"entity_id": "climate.radiateur", "hvac_mode": "auto"})]

    def test_towel_dryer_resumes_prog_preset(self, session):
        """Sèche-serviettes Serenis : « auto » = mode intelligent, la Programmation est le preset « prog »."""
        self._states(session, {"hvac_modes": ["heat", "auto", "off"],
                               "preset_modes": ["none", "prog", "boost", "drying"]})
        assert ha.turn_on_entity(CFG, "climate.radiateur") is True
        assert self._posts(session) == [("http://ha.local:8123/api/services/climate/set_preset_mode",
                                         {"entity_id": "climate.radiateur", "preset_mode": "prog"})]

    def test_climate_without_auto_uses_turn_on(self, session):
        self._states(session, {"hvac_modes": ["off", "heat"]})
        assert ha.turn_on_entity(CFG, "climate.radiateur") is True
        assert self._posts(session) == [("http://ha.local:8123/api/services/climate/turn_on",
                                         {"entity_id": "climate.radiateur"})]

    def test_switch_uses_turn_on(self, session):
        assert ha.turn_on_entity(CFG, "switch.prise") is True
        assert self._posts(session) == [("http://ha.local:8123/api/services/switch/turn_on",
                                         {"entity_id": "switch.prise"})]


def _diagnostics(rate):
    """Diagnostics Overkiz d'un appareil (forme de /api/diagnostics, URLs masquées par HA) : toute la passerelle."""
    return {"data": {
        "device": {"device_url": "io://****-****-2196/1055932", "controllable_name": "io:AtlanticElectricalTowelDryer"},
        "setup": {"devices": [
            {"deviceURL": "io://****-****-2196/9013577#1",
             "states": [{"name": "io:CurrentWorkingRateState", "value": 100}, {"name": "io:PowerState", "value": 1250}]},
            {"deviceURL": "io://****-****-2196/1055932#1",
             "states": [{"name": "core:OnOffState", "value": "on"}, {"name": "io:PowerState", "value": 1500},
                        {"name": "io:CurrentWorkingRateState", "value": rate}]},
            {"deviceURL": "io://****-****-2196/1055932#5", "states": [{"name": "core:TemperatureState", "value": 17}]},
            {"deviceURL": "io://****-****-2196/2040100#1",
             "states": [{"name": "io:CurrentWorkingRateState", "value": 10}]},
        ]},
    }}


PROGRAM = [{"monday": [{"start": "06:00", "end": "07:45"}, {"start": "18:30", "end": "20:30"},
                        {"start": "00:00", "end": "00:00"}]},
           {"tuesday": [{"start": "00:00", "end": "08:00"}, {"start": "20:00", "end": "24:00"}]},
           {"wednesday": []}, {"thursday": [{"start": "25:00", "end": "26:00"}]}, {"friday": []},
           {"saturday": [{"start": "07:45", "end": "09:45"}]}, {"sunday": []}]


class TestOverkizProgram:
    def test_weekly_program(self):
        prog = ha._overkiz_program({"core:TimeProgramState": PROGRAM, "core:ComfortRoomTemperatureState": 17.5,
                                    "io:SetpointLoweringTemperatureInProgModeState": 3.5})
        assert prog == {"days": [[["06:00", "07:45"], ["18:30", "20:30"]], [["00:00", "08:00"], ["20:00", "24:00"]],
                                 [], [], [], [["07:45", "09:45"]], []],
                        "comfort": 17.5, "eco": 14.0}

    def test_unreadable(self):
        assert ha._overkiz_program({}) is None
        assert ha._overkiz_program({"core:TimeProgramState": PROGRAM[:6]}) is None  # dimanche manquant
        prog = ha._overkiz_program({"core:TimeProgramState": PROGRAM})
        assert prog["comfort"] is None and prog["eco"] is None

    def test_in_gateway_heating(self):
        diag = _diagnostics(39)
        diag["data"]["setup"]["devices"][1]["states"] += [
            {"name": "core:TimeProgramState", "value": PROGRAM},
            {"name": "core:ComfortRoomTemperatureState", "value": 18.5},
            {"name": "io:SetpointLoweringTemperatureInProgModeState", "value": 5}]
        heating = ha._overkiz_setup_heating(diag)
        assert heating["2196/1055932"]["program"]["eco"] == 13.5
        assert heating["2196/9013577"]["program"] is None


class TestOverkizHeating:
    DEVICES = {
        "climate.serenis": '["entry1", "overkiz", "dev1", ["io://0817-8664-2196/1055932"]]',
        "climate.calissia": '["entry1", "overkiz", "dev2", ["io://0817-8664-2196/9013577"]]',
        "climate.lecture": '["entry1", "overkiz", "dev3", ["io://0817-8664-2196/2040100"]]',
        "climate.autre": '["entry2", "netatmo", "dev9", ["70:ee:50"]]',
    }

    @pytest.fixture(autouse=True)
    def reset(self, session):
        ha._overkiz_setups.clear()
        ha._overkiz_devices.clear()

        def post(url, json=None, **kw):
            entity_id = next(e for e in self.DEVICES if f'"{e}"' in json["template"])
            return MagicMock(text=self.DEVICES[entity_id], raise_for_status=MagicMock())
        session.post.side_effect = post
        session.get.return_value = _resp(_diagnostics(39))

    def test_one_call_for_whole_gateway(self, session):
        heating = ha.get_overkiz_heating(CFG, ["climate.serenis", "climate.calissia", "climate.lecture",
                                               "climate.autre", "switch.prise"])
        assert heating == {"climate.serenis": {"rate": 39.0, "power_w": 1500.0, "program": None},
                           "climate.calissia": {"rate": 100.0, "power_w": 1250.0, "program": None},
                           "climate.lecture": {"rate": 10.0, "power_w": None, "program": None}}
        assert session.get.call_count == 1
        assert session.get.call_args.args[0] == "http://ha.local:8123/api/diagnostics/config_entry/entry1/device/dev1"
        assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}

    def test_cached_between_readings(self, session, monkeypatch):
        ha.get_overkiz_heating(CFG, ["climate.serenis"])
        session.get.return_value = _resp(_diagnostics(0))
        assert ha.get_overkiz_heating(CFG, ["climate.serenis"])["climate.serenis"]["rate"] == 39.0
        assert session.get.call_count == 1 and session.post.call_count == 1
        now = ha.time.monotonic()
        monkeypatch.setattr(ha.time, "monotonic", lambda: now + ha.WORKING_RATE_TTL_SECONDS + 1)
        assert ha.get_overkiz_heating(CFG, ["climate.serenis"])["climate.serenis"]["rate"] == 0.0
        assert session.post.call_count == 1  # appareil mémorisé

    def test_failure_is_cached(self, session):
        session.get.side_effect = ha.requests.ConnectionError("cloud down")
        assert ha.get_overkiz_heating(CFG, ["climate.serenis", "climate.calissia"]) == {}
        assert ha.get_overkiz_heating(CFG, ["climate.serenis"]) == {}
        assert session.get.call_count == 1

    def test_failures_back_off(self, session, monkeypatch):
        # Cloud Overkiz saturé : délai doublé à chaque échec, plafonné ; un succès revient au rythme normal
        # Horloge entière : partir de time.monotonic() réel laissait l'arrondi flottant rendre
        # (t + 2 × max) − (t + max) un peu inférieur à max (échec intermittent)
        now = [1000.0]
        monkeypatch.setattr(ha.time, "monotonic", lambda: now[0])
        session.get.side_effect = ha.requests.HTTPError("500 Server Error")
        ttl = ha.WORKING_RATE_TTL_SECONDS
        expected = [ttl, 2 * ttl, 4 * ttl]
        for delay in expected:
            ha.get_overkiz_heating(CFG, ["climate.serenis"])
            now[0] += delay - 1
            ha.get_overkiz_heating(CFG, ["climate.serenis"])  # encore en attente
            now[0] += 1
        assert session.get.call_count == 3
        ha._overkiz_setups["entry1"] = (now[0], None, ha.WORKING_RATE_BACKOFF_MAX_SECONDS)
        now[0] += ha.WORKING_RATE_BACKOFF_MAX_SECONDS
        ha.get_overkiz_heating(CFG, ["climate.serenis"])
        assert ha._overkiz_setups["entry1"][2] == ha.WORKING_RATE_BACKOFF_MAX_SECONDS
        session.get.side_effect = None
        now[0] += ha.WORKING_RATE_BACKOFF_MAX_SECONDS
        assert ha.get_overkiz_heating(CFG, ["climate.serenis"])["climate.serenis"]["rate"] == 39.0
        assert ha._overkiz_setups["entry1"][2] == ttl

    def test_template_failure_retried_later(self, session):
        session.post.side_effect = ha.requests.ConnectionError("down")
        assert ha.get_overkiz_heating(CFG, ["climate.serenis"]) == {}
        assert "climate.serenis" not in ha._overkiz_devices

    def test_not_configured(self):
        assert ha.get_overkiz_heating({"enabled": False}, ["climate.serenis"]) == {}


def test_unknown_entity_returns_none(session):
    assert ha.get_entity_state(CFG, "switch.inconnu") is None


def test_ha_down_returns_none_and_false(session):
    session.request.side_effect = ha.requests.ConnectionError("down")
    assert ha.get_state(CFG) is None
    assert ha.turn_on(CFG) is False
    assert ha.get_presence(CFG, ["person.a"]) is None


def test_bearer_token_sent(session):
    ha.get_state(CFG)
    assert _gets(session)[0].kwargs["headers"] == {"Authorization": "Bearer tok"}


class TestGetEntities:
    def test_returns_known_entities_only(self, session):
        assert ha.get_entities(CFG, ["person.a", "person.inconnu"]) == {"person.a": STATES[4]}

    def test_not_configured(self):
        assert ha.get_entities({"enabled": False}, ["person.a"]) is None


def test_find_energy_sensor_same_device(session):
    states = STATES + [
        {"entity_id": "sensor.io_5_energy", "state": "4251000",
         "attributes": {"unit_of_measurement": "Wh", "device_class": "energy", "state_class": "total_increasing"}},
        {"entity_id": "sensor.io_6_other", "state": "3", "attributes": {"unit_of_measurement": "kWh"}},
        {"entity_id": "sensor.io_2_temp", "state": "19", "attributes": {"unit_of_measurement": "°C"}},
    ]

    def request(method, url, **kw):
        return _resp(states)

    def post(url, **kw):
        r = MagicMock()
        r.text = '["climate.i2g_actuator_4", "sensor.io_2_temp", "sensor.io_6_other", "sensor.io_5_energy"]'
        r.raise_for_status.return_value = None
        session.template = (url, kw["json"]["template"])
        return r

    session.request.side_effect = request
    session.post.side_effect = post
    assert ha.find_energy_sensor(CFG, "climate.i2g_actuator_4") == ["sensor.io_5_energy", "sensor.io_6_other"]
    url, template = session.template
    assert url == "http://ha.local:8123/api/template"
    assert 'device_id("climate.i2g_actuator_4")' in template


def test_find_energy_sensor_rejects_bad_entity(session):
    with pytest.raises(ValueError):
        ha.find_energy_sensor(CFG, 'climate.x") }}{{ states')
    session.post.assert_not_called()


class TestUnknownPresence:
    @pytest.fixture
    def states(self, session):
        states = list(STATES) + [
            {"entity_id": "person.home", "state": "home"},
            {"entity_id": "person.lost", "state": "unknown"},
            {"entity_id": "person.off", "state": "unavailable"},
        ]
        session.request.side_effect = lambda method, url, **kw: _resp(states)
        return states

    @pytest.mark.parametrize("lost", ["person.lost", "person.off"])
    def test_unknown_with_others_away_is_indeterminate(self, states, lost):
        assert ha.get_presence_extended(CFG, ["person.a", lost], "nearby") is None
        assert ha.get_presence(CFG, ["person.a", lost]) is None

    def test_unknown_with_someone_nearby_is_indeterminate(self, states):
        assert ha.get_presence_extended(CFG, ["person.b", "person.lost"], "nearby") is None

    def test_someone_home_wins_over_unknown(self, states):
        assert ha.get_presence_extended(CFG, ["person.lost", "person.home"], "nearby") == "home"
        assert ha.get_presence(CFG, ["person.lost", "person.home"]) is True

    def test_all_away_still_away(self, states):
        assert ha.get_presence_extended(CFG, ["person.a"], "nearby") == "away"
        assert ha.get_presence(CFG, ["person.a"]) is False


class TestGetPeopleStatus:
    def test_status_per_person(self, session):
        states = STATES + [
            {"entity_id": "person.c", "state": "home", "attributes": {"friendly_name": "Carine"}},
            {"entity_id": "person.d", "state": "Travail"},
            {"entity_id": "person.e", "state": "unavailable"},
        ]
        session.request.side_effect = lambda method, url, **kw: _resp(states)
        people = ha.get_people_status(
            CFG, ["person.a", "person.b", "person.c", "person.d", "person.e", "person.jean_guy"], "nearby")
        assert [(p["name"], p["status"], p["zone"]) for p in people] == [
            ("A", "away", None),
            ("B", "nearby", None),
            ("Carine", "home", None),
            ("D", "away", "Travail"),
            ("E", "unknown", None),
            ("Jean Guy", "unknown", None),
        ]
        assert len(_gets(session)) == 1

    def test_without_nearby_zone(self, session):
        assert ha.get_people_status(CFG, ["person.b"])[0]["status"] == "away"

    def test_ha_down(self, session):
        session.request.side_effect = ha.requests.ConnectionError("down")
        assert ha.get_people_status(CFG, ["person.a"]) is None

    def test_not_configured(self):
        assert ha.get_people_status({"enabled": False}, ["person.a"]) is None
        assert ha.get_people_status(CFG, []) is None
