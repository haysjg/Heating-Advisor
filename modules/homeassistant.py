"""
Client Home Assistant — contrôle optionnel du poêle via l'API REST HA.
N'est utilisé que si HOME_ASSISTANT.enabled = True dans la config.
"""

import json
import logging
import re
import threading
import time

import requests

from modules.crypto import decrypt_password

logger = logging.getLogger(__name__)


# Session HTTP partagée : connexions persistantes vers HA au lieu d'une connexion TCP par appel
_session = requests.Session()

READ_TIMEOUT = 5         # lecture d'état (HA local)
SERVICE_TIMEOUT = 15     # appel de service (peut transiter par le cloud du fabricant)
STATES_TTL_SECONDS = 5   # durée de validité de l'instantané de tous les états

CLIM_OFF_SENDS = 3           # la clim ne confirme pas l'ordre infrarouge du Sensibo : extinction répétée
CLIM_OFF_REPEAT_SECONDS = 5  # écart entre deux envois

_clim_off_lock = threading.Lock()
_clim_off_cancel = threading.Event()  # répétitions en cours, annulées par un rallumage ou une nouvelle extinction

_states_lock = threading.Lock()
_states_cache = {"url": None, "at": 0.0, "states": {}}


def _request(url: str, token: str, method: str = "GET", body: dict = None) -> dict:
    resp = _session.request(
        method,
        url,
        json=body,
        headers={"Authorization": f"Bearer {decrypt_password(token)}"},
        timeout=SERVICE_TIMEOUT if method != "GET" else READ_TIMEOUT,
    )
    resp.raise_for_status()
    if method != "GET":
        invalidate_states()
    return resp.json()


def invalidate_states() -> None:
    """Oublie l'instantané des états (après une commande, la lecture suivante interroge HA)."""
    with _states_lock:
        _states_cache["at"] = 0.0


def _all_states(cfg: dict) -> dict:
    """Instantané de tous les états HA (un seul GET /api/states), partagé quelques secondes
    entre les routes et les jobs au lieu d'un appel par entité."""
    base = cfg["url"].rstrip("/")
    with _states_lock:
        if _states_cache["url"] == base and time.monotonic() - _states_cache["at"] < STATES_TTL_SECONDS:
            return _states_cache["states"]
        states = {s["entity_id"]: s for s in _request(f"{base}/api/states", cfg["token"])}
        _states_cache.update(url=base, at=time.monotonic(), states=states)
        return states


def _get_entity(cfg: dict, entity_id: str) -> dict:
    """État d'une entité. Lève LookupError si l'entité n'existe pas dans HA."""
    state = _all_states(cfg).get(entity_id)
    if state is None:
        raise LookupError(f"entité {entity_id} introuvable dans Home Assistant")
    return state


def is_configured(cfg: dict) -> bool:
    """Retourne True si HA est activé et configuré."""
    return bool(
        cfg.get("enabled")
        and cfg.get("url")
        and cfg.get("token")
        and cfg.get("poele_entity_id")
    )


def turn_on(cfg: dict) -> bool:
    """Allume le poêle via HA."""
    if not is_configured(cfg):
        return False
    try:
        entity_id = cfg["poele_entity_id"]
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/climate/turn_on",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id},
        )
        logger.info("HA : poêle allumé (%s)", entity_id)
        return True
    except Exception as e:
        logger.error("HA turn_on échoué : %s", e)
        return False


def turn_off(cfg: dict) -> bool:
    """Éteint le poêle via HA."""
    if not is_configured(cfg):
        return False
    try:
        entity_id = cfg["poele_entity_id"]
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/climate/turn_off",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id},
        )
        logger.info("HA : poêle éteint (%s)", entity_id)
        return True
    except Exception as e:
        logger.error("HA turn_off échoué : %s", e)
        return False


def get_state(cfg: dict) -> dict | None:
    """Retourne l'état actuel de l'entité poêle."""
    if not is_configured(cfg):
        return None
    try:
        entity_id = cfg["poele_entity_id"]
        return _get_entity(cfg, entity_id)
    except Exception as e:
        logger.error("HA get_state échoué : %s", e)
        return None


