// Ofertas — painel do monitor do Telegram.
import { icon } from './icons.js';

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const DAY = 86400000;
const RENDER_LIMIT = 240;

const state = {
  events: [],
  days: 30,
  status: null,
  keywords: null,
  filter: { kind: 'sent', term: null, day: null, q: '' },
  seen: Number(localStorage.getItem('ofertas.seen') || 0),
  legacyOpen: localStorage.getItem('ofertas.legacyOpen') === '1',
  sig: '',
};

// ---------- utilidades ----------

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: opts.body ? { 'Content-Type': 'application/json' } : undefined,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Erro ${res.status}`);
  return data;
}

function toast(msg, action = null) {
  const t = $('#toast');
  t.innerHTML = `<span>${esc(msg)}</span>${action ? `<button type="button" class="toast-btn">${esc(action.label)}</button>` : ''}`;
  if (action) t.querySelector('.toast-btn').onclick = () => { t.hidden = true; action.run(); };
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, action ? 6000 : 3200);
}

const dayKey = (d) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
const startOfDay = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate());
const hhmm = (d) => d.toLocaleTimeString('pt-PT', { hour: '2-digit', minute: '2-digit' });

function dayLabel(d) {
  const diff = Math.round((startOfDay(new Date()) - startOfDay(d)) / DAY);
  if (diff === 0) return 'Hoje';
  if (diff === 1) return 'Ontem';
  const opts = { weekday: 'long', day: 'numeric', month: 'long' };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
  return d.toLocaleDateString('pt-PT', opts);
}

function ago(d) {
  const s = Math.max(0, (Date.now() - d) / 1000);
  if (s < 60) return 'agora mesmo';
  if (s < 3600) return `há ${Math.round(s / 60)} min`;
  if (s < 86400) return `há ${Math.round(s / 3600)} h`;
  const days = Math.round(s / 86400);
  return days === 1 ? 'ontem' : `há ${days} dias`;
}

const when = (e) => new Date(e.posted || e.ts);
const termLabel = (kw, word) => (word && word !== kw.replace(/"/g, '').trim() ? `${kw} <small>“${esc(word)}”</small>` : esc(kw));

// ---------- dados ----------

async function loadEvents() {
  const data = await api(`/api/events?days=${state.days}`);
  state.events = data.events;
  const sig = `${state.days}|${state.events.length}|${state.events[0]?.ts || ''}`;
  const changed = sig !== state.sig;
  state.sig = sig;
  return changed;
}

async function loadStatus() {
  const data = await api('/api/status');
  state.status = data.monitor;
}

async function refresh(force = false) {
  try {
    const [changed] = await Promise.all([loadEvents(), loadStatus()]);
    renderStatus();
    if (changed || force) renderAll();
    else renderHeader();
  } catch (err) {
    state.status = { state: 'panel', detail: err.message };
    renderStatus();
  }
}

// ---------- cabeçalho e estado ----------

const STATUS_VIEW = {
  online: ['wifi', 'A ouvir', '', 'ok'],
  connecting: ['wifi', 'A ligar…', 'warn', 'warn'],
  stuck: ['pause', 'Sem resposta', 'bad', 'bad'],
  stopped: ['wifiOff', 'Parado', 'bad', 'bad'],
  unknown: ['wifiOff', 'Sem estado', 'warn', 'warn'],
  panel: ['wifiOff', 'Sem ligação', 'bad', 'bad'],
};

function statusDetail(st) {
  if (!st) return '';
  if (st.state === 'online') return st.since ? `ligado desde ${st.since}` : 'ligado';
  if (st.state === 'stuck') return st.age ? `sem sinal ${ago(Date.now() - st.age * 1000)}` : 'sem sinal';
  if (st.state === 'stopped') return 'toca para reiniciar';
  if (st.state === 'panel') return 'servidor do painel';
  return '';
}

function renderStatus() {
  const st = state.status || { state: 'unknown' };
  const [ic, title, cls] = STATUS_VIEW[st.state] || STATUS_VIEW.unknown;
  const btn = $('#status-btn');
  btn.classList.remove('warn', 'bad');
  if (cls) btn.classList.add(cls);
  $('#status-icon').innerHTML = icon(ic);
  $('#status-title').textContent = title;
  $('#status-detail').textContent = statusDetail(st);
  if ($('#sheet').dataset.view === 'status') openStatus(true);
}

function renderHeader() {
  const now = new Date();
  $('#date').textContent = now.toLocaleDateString('pt-PT', { weekday: 'long', day: 'numeric', month: 'long' });
  const today = state.events.filter((e) => e.kind === 'sent' && dayKey(new Date(e.ts)) === dayKey(now)).length;
  const last = state.events.find((e) => e.kind === 'sent');
  const parts = [`<b>${today}</b> ${today === 1 ? 'alerta' : 'alertas'} hoje`];
  if (last) parts.push(`último ${ago(new Date(last.ts))}`);
  $('#sub-line').innerHTML = parts.join(' · ');
}

function renderSummary() {
  const now = Date.now();
  const sent = state.events.filter((e) => e.kind === 'sent');
  const today = sent.filter((e) => dayKey(new Date(e.ts)) === dayKey(new Date())).length;
  const week = sent.filter((e) => now - new Date(e.ts) < 7 * DAY).length;
  const ignToday = state.events.filter((e) => e.kind === 'ignored' && dayKey(new Date(e.ts)) === dayKey(new Date())).length;
  const kw = state.keywords;
  $('#summary').innerHTML = [
    `<span class="chip lit"><i></i>Hoje <b>${today}</b></span>`,
    `<span class="chip"><i></i>7 dias <b>${week}</b></span>`,
    `<span class="chip"><i></i>Ignorados hoje <b>${ignToday}</b></span>`,
    kw ? `<span class="chip sky"><i></i>A vigiar <b>${kw.inclusive.length}</b> palavras</span>` : '',
  ].join('');
}

function renderActions() {
  $('#actions').innerHTML = `
    <button class="scene" type="button" data-act="keywords">${icon('tag')}Palavras-chave</button>
    <button class="scene" type="button" data-act="test">${icon('flask')}Testar uma frase</button>
    <button class="scene" type="button" data-act="log">${icon('list')}Registo do monitor</button>`;
}

// ---------- gráfico ----------

function renderChart() {
  const today = startOfDay(new Date());
  const days = Array.from({ length: 30 }, (_, i) => new Date(today - (29 - i) * DAY));
  const counts = new Map(days.map((d) => [dayKey(d), { s: 0, g: 0 }]));
  for (const e of state.events) {
    const c = counts.get(dayKey(new Date(e.ts)));
    if (c) c[e.kind === 'sent' ? 's' : 'g'] += 1;
  }
  const max = Math.max(1, ...[...counts.values()].map((c) => c.s + c.g));
  $('#chart').innerHTML = days.map((d, i) => {
    const c = counts.get(dayKey(d));
    const k = dayKey(d);
    const cls = [state.filter.day === k ? 'sel' : '', i === 29 ? 'today' : ''].join(' ');
    return `<button class="bar ${cls}" type="button" data-day="${k}" aria-label="${dayLabel(d)}: ${c.s} alertas, ${c.g} ignorados">
      <i class="g" style="height:${(c.g / max) * 100}%"></i><i class="s" style="height:${(c.s / max) * 100}%"></i></button>`;
  }).join('');
  $('#chart-ticks').innerHTML = [0, 7, 14, 21, 29].map((i) =>
    `<span style="left:${((i + 0.5) / 30) * 100}%">${i === 29 ? 'hoje' : days[i].toLocaleDateString('pt-PT', { day: 'numeric', month: 'short' })}</span>`).join('');
  const sel = state.filter.day && days.find((d) => dayKey(d) === state.filter.day);
  if (sel) {
    const c = counts.get(state.filter.day);
    $('#chart-sel').innerHTML = `${esc(dayLabel(sel))}: <b>${c.s}</b> alertas, <b>${c.g}</b> ignorados · <button class="link" type="button" data-act="clear-day">ver todos</button>`;
  } else {
    $('#chart-sel').textContent = 'Toca num dia para ver só esse dia.';
  }
}

// ---------- filtros e lista ----------

function matchesFilter(e, { skipTerm = false } = {}) {
  const f = state.filter;
  if (f.kind === 'archived') {
    if (!e.archived) return false;
  } else {
    if (e.archived) return false;
    if (f.kind !== 'all' && e.kind !== f.kind) return false;
  }
  if (f.day && dayKey(new Date(e.ts)) !== f.day) return false;
  if (!skipTerm && f.term && !(f.term in (e.terms || {})) && !(e.excluded || []).includes(f.term)) return false;
  if (f.q) {
    const hay = `${e.text || ''} ${e.channel || ''} ${Object.keys(e.terms || {}).join(' ')} ${(e.excluded || []).join(' ')}`.toLowerCase();
    if (!f.q.split(/\s+/).every((w) => hay.includes(w))) return false;
  }
  return true;
}

function renderTerms() {
  const counts = new Map();
  for (const e of state.events) {
    if (!matchesFilter(e, { skipTerm: true })) continue;
    for (const t of Object.keys(e.terms || {})) counts.set(t, (counts.get(t) || 0) + 1);
  }
  const top = [...counts].sort((a, b) => b[1] - a[1]).slice(0, 16);
  if (state.filter.term && !counts.has(state.filter.term)) top.unshift([state.filter.term, 0]);
  $('#term-chips').innerHTML = top.map(([t, n]) =>
    `<button class="term-chip ${state.filter.term === t ? 'sel' : ''}" type="button" data-term="${esc(t)}">${esc(t)} <b>${n}</b></button>`).join('');
}

function tagsOf(e) {
  return Object.entries(e.terms || {}).map(([k, w]) => `<span class="tag">${termLabel(k, w)}</span>`).join('')
    + (e.excluded || []).map((x) => `<span class="tag ex">${icon('ban')}${esc(x)}</span>`).join('')
    + (byAI(e) ? `<span class="tag ex">${icon('ban')}IA</span>` : '');
}

// Ignorado pela avaliação do modelo (sem palavra excludente).
const byAI = (e) => e.kind === 'ignored' && !(e.excluded || []).length && e.evaluation?.veredito === 'ignorar';
const VERDICT = { comprar: 'Comprar', ver: 'Ver', ignorar: 'Ignorar' };

function card(e, i) {
  const d = when(e);
  const fresh = new Date(e.ts).getTime() > state.seen && state.seen > 0;
  const photo = e.photo
    ? `<div class="offer-photo"><img src="/photos/${esc(e.photo)}" alt="" loading="lazy">${e.price ? `<span class="price">${esc(e.price)}</span>` : ''}</div>`
    : `<div class="offer-photo empty">${e.price ? `<span class="price">${esc(e.price)}</span>` : icon(e.kind === 'ignored' ? 'ban' : 'quote')}</div>`;
  const dismiss = e.key ? (e.archived
    ? `<button class="dismiss" type="button" data-unarchive="${esc(e.key)}" title="Voltar a mostrar" aria-label="Desarquivar">${icon('undo')}</button>`
    : `<button class="dismiss" type="button" data-archive="${esc(e.key)}" title="Arquivar: não me interessa" aria-label="Arquivar">${icon('close')}</button>`) : '';
  return `<article class="offer ${e.kind} ${fresh ? 'fresh' : ''}" tabindex="0" data-idx="${i}" style="animation-delay:${Math.min(i, 12) * 25}ms">
    ${dismiss}
    ${photo}
    <div class="offer-body">
      <div class="tags">${tagsOf(e)}</div>
      <p class="offer-text">${esc(e.text || '')}</p>
      <div class="offer-foot"><span class="ch">${esc(e.channel)}</span><time>${hhmm(d)}</time></div>
    </div>
  </article>`;
}

function legacyRow(e) {
  const d = when(e);
  return `<div class="legacy ${e.kind}"><i></i><div><div class="tags">${tagsOf(e)}</div></div><small>${hhmm(d)} · ${esc(e.channel)}</small></div>`;
}

function groupByDay(items) {
  const groups = [];
  for (const e of items) {
    const k = dayKey(new Date(e.ts));
    if (!groups.length || groups.at(-1).k !== k) groups.push({ k, d: new Date(e.ts), items: [] });
    groups.at(-1).items.push(e);
  }
  return groups;
}

function renderLegacy(old) {
  if (!old.length) return '';
  const open = state.legacyOpen;
  const terms = new Map();
  for (const e of old) for (const t of Object.keys(e.terms || {})) terms.set(t, (terms.get(t) || 0) + 1);
  const top = [...terms].sort((a, b) => b[1] - a[1]).slice(0, 4).map(([t]) => esc(t)).join(', ');
  const shown = old.slice(0, RENDER_LIMIT);
  return `<section class="legacy-section ${open ? 'open' : ''}">
    <button class="legacy-toggle" type="button" data-act="legacy-toggle" aria-expanded="${open}">
      <span class="chev">${icon('right')}</span>
      <span class="lt-text"><b>Alertas antigos</b><small>${old.length} do registo do monitor, sem texto, foto nem link${top ? ` · ${top}` : ''}</small></span>
      <span class="lt-act">${open ? 'Recolher' : 'Mostrar'}</span>
    </button>
    ${open ? groupByDay(shown).map((g) => `
      <div class="day-head small"><h3>${esc(dayLabel(g.d))}</h3><span>${g.items.length}</span></div>
      <div class="legacy-list">${g.items.map(legacyRow).join('')}</div>`).join('')
      + (old.length > RENDER_LIMIT ? `<p class="legacy-note">A mostrar ${RENDER_LIMIT} de ${old.length}. Usa a procura ou os filtros para chegar aos outros.</p>` : '') : ''}
  </section>`;
}

function renderFeed() {
  const list = state.events.filter((e) => matchesFilter(e));
  state.visible = list;
  const rich = list.filter((e) => !e.legacy);
  const old = list.filter((e) => e.legacy);
  const shown = rich.slice(0, RENDER_LIMIT);
  let html = '';
  if (!shown.length) {
    const anyFilter = state.filter.term || state.filter.day || state.filter.q;
    const archivedView = state.filter.kind === 'archived';
    html = `<div class="empty">${icon(anyFilter ? 'search' : archivedView ? 'close' : 'bell')}<b>${anyFilter ? 'Nada com estes filtros'
      : archivedView ? 'Nenhum alerta arquivado' : 'Ainda sem alertas novos aqui'}</b>
      ${anyFilter ? 'Tira um filtro ou procura noutros dias.' : archivedView ? 'Toca no X de um alerta para o arquivar.'
      : 'Quando o monitor encontrar uma oferta, ela aparece aqui com foto, preço e link.'}</div>`;
  } else {
    html = groupByDay(shown).map((g) => `<section>
        <div class="day-head"><h2>${esc(dayLabel(g.d))}</h2><span>${g.items.length} ${g.items.length === 1 ? 'alerta' : 'alertas'}</span></div>
        <div class="grid">${g.items.map((e) => card(e, list.indexOf(e))).join('')}</div>
      </section>`).join('');
  }
  $('#feed').innerHTML = html + renderLegacy(old);
  const more = $('#more');
  more.hidden = state.days === 'all';
  more.textContent = rich.length > RENDER_LIMIT ? `A mostrar ${RENDER_LIMIT} de ${rich.length}. Afina a procura para ver o resto.`
    : state.days === 30 ? 'Ver os últimos 90 dias' : 'Ver tudo';
  more.disabled = rich.length > RENDER_LIMIT;
}

async function setArchived(key, archived) {
  const e = state.events.find((x) => x.key === key);
  if (!e) return;
  e.archived = archived;
  if ($('#sheet').dataset.view === 'detail') closeSheet();
  renderTerms(); renderFeed();
  try {
    await api('/api/archive', { method: 'POST', body: { keys: [key], archived } });
    toast(archived ? 'Alerta arquivado.' : 'Alerta de volta à lista.', archived ? { label: 'Desfazer', run: () => setArchived(key, false) } : null);
  } catch (err) {
    e.archived = !archived;
    renderTerms(); renderFeed();
    toast(`Não consegui guardar: ${err.message}`);
  }
}

function renderAll() {
  renderHeader();
  renderSummary();
  renderChart();
  renderTerms();
  renderFeed();
}

// ---------- folha ----------

function openSheet({ view, title, sub = '', ic = 'tag', icCls = '', body, wide = false }) {
  const sheet = $('#sheet');
  sheet.dataset.view = view;
  sheet.classList.toggle('wide', wide);
  $('#sheet-title').textContent = title;
  $('#sheet-sub').textContent = sub;
  const si = $('#sheet-icon');
  si.className = `sheet-icon ${icCls}`;
  si.innerHTML = icon(ic);
  $('#sheet-body').innerHTML = body;
  if (sheet.hidden) {
    sheet.hidden = false;
    $('#backdrop').hidden = false;
    requestAnimationFrame(() => { sheet.classList.add('show'); $('#backdrop').classList.add('show'); });
    sheet.scrollTop = 0;
  }
}

function closeSheet(force = false) {
  const sheet = $('#sheet');
  if (sheet.hidden) return;
  if (!force && sheet.dataset.view === 'keywords' && kwDirty() && !confirm('Há alterações por guardar. Fechar mesmo assim?')) return;
  sheet.classList.remove('show');
  $('#backdrop').classList.remove('show');
  sheet.dataset.view = '';
  setTimeout(() => { sheet.hidden = true; $('#backdrop').hidden = true; }, 280);
}

// ---------- detalhe de um alerta ----------

function highlight(text, words) {
  let html = esc(text);
  const list = [...new Set(words.filter(Boolean).map((w) => w.replace(/"/g, '').trim()).filter((w) => w.length > 1))]
    .sort((a, b) => b.length - a.length);
  if (!list.length) return html;
  const re = new RegExp(`(${list.map((w) => esc(w).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'giu');
  return html.replace(re, '<mark>$1</mark>');
}

function openDetail(e) {
  const d = when(e);
  const words = [...Object.values(e.terms || {}), ...(e.excluded || [])];
  const tags = Object.entries(e.terms || {}).map(([k, w]) => `<span class="tag">${termLabel(k, w)}</span>`).join('')
    + (e.excluded || []).map((x) => `<span class="tag ex">${icon('ban')}excluído por ${esc(x)}</span>`).join('');
  openSheet({
    view: 'detail',
    title: e.channel || 'Oferta',
    sub: `${dayLabel(d)}, ${hhmm(d)}`,
    ic: e.kind === 'ignored' ? 'ban' : 'bell',
    icCls: e.kind === 'ignored' ? 'bad' : '',
    body: `
      ${e.photo ? `<div class="detail-photo"><img src="/photos/${esc(e.photo)}" alt="">${e.price ? `<span class="price">${esc(e.price)}</span>` : ''}</div>` : ''}
      <div class="tags">${tags}</div>
      <div class="detail-text">${highlight(e.text || '', words) || '<em>Sem texto.</em>'}</div>
      <dl class="meta-list">
        <dt>Publicado</dt><dd>${d.toLocaleString('pt-PT', { dateStyle: 'medium', timeStyle: 'short' })}</dd>
        <dt>Detetado</dt><dd>${new Date(e.ts).toLocaleString('pt-PT', { dateStyle: 'medium', timeStyle: 'short' })}</dd>
        ${e.price ? `<dt>Preço lido</dt><dd>${esc(e.price)} <small style="color:var(--muted)">(lido da imagem)</small></dd>` : ''}
        <dt>Resultado</dt><dd>${e.kind === 'sent' ? 'Alerta enviado para as Mensagens Salvas' : byAI(e) ? 'Ignorado pela avaliação da IA' : 'Ignorado por uma palavra excludente'}</dd>
        ${e.evaluation ? `<dt>Avaliação</dt><dd>${esc(VERDICT[e.evaluation.veredito] || e.evaluation.veredito)}: ${esc(e.evaluation.motivo || '')}</dd>` : ''}
      </dl>
      ${e.key ? `<button class="btn-secondary" type="button" style="margin-bottom:10px" data-${e.archived ? 'unarchive' : 'archive'}="${esc(e.key)}">${icon(e.archived ? 'undo' : 'close')}${e.archived ? 'Voltar a mostrar' : 'Arquivar: não me interessa'}</button>` : ''}
      ${e.link ? `<div class="btn-row">
        <a class="btn-primary" href="${esc(e.link)}" target="_blank" rel="noopener">${icon('send')}Abrir no Telegram</a>
        <button class="btn-secondary" type="button" data-act="copy" data-link="${esc(e.link)}">${icon('external')}Copiar link</button>
      </div>` : ''}`,
  });
}

// ---------- palavras-chave ----------

const kw = { tab: 'inclusive', work: null, saved: null };
const kwDirty = () => kw.work && JSON.stringify(kw.work) !== JSON.stringify(kw.saved);

async function openKeywords() {
  const data = await api('/api/keywords');
  state.keywords = data;
  kw.saved = { inclusive: [...data.inclusive], exclusive: [...data.exclusive] };
  kw.work = { inclusive: [...data.inclusive], exclusive: [...data.exclusive] };
  kw.fresh = new Set();
  renderKeywords();
}

function renderKeywords() {
  const inc = kw.tab === 'inclusive';
  const list = kw.work[kw.tab];
  const hits = state.keywords.hits[kw.tab] || {};
  const dirty = kwDirty();
  openSheet({
    view: 'keywords',
    title: 'Palavras-chave',
    sub: `${kw.work.inclusive.length} a vigiar · ${kw.work.exclusive.length} excludentes`,
    ic: 'tag',
    body: `
      <div class="seg kw-tabs">
        <button type="button" data-kwtab="inclusive" class="${inc ? 'sel' : ''}">Disparam alerta</button>
        <button type="button" data-kwtab="exclusive" class="${inc ? '' : 'sel'}">Cancelam alerta</button>
      </div>
      <p class="kw-intro">${inc
        ? 'Qualquer uma destas, no começo de uma palavra do post, manda o alerta: <code>rato</code> acha “ratos”, não “barato”.'
        : 'Se uma destas aparecer, o alerta é cancelado mesmo que uma palavra de cima tenha batido.'}
        O número é quantas vezes ${inc ? 'disparou' : 'cancelou'} nos últimos 30 dias.</p>
      <form class="kw-add" id="kw-form">
        <input id="kw-input" type="text" placeholder="${inc ? 'Ex.: aspirador' : 'Ex.: recondicionado'}" autocomplete="off" maxlength="80">
        <button class="round-btn" type="submit" aria-label="Adicionar">${icon('plus')}</button>
      </form>
      <div class="kw-opts">
        <label class="check"><input type="checkbox" id="kw-exact"> Só a palavra exata</label>
        <span>${list.length} ${list.length === 1 ? 'palavra' : 'palavras'}</span>
      </div>
      <div class="kw-list">${list.length ? list.map((w) => {
        const n = hits[w] || 0;
        const exact = w.startsWith('"');
        return `<span class="kw ${inc ? '' : 'ex'} ${exact ? 'exact' : ''} ${kw.fresh.has(w) ? 'new' : ''}" title="${exact ? 'Só a palavra exata' : 'Também acha palavras que começam assim'}">${esc(w)}<b class="${n ? '' : 'zero'}">${n}</b>
          <button type="button" data-kwdel="${esc(w)}" aria-label="Tirar ${esc(w)}">${icon('close')}</button></span>`;
      }).join('') : '<span class="hint">Nenhuma palavra ainda.</span>'}</div>
      <p class="hint">Linha tracejada = só a palavra exata (no ficheiro fica entre aspas).</p>
      <div class="kw-foot">
        <button class="btn-primary" type="button" data-act="kw-save" ${dirty ? '' : 'disabled'}>${icon('check')}${dirty ? 'Guardar alterações' : 'Tudo guardado'}</button>
        <small>O monitor aplica as mudanças sozinho, em até 15 segundos.</small>
      </div>`,
  });
  $('#kw-input').focus({ preventScroll: true });
}

function kwAdd() {
  const input = $('#kw-input');
  let w = input.value.replace(/\s+/g, ' ').trim().toLowerCase().replace(/^"+|"+$/g, '');
  if (!w) return;
  if ($('#kw-exact').checked) w = `"${w}"`;
  const list = kw.work[kw.tab];
  if (list.includes(w)) { toast('Essa palavra já está na lista.'); return; }
  list.unshift(w);
  kw.fresh.add(w);
  const exact = $('#kw-exact').checked;
  renderKeywords();
  $('#kw-exact').checked = exact;
}

async function kwSave() {
  try {
    const data = await api('/api/keywords', { method: 'PUT', body: kw.work });
    state.keywords = data;
    kw.saved = { inclusive: [...data.inclusive], exclusive: [...data.exclusive] };
    kw.work = { inclusive: [...data.inclusive], exclusive: [...data.exclusive] };
    kw.fresh = new Set();
    renderKeywords();
    renderSummary();
    toast('Guardado. O monitor aplica em até 15 segundos.');
  } catch (err) {
    toast(`Não consegui guardar: ${err.message}`);
  }
}

// ---------- testar uma frase ----------

function openTest() {
  openSheet({
    view: 'test',
    title: 'Testar uma frase',
    sub: 'Vê se um post daria alerta com as palavras guardadas',
    ic: 'flask',
    body: `
      <textarea class="test-area" id="test-text" placeholder="Cola aqui o texto de um post…"></textarea>
      <div id="test-result"></div>`,
  });
  const area = $('#test-text');
  area.focus();
  area.addEventListener('input', () => {
    clearTimeout(openTest.timer);
    openTest.timer = setTimeout(runTest, 250);
  });
}

async function runTest() {
  const text = $('#test-text')?.value || '';
  const out = $('#test-result');
  if (!out) return;
  if (!text.trim()) { out.innerHTML = ''; return; }
  try {
    const r = await api('/api/test', { method: 'POST', body: { text } });
    const m = Object.entries(r.matched).map(([k, w]) => `<span class="tag">${termLabel(k, w)}</span>`).join('');
    const x = Object.keys(r.excluded).map((k) => `<span class="tag ex">${icon('ban')}${esc(k)}</span>`).join('');
    const view = {
      sent: ['bell', 'Daria alerta', 'Estas palavras batem:'],
      ignored: ['ban', 'Seria ignorado', 'Bate, mas uma palavra excludente cancela:'],
      none: ['bellOff', 'Não daria alerta', 'Nenhuma palavra-chave aparece neste texto.'],
    }[r.verdict];
    out.innerHTML = `<div class="verdict ${r.verdict}"><span class="v-ic">${icon(view[0])}</span>
      <div><b>${view[1]}</b><p>${view[2]}</p>${m || x ? `<div class="tags" style="margin-top:8px">${m}${x}</div>` : ''}</div></div>`;
  } catch (err) {
    out.innerHTML = `<div class="notice bad">${icon('ban')}<span>${esc(err.message)}</span></div>`;
  }
}

// ---------- estado do monitor e registo ----------

function logClass(line) {
  if (/\[MATCH\]/.test(line)) return 'l-match';
  if (/\[IGNORADO\]|\[DUPLICADO\]/.test(line)) return 'l-ign';
  if (/❌|Erro|Traceback|Error|Exception/.test(line)) return 'l-err';
  if (/✅|Conectado|Reconectado/.test(line)) return 'l-ok';
  if (/📡|🐕|conexão|reconect/i.test(line)) return 'l-net';
  return '';
}

async function openStatus(keepLog = false) {
  const st = state.status || { state: 'unknown' };
  const [ic, title, , icCls] = STATUS_VIEW[st.state] || STATUS_VIEW.unknown;
  const notice = {
    stuck: ['bad', 'O processo existe mas deixou de dar sinal. Reiniciar costuma resolver.'],
    stopped: ['bad', 'O monitor não está a correr. A tarefa agendada religa-o de 15 em 15 minutos, ou reinicia já.'],
    connecting: ['', 'Sem ligação ao Telegram neste momento; o monitor continua a tentar sozinho.'],
    unknown: ['', st.detail || 'Ainda não há estado gravado.'],
    panel: ['bad', `O painel não consegue falar com o servidor: ${st.detail || ''}`],
  }[st.state];
  const prevLog = keepLog ? $('#log-box')?.outerHTML : '';
  openSheet({
    view: 'status',
    title: `Monitor: ${title.toLowerCase()}`,
    sub: statusDetail(st),
    ic, icCls,
    wide: true,
    body: `
      ${notice ? `<div class="notice ${notice[0]}">${icon('pause')}<span>${esc(notice[1])}</span></div>` : ''}
      <div class="stat-grid">
        <div class="stat"><small>Ligado desde</small><b>${esc(st.since || '—')}</b></div>
        <div class="stat"><small>Alertas desde que arrancou</small><b>${st.alerts_session ?? '—'}</b></div>
        <div class="stat"><small>Último alerta</small><b>${esc(st.last_alert || '—')}</b></div>
        <div class="stat"><small>Último sinal</small><b>${st.age != null ? ago(Date.now() - st.age * 1000) : '—'}</b></div>
      </div>
      <div class="btn-row">
        <button class="btn-primary" type="button" data-act="restart">${icon('refresh')}Reiniciar monitor</button>
        <button class="btn-secondary" type="button" data-act="reload-log">${icon('list')}Atualizar registo</button>
      </div>
      ${prevLog || '<pre class="log-box" id="log-box">A carregar o registo…</pre>'}`,
  });
  if (!keepLog || !prevLog) loadLog();
  else { const box = $('#log-box'); if (box) box.scrollTop = box.scrollHeight; }
}

async function loadLog() {
  try {
    const { lines } = await api('/api/log?n=300');
    const box = $('#log-box');
    if (!box) return;
    box.innerHTML = lines.map((l) => `<span class="${logClass(l)}">${esc(l)}</span>`).join('\n');
    box.scrollTop = box.scrollHeight;
  } catch (err) {
    const box = $('#log-box');
    if (box) box.textContent = `Não consegui ler o registo: ${err.message}`;
  }
}

async function restart() {
  if (!confirm('Reiniciar o monitor do Telegram? Ele volta em poucos segundos e procura o que chegou entretanto.')) return;
  toast('A reiniciar o monitor…');
  try {
    await api('/api/restart', { method: 'POST', body: {} });
    setTimeout(() => refresh(), 6000);
    setTimeout(() => { refresh(); if ($('#sheet').dataset.view === 'status') loadLog(); }, 15000);
    toast('Pedido enviado. O estado atualiza dentro de segundos.');
  } catch (err) {
    toast(`Não consegui reiniciar: ${err.message}`);
  }
}

// ---------- eventos ----------

document.addEventListener('click', async (ev) => {
  const t = ev.target.closest('button, a');
  if (!t) {
    const card = ev.target.closest('.offer');
    if (card) openDetail(state.visible[Number(card.dataset.idx)]);
    return;
  }
  if (t.dataset.archive) return setArchived(t.dataset.archive, true);
  if (t.dataset.unarchive) return setArchived(t.dataset.unarchive, false);
  if (t.id === 'status-btn') return openStatus();
  if (t.id === 'sheet-close') return closeSheet();
  if (t.id === 'more') {
    state.days = state.days === 30 ? 90 : 'all';
    await loadEvents();
    return renderAll();
  }
  if (t.dataset.day) {
    state.filter.day = state.filter.day === t.dataset.day ? null : t.dataset.day;
    renderChart(); renderTerms(); renderFeed();
    return;
  }
  if (t.dataset.term) {
    state.filter.term = state.filter.term === t.dataset.term ? null : t.dataset.term;
    renderTerms(); renderFeed();
    return;
  }
  if (t.dataset.kind) {
    state.filter.kind = t.dataset.kind;
    document.querySelectorAll('#kind-seg button').forEach((b) => b.classList.toggle('sel', b === t));
    renderTerms(); renderFeed();
    return;
  }
  if (t.dataset.kwtab) { kw.tab = t.dataset.kwtab; return renderKeywords(); }
  if (t.dataset.kwdel) {
    kw.work[kw.tab] = kw.work[kw.tab].filter((w) => w !== t.dataset.kwdel);
    return renderKeywords();
  }
  switch (t.dataset.act) {
    case 'keywords': return openKeywords().catch((err) => toast(err.message));
    case 'test': return openTest();
    case 'log': await openStatus(); return;
    case 'kw-save': return kwSave();
    case 'restart': return restart();
    case 'reload-log': return loadLog();
    case 'legacy-toggle':
      state.legacyOpen = !state.legacyOpen;
      localStorage.setItem('ofertas.legacyOpen', state.legacyOpen ? '1' : '0');
      renderFeed();
      return;
    case 'clear-day': state.filter.day = null; renderChart(); renderTerms(); renderFeed(); return;
    case 'copy':
      try { await navigator.clipboard.writeText(t.dataset.link); toast('Link copiado.'); } catch { toast(t.dataset.link); }
      return;
    default:
  }
});

document.addEventListener('submit', (ev) => {
  if (ev.target.id === 'kw-form') { ev.preventDefault(); kwAdd(); }
});

$('#backdrop').addEventListener('click', () => closeSheet());
document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape') closeSheet();
  if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.classList?.contains('offer')) {
    ev.preventDefault();
    openDetail(state.visible[Number(ev.target.dataset.idx)]);
  }
});

