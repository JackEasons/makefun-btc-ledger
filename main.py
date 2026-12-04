"""BTC Ledger bot v3: multi-scale vol-normalized momentum with efficiency gating,
dip entries inside intact short trends, cross-sectional rotation, drawdown-state-aware
sizing and adaptive trailing stops. Replicates the harness ledger exactly in integer
pBTC; signal floats are rounded to a 1e-9 grid so both grader runs agree byte for byte.
"""
import sys, json, math

PARAMS = {'w6': 0.6511399385197261, 'w12': 0.5302833547926775, 'w24': 0.248876276932451, 'w48': 0.5039080278261796, 'w96': 0.0, 'm_entry': 1.3, 'm_strong': 1.257604025375409, 'm_exit': -0.48056785568972094, 'm_ref': 1.1189678767266198, 'er_min': 0.2415881537314604, 'mom24_min': 0.09555330967827338, 'dip_mom12_min': 0.416, 'er_bo': 0.15, 'er_ref': 0.46099357011552444, 'er_s_lo': 0.7255222661494533, 'fast_m_margin': 0.35113494931598915, 'mom96_min': 0.65, 'ema96_band': -0.005, 'dip_er_min': 0.08568437772469421, 'er48_min': 0.0, 'exit96_band': 1.0, 'exit96_confirm': 3, 'weak96_thresh': -1000000000.0, 'bo_gate': 0, 'bo_wait': 12, 'bo_h': 48, 'require96': 0, 'early_m_boost': 0.0, 'early_scale': 0.4, 'm96_s_lo': 1.0, 'm96_s_ref': 1.0, 'time_stop': 0, 'ts_min_gain': 0.0, 'churn_k': 0.0, 'churn_free': 3, 'no_sell_last': 20, 'entry_mode': 0, 'pb_band': 0.004, 'm_strong2': 1.8, 'second_m_boost': 0.0, 'forced_pct': 20, 'forced_add': 1, 'forced_target': 0.4, 'forced_add_m': 0.0, 'trail_er_lo': 0.6, 'forced_hold': 0, 'forced_hold_m': -0.5, 'post_brk_boost': 0.0, 'range_band': 1.0, 'base_w': 0.748762763606795, 'cap': 0.9742072382281781, 'per_asset_cap': 0.7361363295200153, 'vol_ref': 0.003723509594963529, 'vpow': 0.5, 'v_lo': 0.64786903829566, 'v_hi': 1.7861585741815147, 's_lo': 0.7221393712555806, 's_hi': 1.4811198853504965, 'trail_k': 4.817337465333528, 'trail_h': 4, 'trail_min': 0.0248, 'trail_max': 0.07537491978610572, 'stop_arm': 0.011286474998547734, 'ride_k': 0.2835102200302646, 'hard_stop': 0.09, 'exit_confirm': 3, 'cooldown': 0, 'm6_exit': -0.6611557780811331, 'exit_ema': 16, 'dip_dd': 0.004829192414312878, 'dip_r3': 0.01, 'gap_min': 0.3, 'add_cool': 3, 'entry_confirm': 2, 'bo_entry': 0, 'dd_soft': 0.01738804135265693, 'dd_hard': 0.0466770316273855, 'floor_scale': 0.0, 'free_boost': 0.19473250463282804, 'free_ref': 0.013322833477737146, 'top_n': 2, 'rot_gap': 1.818270141394742, 'no_buy_last': 24, 'force_step': 240, 'min_hist': 48, 'time_taper': 24, 'time_floor': 0.33, 'assets': 'ETH,SOL', 'brk_trip': 0.018, 'brk_margin': 0.02, 'brk_flat': 10, 'brk_reentry': 0.85, 'brk_endgame_off': 24}

import math

STEP_MS = 900_000
PBTC = 10**12
ASSETS = ("ETH", "SOL", "RAY")
HORIZONS = (6, 12, 24, 48, 96)
VOL_LOOK = 48
ER_H = 24



def _value(q, p):
    return q * p // PBTC


def _after_fee(x):
    return x * 9970 // 10000


def _q9(x):
    return round(x * 1e9) / 1e9


