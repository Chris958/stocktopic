(() => {
  const esc = escapeHtml;
  const states = {waiting: '等待首批行情', suspect: '行情异常 · 暂停评分', collecting: '正在分页采集', live: '盘中更新',
    unverified: '已采集 · 源时间未核实', failed: '采集未通过', stale: '历史快照'};
  const errors = {tcp_connection_failed: 'TCP 连接失败', tcp_timeout: 'TCP 连接超时',
    tcp_deadline: 'TCP 全量采集超时', tcp_config_required: '请重新配置 TCP',
    tcp_short_frame: 'TCP 数据不完整', tcp_column_mismatch: 'TCP 字段不匹配',
    low_coverage: '覆盖率或时效不足', low_disk: '磁盘余量不足',
    universe_incomplete: '股票名单不完整', partial_page: '分页缺行', duplicate_code: '分页重复',
    total_changed: '分页总数变化', scan_timeout: '全量采集超时', http_429: '源站限流',
    http_403: '源站拒绝访问', expired: '行情超时', cache_error: '缓存不可用'};
  const motion = {baseline: '等待相邻分钟', moving: '行情有变化', unchanged: '整批无变化',
    frozen: '连续两次无变化，疑似冻结', regressed: '多只股票成交额回退'};
  const rate = n => n == null ? '—' : esc(n) + '%';
  const pair = (a,b) => esc(a ?? '—') + ' / ' + esc(b ?? '—');
  const metric = (label,value) => '<div><dt>' + label + '</dt><dd>' + value + '</dd></div>';
  window.boardPanel = (data, compact = false) => {
    if (!data || data.state === 'disabled') return '';
    const {job = {}, snapshot: s} = data;
    const route = s?.source || job.source || data.source;
    const tcp = route === 'dcag_tcp';
    const source = tcp ? '东财 dcag · TCP' :
      route === 'dcag_clist_https' ? 'dcag · 东财 HTTPS' : '东财独立 HTTPS';
    const badge = '<span>' + esc(states[data.state] || '等待核验') + '</span>';
    const when = s ? ' · ' + esc(s.day) + ' ' + esc(s.slot) : '';
    let html = '<article class="board-panel"><div class="sm-head"><b>沪深主板行情' +
      when + '</b>' + badge + '</div>';
    if (tcp) {
      html += '<p>东财 dcag · TCP' + (s ? ' · 本机采集完成 ' + esc(s.finished.slice(11,19)) : '') +
        ' · 源站未提供行情时间，按本机时间标记</p>';
    }
    if (job.fallback_reason) {
      html += '<p class="radar-warn">TCP ' + esc(errors[job.fallback_reason] || job.fallback_reason) +
        ' · 本批尝试使用东财 HTTPS 备援</p>';
    }
    if (job.error) {
      html += '<p class="radar-warn">' + esc(job.slot) + ' ' + esc(errors[job.error] || job.error) +
        ' · 本次有效 ' + pair(job.accepted,job.expected) + (job.stop_day ? ' · 今日暂停' : '') +
        (s ? ' · 保留上次合格快照' : '') + '</p>';
    }
    if (s) {
      const share = n => Math.min(100, Math.max(0, 100 * n / s.accepted)) || 0;
      html += '<p>' + (tcp ? '' : source + ' · ') + '有效 ' + pair(s.accepted,s.expected) + ' 只 · 覆盖 ' +
        esc(s.coverage) + '% · 分页采集</p><div class="board-bar" aria-hidden="true"><i style="width:' +
        share(s.up) + '%"></i><i style="width:' + share(s.down) + '%"></i></div>';
      if (s.motion) {
        const m = s.motion;
        const delta = s.pulse_delta;
        const tone = delta == null ? '' : delta > 0 ? 'rise' : delta < 0 ? 'fall' : '';
        const change = delta == null ? '暂无环比' : '较上分钟 ' + (delta > 0 ? '+' : '') + esc(delta);
        html += '<div class="minute-pulse"><div>盘中情绪 <b>' + esc(s.pulse ?? '—') +
          '</b> <span class="' + tone + '">' + change + '</span></div><div>上涨占比 <b>' +
          rate(s.advance_rate) + '</b></div><div>涨幅中位数 <b>' + rate(s.median_pct) +
          '</b></div><div>炸板率 <b>' + rate(s.failed_rate) + '</b></div></div>';
        html += '<p' + (['regressed','frozen','unchanged'].includes(m.state) ? ' class="radar-warn"' : '') +
          '>每分钟采集 · 本批耗时 ' + esc(s.elapsed) + ' 秒 · ' + esc(motion[m.state]) +
          (m.state === 'baseline' ? '' : ' · 价格变化 ' + esc(m.changed) + ' 只 · 成交额增加 ' +
          esc(m.amount_up) + ' 只') + '</p>';
        if (!compact) html += '<p>盘中分按上涨占比 50%、封板率 30%、涨跌停中涨停占比 20% 计算。缺少有效分母、限价覆盖不足或行情异常时留空。</p>';
      }
      if (compact) {
        html += '<p>上涨 ' + esc(s.up) + '　平盘 ' + esc(s.flat) + '　下跌 ' + esc(s.down) + '</p>';
      } else {
        html += '<dl class="sm-cards">' + metric('上涨 / 下跌', pair(s.up,s.down)) +
          metric('平盘',esc(s.flat)) + metric('涨停 / 跌停',pair(s.limit_up,s.limit_down)) +
          metric('触板 / 未封住',pair(s.touched,s.opened)) + '</dl><p>涨跌停价可核验 ' +
          esc(s.bounded) + ' 只' + (tcp ? '' : ' · 最近采集完成 ' + esc(s.finished.slice(11,19))) +
          ' · 仅供观察，收盘周期另算</p>';
      }
    } else if (!job.error) {
      html += '<p>交易时段每分钟采集，首个合格批次完成后显示。</p>';
    }
    return html + '</article>';
  };
})();
