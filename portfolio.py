"""模拟操盘账本（$1000 纸面组合，随信号自动虚拟成交）。

规则：
  · 多空双向：信号转多则做多（qty>0），转空则做空（qty<0），无信号则不持仓
  · 加密目标：每 pair 按 side(±1) × target_pos(波动率定档) × 单腿上限，
    总名义（多空绝对值之和）夹在 现金+借款额度 以内
  · 空头口径：卖出所得计入现金，空头持仓以负 qty 记账，
    净值 = 现金 + Σ(qty×现价)，与多头同一恒等式，盈亏自洽
  · 每次 watch 轮询后 reconcile：目标 vs 当前持仓的差额按现价虚拟成交，
    成本 = 单边 5bp + 滑点 5bp（合计 10bp），成交记 ledger.jsonl
  · 推送带【账户】块：净值/现金/多空持仓/收益率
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


def load(book=None, cap: float | None = None) -> dict:
    bk = Path(book) if book else BOOK
    if bk.exists():
        try:
            return json.loads(bk.read_text())
        except Exception:
            pass
    c0 = TOTAL_USD if cap is None else float(cap)
    return {"cash": c0, "pos": {}, "equity0": c0, "opened": now()}


def save(b: dict, book=None) -> None:
    bk = Path(book) if book else BOOK
    bk.parent.mkdir(parents=True, exist_ok=True)
    bk.write_text(json.dumps(b, ensure_ascii=False, indent=1))


def record(trade: dict, ledger=None) -> None:
    lg = Path(ledger) if ledger else LEDGER
    lg.parent.mkdir(parents=True, exist_ok=True)
    with lg.open("a") as f:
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


def reconcile(targets: dict[str, float], prices: dict[str, float], book=None,
              ledger=None, cap: float | None = None, debt: float | None = None) -> tuple[list[str], dict]:
    """targets: {sym: 目标美元}，负值 = 目标空头。先卖(含开空)后买(含回补)，成本计入。

    空头以负 qty 记账；卖出（开空）现金流入，买入（回补）现金流出；
    净值 = 现金 + Σ(qty×现价)，多头空头共用同一恒等式。
    """
    b = load(book, cap)
    fills: list[str] = []
    debt_max = DEBT_MAX if debt is None else float(debt)

    def need_trade(cur_usd: float, tgt: float) -> bool:
        if tgt == 0.0 and abs(cur_usd) > 0:
            return abs(cur_usd) > 2.0                     # 清仓：还有 >2$ 就执行
        # 门槛：绝对 15$ 或 10% 取大 —— 挡掉 12$ 级微调，减少磨损（旧 2$/5% 太松）
        return abs(tgt - cur_usd) > max(15.0, 0.10 * max(abs(cur_usd), abs(tgt)))

    sells: list[tuple[str, float, float]] = []            # (sym, px, 卖出数量)
    buys: list[tuple[str, float, float]] = []             # (sym, px, 买入数量)
    for sym in sorted(set(b["pos"]) | set(targets)):
        px0 = prices.get(sym) or (b["pos"].get(sym, {}) or {}).get("cost")
        if not px0 or px0 <= 0:
            continue
        cur_qty = b["pos"].get(sym, {}).get("qty", 0.0)
        cur_usd = cur_qty * px0
        tgt = float(targets.get(sym, 0.0))
        if not need_trade(cur_usd, tgt):
            continue
        dq = tgt / px0 - cur_qty
        if dq < 0:
            sells.append((sym, px0, -dq))
        elif dq > 0:
            buys.append((sym, px0, dq))

    # 先卖：减多仓（实现盈亏）或开空（不实现），现金流入
    for sym, px0, qty in sells:
        st0 = b["pos"].get(sym) or {"qty": 0.0, "cost": px0}
        cur_qty, cost = st0["qty"], st0["cost"]
        left, cash_in, pnl = qty, 0.0, 0.0
        if cur_qty > 0:                                   # 先平多头
            cq = min(left, cur_qty)
            cash_in += cq * px0 * (1 - COST)
            pnl += cq * (px0 - cost)
            left -= cq
            cur_qty -= cq
        if left > 1e-12:                                  # 余量开空
            cash_in += left * px0 * (1 - COST)
            base = abs(min(cur_qty, 0.0))
            cost = (base * cost + left * px0) / (base + left) if base > 0 else px0
            cur_qty -= left
        b["cash"] += cash_in
        if abs(cur_qty) * px0 < 0.5:
            b["pos"].pop(sym, None)
        else:
            b["pos"][sym] = {"qty": cur_qty, "cost": cost}
        tag = "开空" if cur_qty < 0 else "卖"
        fills.append(f"{tag} {sym} {qty:.6g} @ {px0:,.4f}（{cash_in:.2f}$，已实现 {pnl:+.2f}$）")
        record(dict(ts=now(), side="short" if cur_qty < 0 else "sell", sym=sym,
                    qty=qty, px=px0, pnl=round(pnl, 2)), ledger)

    # 再买：回补空头（实现盈亏）或加多，受 现金+借款额度 约束按比例
    need = sum(qty * px0 for _, px0, qty in buys)
    k = min(1.0, max(0.0, (b["cash"] + debt_max)) / need) if need > 0 else 0.0
    for sym, px0, qty0 in buys:
        qty = qty0 * k
        if qty * px0 < 1:
            continue
        st0 = b["pos"].get(sym) or {"qty": 0.0, "cost": px0}
        cur_qty, cost = st0["qty"], st0["cost"]
        left, pnl = qty, 0.0
        if cur_qty < 0:                                   # 先回补空头
            cq = min(left, -cur_qty)
            pnl += cq * (cost - px0)
            left -= cq
            cur_qty += cq
        if left > 1e-12:                                  # 余量加多
            base = max(cur_qty, 0.0)
            cost = (base * cost + left * px0) / (base + left) if base > 0 else px0
            cur_qty += left
        b["cash"] -= qty * px0 * (1 + COST)
        if abs(cur_qty) * px0 < 0.5:
            b["pos"].pop(sym, None)
        else:
            b["pos"][sym] = {"qty": cur_qty, "cost": cost}
        tag = "回补" if pnl != 0 else "买"
        fills.append(f"{tag} {sym} {qty:.6g} @ {px0:,.4f}（{qty*px0:.2f}$，"
                     f"费用 {qty*px0*COST:.2f}$，已实现 {pnl:+.2f}$）")
        record(dict(ts=now(), side="cover" if pnl != 0 else "buy", sym=sym,
                    qty=qty, px=px0, pnl=round(pnl, 2)), ledger)

    save(b, book)
    return fills, mark(b, prices)


def account_lines(b: dict, prices: dict[str, float], title: str = "【账户 $1000 模拟】") -> str:
    st = mark(b, prices)
    longs = sum(q["qty"] * prices.get(s, q["cost"]) for s, q in b["pos"].items() if q["qty"] > 0)
    shorts = sum(-q["qty"] * prices.get(s, q["cost"]) for s, q in b["pos"].items() if q["qty"] < 0)
    L = [f"{title}净值 {st['equity']:.2f}$（{st['ret']*100:+.2f}%）　"
         f"现金 {st['cash']:.2f}$　多头 {longs:.0f}$ / 空头 {shorts:.0f}$"]
    for sym, q in b["pos"].items():
        px = prices.get(sym, q["cost"])
        qty = q["qty"]
        s = "多" if qty > 0 else "空"
        chg = (px / q["cost"] - 1) * 100 if qty > 0 else (q["cost"] / px - 1) * 100
        L.append(f"  · {sym:<8} {s} {abs(qty):.6g} ≈ {qty*px:.2f}$（现价 {px:,.4f}，"
                 f"成本 {q['cost']:,.4f}，{chg:+.1f}%）")
    if not b["pos"]:
        L.append("  · 空仓待信号")
    return "\n".join(L)
