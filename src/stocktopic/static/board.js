(() => {
  const esc = escapeHtml;
  const states = {waiting: '等待交易时段', collecting: '正在分页采集', live: '盘中更新',
    unverified: '已采集 · 源时间未核实', failed: '采集未通过', stale: '历史快照'};
  const errors = {tcp_connection_failed: 'TCP 连接失败', tcp_timeout: 'TCP 连接超时',
    tcp_deadline: 'TCP 全量采集超时', tcp_config_required: '请重新配置 TCP',
    tcp_short_frame: 'TCP 数据不完整', tcp_column_mismatch: 'TCP 字段不匹配',
    low_coverage: '覆盖率或时效不足', low_disk: '磁盘余量不足',
    universe_incomplete: '股票名单不完整', partial_page: '分页缺行', duplicate_code: '分页重复',
    total_changed: '分页总数变化', scan_timeout: '全量采集超时', http_429: '源站限流',
    http_403: '源站拒绝访问', expired: '行情超时', cache_error: '缓存不可用'};
  const pair = (a,b) => esc(a ?? '—') + ' / ' + esc(b ?? '—');
  const metric = (label,value) => '<div><dt>' + label + '</dt><dd>' + value + '</dd></div>';
  window.boardPanel = (data, compact = false) => {
    if (!data || data.state === 'disabled') return '';
    const {job = {}, snapshot: s} = data;
    const route = job.source || s?.source || data.source;
    const tcp = route === 'dcag_tcp';
    const source = tcp ? '东财 dcag · TCP' :
      route === 'dcag_clist_https' ? 'dcag · 东财 HTTPS' : '东财独立 HTTPS';
    const badge = '<span>' + esc(states[data.state] || '等待核验') + '</span>';
    const when = s ? ' · ' + esc(s.day) + ' ' + esc(s.slot) : '';
    let html = '<article class="board-panel"><div class="sm-head"><b>沪深主板行情' +
      when + '</b>' + badge + '</div>';
    if (tcp) {
      html += '<p>东财 dcag · TCP' + (s ? ' · 本机采集完成 ' + esc(s.finished.slice(11,19)) : '') +
        ' · 源站未提供行情时间，仅供观察</p>';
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
      html += '<p>交易时段每 5 分钟采集，首个合格批次完成后显示。</p>';
    }
    return html + '</article>';
  };
})();
