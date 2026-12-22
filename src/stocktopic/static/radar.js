(() => {
  const root = $('#marketRadar');
  const esc = escapeHtml;
  const states = {disabled:'已关闭', waiting:'等待数据', close:'收盘复盘', live:'盘中涨停池',
    unverified:'源时间待核实', stale:'历史快照 · 已停止更新'};
  const names = {clszt:'财联社涨停', ths_hot:'同花顺热榜', limit_list_d:'Tushare 涨停',
    sentiment_inputs:'本地收盘', filter:'主板校验'};
  const errors = {unavailable:'暂不可用', unverified:'未通过', daily_budget:'配额暂停',
    wrong_date:'日期不符', time_unverified:'时间待核实', stale:'过期', adapter_required:'需源站适配',
    http_401:'鉴权失败', http_403:'权限不足', http_429:'限流', empty_unverified:'返回空表'};
  let pending = false, generation = 0, previous = '';
  function member(m, i) {
    const facts = [m.height ? (m.height === 1 ? '首板' : m.height + ' 连板') : '身位待核实',
      m.height && (m.verified ? '逐日核验' : '来源标注'), m.conflict && '高度有分歧',
      m.time && m.time + ' 涨停', m.opens != null && ('开板 ' + m.opens + ' 次'),
      m.rank && ('热榜 #' + m.rank), m.evidence, m.sources.map(k => names[k] || k).join(' / ')];
    return '<li><b>' + (i+1) + '　' + esc(m.name) + '</b> <small>' + esc(m.code) +
      '</small><span>' + esc(facts.filter(Boolean).join(' · ')) + '</span></li>';
  }
  function theme(t, i) {
    const lead = t.members[0];
    return '<details data-theme="' + esc(t.name) + '"><summary><b>' + (i+1) + '　' +
      esc(t.name) + '</b><span>' + esc(t.count) + ' 涨停 · ' + esc(t.phase) +
      '</span><strong>' + esc(lead.name) + ' ' + esc(lead.height ? lead.height+'板'+(lead.verified ? '' : '待核') : '待核') +
      '</strong></summary><p>当日涨停原因匹配 ' + esc(t.direct) + ' 只，其他为关联推断。按身位、核验情况、开板次数、涨停时间及热榜排名排序。</p><ol>' +
      t.members.map(member).join('') + '</ol></details>';
  }
  function heatPanel(h) {
    if (!h?.day) return '';
    if (h.unavailable) return '<p>今日热榜暂不可用，等待下一批数据。</p>';
    const rows = h.groups.map(g => '<li><b>' + esc(g.name) + '</b>　' + esc(g.count) +
      ' 只上榜<span>' + g.stocks.map(m => '#' + esc(m.rank) + ' ' + esc(m.name)).join('　') +
      '</span></li>').join('');
    return '<details class="radar-heat" data-theme="__heat"><summary><b>热榜观察</b><span>' +
      esc(h.day) + ' · ' + esc(h.time) + (h.delayed ? ' · 更新延迟' : '') + '</span><strong>' + esc(h.groups[0]?.name || '暂无共振') +
      '</strong></summary><p>同花顺分批更新，按同一榜单中共享概念的主板股数量排序。上榜不代表涨停。</p>' +
      (rows ? '<ol>' + rows + '</ol>' : '') + '</details>';
  }
  function render(r) {
    const s = r.snapshot;
    root.hidden = !states[r.state] || r.state === 'disabled';
    if (root.hidden) return;
    const open = new Set([...root.querySelectorAll('details[open]')].map(d => d.dataset.theme));
    const health = r.job.ok === false ? r.job.sources : s?.sources;
    const sources = Object.entries(health || {}).map(([key,v]) =>
      (names[key] || key) + ' ' + (v === 'ok' ? '正常' : errors[v] || v)).join(' · ');
    const timing = s ? [s.day, s.slot === 'close' ? '收盘' : s.slot, s.pool_size+' 只主板涨停',
      s.matched > 0 && s.matched+' 只多表匹配',
      s.timestamp && '源时间 '+s.timestamp, s.hot_time && '热榜 '+s.hot_time].filter(Boolean).join(' · ') : '';
    const warning = r.job.ok === false ? '<p class="radar-warn">最近采集失败，保留上次有效数据。</p>' : '';
    const list = s?.themes?.length ? s.themes.slice(0,5).map(theme).join('') +
      (s.themes.length > 5 ? '<details data-theme="__more"><summary>其他 ' +
        (s.themes.length-5) + ' 个方向</summary>' +
        s.themes.slice(5).map((t,i)=>theme(t,i+5)).join('') + '</details>' : '') :
      '<p>' + (s ? '当前快照中没有至少两只涨停股的共同方向。' : '尚无可核验的涨停池。') + '</p>';
    root.innerHTML = '<header><h3>热门题材 · 板块龙头候选</h3><b>' + esc(states[r.state]) +
      '</b></header><p>' + esc(timing) + '</p>' + warning + list + heatPanel(r.heat) + '<footer>' +
      esc(sources) + '<p>' + (r.ccw_active ? 'CCW 盘中已启用' : 'CCW 盘中未启用') +
      (r.backup ? ' · 日线备源已启用' : '') + ' · 今日请求 ' + esc(r.calls) + '/' + esc(r.budget) +
      (r.blocked ? ' · 今日已暂停' : '') + ' · 仅观察，未自动入池或下单</p></footer>';
    root.querySelectorAll('details').forEach(d => { d.open = open.has(d.dataset.theme); });
  }
  window.clearRadar = () => {
    generation++; previous = ''; root.hidden = true; root.replaceChildren();
  };
  window.refreshRadar = async () => {
    if (!state.authenticated || pending || state.view !== 'candidates') return;
    const token = generation;
    pending = true;
    try {
      const r = await api('/api/v1/radar');
      const signature = JSON.stringify(r);
      if (token === generation && state.authenticated && signature !== previous) {
        render(r); previous = signature;
      }
    } catch (_) {
      if (token === generation && state.authenticated) {
        previous = ''; root.hidden = false;
        root.textContent = '题材雷达读取失败，等待重试。';
      }
    } finally { pending = false; }
  };
  window.refreshRadar();
})();
