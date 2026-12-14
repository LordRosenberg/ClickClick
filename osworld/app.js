'use strict';

const byId = (id) => document.getElementById(id);
const make = (tag, text, className) => {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (className) item.className = className;
  return item;
};
const storageKey = 'clickclick-site-language';
let language = localStorage.getItem(storageKey) === 'zh' ? 'zh' : 'en';
const t = (en, zh) => language === 'zh' ? zh : en;
const formatScore = (value) => value.toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
const status = (value) => value === 1 ? 'full' : value === 0 ? 'zero' : 'partial';
const groups = {
  chrome: ['Chrome', 'Chrome'], gimp: ['GIMP', 'GIMP'],
  libreoffice_calc: ['LibreOffice Calc', 'LibreOffice Calc'],
  libreoffice_impress: ['LibreOffice Impress', 'LibreOffice Impress'],
  libreoffice_writer: ['LibreOffice Writer', 'LibreOffice Writer'],
  multi_apps: ['Multiple apps', '跨应用'], os: ['System', '系统'],
  thunderbird: ['Thunderbird', 'Thunderbird'], vlc: ['VLC', 'VLC'],
  vs_code: ['VS Code', 'VS Code'], davinci_resolve: ['DaVinci Resolve', 'DaVinci Resolve'],
};
const groupName = (key) => t(...(groups[key] || [key, key]));
const preview = (goal) => goal.trim().split(/\s+/).slice(0, 15).join(' ');
const frameUrl = /^images\/[a-f0-9-]{36}\/[0-9]{2}\.webp$/;
const keyPattern = /^[a-f0-9-]{36}$/;
let data, selected, active, selectedStep = -1, page = 0, filter = 'all', request = 0;
const pageSize = 40;
const cache = new Map();

function localize() {
  document.documentElement.lang = language === 'zh' ? 'zh-CN' : 'en';
  document.querySelectorAll('[data-en]').forEach((el) => { el.textContent = el.dataset[language] || el.dataset.en; });
  byId('search').placeholder = language === 'zh' ? byId('search').dataset.placeholderZh : byId('search').dataset.placeholderEn;
  byId('languageToggle').textContent = t('中文', 'English');
  const current = byId('group').value;
  const values = [...new Set(data.cases.map((item) => item.group))];
  const options = [['', t('All applications', '全部应用')], ...values.map((id) => [id, groupName(id)])];
  byId('group').replaceChildren(...options.map(([value, label]) => {
    const option = make('option', label);
    option.value = value;
    return option;
  }));
  byId('group').value = current;
}

function renderList() {
  if (!data) return;
  const search = byId('search').value.trim().toLocaleLowerCase();
  const group = byId('group').value;
  const found = data.cases.filter((item) => (!group || item.group === group)
    && (filter === 'all' || filter === status(item.score))
    && (!search || [item.id, item.goal, groupName(item.group)].join(' ').toLocaleLowerCase().includes(search)));
  const pages = Math.max(1, Math.ceil(found.length / pageSize));
  page = Math.min(page, pages - 1);
  byId('caseCount').textContent = t(found.length + ' of ' + data.taskCount + ' tasks', found.length + ' / ' + data.taskCount + ' 道');
  const elements = found.slice(page * pageSize, (page + 1) * pageSize).map((item) => {
    const isSelected = item.id === selected?.id;
    const button = make('button', null, isSelected ? 'task-item case-button selected' : 'task-item case-button');
    button.type = 'button';
    button.dataset.id = item.id;
    button.setAttribute('aria-current', String(isSelected));
    button.title = item.goal;
    const label = make('span', null, 'case-copy');
    label.append(make('strong', preview(item.goal), 'case-name'), make('small', groupName(item.group) + ' · ' + item.id.slice(0, 8)));
    button.append(label, make('b', formatScore(item.score), 'case-score ' + status(item.score)));
    return button;
  });
  if (!found.length) elements.push(make('p', t('No matching tasks.', '没有匹配的用例。'), 'muted'));
  if (pages > 1) {
    const nav = make('div', null, 'current-pages');
    const back = make('button', t('Previous', '上一页'));
    const next = make('button', t('Next', '下一页'));
    back.type = next.type = 'button';
    back.disabled = page === 0;
    next.disabled = page === pages - 1;
    back.onclick = () => { page -= 1; renderList(); };
    next.onclick = () => { page += 1; renderList(); };
    nav.append(back, make('span', (page + 1) + ' / ' + pages, 'muted'), next);
    elements.push(nav);
  }
  const list = byId('taskList');
  list.replaceChildren(...elements);
  list.scrollTop = 0;
}

