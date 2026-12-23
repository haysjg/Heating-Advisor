"""
Thermostat automatique — pilotage du poêle basé sur la température intérieure.
"""
import logging
import math
import os
from datetime import datetime, timedelta

from modules import jsonstore

logger = logging.getLogger(__name__)

STATE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "data", "thermostat_state.json"
)

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

ALERT_FAILURES_THRESHOLD = 3    # nombre de checks consécutifs en échec avant alerte
ALERT_RESEND_HOURS = 4          # délai min entre deux alertes (heures)
COMMAND_ALERT_THRESHOLD = 3     # commandes HA consécutives en échec avant alerte ntfy


# Clés modifiées uniquement par l'utilisateur (page /absence, bascule sur le poêle). Le thermostat travaille sur une copie
# de l'état lue en début de check : ses sauvegardes ne doivent jamais écraser ces clés.
USER_KEYS = ("vacation_start", "vacation_end", "absent", "absence_schedules", "forced_poele_until")

FORCED_POELE_HOURS = (2, 4, 6, 8)   # durées proposées par « Basculer sur le poêle », en plus de la fin de plage


def _load_state() -> dict:
    state = jsonstore.load(STATE_FILE, None)
    if isinstance(state, dict):
        # Migration automatique : anciens fichiers sans system_history
        if "system_history" not in state:
            logger.info("Migration : création de system_history depuis les champs legacy")
            system_history = {
                "poele": {"last_turned_on": None, "last_turned_off": None},
                "clim": {"last_turned_on": None, "last_turned_off": None}
            }

            # Migrer les timestamps legacy selon active_system
            active = state.get("active_system")
            last_on = state.get("last_turned_on")
            last_off = state.get("last_turned_off")

            if active in ("poele", "clim") and last_on:
                system_history[active]["last_turned_on"] = last_on

            # Si éteint, on met last_off dans le système qui était actif, ou les deux si inconnu
            if last_off:
                if active in ("poele", "clim"):
                    system_history[active]["last_turned_off"] = last_off
                else:
                    # Active system inconnu : mettre dans les deux pour ne pas perdre l'info
                    system_history["poele"]["last_turned_off"] = last_off
                    system_history["clim"]["last_turned_off"] = last_off

            state["system_history"] = system_history

        return state
    return {
        "state": "off",
        "active_system": None,
        "last_turned_on": None,
        "last_turned_off": None,
        "sensor_failures": 0,
        "last_alert_sent": None,
        "suspended_until": None,
        "system_history": {
            "poele": {"last_turned_on": None, "last_turned_off": None},
            "clim": {"last_turned_on": None, "last_turned_off": None}
        }
    }


def _save_state(state: dict) -> None:
    """Sauvegarde l'état du thermostat en conservant les clés utilisateur présentes sur disque."""
    with jsonstore.lock_for(STATE_FILE):
        on_disk = jsonstore.load(STATE_FILE, {})
        if not isinstance(on_disk, dict):
            on_disk = {}
        jsonstore.save(STATE_FILE, {**state, **{k: on_disk[k] for k in USER_KEYS if k in on_disk}})


def _update_user_state(**changes) -> None:
    """Modifie des clés utilisateur (USER_KEYS) sous verrou."""
    with jsonstore.lock_for(STATE_FILE):
        jsonstore.save(STATE_FILE, {**_load_state(), **changes})


def _update_system_timestamp(state: dict, system: str, event_type: str, at: datetime | None = None) -> None:
    """Met à jour le timestamp d'un système (poêle/clim) pour un événement (on/off).

    Args:
        state: État du thermostat
        system: "poele" ou "clim"
        event_type: "on" ou "off"
        at: instant de l'événement (heure locale), maintenant par défaut
    """
    if "system_history" not in state:
        state["system_history"] = {
            "poele": {"last_turned_on": None, "last_turned_off": None},
            "clim": {"last_turned_on": None, "last_turned_off": None}
        }

    if system not in ("poele", "clim"):
        return

    timestamp = (at or datetime.now()).isoformat()
    field = f"last_turned_{event_type}"

    # Mettre à jour system_history
    state["system_history"][system][field] = timestamp

    # Une transition a eu lieu : les échecs de commande précédents sont résolus
    state["command_failures"] = 0

    # Maintenir les champs legacy pour rétrocompatibilité
    state[field] = timestamp


def _ha_changed_at(entity_state: dict | None) -> datetime | None:
    """Heure locale du dernier changement d'état d'une entité HA (last_changed), jamais dans le futur."""
    raw = (entity_state or {}).get("last_changed")
    if not raw:
        return None
    try:
        changed = datetime.fromisoformat(raw).astimezone().replace(tzinfo=None)
    except (TypeError, ValueError):
        return None
    return min(changed, datetime.now())


def _get_system_timestamp(state: dict, system: str, event_type: str) -> str | None:
    """Récupère le timestamp d'un système pour un événement.

    Args:
        state: État du thermostat
        system: "poele" ou "clim"
        event_type: "on" ou "off"

    Returns:
        Le timestamp ISO ou None
    """
    if "system_history" not in state:
        return None

    if system not in ("poele", "clim"):
        return None

    field = f"last_turned_{event_type}"
    return state["system_history"][system].get(field)


def get_state() -> dict:
    """Retourne l'état courant du thermostat."""
    state = _load_state()
    if state.get("suspended_until"):
        try:
            if datetime.now() >= datetime.fromisoformat(state["suspended_until"]):
                state = {**state, "suspended_until": None}
                _save_state(state)
        except Exception:
            pass
    return state


def get_vacation() -> dict:
    """Retourne les dates de vacances stockées (start/end en YYYY-MM-DD, ou None)."""
    state = _load_state()
    return {"start": state.get("vacation_start"), "end": state.get("vacation_end")}


def set_vacation(start: str, end: str) -> None:
    """Active le mode vacances du date start au date end (YYYY-MM-DD inclus)."""
    _update_user_state(vacation_start=start, vacation_end=end)


def clear_vacation() -> None:
    """Annule le mode vacances."""
    _update_user_state(vacation_start=None, vacation_end=None)


def set_absent() -> None:
    """Active le mode absence immédiate (sans date de fin)."""
    _update_user_state(absent=True)


def clear_absent() -> None:
    """Désactive le mode absence immédiate."""
    _update_user_state(absent=False)


def is_absent() -> bool:
    """Retourne True si le mode absence immédiate est actif."""
    return bool(_load_state().get("absent"))


def is_on_vacation() -> bool:
    """Retourne True si maintenant est dans la période de vacances (datetime-aware) ou si absent immédiatement."""
    if is_absent():
        return True
    state = _load_state()
    start = state.get("vacation_start")
    end = state.get("vacation_end")
    if not start or not end:
        return False
    try:
        now = datetime.now()
        # Rétrocompatibilité : valeurs stockées sans heure (YYYY-MM-DD)
        dt_start = datetime.fromisoformat(start) if "T" in start else datetime.fromisoformat(start).replace(hour=0, minute=0)
        dt_end   = datetime.fromisoformat(end)   if "T" in end   else datetime.fromisoformat(end).replace(hour=23, minute=59)
        return dt_start <= now <= dt_end
    except Exception:
        return False


# ── Horaires d'absence récurrents ─────────────────────────────────


def get_absence_schedules() -> list:
    """Retourne la liste des horaires d'absence récurrents."""
    state = _load_state()
    return state.get("absence_schedules", [])


def add_absence_schedule(days: list, start: str, end: str) -> None:
    """Ajoute un horaire d'absence récurrent (jours ex. ['mon','fri'], heures HH:MM)."""
    with jsonstore.lock_for(STATE_FILE):
        schedules = _load_state().get("absence_schedules", [])
        ordered_days = sorted(days, key=lambda d: DAY_KEYS.index(d) if d in DAY_KEYS else 99)
        schedules.append({"days": ordered_days, "start": start, "end": end})
        _update_user_state(absence_schedules=schedules)