def get_indoor_climate(cfg: dict) -> dict | None:
    """Retourne la température et/ou l'humidité intérieure depuis le Shelly via HA."""
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return None
    temp_entity = cfg.get("shelly_temp_entity_id")
    humidity_entity = cfg.get("shelly_humidity_entity_id")
    if not temp_entity and not humidity_entity:
        return None
    result = {}
    try:
        if temp_entity:
            state = _get_entity(cfg, temp_entity)
            raw = state.get("state")
            result["temperature"] = float(raw) if raw not in (None, "unavailable", "unknown") else None
        if humidity_entity:
            state = _get_entity(cfg, humidity_entity)
            raw = state.get("state")
            result["humidity"] = float(raw) if raw not in (None, "unavailable", "unknown") else None
    except Exception as e:
        logger.error("HA get_indoor_climate échoué : %s", e)
        return None
    return result or None


UNKNOWN_PERSON_STATES = (None, "unknown", "unavailable")


def get_presence_extended(cfg: dict, person_entities: list, nearby_zone_name: str) -> str | None:
    """
    Retourne le statut de présence étendu :
    - "home"   : au moins une personne est à la maison (zone home)
    - "nearby" : personne à la maison, mais au moins une dans la zone de proximité
    - "away"   : tout le monde hors des deux zones
    - None     : erreur, config manquante, ou personne à la maison mais au moins un état inconnu
    """
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return None
    if not person_entities:
        return None
    try:
        states = []
        for entity_id in person_entities:
            state = _get_entity(cfg, entity_id)
            person_state = state.get("state", "not_home")
            states.append(person_state)
            logger.info("HA présence — %s: %s", entity_id, person_state)
        if any(s == "home" for s in states):
            return "home"
        unknown = [e for e, s in zip(person_entities, states) if s in UNKNOWN_PERSON_STATES]
        if unknown:
            # Téléphone déconnecté ou HA qui redémarre : la personne est peut-être à la maison
            logger.warning("HA présence — état inconnu pour %s : présence indéterminée", ", ".join(unknown))
            return None
        nearby_lower = nearby_zone_name.lower()
        if any(s.lower() == nearby_lower for s in states):
            if not any(s == nearby_zone_name for s in states):
                logger.warning(
                    "HA présence — zone '%s' reconnue en ignorant la casse (config: '%s'). "
                    "Corriger nearby_zone_name dans la config.",
                    next(s for s in states if s.lower() == nearby_lower),
                    nearby_zone_name,
                )
            return "nearby"
        logger.debug("HA présence — aucun dans zone proximité '%s', états: %s", nearby_zone_name, states)
        return "away"
    except Exception as e:
        logger.error("HA get_presence_extended échoué : %s", e)
        return None


def get_people_status(cfg: dict, person_entities: list, nearby_zone_name: str = "") -> list | None:
    """
    Position de chaque personne suivie, pour l'affichage :
    [{"entity_id", "name", "status", "zone"}] où status vaut "home", "nearby", "away"
    ou "unknown" (entité absente de HA ou état indisponible) et zone est l'état HA brut
    (nom de zone, ex. "Travail", quand la personne est dans une autre zone que home/proximité).
    None si HA n'est pas configuré ou injoignable.
    """
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return None
    if not person_entities:
        return None
    try:
        states = _all_states(cfg)
    except Exception as e:
        logger.error("HA get_people_status échoué : %s", e)
        return None
    nearby_lower = (nearby_zone_name or "").lower()
    people = []
    for entity_id in person_entities:
        entity = states.get(entity_id) or {}
        raw = entity.get("state")
        name = (entity.get("attributes") or {}).get("friendly_name") \
            or entity_id.split(".", 1)[-1].replace("_", " ").title()
        if raw in UNKNOWN_PERSON_STATES:
            status = "unknown"
        elif raw == "home":
            status = "home"
        elif nearby_lower and raw.lower() == nearby_lower:
            status = "nearby"
        else:
            status = "away"
        people.append({"entity_id": entity_id, "name": name, "status": status,
                       "zone": raw if status == "away" and raw != "not_home" else None})
    return people


