# ============================================================
# Configuration du conseiller de chauffage
# Modifiez ces valeurs selon votre situation
# ============================================================

LOCATION = {
    "city": "Paris",
    "postal_code": "75001",
    "latitude": 48.8566,
    "longitude": 2.3522,
    # IP du NAS pour le lien dans les emails (accès local)
    "nas_ip": "192.168.1.2",
    "nas_port": 8888,
    # URL publique (si exposé sur Internet) — utilisée dans les emails si renseignée
    "public_url": "",
}

# ── Température extérieure mesurée ───────────────────────────
# Stations essayées dans l'ordre ; Open-Meteo (modèle) seulement si aucune mesure récente.
OBSERVATIONS = {
    # 1. Infoclimat open data (infoclimat.fr/opendata)
    "infoclimat_token": "",               # clé d'API (chiffrée)
    "infoclimat_stations": [],             # identifiants de stations, la plus proche en premier
    # 2. Météo-France, API « Données d'observation » (portail-api.meteofrance.fr)
    "meteofrance_application_id": "",     # « Application ID » du portail (chiffré)
    "meteofrance_stations": [],            # identifiants de stations, la plus proche en premier
    "meteofrance_subscription_end": "2028-11-01",      # rappel ntfy 30 j et 7 j avant
    "max_age_minutes": 90,                # mesure plus ancienne ignorée
}

# ── Tarifs EDF Tempo (€/kWh) – en vigueur au 1er février 2026 ─
TEMPO_PRICES = {
    "BLUE":    {"HP": 0.1654, "HC": 0.1356},
    "WHITE":   {"HP": 0.1921, "HC": 0.1536},
    "RED":     {"HP": 0.7295, "HC": 0.1615},
    "UNKNOWN": {"HP": 0.1921, "HC": 0.1536},  # fallback = Blanc
}

# Heures Pleines : 6h → 22h (les autres sont Heures Creuses)
HP_START = 6
HP_END = 22

# Pas de chauffage la nuit (Heures Creuses). Non transmis au moteur de décision :
# le chauffage de nuit est borné par les plages du thermostat (cf. modules/analysis.py).
NO_HEATING_AT_NIGHT = True

# Température cible intérieure (°C)
TARGET_TEMP = 21

# ── Climatisation réversible ─────────────────────────────────
CLIM = {
    "model": "Mitsubishi MSZ-FA35VA",
    "nominal_capacity_kw": 4.0,   # kW thermiques nominaux en chauffage
    "nominal_cop": 2.8,           # COP estimé réel : modèle années 2000 (COP d'origine ~3,0-3,2)
                                  # + dégradation liée à l'âge (~20%) → estimation prudente à 2,8
    "min_outdoor_temp": -10,      # température extérieure minimale d'utilisation (°C)
    "comfort_min_temp": 7,        # en dessous de cette température, la clim chauffe insuffisamment (confort)
    # Courbe COP réaliste pour un appareil ancien des années 2000 (valeurs prudentes)
    # Interpolation linéaire entre les points
    "cop_curve": [
        (-10, 1.5),
        (-7,  1.8),
        ( 0,  2.2),
        ( 7,  2.8),
        (12,  3.2),
        (20,  3.8),
    ],
}

# ── Poêle à granulés ─────────────────────────────────────────
POELE = {
    "pellet_price_per_kg": 0.4233,    # €/kg — 457,20 € pour 72 sacs × 15 kg = 1 080 kg
    "consumption_kg_per_hour": 1.0,   # kg/h — 1 sac de 15 kg dure ~15h (fourchette 14-16h)
    "efficiency": 0.90,               # rendement du poêle
    "thermal_output_kw": 7.2,         # puissance thermique en fonctionnement normal
    "ignition_alert_daily": 4,        # alerte ntfy à partir du Nᵉ allumage de la journée (usure)
}

# ── Apparence ────────────────────────────────────────────────
UI = {
    # Fond animé (ordinateur uniquement, jamais sur mobile) :
    # aurora, sky, weather, thermal, fireside, auto ou none.
    # None : aurore, sauf ancien réglage background_animation = False (→ none)
    "background_theme": None,
}

