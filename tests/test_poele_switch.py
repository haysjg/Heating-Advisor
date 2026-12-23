"""Bascule manuelle clim → poêle : disponibilité, forçage dans le thermostat, routes."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from freezegun import freeze_time

import modules.homeassistant as ha
import modules.thermostat as th
from tests.test_app_security import FETCH, _login, app_module, client  # noqa: F401 (fixtures)

NOW = "2025-01-06 10:00:00"  # lundi, plage 05:45–22:00


@pytest.fixture
def home(tmp_path, monkeypatch, base_ha_cfg, base_thermostat_cfg):
    """Maison simulée : clim en chauffe depuis 7h, vrai fichier d'état, commandes HA journalisées."""
    monkeypatch.setattr(th, "STATE_FILE", str(tmp_path / "state.json"))
    h = SimpleNamespace(poele="off", clim="heat", temp=20.5, calls=[], fail=False,
                        cfg=base_thermostat_cfg, ha_cfg=base_ha_cfg)

    def command(name, device, value):
        def run(*_a, **_k):
            h.calls.append(name)
            if h.fail:
                return False
            setattr(h, device, value)
            return True
        return run

    monkeypatch.setattr(ha, "is_clim_configured", lambda cfg: True)
    monkeypatch.setattr(ha, "get_indoor_climate", lambda cfg: {"temperature": h.temp, "humidity": 50.0})
    monkeypatch.setattr(ha, "get_state", lambda cfg: {"state": h.poele})
    monkeypatch.setattr(ha, "get_clim_state", lambda cfg: {"state": h.clim})
    monkeypatch.setattr(ha, "turn_on", command("poele_on", "poele", "heat"))
    monkeypatch.setattr(ha, "turn_off", command("poele_off", "poele", "off"))
    monkeypatch.setattr(ha, "turn_on_clim", command("clim_on", "clim", "heat"))
    monkeypatch.setattr(ha, "turn_off_clim", command("clim_off", "clim", "off"))
    monkeypatch.setattr("modules.ntfy_push.send", lambda *a, **k: None)
    h.save = lambda **kw: th._save_state({**th._load_state(), **kw})
    h.save(state="on", active_system="clim", system_history={
        "poele": {"last_turned_on": None, "last_turned_off": None},
        "clim": {"last_turned_on": "2025-01-06T07:00:00", "last_turned_off": None}})
    h.check = lambda reco="clim", **kw: th.check_and_apply(h.ha_cfg, h.cfg, reco, **kw)
    h.blocker = lambda reco="clim", presence="home": th.poele_switch_blocker(
        h.cfg, reco, ha.get_indoor_climate(None), ha.get_state(None), ha.get_clim_state(None), presence)
    return h


# ── Disponibilité ────────────────────────────────────────────────

@freeze_time(NOW)
def test_disponible_clim_en_chauffe(home):
    assert home.blocker() is None
    assert home.blocker("poele") is None and home.blocker("unknown") is None


@freeze_time(NOW)
@pytest.mark.parametrize("setup, message", [
    (lambda h: h.cfg.update(enabled=False), "désactivé"),
    (lambda h: th.set_absent(), "vacances"),
    (lambda h: th.add_absence_schedule(["mon"], "09:00", "11:00"), "absence"),
    (lambda h: setattr(h, "poele", "heat"), "déjà allumé"),
    (lambda h: setattr(h, "poele", "unavailable"), "Poêle indisponible"),
    (lambda h: setattr(h, "clim", "off"), "Clim éteinte"),
    (lambda h: setattr(h, "clim", "unavailable"), "Clim indisponible"),
    (lambda h: setattr(h, "temp", 22.9), "cible"),
    (lambda h: setattr(h, "temp", None), "intérieure indisponible"),
])
def test_raisons_de_blocage(home, setup, message):
    setup(home)
    assert message in home.blocker()


@freeze_time(NOW)
def test_bloque_sans_reco_ou_en_absence(home):
    assert "recommandé" in home.blocker("none")
    assert "absent" in home.blocker(presence="away")
    assert home.blocker(presence="nearby") is None


def test_bloque_proximite_le_soir_et_fin_de_plage(home):
    with freeze_time("2025-01-06 20:30:00"):
        assert "Retour" in home.blocker(presence="nearby")
    with freeze_time("2025-01-06 21:00:00"):
        assert "60 min" in home.blocker()
    with freeze_time("2025-01-06 22:30:00"):
        assert "Hors plage" in home.blocker()


@freeze_time("2025-01-06 07:05:30")
def test_bloque_clim_allumee_depuis_peu(home):
    assert "dans 10 min" in home.blocker()


def test_durees_bornees_par_la_plage(home):
    with freeze_time("2025-01-06 16:00:00"):
        opts = th.poele_switch_options(home.cfg)
    assert [o["duration"] for o in opts if o["until"]] == ["2", "4", "6", "end"]
    assert opts[-1]["label"] == "Fin (22h00)"
    with freeze_time("2025-01-06 23:00:00"):
        assert not any(o["until"] for o in th.poele_switch_options(home.cfg))


# ── Thermostat pendant le forçage ────────────────────────────────

