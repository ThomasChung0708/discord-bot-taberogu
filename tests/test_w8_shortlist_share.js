/* Wave 8-3 contract tests: paper-notebook shortlist selection and ?ids= sharing across / and /map. */
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeClassList(el) {
  const getSet = () => new Set((el.className || '').split(/\s+/).filter(Boolean));
  const sync = set => { el.className = Array.from(set).join(' '); };
  return {
    add(...names) { const s = getSet(); names.forEach(n => s.add(n)); sync(s); },
    remove(...names) { const s = getSet(); names.forEach(n => s.delete(n)); sync(s); },
    contains(name) { return getSet().has(name); },
    toggle(name, force) {
      const s = getSet();
      const has = s.has(name);
      const next = force === undefined ? !has : Boolean(force);
      if (next) s.add(name); else s.delete(name);
      sync(s);
      return next;
    },
  };
}

function makeNode(tag = 'div') {
  const el = {
    tagName: tag.toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    checked: false,
    hidden: false,
    disabled: false,
    clientWidth: 640,
    clientHeight: 440,
    children: [],
    dataset: {},
    attrs: {},
    style: {},
    handlers: {},
    focused: 0,
    scrolled: 0,
    addEventListener(type, fn) { (this.handlers[type] ??= []).push(fn); },
    append(...items) {
      for (const item of items) {
        if (item && typeof item === 'object') item.parentNode = this;
        this.children.push(item);
      }
    },
    prepend(...items) {
      for (let i = items.length - 1; i >= 0; i--) {
        const item = items[i];
        if (item && typeof item === 'object') item.parentNode = this;
        this.children.unshift(item);
      }
    },
    replaceChildren(...items) {
      this.children = [];
      this.append(...items);
    },
    setAttribute(key, value) {
      this.attrs[key] = String(value);
      if (key === 'id') this.id = String(value);
    },
    getAttribute(key) {
      return Object.hasOwn(this.attrs, key) ? this.attrs[key] : null;
    },
    removeAttribute(key) { delete this.attrs[key]; },
    focus() { this.focused += 1; },
    scrollIntoView() { this.scrolled += 1; },
    showModal() { this.open = true; },
    setPointerCapture() {},
    releasePointerCapture() {},
    closest(selector) {
      if (selector === '.map-pin' && this.classList.contains('map-pin')) return this;
      return this.parentNode && this.parentNode.closest ? this.parentNode.closest(selector) : null;
    },
    querySelectorAll() { return []; },
  };
  el.classList = makeClassList(el);
  return el;
}

function makeSelectNode() {
  const el = makeNode('select');
  let selected = '';
  const syncValue = () => {
    const values = el.children.map(option => String(option.value ?? ''));
    if (!values.includes(selected)) selected = values[0] ?? '';
  };
  const origReplace = el.replaceChildren.bind(el);
  el.replaceChildren = (...items) => { origReplace(...items); syncValue(); };
  Object.defineProperty(el, 'value', {
    get: () => selected,
    set: next => {
      const candidate = String(next);
      const values = el.children.map(option => String(option.value ?? ''));
      if (values.includes(candidate)) selected = candidate;
      else selected = values[0] ?? '';
    },
  });
  return el;
}

function findAll(root, pred, out = []) {
  if (!root || typeof root !== 'object') return out;
  if (pred(root)) out.push(root);
  for (const child of root.children || []) findAll(child, pred, out);
  return out;
}

async function settle() {
  for (let i = 0; i < 16; i++) await Promise.resolve();
}

async function clickNode(target, {bubble = true} = {}) {
  let stopped = false;
  const event = {
    target,
    preventDefault() {},
    stopPropagation() { stopped = true; },
  };
  let cur = target;
  while (cur) {
    for (const fn of cur.handlers.click || []) fn(event);
    if (!bubble || stopped) break;
    cur = cur.parentNode || null;
  }
  await settle();
  return {stopped};
}

async function fireEvent(target, type, extra = {}) {
  for (const fn of target.handlers[type] || []) {
    fn({target, preventDefault() {}, stopPropagation() {}, ...extra});
  }
  await settle();
}

