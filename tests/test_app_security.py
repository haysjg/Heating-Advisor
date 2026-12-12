"""Tests de sécurité des routes Flask (app.py)."""

import importlib
import threading
from unittest import mock

import pytest

pytest.importorskip("flask_limiter")
pytest.importorskip("apscheduler")


@pytest.fixture(scope="module")
def app_module():
    """Importe app.py sans démarrer le scheduler ni le premier calcul en arrière-plan."""
    from apscheduler.schedulers.background import BackgroundScheduler
    with mock.patch.object(BackgroundScheduler, "start"), mock.patch.object(threading.Thread, "start"):
        module = importlib.import_module("app")
    module.app.config["TESTING"] = True
    return module


@pytest.fixture
def client(app_module, monkeypatch):
    # Aucune écriture dans le vrai config_override.json
    monkeypatch.setattr(app_module, "_patch_override", lambda fn: fn({}))
    monkeypatch.setitem(app_module.config.AUTH, "password_hash", app_module.generate_password_hash("ancien-mdp"))
    monkeypatch.setitem(app_module.config.AUTH, "session_epoch", "")
    app_module.limiter.reset()
    return app_module.app.test_client()


def _login(client, password="ancien-mdp"):
    resp = client.post("/login", data={"password": password})
    assert resp.status_code == 302
    return client


FETCH = {"X-Requested-With": "fetch"}


# ── S-03 : un secret conservé ne part jamais vers un nouvel hôte ──────────

def test_config_refuse_changement_url_ha_sans_token(client, app_module, monkeypatch):
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "url", "http://192.168.1.2:8123")
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "token", "token-chiffre")
    _login(client)
    with mock.patch.object(app_module, "apply_overrides") as apply:
        resp = client.post("/api/config", json={"ha_url": "http://attaquant.example:8123", "ha_token": ""}, headers=FETCH)
    assert resp.status_code == 400
    assert "Home Assistant" in resp.get_json()["error"]
    apply.assert_not_called()
    assert app_module.config.HOME_ASSISTANT["url"] == "http://192.168.1.2:8123"


@pytest.mark.parametrize("payload", [
    {"ntfy_url": "https://autre.example", "ntfy_token": ""},
    {"smtp_host": "smtp.autre.example", "app_password": ""},
    {"imap_host": "imap.autre.example", "imap_password": ""},
])
def test_config_refuse_changement_hote_sans_secret(client, app_module, monkeypatch, payload):
    monkeypatch.setitem(app_module.config.NTFY, "url", "https://ntfy.sh")
    monkeypatch.setitem(app_module.config.NTFY, "token", "x")
    monkeypatch.setitem(app_module.config.EMAIL, "smtp_host", "smtp.gmail.com")
    monkeypatch.setitem(app_module.config.EMAIL, "app_password", "x")
    monkeypatch.setitem(app_module.config.ELECTRICITY, "imap_host", "imap.orange.fr")
    monkeypatch.setitem(app_module.config.ELECTRICITY, "imap_password", "x")
    assert app_module._secret_rebind_error(payload)


def test_config_accepte_meme_hote_ou_secret_ressaisi(app_module, monkeypatch):
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "url", "http://192.168.1.2:8123")
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "token", "token-chiffre")
    assert app_module._secret_rebind_error({"ha_url": "http://192.168.1.2:8123/", "ha_token": ""}) is None
    assert app_module._secret_rebind_error({"ha_url": "http://nouveau:8123", "ha_token": "nouveau-token"}) is None
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "token", "")
    assert app_module._secret_rebind_error({"ha_url": "http://nouveau:8123", "ha_token": ""}) is None


# ── S-05 : pas de détail interne dans les réponses 500 ──────────────────

