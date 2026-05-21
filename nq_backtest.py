import subprocess, sys

def pip_install(pkg):
    subprocess.check_call([sys.executable, "-m", "pip", "install", pkg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

try:
    import yfinance as yf
except ImportError:
    pip_install("yfinance"); import yfinance as yf

try:
    import pandas as pd
except ImportError:
    pip_install("pandas"); import pandas as pd

try:
    import numpy as np
except ImportError:
    pip_install("numpy"); import numpy as np

# ensure timezone data is available (needed on minimal Linux images)
try:
    import zoneinfo
    zoneinfo.ZoneInfo("US/Eastern")
except (ImportError, zoneinfo.ZoneInfoNotFoundError):  # type: ignore[attr-defined]
    pip_install("tzdata")

# ─────────────────────────────────────────────
# 1. DATA LOADING
# ─────────────────────────────────────────────
def load_data():
    raw = yf.download("NQ=F", interval="5m", period="60d", progress=False)
    if raw is None or len(raw) == 0:
        raise RuntimeError("No data returned.")
    # flatten MultiIndex
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = ["_".join(str(c) for c in col).strip("_") for col in raw.columns]
    raw.columns = [c.split("_")[0].lower() for c in raw.columns]
    # ensure tz
    if raw.index.tz is None:
        raw.index = raw.index.tz_localize("UTC")
    raw.index = raw.index.tz_convert("US/Eastern")
    raw = raw.dropna(subset=["open", "high", "low", "close"])
    if len(raw) == 0:
        raise RuntimeError("No data returned.")
    print(f"Date range : {raw.index[0]}  →  {raw.index[-1]}")
    print(f"Total bars : {len(raw)}")
    return raw.reset_index()  # index becomes 'Datetime'

# ─────────────────────────────────────────────
# 2. INDICATOR HELPERS
# ─────────────────────────────────────────────
def compute_ema(series, span=60):
    return series.ewm(span=span, adjust=False).mean()

def in_kill_zone(dt):
    h, m = dt.hour, dt.minute
    t = h * 60 + m
    london   = (2*60 <= t <= 4*60+59)
    ny_open  = (7*60 <= t <= 9*60+59)
    ny_lunch = (13*60+30 <= t <= 14*60+59)
    return london or ny_open or ny_lunch

# ─────────────────────────────────────────────
# 3. SWING DETECTION (pre-computed)
# ─────────────────────────────────────────────
def find_swings(df, window=5):
    """Return boolean Series for swing highs/lows using rolling centered window."""
    high = df["high"]
    low  = df["low"]
    roll_max = high.rolling(window=2*window+1, center=True, min_periods=2*window+1).max()
    roll_min = low.rolling(window=2*window+1, center=True, min_periods=2*window+1).min()
    swing_high = (high == roll_max)
    swing_low  = (low  == roll_min)
    return swing_high, swing_low

# ─────────────────────────────────────────────
# 4. SESSION LEVELS
# ─────────────────────────────────────────────
class SessionLevels:
    def __init__(self):
        self.levels = []          # list of dicts {price, kind, bar_idx}
        self.prev_day_high = None
        self.prev_day_low  = None
        self.current_date  = None
        self.on_high = -np.inf
        self.on_low  =  np.inf
        self.on_start_bar = 0

    def update(self, i, row, df):
        dt = row["Datetime"]
        date = dt.date()
        h, m = dt.hour, dt.minute

        # detect new calendar day
        if self.current_date is None or date != self.current_date:
            # save previous day high/low
            if self.current_date is not None and self.prev_day_high is not None:
                self.levels.append({"price": self.prev_day_high, "kind": "session_high", "bar_idx": i})
                self.levels.append({"price": self.prev_day_low,  "kind": "session_low",  "bar_idx": i})
            # start tracking new day
            self.current_date = date
            # compute prev day high/low from all bars on prior calendar day
            prev_mask = [r["Datetime"].date() == (date - pd.Timedelta(days=1))
                         for _, r in df.iterrows()] if False else None
            # just keep running
            self.prev_day_high = row["high"]
            self.prev_day_low  = row["low"]
            # reset overnight tracking (18:00 ET)
            self.on_high = -np.inf
            self.on_low  =  np.inf
            self.on_start_bar = i

        else:
            self.prev_day_high = max(self.prev_day_high, row["high"])
            self.prev_day_low  = min(self.prev_day_low,  row["low"])

        # overnight: 18:00–09:30 next day
        if h >= 18 or h < 9 or (h == 9 and m < 30):
            self.on_high = max(self.on_high, row["high"])
            self.on_low  = min(self.on_low,  row["low"])
            # update existing overnight levels or add
            # (simpler: just keep a running level that gets replaced)
        else:
            # after 09:30, publish overnight high/low once
            if self.on_high > -np.inf:
                self.levels.append({"price": self.on_high, "kind": "overnight_high", "bar_idx": i})
                self.levels.append({"price": self.on_low,  "kind": "overnight_low",  "bar_idx": i})
                self.on_high = -np.inf
                self.on_low  =  np.inf

# ─────────────────────────────────────────────
# 5. MAIN BACKTEST ENGINE
# ─────────────────────────────────────────────
def backtest(df, sweep_mode, sl_config):
    """
    Returns list of trade dicts.
    sweep_mode: 1, 2, or 3
    sl_config : 'A', 'B', or 'C'
    """
    n = len(df)
    close_arr = df["close"].values
    high_arr  = df["high"].values
    low_arr   = df["low"].values
    open_arr  = df["open"].values
    dt_arr    = df["Datetime"].values  # numpy datetime64 with tz

    # EMA
    ema = compute_ema(df["close"]).values

    # swing pre-compute
    swing_high_mask, swing_low_mask = find_swings(df, window=5)
    swing_high_arr = swing_high_mask.values
    swing_low_arr  = swing_low_mask.values

    # active levels list: {price, kind, bar_idx}
    active_levels = []

    # session tracker (simplified — we track inline below)
    prev_date = None
    prev_day_high_val = -np.inf
    prev_day_low_val  =  np.inf
    running_day_high  = -np.inf
    running_day_low   =  np.inf
    on_high = -np.inf
    on_low  =  np.inf
    on_published = True  # whether overnight levels for today have been published

    trades = []
    open_trade = None   # dict or None
    pending_setup = None  # dict or None

    for i in range(n):
        try:
            dt_ts = pd.Timestamp(dt_arr[i])
            date  = dt_ts.date()
            hour  = dt_ts.hour
            minute= dt_ts.minute
            bar_time = hour * 60 + minute

            # ── (1) SESSION LEVEL UPDATES ──────────────────────────
            if prev_date is None or date != prev_date:
                if prev_date is not None:
                    # publish previous day's high/low
                    active_levels.append({"price": running_day_high, "kind": "prev_day_high", "bar_idx": i})
                    active_levels.append({"price": running_day_low,  "kind": "prev_day_low",  "bar_idx": i})
                prev_date = date
                running_day_high = high_arr[i]
                running_day_low  = low_arr[i]
                on_high = -np.inf
                on_low  =  np.inf
                on_published = False
            else:
                running_day_high = max(running_day_high, high_arr[i])
                running_day_low  = min(running_day_low,  low_arr[i])

            # overnight window: 18:00–09:29
            if bar_time >= 18*60 or bar_time < 9*60 + 30:
                on_high = max(on_high, high_arr[i])
                on_low  = min(on_low,  low_arr[i])
            elif not on_published and on_high > -np.inf:
                active_levels.append({"price": on_high, "kind": "overnight_high", "bar_idx": i})
                active_levels.append({"price": on_low,  "kind": "overnight_low",  "bar_idx": i})
                on_published = True

            # add swing levels (only if pre-computed swing and i >= 5)
            if i >= 5 and swing_high_arr[i]:
                active_levels.append({"price": high_arr[i], "kind": "swing_high", "bar_idx": i})
            if i >= 5 and swing_low_arr[i]:
                active_levels.append({"price": low_arr[i],  "kind": "swing_low",  "bar_idx": i})

            # skip first 60 bars (EMA warmup)
            if i < 60:
                continue

            bias_bull = close_arr[i] > ema[i]
            bias_bear = close_arr[i] < ema[i]

            # ── (2) TRADE MANAGEMENT ──────────────────────────────
            if open_trade is not None:
                t = open_trade
                try:
                    if t["direction"] == "long":
                        # check SL
                        if low_arr[i] <= t["sl"]:
                            t["result"] = "BE" if t["be_triggered"] else "SL"
                            t["pnl_r"]  = 0.0 if t["be_triggered"] else -1.0
                            t["exit_bar"] = i
                            trades.append(t)
                            open_trade = None
                            pending_setup = None
                        elif not t["tp1_hit"] and high_arr[i] >= t["tp1"]:
                            t["tp1_hit"] = True
                            t["sl"] = t["entry"]  # move to BE
                            t["be_triggered"] = True
                        elif t["tp1_hit"] and not t["tp2_hit"] and high_arr[i] >= t["tp2"]:
                            t["tp2_hit"] = True
                        elif t["tp2_hit"] and high_arr[i] >= t["tp3"]:
                            t["result"] = "TP3"
                            t["pnl_r"]  = 3.0
                            t["exit_bar"] = i
                            trades.append(t)
                            open_trade = None
                            pending_setup = None
                        # timeout
                        elif i - t["entry_bar"] >= 100:
                            if t["tp2_hit"]:
                                t["result"] = "TP2"; t["pnl_r"] = 2.0
                            elif t["tp1_hit"]:
                                t["result"] = "TP1"; t["pnl_r"] = 1.0
                            else:
                                t["result"] = "SL" if not t["be_triggered"] else "BE"
                                t["pnl_r"]  = -1.0 if not t["be_triggered"] else 0.0
                            t["exit_bar"] = i
                            trades.append(t)
                            open_trade = None
                            pending_setup = None
                    else:  # short
                        if high_arr[i] >= t["sl"]:
                            t["result"] = "BE" if t["be_triggered"] else "SL"
                            t["pnl_r"]  = 0.0 if t["be_triggered"] else -1.0
                            t["exit_bar"] = i
                            trades.append(t)
                            open_trade = None
                            pending_setup = None
                        elif not t["tp1_hit"] and low_arr[i] <= t["tp1"]:
                            t["tp1_hit"] = True
                            t["sl"] = t["entry"]
                            t["be_triggered"] = True
                        elif t["tp1_hit"] and not t["tp2_hit"] and low_arr[i] <= t["tp2"]:
                            t["tp2_hit"] = True
                        elif t["tp2_hit"] and low_arr[i] <= t["tp3"]:
                            t["result"] = "TP3"
                            t["pnl_r"]  = 3.0
                            t["exit_bar"] = i
                            trades.append(t)
                            open_trade = None
                            pending_setup = None
                        elif i - t["entry_bar"] >= 100:
                            if t["tp2_hit"]:
                                t["result"] = "TP2"; t["pnl_r"] = 2.0
                            elif t["tp1_hit"]:
                                t["result"] = "TP1"; t["pnl_r"] = 1.0
                            else:
                                t["result"] = "SL" if not t["be_triggered"] else "BE"
                                t["pnl_r"]  = -1.0 if not t["be_triggered"] else 0.0
                            t["exit_bar"] = i
                            trades.append(t)
                            open_trade = None
                            pending_setup = None
                except Exception:
                    open_trade = None

            # ── pending limit order fill check ────────────────────
            if pending_setup is not None and open_trade is None:
                ps = pending_setup
                try:
                    bars_waiting = i - ps["setup_bar"]
                    filled = False
                    if ps["direction"] == "long":
                        if low_arr[i] <= ps["entry"] <= high_arr[i]:
                            filled = True
                    else:
                        if low_arr[i] <= ps["entry"] <= high_arr[i]:
                            filled = True

                    if filled:
                        open_trade = {
                            "direction":  ps["direction"],
                            "entry":      ps["entry"],
                            "sl":         ps["sl"],
                            "tp1":        ps["tp1"],
                            "tp2":        ps["tp2"],
                            "tp3":        ps["tp3"],
                            "entry_bar":  i,
                            "tp1_hit":    False,
                            "tp2_hit":    False,
                            "be_triggered": False,
                            "result":     None,
                            "pnl_r":      None,
                            "exit_bar":   None,
                            "sweep_type": ps["sweep_type"],
                            "sweep_bar":  ps["sweep_bar"],
                            "entry_dt":   dt_ts,
                        }
                        pending_setup = None
                    elif bars_waiting >= 8:
                        pending_setup = None
                except Exception:
                    pending_setup = None

            # ── (3) KILL ZONE + SWEEP + FVG ───────────────────────
            if open_trade is None and pending_setup is None and in_kill_zone(dt_ts):
                try:
                    for lvl in active_levels:
                        if i - lvl["bar_idx"] < 3:
                            continue

                        price = lvl["price"]
                        kind  = lvl["kind"]

                        swept_bull = False
                        swept_bear = False

                        if sweep_mode == 1:
                            swept_bull = (low_arr[i]  < price) and bias_bull
                            swept_bear = (high_arr[i] > price) and bias_bear
                        elif sweep_mode == 2:
                            swept_bull = (low_arr[i]  < price and close_arr[i] > price) and bias_bull
                            swept_bear = (high_arr[i] > price and close_arr[i] < price) and bias_bear
                        elif sweep_mode == 3:
                            # check prior bar for close-back
                            if i >= 1:
                                swept_bull = (low_arr[i-1]  < price and close_arr[i-1] > price and
                                              close_arr[i] > open_arr[i]) and bias_bull
                                swept_bear = (high_arr[i-1] > price and close_arr[i-1] < price and
                                              close_arr[i] < open_arr[i]) and bias_bear

                        direction = None
                        sweep_bar = i
                        sweep_extreme = None

                        if swept_bull:
                            direction = "long"
                            sweep_extreme = low_arr[i-1] if sweep_mode == 3 else low_arr[i]
                        elif swept_bear:
                            direction = "short"
                            sweep_extreme = high_arr[i-1] if sweep_mode == 3 else high_arr[i]

                        if direction is None:
                            continue

                        # scan FVG in next 6 bars
                        fvg_found = False
                        for j in range(i, min(i+7, n)):
                            if j < 2:
                                continue
                            if direction == "long":
                                if low_arr[j-2] > high_arr[j]:
                                    fvg_top = low_arr[j-2]
                                    fvg_bot = high_arr[j]
                                    fvg_size = fvg_top - fvg_bot
                                    if fvg_size < 2.0:
                                        continue
                                    entry = (fvg_top + fvg_bot) / 2.0
                                    # SL calculation
                                    if sl_config == "A":
                                        sl = sweep_extreme - 3.0
                                    elif sl_config == "B":
                                        sl = price - 3.0
                                    else:  # C
                                        sl = fvg_bot - 3.0
                                    risk = entry - sl
                                    if risk < 3.0 or risk > 120.0:
                                        continue
                                    tp1 = entry + risk * 1.0
                                    tp2 = entry + risk * 2.0
                                    tp3 = entry + risk * 3.0
                                    fvg_found = True
                                    pending_setup = {
                                        "direction": "long",
                                        "entry": entry, "sl": sl,
                                        "tp1": tp1, "tp2": tp2, "tp3": tp3,
                                        "setup_bar": i,
                                        "sweep_bar": sweep_bar,
                                        "sweep_type": f"{kind}",
                                        "fvg_top": fvg_top, "fvg_bot": fvg_bot,
                                    }
                                    break
                            else:  # short
                                if high_arr[j-2] < low_arr[j]:
                                    fvg_top = low_arr[j]
                                    fvg_bot = high_arr[j-2]
                                    fvg_size = fvg_top - fvg_bot
                                    if fvg_size < 2.0:
                                        continue
                                    entry = (fvg_top + fvg_bot) / 2.0
                                    if sl_config == "A":
                                        sl = sweep_extreme + 3.0
                                    elif sl_config == "B":
                                        sl = price + 3.0
                                    else:  # C
                                        sl = fvg_top + 3.0
                                    risk = sl - entry
                                    if risk < 3.0 or risk > 120.0:
                                        continue
                                    tp1 = entry - risk * 1.0
                                    tp2 = entry - risk * 2.0
                                    tp3 = entry - risk * 3.0
                                    fvg_found = True
                                    pending_setup = {
                                        "direction": "short",
                                        "entry": entry, "sl": sl,
                                        "tp1": tp1, "tp2": tp2, "tp3": tp3,
                                        "setup_bar": i,
                                        "sweep_bar": sweep_bar,
                                        "sweep_type": f"{kind}",
                                        "fvg_top": fvg_top, "fvg_bot": fvg_bot,
                                    }
                                    break

                        if fvg_found:
                            break  # only one setup per bar

                except Exception:
                    pass

            # ── (4) PRUNE OLD LEVELS ──────────────────────────────
            active_levels = [lv for lv in active_levels if i - lv["bar_idx"] <= 200]

        except Exception:
            pass

    # close any still-open trade at end
    if open_trade is not None:
        t = open_trade
        if t["tp2_hit"]:
            t["result"] = "TP2"; t["pnl_r"] = 2.0
        elif t["tp1_hit"]:
            t["result"] = "TP1"; t["pnl_r"] = 1.0
        else:
            t["result"] = "SL" if not t["be_triggered"] else "BE"
            t["pnl_r"]  = -1.0 if not t["be_triggered"] else 0.0
        t["exit_bar"] = n - 1
        trades.append(t)

    return trades

# ─────────────────────────────────────────────
# 6. METRICS
# ─────────────────────────────────────────────
def compute_metrics(trades, df):
    if not trades:
        return {
            "total": 0, "win_rate": 0.0, "avg_r": 0.0,
            "profit_factor": 0.0, "max_dd_r": 0.0,
            "trades_per_day": 0.0,
            "sl_count": 0, "be_count": 0, "tp1_count": 0,
            "tp2_count": 0, "tp3_count": 0,
        }
    pnl_r = [t["pnl_r"] for t in trades]
    wins   = [r for r in pnl_r if r > 0]
    losses = [r for r in pnl_r if r < 0]
    total  = len(pnl_r)
    win_rate = len(wins) / total if total else 0
    avg_r    = np.mean(pnl_r) if pnl_r else 0
    gross_profit = sum(wins)
    gross_loss   = abs(sum(losses))
    pf = gross_profit / gross_loss if gross_loss > 0 else (np.inf if gross_profit > 0 else 0.0)

    # max drawdown
    equity = np.cumsum(pnl_r)
    peak = np.maximum.accumulate(equity)
    dd = peak - equity
    max_dd = dd.max() if len(dd) else 0.0

    # trades per day
    date_range_days = (df["Datetime"].iloc[-1] - df["Datetime"].iloc[0]).days
    tpd = total / date_range_days if date_range_days > 0 else 0.0

    results = [t["result"] for t in trades]
    return {
        "total":        total,
        "win_rate":     round(win_rate * 100, 1),
        "avg_r":        round(float(avg_r), 3),
        "profit_factor":round(float(pf), 2),
        "max_dd_r":     round(float(max_dd), 2),
        "trades_per_day": round(tpd, 2),
        "sl_count":  results.count("SL"),
        "be_count":  results.count("BE"),
        "tp1_count": results.count("TP1"),
        "tp2_count": results.count("TP2"),
        "tp3_count": results.count("TP3"),
    }

# ─────────────────────────────────────────────
# 7. REPORTING
# ─────────────────────────────────────────────
def print_config_result(name, metrics):
    print(f"\n{'─'*55}")
    print(f" Config : {name}")
    print(f"{'─'*55}")
    print(f"  Total trades    : {metrics['total']}")
    print(f"  Win rate        : {metrics['win_rate']}%")
    print(f"  Avg R/trade     : {metrics['avg_r']}")
    print(f"  Profit factor   : {metrics['profit_factor']}")
    print(f"  Max drawdown R  : {metrics['max_dd_r']}")
    print(f"  Trades/day      : {metrics['trades_per_day']}")
    print(f"  Breakdown → SL:{metrics['sl_count']}  BE:{metrics['be_count']}  "
          f"TP1:{metrics['tp1_count']}  TP2:{metrics['tp2_count']}  TP3:{metrics['tp3_count']}")

def print_trade_log(trades):
    print(f"\n{'═'*100}")
    print("FULL TRADE LOG")
    print(f"{'═'*100}")
    hdr = f"{'Date':<12} {'Time_ET':<8} {'Dir':<6} {'SweepType':<20} {'Entry':>8} {'SL':>8} "
    hdr += f"{'TP1':>8} {'TP2':>8} {'TP3':>8} {'Result':<6} {'PnL_R':>6}"
    print(hdr)
    print("─" * 100)
    for t in trades:
        try:
            dt = t["entry_dt"]
            date_s  = dt.strftime("%Y-%m-%d")
            time_s  = dt.strftime("%H:%M")
            direc   = t["direction"]
            st      = t["sweep_type"][:19]
            entry   = f"{t['entry']:.2f}"
            sl      = f"{t['sl']:.2f}"
            tp1     = f"{t['tp1']:.2f}"
            tp2     = f"{t['tp2']:.2f}"
            tp3     = f"{t['tp3']:.2f}"
            result  = t["result"] or "OPEN"
            pnl     = f"{t['pnl_r']:.1f}" if t["pnl_r"] is not None else "?"
            print(f"{date_s:<12} {time_s:<8} {direc:<6} {st:<20} {entry:>8} {sl:>8} "
                  f"{tp1:>8} {tp2:>8} {tp3:>8} {result:<6} {pnl:>6}")
        except Exception:
            pass

# ─────────────────────────────────────────────
# 8. MAIN
# ─────────────────────────────────────────────
def main():
    try:
        df = load_data()
    except RuntimeError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    sweep_modes = [1, 2, 3]
    sl_configs  = ["A", "B", "C"]
    all_results = {}  # name -> metrics
    all_trades  = {}  # name -> trades list

    for sm in sweep_modes:
        for sl in sl_configs:
            name = f"Sweep{sm}_SL{sl}"
            print(f"\nRunning {name} ...", end=" ", flush=True)
            try:
                trades = backtest(df, sweep_mode=sm, sl_config=sl)
            except Exception as e:
                print(f"ERROR: {e}")
                trades = []
            metrics = compute_metrics(trades, df)
            all_results[name] = metrics
            all_trades[name]  = trades
            print(f"done  ({metrics['total']} trades)")
            print_config_result(name, metrics)

    # ── Summary table ──
    print(f"\n\n{'═'*75}")
    print("SUMMARY TABLE — ranked by Profit Factor")
    print(f"{'═'*75}")
    header = f"{'Config':<18} {'Trades':>7} {'WinRate%':>9} {'AvgR':>7} {'PF':>7} {'MaxDD_R':>8} {'TPD':>6}"
    print(header)
    print("─" * 75)
    ranked = sorted(all_results.items(), key=lambda x: x[1]["profit_factor"], reverse=True)
    for name, m in ranked:
        print(f"{name:<18} {m['total']:>7} {m['win_rate']:>9} {m['avg_r']:>7} "
              f"{m['profit_factor']:>7} {m['max_dd_r']:>8} {m['trades_per_day']:>6}")
    print(f"{'═'*75}")

    # ── Best config trade log ──
    best_name = ranked[0][0] if ranked else None
    if best_name and all_trades[best_name]:
        print(f"\nBest config: {best_name}  (PF={all_results[best_name]['profit_factor']})")
        print_trade_log(all_trades[best_name])
    else:
        print("\nNo trades to display for trade log.")

if __name__ == "__main__":
    main()
