// Actualisation manuelle via le bouton — conserve le rechargement complet
function refresh() {
  const btn = document.querySelector('.btn-refresh');
  if (btn) { btn.disabled = true; btn.textContent = '⟳ En cours…'; }

  fetch('/api/refresh')
    .then(r => r.json())
    .then(() => window.location.reload())
    .catch(() => window.location.reload());
}

// ── Manual Control Functions ────────────────────────────

// Lignes du panneau (barre latérale + tiroir mobile) pour un appareil : 'poele', 'clim' ou entity_id
function _deviceRows(key) {
  return document.querySelectorAll(`.device[data-device="${CSS.escape(key)}"]`);
}

// Commandes acceptées par HA dont l'appareil n'a pas encore confirmé l'effet : {clé: {action, until}}.
// HA répond au service avant que l'appareil (cloud poêle, clim, Overkiz) ait changé d'état : une relecture
// immédiate renvoie encore l'ancien état. L'interrupteur reste donc en attente jusqu'à la confirmation.
const _pendingCommands = {};
const PENDING_TIMEOUT_MS = 90000;
const PENDING_POLL_MS = 3000;

// Affiche l'état réel d'un appareil : interrupteur, libellé, teinte.
// opts (radiateurs) : on = alimenté, label = libellé détaillé, manual = mode manuel (programmation ignorée)
// Commande en attente : l'état réel qui la confirme la clôt, sinon l'interrupteur montre l'état demandé.
function setDeviceState(key, state, opts = {}) {
  const known = state != null && !['unknown', 'unavailable'].includes(state);
  let isOn = opts.on ?? (state === 'heat' || state === 'on');
  const pending = _pendingCommands[key];
  if (pending && known && isOn === (pending.action === 'on')) delete _pendingCommands[key];
  else if (pending) isOn = pending.action === 'on';
  _deviceRows(key).forEach(row => {
    row.classList.toggle('is-on', isOn);
    row.classList.toggle('is-unknown', !known && !pending);
    row.classList.toggle('is-manual', !!opts.manual);
    row.classList.toggle('is-alert', !!opts.alert);
    row.classList.toggle('is-heating', !!opts.heating);
    row.querySelector('.device-switch').setAttribute('aria-checked', String(isOn));
    if (!row.classList.contains('is-busy')) {
      const e = row.classList.contains('device-clim') ? 'e' : '';
      row.querySelector('.device-state').textContent = !known ? 'Indisponible' : opts.label || (isOn ? 'Allumé' : 'Éteint') + e;
    }
  });
  updateAmbiance();
}

function _setDeviceBusy(key, busy, label) {
  _deviceRows(key).forEach(row => {
    row.classList.toggle('is-busy', busy);
    row.querySelector('.device-switch').disabled = busy;
    if (label) row.querySelector('.device-state').textContent = label;
  });
}

// Clic sur un interrupteur : demande l'état inverse de l'état affiché
function toggleDevice(btn) {
  const row = btn.closest('.device');
  const key = row.dataset.device;
  const action = row.classList.contains('is-on') ? 'off' : 'on';
  if (key === 'poele') controlPoele(action);
  else if (key === 'clim') controlClim(action);
  else controlRadiateur(key, action);
}

// Relit l'état réel toutes les PENDING_POLL_MS jusqu'à ce qu'il confirme la commande, au plus PENDING_TIMEOUT_MS
async function _awaitConfirmation(key, refresh) {
  while (_pendingCommands[key]) {
    await new Promise(resolve => setTimeout(resolve, PENDING_POLL_MS));
    await refresh();
    if (_pendingCommands[key] && Date.now() >= _pendingCommands[key].until) {
      delete _pendingCommands[key];
      return false;
    }
  }
  return true;
}

// Commande manuelle commune : endpoint HA, attente de l'état réel confirmant la commande, toast
async function _controlDevice(key, endpoint, action, label, refresh, onConfirmed) {
  const previous = _deviceRows(key)[0]?.querySelector('.device-state').textContent;
  const progress = action === 'on' ? 'Allumage…' : 'Extinction…';
  const e = label === 'Clim' ? 'e' : '';
  _setDeviceBusy(key, true, progress);
  try {
    const response = await fetch(`${endpoint}?manual=true`, { method: 'POST' });
    const data = await response.json();
    if (response.ok && data.status === 'ok') {
      _pendingCommands[key] = { action, until: Date.now() + PENDING_TIMEOUT_MS };
      _setDeviceBusy(key, true, `${progress} attente de l'appareil`);
      setDeviceState(key, null);  // état réel inconnu ici : l'interrupteur montre l'état demandé
      const confirmed = await _awaitConfirmation(key, refresh);
      _setDeviceBusy(key, false);
      await refresh();
      if (confirmed) {
        showToast(`${label} ${action === 'on' ? 'allumé' : 'éteint'}${e}`, 'success');
        onConfirmed?.();
      } else {
        showToast(`${label} : l'appareil n'a pas confirmé ${action === 'on' ? "l'allumage" : "l'extinction"}`, 'error');
      }
      return;
    }
    showToast(data.error || 'Erreur', 'error');
  } catch (error) {
    console.error(`Erreur contrôle ${label}:`, error);
    showToast('Erreur réseau', 'error');
  }
  _setDeviceBusy(key, false, previous);
}

// Après confirmation du poêle ou de la clim : recommandation, thermostat et flux dépendent de leur état
function _refreshDashboard() {
  if ((window.AJAX_REFRESH_INTERVAL || 0) > 0) DashboardRefresh.fetchAndUpdate();
  else location.reload();
}

function controlPoele(action) {
  const endpoint = action === 'on' ? '/api/ha/turn_on' : '/api/ha/turn_off';
  return _controlDevice('poele', endpoint, action, 'Poêle', updatePoeleStatus, _refreshDashboard);
}

function controlClim(action) {
  const endpoint = action === 'on' ? '/api/ha/clim/turn_on' : '/api/ha/clim/turn_off';
  return _controlDevice('clim', endpoint, action, 'Clim', updateClimStatus, _refreshDashboard);
}

// Bascule clim → poêle pour une durée : le serveur décide des durées possibles et de la raison du blocage
let _poeleSwitchBusy = false;
let _poeleSwitchShown = null;  // dernier statut affiché : boutons recréés seulement s'il change (clic, focus)
let _poeleSwitchSeq = 0;       // ignore une réponse dépassée par une demande plus récente

function renderPoeleSwitch(s) {
  const key = JSON.stringify(s);
  if (_poeleSwitchBusy || key === _poeleSwitchShown) return;
  _poeleSwitchShown = key;
  document.querySelectorAll('.poele-switch').forEach(box => {
    box.hidden = false;
    box.classList.toggle('is-forced', !!s.forced_until);
    box.querySelector('.poele-switch-label').textContent =
      s.forced_until ? `Poêle forcé jusqu'à ${s.forced_until}` : 'Basculer sur le poêle';
    const options = box.querySelector('.poele-switch-options');
    options.hidden = !!s.forced_until;
    options.replaceChildren(...s.options.map(o => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'poele-switch-option';
      btn.textContent = o.label;
      btn.disabled = !o.available;
      if (!o.available) btn.title = s.blocker || 'Au-delà de la fin de plage';
      btn.addEventListener('click', () => switchToPoele(o.duration));
      return btn;
    }));
    const reason = box.querySelector('.poele-switch-reason');
    reason.textContent = s.blocker || '';
    reason.hidden = !s.blocker || !!s.forced_until;
    box.querySelector('.poele-switch-cancel').hidden = !s.forced_until;
  });
}

async function updatePoeleSwitch() {
  if (!document.querySelector('.poele-switch')) return;
  const seq = ++_poeleSwitchSeq;
  try {
    const response = await fetch('/api/thermostat/poele-switch');
    const status = response.ok ? await response.json() : null;
    if (status && seq === _poeleSwitchSeq) renderPoeleSwitch(status);
  } catch (e) {
    console.warn('Erreur mise à jour bascule poêle:', e);
  }
}

async function switchToPoele(duration) {
  if (_poeleSwitchBusy) return;
  _poeleSwitchBusy = true;
  document.querySelectorAll('.poele-switch-option').forEach(b => { b.disabled = true; });
  try {
    await _controlDevice('poele', `/api/thermostat/poele-switch/${duration}`, 'on', 'Poêle', updatePoeleStatus, _refreshDashboard);
  } finally {
    _poeleSwitchBusy = false;
    _poeleSwitchShown = null;  // boutons désactivés au clic : à redessiner même si le statut n'a pas changé
    updatePoeleSwitch();
  }
}