def test_erreur_interne_sans_detail(client, app_module, monkeypatch):
    def boom(hours):
        raise RuntimeError("/app/data/history.db : database is locked")
    monkeypatch.setattr(app_module.history_module, "get_history", boom)
    _login(client)
    resp = client.get("/api/statistics")
    assert resp.status_code == 500
    body = resp.get_json()
    assert "history.db" not in resp.get_data(as_text=True)
    assert body["error_id"] in body["error"]


def test_erreur_non_rattrapee_gestionnaire_global(client, app_module, monkeypatch):
    def boom():
        raise RuntimeError("/app/data/deliveries.json : permission refusée")
    # Route sans try/except : c'est le gestionnaire global qui répond
    monkeypatch.setattr(app_module, "_load_deliveries", boom)
    _login(client)
    resp = client.delete("/api/stock/delivery/0", headers=FETCH)
    assert resp.status_code == 500
    assert "deliveries.json" not in resp.get_data(as_text=True)
    assert resp.get_json()["error_id"]


def test_erreurs_http_non_interceptees(client):
    _login(client)
    assert client.get("/route-inexistante").status_code == 404


# ── S-06 : changer le mot de passe déconnecte les autres sessions ────────

def test_changement_mot_de_passe_invalide_les_autres_sessions(app_module, client):
    autre = _login(app_module.app.test_client())
    _login(client)
    assert autre.get("/api/thermostat/state").status_code != 401

    resp = client.post("/api/auth/change-password",
                       json={"current_password": "ancien-mdp", "new_password": "nouveau-mdp"}, headers=FETCH)
    assert resp.status_code == 200

    # L'ancien cookie de l'autre appareil est rejeté, la session qui a changé le mot de passe reste connectée
    assert autre.get("/api/thermostat/state").status_code == 401
    assert client.get("/api/thermostat/state").status_code != 401


def test_deconnecter_tous_les_appareils(app_module, client):
    autre = _login(app_module.app.test_client())
    _login(client)
    resp = client.post("/api/auth/logout-all", headers=FETCH)
    assert resp.status_code == 200
    assert autre.get("/api/thermostat/state").status_code == 401
    assert client.get("/api/thermostat/state").status_code != 401


def test_changement_mot_de_passe_limite_les_essais(client):
    """Un cookie de session volé ne permet pas de deviner le mot de passe actuel à volonté."""
    _login(client)
    codes = [client.post("/api/auth/change-password",
                         json={"current_password": f"essai-{i}", "new_password": "nouveau-mdp"},
                         headers=FETCH).status_code for i in range(6)]
    assert codes == [403] * 5 + [429]


# ── En-têtes de sécurité ─────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/login", "/api/data"])
def test_en_tetes_de_securite(client, path):
    resp = client.get(path)
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "same-origin"


# ── Compte à rebours du thermostat ────────────────────────────────────────

