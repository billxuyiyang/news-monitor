"""
盘面数据 + 消息反应分析

核心思路（为了不"乱归因"）：
1. 用消息发布前 60 分钟的 1 分钟K线，算出这只股票平时每分钟的正常波动幅度，以及它跟大盘的联动程度 (beta)。
2. 消息发布后 N 分钟的涨跌，先扣掉"大盘带来的部分"，剩下的才是"超额涨跌"。
3. 超额涨跌除以正常波动 → z 值。z 越大，越不像是随机波动。
4. 同时检查：消息发布前是否已经在动（提前泄露 / 另有原因）、成交量有没有放大、同时段有没有其他消息。
只有几个条件同时满足，才判为"明显反应"。这仍然是统计上的相关，不是严格的因果证明。
"""
import json
import math
import time
import urllib.parse
import urllib.request
import datetime as dt
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
_cache = {}


def _get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_bars(symbol, cache_sec=20):
    """当天 1 分钟K线（含盘前盘后）。返回 (bars, meta)，bars = [(时间戳, 收盘价, 成交量)]"""
    hit = _cache.get(symbol)
    if hit and time.time() - hit[0] < cache_sec:
        return hit[1]
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
           f"?interval=1m&range=1d&includePrePost=true")
    res = _get_json(url)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = [(t, c, v or 0) for t, c, v in zip(res.get("timestamp") or [], q["close"], q["volume"]) if c]
    out = (bars, res.get("meta", {}))
    _cache[symbol] = (time.time(), out)
    return out


def lookup_name(symbol):
    """用 Yahoo 搜索拿公司名，给新闻关键词匹配用"""
    try:
        d = _get_json("https://query2.finance.yahoo.com/v1/finance/search?"
                      + urllib.parse.urlencode({"q": symbol, "quotesCount": 1, "newsCount": 0}))
        q = d["quotes"][0]
        name = q.get("shortname") or q.get("longname") or symbol
        for suffix in [" Corporation", " Corp.", " Corp", " Inc.", " Inc", ",", " Holdings", " Ltd.", " plc"]:
            name = name.replace(suffix, "")
        return name.strip()
    except Exception:
        return None


def session_of(ts):
    t = dt.datetime.fromtimestamp(ts, ET)
    hm = t.hour * 60 + t.minute
    if 570 <= hm < 960:
        return "盘中"
    if 240 <= hm < 570:
        return "盘前"
    if 960 <= hm < 1200:
        return "盘后"
    return "休市"


def _std(xs):
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def measure(symbol, t0, minutes, bench="SPY"):
    """
    计算 symbol 在 t0 之后 minutes 分钟内相对 bench 的反应。
    symbol == bench 时只算自身涨跌（用于宏观消息）。
    返回 dict，数据不足时返回 None。
    """
    s_bars, _ = fetch_bars(symbol)
    s = {t: (c, v) for t, c, v in s_bars}
    if symbol == bench:
        m = {t: c for t, c, _ in s_bars}
    else:
        m = {t: c for t, c, _ in fetch_bars(bench)[0]}
    ts = sorted(t for t in s if t in m)
    if len(ts) < 25:
        return None

    i0 = max((i for i, t in enumerate(ts) if t <= t0), default=None)
    if i0 is None or i0 < 20:
        return None
    end_t = t0 + minutes * 60
    post_idx = [i for i in range(i0 + 1, len(ts)) if ts[i] <= end_t]
    if not post_idx:
        return None
    i1 = post_idx[-1]
    if ts[i0 + 1] - ts[i0] > 15 * 60:  # 消息后很久才有成交，数据不可靠
        return None

    def r(series, i):
        return math.log(series(ts[i]) / series(ts[i - 1]))

    sc = lambda t: s[t][0]
    mc = lambda t: m[t]
    pre = range(max(1, i0 - 60), i0 + 1)
    rs = [r(sc, i) for i in pre]
    rm = [r(mc, i) for i in pre]

    if symbol == bench:
        beta = 0.0
    else:
        var_m = _std(rm) ** 2
        cov = (sum((a - sum(rs) / len(rs)) * (b - sum(rm) / len(rm)) for a, b in zip(rs, rm)) / (len(rs) - 1)
               if len(rs) > 1 else 0)
        beta = min(3.0, max(0.0, cov / var_m)) if var_m > 0 else 1.0

    abn_pre = [a - beta * b for a, b in zip(rs, rm)]
    sigma = max(_std(abn_pre), 1e-4)

    abn = lambda i: r(sc, i) - beta * r(mc, i)
    n_post = i1 - i0
    post_abn = sum(abn(i) for i in range(i0 + 1, i1 + 1))
    pre5 = [abn(i) for i in range(max(1, i0 - 4), i0 + 1)]
    pre_abn = sum(pre5)

    vol_pre = [s[ts[i]][1] for i in pre if s[ts[i]][1] > 0]
    vol_post = [s[ts[i]][1] for i in range(i0 + 1, i1 + 1)]
    vol_ratio = (sum(vol_post) / len(vol_post)) / (sum(vol_pre) / len(vol_pre)) if vol_pre and vol_post else None

    return {
        "symbol": symbol, "bench": bench, "minutes_actual": round((ts[i1] - ts[i0]) / 60),
        "price0": sc(ts[i0]), "price1": sc(ts[i1]),
        "ret": sc(ts[i1]) / sc(ts[i0]) - 1,
        "bench_ret": mc(ts[i1]) / mc(ts[i0]) - 1,
        "abn_ret": math.exp(post_abn) - 1,
        "z": post_abn / (sigma * math.sqrt(n_post)),
        "pre_z": pre_abn / (sigma * math.sqrt(len(pre5))),
        "beta": beta, "vol_ratio": vol_ratio, "session": session_of(ts[i0]),
    }