function makeFakeTimers() {
  const timers = new Map();
  let nextId = 1;
  return {
    setTimeout(fn, delay) {
      const id = nextId++;
      timers.set(id, {fn, delay});
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    flush() {
      for (const [id, entry] of Array.from(timers.entries())) {
        timers.delete(id);
        entry.fn();
      }
    },
  };
}

function buildPublicRig({
  initialUrl = 'http://fixture/',
  shops = [],
  areas = ['新宿', '渋谷', '銀座'],
  categories = ['拉麵', '咖啡廳', '壽司'],
  clipboard = null,
  language = 'zh',
} = {}) {
  const nodes = new Map();
  const template = fs.readFileSync('templates/public.html', 'utf8');
  for (const match of template.matchAll(/<([a-z]+)\b[^>]*\bid="([^"]+)"[^>]*>/gi)) {
    const [, tag, id] = match;
    const item = tag.toLowerCase() === 'select' ? makeSelectNode() : makeNode(tag);
    item.id = id;
    const zhMatch = match[0].match(/data-zh="([^"]+)"/);
    const jaMatch = match[0].match(/data-ja="([^"]+)"/);
    if (zhMatch) item.dataset.zh = zhMatch[1];
    if (jaMatch) item.dataset.ja = jaMatch[1];
    if (/\bhidden\b/.test(match[0])) item.hidden = true;
    if (id === 'shopDetail') {
      item.close = () => {
        if (!item.open) return;
        item.open = false;
        for (const fn of item.handlers.close || []) fn();
      };
    }
    nodes.set(id, item);
  }
  const opt = (value = '') => Object.assign(makeNode('option'), {value});
  nodes.get('area').replaceChildren(opt(''));
  nodes.get('category').replaceChildren(opt(''));
  nodes.get('visitStatus').replaceChildren(opt(''), opt('wishlist'), opt('visited'));

  const langButtons = ['zh', 'ja'].map(lang => Object.assign(makeNode('button'), {dataset: {language: lang}}));
  const docHandlers = {};
  const winHandlers = {};
  const storage = new Map([['tabelogLanguage', language]]);
  const document = {
    documentElement: {},
    body: {dataset: {page: 'public'}},
    getElementById(id) {
      assert(nodes.has(id), `Unknown public node #${id}`);
      return nodes.get(id);
    },
    querySelectorAll(selector) {
      if (selector === '[data-language]') return langButtons;
      if (selector === '[data-zh]') return Array.from(nodes.values()).filter(item => 'zh' in item.dataset);
      if (selector === '[data-testid="shop-open"]') return nodes.get('grid').children;
      return [];
    },
    addEventListener(type, fn) { (docHandlers[type] ??= []).push(fn); },
    dispatchEvent(event) { for (const fn of docHandlers[event.type] || []) fn(event); },
    createElement: makeNode,
    createTextNode: value => ({textContent: String(value)}),
  };

  const parsed = new URL(initialUrl);
  const location = {href: parsed.href, search: parsed.search, pathname: parsed.pathname};
  const replaceCalls = [];
  const history = {
    replaceState(_state, _title, nextUrl) {
      const resolved = new URL(String(nextUrl), location.href);
      location.href = resolved.href;
      location.search = resolved.search;
      location.pathname = resolved.pathname;
      replaceCalls.push(resolved.href);
    },
  };
  const windowObj = {
    addEventListener(type, fn) { (winHandlers[type] ??= []).push(fn); },
    dispatchPopstate(nextUrl) {
      const resolved = new URL(nextUrl, location.href);
      location.href = resolved.href;
      location.search = resolved.search;
      location.pathname = resolved.pathname;
      for (const fn of winHandlers.popstate || []) fn({type: 'popstate'});
    },
  };
  const timers = makeFakeTimers();
  const context = {
    document,
    window: windowObj,
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    URL,
    URLSearchParams,
    Event,
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    AbortController,
    location,
    history,
    console,
  };
  if (clipboard !== null) context.navigator = {clipboard};

  vm.runInNewContext(fs.readFileSync('static/js/notebook.js', 'utf8'), context);
  context.Notebook = context.window.Notebook;
  context.Notebook.debounce = fn => fn;

  const requests = [];
  context.Notebook.request = async url => {
    requests.push(url);
    if (url.startsWith('/api/restaurants?')) {
      const u = new URL(url, 'http://fixture');
      const kw = (u.searchParams.get('keyword') || '').toLowerCase();
      const area = u.searchParams.get('area') || '';
      const category = u.searchParams.get('category') || '';
      const visit = u.searchParams.get('visit_status') || '';
      const openNow = u.searchParams.get('open_now') === '1';
      const openSunday = u.searchParams.get('open_sunday') === '1';
      const filtered = shops.filter(shop => {
        if (kw && !`${shop.name} ${shop.area || ''} ${shop.category || ''}`.toLowerCase().includes(kw)) return false;
        if (area && shop.area !== area) return false;
        if (category && shop.category !== category) return false;
        if (visit && (shop.visit_status || 'wishlist') !== visit) return false;
        if (openNow && shop.is_open_now !== true) return false;
        if (openSunday && shop.is_open_sunday !== true) return false;
        return true;
      });
      return {restaurants: structuredClone(filtered), areas: structuredClone(areas), categories: structuredClone(categories)};
    }
    if (url.endsWith('/comments')) return {comments: []};
    const id = url.split('/').pop();
    return structuredClone(shops.find(shop => String(shop.id) === id));
  };

  vm.runInNewContext(fs.readFileSync('static/js/public.js', 'utf8'), context);
  return {
    get: id => nodes.get(id),
    location,
    replaceCalls,
    requests,
    langButtons: {zh: langButtons[0], ja: langButtons[1]},
    flushTimers: timers.flush,
    popstate: async nextUrl => { windowObj.dispatchPopstate(nextUrl); await settle(); },
  };
}

