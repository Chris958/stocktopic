let savedSections = {};
let fundFlowPollTimer = null;
let dashboardLoadInFlight = null;
const themeDetailCache = new Map();
let activeDetailLoad = null;
try { savedSections = JSON.parse(localStorage.getItem('stocktopicSections') || '{}'); }
catch (_) { savedSections = {}; }
const state = {
  data: null,
  openTheme: null,
  detail: null,
  detailRequest: 0,
  listLimit: 24,
  authenticated: false,
  view: 'candidates',
  candidateFilter: 'watching',
  themeFilter: 'active',
  backtestFilter: 'all',
  sheet: null,
  lastFocus: null,
  expanded: savedSections
};

const views = {
  sentiment: {
    kicker: '盘中概览 · 主板收盘复盘',
    title: '市场情绪',
    description: '按交易日查看市场广度和连板接力。上海时间 16:10 后尝试更新，分数为历史分位，不代表胜率。'
  },
  candidates: {
    kicker: '早期观察',
    title: '已经形成市场共识，等待证据确认',
    description: '沪深主板触板按上涨原因聚合；未入池候选保留完整审查原因。'
  },
  confirmed: {
    kicker: '重点题材库',
    title: '跟踪已经形成共识的大方向',
    description: '机器人等方向持续跟踪，具体事件作为催化；每日按本地证据更新强势成员。'
  },
  backtest: {
    kicker: '测试票池',
    title: '验证题材股票的次日买入效果',
    description: '开盘后确认买入并实时跟踪涨跌，收盘日线校准后自动结算。'
  },
  alerts: {
    kicker: '系统预警',
    title: '重要机会与数据故障',
    description: '飞书仅推送正式题材机会和高价值机会；风险、数据异常及早期观察仅在系统内展示。'
  }
};

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const escapeHtml = value => String(value ?? '').replace(/[&<>'"]/g, character => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'
}[character]));

async function api(path, options = {}) {
  const response = await fetch(path, {
    cache: 'no-store',
    credentials: 'same-origin',
    ...options,
    headers: {
      'Content-Type': 'application/json',
      'X-StockTopic-Request': '1',
      ...(options.headers || {})
    }
  });
  const body = await response.json().catch(() => ({}));
  if (response.status === 401) {
    if (path !== '/api/v1/auth/login') showLogin('登录已失效，请重新输入密码。');
    throw new Error('用户名或密码不正确');
  }
  if (!response.ok) throw new Error(body.detail || `请求失败 ${response.status}`);
  return body;
}

function showLogin(message = '') {
  state.authenticated = false;
  window.clearLeaderPanel?.();
  window.clearRadar?.();
  window.clearSentiment?.();
  themeDetailCache.clear();
  state.data = null;
  resetThemeList();
  $('#loginBackdrop').classList.remove('authenticated');
  $('#loginError').textContent = message;
  requestAnimationFrame(() => $('#loginPassword').focus());
}

function hideLogin() {
  state.authenticated = true;
  $('#loginBackdrop').classList.add('authenticated');
  $('#loginError').textContent = '';
  $('#loginPassword').value = '';
}

$('#loginForm').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('#loginSubmit');
  const credentials = {
    username: $('#loginUsername').value.trim(),
    password: $('#loginPassword').value
  };
  button.disabled = true;
  button.textContent = '正在验证…';
  $('#loginError').textContent = '';
  try {
    await api('/api/v1/auth/login', {
      method: 'POST', body: JSON.stringify(credentials)
    });
    hideLogin();
    toast('验证通过，正在加载数据');
    await load();
  } catch (error) {
    $('#loginError').textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = '安全登录';
  }
});

$$('[data-view]').forEach(button => button.addEventListener('click', event => {
  if (button.tagName === 'A') {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
  }
  const view = button.dataset.view;
  if (button.closest('#sentimentOverview')) window.followLatestClose?.();
  const changePage = (view === 'sentiment') !== (state.view === 'sentiment');
  if (changePage && location.protocol !== 'file:') {
    history.pushState({view}, '', view === 'sentiment' ? '/sentiment' : '/');
  }
  setView(view);
  if (changePage) window.scrollTo(0, 0);
}));

window.addEventListener('popstate', event => {
  setView(location.pathname === '/sentiment' ? 'sentiment' : event.state?.view || 'candidates');
});