def remove_absence_schedule(idx: int) -> None:
    """Supprime un horaire d'absence par son index. Silencieux si hors-bornes."""
    with jsonstore.lock_for(STATE_FILE):
        schedules = _load_state().get("absence_schedules", [])
        if 0 <= idx < len(schedules):
            schedules.pop(idx)
        _update_user_state(absence_schedules=schedules)


def is_in_absence_schedule() -> bool:
    """Retourne True si l'heure actuelle tombe dans un horaire d'absence récurrent."""
    schedules = get_absence_schedules()
    if not schedules:
        return False
    now = datetime.now()
    day_key = DAY_KEYS[now.weekday()]
    for sched in schedules:
        if day_key not in sched.get("days", []):
            continue
        try:
            sh, sm = map(int, sched["start"].split(":"))
            eh, em = map(int, sched["end"].split(":"))
            start_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
            end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
            if start_dt <= now <= end_dt:
                return True
        except Exception:
            continue
    return False


def is_in_schedule(cfg: dict) -> bool:
    """Retourne True si l'heure actuelle est dans la plage du jour courant."""
    now = datetime.now()
    day_key = DAY_KEYS[now.weekday()]
    schedule = cfg.get("schedule", {}).get(day_key)
    if not schedule:
        return False
    try:
        start_h, start_m = map(int, schedule["start"].split(":"))
        end_h, end_m = map(int, schedule["end"].split(":"))
        start = now.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
        end = now.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
        return start <= now <= end
    except Exception:
        return False


def _send_sensor_alert(email_cfg: dict, subject: str, message: str,
                       kicker: str = "🌡️ Thermostat automatique — Heating Advisor") -> None:
    """Envoie un email d'alerte (thermostat par défaut ; kicker = ligne d'en-tête)."""
    if not email_cfg.get("enabled"):
        return
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from modules.crypto import decrypt_password

    html = f"""<!DOCTYPE html>
<html lang="fr">
<head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#0f1117;font-family:-apple-system,sans-serif;color:#e2e8f0">
  <div style="max-width:480px;margin:32px auto;background:#1a1d27;border-radius:16px;overflow:hidden;border:1px solid #2a2d3e">
    <div style="background:#0f1117;padding:20px 24px;border-bottom:1px solid #2a2d3e">
      <p style="margin:0;font-size:0.85em;color:#8892a4">{kicker}</p>
      <h1 style="margin:4px 0 0;font-size:1.1em">{subject}</h1>
    </div>
    <div style="padding:20px 24px">
      <p style="margin:0;color:#8892a4;line-height:1.6">{message}</p>
      <p style="margin:16px 0 0;font-size:0.8em;color:#8892a4">{datetime.now().strftime('%d/%m/%Y à %Hh%M')}</p>
    </div>
  </div>
</body>
</html>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = email_cfg["sender"]
    msg["To"] = ", ".join(email_cfg["recipients"])
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP(email_cfg["smtp_host"], email_cfg["smtp_port"]) as server:
            server.ehlo()
            server.starttls()
            login = email_cfg.get("smtp_login") or email_cfg["sender"]
            server.login(login, decrypt_password(email_cfg["app_password"]))
            server.sendmail(email_cfg["sender"], email_cfg["recipients"], msg.as_string())
        logger.info("Alerte thermostat envoyée : %s", subject)
    except Exception as e:
        logger.error("Échec envoi alerte thermostat : %s", e)


def _handle_sensor_failure(state: dict, email_cfg: dict, ntfy_cfg: dict | None = None,
                           max_on_hours: float = 0) -> dict:
    """Incrémente le compteur d'échecs et envoie une alerte (email + ntfy) si nécessaire."""
    from modules.ntfy_push import send as ntfy_send
    failures = state.get("sensor_failures", 0) + 1
    last_alert = state.get("last_alert_sent")
    state = {**state, "sensor_failures": failures}
    # Début de la panne : sert au plafond de marche sans mesure valide
    if not state.get("sensor_failure_since"):
        state["sensor_failure_since"] = datetime.now().isoformat()

    should_alert = failures >= ALERT_FAILURES_THRESHOLD
    if should_alert and last_alert:
        elapsed = (datetime.now() - datetime.fromisoformat(last_alert)).total_seconds() / 3600
        should_alert = elapsed >= ALERT_RESEND_HOURS

    if should_alert:
        logger.warning("Thermostat : alerte sonde injoignable (%d échecs)", failures)
        ceiling = f" ou au plus tard après {max_on_hours:g} h de marche sans mesure" if max_on_hours else ""
        consequence = (
            f"Le chauffage sera éteint en fin de plage horaire{ceiling} mais ne pourra pas être piloté "
            "par la température tant que la sonde est hors ligne."
        )
        _send_sensor_alert(
            email_cfg,
            "⚠️ Sonde température injoignable",
            f"La sonde de température intérieure n'est pas accessible depuis {failures} vérifications "
            f"(~{failures * 10} min).<br><br>{consequence}",
        )
        ntfy_send(
            "⚠️ Sonde température injoignable",
            f"Sonde intérieure muette depuis {failures} vérifications (~{failures * 10} min). {consequence}",
            ntfy_cfg,
        )
        state["last_alert_sent"] = datetime.now().isoformat()

    _save_state(state)
    return state


def _handle_sensor_recovery(state: dict, email_cfg: dict, ntfy_cfg: dict | None = None) -> dict:
    """Réinitialise le compteur et envoie un message de retour à la normale (email + ntfy) si nécessaire."""
    from modules.ntfy_push import send as ntfy_send
    was_failing = state.get("sensor_failures", 0) >= ALERT_FAILURES_THRESHOLD
    state = {**state, "sensor_failures": 0, "sensor_failure_since": None}
    _save_state(state)
    if was_failing:
        logger.info("Thermostat : sonde température de nouveau joignable")
        message = ("La sonde de température intérieure est à nouveau accessible. "
                   "Le thermostat reprend son fonctionnement normal.")
        _send_sensor_alert(email_cfg, "✅ Sonde température de nouveau joignable", message)
        ntfy_send("✅ Sonde température de nouveau joignable", message, ntfy_cfg)
    return state


TEMP_ON_RANGE = (10.0, 25.0)
TEMP_OFF_RANGE = (10.0, 30.0)


def validate_thresholds(temp_on, temp_off) -> tuple[float, float]:
    """Valide les seuils d'allumage/extinction. Retourne (temp_on, temp_off) arrondis au dixième, lève ValueError sinon."""
    try:
        temp_on = round(float(temp_on), 1)
        temp_off = round(float(temp_off), 1)
    except (TypeError, ValueError):
        raise ValueError("Seuils invalides (nombres attendus)")
    if not TEMP_ON_RANGE[0] <= temp_on <= TEMP_ON_RANGE[1]:
        raise ValueError(f"Seuil d'allumage hors plage ({TEMP_ON_RANGE[0]:g}–{TEMP_ON_RANGE[1]:g} °C)")
    if not TEMP_OFF_RANGE[0] <= temp_off <= TEMP_OFF_RANGE[1]:
        raise ValueError(f"Seuil d'extinction hors plage ({TEMP_OFF_RANGE[0]:g}–{TEMP_OFF_RANGE[1]:g} °C)")
    if temp_on >= temp_off:
        raise ValueError("Le seuil d'allumage doit être inférieur au seuil d'extinction")
    return temp_on, temp_off


def mark_clim_setpoint_managed() -> None:
    """Signale que la clim vient d'être allumée par l'appli avec temp_off comme consigne."""
    _save_state({**_load_state(), "clim_setpoint_managed": True})