async function fetchTrace(id) {
  if (!keyPattern.test(id)) throw new Error('Invalid task');
  if (!cache.has(id)) {
    const work = fetch('trajectories/' + id + '.json').then((res) => {
      if (!res.ok) throw new Error('Failed to open trajectory');
      return res.json();
    });
    cache.set(id, work);
    work.catch(() => cache.delete(id));
  }
  return cache.get(id);
}

function renderDetails() {
  const detail = byId('detail');
  if (!selected) return;
  const hero = make('div', null, 'case-heading');
  hero.append(make('h3', groupName(selected.group) + ' · ' + selected.id.slice(0, 8)), make('span', formatScore(selected.score) + ' / 1', 'case-score ' + status(selected.score)));
  detail.replaceChildren(hero, make('p', selected.goal, 'task-goal'));
  if (selected.basis === 'wording') {
    const link = make('a', t('Instruction clarification ↓', '查看题面澄清 ↓'));
    link.href = '#clarifications';
    link.addEventListener('click', () => { byId('clarifications').open = true; });
    detail.append(link);
  }
  if (!active) {
    detail.append(make('p', t('Loading trajectory…', '正在加载轨迹…'), 'muted'));
    return;
  }
  if (active.failed) {
    detail.append(make('p', t('Unable to load the trajectory.', '无法加载轨迹。'), 'muted'));
    return;
  }
  const events = active.events;
  if (!events.length) {
    detail.append(make('p', t('No recorded actions for this case.', '此用例没有记录到执行动作。'), 'muted'));
    return;
  }

  const section = make('div', null, 'timeline-shell');
  const frames = events.flatMap((event, index) => frameUrl.test(event.image || '') ? [{event, index}] : []);
  const figure = make('figure', null, 'frame-view');
  const expand = make('a');
  expand.target = '_blank';
  expand.rel = 'noopener noreferrer';
  expand.setAttribute('aria-label', t('Open screenshot at full size', '打开完整截图'));
  const img = make('img');
  img.decoding = 'async';
  expand.append(img);
  figure.append(expand);
  figure.hidden = !frames.length;

  const inspector = make('div', null, 'step-inspector');
  const current = make('div', null, 'current-step');
  const stepPosition = make('div', null, 'step-position');
  const currentRole = make('span', null, 'role');
  const currentNote = make('p', null, 'step-note');
  const currentAction = make('code', null, 'step-action');
  const stepControls = make('div', null, 'step-controls');
  const prev = make('button', t('← Previous step', '← 上一步'));
  const next = make('button', t('Next step →', '下一步 →'));
  prev.type = next.type = 'button';
  stepControls.append(prev, next);
  current.append(stepPosition, currentRole, currentNote, currentAction, stepControls);

  const list = make('ol', null, 'events');
  const buttons = [];
  for (const [index, event] of events.entries()) {
    const item = make('li', null, 'event');
    const button = make('button', null, 'step-row');
    button.type = 'button';
    const label = event.note || event.goal || event.action || event.decision;
    const summary = [String(index + 1), event.role, label].filter(Boolean).join(' · ');
    button.title = summary;
    button.append(
      make('span', String(index + 1).padStart(2, '0'), 'step-number'),
      make('span', event.role, 'role-badge role-' + event.role.toLowerCase()),
      make('span', label, 'step-row-note'),
    );
    if (frameUrl.test(event.image || '')) {
      button.append(make('span', t('Screen', '截图'), 'step-has-frame'));
    }
    button.addEventListener('click', () => selectStep(index));
    buttons.push(button);
    item.append(button);
    list.append(item);
  }

  function selectStep(index, scroll = true) {
    const event = events[index];
    if (!event) return;
    selectedStep = index;

    let frame = frames[0];
    for (const candidate of frames) {
      if (candidate.index > index) break;
      frame = candidate;
    }
    if (frame) {
      if (img.getAttribute('src') !== frame.event.image) img.src = frame.event.image;
      expand.href = frame.event.image;
      img.alt = t('Desktop screenshot from step ', '桌面截图，来自步骤 ') + (frame.index + 1);
    }
    const eventText = t('Step ', '步骤 ') + (index + 1) + ' / ' + events.length;
    const frameText = frame
      ? t('Screen ', '画面 ') + (frames.indexOf(frame) + 1) + ' / ' + frames.length
        + (frame.index === index ? '' : t(' · from step ', ' · 来自步骤 ') + (frame.index + 1))
      : t('No captured screen', '此用例未保存截图');
    stepPosition.textContent = eventText + ' · ' + frameText;
    currentRole.textContent = event.role;
    currentRole.className = 'role-badge role-' + event.role.toLowerCase();
    currentNote.textContent = [event.note, event.goal].filter(Boolean).join('\n');
    currentAction.textContent = [event.action || event.decision, event.input || event.key].filter(Boolean).join(' · ');
    prev.disabled = index === 0;
    next.disabled = index + 1 === events.length;
    for (const [i, button] of buttons.entries()) button.setAttribute('aria-pressed', String(i === index));

    const selectedRow = buttons[index];
    if (scroll && selectedRow) {
      const listRect = list.getBoundingClientRect();
      const rowRect = selectedRow.getBoundingClientRect();
      if (rowRect.top < listRect.top) list.scrollTop += rowRect.top - listRect.top;
      else if (rowRect.bottom > listRect.bottom) list.scrollTop += rowRect.bottom - listRect.bottom;
    }
  }
  prev.addEventListener('click', () => selectStep(selectedStep - 1));
  next.addEventListener('click', () => selectStep(selectedStep + 1));
  inspector.append(current, list);
  section.append(figure, inspector);
  detail.append(make('h4', t('Execution timeline', '执行轨迹')), section);
  selectStep(selectedStep < 0 || selectedStep >= events.length ? (frames[0]?.index ?? 0) : selectedStep);

}