function setView(view) {
  if (!views[view]) return;
  resetThemeList();
  state.view = view;
  document.title = view === 'sentiment' ? '市场情绪 · StockTopic' : 'StockTopic · 题材情绪';
  $('.app-main').classList.toggle('showing-sentiment', view === 'sentiment');
  $$('.nav-item,.mobile-tab').forEach(button => {
    const selected = button.dataset.view === view;
    button.classList.toggle('active', selected);
    if (selected) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
  $$('.view-panel').forEach(panel => panel.classList.toggle('active', panel.id === view));
  const content = views[view];
  $('#sectionKicker').textContent = content.kicker;
  $('#sectionTitle').textContent = content.title;
  $('#sectionDescription').textContent = content.description;
  $('#sentimentOverview').hidden = view !== 'candidates';
  if (view === 'sentiment') {
    if (state.authenticated) window.refreshSentiment?.();
  } else {
    if (view === 'candidates' && state.authenticated) window.refreshSentimentOverview?.();
  if (state.view === 'candidates' && state.authenticated) window.refreshRadar?.();
    renderActiveView();
  }
  updateSectionCount();
  if (window.innerWidth < 861) {
    $('.content-shell').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}

$$('[data-theme-filter]').forEach(button => button.addEventListener('click', () => {
  resetThemeList();
  state.themeFilter = button.dataset.themeFilter;
  $$('[data-theme-filter]').forEach(item => item.classList.toggle('active', item === button));
  renderConfirmed();
  updateSectionCount();
}));

$$('[data-candidate-filter]').forEach(button => button.addEventListener('click', () => {
  resetThemeList();
  state.candidateFilter = button.dataset.candidateFilter;
  $$('[data-candidate-filter]').forEach(item => item.classList.toggle('active', item === button));
  renderCandidates();
  updateSectionCount();
}));

$$('[data-backtest-filter]').forEach(button => button.addEventListener('click', () => {
  state.backtestFilter = button.dataset.backtestFilter;
  $$('[data-backtest-filter]').forEach(item => item.classList.toggle('active', item === button));
  renderBacktest();
  updateSectionCount();
}));

$('#refresh').addEventListener('click', () => load(true));
$('#marketCycleExpand').addEventListener('click', () => {
  state.showAllMarketCycles = !state.showAllMarketCycles;
  renderMarketCycles();
});
$('#accountButton').addEventListener('click', event => openSheet('logout', {}, event.currentTarget));
$('#feishuTest').addEventListener('click', event => openSheet('feishu', {}, event.currentTarget));
$('#sheetBackdrop').addEventListener('click', closeSheet);
$$('[data-close-sheet]').forEach(button => button.addEventListener('click', closeSheet));
document.addEventListener('keydown', event => {
  const sheet = $('#actionSheet');
  if (event.key === 'Escape' && !sheet.hidden) closeSheet();
  if (event.key !== 'Tab' || sheet.hidden) return;
  const focusable = [...sheet.querySelectorAll('button:not([disabled]), input:not([disabled]), textarea:not([disabled])')];
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable.at(-1);
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault(); last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault(); first.focus();
  }
});

function load(manual = false) {
  if (state.view === 'candidates' && state.authenticated) window.refreshSentimentOverview?.(manual);
  if (state.view === 'candidates' && state.authenticated) window.refreshRadar?.();
  if (state.view === 'sentiment' && state.authenticated) window.refreshSentiment?.();
  if (state.authenticated) window.refreshLeaderPanel?.();
  if (dashboardLoadInFlight) return dashboardLoadInFlight;
  dashboardLoadInFlight = (async () => {
    const refresh = $('#refresh');
    refresh.classList.add('loading');
    try {
      const index = await api('/api/v1/theme-display');
      if (!state.authenticated) return;
      state.data = { ...state.data, themes: index.themes, display_snapshot: index.snapshot };
      if (state.openTheme != null && !index.themes.some(theme => theme.id === state.openTheme
          && (state.view === 'candidates' ? candidateMatchesFilter(theme, state.candidateFilter)
            : theme.status === (state.themeFilter === 'archived' ? 'archived' : 'confirmed')
              && (state.themeFilter !== 'pinned' || theme.pinned)))) resetThemeList();
      render();
      if (state.openTheme != null) void fetchThemeDetail(state.openTheme, true);
      const panels = await api('/api/v1/dashboard?view=panels');
      if (!state.authenticated) return;
      Object.assign(state.data, panels);
      renderPanels();
      if (state.detail) renderActiveView(); // Update tracking buttons from the new test pool.

      if (manual) toast('数据已刷新');
    } catch (error) {
      if (state.authenticated) toast(error.message, true);
    } finally {
      refresh.classList.remove('loading');
    }
  })().finally(() => {
    dashboardLoadInFlight = null;
    if (state.authenticated && ['building', 'stale'].includes(state.data?.display_snapshot?.state)) {
      setTimeout(() => { if (state.authenticated) load(); }, 1500);
    }
  });
  return dashboardLoadInFlight;
}

function render() {
  if (!state.data) return;
  const { themes } = state.data;
  const pending = themes.filter(theme => candidateMatchesFilter(theme, 'reviewing'));
  const watching = themes.filter(theme => candidateMatchesFilter(theme, 'watching'));
  const confirmed = themes.filter(theme => theme.status === 'confirmed');
  $('#candidateMetric').textContent = watching.length.toLocaleString();
  $('#confirmedMetric').textContent = confirmed.length.toLocaleString();
  $('#candidateCount').textContent = pending.length + watching.length;
  $('#confirmedCount').textContent = confirmed.length;
  renderActiveView();
  updateSectionCount();
}

function renderPanels() {
  const { health, alerts, backtest } = state.data;
  const market = health.market;
  const coverageMissing = market.realtime_collection_enabled && (
    (health.daily_limit_readiness && !health.daily_limit_readiness.ready)
    || (health.market_signal_coverage && !health.market_signal_coverage.mainboard_available));
  const marketNode = $('#marketState');
  marketNode.classList.remove('loading', 'live', 'warning');
  marketNode.classList.add(market.realtime_collection_enabled && !coverageMissing ? 'live' : 'warning');
  marketNode.querySelector('strong').textContent = coverageMissing ? '主板发现数据待补' : market.realtime_collection_enabled
    ? '盘中采集中' : marketLabel(market.session);
  marketNode.querySelector('small').textContent = coverageMissing ? '主板行情或当日涨停价覆盖不足，正在重试'
    : market.realtime_collection_enabled
    ? '5分钟行情 · 本地强势股发现'
    : health.latest_quote_run
      ? `最近采集 ${formatDataTime(health.latest_quote_run.started_at)}`
      : marketReason(market.reason);
  const batch = market.board_pipeline;
  if (batch && market.realtime_collection_enabled && !coverageMissing) {
    const labels = {success:'盘中跟踪', processing:'更新中', paused:'已暂停', failed:'处理失败', degraded:'覆盖不足'};
    const why = {baseline:'等待相邻分钟', expired:'行情过期或跨分钟', limits:'限价覆盖不足',
      unchanged:'行情无变化', regressed:'成交额回退', frozen:'疑似冻结', waiting:'等待有效批次',
      quote_coverage:'有效价格不足', source_stale:'源时间过期', pipeline_error:'处理异常'};
    const route = batch.source === 'dcag_tcp' ? 'TCP · 源时间未核实' :
      batch.fallback_reason ? 'HTTPS 备援' : batch.source ? 'HTTPS' : '';
    const good = ['success', 'processing'].includes(batch.status);
    marketNode.classList.toggle('live', good);
    marketNode.classList.toggle('warning', !good);
    marketNode.querySelector('strong').textContent = labels[batch.status] || '等待主板行情';
    marketNode.querySelector('small').textContent = [batch.slot, route,
      why[batch.reason] || batch.reason || '每分钟更新'].filter(Boolean).join(' · ');
  }
  const closeOnly = market.reason === 'rt_k_disabled_by_configuration';
  if (closeOnly) {
    marketNode.querySelector('strong').textContent = '主板全量行情 · 盘后模式';
    marketNode.querySelector('small').textContent = 'rt_k 已关闭 · 涨停雷达独立更新';
  }
  $('#universeCount').textContent = health.universe_count?.toLocaleString() || '—';
  $('#lastRun').textContent = closeOnly ? '已关闭' : formatTime(health.latest_quote_run?.started_at);
  $('#lastRunDetail').textContent = closeOnly ? '盘中行情采集' : runStatus(health.latest_quote_run?.status);
  $('#backtestCount').textContent = backtest.entries.length;
  $('#alertCount').textContent = alerts.length;
  renderMarketCycles();
  if (state.view === 'backtest' || state.view === 'alerts') renderActiveView();
  updateSectionCount();
  scheduleFundFlowPoll(state.detail ? [state.detail] : [], backtest.entries || []);
}

function renderActiveView() {
  if (state.view === 'sentiment' || !state.data) return;
  if (state.view === 'candidates') renderCandidates();
  else if (state.view === 'confirmed') renderConfirmed();
  else if (!state.data.backtest) {
    $(state.view === 'alerts' ? '#alertList' : '#backtestList').textContent = '正在加载…';
  } else if (state.view === 'backtest') renderBacktest();
  else if (state.view === 'alerts') renderAlerts(state.data.alerts);
}

function isLocalObservation(theme) {
  return theme.status === 'pending' && theme.admission_status === 'early_observation';
}

function renderMarketCycles() {
  const cycles = state.data?.market_cycles || [];
  $('#marketCyclePanel').hidden = !cycles.length;
  const expand = $('#marketCycleExpand');
  expand.hidden = cycles.length <= 8;
  expand.setAttribute('aria-expanded', String(!!state.showAllMarketCycles));
  expand.textContent = state.showAllMarketCycles ? '收起方向' : `查看全部${cycles.length}个方向`;
  const visible = state.showAllMarketCycles ? cycles : cycles.slice(0, 8);
  $('#marketCycleList').innerHTML = visible.map(cycle => {
    const current = cycle.latest;
    const ladder = Object.entries(current.board_ladder || {}).sort((a, b) => Number(b[0]) - Number(a[0]))
      .map(([height, count]) => `${height}板 ${count}只`).join(' · ');
    const admission = cycle.event_admission === 'linked_active_event' ? '关联已准入方向'
      : cycle.event_admission === 'historical_event_only' ? '有关联历史题材，当前事件待验证'
      : '共同催化待验证';
    const comparison = current.comparison_trade_date && current.new_strong_count != null
      ? `较${current.comparison_trade_date}：新增强势${current.new_strong_count}只 · 延续强势${current.retained_strong_count}只 · 板位提高${current.promotion_count}只`
      : '连续性数据仍在积累';
    const names = current.members.slice(0, 6).map(member => escapeHtml(member.name || member.code)).join('、');
    const estimate = current.members.some(member => member.board_basis === 'local_price_streak_estimate');
    return `<article class="theme-card">
      <p class="section-kicker">${escapeHtml(cycle.family)} · ${escapeHtml(current.stage)}</p>
      <strong>${current.touch_count}只强势股 · ${escapeHtml(admission)}</strong>
      <p>${escapeHtml(ladder || '暂无已知涨停梯队')}${current.unknown_board_count ? ` · ${current.unknown_board_count}只涨停板数待补` : ''}${current.non_limit_strong_count ? ` · 非涨停强势${current.non_limit_strong_count}只` : ''}</p>
      <p>${escapeHtml(comparison)}</p><p>${names}</p>
      <small>交易日 ${escapeHtml(current.trade_date)} · 更新 ${escapeHtml(formatDataTime(current.available_at))}${current.historical_replay ? ' · 历史补录' : ''}${estimate ? ' · 板位含盘中价格估计，收盘后校验' : ''}</small>
    </article>`;
  }).join('');
}

function candidateMatchesFilter(theme, filter) {
  if (filter === 'watching') return theme.status === 'watching' || isLocalObservation(theme);
  if (filter === 'reviewing') return theme.status === 'pending' && !isLocalObservation(theme);
  if (filter === 'rejected') return theme.status === 'rejected';
  return ['pending', 'watching', 'rejected'].includes(theme.status);
}

function renderCandidates() {
  if (!state.data) return;
  const items = state.data.themes.filter(theme =>
    candidateMatchesFilter(theme, state.candidateFilter));
  const priority = { watching: 0, pending: 1, rejected: 2 };
  items.sort((a, b) => (priority[a.status] ?? 9) - (priority[b.status] ?? 9));
  renderThemes('#candidateList', items, 'audit');
}

function compareThemeStrength(a, b) {
  const x = a.market_rank || {}, y = b.market_rank || {};
  return Number(y.limit_up_count || 0) - Number(x.limit_up_count || 0)
    || Number(y.max_board_height || 0) - Number(x.max_board_height || 0)
    || Number(a.id) - Number(b.id);
}

function renderConfirmed() {
  if (!state.data) return;
  const themes = state.data.themes;
  let items = themes.filter(theme => theme.status === 'confirmed');
  let mode = 'confirmed';
  if (state.themeFilter === 'pinned') items = items.filter(theme => theme.pinned);
  if (state.themeFilter === 'archived') {
    items = themes.filter(theme => theme.status === 'archived');
    mode = 'archived';
  }
  if (mode === 'confirmed') items.sort(compareThemeStrength);
  renderThemes('#confirmedList', items, mode);
}

async function reloadAfterMutation() {
  themeDetailCache.clear();
  activeDetailLoad?.controller.abort();
  if (dashboardLoadInFlight) await dashboardLoadInFlight;
  if (state.authenticated) await load();
}

function resetThemeList() {
  activeDetailLoad?.controller.abort();
  activeDetailLoad = null;
  state.detailRequest++;
  state.openTheme = null;
  state.detail = null;
  state.detailError = '';
  state.listLimit = 24;
}

async function displayApi(path, signal) {
  for (let attempt = 0; attempt < 30; attempt++) {
    const result = await api(path, { signal });
    if (result.snapshot?.state !== 'building') return result;
    await new Promise((resolve, reject) => {
      if (signal?.aborted) { reject(new DOMException('Aborted', 'AbortError')); return; }
      const abort = () => { clearTimeout(timer); reject(new DOMException('Aborted', 'AbortError')); };
      const timer = setTimeout(() => {
        signal?.removeEventListener('abort', abort);
        resolve();
      }, 1000);
      signal?.addEventListener('abort', abort, { once: true });
    });
  }
  throw new Error('后台正在准备展示快照，请稍后重试');
}

function fetchThemeDetail(id, force = false) {
  if (activeDetailLoad?.id === id && !activeDetailLoad.coreDone
      && !activeDetailLoad.controller.signal.aborted) {
    return activeDetailLoad.promise;
  }
  activeDetailLoad?.controller.abort();
  const seq = ++state.detailRequest;
  const controller = new AbortController();
  const cached = themeDetailCache.get(id);
  state.openTheme = id;
  state.detailError = '';
  if (cached) state.detail = cached.theme;
  if (!force && cached && Date.now() - cached.at < 30000) {
    renderActiveView();
    return Promise.resolve();
  }
  const current = () => seq === state.detailRequest && state.openTheme === id
    && state.authenticated && !controller.signal.aborted;
  const refresh = () => {
    if (current()) renderActiveView();
  };
  const promise = (async () => {
    try {
      const theme = await displayApi(`/api/v1/theme-display/${id}`, controller.signal);
      if (!current()) return;
      theme.detail_sections = { 'fund-flows': 'loading', research: 'loading' };
      theme.section_snapshots = {};
      if (activeDetailLoad?.controller === controller) activeDetailLoad.coreDone = true;
      state.detail = theme;
      refresh(); // First paint only waits for member quotes, not funds/research.
      await Promise.all(['fund-flows', 'research'].map(async section => {
        try {
          const data = await displayApi(
            `/api/v1/theme-display/${id}?section=${section === 'fund-flows' ? 'funds' : 'research'}`,
            controller.signal);
          if (!current()) return;
          if (section === 'research') {
            for (const key of ['latest_explanation', 'catalysts', 'admission_review']) {
              theme[key] = data[key];
            }
          } else {
            theme.fund_flow = data.fund_flow;
            const flows = new Map(data.members.map(m => [m.code, m.fund_flow]));
            theme.members.forEach(m => { m.fund_flow = flows.get(m.code); });
          }
          theme.section_snapshots[section] = data.snapshot;
          theme.detail_sections[section] = 'ready';
        } catch (error) {
          if (!current()) return;
          theme.detail_sections[section] = 'error';
        }
        refresh();
      }));
      if (!current()) return;
      if (theme.snapshot?.state !== 'stale'
          && Object.values(theme.section_snapshots).every(m => m?.state !== 'stale')
          && Object.values(theme.detail_sections).every(v => v === 'ready')) {
        themeDetailCache.set(id, { at: Date.now(), theme });
        if (themeDetailCache.size > 24) themeDetailCache.delete(themeDetailCache.keys().next().value);
      }
      window.dispatchEvent(new CustomEvent('stocktopic:dashboard', { detail: { themes: [theme] } }));
    } catch (error) {
      if (current()) state.detailError = error.message;
    } finally {
      if (activeDetailLoad?.controller === controller) activeDetailLoad = null;
      refresh();
    }
  })();
  activeDetailLoad = { id, controller, promise };
  return promise;
}

function sectionSnapshotNote(theme, section) {
  const meta = theme.section_snapshots?.[section];
  if (meta?.state === 'frozen') return `<p class="theme-footnote">已停止自动跟踪 · 历史快照截至 ${escapeHtml(formatDataTime(meta.built_at))}</p>`;
  if (!meta || (meta.state !== 'stale' && !meta.last_error)) return '';
  return `<p class="theme-footnote">数据截至 ${escapeHtml(formatDataTime(meta.built_at))}
    · 后台更新中，保留上一版有效结果</p>`;
}

function detailSectionState(theme, section) {
  const status = theme.detail_sections?.[section];
  const name = section === 'research' ? '催化与审查' : '资金';
  if (status === 'loading') return `<p role="status">${name}加载中…</p>`;
  if (status === 'error') return `<p role="alert">${name}加载失败，行情仍可查看。
    <button data-retry-section>重试</button></p>`;
  return '';
}

function themePreview(theme, mode) {
  const title = theme.final_name || theme.suggested_name || theme.provisional_name;
  const open = theme.id === state.openTheme;
  const content = open && state.detail ? themeCard(state.detail, mode) : '';
  const rank = theme.market_rank;
  const strength = rank ? (rank.data_available
    ? `${formatDate(rank.trade_date)} · 涨停 ${rank.limit_up_count} 只 · 最高 ${rank.max_board_height ? rank.max_board_height + ' 连板' : '连板待确认'}`
      + (rank.leaders.length ? ` · ${rank.leaders.map(m => m.name).join('、')}` : '')
      + (rank.unknown_height_count ? ' · 部分连板待确认' : '')
    : `${formatDate(rank.trade_date)} · 当日涨停数据待更新`) : '';
  return `<div class="theme-preview">
    <button type="button" class="theme-preview-button" data-open-theme="${theme.id}" aria-expanded="${open}">
      <strong>${theme.pinned ? '置顶 · ' : ''}${escapeHtml(title)}</strong>
      <span>${escapeHtml(themeStageLabel(theme))} · ${theme.member_count == null ? '成员待更新' : theme.member_count + '只'} · ${escapeHtml(theme.day1_date)}${theme.tracking_active === false ? ' · 已停止自动跟踪' : ''}</span>
      ${strength ? `<small>${escapeHtml(strength)}</small>` : ''}
      ${theme.reason_preview ? `<small>${escapeHtml(theme.reason_preview)}</small>` : ''}
      <span>${open ? '收起详情' : '查看行情、资金与催化'}</span>
    </button>
    ${open && state.detailError ? `<p role="alert">详情更新失败：${escapeHtml(state.detailError)} <button data-retry-theme="${theme.id}">重试</button></p>` : ''}
    ${content || (open && !state.detailError ? '<p role="status">正在加载题材详情…</p>' : '')}
  </div>`;
}

function renderThemes(selector, items, mode) {
  const root = $(selector);
  root.classList.remove('skeleton-list');
  const audit = mode === 'audit';
  root.innerHTML = items.length
    ? items.slice(0, state.listLimit).map(theme => themePreview(theme, mode)).join('')
      + (items.length > state.listLimit ? '<button class="filter-chip" data-more>显示更多题材</button>' : '')
    : emptyState(
      audit ? '当前筛选下没有记录' : mode === 'archived' ? '没有已归档题材' : '暂无重点题材',
      audit
        ? '所有达到4票共同事件门槛的候选都会保留审查状态和未入池原因。'
        : '通过新颖性、催化和持续性审查后才会自动入库。'
    );
  root.querySelector('[data-more]')?.addEventListener('click', () => {
    state.listLimit += 24;
    renderActiveView();
  });
  root.querySelector('[data-retry-theme]')?.addEventListener('click',
    () => fetchThemeDetail(state.openTheme, true));
  root.querySelectorAll('[data-retry-section]').forEach(button => button.addEventListener('click',
    () => fetchThemeDetail(state.openTheme, true)));
  root.querySelectorAll('[data-open-theme]').forEach(button => button.addEventListener('click', () => {
    const id = Number(button.dataset.openTheme);
    state.detail = null;
    state.detailError = '';
    if (id === state.openTheme) {
      state.detailRequest++;
      activeDetailLoad?.controller.abort();
      activeDetailLoad = null;
      state.openTheme = null;
    } else void fetchThemeDetail(id);
    renderActiveView();
    root.querySelector(`[data-open-theme="${id}"]`)?.focus({ preventScroll: true });
  }));
  root.querySelectorAll('[data-action]').forEach(button => {
    button.addEventListener('click', async event => {
      const theme = state.detail?.id === Number(button.dataset.id) ? state.detail : null;
      if (!theme) return;
      if (button.dataset.action === 'track-stock') {
        await trackStock(theme, button.dataset.code, button);

      } else if (button.dataset.action === 'toggle-pin' || button.dataset.action === 'restore') {
        await immediateThemeAction(button.dataset.action, theme, button);
      } else {
        openSheet(button.dataset.action, theme, event.currentTarget);
      }
    });
  });
  root.querySelectorAll('details[data-collapse-key]').forEach(details => {
    details.addEventListener('toggle', () => {
      state.expanded[details.dataset.collapseKey] = details.open;
      localStorage.setItem('stocktopicSections', JSON.stringify(state.expanded));
    });
  });
}

function themeCard(theme, mode) {
  const pending = theme.status === 'pending';
  const watching = theme.status === 'watching';
  const rejected = theme.status === 'rejected';
  const archived = mode === 'archived';
  const title = theme.final_name || theme.suggested_name || theme.provisional_name;
  const eventName = theme.direction_state?.latest_event_name || theme.direction_context?.event_name;
  const displayState = theme.snapshot;
  const displayNote = displayState ? `<p class="theme-footnote">展示更新
    ${escapeHtml(formatDataTime(displayState.built_at))}
    ${displayState.state === 'frozen' ? ' · 已停止自动跟踪，保留历史快照'
      : displayState.state === 'stale' ? ' · 后台更新中，当前为上一版有效结果' : ''}
    ${displayState.last_error ? ' · 部分数据更新失败，保留已有结果' : ''}</p>` : '';
  const activeMembers = theme.members.filter(member => member.active);
  const returnLabel = pending || watching || rejected ? '触发后' : '入库后';
  const backtest = state.data?.backtest || { entries: [] };
  const trackedCodes = new Set(backtest.entries
    .filter(item => item.signal_trade_date === backtest.current_signal_trade_date)
    .map(item => item.code));
  const members = activeMembers.map((member, index) => memberRow(
    member, index + 1, returnLabel, theme.id, trackedCodes.has(member.code)
  )).join('');
  const score = theme.score;
  const summary = theme.market_summary || {};
  const review = theme.admission_review;
  const statusHtml = `<div class="theme-stage ${escapeHtml(theme.theme_level || theme.status)}">
    <span>${escapeHtml(themeStageLabel(theme))}</span>
    <small>${escapeHtml(stageDetail(theme))}</small>
  </div>`;
  const scoreHtml = score ? `<div class="score-grid">
    ${scoreCell('热度', score.heat, 'heat')}
    ${scoreCell('持续性', score.persistence, 'persistence')}
    ${scoreCell('接盘风险', score.entry_risk, 'risk')}
  </div><div class="lifecycle-row">
    <span class="lifecycle-chip">${escapeHtml(score.lifecycle)} · Day ${escapeHtml(score.details.day_number)}</span>
    ${score.leader_theme_divergence ? '<span class="risk-note">龙头—板块背离</span>' : ''}
  </div>` : `<div class="locked-score"><span class="lock-icon">◇</span><span>${escapeHtml(admissionLabel(theme.admission_status))}</span></div>`;
  const reviewHtml = review ? `<div class="admission-strip">
    ${summaryMetric('新颖性', `${Number(review.novelty_confidence).toFixed(0)}`)}
    ${summaryMetric('催化可信度', `${Number(review.catalyst_confidence).toFixed(0)}`)}
    ${summaryMetric('预估持续', `${review.expected_duration_days}日`)}
    ${summaryMetric('龙头情景空间', formatPct(review.leader_upside_scenario_pct))}
  </div>` : '';
  const decisionHtml = theme.admission_reason ? `<div class="decision-note ${rejected ? 'rejected' : watching ? 'watching' : ''}">
    <strong>${rejected ? '未入池原因' : watching ? '当前证据状态' : '审查进度'}</strong>
    <p>${escapeHtml(theme.admission_reason)}</p>
  </div>` : '';
  const summaryHtml = `<div class="market-summary">
    ${summaryMetric('当前平均', formatPct(summary.current_average_pct))}
    ${summaryMetric(`${returnLabel}平均`, formatPct(summary.confirmed_average_return))}
    ${summaryMetric('上涨家数', `${summary.up_count ?? 0}/${summary.member_count ?? activeMembers.length}`)}
    ${summaryMetric('涨停 / 炸板', `${summary.limit_up_count ?? 0} / ${summary.failed_limit_count ?? 0}`)}
  </div>`;
  const fundFlowHtml = themeFundFlow(theme);
  const stockKey = `theme-${theme.id}-stocks`;
  const newsKey = `theme-${theme.id}-news`;
  const focusLabel = theme.focus_scope?.status === 'incomplete_coverage'
    ? '关注股 · 涨停数据待补全' : '强势关注股 · 近5个交易日涨停';
  const stockDetails = `<details class="fold-section" data-collapse-key="${stockKey}" ${state.expanded[stockKey] ? 'open' : ''}>
    <summary><span><strong>${theme.status === 'confirmed' || archived ? focusLabel : '题材触发股票'}</strong><small>按当前涨幅纵向排序 · ${activeMembers.length}只</small></span><i>⌄</i></summary>
    <div class="member-table" role="table" aria-label="${escapeHtml(title)}股票行情">
      <div class="member-table-head" role="row"><span>股票</span><span>当前</span><span>${returnLabel}</span><span>近期连板</span><span>流通市值</span><span>带动</span><span>资金 / 操作</span></div>
      <div class="member-table-body">${members}</div>
    </div>
  </details>`;
  const catalysts = theme.catalysts || [];
  const explanation = theme.latest_explanation;
  let newsDetails = (catalysts.length || explanation) ? `<details class="fold-section catalyst-fold" data-collapse-key="${newsKey}" ${state.expanded[newsKey] ? 'open' : ''}>
    <summary><span><strong>新闻催化</strong><small>定时更新 · ${catalysts.length}条</small></span><i>⌄</i></summary>
    ${catalystContent(catalysts, explanation)}
  </details>` : '';
  newsDetails = detailSectionState(theme, 'research')
    || (sectionSnapshotNote(theme, 'research') + newsDetails);
  let actions = '';
  if ((watching || theme.status === 'confirmed') && !archived) {
    actions = `<div class="card-actions">
      <button class="secondary-button pressable" data-action="toggle-pin" data-id="${theme.id}">${theme.pinned ? '取消置顶' : '置顶'}</button>
      <button class="secondary-button pressable" data-action="explain" data-id="${theme.id}">更新新闻催化</button>
      <button class="text-button danger pressable" data-action="archive" data-id="${theme.id}">归档题材</button>
    </div>`;
  } else if (archived) {
    actions = `<div class="card-actions"><button class="secondary-button pressable" data-action="restore" data-id="${theme.id}">恢复到题材库</button></div>`;
  }
  return `<article class="theme-card ${theme.pinned ? 'pinned-theme' : ''} stage-${escapeHtml(theme.theme_level || theme.status)}">
    <div class="theme-head"><div><div class="theme-title">${theme.pinned ? '<span class="pin-mark">置顶</span>' : ''}${escapeHtml(title)}</div><p>${escapeHtml(theme.discovery_reason)}</p></div><span class="theme-tag">${escapeHtml(theme.shared_tag)}</span></div>
    ${eventName ? `<p class="catalyst-summary">当前催化：${escapeHtml(eventName)}</p>` : ''}
    ${displayNote}${statusHtml}${scoreHtml}${reviewHtml}${decisionHtml}${summaryHtml}${fundFlowHtml}${stockDetails}
    <p class="theme-footnote">Day 1 ${escapeHtml(theme.day1_date)} · 行情 ${escapeHtml(formatDataTime(summary.market_data_at))} · 市值 ${escapeHtml(formatDate(summary.metric_trade_date))}</p>
    ${newsDetails}${actions}
  </article>`;
}

function memberRow(member, position, returnLabel, themeId, tracked) {
  const evidence = member.evidence || {};
  const reasons = evidence.aggregated_reason || evidence.limit_reason || evidence.ai_reason || evidence.shared_tag || '同题材确定性证据';
  const current = Number(member.current_pct);
  const cumulative = member.confirmed_return;
  const leader = Number(member.leader_rank) === 1;
  const boardHistory = (member.board_history || [])
    .map(item => `${formatDate(item.trade_date)} ${item.status || item.tag || '普通'}`).join(' · ');
  const board = member.board_status || (member.latest_board_tag ? `近期${member.latest_board_tag}` : '—');
  const sequence = member.limit_sequence ? `第${member.limit_sequence}封板` : '';
  const sampleTime = ['first_observed_1m', 'first_observed_5m', 'observed_interval_5m'].includes(member.limit_time_basis);
  const boardTime = member.limit_time_basis === 'daily_high_time_unknown' ? ''
    : `${sampleTime ? '采样观察 ' : ''}${timeLabel(member.first_limit_time)}`;
  const follow = Number(member.follow_count_30m || 0);
  const flowTrigger = memberFundFlowTrigger(member, themeId);
  return `<div class="member-row ${leader ? 'leader-row' : ''}" role="row" title="${escapeHtml(reasons)}">
    <div class="member-name" role="cell"><span class="member-rank">${position}</span><span><strong>${escapeHtml(member.name)}</strong><small>${escapeHtml(member.code)}</small></span>${leader ? '<b class="leader-badge">龙头候选</b>' : ''}</div>
    <div class="member-number ${valueClass(current)}" role="cell"><strong>${formatPct(current)}</strong><small>${escapeHtml(formatPrice(member.current_price))}</small></div>
    <div class="member-number ${valueClass(cumulative)}" role="cell"><strong>${formatPct(cumulative)}</strong><small>${escapeHtml(returnLabel)}累计</small></div>
    <div class="board-cell" role="cell" title="${escapeHtml(boardHistory)}"><strong>${escapeHtml(board)}</strong><small>${escapeHtml([sequence, boardTime].filter(Boolean).join(' · ') || '近5日记录')}</small></div>
    <div class="member-number neutral" role="cell"><strong>${formatMarketCap(member.circ_mv_billion)}</strong><small>${member.turnover_rate != null ? `换手 ${Number(member.turnover_rate).toFixed(1)}%` : '亿元'}</small></div>
    <div class="drive-cell" role="cell"><strong>${follow}</strong><small>30分钟跟随</small></div>
    <div class="track-cell" role="cell">${flowTrigger}<button class="track-button pressable" data-action="track-stock" data-id="${themeId}" data-code="${escapeHtml(member.code)}" ${tracked ? 'disabled' : ''}>${tracked ? '已跟踪' : '跟踪'}</button></div>
  </div>`;
}

function flowSources(daily) {
  if (!daily) return '<p>等待盘后数据</p>';
  return `<div class="flow-source-grid">${['tushare', 'eastmoney', 'ths'].map(source => {
    const row = daily.sources?.[source] || {};
    const name = ({tushare: 'Tushare', eastmoney: '东方财富', ths: '同花顺'})[source];
    return `<div><strong>${name}</strong><span>${formatFlowMoney(row.main_net, true)}</span>
      <small>${escapeHtml(row.error || row.basis || (row.status === 'incomplete' ? `覆盖 ${row.coverage}/${row.target_count}` : ''))}</small></div>`;
  }).join('')}</div>`;
}

function flowConfirmation(daily) {
  const c = daily?.consensus;
  if (!c) return '待确认';
  const label = ({confirmed: '方向确认', disputed: '三源分歧', insufficient: '缺源·待确认', neutral: '三源中性'})[c.status];
  const dir = ({inflow: '净流入', outflow: '净流出', mixed: '方向分歧', flat: '持平', unknown: '未知'})[c.direction];
  return `${label} · ${dir}${c.disagreement ? ' · 存在分歧' : ''}`;
}

function memberFundFlowTrigger(member, themeId) {
  const flow = member.fund_flow || {};
  return `<details class="member-flow-details"><summary>主力 ${formatFlowMoney(flow.daily?.main_net, true)} · ${escapeHtml(flowConfirmation(flow.daily))}</summary>
    <p>盘中 ${formatFlowMoney(flow.intraday?.main_net, true)} · 大单 ${formatFlowMoney(flow.daily?.large_net, true)} · 超大单 ${formatFlowMoney(flow.daily?.extra_large_net, true)}</p>
    <p>资金共识度 ${flow.daily?.consensus?.score ?? '—'}% · ${escapeHtml(flow.daily?.trade_date || '')}</p>
    ${flowSources(flow.daily)}</details>`;
}

function themeFundFlow(theme) {
  const sectionState = detailSectionState(theme, 'fund-flows');
  if (sectionState) return sectionState;
  if (theme.status !== 'confirmed' && theme.status !== 'archived') return '';
  const flow = theme.fund_flow || {}, daily = flow.daily, intraday = flow.intraday;
  const c = daily?.consensus;
  return sectionSnapshotNote(theme, 'fund-flows') + `<section class="theme-fund-flow"><div class="fund-flow-head"><strong>正式题材资金流</strong>
    <small>${escapeHtml(flow.trade_date || '')} · ${daily?.covered_count ?? 0}/${daily?.target_count ?? (theme.members || []).filter(m => m.active !== 0).length}只</small></div>
    <div class="fund-flow-metrics">
      ${fundFlowMetric('盘中主力资金', formatFlowMoney(intraday?.main_net, true))}
      ${fundFlowMetric('盘后主力净流入', formatFlowMoney(daily?.main_net, true))}
      ${fundFlowMetric('大单 · 20–100万', formatFlowMoney(daily?.large_net, true))}
      ${fundFlowMetric('超大单 · ≥100万', formatFlowMoney(daily?.extra_large_net, true))}
      ${fundFlowMetric('资金共识度', c ? `${c.score}% · ${c.available_sources}/3源` : '—')}
      ${fundFlowMetric('真实性状态', flowConfirmation(daily))}
      ${fundFlowMetric('资金广度', daily?.breadth == null ? '—' : `${daily.breadth}%${daily.breadth_complete ? '' : ' · 数据不全'}`)}
      ${fundFlowMetric('核心股一致性', daily?.core_consistency == null ? '—' : `${daily.core_consistency}%`)}
    </div>
    <small>盘中快照 ${escapeHtml(intraday?.captured_at ? formatTime(intraday.captured_at) : '暂不可用')} · 盘后 ${escapeHtml(daily?.captured_at ? formatTime(daily.captured_at) : '待更新')}</small>
    <details><summary>展开三源明细</summary>${flowSources(daily)}
      <p>一致性验证资金方向，不证明主力身份；同花顺使用今日大单净额作为方向代理。金额单位统一为元。</p></details>
  </section>`;
}

function fundFlowMetric(label, value, className = '') {
  return `<div class="${escapeHtml(className)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`;
}

function fundFlowStatusLabel(status, short = false) {
  if (status === 'running') return short ? '资金更新中' : '资金流向更新中';
  if (status === 'completed') return short ? '资金已更新' : '资金流向已更新';
  if (status === 'stopped') return short ? '资金已停止' : '资金流向已停止';
  return short ? '资金未更新' : '资金流向未更新';
}

function formatFlowMoney(value, signed = false) {
  if (value == null) return '—';
  const number = Number(value || 0);
  const sign = signed && number > 0 ? '+' : '';
  const absolute = Math.abs(number);
  const prefix = number < 0 ? '-' : sign;
  if (absolute >= 1e8) return `${prefix}${(absolute / 1e8).toFixed(2)}亿`;
  if (absolute >= 1e4) return `${prefix}${(absolute / 1e4).toLocaleString('zh-CN', { maximumFractionDigits: 0 })}万`;
  return `${prefix}${absolute.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}元`;
}

async function trackStock(theme, code, button) {
  button.disabled = true;
  const original = button.textContent;
  button.textContent = '记录中…';
  try {
    const result = await api('/api/v1/test-pool', {
      method: 'POST', body: JSON.stringify({ theme_id: Number(theme.id), code })
    });
    toast(result.created ? '已加入测试票池' : '本交易日已跟踪，题材来源已合并');
    await reloadAfterMutation();
  } catch (error) {
    button.disabled = false;
    button.textContent = original;
    toast(error.message, true);
  }
}

function renderBacktest() {
  if (!state.data) return;
  const backtest = state.data.backtest || { entries: [], summary: {} };
  const summary = backtest.summary || {};
  $('#backtestSummary').innerHTML = [
    backtestMetric('有效样本', summary.completed_count ?? 0, `${summary.success_count ?? 0}成功 · ${summary.failure_count ?? 0}失败`),
    backtestMetric('成功率', formatPct(summary.success_rate), `持平 ${summary.flat_count ?? 0} 笔不计成败`),
    backtestMetric('等权标准收益', formatPct(summary.average_standard_return_pct), 'T+1开盘买 · T+2开盘卖'),
    backtestMetric('最高可能收益', formatPct(summary.average_maximum_return_pct), 'T+2最高价理论上限'),
    backtestMetric('待结算 / 未成交', `${summary.pending_count ?? 0} / ${summary.unfilled_count ?? 0}`, '未成交不进入收益统计')
  ].join('');
  let entries = [...(backtest.entries || [])];
  if (state.backtestFilter === 'pending') {
    entries = entries.filter(item => ['awaiting_buy', 'awaiting_exit', 'awaiting_settlement'].includes(item.status));
  } else if (state.backtestFilter === 'completed') {
    entries = entries.filter(item => ['success', 'failure', 'flat'].includes(item.status));
  } else if (state.backtestFilter === 'unfilled') {
    entries = entries.filter(item => ['unfilled', 'invalid'].includes(item.status));
  }
  $('#backtestList').innerHTML = entries.length
    ? entries.map(backtestRow).join('')
    : emptyState('当前筛选下没有测试记录', '在题材股票行情榜点击“跟踪”即可建立一笔独立样本。');
}

function backtestMetric(label, value, detail) {
  return `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(detail)}</small></article>`;
}

function backtestRow(item) {
  const sources = (item.source_themes || []).map(source =>
    `<span>${escapeHtml(source.name)}</span>`).join('');
  const status = backtestStatus(item.status);
  const exitDate = item.actual_exit_date || item.exit_attempt_date || item.planned_exit_date;
  const delay = Number(item.exit_delay_trade_days || 0);
  const holding = item.status === 'awaiting_exit';
  const soldPending = item.status === 'awaiting_settlement';
  const liveTime = item.live_updated_at ? `更新 ${formatTime(item.live_updated_at)}` : '等待实时行情';
  const standardValue = holding ? item.current_return_pct : item.standard_return_pct;
  const maximumValue = holding ? item.current_high_return_pct : item.maximum_return_pct;
  const source = item.buy_confirmation_source === 'realtime_rt_k'
    ? '盘中确认 · 待日线校准'
    : item.buy_confirmation_source === 'official_daily' ? '正式日线已确认' : formatDate(item.planned_buy_date);
  return `<article class="backtest-row status-${escapeHtml(item.status)}">
    <div class="backtest-stock"><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.code)} · 信号 ${escapeHtml(formatDate(item.signal_trade_date))}</small><div>${sources}</div></div>
    <div class="backtest-step"><span>T+1 买入</span><strong>${escapeHtml(formatPrice(item.buy_open))}</strong><small>${escapeHtml(source)}</small></div>
    <div class="backtest-step"><span>${delay ? '顺延退出' : 'T+2 开盘'}</span><strong>${escapeHtml(formatPrice(item.exit_open))}</strong><small>${escapeHtml(formatDate(exitDate))}${delay ? ` · 延迟${delay}日` : ''}</small></div>
    <div class="backtest-return ${valueClass(standardValue)}"><span>${holding ? '持仓涨跌' : '标准收益'}</span><strong>${escapeHtml(formatPct(standardValue))}</strong><small>${holding ? `${formatPrice(item.current_price)} · ${liveTime}` : soldPending ? `盘中确认 · ${liveTime}` : '开盘卖出'}</small></div>
    <div class="backtest-return ${valueClass(maximumValue)}"><span>${holding ? '持仓最高' : soldPending ? '当日最高' : '最高可能'}</span><strong>${escapeHtml(formatPct(maximumValue))}</strong><small>${holding && item.current_high ? `最高 ¥${Number(item.current_high).toFixed(2)}` : item.exit_high ? `最高 ¥${Number(item.exit_high).toFixed(2)}` : '等待最高价'}</small></div>
    <div class="backtest-outcome"><span class="outcome-badge ${escapeHtml(item.status)}">${escapeHtml(status)}</span><small>${escapeHtml(item.status_reason || backtestStatusDetail(item.status))}</small></div>
  </article>`;
}

function backtestStatus(status) {
  return ({ awaiting_buy: '待买入', awaiting_exit: '持有中', awaiting_settlement: '已卖出·待校准', success: '成功', failure: '失败',
    flat: '持平', unfilled: '未成交', invalid: '数据无效' })[status] || '待处理';
}

function backtestStatusDetail(status) {
  return ({ awaiting_buy: '等待T+1开盘行情', awaiting_exit: '盘中跟踪，等待退出日结算', awaiting_settlement: 'T+2开盘已卖出，等待正式日线', success: '开盘卖出高于买入价',
    failure: '开盘卖出低于买入价', flat: '开盘卖出等于买入价', unfilled: '不计入统计' })[status] || '';
}

function scheduleFundFlowPoll(themes, entries) {
  if (fundFlowPollTimer) clearTimeout(fundFlowPollTimer);
  const updating = themes.some(theme => theme.fund_flow?.status === 'running')
    || entries.some(item => item.fund_flow?.status === 'running');
  if (updating) fundFlowPollTimer = setTimeout(() => load(), 15000);
}

function catalystContent(items, explanation) {
  const rows = items.map(item => {
    const url = safeUrl(item.source_url);
    const title = url
      ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.title)}</a>`
      : `<strong>${escapeHtml(item.title)}</strong>`;
    return `<li><div><span class="catalyst-type">${escapeHtml(item.catalyst_type || '更新')}</span><span class="evidence-level">${escapeHtml(item.evidence_level || '合理推断')}</span><time>${escapeHtml(formatCatalystTime(item.published_at || item.captured_at))}</time></div>${title}<p>${escapeHtml(item.summary)}</p></li>`;
  }).join('');
  const summary = explanation?.catalyst_summary
    ? `<p class="catalyst-summary">${escapeHtml(explanation.catalyst_summary)}</p>` : '';
  return `<div class="catalyst-panel">${summary}<ol>${rows}</ol></div>`;
}

async function immediateThemeAction(action, theme, button) {
  button.disabled = true;
  try {
    if (action === 'toggle-pin') {
      await api(`/api/v1/themes/${theme.id}/pin`, {
        method: 'POST', body: JSON.stringify({ pinned: !Boolean(theme.pinned) })
      });
      toast(theme.pinned ? '已取消置顶' : '已置顶');
    } else if (action === 'restore') {
      await api(`/api/v1/themes/${theme.id}/restore`, { method: 'POST' });
      toast('题材已恢复');
    }
    await reloadAfterMutation();
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function openSheet(action, theme, trigger) {
  const title = theme.final_name || theme.suggested_name || theme.provisional_name || '';
  const content = sheetContent(action, title);
  if (!content) return;
  state.sheet = { action, theme };
  state.lastFocus = trigger;
  $('#sheetKicker').textContent = content.kicker;
  $('#sheetTitle').textContent = content.title;
  $('#sheetFields').innerHTML = content.fields || '';
  $('#sheetHint').textContent = content.hint || '';
  $('#sheetSubmit').textContent = content.submit;
  $('#sheetSubmit').classList.toggle('danger', action === 'archive');
  $('#sheetBackdrop').hidden = false;
  $('#actionSheet').hidden = false;
  document.body.style.overflow = 'hidden';
  requestAnimationFrame(() => $('#sheetSubmit').focus());
}

function sheetContent(action, title) {
  return {
    explain: {
      kicker: '新闻催化', title: `更新“${title}”`, submit: '搜索并更新',
      hint: '将搜索近期及海外隔夜催化，保存来源、时间和证据等级。'
    },
    archive: {
      kicker: '归档题材', title: `归档“${title}”`, submit: '归档题材',
      hint: '保留历史；仅在首次创建后的14个自然日内继续跟踪。期间当日至少4只实际涨停并通过准入，才自动重新入池；超过14天停止自动跟踪，也可手动恢复。'
    },
    feishu: {
      kicker: '通知通道', title: '测试飞书机器人', submit: '发送测试消息',
      hint: '发送一条连接测试消息；失败时显示飞书错误码和处理建议。'
    },
    logout: {
      kicker: '当前账户', title: '退出 StockTopic', submit: '退出登录',
      hint: '将清除本浏览器的安全登录会话，不影响后台采集。'
    }
  }[action];
}

function closeSheet() {
  $('#sheetBackdrop').hidden = true;
  $('#actionSheet').hidden = true;
  document.body.style.overflow = '';
  state.lastFocus?.focus();
  state.sheet = null;
}

$('#sheetForm').addEventListener('submit', async event => {
  event.preventDefault();
  if (!state.sheet) return;
  const { action, theme } = state.sheet;
  const submit = $('#sheetSubmit');
  const originalText = submit.textContent;
  submit.disabled = true;
  submit.textContent = '正在处理…';
  try {
    if (action === 'explain') {
      await api(`/api/v1/themes/${theme.id}/explain`, { method: 'POST' });
    } else if (action === 'archive') {
      await api(`/api/v1/themes/${theme.id}/archive`, { method: 'POST' });
    } else if (action === 'feishu') {
      await api('/api/v1/admin/feishu-test', { method: 'POST' });
    } else if (action === 'logout') {
      await api('/api/v1/auth/logout', { method: 'POST' });
      closeSheet(); showLogin(); toast('已退出当前账户'); return;
    }
    closeSheet();
    await reloadAfterMutation();
    toast(action === 'feishu' ? '飞书机器人测试消息已送达' : '操作已完成');
  } catch (error) {
    $('#sheetHint').textContent = error.message;
    toast(error.message, true);
  } finally {
    submit.disabled = false;
    submit.textContent = originalText;
  }
});

function renderAlerts(items) {
  $('#alertList').innerHTML = items.length ? items.map(item => {
    const channel = item.push_channel === 'feishu' ? '飞书' : '企业微信';
    const delivery = (item.pushed ?? item.pushed_wecom)
      ? `<span class="delivery-ok">${channel}已送达</span>`
      : item.push_error
        ? `<span class="delivery-failed" title="${escapeHtml(item.push_error)}">${channel}失败</span>`
        : item.push_policy
          ? '<span class="delivery-pending">仅系统内提示</span>'
          : '<span class="delivery-pending">未推送</span>';
    return `<article class="event-card">
      <time class="event-time">${escapeHtml(formatDataTime(item.created_at))}</time>
      <div class="event-main"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.body)}</small>${item.push_error ? `<p class="push-error">${escapeHtml(item.push_error)}</p>` : ''}</div>
      <div class="alert-status"><span class="event-badge ${item.severity === 'critical' ? 'critical' : 'high'}">${escapeHtml(item.severity)}</span>${delivery}</div>
    </article>`;
  }).join('') : emptyState('暂无预警', '没有新重点题材、风险事件或数据故障。');
}

function updateSectionCount() {
  if (!state.data) return;
  const { themes, alerts = [], backtest = { entries: [] } } = state.data;
  let count = 0;
  if (state.view === 'candidates') {
    count = themes.filter(theme => candidateMatchesFilter(theme, state.candidateFilter)).length;
  }
  if (state.view === 'confirmed') {
    count = state.themeFilter === 'archived'
      ? themes.filter(theme => theme.status === 'archived').length
      : themes.filter(theme => theme.status === 'confirmed' && (state.themeFilter !== 'pinned' || theme.pinned)).length;
  }
  if (state.view === 'alerts') count = alerts.length;
  if (state.view === 'backtest') {
    const entries = backtest.entries || [];
    if (state.backtestFilter === 'pending') count = entries.filter(item => ['awaiting_buy', 'awaiting_exit', 'awaiting_settlement'].includes(item.status)).length;
    else if (state.backtestFilter === 'completed') count = entries.filter(item => ['success', 'failure', 'flat'].includes(item.status)).length;
    else if (state.backtestFilter === 'unfilled') count = entries.filter(item => ['unfilled', 'invalid'].includes(item.status)).length;
    else count = entries.length;
  }
  $('#sectionCount').textContent = count;
}

function admissionLabel(status) {
  return ({
    awaiting_ai: '等待AI准入审查', analyzing: '正在分析新颖性、催化与持续性',
    analysis_failed: 'AI分析失败，已保留记录并等待重试',
    early_watch: '早期观察 · 证据待确认',
    early_observation: '本地早期观察 · 催化待验证',
    admitted: '正式题材 · 已通过证据验证',
    not_admitted: '未达到题材准入条件'
  })[status] || '等待准入证据';
}

function themeStageLabel(theme) {
  if (isLocalObservation(theme)) return '本地早期观察';
  return ({
    early_watch: '早期观察', formal: '正式题材', rejected: '未入池',
    candidate: 'AI审查中'
  })[theme.theme_level] || admissionLabel(theme.admission_status);
}

function stageDetail(theme) {
  if (isLocalObservation(theme)) return '2–3只强势股共振 · 共同催化待验证';
  if (theme.theme_level === 'early_watch') return '市场共识成立 · 官方或多源证据待确认';
  if (theme.theme_level === 'formal') return '持续性通过 · 证据已交叉验证';
  if (theme.theme_level === 'rejected') return '达到4票门槛，但未通过后续审查';
  if (theme.cluster_method === 'semantic_event') return '共同事件语义归并 · 正在分析';
  return '共同标签回退归并 · 正在分析';
}

function marketLabel(session) {
  return ({ opening_auction: '集合竞价', morning: '上午交易', afternoon: '下午交易',
    lunch_break: '午间休市', auction_gap: '竞价间隙', pre_market: '盘前待机', closed: '已收市'
  })[session] || '系统待机';
}

function marketReason(reason) {
  return ({ exchange_closed: '交易所休市 · 不采集', calendar_unknown_fail_closed: '日历未知 · 已停止采集',
    lunch_break: '午休期间不采集', auction_gap: '09:25–09:30不采集',
    pre_market: '等待交易窗口', closed: '等待下个交易窗口'
  })[reason] || '实时采集已停止';
}

function runStatus(status) {
  return ({ success: '采集正常', failed: '采集失败', degraded: '降级运行' })[status] || '等待行情';
}

function scoreCell(label, value, className) {
  const score = Math.max(0, Math.min(100, Number(value) || 0));
  return `<div class="score-cell ${className}"><span>${label}</span><strong>${escapeHtml(value)}</strong><div class="score-track"><i style="width:${score}%"></i></div></div>`;
}

function summaryMetric(label, value) {
  return `<div><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`;
}

function formatPct(value) {
  if (value === null || value === undefined || value === '' || Number.isNaN(Number(value))) return '—';
  const number = Number(value);
  return `${number > 0 ? '+' : ''}${number.toFixed(2)}%`;
}

function valueClass(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number === 0) return 'neutral';
  return number > 0 ? 'rise' : 'fall';
}

function formatPrice(value) {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? `¥${number.toFixed(2)}` : '价格待采集';
}

function formatMarketCap(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return '—';
  return number >= 1000 ? `${(number / 1000).toFixed(2)}千亿` : `${number.toFixed(number >= 100 ? 0 : 1)}亿`;
}

function timeLabel(value) {
  const digits = String(value || '').replace(/\D/g, '').padStart(6, '0');
  return digits && digits !== '000000' ? `${digits.slice(0, 2)}:${digits.slice(2, 4)}` : '';
}

function formatTime(value) {
  if (!value) return '—';
  const match = String(value).match(/T?(\d{2}):(\d{2})/);
  return match ? `${match[1]}:${match[2]}` : '—';
}

function formatDate(value) {
  const match = String(value || '').match(/(\d{4})-?(\d{2})-?(\d{2})/);
  return match ? `${match[2]}-${match[3]}` : '—';
}

function formatDataTime(value) {
  if (!value) return '待采集';
  return `${formatDate(value)} ${formatTime(value)}`;
}

function formatCatalystTime(value) {
  return value ? formatDataTime(value) : '时间待确认';
}

function safeUrl(value) {
  try {
    const url = new URL(String(value || ''));
    return ['http:', 'https:'].includes(url.protocol) ? url.href : '';
  } catch (_) { return ''; }
}

function emptyState(title, detail) {
  return `<div class="empty-state"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(detail)}</span></div>`;
}

let toastTimer;
function toast(message, isError = false) {
  const node = $('#toast');
  $('#toastText').textContent = message;
  $('#toastIcon').textContent = isError ? '!' : '✓';
  node.classList.toggle('error', isError);
  node.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove('show'), 3200);
}

async function restoreSession() {
  try {
    await api('/api/v1/auth/session');
    hideLogin();
    await load();
  } catch (_) {}
}

if (location.pathname === '/sentiment') setView('sentiment');
restoreSession();
// Refresh near the end of the minute, after the independent page scans normally finish.
function refreshOnMinute() {
  const now = Date.now();
  const delay = (50000 - now % 60000 + 60000) % 60000 || 60000;
  setTimeout(() => {
    if (state.authenticated && document.visibilityState === 'visible') load();
    refreshOnMinute();
  }, delay);
}
refreshOnMinute();
document.addEventListener('visibilitychange', () => {
  if (state.authenticated && document.visibilityState === 'visible') load();
});
