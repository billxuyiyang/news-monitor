#!/usr/bin/env python3
"""
盘中新闻监控 v2
抓取新闻 → AI 翻译分析 → 推送微信 → 跟踪盘面反应 → 收盘后推送催化汇总

只用 Python 自带的库，不需要 pip 安装。
用法:
    python3 news_monitor.py                    # 持续运行
    python3 news_monitor.py 持仓 NVDL TSLL      # 设置今天的持仓（可以在监控运行时另开一个终端设置）
    python3 news_monitor.py 持仓                # 查看今天的持仓
    python3 news_monitor.py 持仓 清空
    python3 news_monitor.py --test-push        # 测试微信推送
    python3 news_monitor.py --digest-now       # 立刻生成一次收盘汇总（测试用）
"""
import datetime as dt
import email.utils
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET_XML

import market
from market import ET, pct

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
DB_PATH = os.path.join(HERE, "monitor.db")
BROWSER_UA = market.UA

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S",
                    handlers=[logging.StreamHandler(),
                              logging.FileHandler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor.log"),
                                                  encoding="utf-8")])
log = logging.getLogger("monitor")


def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit("找不到 config.json：请把 config.example.json 复制一份，改名为 config.json，再填上你自己的 key。")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def et_now():
    return dt.datetime.now(ET)


def et_today():
    return et_now().strftime("%Y-%m-%d")