function buildMapRig({
  initialUrl = 'http://fixture/map',
  shops = [],
  areas = [],
  categories = [],
  clipboard = null,
  language = 'zh',
} = {}) {
  const html = fs.readFileSync('templates/map.html', 'utf8');
  const nodes = new Map();
  for (const match of html.matchAll(/<([a-z]+)\b[^>]*\bid="([^"]+)"[^>]*>/gi)) {
    const [, tag, id] = match;
    const item = tag.toLowerCase() === 'select' ? makeSelectNode() : makeNode(tag);
    item.id = id;
    const zhMatch = match[0].match(/data-zh="([^"]+)"/);
    const jaMatch = match[0].match(/data-ja="([^"]+)"/);
    if (zhMatch) item.dataset.zh = zhMatch[1];
    if (jaMatch) item.dataset.ja = jaMatch[1];
    if (/\bhidden\b/.test(match[0])) item.hidden = true;
    nodes.set(id, item);
  }
  nodes.get('myMapsFrame').setAttribute('src', '');
  nodes.get('mapContainer').dataset.googleMapsApiKey = '';
  nodes.get('googleMapCanvas').hidden = true;

  const langButtons = ['zh', 'ja'].map(lang => Object.assign(makeNode('button'), {dataset: {language: lang}}));
  const docHandlers = {};
  const winHandlers = {};
  const storage = new Map([['tabelogLanguage', language]]);

  const document = {
    documentElement: {},
    head: {children: [], appendChild(n) { this.children.push(n); return n; }},
    body: {dataset: {page: 'map'}},
    getElementById(id) {
      assert(nodes.has(id), `Unknown map node #${id}`);
      return nodes.get(id);
    },
    querySelectorAll(selector) {
      if (selector === '[data-language]') return langButtons;
      if (selector === '[data-zh]') return Array.from(nodes.values()).filter(item => 'zh' in item.dataset);
      return [];
    },
    addEventListener(type, fn) { (docHandlers[type] ??= []).push(fn); },
    dispatchEvent(event) { for (const fn of docHandlers[event.type] || []) fn(event); },
    createElement: makeNode,
    createTextNode: text => ({textContent: String(text)}),
  };

  const parsed = new URL(initialUrl);
  const location = {href: parsed.href, search: parsed.search, pathname: parsed.pathname};
  const replaceCalls = [];
  const history = {
    replaceState(_state, _title, nextUrl) {
      const resolved = new URL(String(nextUrl), location.href);
      location.href = resolved.href;
      location.search = resolved.search;
      location.pathname = resolved.pathname;
      replaceCalls.push(resolved.href);
    },
  };
  const windowObj = {
    addEventListener(type, fn) { (winHandlers[type] ??= []).push(fn); },
    dispatchPopstate(nextUrl) {
      const resolved = new URL(nextUrl, location.href);
      location.href = resolved.href;
      location.search = resolved.search;
      location.pathname = resolved.pathname;
      for (const fn of winHandlers.popstate || []) fn({type: 'popstate'});
    },
  };
  const timers = makeFakeTimers();
  const context = {
    document,
    window: windowObj,
    navigator: clipboard === null ? {} : {clipboard},
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    URL,
    URLSearchParams,
    Event,
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    requestAnimationFrame: fn => { fn(); return 0; },
    AbortController,
    location,
    history,
    console,
  };

  vm.runInNewContext(fs.readFileSync('static/js/notebook.js', 'utf8'), context);
  context.Notebook = context.window.Notebook;
  context.Notebook.debounce = fn => fn;
  context.Notebook.request = async url => {
    assert.equal(url, '/api/restaurants');
    return {restaurants: structuredClone(shops), areas: structuredClone(areas), categories: structuredClone(categories)};
  };

  vm.runInNewContext(fs.readFileSync('static/js/map.js', 'utf8'), context);
  return {
    get: id => nodes.get(id),
    location,
    replaceCalls,
    langButtons: {zh: langButtons[0], ja: langButtons[1]},
    flushTimers: timers.flush,
    popstate: async nextUrl => { windowObj.dispatchPopstate(nextUrl); await settle(); },
  };
}

