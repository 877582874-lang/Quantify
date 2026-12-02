#!/usr/bin/env python3
"""Quant system v2 - dashboard page generator (READ-ONLY).

Runs every minute (quant-dashboard.timer), renders a single static
HTML page to /var/www/magacquant/index.html. It only READS the
databases, archives, stats files and service states - it never
touches the five data services. Line counts of archive files are
cached by (path, size) in logs/dashboard-state.json so each minute's
run only counts files that actually changed.

Page (Cl's simplified spec, 2026-11-27 tone kept):
  1. one big status badge (collecting / abnormal) + series count
  2. five status rows: klines / trades / books / aggregator / janitor,
     each with status, latest-data time or last result, today's volume
  3. BTC spot 1m INTERACTIVE chart (TradingView Lightweight Charts
     v4.2.0, library hosted locally under /assets/): price line +
     EMA20 + EMA60 + volume bars; hover / tap / drag shows a
     crosshair + tooltip (time, OHLC, change %, EMA20, EMA60,
     volume). Timeframe switcher 1m / 30m / 4h / 1d (30m aggregated
     from stored 1m bars, 1d aggregated from stored 4h bars by
     Beijing day); mouse wheel and pinch zoom the visible range,
     drag pans. The chosen timeframe and visible range survive the
     page's 30 s auto-refresh via sessionStorage.
  4. footer: disk free, memory available

Chart timestamps are shifted +8h and rendered as UTC so the axis
reads Beijing wall time; aggregation buckets are aligned in that
same shifted space (so 1d bars split at Beijing midnight).
"""
import gzip, json, os, shutil, sqlite3, subprocess, time

BASE = "/opt/quant-system"
WEB_DIR = "/var/www/magacquant"
OUT = os.path.join(WEB_DIR, "index.html")
STATE_PATH = os.path.join(BASE, "logs", "dashboard-state.json")
MARKET_DB = os.path.join(BASE, "data", "market.db")
DERIVED_DB = os.path.join(BASE, "data", "derived.db")
CST_SHIFT_S = 8 * 3600


def now_ms():
    return int(time.time() * 1000)


def fmt_t(ms):
    return time.strftime("%H:%M:%S", time.localtime(ms / 1000))


