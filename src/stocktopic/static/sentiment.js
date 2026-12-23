(() => {
  const root = $('#sentiment');
  const esc = escapeHtml;
  const date = d => d ? [d.slice(0, 4), d.slice(4, 6), d.slice(6)].join('-') : '—';
  const num = (n, unit = '') => n == null ? '—' : Number(n).toFixed(1) + unit;
  const pct = n => num(n, '%');
  const signed = n => (n > 0 ? '+' : '') + num(n);
  const cell = (label, value) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
  const RATE = [['all_promotion', '昨全部涨停'], ['promotion', '昨连板'], ['first', '首板 → 二板'],
    ['second', '二板 → 三板'], ['high_promotion', '三板及以上']];
  let request = 0, day = '', range = 60, payload = null;

  function trend(history, selected) {
    const end = history.findIndex(item => item.day === selected);
    const data = history.slice(Math.max(0, end - range + 1), end + 1);
    const x = i => 6 + i * 588 / Math.max(data.length - 1, 1);
    const y = score => 8 + (100 - score) * 1.44;
    const line = (key, stroke) => {
      let path = '', dots = '';
      data.forEach((point, i) => {
        if (point[key] == null) return;
        const pos = `${x(i)},${y(point[key])}`;
        path += (data[i - 1]?.[key] == null ? 'M' : 'L') + pos;
        if (i === data.length - 1 || data[i + 1]?.[key] == null) {
          dots += `<circle cx="${x(i)}" cy="${y(point[key])}" r="3.5" fill="${stroke}"/>`;
        }
      });
      return `<path d="${path}" stroke="${stroke}" fill="none" stroke-width="2" vector-effect="non-scaling-stroke"/>${dots}`;
    };
    const ticks = data.map((v, i) => v.turn
      ? `<circle cx="${x(i)}" cy="${y(v.r)}" r="3" fill="var(--rise)"><title>${date(v.day)} · ${esc(v.turn)}</title></circle>` : '').join('');
    return `<article><div class="sm-head"><h3>截至所选日期的走势</h3>
      <select id="sm-range" aria-label="趋势范围">${[20,60,250].map(n =>
        `<option ${range === n ? 'selected' : ''} value="${n}">近 ${n} 日</option>`).join('')}</select></div>
      <p><b class="sm-blue">● 市场广度 B</b>　<b class="sm-orange">● 连板接力 R</b>　断线表示缺数或样本不足</p>
      <div class="sm-plot"><span>100<br>50<br>0</span><svg viewBox="0 0 600 160" preserveAspectRatio="none" role="img" aria-label="广度和接力分数历史曲线">
      <path stroke="var(--separator)" stroke-dasharray="4 4" d="M0 8H600 M0 80H600 M0 152H600"/>
      ${line('b','var(--blue)')}${line('r','var(--rise)')}${ticks}</svg></div>
      <div class="sm-head"><small>${date(data[0]?.day)}</small><small>${date(selected)}</small></div>
      <div class="sm-turns">${[...data].reverse().filter(x => x.turn).slice(0,6).map(x =>
        `<button data-day="${x.day}">${date(x.day).slice(5)} ${esc(x.turn)}</button>`).join('')}</div></article>`;
  }

  function group(key, title, rows, heightLabel) {
    return `<details id="sm-${key}"><summary>${title} · ${rows.length} 只</summary>
      <div class="sm-scroll"><table><thead><tr><th>股票</th><th>${heightLabel}</th><th>当日涨跌</th><th>收盘</th></tr></thead>
      <tbody>${rows.map(x => `<tr><td>${esc(x.name || '—')}<small>${esc(x.code)}</small></td>
      <td>${x.height ?? '待核'}</td><td>${pct(x.pct)}</td><td>${x.flag === 1 ? '涨停' : x.flag === -1 ? '跌停' : x.severe ? '大跌' : '未封板'}</td></tr>`).join('')}</tbody></table></div></details>`;
  }

  function intraday(data) {
    if (!data || day) return '';
    const state = {waiting:'等待盘中数据', live:'盘中更新', unverified:'时间待核实', stale:'历史快照'};
    const errors = {http_401:'密钥或 IP 校验失败', http_403:'套餐未授权', http_404:'尚未发布',
      http_429:'供应商限流', rate_store_unavailable:'无法读写限流记录', stale:'上游数据过期'};
    const issue = data.error ? ' · ' + esc(errors[data.error] || data.error) : '';
    const timing = data.slot ? ' · ' + esc(data.slot) : '';
    const stats = data.slot ? '<dl class="sm-cards">' +
      cell('上涨家数', esc(data.up)) + cell('下跌家数', esc(data.down)) +
      cell('非 ST 涨停', esc(data.limit_up ?? '—')) + cell('非 ST 跌停', esc(data.limit_down ?? '—')) +
      '</dl><p>供应商情绪 ' + esc(data.mood || '—') + ' · 源时间 ' + esc(data.timestamp || '待核实') + '</p>' : '';
    return '<article id="sm-live"><div class="sm-head"><b>CCW 市场概览 · ' +
      date(data.day) + timing + '</b><span>' + esc(state[data.state]) + issue + '</span></div>' +
      stats + '<p>供应商统计范围与沪深主板不同，以下收盘周期独立计算。</p></article>';
  }

  function comparison(data) {
    if (!data || day || data.state === 'disabled') return '';
    const header = '<article id="sm-compare"><div class="sm-head"><h3>盘中情绪对照</h3><span>最近 ' +
      esc(data.window) + ' 个交易日 · ' + esc(data.days ?? 0) + ' 日有配对</span></div>';
    if (data.state !== 'tracking') return header + '<p>' + (data.state === 'unavailable'
      ? '对照记录暂时不可用。' : '等待主板分钟分和 CCW 市场情绪。') + '</p></article>';
    const x = data.latest;
    const unit = {number:'数值', points:'分', percent:'百分比', label:'文本'};
    const describe = r => ({local:'本地缺分', vendor:'CCW 缺值', late:'跨分钟',
      source_lag:'CCW 时间不符'})[r.reason] || ({same:'同向', opposite:'反向',
      flat:'至少一方持平'})[r.direction] || unit[r.kind] || '—';
    const row = cells => '<tr>' + cells.map(v => '<td>' + esc(v) + '</td>').join('') + '</tr>';
    const table = (title, id, columns, rows) => '<details id="sm-compare-' + id + '"><summary>' +
      title + '</summary><div class="sm-scroll"><table><thead><tr>' +
      columns.map(c => '<th>' + c + '</th>').join('') + '</tr></thead><tbody>' +
      rows.join('') + '</tbody></table></div></details>';
    const rates = [data.same, data.opposite, data.flat];
    const total = rates.reduce((a,b) => a + b, 0);
    let html = header + '<p>' + (x ? '最近配对 ' + date(x.day) + ' ' + esc(x.slot) +
      ' · ' + esc(describe(x)) : '暂无同分钟有效配对') + '</p><dl class="sm-cards">' +
      cell('本地主板分', num(x?.local)) + cell('CCW 原值', esc(x?.raw ?? '—')) +
      cell('配对分钟', esc(data.paired) + ' / ' + esc(data.observed)) +
      cell('变化同向率', pct(data.agreement)) + '</dl>';
    if (total) html += '<div class="compare-bar" aria-hidden="true">' +
      rates.map(v => '<i style="width:' + (100*v/total) + '%"></i>').join('') +
      '</div><p>同向 ' + data.same + ' 次　反向 ' + data.opposite + ' 次　至少一方持平 ' +
      data.flat + ' 次</p>';
    html += '<p>本地使用沪深主板，CCW 范围和量表未确认。按采集分钟配对，其中 ' +
      data.no_stamp + ' 条缺 CCW 时间。只比较同一时段内相邻分钟、同单位且双方均有变化的数值。' +
      '同向率不代表预测准确率。</p>';
    if (data.stamped_moves) html += '<p>仅看连续两分钟均有 CCW 时间记录的 ' +
      data.stamped_moves + ' 次变化，同向率为 ' + pct(data.stamped_agreement) + '。</p>';
    if (data.by_label.length) html += table('CCW 标签对应的本地分数', 'label',
      ['CCW 原值','配对分钟','本地均分'], data.by_label.map(d => row([d.label,d.count,num(d.local_mean)])));
    html += table('最近 12 条记录', 'recent', ['采集分钟','本地','CCW 原值','状态'],
      data.recent.map(r => row([date(r.day).slice(5) + ' ' + r.slot, num(r.local), r.raw ?? '—', describe(r)])));
    html += table('逐日对照', 'days', ['日期','配对 / 采集','同向','反向','持平','同向率'],
      data.daily.map(d => row([date(d.day), d.paired + ' / ' + d.observed,
        d.same,d.opposite,d.flat,pct(d.agreement)])));
    return html + '<p><a href="/api/v1/sentiment/comparison?days=20" ' +
      'download="stocktopic-mood-20d.json">下载 20 日明细（JSON）</a></p></article>';
  }

  function render() {
    const {status: job, selected: s, history, detail: d} = payload;
    const opened = [...root.querySelectorAll('details[open]')].map(n => n.id);
    const gaps = Object.entries(job.gaps || {});
    const labels = {trading_calendar:'交易日历',stock_daily_bars:'日线',daily_limits:'涨跌停价',quote_snapshots:'盘中快照'};
    let html = `<article><div class="sm-head"><b>${esc(job.state || '等待后台任务')} · ${job.done ?? 0} / ${job.target ?? 325} 日</b>
      <span>250 日复盘 + 75 日预热</span></div>
      <p>目标收盘日 ${date(job.latest)}　最近可用 ${date(history.filter(v => v.total).at(-1)?.day)}</p>
      ${gaps.length ? `<p>待补 ${gaps.slice(0, 4).map(([k,v]) => date(k) + ' ' + esc(v)).join('、')}</p>` : ''}
      ${job.audit ? `<details id="sm-audit"><summary>首次回补前的本机数据</summary>${Object.entries(labels).map(([k,label]) => {
        const a = job.audit[k];
        return `<p>${label}　${a?.days ?? 0} 日　${esc(a?.start)} — ${esc(a?.end)}　每日 ${a?.min ?? 0}–${a?.max ?? 0} 条</p>`;
      }).join('')}</details>` : ''}</article>`;
    if (s) {
      const q = d.quality;
      html += `<article><div class="sm-head"><h3>${date(s.day)} 收盘 · ${esc(s.cycle)} ${esc(s.turn)}</h3>
        <select id="sm-day" aria-label="选择收盘日"><option value="">跟随最新</option>${[...history].reverse().map(v =>
          `<option value="${v.day}" ${day === v.day ? 'selected' : ''} ${v.total ? '' : 'disabled'}>${date(v.day)} ${esc(v.cycle || '待补')}</option>`).join('')}</select></div>
        <dl class="sm-cards sm-scores">${cell('综合分',num(s.composite))}${cell('市场广度 B',num(s.b))}${cell('连板接力 R',num(s.r))}${cell('R 较前日',signed(s.delta))}</dl>
        <p>${s.thin ? '接力样本偏少，谨慎解读。' : ''}${s.r == null ? '缺少有效分组或历史参照，暂停判断周期。' : ''}仅供收盘研究，未触发交易或提醒。</p></article>
        ${trend(history,s.day)}
        <article><h3>市场广度 · ${s.total} 只</h3><dl class="sm-cards">
        ${cell('上涨 / 下跌',s.up + ' / ' + s.down)}${cell('涨幅中位数',pct(s.median_pct))}${cell('涨停 / 跌停',s.up_limit + ' / ' + s.down_limit)}
        ${cell('炸板率',pct(s.failed_rate))}${cell('连板家数',s.multi)}${cell('最高连板',s.highest ?? '待核')}
        ${cell('昨连板今日断板',s.breaks)}${cell('高位严重负反馈',s.severe + ' / ' + s.high_n)}</dl>
        <p>涨跌停价与日线匹配率 ${q.coverage}% · ST 名单 ${q.st} 只 · 全天停牌 ${q.suspended} 只 · 高度待核 ${s.unknown} 只</p></article>
        <article><h3>接力与断板反馈</h3><table><thead><tr><th>昨日分组</th><th>晋级 / 可统计</th><th>晋级率</th></tr></thead>
        <tbody>${RATE.map(([k,v]) => `<tr><td>${v}</td><td>${s[k+'_wins']} / ${s[k+'_n']}</td><td>${pct(s[k])}</td></tr>`).join('')}</tbody></table>
        <p>昨日涨停中今日不可统计 ${s.prior_unavailable} 只，另有 ${s.prior_unknown} 只高度待核，仅计入全部涨停组。昨连板今日涨幅中位数 ${pct(s.relay_pct)}，昨日已断板今日涨幅中位数 ${pct(s.broken_pct)}（${s.broken_n}/${s.broken_base} 只）。</p>
        ${group('ladder','今日涨停梯队',d.ladder,'今日板数')}
        ${group('previous','昨日涨停股今日表现',d.previous,'昨日板数')}
        ${group('breaks','今日断板',d.previous.filter(x => x.height >= 2 && x.flag !== 1),'昨日板数')}
        ${group('broken','昨日已断板',d.broken,'断板前高度')}
        <p>个股名称来自本机最新证券表，历史识别以代码为准。</p></article>
        <article><details id="sm-how"><summary>分数如何计算</summary>
        <p>每项对比此前 60 个交易日，至少需 20 个有效值。缺项保留空值。广度按上涨比例、涨幅中位数和反向跌停比例加权 40%、30%、30%。</p>
        <p>接力按昨连板今日涨幅中位数、连板晋级率、高位严重负反馈反向值和昨日已断板今日涨幅中位数加权 30%、25%、25%、20%。高位指昨日三板及以上，严重负反馈指今日跌停或跌幅至少 7%。</p>
        <p>综合分由 30% 广度与 70% 接力构成。周期由接力分及其变化判断，连续两次反向变动均至少 5 分时标注拐点。所有阈值均为研究假设。</p></details></article>`;
    }
    root.innerHTML = (day ? '' : window.boardPanel(payload.board)) +
      comparison(payload.comparison) + intraday(payload.intraday?.scqx) + html;
    opened.forEach(id => { const el = document.getElementById(id); if (el) el.open = true; });
  }

  const overview = $('#smOverviewBody');
  const stamp = $('#smOverviewDate');
  let overviewRequest = 0, overviewTime = 0;

  function sparkline(points) {
    if (points.filter(p => p.r != null).length < 2) return '<small>有效样本不足，暂不绘图</small>';
    let path = '', dots = '';
    points.forEach(({r}, i) => {
      if (r == null) return;
      const x = 4 + i * 212 / (points.length - 1);
      const y = 52 - r * 0.48;
      path += (points[i - 1]?.r == null ? 'M' : 'L') + x + ',' + y;
      if (points[i + 1]?.r == null) dots += `<circle cx="${x}" cy="${y}" r="3"/>`;
    });
    return `<svg role="img" aria-label="近 ${points.length} 个交易日接力分，缺数处断开" viewBox="0 0 220 56" preserveAspectRatio="none">
      <path stroke="var(--separator)" stroke-dasharray="4 4" d="M0 28H220"/>
      <path d="${path}" stroke="currentColor" stroke-width="2.2" fill="none" vector-effect="non-scaling-stroke"/>
      <g fill="currentColor">${dots}</g></svg>`;
  }

  function renderOverview({selected: s, status: job, trend}) {
    const progress = job.target ? ` · ${job.done ?? 0}/${job.target} 日` : '';
    if (!s) {
      stamp.textContent = '沪深主板 · 盘后更新';
      overview.textContent = (job.state || '等待首次回补') + progress + '，尚无可用收盘数据。';
      return;
    }
    stamp.textContent = date(s.day) + ' 收盘 · 沪深主板';
    const notes = [];
    if (job.latest && job.latest > s.day) notes.push(date(job.latest) + ' 数据待补，显示上次收盘');
    if (!job.complete && job.state) notes.push(job.state + progress);
    if (s.r == null) notes.push('接力样本不足，暂不判断周期');
    else if (s.thin) notes.push('接力样本偏少');
    overview.innerHTML = `<div class="sm-reading">
      <div class="sm-phase"><strong>${esc(s.cycle)}</strong>
        <span>${s.turn ? esc(s.turn) : '接力较前日 ' + signed(s.delta)}</span></div>
      <dl>${cell('综合分',num(s.composite))}${cell('市场广度 B',num(s.b))}${cell('连板接力 R',num(s.r))}</dl>
      <div class="sm-mini"><div>接力走势 · 近 ${trend.length} 日</div>${sparkline(trend)}</div>
    </div>
    <dl class="sm-facts">${cell('涨停 / 跌停',s.up_limit + ' / ' + s.down_limit)}
      ${cell('最高连板',s.highest == null ? '待核' : s.highest + ' 板')}
      ${cell('连板晋级率',pct(s.promotion))}${cell('高位严重负反馈',s.high_n ? s.severe + ' / ' + s.high_n : '—')}</dl>
    ${notes.length ? '<p class="sm-note">' + esc(notes.join(' · ')) + '</p>' : ''}`;
  }

  window.refreshSentimentOverview = async (force = false) => {
    if (!state.authenticated || (!force && Date.now() - overviewTime < 15000)) return;
    overviewTime = Date.now();
    const id = ++overviewRequest;
    try {
      const data = await api('/api/v1/sentiment/overview');
      if (id === overviewRequest && state.authenticated) renderOverview(data);
    } catch {
      if (id !== overviewRequest) return;
      stamp.textContent = '沪深主板 · 盘后更新';
      overview.textContent = '收盘数据暂时无法读取，请点击顶部刷新按钮重试。';
    }
  };

  window.followLatestClose = () => { day = ''; };
  window.clearSentiment = () => {
    request++; day = ''; payload = null; root.textContent = '';
    overviewRequest++; overviewTime = 0;
    stamp.textContent = '沪深主板 · 收盘数据';
    overview.textContent = '正在读取最近收盘数据…';
  };

  window.refreshSentiment = async () => {
    const id = ++request;
    try {
      const result = await api('/api/v1/sentiment' + (day ? '?day=' + encodeURIComponent(day) : ''));
      if (!state.authenticated || id !== request) return;
      if (!result.selected && day) { day = ''; return window.refreshSentiment(); }
      payload = result;
      render();
    } catch (e) {
      if (id === request) root.textContent = '读取失败，请刷新重试。' + e.message;
    }
  };
  if (state.authenticated) {
    if (state.view === 'candidates') window.refreshSentimentOverview();
    if (state.view === 'sentiment') window.refreshSentiment();
  }
  root.addEventListener('change', e => {
    if (e.target.id === 'sm-day') { day = e.target.value; window.refreshSentiment(); }
    if (e.target.id === 'sm-range') { range = Number(e.target.value); render(); }
  });
  root.addEventListener('click', e => {
    if (e.target.dataset.day) { day = e.target.dataset.day; window.refreshSentiment(); }
  });
})();