const SAMPLE_SHOPS = [
  {id: 12, name: '新宿濃湯拉麵', area: '新宿', category: '拉麵', visit_status: 'visited', is_open_now: true, is_open_sunday: true, latitude: 35.6895, longitude: 139.6917},
  {id: 35, name: '渋谷手沖喫茶', area: '渋谷', category: '咖啡廳', visit_status: 'wishlist', is_open_now: true, is_open_sunday: false, latitude: 35.6580, longitude: 139.7016},
  {id: 63, name: '銀座江戶前壽司', area: '銀座', category: '壽司', visit_status: 'wishlist', is_open_now: false, is_open_sunday: true, latitude: 35.6717, longitude: 139.7649},
  {id: 88, name: '新宿深夜居酒屋', area: '新宿', category: '居酒屋', visit_status: 'visited', is_open_now: false, is_open_sunday: true, latitude: 35.6938, longitude: 139.7034},
  {id: 99, name: '大阪章魚燒', area: '大阪', category: '小吃', visit_status: 'wishlist', is_open_now: true, is_open_sunday: true, latitude: 34.6937, longitude: 135.5023},
];

async function testPublicHydrationAndFilters() {
  const copied = [];
  const rig = buildPublicRig({
    initialUrl: 'http://fixture/?ids=12,35,63,35,abc,-1,0',
    shops: SAMPLE_SHOPS,
    clipboard: {writeText: async text => copied.push(text)},
  });
  await settle();

  assert.equal(rig.get('shortlistBar').hidden, false, 'Shortlist bar is visible when ?ids= has valid IDs');
  assert.equal(rig.get('shortlistCount').textContent, '已選 3 間候選');
  assert.equal(rig.get('shortlistOnly').getAttribute('aria-pressed'), 'true', 'shortlistOnly auto-enabled on ?ids= load');
  assert.equal(rig.get('openShortlistMap').href, '/map?ids=12,35,63');
  assert.deepEqual(
    rig.get('grid').children.map(row => row.dataset.shopId),
    ['12', '35', '63'],
    'Rendered list filters to sanitized deduplicated [12,35,63]'
  );

  // Combine shortlistOnly with search/area/category/visit filters
  rig.get('area').value = '新宿';
  await fireEvent(rig.get('area'), 'change');
  assert.deepEqual(
    rig.get('grid').children.map(row => row.dataset.shopId),
    ['12'],
    'shortlistOnly combines with area filter (excludes non-shortlisted新宿 shop 88)'
  );

  // Toggle shortlistOnly off -> reveals all matching 新宿 shops (12 and 88)
  await clickNode(rig.get('shortlistOnly'));
  assert.equal(rig.get('shortlistOnly').getAttribute('aria-pressed'), 'false');
  assert.deepEqual(
    rig.get('grid').children.map(row => row.dataset.shopId),
    ['12', '88'],
    'Disabling shortlistOnly shows all matching shops while keeping shortlist selections'
  );
  assert.equal(rig.get('shortlistCount').textContent, '已選 3 間候選');

  // Toggle shortlistOnly back on and clear area filter
  await clickNode(rig.get('shortlistOnly'));
  rig.get('area').value = '';
  await fireEvent(rig.get('area'), 'change');
  rig.get('visitStatus').value = 'wishlist';
  await fireEvent(rig.get('visitStatus'), 'change');
  assert.deepEqual(rig.get('grid').children.map(row => row.dataset.shopId), ['35', '63'], 'shortlistOnly combines with visit filter');

  rig.get('visitStatus').value = '';
  await fireEvent(rig.get('visitStatus'), 'change');
  rig.get('keyword').value = '手沖';
  await fireEvent(rig.get('keyword'), 'input');
  assert.deepEqual(rig.get('grid').children.map(row => row.dataset.shopId), ['35'], 'shortlistOnly combines with keyword search');

  rig.get('keyword').value = '';
  await fireEvent(rig.get('keyword'), 'input');

  // Copy canonical shortlist link + language switch + timer reset
  await clickNode(rig.get('copyShortlistLink'));
  assert.equal(copied.at(-1), 'http://fixture/?ids=12,35,63', 'Copies canonical /?ids= URL');
  assert.equal(rig.get('copyShortlistLink').textContent, '已複製連結');
  assert(rig.get('copyShortlistLink').classList.contains('is-copied'));

  await clickNode(rig.langButtons.ja);
  assert.equal(rig.get('shortlistCount').textContent, '候補 3 軒');
  assert.equal(rig.get('shortlistOnly').textContent, '候補のみ');
  assert.equal(rig.get('openShortlistMap').textContent, '候補を地図で見る');
  assert.equal(rig.get('clearShortlist').textContent, '選択を解除');
  assert.equal(rig.get('copyShortlistLink').textContent, 'コピーしました');
  rig.flushTimers();
  assert.equal(rig.get('copyShortlistLink').textContent, '候補リンクをコピー');

  // Clear shortlist removes ids from URL and restores full list
  await clickNode(rig.get('clearShortlist'));
  assert.equal(rig.get('shortlistBar').hidden, true);
  assert.equal(new URL(rig.location.href).searchParams.has('ids'), false, 'clearShortlist removes ids from URL');
  assert.deepEqual(rig.get('grid').children.map(row => row.dataset.shopId), ['12', '35', '63', '88', '99']);
}