def online_signals(closes, ema8, vol_ref):
    """Signals from a closes list (online provider; mirrors precompute formulas)."""
    n = len(closes)
    vol = vol_ref
    if n >= 8:
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, n - VOL_LOOK), n)]
        if len(rets) >= 6:
            mu = sum(rets) / len(rets)
            vol = _q9(math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)))
            if vol <= 0:
                vol = vol_ref
    moms = {}
    for h in HORIZONS:
        if n > h:
            moms[h] = _q9(math.log(closes[-1] / closes[-1 - h]) / (vol * math.sqrt(h)))
    er = 0.0
    if n > ER_H:
        num = abs(closes[-1] - closes[-1 - ER_H])
        den = sum(abs(closes[i] - closes[i - 1]) for i in range(n - ER_H, n))
        er = _q9(num / den) if den > 0 else 0.0
    er48 = 0.0
    if n > 48:
        num = abs(closes[-1] - closes[-49])
        den = sum(abs(closes[i] - closes[i - 1]) for i in range(n - 48, n))
        er48 = _q9(num / den) if den > 0 else 0.0
    dd12 = _q9(closes[-1] / max(closes[-12:]) - 1.0) if n >= 12 else 0.0
    r3 = _q9(math.log(closes[-1] / closes[-4])) if n >= 4 else 0.0
    dip_ema = _q9(closes[-1] / ema8 - 1.0) if ema8 else 0.0
    bo24 = 1 if n > 24 and closes[-1] >= max(closes[-25:-1]) else 0
    bo48 = 1 if n > 48 and closes[-1] >= max(closes[-49:-1]) else 0
    rng96 = _q9(closes[-1] / max(closes[-96:]) - 1.0) if n >= 96 else 0.0
    emas = {}
    return {"moms": moms, "ER": er, "ER48": er48, "vol": vol, "dd12": dd12, "r3": r3, "dip_ema": dip_ema, "emas": emas, "bo24": bo24, "bo48": bo48, "rng96": rng96}


