"""Page /config : chaque champ lu par le JavaScript existe une seule fois, quel que soit l'onglet qui l'affiche."""

import importlib
import re
import threading
from unittest import mock

import pytest

pytest.importorskip("flask_limiter")
pytest.importorskip("apscheduler")


@pytest.fixture(scope="module")
def app_module():
    from apscheduler.schedulers.background import BackgroundScheduler
    with mock.patch.object(BackgroundScheduler, "start"), mock.patch.object(threading.Thread, "start"):
        module = importlib.import_module("app")
    module.app.config["TESTING"] = True
    return module


@pytest.fixture
def page(app_module, monkeypatch):
    from flask import render_template
    monkeypatch.setattr(app_module.config, "HOME_ASSISTANT", {**app_module.config.HOME_ASSISTANT, "enabled": False})
    monkeypatch.setattr(app_module.config, "RADIATEURS_TEMPO_ROUGE", {
        "enabled": True,
        "entities": [{"entity_id": "climate.salon", "name": "Salon", "enabled": True, "power_kw": 1.5,
                      "energy_entity_id": "", "resume_at": "20:30"}],
    })
    with app_module.app.test_request_context("/config"):
        return render_template("config.html", config=app_module.config, purchase={}, device_powers={})


def _ids(html: str) -> list:
    return re.findall(r'\sid="([^"{}]+)"', html)


def test_every_field_read_by_the_script_exists_once(page):
    script = page[page.index("function calcPoele()"):]
    used = set(re.findall(r"getVal\('([a-z0-9_]+)'\)", script))
    used |= set(re.findall(r"getElementById\('([a-z0-9_-]+)'\)", script))
    used |= {f"sched_{d}_{k}" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
             for k in ("start", "end", "comfort")}
    ids = _ids(page)
    assert len(used) > 80
    missing = sorted(i for i in used if i not in ids)
    assert not missing, f"champs absents de /config : {missing}"
    duplicated = sorted(i for i in set(ids) if ids.count(i) > 1)
    assert not duplicated, f"id en double : {duplicated}"


def test_radiator_row_fields(page):
    row = page[page.index('<div class="radiateur-row">'):page.index('class="rad-add"')]
    for cls in ("radiateur-enabled", "radiateur-name", "radiateur-entity", "radiateur-power",
                "radiateur-resume-mode", "radiateur-resume", "radiateur-energy", "radiateur-detect"):
        assert f'class="{cls}"' in row
    assert 'value="20:30"' in row and '<option value="time" selected' in row


def test_tabs_point_to_panels(page):
    tabs = re.findall(r'aria-controls="(cfg-panel-[a-z]+)"', page)
    assert tabs == ["cfg-panel-chauffage", "cfg-panel-radiateurs", "cfg-panel-electricite",
                    "cfg-panel-connexions", "cfg-panel-compte"]
    for panel in tabs:
        assert f'id="{panel}"' in page