def sync_clim_setpoint(ha_client, ha_cfg: dict, temp_off: float) -> bool | None:
    """Renvoie temp_off comme consigne à la clim si elle chauffe déjà ET a été allumée par l'appli
    (sa consigne n'est sinon envoyée qu'à l'allumage). Une clim allumée hors de l'appli garde sa propre consigne.
    Retourne True si envoyée, False si l'envoi a échoué, None si non applicable."""
    if not ha_client.is_clim_configured(ha_cfg):
        return None
    if not _load_state().get("clim_setpoint_managed"):
        return None
    clim_state = ha_client.get_clim_state(ha_cfg)
    if not clim_state or clim_state.get("state") != "heat":
        return None
    return ha_client.set_clim_temperature(ha_cfg, temp_off)


def minutes_until_schedule_end(cfg: dict) -> float | None:
    """Minutes restantes avant la fin de la plage du jour, None hors plage."""
    if not is_in_schedule(cfg):
        return None
    now = datetime.now()
    end_h, end_m = map(int, cfg["schedule"][DAY_KEYS[now.weekday()]]["end"].split(":"))
    end = now.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    return (end - now).total_seconds() / 60


# ── Bascule manuelle clim → poêle ─────────────────────────────────


def forced_poele_until(state: dict | None = None) -> datetime | None:
    """Fin du forçage « poêle » en cours, None sans forçage ou s'il est échu."""
    raw = (_load_state() if state is None else state).get("forced_poele_until")
    try:
        until = datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return until if until and datetime.now() < until else None


def set_forced_poele(until: datetime) -> None:
    """Le poêle remplace la clim dans la recommandation jusqu'à `until`."""
    _update_user_state(forced_poele_until=until.isoformat())


def clear_forced_poele() -> None:
    """Fin du forçage : le thermostat suit de nouveau la recommandation."""
    if _load_state().get("forced_poele_until"):
        _update_user_state(forced_poele_until=None)


def poele_switch_options(thermostat_cfg: dict) -> list:
    """Durées de la bascule sur le poêle : 2/4/6/8 h si elles tiennent dans la plage du jour, puis la fin de plage."""
    now = datetime.now()
    minutes_left = minutes_until_schedule_end(thermostat_cfg)
    end = now + timedelta(minutes=minutes_left) if minutes_left is not None else None
    options = []
    for hours in FORCED_POELE_HOURS:
        until = now + timedelta(hours=hours)
        fits = end is not None and until <= end
        options.append({"duration": str(hours), "label": f"{hours} h", "until": until if fits else None})
    label = f"Fin ({end:%Hh%M})" if end else "Fin de plage"
    options.append({"duration": "end", "label": label, "until": end})
    return options


def poele_switch_blocker(thermostat_cfg: dict, recommendation: str | None, indoor: dict | None,
                         poele_state: dict | None, clim_state: dict | None, presence: str | None) -> str | None:
    """Raison pour laquelle la bascule manuelle clim → poêle est indisponible, None si elle est possible.

    Mêmes règles que la transition automatique clim → poêle de check_and_apply.
    """
    if not thermostat_cfg.get("enabled"):
        return "Thermostat désactivé"
    if is_on_vacation():
        return "Mode vacances actif"
    if is_in_absence_schedule():
        return "Horaire d'absence en cours"

    def _status(entity):
        value = (entity or {}).get("state")
        return None if value in (None, "unavailable", "unknown") else value

    poele, clim = _status(poele_state), _status(clim_state)
    if poele is None:
        return "Poêle indisponible"
    if poele != "off":
        return "Poêle déjà allumé"
    if clim is None:
        return "Clim indisponible"
    if clim == "off":
        return "Clim éteinte"

    minutes_left = minutes_until_schedule_end(thermostat_cfg)
    if minutes_left is None:
        return "Hors plage de chauffe"
    late_window = thermostat_cfg.get("poele_no_start_before_end_minutes", 60)
    if minutes_left <= late_window:
        return f"Fin de plage dans moins de {late_window} min"

    if presence == "away":
        return "Tout le monde est absent"
    if presence == "nearby" and datetime.now().hour >= thermostat_cfg.get("nearby_no_ignition_after", 20):
        return "Retour à la maison attendu"
    if recommendation not in ("poele", "clim", "unknown"):
        return "Aucun chauffage recommandé"

    if not indoor or indoor.get("temperature") is None:
        return "Température intérieure indisponible"
    if felt_temperature(indoor["temperature"], indoor.get("humidity"), thermostat_cfg) >= thermostat_cfg.get("temp_off", 22.9):
        return "Température cible déjà atteinte"

    # Clim allumée hors appli et pas encore vue par le thermostat : heure d'allumage lue dans HA
    state = _load_state()
    last_on = None
    if state.get("state") == "on" and state.get("active_system") == "clim":
        raw = _get_system_timestamp(state, "clim", "on")
        last_on = datetime.fromisoformat(raw) if raw else None
    else:
        last_on = _ha_changed_at(clim_state) or datetime.now()
    if last_on:
        remaining = thermostat_cfg.get("min_on_minutes_clim", 15) - (datetime.now() - last_on).total_seconds() / 60
        if remaining > 0:
            return f"Clim allumée depuis peu, possible dans {math.ceil(remaining)} min"
    return None


def felt_temperature(temp: float, humidity: float, cfg: dict) -> float:
    """Calcule la température ressentie en tenant compte de l'humidité."""
    if not cfg.get("use_felt_temperature") or humidity is None:
        return temp
    ref = cfg.get("humidity_reference", 50.0)
    factor = cfg.get("humidity_correction_factor", 0.05)
    return round(temp + (humidity - ref) * factor, 1)


def next_schedule_start(cfg: dict) -> str | None:
    """Retourne l'ISO datetime du prochain début de plage horaire (dans les 7 prochains jours)."""
    now = datetime.now()
    for delta in range(8):
        check = now + timedelta(days=delta)
        day_key = DAY_KEYS[check.weekday()]
        schedule = cfg.get("schedule", {}).get(day_key)
        if not schedule:
            continue
        try:
            start_h, start_m = map(int, schedule["start"].split(":"))
            start = check.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
            if start > now:
                return start.isoformat()
        except Exception:
            continue
    return None


def _record_command_failure(state: dict, action: str, ntfy_cfg: dict | None) -> dict:
    """Comptabilise une commande HA en échec, sans changer l'état du chauffage (nouvel essai au prochain check).

    Alerte ntfy au COMMAND_ALERT_THRESHOLD-ième échec consécutif. Le compteur est remis à zéro
    par _update_system_timestamp à la prochaine transition réussie.
    """
    from modules.ntfy_push import send as ntfy_send
    failures = state.get("command_failures", 0) + 1
    logger.error("Thermostat : échec de la commande HA — %s (%d échec(s) consécutif(s))", action, failures)
    state = {**state, "command_failures": failures}
    _save_state(state)
    if failures == COMMAND_ALERT_THRESHOLD:
        ntfy_send(
            "⚠️ Commande chauffage en échec",
            f"{action.capitalize()} : échec {failures} fois de suite via Home Assistant. Vérifiez le poêle et la clim.",
            ntfy_cfg,
        )
    return state


def _turn_off_active_system(ha_client, ha_cfg: dict, active_system: str | None) -> bool:
    """Éteint le système actuellement actif (poêle ou clim)."""
    if active_system == "clim":
        return ha_client.turn_off_clim(ha_cfg)
    else:
        return ha_client.turn_off(ha_cfg)


