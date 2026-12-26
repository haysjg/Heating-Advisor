"""
Mode Relax du poêle (Edilkamin) : ventilateur coupé, convection naturelle, puissance réduite.

Toutes les 5 min, l'appli active Relax quand la température ressentie approche de la consigne d'extinction,
et le coupe si elle redescend. Un changement fait à la main (télécommande, HA) est respecté jusqu'au prochain
allumage. Le thermostat n'en dépend pas : interrupteur absent de HA = chauffage normal, sans Relax.
"""

import logging
import os
from datetime import datetime, timedelta

from modules import homeassistant as ha_client
from modules import jsonstore
from modules import thermostat
from modules.ntfy_push import send as ntfy_send

logger = logging.getLogger(__name__)

STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "relax_state.json")

DEFAULT_MARGIN = 0.8            # Relax actif dès consigne d'extinction − cette marge (°C)
MARGIN_RANGE = (0.1, 3.0)
HYSTERESIS = 0.5                # ventilateur de retour sous consigne − marge − cette valeur (°C)
MIN_ON_MINUTES = 30             # chauffe avec ventilateur avant toute activation
RESET_AFTER_OFF_MINUTES = 30    # Relax remis à zéro une fois le poêle éteint et refroidi
MAX_ATTEMPTS = 3                # commandes sans effet avant abandon et alerte
MISSING_ALERT_MINUTES = 30      # interrupteur absent de HA depuis ce temps → alerte

_UNKNOWN = (None, "unavailable", "unknown")


def validate_margin(value) -> float:
    """Marge arrondie au dixième, ValueError hors bornes."""
    margin = round(float(value), 1)
    if not MARGIN_RANGE[0] <= margin <= MARGIN_RANGE[1]:
        raise ValueError(f"Marge du mode Relax : entre {MARGIN_RANGE[0]:g} et {MARGIN_RANGE[1]:g} °C")
    return margin


def is_active(ha_cfg: dict, poele_ha: dict | None) -> bool:
    """True si le poêle chauffe en mode Relax (état réel HA)."""
    if (poele_ha or {}).get("state") in (*_UNKNOWN, "off"):
        return False
    entity_id = ha_cfg.get("relax_entity_id")
    if not entity_id:
        return False
    states = ha_client.get_entities(ha_cfg, [entity_id]) or {}
    return (states.get(entity_id) or {}).get("state") == "on"


def _wanted(felt: float | None, temp_off: float, margin: float, on_minutes: float, current: bool) -> bool:
    """Relax souhaité ; `current` est conservé dans la zone d'hystérésis ou sans mesure de température."""
    if on_minutes < MIN_ON_MINUTES:
        return False
    if felt is None:
        return current
    gap = round(temp_off - felt, 2)
    if gap <= margin:
        return True
    if gap > margin + HYSTERESIS:
        return False
    return current


def _send(ha_cfg: dict, st: dict, on: bool, now: datetime) -> None:
    """Envoie la commande. L'essai est compté même en échec : un délai dépassé a pu être exécuté."""
    st.update(expected=on, sent_at=now.isoformat(), attempts=st.get("attempts", 0) + 1)
    command = ha_client.turn_on_entity if on else ha_client.turn_off_entity
    command(ha_cfg, ha_cfg["relax_entity_id"])


def _check_missing(st: dict, missing: bool, ntfy_cfg: dict, now: datetime) -> None:
    """Alerte unique si l'interrupteur manque durablement dans HA, puis retour à la normale."""
    if not missing:
        if st.pop("missing_alerted", False):
            ntfy_send("✅ Mode Relax de nouveau disponible", "L'interrupteur Relax du poêle est revenu dans "
                      "Home Assistant.", ntfy_cfg)
        st.pop("missing_since", None)
        return
    since = datetime.fromisoformat(st.setdefault("missing_since", now.isoformat()))
    if now - since >= timedelta(minutes=MISSING_ALERT_MINUTES) and not st.get("missing_alerted"):
        logger.warning("Relax : interrupteur absent de Home Assistant depuis %s", since)
        st["missing_alerted"] = True
        ntfy_send("⚠️ Mode Relax indisponible", "L'interrupteur Relax du poêle n'existe plus dans Home Assistant : "
                  "le chauffage continue sans lui. Recharger l'intégration Edilkamin (Paramètres → Appareils et "
                  "services).", ntfy_cfg)


def _release(ha_cfg: dict, st: dict) -> dict:
    """Option ou thermostat désactivé : rend le ventilateur si c'est l'appli qui l'avait coupé, puis oublie tout."""
    if st.get("cycle") and st.get("expected") and not st.get("manual"):
        entity_id = ha_cfg.get("relax_entity_id")
        states = ha_client.get_entities(ha_cfg, [entity_id])
        if states is None:
            return st  # HA injoignable : nouvel essai au prochain passage
        if (states.get(entity_id) or {}).get("state") == "on" and not ha_client.turn_off_entity(ha_cfg, entity_id):
            return st
    return {}