async function testPublicCardToggleDetailSyncAndPopstate() {
  const rig = buildPublicRig({
    initialUrl: 'http://fixture/',
    shops: SAMPLE_SHOPS,
    clipboard: {writeText: async () => { throw new Error('clipboard denied'); }},
  });
  await settle();

  assert.equal(rig.get('shortlistBar').hidden, true, 'Shortlist bar hidden initially when empty');

  // Clicking shop card shortlist toggle does NOT open #shopDetail
  const row12 = rig.get('grid').children.find(r => r.dataset.shopId === '12');
  const toggle12 = findAll(row12, n => n.dataset?.testid === 'shortlist-toggle')[0];
  assert.equal(toggle12.getAttribute('aria-pressed'), 'false');
  assert.equal(toggle12.textContent, '加入候選');

  const clickResult = await clickNode(toggle12);
  assert.equal(clickResult.stopped, true, 'Card shortlist click stops propagation');
  assert.equal(Boolean(rig.get('shopDetail').open), false, 'Card shortlist click does not open #shopDetail');
  assert.equal(rig.get('shortlistBar').hidden, false);
  assert.equal(rig.get('shortlistCount').textContent, '已選 1 間候選');
  assert.equal(rig.get('openShortlistMap').href, '/map?ids=12');
  assert.equal(new URL(rig.location.href).searchParams.get('ids'), '12');

  const toggle12After = findAll(rig.get('grid').children.find(r => r.dataset.shopId === '12'), n => n.dataset?.testid === 'shortlist-toggle')[0];
  assert.equal(toggle12After.getAttribute('aria-pressed'), 'true');
  assert.equal(toggle12After.textContent, '已入候選');

  // Open detail dialog for shop 35 and toggle shortlist from inside dialog
  const row35 = rig.get('grid').children.find(r => r.dataset.shopId === '35');
  await clickNode(row35);
  assert.equal(rig.get('shopDetail').open, true, 'Clicking card opens detail dialog');
  const detailToggle = findAll(rig.get('detailContent'), n => n.dataset?.testid === 'detail-shortlist-toggle')[0];
  assert(detailToggle, 'Detail dialog includes shortlist toggle');
  assert.equal(detailToggle.getAttribute('aria-pressed'), 'false');

  await clickNode(detailToggle);
  assert.equal(detailToggle.getAttribute('aria-pressed'), 'true');
  assert.equal(detailToggle.textContent, '已入候選');
  assert.equal(rig.get('shortlistCount').textContent, '已選 2 間候選');
  assert.equal(rig.get('openShortlistMap').href, '/map?ids=12,35');
  assert.equal(new URL(rig.location.href).searchParams.get('ids'), '12,35');

  // Clipboard rejection fallback on /
  await clickNode(rig.get('copyShortlistLink'));
  assert.equal(rig.get('shortlistShareStatus').hidden, false, 'Rejected clipboard reveals inline fallback');
  assert(rig.get('shortlistShareStatus').textContent.includes('無法自動複製'));
  await clickNode(rig.langButtons.ja);
  assert(rig.get('shortlistShareStatus').textContent.includes('自動コピーできませんでした'));

  // Missing clipboard fallback on /
  const noClipRig = buildPublicRig({initialUrl: 'http://fixture/?ids=12', shops: SAMPLE_SHOPS, clipboard: null});
  await settle();
  await clickNode(noClipRig.get('copyShortlistLink'));
  assert.equal(noClipRig.get('shortlistShareStatus').hidden, false);
  assert(noClipRig.get('shortlistShareStatus').textContent.includes('無法自動複製'));

  // popstate restores shortlistIds and shortlistOnly cleanly without duplicating history entries
  const replaceCountBefore = rig.replaceCalls.length;
  const listReqBefore = rig.requests.filter(u => u.startsWith('/api/restaurants?')).length;
  await rig.popstate('http://fixture/?ids=63,88');
  assert.equal(rig.replaceCalls.length, replaceCountBefore, 'popstate does not replace history');
  assert.equal(rig.requests.filter(u => u.startsWith('/api/restaurants?')).length, listReqBefore, 'popstate changing only ids does not refetch list');
  assert.equal(rig.get('shortlistOnly').getAttribute('aria-pressed'), 'true');
  assert.equal(rig.get('openShortlistMap').href, '/map?ids=63,88');
  assert.deepEqual(rig.get('grid').children.map(r => r.dataset.shopId), ['63', '88']);

  // popstate to empty clears shortlist
  await rig.popstate('http://fixture/');
  assert.equal(rig.get('shortlistBar').hidden, true);
  assert.equal(rig.get('shortlistOnly').getAttribute('aria-pressed'), 'false');
  assert.deepEqual(rig.get('grid').children.map(r => r.dataset.shopId), ['12', '35', '63', '88', '99']);
}