def _turn_off_all(ha_client, ha_cfg: dict, state: dict, ntfy_cfg: dict | None, **changes) -> dict | None:
    """Extinction « forte » : éteint le système actif ET la clim maintenue en chevauchement clim → poêle.

    Retourne le nouvel état sauvegardé (state="off", clim_overlap_until remis à zéro, `changes` appliqués),
    ou None si une commande HA a échoué : l'échec est comptabilisé et l'état du système concerné reste
    inchangé pour qu'un nouvel essai ait lieu au prochain check.
    """
    is_on = state.get("state") == "on"
    active = state.get("active_system") or "poele"

    # Clim encore allumée pour le chevauchement (inutile si c'est elle le système actif)
    if state.get("clim_overlap_until"):
        if is_on and active == "clim":
            state = {**state, "clim_overlap_until": None}
        elif ha_client.turn_off_clim(ha_cfg):
            state = {**state, "clim_overlap_until": None}
            _update_system_timestamp(state, "clim", "off")
            _save_state(state)
        else:
            _record_command_failure(state, "extinction clim (chevauchement)", ntfy_cfg)
            return None

    if is_on:
        if not _turn_off_active_system(ha_client, ha_cfg, active):
            _record_command_failure(state, "extinction " + _system_label(active), ntfy_cfg)
            return None
        state = {**state, "state": "off", "active_system": None, **changes}
        _update_system_timestamp(state, active, "off")
    else:
        state = {**state, **changes}
    _save_state(state)
    return state


def _suspend_heating(ha_cfg: dict, ntfy_cfg: dict | None, icon: str, reason: str) -> None:
    """Vacances / horaire d'absence : éteint tout ce que le thermostat a allumé (système actif + clim en chevauchement)."""
    from modules.ntfy_push import send as ntfy_send
    state = _load_state()
    is_on = state.get("state") == "on"
    if not is_on and not state.get("clim_overlap_until"):
        return
    import modules.homeassistant as ha_client
    label = _system_label(state.get("active_system") or "poele") if is_on else "clim"
    logger.info("Thermostat : extinction %s — %s", label, reason)
    if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
        return
    ntfy_send(f"{icon} {label.capitalize()} éteint", f"{reason.capitalize()} — thermostat suspendu.", ntfy_cfg)


def _system_label(system: str | None) -> str:
    """Retourne le label français du système."""
    return {"poele": "poêle", "clim": "clim"}.get(system, system or "inconnu")


def _system_icon(system: str | None) -> str:
    """Retourne l'icône emoji du système."""
    return {"poele": "🔥", "clim": "❄️"}.get(system, "⏹")


def _maybe_send_no_ignition_notif(
    state: dict, reason_key: str, title: str, message: str, ntfy_cfg: dict, throttle_minutes: int = 60
) -> dict:
    """Envoie une notification 'non-allumage' throttlée.

    N'envoie que si la raison a changé ou si le délai throttle_minutes est écoulé.
    """
    from modules.ntfy_push import send as ntfy_send
    last = state.get("no_ignition_notif", {})
    last_reason = last.get("reason")
    last_time_str = last.get("sent_at")

    should_send = last_reason != reason_key
    if not should_send:
        if last_time_str:
            elapsed = (datetime.now() - datetime.fromisoformat(last_time_str)).total_seconds() / 60
            should_send = elapsed >= throttle_minutes
        else:
            should_send = True

    if should_send:
        ntfy_send(title, message, ntfy_cfg)
        state = {**state, "no_ignition_notif": {"reason": reason_key, "sent_at": datetime.now().isoformat()}}
        _save_state(state)

    return state


def _optimal_start(thermostat_cfg: dict, state: dict, effective_temp: float, outdoor_temp: float | None,
                   recommendation: str, cost_per_hour: dict | None) -> dict | None:
    """Démarrage optimisé : tient le journal du matin et retourne le plan si l'allumage doit être
    reporté (mode pilotage uniquement), None sinon. Ne bloque jamais le thermostat en cas d'erreur."""
    from modules import warmup
    try:
        mode = warmup.settings(thermostat_cfg)["mode"]
        if mode == "off":
            return None
        now = datetime.now()
        the_plan = warmup.plan(thermostat_cfg, now, effective_temp, outdoor_temp, recommendation,
                               warmup.get_events())
        system = recommendation if recommendation in ("poele", "clim") else None
        last_on = _get_system_timestamp(state, system, "on") if system else None
        warmup.observe(thermostat_cfg, now, effective_temp, outdoor_temp, system,
                       datetime.fromisoformat(last_on) if last_on else None,
                       (cost_per_hour or {}).get(system), the_plan)
        if mode == "pilot" and the_plan and not the_plan["allow"]:
            return the_plan
    except Exception as e:
        logger.error("Thermostat : démarrage optimisé indisponible : %s", e)
    return None


