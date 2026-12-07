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

BASE = Path(os.environ.get("CW_HOME") or (Path(__file__).resolve().parent / "state"))
DATA = BASE / "data"
PAPER = BASE / "paper"
STATE = PAPER / "state.json"
ALERTS = PAPER / "alerts.jsonl"
LOG = PAPER / "watch.log"

PAIRS = tuple(x.strip().upper() for x in os.environ.get("CW_PAIRS", "BTC_USDT,ETH_USDT").split(",") if x.strip())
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


def api(path: str):
    req = urllib.request.Request(
        f"https://api.gateio.ws/api/v4{path}",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def history(pair: str, limit: int = 300) -> pd.Series:
    """直接从 gate 拉日线收盘（含当日未收盘那根），永远新鲜，不依赖本地 csv。"""
    d = api(f"/spot/candlesticks?currency_pair={pair}&interval=1d&limit={limit}")
    idx = [pd.Timestamp(int(x[0]), unit="s", tz="UTC").tz_localize(None) for x in d]
    return pd.Series([float(x[2]) for x in d], index=idx)


def snap(pair: str) -> dict:
    s = history(pair, 300)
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
    long = v_now > 0.5 and conf_ok

    # 触发价：集成模式下 = 各窗口触发价的中位数（价格站上它 = 过半窗口翻多）
    trig = {f"trigger{w}": float(arr[n - 1 - w]) for w in wins}
    triggers = sorted(trig.values())
    trig_ens = triggers[len(triggers) // 2] if len(triggers) % 2 else \
        (triggers[len(triggers) // 2 - 1] + triggers[len(triggers) // 2]) / 2

    # 20 日已实现年化波动 → 仓位建议（波动率目标）
    rets = pd.Series(arr[-21:]).pct_change().dropna()
    rv = float(rets.std()) * (365 ** 0.5) if len(rets) > 1 else 0.0
    tpos = 0.0
    if long:
        tpos = round(min(1.0, VOL_TARGET / rv), 2) if (VOL_TARGET > 0 and rv > 0) else 1.0

    fr = sorted(api(f"/futures/usdt/funding_rate?contract={pair}&limit=60"),
                key=lambda x: int(x["t"]))
    cum20 = sum(float(x["r"]) for x in fr[-20:])
    ann20 = cum20 * (365 / 20) * 100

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
        trigger_ens=float(trig_ens), rv20=round(rv, 4), target_pos=tpos,
        cum20=cum20, ann20=ann20, carry=bool(cum20 > 0),
    )


def label(st: dict) -> str:
    v = st.get("vote")
    if v is None:                      # 老状态文件兼容
        return "多" if (st["mom30"] and st["mom90"]) else ("半" if st["mom30"] else "空")
    if v <= 0:
        return "空"
    if not st.get("long"):
        return "半" if v >= 0.5 else "小半"
    return "多" if v >= 1 else "大半"


def diff(prev: dict | None, cur: dict) -> list[str]:
    """只报状态变化，不报数值波动。"""
    msgs = []
    if prev is None:
        msgs.append(f"[首次] {cur['pair']} 状态 {label(cur)}，价 {cur['price']:,.0f}")
        return msgs

    if label(prev) != label(cur):
        arrow = {"空": "空仓", "小半": "小仓位", "半": "半仓", "大半": "大半仓", "多": "满仓"}
        p = label(prev); c = label(cur)
        extra = ""
        if cur.get("vote") is not None:
            extra = f"　票数 {cur['vote']*100:.0f}%"
            if cur.get("target_pos") is not None and cur["long"]:
                extra += f"　建议仓位 {cur['target_pos']*100:.0f}%（20日波动 {cur['rv20']*100:.0f}%）"
            if CONFIRM and not cur.get("conf_ok") and cur["vote"] > 0.5:
                extra += f"　待 {CONFIRM} 日确认"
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
            req = urllib.request.Request(
                f"https://ntfy.sh/{urllib.parse.quote(topic)}",
                data=body.encode(), headers={"Title": title, "Tags": "chart_with_upwards_trend"})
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
                if c.get("long"):
                    vt += f" 仓位{c['target_pos']*100:.0f}%"
            print(f"  {pair} {label(c):2s} {vt} 价{c['price']:>10,.0f} "
                  f"30日{c['ret30']*100:+6.1f}% 距MA200{c['ma200_dev']*100:+6.1f}% "
                  f"费率年化{c['ann20']:+6.2f}%")
    if commit and cur_all:
        merged = {**prev_all, **cur_all}
        STATE.write_text(json.dumps(merged, ensure_ascii=False, indent=1))
    for m in out:
        logline("ALERT " + m)
        with ALERTS.open("a") as f:
            f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "msg": m}, ensure_ascii=False) + "\n")
        print("  >> " + m)
        notify("加密机会监控", m)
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