async function testMapShortlistFlow() {
  const copied = [];
  const rig = buildMapRig({
    initialUrl: 'http://fixture/map?ids=12,35,63,35,abc,-1,0',
    shops: SAMPLE_SHOPS,
    clipboard: {writeText: async text => copied.push(text)},
  });
  await settle();

  assert.equal(rig.get('mapShortlistBar').hidden, false, 'Map shortlist bar visible for valid ?ids=');
  assert.equal(rig.get('mapShortlistCount').textContent, '候選清單 3 間');
  assert.equal(rig.get('backToShortlistList').href, '/?ids=12,35,63');
  assert.deepEqual(rig.get('mapPins').children.map(p => p.dataset.shopId), ['12', '35', '63']);
  assert.deepEqual(rig.get('mapList').children.map(e => e.dataset.shopId), ['12', '35', '63']);

  // Bounds fit to Tokyo shortlisted pins (not Osaka shop 99)
  const shortlistLat = Number(rig.get('interactiveMap').dataset.centerLat);
  const shortlistZoom = Number(rig.get('interactiveMap').dataset.zoom);
  assert(shortlistLat > 35.6 && shortlistLat < 35.75, 'Map centers on Tokyo shortlist bounds');

  // Combinable with map filters
  rig.get('mapVisitStatus').value = 'wishlist';
  await fireEvent(rig.get('mapVisitStatus'), 'change');
  assert.deepEqual(rig.get('mapList').children.map(e => e.dataset.shopId), ['35', '63']);
  rig.get('mapVisitStatus').value = '';
  await fireEvent(rig.get('mapVisitStatus'), 'change');

  // Copy canonical /map?ids= link + ja switch + timer reset
  await clickNode(rig.get('copyMapShortlistLink'));
  assert.equal(copied.at(-1), 'http://fixture/map?ids=12,35,63');
  assert.equal(rig.get('copyMapShortlistLink').textContent, '已複製連結');
  await clickNode(rig.langButtons.ja);
  assert.equal(rig.get('mapShortlistCount').textContent, '候補リスト 3 軒');
  assert.equal(rig.get('backToShortlistList').textContent, '一覧で見る');
  assert.equal(rig.get('clearMapShortlist').textContent, 'すべてのお店を表示');
  assert.equal(rig.get('copyMapShortlistLink').textContent, 'コピーしました');
  rig.flushTimers();
  assert.equal(rig.get('copyMapShortlistLink').textContent, '候補地図リンクをコピー');
  await clickNode(rig.langButtons.zh);

  // Select shop 35 and toggle shortlist off from #selectedShop, then re-add from #selectedShop
  const entry35 = rig.get('mapList').children.find(e => e.dataset.shopId === '35');
  const select35Btn = findAll(entry35, n => n.tagName === 'BUTTON')[0];
  await clickNode(select35Btn);
  const selectedToggle = findAll(rig.get('selectedShop'), n => n.dataset?.testid === 'map-selected-shortlist-toggle')[0];
  assert(selectedToggle, '#selectedShop includes shortlist toggle');
  assert.equal(selectedToggle.getAttribute('aria-pressed'), 'true');

  await clickNode(selectedToggle);
  assert.equal(new URL(rig.location.href).searchParams.get('ids'), '12,63', 'Removing from #selectedShop updates ?ids=');
  assert.equal(rig.get('backToShortlistList').href, '/?ids=12,63');
  assert.deepEqual(rig.get('mapList').children.map(e => e.dataset.shopId), ['12', '63']);

  const selectedToggleAfter = findAll(rig.get('selectedShop'), n => n.dataset?.testid === 'map-selected-shortlist-toggle')[0];
  assert.equal(selectedToggleAfter.getAttribute('aria-pressed'), 'false');
  await clickNode(selectedToggleAfter);
  assert.equal(new URL(rig.location.href).searchParams.get('ids'), '12,63,35', 'Re-adding from #selectedShop updates ?ids=');
  assert.deepEqual(rig.get('mapList').children.map(e => e.dataset.shopId), ['12', '35', '63']);

  // Toggle shortlist off from #mapList row button
  const entry63 = rig.get('mapList').children.find(e => e.dataset.shopId === '63');
  const row63Toggle = findAll(entry63, n => n.dataset?.testid === 'map-row-shortlist-toggle')[0];
  await clickNode(row63Toggle);
  assert.equal(new URL(rig.location.href).searchParams.get('ids'), '12,35');
  assert.deepEqual(rig.get('mapList').children.map(e => e.dataset.shopId), ['12', '35']);

  // clearMapShortlist removes ids, hides bar, restores all shops, and refits to include Osaka (lower zoom)
  await clickNode(rig.get('clearMapShortlist'));
  assert.equal(rig.get('mapShortlistBar').hidden, true);
  assert.equal(new URL(rig.location.href).searchParams.has('ids'), false);
  assert.deepEqual(rig.get('mapList').children.map(e => e.dataset.shopId), ['12', '35', '63', '88', '99']);
  const allZoom = Number(rig.get('interactiveMap').dataset.zoom);
  assert(allZoom < shortlistZoom, 'Clearing map shortlist refits bounds across Tokyo + Osaka');

  // popstate on /map restores shortlistIds
  const replaceBeforePop = rig.replaceCalls.length;
  await rig.popstate('http://fixture/map?ids=88,99');
  assert.equal(rig.replaceCalls.length, replaceBeforePop, 'map popstate does not push/replace history');
  assert.equal(rig.get('mapShortlistBar').hidden, false);
  assert.equal(rig.get('mapShortlistCount').textContent, '候選清單 2 間');
  assert.equal(rig.get('backToShortlistList').href, '/?ids=88,99');
  assert.deepEqual(rig.get('mapPins').children.map(p => p.dataset.shopId), ['88', '99']);

  // Clipboard rejection fallback on /map
  const rejectRig = buildMapRig({
    initialUrl: 'http://fixture/map?ids=12,35',
    shops: SAMPLE_SHOPS,
    clipboard: {writeText: async () => { throw new Error('denied'); }},
  });
  await settle();
  await clickNode(rejectRig.get('copyMapShortlistLink'));
  assert.equal(rejectRig.get('mapShortlistShareStatus').hidden, false);
  assert(rejectRig.get('mapShortlistShareStatus').textContent.includes('無法自動複製'));
  await clickNode(rejectRig.langButtons.ja);
  assert(rejectRig.get('mapShortlistShareStatus').textContent.includes('自動コピーできませんでした'));

  // Missing clipboard fallback on /map
  const noClipMap = buildMapRig({initialUrl: 'http://fixture/map?ids=12', shops: SAMPLE_SHOPS, clipboard: null});
  await settle();
  await clickNode(noClipMap.get('copyMapShortlistLink'));
  assert.equal(noClipMap.get('mapShortlistShareStatus').hidden, false);
  assert(noClipMap.get('mapShortlistShareStatus').textContent.includes('無法自動複製'));
}