async function cancelPoeleSwitch() {
  try {
    const response = await fetch('/api/thermostat/poele-switch', { method: 'DELETE' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    showToast('Retour au choix automatique', 'success');
  } catch (e) {
    showToast('Annulation impossible', 'error');
  }
  updatePoeleSwitch();
}

function controlRadiateur(entityId, action) {
  const endpoint = `/api/radiateurs/turn_${action}/${encodeURIComponent(entityId)}`;
  return _controlDevice(entityId, endpoint, action, 'Radiateur', () => updateRadiateurStatus(entityId));
}

function renderPoeleStatus(state) {
  setDeviceState('poele', state);
}

async function updatePoeleStatus() {
  try {
    const response = await fetch('/api/ha/state');
    renderPoeleStatus((await response.json()).state);
  } catch (e) {
    console.warn('Erreur mise à jour état poêle:', e);
  }
}

function renderClimStatus(state) {
  setDeviceState('clim', state);
}

async function updateClimStatus() {
  try {
    const response = await fetch('/api/ha/clim/state');
    renderClimStatus((await response.json()).state);
  } catch (e) {
    console.warn('Erreur mise à jour état clim:', e);
  }
}

// Radiateur : interrupteur allumé s'il est alimenté (Programmation, Manuel, prise allumée), même thermostat
// satisfait ; libellé = mode (Atlantic : auto = Programmation, heat = Manuel) et chauffe réelle si connue.
// Sèche-serviettes Serenis en « auto » sans preset « prog » : mode Auto intelligent, anormal (en rouge).
// r : {state, on (en chauffe), known (chauffe connue), managed_off (coupé par la règle jour rouge),
//      intelligent_auto (Serenis en mode Auto intelligent)}
function radiateurLabel(r) {
  if (r.state === 'off') return r.managed_off ? 'Coupé · jour rouge' : 'Éteint';
  const heating = r.known ? (r.on ? ' · chauffe' : ' · au repos') : '';
  const mode = r.intelligent_auto ? '⚠ Auto (hors programmation)' : { auto: 'Programmation', heat: 'Manuel' }[r.state];
  return mode ? mode + heating : 'Allumé';
}

function renderRadiateurStatus(entityId, r) {
  const known = r.state != null && !['unknown', 'unavailable'].includes(r.state);
  setDeviceState(entityId, r.state, { on: known && r.state !== 'off', label: radiateurLabel(r),
                                      manual: r.state === 'heat', alert: !!r.intelligent_auto,
                                      heating: known && r.known && r.on });
}

async function updateRadiateurStatus(entityId) {
  try {
    const response = await fetch('/api/radiateurs/status');
    const entity = (await response.json()).entities.find(e => e.entity_id === entityId);
    if (entity) renderRadiateurStatus(entityId, entity);
  } catch (e) {
    console.warn('Erreur mise à jour état radiateur:', e);
  }
}

// Interrupteur « Auto le week-end » (radiateur des combles) : sidebar et tiroir mobile restent synchronisés
async function setWeekendAuto(input) {
  const allowed = input.checked;
  const inputs = document.querySelectorAll('.weekend-toggle-input');
  inputs.forEach(i => { i.disabled = true; });
  try {
    const response = await fetch('/api/radiateurs/weekend', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ allowed }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    inputs.forEach(i => { i.checked = data.allowed; });
    showToast(data.allowed ? 'Gestion automatique autorisée le week-end' : 'Pas de rallumage automatique le week-end', 'success');
  } catch (e) {
    inputs.forEach(i => { i.checked = !allowed; });
    showToast(`Réglage non enregistré : ${e.message}`, 'error');
  } finally {
    inputs.forEach(i => { i.disabled = false; });
  }
}

// Card « Remplissage du poêle » : heures de chauffe depuis le dernier plein + débit réel mesuré
const _fmtH = h => h.toLocaleString('fr-FR', { maximumFractionDigits: 1 });

function _refillMeasureHtml(p) {
  if (!p.measuring) {
    return '<span>Mesure du débit réel : démarre au prochain clic « Trémie remplie ».</span>';
  }
  const since = `${_fmtH(p.refill_hours)} h de chauffe depuis le dernier plein`;
  const e = p.estimate;
  if (!e) {
    return `<span>Mesure du débit réel : <strong>${p.refills_count}/${p.min_cycles}</strong> remplissages · ${since}</span>`;
  }
  const differs = Math.abs(e.hours_per_bag - p.cycle_hours) >= 0.1;
  return `<span>Réel mesuré : <strong>${_fmtH(e.hours_per_bag)} h/sac</strong> (${e.kg_per_hour.toLocaleString('fr-FR')} kg/h)
      sur ${e.cycles} remplissages · ${_fmtH(e.min_hours_per_bag)}–${_fmtH(e.max_hours_per_bag)} h</span>`
    + (differs ? `<button type="button" class="btn-thresholds btn-thresholds-save" onclick="applyPelletEstimate(${e.hours_per_bag})">Appliquer ${_fmtH(e.hours_per_bag)} h</button>` : '');
}

// ── Flux d'énergie (accueil) : sources → appareils → maison ──
// Coût horaire (€/h) au-delà duquel le flux est à son maximum (radiateur 2 kW un jour rouge en HP ≈ 1,46 €/h)
const FLOW_COST_MAX = 1.5;
const FLOW_TEMPO = { BLUE: ['bleu', '#2b8cff'], WHITE: ['blanc', '#f8fafc'], RED: ['rouge', '#ff3b3b'], UNKNOWN: ['inconnu', '#94a3b8'] };

function flowEur(v) {
  return v.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' €';
}

function flowDuration(iso) {
  if (!iso) return '';
  const minutes = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, '0')}`;
}

function renderHeatingFlow(f) {
  const card = document.getElementById('flow-card');
  if (!card || !f) return;
  // Deux schémas (large / mobile) : textes et nœuds ciblés par attribut
  const setText = (key, text) => card.querySelectorAll(`[data-text="${key}"]`).forEach(el => { el.textContent = text; });
  const setLine = (key, text) => card.querySelectorAll(`[data-line="${key}"]`).forEach(el => { el.textContent = text; });
  const idle = (key, value) => card.querySelectorAll(`[data-node="${key}"]`).forEach(el => el.classList.toggle('idle', value));
  const [tname, tcolor] = FLOW_TEMPO[f.tempo.color] || FLOW_TEMPO.UNKNOWN;
  const p = f.poele, c = f.clim, r = f.radiateurs;
  const radiators = r.items || [];
  const perHour = v => `${flowEur(v)}/h`;

  // État de chaque appareil en deux lignes : situation, puis détail (coût, trémie, motif)
  const devices = {
    poele: { on: p.on, lines: !p.known ? ['état inconnu', '']
      : p.on ? [flowDuration(p.since) || 'en chauffe', perHour(p.cost_per_hour)] : ['éteint', `trémie ~${p.hopper_left} %`] },
    clim: { on: c.on, lines: !c.known ? ['état inconnu', '']
      : c.on ? [flowDuration(c.since) || 'en chauffe', perHour(c.cost_per_hour)] : (c.excluded ? ['exclue', 'jour rouge'] : ['arrêtée', '']) },
  };
  const kwh = v => `${v.toLocaleString('fr-FR', { maximumFractionDigits: 1 })} kWh auj.`;
  const radLines = rad => !rad.known ? ['état inconnu', '']
    : rad.on ? ['en chauffe', perHour(rad.cost_per_hour)]
    : rad.cut ? ['coupé', 'jour rouge']
    : [rad.off ? 'éteint' : 'au repos', rad.today_kwh ? kwh(rad.today_kwh) : ''];
  // Dépense du jour de chaque radiateur, « ~ » quand elle est estimée (pas de compteur)
  const radEur = (v, estimated) => `${estimated ? '~' : ''}${flowEur(v)} auj.`;
  if (r.grouped) {
    // Trop de radiateurs pour un nœud chacun : un nœud commun, qui déplie le détail sous le schéma
    const todayKwh = radiators.reduce((sum, rad) => sum + (rad.today_kwh || 0), 0);
    devices['radi-all'] = { on: r.on > 0, lines: r.on > 0
      ? [`${r.on}/${r.count} en chauffe`, perHour(r.cost_per_hour)]
      : (r.cut ? ['coupés', 'jour rouge'] : ['au repos', todayKwh ? kwh(todayKwh) : '']) };
    setText('radi-all-eur', radEur(radiators.reduce((sum, rad) => sum + (rad.today_cost || 0), 0),
      radiators.some(rad => !rad.metered)));
    renderRadiatorPanel(card, radiators, radLines, radEur);
    setText('radi-summary', `${r.on}/${r.count} en chauffe`);
  } else {
    radiators.forEach((rad, i) => {
      devices['radi-' + i] = { on: rad.on, lines: radLines(rad) };
      setText(`radi-${i}-eur`, radEur(rad.today_cost || 0, !rad.metered));
    });
  }
  const anyElec = c.on || radiators.some(rad => rad.on);
  const anyOn = Object.values(devices).some(d => d.on);

  card.querySelectorAll('.flow-pulse').forEach(el => el.classList.toggle('live', !!devices[el.dataset.link]?.on));
  // Flux proportionnel à la dépense : plus l'appareil coûte à l'heure, plus ses impulsions sont rapides et épaisses
  const costOf = { poele: p.cost_per_hour, clim: c.cost_per_hour, 'radi-all': r.cost_per_hour };
  radiators.forEach((rad, i) => { costOf['radi-' + i] = rad.cost_per_hour; });
  card.querySelectorAll('.flow-pulse').forEach(el => {
    const k = Math.sqrt(Math.min(costOf[el.dataset.link] || 0, FLOW_COST_MAX) / FLOW_COST_MAX);
    el.style.setProperty('--flow-speed', `${(1.7 - k * 1.3).toFixed(2)}s`);
    el.style.setProperty('--flow-w', (2.5 + k * 3.5).toFixed(1));
  });
  card.querySelectorAll('.flow-elec').forEach(el => el.setAttribute('stroke', tcolor));
  idle('gr', !p.on);
  idle('el', !anyElec);
  Object.entries(devices).forEach(([key, d]) => {
    idle(key, !d.on);
    setText(key, d.lines.filter(Boolean).join(' · '));
    setLine(key + '-a', d.lines[0]);
    setLine(key + '-b', d.lines[1]);
  });

  setText('gr', f.pellet_price != null ? `${flowEur(f.pellet_price)}/kg` : '');
  setText('el', `Tempo ${tname} · ${f.tempo.period}`);

  const fmtDeg = v => v.toLocaleString('fr-FR', { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + ' °C';
  setText('in', f.indoor != null ? fmtDeg(f.indoor) : '—');
  const [lo, hi] = f.comfort || [];
  const fmtShort = v => v.toLocaleString('fr-FR', { maximumFractionDigits: 1 });
  setText('comfort', lo != null && hi != null ? `confort ${fmtShort(lo)}–${fmtShort(hi)} °C` : '');
  // Maison teintée selon la plage de confort (froid / confort / trop chaud), halo d'autant plus grand que la
  // puissance qui chauffe est forte
  card.dataset.house = f.indoor == null || lo == null || hi == null ? ''
    : f.indoor < lo ? 'cold' : f.indoor > hi ? 'hot' : 'comfort';
  const glow = 0.8 + 0.55 * Math.sqrt(Math.min(f.cost_per_hour || 0, FLOW_COST_MAX) / FLOW_COST_MAX);
  card.querySelectorAll('.flow-glow').forEach(el => {
    el.style.opacity = anyOn ? 1 : 0.12;
    el.style.transform = `scale(${anyOn ? glow.toFixed(2) : 0.8})`;
  });
  // Électricité à la couleur Tempo (atténuée en heures creuses), qui respire en rouge les jours rouges en HP
  card.style.setProperty('--tempo-c', tcolor);
  card.dataset.tempo = f.tempo.color;
  card.dataset.period = f.tempo.period;

  renderFlowRibbon(card, f);
  card._flow = f;
  initFlowTips(card);
  refreshFlowTip(card);

  const eur = document.getElementById('ft-eur');
  if (eur) eur.textContent = flowEur(f.cost_per_hour);
  flowCounter.sync(f);

  card.classList.remove('flow-poele', 'flow-clim', 'flow-radi');
  const main = p.on ? 'poele' : c.on ? 'clim' : radiators.some(rad => rad.on) ? 'radi' : null;
  if (main) card.classList.add('flow-' + main);
}

// Ruban de la journée : une piste par appareil (poêle, clim, radiateurs), segments de 10 min en chauffe,
// fond bleuté en heures creuses, partie à venir estompée, repère « maintenant ». Animé au premier affichage.
// Plusieurs radiateurs : la piste commune se déplie (clic) en une piste par radiateur.
function renderFlowRibbon(card, f) {
  const box = card.querySelector('#flow-ribbon');
  if (!box) return;
  const timeline = f.timeline || [];
  const radiators = f.radiateurs.items || [];
  const lanes = [{ bit: 1, name: 'Poêle', color: '#fb923c' }];
  if (f.clim.configured) lanes.push({ bit: 2, name: 'Clim', color: '#60a5fa' });
  if (f.radiateurs.count) lanes.push({ bit: 4, name: 'Radiateurs', color: '#f472b6', expand: radiators.length > 1 });
  if (!timeline.length) { box.hidden = true; return; }
  box.hidden = false;
  if (!box._bound) {
    box._bound = true;
    box.addEventListener('click', e => {
      if (!e.target.closest('[data-rb-toggle]')) return;
      box.dataset.radiOpen = box.dataset.radiOpen === '1' ? '' : '1';
      if (card._flow) renderFlowRibbon(card, card._flow);
    });
  }
  const open = box.dataset.radiOpen === '1';
  const now = new Date();
  const nowMin = now.getHours() * 60 + now.getMinutes();
  const [hpStart, hpEnd] = f.hp || [6, 22];
  const fmtMin = m => m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')}`;
  const summary = [];
  // Lectures consécutives (minutes du jour) fusionnées en segments [début, fin)
  const segsOf = minutes => {
    const segs = [];
    minutes.forEach(m => {
      const last = segs[segs.length - 1];
      if (last && m - last[1] <= 2) last[1] = Math.min(m + 10, 1440); else segs.push([m, Math.min(m + 10, 1440)]);
    });
    return segs;
  };
  const row = (minutes, color, sub) => {
    const segs = segsOf(minutes);
    const total = segs.reduce((sum, [a, b]) => sum + b - a, 0);
    const rects = segs.map(([a, b]) => `<rect class="rb-on" x="${a}" width="${b - a}" height="10" fill="${color}"/>`).join('');
    return { total, svg: `<svg class="flow-ribbon-lane${sub ? ' is-sub' : ''}" viewBox="0 0 1440 10" preserveAspectRatio="none" aria-hidden="true">
      <rect class="rb-bg" width="1440" height="10"/>
      <rect class="rb-hc" width="${hpStart * 60}" height="10"/><rect class="rb-hc" x="${hpEnd * 60}" width="${1440 - hpEnd * 60}" height="10"/>
      ${rects}<rect class="rb-future" x="${nowMin}" width="${1440 - nowMin}" height="10"/></svg>` };
  };
  const lbls = [], tracks = [];
  lanes.forEach(lane => {
    const { total, svg } = row(timeline.filter(([, mask]) => mask & lane.bit).map(([m]) => m), lane.color);
    if (total) summary.push(`${lane.name.toLowerCase()} ${fmtMin(total)}`);
    const inner = `<i style="background:${lane.color}"></i>${lane.name}${total ? `<small>${fmtMin(total)}</small>` : ''}`;
    if (!lane.expand) {
      lbls.push(`<span>${inner}</span>`);
      tracks.push(svg);
      return;
    }
    lbls.push(`<button type="button" class="flow-ribbon-toggle" data-rb-toggle aria-expanded="${open}"
      aria-label="${open ? 'Masquer' : 'Afficher'} la piste de chaque radiateur">${inner}<b class="flow-chevron">▾</b></button>`);
    tracks.push(svg.replace('<svg class="flow-ribbon-lane', '<svg data-rb-toggle class="flow-ribbon-lane is-toggle'));
    if (!open) return;
    radiators.forEach(rad => {
      const sub = row(rad.timeline || [], lane.color, true);
      lbls.push(`<span class="is-sub">${escapeHtml(rad.name)}${sub.total ? `<small>${fmtMin(sub.total)}</small>` : ''}</span>`);
      tracks.push(sub.svg);
    });
  });
  const isNew = !box.dataset.drawn;
  box.dataset.drawn = '1';
  box.classList.toggle('is-new', isNew);
  box.setAttribute('aria-label', `Aujourd'hui : ${summary.join(', ') || 'aucun chauffage'}`);
  box.innerHTML = `<div class="flow-ribbon-grid">
      <div class="flow-ribbon-lbls">${lbls.join('')}</div>
      <div class="flow-ribbon-tracks">
        ${tracks.join('')}
        <span class="flow-ribbon-now" style="left:${(nowMin / 1440 * 100).toFixed(2)}%"></span>
        <div class="flow-ribbon-axis">${[0, 6, 12, 18, 24].map(h => `<span style="left:${h / 24 * 100}%">${h} h</span>`).join('')}</div>
      </div>
    </div>`;
  if (isNew) setTimeout(() => box.classList.remove('is-new'), 1500);
}

