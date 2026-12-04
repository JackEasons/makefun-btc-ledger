# BTC Ledger bot (agent-fun/btc-ledger/v1): dual-speed breakout entries with strength-scaled
# sizing, fast fade exits, trailing stops and an equity-drawdown budget breaker.
#
# Protocol: one JSON candle line in per asset-step on stdin, one JSON decision line out,
# flushed immediately. Prices are pBTC integer strings. Decisions: hold, or buy/sell a whole
# percent 20..100 of total holdings. Orders fill at the asset's next candle open with a 0.3%
# fee; the bot replicates the ledger exactly (integer pBTC math) from the lines it reads, so
# its sizing, drawdown tracking and stops all run on true balances.
#
# Determinism: all ledger math is integer; signal floats are rounded to a 1e-9 grid before
# any comparison, so two runs on the same candles give identical decisions.

import json
import math
import sys

STEP_MS = 900_000
PBTC = 10**12
ASSETS = ("ETH", "SOL", "RAY")

# --- strategy parameters (see STRATEGY.md) ---
DON_FAST = 48
DON_SLOW = 96
EXIT_N = 20
EMA_FAST = 16
EMA_SLOW = 96
EXIT_EMA_BAND = 0.002
EXIT_CONFIRM = 2
VOL_LOOK = 48
BASE_W = 0.6
STRENGTH_REF = 0.012
CAP = 1.0
VOL_REF = 0.003
STOP = 0.025
HARD_STOP = 0.06
MIN_HOLD = 10
COOLDOWN = 20
FIRST_FRAC = 0.4
PULLBACK_ENTRY = True
PULLBACK_WAIT = 12
DD_TRIP = 0.015
DD_MARGIN = 0.008
DD_FLAT = 40
DD_REENTRY_FRAC = 1.0
NO_BUY_LAST = 4
FORCE_TRADE_STEP = 140
MIN_HIST = 16
TOP_N = 3
N_STEPS = 288

HOLD = {"action": "hold"}


def _value(q, p):
    return q * p // PBTC


def _after_fee(x):
    return x * 9970 // 10000


def _q9(x):
    """Round a signal float to a 1e-9 grid so last-ulp libm differences cannot flip a decision."""
    return round(x * 1e9) / 1e9