# ================================================================ 数据库
class DB:
    def __init__(self, path=DB_PATH):
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS seen (k TEXT PRIMARY KEY, ts REAL);
        CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY, t0 REAL, tickers TEXT, tier TEXT, title TEXT, title_zh TEXT,
            summary_zh TEXT, direction TEXT, impact INT, reason TEXT, link TEXT, source TEXT, pushed INT);
        CREATE TABLE IF NOT EXISTS reactions (news_id INT, due REAL, minutes INT, done INT DEFAULT 0);
        """)

    def get(self, k, default=None):
        row = self.c.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
        return json.loads(row["v"]) if row else default

    def set(self, k, v):
        self.c.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (k, json.dumps(v, ensure_ascii=False)))
        self.c.commit()

    @staticmethod
    def seen_key(title):
        t = re.sub(r"\s+-\s+[^-]{2,40}$", "", title).lower()  # 去掉 Google 新闻的 " - 来源"
        return hashlib.md5(re.sub(r"[^a-z0-9]+", "", t)[:90].encode()).hexdigest()

    def add_if_new(self, title):
        k = self.seen_key(title)
        if self.c.execute("SELECT 1 FROM seen WHERE k=?", (k,)).fetchone():
            return False
        self.c.execute("INSERT INTO seen VALUES (?,?)", (k, time.time()))
        self.c.commit()
        return True

    def prune(self, days=7):
        cut = time.time() - days * 86400
        self.c.execute("DELETE FROM seen WHERE ts < ?", (cut,))
        self.c.execute("DELETE FROM news WHERE t0 < ?", (cut,))
        self.c.execute("DELETE FROM reactions WHERE due < ? AND done=1", (cut,))
        self.c.commit()


# ================================================================ 持仓
def holdings_today(cfg, db):
    """返回 {正股代码: [(你买的代码, 杠杆倍数)]}。只认今天设置的持仓。"""
    h = db.get("holdings")
    if not h or h.get("date") != et_today():
        return {}
    out = {}
    for sym in h["symbols"]:
        m = cfg.get("etf_map", {}).get(sym)
        under, lev = (m["underlying"], m["leverage"]) if m else (sym, 1)
        out.setdefault(under, []).append((sym, lev))
    return out


def set_holdings(cfg, db, args):
    if args and args[0] in ("清空", "clear"):
        db.set("holdings", {"date": et_today(), "symbols": []})
        print("已清空今天的持仓。")
        return
    if args:
        syms = [a.upper().strip(",，") for a in args]
        db.set("holdings", {"date": et_today(), "symbols": syms})
    h = holdings_today(cfg, db)
    if not h:
        print("今天还没设置持仓。用法：python3 news_monitor.py 持仓 NVDL TSLL")
        return
    print(f"今天（美东 {et_today()}）的持仓：")
    for under, lst in h.items():
        for sym, lev in lst:
            desc = "正股" if sym == under else f"{'做多' if lev > 0 else '做空'} {under} {abs(lev)}倍"
            name = ticker_keywords(cfg, db, under)[0]
            print(f"  {sym}  →  {desc}（{name}）")
            if sym == under and re.search(r"ETF|2X|3X|Daily|Leverag|Inverse", name, re.I):
                print(f"  ⚠️ {sym} 看起来是杠杆 ETF，但不在 config.json 的 etf_map 里，请补上它对应的正股和倍数。")


def sector_companies(cfg):
    """所有板块里的公司 {代码: 关键词}（兼容旧版的 key_companies）"""
    out = dict(cfg.get("key_companies", {}))
    for sec in cfg.get("sectors", {}).values():
        out.update(sec["companies"])
    return out


def sector_of(cfg, ticker):
    """返回 (板块名, 板块ETF)，不在任何板块就返回 (None, None)"""
    for name, sec in cfg.get("sectors", {}).items():
        if ticker in sec["companies"]:
            return name, sec.get("etf")
    return None, None


def ticker_keywords(cfg, db, ticker):
    """新闻匹配用的关键词：先查配置，没有就自动查公司名并缓存"""
    if ticker in cfg["watchlist"]:
        return cfg["watchlist"][ticker]
    sc = sector_companies(cfg)
    if ticker in sc:
        return sc[ticker]
    name = db.get(f"name:{ticker}")
    if name is None:
        name = market.lookup_name(ticker) or ticker
        db.set(f"name:{ticker}", name)
    return [name, ticker] if name != ticker else [ticker]


# ================================================================ 新闻源
def google_news(query):
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})


def ticker_feeds(ticker, names, tier):
    q = " OR ".join(f'"{n}"' for n in names[:3])
    return [
        {"name": f"Yahoo·{ticker}", "ticker": ticker, "tier": tier,
         "url": f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"},
        {"name": f"Google新闻·{ticker}", "ticker": ticker, "tier": tier, "url": google_news(f"({q}) when:1h")},
        {"name": f"SEC公告·{ticker}", "ticker": ticker, "tier": tier, "sec": True,
         "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={ticker}"
                f"&type=8-K&dateb=&owner=include&count=10&output=atom"},
    ]


def build_feeds(cfg, db, include_broad):
    hold = holdings_today(cfg, db)
    feeds = []
    for t in hold:  # 持仓排最前面，最先抓
        feeds += ticker_feeds(t, ticker_keywords(cfg, db, t), "holding")
    for t, names in cfg["watchlist"].items():
        if t not in hold:
            feeds += ticker_feeds(t, names, "watch")
    feeds += [dict(f, tier="market") for f in cfg.get("extra_feeds", [])]
    if include_broad:
        groups = {name: sec["companies"] for name, sec in cfg.get("sectors", {}).items()}
        if cfg.get("key_companies"):
            groups["重要公司"] = cfg["key_companies"]
        for gname, comps in groups.items():
            tks = list(comps)
            for i in range(0, len(tks), 8):  # 每 8 家公司合成一个查询，减少请求次数
                chunk = tks[i:i + 8]
                q = " OR ".join(f'"{comps[t][0]}"' for t in chunk)
                feeds.append({"name": gname, "tier": "sector", "url": google_news(f"({q}) when:1h")})
                feeds.append({"name": gname, "tier": "sector",
                              "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s="
                                     + ",".join(chunk) + "&region=US&lang=en-US"})
        feeds.append({"name": "公司催化", "tier": "market", "catalyst": True, "url": google_news(
            "(earnings OR guidance OR acquisition OR \"FDA approval\" OR downgrade OR upgrade OR buyback "
            "OR \"after-hours\" OR halted) shares when:1h")})
    return feeds


def http_get(url, ua=BROWSER_UA, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _clean(text):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _parse_time(s):
    if not s:
        return None
    try:
        t = email.utils.parsedate_to_datetime(s.strip())
    except (TypeError, ValueError):
        try:
            t = dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def parse_feed(raw):
    root = ET_XML.fromstring(raw)
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    items = []
    for node in root.iter():
        if node.tag not in ("item", "entry"):
            continue
        title = _clean(node.findtext("title"))
        link = (node.findtext("link") or "").strip()
        if not link and node.find("link") is not None:
            link = node.find("link").get("href", "")
        summary = _clean(node.findtext("description") or node.findtext("summary") or "")
        when = _parse_time(node.findtext("pubDate") or node.findtext("updated") or node.findtext("published"))
        if title:
            items.append({"title": title, "link": link, "summary": summary[:500], "time": when})
    return items


def tier_of(cfg, hold, tickers):
    if any(t in hold for t in tickers):
        return "holding"
    if any(t in cfg["watchlist"] for t in tickers):
        return "watch"
    if any(t in sector_companies(cfg) for t in tickers):
        return "sector"
    return "market"


def collect(cfg, db, include_broad, max_age_min=None):
    hold = holdings_today(cfg, db)
    all_names = {t: ticker_keywords(cfg, db, t) for t in
                 list(hold) + list(cfg["watchlist"]) + list(sector_companies(cfg))}
    # 整词匹配，避免 "Intel" 误匹配 "intelligence" 这种情况
    patterns = {t: re.compile("|".join(r"\b" + re.escape(n.lower()) + r"\b" for n in ns))
                for t, ns in all_names.items()}
    macro_kw = [k.lower() for k in cfg.get("macro_keywords", [])]
    # 板块关键词（比如加密货币板块的 "stablecoin"），命中了也会送去分析
    sector_kw = [re.compile("|".join(r"\b" + re.escape(k.lower()) + r"\b" for k in sec["keywords"]))
                 for sec in cfg.get("sectors", {}).values() if sec.get("keywords")]
    now = dt.datetime.now(dt.timezone.utc)
    max_age = dt.timedelta(minutes=cfg.get("max_age_minutes", 30) if max_age_min is None else max_age_min)

    fresh = []
    for feed in build_feeds(cfg, db, include_broad):
        try:
            ua = cfg.get("sec_user_agent", BROWSER_UA) if feed.get("sec") else BROWSER_UA
            items = parse_feed(http_get(feed["url"], ua=ua))
        except Exception as e:
            log.debug("抓取失败 %s: %s", feed["name"], e)
            continue
        for it in items:
            if not db.add_if_new(it["title"]):
                continue
            if it["time"] and now - it["time"] > max_age:
                continue
            text = (it["title"] + " " + it["summary"]).lower()
            hits = [t for t, pat in patterns.items() if pat.search(text)]
            if feed.get("ticker") and feed["ticker"] not in hits:
                hits.insert(0, feed["ticker"])
            macro = any(k in text for k in macro_kw)
            sector_hit = any(p.search(text) for p in sector_kw)
            if not (hits or macro or sector_hit or feed.get("always_relevant") or feed.get("catalyst")):
                continue
            tier = tier_of(cfg, hold, hits) if hits else ("sector" if sector_hit else "market")
            detected = time.time()
            pub = it["time"].timestamp() if it["time"] else None
            t0 = pub if pub and 0 <= detected - pub <= 20 * 60 else detected
            it.update(source=feed["name"], tickers=hits, tier=tier, t0=t0, macro=macro and not hits)
            fresh.append(it)
    order = {"holding": 0, "watch": 1, "sector": 2, "market": 3}
    fresh.sort(key=lambda x: order[x["tier"]])
    return fresh


# ================================================================ AI
_last_llm_call = [0.0]


def _llm_once(llm, model, prompt, timeout):
    body = json.dumps({"model": model, "temperature": 0.2,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(llm["base_url"].rstrip("/") + "/chat/completions", data=body, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {llm['api_key']}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"{model} 返回 {e.code}: {detail}") from None


def llm_chat(cfg, prompt, timeout=90):
    """依次尝试主模型和备用模型；模型忙(503)或限流(429)时等几秒再试下一个"""
    llm = cfg["llm"]
    wait = llm.get("min_interval_seconds", 5) - (time.time() - _last_llm_call[0])
    if wait > 0:
        time.sleep(wait)
    models = [llm["model"]] + [m for m in llm.get("fallback_models", []) if m != llm["model"]]
    errors = []
    for attempt in range(2):
        for model in models:
            _last_llm_call[0] = time.time()
            try:
                text = _llm_once(llm, model, prompt, timeout)
                if model != llm["model"]:
                    log.info("主模型忙，已改用 %s", model)
                return text
            except RuntimeError as e:
                errors.append(str(e)[:160])
                if " 401" in str(e) or " 403" in str(e):
                    raise RuntimeError(f"API key 无效或没有权限：{e}")
            except Exception as e:
                errors.append(f"{model}: {e}")
        time.sleep(5)
    raise RuntimeError("所有模型都失败：" + " | ".join(errors[-3:]))


ANALYZE_PROMPT = """你是美股日内交易助手。下面是刚出现的英文新闻（JSON 数组）。
交易者背景：{context}
经济数据预期：{expect}
（如果新闻是经济数据公布，请对比实际值与预期，在 summary_zh 里写明"高于/低于/符合预期"及具体数字；对大盘而言，通胀高于预期通常利空、低于预期通常利多。预期里是问号就说明未提供，不要自己编预期值）
今日持仓（最优先）：{holdings}
关注股票：{watch}

