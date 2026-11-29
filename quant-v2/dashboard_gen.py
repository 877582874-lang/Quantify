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
  3. BTC spot 1m chart, trailing 12 h: price + EMA20 + EMA60 + volume
  4. footer: disk free, memory available
"""
import gzip, json, os, shutil, sqlite3, subprocess, time

BASE = "/opt/quant-system"
WEB_DIR = "/var/www/magacquant"
OUT = os.path.join(WEB_DIR, "index.html")
STATE_PATH = os.path.join(BASE, "logs", "dashboard-state.json")
MARKET_DB = os.path.join(BASE, "data", "market.db")
DERIVED_DB = os.path.join(BASE, "data", "derived.db")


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
    opener = gzip.open if path.endswith(".gz") else open
    n = 0
    with opener(path, "rt") as f:
        for _ in f:
            n += 1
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


# ---------- chart ----------

def ema_series(values, n):
    k = 2 / (n + 1)
    out, cur = [], None
    for v in values:
        cur = v if cur is None else v * k + cur * (1 - k)
        out.append(cur)
    return out


def chart_svg(rows):
    """rows: (open_ms, high, low, close, volume) ascending."""
    W, PH, VH, GAP, PAD = 880, 210, 54, 10, 6
    H = PH + GAP + VH + 2 * PAD
    closes = [r[3] for r in rows]
    e20, e60 = ema_series(closes, 20), ema_series(closes, 60)
    hi = max(r[1] for r in rows)
    lo = min(r[2] for r in rows)
    vmax = max(r[4] for r in rows) or 1
    n = len(rows)
    xs = lambda i: PAD + i * (W - 2 * PAD) / max(n - 1, 1)
    ys = lambda p: PAD + (hi - p) / (hi - lo) * PH

    def poly(vals, color, width=1.4):
        pts = " ".join(f"{xs(i):.1f},{ys(v):.1f}" for i, v in enumerate(vals))
        return (f'<polyline points="{pts}" fill="none" stroke="{color}" '
                f'stroke-width="{width}"/>')

    rects = []
    bw = max((W - 2 * PAD) / n * 0.8, 0.6)
    for i, r in enumerate(rows):
        h = r[4] / vmax * VH
        color = "#2f9e6e" if r[3] >= (rows[i - 1][3] if i else r[3]) else "#c0453e"
        rects.append(f'<rect x="{xs(i) - bw / 2:.1f}" y="{PAD + PH + GAP + VH - h:.1f}" '
                     f'width="{bw:.1f}" height="{h:.1f}" fill="{color}" opacity="0.55"/>')
    t0 = time.strftime("%H:%M", time.localtime(rows[0][0] / 1000))
    t1 = time.strftime("%H:%M", time.localtime(rows[-1][0] / 1000))
    return (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img">'
            + "".join(rects)
            + poly(vals=closes, color="#f0b90b", width=1.6)
            + poly(e20, "#4da3ff", 1.0) + poly(e60, "#c792ea", 1.0)
            + f'<text x="{PAD}" y="{PAD + 11}" fill="#5f7189" font-size="11">{hi:,.0f}</text>'
            + f'<text x="{PAD}" y="{PAD + PH - 2}" fill="#5f7189" font-size="11">{lo:,.0f}</text>'
            + f'<text x="{PAD}" y="{H - 1}" fill="#5f7189" font-size="11">{t0}</text>'
            + f'<text x="{W - PAD - 34}" y="{H - 1}" fill="#5f7189" font-size="11">{t1}</text>'
            + "</svg>")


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
    rows = mkt.execute(
        "SELECT open_time_utc, high, low, close, volume_base FROM klines"
        " WHERE exchange='binance' AND market_type='spot' AND interval='1m'"
        " AND open_time_utc >= ? ORDER BY open_time_utc", (nm - 12 * 3600_000,)).fetchall()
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

    # --- chart header numbers ---
    if rows:
        cur = rows[-1][3]
        chg = (cur / rows[0][3] - 1) * 100
        hi12 = max(r[1] for r in rows)
        lo12 = min(r[2] for r in rows)
        svg = chart_svg(rows)
    else:
        cur, chg, hi12, lo12, svg = 0, 0, 0, 0, "<p>暂无数据</p>"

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
<meta http-equiv="refresh" content="30">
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
svg {{ background:#10151d; border:1px solid #1d2635; border-radius:10px; }}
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
<div class="price">{cur:,.2f} <small>USD · BTC 现货 1m（Binance 源，双源校验入库）</small></div>
<div class="legend">12 小时 <span class="{'up' if chg >= 0 else 'down'}">{chg:+.2f}%</span>
 · 高 {hi12:,.2f} · 低 {lo12:,.2f}</div>
<div class="legend"><i style="color:#f0b90b">— 价格</i><i style="color:#4da3ff">— EMA20</i><i style="color:#c792ea">— EMA60</i>下方为成交量柱</div>
{svg}
<div class="foot">磁盘剩余 {free_gib:.1f} GiB · 内存可用 {mem_avail:.1f} GiB ·
页面生成于 {time.strftime("%Y-%m-%d %H:%M:%S")}（每分钟更新，本页 30 秒自动刷新）</div>
</div></body></html>"""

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
    print(f"[{time.strftime('%H:%M:%S')}] dashboard written: badge={'OK' if ok else problems} "
          f"trades_today={trades_today} snaps_today={snaps_today}")


if __name__ == "__main__":
    main()
