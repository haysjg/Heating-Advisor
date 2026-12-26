"""Mode Relax du poêle : activation, hystérésis, changement à la main, remise à zéro, pannes."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import modules.homeassistant as ha
import modules.relax as relax
from tests.test_app_security import FETCH, _login, app_module, client  # noqa: F401 (fixtures)

T0 = datetime(2026, 1, 5, 10, 0)
SWITCH = "switch.relax_mode"


def _iso(local: datetime) -> str:
    return local.astimezone(timezone.utc).isoformat()


@pytest.fixture
def home(tmp_path, monkeypatch, base_ha_cfg, base_thermostat_cfg):
    """Poêle allumé à T0, 19 °C, cible 22,2 °C, marge 0,8 °C ; commandes Relax journalisées."""
    monkeypatch.setattr(relax, "STATE_FILE", str(tmp_path / "relax.json"))
    h = SimpleNamespace(now=T0, stove="heat", stove_at=T0, relax="off", relax_at=T0 - timedelta(days=1),
                        temp=19.0, calls=[], notifs=[], dead=False, ha_up=True)
    h.cfg = {**base_thermostat_cfg, "temp_off": 22.2, "relax_enabled": True, "relax_margin": 0.8}
    h.ha_cfg = {**base_ha_cfg, "relax_entity_id": SWITCH}

    def set_relax(value, at=None):
        if h.relax != value:
            h.relax, h.relax_at = value, at or h.now

    def command(value):
        def run(_cfg, entity_id):
            assert entity_id == SWITCH
            h.calls.append(value)
            if not h.dead:
                set_relax(value, h.now + timedelta(seconds=2))
            return not h.dead
        return run

    def entities(_cfg, ids):
        if not h.ha_up:
            return None
        return {} if h.relax is None else {SWITCH: {"state": h.relax, "last_changed": _iso(h.relax_at)}}

    monkeypatch.setattr(ha, "get_state", lambda _c: {"state": h.stove, "last_changed": _iso(h.stove_at)})
    monkeypatch.setattr(ha, "get_entities", entities)
    monkeypatch.setattr(ha, "get_indoor_climate",
                        lambda _c: None if h.temp is None else {"temperature": h.temp, "humidity": 50.0})
    monkeypatch.setattr(ha, "turn_on_entity", command("on"))
    monkeypatch.setattr(ha, "turn_off_entity", command("off"))
    monkeypatch.setattr(relax, "ntfy_send", lambda title, *a, **k: h.notifs.append(title))

    def at(minutes, **changes):
        h.now = T0 + timedelta(minutes=minutes)
        for key, value in changes.items():
            if key == "stove":
                h.stove, h.stove_at = value, h.now
            elif key == "by_hand":
                set_relax(value)
            else:
                setattr(h, key, value)
        relax.check(h.ha_cfg, h.cfg, {}, now=h.now)
        return h.calls
    h.at = at
    return h


def test_activation_puis_hysteresis(home):
    home.at(5)
    assert home.at(40, temp=21.3) == []
    assert home.at(45, temp=21.4) == ["on"]
    assert home.at(50, temp=21.0) == ["on"]            # zone d'hystérésis
    assert home.at(55, temp=20.8) == ["on", "off"]
    assert home.at(60, temp=21.4) == ["on", "off", "on"]


def test_pas_avant_30_minutes(home):
    assert home.at(25, temp=22.0) == []
    assert home.at(30) == ["on"]


def test_sonde_muette_conserve_l_etat(home):
    home.at(5)
    assert home.at(40, temp=None) == []
    home.at(45, temp=21.5)
    assert home.at(50, temp=None) == ["on"]


@pytest.mark.parametrize("before, by_hand, temp", [(21.5, "off", 21.9), (19.5, "on", 19.0)])
def test_changement_a_la_main_respecte(home, before, by_hand, temp):
    home.at(5)
    home.at(40, temp=before)
    calls = list(home.calls)
    home.at(45, by_hand=by_hand, temp=temp)
    assert home.at(90) == calls and home.relax == by_hand


def test_active_a_la_main_juste_apres_l_allumage(home):
    home.relax, home.relax_at = "on", T0 + timedelta(minutes=2)
    assert home.at(5) == [] and home.at(60) == []


def test_reste_du_cycle_precedent_coupe_a_l_allumage(home):
    home.relax = "on"
    assert home.at(5) == ["off"]


def test_coupe_apres_refroidissement_puis_nouveau_cycle(home):
    home.at(5)
    home.at(40, temp=21.5)
    home.at(45, by_hand="off")
    home.at(50, by_hand="on")
    home.at(60, stove="off")
    assert home.at(85) == ["on"]
    assert home.at(90) == ["on", "off"]
    home.at(95)
    home.at(200, stove="heat", temp=20.0)
    assert home.at(240, temp=21.6) == ["on", "off", "on"]   # le choix manuel ne survit pas au cycle


def test_commande_sans_effet(home):
    home.at(5)
    home.dead = True
    for minute in range(40, 80, 5):
        home.at(minute, temp=21.6)
    assert home.calls == ["on"] * 3
    assert home.notifs == ["⚠️ Mode Relax sans réponse"]


def test_interrupteur_absent_alerte_une_fois(home):
    home.relax = None
    for minute in range(5, 60, 5):
        home.at(minute, temp=21.6)
    assert home.calls == [] and home.notifs == ["⚠️ Mode Relax indisponible"]
    home.relax = "off"
    assert home.at(60) == ["on"]
    assert home.notifs[1:] == ["✅ Mode Relax de nouveau disponible"]


@pytest.mark.parametrize("changes", [{"ha_up": False}, {"stove": "unavailable"}])
def test_ha_ou_poele_injoignable(home, changes):
    home.at(5)
    assert home.at(40, temp=21.6, **changes) == [] and home.notifs == []


@pytest.mark.parametrize("key", ["relax_enabled", "enabled"])
def test_option_coupee_rend_le_ventilateur(home, key):
    home.at(5)
    home.at(40, temp=21.6)
    home.cfg[key] = False
    assert home.at(45) == ["on", "off"]
    assert home.at(50, by_hand="on") == ["on", "off"]


def test_desactive_ne_touche_a_rien(home):
    home.cfg["relax_enabled"] = False
    home.relax = "on"
    assert home.at(60, temp=21.9) == []


def test_is_active(home):
    home.relax = "on"
    assert relax.is_active(home.ha_cfg, {"state": "heat"})
    assert not relax.is_active(home.ha_cfg, {"state": "off"})
    home.relax = "off"
    assert not relax.is_active(home.ha_cfg, {"state": "heat"})


def test_validate_margin():
    assert relax.validate_margin("0.84") == 0.8
    for bad in (0, 3.5):
        with pytest.raises(ValueError):
            relax.validate_margin(bad)


# ── /config ──────────────────────────────────────────────────────

REQUIRED = {k: 1 for k in ("target_temp", "surface_m2", "refresh_interval", "efficiency", "poele_thermal_output_kw",
                          "nominal_cop", "comfort_min_temp", "clim_capacity_kw", "city", "postal_code", "latitude",
                          "longitude", "nas_ip", "nas_port", "blue_hp", "blue_hc", "white_hp", "white_hc",
                          "red_hp", "red_hc")} | {"hp_start": 6, "hp_end": 22}


def _save_config(client, app_module, monkeypatch, body):
    from unittest import mock
    for name in ("_reschedule_notify", "_reschedule_radiateurs", "_reschedule_electricity_fetch",
                 "_reschedule_linky_sync"):
        monkeypatch.setattr(app_module, name, lambda *a, **k: None)
    _login(client)
    with mock.patch.object(app_module, "apply_overrides") as apply:
        resp = client.post("/api/config", json={**REQUIRED, **body}, headers=FETCH)
    return resp, (apply.call_args[0][1] if apply.called else None)


def test_config_enregistre_relax(client, app_module, monkeypatch):  # noqa: F811
    resp, saved = _save_config(client, app_module, monkeypatch, {
        "relax_enabled": True, "relax_margin": 1.0, "ha_relax_entity_id": " switch.relax_mode "})
    assert resp.status_code == 200, resp.get_json()
    assert saved["THERMOSTAT"]["relax_enabled"] is True and saved["THERMOSTAT"]["relax_margin"] == 1.0
    assert saved["HOME_ASSISTANT"]["relax_entity_id"] == "switch.relax_mode"


def test_config_refuse_marge_hors_bornes(client, app_module, monkeypatch):  # noqa: F811
    resp, saved = _save_config(client, app_module, monkeypatch, {"relax_margin": 9})
    assert resp.status_code == 400 and saved is None
    assert "Relax" in resp.get_json()["error"]
