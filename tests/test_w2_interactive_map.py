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
  const docHandlers = {};
  const winHandlers = {};
  const storage = new Map([['tabelogLanguage', language]]);
  const replacedUrls = [];
  const zhBtn = makeNode('button');
  zhBtn.dataset.language = 'zh';
  const jaBtn = makeNode('button');
  jaBtn.dataset.language = 'ja';

  const document = {
    documentElement: {},
    body: {dataset: {page: 'map'}},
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
    langButtons: {zh: zhBtn, ja: jaBtn},
  };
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
            'id="interactiveMap"',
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
        self.assertNotIn("backdrop-filter", html)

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