def get_presence(cfg: dict, person_entities: list) -> bool | None:
    """
    Retourne True si au moins une personne est à la maison,
    False si tout le monde est absent, None en cas d'erreur, de config manquante
    ou si personne n'est à la maison mais qu'au moins un état est inconnu.
    """
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return None
    if not person_entities:
        return None
    try:
        states = [_get_entity(cfg, e).get("state", "not_home") for e in person_entities]
        if "home" in states:
            return True
        if any(s in UNKNOWN_PERSON_STATES for s in states):
            logger.warning("HA présence — état inconnu : présence indéterminée")
            return None
        return False
    except Exception as e:
        logger.error("HA get_presence échoué : %s", e)
        return None


def get_entities(cfg: dict, entity_ids: list) -> dict | None:
    """États bruts de plusieurs entités (clé = entity_id, entités absentes de HA omises).
    None si HA n'est pas configuré ou injoignable."""
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return None
    try:
        states = _all_states(cfg)
    except Exception as e:
        logger.error("HA get_entities échoué : %s", e)
        return None
    return {e: states[e] for e in entity_ids if e in states}


def get_entity_state(cfg: dict, entity_id: str) -> dict | None:
    """Retourne l'état d'une entité HA quelconque."""
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return None
    try:
        return _get_entity(cfg, entity_id)
    except Exception as e:
        logger.error("HA get_entity_state(%s) échoué : %s", entity_id, e)
        return None


ENERGY_UNITS = ("Wh", "kWh", "MWh")


def find_energy_sensor(cfg: dict, entity_id: str) -> list:
    """Compteurs d'énergie (sensor.* en Wh / kWh / MWh) du même appareil HA que `entity_id`, le plus probable
    d'abord (device_class energy, puis total_increasing). Lève une exception si HA ne répond pas.

    L'API REST ne relie pas les entités à leur appareil : on passe par l'API template (device_id / device_entities).
    """
    if not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", entity_id or ""):
        raise ValueError(f"entité invalide : {entity_id!r}")
    template = (f"{{% set d = device_id({json.dumps(entity_id)}) %}}"
                "{{ (device_entities(d) if d else []) | tojson }}")
    resp = _session.post(f"{cfg['url'].rstrip('/')}/api/template", json={"template": template},
                         headers={"Authorization": f"Bearer {decrypt_password(cfg['token'])}"},
                         timeout=READ_TIMEOUT)
    resp.raise_for_status()
    siblings = json.loads(resp.text or "[]")
    states = _all_states(cfg)
    found = []
    for eid in siblings:
        attrs = (states.get(eid) or {}).get("attributes") or {}
        if eid.startswith("sensor.") and attrs.get("unit_of_measurement") in ENERGY_UNITS:
            found.append((attrs.get("device_class") != "energy", attrs.get("state_class") != "total_increasing", eid))
    return [eid for *_, eid in sorted(found)]


# Chauffe des appareils Overkiz : diagnostics lus au plus une fois par relevé de l'historique (10 min)
WORKING_RATE_TTL_SECONDS = 9 * 60
# Échecs répétés (le cloud Overkiz répond « Too many requests » et HA renvoie 500) : délai doublé à chaque échec
# jusqu'à ce plafond ; réessayer toutes les 10 min entretient le blocage
WORKING_RATE_BACKOFF_MAX_SECONDS = 4 * 3600
_overkiz_lock = threading.Lock()
_overkiz_devices = {}  # entity_id -> (config_entry_id, device_id, clé d'appareil) ou None (pas Overkiz)
_overkiz_setups = {}   # config_entry_id -> (instant, {clé d'appareil: {"rate", "power_w"}} ou None, délai avant relecture)


def _overkiz_key(device_url: str) -> str:
    """Clé d'un appareil Overkiz commune à son identifiant HA (io://0817-8664-2196/1055932) et à son URL
    dans les diagnostics, masquée par HA (io://****-****-2196/1055932#1) : « 2196/1055932 »."""
    return device_url.split("#")[0].rsplit("-", 1)[-1]