class Bot:
    def __init__(self):
        self.btc = PBTC
        self.qty = {a: 0 for a in ASSETS}
        self.pending = {}
        self.latest_close = {}
        self.closes = {a: [] for a in ASSETS}
        self.ema_f = {a: None for a in ASSETS}
        self.ema_s = {a: None for a in ASSETS}
        self.pos_peak = {a: 0 for a in ASSETS}
        self.entry_px = {a: 0 for a in ASSETS}
        self.entry_step = {a: -10**9 for a in ASSETS}
        self.cool_until = {a: -1 for a in ASSETS}
        self.tranche = {a: 0 for a in ASSETS}
        self.exit_peak = {a: 0 for a in ASSETS}
        self.armed_until = {a: -1 for a in ASSETS}
        self.exit_votes = {a: 0 for a in ASSETS}
        self.t0 = None
        self.step_idx = -1
        self.cur_t = None
        self.equity_peak = PBTC
        self.dd_worst = 0.0
        self.dd_budget = DD_TRIP
        self.flat_until = -1
        self.tripped = False
        self.trades = 0
        self.forced = False

    def _process_fill(self, asset, t, open_):
        pend = self.pending.pop(asset, None)
        if pend is None:
            return
        side, amount, decided_t = pend
        if t != decided_t + STEP_MS:
            return
        if side == "buy":
            q = _after_fee(amount) * PBTC // open_
            if q == 0:
                return
            old_q = self.qty[asset]
            self.btc -= amount
            self.qty[asset] += q
            if old_q == 0:
                self.entry_px[asset] = open_
                self.entry_step[asset] = self.step_idx
                self.pos_peak[asset] = self.latest_close.get(asset, open_)
            else:
                self.entry_px[asset] = (self.entry_px[asset] * old_q + open_ * q) // (old_q + q)
            self.trades += 1
        else:
            gross = _value(amount, open_)
            self.btc += _after_fee(gross)
            self.qty[asset] -= amount
            if self.qty[asset] <= 0:
                self.qty[asset] = 0
                # remember the peak close of the closed position: re-entry must break above it
                self.exit_peak[asset] = self.pos_peak[asset] or self.latest_close.get(asset, 0)
                self.pos_peak[asset] = 0
                self.entry_px[asset] = 0
                self.tranche[asset] = 0
                self.cool_until[asset] = self.step_idx + COOLDOWN
            self.trades += 1

    def _equity(self):
        e = self.btc
        for a in ASSETS:
            q = self.qty[a]
            if q > 0 and a in self.latest_close:
                e += _value(q, self.latest_close[a])
        return e

    def _pending_buy_spend(self):
        return sum(v[1] for v in self.pending.values() if v[0] == "buy")

    def _weight(self, asset, E):
        q = self.qty[asset]
        if q <= 0 or asset not in self.latest_close:
            return 0.0
        return _value(q, self.latest_close[asset]) / E

    def _vol(self, asset):
        cs = self.closes[asset]
        rets = [math.log(cs[i] / cs[i - 1]) for i in range(max(1, len(cs) - VOL_LOOK), len(cs))]
        if len(rets) < 6:
            return VOL_REF
        mu = sum(rets) / len(rets)
        return _q9(math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)))

    def _strength(self, asset):
        es = self.ema_s[asset]
        return _q9(self.closes[asset][-1] / es - 1.0) if es else -1e9

    def _breakout(self, asset, n):
        cs = self.closes[asset]
        if len(cs) <= n:
            return False
        return cs[-1] >= max(cs[-1 - n:-1])

    def _target(self, asset):
        vol = self._vol(asset)
        vscale = min(1.4, max(0.45, VOL_REF / vol)) if vol > 0 else 1.0
        s = self._strength(asset)
        sscale = min(1.3, max(0.4, 0.4 + 0.6 * (s / STRENGTH_REF))) if s > 0 else 0.4
        frac = DD_REENTRY_FRAC if self.tripped else 1.0
        return BASE_W * vscale * sscale * frac

    def _exit_signal(self, asset):
        cs = self.closes[asset]
        c = cs[-1]
        if len(cs) > EXIT_N and c <= min(cs[-1 - EXIT_N:-1]):
            return True
        if self.ema_s[asset] and c < self.ema_s[asset] * (1.0 - EXIT_EMA_BAND):
            return True
        if self.ema_f[asset] and self.ema_s[asset] and self.ema_f[asset] < self.ema_s[asset] and c < self.ema_f[asset]:
            return True
        return False

    def _order(self, asset, side, pct, E, t):
        want = E * pct // 100
        if side == "buy":
            avail = self.btc - self._pending_buy_spend()
            if want > avail:
                if avail < E * 20 // 100:
                    return HOLD
                pct = max(20, int(avail * 100 // E))
                want = E * pct // 100
                if want > avail:
                    return HOLD
            self.pending[asset] = ("buy", want, t)
            return {"action": "buy", "pct": pct}
        else:
            if self.qty[asset] <= 0:
                return HOLD
            q = want * PBTC // self.latest_close[asset]
            if q == 0:
                return HOLD
            q = min(q, self.qty[asset])
            self.pending[asset] = ("sell", q, t)
            return {"action": "sell", "pct": pct}

    def decide(self, asset, t, o, h, l, c):
        if self.t0 is None:
            self.t0 = t
        if self.cur_t is None or t != self.cur_t:
            if self.cur_t is not None:
                e = self._equity()
                if e > self.equity_peak:
                    self.equity_peak = e
                    self.tripped = False
                    self.dd_budget = DD_TRIP
                dd = 1.0 - e / self.equity_peak
                if dd > self.dd_worst:
                    self.dd_worst = dd
                if dd > self.dd_budget and self.step_idx >= self.flat_until and any(self.qty[a] > 0 for a in ASSETS):
                    self.flat_until = self.step_idx + DD_FLAT
                    self.tripped = True
                    self.dd_budget = self.dd_worst + DD_MARGIN
            self.cur_t = t
            self.step_idx = (t - self.t0) // STEP_MS
        k = self.step_idx

        self._process_fill(asset, t, o)
        self.latest_close[asset] = c
        self.closes[asset].append(c)
        for d, span in ((self.ema_f, EMA_FAST), (self.ema_s, EMA_SLOW)):
            alpha = 2.0 / (span + 1.0)
            d[asset] = c if d[asset] is None else d[asset] + alpha * (c - d[asset])
        if self.qty[asset] > 0 and c > self.pos_peak[asset]:
            self.pos_peak[asset] = c

        E = self._equity()
        if E <= 0 or asset in self.pending:
            return HOLD
        holding = self.qty[asset] > 0
        w_cur = self._weight(asset, E)
        breaker = k < self.flat_until
        no_buy = k >= N_STEPS - NO_BUY_LAST
        hist_ok = len(self.closes[asset]) >= MIN_HIST

        if self.trades == 0 and not self.forced and k >= FORCE_TRADE_STEP and not holding:
            if asset == "ETH" and not breaker and not no_buy:
                self.forced = True
                self.tranche[asset] = 1
                return self._order(asset, "buy", 20, E, t)

        if holding:
            held = k - self.entry_step[asset]
            stop_hit = self.pos_peak[asset] > 0 and c < self.pos_peak[asset] * (1.0 - STOP)
            hard_hit = self.entry_px[asset] > 0 and c < self.entry_px[asset] * (1.0 - HARD_STOP)
            if stop_hit or hard_hit or breaker:
                self.exit_votes[asset] = 0
                return self._order(asset, "sell", 100, E, t)
            if held >= MIN_HOLD and self._exit_signal(asset):
                self.exit_votes[asset] += 1
                if self.exit_votes[asset] >= EXIT_CONFIRM:
                    self.exit_votes[asset] = 0
                    return self._order(asset, "sell", 100, E, t)
            else:
                self.exit_votes[asset] = 0
            if self.tranche[asset] == 1 and not no_buy:
                confirmed = self._breakout(asset, DON_SLOW) or self._strength(asset) > STRENGTH_REF
                # or a pullback to the fast EMA while the trend is intact: add into weakness
                dip_add = (held >= 6 and self.ema_f[asset] and c <= self.ema_f[asset] * 1.002
                           and c > self.ema_s[asset] and self._strength(asset) > 0)
                target = self._target(asset)
                if (confirmed or dip_add) and target - w_cur >= 0.20:
                    self.tranche[asset] = 2
                    pct = max(20, min(100, int(round((target - w_cur) * 100))))
                    return self._order(asset, "buy", pct, E, t)
            return HOLD

        if breaker or no_buy or not hist_ok or k < self.cool_until[asset]:
            return HOLD
        if not (self.ema_s[asset] and c > self.ema_s[asset]):
            return HOLD
        # after an exit, only re-enter above the closed position's peak close: no buying back
        # into the same range that just stopped the bot out
        if self.exit_peak[asset] and c < self.exit_peak[asset]:
            return HOLD
        fast_bo = self._breakout(asset, DON_FAST)
        slow_bo = self._breakout(asset, DON_SLOW)
        if PULLBACK_ENTRY:
            if fast_bo:
                self.armed_until[asset] = k + PULLBACK_WAIT
            armed = k <= self.armed_until[asset]
            dip = self.ema_f[asset] and c <= self.ema_f[asset] * 1.002
            if not (armed and (dip or slow_bo)):
                return HOLD
        else:
            if not (fast_bo or slow_bo):
                return HOLD
        ranked = [a for a in ASSETS if self.qty[a] > 0 or (len(self.closes[a]) >= MIN_HIST and self.ema_s[a] and self.closes[a][-1] > self.ema_s[a] and (self._breakout(a, DON_FAST) or self._breakout(a, DON_SLOW)))]
        ranked.sort(key=lambda a: -self._strength(a))
        if asset not in ranked[:TOP_N]:
            return HOLD
        total_w = sum(self._weight(a, E) for a in ASSETS)
        target = self._target(asset)
        room = CAP - total_w
        if room < 0.20:
            return HOLD
        if slow_bo:
            want = min(target, room)
            self.tranche[asset] = 2
        else:
            want = min(target * FIRST_FRAC, room)
            self.tranche[asset] = 1
        pct = max(20, min(100, int(round(want * 100))))
        return self._order(asset, "buy", pct, E, t)


def _parse(line):
    try:
        d = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    asset, t = d.get("asset"), d.get("t")
    if asset not in ASSETS or type(t) is not int:
        return None
    out = []
    for key in ("open", "high", "low", "close"):
        v = d.get(key)
        if not (isinstance(v, str) and v.isascii() and v.isdigit() and 0 < len(v) <= 20):
            return None
        out.append(int(v))
    if out[0] <= 0 or out[3] <= 0:
        return None
    return asset, t, out[0], out[1], out[2], out[3]


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        parsed = _parse(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        decision = HOLD if parsed is None else bot.decide(*parsed)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


main()
