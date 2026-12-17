"""实时机会监控（不依赖对话，可常驻）。

每 N 分钟：拉 gate 实时价 + 最新资金费率 → 算动量/ carry 状态 → 只在"状态变化"时告警。

用法：
  python watch.py --once            # 单次检查，只打印
  python watch.py --once --commit   # 单次检查并落状态
  python watch.py --loop --interval 300   # 常驻，5 分钟一轮

告警渠道（按需设环境变量，全都不设就只写文件+系统通知）：
  WEBHOOK_URL   POST JSON {"text": "..."}（钉钉/飞书/Server酱/自建皆可）
  NTFY_TOPIC    推送到 ntfy.sh/NTFY_TOPIC（手机装 ntfy 即可收）
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

try:
    import portfolio as PF
except Exception:
    PF = None

BASE = Path(os.environ.get("CW_HOME") or (Path(__file__).resolve().parent / "state"))
DATA = BASE / "data"
PAPER = BASE / "paper"
STATE = PAPER / "state.json"
ALERTS = PAPER / "alerts.jsonl"
LOG = PAPER / "watch.log"
PAPER.mkdir(parents=True, exist_ok=True)

PAIRS = tuple(x.strip().upper() for x in os.environ.get(
    "CW_PAIRS",
    "BTC_USDT,ETH_USDT,SOL_USDT,BNB_USDT,XRP_USDT,DOGE_USDT,ADA_USDT,AVAX_USDT,LINK_USDT"
).split(",") if x.strip())
CARRY_MIN_ANN = float(os.environ.get("CW_CARRY_MIN", "5.0") or 5.0)  # 资金费率年化低于这个数，carry 不值得上
DEEP_PANIC = -0.30       # 距 MA200 低于此值视为深度超跌（提示别抄底）

# ---- 信号配置（默认值 = 窗口集成过半，回测里唯一"参数面平坦"的方案）----
# CW_MOM_WINS    集成窗口，默认 20,30,90（3 窗过半 = 需 2 个窗口同向）
# CW_MOM_MODE    ensemble=窗口集成过半 | single=只看 CW_MOM_WIN 单窗
# CW_CONFIRM     2 = 连续 3 日同向才建仓（3 日假突破率 −20pp，换手腰斩）
# CW_VOL_TARGET  >0 时给仓位建议 = min(1, 目标年化波动/20日已实现波动)，0=关闭
MOM_WINS = [int(x) for x in os.environ.get("CW_MOM_WINS", "20,30,90").split(",") if x.strip()]
MOM_MODE = os.environ.get("CW_MOM_MODE", "ensemble").strip().lower()
MOM_SINGLE = int(os.environ.get("CW_MOM_WIN", "20"))   # 单窗模式默认 20：BTC 1.395 vs 30日 1.230
CONFIRM = int(os.environ.get("CW_CONFIRM", "0") or 0)
VOL_TARGET = float(os.environ.get("CW_VOL_TARGET", "0") or 0)
POS_CAP = float(os.environ.get("CW_POS_CAP", "0.35") or 0.35)     # 单腿名义上限（占总资金）
LEV_MAX = float(os.environ.get("CW_LEV", "1") or 1)               # 最大杠杆，只在强信号启用
BAND = float(os.environ.get("CW_BAND", "0.05") or 0.05)           # 多空中性死区：票数在 50%±BAND 内不建仓，防震荡反复
MAX_DD = float(os.environ.get("CW_MAX_DD", "0.30") or 0)          # 净值回撤熔断线（0=关闭）；触线当日清仓停手
HALT = PAPER / "halt.json"
CASH_MIN = float(os.environ.get("CW_CASH_MIN", "0.15") or 0.15)   # 现金底仓，永不满仓
LEV_GATE = float(os.environ.get("CW_LEV_GATE", "0.75") or 0.75)   # 仓位建议≥此值才上杠杆

# ── 美股腿（独立 $1000 账本，多空双向，看准机会才入场）──
US_CAP_USD = float(os.environ.get("CW_US_CAP", "1000") or 0)        # 0=关闭美股腿
US_POS_CAP = float(os.environ.get("CW_US_POS_CAP", "0.40") or 0.40) # 单腿名义上限（占美股额度）
US_VOL_TARGET = float(os.environ.get("CW_US_VOL_TARGET", "0.30") or 0)
US_TOPK = int(os.environ.get("CW_US_TOPK", "5") or 5)
US_LEV = float(os.environ.get("CW_US_LEV", "1") or 1)
US_LEV_GATE = float(os.environ.get("CW_US_LEV_GATE", "0.85") or 0.85)
US_CASH_MIN = float(os.environ.get("CW_US_CASH_MIN", "0.15") or 0.15)
US_DEBT_MAX = float(os.environ.get("CW_US_DEBT_MAX", "0") or 0)
US_MAX_DD = float(os.environ.get("CW_US_MAX_DD", "0.30") or 0)
US_MOM_WINS = [int(x) for x in os.environ.get("CW_US_MOM_WINS", "20,60,120").split(",") if x.strip()]


BN_BASE = os.environ.get("CW_BN_BASE", "https://data-api.binance.vision")


def bn_symbol(pair: str) -> str:
    """BTC_USDT -> BTCUSDT（币安现货/合约的统一符号）。"""
    return pair.replace("_", "").upper()


def bn(path: str):
    """币安公共数据镜像（vision 域，无需 key；fapi/api.binance.com 在机房 IP 会超时）。

    vision 域偶发 SSL UNEXPECTED_EOF（连接被提前关掉），带 Connection: close 禁用
    keep-alive 复用，并对失败做一次重试。
    """
    last = None
    for _ in range(2):
        try:
            req = urllib.request.Request(
                f"{BN_BASE}{path}",
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json",
                         "Connection": "close"})
            with urllib.request.urlopen(req, timeout=18) as r:
                return json.loads(r.read().decode())
        except Exception as e:      # noqa: BLE001 - 换连接重试一次即可
            last = e
    raise last


def api(path: str):
    req = urllib.request.Request(
        f"https://api.gateio.ws/api/v4{path}",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def history(pair: str, limit: int = 300) -> pd.Series:
    """日线收盘（含当日未收盘那根）。币安现货优先，gate 回退。"""
    try:
        d = bn(f"/api/v3/klines?symbol={bn_symbol(pair)}&interval=1d&limit={limit}")
        idx = [pd.Timestamp(int(x[0]), unit="ms", tz="UTC").tz_localize(None) for x in d]
        return pd.Series([float(x[4]) for x in d], index=idx)
    except Exception:
        d = api(f"/spot/candlesticks?currency_pair={pair}&interval=1d&limit={limit}")
        idx = [pd.Timestamp(int(x[0]), unit="s", tz="UTC").tz_localize(None) for x in d]
        return pd.Series([float(x[2]) for x in d], index=idx)


def snap(pair: str) -> dict:
    s = history(pair, 300)
    try:
        last = float(bn(f"/api/v3/ticker/price?symbol={bn_symbol(pair)}")["price"])
    except Exception:
        try:
            last = float(api(f"/spot/tickers?currency_pair={pair}")[0]["last"])
        except Exception:
            last = float(s.iloc[-1])

    arr = s.to_numpy(dtype=float).copy()
    arr[-1] = last                      # 当日用实时价替代未收盘的收盘价
    n = len(arr)
    wins = [MOM_SINGLE] if MOM_MODE == "single" else MOM_WINS

    def vote(k: int = 0) -> float:
        """k=0 今日，k=1 前一日…；k 是"往前数第几天"。返回看多窗口占比。"""
        i = n - 1 - k
        if i < max(wins):
            return 0.0
        ref = arr[i]
        return sum(1.0 for w in wins if ref > arr[i - w]) / len(wins)

    v_now = vote(0)
    # 连续 CONFIRM 日同向（含今日）——回测里 3 日假突破率降 20pp、换手腰斩
    conf_ok = all(vote(k) > 0.5 for k in range(CONFIRM + 1))
    conf_dn = all(vote(k) < 0.5 for k in range(CONFIRM + 1))
    long = v_now >= 0.5 + BAND and conf_ok
    short = v_now <= 0.5 - BAND and conf_dn
    ma200 = float(s.iloc[-200:].mean())
    # 趋势过滤：多头只在 MA200 之上、空头只在 MA200 之下——防逆大势开仓
    side = (1 if (long and last > ma200)
            else (-1 if (short and last < ma200) else 0))

    # 触发价：集成模式下 = 各窗口触发价的中位数（价格站上它 = 过半窗口翻多）
    trig = {f"trigger{w}": float(arr[n - 1 - w]) for w in wins}
    triggers = sorted(trig.values())
    trig_ens = triggers[len(triggers) // 2] if len(triggers) % 2 else \
        (triggers[len(triggers) // 2 - 1] + triggers[len(triggers) // 2]) / 2

    # 20 日已实现年化波动 → 仓位建议（波动率目标）；多空共用同一套定档
    rets = pd.Series(arr[-21:]).pct_change().dropna()
    rv = float(rets.std()) * (365 ** 0.5) if len(rets) > 1 else 0.0
    tpos = 0.0
    if side:
        # 仓位档位化：只取 0.25/0.5/0.75/1.0 四档，避免 rv 小幅漂移就改仓（治微调磨损）
        tpos = (max(0.25, round(min(1.0, VOL_TARGET / rv) * 4) / 4)
                if (VOL_TARGET > 0 and rv > 0) else 1.0)

    try:
        fr = sorted(api(f"/futures/usdt/funding_rate?contract={pair}&limit=60"),
                    key=lambda x: int(x["t"]))
        cum20 = sum(float(x["r"]) for x in fr[-20:])
        # 年化必须按真实结算间隔算：币安是 8h/次（早年也有 4h/1h），用时间戳推，别硬编码 20 期/年
        ts20 = [int(x["t"]) for x in fr[-20:]]          # gate.io 时间戳是「秒」
        if len(ts20) >= 2:
            step_h = (ts20[-1] - ts20[-2]) / 3600.0 or 8.0
            hours = (ts20[-1] - ts20[0]) / 3600.0 + step_h
            ann20 = cum20 / hours * 24 * 365 * 100 if hours > 0 else 0.0
            if abs(ann20) > 1000:                        # 兜底：口径异常就退回 8h/次假设
                ann20 = cum20 / (len(ts20) * 8.0) * 24 * 365 * 100
        else:
            ann20 = 0.0
    except Exception:
        cum20, ann20 = 0.0, 0.0

    # carry 入仓：做空收正费率、做多收负费率 → 顺 carry 加一档；逆 carry 降一档。
    # 这是不增加方向风险的纯增强，所以不受 MA200/tpos 之外的条件限制。
    if side and tpos > 0 and abs(ann20) >= CARRY_MIN_ANN:
        favor = (side < 0 and ann20 > 0) or (side > 0 and ann20 < 0)
        tpos = (min(1.0, tpos + 0.25) if favor else max(0.25, tpos - 0.25))

    return dict(
        pair=pair, ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        price=last,
        ma200_dev=last / float(s.iloc[-200:].mean()) - 1,
        ret30=last / float(s.iloc[-31]) - 1,
        ret90=last / float(s.iloc[-91]) - 1,
        mom30=bool(last > float(s.iloc[-31])),
        mom90=bool(last > float(s.iloc[-91])),
        trigger30=float(s.iloc[-31]), trigger90=float(s.iloc[-91]),
        vote=round(v_now, 3), confirm=CONFIRM, conf_ok=bool(conf_ok), long=bool(long),
        short=bool(short), side=int(side), conf_dn=bool(conf_dn),
        trigger_ens=float(trig_ens), rv20=round(rv, 4), target_pos=tpos,
        cum20=cum20, ann20=ann20, carry=bool(cum20 > 0),
    )



# ==================== 美股轮动腿（L189 动量 / 前5 / 42交易日调仓）====================
US_POOL = {
    "XLK": "etf", "XLE": "etf", "XLF": "etf", "XLV": "etf", "XLI": "etf",
    "XLY": "etf", "XLP": "etf", "SMH": "etf", "IWM": "etf", "GLD": "etf",
    "AAPL": "stocks", "MSFT": "stocks", "GOOGL": "stocks", "AMZN": "stocks",
    "NVDA": "stocks", "META": "stocks", "TSLA": "stocks", "AMD": "stocks",
    "AVGO": "stocks", "NFLX": "stocks", "JPM": "stocks",
    "SPY": "etf", "QQQ": "etf",
}
US_LOOKBACK, US_TOPK, US_REBAL = 189, 5, 42
US_ANCHOR_DEFAULT = "2026-11-09"          # 回测最后一次调仓日，作为实盘锚点
US_CACHE = BASE / "us_cache.json"
US_STATE = BASE / "us_state.json"
US_PAPER = BASE / "paper_us"
US_BOOK = US_PAPER / "portfolio.json"
US_LEDGER = US_PAPER / "ledger.jsonl"


def _get(url: str, hdr: dict) -> bytes:
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read()


def _via_nasdaq(sym: str, ac: str, today: str) -> list[float]:
    j = json.loads(_get(f"https://api.nasdaq.com/api/quote/{sym}/chart?"
                        f"assetclass={ac}&fromdate=2021-06-01&todate={today}", {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/122.0",
        "Accept": "application/json", "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/"}))
    return [float(x["z"]["close"]) for x in j["data"]["chart"]]


def _via_yahoo(sym: str) -> list[float]:
    j = json.loads(_get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?"
                        f"range=5y&interval=1d", {"User-Agent": "Mozilla/5.0"}))
    res = j["chart"]["result"][0]
    closes = res["indicators"]["quote"][0]["close"]
    return [float(x) for x in closes if x is not None]


def _via_stooq(sym: str) -> list[float]:
    txt = _get(f"https://stooq.com/q/d/l/?s={sym.lower()}.us&i=d",
               {"User-Agent": "Mozilla/5.0"}).decode("utf-8", "ignore")
    out = []
    for line in txt.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) >= 5:
            try:
                out.append(float(parts[4]))
            except ValueError:
                pass
    return out


def us_close(sym: str, ac: str = "stocks") -> list[float]:
    """多源回退：nasdaq（机房 IP 可能被 Akamai 拦）→ yahoo → stooq。按天缓存。"""
    cache = {}
    if US_CACHE.exists():
        try:
            cache = json.loads(US_CACHE.read_text())
        except Exception:
            cache = {}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    hit = cache.get(sym)
    if hit and hit.get("day") == today and hit.get("closes"):
        return hit["closes"]
    tries = (("nasdaq", lambda: _via_nasdaq(sym, ac, today)),
             ("yahoo", lambda: _via_yahoo(sym)),
             ("stooq", lambda: _via_stooq(sym)))
    for name, fn in tries:
        try:
            closes = fn()
            if len(closes) > US_LOOKBACK + 5:
                cache[sym] = {"day": today, "closes": closes, "src": name}
                US_CACHE.parent.mkdir(parents=True, exist_ok=True)
                US_CACHE.write_text(json.dumps(cache))
                return closes
        except Exception as e:
            logline(f"us {sym} {name} fail: {str(e)[:60]}")
        time.sleep(0.5)
    return hit["closes"] if hit else []          # 全挂就用旧缓存


def us_decision() -> dict:
    """返回 {hold, next_rebal, changed, moved_in, moved_out, note}。hold=实际持仓目标：调仓日=新 top，其余=冻结存档（42 交易日轮动，不追每日 live 榜）。"""
    scores = {}
    for sym, ac in US_POOL.items():
        c = us_close(sym, ac)
        if len(c) > US_LOOKBACK + 5:
            scores[sym] = c[-1] / c[-1 - US_LOOKBACK] - 1
        time.sleep(0.15)
    if len(scores) < 15:
        return dict(hold=[], next_rebal="?", changed=False, moved_in=[], moved_out=[],
                    note=f"美股数据不足({len(scores)}/23)，跳过")
    top = sorted(scores, key=scores.get, reverse=True)[:US_TOPK]
    st = {}
    if US_STATE.exists():
        try:
            st = json.loads(US_STATE.read_text())
        except Exception:
            st = {}
    anchor = pd.Timestamp(st.get("anchor", US_ANCHOR_DEFAULT))
    old = st.get("hold") or top
    bd = pd.bdate_range(anchor, periods=US_REBAL + 1)
    next_rebal = bd[-1].strftime("%Y-%m-%d")
    changed, moved_in, moved_out = False, [], []
    today = pd.Timestamp(datetime.now(timezone.utc).date())
    if today >= bd[-1]:                        # 到调仓日：换仓并前移锚点
        moved_in = [x for x in top if x not in old]
        moved_out = [x for x in old if x not in top]
        changed = bool(moved_in or moved_out) or not st.get("hold")
        st = dict(anchor=today.strftime("%Y-%m-%d"), hold=top)
        US_STATE.parent.mkdir(parents=True, exist_ok=True)
        US_STATE.write_text(json.dumps(st))
        nd = pd.bdate_range(today, periods=US_REBAL + 1)
        next_rebal = nd[-1].strftime("%Y-%m-%d")
    else:
        st.setdefault("hold", top)
        if not US_STATE.exists():
            US_STATE.parent.mkdir(parents=True, exist_ok=True)
            US_STATE.write_text(json.dumps(st))
    return dict(hold=st["hold"], next_rebal=next_rebal, changed=changed,
                moved_in=moved_in, moved_out=moved_out,
                note=f"{'调仓日到了' if changed else '未到调仓日，继续持有'}")


def us_signals() -> tuple[dict, list, str]:
    """美股腿信号：多窗口动量定方向、20 日波动定档，只取信号最强的前 US_TOPK。
    "看准机会"= 三个窗口里至少 2/3 同向才入场，没方向就空仓等。"""
    rows = []
    for sym, ac in US_POOL.items():
        c = us_close(sym, ac)
        if len(c) < max(US_MOM_WINS) + 2:
            continue
        votes = sum(1 for w in US_MOM_WINS if c[-1] / c[-1 - w] - 1 > 0)
        frac = votes / len(US_MOM_WINS)
        r = [c[i] / c[i - 1] - 1 for i in range(-21, 0)]
        rv = (sum(x * x for x in r) / len(r)) ** 0.5 * (252 ** 0.5) if r else 0.0
        score = 0.5 * (c[-1] / c[-21] - 1) + 0.3 * (c[-1] / c[-61] - 1) + 0.2 * (c[-1] / c[-121] - 1)
        side = 1 if frac >= 2 / 3 else (-1 if frac <= 1 / 3 else 0)
        ma200 = sum(c[-200:]) / 200 if len(c) >= 200 else None
        if ma200 and ((side > 0 and c[-1] < ma200) or (side < 0 and c[-1] > ma200)):
            side = 0   # 趋势过滤：不逆 MA200 开仓
        rows.append(dict(sym=sym, px=c[-1], score=score, rv=rv, side=side, vote=frac))
        time.sleep(0.12)
    if not rows:
        return {}, [], "美股数据取不到"
    # 多空分开选：按 |score| 取前 N 会让弱势股霸占全部名额 → 组合清一色单边、分散度 0。
    # 改成多头/空头各自排序各取一半，再互相补齐，让组合天然带对冲。
    longs = sorted([r0 for r0 in rows if r0["side"] > 0], key=lambda x: x["score"], reverse=True)
    shorts = sorted([r0 for r0 in rows if r0["side"] < 0], key=lambda x: x["score"])
    half = max(1, US_TOPK // 2)
    take_l = longs[:half]
    take_s = shorts[:half]
    if len(take_l) + len(take_s) < US_TOPK:      # 一边不够，用另一边的次优补满
        rest = sorted(longs[half:] + shorts[half:],
                      key=lambda x: abs(x["score"]), reverse=True)
        for r0 in rest:
            if len(take_l) + len(take_s) >= US_TOPK:
                break
            (take_l if r0["side"] > 0 else take_s).append(r0)
    elig = take_l + take_s
    targets = {}
    for r0 in elig:
        t = min(1.0, US_VOL_TARGET / r0["rv"]) if (US_VOL_TARGET > 0 and r0["rv"] > 0) else 1.0
        lev = US_LEV if t >= US_LEV_GATE else 1.0
        t = max(0.25, round(t * 4) / 4)   # 同样档位化
        r0["tpos"] = t
        targets[r0["sym"]] = US_CAP_USD * US_POS_CAP * t * lev * r0["side"]
    gross = sum(abs(v) for v in targets.values())
    cap = US_CAP_USD * (1 - US_CASH_MIN) + US_DEBT_MAX
    if gross > cap > 0:
        k = cap / gross
        targets = {s0: v * k for s0, v in targets.items()}
    note = (f"取 {len(elig)} 只（池 {len(rows)} 只）" if elig
            else f"无明确方向（已评 {len(rows)} 只），空仓等机会")
    return targets, elig, note


def decision_lines(cur_all: dict, us_memo: tuple | None = None) -> str:
    """每次推送都带的『当下决策』块。us_memo=(picks, note) 美股腿决策。"""
    L = ["【当下决策】"]
    for pair, c in cur_all.items():
        sd = int(c.get("side") or (1 if c.get("long") else 0))
        pos = f"仓位{c['target_pos']*100:.0f}%" if c.get("target_pos") else "满仓"
        if sd > 0:
            L.append(f"· {pair} 做多({pos})，跌破 {c['trigger_ens']:,.0f} 离场")
        elif sd < 0:
            L.append(f"· {pair} 做空({pos})，涨破 {c['trigger_ens']:,.0f} 平空")
        else:
            L.append(f"· {pair} 空仓，翻多需收盘> {c['trigger_ens']:,.0f}"
                     f"（现 {c['price']:,.0f}，距 {(c['trigger_ens']/c['price']-1)*100:+.0f}%）"
                     f"，翻空需收盘< {c['trigger_ens']:,.0f}")
        if c["ann20"] >= CARRY_MIN_ANN:
            L.append(f"· {pair} carry 可上（费率年化 {c['ann20']:.1f}%≥{CARRY_MIN_ANN:.0f}%）")
    picks, unote = (us_memo or ([], "美股腿未运行"))
    if picks:
        L.append("· 美股：" + "，".join(
            f"{r0['sym']}{'多' if r0['side'] > 0 else '空'}{r0['tpos']*100:.0f}%"
            f"(票{r0['vote']*100:.0f}%)" for r0 in picks))
    else:
        L.append(f"· 美股：{unote}")
    return "\n".join(L)


def label(st: dict) -> str:
    v = st.get("vote")
    if st.get("short"):
        return "空"
    if v is None:                      # 老状态文件兼容
        return "多" if (st["mom30"] and st["mom90"]) else ("半" if st["mom30"] else "空仓")
    if st.get("long"):
        return "多" if v >= 1 else "多半"
    return "观望"


def diff(prev: dict | None, cur: dict) -> list[str]:
    """只报状态变化，不报数值波动。"""
    msgs = []
    if prev is None:
        msgs.append(f"[首次] {cur['pair']} 状态 {label(cur)}，价 {cur['price']:,.0f}")
        return msgs

    if label(prev) != label(cur):
        arrow = {"空": "做空", "观望": "观望", "多半": "多半仓", "多": "满仓"}
        p = label(prev); c = label(cur)
        extra = ""
        if cur.get("vote") is not None:
            extra = f"　票数 {cur['vote']*100:.0f}%"
            if cur.get("target_pos") is not None and cur.get("side"):
                extra += (f"　建议{'空' if cur['side'] < 0 else '多'}头仓位 "
                          f"{cur['target_pos']*100:.0f}%（20日波动 {cur['rv20']*100:.0f}%）")
            if CONFIRM and not cur.get("conf_ok") and cur["vote"] > 0.5:
                extra += f"　待 {CONFIRM} 日确认"
            if CONFIRM and not cur.get("conf_dn") and not cur.get("short") and cur["vote"] < 0.5:
                extra += f"　待 {CONFIRM} 日确认（空）"
        msgs.append(
            f"【动量翻仓】{cur['pair']} {arrow.get(p, p)} → {arrow.get(c, c)}{extra}　"
            f"价 {cur['price']:,.0f}（30日 {cur['ret30']*100:+.1f}%，距MA200 {cur['ma200_dev']*100:+.1f}%）")

    # carry 只在"值得上"的门槛上判，避免 1% 年化也喊
    prev_ok = prev["carry"] and prev["ann20"] >= CARRY_MIN_ANN
    cur_ok = cur["carry"] and cur["ann20"] >= CARRY_MIN_ANN
    if cur_ok and not prev_ok:
        msgs.append(f"【carry 可上】{cur['pair']} 20日费率年化 {cur['ann20']:.2f}%（≥{CARRY_MIN_ANN}%）")
    elif prev_ok and not cur_ok:
        why = "费率转负" if not cur["carry"] else f"年化降到 {cur['ann20']:.2f}%"
        msgs.append(f"【carry 该撤】{cur['pair']} {why}")

    if cur["ma200_dev"] <= DEEP_PANIC and prev["ma200_dev"] > DEEP_PANIC:
        msgs.append(f"【深度超跌】{cur['pair']} 距MA200 {cur['ma200_dev']*100:.1f}%——按规则不抄底，等趋势回来")
    return msgs


def notify(title: str, body: str) -> None:
    # 1) 系统通知（仅 macOS；Altare/Linux 直接跳过）
    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["osascript", "-e",
                 f'display notification {json.dumps(body)} with title {json.dumps(title)} sound name "Glass"'],
                capture_output=True, timeout=10)
        except Exception:
            pass
    # 2) ntfy
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            # title 走 query 参数（UTF-8 百分号编码）：放 header 会因 latin-1 编码失败，
            # 中文标题会一直报 "codec can't encode characters"。
            qs = urllib.parse.urlencode({"title": title, "tags": "chart_with_upwards_trend"})
            req = urllib.request.Request(
                f"https://ntfy.sh/{urllib.parse.quote(topic)}?{qs}", data=body.encode())
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:
            logline(f"ntfy fail: {e}")
    # 3) 自定义 webhook
    url = os.environ.get("WEBHOOK_URL")
    if url:
        try:
            # 钉钉标准格式：text 必须是对象；关键词"小多"置于首行保证安全设置匹配
            kw = os.environ.get("CW_DING_KEYWORD", "小多")
            msg = f"{kw}｜{title}\n{body}"
            payload = json.dumps({"msgtype": "text", "text": {"content": msg}}).encode()
            req = urllib.request.Request(url, data=payload,
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:
            logline(f"webhook fail: {e}")


def is_halted() -> bool:
    """当日是否已触发熔断（UTC 日）。"""
    try:
        d = json.loads(HALT.read_text())
        return d.get("day") == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return False


def logline(s: str) -> None:
    PAPER.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {s}\n")


def once(commit: bool, verbose: bool = True) -> list[str]:
    prev_all = json.loads(STATE.read_text()) if STATE.exists() else {}
    cur_all: dict[str, dict] = {}
    out: list[str] = []
    for pair in PAIRS:
        try:
            c = snap(pair)
        except Exception as e:
            logline(f"snap {pair} fail: {e}")
            continue
        cur_all[pair] = c
        m = diff(prev_all.get(pair), c)
        out.extend(m)
        if verbose and not m:
            vt = ""
            if c.get("vote") is not None:
                vt = f"票数{c['vote']*100:3.0f}%"
                if c.get("conf_ok") is False and c["vote"] > 0.5:
                    vt += f"(待{CONFIRM}日确认)"
                if c.get("conf_dn") is False and c.get("short") is False and c["vote"] < 0.5:
                    vt += f"(空待{CONFIRM}日确认)"
                if c.get("side"):
                    vt += f" 仓位{c['target_pos']*100:.0f}%"
            print(f"  {pair} {label(c):2s} {vt} 价{c['price']:>10,.0f} "
                  f"30日{c['ret30']*100:+6.1f}% 距MA200{c['ma200_dev']*100:+6.1f}% "
                  f"费率年化{c['ann20']:+6.2f}%")
    if commit and cur_all:
        merged = {**prev_all, **cur_all}
        STATE.write_text(json.dumps(merged, ensure_ascii=False, indent=1))
    us_memo = ([], "美股腿未运行")
    prices = {p0["pair"]: p0["price"] for p0 in cur_all.values()}
    acct = None
    if PF is not None and cur_all and os.environ.get("CW_SIM", "1") == "1":
        try:
            # 风控熔断：净值回撤触线 → 当日强制清仓、不再开新仓（防空头被单边暴涨打爆）
            _m = None
            try:
                _m = PF.mark(PF.load(), prices)
            except Exception:
                pass
            _hit = bool(MAX_DD > 0 and _m and _m["ret"] <= -MAX_DD)
            if _hit and not is_halted():
                HALT.write_text(json.dumps({"day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                                            "equity": _m["equity"], "ret": _m["ret"]}))
                out.append(f"【风控熔断】净值 {_m['equity']:.2f}$，回撤 {_m['ret']*100:.1f}% "
                           f"触及 -{MAX_DD*100:.0f}%，今日全部平仓并停止开仓")
            # 币安腿：多空双向。每 pair 由 side(±1) 定方向、target_pos 定档位 × 单腿上限，
            # 强信号才上杠杆；永不满仓——总名义（多头与空头绝对值相加）夹在可用额度内，
            # 超出按比例缩。
            targets = {}
            if not (_hit or is_halted()):
                for p0 in cur_all.values():
                    p = p0["pair"]
                    t = float(p0.get("target_pos") or 0.0)
                    sd = int(p0.get("side") or 0)
                    if sd == 0 or t <= 0 or p not in prices:
                        continue
                    lev = LEV_MAX if t >= LEV_GATE else 1.0
                    targets[p] = PF.TOTAL_USD * POS_CAP * t * lev * sd
            gross = sum(abs(v) for v in targets.values())
            # 上限 = 可用现金（含借款额度）− 现金底仓；借款额度为 0 时就是纯现货口径
            cap_gross = PF.TOTAL_USD * (1 - CASH_MIN) + PF.DEBT_MAX
            if gross > cap_gross > 0:
                k = cap_gross / gross
                targets = {s0: v * k for s0, v in targets.items()}
            fills, acct = PF.reconcile(targets, prices)
            for f0 in fills:
                out.append("【模拟成交】" + f0)
            # ---- 美股腿：独立 $1000 账本，多空双向 ----
            if US_CAP_USD > 0:
                try:
                    us_tg, us_pick, us_note = us_signals()
                    for r0 in us_pick:
                        prices[r0["sym"]] = r0["px"]
                    # 旧持仓（可能已不在 pick 里）也要定价，否则平不掉
                    for s0 in PF.load(US_BOOK, US_CAP_USD)["pos"]:
                        if s0 not in prices:
                            cc = us_close(s0, US_POOL.get(s0, "stocks"))
                            if cc:
                                prices[s0] = cc[-1]
                    _um = PF.mark(PF.load(US_BOOK, US_CAP_USD), prices)
                    if US_MAX_DD > 0 and _um["ret"] <= -US_MAX_DD:
                        us_tg = {}
                        out.append(f"【美股熔断】净值 {_um['equity']:.2f}$，回撤 "
                                   f"{_um['ret']*100:.1f}% 触及 -{US_MAX_DD*100:.0f}%，今日清仓")
                    us_fills, _ = PF.reconcile(us_tg, prices, US_BOOK, US_LEDGER,
                                               US_CAP_USD, US_DEBT_MAX)
                    for f0 in us_fills:
                        out.append("【美股成交】" + f0)
                    us_memo = (us_pick, us_note)
                except Exception as e:
                    logline(f"us leg fail: {e}")
                    us_memo = ([], "美股腿异常")
        except Exception as e:
            logline(f"portfolio fail: {e}")
    if out:
        for m in out:
            logline("ALERT " + m)
            with ALERTS.open("a") as f:
                f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    "msg": m}, ensure_ascii=False) + "\n")
            print("  >> " + m)
        # 只要没有真成交（含熔断清仓）就不推送，避免刷屏
        trade = [m for m in out if ("成交" in m or "熔断" in m)]
        if trade:
            body = decision_lines(cur_all, us_memo) + "\n\n【变化】\n" + "\n".join(out)
            if PF is not None:
                body = (PF.account_lines(PF.load(), prices)
                        + "\n\n" + PF.account_lines(PF.load(US_BOOK, US_CAP_USD), prices,
                                                     "【美股 $1000 模拟】")
                        + "\n\n" + body)
            notify("加密机会监控", body)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int,
                    default=int(os.environ.get("CW_INTERVAL", "300")))
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    if a.loop:
        logline(f"watcher start, interval={a.interval}s, pairs={PAIRS}")
        while True:
            try:
                print(f"\n[{datetime.now().strftime('%m-%d %H:%M:%S')}]")
                once(commit=True, verbose=not a.quiet)
            except Exception as e:
                logline(f"loop err: {e}")
            time.sleep(a.interval)
    else:
        print(f"检查 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        alerts = once(commit=a.commit, verbose=True)
        if not alerts:
            print("  => 无状态变化，维持现状。")


if __name__ == "__main__":
    main()