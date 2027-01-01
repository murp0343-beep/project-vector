import json
import os
import traceback
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest

# ==============================================================================
# CONFIGURATION
# ==============================================================================
VECTOR_SHEET_ID = "19yPJ-R9mnCemwZFUh7VGS-LnP-tA-DOavkC93gBWRlk"

RISK_ETFS = ["SPY", "VXUS", "QQQ"]
DEFENSIVE_ETF = "SGOV"
ALL_ETFS = RISK_ETFS + [DEFENSIVE_ETF]

TARGET_ALLOC_PCT = 0.98    # Deploy 98% of equity, leave 2% cash buffer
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


def send_alert(message):
    webhook_url = os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return
    try:
        payload = json.dumps({"content": message[:1900]}).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "ProjectVector/1.0"},
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"Alert webhook warning: {e}")


def get_or_create_ws(sh, title, rows=500, cols=14):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=rows, cols=cols)


def compute_momentum(data_client, symbols):
    """Compute 50% 3M (63 trading days) + 50% 6M (126 trading days) blended return."""
    end_dt = datetime.now(ZoneInfo("UTC"))
    start_dt = end_dt - timedelta(days=240)

    req = StockBarsRequest(
        symbol_or_symbols=symbols,
        timeframe=TimeFrame.Day,
        start=start_dt,
        end=end_dt,
        adjustment="all",
        feed="iex",
    )
    bars = data_client.get_stock_bars(req).df

    results = {}
    for sym in symbols:
        if sym not in bars.index.get_level_values(0):
            raise RuntimeError(f"No historical bar data returned for {sym}.")
        df = bars.loc[sym].sort_index()
        closes = df["close"].tolist()
        last_date = df.index[-1].strftime("%Y-%m-%d")
        latest_price = float(closes[-1])

        idx_3m = max(0, len(closes) - 64)
        idx_6m = max(0, len(closes) - 127)
        ret_3m = (latest_price / float(closes[idx_3m])) - 1.0
        ret_6m = (latest_price / float(closes[idx_6m])) - 1.0
        blended = 0.5 * ret_3m + 0.5 * ret_6m

        results[sym] = {
            "symbol": sym,
            "role": "Treasury Floor" if sym == DEFENSIVE_ETF else "Risk Equity",
            "price": latest_price,
            "ret_3m": ret_3m,
            "ret_6m": ret_6m,
            "blended": blended,
            "last_bar": last_date,
        }
    return results