def test_etat_thermostat_donne_prochaine_evaluation(client, app_module, monkeypatch):
    from datetime import datetime, timezone
    job = mock.Mock(next_run_time=datetime(2026, 11, 1, 18, 20, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module._scheduler, "get_job", lambda job_id: job if job_id == "thermostat_job" else None)
    _login(client)
    assert client.get("/api/thermostat/state").get_json()["next_check"] == "2026-11-01T18:20:00+00:00"

    monkeypatch.setattr(app_module._scheduler, "get_job", lambda job_id: None)
    assert client.get("/api/thermostat/state").get_json()["next_check"] is None


def test_evaluation_forcee_avance_le_passage(client, app_module, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module._scheduler, "get_job", lambda job_id: mock.Mock() if job_id == "thermostat_job" else None)
    monkeypatch.setattr(app_module._scheduler, "modify_job", lambda job_id, **kw: calls.append((job_id, kw)))
    _login(client)
    resp = client.post("/api/thermostat/check-now", headers=FETCH)
    assert resp.status_code == 200
    assert calls and calls[0][0] == "thermostat_job" and "next_run_time" in calls[0][1]

    monkeypatch.setattr(app_module._scheduler, "get_job", lambda job_id: None)
    assert client.post("/api/thermostat/check-now", headers=FETCH).status_code == 409


def test_reactivation_thermostat_controle_immediat(client, app_module, monkeypatch):
    # Poêle resté allumé pendant la désactivation : pas d'attente d'un intervalle complet
    calls = []
    monkeypatch.setitem(app_module.config.THERMOSTAT, "enabled", False)
    monkeypatch.setattr(app_module, "_reschedule_thermostat", lambda: None)
    monkeypatch.setattr(app_module._scheduler, "modify_job", lambda job_id, **kw: calls.append((job_id, kw)))
    _login(client)
    assert client.post("/api/thermostat/toggle", json={"enabled": True}, headers=FETCH).status_code == 200
    assert calls and calls[0][0] == "thermostat_job" and "next_run_time" in calls[0][1]

    calls.clear()
    assert client.post("/api/thermostat/toggle", json={"enabled": False}, headers=FETCH).status_code == 200
    assert not calls


def test_badges_accueil_suivent_etat_reel(app_module):
    # Thermostat désactivé pendant que le poêle tournait : état mémorisé « off » périmé
    stale = {"state": "off", "active_system": None}
    assert app_module._systems_running(stale, {"state": "heat"}, {"state": "off"}) == {"poele": True, "clim": False}
    # HA injoignable : repli sur l'état mémorisé
    on_clim = {"state": "on", "active_system": "clim"}
    assert app_module._systems_running(on_clim, None, {"state": "unavailable"}) == {"poele": False, "clim": True}


# ── Linky : le test d'accès utilise le PDL et la clé saisis ──────────────

def test_linky_test_utilise_les_valeurs_du_formulaire(client, app_module, monkeypatch):
    seen = {}

    def fake_test_access(cfg):
        seen.update(cfg)
        return True, "ok"

    monkeypatch.setattr(app_module.linky_module, "test_access", fake_test_access)
    _login(client)
    resp = client.post("/api/linky/test", json={"pdl": "0123 4567 8901 23", "token": "cle-saisie"}, headers=FETCH)
    assert resp.get_json()["status"] == "ok"
    assert seen["usage_point_id"] == "01234567890123"
    assert seen["token"] == "cle-saisie"


# ── Flux d'énergie de l'accueil ───────────────────────────────────────────

def test_heating_flow_metered_radiator_uses_observed_power(app_module, monkeypatch):
    # Radiateur mesuré qui chauffe en moyenne à 0,2 kW : le compteur ne doit pas filer à pleine puissance
    monkeypatch.setattr(app_module.history_module, "heating_today",
                        lambda cfg: {"since": {"poele": None, "clim": None},
                                     "today_cost": {"poele": 0, "clim": 0, "total": 0.0123}})
    monkeypatch.setattr(app_module.history_module, "radiator_avg_kw", lambda entity_id, power: 0.2)
    data = {"tempo": {"today": {"color": "BLUE", "label": "Bleu"}, "current_period": "HC"}}
    radiateurs = [{"entity_id": "climate.r", "name": "Salon", "state": "auto", "on": True, "known": True,
                   "metered": True}]
    f = app_module._heating_flow(data, {"state": "off"}, None, radiateurs)
    price = app_module.config.TEMPO_PRICES["BLUE"]["HC"]
    assert f["cost_per_hour"] == round(0.2 * price, 4)
    assert f["today_cost"] == 0.0123


def test_heating_flow_puissance_appelee_overkiz(app_module, monkeypatch):
    # Taux de chauffe Overkiz connu : puissance appelée, ni moyenne observée ni pleine puissance
    monkeypatch.setattr(app_module.history_module, "heating_today",
                        lambda cfg: {"since": {"poele": None, "clim": None},
                                     "today_cost": {"poele": 0, "clim": 0, "total": 0}})
    monkeypatch.setattr(app_module.history_module, "radiator_avg_kw", lambda entity_id, power: 0.2)
    data = {"tempo": {"today": {"color": "BLUE", "label": "Bleu"}, "current_period": "HC"}}
    radiateurs = [{"entity_id": "climate.r", "name": "Sdb", "state": "auto", "on": True, "known": True,
                   "metered": True, "power_kw": 1.5, "draw_kw": 0.585}]
    f = app_module._heating_flow(data, {"state": "off"}, None, radiateurs)
    price = app_module.config.TEMPO_PRICES["BLUE"]["HC"]
    assert f["cost_per_hour"] == round(0.585 * price, 4)
    assert f["radiateurs"]["items"][0]["power_kw"] == 1.5


def test_heating_flow_jour_rouge(app_module, monkeypatch):
    monkeypatch.setattr(app_module.history_module, "heating_today",
                        lambda cfg: {"since": {"poele": "2026-11-14T13:00:00", "clim": None},
                                     "today_cost": {"poele": 1.2, "clim": 0.0, "total": 1.2}})
    monkeypatch.setattr(app_module.ha_client, "is_clim_configured", lambda cfg: True)
    data = {"tempo": {"today": {"color": "RED", "label": "Rouge"}, "current_period": "HP"},
            "weather": {"temperature": 3.0}, "indoor": {"temperature": 20.1}}
    radiateurs = [{"entity_id": "switch.r1", "name": "Combles", "enabled": True, "state": "off", "on": False,
                   "known": True, "managed_off": True},
                  {"entity_id": "climate.r2", "name": "Coin lecture", "enabled": False, "state": "auto", "on": True,
                   "known": True, "managed_off": False, "metered": True, "today_kwh": 1.0, "today_cost": 0.17}]
    f = app_module._heating_flow(data, {"state": "heat"}, {"state": "off"}, radiateurs)
    assert f["poele"]["on"] and f["poele"]["since"] == "2026-11-14T13:00:00"
    assert f["poele"]["cost_per_hour"] > 0
    assert f["clim"]["excluded"] and not f["clim"]["on"]
    assert f["radiateurs"]["count"] == 2 and f["radiateurs"]["on"] == 1 and f["radiateurs"]["cut"]
    assert not f["radiateurs"]["grouped"]
    combles, lecture = f["radiateurs"]["items"]
    assert (combles["name"], combles["on"], combles["cut"], combles["cost_per_hour"]) == ("Combles", False, True, 0)
    # Jour rouge HP : 2 kW × 0,7295 €/kWh
    # Suivi seul (non piloté) mais bien présent ; en chauffe d'après hvac_action
    assert lecture["power_kw"] == 2.0 and lecture["metered"] and lecture["today_kwh"] == 1.0
    assert lecture["cost_per_hour"] == round(2.0 * app_module.config.TEMPO_PRICES["RED"]["HP"], 2)
    assert round(f["cost_per_hour"], 2) == round(f["poele"]["cost_per_hour"] + lecture["cost_per_hour"], 2)
    assert f["today_cost"] == 1.2 and f["indoor"] == 20.1


def test_heating_flow_ha_injoignable(app_module, monkeypatch):
    monkeypatch.setattr(app_module.history_module, "heating_today",
                        lambda cfg: {"since": {"poele": None, "clim": None},
                                     "today_cost": {"poele": 0, "clim": 0, "total": 0}})
    f = app_module._heating_flow({"tempo": {}, "weather": {}}, None, None, [])
    assert not f["poele"]["known"] and not f["poele"]["on"]
    assert f["cost_per_hour"] == 0 and f["tempo"]["color"] == "UNKNOWN"


def test_heating_flow_radiateurs_regroupes(app_module, monkeypatch):
    monkeypatch.setattr(app_module.history_module, "heating_today",
                        lambda cfg: {"since": {"poele": None, "clim": None},
                                     "today_cost": {"poele": 0, "clim": 0, "total": 0}})
    radiateurs = [{"entity_id": f"climate.r{i}", "name": f"R{i}", "state": "auto", "on": i == 0} for i in range(5)]
    f = app_module._heating_flow({"tempo": {}, "weather": {}}, None, None, radiateurs)
    assert f["radiateurs"]["grouped"] and f["radiateurs"]["count"] == 5 and f["radiateurs"]["on"] == 1
    assert f["radiateurs"]["cost_per_hour"] == f["radiateurs"]["items"][0]["cost_per_hour"] > 0


def test_compteur_energie_radiateur(app_module):
    assert app_module._radiator_energy_entity(" sensor.io_9013577_5_electric_energy_consumption ") == \
        "sensor.io_9013577_5_electric_energy_consumption"
    assert app_module._radiator_energy_entity(None) == ""
    with pytest.raises(ValueError):
        app_module._radiator_energy_entity("climate.i2g_actuator_4")


def test_record_radiators_suivis_et_compteur(app_module, monkeypatch):
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "enabled", True)
    monkeypatch.setitem(app_module.config.RADIATEURS_TEMPO_ROUGE, "enabled", False)
    monkeypatch.setitem(app_module.config.RADIATEURS_TEMPO_ROUGE, "entities",
                        [{"entity_id": "climate.i2g_actuator_4", "name": "Coin lecture", "enabled": False,
                          "energy_entity_id": "sensor.lecture_energy"}])
    states = {"climate.i2g_actuator_4": {"state": "auto", "attributes": {"hvac_action": "heating"}},
              "sensor.lecture_energy": {"state": "4251000", "attributes": {"unit_of_measurement": "Wh"}}}
    monkeypatch.setattr(app_module.ha_client, "get_entity_state", lambda cfg, eid: states.get(eid))
    monkeypatch.setattr(app_module.ha_client, "get_overkiz_heating", lambda cfg, eids: {})
    seen = {}
    monkeypatch.setattr(app_module.history_module, "record_radiators", lambda r, price: seen.update(rows=r))
    app_module._record_radiators({"tempo": {}})
    # Règle jour rouge désactivée et radiateur non piloté : sa consommation est quand même suivie
    assert seen["rows"] == [{"entity_id": "climate.i2g_actuator_4", "on": True, "power_kw": 2.0, "draw_kw": None,
                             "metered": True, "meter_kwh": 4251.0}]


