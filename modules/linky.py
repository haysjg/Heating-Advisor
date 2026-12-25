"""
Compteur Linky : courbe de charge (consommation toutes les 30 min) via la passerelle MyElectricalData,
et comparatif du coût réel en Tempo avec les options Base et Heures Creuses du Tarif Bleu.

- Récupération : API v2 de MyElectricalData (secret d'API en Bearer ; la v1 a fermé fin 2026) sans le cache de la passerelle (les données ne font que transiter).
  Enedis limite la courbe de charge à 7 jours par appel ; MyElectricalData à 50 appels par jour sans cache.
  Chaque passage rattrape d'abord les jours manquants, du plus récent au plus ancien, puis remonte l'historique (LINKY.backfill_days, 24 mois)
  par tranches de 7 jours, dans la limite de DAILY_CALL_BUDGET appels par jour.
- Stockage : table linky_load_curve de data/history.db (début de l'intervalle en heure locale, kWh).
- Comparatif (compare_options, pur) : chaque demi-heure est facturée selon les trois options ; la
  couleur Tempo d'une heure creuse avant 6 h est celle de la veille (le jour Tempo va de 6 h à 6 h).
"""

import json
import logging
import os
import re
import time as time_module
import urllib.error
import urllib.request
from datetime import date, datetime, time, timedelta, timezone

from modules import jsonstore
from modules.crypto import decrypt_password
from modules.history import _connect

logger = logging.getLogger(__name__)

API_BASE = "https://www.myelectricaldata.fr/api"
HEADERS = {"User-Agent": "heating-advisor/1.0", "Accept": "application/json", "X-MED-Format": "2026"}
STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "linky_state.json")

CHUNK_DAYS = 7              # limite Enedis par appel
DAILY_CALL_BUDGET = 40      # sous la limite MyElectricalData (50/jour sans cache)
CALL_PAUSE_SECONDS = 1.0    # bien sous la limite de 5 appels/s
REQUEST_TIMEOUT = 30
THROTTLE_PAUSE = timedelta(hours=1)   # relance après un HTTP 429 sans heure de reprise
SERVER_ERROR_PAUSE = timedelta(hours=1)   # relance après une erreur serveur (HTTP 5xx)
SERVER_RETRIES_PER_DAY = 3
GAP_TRIES = 3               # passages sans donnée avant de renoncer à un jour manquant
OPTIONS = ("TEMPO", "BASE", "HPHC")
VERDICT_MIN_DAYS = 3        # jours rouges et blancs nécessaires pour juger le relais du poêle
RED_VS_WHITE_WARN = 0.9     # kWh HP par degré-jour d'un jour rouge ≥ 90 % de ceux d'un jour blanc → relais insuffisant
DJU_BASE = 18.0             # base des degrés-jours de chauffage (°C)
VERDICT_MAX_OUTDOOR = 12.0  # jours plus doux écartés : le talon de conso y pèserait plus que le chauffage
MIN_COVERAGE = 0.8          # part minimale des heures pleines couvertes par la courbe Linky et par les lectures

