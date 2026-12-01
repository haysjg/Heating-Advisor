"""Tests unitaires pour modules/radiator_mode_watch.py — alerte sèche-serviettes en mode Auto intelligent."""

import pytest

import modules.radiator_mode_watch as rmw
from modules import radiateurs

SERENIS = ["none", "prog", "boost", "drying"]
CALISSIA = ["none", "frost_protection", "eco", "comfort", "auto", "prog"]
IDS = ["climate.serenis"]


def _state(state, preset, presets=SERENIS):
    return {"state": state, "attributes": {"preset_modes": presets, "preset_mode": preset}}


class TestIntelligentAuto:
    def test_serenis_auto_without_prog(self):
        assert radiateurs.intelligent_auto(_state("auto", "none")) is True
        assert radiateurs.intelligent_auto(_state("auto", "boost")) is True

    def test_serenis_programming_or_manual_or_off(self):
        assert radiateurs.intelligent_auto(_state("auto", "prog")) is False
        assert radiateurs.intelligent_auto(_state("heat", "none")) is False
        assert radiateurs.intelligent_auto(_state("off", "none")) is False

    def test_calissia_auto_is_programming(self):
        assert radiateurs.intelligent_auto(_state("auto", "comfort", CALISSIA)) is False

    def test_no_state(self):
        assert radiateurs.intelligent_auto(None) is False


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(rmw, "ALERTS_FILE", str(tmp_path / "alerts.json"))
    sent = []
    monkeypatch.setattr(rmw, "ntfy_send", lambda title, msg, cfg, priority=None: sent.append((title, priority)))
    states = {}
    monkeypatch.setattr(rmw.ha_client, "get_entities", lambda cfg, ids: {e: states[e] for e in ids if e in states})
    return sent, states


class TestCheck:
    def test_urgent_alert_once_then_recovery(self, env):
        sent, states = env
        states["climate.serenis"] = _state("auto", "none")
        rmw.check({}, IDS, {"climate.serenis": "Sdb Blanche"}, {})
        rmw.check({}, IDS, {"climate.serenis": "Sdb Blanche"}, {})
        assert sent == [("🚨 Sdb Blanche en mode Auto", "urgent")]
        states["climate.serenis"] = _state("auto", "prog")
        rmw.check({}, IDS, {"climate.serenis": "Sdb Blanche"}, {})
        assert sent[1] == ("✅ Sdb Blanche hors mode Auto", None)

    def test_programming_no_alert(self, env):
        sent, states = env
        states["climate.serenis"] = _state("auto", "prog")
        rmw.check({}, IDS, {}, {})
        assert sent == []

    def test_unavailable_keeps_episode(self, env):
        sent, states = env
        states["climate.serenis"] = _state("auto", "none")
        rmw.check({}, IDS, {}, {})
        states["climate.serenis"] = {"state": "unavailable", "attributes": {}}
        rmw.check({}, IDS, {}, {})
        assert len(sent) == 1

    def test_ha_unreachable(self, env, monkeypatch):
        sent, _ = env
        monkeypatch.setattr(rmw.ha_client, "get_entities", lambda cfg, ids: None)
        rmw.check({}, IDS, {}, {})
        assert sent == []