def test_record_radiators_taux_de_chauffe_overkiz(app_module, monkeypatch):
    """Sèche-serviettes sans hvac_action : en chauffe, puissance nominale et appelée d'après Overkiz."""
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "enabled", True)
    monkeypatch.setitem(app_module.config.RADIATEURS_TEMPO_ROUGE, "entities",
                        [{"entity_id": "climate.serenis", "name": "Sdb", "enabled": True, "power_kw": 2.0},
                         {"entity_id": "switch.combles", "name": "Combles", "enabled": True, "power_kw": 2.0}])
    states = {"climate.serenis": {"state": "auto", "attributes": {"preset_mode": "prog"}},
              "switch.combles": {"state": "on"}}
    monkeypatch.setattr(app_module.ha_client, "get_entity_state", lambda cfg, eid: states.get(eid))
    asked = []
    monkeypatch.setattr(app_module.ha_client, "get_overkiz_heating",
                        lambda cfg, eids: asked.append(eids) or {"climate.serenis": {"rate": 39.0, "power_w": 1500.0}})
    rows = {r["entity_id"]: r for r in app_module._radiator_states()}
    assert asked == [["climate.serenis", "switch.combles"]]
    assert rows["climate.serenis"]["on"] is True
    assert (rows["climate.serenis"]["power_kw"], rows["climate.serenis"]["draw_kw"]) == (1.5, 0.585)
    assert (rows["switch.combles"]["power_kw"], rows["switch.combles"]["draw_kw"]) == (2.0, None)