def ro_db(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def is_active(unit):
    r = subprocess.run(["systemctl", "is-active", unit],
                       capture_output=True, text=True)
    return r.stdout.strip() == "active"


# ---------- cached archive line counting ----------

def load_state():
    try:
        return json.load(open(STATE_PATH))
    except Exception:
        return {"counts": {}}


def count_lines_cached(state, path):
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    ent = state["counts"].get(path)
    if ent and ent[0] == size:
        return ent[1]
    try:
        # sniff the magic bytes instead of trusting the suffix: during
        # an archive rotation a file can be mid-compression, and one
        # bad file must never crash the whole page generation
        with open(path, "rb") as bf:
            is_gz = bf.read(2) == b"\x1f\x8b"
        opener = gzip.open if is_gz else open
        n = 0
        with opener(path, "rt", errors="replace") as f:
            for _ in f:
                n += 1
    except Exception:
        return ent[1] if ent else 0
    state["counts"][path] = [size, n]
    return n


def count_tree_today(state, root, today):
    total = 0
    if not os.path.isdir(root):
        return 0
    for ex in os.listdir(root):
        for mk in os.listdir(os.path.join(root, ex)):
            d = os.path.join(root, ex, mk, today)
            if not os.path.isdir(d):
                continue
            for fn in os.listdir(d):
                if ".jsonl" in fn:
                    total += count_lines_cached(state, os.path.join(d, fn))
    return total


def count_quarantine_today(state, today):
    root = os.path.join(BASE, "data", "quarantine", "trades")
    total = 0
    if os.path.isdir(root):
        for stream in os.listdir(root):
            p = os.path.join(root, stream, today + ".jsonl")
            if os.path.exists(p):
                total += count_lines_cached(state, p)
    return total


# ---------- chart data ----------

def ema_series(values, n):
    k = 2 / (n + 1)
    out, cur = [], None
    for v in values:
        cur = v if cur is None else v * k + cur * (1 - k)
        out.append(cur)
    return out


def aggregate(rows, span_s):
    """Aggregate ascending (open_ms, o, h, l, c, v) rows into span_s
    buckets aligned in display (Beijing) time."""
    out, cur_key, cur = [], None, None
    for ms, o, h, l, c, v in rows:
        dt = ms // 1000 + CST_SHIFT_S
        key = dt - dt % span_s
        if key != cur_key:
            if cur is not None:
                out.append(cur)
            cur_key = key
            cur = [key, o, h, l, c, v]
        else:
            cur[2] = max(cur[2], h)
            cur[3] = min(cur[3], l)
            cur[4] = c
            cur[5] += v
    if cur is not None:
        out.append(cur)
    return out


def bars_json(agg_rows):
    """agg_rows: (display_t_s, o, h, l, c, v) ascending -> JSON list."""
    closes = [r[4] for r in agg_rows]
    e20, e60 = ema_series(closes, 20), ema_series(closes, 60)
    bars = []
    for i, r in enumerate(agg_rows):
        o, c = r[1], r[4]
        bars.append({
            "t": r[0],
            "o": round(o, 2), "h": round(r[2], 2), "l": round(r[3], 2),
            "c": round(c, 2), "v": round(r[5], 3),
            "e20": round(e20[i], 2), "e60": round(e60[i], 2),
            "chg": round((c / o - 1) * 100, 2) if o else 0.0,
        })
    return bars


CHART_JS = """
const DATA = /*__DATA__*/;
let curTF = '1m';
let byTime = new Map();
const el = document.getElementById('chart');
const tip = document.getElementById('tip');
const chart = LightweightCharts.createChart(el, {
  width: el.clientWidth, height: 300,
  layout: { background: { color: '#10151d' }, textColor: '#9fb0c3', fontSize: 11 },
  grid: { vertLines: { color: '#1a2230' }, horzLines: { color: '#1a2230' } },
  crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  rightPriceScale: { borderColor: '#1d2635' },
  timeScale: { borderColor: '#1d2635', timeVisible: true, secondsVisible: false },
  handleScroll: { mouseWheel: false, pressedMouseMove: true,
                  horzTouchDrag: true, vertTouchDrag: false },
  handleScale: { mouseWheel: true, pinch: true,
                 axisPressedMouseMove: { time: true, price: false } },
});
const price = chart.addLineSeries({ color: '#f0b90b', lineWidth: 2,
  priceLineVisible: false });
const e20s = chart.addLineSeries({ color: '#4da3ff', lineWidth: 1,
  priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
const e60s = chart.addLineSeries({ color: '#c792ea', lineWidth: 1,
  priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
const vol = chart.addHistogramSeries({ priceScaleId: 'vol',
  priceFormat: { type: 'volume' }, priceLineVisible: false, lastValueVisible: false });
chart.priceScale('vol').applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });
chart.priceScale('right').applyOptions({ scaleMargins: { top: 0.04, bottom: 0.2 } });
function setTF(tf, keepRange) {
  curTF = tf;
  const bars = DATA[tf] || [];
  byTime = new Map(bars.map(b => [b.t, b]));
  price.setData(bars.map(b => ({ time: b.t, value: b.c })));
  e20s.setData(bars.map(b => ({ time: b.t, value: b.e20 })));
  e60s.setData(bars.map(b => ({ time: b.t, value: b.e60 })));
  vol.setData(bars.map(b => ({ time: b.t, value: b.v,
    color: b.c >= b.o ? 'rgba(47,158,110,0.55)' : 'rgba(192,69,62,0.55)' })));
  document.querySelectorAll('.tfbtn').forEach(b =>
    b.classList.toggle('active', b.dataset.tf === tf));
  tip.style.display = 'none';
  if (!keepRange) chart.timeScale().fitContent();
  try { sessionStorage.setItem('dash_tf', tf); } catch (e) {}
}
document.querySelectorAll('.tfbtn').forEach(b =>
  b.addEventListener('click', () => setTF(b.dataset.tf, false)));
const fmt = (n, d) => n.toLocaleString('en-US',
  { minimumFractionDigits: d, maximumFractionDigits: d });
function timeStr(t) {
  const d = new Date(t * 1000), p = n => String(n).padStart(2, '0');
  return (d.getUTCMonth() + 1) + '-' + d.getUTCDate() + ' ' +
         p(d.getUTCHours()) + ':' + p(d.getUTCMinutes());
}
chart.subscribeCrosshairMove(param => {
  if (!param.point || !param.time || !byTime.has(param.time)) {
    tip.style.display = 'none'; return;
  }
  const b = byTime.get(param.time);
  const cls = b.chg >= 0 ? 'up' : 'down';
  tip.innerHTML = '<b>' + timeStr(b.t) + '</b><br>' +
    '开 ' + fmt(b.o, 2) + ' · 高 ' + fmt(b.h, 2) + '<br>' +
    '低 ' + fmt(b.l, 2) + ' · 收 ' + fmt(b.c, 2) + '<br>' +
    '涨跌 <span class="' + cls + '">' + (b.chg >= 0 ? '+' : '') +
    b.chg.toFixed(2) + '%</span><br>' +
    'EMA20 ' + fmt(b.e20, 2) + ' · EMA60 ' + fmt(b.e60, 2) + '<br>' +
    '量 ' + fmt(b.v, 3) + ' BTC';
  tip.style.display = 'block';
  const W = el.clientWidth, TW = 182, TH = 122;
  let x = param.point.x + 14, y = param.point.y - TH - 14;
  if (x + TW > W) x = param.point.x - TW - 14;
  if (y < 0) y = param.point.y + 20;
  x = Math.max(2, Math.min(x, W - TW - 2));
  y = Math.max(2, Math.min(y, 300 - TH - 2));
  tip.style.left = x + 'px'; tip.style.top = y + 'px';
});
/* restore timeframe + visible range across the 30 s page refresh */
let savedTF = '1m', savedRange = null;
try {
  savedTF = sessionStorage.getItem('dash_tf') || '1m';
  const r = sessionStorage.getItem('dash_range');
  if (r) savedRange = JSON.parse(r);
} catch (e) {}
if (!DATA[savedTF]) savedTF = '1m';
setTF(savedTF, !!savedRange);
if (savedRange) {
  try { chart.timeScale().setVisibleLogicalRange(savedRange); } catch (e) {}
}
chart.timeScale().subscribeVisibleLogicalRangeChange(r => {
  try { if (r) sessionStorage.setItem('dash_range', JSON.stringify(r)); }
  catch (e) {}
});
window.addEventListener('resize', () =>
  chart.applyOptions({ width: el.clientWidth }));
"""


STRAT_JS = """
function escS(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function p2S(n){return n.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});}
function tmS(ms){const d=new Date(ms),p=n=>String(n).padStart(2,'0');
  return p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes());}
function renderStrat(st){
  const el=document.getElementById('strat'); if(!el) return;
  const hist=st.history||[];
  const realized=hist.reduce((a,t)=>a+(t.pnl||0),0);
  const wins=hist.filter(t=>(t.pnl||0)>0).length;
  const fresh=Date.now()-(st.updated_ms||0)<60000;
  const status=(st.running&&fresh)?'运行中':'未运行';
  const sc=(status==='运行中')?'#3fb96f':'#ff6b6b';
  let cur;
  const lots=st.lots_view||[];
  if(lots.length){
    const tot=st.total_upl||0; const tcls=tot>=0?'up':'down';
    const lines=lots.map(L=>{const d=L.side==='long'?'做多':'做空';
      const cls=L.upl>=0?'up':'down';
      return d+' '+L.contracts+' 张 · 开 '+p2S(L.entry_px)+' · 现 '+p2S(L.mark_px)+
        ' · <span class="'+cls+'">'+(L.upl>=0?'+':'')+L.upl.toFixed(2)+'（'+
        (L.roe_pct>=0?'+':'')+L.roe_pct.toFixed(1)+'%）</span>';}).join('<br>');
    cur='当前持仓 '+lots.length+' 笔 · 合计浮盈亏 <span class="'+tcls+'"><b>'+
      (tot>=0?'+':'')+tot.toFixed(2)+' USDT</b></span><br>'+lines;
  } else cur='当前空仓 · 等待三连单边信号';
  let rows='';
  hist.slice(0,6).forEach(t=>{const d=t.side==='long'?'做多':'做空';
    const cls=t.pnl>=0?'up':'down';
    rows+='<tr><td>'+tmS(t.exit_ms)+'</td><td>'+d+'</td><td class="r">'+
      p2S(t.entry_px)+' → '+p2S(t.exit_px)+'</td><td class="r"><span class="'+
      cls+'">'+(t.pnl>=0?'+':'')+t.pnl.toFixed(2)+'</span></td><td class="r">'+
      escS(t.reason||'')+'</td></tr>';});
  if(rows) rows='<table><tr><th>平仓时间</th><th>方向</th><th class="r">开仓 → 平仓</th><th class="r">盈亏 USDT</th><th class="r">原因</th></tr>'+rows+'</table>';
  const err=st.last_error?'<div class="legend" style="color:#ff6b6b">最近错误：'+escS(st.last_error)+'</div>':'';
  const rcls=realized>=0?'up':'down';
  const upd=new Date(st.updated_ms||Date.now()),pp=n=>String(n).padStart(2,'0');
  el.innerHTML='<div class="price" style="font-size:22px">模拟盘测试策略 '+
    '<small style="color:'+sc+'">● '+status+'</small> '+
    '<small> · 三连 1m 单边反向 · 100x · 每笔 100U · 可多仓（无上限）· 止盈 +20% · 止损 −50% · 数据 '+
    pp(upd.getHours())+':'+pp(upd.getMinutes())+':'+pp(upd.getSeconds())+'</small></div>'+
    '<div class="legend" style="font-size:13px; color:#e8ecf1">'+cur+'</div>'+
    '<div class="legend">已实现累计 <span class="'+rcls+'">'+
    (realized>=0?'+':'')+realized.toFixed(2)+' USDT</span> · 已平 '+hist.length+
    ' 笔 · 胜 '+wins+' 笔</div>'+rows+err;
}
function pollStrat(){fetch('/strategy.json?t='+Date.now())
  .then(r=>r.json()).then(renderStrat).catch(()=>{});}
setInterval(pollStrat,5000); setTimeout(pollStrat,1500);
"""


# ---------- main ----------

def main():
    state = load_state()
    today = time.strftime("%Y-%m-%d", time.gmtime())  # archives are UTC-dated
    nm = now_ms()
    problems = []

    # --- klines ---
    mkt = ro_db(MARKET_DB)
    series = mkt.execute("SELECT COUNT(*) FROM (SELECT DISTINCT exchange, market_type,"
                         " symbol, interval FROM klines)").fetchone()[0]
    k_total, k_max = mkt.execute(
        "SELECT COUNT(*), MAX(open_time_utc) FROM klines").fetchone()
    last_cycle = mkt.execute(
        "SELECT value FROM collector_meta WHERE key='last_cycle'").fetchone()
    cycle_age = (nm - int(last_cycle[0])) / 1000 if last_cycle else 9999
    anomalies_total = mkt.execute("SELECT COUNT(*) FROM anomalies").fetchone()[0]
    rows_1m_12h = mkt.execute(
        "SELECT open_time_utc, open, high, low, close, volume_base FROM klines"
        " WHERE exchange='binance' AND market_type='spot' AND interval='1m'"
        " AND open_time_utc >= ? ORDER BY open_time_utc", (nm - 12 * 3600_000,)).fetchall()
    rows_1m_all = mkt.execute(
        "SELECT open_time_utc, open, high, low, close, volume_base FROM klines"
        " WHERE exchange='binance' AND market_type='spot' AND interval='1m'"
        " ORDER BY open_time_utc").fetchall()
    rows_4h = mkt.execute(
        "SELECT open_time_utc, open, high, low, close, volume_base FROM klines"
        " WHERE exchange='binance' AND market_type='spot' AND interval='4h'"
        " ORDER BY open_time_utc").fetchall()
    mkt.close()
    k_active = is_active("quant-collector")
    if not k_active or cycle_age > 180:
        problems.append("K线采集")

    # --- trades ---
    t_active = is_active("quant-trades")
    try:
        ts_stats = json.load(open(os.path.join(BASE, "logs", "trades-stats.json")))
        t_age = (nm - ts_stats["ts"]) / 1000
        t_written = sum(s["written"] for s in ts_stats["streams"].values())
    except Exception:
        t_age, t_written = 9999, 0
    trades_today = count_tree_today(state, os.path.join(BASE, "data", "trades"), today)
    quar_today = count_quarantine_today(state, today)
    if not t_active or t_age > 180:
        problems.append("逐笔成交")

    # --- books ---
    b_active = is_active("quant-books")
    try:
        bk_stats = json.load(open(os.path.join(BASE, "logs", "books-stats.json")))
        b_age = (nm - bk_stats["ts"]) / 1000
        b_synced = all(s["synced"] for s in bk_stats["streams"].values())
        b_snaps_run = sum(s["snapshots"] for s in bk_stats["streams"].values())
    except Exception:
        b_age, b_synced, b_snaps_run = 9999, False, 0
    snaps_today = count_tree_today(state, os.path.join(BASE, "data", "books"), today)
    if not b_active or b_age > 180 or not b_synced:
        problems.append("订单簿")

    # --- aggregator ---
    a_active = is_active("quant-aggregator")
    try:
        der = ro_db(DERIVED_DB)
        al_max = der.execute("SELECT MAX(open_ms) FROM aligned_1m").fetchone()[0]
        der.close()
    except Exception:
        al_max = None
    if not a_active:
        problems.append("聚合")

    # --- janitor ---
    j_active = is_active("quant-janitor.timer")
    janitor_last = "暂无记录"
    try:
        lines = [l for l in open(os.path.join(BASE, "logs", "janitor.log"))
                 if "DISK_REPORT" in l or "ALARM" in l]
        if lines:
            janitor_last = lines[-1].strip()
    except Exception:
        pass
    if not j_active:
        problems.append("管家")

    # --- demo strategy (state file written by quant-strategy) ---
    strat_html = ""
    try:
        strat = json.load(open(os.path.join(BASE, "logs", "strategy-state.json")))
        s_fresh = nm - strat.get("updated_ms", 0) < 60_000
        hist = strat.get("history", [])
        realized = sum(t.get("pnl", 0) for t in hist)
        wins = sum(1 for t in hist if t.get("pnl", 0) > 0)
        status = "运行中" if (strat.get("running") and s_fresh) else "未运行"
        status_color = "#3fb96f" if status == "运行中" else "#ff6b6b"
        lots = strat.get("lots_view") or []
        if lots:
            tot = strat.get("total_upl", 0)
            t_cls = "up" if tot >= 0 else "down"
            lot_lines = []
            for L in lots:
                d = "做多" if L["side"] == "long" else "做空"
                cls = "up" if L["upl"] >= 0 else "down"
                lot_lines.append(
                    f'{d} {L["contracts"]:g} 张 · 开 {L["entry_px"]:,.1f} · '
                    f'现 {L["mark_px"]:,.1f} · <span class="{cls}">'
                    f'{L["upl"]:+.2f}（{L["roe_pct"]:+.1f}%）</span>')
            cur_line = (f'当前持仓 {len(lots)} 笔 · 合计浮盈亏 '
                        f'<span class="{t_cls}"><b>{tot:+.2f} USDT</b></span><br>'
                        + "<br>".join(lot_lines))
        else:
            cur_line = "当前空仓 · 等待三连单边信号"
        rows_html = ""
        for t in hist[:6]:
            d = "做多" if t["side"] == "long" else "做空"
            pnl = t.get("pnl", 0)
            cls = "up" if pnl >= 0 else "down"
            when = time.strftime("%m-%d %H:%M", time.localtime(t["exit_ms"] / 1000))
            rows_html += (f'<tr><td>{when}</td><td>{d}</td>'
                          f'<td class="r">{t["entry_px"]:,.1f} → {t["exit_px"]:,.1f}</td>'
                          f'<td class="r"><span class="{cls}">{pnl:+.2f}</span></td>'
                          f'<td class="r">{t.get("reason", "")}</td></tr>')
        if rows_html:
            rows_html = ('<table><tr><th>平仓时间</th><th>方向</th>'
                         '<th class="r">开仓 → 平仓</th><th class="r">盈亏 USDT</th>'
                         f'<th class="r">原因</th></tr>{rows_html}</table>')
        err_line = ""
        if strat.get("last_error"):
            err_line = (f'<div class="legend" style="color:#ff6b6b">最近错误：'
                        f'{strat["last_error"]}</div>')
        r_cls = "up" if realized >= 0 else "down"
        strat_html = f"""
<div class="price" style="font-size:22px">模拟盘测试策略
<small style="color:{status_color}">● {status}</small>
<small> · 三连 1m 单边反向 · 100x · 每笔 100U · 可多仓（无上限）· 止盈 +20% · 止损 −50%</small></div>
<div class="legend" style="font-size:13px; color:#e8ecf1">{cur_line}</div>
<div class="legend">已实现累计 <span class="{r_cls}">{realized:+.2f} USDT</span>
 · 已平 {len(hist)} 笔 · 胜 {wins} 笔</div>
{rows_html}{err_line}"""
    except Exception:
        strat_html = ""

    # --- chart data: four timeframes ---
    tf_data = {
        "1m": bars_json([(r[0] // 1000 + CST_SHIFT_S, r[1], r[2], r[3], r[4], r[5])
                         for r in rows_1m_12h]),
        "30m": bars_json(aggregate(rows_1m_all, 1800)),
        "4h": bars_json([(r[0] // 1000 + CST_SHIFT_S, r[1], r[2], r[3], r[4], r[5])
                         for r in rows_4h]),
        "1d": bars_json(aggregate(rows_4h, 86400)),
    }
    data_js = json.dumps(tf_data)

    # --- chart header numbers (from the 1m window) ---
    if rows_1m_12h:
        cur = rows_1m_12h[-1][4]
        chg12 = (cur / rows_1m_12h[0][4] - 1) * 100
        hi12 = max(r[2] for r in rows_1m_12h)
        lo12 = min(r[3] for r in rows_1m_12h)
    else:
        cur, chg12, hi12, lo12 = 0, 0, 0, 0

    # --- host ---
    free_gib = shutil.disk_usage("/").free / 1024**3
    mem_avail = 0
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable"):
            mem_avail = int(line.split()[1]) / 1024**2
            break

    ok = not problems
    badge = ("正在收集" if ok else "异常：" + "、".join(problems))
    badge_color = "#3fb96f" if ok else "#ff6b6b"

    def dot(good):
        return f'<span class="dot" style="background:{"#3fb96f" if good else "#ff6b6b"}"></span>'

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>量化数据面板</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin:0; font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
  background:#0b0e13; color:#e8ecf1; }}
.wrap {{ max-width:760px; margin:0 auto; padding:26px 18px 34px; }}
.badge {{ font-size:30px; font-weight:700; }}
.badge small {{ font-size:14px; color:#9fb0c3; font-weight:500; }}
table {{ width:100%; border-collapse:collapse; margin:18px 0 6px; font-size:14px; }}
td, th {{ text-align:left; padding:9px 6px; border-bottom:1px solid #1d2635;
  font-variant-numeric:tabular-nums; }}
th {{ color:#5f7189; font-weight:500; font-size:12px; }}
td.r, th.r {{ text-align:right; }}
.dot {{ display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:7px; }}
.price {{ font-size:34px; font-weight:700; font-variant-numeric:tabular-nums; margin-top:20px; }}
.price small {{ font-size:14px; color:#9fb0c3; font-weight:500; }}
.up {{ color:#3fb96f; }} .down {{ color:#ff6b6b; }}
.legend {{ font-size:12px; color:#5f7189; margin:4px 0 2px; }}
.legend i {{ font-style:normal; margin-right:12px; }}
.foot {{ margin-top:18px; font-size:12px; color:#5f7189; }}
.tfrow {{ margin:10px 0 6px; }}
.tfbtn {{ background:#161c26; color:#9fb0c3; border:1px solid #2b3a52;
  border-radius:999px; padding:5px 16px; font-size:13px; margin-right:8px;
  cursor:pointer; }}
.tfbtn.active {{ background:#f0b90b; color:#111; border-color:#f0b90b;
  font-weight:600; }}
.chart-wrap {{ position:relative; }}
#chart {{ height:300px; background:#10151d; border:1px solid #1d2635;
  border-radius:10px; overflow:hidden; }}
#tip {{ position:absolute; display:none; width:182px; box-sizing:border-box;
  padding:8px 10px; background:rgba(18,24,34,0.96); border:1px solid #2b3a52;
  border-radius:8px; font-size:12px; line-height:1.55; color:#e8ecf1;
  pointer-events:none; z-index:10; font-variant-numeric:tabular-nums; }}
</style></head><body><div class="wrap">
<div class="badge" style="color:{badge_color}">{badge}
<small> · K线 {series} 个序列 · 最新 {fmt_t(k_max + 60_000) if k_max else "—"}</small></div>
<table>
<tr><th>数据线</th><th>状态</th><th class="r">最新数据 / 最近结果</th><th class="r">今日量</th></tr>
<tr><td>K线采集</td><td>{dot(k_active and cycle_age <= 180)}{"正常" if k_active and cycle_age <= 180 else "异常"}</td>
<td class="r">轮询 {fmt_t(int(last_cycle[0])) if last_cycle else "—"} · 库内 {k_total:,} 根 · 隔离 {anomalies_total}</td>
<td class="r">—</td></tr>
<tr><td>逐笔成交</td><td>{dot(t_active and t_age <= 180)}{"正常" if t_active and t_age <= 180 else "异常"}</td>
<td class="r">统计 {fmt_t(ts_stats["ts"]) if t_age < 9999 else "—"} · 本次运行写入 {t_written:,}</td>
<td class="r">{trades_today:,} 笔 · 隔离 {quar_today}</td></tr>
<tr><td>订单簿 / 快照</td><td>{dot(b_active and b_synced and b_age <= 180)}{"正常 · 四路已同步" if b_active and b_synced else "异常"}</td>
<td class="r">统计 {fmt_t(bk_stats["ts"]) if b_age < 9999 else "—"} · 本次运行 {b_snaps_run:,} 张</td>
<td class="r">{snaps_today:,} 张</td></tr>
<tr><td>聚合</td><td>{dot(a_active)}{"正常" if a_active else "异常"}</td>
<td class="r">对齐表最新 {fmt_t(al_max) if al_max else "—"}</td><td class="r">—</td></tr>
<tr><td>磁盘管家</td><td>{dot(j_active)}{"定时器在岗" if j_active else "异常"}</td>
<td class="r" colspan="2" style="font-size:12px">{janitor_last}</td></tr>
</table>
<div id="strat">{strat_html}</div>
<div class="price">{cur:,.2f} <small>USD · BTC 现货（Binance 源，双源校验入库）</small></div>
<div class="legend">近 12 小时 <span class="{'up' if chg12 >= 0 else 'down'}">{chg12:+.2f}%</span>
 · 高 {hi12:,.2f} · 低 {lo12:,.2f}</div>
<div class="legend"><i style="color:#f0b90b">— 价格</i><i style="color:#4da3ff">— EMA20</i><i style="color:#c792ea">— EMA60</i>下方为成交量柱 · 悬停 / 点按 / 拖动看详情 · 滚轮 / 双指缩放 · 拖动平移</div>
<div class="tfrow"><button class="tfbtn active" data-tf="1m">1分</button><button class="tfbtn" data-tf="30m">30分</button><button class="tfbtn" data-tf="4h">4小时</button><button class="tfbtn" data-tf="1d">1天</button></div>
<div class="chart-wrap"><div id="chart"></div><div id="tip"></div></div>
<div class="foot">磁盘剩余 {free_gib:.1f} GiB · 内存可用 {mem_avail:.1f} GiB ·
页面生成于 {time.strftime("%Y-%m-%d %H:%M:%S")}（每分钟更新；策略区每 5 秒实时刷新，整页 60 秒刷新；图表时段与缩放范围在刷新后保留）</div>
</div>
<script src="/assets/lightweight-charts.js"></script>
<script>/*__CHART_JS__*/</script>
<script>/*__STRAT_JS__*/</script>
</body></html>"""

    html = html.replace("/*__CHART_JS__*/", CHART_JS.replace("/*__DATA__*/", data_js))
    html = html.replace("/*__STRAT_JS__*/", STRAT_JS)

    os.makedirs(WEB_DIR, exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        f.write(html)
    os.replace(tmp, OUT)
    # prune stale cache entries (rotated-away files)
    state["counts"] = {p: e for p, e in state["counts"].items() if os.path.exists(p)}
    with open(STATE_PATH + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(STATE_PATH + ".tmp", STATE_PATH)
    counts = {k: len(v) for k, v in tf_data.items()}
    print(f"[{time.strftime('%H:%M:%S')}] dashboard written: badge={'OK' if ok else problems} "
          f"trades_today={trades_today} snaps_today={snaps_today} tf_bars={counts}")


if __name__ == "__main__":
    main()
