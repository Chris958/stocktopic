(() => {
  const panel = $('#genePanel');
  const search = $('#geneQuery');
  const scope = $('#geneScope');
  const more = $('#geneMore');
  const list = $('#geneList');
  const status = $('#geneStatus');
  const summary = $('#geneSummary');
  let request = null;
  let snapshot = null;
  let limit = 30;
  let lastRead = 0;

  function render() {
    if (!snapshot || !panel.open) return;
    const query = search.value.trim().toUpperCase();
    const rows = snapshot.items.filter(item => {
      if (scope.value === 'hits' && !item.alert_at) return false;
      if (scope.value === 'eligible' && !item.eligible) return false;
      if (scope.value === 'excluded' && (!snapshot.universe_ready || item.eligible)) return false;
      return (item.code + item.name).toUpperCase().includes(query);
    });
    status.textContent = `${snapshot.date} · 匹配 ${rows.length} 只 · 按今日提醒时间、历史最高板排序`;
    list.innerHTML = rows.slice(0, limit).map(item => {
      const label = item.alert_at ? `今日 ${formatTime(item.alert_at)} 提醒`
        : !snapshot.universe_ready ? '行情池待同步' : item.eligible ? '在行情池' : '未在行情池';
      return `<li>
        <span><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.code)}</small></span>
        <span>归档 ${Number(item.peak)} 板<small>${escapeHtml(item.peak_date)}</small></span>
        <span class="${item.alert_at ? 'gene-hit' : ''}">${escapeHtml(label)}</span>
      </li>`;
    }).join('');
    more.hidden = limit >= rows.length;
    more.textContent = `再显示 ${Math.min(30, rows.length - limit)} 只`;
  }

  window.refreshBoardGene = function (force = false) {
    if (request || !state.authenticated || (!force && Date.now() - lastRead < 45000)) return;
    const pending = api('/api/v1/board-gene');
    request = pending;
    pending.then(data => {
      if (request !== pending) return;
      lastRead = Date.now();
      snapshot = data;
      data.items.sort((a, b) => (b.alert_at || '').localeCompare(a.alert_at || '')
        || b.peak - a.peak || a.code.localeCompare(b.code));
      const eligible = data.universe_ready ? `行情池 ${data.eligible_count} 只` : '行情池待同步';
      const channel = !data.realtime_enabled ? '行情监控已关闭'
        : data.feishu_enabled ? '飞书已配置' : '仅系统内提醒';
      summary.textContent = `${data.items.length} 只 · ${eligible} · 今日预警 ${data.hit_count} 只 · ${channel}`;
      render();
    }).catch(() => {
      if (request !== pending) return;
      snapshot = null;
      list.replaceChildren();
      more.hidden = true;
      summary.textContent = '读取失败';
      status.textContent = '请刷新后重试';
    }).finally(() => { if (request === pending) request = null; });
  };

  window.clearBoardGene = function () {
    request = snapshot = null;
    lastRead = 0;
    limit = 30;
    panel.open = false;
    search.value = summary.textContent = status.textContent = '';
    scope.value = 'all';
    more.hidden = true;
    list.replaceChildren();
  };
  panel.addEventListener('toggle', () => {
    if (!panel.open) return;
    render();
    window.refreshBoardGene();
  });
  search.addEventListener('input', () => { limit = 30; render(); });
  scope.addEventListener('change', () => { limit = 30; render(); });
  more.addEventListener('click', () => { limit += 30; render(); });
  window.refreshBoardGene();
})();