// Infobulles des appareils (survol, toucher, focus clavier) : état, depuis quand, coût du jour.
// Contenu recalculé à chaque rafraîchissement tant qu'elle est ouverte.
function flowTipContent(f, key) {
  const fmtTime = iso => new Date(iso).toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
  const perHour = v => `${flowEur(v)}/h`;
  const dev = (name, d, extra = []) => [name,
    !d.known ? 'État inconnu'
      : d.on ? `En chauffe${d.since ? ` depuis ${fmtTime(d.since)} (${flowDuration(d.since)})` : ''} · ${perHour(d.cost_per_hour)}`
      : 'À l\'arrêt',
    ...extra, `Aujourd'hui : ${flowEur(d.today_cost || 0)}`];
  if (key === 'poele') return dev('Poêle', f.poele, f.poele.on ? [] : [`Trémie ~${f.poele.hopper_left} %`]);
  if (key === 'clim') return dev('Clim', f.clim, f.clim.setpoint != null ? [`Consigne ${f.clim.setpoint} °C`] : []);
  const rad = key.startsWith('radi-') ? (f.radiateurs.items || [])[Number(key.slice(5))] : null;
  if (!rad) return null;
  const kwh = (rad.today_kwh || 0).toLocaleString('fr-FR', { maximumFractionDigits: 1 });
  return [rad.name,
    !rad.known ? 'État inconnu' : rad.on ? `En chauffe · ${perHour(rad.cost_per_hour)}`
      : rad.cut ? 'Coupé (jour rouge)' : rad.off ? 'Éteint' : 'Au repos (thermostat satisfait)',
    `Aujourd'hui : ${kwh} kWh · ${flowEur(rad.today_cost || 0)}${rad.metered ? '' : ' (estimé)'}`,
    ...(rad.program ? ['Cliquer pour voir sa programmation'] : [])];
}

function showFlowTip(card, node) {
  const tip = card.querySelector('#flow-tip');
  const lines = card._flow && flowTipContent(card._flow, node.dataset.tip);
  if (!tip || !lines) return;
  tip.innerHTML = `<strong>${escapeHtml(lines[0])}</strong>` + lines.slice(1).map(l => `<span>${escapeHtml(l)}</span>`).join('');
  tip.dataset.key = node.dataset.tip;
  tip.hidden = false;
  const c = card.getBoundingClientRect();
  const n = (node.querySelector('circle') || node).getBoundingClientRect();
  const half = tip.offsetWidth / 2;
  const x = Math.min(Math.max(n.left + n.width / 2 - c.left, half + 8), c.width - half - 8);
  tip.style.left = `${x}px`;
  tip.style.top = `${n.top - c.top}px`;
  tip._node = node;
  requestAnimationFrame(() => tip.classList.add('is-shown'));
}

function hideFlowTip(card) {
  const tip = card.querySelector('#flow-tip');
  if (!tip || tip.hidden) return;
  tip.classList.remove('is-shown');
  tip.hidden = true;
  tip._node = null;
}

function refreshFlowTip(card) {
  const tip = card.querySelector('#flow-tip');
  if (tip && !tip.hidden && tip._node) showFlowTip(card, tip._node);
}

function initFlowTips(card) {
  if (card.dataset.tips) return;
  card.dataset.tips = '1';
  card.querySelectorAll('[data-tip]').forEach(node => {
    node.addEventListener('pointerenter', e => { if (e.pointerType === 'mouse') showFlowTip(card, node); });
    node.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse') hideFlowTip(card); });
    // Focus clavier seulement : le focus donné par un clic ou un toucher est géré par click
    node.addEventListener('pointerdown', () => { node._pointer = true; });
    node.addEventListener('focus', () => { if (!node._pointer) showFlowTip(card, node); });
    node.addEventListener('keydown', e => { if (e.key === 'Enter') node.click(); });
    node.addEventListener('blur', () => { node._pointer = false; hideFlowTip(card); });
    // Toucher : ouvre / referme (à la souris, le survol suffit)
    node.addEventListener('click', e => {
      e.stopPropagation();
      node._pointer = false;
      // Radiateur Atlantic : sa programmation
      const key = node.dataset.tip;
      const rad = key.startsWith('radi-') ? (card._flow?.radiateurs.items || [])[Number(key.slice(5))] : null;
      if (rad?.program) { openRadiatorProgram(card, rad); return; }
      if (e.pointerType === 'mouse') return;
      const tip = card.querySelector('#flow-tip');
      if (tip && !tip.hidden && tip._node === node) hideFlowTip(card); else showFlowTip(card, node);
    });
  });
  document.addEventListener('click', () => hideFlowTip(card));
  document.addEventListener('keydown', e => { if (e.key === 'Escape') hideFlowTip(card); });
  window.addEventListener('scroll', () => hideFlowTip(card), { passive: true });
}