def test_historique_compte_les_radiateurs_en_chauffe(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "get_analysis", lambda: {"weather": {"temperature": 5.0}, "tempo": {}})
    monkeypatch.setattr(app_module.ha_client, "get_state", lambda cfg: {"state": "off"})
    monkeypatch.setattr(app_module.ha_client, "get_clim_state", lambda cfg: None)
    monkeypatch.setattr(app_module, "_radiator_states", lambda: [
        {"entity_id": "climate.a", "on": True, "power_kw": 1.0, "metered": False, "meter_kwh": None},
        {"entity_id": "climate.b", "on": False, "power_kw": 1.0, "metered": False, "meter_kwh": None}])
    seen = {}
    monkeypatch.setattr(app_module.history_module, "record", lambda *a: seen.update(args=a) or False)
    monkeypatch.setattr(app_module.history_module, "record_radiators", lambda rows, price: seen.update(rows=rows))
    monkeypatch.setattr(app_module.pellet_refill, "tick", lambda *a: None)
    app_module._record_history()
    assert seen["args"][-2:] == (1, ["climate.a"]) and len(seen["rows"]) == 2


def test_puissance_radiateur(app_module, monkeypatch):
    monkeypatch.setitem(app_module.config.RADIATEURS_TEMPO_ROUGE, "entities",
                        [{"entity_id": "switch.r1", "name": "Combles", "enabled": True, "power_kw": 1.5},
                         {"entity_id": "switch.r2", "name": "Coin lecture", "enabled": True}])
    assert app_module._radiator_power("switch.r1") == 1.5
    assert app_module._radiator_power("switch.r2") == 2.0          # valeur par défaut
    assert app_module._radiator_power_value("1,8") == 1.8
    assert app_module._radiator_power_value(None) == 2.0
    with pytest.raises(ValueError):
        app_module._radiator_power_value(25)


