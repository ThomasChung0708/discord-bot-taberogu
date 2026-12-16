(() => {
  const N = Notebook, {$, t, el} = N;
  const VALID_VISITS = new Set(['wishlist', 'visited']);
  const state = {
    shops: [], areas: [], categories: [], area: '', category: '',
    phase: 'loading', detail: null, detailPhase: 'loading', comments: [], commentError: false,
  };
  const listShare = {status: 'idle', timer: null, version: 0, button: null, statusNode: null, zh: '複製搜尋連結', ja: '検索リンクをコピー'};
  const detailShare = {status: 'idle', timer: null, version: 0, button: null, statusNode: null, zh: '複製店家連結', ja: 'お店のリンクをコピー'};
  let listVersion = 0, detailVersion = 0, trigger = null, triggerId = null;
  let lastFilterKey = '', suppressCloseUrlSync = false;

  function syncSelect(node, label, values, selected) {
    const options = selected && !values.includes(selected) ? [selected, ...values] : values;
    N.fillSelect(node, label, options);
    node.value = selected && options.includes(selected) ? selected : '';
  }
  function filters() {
    syncSelect($('area'), t("全部地區", "すべてのエリア"), state.areas, state.area);
    syncSelect($('category'), t("全部分類", "すべてのジャンル"), state.categories, state.category);
  }
  function parseUrlState(search) {
    const params = new URLSearchParams(search);
    const q = (params.get('q') || '').trim() || (params.get('keyword') || '').trim();
    const area = (params.get('area') || '').trim();
    const category = (params.get('category') || '').trim();
    const visit = [params.get('visit'), params.get('visit_status')]
      .map(value => (value || '').trim())
      .find(value => VALID_VISITS.has(value)) || '';
    return {
      q,
      area,
      category,
      visit,
      openNow: params.get('open_now') === '1',
      openSunday: params.get('open_sunday') === '1',
      shop: (params.get('shop') || '').trim(),
    };
  }
  function applyFilters(next) {
    $('keyword').value = next.q;
    state.area = next.area;
    state.category = next.category;
    filters();
    $('visitStatus').value = next.visit;
    $('openNow').checked = next.openNow;
    $('openSunday').checked = next.openSunday;
  }
  function readControlsIntoState() {
    state.area = $('area').value.trim();
    state.category = $('category').value.trim();
  }
  function currentFilters() {
    const visit = $('visitStatus').value.trim();
    return {
      q: $('keyword').value.trim(),
      area: state.area,
      category: state.category,
      visit: VALID_VISITS.has(visit) ? visit : '',
      openNow: Boolean($('openNow').checked),
      openSunday: Boolean($('openSunday').checked),
    };
  }
  function filterKey(active = currentFilters()) {
    return JSON.stringify([active.q, active.area, active.category, active.visit, active.openNow, active.openSunday]);
  }
  function buildFilterUrl(active = currentFilters()) {
    const url = new URL(location.href);
    url.searchParams.delete('keyword');
    url.searchParams.delete('visit_status');
    const setOrDelete = (key, value) => {
      if (value) url.searchParams.set(key, value);
      else url.searchParams.delete(key);
    };
    setOrDelete('q', active.q);
    setOrDelete('area', active.area);
    setOrDelete('category', active.category);
    setOrDelete('visit', active.visit);
    setOrDelete('open_now', active.openNow ? '1' : '');
    setOrDelete('open_sunday', active.openSunday ? '1' : '');
    if ($('shopDetail').open && triggerId) url.searchParams.set('shop', triggerId);
    else if (!$('shopDetail').open) url.searchParams.delete('shop');
    return url;
  }
  function syncFilterUrl() {
    const url = buildFilterUrl();
    history.replaceState(null, '', url);
    return url;
  }
  function canonicalShopUrl(id) {
    const url = new URL('/', location.href);
    url.searchParams.set('shop', String(id));
    return url.href;
  }
  function shareFallbackText() {
    return t("無法自動複製，請直接複製網址列連結。", "自動コピーできませんでした。アドレスバーのURLをコピーしてください。");
  }
  function renderShareState(target) {
    if (target.button) {
      target.button.textContent = target.status === 'copied' ? t("已複製連結", "コピーしました") : t(target.zh, target.ja);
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
  function statusBadges(shop, extraClass = '') {
    const wrap = el('span', ['status-badges', extraClass].filter(Boolean).join(' '));
    const visit = shop.visit_status === 'visited' ? 'visited' : 'wishlist';
    const visitBadge = el(
      'span',
      `status-badge ${visit === 'visited' ? 'is-visited' : 'is-wishlist'}`,
      visit === 'visited' ? t('已吃過', '訪問済') : t('想去', '行きたい')
    );
    visitBadge.dataset.visitStatus = visit;
    wrap.append(visitBadge);
    const tabelogLabels = {
      closed: ['閉店', '閉店'],
      relocated: ['搬遷', '移転'],
      paused: ['暫停刊登', '掲載保留'],
    };
    const label = tabelogLabels[shop.tabelog_status];
    if (label) {
      const alertBadge = el('span', 'status-badge is-alert', t(label[0], label[1]));
      alertBadge.dataset.tabelogStatus = shop.tabelog_status;
      wrap.append(alertBadge);
    }
    if (shop.is_open_now === true) {
      const openBadge = el('span', 'status-badge is-open', t('營業中', '営業中'));
      openBadge.dataset.openNow = 'true';
      wrap.append(openBadge);
    } else if (shop.is_open_now === false && shop.tabelog_status !== 'closed') {
      const closedNowBadge = el('span', 'status-badge is-closed-now', t('休息中', '営業時間外'));
      closedNowBadge.dataset.openNow = 'false';
      wrap.append(closedNowBadge);
    }
    if (shop.is_open_sunday === true) {
      const sundayBadge = el('span', 'status-badge is-sunday', t('週日有開', '日曜営業'));
      sundayBadge.dataset.openSunday = 'true';
      wrap.append(sundayBadge);
    }
    return wrap;
  }
  function prices(shop) {
    const div = el('span', 'row-prices price');
    if (!shop.lunch_budget_text && !shop.dinner_budget_text) {
      div.append(el('span', 'muted', t("預算未記錄", "予算の記録なし")));
      return div;
    }
    [["午餐", "ランチ", shop.lunch_budget_text], ["晚餐", "ディナー", shop.dinner_budget_text]].forEach(([zh, ja, value]) => {
      const row = el('span'); row.append(el('span', 'muted', t(zh, ja)), el('span', '', value || t("未記錄", "記録なし"))); div.append(row);
    });
    return div;
  }
  function clearFilters() {
    applyFilters({q: '', area: '', category: '', visit: '', openNow: false, openSunday: false});
    lastFilterKey = filterKey();
    syncFilterUrl();
    load();
  }
  function renderList() {
    filters();
    $('grid').replaceChildren();
    $('summary').textContent = state.phase === 'ready' ? t(`共 ${state.shops.length} 間店`, `${state.shops.length} 件のお店`) : '';
    if (state.phase === 'loading') return N.status($('listState'), t("正在翻開店家筆記…", "お店のノートを読み込み中…"));
    if (state.phase === 'error') return N.status($('listState'), t("店家清單讀取失敗，請確認連線。", "リストを読み込めませんでした。接続を確認してください。"), load);
    N.status($('listState'), state.shops.length ? '' : t("這一頁還沒有店家。試試其他關鍵字或清除篩選。", "該当するお店はありません。検索条件を変えてみてください。"));
    if (!state.shops.length) {
      const clear = el('button', '', t("清除搜尋條件", "検索条件をクリア")); clear.type = 'button';
      clear.addEventListener('click', clearFilters); $('listState').append(clear);
    }
    state.shops.forEach(shop => {
      const button = el('button', 'shop-row'); button.type = 'button'; button.dataset.testid = 'shop-open'; button.dataset.shopId = shop.id;
      button.setAttribute('aria-haspopup', 'dialog');
      const thumb = el('span', 'shop-thumb'); const img = N.image(shop, '', true);
      if (img) thumb.append(img); else { thumb.textContent = t("未附照片", "写真なし"); thumb.setAttribute('aria-hidden', 'true'); }
      const info = el('span', 'shop-info'); info.append(el('span', 'shop-name', shop.name), el('span', 'meta', [shop.category, shop.area].filter(Boolean).join(" · ")), statusBadges(shop));
      if (shop.recommended_by) info.append(el('span', 'meta', `${t("推薦", "推薦")} · ${shop.recommended_by}`));
      const notes = shop.comment_items || []; const note = notes.length ? notes[notes.length - 1].comment : shop.comments;
      if (note) info.append(el('span', 'row-note', note));
      button.append(thumb, info, prices(shop), el('span', 'open-label', t("看筆記", "詳細")));
      button.addEventListener('click', () => open(shop.id, button)); $('grid').append(button);
    });
  }
  async function load() {
    const version = ++listVersion; state.phase = 'loading'; renderList();
    const active = currentFilters();
    const params = new URLSearchParams();
    if (active.q) params.set('keyword', active.q);
    if (active.area) params.set('area', active.area);
    if (active.category) params.set('category', active.category);
    if (active.visit) params.set('visit_status', active.visit);
    if (active.openNow) params.set('open_now', '1');
    if (active.openSunday) params.set('open_sunday', '1');
    try {
      const data = await N.request(`/api/restaurants?${params}`);
      if (version !== listVersion) return;
      state.shops = data.restaurants.sort((a,b) => a.id-b.id); state.areas = data.areas; state.categories = data.categories; state.phase = 'ready';
    } catch { if (version !== listVersion) return; state.phase = 'error'; }
    renderList();
  }
  function handleFilterChange() {
    readControlsIntoState();
    lastFilterKey = filterKey();
    syncFilterUrl();
    load();
  }
  function fact(list, label, value, wide = false) {
    const div = el('div', wide ? 'wide' : ''); div.append(el('dt', '', label), el('dd', 'preline', value || t("未記錄", "記録なし"))); list.append(div);
  }
  function renderDetail() {
    const content = $('detailContent'); content.replaceChildren();
    detailShare.button = null;
    detailShare.statusNode = null;
    const title = el('h2', '', state.detail?.name || t("店家筆記", "お店のノート")); title.id = 'detailTitle'; content.append(title);
    if (state.detailPhase === 'loading') { const p = el('div', 'state'); p.setAttribute('role', 'status'); N.status(p, t("讀取完整筆記…", "ノートを読み込み中…")); content.append(p); return; }
    if (state.detailPhase === 'error') { const p = el('div', 'state'); p.setAttribute('role', 'alert'); N.status(p, t("找不到店家或連線失敗，請重試。", "お店が見つからないか、接続に失敗しました。"), () => open(triggerId, trigger)); content.append(p); return; }
    const shop = state.detail; const img = N.image(shop, 'detail-image', false); if (img) content.prepend(img);
    content.append(el('p', 'detail-meta meta', [shop.category, shop.area].filter(Boolean).join(" · ")), statusBadges(shop, 'detail-badges'), N.tags(shop));
    const facts = el('dl', 'detail-facts');
    if (!shop.lunch_budget_text && !shop.dinner_budget_text) fact(facts, t("預算", "予算"), null, true);
    else { fact(facts, t("午餐", "ランチ"), shop.lunch_budget_text); fact(facts, t("晚餐", "ディナー"), shop.dinner_budget_text); }
    fact(facts, t("營業時間", "営業時間"), shop.business_hours_text, true); fact(facts, t("推薦者", "推薦者"), shop.recommended_by, true); content.append(facts);
    const links = el('div', 'detail-links');
    if (N.safeUrl(shop.tabelog_url)) links.append(N.link("食べログ", N.safeUrl(shop.tabelog_url), true));
    links.append(N.link(t("在 Google Maps 開啟", "Google Maps で開く"), N.mapsUrl(shop), true), N.link(t("地圖與清單", "地図とリスト"), `/map?shop=${shop.id}`));
    const shareButton = el('button', 'share-button');
    shareButton.type = 'button';
    shareButton.dataset.testid = 'copy-shop-link';
    shareButton.addEventListener('click', () => copyShareUrl(canonicalShopUrl(shop.id), detailShare));
    const shareNote = el('span', 'share-status');
    shareNote.setAttribute('role', 'status');
    shareNote.setAttribute('aria-live', 'polite');
    detailShare.button = shareButton;
    detailShare.statusNode = shareNote;
    renderShareState(detailShare);
    links.append(shareButton, shareNote);
    content.append(links);
    const section = el('section', 'detail-comments'); section.append(el('h3', '', t("朋友的筆記", "友だちのメモ")));
    const notes = el('div', 'comments-list'); notes.setAttribute('aria-live', 'polite');
    if (state.commentError) N.status(notes, t("評論讀取失敗。", "メモを読み込めませんでした。"), loadComments);
    else if (state.comments === null) N.status(notes, t("讀取評論…", "メモを読み込み中…"));
    else N.comments(notes, state.comments);
    section.append(notes); content.append(section);
    if (shop.comments) { const legacy = el('section', 'legacy-note'); legacy.append(el('h3', '', t("舊版筆記", "旧形式のメモ")), el('p', 'preline muted', shop.comments)); content.append(legacy); }
  }
  async function loadComments() {
    const version = detailVersion, id = triggerId; state.comments = null; state.commentError = false; renderDetail();
    try { const data = await N.request(`/api/restaurants/${id}/comments`); if (version !== detailVersion) return; state.comments = data.comments; }
    catch { if (version !== detailVersion) return; state.commentError = true; }
    if ($('shopDetail').open) renderDetail();
  }
  async function open(id, source, {updateUrl = true} = {}) {
    suppressCloseUrlSync = false;
    resetShareState(detailShare);
    detailShare.button = null;
    detailShare.statusNode = null;
    triggerId = String(id); trigger = source || null; const version = ++detailVersion;
    state.detail = null; state.detailPhase = 'loading'; state.comments = null; state.commentError = false; renderDetail();
    if (!$('shopDetail').open) $('shopDetail').showModal();
    $('closeDetail').focus();
    if (updateUrl) {
      const url = new URL(location.href); url.searchParams.set('shop', id); history.replaceState(null, '', url);
    }
    try {
      const shop = await N.request(`/api/restaurants/${encodeURIComponent(id)}`); if (version !== detailVersion) return;
      state.detail = shop; state.detailPhase = 'ready'; renderDetail(); await loadComments();
    } catch { if (version !== detailVersion) return; state.detailPhase = 'error'; renderDetail(); }
  }
  function handlePopstate() {
    const next = parseUrlState(location.search);
    applyFilters(next);
    const nextKey = filterKey();
    if (nextKey !== lastFilterKey) {
      lastFilterKey = nextKey;
      load();
    }
    const isOpen = Boolean($('shopDetail').open);
    if (next.shop) {
      if (!isOpen || triggerId !== next.shop) open(next.shop, null, {updateUrl: false});
    } else if (isOpen) {
      suppressCloseUrlSync = true;
      $('shopDetail').close();
    }
  }
  $('closeDetail').addEventListener('click', () => $('shopDetail').close());
  $('shopDetail').addEventListener('close', () => {
    ++detailVersion;
    resetShareState(detailShare);
    detailShare.button = null;
    detailShare.statusNode = null;
    const skipUrlSync = suppressCloseUrlSync;
    suppressCloseUrlSync = false;
    if (!skipUrlSync) {
      const url = new URL(location.href); url.searchParams.delete('shop'); history.replaceState(null, '', url);
    }
    const row = Array.from(document.querySelectorAll('[data-testid="shop-open"]')).find(node => node.dataset.shopId === triggerId);
    (trigger?.isConnected ? trigger : row || $('keyword')).focus();
  });
  $('shopDetail').addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    const nodes = Array.from($('shopDetail').querySelectorAll('button:not(:disabled),a[href],input,select,textarea,[tabindex="0"]')).filter(node => !node.hidden);
    const first = nodes[0], last = nodes[nodes.length-1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  document.addEventListener('languagechange', () => {
    renderList();
    renderShareState(listShare);
    if ($('shopDetail').open) renderDetail();
  });
  if (typeof window.addEventListener === 'function') window.addEventListener('popstate', handlePopstate);
  $('keyword').addEventListener('input', N.debounce(handleFilterChange));
  ['area', 'category', 'visitStatus', 'openNow', 'openSunday'].forEach(id => $(id).addEventListener('change', handleFilterChange));
  listShare.button = $('copyShareLink');
  listShare.statusNode = $('shareStatus');
  listShare.button.addEventListener('click', () => {
    readControlsIntoState();
    const url = syncFilterUrl();
    copyShareUrl(url.href, listShare);
  });
  renderShareState(listShare);
  const initial = parseUrlState(location.search);
  applyFilters(initial);
  lastFilterKey = filterKey();
  load();
  if (initial.shop) open(initial.shop, null, {updateUrl: false});
})();