def _overkiz_device(cfg: dict, entity_id: str) -> tuple | None:
    """(config_entry_id, device_id, clé d'appareil) d'une entité Overkiz, None pour une autre intégration
    (via l'API template, mémorisé). Lève une exception si HA ne répond pas."""
    if entity_id not in _overkiz_devices:
        template = ("{% set e = " + json.dumps(entity_id) + " %}{% set c = config_entry_id(e) %}"
                    "{% set d = device_id(e) %}"
                    "{{ [c, config_entry_attr(c, 'domain') if c else none, d,"
                    " (device_attr(d, 'identifiers') | map('last') | list) if d else []] | tojson }}")
        resp = _session.post(f"{cfg['url'].rstrip('/')}/api/template", json={"template": template},
                             headers={"Authorization": f"Bearer {decrypt_password(cfg['token'])}"},
                             timeout=READ_TIMEOUT)
        resp.raise_for_status()
        entry_id, domain, device_id, identifiers = json.loads(resp.text or "[null, null, null, []]")
        overkiz = domain == "overkiz" and device_id and identifiers
        _overkiz_devices[entity_id] = (entry_id, device_id, _overkiz_key(str(identifiers[0]))) if overkiz else None
    return _overkiz_devices[entity_id]


PROGRAM_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_HHMM = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d|24:00")


def _overkiz_program(states: dict) -> dict | None:
    """Programmation hebdomadaire d'un radiateur Atlantic : créneaux Confort de chaque jour, lundi d'abord
    (`core:TimeProgramState`, créneaux vides « 00:00-00:00 » ignorés), températures Confort et Éco
    (Confort − abaissement `io:SetpointLoweringTemperatureInProgModeState`). None si illisible."""
    program = states.get("core:TimeProgramState")
    if not isinstance(program, list):
        return None
    days = {}
    for item in program:
        for day, slots in (item.items() if isinstance(item, dict) else []):
            days[day] = [[slot["start"], slot["end"]] for slot in slots if isinstance(slot, dict)
                         and _HHMM.fullmatch(str(slot.get("start"))) and _HHMM.fullmatch(str(slot.get("end")))
                         and slot["start"] < slot["end"]] if isinstance(slots, list) else []
    if not all(day in days for day in PROGRAM_DAYS):
        return None
    comfort = states.get("core:ComfortRoomTemperatureState")
    lowering = states.get("io:SetpointLoweringTemperatureInProgModeState")
    comfort = float(comfort) if isinstance(comfort, (int, float)) else None
    eco = comfort - lowering if comfort is not None and isinstance(lowering, (int, float)) else None
    return {"days": [days[day] for day in PROGRAM_DAYS], "comfort": comfort, "eco": eco}


def _overkiz_setup_heating(diag: dict) -> dict:
    """{clé d'appareil: {"rate", "power_w", "program"}} des appareils d'une passerelle qui publient un taux de
    chauffe (`io:CurrentWorkingRateState`, 0–100 %), avec leur puissance nominale (`io:PowerState`, W) et leur
    programmation (`_overkiz_program`) si connues."""
    result = {}
    for device in ((diag.get("data") or {}).get("setup") or {}).get("devices") or []:
        url = device.get("deviceURL") or ""
        states = {st.get("name"): st.get("value") for st in device.get("states") or []}
        rate = states.get("io:CurrentWorkingRateState")
        if not url.endswith("#1") or not isinstance(rate, (int, float)):
            continue
        power = states.get("io:PowerState")
        result[_overkiz_key(url)] = {"rate": float(rate),
                                     "power_w": float(power) if isinstance(power, (int, float)) and power > 0 else None,
                                     "program": _overkiz_program(states)}
    return result


