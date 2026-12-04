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
#
# v2: parameters re-tuned by a robustness-weighted search (practice score plus bootstrap /
# down / high-vol / chop / rotation medians); drawdown breaker no longer liquidates in the
# final steps when the drawdown is already sunk into the score.

import json
import math
import sys

STEP_MS = 900_000
PBTC = 10**12
ASSETS = ("ETH", "SOL", "RAY")

DEFAULTS = {'don_fast': 48, 'don_slow': 96, 'exit_n': 20, 'ema_fast': 16, 'ema_slow': 96, 'exit_ema_band': 0.004, 'exit_confirm': 3, 'vol_look': 48, 'base_w': 0.5, 'strength_ref': 0.008, 'cap': 1.0, 'vol_ref': 0.003, 'stop': 0.025, 'hard_stop': 0.05, 'min_hold': 10, 'cooldown': 20, 'first_frac': 0.4, 'pullback_entry': True, 'pullback_wait': 12, 'dd_trip': 0.015, 'dd_margin': 0.016, 'dd_flat': 40, 'dd_reentry_frac': 1.0, 'no_buy_last': 6, 'force_trade_step': 140, 'min_hist': 16, 'top_n': 2, 'reentry_peak': 0.99, 'dip_add': True, 'dip_add_held': 6, 'dip_add_band': 1.002, 'entry_dip_band': 1.0035, 'tranche2_gap': 0.15, 'trend_band': 0.0, 'assets': 'ETH,SOL', 'vscale_lo': 0.6, 'vscale_hi': 1.4, 'sscale_lo': 0.6, 'sscale_hi': 1.4, 'sscale_slope': 0.8, 'exit_ema_cross': True, 'force_asset': 'ETH', 'dd_budget_reset': True, 'dd_endgame_off': 16, 'entry_mode': 'pullback', 'min_strength': 0.0, 'slow_full': True, 'stop_arm': 0.015, 'armed_band': 0.998, 'vscale_pow': 2.0, 'dd_trend_filter': False, 'dd_partial': 0.0}


def _value(q, p):
    return q * p // PBTC


def _after_fee(x):
    return x * 9970 // 10000


def _q9(x):
    return round(x * 1e9) / 1e9