// Détail des radiateurs regroupés : une pastille par radiateur (icône, nom, état), en chauffe en couleur
function renderRadiatorPanel(card, radiators, radLines, radEur) {
  const list = card.querySelector('#flow-radi-list');
  if (!list) return;
  // Barre : kWh du jour rapportés au plus gros consommateur
  const maxKwh = Math.max(0, ...radiators.map(rad => rad.today_kwh || 0));
  list.innerHTML = radiators.map((rad, i) => {
    const [a, b] = radLines(rad);
    const share = maxKwh ? Math.round((rad.today_kwh || 0) / maxKwh * 100) : 0;
    const prog = rad.program ? ` has-prog" role="button" tabindex="0" data-prog="${i}" aria-label="Programmation de ${escapeHtml(rad.name)}` : '';
    return `<li class="flow-radi-item${rad.on ? ' is-on' : ''}${prog}" style="--i:${i}">
      <span class="flow-radi-ic">${icon('heater')}</span>
      <span class="flow-radi-txt"><strong title="${escapeHtml(rad.name)}">${escapeHtml(rad.name)}</strong>
        <small>${escapeHtml([a, b, radEur(rad.today_cost || 0, !rad.metered)].filter(Boolean).join(' · '))}</small>
        ${maxKwh ? `<span class="flow-radi-bar" title="${share} % du plus gros consommateur aujourd'hui"><i style="width:${share}%"></i></span>` : ''}</span>
    </li>`;
  }).join('');
  initRadiatorToggle(card);
  if (!list.dataset.prog) {
    list.dataset.prog = '1';
    const open = e => {
      const item = e.target.closest('[data-prog]');
      const rad = item && (card._flow?.radiateurs.items || [])[Number(item.dataset.prog)];
      if (rad?.program) openRadiatorProgram(card, rad);
    };
    list.addEventListener('click', open);
    list.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(e); } });
  }
}

// Programmation hebdomadaire d'un radiateur Atlantic (lue sur l'appareil) : créneaux Confort de chaque jour,
// Éco le reste du temps, jour en cours mis en avant avec le repère « maintenant ».
const PROG_DAYS = ['Lun', 'Mar', 'Mer', 'Jeu', 'Ven', 'Sam', 'Dim'];
const progMin = hhmm => { const [h, m] = hhmm.split(':').map(Number); return h * 60 + m; };

function radiatorProgramNow(prog, now = new Date()) {
  const day = (now.getDay() + 6) % 7;
  const nowMin = now.getHours() * 60 + now.getMinutes();
  const fmt = hhmm => hhmm === '24:00' ? 'minuit' : hhmm.replace(':', ' h ');
  const slots = prog.days[day] || [];
  const current = slots.find(([a, b]) => progMin(a) <= nowMin && nowMin < progMin(b));
  if (current) return { comfort: true, until: fmt(current[1]) };
  const next = slots.find(([a]) => progMin(a) > nowMin);
  if (next) return { comfort: false, until: fmt(next[0]) };
  for (let i = 1; i <= 7; i++) {
    const first = (prog.days[(day + i) % 7] || [])[0];
    if (first) return { comfort: false, until: `${i === 1 ? 'demain' : PROG_DAYS[(day + i) % 7].toLowerCase()} ${fmt(first[0])}` };
  }
  return { comfort: false, until: null };
}

function openRadiatorProgram(card, rad) {
  const dlg = card.querySelector('#radi-prog');
  const prog = rad.program;
  if (!dlg || !prog) return;
  hideFlowTip(card);
  const deg = v => v == null ? '' : v.toLocaleString('fr-FR', { maximumFractionDigits: 1 }) + ' °C';
  const now = new Date();
  const today = (now.getDay() + 6) % 7;
  const nowMin = now.getHours() * 60 + now.getMinutes();
  const at = radiatorProgramNow(prog, now);
  const slotNow = `${at.comfort ? 'Confort' : 'Éco'} (${deg(at.comfort ? prog.comfort : prog.eco)})${at.until ? ` jusqu'à ${at.until}` : ''}`;
  const mode = rad.cut ? 'Coupé par l\'appli (jour rouge) · reprise en programmation'
    : rad.mode === 'heat' ? 'Mode manuel : la programmation ne s\'applique pas'
    : rad.mode === 'off' ? 'Éteint'
    : `Programmation · maintenant ${slotNow}`;
  dlg.querySelector('#radi-prog-title span').textContent = rad.name;
  dlg.querySelector('#radi-prog-sub').textContent = mode;
  dlg.querySelector('[data-prog="comfort"]').textContent = deg(prog.comfort);
  dlg.querySelector('[data-prog="eco"]').textContent = deg(prog.eco);
  const rows = prog.days.map((slots, i) => {
    const label = slots.length ? slots.map(([a, b]) => `${a}–${b}`).join(', ') : 'Éco toute la journée';
    const rects = slots.map(([a, b]) => `<rect class="rp-comfort" x="${progMin(a)}" width="${progMin(b) - progMin(a)}" height="14"/>`).join('');
    return `<div class="radi-prog-row${i === today ? ' is-today' : ''}">
      <span class="radi-prog-day">${PROG_DAYS[i]}</span>
      <span class="radi-prog-track">
        <svg viewBox="0 0 1440 14" preserveAspectRatio="none" role="img" aria-label="${PROG_DAYS[i]} : Confort ${escapeHtml(label)}">
          <rect class="rp-eco" width="1440" height="14"/>${rects}</svg>
        ${i === today ? `<span class="radi-prog-now" style="left:${(nowMin / 1440 * 100).toFixed(2)}%"></span>` : ''}
      </span>
    </div>`;
  }).join('');
  dlg.querySelector('#radi-prog-week').innerHTML = rows + `<div class="radi-prog-row"><span></span>
    <div class="flow-ribbon-axis">${[0, 6, 12, 18, 24].map(h => `<span style="left:${h / 24 * 100}%">${h} h</span>`).join('')}</div></div>`;
  if (!dlg.dataset.init) {
    dlg.dataset.init = '1';
    dlg.querySelector('[data-prog-close]').addEventListener('click', () => dlg.close());
    // Clic sur le fond (hors de la boîte) : fermeture
    dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); });
  }
  if (!dlg.open) dlg.showModal();
}

// Ouverture / fermeture du détail : nœud « Radiateurs » (clic, Entrée, Espace) et bouton ✕ ; posé une seule fois.
// Le panneau se déroule (transition de hauteur en CSS) ; à l'ouverture seulement, les pastilles arrivent en cascade
// (classe is-entering retirée ensuite, pour ne pas rejouer l'animation à chaque rafraîchissement).
function initRadiatorToggle(card) {
  if (card.dataset.radiToggle) return;
  card.dataset.radiToggle = '1';
  const panel = card.querySelector('#flow-radi-panel');
  const toggles = card.querySelectorAll('.flow-toggle');
  let enterTimer = null;
  const setOpen = open => {
    panel.classList.toggle('is-open', open);
    panel.inert = !open;
    card.classList.toggle('radi-open', open);
    card.querySelectorAll('.flow-chevron').forEach(c => { c.textContent = open ? '▴' : '▾'; });
    clearTimeout(enterTimer);
    panel.classList.toggle('is-entering', open);
    if (open) {
      enterTimer = setTimeout(() => panel.classList.remove('is-entering'), 900);
      // Sur mobile, le panneau peut s'ouvrir sous la ligne de flottaison : on l'amène en vue
      setTimeout(() => {
        const box = panel.getBoundingClientRect();
        if (box.bottom > window.innerHeight) {
          const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
          panel.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'nearest' });
        }
      }, 320);
    }
    toggles.forEach(t => {
      t.setAttribute('aria-expanded', String(open));
      t.setAttribute('aria-label', `${open ? 'Masquer' : 'Afficher'} le détail des radiateurs`);
      // Retour visuel du toucher : le nœud « rebondit »
      t.classList.remove('is-pressed');
      void t.getBoundingClientRect();
      t.classList.add('is-pressed');
    });
  };
  const isOpen = () => panel.classList.contains('is-open');
  toggles.forEach(t => {
    t.addEventListener('click', () => setOpen(!isOpen()));
    t.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setOpen(!isOpen()); }
    });
    t.addEventListener('animationend', () => t.classList.remove('is-pressed'));
  });
  card.querySelector('.flow-radi-close')?.addEventListener('click', () => setOpen(false));
}

// Compteur « dépensés depuis minuit » : coût du serveur + coût horaire en cours depuis son horodatage.
// Ne recule jamais dans la journée (le serveur compte par pas de 10 min), repart de zéro au changement de jour.
// Le coût horaire en cours n'est qu'une estimation (radiateurs à pleine puissance, appareil allumé entre deux
// relevés) : plutôt que de se figer quand il a pris de l'avance sur le serveur, le compteur ralentit et
// résorbe l'écart en douceur.
const FLOW_COUNTER_CATCHUP_H = 5 / 60;   // écart avec le serveur résorbé en ~5 min
const FLOW_COUNTER_MIN_PACE = 0.25;      // en avance, on avance encore au quart du coût horaire
const FLOW_COUNTER_SNAP = 0.05;          // en retard de plus de 5 centimes (chargement, rattrapage) : saut direct
const flowCounter = {
  base: 0, asOf: null, perHour: 0, shown: 0, day: null, timer: null, euros: null, last: null,

  sync(f) {
    this.base = f.today_cost || 0;
    this.asOf = f.today_cost_as_of ? new Date(f.today_cost_as_of).getTime() : Date.now();
    this.perHour = f.cost_per_hour || 0;
    const el = document.getElementById('ft-today-odo');
    if (el) el.classList.toggle('is-live', this.perHour > 0);
    this.tick();
    if (!this.timer) {
      const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      this.timer = setInterval(() => this.tick(), reduce ? 5000 : 250);
    }
  },

  tick() {
    const now = Date.now();
    const day = new Date(now).toDateString();
    if (day !== this.day) { this.day = day; this.shown = 0; this.euros = null; this.last = null; }
    // asOf est en général dans le futur (la dernière lecture compte d'avance ses 10 min) : on retire la part
    // pas encore écoulée, puis on avance au coût horaire en cours une fois asOf dépassé
    const target = Math.max(this.base + (now - this.asOf) / 3600000 * this.perHour, 0);
    const drift = target - this.shown;
    if (this.last == null || drift > FLOW_COUNTER_SNAP) {
      this.shown = Math.max(this.shown, target);
    } else {
      const dtH = Math.max(now - this.last, 0) / 3600000;
      const step = this.perHour * dtH + drift * Math.min(1, dtH / FLOW_COUNTER_CATCHUP_H);
      this.shown += Math.max(step, this.perHour * FLOW_COUNTER_MIN_PACE * dtH);
    }
    this.last = now;
    const el = document.getElementById('ft-today-odo');
    renderOdometer(el, this.shown);
    // Éclat à chaque euro franchi (pas au chargement de la page)
    const euros = Math.floor(this.shown);
    if (el && this.euros != null && euros > this.euros) {
      el.classList.remove('odo-flash');
      void el.offsetWidth;
      el.classList.add('odo-flash');
    }
    this.euros = euros;
  },
};