$('#search').addEventListener('input', (ev) => {
  clearTimeout(renderFeed.timer);
  renderFeed.timer = setTimeout(() => {
    state.filter.q = ev.target.value.trim().toLowerCase();
    renderTerms(); renderFeed();
  }, 150);
});

document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });

// Pílulas para os outros sites da casa: mesma máquina, outra porta.
for (const a of document.querySelectorAll('.site-link')) {
  a.href = `http://${location.hostname}:${a.dataset.port}`;
  a.insertAdjacentHTML('afterbegin', icon(a.dataset.icon));
}

// ---------- arranque ----------

async function start() {
  $('#search-ic').innerHTML = icon('search');
  $('#sheet-close').innerHTML = icon('close');
  renderActions();
  try {
    const [, , kwData] = await Promise.all([loadEvents(), loadStatus(), api('/api/keywords')]);
    state.keywords = kwData;
  } catch (err) {
    state.status = { state: 'panel', detail: err.message };
  }
  renderStatus();
  renderAll();
  $('#loading').hidden = true;
  const newest = state.events[0] ? new Date(state.events[0].ts).getTime() : 0;
  if (newest) localStorage.setItem('ofertas.seen', String(newest));
  setInterval(() => { if (!document.hidden) refresh(); }, 20000);
}

start();