def get_overkiz_heating(cfg: dict, entity_ids: list) -> dict:
    """Chauffe en cours des appareils Atlantic (Overkiz) parmi `entity_ids` :
    {entity_id: {"rate": taux de chauffe 0–100 %, "power_w": puissance nominale ou None,
                 "program": programmation hebdomadaire (`_overkiz_program`) ou None}}.

    HA n'expose ni le taux ni la puissance (et pas `hvac_action` pour les sèche-serviettes) : on les lit dans
    les diagnostics d'un appareil (`/api/diagnostics`, qui interroge le cloud Overkiz et décrit toute la
    passerelle), un appel par passerelle au plus toutes les WORKING_RATE_TTL_SECONDS ; un échec est mémorisé
    aussi longtemps, puis deux fois plus à chaque nouvel échec (jusqu'à WORKING_RATE_BACKOFF_MAX_SECONDS). Entités d'une autre intégration ou absentes des diagnostics : omises.
    """
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return {}
    result = {}
    with _overkiz_lock:
        for entity_id in entity_ids:
            if not entity_id.startswith("climate."):
                continue
            try:
                device = _overkiz_device(cfg, entity_id)
            except Exception as e:
                logger.error("HA : appareil Overkiz de %s introuvable : %s", entity_id, e)
                continue
            if device is None:
                continue
            entry_id, device_id, key = device
            cached = _overkiz_setups.get(entry_id)
            if not cached or time.monotonic() - cached[0] >= cached[2]:
                setup, delay = None, WORKING_RATE_TTL_SECONDS
                try:
                    resp = _session.get(
                        f"{cfg['url'].rstrip('/')}/api/diagnostics/config_entry/{entry_id}/device/{device_id}",
                        headers={"Authorization": f"Bearer {decrypt_password(cfg['token'])}"},
                        timeout=SERVICE_TIMEOUT,
                    )
                    resp.raise_for_status()
                    setup = _overkiz_setup_heating(resp.json())
                except Exception as e:
                    if cached and cached[1] is None:
                        delay = min(cached[2] * 2, WORKING_RATE_BACKOFF_MAX_SECONDS)
                    logger.error("HA : diagnostics Overkiz illisibles (%s), nouvel essai dans %d min : %s",
                                 entity_id, delay // 60, e)
                cached = _overkiz_setups[entry_id] = (time.monotonic(), setup, delay)
            if cached[1] and key in cached[1]:
                result[entity_id] = cached[1][key]
    return result


def turn_off_entity(cfg: dict, entity_id: str) -> bool:
    """Éteint une entité HA (climate, switch, etc.)."""
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return False
    domain = entity_id.split(".")[0]
    try:
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/{domain}/turn_off",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id},
        )
        logger.info("HA : %s éteint", entity_id)
        return True
    except Exception as e:
        logger.error("HA turn_off_entity(%s) échoué : %s", entity_id, e)
        return False


def _resume_service(cfg: dict, entity_id: str) -> tuple[str, dict] | None:
    """Service de rallumage d'un climate en programmation interne (Atlantic via Overkiz), None sinon.
    `climate.turn_on` de HA le mettrait en « heat », le mode Manuel qui chauffe en continu à la consigne.
    Radiateur : mode « auto » = Programmation. Sèche-serviettes (preset « prog », sans presets Confort/Eco) :
    « auto » y est le mode intelligent (apprentissage), la Programmation est le preset « prog »."""
    if not entity_id.startswith("climate."):
        return None
    try:
        attributes = _get_entity(cfg, entity_id).get("attributes") or {}
    except Exception:
        return None
    presets = attributes.get("preset_modes") or []
    if "prog" in presets and "comfort" not in presets:
        return "set_preset_mode", {"preset_mode": "prog"}
    if "auto" in (attributes.get("hvac_modes") or []):
        return "set_hvac_mode", {"hvac_mode": "auto"}
    return None


def turn_on_entity(cfg: dict, entity_id: str) -> bool:
    """Allume une entité HA (climate, switch, etc.). Un climate Atlantic est remis en Programmation
    (`_resume_service`), sinon `turn_on`."""
    if not cfg.get("enabled") or not cfg.get("url") or not cfg.get("token"):
        return False
    domain = entity_id.split(".")[0]
    try:
        resume = _resume_service(cfg, entity_id)
        if resume:
            service, data = resume
            _request(
                f"{cfg['url'].rstrip('/')}/api/services/climate/{service}",
                cfg["token"],
                method="POST",
                body={"entity_id": entity_id, **data},
            )
            logger.info("HA : %s allumé en programmation (%s)", entity_id, service)
            return True
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/{domain}/turn_on",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id},
        )
        logger.info("HA : %s allumé", entity_id)
        return True
    except Exception as e:
        logger.error("HA turn_on_entity(%s) échoué : %s", entity_id, e)
        return False


def is_clim_configured(cfg: dict) -> bool:
    """Retourne True si HA est activé et la clim configurée."""
    return bool(
        cfg.get("enabled")
        and cfg.get("url")
        and cfg.get("token")
        and cfg.get("clim_entity_id")
    )