// Montant en euros avec 4 décimales, les 2 dernières en petit ; chaque chiffre roule vers sa nouvelle valeur
function renderOdometer(el, value) {
  if (!el) return;
  const text = value.toLocaleString('fr-FR', { minimumFractionDigits: 4, maximumFractionDigits: 4 });
  if (el.dataset.layout !== String(text.length)) {
    el.dataset.layout = String(text.length);
    let html = '';
    [...text].forEach((ch, i) => {
      const fine = i >= text.length - 2;
      const cell = /\d/.test(ch)
        ? `<span class="odo-d"><span class="odo-col">${'0123456789'.split('').map(d => `<span>${d}</span>`).join('')}</span></span>`
        : `<span class="odo-sep">${ch}</span>`;
      html += fine ? `<span class="odo-fine">${cell}</span>` : cell;
    });
    el.innerHTML = html + '<span class="odo-sep">&nbsp;€</span>';
  }
  const cols = el.querySelectorAll('.odo-col');
  let k = 0;
  [...text].forEach(ch => {
    if (/\d/.test(ch)) cols[k++].style.transform = `translateY(-${Number(ch) * 1.15}em)`;
  });
  el.setAttribute('aria-label', `${value.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} € dépensés depuis minuit`);
}

document.addEventListener('DOMContentLoaded', () => {
  const card = document.getElementById('flow-card');
  if (card && card.dataset.flow) {
    try { renderHeatingFlow(JSON.parse(card.dataset.flow)); } catch (e) { /* carte laissée vide */ }
  }
});

function renderPelletRefill(p) {
  const card = document.getElementById('refill-card');
  if (!card || !p) return;
  const level = p.minutes >= p.alert_hours * 60 ? 'due' : p.percent >= 75 ? 'soon' : 'ok';
  card.classList.remove('refill-ok', 'refill-soon', 'refill-due');
  card.classList.add(`refill-${level}`);
  const hoursEl = card.querySelector('[data-value="refill-hours"]');
  if (hoursEl) hoursEl.textContent = `${Math.floor(p.minutes / 60)} h ${String(p.minutes % 60).padStart(2, '0')}`;
  const cycleEl = hoursEl?.nextElementSibling;
  if (cycleEl) cycleEl.textContent = `/ ${Math.round(p.cycle_hours)} h de chauffe`;
  const fill = card.querySelector('.refill-fill');
  if (fill) fill.style.width = `${p.percent}%`;
  const mark = card.querySelector('.refill-mark');
  if (mark && p.cycle_hours) mark.style.left = `${p.alert_hours / p.cycle_hours * 100}%`;
  const bar = card.querySelector('.refill-bar');
  if (bar) { bar.setAttribute('aria-valuenow', p.hours); bar.setAttribute('aria-valuemax', p.cycle_hours); }
  const note = card.querySelector('[data-value="refill-note"]');
  if (note) note.textContent = `Alerte à ${Math.round(p.alert_hours)} h · jauge bloquée à 100 % jusqu'au remplissage`;
  const measure = card.querySelector('[data-value="refill-measure"]');
  if (measure) measure.innerHTML = _refillMeasureHtml(p);
}

// Allumages du poêle (card Thermostat) : chiffres clés + histogramme des 7 derniers jours, seuil d'alerte en pointillé
function _ignitionsChartHtml(days, threshold) {
  const top = Math.max(threshold + 1, ...days.map(d => d.ignitions ?? 0));
  const pct = v => `${v / top * 100}%`;
  const fmtDay = (iso, opts) => new Date(`${iso}T00:00:00`).toLocaleDateString('fr-FR', opts);
  const last = days.length - 1;
  const bars = days.map((d, i) => {
    const n = d.ignitions;
    const tip = `${fmtDay(d.date, { weekday: 'long', day: 'numeric', month: 'long' })} : `
      + (n === null ? 'pas de relevé' : `${n} allumage${n > 1 ? 's' : ''}`);
    const cls = ['ign-col', i === last ? 'is-today' : '', n !== null && n >= threshold ? 'is-high' : ''].join(' ');
    return `<div class="${cls}" title="${tip}" tabindex="0" aria-label="${tip}">
        ${n ? `<span class="ign-bar" style="height:${pct(n)}"></span>` : ''}
        <span class="ign-val" style="bottom:${pct(n ?? 0)}">${n ?? '–'}</span></div>`;
  }).join('');
  const labels = days.map((d, i) => `<span class="${i === last ? 'is-today' : ''}">${
    i === last ? 'auj.' : fmtDay(d.date, { weekday: 'short' }).replace('.', '')}</span>`).join('');
  return `<div class="ign-chart">
      <div class="ign-plot">
        <div class="ign-threshold" style="bottom:${pct(threshold)}"><span>${threshold}</span></div>
        ${bars}
      </div>
      <div class="ign-days" aria-hidden="true">${labels}</div>
    </div>`;
}

function renderIgnitions(st) {
  const el = document.querySelector('[data-value="ignitions"]');
  if (!el || !st) return;
  const kpis = [`<span class="${st.today >= st.alert_threshold ? 'ignitions-high' : ''}"><strong>${st.today}</strong> aujourd'hui</span>`];
  if (st.avg_per_day_7d !== null) kpis.push(`<span><strong>${_fmtH(st.avg_per_day_7d)}</strong>/jour (7 j)</span>`);
  if (st.avg_cycle_minutes_7d !== null) {
    const m = st.avg_cycle_minutes_7d;
    kpis.push(`<span>cycle moyen <strong>${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')}</strong></span>`);
  }
  if (st.since) {
    const since = new Date(`${st.since}T00:00:00`).toLocaleDateString('fr-FR', { day: 'numeric', month: 'short' });
    kpis.push(`<span><strong>${st.season}</strong> depuis le ${since}</span>`);
  }
  el.innerHTML = `<p class="ignitions-title">Allumages du poêle</p>
    <p class="ignitions-kpis">${kpis.join('<span aria-hidden="true">·</span>')}</p>
    ${st.daily_7d?.length ? _ignitionsChartHtml(st.daily_7d, st.alert_threshold) : ''}`;
}

async function _postPellet(url, body, okMessage, errPrefix) {
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    renderPelletRefill(data);
    showToast(okMessage, 'success');
  } catch (e) {
    showToast(`${errPrefix} : ${e.message}`, 'error');
  }
}

async function resetPelletRefill() {
  const btn = document.getElementById('refill-reset');
  const checked = document.querySelector('input[name="refill-bags"]:checked');
  const bags = parseFloat(checked.value);
  const label = bags === 1 ? '1 sac' : `${checked.nextElementSibling.textContent} sac`;
  if (!confirm(`Trémie remplie avec ${label} ? Le compteur d'heures de chauffe repart de 0.`)) return;
  btn.disabled = true;
  await _postPellet('/api/poele/refill-reset', { bags }, 'Remplissage enregistré, compteur remis à 0', 'Remise à 0 impossible');
  btn.disabled = false;
  document.querySelector('input[name="refill-bags"][value="1"]').checked = true;
}

async function forgottenPelletRefill() {
  if (!confirm("Trémie remplie sans l'avoir déclarée ? Le compteur repart de 0 et la mesure du débit réel redémarre au prochain « Trémie remplie » (le plein en cours n'est pas compté).")) return;
  const btn = document.getElementById('refill-forgot');
  btn.disabled = true;
  await _postPellet('/api/poele/refill-forgotten', {}, 'Compteur remis à 0, plein non compté dans la mesure', 'Remise à 0 impossible');
  btn.disabled = false;
}

async function applyPelletEstimate(hours) {
  if (!confirm(`Utiliser ${_fmtH(hours)} h par sac ? Le seuil d'alerte, la consommation du poêle et le stock de /stock seront recalculés avec cette valeur.`)) return;
  await _postPellet('/api/poele/refill-apply', {}, `Durée par sac réglée sur ${_fmtH(hours)} h`, 'Réglage non appliqué');
}

// Position de chaque personne suivie (person HA) : maison, zone de proximité, absente
const PEOPLE_STATUS = {
  home:    { glyph: 'house',      label: 'à la maison', cls: 'person-home' },
  nearby:  { glyph: 'map-pin',    label: 'à proximité', cls: 'person-nearby' },
  away:    { glyph: 'car',        label: 'absent',      cls: 'person-away' },
  unknown: { glyph: 'circle-help', label: 'inconnu',    cls: 'person-unknown' },
};

function renderPeople(people) {
  const el = document.querySelector('[data-value="people"]');
  if (!el || !Array.isArray(people)) return;
  el.innerHTML = people.map(p => {
    const st = PEOPLE_STATUS[p.status] || PEOPLE_STATUS.unknown;
    const label = p.zone ? `${st.label} (${p.zone})` : st.label;
    return `<span class="person ${st.cls}">${icon(st.glyph)}<strong>${escapeHtml(p.name)}</strong> ${escapeHtml(label)}</span>`;
  }).join('');
}

document.addEventListener('DOMContentLoaded', () => {
  const people = document.querySelector('[data-value="people"]');
  if (people?.dataset.people) {
    try { renderPeople(JSON.parse(people.dataset.people)); } catch (e) { /* ligne vide */ }
  }
  const card = document.getElementById('refill-card');
  if (card?.dataset.pellet) {
    try { renderPelletRefill(JSON.parse(card.dataset.pellet)); } catch (e) { /* rendu serveur conservé */ }
  }
  const ign = document.querySelector('[data-value="ignitions"]');
  if (ign?.dataset.ignitions) {
    try { renderIgnitions(JSON.parse(ign.dataset.ignitions)); } catch (e) { /* ligne masquée */ }
  }
});

// Met à jour le panneau de contrôle (poêle, clim, radiateurs) depuis la réponse de /api/dashboard/refresh
function updateControlPanel(data) {
  if (data.poele_state != null) renderPoeleStatus(data.poele_state);
  if (data.clim_state != null) renderClimStatus(data.clim_state);
  (data.radiateurs || []).forEach(r => renderRadiateurStatus(r.entity_id, r));
  updatePoeleSwitch();
}