对每条新闻输出一个对象，组成 JSON 数组，只输出 JSON：
{{"id": 原样返回, "title_zh": "准确简洁的中文标题",
  "summary_zh": "1-2 句中文要点，保留关键数字",
  "tickers": ["真正受影响的股票代码，没有就空数组；比特币/以太坊本身的新闻用 BTC-USD / ETH-USD"],
  "direction": "利多" | "利空" | "中性"（对 tickers 里第一只股票；宏观新闻则指对美股大盘）,
  "impact": 1-5 整数（对短线股价影响：1 几乎无，3 值得注意，5 可能剧烈波动）,
  "reason": "一句话依据"}}
旧闻重提、软文、普通分析师观点、"X 只股票值得买"一类，impact 给 1-2。不要编造新闻里没有的信息。
新闻：
{items}"""


def analyze(cfg, db, batch):
    hold = holdings_today(cfg, db)
    hold_desc = "、".join(f"{u}（通过 {s}，{'做多' if l > 0 else '做空'}{abs(l)}倍）" if s != u else u
                         for u, lst in hold.items() for s, l in lst) or "未设置"
    items = [{"id": i, "title": it["title"], "summary": it["summary"][:300], "source": it["source"]}
             for i, it in enumerate(batch)]
    text = llm_chat(cfg, ANALYZE_PROMPT.format(
        context=cfg.get("my_context", ""), expect=cfg.get("data_expectations", "未提供"), holdings=hold_desc, watch=", ".join(cfg["watchlist"]),
        items=json.dumps(items, ensure_ascii=False)))
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise ValueError(f"AI 没返回 JSON: {text[:200]}")
    return {int(x["id"]): x for x in json.loads(m.group(0)) if "id" in x}


# ================================================================ 推送
def md_to_text(md):
    """把 Markdown 转成手机通知里好读的纯文本"""
    t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1: \2", md)
    t = re.sub(r"^#+\s*|^>\s*|\*\*|_", "", t, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _post_json(url, data, headers=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def push(cfg, title, content_md):
    p = cfg["push"]
    method = p.get("method", "")
    try:
        if method == "bark" and p.get("bark_url"):
            # iPhone 上的 Bark App：免费、不用注册
            _post_json(p["bark_url"].rstrip("/"), {"title": title, "body": md_to_text(content_md),
                                                   "group": "盘中监控", "sound": "minuet"})
        elif method == "ntfy" and p.get("ntfy_topic"):
            # ntfy App（iPhone/安卓都有）：免费、不用注册
            _post_json("https://ntfy.sh", {"topic": p["ntfy_topic"], "title": title,
                                           "message": md_to_text(content_md), "priority": 4})
        elif method == "wxpusher" and p.get("wxpusher_app_token"):
            res = _post_json("https://wxpusher.zjiecode.com/api/send/message", {
                "appToken": p["wxpusher_app_token"], "summary": title[:90], "contentType": 3,
                "content": f"## {title}\n\n{content_md}", "uids": [p.get("wxpusher_uid", "")]})
            if res.get("code") != 1000:
                log.warning("WxPusher 推送失败: %s", res)
        elif method == "pushplus" and p.get("pushplus_token"):
            res = _post_json("https://www.pushplus.plus/send", {
                "token": p["pushplus_token"], "title": title, "content": content_md, "template": "markdown"})
            if res.get("code") != 200:
                log.warning("PushPlus 推送失败: %s", res)
        elif method == "wecom" and p.get("wecom_webhook"):
            _post_json(p["wecom_webhook"], {"msgtype": "markdown",
                                            "markdown": {"content": f"**{title}**\n{content_md}"}})
    except Exception as e:
        log.warning("手机推送出错: %s", e)
    if p.get("mac_notification") and sys.platform == "darwin":
        msg = re.sub(r"[*#>\[\]()|]", "", content_md)[:200].replace('"', "'")
        subprocess.run(["osascript", "-e",
                        f'display notification "{msg}" with title "{title.replace(chr(34), chr(39))}" sound name "Glass"'],
                       check=False)


def position_effect(hold, tickers, direction):
    """把"对正股利多/利空"换算成"对你的持仓有利/不利"（做空 ETF 要反过来）"""
    if direction not in ("利多", "利空") or not tickers or tickers[0] not in hold:
        return None
    lines = []
    for sym, lev in hold[tickers[0]]:
        good = (direction == "利多") == (lev > 0)
        lines.append(f"{sym}：{'👍 有利' if good else '👎 不利'}")
    return "，".join(lines)


def format_alert(it, a, hold, minutes=(5, 15), cfg=None):
    arrow = {"利多": "🟢利多", "利空": "🔴利空"}.get(a.get("direction"), "⚪中性")
    tickers = a["tickers"]
    star = "⭐持仓 " if it["tier"] == "holding" else ""
    title = f"{star}{arrow} {' '.join(tickers) or '宏观'} {'🔥' * int(a.get('impact', 0))}"
    when = dt.datetime.fromtimestamp(it["t0"], ET).strftime("%H:%M")
    eff = position_effect(hold, tickers, a.get("direction"))
    sec = sector_of(cfg or {}, tickers[0])[0] if tickers else None
    body = (f"### {a.get('title_zh', it['title'])}\n\n{a.get('summary_zh', '')}\n\n"
            + (f"**对你的持仓：{eff}**\n\n" if eff else "")
            + (f"板块：{sec}\n\n" if sec else "")
            + f"> 判断依据：{a.get('reason', '')}\n\n"
            f"美东 {when}（{market.session_of(it['t0'])}）· {it['source']}\n\n"
            f"原文：{it['title']}\n\n[打开原文]({it['link']})\n\n"
            f"_{'、'.join(str(m) for m in minutes)} 分钟后会推送盘面反应_")
    return title, body


# ================================================================ 盘面反应
def check_reaction(cfg, db, news_id, minutes):
    n = db.c.execute("SELECT * FROM news WHERE id=?", (news_id,)).fetchone()
    if not n:
        return
    tickers = json.loads(n["tickers"])
    t0 = n["t0"]
    bench = cfg.get("benchmark", "SPY")
    hold = holdings_today(cfg, db)

    # 同一时段的其他重要消息（同一只股票，或者都是宏观消息）
    others = 0
    for o in db.c.execute("SELECT tickers FROM news WHERE id!=? AND impact>=3 AND t0 BETWEEN ? AND ?",
                          (news_id, t0 - 300, t0 + minutes * 60)):
        ot = json.loads(o["tickers"])
        if (tickers and tickers[0] in ot) or (not tickers and not ot):
            others += 1

    lines = [f"### {n['title_zh']}", "",
             f"消息时间：美东 {dt.datetime.fromtimestamp(t0, ET).strftime('%H:%M')}，AI 判断：{n['direction']}", ""]
    try:
        if tickers:
            sym = tickers[0]
            rx = market.measure(sym, t0, minutes, bench)
            if not rx:
                log.info("反应数据不足（%s，可能休市或成交太少）", sym)
                return
            lines += [f"- **{sym}**：{pct(rx['ret'])}",
                      f"- 大盘 {bench}：{pct(rx['bench_ret'])}",
                      *sector_line(cfg, sym, t0, minutes),
                      f"- 扣除大盘影响后：**{pct(rx['abn_ret'])}**（强度 z={rx['z']:+.1f}，绝对值 ≥3 才算显著）",
                      f"- 成交量：平时的 {rx['vol_ratio']:.1f} 倍" if rx["vol_ratio"] else "- 成交量：无数据"]
            for s, lev in hold.get(sym, []):
                if s != sym:
                    r2 = market.measure(s, t0, minutes, s)
                    if r2:
                        lines.append(f"- 你的 {s}：{pct(r2['ret'])}")
            head, notes = market.verdict(rx, n["direction"], others)
        else:
            rx = market.measure(bench, t0, minutes, bench)
            if not rx:
                return
            rq = market.measure("QQQ", t0, minutes, "QQQ")
            bp = market.yield_change_bp(t0, minutes)
            lines += [f"- 标普 SPY：{pct(rx['ret'])}（强度 z={rx['z']:+.1f}）"]
            if rq:
                lines.append(f"- 纳指 QQQ：{pct(rq['ret'])}（强度 z={rq['z']:+.1f}）")
            if bp is not None:
                lines.append(f"- 10年美债收益率：{bp:+.1f} 个基点")
            if rx["vol_ratio"]:
                lines.append(f"- SPY 成交量：平时的 {rx['vol_ratio']:.1f} 倍")
            head, notes = market.verdict(rx, n["direction"], others, is_macro=True)
    except Exception as e:
        log.warning("获取行情失败: %s", e)
        return

    lines += ["", f"**{head}**"] + [f"- {x}" for x in notes]
    lines += ["", "_说明：这是统计上的相关性判断，不等于因果证明。_"]
    title = f"📊 盘面反应 {' '.join(tickers[:1]) or '大盘'} · 消息后{rx['minutes_actual']}分钟"
    push(cfg, title, "\n".join(lines))


def sector_line(cfg, sym, t0, minutes):
    name, etf = sector_of(cfg, sym)
    if not etf:
        return []
    try:
        r = market.measure(etf, t0, minutes, etf)
        return [f"- {name}板块 {etf}：{pct(r['ret'])}"] if r else []
    except Exception:
        return []


def run_due_reactions(cfg, db):
    for r in db.c.execute("SELECT rowid, * FROM reactions WHERE done=0 AND due<=?", (time.time(),)).fetchall():
        db.c.execute("UPDATE reactions SET done=1 WHERE rowid=?", (r["rowid"],))
        db.c.commit()
        if time.time() - r["due"] < 3600:  # 超过1小时没跑（比如电脑睡眠了）就放弃
            check_reaction(cfg, db, r["news_id"], r["minutes"])


# ================================================================ 收盘汇总
DIGEST_PROMPT = """你是美股交易助手。下面是今天（美东 {date}）收集到的新闻（已翻译，带 AI 影响评分 1-5）。
今日持仓：{holdings}