def test_detecter_compteur_energie(app_module, monkeypatch):
    monkeypatch.setattr(app_module.config, "HOME_ASSISTANT",
                        {**app_module.config.HOME_ASSISTANT, "enabled": True, "url": "http://ha", "token": "t"})
    monkeypatch.setattr(app_module.ha_client, "find_energy_sensor", lambda cfg, eid: ["sensor.io_5_energy"])
    with app_module.app.test_request_context(json={"entity_id": "climate.i2g_actuator_4"}):
        d = app_module.api_radiateurs_detect_energy().get_json()
    assert d == {"status": "ok", "entity_id": "sensor.io_5_energy", "others": []}
    monkeypatch.setattr(app_module.ha_client, "find_energy_sensor", lambda cfg, eid: [])
    with app_module.app.test_request_context(json={"entity_id": "climate.i2g_actuator_4"}):
        assert app_module.api_radiateurs_detect_energy().get_json()["status"] == "error"


# ── Radiateurs : horaire de reprise après un jour rouge ──────────

def test_radiateurs_reprise_horaire(app_module, monkeypatch):
    from datetime import datetime as real_dt
    managed = ["climate.lecture"]
    monkeypatch.setattr(app_module, "_load_managed_off", lambda: list(managed))
    monkeypatch.setattr(app_module, "_update_managed_off", lambda add=(), remove=(): None)
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "enabled", True)
    monkeypatch.setattr(app_module.config, "RADIATEURS_TEMPO_ROUGE", {
        "enabled": True, "weekend_restricted_entities": [],
        "entities": [{"entity_id": "climate.lecture", "name": "Lecture", "enabled": True, "resume_at": "22:00"},
                     {"entity_id": "climate.salon", "name": "Salon", "enabled": True}]})
    monkeypatch.setattr(app_module, "get_tempo_info", lambda *a: {"today": {"color": "RED"}})

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 7, 22, 0)
    monkeypatch.setattr(app_module, "datetime", FakeDT)
    on, off = [], []
    monkeypatch.setattr(app_module.ha_client, "turn_on_entity", lambda cfg, e: on.append(e) or True)
    monkeypatch.setattr(app_module.ha_client, "turn_off_entity", lambda cfg, e: off.append(e) or True)
    with mock.patch("modules.ntfy_push.send"):
        app_module._run_radiateurs_tempo_rouge()
    # 22h : lecture rallumé à son horaire ; salon (reprise au jour bleu/blanc) ni rallumé ni recoupé en HC
    assert on == ["climate.lecture"] and off == []
    assert app_module._radiateurs_cron_times() == [(6, 0), (22, 0)]