def test_cycle_complet(home):
    with freeze_time(NOW) as clock:
        th.set_forced_poele(datetime.now() + timedelta(hours=4))
        home.check()
        assert home.calls == ["poele_on"] and home.clim == "heat"  # chevauchement
        clock.tick(timedelta(minutes=21))
        home.check()
        assert home.calls == ["poele_on", "clim_off"]
        # Au-delà de la durée minimale : pas de retour à la clim
        clock.tick(timedelta(minutes=100))
        home.check()
        assert home.poele == "heat"
        # Cible atteinte puis baisse : le poêle s'éteint et se rallume, jamais la clim
        home.temp = 23.0
        home.check()
        assert home.poele == "off"
        home.temp = 19.5
        clock.tick(timedelta(minutes=10))
        home.check()
        assert home.poele == "heat" and "clim_on" not in home.calls
        # Échéance (14h) passée et 90 min de marche : retour à la clim
        home.temp = 20.5
        clock.tick(timedelta(minutes=120))
        home.check()
        assert home.poele == "off" and home.clim == "heat"


@freeze_time(NOW)
def test_reco_none_prime_sur_le_forcage(home):
    th.set_forced_poele(datetime.now() + timedelta(hours=4))
    home.check("none")
    assert home.calls == ["clim_off"]


def test_annulation_respecte_la_duree_minimale(home):
    with freeze_time(NOW) as clock:
        th.set_forced_poele(datetime.now() + timedelta(hours=8))
        home.check()
        th.clear_forced_poele()
        clock.tick(timedelta(minutes=30))
        home.check()
        assert home.poele == "heat"
        clock.tick(timedelta(minutes=61))
        home.check()
        assert home.poele == "off" and home.clim == "heat"


@pytest.mark.parametrize("clim_after", ["off", "heat"])
def test_action_manuelle_contraire_met_fin_au_forcage(home, clim_after):
    """Poêle éteint à la main, ou clim allumée à sa place."""
    with freeze_time(NOW) as clock:
        th.set_forced_poele(datetime.now() + timedelta(hours=8))
        home.check()
        clock.tick(timedelta(minutes=30))
        home.check()
        home.poele, home.clim = "off", clim_after
        home.calls.clear()
        clock.tick(timedelta(minutes=20))
        home.check()
        assert th.forced_poele_until() is None and home.calls == []


def test_clim_allumee_a_la_main_poele_au_repos(home):
    with freeze_time(NOW):
        th.set_forced_poele(datetime.now() + timedelta(hours=8))
        home.save(state="off", active_system=None)
        home.check()
        assert th.forced_poele_until() is None
        assert th.get_state()["active_system"] == "clim" and home.calls == []


def test_forcage_echu_ou_illisible(home):
    with freeze_time(NOW):
        assert th.forced_poele_until({"forced_poele_until": "2025-01-06T09:59:00"}) is None
        assert th.forced_poele_until({"forced_poele_until": "abc"}) is None


# ── Routes ───────────────────────────────────────────────────────

@pytest.fixture
def api(home, client, app_module, monkeypatch):  # noqa: F811
    for section, values in (("THERMOSTAT", home.cfg), ("HOME_ASSISTANT", home.ha_cfg)):
        monkeypatch.setattr(app_module.config, section, values)
    monkeypatch.setattr(app_module, "get_analysis", lambda *a, **k: {
        "recommendation": {"system": "clim"}, "weather": {"temperature": 9.0}, "clim": {"available": True}})
    return client


def test_route_bascule_puis_annulation(home, api):
    with freeze_time(NOW):
        _login(api)
        status = api.get("/api/thermostat/poele-switch").get_json()
        assert status["blocker"] is None and all(o["available"] for o in status["options"])
        resp = api.post("/api/thermostat/poele-switch/4", headers=FETCH)
        assert resp.status_code == 200 and resp.get_json()["forced_until"] == "14h00"
        assert home.calls == ["poele_on"]
        assert th.get_state()["clim_overlap_until"]
        status = api.get("/api/thermostat/poele-switch").get_json()
        assert status["forced_until"] == "14h00" and "déjà allumé" in status["blocker"]
        assert api.post("/api/thermostat/poele-switch/2", headers=FETCH).status_code == 409
        assert api.delete("/api/thermostat/poele-switch", headers=FETCH).status_code == 200
        assert th.forced_poele_until() is None and home.poele == "heat"


def test_route_clim_pas_encore_vue_par_le_thermostat(home, api, monkeypatch):
    with freeze_time(NOW):
        home.save(state="off", active_system=None)
        monkeypatch.setattr(ha, "get_clim_state", lambda cfg: {"state": home.clim, "last_changed": "2025-01-06T08:00:00+00:00"})
        _login(api)
        assert api.post("/api/thermostat/poele-switch/end", headers=FETCH).status_code == 200
        assert home.poele == "heat" and th.forced_poele_until() == datetime(2025, 1, 6, 22, 0)


def test_route_refus_et_echec_sans_forcage(home, api):
    with freeze_time("2025-01-06 16:00:00"):
        _login(api)
        assert api.post("/api/thermostat/poele-switch/3", headers=FETCH).status_code == 400
        assert api.post("/api/thermostat/poele-switch/8", headers=FETCH).status_code == 409
        home.fail = True
        assert api.post("/api/thermostat/poele-switch/4", headers=FETCH).status_code == 502
        assert th.forced_poele_until() is None and home.clim == "heat"


def test_extinction_manuelle_du_poele_annule_le_forcage(home, api):
    with freeze_time(NOW):
        _login(api)
        api.post("/api/thermostat/poele-switch/4", headers=FETCH)
        api.post("/api/ha/turn_off?manual=true", headers=FETCH)
        assert th.forced_poele_until() is None
