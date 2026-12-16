"""Polar Night SOL hourly sprint bot (agent-fun/bars-replay/v1).

Long-only trend follower built for a cold start: the 72-bar scoring
window arrives with no warm-up bars, so the bot buys a partial starter
slice of every symbol on the first bar, then lets measured trend
evidence raise, add, or remove positions. Design notes:

- Starter slice scales with first-bar breadth (share of symbols whose
  first close is at/above their first open), so a rising open is owned
  early while a falling open is only lightly paid for.
- Adds and entries need EMA separation, medium-horizon momentum, and
  Kaufman efficiency (net move over path length) on two lookbacks at
  once, which keeps ranging markets from flipping the EMA cross.
- Optional long-horizon discriminators (36-bar net displacement, a
  Donchian-style prior-high test, a 60-bar efficiency floor) can veto
  entries whose short-horizon "trend" is only one leg of a range.
- A snapback path (very high short-window efficiency with real
  momentum) re-admits V-shaped recoveries the long gates would delay,
  and an early-confirmation path raises starter slices within the
  first bars of a clean move so grind-ups are not under-owned.
- Exits sell the whole position: trend break with negative momentum
  through a stricter efficiency gate, a hard stop versus cost, an
  optional panic exit on a fast efficient drop, and an optional
  trailing give-back from the position's peak value ratio.
- A drawdown brake flattens everything and pauses entries, rebasing
  the equity peak to the flattened equity so it cannot re-fire in a
  loop. A late trade-count backstop rotates the weakest holding into
  the strongest symbol if fewer than 8 trades have filled.

Deterministic: no clock, no RNG, no environment reads; symbols are
iterated in hello order and every ranking tie breaks on the symbol
name. Standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units


class PolarBot:
    """Cold-start trend follower; parameters are swept offline and locked."""

    def __init__(self, **overrides):
        p = {
            # indicators
            "FAST_N": 7,
            "SLOW_N": 21,
            "MOM_N": 18,
            "ER_LONG": 32,
            "ER_MID": 18,
            "ER_SHORT": 12,
            "ER_XLONG": 60,
            # starter
            "STARTER_BASE": 0.40,
            "STARTER_BREADTH": 0.40,
            "STARTER_LAST": 5,
            # entries / top-ups
            "MIN_HIST": 4,
            "ENTRY_BAND": 0.0018,
            "TOPUP_BAND": 0.0008,
            "MOM_ENTRY": 0.004,
            "MOM_TOPUP": 0.0,
            "ER_ENTRY_LONG": 0.27,
            "ER_ENTRY_MID": 0.32,
            "ER_TOPUP_LONG": 0.20,
            "ER_TOPUP_MID": 0.24,
            "ER_ENTRY_XLONG": 0.21,   # <=0 disables the 60-bar gate
            "ER_TOPUP_XLONG": -1.0,
            "SIGN36_ENTRY": -9.0,     # <=-9 disables the displacement gate
            "SIGN36_TOPUP": -9.0,
            "DON_N": 0,               # 0 disables the prior-high test
            "DON_TOL": 0.0,
            "DON_TOPUP": 0,           # 1 = prior-high test also gates top-ups
            # snapback re-entry path
            "SNAP_ER_SHORT": 0.76,
            "SNAP_ER_MID": 0.10,
            "SNAP_MOM": 0.008,
            "SNAP_MODE": 2,           # 0 full bypass, 1 gates apply, 2 conditional
            "SNAP_DD": -0.08,         # mode 2: bypass only far below the 48-bar high
            # early-confirmation top-up path
            "EARLY_LAST": 20,
            "EARLY_MOM_N": 6,
            "EARLY_MOM": 0.002,
            "EARLY_ER_SHORT": 0.30,
            "EARLY_ER_LONG": 0.10,
            # sizing
            "STRONG_SLOT": 1.28,
            "STRONG_COUNT": 4,
            "TOPUP_DEADBAND": 0.02,
            # exits
            "EXIT_BAND": 0.0012,
            "MOM_EXIT": -0.0045,
            "ER_EXIT_LONG": 0.37,
            "ER_EXIT_MID": 0.24,
            "STOP_FRAC": 0.125,
            "PANIC_RET": -9.0,        # <=-9 disables the panic exit
            "PANIC_ER_SHORT": 0.0,
            "FAST_RET": -9.0,         # <=-9 disables the 6-bar fast exit
            "FAST_ER_SHORT": 0.55,
            "RIDE_PROFIT": 9.9,       # >=9 disables the shallow-dip ride-out
            "RIDE_DD": -0.07,
            "REENTRY_FRAC": 1.0,     # <1 sizes post-exit re-entries smaller
            "REENTRY_WINDOW": 24,
            "TRAIL_ARM": 9.9,         # >=9 disables the trailing give-back
            "TRAIL_GIVE": 0.07,
            # risk / guardrails
            "BRAKE_FRAC": 0.12,
            "BRAKE_PAUSE": 8,
            "BRAKE_MODE": 1,          # 0 flatten all, 1 sell underwater only
            "LAST_BUY_SEQ": 68,
            "SLIP_BUY": 1500,
        }
        p.update(overrides)
        self.p = p
        self.closes = {}        # symbol -> list of float closes, oldest first
        self.ema_fast = {}
        self.ema_slow = {}
        self.ever_held = set()
        self.peak_ratio = {}    # symbol -> best value/cost seen while held
        self.filled = 0
        self.peak_equity = None
        self.pause_until = -1
        self.backstop_buy = False
        self.last_exit = {}     # symbol -> tseq of its latest exit decision
        self.symbols = []

    # ---------- indicator helpers ----------

    def _ret(self, sym, bars):
        """Return over the last `bars` moves (fewer while history is short)."""
        hist = self.closes.get(sym) or []
        used = min(bars, len(hist) - 1)
        if used < 3:
            return None
        return hist[-1] / hist[-1 - used] - 1.0

    def _efficiency(self, sym, window):
        """Kaufman efficiency: |net move| / path length over up to `window` moves."""
        hist = self.closes.get(sym) or []
        moves_used = min(window, len(hist) - 1)
        if moves_used < 4:
            return None
        net = abs(hist[-1] - hist[-1 - moves_used])
        path = 0.0
        for i in range(len(hist) - moves_used, len(hist)):
            path += abs(hist[i] - hist[i - 1])
        if path <= 0.0:
            return None
        return net / path

    def _drawdown48(self, sym):
        """Close versus the highest close of the last 48 bars (<= 0)."""
        hist = self.closes.get(sym) or []
        if len(hist) < 3:
            return None
        return hist[-1] / max(hist[-48:]) - 1.0

    def _prior_high_ok(self, sym):
        """True when the close is at/near the highest close before this bar."""
        n = int(self.p["DON_N"])
        hist = self.closes.get(sym) or []
        if n <= 0 or len(hist) < 3:
            return True
        look = hist[-(n + 1):-1] if len(hist) > n else hist[:-1]
        if not look:
            return True
        return hist[-1] >= max(look) * (1.0 - self.p["DON_TOL"])

    def _signals(self, sym):
        p = self.p
        fast = self.ema_fast.get(sym)
        slow = self.ema_slow.get(sym)
        gap = (fast / slow - 1.0) if (fast and slow) else None
        return {
            "gap": gap,
            "mom": self._ret(sym, int(p["MOM_N"])),
            "er_long": self._efficiency(sym, int(p["ER_LONG"])),
            "er_mid": self._efficiency(sym, int(p["ER_MID"])),
            "er_short": self._efficiency(sym, int(p["ER_SHORT"])),
            "er_xlong": self._efficiency(sym, int(p["ER_XLONG"])),
            "ret36": self._ret(sym, 36),
            "ret_avail": self._ret(sym, min(36, max(0, len(self.closes.get(sym) or []) - 1))),
            "dd48": self._drawdown48(sym),
            "ret3": self._ret(sym, 3),
            "ret6": self._ret(sym, 6),
            "mom_early": self._ret(sym, int(p["EARLY_MOM_N"])),
            "don_ok": self._prior_high_ok(sym),
            "moves": max(0, len(self.closes.get(sym) or []) - 1),
        }

    @staticmethod
    def _ge(value, floor):
        return value is not None and value > floor

    def _long_gates_ok(self, sig, entry):
        """Long-horizon range-leg vetoes; each is inert when disabled."""
        p = self.p
        xl_floor = p["ER_ENTRY_XLONG"] if entry else p["ER_TOPUP_XLONG"]
        if xl_floor > 0 and sig["moves"] >= 18 and not self._ge(sig["er_xlong"], xl_floor):
            return False
        sign_floor = p["SIGN36_ENTRY"] if entry else p["SIGN36_TOPUP"]
        if sign_floor > -9 and sig["moves"] >= 18 and not (sig["ret_avail"] > sign_floor):
            return False
        if entry and int(p["DON_N"]) > 0 and not sig["don_ok"]:
            return False
        if not entry and int(p["DON_TOPUP"]) and int(p["DON_N"]) > 0 and not sig["don_ok"]:
            return False
        return True

    def _entry_ok(self, sig):
        p = self.p
        if sig["moves"] < int(p["MIN_HIST"]):
            return False
        if not self._ge(sig["gap"], p["ENTRY_BAND"]):
            return False
        if not self._ge(sig["mom"], p["MOM_ENTRY"]):
            return False
        steady = (self._ge(sig["er_long"], p["ER_ENTRY_LONG"])
                  and self._ge(sig["er_mid"], p["ER_ENTRY_MID"])
                  and self._long_gates_ok(sig, entry=True))
        snapback = (self._ge(sig["er_short"], p["SNAP_ER_SHORT"])
                    and self._ge(sig["er_mid"], p["SNAP_ER_MID"])
                    and self._ge(sig["mom"], p["SNAP_MOM"]))
        if snapback and int(p["SNAP_MODE"]) == 1:
            snapback = self._long_gates_ok(sig, entry=True)
        elif snapback and int(p["SNAP_MODE"]) == 2:
            deep_fall = (sig["moves"] >= 18 and sig["dd48"] is not None
                         and sig["dd48"] < p["SNAP_DD"])
            snapback = deep_fall or self._long_gates_ok(sig, entry=True)
        return steady or snapback

    def _topup_ok(self, sig, tseq):
        p = self.p
        if sig["moves"] < int(p["MIN_HIST"]):
            return False
        if not self._ge(sig["gap"], p["TOPUP_BAND"]):
            return False
        steady = (self._ge(sig["mom"], p["MOM_TOPUP"])
                  and self._ge(sig["er_long"], p["ER_TOPUP_LONG"])
                  and self._ge(sig["er_mid"], p["ER_TOPUP_MID"])
                  and self._long_gates_ok(sig, entry=False))
        early = (tseq <= int(p["EARLY_LAST"])
                 and self._ge(sig["mom_early"], p["EARLY_MOM"])
                 and self._ge(sig["er_short"], p["EARLY_ER_SHORT"])
                 and self._ge(sig["er_long"], p["EARLY_ER_LONG"]))
        return steady or early

    def _exit_reason(self, sym, sig, value, cost):
        p = self.p
        if cost > 0 and value < cost * (1.0 - p["STOP_FRAC"]):
            return "stop"
        if (p["PANIC_RET"] > -9 and sig["ret3"] is not None
                and sig["ret3"] < p["PANIC_RET"]
                and self._ge(sig["er_short"], p["PANIC_ER_SHORT"])):
            return "panic"
        peak = self.peak_ratio.get(sym)
        if (p["TRAIL_ARM"] < 9 and peak is not None and peak >= p["TRAIL_ARM"]
                and cost > 0 and value / cost <= peak - p["TRAIL_GIVE"]):
            return "trail"
        if (p["FAST_RET"] > -9 and sig["ret6"] is not None
                and sig["ret6"] < p["FAST_RET"]
                and self._ge(sig["er_short"], p["FAST_ER_SHORT"])):
            return "fast"
        if (sig["gap"] is not None and sig["gap"] < -p["EXIT_BAND"]
                and sig["mom"] is not None and sig["mom"] < p["MOM_EXIT"]
                and self._ge(sig["er_long"], p["ER_EXIT_LONG"])
                and self._ge(sig["er_mid"], p["ER_EXIT_MID"])):
            ride = (p["RIDE_PROFIT"] < 9 and cost > 0
                    and value > cost * (1.0 + p["RIDE_PROFIT"])
                    and sig["dd48"] is not None and sig["dd48"] > p["RIDE_DD"])
            return None if ride else "trend"
        return None

    # ---------- main callback ----------

    def on_batch(self, state, batch):
        p = self.p
        if not self.symbols:
            self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        tseq = state.seq - state.warmup_bars
        present = {}
        for bar in batch["bars"]:
            present[bar["symbol"]] = bar
            close = float(int(bar["c"]))
            hist = self.closes.setdefault(bar["symbol"], [])
            hist.append(close)
            af = 2.0 / (p["FAST_N"] + 1)
            aslow = 2.0 / (p["SLOW_N"] + 1)
            sym = bar["symbol"]
            self.ema_fast[sym] = close if sym not in self.ema_fast else \
                self.ema_fast[sym] + af * (close - self.ema_fast[sym])
            self.ema_slow[sym] = close if sym not in self.ema_slow else \
                self.ema_slow[sym] + aslow * (close - self.ema_slow[sym])
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        for sym in state.positions:
            self.ever_held.add(sym)

        equity = state.equity
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity

        orders = []
        held = [s for s in self.symbols if s in state.positions]
        values = {}
        for sym in held:
            pos = state.positions[sym]
            values[sym] = state.value(sym, pos.qty)
            if pos.cost > 0:
                ratio = values[sym] / pos.cost
                if ratio > self.peak_ratio.get(sym, 0.0):
                    self.peak_ratio[sym] = ratio
        for sym in list(self.peak_ratio):
            if sym not in state.positions:
                del self.peak_ratio[sym]

        sigs = {s: self._signals(s) for s in self.symbols}
        slot = equity // len(self.symbols) if self.symbols else 0

        # exits first: a trend break sells its own symbol before the
        # portfolio brake decides what else must go
        sold = set()
        for sym in held:
            pos = state.positions[sym]
            if self._exit_reason(sym, sigs[sym], values[sym], pos.cost):
                orders.append({"side": "sell", "symbol": sym, "qty": pos.qty,
                               "max_slippage_bps": 10000})
                sold.add(sym)
                self.last_exit[sym] = tseq

        # drawdown brake: cut what is underwater (or everything, mode 0),
        # pause entries, and rebase the peak so it cannot re-fire in a loop
        remaining = [s for s in held if s not in sold]
        if remaining and equity <= self.peak_equity * (1.0 - p["BRAKE_FRAC"]):
            for sym in remaining:
                pos = state.positions[sym]
                if int(p["BRAKE_MODE"]) == 0 or values[sym] < pos.cost:
                    orders.append({"side": "sell", "symbol": sym, "qty": pos.qty,
                                   "max_slippage_bps": 10000})
                    sold.add(sym)
            self.pause_until = tseq + int(p["BRAKE_PAUSE"])
            self.peak_equity = equity

        # trade-count backstop: rotate weakest holding into the strongest
        if self.backstop_buy and tseq <= int(p["LAST_BUY_SEQ"]) + 2:
            self.backstop_buy = False
            ranked = sorted(self.symbols,
                            key=lambda s: (-(sigs[s]["mom"] if sigs[s]["mom"] is not None else -9.0), s))
            for sym in ranked:
                if sym in sold or sym not in present:
                    continue
                room = state.weight_room(sym)
                want = slot - values.get(sym, 0)
                amount = min(max(want, slot // 3), room, state.cash)
                if amount >= MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": amount,
                                   "max_slippage_bps": 10000})
                    break
        elif tseq in (44, 52, 60, 66) and self.filled < 8:
            if held:
                weakest = min((s for s in held if s not in sold),
                              key=lambda s: ((sigs[s]["mom"] if sigs[s]["mom"] is not None else 9.0), s),
                              default=None)
                if weakest is not None:
                    orders.append({"side": "sell", "symbol": weakest,
                                   "qty": state.positions[weakest].qty,
                                   "max_slippage_bps": 10000})
                    sold.add(weakest)
                    self.backstop_buy = True
            else:
                self.backstop_buy = True

        if tseq > int(p["LAST_BUY_SEQ"]):
            return orders

        buys = []
        cash_left = state.cash

        # starter slices on the opening bars
        if tseq <= int(p["STARTER_LAST"]) and tseq > self.pause_until:
            priced = [s for s in self.symbols if s in present]
            if priced:
                green = sum(1 for s in priced
                            if int(present[s]["c"]) >= int(present[s]["o"]))
                frac = p["STARTER_BASE"] + p["STARTER_BREADTH"] * green / len(priced)
                for sym in priced:
                    if sym in state.positions or sym in self.ever_held or sym in sold:
                        continue
                    amount = min(int(slot * frac), state.weight_room(sym), cash_left)
                    if amount >= MIN_NOTIONAL:
                        buys.append((0.0, sym, amount, 10000))
                        cash_left -= amount

        # trend entries and top-ups
        if tseq > self.pause_until:
            confirmed = []
            for sym in self.symbols:
                if sym not in present or sym in sold:
                    continue
                if sym in state.positions:
                    if self._topup_ok(sigs[sym], tseq):
                        confirmed.append(sym)
                elif self._entry_ok(sigs[sym]):
                    confirmed.append(sym)
            ranked = sorted(confirmed,
                            key=lambda s: (-(sigs[s]["mom"] if sigs[s]["mom"] is not None else -9.0), s))
            strong = set(ranked[:int(p["STRONG_COUNT"])])
            for sym in ranked:
                target = slot * (p["STRONG_SLOT"] if sym in strong else 1.0)
                if sym not in state.positions:
                    since_exit = tseq - self.last_exit.get(sym, -10 ** 9)
                    if since_exit <= int(p["REENTRY_WINDOW"]):
                        target *= p["REENTRY_FRAC"]
                have = values.get(sym, 0)
                gap_amt = target - have
                if gap_amt <= target * p["TOPUP_DEADBAND"] and sym in state.positions:
                    continue
                amount = min(int(gap_amt), state.weight_room(sym), cash_left)
                if amount >= MIN_NOTIONAL:
                    buys.append((-(sigs[sym]["mom"] or 0.0), sym, amount, int(p["SLIP_BUY"])))
                    cash_left -= amount

        buys.sort(key=lambda b: (b[0], b[1]))
        seen = set()
        for _, sym, amount, slip in buys:
            if sym in seen:
                continue
            seen.add(sym)
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": amount,
                           "max_slippage_bps": slip})
        return orders


_BOT = PolarBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