def yield_change_bp(t0, minutes):
    """10年期美债收益率变化（基点）"""
    try:
        bars, _ = fetch_bars("^TNX")
        before = [c for t, c, _ in bars if t <= t0]
        after = [c for t, c, _ in bars if t0 < t <= t0 + minutes * 60]
        if before and after:
            return (after[-1] - before[-1]) * 100
    except Exception:
        pass
    return None


def verdict(rx, ai_direction=None, other_news=0, is_macro=False):
    """把统计结果翻译成一句结论。门槛偏严格，宁可说"不确定"也不乱归因。"""
    z, pre_z, vr = rx["z"], rx["pre_z"], rx["vol_ratio"] or 0
    notes = []
    if rx["session"] in ("盘前", "盘后"):
        notes.append(f"{rx['session']}成交稀少，波动参考价值较低")
    if other_news:
        notes.append(f"同一时段还有 {other_news} 条相关消息，无法单独归因于这一条")

    follows_market = (not is_macro and abs(rx["ret"]) > 0.003
                      and abs(rx["abn_ret"]) < abs(rx["ret"]) / 2 and rx["ret"] * rx["bench_ret"] > 0)
    if abs(pre_z) >= 2.5 and abs(pre_z) >= abs(z):
        head = "⚠️ 消息发布前已经异动：可能是消息提前流出、其他渠道先发，或者另有原因"
    elif abs(z) >= 3 and vr >= 1.8 and not follows_market:
        head = "✅ 明显反应：涨跌幅超出正常波动，且成交量放大，大概率与这条消息有关"
    elif follows_market:
        head = "⚪ 股价变动主要是跟着大盘走，与这条消息关系不大"
    elif abs(z) >= 2:
        head = "🟡 有一定反应，但不够显著，也可能是正常波动"
    else:
        head = "⚪ 没有明显反应：市场暂时没有为这条消息定价"
    if is_macro is False and abs(z) >= 3 and vr < 1.8:
        notes.append("涨跌明显但成交量没有放大，可信度打折")

    if ai_direction in ("利多", "利空") and abs(z) >= 2:
        moved_up = (rx["ret"] if is_macro else rx["abn_ret"]) > 0
        if (ai_direction == "利多") != moved_up:
            notes.append(f"实际走势与 AI 判断的「{ai_direction}」相反，以盘面为准")
    return head, notes


def pct(x):
    return "--" if x is None else f"{x * 100:+.2f}%"


def day_summary(symbol):
    """当日涨跌 + 盘后涨跌（收盘汇总用）"""
    try:
        bars, meta = fetch_bars(symbol, cache_sec=0)
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        close = meta.get("regularMarketPrice")
        regular = [c for t, c, _ in bars if session_of(t) == "盘中"]
        if regular:
            close = regular[-1]
        post = [c for t, c, _ in bars if session_of(t) == "盘后"]
        return {
            "symbol": symbol, "close": close,
            "day": close / prev - 1 if prev and close else None,
            "after": post[-1] / close - 1 if post and close else None,
        }
    except Exception:
        return None


def earnings_on(date_str):
    """Nasdaq 财报日历：[(代码, 公司名, 盘前/盘后)]"""
    try:
        d = _get_json(f"https://api.nasdaq.com/api/calendar/earnings?date={date_str}")
        rows = (d.get("data") or {}).get("rows") or []
        when = {"time-pre-market": "盘前", "time-after-hours": "盘后"}
        return [(r["symbol"], r.get("name", ""), when.get(r.get("time"), "时间未定")) for r in rows]
    except Exception:
        return []
