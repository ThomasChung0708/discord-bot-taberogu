(() => {
  const N = Notebook, {$, t, el} = N;
  const DEFAULT_CENTER = {lat: 35.6762, lng: 139.6503};
  const DEFAULT_ZOOM = 12;
  const MIN_ZOOM = 4;
  const MAX_ZOOM = 18;
  const TILE_SIZE = 256;
  const MAX_LAT = 85.05112878;
  const MAX_SHORTLIST_IDS = 50;
  const PIN_SVG_PATH = 'M12 2C8.13 2 5 5.13 5 9c0 5.25 7 13 7 13s7-7.75 7-13c0-3.87-3.13-7-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z';

  function parseShortlistIds(raw) {
    if (typeof raw !== 'string' || !raw.trim()) return [];
    const seen = new Set();
    const ids = [];
    for (const token of raw.split(',')) {
      const trimmed = token.trim();
      if (!/^[1-9]\d*$/.test(trimmed)) continue;
      const id = Number(trimmed);
      if (!Number.isSafeInteger(id) || id <= 0 || seen.has(id)) continue;
      seen.add(id);
      ids.push(id);
      if (ids.length >= MAX_SHORTLIST_IDS) break;
    }
    return ids;
  }

  function formatShortlistIds(ids) {
    return ids.join(',');
  }

  function formatUrlWithRawIds(url) {
    const ids = url.searchParams.get('ids');
    if (!ids) return url.href;
    return url.href.replace(/([?&]ids=)([^&#]*)/, (_, prefix) => `${prefix}${ids}`);
  }

  const rawGoogleApiKey = ($('mapContainer')?.dataset?.googleMapsApiKey || '').trim();
  const googleApiKey = rawGoogleApiKey && rawGoogleApiKey !== '__GOOGLE_MAPS_API_KEY__' ? rawGoogleApiKey : '';

  const initialParams = new URLSearchParams(location.search);
  const state = {
    shops: [],
    areas: [],
    categories: [],
    phase: 'loading',
    selected: initialParams.get('shop'),
    shortlistIds: parseShortlistIds(initialParams.get('ids')),
    scrolled: false,
    geoStatus: {kind: 'idle'},
  };
  const mapShortlistShare = {
    status: 'idle',
    timer: null,
    version: 0,
    button: null,
    statusNode: null,
    zh: '複製候選地圖連結',
    ja: '候補地図リンクをコピー',
  };
  const view = {
    centerLat: DEFAULT_CENTER.lat,
    centerLng: DEFAULT_CENTER.lng,
    zoom: DEFAULT_ZOOM,
    userLocation: null,
    initialized: false,
  };
  const tileCache = new Map();
  let drag = null;
  let lastFiltered = [];
  let googleMode = false;
  let googleFallback = false;
  let gmap = null;
  let googleInfoWindow = null;
  let googleUserMarker = null;
  let googleBoundsFitted = false;
  let infoWindowOpenId = null;
  const googleMarkers = new Map();

  const frameEl = $('myMapsFrame');
  const embed = (frameEl && frameEl.getAttribute('src') || '').trim();
  const drawerEl = $('sharedMapDrawer');
  const helpEl = $('mapHelp');

  function validCoord(lat, lng) {
    return typeof lat === 'number' && typeof lng === 'number'
      && Number.isFinite(lat) && Number.isFinite(lng)
      && lat >= -MAX_LAT && lat <= MAX_LAT
      && lng >= -180 && lng <= 180;
  }

  function parseCoordsFromUrl(url) {
    if (typeof url !== 'string' || !url.trim()) return null;
    const raw = url.trim();
    const pinMatch = raw.match(/!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)/);
    if (pinMatch) {
      const lat = Number(pinMatch[1]), lng = Number(pinMatch[2]);
      if (validCoord(lat, lng)) return {lat, lng, source: 'url'};
    }
    const atMatch = raw.match(/@(-?\d+\.\d+),(-?\d+\.\d+)/);
    if (atMatch) {
      const lat = Number(atMatch[1]), lng = Number(atMatch[2]);
      if (validCoord(lat, lng)) return {lat, lng, source: 'url'};
    }
    try {
      const parsed = new URL(raw);
      for (const key of ['q', 'query', 'll', 'center']) {
        const value = parsed.searchParams.get(key);
        if (!value) continue;
        const match = value.match(/^(?:loc:)?\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*$/);
        if (match) {
          const lat = Number(match[1]), lng = Number(match[2]);
          if (validCoord(lat, lng)) return {lat, lng, source: 'url'};
        }
      }
    } catch {}
    return null;
  }

  function resolveCoords(shop) {
    if (validCoord(shop.latitude, shop.longitude)) {
      return {lat: shop.latitude, lng: shop.longitude, source: 'field'};
    }
    return parseCoordsFromUrl(shop.google_maps_url);
  }

  function clampLat(lat) { return Math.max(-MAX_LAT, Math.min(MAX_LAT, lat)); }
  function wrapLng(lng) { return ((((lng + 180) % 360) + 360) % 360) - 180; }
  function clampZoom(zoom) { return Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Math.round(zoom))); }

  function latLngToWorld(lat, lng, zoom) {
    const scale = TILE_SIZE * Math.pow(2, zoom);
    const rad = clampLat(lat) * Math.PI / 180;
    const x = ((lng + 180) / 360) * scale;
    const y = (0.5 - Math.log((1 + Math.sin(rad)) / (1 - Math.sin(rad))) / (4 * Math.PI)) * scale;
    return {x, y};
  }

  function worldToLatLng(x, y, zoom) {
    const scale = TILE_SIZE * Math.pow(2, zoom);
    const lng = wrapLng((x / scale) * 360 - 180);
    const n = Math.PI - (2 * Math.PI * y) / scale;
    const lat = clampLat((180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n))));
    return {lat, lng};
  }

  function viewportSize() {
    const box = $('interactiveMap');
    return {
      width: box && box.clientWidth > 0 ? box.clientWidth : 640,
      height: box && box.clientHeight > 0 ? box.clientHeight : 440,
    };
  }

  function projectPin(lat, lng) {
    const {width, height} = viewportSize();
    const center = latLngToWorld(view.centerLat, view.centerLng, view.zoom);
    const point = latLngToWorld(lat, lng, view.zoom);
    return {
      x: (point.x - center.x) + width / 2,
      y: (point.y - center.y) + height / 2,
    };
  }

  function haversineKm(lat1, lng1, lat2, lng2) {
    const toRad = deg => deg * Math.PI / 180;
    const dLat = toRad(lat2 - lat1);
    const dLng = toRad(lng2 - lng1);
    const a = Math.sin(dLat / 2) ** 2
      + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLng / 2) ** 2;
    return 2 * 6371 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  function formatDistance(km) {
    if (!Number.isFinite(km)) return '';
    return `${km < 100 ? km.toFixed(1) : Math.round(km)} km`;
  }

  function visitStatusOf(shop) {
    return shop.visit_status === 'visited' ? 'visited' : 'wishlist';
  }

  function visitBadge(shop) {
    const visited = visitStatusOf(shop) === 'visited';
    return el('span', `map-badge ${visited ? 'is-visited' : 'is-wishlist'}`,
      visited ? t('已吃過', '訪問済') : t('想去', '行きたい'));
  }

  function tabelogStatusBadge(shop) {
    const raw = shop.tabelog_status;
    if (!raw || raw === 'open') return null;
    if (raw === 'closed') return el('span', 'map-badge is-closed', t('已歇業', '閉店'));
    if (raw === 'moved') return el('span', 'map-badge is-warn', t('已搬遷', '移転'));
    if (raw === 'temporarily_closed') return el('span', 'map-badge is-warn', t('暫停營業', '休業中'));
    return el('span', 'map-badge is-warn', raw);
  }

  function budgetSummary(shop) {
    if (!shop.lunch_budget_text && !shop.dinner_budget_text) {
      return t('預算未記錄', '予算の記録なし');
    }
    const lunch = `${t('午餐', 'ランチ')} ${shop.lunch_budget_text || t('未記錄', '記録なし')}`;
    const dinner = `${t('晚餐', 'ディナー')} ${shop.dinner_budget_text || t('未記錄', '記録なし')}`;
    return `${lunch} · ${dinner}`;
  }

  function renderSharedDrawer() {
    if (!drawerEl || !helpEl) return;
    helpEl.replaceChildren();
    if (!embed) {
      drawerEl.hidden = true;
      helpEl.hidden = true;
      return;
    }
    drawerEl.hidden = false;
    helpEl.hidden = false;
    helpEl.append(
      el('p', 'muted', t(
        '此共享地圖由 Google 載入，作為次要參考檢視；若無法顯示可直接開啟。',
        'この共有地図は Google が読み込む補助表示です。表示されない場合は直接開いてください。'
      )),
      N.link(t('直接開啟共享地圖', '共有地図を直接開く'), embed, true)
    );
  }

  function renderControlLabels() {
    $('zoomIn').setAttribute('aria-label', t('放大地圖', '地図を拡大'));
    $('zoomIn').title = t('放大地圖', '地図を拡大');
    $('zoomOut').setAttribute('aria-label', t('縮小地圖', '地図を縮小'));
    $('zoomOut').title = t('縮小地圖', '地図を縮小');
    $('interactiveMap').setAttribute('aria-label', t('互動食事地圖', 'インタラクティブ食事マップ'));
    $('nearMe').setAttribute('aria-pressed', String(Boolean(view.userLocation)));
  }

  function renderAttribution() {
    const node = $('mapAttribution');
    if (googleMode) {
      node.replaceChildren(el('span', '', 'Google Maps'));
      return;
    }
    node.replaceChildren(
      N.link('© OpenStreetMap', 'https://www.openstreetmap.org/copyright', true)
    );
  }

  function renderFilters() {
    N.fillSelect($('mapArea'), t('全部地區', 'すべてのエリア'), state.areas);
    N.fillSelect($('mapCategory'), t('全部分類', 'すべてのジャンル'), state.categories);
    const visitSelect = $('mapVisitStatus');
    const current = visitSelect.value;
    const options = [
      ['', t('全部狀態', 'すべて')],
      ['wishlist', t('想去', '行きたい')],
      ['visited', t('已吃過', '訪問済')],
    ];
    visitSelect.replaceChildren(...options.map(([value, label]) => {
      const opt = el('option', '', label);
      opt.value = value;
      return opt;
    }));
    if (options.some(([value]) => value === current)) visitSelect.value = current;
  }

  function isShortlisted(id) {
    const numId = Number(id);
    return Number.isSafeInteger(numId) && state.shortlistIds.includes(numId);
  }

  function shareFallbackText() {
    return t('無法自動複製，請直接複製網址列連結。', '自動コピーできませんでした。アドレスバーのURLをコピーしてください。');
  }

  function canonicalMapShortlistUrl() {
    const ids = formatShortlistIds(state.shortlistIds);
    return new URL(ids ? `/map?ids=${ids}` : '/map', location.href).href;
  }

  function renderShareState(target) {
    if (target.button) {
      target.button.textContent = target.status === 'copied' ? t('已複製連結', 'コピーしました') : t(target.zh, target.ja);
      target.button.classList.toggle('is-copied', target.status === 'copied');
    }
    if (target.statusNode) {
      const isError = target.status === 'error';
      target.statusNode.textContent = isError ? shareFallbackText() : '';
      target.statusNode.hidden = !isError;
    }
  }

  function resetShareState(target) {
    ++target.version;
    if (target.timer) { clearTimeout(target.timer); target.timer = null; }
    target.status = 'idle';
    renderShareState(target);
  }

  async function copyShareUrl(url, target) {
    const version = ++target.version;
    if (target.timer) { clearTimeout(target.timer); target.timer = null; }
    const clipboard = typeof navigator !== 'undefined' ? navigator.clipboard : null;
    if (!clipboard || typeof clipboard.writeText !== 'function') {
      target.status = 'error';
      renderShareState(target);
      return false;
    }
    try {
      await clipboard.writeText(url);
      if (version !== target.version) return false;
      target.status = 'copied';
      renderShareState(target);
      target.timer = setTimeout(() => {
        if (version !== target.version) return;
        target.timer = null;
        target.status = 'idle';
        renderShareState(target);
      }, 2200);
      return true;
    } catch {
      if (version !== target.version) return false;
      target.status = 'error';
      renderShareState(target);
      return false;
    }
  }

  function renderMapShortlistBar() {
    const bar = $('mapShortlistBar');
    if (!bar) return;
    const count = state.shortlistIds.length;
    bar.hidden = count === 0;
    bar.setAttribute('aria-label', t('候選清單', '候補リスト'));
    $('mapShortlistCount').textContent = count ? t(`候選清單 ${count} 間`, `候補リスト ${count} 軒`) : '';
    const backLink = $('backToShortlistList');
    backLink.textContent = t('回清單檢視', '一覧で見る');
    backLink.href = count ? `/?ids=${formatShortlistIds(state.shortlistIds)}` : '/';
    $('clearMapShortlist').textContent = t('顯示全部店家', 'すべてのお店を表示');
    renderShareState(mapShortlistShare);
  }

  function makeShortlistButton(shop, testId) {
    const selected = isShortlisted(shop.id);
    const btn = el(
      'button',
      selected ? 'shortlist-toggle is-shortlisted' : 'shortlist-toggle',
      selected ? t('已入候選', '候補選択中') : t('加入候選', '候補に追加')
    );
    btn.type = 'button';
    btn.dataset.testid = testId;
    btn.dataset.shopId = String(shop.id);
    btn.setAttribute('aria-pressed', String(selected));
    btn.setAttribute('aria-label', selected
      ? t(`已入候選 · ${shop.name}`, `候補選択中 · ${shop.name}`)
      : t(`加入候選 · ${shop.name}`, `候補に追加 · ${shop.name}`));
    btn.addEventListener('click', event => {
      if (event && typeof event.stopPropagation === 'function') event.stopPropagation();
      toggleShortlist(shop.id);
    });
    return btn;
  }

  function computeFiltered() {
    const query = $('mapKeyword').value.trim().toLocaleLowerCase();
    const area = $('mapArea').value;
    const category = $('mapCategory').value;
    const visit = $('mapVisitStatus').value;
    const shortlistSet = state.shortlistIds.length ? new Set(state.shortlistIds) : null;

    const entries = state.shops.filter(shop => {
      if (shortlistSet && !shortlistSet.has(Number(shop.id))) return false;
      if (area && (shop.area || '') !== area) return false;
      if (category && (shop.category || '') !== category) return false;
      if (visit && visitStatusOf(shop) !== visit) return false;
      if (query) {
        const haystack = [
          shop.name, shop.area, shop.category,
          ...(shop.tags || shop.keywords || []),
        ].filter(Boolean).join(' ').toLocaleLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    }).map(shop => {
      const coords = resolveCoords(shop);
      const distanceKm = (coords && view.userLocation)
        ? haversineKm(view.userLocation.lat, view.userLocation.lng, coords.lat, coords.lng)
        : null;
      return {shop, coords, distanceKm};
    });

    if (view.userLocation) {
      entries.sort((a, b) => {
        if (a.distanceKm != null && b.distanceKm != null) return a.distanceKm - b.distanceKm || a.shop.id - b.shop.id;
        if (a.distanceKm != null) return -1;
        if (b.distanceKm != null) return 1;
        return a.shop.id - b.shop.id;
      });
    } else {
      entries.sort((a, b) => a.shop.id - b.shop.id);
    }
    return entries;
  }

  function fitPins(entries) {
    const pinned = entries.filter(item => item.coords);
    if (!pinned.length) {
      view.centerLat = DEFAULT_CENTER.lat;
      view.centerLng = DEFAULT_CENTER.lng;
      view.zoom = DEFAULT_ZOOM;
      return;
    }
    if (pinned.length === 1) {
      view.centerLat = pinned[0].coords.lat;
      view.centerLng = pinned[0].coords.lng;
      view.zoom = 15;
      return;
    }
    let minLat = Infinity, maxLat = -Infinity, minLng = Infinity, maxLng = -Infinity;
    pinned.forEach(({coords}) => {
      if (coords.lat < minLat) minLat = coords.lat;
      if (coords.lat > maxLat) maxLat = coords.lat;
      if (coords.lng < minLng) minLng = coords.lng;
      if (coords.lng > maxLng) maxLng = coords.lng;
    });
    view.centerLat = (minLat + maxLat) / 2;
    view.centerLng = (minLng + maxLng) / 2;
    const {width, height} = viewportSize();
    const usableW = Math.max(120, width - 96);
    const usableH = Math.max(120, height - 96);
    let chosenZoom = MIN_ZOOM;
    for (let z = 16; z >= MIN_ZOOM; z--) {
      const nw = latLngToWorld(maxLat, minLng, z);
      const se = latLngToWorld(minLat, maxLng, z);
      if (Math.abs(se.x - nw.x) <= usableW && Math.abs(se.y - nw.y) <= usableH) {
        chosenZoom = z;
        break;
      }
    }
    view.zoom = chosenZoom;
  }

  function initializeView(entries) {
    if (view.initialized) return;
    view.initialized = true;
    if (state.selected) {
      const picked = entries.find(item => String(item.shop.id) === state.selected);
      if (picked && picked.coords) {
        view.centerLat = picked.coords.lat;
        view.centerLng = picked.coords.lng;
        view.zoom = 15;
        return;
      }
    }
    fitPins(entries);
  }

  function renderNotice(entries) {
    const node = $('mapNotice');
    const geo = state.geoStatus;
    if (geo.kind === 'locating') {
      node.textContent = t('正在取得目前位置…', '現在地を取得しています…');
      return;
    }
    if (geo.kind === 'unsupported') {
      node.textContent = t('此瀏覽器不支援定位功能。', 'このブラウザでは位置情報を利用できません。');
      return;
    }
    if (geo.kind === 'denied') {
      node.textContent = t('未授權定位權限，無法依距離排序。', '位置情報の許可がないため距離順に並べ替えできません。');
      return;
    }
    if (geo.kind === 'timeout') {
      node.textContent = t('定位逾時，請稍後再試。', '位置情報の取得がタイムアウトしました。もう一度お試しください。');
      return;
    }
    if (geo.kind === 'unavailable') {
      node.textContent = t('目前無法取得位置資訊。', '現在地を取得できませんでした。');
      return;
    }
    if (geo.kind === 'ready') {
      node.textContent = t(
        `已依距離排序 · 最近：${geo.nearestName}（${formatDistance(geo.distanceKm)}）`,
        `近い順に並べ替え済 · 最寄り：${geo.nearestName}（${formatDistance(geo.distanceKm)}）`
      );
      return;
    }
    if (geo.kind === 'readyNoPins') {
      node.textContent = t('已取得目前位置，但目前篩選清單尚無座標店家。', '現在地を取得しましたが、座標付きの該当店舗がありません。');
      return;
    }
    if (googleFallback) {
      node.textContent = t(
        'Google Maps 載入失敗，已自動切換為內建互動地圖。',
        'Google Maps を読み込めなかったため、内蔵インタラクティブ地図に切り替えました。'
      );
      return;
    }
    const pinnedCount = entries.filter(item => item.coords).length;
    if (state.phase === 'ready') {
      node.textContent = pinnedCount
        ? t(`地圖顯示 ${pinnedCount} / ${entries.length} 間具座標店家`, `座標付き ${pinnedCount} / ${entries.length} 件を地図に表示`)
        : t('目前篩選店家皆尚未設定座標；仍可從索引開啟 Google Maps。', '該当店舗は座標未設定です。索引から Google Maps を開けます。');
    } else {
      node.textContent = '';
    }
  }

  function renderTiles() {
    const tilesEl = $('mapTiles');
    const {width, height} = viewportSize();
    const z = clampZoom(view.zoom);
    const center = latLngToWorld(view.centerLat, view.centerLng, z);
    const left = center.x - width / 2;
    const top = center.y - height / 2;
    const minTx = Math.floor(left / TILE_SIZE);
    const maxTx = Math.floor((left + width) / TILE_SIZE);
    const minTy = Math.floor(top / TILE_SIZE);
    const maxTy = Math.floor((top + height) / TILE_SIZE);
    const count = Math.pow(2, z);
    const visible = [];

    for (let tx = minTx; tx <= maxTx && visible.length < 64; tx++) {
      const wrappedX = ((tx % count) + count) % count;
      for (let ty = minTy; ty <= maxTy && visible.length < 64; ty++) {
        if (ty < 0 || ty >= count) continue;
        const key = `${z}/${wrappedX}/${ty}`;
        let cached = tileCache.get(key);
        if (!cached) {
          const img = el('img', 'map-tile');
          img.src = `https://tile.openstreetmap.org/${z}/${wrappedX}/${ty}.png`;
          img.alt = '';
          img.width = TILE_SIZE;
          img.height = TILE_SIZE;
          img.draggable = false;
          cached = {img, failed: false};
          img.addEventListener('error', () => {
            cached.failed = true;
            img.hidden = true;
          });
          tileCache.set(key, cached);
          if (tileCache.size > 160) {
            const oldestKey = tileCache.keys().next().value;
            tileCache.delete(oldestKey);
          }
        }
        if (cached.failed) continue;
        if (cached.img.style) {
          cached.img.style.left = `${Math.round(tx * TILE_SIZE - left)}px`;
          cached.img.style.top = `${Math.round(ty * TILE_SIZE - top)}px`;
        }
        visible.push(cached.img);
      }
    }
    tilesEl.replaceChildren(...visible);
  }

  function renderPins(entries) {
    const pinsEl = $('mapPins');
    const nodes = [];
    if (view.userLocation) {
      const userPos = projectPin(view.userLocation.lat, view.userLocation.lng);
      const userPin = el('div', 'user-pin');
      userPin.id = 'userPin';
      userPin.setAttribute('role', 'img');
      userPin.setAttribute('aria-label', t('目前位置', '現在地'));
      if (userPin.style) {
        userPin.style.left = `${Math.round(userPos.x)}px`;
        userPin.style.top = `${Math.round(userPos.y)}px`;
      }
      nodes.push(userPin);
    }

    entries.forEach(({shop, coords, distanceKm}) => {
      if (!coords) return;
      const pos = projectPin(coords.lat, coords.lng);
      const isSelected = String(shop.id) === state.selected;
      const visited = visitStatusOf(shop) === 'visited';
      const closed = shop.tabelog_status === 'closed';
      const classes = ['map-pin'];
      if (visited) classes.push('is-visited');
      if (closed) classes.push('is-closed');
      if (isSelected) classes.push('is-selected');

      const pin = el('button', classes.join(' '));
      pin.type = 'button';
      pin.dataset.shopId = String(shop.id);
      pin.setAttribute('data-shop-id', String(shop.id));
      pin.setAttribute('aria-pressed', String(isSelected));
      const labelParts = [
        shop.name,
        [shop.area, shop.category].filter(Boolean).join(' · '),
        visited ? t('已吃過', '訪問済') : t('想去', '行きたい'),
        distanceKm != null ? formatDistance(distanceKm) : '',
      ].filter(Boolean);
      pin.setAttribute('aria-label', labelParts.join(' · '));
      pin.title = shop.name;
      if (pin.style) {
        pin.style.left = `${Math.round(pos.x)}px`;
        pin.style.top = `${Math.round(pos.y)}px`;
      }
      const mark = closed ? '閉' : (visited ? '済' : '食');
      const stamp = el('span', 'map-pin-stamp', mark);
      stamp.setAttribute('aria-hidden', 'true');
      pin.append(stamp, el('span', 'map-pin-label', shop.name));
      pin.addEventListener('click', event => {
        if (event && typeof event.stopPropagation === 'function') event.stopPropagation();
        choose(shop.id, {pan: false, focusCard: true, scrollList: true});
      });
      nodes.push(pin);
    });

    pinsEl.replaceChildren(...nodes);
  }

  function syncViewportData() {
    const mapEl = $('interactiveMap');
    mapEl.dataset.centerLat = view.centerLat.toFixed(5);
    mapEl.dataset.centerLng = view.centerLng.toFixed(5);
    mapEl.dataset.zoom = String(view.zoom);
  }

  function syncZoomButtons() {
    $('zoomIn').disabled = view.zoom >= MAX_ZOOM;
    $('zoomOut').disabled = view.zoom <= MIN_ZOOM;
  }

  function buildGoogleMarkerStyle(shop, isSelected) {
    const gm = window.google.maps;
    const closed = shop.tabelog_status === 'closed';
    const visited = visitStatusOf(shop) === 'visited';
    let fillColor = '#c53929';
    let scale = 1.4;
    let zIndex = 20;
    if (isSelected) {
      fillColor = '#993e2e';
      scale = 1.75;
      zIndex = 100;
    } else if (closed) {
      fillColor = '#8a8175';
      scale = 1.25;
      zIndex = 10;
    } else if (visited) {
      fillColor = '#4f6147';
      scale = 1.4;
      zIndex = 20;
    }
    return {
      zIndex,
      icon: {
        path: PIN_SVG_PATH,
        fillColor,
        fillOpacity: 1,
        strokeColor: '#ffffff',
        strokeWeight: 1.5,
        scale,
        anchor: new gm.Point(12, 22),
      },
    };
  }

  function buildInfoWindowContent(entry) {
    const {shop, distanceKm} = entry;
    const box = el('div', 'gm-shop-popup');
    box.append(el('h4', 'gm-shop-title', shop.name));

    const badges = el('div', 'map-badges');
    badges.append(visitBadge(shop));
    const statusBadge = tabelogStatusBadge(shop);
    if (statusBadge) badges.append(statusBadge);
    if (distanceKm != null) badges.append(el('span', 'map-badge is-distance', formatDistance(distanceKm)));
    box.append(badges);

    const metaText = [shop.area, shop.category].filter(Boolean).join(' · ');
    if (metaText) box.append(el('p', 'meta gm-shop-meta', metaText));
    box.append(el('p', 'meta gm-shop-budget price', budgetSummary(shop)));

    const actions = el('div', 'actions gm-shop-actions');
    actions.append(N.link(t('在 Google Maps 開啟', 'Google Maps で開く'), N.mapsUrl(shop), true));
    if (N.safeUrl(shop.tabelog_url)) {
      actions.append(N.link('食べログ', N.safeUrl(shop.tabelog_url), true));
    }
    actions.append(N.link(t('筆記／詳情', 'ノート／詳細'), `/?shop=${shop.id}`));
    box.append(actions);
    return box;
  }

  function closeGoogleInfoWindow() {
    infoWindowOpenId = null;
    if (googleInfoWindow && typeof googleInfoWindow.close === 'function') {
      googleInfoWindow.close();
    }
  }

  function openGoogleInfoWindow(shopId) {
    if (!googleMode || !gmap || !googleInfoWindow) return;
    const record = googleMarkers.get(String(shopId));
    if (!record) {
      closeGoogleInfoWindow();
      return;
    }
    infoWindowOpenId = String(shopId);
    googleInfoWindow.setContent(buildInfoWindowContent(record.entry));
    googleInfoWindow.open(gmap, record.marker);
  }

  function clearGoogleMarkers() {
    for (const {marker} of googleMarkers.values()) {
      if (marker && typeof marker.setMap === 'function') marker.setMap(null);
    }
    googleMarkers.clear();
  }

  function renderGoogleUserMarker() {
    if (!googleMode || !gmap) return;
    if (googleUserMarker && typeof googleUserMarker.setMap === 'function') {
      googleUserMarker.setMap(null);
      googleUserMarker = null;
    }
    if (!view.userLocation) return;
    const gm = window.google.maps;
    googleUserMarker = new gm.Marker({
      position: {lat: view.userLocation.lat, lng: view.userLocation.lng},
      map: gmap,
      title: t('目前位置', '現在地'),
      zIndex: 90,
      icon: {
        path: gm.SymbolPath.CIRCLE,
        scale: 8,
        fillColor: '#1a73e8',
        fillOpacity: 1,
        strokeColor: '#ffffff',
        strokeWeight: 2,
      },
    });
  }

  function renderGoogleMarkers(entries) {
    if (!googleMode || !gmap) return;
    const gm = window.google.maps;
    clearGoogleMarkers();
    entries.forEach(entry => {
      const {shop, coords} = entry;
      if (!coords) return;
      const isSelected = String(shop.id) === state.selected;
      const style = buildGoogleMarkerStyle(shop, isSelected);
      const marker = new gm.Marker({
        position: {lat: coords.lat, lng: coords.lng},
        map: gmap,
        title: shop.name,
        icon: style.icon,
        zIndex: style.zIndex,
      });
      if (typeof marker.addListener === 'function') {
        marker.addListener('click', () => {
          choose(shop.id, {pan: false, focusCard: true, scrollList: true, openInfo: true});
        });
      }
      googleMarkers.set(String(shop.id), {marker, entry});
    });
    renderGoogleUserMarker();
    if (infoWindowOpenId && googleMarkers.has(infoWindowOpenId)) {
      const active = googleMarkers.get(infoWindowOpenId);
      googleInfoWindow.setContent(buildInfoWindowContent(active.entry));
      googleInfoWindow.open(gmap, active.marker);
    } else if (infoWindowOpenId) {
      closeGoogleInfoWindow();
    }
  }

  function fitGoogleBounds(entries) {
    if (!googleMode || !gmap) return;
    const gm = window.google.maps;
    const pinned = entries.filter(item => item.coords);
    fitPins(entries);
    if (!pinned.length) {
      if (typeof gmap.setCenter === 'function') gmap.setCenter({lat: DEFAULT_CENTER.lat, lng: DEFAULT_CENTER.lng});
      if (typeof gmap.setZoom === 'function') gmap.setZoom(DEFAULT_ZOOM);
      syncViewportData();
      syncZoomButtons();
      return;
    }
    const bounds = new gm.LatLngBounds();
    pinned.forEach(({coords}) => bounds.extend({lat: coords.lat, lng: coords.lng}));
    if (typeof gmap.fitBounds === 'function') gmap.fitBounds(bounds);
    if (pinned.length === 1) {
      view.zoom = 15;
      if (typeof gmap.setZoom === 'function') gmap.setZoom(15);
      if (gm.event && typeof gm.event.addListenerOnce === 'function') {
        gm.event.addListenerOnce(gmap, 'idle', () => {
          if (typeof gmap.getZoom === 'function' && gmap.getZoom() > 15) gmap.setZoom(15);
        });
      }
    }
    syncViewportData();
    syncZoomButtons();
  }

  function syncInitialGoogleView(entries) {
    if (!googleMode || !gmap || googleBoundsFitted || state.phase !== 'ready') return;
    googleBoundsFitted = true;
    if (state.selected) {
      const picked = entries.find(item => String(item.shop.id) === state.selected);
      if (picked && picked.coords) {
        view.centerLat = picked.coords.lat;
        view.centerLng = picked.coords.lng;
        view.zoom = Math.max(view.zoom, 15);
        if (typeof gmap.panTo === 'function') gmap.panTo({lat: picked.coords.lat, lng: picked.coords.lng});
        if (typeof gmap.setZoom === 'function') gmap.setZoom(view.zoom);
        syncViewportData();
        syncZoomButtons();
        openGoogleInfoWindow(picked.shop.id);
        return;
      }
    }
    fitGoogleBounds(entries);
  }

  function initGoogleMap() {
    if (gmap) return;
    if (typeof window === 'undefined' || !window.google || !window.google.maps || typeof window.google.maps.Map !== 'function') {
      fallbackToSlippyMap();
      return;
    }
    const gm = window.google.maps;
    const canvas = $('googleMapCanvas');
    googleMode = true;
    googleFallback = false;
    canvas.hidden = false;
    $('mapTiles').hidden = true;
    $('mapPins').hidden = true;
    $('interactiveMap').classList.add('is-google-map');

    gmap = new gm.Map(canvas, {
      center: {lat: view.centerLat, lng: view.centerLng},
      zoom: view.zoom,
      mapTypeControl: false,
      streetViewControl: true,
      fullscreenControl: true,
      zoomControl: true,
      gestureHandling: 'greedy',
    });
    googleInfoWindow = new gm.InfoWindow();

    if (typeof gmap.addListener === 'function') {
      gmap.addListener('zoom_changed', () => {
        const z = typeof gmap.getZoom === 'function' ? gmap.getZoom() : null;
        if (typeof z === 'number' && Number.isFinite(z)) {
          view.zoom = clampZoom(z);
          syncViewportData();
          syncZoomButtons();
        }
      });
      gmap.addListener('center_changed', () => {
        const c = typeof gmap.getCenter === 'function' ? gmap.getCenter() : null;
        if (c) {
          const lat = typeof c.lat === 'function' ? c.lat() : c.lat;
          const lng = typeof c.lng === 'function' ? c.lng() : c.lng;
          if (validCoord(lat, lng)) {
            view.centerLat = lat;
            view.centerLng = lng;
            syncViewportData();
          }
        }
      });
    }

    renderAttribution();
    renderNotice(lastFiltered);
    renderMapViewport(lastFiltered);
    syncInitialGoogleView(lastFiltered);
  }

  function fallbackToSlippyMap() {
    clearGoogleMarkers();
    if (googleUserMarker && typeof googleUserMarker.setMap === 'function') {
      googleUserMarker.setMap(null);
    }
    googleUserMarker = null;
    closeGoogleInfoWindow();
    googleInfoWindow = null;
    gmap = null;
    googleMode = false;
    googleFallback = true;
    googleBoundsFitted = false;
    $('googleMapCanvas').hidden = true;
    $('mapTiles').hidden = false;
    $('mapPins').hidden = false;
    $('interactiveMap').classList.remove('is-google-map');
    renderAttribution();
    renderNotice(lastFiltered);
    renderMapViewport(lastFiltered);
  }

  function loadGoogleMapsApi() {
    if (!googleApiKey) return;
    if (typeof window !== 'undefined') {
      window.gm_authFailure = () => fallbackToSlippyMap();
      if (window.google && window.google.maps && typeof window.google.maps.Map === 'function') {
        initGoogleMap();
        return;
      }
    }
    const docLang = (document.documentElement && document.documentElement.lang) || '';
    const script = document.createElement('script');
    script.async = true;
    script.src = `https://maps.googleapis.com/maps/api/js?key=${encodeURIComponent(googleApiKey)}&v=weekly&language=${docLang === 'ja' ? 'ja' : 'zh-TW'}&region=JP`;
    let settled = false;
    const onLoad = () => {
      if (settled) return;
      settled = true;
      if (typeof window !== 'undefined' && window.google && window.google.maps && typeof window.google.maps.Map === 'function') {
        initGoogleMap();
      } else {
        fallbackToSlippyMap();
      }
    };
    const onError = () => {
      if (settled) return;
      settled = true;
      fallbackToSlippyMap();
    };
    script.onload = onLoad;
    script.onerror = onError;
    if (typeof script.addEventListener === 'function') {
      script.addEventListener('load', onLoad);
      script.addEventListener('error', onError);
    }
    const target = document.head || document.body;
    if (target && typeof target.appendChild === 'function') target.appendChild(script);
    else if (target && typeof target.append === 'function') target.append(script);
  }

  function renderMapViewport(entries = lastFiltered) {
    syncViewportData();
    if (googleMode && gmap) {
      renderGoogleMarkers(entries);
      syncZoomButtons();
      return;
    }
    renderTiles();
    renderPins(entries);
    syncZoomButtons();
  }

  function renderSelected(entries) {
    const panel = $('selectedShop');
    panel.replaceChildren();
    panel.hidden = true;
    if (!state.selected) return;

    const entry = entries.find(item => String(item.shop.id) === state.selected)
      || (() => {
        const shop = state.shops.find(item => String(item.id) === state.selected);
        if (!shop) return null;
        const coords = resolveCoords(shop);
        const distanceKm = (coords && view.userLocation)
          ? haversineKm(view.userLocation.lat, view.userLocation.lng, coords.lat, coords.lng)
          : null;
        return {shop, coords, distanceKm};
      })();

    panel.hidden = false;
    if (!entry) {
      panel.append(el('p', '', t(
        '這間店已不在清單中，請從索引選擇其他店家。',
        'このお店はリストにありません。索引から別のお店を選んでください。'
      )));
      return;
    }

    const {shop, coords, distanceKm} = entry;
    const head = el('div', 'selected-shop-head');
    head.append(el('span', 'meta', t('已選取的店家', '選択中のお店')), visitBadge(shop));
    const statusBadge = tabelogStatusBadge(shop);
    if (statusBadge) head.append(statusBadge);
    if (distanceKm != null) head.append(el('span', 'map-badge is-distance', formatDistance(distanceKm)));

    panel.append(head, el('h3', '', shop.name));

    const metaText = [shop.area, shop.category].filter(Boolean).join(' · ');
    if (metaText) panel.append(el('p', 'meta selected-shop-meta', metaText));

    panel.append(el('p', 'meta selected-shop-budget price', budgetSummary(shop)));

    if (coords) {
      panel.append(el('p', 'meta selected-shop-coords',
        `${t('座標', '座標')} ${coords.lat.toFixed(4)}, ${coords.lng.toFixed(4)}`));
    } else {
      panel.append(el('p', 'meta selected-shop-coords', t(
        '尚未設定座標，無法在地圖上顯示標記，可直接從 Google Maps 搜尋位置。',
        '座標が未設定のため地図上にピンを表示できません。Google Maps で場所を検索できます。'
      )));
    }

    const actions = el('div', 'actions');
    actions.append(N.link(t('在 Google Maps 開啟', 'Google Maps で開く'), N.mapsUrl(shop), true));
    if (N.safeUrl(shop.tabelog_url)) {
      actions.append(N.link('食べログ', N.safeUrl(shop.tabelog_url), true));
    }
    actions.append(N.link(t('筆記／詳情', 'ノート／詳細'), `/?shop=${shop.id}`));
    actions.append(makeShortlistButton(shop, 'map-selected-shortlist-toggle'));
    panel.append(actions);
  }

  function renderList(entries) {
    const listEl = $('mapList');
    listEl.replaceChildren();
    N.status($('mapState'), entries.length
      ? t(`共 ${entries.length} 間店`, `${entries.length} 件のお店`)
      : t('沒有符合的店家，請修改搜尋或篩選條件。', '該当するお店はありません。検索条件を変更してください。'));

    if (!entries.length) {
      const clear = el('button', '', t('清除篩選', '絞り込みをクリア'));
      clear.type = 'button';
      clear.addEventListener('click', () => {
        const hadFilters = Boolean(
          $('mapKeyword').value || $('mapArea').value || $('mapCategory').value || $('mapVisitStatus').value
        );
        $('mapKeyword').value = '';
        $('mapArea').value = '';
        $('mapCategory').value = '';
        $('mapVisitStatus').value = '';
        if (!hadFilters && state.shortlistIds.length) {
          clearMapShortlist();
        } else {
          render();
        }
        $('mapKeyword').focus();
      });
      $('mapState').append(clear);
      return null;
    }

    let currentEntry = null;
    entries.forEach(({shop, coords, distanceKm}) => {
      const isSelected = String(shop.id) === state.selected;
      const entryEl = el('div', 'map-entry');
      entryEl.dataset.shopId = String(shop.id);

      const row = el('a', 'map-row');
      row.href = `/?shop=${shop.id}`;
      row.append(
        el('strong', '', shop.name),
        el('span', 'meta', [shop.area, shop.category].filter(Boolean).join(' · '))
      );

      const badges = el('span', 'map-badges');
      badges.append(visitBadge(shop));
      const statusBadge = tabelogStatusBadge(shop);
      if (statusBadge) badges.append(statusBadge);
      if (distanceKm != null) badges.append(el('span', 'map-badge is-distance', formatDistance(distanceKm)));
      if (!coords) badges.append(el('span', 'map-badge is-muted', t('尚未設定座標', '座標未設定')));
      row.append(badges);

      if (isSelected) {
        row.setAttribute('aria-current', 'true');
        row.append(el('span', 'meta', t('已選取 · 查看筆記', '選択中 · ノートを見る')));
        currentEntry = entryEl;
      }

      const actions = el('div', 'map-entry-actions');
      const button = el('button', 'map-select', t('選取', '選択'));
      button.type = 'button';
      button.setAttribute('aria-label', t(`選取 ${shop.name}`, `${shop.name} を選択`));
      button.setAttribute('aria-pressed', String(isSelected));
      button.addEventListener('click', () => choose(shop.id, {pan: true, focusCard: true, scrollList: false}));

      actions.append(button, makeShortlistButton(shop, 'map-row-shortlist-toggle'));
      entryEl.append(row, actions);
      listEl.append(entryEl);
    });
    return currentEntry;
  }

  function syncMapUrl() {
    const url = new URL(location.href);
    if (state.selected) url.searchParams.set('shop', String(state.selected));
    else url.searchParams.delete('shop');
    if (state.shortlistIds.length) url.searchParams.set('ids', formatShortlistIds(state.shortlistIds));
    else url.searchParams.delete('ids');
    history.replaceState(null, '', formatUrlWithRawIds(url));
  }

  function updateUrlShop(id) {
    state.selected = String(id);
    syncMapUrl();
  }

  function refitMapToEntries(entries) {
    if (googleMode && gmap) {
      fitGoogleBounds(entries);
      return;
    }
    fitPins(entries);
    renderMapViewport(entries);
  }

  function toggleShortlist(id) {
    const numId = Number(id);
    if (!Number.isSafeInteger(numId) || numId <= 0) return;
    if (state.shortlistIds.includes(numId)) {
      state.shortlistIds = state.shortlistIds.filter(item => item !== numId);
    } else if (state.shortlistIds.length < MAX_SHORTLIST_IDS) {
      state.shortlistIds = [...state.shortlistIds, numId];
    } else {
      return;
    }
    resetShareState(mapShortlistShare);
    syncMapUrl();
    render();
    if (state.phase === 'ready') refitMapToEntries(lastFiltered);
  }

  function clearMapShortlist() {
    state.shortlistIds = [];
    resetShareState(mapShortlistShare);
    syncMapUrl();
    render();
    if (state.phase === 'ready') refitMapToEntries(lastFiltered);
  }

  function handlePopstate() {
    const params = new URLSearchParams(location.search);
    state.selected = params.get('shop');
    const nextIds = parseShortlistIds(params.get('ids'));
    const idsChanged = formatShortlistIds(nextIds) !== formatShortlistIds(state.shortlistIds);
    state.shortlistIds = nextIds;
    if (idsChanged) resetShareState(mapShortlistShare);
    state.scrolled = false;
    render();
    if (idsChanged && state.phase === 'ready') refitMapToEntries(lastFiltered);
  }

  function choose(id, {pan = true, focusCard = true, scrollList = false, openInfo = true} = {}) {
    state.selected = String(id);
    state.scrolled = !scrollList;
    updateUrlShop(state.selected);
    if (googleMode) infoWindowOpenId = openInfo ? state.selected : null;
    if (pan) {
      const shop = state.shops.find(item => String(item.id) === state.selected);
      const coords = shop ? resolveCoords(shop) : null;
      if (coords) {
        view.centerLat = coords.lat;
        view.centerLng = coords.lng;
        if (googleMode && gmap) {
          const curZoom = typeof gmap.getZoom === 'function' ? gmap.getZoom() : view.zoom;
          const safeZoom = typeof curZoom === 'number' && Number.isFinite(curZoom) ? curZoom : view.zoom;
          view.zoom = Math.max(safeZoom, 16);
          if (typeof gmap.panTo === 'function') gmap.panTo({lat: coords.lat, lng: coords.lng});
          if (safeZoom < 16 && typeof gmap.setZoom === 'function') gmap.setZoom(16);
        } else {
          view.zoom = Math.max(view.zoom, 15);
        }
      }
    }
    const current = render();
    if (scrollList && current && typeof current.scrollIntoView === 'function') {
      current.scrollIntoView({block: 'nearest'});
      state.scrolled = true;
    }
    if (focusCard) {
      $('selectedShop').focus();
      if (typeof $('selectedShop').scrollIntoView === 'function') {
        $('selectedShop').scrollIntoView({block: 'nearest'});
      }
    }
  }

  function render() {
    renderSharedDrawer();
    renderControlLabels();
    renderAttribution();
    renderFilters();
    renderMapShortlistBar();

    if (state.phase === 'loading') {
      $('mapList').replaceChildren();
      $('selectedShop').replaceChildren();
      $('selectedShop').hidden = true;
      N.status($('mapState'), t('讀取店家索引…', 'お店の索引を読み込み中…'));
      renderNotice([]);
      renderMapViewport([]);
      return null;
    }
    if (state.phase === 'error') {
      $('mapList').replaceChildren();
      $('selectedShop').replaceChildren();
      $('selectedShop').hidden = true;
      N.status($('mapState'), t('清單讀取失敗，請重試。', 'リストを読み込めませんでした。'), load);
      renderNotice([]);
      renderMapViewport([]);
      return null;
    }

    const entries = computeFiltered();
    lastFiltered = entries;
    initializeView(entries);
    renderNotice(entries);
    renderMapViewport(entries);
    syncInitialGoogleView(entries);
    renderSelected(entries);
    const current = renderList(entries);

    if (current && !state.scrolled) {
      if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => current.scrollIntoView && current.scrollIntoView({block: 'nearest'}));
      }
      state.scrolled = true;
    }
    return current;
  }

  function zoomBy(delta) {
    const baseZoom = (googleMode && gmap && typeof gmap.getZoom === 'function' && Number.isFinite(gmap.getZoom()))
      ? gmap.getZoom()
      : view.zoom;
    const next = clampZoom(baseZoom + delta);
    if (next === view.zoom && !googleMode) return;
    view.zoom = next;
    if (googleMode && gmap) {
      if (typeof gmap.setZoom === 'function') gmap.setZoom(next);
      syncViewportData();
      syncZoomButtons();
      return;
    }
    renderMapViewport();
  }

  function panByPixels(dx, dy) {
    const center = latLngToWorld(view.centerLat, view.centerLng, view.zoom);
    const next = worldToLatLng(center.x + dx, center.y + dy, view.zoom);
    view.centerLat = next.lat;
    view.centerLng = next.lng;
    renderMapViewport();
  }

  function requestNearMe() {
    const geo = typeof navigator !== 'undefined' ? navigator.geolocation : null;
    if (!geo || typeof geo.getCurrentPosition !== 'function') {
      state.geoStatus = {kind: 'unsupported'};
      render();
      return;
    }
    state.geoStatus = {kind: 'locating'};
    $('nearMe').disabled = true;
    renderNotice(lastFiltered);

    geo.getCurrentPosition(
      position => {
        $('nearMe').disabled = false;
        const lat = position?.coords?.latitude;
        const lng = position?.coords?.longitude;
        if (!validCoord(lat, lng)) {
          state.geoStatus = {kind: 'unavailable'};
          render();
          return;
        }
        view.userLocation = {lat, lng};
        const filtered = computeFiltered();
        const nearest = filtered.find(item => item.distanceKm != null);
        if (nearest) {
          state.selected = String(nearest.shop.id);
          state.scrolled = false;
          updateUrlShop(nearest.shop.id);
          view.centerLat = nearest.coords.lat;
          view.centerLng = nearest.coords.lng;
          view.zoom = Math.max(view.zoom, 14);
          state.geoStatus = {
            kind: 'ready',
            nearestName: nearest.shop.name,
            distanceKm: nearest.distanceKm,
          };
        } else {
          view.centerLat = lat;
          view.centerLng = lng;
          view.zoom = Math.max(view.zoom, 14);
          state.geoStatus = {kind: 'readyNoPins'};
        }
        if (googleMode) infoWindowOpenId = nearest ? String(nearest.shop.id) : null;
        render();
        if (googleMode && gmap) {
          const target = nearest ? {lat: nearest.coords.lat, lng: nearest.coords.lng} : {lat, lng};
          if (typeof gmap.panTo === 'function') gmap.panTo(target);
          if (typeof gmap.setZoom === 'function') gmap.setZoom(view.zoom);
        }
        if (nearest) $('selectedShop').focus();
      },
      error => {
        $('nearMe').disabled = false;
        const code = error && error.code;
        if (code === 1) state.geoStatus = {kind: 'denied'};
        else if (code === 3) state.geoStatus = {kind: 'timeout'};
        else state.geoStatus = {kind: 'unavailable'};
        render();
      },
      {enableHighAccuracy: false, timeout: 10000, maximumAge: 60000}
    );
  }

  function bindMapInteractions() {
    const mapEl = $('interactiveMap');
    $('zoomIn').addEventListener('click', () => zoomBy(1));
    $('zoomOut').addEventListener('click', () => zoomBy(-1));
    $('fitAllPins').addEventListener('click', () => {
      if (googleMode && gmap) {
        fitGoogleBounds(lastFiltered);
        return;
      }
      fitPins(lastFiltered);
      renderMapViewport();
    });
    $('nearMe').addEventListener('click', requestNearMe);

    mapEl.addEventListener('pointerdown', event => {
      if (googleMode) return;
      if (event.button && event.button !== 0) return;
      if (event.target && typeof event.target.closest === 'function' && event.target.closest('.map-pin')) return;
      drag = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        startCenter: latLngToWorld(view.centerLat, view.centerLng, view.zoom),
      };
      mapEl.classList.add('is-dragging');
      if (typeof mapEl.setPointerCapture === 'function' && event.pointerId != null) {
        try { mapEl.setPointerCapture(event.pointerId); } catch {}
      }
    });

    mapEl.addEventListener('pointermove', event => {
      if (googleMode || !drag || (drag.pointerId != null && event.pointerId !== drag.pointerId)) return;
      const dx = event.clientX - drag.startX;
      const dy = event.clientY - drag.startY;
      const next = worldToLatLng(drag.startCenter.x - dx, drag.startCenter.y - dy, view.zoom);
      view.centerLat = next.lat;
      view.centerLng = next.lng;
      renderMapViewport();
    });

    const endDrag = event => {
      if (!drag) return;
      if (typeof mapEl.releasePointerCapture === 'function' && event.pointerId != null) {
        try { mapEl.releasePointerCapture(event.pointerId); } catch {}
      }
      drag = null;
      mapEl.classList.remove('is-dragging');
    };
    mapEl.addEventListener('pointerup', endDrag);
    mapEl.addEventListener('pointercancel', endDrag);

    mapEl.addEventListener('wheel', event => {
      if (googleMode) return;
      if (event && typeof event.preventDefault === 'function') event.preventDefault();
      zoomBy(event.deltaY < 0 ? 1 : -1);
    }, {passive: false});

    mapEl.addEventListener('keydown', event => {
      if (googleMode) return;
      const prevent = () => { if (event && typeof event.preventDefault === 'function') event.preventDefault(); };
      if (event.key === '+' || event.key === '=') { prevent(); zoomBy(1); }
      else if (event.key === '-' || event.key === '_') { prevent(); zoomBy(-1); }
      else if (event.key === 'ArrowLeft') { prevent(); panByPixels(-80, 0); }
      else if (event.key === 'ArrowRight') { prevent(); panByPixels(80, 0); }
      else if (event.key === 'ArrowUp') { prevent(); panByPixels(0, -80); }
      else if (event.key === 'ArrowDown') { prevent(); panByPixels(0, 80); }
    });

    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('resize', N.debounce(() => renderMapViewport(), 120));
      window.addEventListener('popstate', handlePopstate);
    }
    mapShortlistShare.button = $('copyMapShortlistLink');
    mapShortlistShare.statusNode = $('mapShortlistShareStatus');
    if (mapShortlistShare.button) {
      mapShortlistShare.button.addEventListener('click', () => {
        if (!state.shortlistIds.length) return;
        copyShareUrl(canonicalMapShortlistUrl(), mapShortlistShare);
      });
    }
    const clearBtn = $('clearMapShortlist');
    if (clearBtn) clearBtn.addEventListener('click', clearMapShortlist);
  }

  function uniqueValues(items, key) {
    return Array.from(new Set(items.map(item => item[key]).filter(Boolean))).sort();
  }

  async function load() {
    state.phase = 'loading';
    render();
    try {
      const data = await N.request('/api/restaurants');
      state.shops = (data.restaurants || []).slice().sort((a, b) => a.id - b.id);
      state.areas = (data.areas && data.areas.length) ? data.areas : uniqueValues(state.shops, 'area');
      state.categories = (data.categories && data.categories.length) ? data.categories : uniqueValues(state.shops, 'category');
      state.phase = 'ready';
    } catch {
      state.phase = 'error';
    }
    render();
  }

  $('mapKeyword').addEventListener('input', N.debounce(render));
  ['mapArea', 'mapCategory', 'mapVisitStatus'].forEach(id => $(id).addEventListener('change', render));
  document.addEventListener('languagechange', render);
  bindMapInteractions();
  loadGoogleMapsApi();
  load();
})();