async function testCapOfFiftyIds() {
  const manyShops = Array.from({length: 65}, (_, i) => ({
    id: i + 1,
    name: `店家 ${i + 1}`,
    area: '東京',
    category: '拉麵',
    visit_status: 'wishlist',
    latitude: 35.68 + i * 0.001,
    longitude: 139.70 + i * 0.001,
  }));
  const sixtyIds = Array.from({length: 60}, (_, i) => i + 1).join(',');

  const pubRig = buildPublicRig({initialUrl: `http://fixture/?ids=${sixtyIds}`, shops: manyShops});
  await settle();
  assert.equal(pubRig.get('shortlistCount').textContent, '已選 50 間候選', 'Public URL parsing caps at 50 IDs');
  assert.equal(pubRig.get('grid').children.length, 50);
  // Turn off shortlistOnly and attempt to add 51st shop -> capped at 50
  await clickNode(pubRig.get('shortlistOnly'));
  const row61 = pubRig.get('grid').children.find(r => r.dataset.shopId === '61');
  const toggle61 = findAll(row61, n => n.dataset?.testid === 'shortlist-toggle')[0];
  await clickNode(toggle61);
  assert.equal(pubRig.get('shortlistCount').textContent, '已選 50 間候選', 'Interactive toggle respects 50 ID cap');

  const mapRig = buildMapRig({initialUrl: `http://fixture/map?ids=${sixtyIds}`, shops: manyShops});
  await settle();
  assert.equal(mapRig.get('mapShortlistCount').textContent, '候選清單 50 間', 'Map URL parsing caps at 50 IDs');
  assert.equal(mapRig.get('mapList').children.length, 50);
}

(async () => {
  await testPublicHydrationAndFilters();
  await testPublicCardToggleDetailSyncAndPopstate();
  await testMapShortlistFlow();
  await testCapOfFiftyIds();
  console.log('PASS w8 shortlist & ?ids= share: sanitization, card/detail/map toggles, filters, clipboard fallback, popstate, 50-ID cap');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