function showToast(message, type = 'info') {
  const toast = document.createElement('div');
  toast.textContent = message;

  const bgColor = type === 'success' ? '#22c55e' : type === 'error' ? '#ef4444' : '#3b82f6';
  const duration = type === 'error' ? 4000 : 3000;

  toast.style.cssText = `
    position: fixed;
    bottom: 2rem;
    right: 2rem;
    background: ${bgColor};
    color: white;
    padding: 1rem 1.5rem;
    border-radius: 8px;
    box-shadow: 0 4px 24px rgba(0,0,0,0.4);
    z-index: 9999;
    font-size: 0.95rem;
    font-weight: 500;
    animation: slideInUp 0.3s ease-out;
  `;

  document.body.appendChild(toast);
  if (type === 'success' || type === 'error') toastFx(toast, type === 'success');

  const removeToast = () => {
    toast.style.animation = 'slideOutDown 0.3s ease-out';
    setTimeout(() => toast.remove(), 300);
  };

  setTimeout(removeToast, duration);
}

// Toggle mobile control drawer
function toggleControlDrawer() {
  const drawer = document.getElementById('mobile-control-drawer');
  const overlay = document.getElementById('mobile-drawer-overlay');
  const fab = document.getElementById('mobile-fab');
  if (!drawer) return;

  const isOpen = drawer.classList.contains('open');
  drawer.classList.toggle('open', !isOpen);
  overlay.classList.toggle('open', !isOpen);
  fab.classList.toggle('open', !isOpen);
}

// Initialize control panel
(function initControlPanel() {
  const hasSidebar = document.querySelector('.sidebar-controls');
  const hasDrawer  = document.getElementById('mobile-control-drawer');
  if (!hasSidebar && !hasDrawer) return;

  // Avec le rafraîchissement AJAX, DashboardRefresh met déjà le panneau à jour (un seul appel serveur)
  if ((window.AJAX_REFRESH_INTERVAL || 0) > 0) return;

  async function pollAll() {
    if (document.hidden) return;
    try {
      const response = await fetch('/api/dashboard/refresh');
      if (response.ok) updateControlPanel(await response.json());
    } catch (e) {
      console.warn('Erreur mise à jour du panneau de contrôle:', e);
    }
  }

  pollAll();
  setInterval(pollAll, 15000);
})();

// Add CSS animation keyframes if not already present
if (!document.getElementById('control-panel-animations')) {
  const style = document.createElement('style');
  style.id = 'control-panel-animations';
  style.textContent = `
    @keyframes slideInUp {
      from {
        opacity: 0;
        transform: translateY(20px);
      }
      to {
        opacity: 1;
        transform: translateY(0);
      }
    }
    @keyframes slideOutDown {
      from {
        opacity: 1;
        transform: translateY(0);
      }
      to {
        opacity: 0;
        transform: translateY(20px);
      }
    }
  `;
  document.head.appendChild(style);
}

// Module de rafraîchissement AJAX du dashboard
const DashboardRefresh = {
  intervalSeconds: 15,
  timer: null,
  errorCount: 0,
  maxErrors: 3,
  lastUpdate: null,
  isPageVisible: true,
  backoffDelay: 5000, // Initial backoff 5s

  init() {
    this.lastUpdate = new Date();
    this.startPolling();
    this.setupVisibilityChange();
    this.updateTimeAgo();
    setInterval(() => this.updateTimeAgo(), 1000); // Mise à jour du "il y a Xs" chaque seconde
  },

  startPolling() {
    if (this.timer) return; // Déjà en cours

    this.timer = setInterval(() => {
      if (this.isPageVisible) {
        this.fetchAndUpdate();
      }
    }, this.intervalSeconds * 1000);

    // Premier appel immédiat (le panneau de contrôle n'a pas d'état initial rendu côté serveur)
    this.fetchAndUpdate();
  },

  stopPolling() {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
  },

  setupVisibilityChange() {
    document.addEventListener('visibilitychange', () => {
      this.isPageVisible = !document.hidden;

      if (this.isPageVisible) {
        console.log('[Dashboard] Page visible — reprise du polling');
        // Rafraîchir immédiatement au retour
        this.fetchAndUpdate();
      } else {
        console.log('[Dashboard] Page cachée — pause du polling');
      }
    });
  },

  async fetchAndUpdate() {
    try {
      const response = await fetch('/api/dashboard/refresh');

      if (response.status === 401) {
        // Session expirée — redirection vers login
        window.location.href = '/login';
        return;
      }

      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }

      const data = await response.json();

      // Mise à jour réussie — reset erreurs
      this.errorCount = 0;
      this.backoffDelay = 5000;
      this.hideErrorBanner();
      this.lastUpdate = new Date();

      // Mise à jour du DOM
      this.updateIndoorTemp(data.indoor);
      this.updateOutdoorTemp(data.outdoor);
      this.updateRecommendation(data.recommendation, data.tempo);
      this.updateThermostat(data.thermostat);
      this.updateRadiateurs(data.radiateurs);
      updateControlPanel(data);
      renderPelletRefill(data.pellet_refill);
      renderIgnitions(data.ignitions);
      if (data.thermostat) renderPeople(data.thermostat.people);
      renderHeatingFlow(data.heating_flow);
      this.updateTempo(data.tempo);
      this.updateTomorrow(data.tomorrow);
      this.updateTimestamp(data.timestamp);

      // Mise à jour du countdown banner
      if (window.updateCountdownFromDashboard) {
        window.updateCountdownFromDashboard(data);
      }

      console.log('[Dashboard] Rafraîchissement réussi');

    } catch (error) {
      console.error('[Dashboard] Erreur de rafraîchissement:', error);
      this.errorCount++;

      if (this.errorCount >= this.maxErrors) {
        // Afficher bannière d'erreur et proposer rechargement complet
        this.showErrorBanner();
        this.stopPolling();

        // Fallback : rechargement complet après 60s
        setTimeout(() => {
          console.log('[Dashboard] Fallback — rechargement complet');
          window.location.reload();
        }, 60000);
      } else {
        // Exponential backoff
        this.backoffDelay = Math.min(this.backoffDelay * 2, 20000);
        console.log(`[Dashboard] Retry dans ${this.backoffDelay / 1000}s (erreur ${this.errorCount}/${this.maxErrors})`);
      }
    }
  },

  updateIndoorTemp(indoor) {
    const gauge = document.getElementById('comfort-gauge');
    if (gauge && indoor) {
      const current = indoor.felt_temperature ?? indoor.temperature;
      gauge.dataset.current = current ?? '';
      renderComfortGauge();
    }
    const dial = document.getElementById('indoor-dial');
    if (dial && indoor) {
      dial.dataset.felt = indoor.felt_temperature ?? indoor.temperature ?? '';
      renderDial();
    }

    const card = document.querySelector('[data-refresh="indoor"]');
    if (!card || !indoor) return;

    const temp = indoor.temperature;
    const humidity = indoor.humidity;
    const felt = indoor.felt_temperature;

    if (temp !== null && temp !== undefined) {
      const tempEl = card.querySelector('[data-value="temperature"]');
      setAnimatedText(tempEl, `${temp.toFixed(1)} °C`);
    }

    if (humidity !== null && humidity !== undefined) {
      const humidityEl = card.querySelector('[data-value="humidity"]');
      if (humidityEl) humidityEl.innerHTML = `Humidité : <strong>${Math.round(humidity)} %</strong>`;
    }

    if (felt !== null && felt !== undefined) {
      const feltEl = card.querySelector('[data-value="felt"]');
      if (feltEl) feltEl.innerHTML = `Ressenti : <strong>${felt.toFixed(1)} °C</strong>`;
    }

    this.flashElement(card);
  },

  updateOutdoorTemp(outdoor) {
    const card = document.querySelector('[data-refresh="outdoor"]');
    if (!card || !outdoor) return;

    if (outdoor.temperature !== null && outdoor.temperature !== undefined) {
      const tempEl = card.querySelector('[data-value="temperature"]');
      setAnimatedText(tempEl, `${outdoor.temperature.toFixed(1)} °C`);
      card.classList.toggle('wx-frost', outdoor.temperature < 0);
    }

    if (outdoor.source) {
      const sourceEl = card.querySelector('[data-value="source"]');
      if (sourceEl) {
        const isReal = !!outdoor.measured;
        sourceEl.className = isReal ? 'source-badge source-real' : 'source-badge source-model';
        sourceEl.innerHTML = isReal
          ? `${icon('radio-tower')}${escapeHtml(outdoor.source)} — mesure de ${escapeHtml(outdoor.observed_at)}`
          : `${icon('globe')}${escapeHtml(outdoor.source)} — modèle (fallback)`;
      }
    }

    this.flashElement(card);
  },

  updateRecommendation(rec, tempo) {
    const card = document.querySelector('[data-refresh="recommendation"]');
    if (!card || !rec) return;

    // Mise à jour de l'icône
    const iconEl = card.querySelector('[data-value="icon"]');
    if (iconEl) {
      const icons = { clim: 'snowflake', poele: 'flame', none: 'moon' };
      iconEl.innerHTML = icon(icons[rec.system] || 'triangle-alert');
    }

    // Mise à jour du titre
    const titleEl = card.querySelector('[data-value="title"]');
    if (titleEl) titleEl.textContent = rec.title || '';

    // Mise à jour de l'explication
    const explanationEl = card.querySelector('[data-value="explanation"]');
    if (explanationEl) explanationEl.textContent = rec.explanation || '';

    // Mise à jour des économies
    const savingsEl = card.querySelector('[data-value="savings"]');
    if (savingsEl && rec.savings_per_hour > 0) {
      savingsEl.textContent = `Économie : ${rec.savings_per_hour.toFixed(3)} €/h`;
      savingsEl.style.display = '';
    } else if (savingsEl) {
      savingsEl.style.display = 'none';
    }

    // Mise à jour des classes CSS de la carte
    card.className = `card card-${rec.level}${rec.system === 'none' ? ' card-night' : ''} card-labeled`;

    this.markSystem(card, rec.system);
  },

  updateThermostat(thermostat) {
    const card = document.querySelector('[data-refresh="thermostat"]');
    if (!card || !thermostat) return;

    // Mise à jour badge Poêle
    // Carte teintée et « respirante » tant qu'un appareil tourne
    // Badges : état réel HA (« running »), l'état mémorisé peut être périmé
    const real = thermostat.running || {};
    const running = real.poele ? 'poele' : real.clim ? 'clim' : null;
    card.classList.toggle('thermo-running', !!running);
    card.classList.toggle('thermo-poele', running === 'poele');
    card.classList.toggle('thermo-clim', running === 'clim');
    updateAmbiance();

    const poeleBadgeEl = card.querySelector('[data-value="poele-badge"]');
    if (poeleBadgeEl) {
      const poeleOn = !!real.poele;
      if (poeleOn && poeleBadgeEl.className !== 'thermostat-badge-on') setTimeout(() => playOnce(poeleBadgeEl, 'badge-pop'));
      poeleBadgeEl.className = poeleOn ? 'thermostat-badge-on' : 'thermostat-badge-off';
      poeleBadgeEl.innerHTML = poeleOn ? icon('flame') + 'Allumé' : icon('power') + 'Éteint';
    }

    const relaxBadgeEl = card.querySelector('[data-value="relax-badge"]');
    if (relaxBadgeEl) relaxBadgeEl.hidden = !thermostat.relax_active;

    // Mise à jour badge Clim
    const climBadgeEl = card.querySelector('[data-value="clim-badge"]');
    if (climBadgeEl) {
      const climOn = !!real.clim;
      if (climOn && climBadgeEl.className !== 'thermostat-badge-on') setTimeout(() => playOnce(climBadgeEl, 'badge-pop'));
      climBadgeEl.className = climOn ? 'thermostat-badge-on' : 'thermostat-badge-off';
      climBadgeEl.innerHTML = climOn ? icon('snowflake') + 'Allumée' : icon('power') + 'Éteinte';
    }

    this.flashElement(card);
  },

  updateRadiateurs(radiateurs) {
    // Pour l'instant, pas de section dédiée dans le HTML avec data-refresh="radiateurs"
    // Cette fonction est prête pour une future utilisation
    console.log('[Dashboard] Radiateurs mis à jour:', radiateurs);
  },

  updateTempo(tempo) {
    // Cartes Tempo non rafraîchies (données cachées 30 min) ; seul le jour rouge du fond suit
    const color = tempo && tempo.today && tempo.today.color;
    if (color) setTempoRed(String(color).toLowerCase() === 'red');
  },

  updateTomorrow(tomorrow) {
    const card = document.querySelector('[data-refresh="tomorrow"]');
    if (!card || !tomorrow) return;

    if (tomorrow.tempo_unknown) {
      // Afficher le message "Tempo inconnu"
      card.innerHTML = `
        <div class="tomorrow-label">DEMAIN</div>
        <div class="rec-icon rec-icon-sm">${icon('circle-help')}</div>
        <div class="rec-content">
          <p class="tempo-unknown-warning">Couleur Tempo de demain non encore publiée par RTE.</p>
        </div>
      `;
      card.className = 'card card-tomorrow';
    } else {
      const rec = tomorrow.recommendation;
      if (!rec) return;

      // Mise à jour de l'icône
      const iconEl = card.querySelector('[data-value="icon"]');
      if (iconEl) {
        const icons = { clim: 'snowflake', poele: 'flame', none: 'sun' };
        iconEl.innerHTML = icon(icons[rec.system] || 'triangle-alert');
      }

      // Mise à jour du titre
      const titleEl = card.querySelector('[data-value="title"]');
      if (titleEl) titleEl.textContent = rec.title || '';

      // Mise à jour de l'explication
      const explanationEl = card.querySelector('[data-value="explanation"]');
      if (explanationEl) explanationEl.textContent = rec.explanation || '';

      // Mise à jour des classes CSS
      card.className = `card card-${rec.level}${rec.system === 'none' ? ' card-night' : ''} card-tomorrow`;
      this.markSystem(card, rec.system);
      return;
    }

    this.flashElement(card);
  },

  updateTimestamp(timestamp) {
    const timeEl = document.getElementById('last-update-time');
    if (timeEl && timestamp) {
      // Format : "2026-04-10 21:30:15"
      const formatted = timestamp.substring(0, 19).replace('T', ' ');
      timeEl.textContent = formatted;
    }
  },

  updateTimeAgo() {
    const timeAgoEl = document.getElementById('time-ago');
    if (!timeAgoEl || !this.lastUpdate) return;

    const now = new Date();
    const diffSeconds = Math.floor((now - this.lastUpdate) / 1000);

    if (diffSeconds < 60) {
      timeAgoEl.textContent = `(il y a ${diffSeconds}s)`;
    } else {
      const diffMinutes = Math.floor(diffSeconds / 60);
      timeAgoEl.textContent = `(il y a ${diffMinutes}min)`;
    }
  },

  // Mémorise le système recommandé ; s'il change, la carte bascule en animation au lieu du flash
  markSystem(card, system) {
    const previous = card.dataset.system;
    card.dataset.system = system;
    if (!previous || previous === system) { this.flashElement(card); return; }
    card.classList.remove('rec-swap');
    void card.offsetWidth;
    card.classList.add('rec-swap');
    setTimeout(() => card.classList.remove('rec-swap'), 700);
  },

  flashElement(element) {
    if (!element) return;
    // Pas de flash pendant l'entrée des cartes : il couperait leur animation
    if (document.documentElement.classList.contains('motion-enter')) return;
    element.classList.remove('refresh-flash');
    // Force reflow pour redémarrer l'animation
    void element.offsetWidth;
    element.classList.add('refresh-flash');

    setTimeout(() => {
      element.classList.remove('refresh-flash');
    }, 600);
  },

  showErrorBanner() {
    const banner = document.getElementById('ajax-error-banner');
    if (banner) banner.classList.add('show');
  },

  hideErrorBanner() {
    const banner = document.getElementById('ajax-error-banner');
    if (banner) banner.classList.remove('show');
  }
};

