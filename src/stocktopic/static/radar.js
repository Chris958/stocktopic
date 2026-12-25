(() => {
  const root = $('#marketRadar');
  const esc = escapeHtml;
  const states = {disabled:'已关闭', waiting:'等待数据', close:'收盘复盘', live:'盘中涨停池',
    unverified:'源时间待核实', stale:'历史快照 · 已停止更新'};
  const names = {thszt:'同花顺涨停', kplzt:'开盘啦', kplzt_xgb:'选股宝解析（开盘啦补充）',
    fplztyy:'复盘啦原因', board:'主板行情与当日限价', ths_hot:'同花顺热榜', limit_list_d:'Tushare 涨停',
    sentiment_inputs:'本地收盘', filter:'主板校验'};
  const errors = {http_404:'尚未发布', https_required:'传输协议未获允许',
    tls_error:'TLS 连接失败', invalid_certificate:'证书校验失败', timeout:'超时',
    connection_failed:'连接失败', provider_error:'上游返回异常', not_json:'响应格式异常',
    no_current_themes:'无当日数据', redirect_blocked:'已阻止重定向', unavailable:'暂不可用', unverified:'未通过', rate_store_unavailable:'无法读写限流记录',
    wrong_date:'日期不符', time_unverified:'时间待核实', stale:'过期', adapter_required:'需源站适配',
    source_format:'源站格式异常', group_unavailable:'分组缺失', source_error:'源站异常',
    incomplete_page:'分页不完整', unsafe_source:'源地址未通过校验', source_http_429:'源站限流',
    http_401:'鉴权失败', http_403:'权限不足', http_429:'限流', empty_unverified:'返回空表'};
  let pending = false, generation = 0, previous = '';
  function member(m, i, core) {
    const facts = [m.height ? (m.height === 1 ? '首板' : m.height + ' 连板') : '身位待核实',
      m.height && (m.verified ? '逐日核验' : '来源标注'), m.conflict && '高度有分歧',
      m.time && m.time + ' 涨停', m.opens != null && ('开板 ' + m.opens + ' 次'),
      m.rank && ('热榜 #' + m.rank), m.evidence, m.sources.map(k => names[k] || k).join(' / ')];
    if (m.detail?.reason) facts.push((names[m.detail.reason_source] || '原因') + ' · ' + m.detail.reason);
    if (m.matched_tags?.length) facts.push('命中 ' + m.matched_tags.join(' / '));
    if (m.other_segments?.length) facts.push('同线关联 ' + m.other_segments.join('、'));
    if (m.related?.length) facts.push('其他方向 ' + m.related.join('、'));
    if (m.basis) facts.push(m.basis);
    if (m.peers && m.related?.length) facts.push('其他涨停股直接匹配数 ' +
      Object.entries(m.peers).map(([name,n]) => name + ' ' + n).join(' / '));
    const q = m.quote;
    if (q) {
      facts.push('最新 ' + q.price + ' 元', '涨跌 ' + q.change_percent + '%');
      if (q.turnover_percent != null) facts.push('换手 ' + q.turnover_percent + '%');
      if (q.amount != null) facts.push('成交 ' + (q.amount/1e8).toFixed(2) + ' 亿');
      if (q.speed_percent != null) facts.push('涨速 ' + q.speed_percent + '%');
    }
    const label = m.direction ? [m.direction, m.segment].join(' / ') : m.basis ? '待归因' : '';
    return '<li data-segment="' + esc(m.segment) + '"><b>' + (i+1) + '　' + esc(m.name) +
      '</b> ' + (core && core === m.code ? '<em>核心候选</em> ' : '') +
      (label ? '<em>' + esc(label) + '</em> ' : '') + '<small>' + esc(m.code) +
      '</small><span>' + esc(facts.filter(Boolean).join(' · ')) + '</span></li>';
  }
  const selections = new Map();
  let snapshotDay;
  function branchControls(t) {
    if (!t.segments?.length) return '';
    const codes = new Map(t.members.map(m => [m.code, m.name]));
    const parts = [{name:'全部',count:t.count}, ...t.segments];
    return '<div class="radar-branches" role="group" aria-label="按细分题材筛选">' +
      parts.map((g,i) => {
        const top = codes.get(g.core);
        return '<button type="button" data-branch="' + esc(i ? g.name : '') +
          '" aria-pressed="' + (i === 0) + '">' + esc(g.name) + ' <b>' + esc(g.count) +
          '</b>' + (top ? ' · ' + esc(top) : '') + '</button>';
      }).join('') + '</div>';
  }
  function selectBranch(panel, value) {
    const buttons = [...panel.querySelectorAll('button[data-branch]')];
    if (!buttons.some(b => b.dataset.branch === value)) value = '';
    buttons.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.branch === value)));
    panel.querySelectorAll('li[data-segment]').forEach(li => {
      li.hidden = !!value && li.dataset.segment !== value;
    });
    if (value) selections.set(panel.dataset.theme, value);
    else selections.delete(panel.dataset.theme);
  }
  root.addEventListener('click', event => {
    const button = event.target.closest('button[data-branch]');
    if (button) selectBranch(button.closest('details'), button.dataset.branch);
  });
  function attributionPanel(a) {
    if (!a) return '';
    return '<section class="radar-tally"><h4>主线归属</h4><span>已聚合 <b>' + esc(a.grouped) +
      '</b></span><span>单股方向 <b>' + esc(a.single) + '</b></span><span>待归因 <b>' +
      esc(a.missing) + '</b></span></section><p>当日原因直接匹配 ' + esc(a.direct) +
      ' 只 · 多方向 ' + esc(a.multiple) + ' 只。每股只计入一条主线，关联方向不重复计数。</p>';
  }
  function outsidePanel(a) {
    if (!a?.outside?.length) return '';
    return '<details data-theme="__outside"><summary><b>未聚合个股</b><span>单股方向 ' +
      esc(a.single) + ' · 待归因 ' + esc(a.missing) + '</span><strong>' +
      esc(a.outside.length) + ' 只</strong></summary><ol>' +
      a.outside.map((m,i) => member(m, i)).join('') + '</ol></details>';
  }
  function theme(t, i) {
    const modern = !!t.segments;
    const lead = modern ? t.members.find(m => m.code === t.core) : t.members[0];
    const title = lead ? (modern ? '核心候选 ' : '') + lead.name + ' ' +
      (lead.height ? lead.height+'板'+(lead.verified ? '' : '待核') : '待核') : '核心待核实';
    const info = modern ? '主归属 ' + t.count + ' 只 · 原因直接匹配 ' + t.direct + ' 只 · 仅关联 ' +
      t.related_count + ' 只。点选细分查看成员，序号沿用主线内排名。核心候选需当日原因匹配且连板高度核验一致。' :
      '当日涨停原因匹配 ' + t.direct + ' 只，其他为关联推断。';
    return '<details data-theme="' + esc(t.name) + '"><summary><b>' + (i+1) + '　' +
      esc(t.name) + '</b><span>' + esc(t.count) + ' 涨停 · ' + esc(t.phase) +
      '</span><strong>' + esc(title) + '</strong></summary><p>' + esc(info) + '</p>' +
      branchControls(t) + '<ol>' + t.members.map((m,j) => member(m,j,t.core)).join('') +
      '</ol></details>';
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
  function providerThemes(feed) {
    if (!feed) return '';
    const tag = {live:'盘中', stale:'历史快照', unverified:'时间待核实', waiting:'等待更新'};
    const error = feed.error ? ' · ' + esc(errors[feed.error] || feed.error) : '';
    const items = (feed.items || []).map(t =>
      '<li><b>' + esc(t.name) + '</b><span>热度 ' + esc(t.heat ?? '—') +
      ' · 涨停 ' + esc(t.limit_up ?? '—') + ' · ' + esc(t.time || '更新时间待核实') +
      '</span></li>').join('');
    return '<details class="radar-heat" data-theme="__vendor"><summary><b>CCW 题材热度</b><span>' +
      esc(feed.day) + ' ' + esc(feed.slot || '') + error + '</span><strong>' +
      esc(tag[feed.state]) + '</strong></summary><p>供应商口径，按热度展示前十个方向。下列家数不计入主板龙头排名。</p>' +
      (items ? '<ol>' + items + '</ol>' : '') + '</details>';
  }
  const money = n => n == null ? '—' : (n / 1e8).toFixed(2) + ' 亿';
  const signed = n => n == null ? '—' : (n > 0 ? '+' : '') + esc(n);
  function minutePanel(m) {
    if (!m) return '';
    const reasons = {limits: '主板限价覆盖不足', divergence: '主板涨停快照不一致',
      unchanged: '行情无变化', regressed: '成交额回退', frozen: '行情疑似冻结'};
    let html = '<section class="minute-panel"><header><h4>分钟观察 · ' + esc(m.slot) +
      '</h4><small>' + (m.date_verified ? '源时间已核对' : '源时间未核实') + ' · 仅供研究</small></header>' +
      '<p>主板封板 ' + esc(m.board) + ' 只 · 有效匹配 ' +
      esc(m.shared) + ' 只</p>';
    if (m.paused) return html + '<p class="radar-warn">' + esc(reasons[m.paused]) +
      '，本分钟暂停评分。</p></section>';
    if (m.themes.length) {
      html += '<div class="minute-scroll"><table><thead><tr><th>热门题材</th><th>涨停 / 变化</th>' +
        '<th>平均涨幅</th><th>上涨 / 样本</th><th>上涨增减</th><th>净流入</th></tr></thead><tbody>' +
        m.themes.map(t => '<tr><th>' + esc(t.name) + '</th><td>' + esc(t.count) + ' / ' +
          signed(t.delta) + (t.change?.delta != null ?
            '<small class="radar-flow">入池 ' + esc(t.change.entered) + ' · 离池 ' +
            esc(t.change.exited) + ' · 改归 +' + esc(t.change.reassigned_in) + '/−' +
            esc(t.change.reassigned_out) + '</small>' : '') + '</td><td>' + (t.mean == null ? '—' : signed(t.mean) + '%') +
          '</td><td>' + esc(t.advance) + ' / ' + esc(t.size) + '</td><td>' + signed(t.spread) +
          '</td><td>' + money(t.net) + '</td></tr>').join('') + '</tbody></table></div>' +
        '<p>对比上分钟，改归表示仍在涨停池但主线归属变化。样本含涨停成员' + (m.concept_day ? '及 ' + esc(m.concept_day) +
        ' 本地匹配的概念股' : '') + '，净流入为样本当日累计值。</p>';
    }
    html += '<h4>龙头观察分</h4>';
    if (m.leaders.length) {
      html += m.leaders.map(x => {
        const f = x.parts;
        return '<details data-theme="minute-' + esc(x.code) + '"><summary><b>' + esc(x.name) +
          ' <small>' + esc(x.code) + '</small></b><span>' + esc(x.themes.join(' / ')) +
          '</span><span>' + esc(x.height) + ' 板' + (x.gene ? ' · 连板基因' : '') +
          '</span><strong>' + esc(x.score) + ' 分</strong></summary><p>身位 ' + esc(f.height) +
          ' · 连板基因 ' + esc(f.gene) + ' · 净流入强度 ' + esc(f.inflow) + ' · 涨速 ' +
          esc(f.speed) + ' · 换手 ' + esc(f.turnover) + ' · 流通市值 ' + esc(f.size) +
          ' · 原因匹配 ' + esc(f.direct) + '</p><p>净流入 ' + money(x.net) + ' · 涨速 ' +
          signed(x.speed) + '% · 换手 ' + esc(x.turnover) + '% · 流通市值 ' + money(x.float_cap) +
          (x.gene ? ' · 样本内最高 ' + esc(x.gene) + ' 连板' : '') + '</p></details>';
      }).join('');
    } else {
      html += '<p>暂未找到主板封板、题材共振且因子齐全的候选。</p>';
    }
    return html + '<p>连板基因取此前 ' + esc(m.history_days) +
      ' 个本地收盘样本日内至少 4 连板的记录。分数仅用于观察，未经胜率回测。</p></section>';
  }
  function reasonPanel(s) {
    if (s?.reason_review) {
      const checks = s.reason_review;
      const counts = key => checks.filter(r => r.state === key).length;
      return '<details data-theme="__review"><summary><b>复盘啦 · 盘后核对</b><span>按原文对照 · 不修改盘中记录</span>' +
        '<strong>' + counts('same') + ' 相同 · ' + counts('different') + ' 差异 · ' + counts('missing') +
        ' 补充</strong></summary><ol>' + checks.map(r => '<li><b>' + esc(r.code) + '</b>' +
        '<span>盘中　' + esc(r.before || '未采到') + '</span><span>盘后　' + esc(r.after) +
        '</span></li>').join('') + '</ol></details>';
    }
    const a = s?.reason_audit;
    if (!a) return '';
    if (a.sealed == null) return '<p class="radar-warn">本分钟涨停原因暂不可用，仅保留行情。</p>';
    const details = s.limit_details || {};
    const timeline = s.reason_changes || [];
    const fmt = v => v == null ? '—' : Number(v).toLocaleString('zh-CN', {maximumFractionDigits:2});
    const clock = v => v ? v.slice(11,19) : '—';
    const codes = Object.keys(details).sort((c,d) =>
      (details[c].first || '99').localeCompare(details[d].first || '99'));
    const items = codes.map(code => {
      const d = details[code];
      const history = timeline.filter(r => r.code === code);
      const source = names[d.reason_source] || '待补充';
      const facts = d.source === 'board' ? ['仅本机封板，缺少可核对的原因数据'] : ['首封 ' + (d.first || '—'), '末封 ' + (d.last || '—'), d.shape, d.high_days,
        '开板 ' + fmt(d.opens) + ' 次', '封单额 ' + fmt(d.order_amount), '封单量 ' + fmt(d.order_volume)];
      if (d.source === 'thszt') facts.push('最新价 ' + fmt(d.price), '涨幅 ' + fmt(d.change_rate) + '%',
        '换手 ' + fmt(d.turnover) + '%', '流通市值 ' + fmt(d.float_cap),
        '近一年封板率 ' + (d.seal_rate == null ? '—' : fmt(d.seal_rate * 100) + '%'));
      if (d.board_name) facts.push('开盘啦板块 ' + d.board_name);
      return '<li><b>' + esc(d.name) + '</b> <small>' + esc(code) + '</small>' +
        '<span>' + esc(facts.filter(Boolean).join(' · ')) + '</span>' +
        '<p>' + esc(source) + '　' + esc(d.reason || '暂未收录涨停原因') + '</p>' +
        (d.first_seen ? '<small>首次采到 ' + esc(clock(d.first_seen)) + '</small>' : '') +
        (history.length > 1 ? '<span>原因变更　' + history.map(r => esc(clock(r.seen_at) + ' ' +
          (names[r.source] || r.source) + ' ' + r.reason)).join(' → ') + '</span>' : '') + '</li>';
    }).join('');
    return '<details data-theme="__limits"><summary><b>涨停原因与封板数据</b><span>' +
      esc(s.slot) + ' · 主板已封 ' + esc(a.sealed) + ' 只 · 匹配 ' + esc(a.matched) +
      ' 只</span><strong>原因 ' + esc(a.with_reason) + ' / ' + esc(a.sealed) +
      '</strong></summary><p>同花顺独有 ' + esc(a.ths_only) + ' · 本机独有 ' +
      esc(a.board_only) + ' · 价格冲突 ' + esc(a.price_conflicts) + ' · 备用解析补充 ' +
      esc(a.filled) + '。封单和市值按源值展示。首次采到时间为本机时间。</p>' +
      (items ? '<ol>' + items + '</ol>' : '<p>本分钟没有通过交叉核验的个股。</p>') + '</details>';
  }
  function render(r) {
    const s = r.snapshot;
    if (snapshotDay !== s?.day) selections.clear();
    snapshotDay = s?.day;
    root.hidden = !states[r.state] || r.state === 'disabled';
    if (root.hidden) return;
    const open = new Set([...root.querySelectorAll('details[open]')].map(d => d.dataset.theme));
    const health = r.job.ok === false ? r.job.sources : s?.sources;
    const sources = Object.entries(health || {}).map(([key,v]) =>
      (names[key] || key) + ' ' + (v === 'ok' ? '正常' : errors[v] || v)).join(' · ');
    const timing = s ? [s.day, s.slot === 'close' ? '收盘' : s.slot, s.pool_size+' 只主板涨停',
      s.matched > 0 && s.matched+' 只多表匹配',
      s.timestamp && '源时间 '+s.timestamp, s.hot_time && '热榜 '+s.hot_time].filter(Boolean).join(' · ') : '';
    const transport = r.transport === 'http' ? '<p class="radar-warn">HTTP 明文兼容模式 · 密钥与行情未加密，仅供观察</p>' :
      r.transport === 'blocked' ? '<p class="radar-warn">连接地址未通过安全检查，请在 Mac 上重新配置。</p>' : '';
    const warning = r.job.ok === false ? '<p class="radar-warn">最近采集失败，保留上次有效数据。</p>' : '';
    const list = s?.themes?.length ? s.themes.slice(0,5).map(theme).join('') +
      (s.themes.length > 5 ? '<details data-theme="__more"><summary>其他 ' +
        (s.themes.length-5) + ' 个方向</summary>' +
        s.themes.slice(5).map((t,i)=>theme(t,i+5)).join('') + '</details>' : '') :
      '<p>' + (s ? '当前快照中没有至少两只涨停股的共同方向。' : '尚无可核验的涨停池。') + '</p>';
    root.innerHTML = '<header><h3>热门题材 · 板块龙头候选</h3><b>' + esc(states[r.state]) +
      '</b></header><p>' + esc(timing) + '</p>' + transport + warning + window.boardPanel(r.board, true) + minutePanel(r.minute) +
      attributionPanel(s?.attribution) + list + outsidePanel(s?.attribution) + reasonPanel(s) +
      providerThemes(r.market?.tck) + heatPanel(r.heat) + '<footer>' +
      esc(sources) + '<p>' + (r.ccw_active ? 'CCW 盘中已启用' + (r.transport === 'https' ? ' · HTTPS' : '') : 'CCW 盘中未启用') +
      (r.backup ? ' · 日线备源已启用' : '') + ' · 本机今日请求 ' + esc(r.calls) + ' 次' +
      (r.requests_per_second ? ' · 每秒最多 ' + esc(r.requests_per_second) + ' 次，无每日上限' : '') +
      (r.blocked ? ' · 供应商请求已暂停' : '') + ' · 仅观察，未自动入池或下单</p></footer>';
    root.querySelectorAll('details').forEach(d => {
      d.open = open.has(d.dataset.theme);
      if (selections.has(d.dataset.theme)) selectBranch(d, selections.get(d.dataset.theme));
    });
  }
  window.clearRadar = () => {
    generation++; selections.clear(); previous = ''; root.hidden = true; root.replaceChildren();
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