# ==============================================================================
# MAIN BOT LOGIC
# ==============================================================================
def run_vector():
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    api_key = os.environ.get("ALPACA_API_KEY")
    secret_key = os.environ.get("ALPACA_SECRET_KEY")

    if not sa_json or not api_key or not secret_key:
        raise RuntimeError("Missing GOOGLE_SERVICE_ACCOUNT_JSON, ALPACA_API_KEY, or ALPACA_SECRET_KEY.")

    gc = gspread.service_account_from_dict(json.loads(sa_json))
    sh = gc.open_by_key(VECTOR_SHEET_ID)

    trading_client = TradingClient(api_key, secret_key, paper=True)
    data_client = StockHistoricalDataClient(api_key, secret_key)

    now_dt = datetime.now(ZoneInfo("America/Chicago"))
    now_cst = now_dt.strftime("%Y-%m-%d %I:%M %p CST")
    now_utc = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M UTC")
    today_iso = now_dt.date().isoformat()

    # 1. Fetch Alpaca account, clock, positions, and open orders
    account = trading_client.get_account()
    clock = trading_client.get_clock()
    market_open = bool(clock.is_open)

    equity = float(account.equity)
    cash = float(account.cash)
    positions = trading_client.get_all_positions()
    pos_map = {p.symbol: float(p.market_value) for p in positions}

    open_orders = trading_client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))
    open_order_syms = {o.symbol for o in open_orders}

    # 2. Compute Dual-Momentum Signal
    mom = compute_momentum(data_client, ALL_ETFS)
    risk_ranked = sorted([mom[s] for s in RISK_ETFS], key=lambda x: x["blended"], reverse=True)
    top_risk = risk_ranked[0]
    floor = mom[DEFENSIVE_ETF]

    if top_risk["blended"] > floor["blended"]:
        target_sym = top_risk["symbol"]
        signal_reason = (
            f"Risk-on rotation: top risk {top_risk['symbol']} ({top_risk['blended']:+.2%}) "
            f"beats {DEFENSIVE_ETF} ({floor['blended']:+.2%})"
        )
    else:
        target_sym = DEFENSIVE_ETF
        signal_reason = (
            f"Defensive rotation: top risk {top_risk['symbol']} ({top_risk['blended']:+.2%}) "
            f"trails {DEFENSIVE_ETF} ({floor['blended']:+.2%})"
        )

    # 3. Rebalance Logic (skip duplicate orders if already holding or queued)
    ws_ledger = get_or_create_ws(sh, "Trade_Ledger", rows=1000, cols=8)
    ledger_headers = [
        "Timestamp (UTC)", "Action", "Symbol", "Notional ($)",
        "Order ID", "Order Status", "Signal Reason", "Account Equity ($)"
    ]
    if not ws_ledger.get_all_values():
        ws_ledger.update(values=[ledger_headers], range_name="A1", value_input_option="USER_ENTERED")
        ws_ledger.batch_format([
            {"range": "A1:H1", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        ])

    new_orders_logged = 0
    rebalance_status = f"Holding {target_sym}"

    # Liquidate non-target positions if any
    for sym, mkt_val in pos_map.items():
        if sym != target_sym and mkt_val > 1.0:
            order = trading_client.close_position(sym)
            ws_ledger.append_row([
                now_utc, "SELL (Rotate Out)", sym, round(mkt_val, 2),
                str(order.id), str(order.status), signal_reason, round(equity, 2)
            ], value_input_option="USER_ENTERED")
            new_orders_logged += 1

    # Buy target if not already holding >= 90% and not already queued
    target_val = pos_map.get(target_sym, 0.0)
    target_notional = round(equity * TARGET_ALLOC_PCT, 2)

    if target_sym in open_order_syms:
        rebalance_status = f"Order Already Queued for {target_sym}"
    elif target_val < equity * 0.90:
        buy_amt = round(max(0.0, target_notional - target_val), 2)
        if buy_amt >= 10.0:
            order_req = MarketOrderRequest(
                symbol=target_sym,
                notional=buy_amt,
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY,
            )
            order = trading_client.submit_order(order_data=order_req)
            ws_ledger.append_row([
                now_utc, "BUY (Target)", target_sym, buy_amt,
                str(order.id), str(order.status), signal_reason, round(equity, 2)
            ], value_input_option="USER_ENTERED")
            new_orders_logged += 1
            if market_open:
                rebalance_status = f"Bought ${buy_amt:,.2f} {target_sym}"
            else:
                rebalance_status = f"Queued ${buy_amt:,.2f} {target_sym} for Next Open"

    # 4. Update Equity_History and Benchmarks
    ws_hist = get_or_create_ws(sh, "Equity_History", rows=1000, cols=11)
    hist_headers = [
        "Date (CST)", "Run Time (CST)", "Portfolio Equity ($)", "Cash ($)",
        "Target ETF", "SPY Price ($)", "SPY Benchmark ($)", "HYSA Benchmark ($)",
        "Bot Return (%)", "SPY Return (%)", "HYSA Return (%)"
    ]
    hist_rows = ws_hist.get_all_values()
    if not hist_rows:
        ws_hist.update(values=[hist_headers], range_name="A1", value_input_option="USER_ENTERED")
        ws_hist.batch_format([
            {"range": "A1:K1", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        ])
        start_equity = equity
        start_spy = mom["SPY"]["price"]
        start_date_str = today_iso
    else:
        first_row = hist_rows[1] if len(hist_rows) > 1 else None
        if first_row and len(first_row) >= 6:
            start_date_str = first_row[0].strip() or today_iso
            start_equity = _to_float(first_row[2], equity)
            start_spy = _to_float(first_row[5], mom["SPY"]["price"])
        else:
            start_date_str = today_iso
            start_equity = equity
            start_spy = mom["SPY"]["price"]

    days_elapsed = max(0, (now_dt.date() - date.fromisoformat(start_date_str)).days)
    bot_ret = (equity / start_equity) - 1.0 if start_equity > 0 else 0.0
    spy_ret = (mom["SPY"]["price"] / start_spy) - 1.0 if start_spy > 0 else 0.0
    hysa_ret = ((1.0 + BENCHMARK_HYSA_APY) ** (days_elapsed / 365.0)) - 1.0

    spy_bench_val = start_equity * (1.0 + spy_ret)
    hysa_bench_val = start_equity * (1.0 + hysa_ret)
    total_pnl = equity - start_equity
    alpha_vs_spy = bot_ret - spy_ret
    alpha_vs_hysa = bot_ret - hysa_ret

    ws_hist.append_row([
        today_iso, now_cst, round(equity, 2), round(cash, 2), target_sym,
        round(mom["SPY"]["price"], 2), round(spy_bench_val, 2), round(hysa_bench_val, 2),
        round(bot_ret * 100.0, 2), round(spy_ret * 100.0, 2), round(hysa_ret * 100.0, 2)
    ], value_input_option="USER_ENTERED")

    # 5. Append Run_Log
    ws_log = get_or_create_ws(sh, "Run_Log", rows=1000, cols=7)
    log_headers = ["Run Time (CST)", "Market Open", "Target ETF", "Rebalance Action", "Orders Sent", "Equity ($)", "Signal Reason"]
    if not ws_log.get_all_values():
        ws_log.update(values=[log_headers], range_name="A1", value_input_option="USER_ENTERED")
        ws_log.batch_format([
            {"range": "A1:G1", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        ])
    ws_log.append_row([
        now_cst, "YES" if market_open else "NO", target_sym,
        rebalance_status, new_orders_logged, round(equity, 2), signal_reason
    ], value_input_option="USER_ENTERED")

    # 6. Update Vector_Dashboard
    holdings_str = ", ".join([f"{s} (${v:,.0f})" for s, v in pos_map.items()]) if pos_map else "100% Cash"
    ws_dash = get_or_create_ws(sh, "Vector_Dashboard", rows=50, cols=10)
    dash_rows = [
        ["PROJECT VECTOR - DUAL-MOMENTUM ETF DESK", "", "", "", "", "", "", f"Updated: {now_cst}"],
        ["", "", "", "", "", "", "", ""],
        ["PORTFOLIO OVERVIEW", "Value", "", "STRATEGY SNAPSHOT", "Value", "", "BENCHMARKS (vs. START)", "Value"],
        ["Current Equity ($)", round(equity, 2), "", "Target Signal ETF", target_sym, "", "Starting Equity ($)", round(start_equity, 2)],
        ["Cash Available ($)", round(cash, 2), "", "Current Holdings", holdings_str, "", "Test Duration (Days)", days_elapsed],
        ["Total Net P&L ($)", round(total_pnl, 2), "", "Market Status", "OPEN" if market_open else "CLOSED", "", "Bot Return (%)", f"{bot_ret:.2%}"],
        ["Bot Return (%)", f"{bot_ret:.2%}", "", "Latest Action", rebalance_status, "", "SPY Buy-and-Hold (%)", f"{spy_ret:.2%}"],
        ["Orders Sent (Run)", new_orders_logged, "", "Momentum Formula", "50% 3M / 50% 6M", "", "Alpha vs. SPY (%)", f"{alpha_vs_spy:+.2%}"],
        ["", "", "", "Defensive Floor", DEFENSIVE_ETF, "", "HYSA (4.25% APY)", f"{hysa_ret:.2%}"],
        ["", "", "", "", "", "", "Alpha vs. HYSA (%)", f"{alpha_vs_hysa:+.2%}"],
        ["", "", "", "", "", "", "", ""],
        ["MOMENTUM RANKINGS", "Role", "Latest Price ($)", "3M Return (%)", "6M Return (%)", "Blended Score (%)", "Last Bar Date", "Status"],
    ]

    for item in risk_ranked + [floor]:
        status_lbl = "SELECTED TARGET" if item["symbol"] == target_sym else "Standby"
        dash_rows.append([
            item["symbol"], item["role"], round(item["price"], 2),
            f"{item['ret_3m']:+.2%}", f"{item['ret_6m']:+.2%}", f"{item['blended']:+.2%}",
            item["last_bar"], status_lbl
        ])

    ws_dash.clear()
    ws_dash.update(values=dash_rows, range_name="A1", value_input_option="USER_ENTERED")
    ws_dash.batch_format([
        {"range": "A1:H1", "format": {"backgroundColor": {"red": 0.12, "green": 0.22, "blue": 0.36}, "textFormat": {"bold": True, "fontSize": 12, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}}}},
        {"range": "A3:B3", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "D3:E3", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "G3:H3", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "A12:H12", "format": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}}},
        {"range": "B4:B6", "format": {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}}},
        {"range": "H4", "format": {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}}},
        {"range": "C13:C16", "format": {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}}},
    ])

    print(f"Vector run complete: Target={target_sym} | Status={rebalance_status} | Equity=${equity:,.2f}")

    if new_orders_logged:
        send_alert(
            f"**Project Vector Rebalance**\n"
            f"Target ETF: {target_sym} | Action: {rebalance_status}\n"
            f"Equity: ${equity:,.2f} | Signal: {signal_reason}"
        )


if __name__ == "__main__":
    try:
        run_vector()
    except Exception:
        send_alert(f"**ALERT: Project Vector Crashed**\n```\n{traceback.format_exc()[-1200:]}\n```")
        raise
