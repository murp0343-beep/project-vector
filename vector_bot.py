import json
import os
import time
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

import gspread
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest

# ==============================================================================
# CONFIGURATION
# ==============================================================================
VECTOR_SHEET_ID = "19yPJ-R9mnCemwZFUh7VGS-LnP-tA-DOavkC93gBWRlk"

RISK_ASSETS = ["SPY", "QQQ", "VXUS"]
SAFE_ASSET = "SGOV"
ALL_SYMBOLS = RISK_ASSETS + [SAFE_ASSET]

LOOKBACK_3M_DAYS = 63    # ~3 months of trading days
LOOKBACK_6M_DAYS = 126   # ~6 months of trading days
WEIGHT_3M = 0.50
WEIGHT_6M = 0.50

INVEST_PCT = 0.98        # Invest 98% of equity, keeping 2% cash buffer for fills
MIN_ORDER_DOLLARS = 25.0 # Skip tiny dust orders
BENCHMARK_HYSA_APY = 0.0425


# ==============================================================================
# HELPERS
# ==============================================================================
def _to_float(val, default=0.0):
    if val is None or val == "":
        return default
    s = str(val).strip().replace("$", "").replace("%", "").replace(",", "").replace("+", "")
    try:
        return float(s)
    except ValueError:
        return default


def get_or_create_ws(sh, title, rows=500, cols=16):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=rows, cols=cols)


def fetch_momentum_metrics(data_client):
    """Fetch adjusted daily IEX bars and compute 3M, 6M, and blended momentum."""
    end_dt = datetime.now(ZoneInfo("UTC"))
    start_dt = end_dt - timedelta(days=230)

    req = StockBarsRequest(
        symbol_or_symbols=ALL_SYMBOLS,
        timeframe=TimeFrame.Day,
        start=start_dt,
        end=end_dt,
        feed=DataFeed.IEX,
        adjustment=Adjustment.ALL,
    )
    barset = data_client.get_stock_bars(req)
    bar_map = barset.data if hasattr(barset, "data") else {}

    metrics = {}
    for sym in ALL_SYMBOLS:
        bars = sorted(bar_map.get(sym, []), key=lambda b: b.timestamp)
        if len(bars) < 20:
            raise RuntimeError(f"Insufficient historical bars returned for {sym}: {len(bars)}")

        latest_close = float(bars[-1].close)
        idx_3m = max(0, len(bars) - 1 - LOOKBACK_3M_DAYS)
        idx_6m = max(0, len(bars) - 1 - LOOKBACK_6M_DAYS)

        close_3m = float(bars[idx_3m].close)
        close_6m = float(bars[idx_6m].close)

        ret_3m = (latest_close / close_3m) - 1.0
        ret_6m = (latest_close / close_6m) - 1.0
        blended = (WEIGHT_3M * ret_3m) + (WEIGHT_6M * ret_6m)

        metrics[sym] = {
            "symbol": sym,
            "price": latest_close,
            "bars": len(bars),
            "ret_3m": ret_3m,
            "ret_6m": ret_6m,
            "score": blended,
            "last_bar_date": bars[-1].timestamp.strftime("%Y-%m-%d"),
        }
    return metrics


def select_target_etf(metrics):
    """Dual Momentum: top risk ETF if its score beats SGOV, otherwise SGOV."""
    safe_score = metrics[SAFE_ASSET]["score"]
    ranked_risk = sorted([metrics[s] for s in RISK_ASSETS], key=lambda x: x["score"], reverse=True)
    top_risk = ranked_risk[0]

    if top_risk["score"] > safe_score:
        target = top_risk["symbol"]
        reason = (
            f"{target} leads risk assets ({top_risk['score']:+.2%}) "
            f"and beats {SAFE_ASSET} ({safe_score:+.2%})"
        )
    else:
        target = SAFE_ASSET
        reason = (
            f"Defensive rotation: top risk {top_risk['symbol']} ({top_risk['score']:+.2%}) "
            f"trails {SAFE_ASSET} ({safe_score:+.2%})"
        )
    return target, reason, ranked_risk