class Bot:
    def __init__(self):
        p = dict(DEFAULTS)
        self.p = p
        self.assets = tuple(a for a in p["assets"].split(",") if a in ASSETS)
        self.reset()

    def reset(self):
        p = self.p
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
        self.dd_budget = p["dd_trip"]
        self.flat_until = -1
        self.tripped = False
        self.trades = 0
        self.forced = False
        self._bo_cache = {}
        self._vol_cache = {}
        self.partial_done = {a: False for a in ASSETS}
        self.trip_dd = 0.0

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
                self.exit_peak[asset] = self.pos_peak[asset] or self.latest_close.get(asset, 0)
                self.pos_peak[asset] = 0
                self.entry_px[asset] = 0
                self.tranche[asset] = 0
                self.cool_until[asset] = self.step_idx + int(self.p["cooldown"])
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
        p = self.p
        cs = self.closes[asset]
        key = (asset, len(cs))
        got = self._vol_cache.get(key)
        if got is not None:
            return got
        v = int(p["vol_look"])
        rets = [math.log(cs[i] / cs[i - 1]) for i in range(max(1, len(cs) - v), len(cs))]
        if len(rets) < 6:
            val = p["vol_ref"]
        else:
            mu = sum(rets) / len(rets)
            val = _q9(math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)))
        self._vol_cache[key] = val
        return val

    def _strength(self, asset):
        es = self.ema_s[asset]
        return _q9(self.closes[asset][-1] / es - 1.0) if es else -1e9

    def _breakout(self, asset, n):
        cs = self.closes[asset]
        key = (asset, n, len(cs))
        got = self._bo_cache.get(key)
        if got is not None:
            return got
        if len(cs) <= n:
            val = False
        else:
            val = cs[-1] >= max(cs[-1 - n:-1])
        self._bo_cache[key] = val
        return val

    def _target(self, asset):
        p = self.p
        vol = self._vol(asset)
        vscale = min(p["vscale_hi"], max(p["vscale_lo"], (p["vol_ref"] / vol) ** p["vscale_pow"])) if vol > 0 else 1.0
        s = self._strength(asset)
        sscale = min(p["sscale_hi"], max(p["sscale_lo"], p["sscale_lo"] + p["sscale_slope"] * (s / p["strength_ref"]))) if s > 0 else p["sscale_lo"]
        frac = p["dd_reentry_frac"] if self.tripped else 1.0
        return p["base_w"] * vscale * sscale * frac

    def _exit_signal(self, asset):
        p = self.p
        cs = self.closes[asset]
        c = cs[-1]
        n = int(p["exit_n"])
        if len(cs) > n and c <= min(cs[-1 - n:-1]):
            return True
        if self.ema_s[asset] and c < self.ema_s[asset] * (1.0 - p["exit_ema_band"]):
            return True
        if p["exit_ema_cross"] and self.ema_f[asset] and self.ema_s[asset] and self.ema_f[asset] < self.ema_s[asset] and c < self.ema_f[asset]:
            return True
        return False

    def _order(self, asset, side, pct, E, t):
        want = E * pct // 100
        if side == "buy":
            avail = self.btc - self._pending_buy_spend()
            if want > avail:
                if avail < E * 20 // 100:
                    return {"action": "hold"}
                pct = max(20, int(avail * 100 // E))
                want = E * pct // 100
                if want > avail:
                    return {"action": "hold"}
            self.pending[asset] = ("buy", want, t)
            return {"action": "buy", "pct": pct}
        else:
            if self.qty[asset] <= 0:
                return {"action": "hold"}
            q = want * PBTC // self.latest_close[asset]
            if q == 0:
                return {"action": "hold"}
            q = min(q, self.qty[asset])
            self.pending[asset] = ("sell", q, t)
            return {"action": "sell", "pct": pct}

    def decide(self, asset, t, o, h, l, c):
        p = self.p
        if self.t0 is None:
            self.t0 = t
        if self.cur_t is None or t != self.cur_t:
            if self.cur_t is not None:
                e = self._equity()
                if e > self.equity_peak:
                    self.equity_peak = e
                    self.tripped = False
                    if p["dd_budget_reset"]:
                        self.dd_budget = p["dd_trip"]
                    else:
                        self.dd_budget = max(p["dd_trip"], self.dd_worst + p["dd_margin"])
                dd = 1.0 - e / self.equity_peak
                if dd > self.dd_worst:
                    self.dd_worst = dd
                if dd > self.dd_budget and self.step_idx >= self.flat_until and any(self.qty[a] > 0 for a in ASSETS):
                    self.flat_until = self.step_idx + int(p["dd_flat"])
                    self.tripped = True
                    self.trip_dd = dd
                    self.partial_done = {a: False for a in ASSETS}
                    self.dd_budget = max(p["dd_trip"], self.dd_worst + p["dd_margin"]) if not p["dd_budget_reset"] else self.dd_worst + p["dd_margin"]
            self.cur_t = t
            self.step_idx = (t - self.t0) // STEP_MS
        k = self.step_idx

        self._process_fill(asset, t, o)
        self.latest_close[asset] = c
        self.closes[asset].append(c)
        for d, span in ((self.ema_f, p["ema_fast"]), (self.ema_s, p["ema_slow"])):
            alpha = 2.0 / (span + 1.0)
            d[asset] = c if d[asset] is None else d[asset] + alpha * (c - d[asset])
        if self.qty[asset] > 0 and c > self.pos_peak[asset]:
            self.pos_peak[asset] = c

        E = self._equity()
        if E <= 0 or asset in self.pending:
            return {"action": "hold"}
        holding = self.qty[asset] > 0
        w_cur = self._weight(asset, E)
        breaker = k < self.flat_until
        breaker_sell = breaker and not (int(p["dd_endgame_off"]) > 0 and k >= 288 - int(p["dd_endgame_off"]))
        no_buy = k >= 288 - int(p["no_buy_last"])
        hist_ok = len(self.closes[asset]) >= int(p["min_hist"])

        if self.trades == 0 and not self.forced and k >= int(p["force_trade_step"]) and not holding:
            if asset == p["force_asset"] and asset in self.assets and not breaker and not no_buy:
                self.forced = True
                self.tranche[asset] = 1
                return self._order(asset, "buy", 20, E, t)

        if holding:
            held = k - self.entry_step[asset]
            stop_armed = self.entry_px[asset] > 0 and self.pos_peak[asset] > self.entry_px[asset] * (1.0 + p["stop_arm"])
            stop_hit = stop_armed and c < self.pos_peak[asset] * (1.0 - p["stop"])
            hard_hit = self.entry_px[asset] > 0 and c < self.entry_px[asset] * (1.0 - p["hard_stop"])
            if stop_hit or hard_hit:
                self.exit_votes[asset] = 0
                return self._order(asset, "sell", 100, E, t)
            if breaker_sell:
                trend_broken = (self.ema_s[asset] and c < self.ema_s[asset] * (1.0 - p["exit_ema_band"])) or self._exit_signal(asset)
                if p["dd_trend_filter"] and not trend_broken:
                    pass  # keep trend-intact position through the breaker
                elif p["dd_partial"] > 0:
                    dd_now = 1.0 - E / self.equity_peak if self.equity_peak else 0.0
                    if dd_now > self.trip_dd + p["dd_margin"]:
                        self.exit_votes[asset] = 0
                        return self._order(asset, "sell", 100, E, t)
                    if not self.partial_done[asset]:
                        self.partial_done[asset] = True
                        pct = max(20, min(100, int(round(100 * w_cur * p["dd_partial"]))))
                        return self._order(asset, "sell", pct, E, t)
                    pass  # remainder held unless DD deepens past trip+margin
                else:
                    self.exit_votes[asset] = 0
                    return self._order(asset, "sell", 100, E, t)
            if held >= int(p["min_hold"]) and self._exit_signal(asset):
                self.exit_votes[asset] += 1
                if self.exit_votes[asset] >= int(p["exit_confirm"]):
                    self.exit_votes[asset] = 0
                    return self._order(asset, "sell", 100, E, t)
            else:
                self.exit_votes[asset] = 0
            if self.tranche[asset] == 1 and not no_buy:
                confirmed = self._breakout(asset, int(p["don_slow"])) or self._strength(asset) > p["strength_ref"]
                dip_add = (p["dip_add"] and held >= int(p["dip_add_held"]) and self.ema_f[asset]
                           and c <= self.ema_f[asset] * p["dip_add_band"]
                           and c > self.ema_s[asset] and self._strength(asset) > 0)
                target = self._target(asset)
                if (confirmed or dip_add) and target - w_cur >= p["tranche2_gap"]:
                    self.tranche[asset] = 2
                    pct = max(20, min(100, int(round((target - w_cur) * 100))))
                    return self._order(asset, "buy", pct, E, t)
            return {"action": "hold"}

        if asset not in self.assets:
            return {"action": "hold"}
        if breaker or no_buy or not hist_ok or k < self.cool_until[asset]:
            return {"action": "hold"}
        if not (self.ema_s[asset] and c > self.ema_s[asset] * (1.0 + p["trend_band"])):
            return {"action": "hold"}
        if p["reentry_peak"] > 0 and self.exit_peak[asset] and c < self.exit_peak[asset] * p["reentry_peak"]:
            return {"action": "hold"}
        fast_bo = self._breakout(asset, int(p["don_fast"]))
        slow_bo = self._breakout(asset, int(p["don_slow"]))
        if self._strength(asset) <= p["min_strength"]:
            return {"action": "hold"}
        mode = p["entry_mode"]
        if mode == "pullback":
            if fast_bo:
                self.armed_until[asset] = k + int(p["pullback_wait"])
            armed = k <= self.armed_until[asset]
            dip = self.ema_f[asset] and c <= self.ema_f[asset] * p["entry_dip_band"]
            if not (armed and (dip or slow_bo)):
                return {"action": "hold"}
        elif mode == "armed":
            if fast_bo:
                self.armed_until[asset] = k + int(p["pullback_wait"])
            armed = k <= self.armed_until[asset]
            mom = self.ema_f[asset] and c >= self.ema_f[asset] * p["armed_band"]
            if not (armed and (mom or slow_bo)):
                return {"action": "hold"}
        elif mode == "trend":
            if not (self.ema_f[asset] and self.ema_f[asset] > self.ema_s[asset] and c > self.ema_f[asset]):
                return {"action": "hold"}
        else:  # breakout
            if not (fast_bo or slow_bo):
                return {"action": "hold"}
        if mode == "trend":
            ranked = [a for a in self.assets if self.qty[a] > 0 or (len(self.closes[a]) >= int(p["min_hist"]) and self.ema_s[a] and self.ema_f[a] and self.closes[a][-1] > self.ema_s[a] and self.ema_f[a] > self.ema_s[a] and self.closes[a][-1] > self.ema_f[a])]
        else:
            ranked = [a for a in self.assets if self.qty[a] > 0 or (len(self.closes[a]) >= int(p["min_hist"]) and self.ema_s[a] and self.closes[a][-1] > self.ema_s[a] and (self._breakout(a, int(p["don_fast"])) or self._breakout(a, int(p["don_slow"]))))]
        ranked.sort(key=lambda a: -self._strength(a))
        if asset not in ranked[: int(p["top_n"])]:
            return {"action": "hold"}
        total_w = sum(self._weight(a, E) for a in ASSETS)
        target = self._target(asset)
        room = p["cap"] - total_w
        if room < 0.20:
            return {"action": "hold"}
        if slow_bo and p["slow_full"]:
            want = min(target, room)
            self.tranche[asset] = 2
        else:
            want = min(target * p["first_frac"], room)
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
        decision = {"action": "hold"} if parsed is None else bot.decide(*parsed)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


main()