请写一份中文收盘催化汇总（Markdown，适合手机阅读，不超过 600 字），包括：
1. **持仓相关**：每只持仓股今天的关键消息，以及对明天的可能影响；没有就写"无重大消息"。
2. **板块催化**：从其余消息中挑出最重要的 3-10 条（财报、指引、并购、监管、评级大调整、大订单、盘后异动等），按板块分组（用新闻里的 sector 字段），组内按重要性排序，每条一行：公司代码 + 事件 + 利多/利空 + 为什么重要。
3. **宏观**：影响明天大盘的宏观消息，没有就省略这一节。
严格只用下面提供的信息，不要编造；同一件事的多条新闻合并成一条。不要写具体股价数字（股价表格会另外附上）。
新闻：
{items}"""


def send_digest(cfg, db):
    start = dt.datetime.now(ET).replace(hour=0, minute=0, second=0).timestamp()
    rows = db.c.execute("SELECT * FROM news WHERE t0>=? AND (impact>=3 OR tier='holding') "
                        "ORDER BY impact DESC, t0 DESC LIMIT 60", (start,)).fetchall()
    hold = holdings_today(cfg, db)
    hold_desc = "、".join(f"{u}（{','.join(s for s, _ in lst)}）" for u, lst in hold.items()) or "未设置"
    items = [{"tickers": json.loads(r["tickers"]),
              "sector": (sector_of(cfg, json.loads(r["tickers"])[0])[0] if json.loads(r["tickers"]) else None) or "其他",
              "title": r["title_zh"], "summary": r["summary_zh"],
              "direction": r["direction"], "impact": r["impact"]} for r in rows]

    if items:
        try:
            text = llm_chat(cfg, DIGEST_PROMPT.format(date=et_today(), holdings=hold_desc,
                                                      items=json.dumps(items, ensure_ascii=False)), timeout=120)
        except Exception as e:
            log.warning("汇总 AI 失败: %s", e)
            text = "\n".join(f"- {'/'.join(i['tickers']) or '宏观'} {i['direction']} {i['title']}" for i in items[:15])
    else:
        text = "今天没有收集到重要消息。"

    # 股价表：由程序直接取数，不经过 AI，保证数字准确
    syms = list(hold)
    for r in rows:
        for t in json.loads(r["tickers"]):
            if t not in syms:
                syms.append(t)
    syms = ["SPY", "QQQ"] + syms[:13]
    table = ["", "---", "**收盘数据**", "", "| 代码 | 当日 | 盘后 |", "|---|---|---|"]
    for s in syms:
        d = market.day_summary(s)
        if d:
            table.append(f"| {s} | {pct(d['day'])} | {pct(d['after'])} |")

    # 下一个交易日的财报
    nxt = et_now() + dt.timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += dt.timedelta(days=1)
    care = set(hold) | set(cfg["watchlist"]) | set(sector_companies(cfg))
    er = [e for e in market.earnings_on(nxt.strftime("%Y-%m-%d")) if e[0] in care]
    if er:
        table += ["", f"**{nxt.strftime('%m-%d')} 财报**：" + "，".join(f"{s}（{w}）" for s, _, w in er)]

    push(cfg, f"📋 收盘催化汇总 {et_now().strftime('%m-%d')}", text + "\n".join(table))
    log.info("已发送收盘汇总")


def scheduled_jobs(cfg, db):
    now = et_now()
    if now.weekday() >= 5:
        return
    hm = now.strftime("%H:%M")
    today = et_today()
    if hm >= cfg.get("digest_time_et", "16:30") and db.get("digest_sent") != today:
        db.set("digest_sent", today)
        send_digest(cfg, db)
    rt = cfg.get("holdings_reminder_et", "09:00")
    if rt and rt <= hm < "16:00" and db.get("reminder_sent") != today and not holdings_today(cfg, db):
        db.set("reminder_sent", today)
        push(cfg, "⏰ 设置今日持仓", "今天还没设置持仓。在 Mac 终端运行：\n\n`python3 news_monitor.py 持仓 代码1 代码2`\n\n"
                                  "设置后，持仓相关的消息会优先推送，推送门槛也更低。")


# ================================================================ 主循环
def run_once(cfg, db, include_broad):
    fresh = collect(cfg, db, include_broad)
    if not fresh:
        return
    log.info("发现 %d 条新消息，交给 AI 分析…", len(fresh))
    hold = holdings_today(cfg, db)
    thresholds = {"holding": cfg.get("min_impact_holdings", 2), "watch": cfg.get("min_impact_to_push", 3),
                  "sector": cfg.get("min_impact_sector", 3), "market": cfg.get("min_impact_market", 4)}
    for start in range(0, len(fresh), 10):
        batch = fresh[start:start + 10]
        try:
            res = analyze(cfg, db, batch)
        except Exception as e:
            log.warning("AI 分析失败（%s），持仓/关注股的消息改为推送英文原标题", e)
            # AI 失败时只推送持仓和关注股的原文标题；板块和大盘消息无法判断重要性，不推送，避免刷屏
            res = {i: {"title_zh": it["title"], "impact": 3, "direction": "中性", "reason": "AI 分析失败，未翻译",
                       "tickers": it["tickers"]}
                   for i, it in enumerate(batch) if it["tier"] in ("holding", "watch")}
        for i, it in enumerate(batch):
            a = res.get(i)
            if not a:
                continue
            impact = int(a.get("impact", 0))
            # 以 AI 识别出的"真正受影响的股票"为准（新闻源里的代码可能只是顺带提到）
            tickers = [t.upper() for t in (a["tickers"] if isinstance(a.get("tickers"), list) else it["tickers"])]
            tickers.sort(key=lambda t: t not in hold)
            it["tier"] = tier_of(cfg, hold, tickers)
            a["tickers"] = tickers
            pushed = impact >= thresholds[it["tier"]]
            cur = db.c.execute(
                "INSERT INTO news (t0,tickers,tier,title,title_zh,summary_zh,direction,impact,reason,link,source,pushed)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (it["t0"], json.dumps(tickers), it["tier"], it["title"], a.get("title_zh", it["title"]),
                 a.get("summary_zh", ""), a.get("direction", "中性"), impact, a.get("reason", ""),
                 it["link"], it["source"], int(pushed)))
            log.info("[%s %s 影响%d%s] %s", it["tier"], a.get("direction", "?"), impact,
                     " 已推送" if pushed else "", a.get("title_zh", it["title"]))
            if pushed:
                push(cfg, *format_alert(it, a, hold, cfg.get("reaction_check_minutes", [5, 15]), cfg))
                for m in cfg.get("reaction_check_minutes", [5, 15]):
                    db.c.execute("INSERT INTO reactions (news_id,due,minutes) VALUES (?,?,?)",
                                 (cur.lastrowid, max(time.time(), it["t0"] + m * 60 + 60), m))
            db.c.commit()


def main():
    cfg = load_config()
    db = DB()
    args = sys.argv[1:]
    if args and args[0] in ("持仓", "holdings"):
        set_holdings(cfg, db, args[1:])
        return
    if "--test-push" in args:
        push(cfg, "⭐持仓 🟢利多 NVDA 🔥🔥🔥", "### 这是一条测试消息\n\n收到说明推送配置成功。")
        print("已发送测试消息。")
        return
    if "--test-ai" in args:
        try:
            print("AI 正常，回复：", llm_chat(cfg, "用一句中文回复：测试成功", timeout=30)[:100])
        except Exception as e:
            print("AI 测试失败：", e)
            log.warning("AI 测试失败: %s", e)
        return
    if "--digest-now" in args:
        send_digest(cfg, db)
        return

    if db.c.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0:
        log.info("第一次运行：先记录现有新闻，不推送，避免刷屏…")
        collect(cfg, db, include_broad=True, max_age_min=0)

    last_broad = 0
    log.info("开始监控。持仓：%s  关注：%s", ", ".join(holdings_today(cfg, db)) or "未设置",
             ", ".join(cfg["watchlist"]))
    while True:
        try:
            cfg = load_config()
            broad = time.time() - last_broad >= cfg.get("broad_poll_seconds", 300)
            if broad:
                last_broad = time.time()
            run_once(cfg, db, broad)
            run_due_reactions(cfg, db)
            scheduled_jobs(cfg, db)
            db.prune()
        except Exception as e:
            log.exception("本轮出错: %s", e)
        if "--once" in args:
            break
        # 等待期间也要按时检查盘面反应
        for _ in range(int(cfg.get("poll_seconds", 60) / 10)):
            time.sleep(10)
            run_due_reactions(cfg, db)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已停止。")