class Bot6:
    """sig_provider(asset, k) -> signal dict for step k (after close k appended).
    If None, signals computed online from closes (final-bot mode)."""

    def __init__(self, params=None, sig_provider=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.weights = {6: p["w6"], 12: p["w12"], 24: p["w24"], 48: p["w48"], 96: p["w96"]}
        self.assets = tuple(a for a in p["assets"].split(",") if a in ASSETS)
        self.sig_provider = sig_provider
        self.reset()

    def reset(self):
        self.btc = PBTC
        self.qty = {a: 0 for a in ASSETS}
        self.pending = {}
        self.latest_close = {}
        self.closes = {a: [] for a in ASSETS}
        self.ema8 = {a: None for a in ASSETS}
        self.emas = {a: {8: None, 16: None, 24: None, 48: None, 96: None} for a in ASSETS}
        self.pos_peak = {a: 0 for a in ASSETS}
        self.entry_px = {a: 0 for a in ASSETS}
        self.entry_step = {a: -10**9 for a in ASSETS}
        self.cool_until = {a: -1 for a in ASSETS}
        self.exit_votes = {a: 0 for a in ASSETS}
        self.exit96_votes = {a: 0 for a in ASSETS}
        self.armed_until = {a: -1 for a in ASSETS}
        self.trend_votes = {a: 0 for a in ASSETS}
        self.last_add = {a: -10**9 for a in ASSETS}
        self.t0 = None
        self.step_idx = -1
        self.cur_t = None
        self.equity_peak = PBTC
        self.dd_worst = 0.0
        self.dd_now = 0.0
        self.dd_budget = self.p["brk_trip"]
        self.flat_until = -1
        self.tripped = False
        self.trades = 0
        self.forced = False
        self.forced_asset = None
        self.events = []
        self._sig_cache = {}

    def decide_engine(self, k, asset, cd, eng):
        t = self._times[k]
        r = self.decide(asset, t, cd[0], cd[1], cd[2], cd[3])
        if r.get("action") == "hold":
            return ("hold", None)
        return (r["action"], r["pct"])

    # ---- ledger (mirrors Bot5) ----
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
                self.pos_peak[asset] = 0
                self.entry_px[asset] = 0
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

    # ---- signals ----
    def _signals(self, asset, k=None):
        n = len(self.closes[asset])
        key = (asset, n)
        got = self._sig_cache.get(key)
        if got is not None:
            return got
        if self.sig_provider is not None:
            sig = self.sig_provider(asset, n - 1)
        else:
            sig = online_signals(self.closes[asset], self.ema8[asset], self.p["vol_ref"])
            sig["emas"] = {span: self.emas[asset][span] for span in (8, 16, 24, 48, 96)}
        moms = sig["moms"]
        M = 0.0
        wsum = 0.0
        for h in HORIZONS:
            if h in moms:
                M += self.weights[h] * moms[h]
                wsum += self.weights[h]
        sig = dict(sig)
        sig["M"] = _q9(M / wsum) if wsum > 0 else -1e9
        self._sig_cache[key] = sig
        return sig

    def _trending(self, sig, asset=None):
        p = self.p
        m_entry_eff = p["m_entry"] + p["churn_k"] * max(0, self.trades - int(p["churn_free"]))
        if getattr(self, "breaker_trips", 0) > 0:
            m_entry_eff += p["post_brk_boost"]
        if sig["M"] <= m_entry_eff or sig["ER"] <= p["er_min"]:
            return False
        if sig.get("ER48", 0.0) <= p["er48_min"]:
            return False
        if asset is not None:
            e96 = sig["emas"].get(96)
            if e96 and self.latest_close.get(asset, 0) <= e96 * (1.0 - p["ema96_band"]):
                return False
        m24 = sig["moms"].get(24)
        if m24 is not None and m24 <= p["mom24_min"]:
            return False
        m96 = sig["moms"].get(96)
        if m96 is None and int(p["require96"]) == 1:
            return False
        if m96 is not None and m96 <= p["mom96_min"]:
            return False
        return True

    def _dd_scale(self):
        p = self.p
        dd = self.dd_now
        if dd <= p["dd_soft"]:
            free = min(1.0, max(0.0, (self.dd_worst - dd) / p["free_ref"])) if p["free_ref"] > 0 else 0.0
            return 1.0 + p["free_boost"] * free
        if dd >= p["dd_hard"]:
            return p["floor_scale"]
        frac = (dd - p["dd_soft"]) / (p["dd_hard"] - p["dd_soft"])
        return 1.0 + (p["floor_scale"] - 1.0) * frac

    def _time_scale(self, k):
        p = self.p
        taper = int(p["time_taper"])
        if taper <= 0 or k < 288 - taper:
            return 1.0
        frac = (k - (288 - taper)) / taper
        return 1.0 + (p["time_floor"] - 1.0) * frac

    def _targets(self, k):
        p = self.p
        sigs = {}
        for a in ASSETS:
            if len(self.closes[a]) >= int(p["min_hist"]):
                sigs[a] = self._signals(a, k)
        sigs = {a: s for a, s in sigs.items() if a in self.assets or self.qty[a] > 0}
        trend = [a for a, s in sigs.items() if self._trending(s, a)]
        trend.sort(key=lambda a: -sigs[a]["M"])
        chosen = [a for a in trend if a in self.assets][: int(p["top_n"])]
        scale = self._dd_scale() * self._time_scale(k)
        if self.tripped:
            scale *= p["brk_reentry"]
        out = {}
        for a in chosen:
            s = sigs[a]
            sscale = min(p["s_hi"], max(p["s_lo"], s["M"] / p["m_ref"]))
            sscale *= min(1.0, max(p["er_s_lo"], s["ER"] / p["er_ref"])) if p["er_ref"] > 0 else 1.0
            m96v = s["moms"].get(96)
            if m96v is not None and p["m96_s_lo"] < 1.0:
                lo = p["mom96_min"] if p["mom96_min"] > -1e8 else 0.0
                frac = (m96v - lo) / max(1e-9, p["m96_s_ref"] - lo)
                sscale *= min(1.0, max(p["m96_s_lo"], p["m96_s_lo"] + (1.0 - p["m96_s_lo"]) * frac))
            vscale = min(p["v_hi"], max(p["v_lo"], (p["vol_ref"] / s["vol"]) ** p["vpow"])) if s["vol"] > 0 else 1.0
            out[a] = min(p["per_asset_cap"], p["base_w"] * sscale * vscale * scale)
        tot = sum(out.values())
        cap = min(1.0, p["cap"] * scale)
        if tot > cap and tot > 0:
            for a in out:
                out[a] *= cap / tot
        return out, sigs, trend

    def _dip(self, sig):
        p = self.p
        if sig["ER"] <= p["dip_er_min"]:
            return False
        m12 = sig["moms"].get(12)
        if m12 is not None and m12 <= p["dip_mom12_min"]:
            return False
        return sig["dd12"] < -p["dip_dd"] or sig["r3"] < -p["dip_r3"] or sig["dip_ema"] < -p["dip_dd"]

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
                    self.dd_budget = p["brk_trip"]
                self.dd_now = _q9(1.0 - e / self.equity_peak) if self.equity_peak else 0.0
                if self.dd_now > self.dd_worst:
                    self.dd_worst = self.dd_now
                if (self.dd_now > self.dd_budget and self.step_idx >= self.flat_until
                        and any(self.qty[a] > 0 for a in ASSETS)):
                    self.breaker_trips = getattr(self, "breaker_trips", 0) + 1
                    self.flat_until = self.step_idx + int(p["brk_flat"])
                    self.tripped = True
                    self.dd_budget = self.dd_worst + p["brk_margin"]
                    self.events.append((self.step_idx, "breaker_trip", None, round(self.dd_now, 5)))
            self.cur_t = t
            self.step_idx = (t - self.t0) // STEP_MS
        k = self.step_idx

        self._process_fill(asset, t, o)
        self.latest_close[asset] = c
        self.closes[asset].append(c)
        for span in (8, 16, 24, 48, 96):
            alpha = 2.0 / (span + 1.0)
            cur = self.emas[asset][span]
            self.emas[asset][span] = c if cur is None else cur + alpha * (c - cur)
        self.ema8[asset] = self.emas[asset][8]
        if self.qty[asset] > 0 and c > self.pos_peak[asset]:
            self.pos_peak[asset] = c

        E = self._equity()
        if E <= 0 or asset in self.pending:
            return {"action": "hold"}
        holding = self.qty[asset] > 0
        w_cur = self._weight(asset, E)
        no_buy = k >= 288 - int(p["no_buy_last"])
        hist_ok = len(self.closes[asset]) >= int(p["min_hist"])

        if self.trades == 0 and not self.forced and k >= int(p["force_step"]) and not holding and not no_buy and k >= self.flat_until:
            sigs = {a: self._signals(a, k) for a in self.assets if len(self.closes[a]) >= 8}
            if sigs:
                best = max(sigs, key=lambda a: sigs[a]["M"])
                if asset == best:
                    self.forced = True
                    self.forced_asset = asset
                    self.events.append((k, "forced_buy", asset, None))
                    return self._order(asset, "buy", int(p["forced_pct"]), E, t)
            return {"action": "hold"}

        if not hist_ok:
            return {"action": "hold"}

        sig = self._signals(asset, k)
        targets, sigs, trend = self._targets(k)
        target = targets.get(asset, 0.0)
        if self._trending(sig, asset):
            self.trend_votes[asset] += 1
        else:
            self.trend_votes[asset] = 0
        bo = sig.get("bo48") if int(p["bo_h"]) == 48 else sig.get("bo24")
        if bo:
            self.armed_until[asset] = k + int(p["bo_wait"])

        if holding:
            breaker_sell = k < self.flat_until and not (int(p["brk_endgame_off"]) > 0 and k >= 288 - int(p["brk_endgame_off"]))
            if breaker_sell:
                self.exit_votes[asset] = 0
                self.events.append((k, "exit_breaker", asset, None))
                return self._order(asset, "sell", 100, E, t)
            if self.entry_px[asset] > 0 and c < self.entry_px[asset] * (1.0 - p["hard_stop"]):
                self.exit_votes[asset] = 0
                self.events.append((k, "exit_hard", asset, None))
                return self._order(asset, "sell", 100, E, t)
            if int(p["time_stop"]) > 0 and self.entry_px[asset] > 0 and k - self.entry_step[asset] >= int(p["time_stop"]) and c < self.entry_px[asset] * (1.0 + p["ts_min_gain"]):
                self.exit_votes[asset] = 0
                self.events.append((k, "exit_timestop", asset, None))
                return self._order(asset, "sell", 100, E, t)
            trail = min(p["trail_max"], max(p["trail_min"], p["trail_k"] * sig["vol"] * math.sqrt(int(p["trail_h"]))))
            if p["trail_er_lo"] < 1.0 and p["er_ref"] > 0:
                trail *= p["trail_er_lo"] + (1.0 - p["trail_er_lo"]) * min(1.0, sig["ER"] / p["er_ref"])
            if p["ride_k"] > 0 and sig["M"] > p["m_strong"]:
                trail = min(p["trail_max"] * 1.6, trail * (1.0 + p["ride_k"] * (sig["M"] - p["m_strong"])))
            armed = self.entry_px[asset] > 0 and self.pos_peak[asset] > self.entry_px[asset] * (1.0 + p["stop_arm"])
            if armed and c < self.pos_peak[asset] * (1.0 - trail):
                self.exit_votes[asset] = 0
                self.events.append((k, "exit_trail", asset, None))
                return self._order(asset, "sell", 100, E, t)
            if self.dd_now > p["dd_hard"] and sig["M"] < p["m_strong"]:
                self.exit_votes[asset] = 0
                self.events.append((k, "exit_dd", asset, None))
                return self._order(asset, "sell", 100, E, t)
            # EMA96 fade exit: price slipping below the slow trend (bleed exit)
            e96 = sig["emas"].get(96)
            if e96 and p["exit96_band"] < 0.5 and c < e96 * (1.0 - p["exit96_band"]):
                self.exit96_votes[asset] += 1
                if self.exit96_votes[asset] >= int(p["exit96_confirm"]):
                    self.exit96_votes[asset] = 0
                    self.events.append((k, "exit_ema96", asset, None))
                    return self._order(asset, "sell", 100, E, t)
            else:
                self.exit96_votes[asset] = 0
            # fast trend death: short momentum collapse or close below exit EMA
            m6 = sig["moms"].get(6)
            ema_x = sig["emas"].get(int(p["exit_ema"]))
            weak = sig["M"] < p["m_exit"] + p["fast_m_margin"]
            fast_dead = weak and ((m6 is not None and m6 < p["m6_exit"]) or (ema_x is not None and c < ema_x))
            late_hold = int(p["no_sell_last"]) > 0 and k >= 288 - int(p["no_sell_last"])
            if int(p["forced_hold"]) == 1 and asset == self.forced_asset and self.trades <= 2 and sig["M"] > p["forced_hold_m"]:
                late_hold = True
            if (sig["M"] < p["m_exit"] or fast_dead) and not late_hold:
                self.exit_votes[asset] += 1
                if self.exit_votes[asset] >= int(p["exit_confirm"]):
                    self.exit_votes[asset] = 0
                    self.events.append((k, "exit_trend", asset, None))
                    return self._order(asset, "sell", 100, E, t)
            else:
                self.exit_votes[asset] = 0
            if asset not in targets and trend and not self._trending(sig, asset):
                best_other = max((sigs[a]["M"] for a in trend if a != asset), default=None)
                if best_other is not None and best_other > sig["M"] + p["rot_gap"]:
                    self.exit_votes[asset] = 0
                    self.events.append((k, "exit_rotate", asset, None))
                    return self._order(asset, "sell", 100, E, t)
            pend_w = 0.0
            pend = self.pending.get(asset)
            if pend is not None and pend[0] == "buy":
                pend_w = pend[1] / E
            eff_target = target
            if int(p["forced_add"]) == 1 and asset == self.forced_asset and sig["M"] > p["forced_add_m"]:
                eff_target = max(eff_target, p["forced_target"])
            if not no_buy and eff_target - (w_cur + pend_w) >= p["gap_min"] and k - self.last_add[asset] >= int(p["add_cool"]):
                add_ok = self._dip(sig) or sig["M"] > p["m_strong"]
                if int(p["forced_add"]) == 1 and asset == self.forced_asset and sig["M"] > p["forced_add_m"]:
                    add_ok = True
                if add_ok:
                    pct = max(20, min(100, int(round((eff_target - w_cur - pend_w) * 100))))
                    self.last_add[asset] = k
                    self.events.append((k, "add", asset, pct))
                    return self._order(asset, "buy", pct, E, t)
            return {"action": "hold"}

        if no_buy or asset not in targets or asset not in self.assets or k < self.flat_until:
            return {"action": "hold"}
        total_w = sum(self._weight(a, E) for a in ASSETS) + self._pending_buy_spend() / E
        if total_w >= min(1.0, p["cap"] * self._dd_scale() * self._time_scale(k)) - 0.05:
            return {"action": "hold"}
        if k < self.cool_until[asset] and sig["M"] <= p["m_strong"]:
            return {"action": "hold"}
        if p["second_m_boost"] > 0 and any(self.qty[a] > 0 for a in ASSETS if a != asset):
            if sig["M"] <= p["m_entry"] + p["second_m_boost"]:
                return {"action": "hold"}
        if p["range_band"] < 1.0 and sig.get("rng96", 0.0) < -p["range_band"] and sig["M"] <= p["m_strong2"]:
            return {"action": "hold"}
        dip = self._dip(sig)
        er_ok = sig["ER"] > p["er_bo"]
        sustained = er_ok and self.trend_votes[asset] >= int(p["entry_confirm"])
        breakout = er_ok and int(p["bo_entry"]) == 1 and (sig.get("bo24") or sig.get("bo48"))
        if int(p["entry_mode"]) == 1:
            c_now = self.latest_close.get(asset, 0)
            de = sig.get("dip_ema")
            pullback = bool(de) and k <= self.armed_until[asset] and c_now <= de * (1.0 + p["pb_band"]) and c_now >= de * (1.0 - p["pb_band"] * 2.0)
            sustained = pullback
            breakout = False
        m96 = sig["moms"].get(96)
        if m96 is None and p["early_m_boost"] > 0:
            # early window (no 96-step history): only exceptional momentum may enter
            if not (sig["M"] > p["m_strong"] + p["early_m_boost"]):
                return {"action": "hold"}
        elif m96 is not None and m96 <= p["weak96_thresh"]:
            # weak long trend: only strong-momentum entries (countertrend bounces stay untraded)
            if not (sig["M"] > p["m_strong"]):
                return {"action": "hold"}
        elif int(p["bo_gate"]) == 1 and k > self.armed_until[asset]:
            # Donchian discipline: no recent breakout -> only very strong momentum may enter
            if not (sig["M"] > p["m_strong"]):
                return {"action": "hold"}
        elif int(p["entry_mode"]) == 1:
            if not (dip or sig["M"] > p["m_strong2"] or sustained):
                return {"action": "hold"}
        elif not (dip or sig["M"] > p["m_strong"] or sustained or breakout):
            return {"action": "hold"}
        if m96 is None:
            target *= p["early_scale"]
        if target < 0.20:
            if len(targets) > 1 or target < 0.15:
                return {"action": "hold"}
            pct = 20
        else:
            pct = max(20, min(100, int(round(target * 100))))
        self.last_add[asset] = k
        self.events.append((k, "entry_dip" if dip else "entry_mom", asset, pct))
        return self._order(asset, "buy", pct, E, t)


def main():
    bot = Bot6(PARAMS)
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            r = bot.decide(d["asset"], int(d["t"]), int(d["open"]), int(d["high"]), int(d["low"]), int(d["close"]))
        except Exception:
            r = {"action": "hold"}
        if r.get("action") in ("buy", "sell"):
            out.write(json.dumps({"action": r["action"], "pct": int(r["pct"])}) + "\n")
        else:
            out.write('{"action":"hold"}\n')
        out.flush()


if __name__ == "__main__":
    main()