_PDL_RE = re.compile(r"\d{14}")
_INTERVAL_RE = re.compile(r"PT(\d+)([HM])")
# Quota de la passerelle Enedis : "nextAccessTime":"2026-Nov-14 10:00:00+0000 UTC"
_NEXT_ACCESS_RE = re.compile(r"nextAccessTime\W+(\d{4})-([A-Za-z]{3})-(\d{1,2}) (\d{1,2}):(\d{2}):(\d{2})")
_HTML_RE = re.compile(r"\s*<(!doctype|html)", re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


class LinkyError(Exception):
    """Échec d'un appel à MyElectricalData. status : code HTTP (None = réseau).
    retry_at : heure locale de la relance (quota à nouveau disponible après un HTTP 429, ou 1 h après une
    erreur serveur 5xx)."""

    def __init__(self, message: str, status: int | None = None, retry_at: datetime | None = None):
        super().__init__(message)
        self.status = status
        self.retry_at = retry_at

    @property
    def retryable(self) -> bool:
        """Panne passagère (réseau, quota, serveur) : à retenter, ce n'est pas une fin d'historique."""
        return self.status is None or self.status in (401, 403, 429) or self.status >= 500


def is_configured(linky_cfg: dict) -> bool:
    return bool(linky_cfg.get("enabled") and valid_pdl(linky_cfg.get("usage_point_id"))
                and linky_cfg.get("token"))


def normalize_pdl(value) -> str:
    """PDL tel que saisi (espaces, tirets, points tolérés) → chiffres seuls."""
    return re.sub(r"[\s.\-]", "", str(value or ""))


def valid_pdl(value) -> bool:
    return bool(_PDL_RE.fullmatch(str(value or "")))


def _error_message(payload) -> str:
    if isinstance(payload, dict):
        for key in ("detail", "error", "message", "description"):
            if payload.get(key):
                value = payload[key]
                if isinstance(value, str) and _HTML_RE.match(value):
                    # Page d'erreur du serveur Enedis relayée telle quelle par la passerelle
                    return "page d'erreur Enedis (panne en amont de MyElectricalData)"
                return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return "réponse inattendue de MyElectricalData"


def next_access_time(text: str) -> datetime | None:
    """Heure de reprise (locale, naïve) annoncée par la passerelle Enedis dans une réponse 429."""
    m = _NEXT_ACCESS_RE.search(text or "")
    if not m or m.group(2).lower() not in _MONTHS:
        return None
    year, _, day, hour, minute, second = m.groups()
    utc = datetime(int(year), _MONTHS.index(m.group(2).lower()) + 1, int(day), int(hour), int(minute),
                   int(second), tzinfo=timezone.utc)
    return utc.astimezone().replace(tzinfo=None)


def _parse_retry_at(value) -> datetime | None:
    """Heure de reprise ISO de la passerelle → heure locale naïve (UTC si le fuseau manque)."""
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone().replace(tzinfo=None)


def _envelope_error(error) -> LinkyError:
    """Erreur de l'enveloppe v2 (HTTP 200, success=false) → LinkyError avec le statut HTTP équivalent."""
    error = error if isinstance(error, dict) else {}
    code = str(error.get("code") or "")
    message = _error_message(error)
    label = f"{code} : {message}" if code else message
    if code == "RATE_LIMIT_EXCEEDED":
        # Quota journalier de la passerelle : inutile d'insister avant le lendemain
        return LinkyError("quota journalier MyElectricalData dépassé", 429)
    if code == "ENEDIS_RATE_LIMITED":
        retry_at = _parse_retry_at(error.get("retry_at")) or datetime.now() + THROTTLE_PAUSE
        if error.get("reason") in ("load_curve_budget", "history_budget"):
            # Part horaire des données anciennes, commune à tous les utilisateurs de la passerelle
            return LinkyError("quota horaire commun de MyElectricalData atteint pour les jours anciens", 429, retry_at)
        return LinkyError("quota de la passerelle Enedis dépassé", 429, retry_at)
    if code in ("ACCESS_DENIED", "ENEDIS_ACCESS_DENIED"):
        return LinkyError(label, 403)
    if code in ("DATE_TOO_OLD", "INVALID_DATE_RANGE") or "ADAM-ERR" in label or "400 Bad Request" in label:
        return LinkyError(label, 400)   # refus définitif de cette période
    return LinkyError(label, 502, datetime.now() + SERVER_ERROR_PAUSE)


def _get(linky_cfg: dict, path: str):
    """Contenu `data` d'une réponse de l'API v2 (None si la période n'a aucune donnée)."""
    token = decrypt_password(linky_cfg.get("token", ""))
    req = urllib.request.Request(API_BASE + path, headers={**HEADERS, "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except OSError:
            body = ""
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if e.code == 429:
            retry_at = next_access_time(body) or datetime.now() + THROTTLE_PAUSE
            raise LinkyError("HTTP 429 : quota de la passerelle Enedis dépassé", 429, retry_at) from e
        if e.code == 401:
            raise LinkyError("HTTP 401 : secret d'API refusé, coller celui du compte MyElectricalData v2 dans /config",
                             401) from e
        retry_at = datetime.now() + SERVER_ERROR_PAUSE if e.code >= 500 else None
        raise LinkyError(f"HTTP {e.code} : {_error_message(payload)}", e.code, retry_at) from e
    except (urllib.error.URLError, OSError) as e:
        raise LinkyError(f"MyElectricalData injoignable : {e}") from e
    try:
        payload = json.loads(body)
    except ValueError as e:
        raise LinkyError("MyElectricalData a renvoyé une page web au lieu de données (API déplacée ou en maintenance)") from e
    if not isinstance(payload, dict):
        raise LinkyError("réponse inattendue de MyElectricalData")
    if not payload.get("success"):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("code") == "NO_DATA":
            return None
        raise _envelope_error(error)
    return payload.get("data")


def parse_load_curve(data) -> list:
    """Lignes (début de l'intervalle « AAAA-MM-JJTHH:MM:SS », kWh) d'une courbe de charge v2.

    Format Enedis 2026 : grandeur[].points[] = {v: puissance moyenne (W), d: horodatage, p: pas}. La
    passerelle a déjà ramené l'horodatage Enedis (fin d'intervalle) au début. None = aucune donnée.
    """
    if data is None:
        return []
    series = data.get("grandeur") if isinstance(data, dict) else None
    if not isinstance(series, list):
        raise LinkyError("courbe de charge illisible (format MyElectricalData inattendu)")
    rows = []
    for r in (series[0].get("points") or []) if series else []:
        try:
            stamp = datetime.fromisoformat(str(r["d"])).replace(tzinfo=None)
            watts = float(r["v"])
        except (KeyError, TypeError, ValueError):
            continue
        m = _INTERVAL_RE.fullmatch(str(r.get("p") or "PT30M"))
        minutes = int(m.group(1)) * (60 if m.group(2) == "H" else 1) if m else 30
        rows.append((stamp.isoformat(timespec="seconds"), round(watts * minutes / 60000, 4)))
    return rows


def fetch_load_curve(linky_cfg: dict, start: date, end: date) -> list:
    """Courbe de charge de [start, end[ (au plus 7 jours)."""
    pdl = linky_cfg.get("usage_point_id", "")
    return parse_load_curve(_get(
        linky_cfg,
        f"/enedis/consumption/detail/{pdl}?start={start.isoformat()}&end={end.isoformat()}&use_cache=false"))


def test_access(linky_cfg: dict) -> tuple[bool, str]:
    """Vérifie le secret d'API et la présence du PDL sur le compte MyElectricalData (1 appel, sans Enedis)."""
    if not linky_cfg.get("usage_point_id"):
        return False, "Numéro PDL non renseigné"
    if not valid_pdl(linky_cfg.get("usage_point_id")):
        return False, f"Numéro PDL invalide : {len(str(linky_cfg['usage_point_id']))} caractères, 14 chiffres attendus"
    if not linky_cfg.get("token"):
        return False, "Secret d'API MyElectricalData non renseigné"
    try:
        pdls = _get(linky_cfg, "/pdl")
    except LinkyError as e:
        return False, str(e)
    pdl = next((p for p in pdls or [] if isinstance(p, dict)
                and str(p.get("usage_point_id")) == linky_cfg["usage_point_id"]), None)
    if pdl is None:
        return False, "Secret d'API valide, mais PDL absent du compte MyElectricalData : refaire le consentement Enedis"
    if pdl.get("is_active") is False:
        return False, "Secret d'API valide, mais PDL désactivé sur le compte MyElectricalData"
    return True, "Secret d'API valide, PDL présent sur le compte MyElectricalData"


# ── Stockage ──────────────────────────────────────────────────

def store(rows: list) -> int:
    if not rows:
        return 0
    with _connect() as conn:
        conn.executemany("INSERT OR REPLACE INTO linky_load_curve (ts, kwh) VALUES (?, ?)", rows)
    return len(rows)


def stored_range() -> tuple[date | None, date | None]:
    """Premier et dernier jour présents dans la courbe stockée."""
    with _connect() as conn:
        first, last = conn.execute("SELECT MIN(ts), MAX(ts) FROM linky_load_curve").fetchone()
    if not first:
        return None, None
    return date.fromisoformat(first[:10]), date.fromisoformat(last[:10])


def missing_ranges(today: date, ignored=()) -> list:
    """Jours sans aucune mesure entre le premier jour stocké et hier, en plages [début, fin[ d'au plus
    CHUNK_DAYS jours, de la plus récente à la plus ancienne. Base vide : les CHUNK_DAYS derniers jours.

    L'ordre compte : la passerelle réserve une part de son quota horaire aux demandes qui touchent les
    3 derniers jours ; une vieille plage demandée d'abord serait refusée et bloquerait la veille.
    """
    with _connect() as conn:
        stored = {d for (d,) in conn.execute("SELECT DISTINCT substr(ts, 1, 10) FROM linky_load_curve")}
    first = date.fromisoformat(min(stored)) if stored else today - timedelta(days=CHUNK_DAYS)
    ranges = []
    day = today - timedelta(days=1)
    while day >= first:
        if day.isoformat() not in stored and day.isoformat() not in ignored:
            start, end = ranges[-1] if ranges else (None, None)
            if start == day + timedelta(days=1) and (end - day).days <= CHUNK_DAYS:
                ranges[-1] = (day, end)
            else:
                ranges.append((day, day + timedelta(days=1)))
        day -= timedelta(days=1)
    return ranges


def get_curve(since: date, until: date) -> list:
    """Intervalles (ts, kWh) dont le début tombe entre since et until inclus, par ordre chronologique."""
    with _connect() as conn:
        return conn.execute(
            "SELECT ts, kwh FROM linky_load_curve WHERE ts >= ? AND ts < ? ORDER BY ts",
            (since.isoformat(), (until + timedelta(days=1)).isoformat()),
        ).fetchall()


def get_daily_totals() -> dict:
    """{"AAAA-MM-JJ": kWh} des jours civils complets de la courbe stockée.

    Tolérance d'une heure pour les jours de changement d'heure (23 h de mesures au printemps).
    """
    with _connect() as conn:
        rows = conn.execute(
            "SELECT substr(ts, 1, 10), SUM(kwh), COUNT(*) FROM linky_load_curve GROUP BY substr(ts, 1, 10)"
        ).fetchall()
        sample = conn.execute("SELECT ts, kwh FROM linky_load_curve ORDER BY ts DESC LIMIT 200").fetchall()[::-1]
    step = _interval_minutes(sample)
    return {day: round(kwh, 3) for day, kwh, count in rows if count * step >= 1440 - 60}


def get_state() -> dict:
    state = jsonstore.load(STATE_FILE, {})
    return state if isinstance(state, dict) else {}


# ── Synchronisation ───────────────────────────────────────────

def sync(linky_cfg: dict, today: date | None = None, sleep=time_module.sleep, now: datetime | None = None) -> dict:
    """Récupère les jours manquants, du plus récent au plus ancien, puis l'historique en remontant.

    Un jour resté vide après GAP_TRIES passages (compteur empty_days de l'état) n'est plus demandé.

    Respecte DAILY_CALL_BUDGET (compteur du jour dans data/linky_state.json). La fin de l'historique
    disponible (collecte de la courbe de charge activée récemment) est détectée par une réponse vide
    ou une erreur définitive ; les pannes passagères sont retentées au passage suivant. Après un quota
    dépassé (HTTP 429), result["retry_at"] donne l'heure de reprise annoncée, pour une relance le jour même ;
    après une erreur serveur (HTTP 5xx), une heure plus tard, au plus SERVER_RETRIES_PER_DAY fois par jour.
    """
    if not is_configured(linky_cfg):
        return {"status": "disabled"}
    now = now or datetime.now()
    today = today or now.date()
    state = get_state()
    if state.get("calls_day") != today.isoformat():
        state["calls_day"], state["calls"], state["server_retries"] = today.isoformat(), 0, 0
    backfill_days = int(linky_cfg.get("backfill_days", 730))
    target = today - timedelta(days=backfill_days)
    # Historique terminé pour une profondeur plus courte (passage de 12 à 24 mois) : on reprend
    if state.get("backfill_done") and state.get("backfill_done_for", 365) < backfill_days:
        state["backfill_done"] = False
    added = 0

    def _call(start: date, end: date) -> list:
        if state["calls"]:
            sleep(CALL_PAUSE_SECONDS)
        state["calls"] += 1
        return fetch_load_curve(linky_cfg, start, end)

    try:
        # 1. Jours manquants jusqu'à hier (Enedis publie la veille dans la matinée)
        empty_days = state.setdefault("empty_days", {})
        given_up = {d for d, tries in empty_days.items() if tries >= GAP_TRIES}
        for start, end in missing_ranges(today, given_up):
            if state["calls"] >= DAILY_CALL_BUDGET:
                break
            try:
                rows = _call(start, end)
            except LinkyError as e:
                if e.retryable or end == today:
                    raise
                logger.info("Linky : pas de courbe du %s au %s (%s)", start, end, e)
                rows = []
            added += store(rows)
            received = {ts[:10] for ts, _ in rows}
            for n in range((end - start).days):
                day = start + timedelta(days=n)
                key = day.isoformat()
                if key in received:
                    empty_days.pop(key, None)
                elif (today - day).days > CHUNK_DAYS:   # plus récent : encore publiable par Enedis
                    empty_days[key] = empty_days.get(key, 0) + 1

        # 2. Historique, en remontant depuis le jour le plus ancien
        first, _ = stored_range()
        oldest = first or today
        while not state.get("backfill_done") and oldest > target and state["calls"] < DAILY_CALL_BUDGET:
            start = max(oldest - timedelta(days=CHUNK_DAYS), target)
            try:
                rows = _call(start, oldest)
            except LinkyError as e:
                if e.retryable:
                    raise
                logger.info("Linky : historique disponible jusqu'au %s (%s)", oldest, e)
                rows = []
            if not rows:
                state["backfill_done"] = True
                break
            added += store(rows)
            oldest = start
        if oldest <= target:
            state["backfill_done"] = True
        if state.get("backfill_done"):
            state["backfill_done_for"] = backfill_days
        state["last_error"] = None
        state["retry_at"] = None
        status = "ok"
    except LinkyError as e:
        logger.warning("Linky : synchronisation interrompue : %s", e)
        state["last_error"] = str(e)
        state["last_error_at"] = now.isoformat(timespec="seconds")
        retry_at = e.retry_at
        if retry_at and e.status and e.status >= 500:
            state["server_retries"] = state.get("server_retries", 0) + 1
            if state["server_retries"] > SERVER_RETRIES_PER_DAY:
                retry_at = None
        state["retry_at"] = retry_at.isoformat(timespec="seconds") if retry_at else None
        status = "error"

    state["last_sync"] = now.isoformat(timespec="seconds")
    jsonstore.save(STATE_FILE, state)
    first, last = stored_range()
    result = {"status": status, "added": added, "calls": state["calls"],
              "first_day": first.isoformat() if first else None,
              "last_day": last.isoformat() if last else None,
              "backfill_done": bool(state.get("backfill_done"))}
    if status == "error":
        result["error"] = state["last_error"]
        if state["retry_at"]:
            result["retry_at"] = state["retry_at"]
    logger.info("Linky : synchronisation — %s", result)
    return result


# ── Comparatif des options ────────────────────────────────────

def tempo_day(ts: datetime, day_start_hour: int = 6) -> date:
    """Jour Tempo d'un instant : il commence à 6 h, la nuit appartient à la veille."""
    return ts.date() if ts.hour >= day_start_hour else ts.date() - timedelta(days=1)


def compare_options(curve: list, colors: dict, tempo_prices: dict, options: dict,
                    hp_start: int, hp_end: int) -> dict:
    """Coût de la même consommation en Tempo, Base et Heures Creuses (abonnement compris).

    curve  : [(ts début d'intervalle ISO, kWh)]
    colors : {"AAAA-MM-JJ": "BLUE"|"WHITE"|"RED"} (jours Tempo)
    Les intervalles dont la couleur est inconnue sont écartés des trois options (unpriced_kwh).
    """
    base_price = options["BASE_PRICE"]
    hphc = options["HPHC_PRICES"]
    subs = options["subscription_monthly"]
    months: dict = {}
    breakdown = {c: {"HP": 0.0, "HC": 0.0} for c in ("BLUE", "WHITE", "RED")}
    intervals = {c: 0 for c in breakdown}
    unpriced = 0.0
    days = set()

    for ts, kwh in curve:
        stamp = datetime.fromisoformat(ts)
        period = "HP" if hp_start <= stamp.hour < hp_end else "HC"
        color = colors.get(tempo_day(stamp, hp_start).isoformat())
        if color not in breakdown:
            unpriced += kwh
            continue
        day = stamp.date().isoformat()
        days.add(day)
        m = months.setdefault(ts[:7], {"kwh": 0.0, "TEMPO": 0.0, "BASE": 0.0, "HPHC": 0.0, "days": set()})
        m["kwh"] += kwh
        m["TEMPO"] += kwh * tempo_prices[color][period]
        m["BASE"] += kwh * base_price
        m["HPHC"] += kwh * hphc[period]
        m["days"].add(day)
        breakdown[color][period] += kwh
        intervals[color] += 1

    def _subscription(option: str, n_days: int) -> float:
        return subs[option] * 12 / 365 * n_days

    month_rows = []
    totals = {o: 0.0 for o in OPTIONS}
    energy = {o: 0.0 for o in OPTIONS}
    for month in sorted(months):
        m = months[month]
        row = {"month": month, "kwh": round(m["kwh"], 1), "days": len(m["days"])}
        for o in OPTIONS:
            cost = m[o] + _subscription(o, len(m["days"]))
            energy[o] += m[o]
            totals[o] += cost
            row[o] = round(cost, 2)
        month_rows.append(row)

    total_kwh = sum(m["kwh"] for m in months.values())
    by_color = _breakdown_with_days(breakdown, intervals, _interval_minutes(curve))
    return {
        "first_day": min(days) if days else None,
        "last_day": max(days) if days else None,
        "days": len(days),
        "kwh": round(total_kwh, 1),
        "costs": {o: round(totals[o], 2) for o in OPTIONS},
        "energy": {o: round(energy[o], 2) for o in OPTIONS},
        "subscription": {o: round(totals[o] - energy[o], 2) for o in OPTIONS},
        "savings": {o: round(totals[o] - totals["TEMPO"], 2) for o in ("BASE", "HPHC")},
        "best": min(OPTIONS, key=lambda o: totals[o]) if days else None,
        "breakdown": by_color,
        "months": month_rows,
        "unpriced_kwh": round(unpriced, 1),
    }


def _interval_minutes(curve: list) -> int:
    """Pas de mesure de la courbe (30 min par défaut chez Enedis) : écart le plus fréquent entre deux points."""
    gaps: dict = {}
    for (a, _), (b, _) in zip(curve[:200], curve[1:201]):
        minutes = int((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() // 60)
        if 0 < minutes <= 60:
            gaps[minutes] = gaps.get(minutes, 0) + 1
    return max(gaps, key=gaps.get) if gaps else 30


def _breakdown_with_days(breakdown: dict, intervals: dict, step_minutes: int) -> dict:
    """kWh HP/HC par couleur, nombre de jours Tempo couverts (6 h → 6 h, au prorata des mesures)
    et consommation moyenne par jour (totale et en heures pleines)."""
    result = {}
    for color, b in breakdown.items():
        days = intervals[color] * step_minutes / 1440
        result[color] = {
            "HP": round(b["HP"], 1),
            "HC": round(b["HC"], 1),
            "days": round(days, 1),
            "per_day": round((b["HP"] + b["HC"]) / days, 1) if days else None,
            "hp_per_day": round(b["HP"] / days, 1) if days else None,
        }
    return result


def red_day_verdict(curve: list, colors: dict, hp_daily: dict, hp_start: int, hp_end: int) -> dict:
    """Le poêle prend-il le relais les jours rouges ? Pur.

    Compare, à température égale, les heures pleines d'un jour rouge à celles d'un jour blanc : kWh HP Linky par
    degré-jour (base DJU_BASE, température extérieure moyenne des heures pleines). Seuls comptent les jours suivis
    par l'appli (hp_daily, lectures toutes les 10 min) et assez froids (≤ VERDICT_MAX_OUTDOOR) ; l'historique
    Linky d'avant l'appli est écarté. Donne aussi la part des heures pleines où tournaient poêle, clim et radiateurs.

    curve    : [(ts début d'intervalle ISO, kWh)]
    colors   : {"AAAA-MM-JJ": "BLUE"|"WHITE"|"RED"}
    hp_daily : {"AAAA-MM-JJ": {readings, outdoor_temp, poele_minutes, clim_minutes, radiator_minutes}}
    status « pending » (avec le nombre de jours retenus) tant qu'il y a moins de VERDICT_MIN_DAYS jours
    rouges ou blancs, sinon « warn » ou « ok ».
    """
    step = _interval_minutes(curve)
    hp_minutes = (hp_end - hp_start) * 60
    kwh, intervals = {}, {}
    for ts, value in curve:
        if hp_start <= int(ts[11:13]) < hp_end:
            kwh[ts[:10]] = kwh.get(ts[:10], 0.0) + value
            intervals[ts[:10]] = intervals.get(ts[:10], 0) + 1

    sums = {c: {"days": 0, "kwh": 0.0, "dju": 0.0, "outdoor": 0.0, "minutes": 0,
                "poele": 0, "clim": 0, "radiators": 0} for c in ("RED", "WHITE")}
    for day, stats in hp_daily.items():
        color, outdoor = colors.get(day), stats.get("outdoor_temp")
        if color not in sums or outdoor is None or outdoor > VERDICT_MAX_OUTDOOR:
            continue
        if intervals.get(day, 0) * step < MIN_COVERAGE * hp_minutes or stats["readings"] * 10 < MIN_COVERAGE * hp_minutes:
            continue
        s = sums[color]
        s["days"] += 1
        s["kwh"] += kwh[day]
        s["dju"] += max(0.0, DJU_BASE - outdoor)
        s["outdoor"] += outdoor
        s["minutes"] += stats["readings"] * 10
        s["poele"] += stats["poele_minutes"]
        s["clim"] += stats["clim_minutes"]
        s["radiators"] += stats["radiator_minutes"]

    red, white = sums["RED"], sums["WHITE"]
    if red["days"] < VERDICT_MIN_DAYS or white["days"] < VERDICT_MIN_DAYS or not white["kwh"]:
        return {"status": "pending", "red_days": red["days"], "white_days": white["days"], "min_days": VERDICT_MIN_DAYS}

    def _summary(s: dict) -> dict:
        return {
            "days": s["days"],
            "hp_per_day": round(s["kwh"] / s["days"], 1),
            "outdoor_temp": round(s["outdoor"] / s["days"], 1),
            "kwh_per_dju": round(s["kwh"] / s["dju"], 2),
            "share": {k: round(s[k] / s["minutes"] * 100) for k in ("poele", "clim", "radiators")},
        }

    ratio = (red["kwh"] / red["dju"]) / (white["kwh"] / white["dju"])
    return {
        "status": "warn" if ratio >= RED_VS_WHITE_WARN else "ok",
        "ratio": round(ratio, 2),
        "red": _summary(red),
        "white": _summary(white),
    }
