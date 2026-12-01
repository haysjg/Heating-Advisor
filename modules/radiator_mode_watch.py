"""
Surveillance du mode des sèche-serviettes Atlantic (Serenis).

En mode Auto intelligent (`hvac_mode` « auto » sans le preset « prog »), un Serenis ignore sa
Programmation et chauffe à consigne fixe toute la journée : c'est toujours anormal. Ce module envoie
une alerte ntfy urgente (une seule par épisode), puis une notification quand il repasse en Programmation
ou s'éteint.
"""

import logging
import os
from datetime import datetime

from modules import jsonstore
from modules import homeassistant as ha_client
from modules import radiateurs as radiateurs_module
from modules.ntfy_push import send as ntfy_send

logger = logging.getLogger(__name__)

ALERTS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "radiator_mode_alerts.json")


def check(ha_cfg: dict, entity_ids: list, names: dict, ntfy_cfg: dict, now: datetime | None = None) -> None:
    """Job périodique : alerte ntfy urgente pour chaque sèche-serviettes passé en mode Auto intelligent.
    names : {entity_id: nom affiché}."""
    if not entity_ids:
        return
    states = ha_client.get_entities(ha_cfg, entity_ids)
    if states is None:
        return  # HA injoignable : on ne conclut rien
    now = now or datetime.now()

    with jsonstore.lock_for(ALERTS_FILE):
        alerted = jsonstore.load(ALERTS_FILE, {})
        if not isinstance(alerted, dict):
            alerted = {}
        changed = False
        for entity_id in entity_ids:
            state = states.get(entity_id)
            if not state or state.get("state") in ("unavailable", "unknown"):
                continue  # état inconnu : ni alerte ni retour à la normale
            name = names.get(entity_id) or entity_id
            anomaly = radiateurs_module.intelligent_auto(state)
            if anomaly and entity_id not in alerted:
                logger.warning("Sèche-serviettes en mode Auto intelligent : %s", entity_id)
                ntfy_send(
                    f"🚨 {name} en mode Auto",
                    "Le sèche-serviettes a quitté sa Programmation pour le mode Auto intelligent : il chauffe "
                    "à consigne fixe toute la journée. Le remettre en Programmation (dashboard : éteindre puis "
                    "rallumer, ou appli Cozytouch).",
                    ntfy_cfg,
                    priority="urgent",
                )
                alerted[entity_id] = now.isoformat()
                changed = True
            elif not anomaly and entity_id in alerted:
                logger.info("Sèche-serviettes de nouveau hors mode Auto : %s", entity_id)
                ntfy_send(f"✅ {name} hors mode Auto",
                          "Programmation rétablie." if state.get("state") == "auto" else "Le sèche-serviettes "
                          "n'est plus en mode Auto.", ntfy_cfg)
                del alerted[entity_id]
                changed = True
        # Entités retirées de la config : on oublie leur alerte
        for entity_id in [e for e in alerted if e not in entity_ids]:
            del alerted[entity_id]
            changed = True
        if changed:
            jsonstore.save(ALERTS_FILE, alerted)