# ── Superficie à chauffer (pour info) ────────────────────────
SURFACE_M2 = 80  # m²

# ── Rafraîchissement automatique ─────────────────────────────
REFRESH_INTERVAL_MINUTES = 30

# Intervalle AJAX (secondes) - 0 pour désactiver et revenir au rechargement complet
AJAX_REFRESH_INTERVAL = 15

# ── Home Assistant (optionnel) ───────────────────────────────
HOME_ASSISTANT = {
    "enabled": False,
    "url": "http://192.168.1.2:8123",
    "token": "",                          # token d'accès longue durée
    "poele_entity_id": "climate.edilkamin_climate",
    "clim_entity_id": "",                 # entité climate Sensibo (ex: climate.clim_est)
    "relax_entity_id": "switch.relax_mode",  # mode Relax du poêle (ventilateur coupé)
    "auto_control": False,                # pilotage automatique ON/OFF selon recommandation
    "shelly_temp_entity_id": "sensor.sonde_temperature_temperature",
    "shelly_humidity_entity_id": "sensor.sonde_temperature_humidity",
}

# ── Thermostat automatique ───────────────────────────────────
THERMOSTAT = {
    "enabled": False,
    "temp_on": 20.0,                      # allumage si temp intérieure < cette valeur (°C)
    "temp_off": 22.9,                     # extinction si temp intérieure >= cette valeur (°C)
    "min_on_minutes": 90,                 # durée minimale ON avant extinction sur temp (poêle)
    "min_on_minutes_clim": 15,            # durée minimale ON avant extinction sur temp (clim)
    "end_of_schedule_grace_minutes": 45,  # durée minimale ON avant extinction fin de plage
    "max_on_hours_without_sensor": 3,     # extinction de sécurité après N h de marche sans mesure de température valide (0 = désactivé)
    "overheat_margin": 1.5,               # extinction forcée (même avant la durée min ON) si ressenti >= temp_off + cette marge (°C)
    "clim_to_poele_overlap_minutes": 20,  # maintien de la clim pendant la montée en température du poêle (clim → poêle)
    "clim_comfort_hysteresis": 1.0,       # retour poêle → clim seulement si temp ext ≥ seuil confort clim + cette marge (°C)
    "poele_no_start_before_end_minutes": 60,  # pas d'allumage du poêle dans les N dernières minutes de la plage
    "cold_evening_keep_poele_from": 19,   # grand froid : poêle maintenu de cette heure à la fin de plage (0-23)
    "cold_evening_max_outdoor": 5.0,      # grand froid = temp extérieure actuelle ≤ cette valeur (°C)
    "relax_enabled": False,               # mode Relax automatique (ventilateur du poêle coupé) à l'approche de temp_off
    "relax_margin": 0.8,                  # Relax dès ressenti ≥ temp_off - cette marge (°C)
    "check_interval_minutes": 10,         # fréquence de vérification
    "manual_off_suspend_hours": 4,        # suspension du thermostat après extinction manuelle (heures)
    "presence_enabled": False,            # mode absent : thermostat en pause si tout le monde est parti
    "person_entities": [],                # entités HA person à surveiller (ex. ["person.jg", "person.carine"])
    "nearby_zone_name": "nearby",         # nom de la zone HA de proximité (slug, ex. "nearby")
    "nearby_no_ignition_after": 20,       # heure à partir de laquelle la zone proximité = restriction (0-23)
    "nearby_grace_minutes": 20,           # grâce avant extinction si tout le monde en zone proximité après l'heure
    "away_grace_minutes": 15,             # grâce avant extinction si tout le monde hors zone (évite faux positifs GPS)
    "tracker_stale_hours": 3,             # alerte ntfy si une entité person n'est plus mise à jour depuis N h (0 = désactivé)
    "use_felt_temperature": True,         # utiliser la température ressentie (temp + correction humidité)
    "humidity_reference": 50.0,           # humidité de référence (%)
    "humidity_correction_factor": 0.05,   # correction °C par % d'écart à la référence
    "schedule": {
        "mon": {"start": "05:45", "end": "22:00"},
        "tue": {"start": "05:45", "end": "22:00"},
        "wed": {"start": "06:00", "end": "22:00"},
        "thu": {"start": "05:45", "end": "22:00"},
        "fri": {"start": "05:45", "end": "22:00"},
        "sat": {"start": "07:00", "end": "22:00"},
        "sun": {"start": "07:00", "end": "22:00"},
    },
}