def turn_on_clim(cfg: dict, target_temp: float) -> bool:
    """Allume la clim en mode chauffage et règle la température cible."""
    if not is_clim_configured(cfg):
        return False
    try:
        entity_id = cfg["clim_entity_id"]
        _cancel_clim_off_repeats()
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/climate/set_hvac_mode",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id, "hvac_mode": "heat"},
        )
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/climate/set_temperature",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id, "temperature": target_temp},
        )
        logger.info("HA : clim allumée en mode heat à %.1f°C (%s)", target_temp, entity_id)
        return True
    except Exception as e:
        logger.error("HA turn_on_clim échoué : %s", e)
        return False


def set_clim_temperature(cfg: dict, target_temp: float) -> bool:
    """Change la consigne de la clim sans toucher à son mode (marche/arrêt)."""
    if not is_clim_configured(cfg):
        return False
    try:
        entity_id = cfg["clim_entity_id"]
        _request(
            f"{cfg['url'].rstrip('/')}/api/services/climate/set_temperature",
            cfg["token"],
            method="POST",
            body={"entity_id": entity_id, "temperature": target_temp},
        )
        logger.info("HA : consigne clim → %.1f°C (%s)", target_temp, entity_id)
        return True
    except Exception as e:
        logger.error("HA set_clim_temperature échoué : %s", e)
        return False


def _cancel_clim_off_repeats() -> threading.Event:
    """Annule les répétitions en cours (attend la fin d'un envoi déjà parti) et retourne
    le signal d'annulation de la série suivante."""
    global _clim_off_cancel
    with _clim_off_lock:
        _clim_off_cancel.set()
        _clim_off_cancel = threading.Event()
        return _clim_off_cancel


def _send_clim_off(cfg: dict) -> None:
    _request(
        f"{cfg['url'].rstrip('/')}/api/services/climate/turn_off",
        cfg["token"],
        method="POST",
        body={"entity_id": cfg["clim_entity_id"]},
    )


def _repeat_clim_off(cfg: dict, cancel: threading.Event) -> None:
    """Renvoie l'extinction, sauf si la clim a été rallumée entre-temps (par l'appli, Sensibo ou HA)."""
    for n in range(2, CLIM_OFF_SENDS + 1):
        if cancel.wait(CLIM_OFF_REPEAT_SECONDS):
            return
        try:
            with _clim_off_lock:
                if cancel.is_set():
                    return
                invalidate_states()
                state = _get_entity(cfg, cfg["clim_entity_id"]).get("state")
                if state not in ("off", "unavailable", "unknown"):
                    logger.info("HA : clim rallumée (%s), extinction non répétée", state)
                    return
                _send_clim_off(cfg)
            logger.info("HA : extinction clim renvoyée (%d/%d)", n, CLIM_OFF_SENDS)
        except Exception as e:
            logger.warning("HA : répétition %d/%d de l'extinction clim échouée : %s", n, CLIM_OFF_SENDS, e)


def turn_off_clim(cfg: dict) -> bool:
    """Éteint la clim via HA. Le résultat est celui du premier envoi ; l'ordre est ensuite répété
    en arrière-plan (CLIM_OFF_SENDS envois au total)."""
    if not is_clim_configured(cfg):
        return False
    try:
        cancel = _cancel_clim_off_repeats()
        _send_clim_off(cfg)
        logger.info("HA : clim éteinte (%s)", cfg["clim_entity_id"])
        threading.Thread(target=_repeat_clim_off, args=(dict(cfg), cancel),
                         name="clim-off-repeat", daemon=True).start()
        return True
    except Exception as e:
        logger.error("HA turn_off_clim échoué : %s", e)
        return False


def get_clim_state(cfg: dict) -> dict | None:
    """Retourne l'état actuel de l'entité clim."""
    if not is_clim_configured(cfg):
        return None
    try:
        entity_id = cfg["clim_entity_id"]
        return _get_entity(cfg, entity_id)
    except Exception as e:
        logger.error("HA get_clim_state échoué : %s", e)
        return None


def apply_recommendation(cfg: dict, system: str) -> bool:
    """
    Applique la recommandation du Heating Advisor au poêle.
    system : 'poele' → allume | autre → éteint
    """
    if not is_configured(cfg) or not cfg.get("auto_control"):
        return False
    if system == "poele":
        return turn_on(cfg)
    else:
        return turn_off(cfg)