// Initialisation conditionnelle selon la configuration
(function initDashboard() {
  // La variable ajax_interval est passée depuis le template (définie dans base.html ou index.html)
  // Elle sera accessible via une variable globale ou via un attribut data-*

  // Fallback : détection via un élément du DOM
  const ajaxInterval = window.AJAX_REFRESH_INTERVAL || 0;

  if (ajaxInterval > 0) {
    console.log(`[Dashboard] AJAX polling activé (${ajaxInterval}s)`);
    DashboardRefresh.intervalSeconds = ajaxInterval;
    DashboardRefresh.init();
  } else {
    console.log('[Dashboard] AJAX désactivé — rechargement complet toutes les 30min');
    // Fallback au rechargement complet (comportement original)
    setTimeout(() => window.location.reload(), 30 * 60 * 1000);
  }
})();

// ── Compte à rebours jusqu'à la prochaine évaluation du thermostat ──
(function initNextCheckCountdown() {
  const pill = document.getElementById('next-check');
  if (!pill) return;
  const value = document.getElementById('next-check-value');
  let target = Date.parse(pill.dataset.nextCheck) || null;
  let syncing = false;
  let lastSync = Date.now();

  async function sync() {
    if (syncing) return;
    syncing = true;
    try {
      const response = await fetch('/api/thermostat/state');
      if (response.ok) target = Date.parse((await response.json()).next_check) || null;
    } catch (e) { /* on garde l'ancienne échéance */ }
    lastSync = Date.now();
    syncing = false;
  }

  function render() {
    if (!target) { pill.hidden = true; return; }
    pill.hidden = false;
    const remaining = Math.round((target - Date.now()) / 1000);
    if (remaining <= 0) {
      value.textContent = 'en cours…';
      // Le passage vient de démarrer : la nouvelle échéance est connue quelques secondes après
      if (Date.now() - lastSync > 5000) sync();
      return;
    }
    const m = Math.floor(remaining / 60);
    const sec = String(remaining % 60).padStart(2, '0');
    value.textContent = `${m}:${sec}`;
    // Resynchronisation régulière : relance manuelle, changement d'intervalle dans /config…
    if (Date.now() - lastSync > 5 * 60 * 1000) sync();
  }

  const nowBtn = document.getElementById('next-check-now');
  nowBtn.addEventListener('click', async () => {
    nowBtn.disabled = true;
    nowBtn.classList.add('is-busy');
    try {
      const response = await fetch('/api/thermostat/check-now', { method: 'POST' });
      if (response.ok) {
        // Passage lancé : « en cours… » puis nouvelle échéance relue quelques secondes après
        target = Date.now();
        lastSync = Date.now();
        render();
        showToast('Évaluation du thermostat lancée', 'success');
      } else {
        showToast((await response.json().catch(() => ({}))).error || 'Erreur', 'error');
      }
    } catch (e) {
      showToast('Erreur réseau', 'error');
    } finally {
      setTimeout(() => { nowBtn.disabled = false; nowBtn.classList.remove('is-busy'); }, 5000);
    }
  });

  document.addEventListener('visibilitychange', () => { if (!document.hidden) sync().then(render); });
  render();
  setInterval(render, 1000);
})();

// ── Seuils du thermostat (widget page principale) ────────────────
const THRESHOLD_LIMITS = { on: [10, 25], off: [10, 30] };

function _thresholdInput(kind) {
  return document.getElementById(`threshold-${kind}`);
}

function _savedThresholds() {
  const card = document.getElementById('thresholds-card');
  return { on: parseFloat(card.dataset.tempOn), off: parseFloat(card.dataset.tempOff) };
}

function _thresholdError(on, off) {
  if (isNaN(on) || isNaN(off)) return 'Valeur invalide';
  if (on < THRESHOLD_LIMITS.on[0] || on > THRESHOLD_LIMITS.on[1]) return `Allumage entre ${THRESHOLD_LIMITS.on[0]} et ${THRESHOLD_LIMITS.on[1]} °C`;
  if (off < THRESHOLD_LIMITS.off[0] || off > THRESHOLD_LIMITS.off[1]) return `Extinction entre ${THRESHOLD_LIMITS.off[0]} et ${THRESHOLD_LIMITS.off[1]} °C`;
  if (on >= off) return 'L\'allumage doit être sous l\'extinction';
  return null;
}

function onThresholdInput() {
  const on = parseFloat(_thresholdInput('on').value);
  const off = parseFloat(_thresholdInput('off').value);
  const saved = _savedThresholds();
  const dirty = on !== saved.on || off !== saved.off;
  const error = _thresholdError(on, off);

  const msg = document.getElementById('thresholds-msg');
  msg.textContent = error || '';
  msg.className = 'thresholds-msg' + (error ? ' thresholds-msg-error' : '');
  document.getElementById('thresholds-save').disabled = !dirty || !!error;
  document.getElementById('thresholds-cancel').hidden = !dirty;
  renderComfortGauge();
}