# ==============================================================================
# MAIN BOT LOGIC
# ==============================================================================
def run_vector():
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    alpaca_key = os.environ.get("ALPACA_API_KEY")
    alpaca_secret = os.environ.get("ALPACA_SECRET_KEY")

    if not sa_json:
        raise RuntimeError("Missing GOOGLE_SERVICE_ACCOUNT_JSON environment variable.")
    if not alpaca_key or not alpaca_secret:
        raise RuntimeError("Missing ALPACA_API_KEY or ALPACA_SECRET_KEY environment variable.")

    # 1. Connect to Google Sheets & Alpaca Paper
    gc = gspread.service_account_from_dict(json.loads(sa_json))
    sh = gc.open_by_key(VECTOR_SHEET_ID)

    trading_client = TradingClient(api_key=alpaca_key, secret_key=alpaca_secret, paper=True)
    data_client = StockHistoricalDataClient(api_key=alpaca_key, secret_key=alpaca_secret)

    now_dt = datetime.now(ZoneInfo("America/Chicago"))
    now_cst = now_dt.strftime("%Y-%m-%d %I:%M %p CST")
    now_utc = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M UTC")
    today_iso = now_dt.date().isoformat()

    # 2. Fetch Account, Clock, Positions, and Open Orders
    account = trading_client.get_account()
    clock = trading_client.get_clock()
    market_open = bool(clock.is_open)
    equity = float(account.equity)
    cash = float(account.cash)
    buying_power = float(account.buying_power)

    positions = trading_client.get_all_positions()
    pos_map = {p.symbol: p for p in positions}
    open_orders = trading_client.get_orders(filter=GetOrdersRequest(status=QueryOrderStatus.OPEN))

    # 3. Compute Dual-Momentum Signal
    metrics = fetch_momentum_metrics(data_client)
    target_sym, signal_reason, ranked_risk = select_target_etf(metrics)
    spy_price = metrics["SPY"]["price"]

    # 4. Rebalance Logic (with Duplicate-Order Protection)
    new_orders_logged = []
    rebalance_status = "No Action Needed"

    if open_orders:
        open_syms = ", ".join(sorted({o.symbol for o in open_orders}))
        rebalance_status = f"Skipped (Pending Open Orders: {open_syms})"
    else:
        # Sell any held ETF that is NOT the target ETF
        sells_submitted = False
        for sym, pos in pos_map.items():
            if sym != target_sym and sym in ALL_SYMBOLS:
                mkt_val = abs(float(pos.market_value))
                order = trading_client.close_position(sym)
                new_orders_logged.append([
                    now_utc, "SELL (Rotate Out)", sym, f"{mkt_val:.2f}",
                    str(order.id), str(order.status), signal_reason, f"{equity:.2f}"
                ])
                sells_submitted = True

        if sells_submitted and market_open:
            time.sleep(3)
            account = trading_client.get_account()
            cash = float(account.cash)
            buying_power = float(account.buying_power)
            positions = trading_client.get_all_positions()
            pos_map = {p.symbol: p for p in positions}

        # Buy target ETF if we don't already hold ~90%+ of equity in it
        current_target_val = float(pos_map[target_sym].market_value) if target_sym in pos_map else 0.0
        desired_target_val = equity * INVEST_PCT
        shortfall = desired_target_val - current_target_val

        if sells_submitted and not market_open:
            rebalance_status = f"Sell Queued for Next Open (Will Buy {target_sym} After Fill)"
        elif shortfall >= max(MIN_ORDER_DOLLARS, equity * 0.05):
            order_notional = round(min(shortfall, buying_power * 0.98), 2)
            if order_notional >= MIN_ORDER_DOLLARS:
                buy_req = MarketOrderRequest(
                    symbol=target_sym,
                    notional=order_notional,
                    side=OrderSide.BUY,
                    time_in_force=TimeInForce.DAY,
                )
                order = trading_client.submit_order(order_data=buy_req)
                new_orders_logged.append([
                    now_utc, "BUY (Target)", target_sym, f"{order_notional:.2f}",
                    str(order.id), str(order.status), signal_reason, f"{equity:.2f}"
                ])
                rebalance_status = (
                    f"Bought ${order_notional:,.2f} of {target_sym}"
                    if market_open
                    else f"Queued ${order_notional:,.2f} {target_sym} for Next Open"
                )
            else:
                rebalance_status = "Waiting on Buying Power"
        else:
            rebalance_status = f"Already Allocated to {target_sym}"

    # 5. Update Trade_Ledger
    ledger_headers = [
        "Timestamp (UTC)", "Action", "Symbol", "Notional ($)",
        "Order ID", "Order Status", "Signal Reason", "Account Equity ($)"
    ]
    ws_ledger = get_or_create_ws(sh, "Trade_Ledger", rows=1000, cols=8)
    ledger_rows = ws_ledger.get_all_values()
    if not ledger_rows or not ledger_rows[0] or ledger_rows[0][0] != "Timestamp (UTC)":
        ws_ledger.clear()
        ws_ledger.update(values=[ledger_headers], range_name="A1", value_input_option="USER_ENTERED")
        ws_ledger.batch_format([
            {"range": "A1:H1", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        ])
    for ord_row in new_orders_logged:
        ws_ledger.append_row(ord_row, value_input_option="USER_ENTERED")

    # 6. Update Equity_History & Compute Benchmarks
    hist_headers = [
        "Date (CST)", "Run Time (CST)", "Portfolio Equity ($)", "Cash ($)",
        "Target ETF", "SPY Price ($)", "SPY Benchmark ($)", "HYSA Benchmark ($)",
        "Bot Return (%)", "SPY Return (%)", "HYSA Return (%)"
    ]
    ws_hist = get_or_create_ws(sh, "Equity_History", rows=1000, cols=11)
    hist_rows = ws_hist.get_all_values()
    if not hist_rows or not hist_rows[0] or hist_rows[0][0] != "Date (CST)":
        ws_hist.clear()
        ws_hist.update(values=[hist_headers], range_name="A1", value_input_option="USER_ENTERED")
        ws_hist.batch_format([
            {"range": "A1:K1", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        ])
        hist_data = []
    else:
        hist_data = [r for r in hist_rows[1:] if any(c.strip() for c in r)]

    if hist_data:
        start_date_str = hist_data[0][0].strip()
        start_equity = _to_float(hist_data[0][2], equity)
        start_spy = _to_float(hist_data[0][5], spy_price)
    else:
        start_date_str = today_iso
        start_equity = equity
        start_spy = spy_price

    start_d = date.fromisoformat(start_date_str)
    days_elapsed = max(0, (now_dt.date() - start_d).days)

    bot_return = ((equity / start_equity) - 1.0) if start_equity > 0 else 0.0
    spy_return = ((spy_price / start_spy) - 1.0) if start_spy > 0 else 0.0
    hysa_return = (1.0 + BENCHMARK_HYSA_APY) ** (days_elapsed / 365.0) - 1.0

    spy_bench_val = start_equity * (1.0 + spy_return)
    hysa_bench_val = start_equity * (1.0 + hysa_return)

    ws_hist.append_row([
        today_iso, now_cst, round(equity, 2), round(cash, 2), target_sym,
        round(spy_price, 2), round(spy_bench_val, 2), round(hysa_bench_val, 2),
        bot_return, spy_return, hysa_return
    ], value_input_option="USER_ENTERED")

    # 7. Append Run_Log
    log_headers = ["Run Time (CST)", "Market Open", "Target ETF", "Rebalance Action", "Orders Sent", "Equity ($)", "Signal Reason"]
    ws_log = get_or_create_ws(sh, "Run_Log", rows=500, cols=7)
    log_rows = ws_log.get_all_values()
    if not log_rows or not log_rows[0] or log_rows[0][0] != "Run Time (CST)":
        ws_log.clear()
        ws_log.update(values=[log_headers], range_name="A1", value_input_option="USER_ENTERED")
        ws_log.batch_format([
            {"range": "A1:G1", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        ])
    ws_log.append_row([
        now_cst, "YES" if market_open else "NO", target_sym,
        rebalance_status, len(new_orders_logged), round(equity, 2), signal_reason
    ], value_input_option="USER_ENTERED")

    # 8. Build Vector_Dashboard
    held_str = ", ".join([f"{p.symbol} (${float(p.market_value):,.0f})" for p in positions]) if positions else "100% Cash"
    total_pnl = equity - start_equity
    alpha_vs_spy = bot_return - spy_return
    alpha_vs_hysa = bot_return - hysa_return

    ws_dash = get_or_create_ws(sh, "Vector_Dashboard", rows=100, cols=10)
    dash_rows = [
        ["PROJECT VECTOR - DUAL-MOMENTUM ETF DESK", "", "", "", "", "", "", f"Updated: {now_cst}"],
        ["", "", "", "", "", "", "", ""],
        ["PORTFOLIO OVERVIEW", "Value", "", "STRATEGY SNAPSHOT", "Value", "", "BENCHMARKS (vs. START)", "Value"],
        ["Current Equity ($)", equity, "", "Target Signal ETF", target_sym, "", "Starting Equity ($)", start_equity],
        ["Cash Available ($)", cash, "", "Current Holdings", held_str, "", "Test Duration (Days)", days_elapsed],
        ["Total Net P&L ($)", total_pnl, "", "Market Status", "OPEN" if market_open else "CLOSED", "", "Bot Return (%)", bot_return],
        ["Bot Return (%)", bot_return, "", "Latest Action", rebalance_status, "", "SPY Buy-and-Hold (%)", spy_return],
        ["Orders Sent (Run)", len(new_orders_logged), "", "Momentum Formula", "50% 3M / 50% 6M", "", "Alpha vs. SPY (%)", alpha_vs_spy],
        ["", "", "", "Defensive Floor", SAFE_ASSET, "", f"HYSA ({BENCHMARK_HYSA_APY:.2%} APY)", hysa_return],
        ["", "", "", "", "", "", "Alpha vs. HYSA (%)", alpha_vs_hysa],
        ["", "", "", "", "", "", "", ""],
        ["MOMENTUM RANKINGS", "Role", "Latest Price ($)", "3M Return (%)", "6M Return (%)", "Blended Score (%)", "Last Bar Date", "Status"],
    ]

    ordered_all = ranked_risk + [metrics[SAFE_ASSET]]
    for m in ordered_all:
        role = "Risk Equity" if m["symbol"] in RISK_ASSETS else "Treasury Floor"
        status_txt = "SELECTED TARGET" if m["symbol"] == target_sym else ("Safe Benchmark" if m["symbol"] == SAFE_ASSET else "Standby")
        dash_rows.append([
            m["symbol"], role, m["price"], m["ret_3m"], m["ret_6m"],
            m["score"], m["last_bar_date"], status_txt
        ])

    ws_dash.clear()
    ws_dash.update(values=dash_rows, range_name="A1", value_input_option="USER_ENTERED")
    last_row = 12 + len(ordered_all)
    ws_dash.batch_format([
        {"range": "A1:H1", "format": {"backgroundColor": {"red": 0.12, "green": 0.22, "blue": 0.36}, "textFormat": {"bold": True, "fontSize": 12, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}}}},
        {"range": "A3:B3", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "D3:E3", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "G3:H3", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "A12:H12", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "B4:B6", "format": {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}}},
        {"range": "B7", "format": {"numberFormat": {"type": "PERCENT", "pattern": "+0.00%;-0.00%;0.00%"}}},
        {"range": "H4", "format": {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}}},
        {"range": "H6:H10", "format": {"numberFormat": {"type": "PERCENT", "pattern": "+0.00%;-0.00%;0.00%"}}},
        {"range": f"C13:C{last_row}", "format": {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}}},
        {"range": f"D13:F{last_row}", "format": {"numberFormat": {"type": "PERCENT", "pattern": "+0.00%;-0.00%;0.00%"}}},
    ])

    print(f"Vector run complete: Target={target_sym} | Status={rebalance_status} | Equity=${equity:,.2f}")


if __name__ == "__main__":
    run_vector()
