"""Offline tests for Wave 2A-4 self-hosted interactive map (/map)."""

import json
import subprocess
import unittest
from unittest.mock import patch

import test_round3_split as split


ROOT = split.ROOT


NODE_MAP_HARNESS = r"""
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeClassList(el) {
  const set = () => new Set((el.className || '').split(/\s+/).filter(Boolean));
  const sync = s => { el.className = Array.from(s).join(' '); };
  return {
    add(...names) { const s = set(); names.forEach(n => s.add(n)); sync(s); },
    remove(...names) { const s = set(); names.forEach(n => s.delete(n)); sync(s); },
    contains(name) { return set().has(name); },
    toggle(name, force) {
      const s = set();
      const has = s.has(name);
      const next = force === undefined ? !has : Boolean(force);
      if (next) s.add(name); else s.delete(name);
      sync(s);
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
    setPointerCapture() {},
    releasePointerCapture() {},
    closest(selector) {
      if (selector === '.map-pin' && this.classList.contains('map-pin')) return this;
      return this.parentNode && this.parentNode.closest ? this.parentNode.closest(selector) : null;
    },
  };
  el.classList = makeClassList(el);
  return el;
}

function collectText(node) {
  if (!node) return '';
  return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ');
}

function findAll(node, pred, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (pred(node)) out.push(node);
  for (const child of node.children || []) findAll(child, pred, out);
  return out;
}

async function settle() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

async function fire(target, type, event = {}) {
  for (const fn of target.handlers[type] || []) {
    fn({target, preventDefault() {}, stopPropagation() {}, ...event});
  }
  await settle();
}

function buildMapEnv({
  shops,
  areas = [],
  categories = [],
  search = '',
  embedSrc = '',
  googleMapsApiKey = '',
  googleMapsMock = null,
  geolocation = undefined,
  language = 'zh',
} = {}) {
  const html = fs.readFileSync('templates/map.html', 'utf8');
  const nodes = new Map();
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    const el = makeNode();
    el.id = match[1];
    nodes.set(match[1], el);
  }
  nodes.get('myMapsFrame').setAttribute('src', embedSrc);
  nodes.get('mapContainer').dataset.googleMapsApiKey = googleMapsApiKey;
  nodes.get('googleMapCanvas').hidden = true;
  const docHandlers = {};
  const winHandlers = {};
  const injectedScripts = [];
  const head = {
    children: injectedScripts,
    appendChild(node) { injectedScripts.push(node); return node; },
    append(...items) { injectedScripts.push(...items); },
  };
  const storage = new Map([['tabelogLanguage', language]]);
  const replacedUrls = [];
  const zhBtn = makeNode('button');
  zhBtn.dataset.language = 'zh';
  const jaBtn = makeNode('button');
  jaBtn.dataset.language = 'ja';

  const document = {
    documentElement: {},
    head,
    body: {dataset: {page: 'map'}, appendChild(node) { injectedScripts.push(node); return node; }},
    getElementById(id) {
      assert(nodes.has(id), `Unknown node #${id}`);
      return nodes.get(id);
    },
    querySelectorAll(selector) {
      if (selector === '[data-language]') return [zhBtn, jaBtn];
      return [];
    },
    addEventListener(type, fn) { (docHandlers[type] ??= []).push(fn); },
    dispatchEvent(event) {
      for (const fn of docHandlers[event.type] || []) fn(event);
    },
    createElement: makeNode,
    createTextNode: text => ({textContent: String(text)}),
  };

  const windowObj = {
    addEventListener(type, fn) { (winHandlers[type] ??= []).push(fn); },
  };
  if (googleMapsMock) {
    windowObj.google = {maps: googleMapsMock};
  }
  const location = {
    href: `http://fixture/map${search}`,
    search,
    pathname: '/map',
  };
  const history = {
    replaceState(_state, _title, url) {
      const next = String(url);
      replacedUrls.push(next);
      location.href = next;
      location.search = new URL(next).search;
    },
  };

  const context = {
    document,
    window: windowObj,
    navigator: geolocation === undefined ? {} : {geolocation},
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    URL,
    URLSearchParams,
    Event: class Event { constructor(type) { this.type = type; } },
    setTimeout: fn => { fn(); return 0; },
    clearTimeout() {},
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
    context,
    replacedUrls,
    injectedScripts,
    langButtons: {zh: zhBtn, ja: jaBtn},
  };
}

function createGoogleMapsMock() {
  const state = {
    maps: [],
    markers: [],
    infoWindows: [],
    boundsCalls: [],
  };

  class Point {
    constructor(x, y) { this.x = x; this.y = y; }
  }

  class LatLngBounds {
    constructor() { this.points = []; }
    extend(pt) { this.points.push(pt); }
  }

  class Map {
    constructor(canvas, opts) {
      this.canvas = canvas;
      this.opts = opts;
      this.center = {...opts.center};
      this.zoom = opts.zoom;
      this.listeners = {};
      this.panCalls = [];
      this.zoomCalls = [];
      this.fitBoundsCalls = [];
      state.maps.push(this);
    }
    addListener(event, fn) { (this.listeners[event] ??= []).push(fn); }
    emit(event) { for (const fn of this.listeners[event] || []) fn(); }
    getCenter() { return {lat: () => this.center.lat, lng: () => this.center.lng}; }
    setCenter(pos) { this.center = {...pos}; this.emit('center_changed'); }
    panTo(pos) { this.panCalls.push(pos); this.center = {...pos}; this.emit('center_changed'); }
    getZoom() { return this.zoom; }
    setZoom(z) { this.zoomCalls.push(z); this.zoom = z; this.emit('zoom_changed'); }
    fitBounds(bounds) {
      this.fitBoundsCalls.push(bounds);
      state.boundsCalls.push(bounds);
      if (bounds.points.length === 1) {
        this.center = {...bounds.points[0]};
        this.zoom = 20;
      } else if (bounds.points.length > 1) {
        const avgLat = bounds.points.reduce((s, p) => s + p.lat, 0) / bounds.points.length;
        const avgLng = bounds.points.reduce((s, p) => s + p.lng, 0) / bounds.points.length;
        this.center = {lat: avgLat, lng: avgLng};
        this.zoom = 13;
      }
      this.emit('center_changed');
      this.emit('zoom_changed');
    }
  }

  class Marker {
    constructor(opts) {
      this.opts = opts;
      this.position = opts.position;
      this.map = opts.map;
      this.title = opts.title;
      this.icon = opts.icon;
      this.zIndex = opts.zIndex;
      this.listeners = {};
      state.markers.push(this);
    }
    setMap(map) { this.map = map; }
    addListener(event, fn) { (this.listeners[event] ??= []).push(fn); }
    trigger(event) { for (const fn of this.listeners[event] || []) fn(); }
  }

  class InfoWindow {
    constructor() {
      this.content = null;
      this.isOpen = false;
      this.anchor = null;
      this.openCalls = 0;
      this.closeCalls = 0;
      state.infoWindows.push(this);
    }
    setContent(node) { this.content = node; }
    open(map, anchor) { this.isOpen = true; this.map = map; this.anchor = anchor; this.openCalls += 1; }
    close() { this.isOpen = false; this.anchor = null; this.closeCalls += 1; }
  }

  const maps = {
    Map,
    Marker,
    InfoWindow,
    LatLngBounds,
    Point,
    SymbolPath: {CIRCLE: 'CIRCLE'},
    event: {
      addListenerOnce(target, event, fn) {
        if (event === 'idle') fn();
      },
    },
  };
  return {maps, state};
}

const FIXTURE_SHOPS = [
  {
    id: 1,
    name: '銀座壽司',
    area: '銀座',
    category: '壽司',
    latitude: 35.6717,
    longitude: 139.7649,
    visit_status: 'visited',
    tabelog_status: 'open',
    lunch_budget_text: '￥5,000',
    dinner_budget_text: '￥15,000',
    tabelog_url: 'https://tabelog.com/tokyo/A1301/A130101/13000001/',
    google_maps_url: 'https://maps.google.com/?q=Ginza+Sushi',
  },
  {
    id: 2,
    name: '新宿拉麵',
    area: '新宿',
    category: '拉麵',
    google_maps_url: 'https://www.google.com/maps/place/Shinjuku/@35.1111,139.1111,15z/data=!3m1!4b1!4m5!3m4!1s0x0:0x0!8m2!3d35.6895!4d139.6917',
    visit_status: 'wishlist',
    lunch_budget_text: '￥1,200',
  },
  {
    id: 3,
    name: '澀谷咖啡',
    area: '澀谷',
    category: '咖啡廳',
    google_maps_url: 'https://www.google.com/maps/@35.6580,139.7016,17z',
    tabelog_status: 'closed',
    dinner_budget_text: '￥2,000',
  },
  {
    id: 4,
    name: '淺草天婦羅',
    area: '淺草',
    category: '天婦羅',
    google_maps_url: 'https://maps.google.com/?q=35.7148,139.7967',
    visit_status: 'wishlist',
  },
  {
    id: 5,
    name: '無座標居酒屋',
    area: '新宿',
    category: '居酒屋',
    google_maps_url: 'https://maps.google.com/?q=NoCoordsIzakaya',
  },
];

async function runAll() {
  // 1. Coordinate resolution, Web Mercator pins, tiles, attribution, hidden drawer when embed empty
  {
    const env = buildMapEnv({shops: FIXTURE_SHOPS, embedSrc: ''});
    await settle();

    assert.equal(env.get('sharedMapDrawer').hidden, true, 'Drawer hidden when embed is empty');
    assert.equal(env.get('mapHelp').hidden, true, 'Help hidden when embed is empty');

    const tiles = env.get('mapTiles').children;
    assert(tiles.length > 0, 'OSM tiles rendered');
    assert(tiles.every(img => /^https:\/\/tile\.openstreetmap\.org\/\d+\/\d+\/\d+\.png$/.test(img.src)), 'Valid OSM tile URLs');
    // Simulate tile load error -> hidden cleanly
    await fire(tiles[0], 'error');
    assert.equal(tiles[0].hidden, true, 'Failed tile hides itself to reveal paper grid fallback');

    const attrLinks = findAll(env.get('mapAttribution'), n => n.tagName === 'A');
    assert.equal(attrLinks.length, 1);
    assert.equal(attrLinks[0].textContent, '© OpenStreetMap');

    const pins = env.get('mapPins').children;
    assert.equal(pins.length, 4, '4 coordinate-resolved shops render pins; unpinned shop omitted from pins');
    assert.deepEqual(pins.map(p => p.dataset.shopId), ['1', '2', '3', '4']);
    assert(pins[0].classList.contains('is-visited'), 'Visited shop pin has matcha visited class');
    assert(pins[2].classList.contains('is-closed'), 'Closed shop pin has closed class');

    // Verify !3d!4d took precedence over @35.1111,139.1111 by selecting shop 2 from list and checking center
    const listEntries = env.get('mapList').children;
    assert.equal(listEntries.length, 5, 'All 5 shops appear in #mapList including unpinned shop');
    const unpinnedEntry = listEntries.find(e => e.dataset.shopId === '5');
    assert(collectText(unpinnedEntry).includes('尚未設定座標'), 'Unpinned shop shows quiet badge');

    const shop2Button = findAll(listEntries.find(e => e.dataset.shopId === '2'), n => n.tagName === 'BUTTON')[0];
    await fire(shop2Button, 'click');
    assert.equal(Number(env.get('interactiveMap').dataset.centerLat).toFixed(4), '35.6895', '!3d!4d parsed over @lat,lng');
    assert.equal(Number(env.get('interactiveMap').dataset.centerLng).toFixed(4), '139.6917', '!3d!4d parsed over @lat,lng');
    assert.equal(env.get('selectedShop').hidden, false);
    assert(env.get('selectedShop').focused > 0, 'List select focuses #selectedShop');

    // Pin click -> updates ?shop=, sets aria-pressed, opens #selectedShop with badges/links, scrolls list row
    const pin1 = env.get('mapPins').children.find(p => p.dataset.shopId === '1');
    await fire(pin1, 'click');
    assert(env.replacedUrls.at(-1).includes('shop=1'), 'Pin click updates ?shop=1');
    const pin1After = env.get('mapPins').children.find(p => p.dataset.shopId === '1');
    assert.equal(pin1After.getAttribute('aria-pressed'), 'true');
    assert(pin1After.classList.contains('is-selected'));

    const cardText = collectText(env.get('selectedShop'));
    assert(cardText.includes('銀座壽司'));
    assert(cardText.includes('已吃過'));
    assert(cardText.includes('銀座 · 壽司'));
    assert(cardText.includes('￥5,000'));
    assert(cardText.includes('￥15,000'));
    assert(cardText.includes('35.6717, 139.7649'));
    const cardLinks = findAll(env.get('selectedShop'), n => n.tagName === 'A');
    assert(cardLinks.some(a => a.href.includes('maps.google.com')));
    assert(cardLinks.some(a => a.href.includes('tabelog.com')));
    assert(cardLinks.some(a => a.href === '/?shop=1'));

    const entry1 = env.get('mapList').children.find(e => e.dataset.shopId === '1');
    assert(entry1.scrolled > 0, 'Pin click scrolls matching row in #mapList');
    const row1 = findAll(entry1, n => n.tagName === 'A')[0];
    assert.equal(row1.getAttribute('aria-current'), 'true');

    // Closed shop selected -> shows closed badge
    const pin3 = env.get('mapPins').children.find(p => p.dataset.shopId === '3');
    await fire(pin3, 'click');
    assert(collectText(env.get('selectedShop')).includes('已歇業'));

    // Unpinned shop selected -> graceful fallback with note + Google Maps link
    const shop5Btn = findAll(env.get('mapList').children.find(e => e.dataset.shopId === '5'), n => n.tagName === 'BUTTON')[0];
    await fire(shop5Btn, 'click');
    const unpinnedCard = collectText(env.get('selectedShop'));
    assert(unpinnedCard.includes('無座標居酒屋'));
    assert(unpinnedCard.includes('尚未設定座標'));
    assert(findAll(env.get('selectedShop'), n => n.tagName === 'A').some(a => a.href.includes('maps.google.com')));
  }

  // 2. Initial ?shop=3 centers on shop 3; configured embed shows sharedMapDrawer
  {
    const env = buildMapEnv({
      shops: FIXTURE_SHOPS,
      search: '?shop=3',
      embedSrc: 'https://www.google.com/maps/d/embed?mid=test-mid&ehbc=2E312F',
    });
    await settle();
    assert.equal(env.get('sharedMapDrawer').hidden, false, 'Drawer shown when embed configured');
    assert.equal(env.get('mapHelp').hidden, false);
    assert(findAll(env.get('mapHelp'), n => n.tagName === 'A').some(a => a.href.includes('mid=test-mid')));
    assert.equal(Number(env.get('interactiveMap').dataset.centerLat).toFixed(4), '35.6580');
    assert.equal(Number(env.get('interactiveMap').dataset.centerLng).toFixed(4), '139.7016');
  }

  // 3. Filters: area, category, visit_status (default wishlist), keyword, fallback option derivation, clear filters
  {
    const env = buildMapEnv({shops: FIXTURE_SHOPS, areas: [], categories: []});
    await settle();
    // Fallback derived areas and categories
    assert(env.get('mapArea').children.some(o => o.value === '新宿'), 'Derived area option');
    assert(env.get('mapCategory').children.some(o => o.value === '拉麵'), 'Derived category option');

    // Visit status filter: visited -> only shop 1
    env.get('mapVisitStatus').value = 'visited';
    await fire(env.get('mapVisitStatus'), 'change');
    assert.deepEqual(env.get('mapList').children.map(e => e.dataset.shopId), ['1']);
    assert.deepEqual(env.get('mapPins').children.map(p => p.dataset.shopId), ['1']);

    // Visit status filter: wishlist -> shops 2, 3, 4, 5 (missing visit_status defaults to wishlist)
    env.get('mapVisitStatus').value = 'wishlist';
    await fire(env.get('mapVisitStatus'), 'change');
    assert.deepEqual(env.get('mapList').children.map(e => e.dataset.shopId), ['2', '3', '4', '5']);

    // Combine with area 新宿 -> shops 2, 5
    env.get('mapArea').value = '新宿';
    await fire(env.get('mapArea'), 'change');
    assert.deepEqual(env.get('mapList').children.map(e => e.dataset.shopId), ['2', '5']);

    // Combine with category 拉麵 -> shop 2
    env.get('mapCategory').value = '拉麵';
    await fire(env.get('mapCategory'), 'change');
    assert.deepEqual(env.get('mapList').children.map(e => e.dataset.shopId), ['2']);

    // Keyword filter mismatch -> shows clear button which resets all filters
    env.get('mapKeyword').value = '找不到這間店';
    await fire(env.get('mapKeyword'), 'input');
    assert.equal(env.get('mapList').children.length, 0);
    const clearBtn = findAll(env.get('mapState'), n => n.tagName === 'BUTTON')[0];
    assert(clearBtn, 'Clear filters button rendered on empty result');
    await fire(clearBtn, 'click');
    assert.equal(env.get('mapList').children.length, 5, 'Clear button restores all shops');
  }

  // 4. Controls: zoomIn, zoomOut, wheel zoom, pointer drag-to-pan, fitAllPins
  {
    const env = buildMapEnv({shops: FIXTURE_SHOPS});
    await settle();
    const initialZoom = Number(env.get('interactiveMap').dataset.zoom);
    await fire(env.get('zoomIn'), 'click');
    assert.equal(Number(env.get('interactiveMap').dataset.zoom), initialZoom + 1);
    await fire(env.get('zoomOut'), 'click');
    assert.equal(Number(env.get('interactiveMap').dataset.zoom), initialZoom);
    await fire(env.get('interactiveMap'), 'wheel', {deltaY: -100});
    assert.equal(Number(env.get('interactiveMap').dataset.zoom), initialZoom + 1);

    const beforeLng = Number(env.get('interactiveMap').dataset.centerLng);
    await fire(env.get('interactiveMap'), 'pointerdown', {button: 0, pointerId: 1, clientX: 200, clientY: 200});
    await fire(env.get('interactiveMap'), 'pointermove', {pointerId: 1, clientX: 100, clientY: 200});
    await fire(env.get('interactiveMap'), 'pointerup', {pointerId: 1, clientX: 100, clientY: 200});
    const afterLng = Number(env.get('interactiveMap').dataset.centerLng);
    assert(afterLng > beforeLng, 'Dragging left pans map east');

    await fire(env.get('fitAllPins'), 'click');
    assert(Number(env.get('interactiveMap').dataset.zoom) <= 16);
  }

  // 5. Geolocation (#nearMe): Haversine sort, userPin, km badge, focus nearest, and error states
  {
    // User near Shibuya (35.6585, 139.7010): nearest is shop 3 (Shibuya), then 2 (Shinjuku), then 1 (Ginza), then 4 (Asakusa), then 5 (unpinned)
    const geoOk = {
      getCurrentPosition(success) {
        success({coords: {latitude: 35.6585, longitude: 139.7010}});
      },
    };
    const env = buildMapEnv({shops: FIXTURE_SHOPS, geolocation: geoOk});
    await settle();
    await fire(env.get('nearMe'), 'click');

    const userPin = env.get('mapPins').children.find(n => n.id === 'userPin');
    assert(userPin, '#userPin plotted on map');
    assert.deepEqual(
      env.get('mapList').children.map(e => e.dataset.shopId),
      ['3', '2', '1', '4', '5'],
      'List sorted by Haversine distance with unpinned shop last'
    );
    assert(/\d+\.\d+ km/.test(collectText(env.get('mapList').children[0])), 'Distance km badge rendered on entry');
    assert(collectText(env.get('selectedShop')).includes('澀谷咖啡'), 'Nearest pinned shop selected');
    assert(env.get('selectedShop').focused > 0, 'Nearest shop card focused');
    assert(env.get('mapNotice').textContent.includes('澀谷咖啡'), 'Notice reports nearest shop');
    assert.equal(env.get('nearMe').disabled, false);

    // Unsupported geolocation
    const envUnsupported = buildMapEnv({shops: FIXTURE_SHOPS, geolocation: undefined});
    await settle();
    await fire(envUnsupported.get('nearMe'), 'click');
    assert(envUnsupported.get('mapNotice').textContent.includes('不支援定位'));

    // Permission denied (code 1)
    const envDenied = buildMapEnv({
      shops: FIXTURE_SHOPS,
      geolocation: {getCurrentPosition(_s, err) { err({code: 1}); }},
    });
    await settle();
    await fire(envDenied.get('nearMe'), 'click');
    assert(envDenied.get('mapNotice').textContent.includes('未授權定位'));
    assert.equal(envDenied.get('nearMe').disabled, false);

    // Timeout (code 3)
    const envTimeout = buildMapEnv({
      shops: FIXTURE_SHOPS,
      geolocation: {getCurrentPosition(_s, err) { err({code: 3}); }},
    });
    await settle();
    await fire(envTimeout.get('nearMe'), 'click');
    assert(envTimeout.get('mapNotice').textContent.includes('逾時'));
  }

  // 6. Live languagechange switching (zh -> ja) & all-unpinned default Tokyo center
  {
    const env = buildMapEnv({
      shops: [{id: 9, name: '東京無座標店', area: '東京', category: '洋食'}],
      language: 'zh',
      geolocation: undefined,
    });
    await settle();
    assert.equal(Number(env.get('interactiveMap').dataset.centerLat).toFixed(4), '35.6762');
    assert.equal(Number(env.get('interactiveMap').dataset.centerLng).toFixed(4), '139.6503');
    assert.equal(Number(env.get('interactiveMap').dataset.zoom), 12);
    assert(collectText(env.get('mapList')).includes('尚未設定座標'));

    await fire(env.langButtons.ja, 'click');
    assert(collectText(env.get('mapList')).includes('座標未設定'), 'languagechange updates list badges to Japanese');
    await fire(env.get('nearMe'), 'click');
    assert(env.get('mapNotice').textContent.includes('位置情報を利用できません'));
  }

  // 7. Google Maps JS API mode: init, markers styling, DOM InfoWindow, two-way sync, filters, toolbar & nearMe
  {
    const gm = createGoogleMapsMock();
    const geoOk = {
      getCurrentPosition(success) {
        success({coords: {latitude: 35.6585, longitude: 139.7010}});
      },
    };
    const env = buildMapEnv({
      shops: FIXTURE_SHOPS,
      googleMapsApiKey: 'test-key-123',
      googleMapsMock: gm.maps,
      geolocation: geoOk,
    });
    await settle();

    assert.equal(env.injectedScripts.length, 0, 'Preloaded window.google.maps.Map skips duplicate script injection');
    assert.equal(gm.state.maps.length, 1, 'Creates one google.maps.Map');
    const gmap = gm.state.maps[0];
    assert.equal(gmap.canvas.id, 'googleMapCanvas');
    assert.equal(gmap.opts.mapTypeControl, false);
    assert.equal(gmap.opts.streetViewControl, true);
    assert.equal(gmap.opts.fullscreenControl, true);
    assert.equal(gmap.opts.zoomControl, true);
    assert.equal(gmap.opts.gestureHandling, 'greedy');
    assert.equal(env.get('googleMapCanvas').hidden, false, 'Shows #googleMapCanvas');
    assert.equal(env.get('mapTiles').hidden, true, 'Hides #mapTiles in Google Maps mode');
    assert.equal(env.get('mapPins').hidden, true, 'Hides #mapPins in Google Maps mode');
    assert(env.get('interactiveMap').classList.contains('is-google-map'));
    assert.equal(collectText(env.get('mapAttribution')).trim(), 'Google Maps');

    const activeMarkers = () => gm.state.markers.filter(m => m.map === gmap && m.icon.path !== 'CIRCLE');
    assert.equal(activeMarkers().length, 4, 'Renders 4 coordinate markers');
    const byTitle = title => activeMarkers().find(m => m.title === title);
    const ginza = byTitle('銀座壽司');
    const shinjuku = byTitle('新宿拉麵');
    const shibuya = byTitle('澀谷咖啡');
    assert.equal(ginza.icon.fillColor, '#4f6147', 'Visited marker is matcha');
    assert.equal(ginza.icon.scale, 1.4);
    assert.equal(ginza.icon.anchor.x, 12);
    assert.equal(ginza.icon.anchor.y, 22);
    assert.equal(shinjuku.icon.fillColor, '#c53929', 'Wishlist marker is red');
    assert.equal(shinjuku.icon.scale, 1.4);
    assert.equal(shibuya.icon.fillColor, '#8a8175', 'Closed marker is muted grey');
    assert.equal(shibuya.icon.scale, 1.25);

    // Click marker -> selects shop, turns vermilion #993e2e scale 1.75 zIndex 100, opens real DOM InfoWindow, scrolls list
    ginza.trigger('click');
    await settle();
    assert(env.replacedUrls.at(-1).includes('shop=1'));
    const selectedGinza = byTitle('銀座壽司');
    assert.equal(selectedGinza.icon.fillColor, '#993e2e');
    assert.equal(selectedGinza.icon.scale, 1.75);
    assert.equal(selectedGinza.zIndex, 100);

    const iw = gm.state.infoWindows[0];
    assert.equal(iw.isOpen, true);
    assert.equal(typeof iw.content, 'object', 'InfoWindow receives real DOM node, not HTML string');
    assert.equal(iw.content.tagName, 'DIV');
    const iwText = collectText(iw.content);
    assert(iwText.includes('銀座壽司'));
    assert(iwText.includes('已吃過'));
    assert(iwText.includes('銀座 · 壽司'));
    assert(iwText.includes('￥5,000'));
    assert(iwText.includes('￥15,000'));
    const iwLinks = findAll(iw.content, n => n.tagName === 'A');
    assert(iwLinks.some(a => a.href.includes('maps.google.com')));
    assert(iwLinks.some(a => a.href.includes('tabelog.com')));
    assert(iwLinks.some(a => a.href === '/?shop=1'));
    const entry1 = env.get('mapList').children.find(e => e.dataset.shopId === '1');
    assert(entry1.scrolled > 0, 'Marker click scrolls matching #mapList row');

    // Click 選取 in #mapList -> panTo + zoom >= 16 + opens InfoWindow on marker
    gmap.setZoom(12);
    const shop2Btn = findAll(env.get('mapList').children.find(e => e.dataset.shopId === '2'), n => n.tagName === 'BUTTON')[0];
    await fire(shop2Btn, 'click');
    assert.equal(gmap.panCalls.at(-1).lat, 35.6895);
    assert.equal(gmap.panCalls.at(-1).lng, 139.6917);
    assert(gmap.getZoom() >= 16, 'List select zooms Google Map to at least 16');
    assert.equal(iw.isOpen, true);
    assert(collectText(iw.content).includes('新宿拉麵'));

    // Zoom toolbar controls delegate to gmap.setZoom
    const zoomBefore = gmap.getZoom();
    await fire(env.get('zoomIn'), 'click');
    assert.equal(gmap.getZoom(), zoomBefore + 1);
    await fire(env.get('zoomOut'), 'click');
    assert.equal(gmap.getZoom(), zoomBefore);

    // Filter changes remove filtered-out markers cleanly and close InfoWindow when selected shop filtered out
    env.get('mapVisitStatus').value = 'visited';
    await fire(env.get('mapVisitStatus'), 'change');
    assert.equal(activeMarkers().length, 1);
    assert.equal(activeMarkers()[0].title, '銀座壽司');
    assert.equal(iw.isOpen, false, 'InfoWindow closes when selected shop is filtered out');

    // Single-pin fitAllPins calls fitBounds and clamps zoom to 15
    await fire(env.get('fitAllPins'), 'click');
    assert(gmap.fitBoundsCalls.length >= 1);
    assert.equal(gmap.getZoom(), 15, 'Single-pin fitAllPins clamps zoom at 15');

    // Clear visit filter and test #nearMe: blue circle marker, distance sort, panTo nearest
    env.get('mapVisitStatus').value = '';
    await fire(env.get('mapVisitStatus'), 'change');
    await fire(env.get('nearMe'), 'click');
    const userMarkers = gm.state.markers.filter(m => m.map === gmap && m.icon.path === 'CIRCLE');
    assert.equal(userMarkers.length, 1, 'Plots user-location blue circle marker');
    assert.equal(userMarkers[0].icon.fillColor, '#1a73e8');
    assert.deepEqual(env.get('mapList').children.map(e => e.dataset.shopId), ['3', '2', '1', '4', '5']);
    assert.equal(gmap.panCalls.at(-1).lat, 35.658);
    assert.equal(gmap.panCalls.at(-1).lng, 139.7016);

    // Trigger window.gm_authFailure -> clean fallback to built-in slippy map with polite bilingual notice
    env.context.window.gm_authFailure();
    await settle();
    assert.equal(env.get('googleMapCanvas').hidden, true);
    assert.equal(env.get('mapTiles').hidden, false);
    assert.equal(env.get('mapPins').hidden, false);
    assert.equal(env.get('interactiveMap').classList.contains('is-google-map'), false);
    assert.equal(env.get('mapPins').children.filter(n => n.dataset.shopId).length, 4, 'Slippy pins restored');
    assert(collectText(env.get('mapAttribution')).includes('OpenStreetMap'));
    // Clear geoStatus by triggering fallback in a fresh env to verify bilingual fallback notice directly
  }

  // 8. Dynamic script loading URL + script.onerror & gm_authFailure bilingual fallback notices
  {
    const env = buildMapEnv({
      shops: FIXTURE_SHOPS,
      googleMapsApiKey: 'AIzaTest+Key',
      language: 'ja',
    });
    await settle();
    assert.equal(env.injectedScripts.length, 1, 'Injects dynamic Google Maps script');
    const script = env.injectedScripts[0];
    assert.equal(script.async, true);
    assert(script.src.includes('https://maps.googleapis.com/maps/api/js?key=AIzaTest%2BKey'));
    assert(script.src.includes('v=weekly'));
    assert(script.src.includes('language=ja'));
    assert(script.src.includes('region=JP'));

    // Simulate script.onerror -> polite Japanese fallback notice + slippy map active
    script.onerror();
    await settle();
    assert.equal(env.get('googleMapCanvas').hidden, true);
    assert.equal(env.get('mapTiles').hidden, false);
    assert.equal(env.get('mapPins').hidden, false);
    assert(env.get('mapNotice').textContent.includes('Google Maps'));
    assert(env.get('mapNotice').textContent.includes('内蔵インタラクティブ地図'));
    assert(env.get('mapPins').children.length === 4);

    // Switch language to zh -> fallback notice updates to Traditional Chinese
    await fire(env.langButtons.zh, 'click');
    assert(env.get('mapNotice').textContent.includes('內建互動地圖'));
  }

  console.log(JSON.stringify({ok: true}));
}

runAll().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""


class InteractiveMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        split.Round3SplitTests.setUpClass.__func__(cls)

    def setUp(self):
        split.Round3SplitTests.setUp(self)

    def test_map_page_renders_interactive_controls_filters_and_drawer(self):
        response = self.client.get("/map")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "text/html; charset=utf-8")
        html = response.text
        for required in (
            'id="mapContainer"',
            'data-google-maps-api-key=""',
            'id="interactiveMap"',
            'id="googleMapCanvas"',
            'id="mapTiles"',
            'id="mapPins"',
            'id="zoomIn"',
            'id="zoomOut"',
            'id="fitAllPins"',
            'id="nearMe"',
            'id="mapNotice"',
            'id="mapAttribution"',
            'id="mapKeyword"',
            'id="mapArea"',
            'id="mapCategory"',
            'id="mapVisitStatus"',
            'id="mapList"',
            'id="selectedShop"',
            'id="sharedMapDrawer"',
            'id="myMapsFrame"',
            'data-zh="離我最近"',
            'data-ja="現在地から近い順"',
            'data-zh="造訪狀態"',
            'data-ja="訪問状況"',
        ):
            self.assertIn(required, html)
        self.assertNotIn("__MY_MAPS_EMBED_URL__", html)
        self.assertNotIn("__GOOGLE_MAPS_API_KEY__", html)
        self.assertNotIn("maps.googleapis.com", html)
        self.assertNotIn("backdrop-filter", html)

    def test_map_google_maps_api_key_substitution_and_escaping(self):
        with patch.object(self.admin, "GOOGLE_MAPS_API_KEY", 'AIza-demo"key<&>'):
            response = self.client.get("/map")
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertIn('data-google-maps-api-key="AIza-demo&quot;key&lt;&amp;&gt;"', html)
        self.assertNotIn("__GOOGLE_MAPS_API_KEY__", html)
        self.assertIn('id="myMapsFrame"', html)
        self.assertIn('id="googleMapCanvas"', html)
        self.assertNotIn("maps.googleapis.com", html)
        self.assertIn("__GOOGLE_MAPS_API_KEY__", self.admin.MAP_HTML)

    def test_patrol_and_enrich_hours_use_geocode_fallback_when_server_key_configured(self):
        from extractor import BusinessHoursInfo, TabelogStatusResult

        shop_id = self.db.add_restaurant(
            name="銀座壽司測試",
            category="壽司",
            area="銀座",
            tabelog_url="https://tabelog.com/tokyo/A1301/A130101/13090001/",
            google_maps_url="https://www.google.com/maps?q=Ginza+Sushi+Chuo+Tokyo",
            comments="測試",
            keywords=["壽司"],
            source_channel_id=1,
            source_message_id=2,
            created_by="tester",
        )
        shop_id_2 = self.db.add_restaurant(
            name="新宿拉麵測試",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13090002/",
            google_maps_url=None,
            comments="測試",
            keywords=["拉麵"],
            source_channel_id=1,
            source_message_id=3,
            created_by="tester",
        )
        split.Round3SplitTests.login(self)

        # Patrol uses geocode_place_coordinates as final fallback when GOOGLE_MAPS_SERVER_API_KEY is set
        geocode_calls = []

        def fake_geocode(query, *, api_key=None, timeout=8):
            geocode_calls.append((query, api_key))
            if "Ginza" in (query or ""):
                return (35.6717, 139.7649)
            return (35.6895, 139.6917)

        with patch.object(self.admin, "GOOGLE_MAPS_SERVER_API_KEY", "srv-key-patrol"), \
             patch.object(self.admin, "check_tabelog_status", return_value=TabelogStatusResult(status="open")), \
             patch.object(self.admin, "fetch_tabelog_coordinates", return_value=None), \
             patch.object(self.admin, "geocode_place_coordinates", side_effect=fake_geocode):
            resp = self.client.post("/api/patrol-tabelog", json={"limit": 1})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["coords_updated"], 1)
        self.assertEqual(geocode_calls, [("Ginza Sushi Chuo Tokyo", "srv-key-patrol")])
        shop1 = self.db.get(shop_id)
        self.assertEqual((shop1.latitude, shop1.longitude), (35.6717, 139.7649))

        # Enrich-hours also falls back to geocode_place_coordinates using name + area
        geocode_calls.clear()
        with patch.object(self.admin, "GOOGLE_MAPS_SERVER_API_KEY", "srv-key-enrich"), \
             patch.object(
                 self.admin,
                 "fetch_tabelog_business_hours",
                 return_value=BusinessHoursInfo(business_hours_text="11:00 - 20:00", business_hours_updated_at="2026-12-15T00:00:00Z"),
             ), \
             patch.object(self.admin, "fetch_tabelog_coordinates", return_value=None), \
             patch.object(self.admin, "geocode_place_coordinates", side_effect=fake_geocode):
            resp2 = self.client.post("/api/enrich-hours", json={"limit": 5})
        self.assertEqual(resp2.status_code, 200, resp2.text)
        self.assertEqual(resp2.json()["coords_updated"], 1)
        self.assertEqual(geocode_calls, [("新宿拉麵測試 新宿", "srv-key-enrich")])
        shop2 = self.db.get(shop_id_2)
        self.assertEqual((shop2.latitude, shop2.longitude), (35.6895, 139.6917))

    def test_map_shop_query_and_embed_substitution_in_secondary_drawer(self):
        configured = "https://www.google.com/maps/d/viewer?mid=w2-interactive-fixture&usp=sharing"
        expected = "https://www.google.com/maps/d/embed?mid=w2-interactive-fixture&ehbc=2E312F"
        with patch.object(self.admin, "GOOGLE_MY_MAPS_URL", configured):
            response = self.client.get("/map?shop=1")
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertIn('id="sharedMapDrawer"', html)
        self.assertIn(f'src="{expected}"', html)
        self.assertNotIn("__MY_MAPS_EMBED_URL__", html)
        self.assertLess(html.index('id="sharedMapDrawer"'), html.index('id="myMapsFrame"'))

    def test_product_md_documents_self_hosted_interactive_map_decision(self):
        product_md = (ROOT / "PRODUCT.md").read_text(encoding="utf-8")
        self.assertIn("互動地圖", product_md)
        self.assertIn("GOOGLE_MY_MAPS_URL", product_md)
        self.assertNotIn("店家沒有座標", product_md)

    def test_map_js_behaviors_in_node(self):
        result = subprocess.run(
            ["node", "-e", NODE_MAP_HARNESS],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"Node map harness failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertTrue(payload.get("ok"))


if __name__ == "__main__":
    unittest.main()