// Jauge : plage allumage → extinction et température ressentie actuelle
function renderComfortGauge() {
  const gauge = document.getElementById('comfort-gauge');
  if (!gauge) return;
  const on = parseFloat(_thresholdInput('on').value);
  const off = parseFloat(_thresholdInput('off').value);
  if (isNaN(on) || isNaN(off) || on >= off) { gauge.hidden = true; return; }
  gauge.hidden = false;

  const current = parseFloat(gauge.dataset.current);
  const hasCurrent = !isNaN(current);
  const lo = Math.floor(Math.min(on, hasCurrent ? current : on) - 2);
  const hi = Math.ceil(Math.max(off, hasCurrent ? current : off) + 2);
  const pct = v => ((v - lo) / (hi - lo) * 100) + '%';
  const fmt = v => v.toLocaleString('fr-FR', { maximumFractionDigits: 1 }) + '°';

  const band = document.getElementById('cg-band');
  band.style.left = pct(on);
  band.style.right = 'calc(100% - ' + pct(off) + ')';
  band.dataset.on = fmt(on);
  band.dataset.off = fmt(off);

  const marker = document.getElementById('cg-marker');
  marker.hidden = !hasCurrent;
  gauge.classList.toggle('has-marker', hasCurrent);
  if (hasCurrent) {
    // Premier affichage : le curseur part de la gauche et glisse jusqu'au ressenti
    if (!marker.style.left && MOTION_OK) {
      marker.style.left = '0%';
      void marker.offsetWidth;
    }
    marker.style.left = pct(current);
    document.getElementById('cg-marker-label').textContent = 'ressenti ' + fmt(current);
  }

  const scale = document.getElementById('cg-scale');
  scale.innerHTML = '';
  for (let t = lo; t <= hi; t += 2) {
    const tick = document.createElement('span');
    tick.style.left = pct(t);
    tick.textContent = t + '°';
    scale.appendChild(tick);
  }
}
document.addEventListener('DOMContentLoaded', renderComfortGauge);

function stepThreshold(kind, delta) {
  const input = _thresholdInput(kind);
  const [min, max] = THRESHOLD_LIMITS[kind];
  const current = parseFloat(input.value) || _savedThresholds()[kind];
  input.value = Math.min(max, Math.max(min, Math.round((current + delta) * 10) / 10));
  playOnce(input, delta > 0 ? 'nudge-up' : 'nudge-down');
  onThresholdInput();
}

function resetThresholds() {
  const saved = _savedThresholds();
  _thresholdInput('on').value = saved.on;
  _thresholdInput('off').value = saved.off;
  onThresholdInput();
}

async function saveThresholds() {
  const btn = document.getElementById('thresholds-save');
  const on = parseFloat(_thresholdInput('on').value);
  const off = parseFloat(_thresholdInput('off').value);
  btn.disabled = true;
  btn.textContent = 'Enregistrement…';

  try {
    const response = await fetch('/api/thermostat/thresholds', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ temp_on: on, temp_off: off }),
    });
    const data = await response.json();

    if (response.ok && data.status === 'ok') {
      const card = document.getElementById('thresholds-card');
      card.dataset.tempOn = data.temp_on;
      card.dataset.tempOff = data.temp_off;
      const dial = document.getElementById('indoor-dial');
      if (dial) { dial.dataset.on = data.temp_on; dial.dataset.off = data.temp_off; renderDial(); }
      _thresholdInput('on').value = data.temp_on;
      _thresholdInput('off').value = data.temp_off;
      document.querySelectorAll('[data-value="temp-on"]').forEach(el => el.textContent = `${data.temp_on}°C`);
      document.querySelectorAll('[data-value="temp-off"]').forEach(el => el.textContent = `${data.temp_off}°C`);
      if (data.clim_setpoint === false) {
        showToast(`Seuils enregistrés, mais consigne clim non transmise (${data.temp_off} °C au prochain allumage)`, 'error');
      } else {
        const climNote = data.clim_setpoint ? ' — consigne clim mise à jour' : '';
        showToast(`Seuils enregistrés : ${data.temp_on} → ${data.temp_off} °C${climNote}`, 'success');
        playOnce(btn, 'btn-pop');
      }
    } else {
      showToast(data.error || 'Erreur', 'error');
    }
  } catch (error) {
    console.error('Erreur sauvegarde seuils:', error);
    showToast('Erreur réseau', 'error');
  } finally {
    btn.textContent = 'Enregistrer';
    onThresholdInput();
  }
}

// ── Habillage de l'accueil : ambiance, cadran, ciel, mini-courbes ─────────

// Ambiance de fond : appareil qui tourne > Tempo rouge > neutre (nuit gérée par base.html).
// Mémorisée pour que les autres pages gardent la même teinte.
function updateAmbiance() {
  if (!document.getElementById('recommendation')) return;  // uniquement sur l'accueil
  const running = key =>
    !!document.querySelector(`.device[data-device="${key}"].is-on`) ||
    !!document.querySelector(`[data-refresh="thermostat"].thermo-running.thermo-${key}`);
  const stove = running('poele');
  const amb = stove ? 'poele' : running('clim') ? 'clim'
    : document.querySelector('.card-tempo-red') ? 'tempo-red' : '';
  const root = document.documentElement;
  if (amb) root.dataset.ambiance = amb; else delete root.dataset.ambiance;
  if (stove) root.dataset.stove = 'on'; else delete root.dataset.stove;
  try { localStorage.setItem('ambiance', amb); } catch (e) { /* stockage indisponible */ }
  if (document.querySelector('[class*="card-tempo-"]')) setTempoRed(!!document.querySelector('.card-tempo-red'));
}

// Jour Tempo rouge : le thème de fond « Jour rouge » passe devant le thème choisi.
// Mémorisé jusqu'au prochain 6 h (changement de jour Tempo) pour les autres pages.
function setTempoRed(red) {
  const root = document.documentElement;
  if (red) root.dataset.tempoRed = ''; else delete root.dataset.tempoRed;
  const until = new Date();
  if (until.getHours() >= 6) until.setDate(until.getDate() + 1);
  until.setHours(6, 0, 0, 0);
  try { localStorage.setItem('tempoRed', JSON.stringify({ red, until: until.getTime() })); } catch (e) { /* stockage indisponible */ }
}

// Cadran intérieur : arc sur 270°, plage de confort (seuils) et repère sur le ressenti
function renderDial() {
  const dial = document.getElementById('indoor-dial');
  if (!dial) return;
  const on = parseFloat(dial.dataset.on);
  const off = parseFloat(dial.dataset.off);
  const felt = parseFloat(dial.dataset.felt);
  const vals = [on, off, felt].filter(v => !isNaN(v));
  const lo = Math.floor(Math.min(14, ...vals.map(v => v - 2)));
  const hi = Math.ceil(Math.max(26, ...vals.map(v => v + 2)));
  const deg = v => Math.min(1, Math.max(0, (v - lo) / (hi - lo))) * 270;
  if (!isNaN(on) && !isNaN(off) && on < off) {
    dial.style.setProperty('--b0', `${deg(on)}deg`);
    dial.style.setProperty('--b1', `${deg(off)}deg`);
  }
  dial.classList.toggle('no-value', isNaN(felt));
  if (window.bgThermal && !isNaN(felt) && !isNaN(on) && !isNaN(off)) window.bgThermal(felt, on, off);
  if (!isNaN(felt)) {
    // Premier affichage : le repère part du début de l'arc
    requestAnimationFrame(() => dial.style.setProperty('--a', `${deg(felt) - 135}deg`));
  }
  dial.querySelector('.dial-min').textContent = `${lo}°`;
  dial.querySelector('.dial-max').textContent = `${hi}°`;
}

// Ciel illustré d'après /api/weather/conditions (code météo Open-Meteo)
async function renderWeatherScene() {
  const scene = document.getElementById('wx-scene');
  if (!scene) return;
  let c;
  try {
    const response = await fetch('/api/weather/conditions');
    if (!response.ok) return;
    c = await response.json();
  } catch (e) {
    return;
  }
  const star = c.is_day ? '<span class="wx-sun"></span>' : '<span class="wx-moon"></span>';
  const cloud = n => n === 2 ? '<span class="wx-cloud c2"></span><span class="wx-cloud c1"></span>' : '<span class="wx-cloud c1"></span>';
  const drops = '<span class="wx-drops">' + '<i></i>'.repeat(6) + '</span>';
  const scenes = {
    clear: star,
    partly: star + cloud(1),
    cloudy: cloud(2),
    fog: '<span class="wx-fog f1"></span><span class="wx-fog f2"></span><span class="wx-fog f3"></span>',
    rain: cloud(2) + drops,
    snow: cloud(2) + drops,
    storm: cloud(2) + drops,
  };
  scene.className = `wx-scene wx-${c.sky}${['rain', 'storm'].includes(c.sky) ? ' wx-dark' : ''}`;
  scene.innerHTML = scenes[c.sky] || '';
}

// Mini-courbes 24 h en filigrane derrière les températures
async function renderSparklines() {
  const svgs = document.querySelectorAll('svg.spark[data-series]');
  if (!svgs.length) return;
  let rows;
  try {
    const response = await fetch('/api/statistics?hours=24');
    if (!response.ok) return;
    rows = await response.json();
  } catch (e) {
    return;
  }
  svgs.forEach((svg, n) => {
    const values = rows.map(r => r[svg.dataset.series]).filter(v => v != null);
    if (values.length < 2) return;
    const min = Math.min(...values), max = Math.max(...values);
    const span = (max - min) || 1;
    // Marge basse franche : au minimum la ligne reste au-dessus du bord arrondi de la carte
    const W = 100, H = 40, PAD_TOP = 4, PAD_BOTTOM = 14;
    const pts = values.map((v, i) => [
      (i / (values.length - 1)) * W,
      H - PAD_BOTTOM - ((v - min) / span) * (H - PAD_TOP - PAD_BOTTOM),
    ].map(x => x.toFixed(2)).join(','));
    const line = 'M' + pts.join(' L');
    const id = `spark-fill-${n}`;
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.innerHTML = `
      <defs><linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="currentColor" stop-opacity="0.22"/>
        <stop offset="1" stop-color="currentColor" stop-opacity="0"/>
      </linearGradient></defs>
      <path d="${line} L${W},${H} L0,${H} Z" fill="url(#${id})"/>
      <path class="spark-line" d="${line}" stroke="currentColor" stroke-opacity="0.55" pathLength="1"/>`;
    svg.classList.add('is-ready');
  });
}

document.addEventListener('DOMContentLoaded', () => {
  updateAmbiance();
  updatePoeleSwitch();
  renderDial();
  renderWeatherScene();
  renderSparklines();
});
