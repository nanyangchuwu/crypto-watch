"""模拟操盘账本（$1000 纸面组合，随信号自动虚拟成交）。

规则：
  · 资金 50/50：加密 $500 + 美股 $500
  · 加密目标：动量 long 的币均分加密额度（BTC/ETH 各半仓则各 25%）；carry 当前不启用
  · 美股目标：调仓日更新后的 5 只均分美股额度
  · 每次 watch 轮询后 reconcile：目标 vs 当前持仓的差额按现价虚拟成交，
    成本 = 单边 5bp + 滑点 5bp（合计 10bp），成交记 ledger.jsonl
  · 推送带【账户】块：净值/现金/持仓/收益率
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

TOTAL_USD = 1000.0
CRYPTO_CAP = TOTAL_USD * 0.5      # 旧均分口径，已由 watch.py 的 POS_CAP×target_pos 取代
US_CAP = TOTAL_USD * 0.5          # 美股腿额度（CW_US=0 时不参与）
COST = 10e-4                      # 单边综合成本（手续费+滑点）
DEBT_MAX = float(os.environ.get("CW_DEBT_MAX", "0") or 0)   # 允许的负现金上限（杠杆借款额度）
_SD = Path(os.environ.get("CW_HOME") or (Path(__file__).resolve().parent / "state")) / "paper"
BOOK = _SD / "portfolio.json"
LEDGER = _SD / "ledger.jsonl"

UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def load() -> dict:
    if BOOK.exists():
        try:
            return json.loads(BOOK.read_text())
        except Exception:
            pass
    return {"cash": TOTAL_USD, "pos": {}, "equity0": TOTAL_USD, "opened": now()}


def save(b: dict) -> None:
    BOOK.parent.mkdir(parents=True, exist_ok=True)
    BOOK.write_text(json.dumps(b, ensure_ascii=False, indent=1))


def record(trade: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as f:
        f.write(json.dumps(trade, ensure_ascii=False) + "\n")


def us_price(sym: str) -> float | None:
    """nasdaq /info 接口：primaryData.lastSalePrice 形如 '$428.76'。"""
    for i in range(2):
        try:
            ac = "etf" if sym in ("SPY","QQQ","XLK","XLE","XLF","XLV","XLI","XLY",
                                  "XLP","SMH","IWM","GLD") else "stocks"
            r = urllib.request.urlopen(urllib.request.Request(
                f"https://api.nasdaq.com/api/quote/{sym}/info?assetclass={ac}",
                headers={**UA, "Origin": "https://www.nasdaq.com",
                         "Referer": "https://www.nasdaq.com/"}), timeout=20)
            j = json.loads(r.read())
            raw = (j.get("data") or {}).get("primaryData", {}).get("lastSalePrice", "")
            return float(str(raw).replace("$", "").replace(",", ""))
        except Exception:
            time.sleep(1.5)
    return None


def mark(b: dict, prices: dict[str, float]) -> dict:
    mv = sum(q["qty"] * prices.get(sym, q["cost"]) for sym, q in b["pos"].items())
    eq = b["cash"] + mv
    return {"cash": round(b["cash"], 2), "mv": round(mv, 2), "equity": round(eq, 2),
            "ret": round(eq / b["equity0"] - 1, 4)}


def reconcile(targets: dict[str, float], prices: dict[str, float]) -> tuple[list[str], dict]:
    """targets: {sym: 目标美元}. 先卖后买，成本计入。返回(成交描述, 账户状态)。"""
    b = load()
    fills: list[str] = []

    def drift_ok(sym: str, cur_usd: float, tgt: float) -> bool:
        if tgt == 0.0 and cur_usd > 0:
            return cur_usd > 2.0                     # 清仓：只要还有 >2$ 就执行
        if tgt > cur_usd:
            return tgt - cur_usd > max(2.0, 0.05 * cur_usd)
        return cur_usd - tgt > max(2.0, 0.05 * tgt)  # 减仓缓冲

    # 先卖（减仓/清仓）
    for sym in list(b["pos"].keys()):
        px0 = prices.get(sym, b["pos"][sym]["cost"])   # 缺价时按成本价兜底，避免整块抛异常
        cur_usd = b["pos"][sym]["qty"] * px0
        tgt = targets.get(sym, 0.0)
        if tgt < cur_usd and drift_ok(sym, cur_usd, tgt):
            sell_usd = cur_usd - tgt
            qty = min(b["pos"][sym]["qty"], sell_usd / max(px0, 1e-9))
            proceeds = qty * px0 * (1 - COST)
            b["cash"] += proceeds
            avg = b["pos"][sym]["cost"]
            pnl = qty * (px0 - avg)
            b["pos"][sym]["qty"] -= qty
            if b["pos"][sym]["qty"] * px0 < 0.5:
                del b["pos"][sym]
            fills.append(f"卖 {sym} {qty:.6g} @ {px0:,.4f}（费用 {qty*px0*COST:.2f}$，"
                         f"已实现 {pnl:+.2f}$）")
            record(dict(ts=now(), side="sell", sym=sym, qty=qty, px=px0, pnl=round(pnl, 2)))
    # 再买（按目标缺口，现金约束下按比例）
    buys = []
    for sym, tgt in targets.items():
        cur_usd = b["pos"].get(sym, {}).get("qty", 0.0) * prices.get(sym, 0.0)
        gap = tgt - cur_usd
        if gap > 1 and sym in prices and prices[sym] > 0 and drift_ok(sym, cur_usd, tgt):
            buys.append((sym, gap))
    need = sum(g for _, g in buys)
    # 现金约束：允许透支到 -DEBT_MAX（杠杆借款额度），DEBT_MAX=0 即纯现货不透支
    k = min(1.0, max(0.0, (b["cash"] + DEBT_MAX)) / need) if need > 0 else 0.0
    for sym, gap in buys:
        spend = gap * k
        qty = spend / (prices[sym] * (1 + COST))
        b["cash"] -= qty * prices[sym] * (1 + COST)
        old = b["pos"].get(sym)
        if old:
            tot = old["qty"] + qty
            b["pos"][sym] = {"qty": tot, "cost": (old["qty"]*old["cost"] + qty*prices[sym]) / tot}
        else:
            b["pos"][sym] = {"qty": qty, "cost": prices[sym]}
        fills.append(f"买 {sym} {qty:.6g} @ {prices[sym]:,.4f}（{spend:.2f}$，费用 {spend*COST:.2f}$）")
        record(dict(ts=now(), side="buy", sym=sym, qty=qty, px=prices[sym]))
    save(b)
    return fills, mark(b, prices)


def account_lines(b: dict, prices: dict[str, float]) -> str:
    st = mark(b, prices)
    L = [f"【账户 $1000 模拟】净值 {st['equity']:.2f}$（{st['ret']*100:+.2f}%）　"
         f"现金 {st['cash']:.2f}$"]
    for sym, q in b["pos"].items():
        px = prices.get(sym, q["cost"])
        L.append(f"  · {sym:<6} {q['qty']:.6g} ≈ {q['qty']*px:.2f}$（现价 {px:,.4f}，"
                 f"成本 {q['cost']:,.4f}，{(px/q['cost']-1)*100:+.1f}%）")
    return "\n".join(L)