# ── Authentification ─────────────────────────────────────────
AUTH = {
    "default_password": "heating",  # mot de passe par défaut — à changer via /config
    "password_hash": "",            # hash stocké dans config_override.json après changement
}

# ── Notifications push Ntfy ──────────────────────────────────
NTFY = {
    "enabled": False,
    "url": "",                                   # URL de ton instance Ntfy
    "topic": "heating-advisor",                  # topic Ntfy
    "token": "",                                 # token d'accès (ntfy token add ...)
}

# ── Suivi électricité (emails "flash élec" Lite, via IMAP tiers) ─
# Gmail (compte protégé par la Protection avancée Google) transfère les mails Lite vers
# une boîte tierce (ex. FAI) consultée ici en IMAP standard — cf. modules/imap_client.py.
ELECTRICITY = {
    "enabled": False,
    "imap_host": "imap.orange.fr",
    "imap_port": 993,
    "imap_user": "",                  # adresse complète de la boîte de réception
    "imap_password": "",              # chiffré au repos ; vide = non connecté
    "sender_filter": "bonjour@lite.eco",
    "subject_filter": "flash élec",
    "check_interval_hours": 24,
    "lookback_days": 2200,  # couvre depuis mars 2021 (1ers mails Lite), avec marge
}

# ── Compteur Linky (courbe de charge via MyElectricalData) ───
# Consommation réelle toutes les 30 min : base du comparatif Tempo / Base / Heures Creuses.
LINKY = {
    "enabled": False,
    "usage_point_id": "",   # PDL, 14 chiffres (zéros de tête compris)
    "token": "",            # secret d'API (client_secret) MyElectricalData v2, chiffré au repos
    "backfill_days": 730,   # historique récupéré au premier lancement (Enedis : 24 mois au plus)
}

# ── Autres options du Tarif Bleu (comparatif avec Tempo) ─────
# Grille officielle EDF « Tarif Bleu » applicable au 1er août 2026, 12 kVA, TTC.
# NB : l'option Base n'est plus ouverte à la souscription au-delà de 6 kVA (comparaison indicative).
TARIFF_OPTIONS = {
    "kva": 12,
    "subscription_monthly": {"TEMPO": 23.50, "BASE": 23.76, "HPHC": 23.76},   # €/mois
    "BASE_PRICE": 0.1985,                    # €/kWh
    "HPHC_PRICES": {"HP": 0.2142, "HC": 0.1589},   # €/kWh, HC aux mêmes heures que Tempo
}

# ── Radiateurs Tempo Rouge ───────────────────────────────────
RADIATEURS_TEMPO_ROUGE = {
    "enabled": False,
    "entities": [],  # liste de dicts {entity_id, name, enabled} — ex. [{"entity_id": "climate.radiateur_salon", "name": "Salon", "enabled": True}]
    # Jamais rallumés automatiquement le week-end (rallumage reporté au lundi),
    # sauf si « Auto le week-end » est activé sur le dashboard
    "weekend_restricted_entities": ["switch.prise_radiateur_combles_switch_0"],
    # Puissance d'un radiateur sans « power_kw » propre (kW) : coût horaire et coût du jour
    "default_power_kw": 2.0,
}

# ── Notifications email ───────────────────────────────────────
EMAIL = {
    "enabled": True,
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_login": "",     # login SMTP (si vide, utilise sender) — utile pour Brevo etc.
    "sender": "",
    "app_password": "REMPLACER_PAR_MOT_DE_PASSE_APP",  # mot de passe d'application Gmail
    "recipients": [],
    "notify_hour": 20,    # heure d'envoi automatique (0-23)
    "notify_minute": 0,   # minute d'envoi automatique (0-59)
}
