"""Offline integration check using Chrome when present on a developer or CI machine."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from stocktopic.sentiment import measure

CHROME = shutil.which("google-chrome")
STATIC = Path(__file__).parents[1].resolve() / "src" / "stocktopic" / "static"

# Exercise the actual entry point and style sheets without production credentials or HTTP.
SCRIPT = """
<script>
const samples = __SAMPLES__;
window.fetch = async url => {
  if (url.endsWith('/radar')) {
    const members = ['600001.SH','600002.SH'].map(code => ({
      name:'<img src=x>', code, direction:'机器人',
      segment:code === '600001.SH' ? '人形机器人' : '工业机器人',
      related:['光通信'], peers:{机器人:2,光通信:1},
      sources:['board'], height:2, verified:true, evidence:'涨停原因'
    }));
    return {ok:true, json:async () => ({state:'stale', ccw_active:true, calls:5,
      requests_per_second:9,
      transport:'http',market:{tck:{day:'20261221',slot:'10:00',state:'live',
        items:[{name:'示例题材',heat:0,limit_up:0,time:'10:00:00'}]}},
      heat:{day:'20261221', time:'10:00:00', groups:[
        {name:'人形机器人',count:2,stocks:[{rank:3,name:'示例'}]}]},
      job:{ok:false, sources:{board:'stale'}}, snapshot:{
        day:'20261221', slot:'10:05', pool_size:2,
        reason_audit:{sealed:2, matched:1, with_reason:1, filled:0,
          ths_only:0,board_only:1,price_conflicts:0},
        limit_details:{'600001.SH':{name:'示例',source:'thszt',reason_source:'thszt',
          reason:'<img src=x>测试原因',opens:0,order_amount:5000000,seal_rate:0.5}},
        attribution:{grouped:2, direct:2, single:0, multiple:2, missing:0, outside:[]},
        themes:[{name:'机器人', core:'600001.SH', related_count:0, segments:[
          {name:'人形机器人', count:1, core:'600001.SH'},
          {name:'工业机器人', count:1, core:'600002.SH'}
        ], phase:'早期观察', direct:2, count:2, members}]
      }})};
  }
  if (url.endsWith('/sentiment/overview')) {
    return {ok:true, json:async () => ({selected:samples[0].selected,
      status:{latest:'20261221', complete:false}, trend:samples[0].history})};
  }
  const data = url.startsWith('/api/v1/sentiment')
    ? samples[Number(url.includes('?day='))]
    : {themes:[], items:[], health:{market:{reason:'rt_k_disabled_by_configuration'}},
       alerts:[], backtest:{entries:[]}};
  return {ok:true, json:async () => data};
};
const tick = () => new Promise(resolve => setTimeout(resolve, 50));
window.addEventListener('load', async () => {
  try {
    await tick();
    const radar = document.getElementById('marketRadar');
    if (!radar.offsetWidth || !radar.textContent.includes('最近采集失败') ||
        !radar.textContent.includes('每秒最多 9 次，无每日上限') ||
        radar.querySelector('img')) throw Error('radar state or escaping');
    radar.querySelector('summary').click();
    if (!radar.querySelector('li').offsetWidth) throw Error('radar expansion');
    const theme = radar.querySelector('[data-theme="机器人"]');
    theme.querySelector('button[data-branch="工业机器人"]').click();
    const shown = theme.querySelectorAll('li:not([hidden])');
    if (shown.length !== 1 || !shown[0].textContent.includes('600002.SH') ||
        !shown[0].textContent.includes('其他方向 光通信') ||
        !theme.textContent.includes('核心候选')) throw Error('segment filter');
    theme.querySelector('button[data-branch=""]').click();
    if (theme.querySelectorAll('li:not([hidden])').length !== 2 ||
        radar.scrollWidth > radar.clientWidth + 1) throw Error('segment reset or overflow');
    radar.querySelector('[data-theme="__vendor"] summary').click();
    if (!radar.textContent.includes('热度 0') || !radar.textContent.includes('HTTP 明文'))
      throw Error('source data');
    radar.querySelector('[data-theme="__heat"] summary').click();
    if (!radar.textContent.includes('#3 示例')) throw Error('heat feed');
    radar.querySelector('[data-theme="__limits"] summary').click();
    if (!radar.textContent.includes('开板 0 次') || !radar.textContent.includes('测试原因') ||
        !radar.textContent.includes('近一年封板率 50%')) throw Error('limit reason');
    const panel = document.getElementById('sentimentOverview');
    if (!panel.offsetWidth || !panel.textContent.includes('2026-12-18 收盘')
        || !panel.textContent.includes('2026-12-21 数据待补')
        || !panel.querySelector('svg')) throw Error('missing close summary');
    if (document.documentElement.scrollWidth > innerWidth + 1) throw Error('summary overflow');
    panel.querySelector('a').click();
    if (panel.offsetWidth) throw Error('duplicate summary');
    await tick();
    if (!document.querySelector('#sentiment .board-panel')?.textContent.includes('98.4%'))
      throw Error('board snapshot missing');
    if (!document.querySelector('#sm-live')?.textContent.includes('非 ST 涨停'))
      throw Error('intraday');
    const select = document.querySelector('#sm-day');
    if (select.options.length !== 3) throw Error('missing dates');
    select.selectedIndex = 2;
    select.dispatchEvent(new Event('change', {bubbles:true}));
    await tick();
    const heading = document.querySelector('#sentiment h3').textContent;
    if (document.querySelector('#sm-live')) throw Error('live data mixed into history');
    if (document.getElementById('sm-compare')) throw Error('minute data in history');
    if (!heading.includes('2026-12-17')) throw Error('date switch');
    document.querySelector('#sm-ladder summary').click();
    const row = document.querySelector('#sm-ladder tbody td');
    if (!row.offsetWidth || !row.textContent.includes('600001.SH')) throw Error('stock list');
    if (document.documentElement.scrollWidth > innerWidth + 1) throw Error('overflow');
    document.querySelector('[data-view=candidates]').click();
    await tick();
    if (!panel.offsetWidth || !panel.textContent.includes('2026-12-18 收盘'))
      throw Error('historical selection leaked');
    const tab = [...document.querySelectorAll('[data-view=sentiment]')]
      .find(el => el.tagName === 'BUTTON' && el.offsetWidth > 0);
    tab.click();
    await tick();
    if (!document.querySelector('#sm-day').offsetWidth) throw Error('navigation');
    document.body.dataset.check = 'passed';
  } catch (e) {
    document.body.dataset.check = String(e);
  }
});
</script>
"""


@unittest.skipUnless(CHROME, "Google Chrome unavailable")
class SentimentBrowserTests(unittest.TestCase):
    def test_mobile_and_desktop(self):
        rows = {"600001.SH": [10, 1, True]}
        stats, detail, *_ = measure("20261218", rows, {"600001.SH": 2}, {}, [])
        detail["quality"] = dict(coverage=100, st=150, suspended=5)
        history = [dict(stats, day="20261217", r=35), dict(stats, r=48, cycle="修复")]
        samples = [dict(selected=s, detail=detail, history=history, status={})
                   for s in reversed(history)]
        samples[0]["intraday"] = {"scqx": {"day": "20261221", "slot": "10:00", "up": 10,
                                              "down": 8, "state": "live", "limit_up": 0}}
        pair = dict(day="20261221", slot="10:00", raw="<img src=x>", local=42, kind="label")
        samples[0]["comparison"] = dict(state="tracking", days=1, window=20, latest=pair,
                                        paired=1, observed=1, same=0, opposite=0, flat=0,
                                        recent=[pair], daily=[], no_stamp=1, by_label=[])
        samples[0]["board"] = {"state": "live", "snapshot": {
            "day": "20261221", "slot": "10:00", "up": 1350, "down": 1030, "flat": 80,
            "accepted": 2460, "expected": 2500, "coverage": 98.4, "bounded": 2400,
            "finished": "2026-12-21T10:01:11+08:00",
        }}
        page = (STATIC / "index.html").read_text(encoding="utf-8")
        page = page.replace("/static/", STATIC.as_uri() + "/")
        script = SCRIPT.replace("__SAMPLES__", json.dumps(samples))
        page = page.replace("</head>", script + "</head>")
        for width in (390, 1280):
            with self.subTest(width=width), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "page.html"
                path.write_text(page, encoding="utf-8")
                result = subprocess.run(
                    [CHROME, "--headless", "--disable-gpu", "--disable-background-networking",
                     "--no-first-run", f"--user-data-dir={tmp}/profile",
                     f"--window-size={width},900", "--virtual-time-budget=1500",
                     "--dump-dom", path.as_uri()],
                    capture_output=True, text=True, timeout=30, check=True,
                )
                body = result.stdout.split("<body", 1)[-1][:160]
                self.assertIn('data-check="passed"', body)