def test_config_page_affiche_reprise(client, app_module, monkeypatch):
    monkeypatch.setitem(app_module.config.RADIATEURS_TEMPO_ROUGE, "entities",
                        [{"entity_id": "climate.lecture", "name": "Lecture", "enabled": True, "resume_at": "22:30"}])
    _login(client)
    html = client.get("/config").get_data(as_text=True)
    assert 'class="radiateur-resume" value="22:30"' in html


def test_config_page_signale_puissance_differente(client, app_module, monkeypatch):
    """Puissance saisie ≠ puissance nominale annoncée par l'appareil Atlantic : signalée dans /config."""
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "enabled", True)
    monkeypatch.setitem(app_module.config.RADIATEURS_TEMPO_ROUGE, "entities",
                        [{"entity_id": "climate.sdb", "name": "Sdb", "enabled": True, "power_kw": 2.0},
                         {"entity_id": "climate.fanny", "name": "Fanny", "enabled": True, "power_kw": 1.25}])
    monkeypatch.setattr(app_module.ha_client, "get_overkiz_heating", lambda cfg, eids: {
        "climate.sdb": {"rate": 0.0, "power_w": 1500.0}, "climate.fanny": {"rate": 100.0, "power_w": 1250.0}})
    _login(client)
    html = client.get("/config").get_data(as_text=True)
    assert html.count("radiateur-power-mismatch") == 1
    assert "l&#39;appareil annonce 1.5 kW" in html or "l'appareil annonce 1.5 kW" in html


def test_statut_radiateurs_mode_et_chauffe(app_module, monkeypatch):
    """Panneau Contrôles : état réel (mode et chauffe) de chaque radiateur, Serenis compris."""
    monkeypatch.setitem(app_module.config.HOME_ASSISTANT, "enabled", True)
    monkeypatch.setattr(app_module.config, "RADIATEURS_TEMPO_ROUGE", {"enabled": True, "entities": [
        {"entity_id": "climate.calissia", "name": "Chambre", "enabled": True},
        {"entity_id": "climate.serenis", "name": "Sdb", "enabled": True},
        {"entity_id": "switch.combles", "name": "Combles", "enabled": True}]})
    monkeypatch.setattr(app_module, "_load_managed_off", lambda: ["switch.combles"])
    states = {"climate.calissia": {"state": "auto", "attributes": {"hvac_action": "idle"}},
              "climate.serenis": {"state": "heat", "attributes": {}},
              "switch.combles": {"state": "off"}}
    monkeypatch.setattr(app_module.ha_client, "get_entity_state", lambda cfg, eid: states.get(eid))
    monkeypatch.setattr(app_module.ha_client, "get_overkiz_heating",
                        lambda cfg, eids: {"climate.serenis": {"rate": 80.0, "power_w": 1500.0, "program": None}})
    with app_module.app.test_request_context():
        d = app_module.api_radiateurs_status().get_json()
    got = {e["entity_id"]: (e["state"], e["on"], e["known"], e["managed_off"]) for e in d["entities"]}
    assert got == {"climate.calissia": ("auto", False, True, False),
                   "climate.serenis": ("heat", True, True, False),
                   "switch.combles": ("off", False, True, True)}