def check_and_apply(ha_cfg: dict, thermostat_cfg: dict, recommendation: str, email_cfg: dict = None,
                    ntfy_cfg: dict = None, outdoor_temp: float = None,
                    comfort_min_temp: float = None, clim_fallback_ok: bool = True,
                    cost_per_hour: dict | None = None) -> None:
    """
    Vérifie la température intérieure et pilote le poêle et/ou la clim.
    recommendation : 'poele', 'clim', 'none', None
    comfort_min_temp : seuil de confort clim (°C extérieur), pour l'hystérésis poêle → clim
    clim_fallback_ok : la clim peut remplacer le poêle en fin de plage (False un jour rouge
                       ou si la clim n'est pas opérationnelle)
    cost_per_hour : coût horaire courant par système ({"poele": €/h, "clim": €/h}), pour le journal
                    du démarrage optimisé
    """
    from modules.ntfy_push import send as ntfy_send
    if not thermostat_cfg.get("enabled"):
        return
    if is_on_vacation():
        _suspend_heating(ha_cfg, ntfy_cfg, "✈️", "mode vacances actif")
        return
    if is_in_absence_schedule():
        _suspend_heating(ha_cfg, ntfy_cfg, "🏠", "horaire d'absence")
        return
    if not ha_cfg.get("enabled") or not ha_cfg.get("url") or not ha_cfg.get("token"):
        logger.warning("Thermostat : Home Assistant non configuré, skip")
        return

    email_cfg = email_cfg or {}
    import modules.homeassistant as ha_client

    clim_available = ha_client.is_clim_configured(ha_cfg)

    indoor = ha_client.get_indoor_climate(ha_cfg)
    sensor_ok = indoor is not None and indoor.get("temperature") is not None

    state = _load_state()

    # Bascule manuelle : seule la recommandation change, toutes les autres règles s'appliquent
    forced_until = forced_poele_until(state)
    if forced_until and recommendation in ("clim", "unknown"):
        logger.info("Thermostat : poêle forcé jusqu'à %s (recommandation : %s)", forced_until.strftime("%Hh%M"), recommendation)
        recommendation = "poele"

    # ── Chevauchement clim → poêle : vérification expiration ────
    clim_overlap_str = state.get("clim_overlap_until")
    if clim_overlap_str:
        try:
            overlap_until = datetime.fromisoformat(clim_overlap_str)
        except ValueError:
            overlap_until = None
            state = {**state, "clim_overlap_until": None}
            _save_state(state)
        if overlap_until and datetime.now() >= overlap_until:
            logger.info("Thermostat : fin chevauchement clim → poêle, extinction clim")
            if ha_client.turn_off_clim(ha_cfg):
                _update_system_timestamp(state, "clim", "off")
                state = {**state, "clim_overlap_until": None}
                _save_state(state)
            else:
                # clim_overlap_until conservé : nouvelle tentative au prochain check
                state = _record_command_failure(state, "extinction clim (fin de chevauchement)", ntfy_cfg)
        elif overlap_until:
            remaining_min = int((overlap_until - datetime.now()).total_seconds() / 60)
            logger.debug("Thermostat : chevauchement clim → poêle actif, extinction clim dans %d min", remaining_min)

    if not sensor_ok:
        logger.warning("Thermostat : température intérieure indisponible")
        max_blind_hours = thermostat_cfg.get("max_on_hours_without_sensor", 3)
        state = _handle_sensor_failure(state, email_cfg, ntfy_cfg, max_blind_hours)

        # ── Extinctions de sécurité sans mesure valide ────────
        if state.get("state") == "on":
            active = state.get("active_system") or "poele"
            last_on_str = _get_system_timestamp(state, active, "on")
            last_on = datetime.fromisoformat(last_on_str) if last_on_str else None
            on_minutes = (datetime.now() - last_on).total_seconds() / 60 if last_on else 9999
            grace = thermostat_cfg.get("end_of_schedule_grace_minutes", 45)
            # Marche « à l'aveugle » : depuis le dernier allumage ou le début de la panne (le plus récent)
            blind_start = max(t for t in (last_on, datetime.fromisoformat(state["sensor_failure_since"])) if t)
            blind_minutes = (datetime.now() - blind_start).total_seconds() / 60

            reason = None
            if not is_in_schedule(thermostat_cfg) and on_minutes >= grace:
                logger.info("Thermostat : extinction sécurité fin de plage (sonde HS) — %s", _system_label(active))
                reason = "fin de plage horaire"
            elif max_blind_hours and blind_minutes >= max_blind_hours * 60:
                logger.warning(
                    "Thermostat : extinction sécurité %s — %.0f min de marche sans mesure valide (plafond %g h)",
                    _system_label(active), blind_minutes, max_blind_hours,
                )
                reason = f"{max_blind_hours:g} h de marche sans mesure de température"
            if reason:
                if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
                    return
                ntfy_send(
                    f"⚠️ {_system_label(active).capitalize()} éteint",
                    f"Extinction sécurité — sonde hors service, {reason}.",
                    ntfy_cfg,
                )
        return

    # Sonde OK — réinitialise le compteur d'échecs si nécessaire
    state = _handle_sensor_recovery(state, email_cfg, ntfy_cfg)

    temp = indoor["temperature"]
    humidity = indoor.get("humidity")
    effective_temp = felt_temperature(temp, humidity, thermostat_cfg)
    temp_on = thermostat_cfg.get("temp_on", 20.0)
    temp_off = thermostat_cfg.get("temp_off", 22.9)
    min_on_poele = thermostat_cfg.get("min_on_minutes", 90)
    min_on_clim = thermostat_cfg.get("min_on_minutes_clim", 15)
    grace = thermostat_cfg.get("end_of_schedule_grace_minutes", 45)

    if thermostat_cfg.get("use_felt_temperature") and humidity is not None:
        logger.debug("Thermostat : temp réelle=%.1f°C, humidité=%.0f%%, ressentie=%.1f°C", temp, humidity, effective_temp)

    in_schedule = is_in_schedule(thermostat_cfg)
    optimal_delay = _optimal_start(thermostat_cfg, state, effective_temp, outdoor_temp, recommendation,
                                   cost_per_hour)

    # ── Synchronisation avec l'état réel HA (poêle + clim) ───
    ha_state = ha_client.get_state(ha_cfg)
    poele_ha_unavailable = ha_state is None or ha_state.get("state") in ("unavailable", "unknown")
    poele_real_on = not poele_ha_unavailable and ha_state.get("state") not in ("off", None)

    clim_real_on = False
    clim_ha_unavailable = True
    if clim_available:
        clim_state = ha_client.get_clim_state(ha_cfg)
        clim_ha_unavailable = clim_state is None or clim_state.get("state") in ("unavailable", "unknown")
        clim_real_on = not clim_ha_unavailable and clim_state.get("state") not in ("off", None)

    if clim_available and not clim_ha_unavailable and not clim_real_on and state.get("clim_setpoint_managed"):
        state = {**state, "clim_setpoint_managed": False}
        _save_state(state)

    current = state.get("state", "off")
    active_system = state.get("active_system")

    logger.debug(
        "Thermostat : HA réel — poêle=%s, clim=%s | stocké: état=%s, système=%s",
        "ON" if poele_real_on else "off",
        "ON" if clim_real_on else "off",
        current,
        active_system or "aucun",
    )

    # Sync : un système allumé manuellement
    if current == "off":
        if poele_real_on:
            was_suspended = bool(state.get("suspended_until"))
            if was_suspended:
                logger.info("Thermostat : poêle rallumé manuellement pendant la suspension → suspension annulée")
            else:
                logger.info("Thermostat : poêle allumé manuellement, synchronisation état → on")
            state = {**state, "state": "on", "active_system": "poele", "suspended_until": None}
            # Allumé hors appli (ex. thermostat désactivé) : la durée de marche part de l'allumage réel
            _update_system_timestamp(state, "poele", "on", _ha_changed_at(ha_state))
            _save_state(state)
            current = "on"
            active_system = "poele"
        elif clim_real_on:
            was_suspended = bool(state.get("suspended_until"))
            if was_suspended:
                logger.info("Thermostat : clim allumée manuellement pendant la suspension → suspension annulée")
            else:
                logger.info("Thermostat : clim allumée manuellement, synchronisation état → on")
            state = {**state, "state": "on", "active_system": "clim", "suspended_until": None}
            if forced_until:
                logger.info("Thermostat : fin du forçage poêle (clim allumée manuellement)")
                clear_forced_poele()
                state = {**state, "forced_poele_until": None}
                forced_until, recommendation = None, "clim"
            _update_system_timestamp(state, "clim", "on", _ha_changed_at(clim_state))
            _save_state(state)
            current = "on"
            active_system = "clim"

    elif current == "on":
        # Vérifier si le système actif a été éteint manuellement
        system_still_on = (active_system == "poele" and poele_real_on) or (active_system == "clim" and clim_real_on)
        in_clim_overlap = bool(state.get("clim_overlap_until"))
        if not system_still_on:
            # Si HA rapporte l'entité comme indisponible, ne pas interpréter comme extinction manuelle
            if active_system == "poele" and poele_ha_unavailable:
                logger.debug("Thermostat : poêle indisponible dans HA (unavailable/injoignable) — état conservé")
            elif active_system == "clim" and clim_ha_unavailable:
                logger.debug("Thermostat : clim indisponible dans HA — état conservé")
            # Vérifier si l'autre système a été allumé manuellement (transition manuelle)
            elif active_system == "poele" and clim_real_on and in_clim_overlap:
                pass  # chevauchement clim → poêle : clim encore active normalement, pas une transition manuelle
            elif active_system == "poele" and clim_real_on:
                logger.info("Thermostat : transition manuelle poêle → clim détectée")
                state = {**state, "active_system": "clim"}
                if forced_until:
                    logger.info("Thermostat : fin du forçage poêle (transition manuelle vers la clim)")
                    clear_forced_poele()
                    state = {**state, "forced_poele_until": None}
                    forced_until, recommendation = None, "clim"
                _update_system_timestamp(state, "clim", "on")
                _save_state(state)
                active_system = "clim"
            elif active_system == "clim" and poele_real_on:
                logger.info("Thermostat : transition manuelle clim → poêle détectée")
                state = {**state, "active_system": "poele"}
                _update_system_timestamp(state, "poele", "on")
                _save_state(state)
                active_system = "poele"
            else:
                # Système éteint manuellement → suspension
                # Capturer le système actif AVANT de le mettre à None
                prev_system = active_system
                suspend_hours = thermostat_cfg.get("manual_off_suspend_hours", 4)
                suspended_until = (datetime.now() + timedelta(hours=suspend_hours)).isoformat()
                logger.info(
                    "Thermostat : %s éteint manuellement, suspension %dh jusqu'à %s",
                    _system_label(prev_system), suspend_hours, suspended_until[:16].replace("T", " "),
                )
                if forced_until and prev_system == "poele":
                    logger.info("Thermostat : fin du forçage poêle (poêle éteint manuellement)")
                    clear_forced_poele()
                    state = {**state, "forced_poele_until": None}
                state = {
                    **state,
                    "state": "off",
                    "active_system": None,
                    "suspended_until": suspended_until,
                }
                _update_system_timestamp(state, prev_system, "off")
                _save_state(state)
                current = "off"
                active_system = None

    # Recommandation indéterminée (température extérieure indisponible) :
    # on garde le système en cours, sinon la clim (le poêle n'est jamais un choix par défaut)
    if recommendation == "unknown":
        if current == "on" and active_system:
            recommendation = active_system
        else:
            recommendation = "clim" if clim_available else "poele"
        logger.warning("Thermostat : recommandation indéterminée (temp. extérieure indisponible) → %s", recommendation)

    # Hystérésis du seuil de confort clim : le poêle, choisi sous le seuil, reste en place
    # tant que la température extérieure n'est pas remontée de la marge au-dessus du seuil
    comfort_hysteresis = thermostat_cfg.get("clim_comfort_hysteresis", 1.0)
    if (recommendation == "clim" and current == "on" and active_system == "poele"
            and comfort_min_temp is not None and outdoor_temp is not None
            and outdoor_temp < comfort_min_temp + comfort_hysteresis):
        logger.info(
            "Thermostat : poêle maintenu — %.1f°C dehors < seuil confort clim %.1f°C + hystérésis %.1f°C",
            outdoor_temp, comfort_min_temp, comfort_hysteresis,
        )
        recommendation = "poele"

    # Fin de plage proche : pas de nouvel allumage du poêle (cycle trop court),
    # la clim prend le relais si elle le peut, sinon rien. Sous le seuil de confort clim,
    # le poêle démarre quand même, sauf si la clim chauffe déjà (elle continue)
    poele_late_window = thermostat_cfg.get("poele_no_start_before_end_minutes", 60)
    minutes_left = minutes_until_schedule_end(thermostat_cfg)
    clim_too_cold = comfort_min_temp is not None and outdoor_temp is not None and outdoor_temp < comfort_min_temp
    poele_blocked_late = (
        recommendation == "poele" and not (current == "on" and active_system == "poele")
        and minutes_left is not None and minutes_left <= poele_late_window
        and (not clim_too_cold or (current == "on" and active_system == "clim"))
    )
    if poele_blocked_late:
        recommendation = "clim" if clim_available and clim_fallback_ok else "none"
        logger.info(
            "Thermostat : pas d'allumage du poêle à %d min de la fin de plage (≤ %d min) → %s",
            int(minutes_left), poele_late_window, recommendation,
        )

    # Récupérer le timestamp du système actif
    last_on_str = _get_system_timestamp(state, active_system, "on") if active_system else None
    last_on = datetime.fromisoformat(last_on_str) if last_on_str else None
    if last_on is None and active_system:
        # Timestamp manquant (état migré ou corrompu) : on considère que le système
        # est allumé depuis longtemps pour que toutes les conditions min_on soient satisfaites
        # et que l'extinction puisse avoir lieu normalement.
        logger.warning("Thermostat : timestamp last_turned_on manquant pour %s — on_minutes forcé à 9999", active_system)
        on_minutes = 9999.0
    else:
        on_minutes = (datetime.now() - last_on).total_seconds() / 60 if last_on else 0
    min_on = min_on_clim if active_system == "clim" else min_on_poele

    logger.info(
        "Thermostat check — temp=%.1f°C (ressenti=%.1f°C), cible=[%.1f–%.1f°C], "
        "état=%s/%s, reco=%s, plage=%s, allumé=%d min",
        temp, effective_temp, temp_on, temp_off,
        current, active_system or "aucun",
        recommendation, "oui" if in_schedule else "non",
        int(on_minutes),
    )

    # ── Mode absent / proximité ───────────────────────────────
    if thermostat_cfg.get("presence_enabled"):
        person_entities = thermostat_cfg.get("person_entities", [])
        nearby_zone = thermostat_cfg.get("nearby_zone_name", "")
        no_ignition_after = thermostat_cfg.get("nearby_no_ignition_after", 20)
        nearby_grace = thermostat_cfg.get("nearby_grace_minutes", 20)

        if nearby_zone:
            presence = ha_client.get_presence_extended(ha_cfg, person_entities, nearby_zone)
        else:
            raw = ha_client.get_presence(ha_cfg, person_entities)
            presence = "home" if raw else "away" if raw is False else None

        away_grace = thermostat_cfg.get("away_grace_minutes", 5)

        _away_since_short = state.get("away_since", "")[:16] if state.get("away_since") else "aucun"
        _nearby_since_short = state.get("nearby_restricted_since", "")[:16] if state.get("nearby_restricted_since") else "aucun"
        logger.info(
            "Thermostat : présence=%s | away_since=%s, nearby_restricted_since=%s",
            presence or "inconnue",
            _away_since_short,
            _nearby_since_short,
        )

        if presence is None:
            logger.warning(
                "Thermostat : présence indéterminée (HA injoignable, entités non configurées ou traqueur inconnu) — "
                "thermostat continue sans vérification de présence"
            )
            # Les délais de grâce repartiront de zéro : pas d'extinction immédiate au retour d'un état « absent »
            if state.get("nearby_restricted_since") or state.get("away_since"):
                state = {**state, "nearby_restricted_since": None, "away_since": None}
                _save_state(state)

        if presence == "home":
            if state.get("nearby_restricted_since") or state.get("away_since"):
                state = {**state, "nearby_restricted_since": None, "away_since": None}
                _save_state(state)

        elif presence == "nearby":
            if state.get("away_since"):
                was_shut_down_for_absence = state.get("state") == "off"
                state = {**state, "away_since": None}
                _save_state(state)
                if was_shut_down_for_absence:
                    logger.info("Thermostat : retour en zone proximité après absence — chauffage éligible au redémarrage")
            else:
                was_shut_down_for_absence = False
            if datetime.now().hour >= no_ignition_after:
                if not state.get("nearby_restricted_since"):
                    state = {**state, "nearby_restricted_since": datetime.now().isoformat()}
                    _save_state(state)
                    logger.info("Thermostat : zone proximité après %dh — grâce %d min", no_ignition_after, nearby_grace)

                restricted_min = (datetime.now() - datetime.fromisoformat(state["nearby_restricted_since"])).total_seconds() / 60

                if restricted_min >= nearby_grace:
                    logger.info("Thermostat : zone proximité après %dh, grâce écoulée (%.0f min >= %d min) — pause allumage", no_ignition_after, restricted_min, nearby_grace)
                    if current == "on":
                        # Capturer le système actif AVANT de le mettre à None
                        prev_system = active_system
                        logger.info("Thermostat : extinction %s — zone proximité après %dh (grâce écoulée)", _system_label(prev_system), no_ignition_after)
                        if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
                            return
                    elif effective_temp < temp_on:
                        state = _maybe_send_no_ignition_notif(
                            state, "nearby_restricted",
                            "🏃 Chauffage non démarré",
                            f"Température basse ({effective_temp:.1f}°C) — retour imminent (zone proximité).",
                            ntfy_cfg,
                        )
                    return
                else:
                    logger.info("Thermostat : zone proximité après %dh, grâce encore %d min (écoulé %.0f min / %d min)", no_ignition_after, int(nearby_grace - restricted_min), restricted_min, nearby_grace)
                    if current == "off":
                        return  # pas de nouvel allumage pendant la grâce
            else:
                if state.get("nearby_restricted_since"):
                    state = {**state, "nearby_restricted_since": None}
                    _save_state(state)

        elif presence == "away":
            if state.get("nearby_restricted_since"):
                state = {**state, "nearby_restricted_since": None}
                _save_state(state)
            if not state.get("away_since"):
                state = {**state, "away_since": datetime.now().isoformat()}
                _save_state(state)
                logger.info("Thermostat : tout le monde absent — grâce %d min", away_grace)

            away_min = (datetime.now() - datetime.fromisoformat(state["away_since"])).total_seconds() / 60
            if away_min >= away_grace:
                logger.info("Thermostat : absence confirmée (%.0f min >= %d min) — thermostat en pause", away_min, away_grace)
                if current == "on":
                    # Capturer le système actif AVANT de le mettre à None
                    prev_system = active_system
                    logger.info("Thermostat : extinction %s — absence confirmée", _system_label(prev_system))
                    if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg, off_reason="absence") is None:
                        return
                    ntfy_send(f"🚗 {_system_label(prev_system).capitalize()} éteint", "Tout le monde absent — thermostat en pause.", ntfy_cfg)
                elif effective_temp < temp_on:
                    state = _maybe_send_no_ignition_notif(
                        state, "away",
                        "🚗 Chauffage non démarré",
                        f"Température basse ({effective_temp:.1f}°C) — tout le monde absent.",
                        ntfy_cfg,
                    )
                return
            else:
                logger.info("Thermostat : absence détectée, grâce encore %d min (écoulé %.0f min / %d min)", int(away_grace - away_min), away_min, away_grace)
                if current == "off":
                    return

    # ── Vérification suspension ───────────────────────────────
    suspended_until_str = state.get("suspended_until")
    if suspended_until_str:
        suspended_until = datetime.fromisoformat(suspended_until_str)
        if datetime.now() < suspended_until:
            remaining = int((suspended_until - datetime.now()).total_seconds() / 60)
            logger.debug("Thermostat : suspendu encore %d min", remaining)
            if effective_temp < temp_on:
                until_str = suspended_until.strftime("%Hh%M")
                state = _maybe_send_no_ignition_notif(
                    state, "suspended",
                    "⏸ Chauffage non démarré",
                    f"Température basse ({effective_temp:.1f}°C) — thermostat suspendu encore {remaining} min (jusqu'à {until_str}, extinction manuelle).",
                    ntfy_cfg,
                )
            return
        else:
            logger.info("Thermostat : fin de suspension, reprise normale")
            state = {**state, "suspended_until": None}
            _save_state(state)

    if current == "off":
        if in_schedule and effective_temp < temp_on and optimal_delay:
            logger.info("Thermostat : démarrage optimisé — allumage %s reporté (au plus tard %s pour %s)",
                        _system_label(recommendation), optimal_delay["latest_start"].strftime("%H:%M"),
                        optimal_delay["comfort_time"].strftime("%H:%M"))
        elif in_schedule and effective_temp < temp_on:
            if recommendation == "poele":
                logger.info(
                    "Thermostat : allumage poêle (ressenti %.1f°C < %.1f°C, réel %.1f°C, recommandation=%s)",
                    effective_temp, temp_on, temp, recommendation,
                )
                if not ha_client.turn_on(ha_cfg):
                    _record_command_failure(state, "allumage poêle", ntfy_cfg)
                    return
                off_reason = state.get("off_reason")
                new_state = {
                    **state,
                    "state": "on",
                    "active_system": "poele",
                    "off_reason": None,
                }
                _update_system_timestamp(new_state, "poele", "on")
                _save_state(new_state)
                _ext = f", {outdoor_temp:.1f}°C dehors" if outdoor_temp is not None else ""
                _reason = " (retour détecté)" if off_reason == "absence" else ""
                ntfy_send(
                    "🔥 Poêle allumé",
                    f"Intérieur : {temp:.1f}°C (ressenti {effective_temp:.1f}°C){_ext}{_reason}.",
                    ntfy_cfg,
                )
            elif recommendation == "clim" and clim_available:
                logger.info(
                    "Thermostat : allumage clim (ressenti %.1f°C < %.1f°C, réel %.1f°C, recommandation=%s)",
                    effective_temp, temp_on, temp, recommendation,
                )
                if not ha_client.turn_on_clim(ha_cfg, temp_off):
                    _record_command_failure(state, "allumage clim", ntfy_cfg)
                    return
                off_reason = state.get("off_reason")
                new_state = {
                    **state,
                    "state": "on",
                    "active_system": "clim",
                    "off_reason": None,
                    "clim_setpoint_managed": True,
                }
                _update_system_timestamp(new_state, "clim", "on")
                _save_state(new_state)
                _ext = f", {outdoor_temp:.1f}°C dehors" if outdoor_temp is not None else ""
                _reason = " (retour détecté)" if off_reason == "absence" else ""
                ntfy_send(
                    "❄️ Clim allumée",
                    f"Intérieur : {temp:.1f}°C (ressenti {effective_temp:.1f}°C){_ext}. Consigne : {temp_off}°C{_reason}.",
                    ntfy_cfg,
                )
            else:
                # Temp basse et en plage, mais impossible de démarrer
                if poele_blocked_late:
                    reason_key = "poele_late"
                    reason_msg = f"fin de plage dans {int(minutes_left)} min, poêle non allumé et clim indisponible"
                elif recommendation not in ("poele", "clim"):
                    reason_key = "no_recommendation"
                    reason_msg = f"aucun chauffage recommandé (recommandation : {recommendation or 'none'})"
                elif recommendation == "clim" and not clim_available:
                    reason_key = "clim_unavailable"
                    reason_msg = "clim recommandée mais non disponible dans Home Assistant"
                else:
                    reason_key = f"blocked_{recommendation}"
                    reason_msg = f"recommandation {recommendation} impossible à exécuter"
                state = _maybe_send_no_ignition_notif(
                    state, reason_key,
                    "🌡️ Chauffage non démarré",
                    f"Température basse ({effective_temp:.1f}°C) — {reason_msg}.",
                    ntfy_cfg,
                )
        elif not in_schedule and effective_temp < temp_on:
            state = _maybe_send_no_ignition_notif(
                state, "out_of_schedule",
                "🌙 Chauffage non démarré",
                f"Température basse ({effective_temp:.1f}°C) — hors plage horaire.",
                ntfy_cfg,
            )
    else:  # current == "on"
        # ── Surchauffe : extinction forcée, même avant min_on et hors plage ──
        overheat_margin = thermostat_cfg.get("overheat_margin", 1.5)
        if effective_temp >= temp_off + overheat_margin:
            prev_system = active_system
            logger.warning(
                "Thermostat : extinction forcée %s — surchauffe (ressenti %.1f°C >= %.1f°C + %.1f°C, allumé depuis %.0f min)",
                _system_label(prev_system), effective_temp, temp_off, overheat_margin, on_minutes,
            )
            if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
                return
            ntfy_send(
                f"🌡️ {_system_label(prev_system).capitalize()} éteint — surchauffe",
                f"Ressenti {effective_temp:.1f}°C (réel {temp:.1f}°C) ≥ {temp_off}°C + {overheat_margin:g}°C, "
                f"allumé depuis {int(on_minutes)} min.",
                ntfy_cfg,
            )
            return

        if in_schedule:
            # ── Transition : recommandation changée et min_on respecté ──
            if recommendation in ("poele", "clim") and recommendation != active_system and on_minutes >= min_on:
                can_switch_to_clim = recommendation == "clim" and clim_available
                can_switch_to_poele = recommendation == "poele"

                # ── Transition clim → poêle : chevauchement pour montée en température ──
                if active_system == "clim" and can_switch_to_poele:
                    overlap_min = thermostat_cfg.get("clim_to_poele_overlap_minutes", 20)
                    # Cible pas encore atteinte : le poêle prend le relais
                    if effective_temp < temp_off:
                        overlap_until = (datetime.now() + timedelta(minutes=overlap_min)).isoformat()
                        logger.info(
                            "Thermostat : transition clim → poêle avec chevauchement %d min (allumé depuis %.0f min, temp %.1f°C)",
                            overlap_min, on_minutes, effective_temp,
                        )
                        if not ha_client.turn_on(ha_cfg):
                            _record_command_failure(state, "allumage poêle (transition clim → poêle)", ntfy_cfg)
                            return
                        new_state = {
                            **state,
                            "state": "on",
                            "active_system": "poele",
                            "clim_overlap_until": overlap_until,
                        }
                        _update_system_timestamp(new_state, "poele", "on")
                        _save_state(new_state)
                        ntfy_send(
                            "🔥 Transition → poêle",
                            f"Poêle allumé, clim maintenue {overlap_min} min le temps de la montée en température. Intérieur : {temp:.1f}°C."
                            + (f" Bascule manuelle : poêle jusqu'à {forced_until:%Hh%M}." if forced_until else ""),
                            ntfy_cfg,
                        )
                    else:
                        # Cible atteinte : éteindre clim normalement sans démarrer le poêle
                        logger.info(
                            "Thermostat : clim → poêle, cible atteinte (ressenti %.1f°C ≥ %.1f°C), extinction clim sans démarrer le poêle",
                            effective_temp, temp_off,
                        )
                        if not ha_client.turn_off_clim(ha_cfg):
                            _record_command_failure(state, "extinction clim", ntfy_cfg)
                            return
                        prev_system = active_system
                        new_state = {
                            **state,
                            "state": "off",
                            "active_system": None,
                        }
                        _update_system_timestamp(new_state, prev_system, "off")
                        _save_state(new_state)
                        ntfy_send(
                            f"✅ {_system_label(prev_system).capitalize()} éteint",
                            f"Recommandation : {_system_label('poele')} mais cible atteinte "
                            f"(réel {temp:.1f}°C, ressenti {effective_temp:.1f}°C ≥ {temp_off}°C).",
                            ntfy_cfg,
                        )
                    return

                # ── Transition standard (poêle → clim ou autre) ──────────
                elif can_switch_to_clim or can_switch_to_poele:
                    logger.info(
                        "Thermostat : transition %s → %s (allumé depuis %.0f min, temp %.1f°C)",
                        _system_label(active_system), _system_label(recommendation), on_minutes, effective_temp,
                    )
                    # Éteindre l'ancien
                    if not _turn_off_active_system(ha_client, ha_cfg, active_system):
                        _record_command_failure(state, "extinction " + _system_label(active_system), ntfy_cfg)
                        return
                    # Cible pas encore atteinte : le nouveau système prend le relais
                    if effective_temp < temp_off:
                        if recommendation == "clim":
                            turned_on = ha_client.turn_on_clim(ha_cfg, temp_off)
                        else:
                            turned_on = ha_client.turn_on(ha_cfg)
                        if not turned_on:
                            # L'ancien système est déjà éteint : état off sans suspension, rallumage au prochain check
                            new_state = {**state, "state": "off", "active_system": None}
                            _update_system_timestamp(new_state, active_system, "off")
                            new_state["command_failures"] = state.get("command_failures", 0)
                            _record_command_failure(new_state, "allumage " + _system_label(recommendation), ntfy_cfg)
                            return
                        new_state = {
                            **state,
                            "state": "on",
                            "active_system": recommendation,
                        }
                        if recommendation == "clim":
                            new_state["clim_setpoint_managed"] = True
                        _update_system_timestamp(new_state, recommendation, "on")
                        _save_state(new_state)
                        ntfy_send(
                            f"{_system_icon(recommendation)} Transition → {_system_label(recommendation)}",
                            f"{_system_label(active_system).capitalize()} éteint, {_system_label(recommendation)} allumé. Intérieur : {temp:.1f}°C.",
                            ntfy_cfg,
                        )
                    else:
                        # Capturer le système avant de le mettre à None
                        prev_system = active_system
                        new_state = {
                            **state,
                            "state": "off",
                            "active_system": None,
                        }
                        _update_system_timestamp(new_state, prev_system, "off")
                        _save_state(new_state)
                        ntfy_send(
                            f"✅ {_system_label(active_system).capitalize()} éteint",
                            f"Recommandation : {_system_label(recommendation)} mais cible atteinte "
                            f"(réel {temp:.1f}°C, ressenti {effective_temp:.1f}°C ≥ {temp_off}°C).",
                            ntfy_cfg,
                        )
                    return

            # ── Recommandation = "none" et min_on respecté ──
            if recommendation not in ("poele", "clim") and on_minutes >= min_on:
                # Capturer le système actif AVANT de le mettre à None
                prev_system = active_system
                logger.info(
                    "Thermostat : extinction %s — recommandation=%s (allumé depuis %.0f min)",
                    _system_label(prev_system), recommendation, on_minutes,
                )
                if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
                    return
                ntfy_send(
                    f"⏹ {_system_label(prev_system).capitalize()} éteint",
                    f"Recommandation : aucun chauffage (allumé depuis {int(on_minutes)} min).",
                    ntfy_cfg,
                )
                return

            # ── Température cible atteinte ──
            # Grand froid le soir : le poêle tourne jusqu'à la fin de plage (réserve de chaleur pour la nuit),
            # seule la surchauffe l'arrête avant
            cold_from = thermostat_cfg.get("cold_evening_keep_poele_from", 19)
            cold_max = thermostat_cfg.get("cold_evening_max_outdoor", 5.0)
            cold_evening = (
                active_system == "poele" and outdoor_temp is not None
                and outdoor_temp <= cold_max and datetime.now().hour >= cold_from
            )
            if effective_temp >= temp_off and on_minutes >= min_on and cold_evening:
                logger.info(
                    "Thermostat : poêle maintenu — grand froid le soir (%.1f°C dehors ≤ %.1f°C, après %dh), ressenti %.1f°C",
                    outdoor_temp, cold_max, cold_from, effective_temp,
                )
                today = datetime.now().date().isoformat()
                if state.get("cold_evening_notif_date") != today:
                    state = {**state, "cold_evening_notif_date": today}
                    _save_state(state)
                    ntfy_send(
                        "🥶 Poêle maintenu — grand froid",
                        f"Consigne atteinte (ressenti {effective_temp:.1f}°C ≥ {temp_off}°C) : le poêle aurait dû s'éteindre. "
                        f"Il continue jusqu'à la fin de plage car il fait {outdoor_temp:.1f}°C dehors "
                        f"(≤ {cold_max:g}°C après {cold_from}h), pour garder une réserve de chaleur pour la nuit. "
                        f"Arrêt anticipé seulement si surchauffe (≥ {temp_off + overheat_margin:g}°C).",
                        ntfy_cfg,
                    )
            elif effective_temp >= temp_off and on_minutes >= min_on:
                # Capturer le système actif AVANT de le mettre à None
                prev_system = active_system
                logger.info(
                    "Thermostat : extinction %s (ressenti %.1f°C >= %.1f°C, réel %.1f°C, allumé depuis %.0f min)",
                    _system_label(prev_system), effective_temp, temp_off, temp, on_minutes,
                )
                if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
                    return
                ntfy_send(
                    f"✅ {_system_label(prev_system).capitalize()} éteint",
                    f"Température atteinte : {effective_temp:.1f}°C (cible {temp_off}°C), allumé depuis {int(on_minutes)} min.",
                    ntfy_cfg,
                )
        else:
            if on_minutes >= grace:
                # Capturer le système actif AVANT de le mettre à None
                prev_system = active_system
                logger.info(
                    "Thermostat : extinction %s fin de plage (allumé depuis %.0f min >= %d min)",
                    _system_label(prev_system), on_minutes, grace,
                )
                if _turn_off_all(ha_client, ha_cfg, state, ntfy_cfg) is None:
                    return
                ntfy_send(f"🌙 {_system_label(prev_system).capitalize()} éteint", "Fin de plage horaire.", ntfy_cfg)
