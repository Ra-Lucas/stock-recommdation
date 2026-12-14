#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日收盘后热门板块 + 龙头复盘（东方财富数据源）

选股逻辑：
1. 抓取「当日」涨停池（收盘后），得到每只涨停股的行业板块、连板数、封板时间。
2. 抓取「行业板块涨幅榜」，得到每个板块的平均涨跌幅。
3. 按「涨停数量（权重高）+ 板块平均涨幅」给板块打分，取前 2 个热门板块。
4. 每个板块挑 2 只龙头（连板最高、封板最早优先）。
5. 资金面：龙虎榜（资金流入/流出）＋大宗交易（暗盘资金）。
6. 技术面：MACD、KDJ、RSI、BOLL、WR、BIAS、量价关系。
7. 生成「次日应对策略」，发送 HTML 邮件。
"""

import json
import os
import sys
import time
import urllib.request
import urllib.parse
import smtplib
from email.mime.text import MIMEText
from email.header import Header
from datetime import datetime, timedelta, timezone

# ----------------------------- 配置 -----------------------------
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.qq.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
SMTP_USER = os.environ.get("SMTP_USER", "3306450835@qq.com")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
MAIL_TO = os.environ.get("MAIL_TO", "3306450835@qq.com")

CST = timezone(timedelta(hours=8))


def now_cst():
    return datetime.now(CST)


def http_json(url, timeout=20):
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
        "Referer": "https://quote.eastmoney.com/",
        "Accept": "*/*",
    }
    last_err = None
    for _ in range(3):  # 重试 3 次，应对偶发网络抖动
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception as e:
            last_err = e
            time.sleep(1)
    raise last_err


# ----------------------------- 数据抓取 -----------------------------

def fetch_zt_pool(date_str):
    """涨停池。date_str='YYYYMMDD'。返回 {'qdate':int,'pool':[...]} 或 None。"""
    url = ("https://push2ex.eastmoney.com/getTopicZTPool"
           "?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
           "&Pageindex=0&pagesize=500&sort=fbt%3Aasc&date=" + date_str)
    try:
        d = http_json(url, timeout=25)
    except Exception:
        return None
    if not d or d.get("rc") != 0:
        return None
    return d.get("data") or {}


def find_target_date():
    """目标交易日：优先当日（收盘后），跳过非交易日。返回 'YYYYMMDD' 或 None。"""
    today = now_cst()
    for i in range(0, 16):  # 从今天开始，往前最多 15 天（覆盖长假）
        d = today - timedelta(days=i)
        if d.weekday() >= 5:  # 周六(5)/周日(6)
            continue
        ds = d.strftime("%Y%m%d")
        zt = fetch_zt_pool(ds)
        if zt and zt.get("pool"):
            return ds
    return None


def fetch_board_list():
    """行业板块涨幅榜（m:90+t:2）。返回 list。"""
    url = ("https://push2.eastmoney.com/api/qt/clist/get"
           "?pn=1&pz=500&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+t:2"
           "&fields=f3,f12,f14,f104,f105,f128,f140")
    try:
        d = http_json(url, timeout=25)
    except Exception:
        return []
    data = d.get("data") or {}
    return data.get("diff") or []


def fetch_lhb(date_str):
    """龙虎榜明细。date_str='YYYY-MM-DD'。返回 {code: {...}}。"""
    f = urllib.parse.quote("(TRADE_DATE='%s')" % date_str)
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
           "?reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL"
           "&pageNumber=1&pageSize=500&sortColumns=BILLBOARD_NET_AMT&sortTypes=-1"
           "&filter=" + f + "&source=WEB&client=WEB")
    try:
        d = http_json(url, timeout=25)
    except Exception:
        return {}
    rows = (d.get("result") or {}).get("data") or []
    out = {}
    for r in rows:
        code = r.get("SECURITY_CODE")
        if not code:
            continue
        out[code] = {
            "net": r.get("BILLBOARD_NET_AMT"),
            "buy": r.get("BILLBOARD_BUY_AMT"),
            "sell": r.get("BILLBOARD_SELL_AMT"),
            "explain": r.get("EXPLAIN") or "",
            "reason": r.get("EXPLANATION") or "",
            "name": r.get("SECURITY_NAME_ABBR") or "",
        }
    return out


def fetch_block_trade(date_str):
    """大宗交易（暗盘资金）。date_str='YYYY-MM-DD'。返回 {code: {...}}。"""
    f = urllib.parse.quote("(TRADE_DATE='%s')" % date_str)
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
           "?reportName=RPT_DATA_BLOCKTRADE&columns=ALL"
           "&pageNumber=1&pageSize=500&sortColumns=DEAL_AMT&sortTypes=-1"
           "&filter=" + f + "&source=WEB&client=WEB")
    try:
        d = http_json(url, timeout=25)
    except Exception:
        return {}
    rows = (d.get("result") or {}).get("data") or []
    by = {}
    for r in rows:
        code = r.get("SECURITY_CODE")
        if not code:
            continue
        rec = by.setdefault(code, {
            "name": r.get("SECURITY_NAME_ABBR") or "",
            "amt": 0.0,
            "premium": [],
            "buyer_inst": False,
        })
        rec["amt"] += float(r.get("DEAL_AMT") or 0)
        pr = r.get("PREMIUM_RATIO")
        if pr is not None:
            rec["premium"].append(float(pr))
        if "机构" in (r.get("BUYER_NAME") or ""):
            rec["buyer_inst"] = True
    return by


def fetch_kline(code, market, lmt=60):
    """个股日 K 线。market: 0=深/1=沪。返回原始字符串列表。"""
    secid = "%s.%s" % (market, code)
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
           "?secid=%s&fields1=f1,f2,f3,f4,f5,f6"
           "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
           "&klt=101&fqt=1&end=20500101&lmt=%d" % (secid, lmt))
    try:
        d = http_json(url, timeout=20)
    except Exception:
        return []
    kdata = d.get("data") or {}
    return kdata.get("klines") or []


def parse_klines(klines):
    """解析 K 线为 (closes, highs, lows, vols, pcts)。"""
    closes, highs, lows, vols, pcts = [], [], [], [], []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 9:
            continue
        try:
            closes.append(float(parts[2]))   # f53 close
            highs.append(float(parts[3]))    # f54 high
            lows.append(float(parts[4]))     # f55 low
            vols.append(float(parts[5]))     # f56 volume(手)
            pcts.append(float(parts[8]))     # f59 涨跌幅%
        except ValueError:
            continue
    return closes, highs, lows, vols, pcts


# ----------------------------- 技术指标 -----------------------------

def ema(values, period):
    k = 2.0 / (period + 1)
    out = []
    e = None
    for v in values:
        e = v if e is None else (v - e) * k + e
        out.append(e)
    return out


def calc_macd(closes):
    e12 = ema(closes, 12)
    e26 = ema(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema(dif, 9)
    hist = [2.0 * (d - s) for d, s in zip(dif, dea)]
    return dif, dea, hist


def calc_kdj(highs, lows, closes, n=9):
    K, D, J = [], [], []
    k, d = 50.0, 50.0
    for i in range(len(closes)):
        if i < n - 1:
            K.append(None); D.append(None); J.append(None)
            continue
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        rsv = (closes[i] - ll) / (hh - ll) * 100.0 if hh > ll else 50.0
        k = 2.0 / 3.0 * k + 1.0 / 3.0 * rsv
        d = 2.0 / 3.0 * d + 1.0 / 3.0 * k
        j = 3.0 * k - 2.0 * d
        K.append(k); D.append(d); J.append(j)
    return K, D, J


def calc_rsi(closes, n=14):
    out = [None] * len(closes)
    if len(closes) < n + 1:
        return out
    gains, losses = [], []
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        gains.append(max(ch, 0.0))
        losses.append(max(-ch, 0.0))
    for i in range(n, len(closes)):
        ag = sum(gains[i - n:i]) / n
        al = sum(losses[i - n:i]) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def calc_wr(highs, lows, closes, n=14):
    out = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        out[i] = (hh - closes[i]) / (hh - ll) * 100.0 if hh > ll else 50.0
    return out


def calc_bias(closes, n=6):
    out = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        ma = sum(closes[i - n + 1:i + 1]) / n
        out[i] = (closes[i] - ma) / ma * 100.0
    return out


def calc_boll(closes, n=20, k=2.0):
    mid, up, low = [], [], []
    for i in range(len(closes)):
        if i + 1 < n:
            mid.append(None)
            up.append(None)
            low.append(None)
            continue
        window = closes[i + 1 - n:i + 1]
        m = sum(window) / n
        var = sum((x - m) ** 2 for x in window) / n
        sd = var ** 0.5
        mid.append(m)
        up.append(m + k * sd)
        low.append(m - k * sd)
    return mid, up, low


def _rsi_label(v):
    if v is None:
        return "—"
    if v >= 80:
        return "%.0f 超买" % v
    if v <= 20:
        return "%.0f 超卖" % v
    return "%.0f" % v


def compute_tech(closes, highs, lows, vols, pcts):
    """返回技术面字典（含信号评级）。数据不足返回 None。"""
    if len(closes) < 30:
        return None

    # MACD
    dif, dea, _ = calc_macd(closes)
    dif_now, dea_now = dif[-1], dea[-1]
    dif_prev, dea_prev = dif[-2], dea[-2]
    if dif_prev <= dea_prev and dif_now > dea_now:
        macd_txt = "MACD 金叉"
    elif dif_prev >= dea_prev and dif_now < dea_now:
        macd_txt = "MACD 死叉"
    elif dif_now > dea_now:
        macd_txt = "MACD 多头"
    else:
        macd_txt = "MACD 空头"

    # KDJ
    K, D, J = calc_kdj(highs, lows, closes)
    k_now, d_now = K[-1], D[-1]
    k_prev, d_prev = K[-2], D[-2]
    if k_prev <= d_prev and k_now > d_now:
        kdj_txt = "KDJ 金叉"
    elif k_prev >= d_prev and k_now < d_now:
        kdj_txt = "KDJ 死叉"
    elif k_now > d_now:
        kdj_txt = "KDJ 多头"
    else:
        kdj_txt = "KDJ 空头"

    # RSI（6/12/24）
    rsi6 = calc_rsi(closes, 6)[-1]
    rsi12 = calc_rsi(closes, 12)[-1]
    rsi24 = calc_rsi(closes, 24)[-1]
    rsi_txt = "RSI6=%s / RSI12=%s / RSI24=%s" % (
        _rsi_label(rsi6), _rsi_label(rsi12), _rsi_label(rsi24))

    # BOLL
    mid, up, low = calc_boll(closes)
    c = closes[-1]
    if up[-1] is not None and c >= up[-1]:
        boll_txt = "站上布林上轨"
    elif low[-1] is not None and c <= low[-1]:
        boll_txt = "跌破布林下轨"
    elif mid[-1] is not None and c >= mid[-1]:
        boll_txt = "布林中轨之上"
    else:
        boll_txt = "布林中轨之下"

    # WR（威廉）
    wr = calc_wr(highs, lows, closes)[-1]
    if wr is None:
        wr_txt = "WR —"
    elif wr >= 80:
        wr_txt = "WR=%.0f 超卖" % wr
    elif wr <= 20:
        wr_txt = "WR=%.0f 超买" % wr
    else:
        wr_txt = "WR=%.0f" % wr

    # BIAS（乖离率）
    bias6 = calc_bias(closes, 6)[-1]
    bias_txt = ("BIAS6=%+.1f%%" % bias6) if bias6 is not None else "BIAS6 —"

    # 量价关系
    vol_now = vols[-1]
    prev = vols[:-1]
    vol_avg = (sum(prev[-20:]) / len(prev[-20:])) if prev else 0.0
    ratio = (vol_now / vol_avg) if vol_avg > 0 else 0.0
    chg = pcts[-1] if pcts else 0.0
    if ratio >= 1.5 and chg > 0:
        vp_txt = "放量上涨（%.1f 倍量）" % ratio
    elif ratio >= 1.5 and chg < 0:
        vp_txt = "放量下跌（警惕出货，%.1f 倍量）" % ratio
    elif ratio <= 0.7 and chg > 0:
        vp_txt = "缩量上涨（量能不足）"
    elif ratio <= 0.7 and chg <= 0:
        vp_txt = "缩量调整（抛压减轻）"
    else:
        vp_txt = "量能平稳（%.1f 倍量）" % ratio

    # 信号评级（趋势类为主，摆动指标参考）
    score = 0
    if "金叉" in macd_txt or "多头" in macd_txt:
        score += 1
    if "死叉" in macd_txt or "空头" in macd_txt:
        score -= 1
    if "金叉" in kdj_txt:
        score += 1
    if "死叉" in kdj_txt:
        score -= 1
    if "上轨" in boll_txt or "中轨之上" in boll_txt:
        score += 1
    if "下轨" in boll_txt or "中轨之下" in boll_txt:
        score -= 1
    if "放量上涨" in vp_txt or "缩量调整" in vp_txt:
        score += 1
    if "放量下跌" in vp_txt or "缩量上涨" in vp_txt:
        score -= 1
    level = "偏多" if score >= 2 else ("偏空" if score <= -2 else "中性")

    return {
        "level": level,
        "macd": macd_txt,
        "kdj": kdj_txt,
        "rsi": rsi_txt,
        "boll": boll_txt,
        "wr": wr_txt,
        "bias": bias_txt,
        "vp": vp_txt,
    }


# ----------------------------- 工具函数 -----------------------------

def fmt_money(v):
    if v is None:
        return "—"
    v = float(v)
    if abs(v) >= 1e8:
        return "%.2f亿" % (v / 1e8)
    if abs(v) >= 1e4:
        return "%.0f万" % (v / 1e4)
    return "%.0f" % v


def fmt_time(v):
    if not v:
        return "—"
    s = str(v).zfill(6)
    return s[0:2] + ":" + s[2:4]


def qdate_to_ymd(qdate):
    s = str(int(qdate))
    return "%s-%s-%s" % (s[0:4], s[4:6], s[6:8])


def gain_score(gain):
    if gain is None:
        return 0
    if gain >= 5:
        return 4
    if gain >= 3:
        return 3
    if gain >= 2:
        return 2
    if gain >= 1:
        return 1
    return 0


def match_board(hybk, boards):
    if not hybk:
        return None
    for b in boards:
        if (b.get("f14") or "") == hybk:
            return b
    for b in boards:
        name = b.get("f14") or ""
        if name.startswith(hybk) or hybk.startswith(name[:4]):
            return b
    return None


# ----------------------------- 次日策略 -----------------------------

def build_strategy(s, lhb, bt, tech):
    tips = []

    lbc = s.get("lbc") or 0
    if lbc >= 4:
        tips.append("连板：%d 连板，高位板，只适合龙头博弈、严控仓位" % lbc)
    elif lbc == 3:
        tips.append("连板：3 连板，次日晋级与否看竞价与量能，破位即走")
    elif lbc == 2:
        tips.append("连板：2 连板，次日重点看能否换手晋级")
    else:
        tips.append("连板：首板，次日看能否放量换手晋级")

    fbt = s.get("fbt")
    if fbt and int(fbt) <= 93000:
        tips.append("封板：早盘即封，强度高")
    elif fbt and int(fbt) <= 103000:
        tips.append("封板：上午封板，强度中等")
    elif fbt:
        tips.append("封板：尾盘封板，强度偏弱，次日需放量确认")

    if lhb:
        net = lhb.get("net")
        if net is not None:
            if net > 0:
                tips.append("龙虎榜：净买入 %s（资金净流入）" % fmt_money(net))
            else:
                tips.append("龙虎榜：净卖出 %s（资金净流出，警惕）" % fmt_money(net))
        if lhb.get("explain"):
            tips.append("龙虎榜：%s" % lhb["explain"])
    else:
        tips.append("龙虎榜：未上榜（无席位数据）")

    if bt and (bt.get("amt") or 0) > 0:
        amt = bt.get("amt") or 0
        prem = bt.get("premium") or []
        avg_prem = sum(prem) / len(prem) if prem else 0.0
        line = "大宗：成交 %s" % fmt_money(amt)
        if prem:
            line += "，%s %.1f%%" % ("溢价" if avg_prem > 0 else "折价", avg_prem * 100)
        if bt.get("buyer_inst"):
            line += "，机构接货"
        tips.append(line)
    else:
        tips.append("大宗：当日无大宗交易")

    if tech:
        tips.append("技术面 [%s]：%s · %s · %s" % (tech["level"], tech["macd"], tech["boll"], tech["vp"]))
        tips.append("摆动指标：%s · %s · %s · %s" % (tech["kdj"], tech["rsi"], tech["wr"], tech["bias"]))

    p = s.get("price")
    stop = p * 0.95 if p else None
    tips.append("开盘：高开 >3%% 不追高，冲高回落破均价线观望")
    tips.append("开盘：平开/微高开，站稳昨涨停价之上再考虑")
    tips.append("开盘：低开跌破参考止损 %s 则放弃"
                % ("%.2f 元" % stop if stop else "位"))
    return tips


# ----------------------------- 主流程 -----------------------------

def main():
    print("正在确定目标交易日 ...")
    target = find_target_date()
    if not target:
        print("错误：无法确定上一交易日")
        sys.exit(1)
    print("复盘日：%s" % target)
    ymd = qdate_to_ymd(target)

    zt = fetch_zt_pool(target)
    if not zt or not zt.get("pool"):
        print("错误：未取到涨停池数据")
        sys.exit(1)
    pool = zt.get("pool") or []
    print("涨停池：%d 只" % len(pool))

    # 1) 按行业板块统计涨停数量
    sector_count = {}
    sector_stocks = {}
    for s in pool:
        hybk = s.get("hybk") or "其他"
        sector_count[hybk] = sector_count.get(hybk, 0) + 1
        sector_stocks.setdefault(hybk, []).append({
            "code": s.get("c"),
            "market": s.get("m"),
            "name": s.get("n"),
            "price": (float(s.get("p") or 0) / 1000.0),
            "zdp": s.get("zdp"),
            "lbc": s.get("lbc") or 0,
            "fbt": s.get("fbt"),
            "amount": s.get("amount"),
            "zbc": s.get("zbc") or 0,
            "hybk": hybk,
        })

    # 2) 行业板块涨幅榜
    print("正在抓取板块涨幅榜 ...")
    boards = fetch_board_list()

    # 3) 龙虎榜 + 大宗交易
    print("正在抓取龙虎榜 / 大宗交易 ...")
    lhb_map = fetch_lhb(ymd)
    bt_map = fetch_block_trade(ymd)

    # 4) 板块打分
    scored = []
    for hybk, cnt in sector_count.items():
        b = match_board(hybk, boards)
        gain = b.get("f3") if b else None
        score = cnt * 3 + gain_score(gain)
        scored.append({
            "hybk": hybk,
            "full_name": (b.get("f14") if b else hybk),
            "zt_count": cnt,
            "gain": gain,
            "score": score,
        })
    scored.sort(key=lambda x: (-x["score"], -(x["zt_count"] or 0)))
    top_sectors = scored[:2]

    if not top_sectors:
        print("错误：无法选出热门板块")
        sys.exit(1)

    # 5) 每个板块挑 2 只龙头
    picks = []
    for sec in top_sectors:
        stocks = sector_stocks.get(sec["hybk"], [])
        stocks.sort(key=lambda s: (-(s["lbc"] or 0), s["fbt"] or 999999, -(s["amount"] or 0)))
        picks.append({"sector": sec, "leaders": stocks[:2]})

    # 6) 计算每只龙头的技术面
    print("正在计算技术指标 ...")
    for p in picks:
        for s in p["leaders"]:
            klines = fetch_kline(s["code"], s["market"])
            closes, highs, lows, vols, pcts = parse_klines(klines)
            s["tech"] = compute_tech(closes, highs, lows, vols, pcts) if closes else None

    # 7) 生成 HTML 并发送
    html = build_html(target, picks, lhb_map, bt_map)
    subject = "当日热门板块复盘 " + now_cst().strftime("%Y-%m-%d")

    if send_email(subject, html):
        print("邮件发送成功！")
    else:
        print("错误：邮件发送失败")
        sys.exit(1)


# ----------------------------- 邮件 -----------------------------

def build_html(target, picks, lhb_map, bt_map):
    today = now_cst().strftime("%Y-%m-%d")
    review = qdate_to_ymd(target)

    parts = []
    parts.append("<html><head><meta charset='utf-8'>")
    parts.append("<style>"
                 "body{font-family:sans-serif;background:#f5f6fa;padding:20px;}"
                 ".wrap{max-width:780px;margin:0 auto;background:#fff;border-radius:12px;padding:30px;}"
                 "h1{font-size:20px;color:#2c3e50;}h2{font-size:16px;color:#2980b9;margin-top:26px;}"
                 ".sub{color:#95a5a6;font-size:12px;}"
                 "table{width:100%;border-collapse:collapse;margin-top:10px;}"
                 "th{background:#3498db;color:#fff;padding:9px;font-size:12px;}"
                 "td{padding:8px;font-size:12px;border-bottom:1px solid #eee;vertical-align:top;}"
                 "tr:nth-child(even){background:#f8f9fa;}"
                 ".up{color:#e74c3c;font-weight:bold;}.down{color:#27ae60;font-weight:bold;}"
                 ".tips{color:#555;font-size:12px;line-height:1.7;}"
                 ".foot{margin-top:20px;font-size:11px;color:#bdc3c7;text-align:center;}"
                 "</style></head><body><div class='wrap'>")

    parts.append("<h1>%s 当日热门板块及龙头复盘</h1>" % today)
    parts.append("<p class='sub'>复盘日：%s（当日） | 数据源：东方财富 | 仅供复盘参考，非投资建议</p>" % review)

    for i, p in enumerate(picks, 1):
        sec = p["sector"]
        gain_txt = ("%.2f%%" % sec["gain"]) if sec["gain"] is not None else "—"
        parts.append("<h2>热门板块 %d：%s（涨停 %d 家，涨幅 %s）</h2>" %
                     (i, sec["full_name"], sec["zt_count"], gain_txt))

        parts.append("<table><tr><th style='width:4%'>#</th><th style='width:13%'>股票</th>"
                     "<th style='width:8%'>代码</th><th style='width:8%'>涨停价</th>"
                     "<th style='width:7%'>涨幅</th><th style='width:5%'>连板</th>"
                     "<th>资金面 / 技术面 / 次日策略</th></tr>")

        for j, s in enumerate(p["leaders"], 1):
            code = s["code"] or "—"
            zdp = s["zdp"]
            zdp_txt = "%.2f%%" % zdp if zdp is not None else "—"
            clr = "up" if (zdp is not None and zdp >= 0) else "down"
            lhb = lhb_map.get(code)
            bt = bt_map.get(code)
            tips = build_strategy(s, lhb, bt, s.get("tech"))
            tips_html = "<div class='tips'>" + "<br>".join("· " + t for t in tips) + "</div>"

            parts.append("<tr><td>%d</td><td><b>%s</b></td><td>%s</td>"
                         "<td>%s</td><td class='%s'>%s</td><td>%d</td><td>%s</td></tr>"
                         % (j, s["name"], code, "%.2f" % s["price"], clr, zdp_txt,
                            s["lbc"], tips_html))
        parts.append("</table>")

    parts.append("<div class='foot'>AI 自动生成，不构成投资建议，据此操作风险自负<br>"
                 "Invest at your own risk</div>")
    parts.append("</div></body></html>")
    return "".join(parts)


def send_email(subject, html):
    if not SMTP_PASS:
        print("错误：SMTP_PASS 未设置（GitHub secret QQMAIL_AUTH 缺失或为空）")
        return False
    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = SMTP_USER
    msg["To"] = MAIL_TO
    try:
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30)
        s.login(SMTP_USER, SMTP_PASS)
        s.sendmail(SMTP_USER, [MAIL_TO], msg.as_string())
        s.quit()
        return True
    except Exception as e:
        print("发送异常：%s" % e)
        return False


if __name__ == "__main__":
    main()