def _while_on(ha_cfg: dict, cfg: dict, ntfy_cfg: dict, st: dict, stove: dict, relax_on: bool,
              changed: datetime | None, now: datetime) -> None:
    """Poêle allumé : nouveau cycle, détection d'un changement à la main, puis commande si besoin."""
    if not st.get("cycle"):
        ignition = thermostat._ha_changed_at(stove) or now
        # Relax activé avant l'allumage : reste d'un cycle précédent ; après : choix fait à la main
        manual = bool(relax_on and changed and changed > ignition)
        st.update(cycle=True, started=ignition.isoformat(), manual=manual, expected=relax_on,
                  sent_at=None, attempts=0, failed=False, off_since=None)
    elif not st.get("manual") and relax_on != st.get("expected"):
        sent_at = datetime.fromisoformat(st["sent_at"]) if st.get("sent_at") else None
        if sent_at is None or (changed and changed > sent_at):
            logger.info("Relax : %s à la main, respecté jusqu'au prochain allumage", "activé" if relax_on else "coupé")
            st["manual"] = True
    if st["manual"]:
        return

    indoor = ha_client.get_indoor_climate(ha_cfg) or {}
    temp = indoor.get("temperature")
    felt = None if temp is None else thermostat.felt_temperature(temp, indoor.get("humidity"), cfg)
    on_minutes = (now - datetime.fromisoformat(st["started"])).total_seconds() / 60
    wanted = _wanted(felt, cfg.get("temp_off", 22.9), cfg.get("relax_margin", DEFAULT_MARGIN), on_minutes,
                     bool(st["expected"]))
    if wanted != st["expected"]:
        st.update(expected=wanted, attempts=0, failed=False)
    if relax_on == wanted:
        return
    if st["attempts"] < MAX_ATTEMPTS:
        logger.info("Relax : %s (ressenti %s°C, poêle allumé depuis %d min)", "activation" if wanted else "arrêt",
                    felt, on_minutes)
        _send(ha_cfg, st, wanted, now)
    elif not st.get("failed"):
        st["failed"] = True
        logger.error("Relax : commande sans effet après %d essais", MAX_ATTEMPTS)
        ntfy_send("⚠️ Mode Relax sans réponse", f"Le poêle n'a pas {'activé' if wanted else 'coupé'} le mode Relax "
                  f"après {MAX_ATTEMPTS} essais. Le chauffage continue normalement.", ntfy_cfg)


def _while_off(ha_cfg: dict, st: dict, stove: dict, relax_on: bool, now: datetime) -> None:
    """Poêle éteint : Relax coupé après refroidissement, pour que le prochain allumage chauffe vite.
    Pas avant : le ventilateur pourrait repartir pendant le refroidissement."""
    if st.get("cycle"):
        off_since = thermostat._ha_changed_at(stove) or now
        st.update(cycle=False, manual=False, expected=False, sent_at=None, attempts=0,
                  off_since=off_since.isoformat())
    if not st.get("off_since"):
        return
    if not relax_on or st["attempts"] >= MAX_ATTEMPTS:
        st["off_since"] = None
    elif now - datetime.fromisoformat(st["off_since"]) >= timedelta(minutes=RESET_AFTER_OFF_MINUTES):
        logger.info("Relax : arrêt, poêle éteint")
        _send(ha_cfg, st, False, now)


def check(ha_cfg: dict, thermostat_cfg: dict, ntfy_cfg: dict, now: datetime | None = None) -> None:
    """Job périodique."""
    now = now or datetime.now()
    with jsonstore.lock_for(STATE_FILE):
        before = jsonstore.load(STATE_FILE, {})
        if not isinstance(before, dict):
            before = {}
        st = dict(before)
        entity_id = ha_cfg.get("relax_entity_id")
        if not (thermostat_cfg.get("enabled") and thermostat_cfg.get("relax_enabled") and entity_id):
            if before:
                st = _release(ha_cfg, st)
        else:
            stove = ha_client.get_state(ha_cfg)
            states = ha_client.get_entities(ha_cfg, [entity_id])
            if states is None or (stove or {}).get("state") in _UNKNOWN:
                return  # HA ou poêle injoignable : on ne conclut rien
            relax = states.get(entity_id) or {}
            missing = relax.get("state") in _UNKNOWN
            _check_missing(st, missing, ntfy_cfg, now)
            if not missing:
                relax_on = relax["state"] == "on"
                if stove["state"] != "off":
                    _while_on(ha_cfg, thermostat_cfg, ntfy_cfg, st, stove, relax_on,
                              thermostat._ha_changed_at(relax), now)
                else:
                    _while_off(ha_cfg, st, stove, relax_on, now)
        if st != before:
            jsonstore.save(STATE_FILE, st)