async function select(id, fromHash = false) {
  const item = data.cases.find((entry) => entry.id === id);
  if (!item) return;
  const current = ++request;
  selected = item;
  active = null;
  selectedStep = -1;
  if (!fromHash) history.replaceState(null, '', '#' + item.id);
  renderList();
  renderDetails();
  try {
    const trace = await fetchTrace(id);
    if (current !== request) return;
    active = trace;
    renderDetails();
  } catch {
    if (current === request) {
      active = {failed: true};
      renderDetails();
    }
  }
}

async function clarificationRows() {
  const rows = await Promise.all(data.cases.filter((item) => item.basis === 'wording').map(async (item) => {
    const trace = await fetchTrace(item.id);
    const tr = make('tr');
    const cell = make('th');
    cell.scope = 'row';
    const link = make('a', groupName(item.group) + ' · ' + item.id.slice(0, 8));
    link.href = '#' + item.id;
    link.onclick = (event) => {
      event.preventDefault();
      select(item.id);
      byId('explore').scrollIntoView();
    };
    cell.append(link);
    tr.append(cell, make('td', trace.clarification[language]));
    return tr;
  }));
  byId('clarificationRows').replaceChildren(...rows);
}

function navigateHash() {
  const id = decodeURIComponent(window.location.hash.slice(1));
  if (keyPattern.test(id)) select(id, true);
}

async function init() {
  try {
    const response = await fetch('data.json');
    if (!response.ok) throw new Error('Could not load task list');
    data = await response.json();
    localize();
    renderList();
    if (keyPattern.test(window.location.hash.slice(1))) navigateHash();
    else select(data.cases.find((item) => item.score === 1 && item.frames > 0).id, true);
    await clarificationRows();
  } catch {
    byId('detail').replaceChildren(make('p', t('Unable to load OSWorld results.', '无法加载 OSWorld 用例。')));
  }
}
byId('taskList').addEventListener('click', (event) => {
  const button = event.target.closest('[data-id]');
  if (button) select(button.dataset.id);
});
byId('languageToggle').addEventListener('click', () => {
  if (!data) return;
  language = language === 'zh' ? 'en' : 'zh';
  localStorage.setItem(storageKey, language);
  localize();
  renderList();
  renderDetails();
  clarificationRows();
});
const resetPage = () => { page = 0; renderList(); };
byId('search').addEventListener('input', resetPage);
byId('group').addEventListener('change', resetPage);
for (const button of document.querySelectorAll('[data-filter]')) {
  button.addEventListener('click', () => {
    filter = button.dataset.filter;
    for (const peer of document.querySelectorAll('[data-filter]')) {
      peer.setAttribute('aria-pressed', String(peer === button));
      peer.classList.toggle('active', peer === button);
    }
    resetPage();
  });
}
document.querySelector('[data-filter="all"]').classList.add('active');
window.addEventListener('hashchange', () => { if (data) navigateHash(); });
init();
