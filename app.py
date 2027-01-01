import json
import time
from html import escape
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from io import BytesIO
from urllib.parse import quote_plus
from urllib.request import HTTPCookieProcessor, Request, build_opener

import numpy as np
import pandas as pd
import streamlit as st

from common import now_ist, password_ok, get_kite, load_instruments, apply_theme

st.set_page_config(page_title="F&O sell screener", layout="wide")
apply_theme()

INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
MARGIN_TTL = 180  # seconds; margins can change intraday, especially near expiry

MODES = {
    "Naked (sell only)": [],
    "Spread: sell near / buy far": ["credit"],
    "Spread: buy near / sell far (net credit only)": ["inverse"],
    "Both spreads": ["credit", "inverse"],
}
SPREAD_LABELS = {"credit": "Sell near / buy far", "inverse": "Buy near / sell far"}

st.title("F&O option-selling screener")
if not password_ok():
    st.stop()
kite = get_kite()
if kite is None:
    st.stop()

view = st.radio("View", ["ROI screener", "Free money"], horizontal=True, label_visibility="collapsed")


@st.cache_resource
def margin_cache():
    return {}


@st.cache_resource
def hedge_margin_cache():
    return {}


def to_excel(df):
    """Return the table as an .xlsx file (bytes) for the download button."""
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="Screener")
        ws = xw.sheets["Screener"]
        ws.freeze_panes = "A2"
        for i, col in enumerate(df.columns, 1):
            lengths = [len(str(col))] + [len(str(v)) for v in df[col].head(200)]
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = min(max(lengths) + 2, 28)
    return buf.getvalue()


def fetch_margins(items):
    """Naked SELL margin per lot from Kite's order margin API, cached for 3 min."""
    cache = margin_cache()
    now = time.time()
    todo = [i for i in items if i["ts"] not in cache or now - cache[i["ts"]][0] > MARGIN_TTL]
    for k in range(0, len(todo), 20):
        chunk = todo[k:k + 20]
        orders = [{
            "exchange": "NFO", "tradingsymbol": c["ts"], "transaction_type": "SELL",
            "variety": "regular", "product": "NRML", "order_type": "LIMIT",
            "quantity": int(c["lot"]), "price": float(c["bid"]),
        } for c in chunk]
        try:
            res = kite.order_margins(orders)
            for c, r in zip(chunk, res):
                cache[c["ts"]] = (now, r["total"])
        except Exception as e:
            st.warning(f"Margin lookup failed for a batch: {e}")
        time.sleep(0.3)
    # never fall back to an out-of-date margin if a refresh failed
    return {i["ts"]: cache[i["ts"]][1] for i in items
            if i["ts"] in cache and now - cache[i["ts"]][0] <= MARGIN_TTL}


def fetch_hedged_margins(pairs):
    """Margin for a sell leg + buy leg together (hedge benefit applied), cached 3 min."""
    cache = hedge_margin_cache()
    now = time.time()
    out, warned = {}, False
    bar = st.progress(0.0, text="Fetching spread margins...")
    for n, p in enumerate(pairs, 1):
        key = (p["sell"], p["buy"])
        hit = cache.get(key)
        if hit and now - hit[0] < MARGIN_TTL:
            out[key] = hit[1:]
        else:
            orders = [
                {"exchange": "NFO", "tradingsymbol": p["buy"], "transaction_type": "BUY",
                 "variety": "regular", "product": "NRML", "order_type": "LIMIT",
                 "quantity": int(p["lot"]), "price": float(p["buy_price"])},
                {"exchange": "NFO", "tradingsymbol": p["sell"], "transaction_type": "SELL",
                 "variety": "regular", "product": "NRML", "order_type": "LIMIT",
                 "quantity": int(p["lot"]), "price": float(p["sell_price"])},
            ]
            try:
                res = kite.basket_order_margins(orders, consider_positions=False)
                # final = with hedge benefit; initial = needed to place the orders
                m = (res["final"]["total"], res["initial"]["total"])
                cache[key] = (now, *m)
                out[key] = m
            except Exception as e:
                if not warned:
                    st.warning(f"Some spread margin lookups failed: {e}")
                    warned = True
            time.sleep(0.15)
        if n % 10 == 0 or n == len(pairs):
            bar.progress(n / len(pairs), text=f"Fetching spread margins... {n}/{len(pairs)}")
    bar.empty()
    return out


def trade_label(df):
    """Both legs of a spread in one readable line."""
    strike = "{:g}".format
    return ("SELL " + df["Stock"] + " " + df["Strike"].map(strike) + " " + df["Type"]
            + "  |  BUY " + df["Buy strike"].map(strike) + " " + df["Type"]
            + "  (" + df["Expiry"] + ")")


HIDDEN = ["Worst-case P&L/lot", "Best-case P&L/lot", "Profit at tradable lots",
          "Buy OI (lots)", "Buy volume (lots)", "Lots at bid", "OI (lots)"]


NSE = "https://www.nseindia.com"


def nse_json(path):
    """Read one of the NSE website's data feeds. NSE needs browser-like headers and a cookie."""
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
               "Accept": "application/json,text/html,*/*", "Accept-Language": "en-US,en;q=0.9",
               "Referer": NSE + "/"}
    try:
        opener.open(Request(NSE, headers=headers), timeout=8).close()
    except Exception:
        pass  # the data request below reports the real error
    with opener.open(Request(NSE + path, headers=headers), timeout=10) as r:
        data = json.load(r)
    return data["data"] if isinstance(data, dict) else data


def date_range(start, end):
    return f"&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}"


@st.cache_data(ttl=3600, show_spinner=False)
def result_dates(day):
    """Next announced board meeting for financial results, per stock."""
    out = {}
    for e in nse_json("/api/event-calendar?index=equities" + date_range(day, day + timedelta(days=90))):
        if "result" not in f"{e.get('purpose', '')} {e.get('bm_desc', '')}".lower():
            continue
        d = datetime.strptime(e["date"], "%d-%b-%Y").date()
        if d >= day and (e["symbol"] not in out or d < out[e["symbol"]]):
            out[e["symbol"]] = d
    return out


@st.cache_data(ttl=60, show_spinner=False)
def latest_filings(day):
    """Newest company announcement filed with NSE in the last 7 days, per stock."""
    out = {}
    for a in nse_json("/api/corporate-announcements?index=equities" + date_range(day - timedelta(days=7), day)):
        when = datetime.strptime(a["an_dt"], "%d-%b-%Y %H:%M:%S")
        sym = a["symbol"]
        if sym not in out or when > out[sym][0]:
            text = " ".join((a.get("attchmntText") or a.get("desc") or "").split())
            out[sym] = (when, text, a.get("attchmntFile") or "")
    return out


def add_company_info(df):
    """Add result date, latest news summary and a link. A failed NSE request never stops the screener."""
    df = df.copy()
    day = now_ist().date()
    try:
        dates = result_dates(day)
        df["Result date"] = [dates[s].strftime("%d %b %Y") if s in dates else "Not announced"
                             for s in df["Stock"]]
    except Exception as e:
        df["Result date"] = "Unavailable"
        st.warning(f"Could not get result dates from NSE: {e}")
    try:
        news = latest_filings(day)
        none_text = "No filing in last 7 days"
    except Exception as e:
        news, none_text = {}, "Unavailable"
        st.warning(f"Could not get news from NSE: {e}")

    def summary(sym):
        if sym not in news:
            return none_text
        when, text, _ = news[sym]
        return f"{when:%d %b %H:%M} - {text}"

    def link(sym):
        # the filing itself if there is one, otherwise a news search for the stock
        filed = news.get(sym, (None, "", ""))[2]
        return filed if filed.startswith("http") else (
            "https://news.google.com/search?q=" + quote_plus(f"{sym} share NSE when:7d") + "&hl=en-IN&gl=IN&ceid=IN:en")

    df["Latest news"] = df["Stock"].map(summary)
    df["News link"] = df["Stock"].map(link)
    return df


def news_panel(df):
    """One line per stock below the table: hover (or click) a summary to read the full news."""
    def safe(x):
        return escape(str(x)).replace("$", "&#36;")

    rows = []
    for _, r in df.drop_duplicates("Stock").iterrows():
        full = r["Latest news"]
        short = full if len(full) <= 90 else full[:90].rstrip() + "..."
        rows.append(
            f'<tr><td><b>{safe(r["Stock"])}</b></td>'
            f'<td><details><summary title="{safe(full)}">{safe(short)}</summary>{safe(full)}</details></td>'
            f'<td><a href="{safe(r["News link"])}" target="_blank">Open</a></td></tr>')
    st.subheader("Latest news")
    st.caption("Hover over a summary to read it in full, or click it to keep it open.")
    st.markdown('<table style="width:100%"><tr><th>Stock</th><th>Summary</th><th>Link</th></tr>'
                + "".join(rows) + "</table>", unsafe_allow_html=True)


# column order and widths (pixels); columns a view does not have are simply skipped
ORDER = ["Stock", "Expiry", "Spot", "Strike", "Type", "Buy strike", "OTM %", "ATM %", "Bid", "Ask", "Buy ask",
         "Lot size", "Volume (lots)", "Premium/lot", "Net credit/lot", "Margin/lot", "ROI %", "Trade",
         "Result date", "Latest news", "News link"]
WIDTHS = {"Stock": 92, "Expiry": 68, "Spot": 68, "Strike": 63, "Type": 63, "Buy strike": 80, "OTM %": 70,
          "ATM %": 72, "Bid": 68, "Ask": 68, "Buy ask": 68, "Lot size": 73, "Volume (lots)": 98,
          "Premium/lot": 94, "Net credit/lot": 105, "Margin/lot": 90, "ROI %": 118, "Trade": 320,
          "Result date": 119, "Latest news": 140, "News link": 87}


def sized(config):
    """Apply the fixed widths on top of each column's number or link format."""
    for col, px in WIDTHS.items():
        config.setdefault(col, st.column_config.Column(col))["width"] = px
    return config


def order_columns(df, lead):
    """Put the lead columns first, in the given order, and keep all the others after them."""
    lead = [c for c in lead if c in df.columns]
    return df[lead + [c for c in df.columns if c not in lead]]


def with_retry(fn, arg, tries=3):
    """Call a Kite API function, retrying with a growing pause on temporary errors."""
    last = None
    for attempt in range(tries):
        try:
            return fn(arg)
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise last


def safe_ltp(keys, size=500):
    out = {}
    for i in range(0, len(keys), size):
        out.update(with_retry(kite.ltp, keys[i:i + size]))
    return out


def safe_quote(keys, label=None, size=400):
    """Fetch quotes in batches with retries. A batch that keeps failing is skipped with a warning."""
    out, failed = {}, 0
    nb = max(1, (len(keys) + size - 1) // size)
    bar = st.progress(0.0, text=label) if label else None
    for b, i in enumerate(range(0, len(keys), size), 1):
        try:
            out.update(with_retry(kite.quote, keys[i:i + size]))
        except Exception:
            failed += 1
        if bar:
            bar.progress(b / nb, text=f"{label} {b}/{nb}")
        time.sleep(1.1)
    if bar:
        bar.empty()
    if failed:
        st.warning(f"{failed} of {nb} order-book requests failed even after retries, so results may be "
                   "incomplete. Zerodha may be rate limiting. Wait a minute and try again.")
    return out


def atm_percent(chain, spot_map, names):
    """ATM straddle (ATM CE + ATM PE premium) as a % of the stock price, for each stock."""
    legs = {}
    for name, g in chain[chain["name"].isin(names)].groupby("name"):
        pairs = g.pivot_table(index="strike", columns="instrument_type",
                              values="tradingsymbol", aggfunc="first")
        if not {"CE", "PE"} <= set(pairs.columns):
            continue
        pairs = pairs.dropna(subset=["CE", "PE"])
        if pairs.empty:
            continue
        atm = min(pairs.index, key=lambda k: abs(k - spot_map[name]))
        legs[name] = ("NFO:" + pairs.loc[atm, "CE"], "NFO:" + pairs.loc[atm, "PE"])
    quotes = safe_quote([k for pair in legs.values() for k in pair], label="Fetching ATM premiums...")

    def price(key):
        """Mid of best bid and ask; last traded price if either side is missing."""
        q = quotes.get(key, {})
        buy, sell = q.get("depth", {}).get("buy", []), q.get("depth", {}).get("sell", [])
        bid = buy[0]["price"] if buy else 0
        ask = sell[0]["price"] if sell else 0
        return (bid + ask) / 2 if bid > 0 and ask > 0 else q.get("last_price", 0)

    out = {}
    for name, (ce, pe) in legs.items():
        c, p = price(ce), price(pe)
        if c > 0 and p > 0:
            out[name] = round((c + p) / spot_map[name] * 100, 2)
    return out


today = now_ist().date()
inst = load_instruments(kite, today.isoformat())
inst = inst[~inst["name"].isin(INDICES)]
expiries = sorted(e for e in inst["expiry"].unique() if e >= today)[:3]

if view == "ROI screener":
    with st.sidebar:
        with st.form("filters"):
            st.header("Filters")
            expiry = st.selectbox("Expiry", expiries, format_func=lambda d: d.strftime("%d %b %Y"))
            side = st.radio("Side", ["Both", "CE", "PE"], horizontal=True)
            mode = st.radio("Trade type", list(MODES))
            hedge_gap = st.slider("Spread: strikes between the two legs", 1, 10, 2)
            d_lo, d_hi = st.slider("Distance of SOLD option from spot (% OTM)", 0, 100, (20, 100))
            roi_lo, roi_hi = st.slider("ROI % (net credit / margin)", 0.0, 50.0, (1.0, 50.0), 0.05, format="%.2f")
            include_high = st.checkbox("Also show ROI above the upper limit (near-zero margin spreads)", value=True)
            min_lots = st.number_input("Min lots available at market", value=1, step=1)
            min_oi = st.number_input("Min OI of sold option (lots)", value=0, step=10)
            min_vol = st.number_input("Min volume of sold option (lots)", value=0, step=10)
            min_bid = st.number_input("Min bid price of sold option", value=0.05, step=0.05)
            search = st.text_input("Stock name contains")
            max_cand = st.number_input("Max candidates for margin lookup", value=300, step=50)
            st.caption("Spread modes make one margin call per contract, so they are slower. "
                       "Lower the candidates (for example 100) to speed it up.")
            auto = st.checkbox("Auto refresh")
            interval = st.select_slider("Refresh every (seconds)", [60, 120, 300], value=120)
            st.form_submit_button("Run screener")


def run():
    directions = MODES[mode]
    spread = bool(directions)
    chain = inst[inst["expiry"] == expiry]
    opts = chain.copy()
    names = sorted(opts["name"].unique())

    # spot prices
    keys = ["NSE:" + n for n in names]
    spots = safe_ltp(keys)
    spot_map = {k[4:]: v["last_price"] for k, v in spots.items()}
    opts = opts[opts["name"].isin(spot_map)]
    opts["spot"] = opts["name"].map(spot_map)

    # % OTM: positive means out of the money
    is_ce = opts["instrument_type"] == "CE"
    opts["dist"] = ((opts["strike"] - opts["spot"]) / opts["spot"] * 100).where(
        is_ce, (opts["spot"] - opts["strike"]) / opts["spot"] * 100)

    if side != "Both":
        opts = opts[opts["instrument_type"] == side]
    opts = opts[opts["dist"].between(d_lo, d_hi)]
    if search:
        opts = opts[opts["name"].str.contains(search.upper())]
    if opts.empty:
        st.warning("No contracts in this distance range.")
        return

    # market depth for every candidate (the SOLD option)
    qkeys = ["NFO:" + t for t in opts["tradingsymbol"]]
    quotes = safe_quote(qkeys, label="Fetching depth...")

    rows = []
    for _, r in opts.iterrows():
        q = quotes.get("NFO:" + r["tradingsymbol"])
        if not q:
            continue
        buy = q.get("depth", {}).get("buy", [])
        sell = q.get("depth", {}).get("sell", [])
        bid = buy[0]["price"] if buy else 0
        bid_qty = buy[0]["quantity"] if buy else 0
        ask = sell[0]["price"] if sell else 0
        lot = int(r["lot_size"])
        rows.append({
            "ts": r["tradingsymbol"], "Stock": r["name"], "Type": r["instrument_type"],
            "Strike": r["strike"], "Spot": round(r["spot"], 2), "OTM %": round(r["dist"], 1),
            "Bid": bid, "Ask": ask, "Lots at bid": bid_qty // lot, "Lot size": lot,
            "Premium/lot": round(bid * lot, 0),
            "OI (lots)": round(q.get("oi", 0) / lot),
            "Volume (lots)": round(q.get("volume", 0) / lot),
        })
    df = pd.DataFrame(rows)
    if df.empty or (df["Bid"] > 0).sum() == 0:
        st.warning("No bids found. If the market is closed, order book depth is empty.")
        return

    # cheap filters first, so we only ask Kite for margins on real candidates
    df = df[(df["Bid"] >= min_bid) & (df["Lots at bid"] >= min_lots)
            & (df["OI (lots)"] >= min_oi) & (df["Volume (lots)"] >= min_vol)]
    df = df.sort_values("Premium/lot", ascending=False).head(int(max_cand))
    if df.empty:
        st.warning("Nothing left after the bid, OI and volume filters.")
        return

    if spread:
        ladders = {k: g.sort_values("strike").reset_index(drop=True)
                   for k, g in chain.groupby(["name", "instrument_type"])}

        def pick_bought_leg(base, direction):
            # credit: bought leg is further OTM than the sold leg
            # inverse: bought leg is nearer to spot than the sold leg
            out = base.copy()
            b_ts, b_strike = [], []
            for _, r in out.iterrows():
                lad = ladders[(r["Stock"], r["Type"])]
                hit = lad.index[lad["strike"] == r["Strike"]]
                j = None
                if len(hit):
                    away = (r["Type"] == "CE") == (direction == "credit")
                    j = hit[0] + (hedge_gap if away else -hedge_gap)
                if j is not None and 0 <= j < len(lad):
                    b_ts.append(lad.loc[j, "tradingsymbol"])
                    b_strike.append(float(lad.loc[j, "strike"]))
                else:
                    b_ts.append(None)
                    b_strike.append(None)
            out["buy_ts"] = b_ts
            out["Buy strike"] = b_strike
            return out.dropna(subset=["buy_ts"])

        parts = {d: pick_bought_leg(df, d) for d in directions}
        tickers = sorted({t for p in parts.values() for t in p["buy_ts"]})
        if not tickers:
            st.warning("No second-leg strikes available. Try a smaller gap between legs.")
            return

        # the bought leg is bought at the market, so use the best ask
        hkeys = ["NFO:" + t for t in tickers]
        hq = safe_quote(hkeys, label="Fetching buy-leg depth...")

        def best_ask(ts):
            d = hq.get("NFO:" + ts, {}).get("depth", {}).get("sell", [])
            return (d[0]["price"], d[0]["quantity"]) if d else (0, 0)

        def finish(p, direction):
            p = p.copy()
            asks = p["buy_ts"].map(best_ask)
            p["Buy ask"] = asks.map(lambda x: x[0])
            p["Buy lots at ask"] = [x[1] // l for x, l in zip(asks, p["Lot size"])]
            p = p[(p["Buy ask"] > 0) & (p["Buy lots at ask"] >= min_lots) & (p["Bid"] > p["Buy ask"])]
            if p.empty:
                return p
            p["Net credit/lot"] = ((p["Bid"] - p["Buy ask"]) * p["Lot size"]).round(0)
            width = (p["Buy strike"] - p["Strike"]).abs() * p["Lot size"]
            if direction == "credit":
                p["Worst-case P&L/lot"] = (p["Net credit/lot"] - width).round(0)
                p["Best-case P&L/lot"] = p["Net credit/lot"]
            else:
                p["Worst-case P&L/lot"] = p["Net credit/lot"]
                p["Best-case P&L/lot"] = (p["Net credit/lot"] + width).round(0)
            p["Spread"] = SPREAD_LABELS[direction]
            p["Tradable lots"] = p[["Lots at bid", "Buy lots at ask"]].min(axis=1)
            return p

        frames = [f for f in (finish(p, d) for d, p in parts.items()) if not f.empty]
        if not frames:
            st.warning("No spreads where the sold option's bid is above the bought option's ask.")
            return
        df = pd.concat(frames, ignore_index=True)

        pairs = [{"sell": r["ts"], "buy": r["buy_ts"], "lot": r["Lot size"],
                  "sell_price": r["Bid"], "buy_price": r["Buy ask"]} for _, r in df.iterrows()]
        margins = fetch_hedged_margins(pairs)
        found = [margins.get((a, b), (None, None)) for a, b in zip(df["ts"], df["buy_ts"])]
        df["Margin/lot"] = [m[0] for m in found]
        df["Upfront margin/lot"] = [m[1] for m in found]
        credit_col = "Net credit/lot"
        df = df.drop(columns=["buy_ts", "Premium/lot"])
    else:
        with st.spinner(f"Fetching margins for {len(df)} contracts..."):
            items = [{"ts": r["ts"], "lot": r["Lot size"], "bid": r["Bid"]} for _, r in df.iterrows()]
            margins = fetch_margins(items)
        df["Margin/lot"] = df["ts"].map(margins)
        credit_col = "Premium/lot"

    df = df.dropna(subset=["Margin/lot"])
    # margin can be zero or tiny for fully covered spreads; floor at 1 to avoid divide-by-zero
    df["ROI %"] = (df[credit_col] / df["Margin/lot"].clip(lower=1) * 100).round(2)
    keep = df["ROI %"].between(roi_lo, roi_hi)
    if include_high:
        keep = keep | (df["ROI %"] > roi_hi)
    df = df[keep].sort_values("ROI %", ascending=False)
    if df.empty:
        st.warning("No contracts match the ROI range. Try lowering the minimum ROI.")
        return

    c1, c2, c3 = st.columns(3)
    c1.metric("Matches", len(df))
    c2.metric("Stocks", df["Stock"].nunique())
    c3.metric("Expiry", expiry.strftime("%d %b"))
    df["Expiry"] = expiry.strftime("%d %b")
    df["ATM %"] = df["Stock"].map(atm_percent(chain, spot_map, set(df["Stock"])))
    if spread:
        df["Trade"] = trade_label(df)
    df = add_company_info(df)
    show = order_columns(df.drop(columns=["ts"] + HIDDEN, errors="ignore"), ORDER)

    st.download_button(
        "Download as Excel",
        data=to_excel(show),
        file_name=f"fno_sell_screener_{now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        icon=":material/download:",
        on_click="ignore",
        key="excel_download",
    )
    st.dataframe(
        show, use_container_width=True, hide_index=True,
        column_config=sized({
            "ROI %": st.column_config.ProgressColumn(
                "ROI %", format="%.2f%%", min_value=0.0,
                max_value=float(min(max(df["ROI %"].max(), 1.0), 100.0))),
            "Bid": st.column_config.NumberColumn("Bid", format="₹%.2f"),
            "Ask": st.column_config.NumberColumn("Ask", format="₹%.2f"),
            "Buy ask": st.column_config.NumberColumn("Buy ask", format="₹%.2f"),
            "Premium/lot": st.column_config.NumberColumn("Premium/lot", format="₹%d"),
            "Net credit/lot": st.column_config.NumberColumn("Net credit/lot", format="₹%d"),
            "Margin/lot": st.column_config.NumberColumn("Margin/lot", format="₹%d"),
            "OTM %": st.column_config.NumberColumn("OTM %", format="%.1f%%"),
            "ATM %": st.column_config.NumberColumn("ATM %", format="%.2f%%"),
            "Upfront margin/lot": st.column_config.NumberColumn("Upfront margin/lot", format="₹%d"),
            "Latest news": st.column_config.TextColumn("Latest news"),
            "News link": st.column_config.LinkColumn("News link", display_text="Open"),
        }),
    )
    news_panel(show)
    if spread:
        note = ("Spreads: sell the option at its bid, buy the other leg at its ask. "
                "ROI = net credit / margin (Kite basket margin, hedge benefit applied).")
    else:
        note = "Naked: ROI = bid x lot size / SELL margin per lot (standalone, no hedge benefit)."
    st.caption(f"Updated {now_ist().strftime('%H:%M:%S')} IST. {note} Margins are cached for 3 minutes.")


def scan_free_money(fm_exp, fm_dist, fm_lots, fm_min_credit, fm_cap, fm_search):
    """Find pairs where a nearer-to-spot option can be BOUGHT at its ask while a farther-OTM
    option of the same type can be SOLD at a higher bid: a net credit with no loss at expiry."""
    chain_all = inst[inst["expiry"].isin(fm_exp)].copy()
    if fm_search:
        chain_all = chain_all[chain_all["name"].str.contains(fm_search.upper())]
    if chain_all.empty:
        return None

    names = sorted(chain_all["name"].unique())
    keys = ["NSE:" + n for n in names]
    spots = safe_ltp(keys)
    spot_map = {k[4:]: v["last_price"] for k, v in spots.items()}
    chain_all = chain_all[chain_all["name"].isin(spot_map)].copy()
    chain_all["spot"] = chain_all["name"].map(spot_map)
    is_ce = chain_all["instrument_type"] == "CE"
    chain_all["dist"] = ((chain_all["strike"] - chain_all["spot"]) / chain_all["spot"] * 100).where(
        is_ce, (chain_all["spot"] - chain_all["strike"]) / chain_all["spot"] * 100)
    # the bought (near) leg can be slightly in the money; the sold (far) leg is capped by the slider
    chain_all = chain_all[chain_all["dist"].between(-10, fm_dist[1])]

    qkeys = ["NFO:" + t for t in chain_all["tradingsymbol"]]
    quotes = safe_quote(qkeys, label="Scanning order books...")

    live, recs = 0, []
    for (nm, tp, ex), g in chain_all.groupby(["name", "instrument_type", "expiry"]):
        # sorted so that a larger index means further out of the money
        g = g.sort_values("strike", ascending=(tp == "CE")).reset_index(drop=True)
        n = len(g)
        if n < 2:
            continue
        bid, ask, bq, aq = np.zeros(n), np.zeros(n), np.zeros(n), np.zeros(n)
        for k, ts in enumerate(g["tradingsymbol"]):
            d = quotes.get("NFO:" + ts, {}).get("depth", {})
            b_, s_ = d.get("buy", []), d.get("sell", [])
            if b_:
                bid[k], bq[k] = b_[0]["price"], b_[0]["quantity"]
            if s_:
                ask[k], aq[k] = s_[0]["price"], s_[0]["quantity"]
        crossed = (bid > 0) & (ask > 0) & (bid >= ask)  # bad data, ignore both sides
        bid[crossed], ask[crossed] = 0, 0
        live += int(((bid > 0) & (ask > 0)).sum())

        ii, jj = np.triu_indices(n, k=1)  # i = near leg (buy), j = far leg (sell)
        ok = (ask[ii] > 0) & (bid[jj] > 0) & (bid[jj] > ask[ii])
        lot = int(g.loc[0, "lot_size"])
        for i, j in zip(ii[ok], jj[ok]):
            dj = float(g.loc[j, "dist"])
            if not (fm_dist[0] <= dj <= fm_dist[1]):
                continue
            sell_lots, buy_lots = int(bq[j] // lot), int(aq[i] // lot)
            tradable = min(sell_lots, buy_lots)
            credit = (bid[j] - ask[i]) * lot
            if tradable < fm_lots or credit < fm_min_credit:
                continue
            width = abs(g.loc[j, "strike"] - g.loc[i, "strike"]) * lot
            qs = quotes.get("NFO:" + g.loc[j, "tradingsymbol"], {})
            qb = quotes.get("NFO:" + g.loc[i, "tradingsymbol"], {})
            recs.append({
                "ts": g.loc[j, "tradingsymbol"], "buy_ts": g.loc[i, "tradingsymbol"],
                "Stock": nm, "Expiry": ex.strftime("%d %b"), "Type": tp,
                "Spot": round(float(g.loc[j, "spot"]), 2),
                "Strike": float(g.loc[j, "strike"]), "Buy strike": float(g.loc[i, "strike"]),
                "OTM %": round(dj, 1),
                "Bid": float(bid[j]), "Buy ask": float(ask[i]),
                "Lots at bid": sell_lots, "Buy lots at ask": buy_lots, "Tradable lots": tradable,
                "Lot size": lot,
                "Net credit/lot": round(credit, 0),
                "Worst-case P&L/lot": round(credit, 0),
                "Best-case P&L/lot": round(credit + width, 0),
                "Profit at tradable lots": round(credit * tradable, 0),
                "OI (lots)": round(qs.get("oi", 0) / lot), "Volume (lots)": round(qs.get("volume", 0) / lot),
                "Buy OI (lots)": round(qb.get("oi", 0) / lot), "Buy volume (lots)": round(qb.get("volume", 0) / lot),
            })

    stats = {"scanned": len(qkeys), "live": live, "pairs": len(recs)}
    if not recs:
        return {"df": pd.DataFrame(), "stats": stats, "time": now_ist()}

    df = pd.DataFrame(recs).sort_values("Profit at tradable lots", ascending=False).head(int(fm_cap))
    pairs = [{"sell": r["ts"], "buy": r["buy_ts"], "lot": r["Lot size"],
              "sell_price": r["Bid"], "buy_price": r["Buy ask"]} for _, r in df.iterrows()]
    margins = fetch_hedged_margins(pairs)
    found = [margins.get((a, b), (None, None)) for a, b in zip(df["ts"], df["buy_ts"])]
    df["Margin/lot"] = [m[0] for m in found]
    df["Upfront margin/lot"] = [m[1] for m in found]
    df = df.dropna(subset=["Margin/lot"])
    df["ROI %"] = (df["Net credit/lot"] / df["Margin/lot"].clip(lower=1) * 100).round(2)
    df = df.drop(columns=["buy_ts"]).sort_values("ROI %", ascending=False)
    return {"df": df, "stats": stats, "time": now_ist()}


def free_money():
    st.subheader("Free money scanner")
    st.caption("Looks for a nearer-to-spot option you can BUY at its ask while a farther-OTM option of the "
               "same type can be SOLD at a higher bid. That pays you a net credit and, at expiry, "
               "cannot lose money. ROI, margin, lots and OI use the same method as the ROI screener.")
    with st.expander("Scan settings", expanded=True):
        fm_exp = st.multiselect("Expiries", expiries, default=expiries[:1],
                                format_func=lambda d: d.strftime("%d %b %Y"))
        c1, c2 = st.columns(2)
        fm_dist = c1.slider("Sold option distance from spot (% OTM)", 0, 100, (0, 100))
        fm_lots = c2.number_input("Min tradable lots", value=1, step=1)
        fm_min_credit = c1.number_input("Min net credit per lot (₹)", value=1, step=1)
        fm_cap = c2.number_input("Max pairs for margin lookup", value=100, step=25)
        fm_search = st.text_input("Stock name contains", key="fm_search")

    if st.button("Scan free money", type="primary"):
        if not fm_exp:
            st.warning("Pick at least one expiry.")
        else:
            st.session_state["fm_result"] = scan_free_money(
                fm_exp, fm_dist, fm_lots, fm_min_credit, fm_cap, fm_search)
            st.session_state["fm_ran"] = True

    if not st.session_state.get("fm_ran"):
        st.info("Press **Scan free money**. A scan reads the order book of every F&O stock option "
                "in your selected expiries, so it takes about a minute.")
        return
    res = st.session_state.get("fm_result")
    if not res:
        st.warning("No contracts found for these settings.")
        return

    stats, df = res["stats"], res["df"]
    c1, c2, c3 = st.columns(3)
    c1.metric("Contracts scanned", f"{stats['scanned']:,}")
    c2.metric("With live bid and ask", f"{stats['live']:,}")
    c3.metric("Free-money pairs", stats["pairs"])
    if df.empty:
        if stats["live"] == 0:
            st.warning("No live order books found. The market may be closed.")
        else:
            st.success("No free-money pairs at the current market bids and asks. Try again later.")
        st.caption(f"Scanned at {res['time'].strftime('%H:%M:%S')} IST.")
        return

    df["Trade"] = trade_label(df)
    df = add_company_info(df)
    show = order_columns(df.drop(columns=["ts"] + HIDDEN, errors="ignore"), ORDER)
    st.download_button(
        "Download as Excel",
        data=to_excel(show),
        file_name=f"free_money_{res['time'].strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        icon=":material/download:",
        on_click="ignore",
        key="fm_download",
    )
    st.dataframe(
        show, use_container_width=True, hide_index=True,
        column_config=sized({
            "ROI %": st.column_config.ProgressColumn(
                "ROI %", format="%.2f%%", min_value=0.0,
                max_value=float(min(max(df["ROI %"].max(), 1.0), 100.0))),
            "Bid": st.column_config.NumberColumn("Bid", format="₹%.2f"),
            "Buy ask": st.column_config.NumberColumn("Buy ask", format="₹%.2f"),
            "Net credit/lot": st.column_config.NumberColumn("Net credit/lot", format="₹%d"),
            "Margin/lot": st.column_config.NumberColumn("Margin/lot", format="₹%d"),
            "OTM %": st.column_config.NumberColumn("OTM %", format="%.1f%%"),
            "ATM %": st.column_config.NumberColumn("ATM %", format="%.2f%%"),
            "Upfront margin/lot": st.column_config.NumberColumn("Upfront margin/lot", format="₹%d"),
            "Latest news": st.column_config.TextColumn("Latest news"),
            "News link": st.column_config.LinkColumn("News link", display_text="Open"),
        }),
    )
    news_panel(show)
    st.caption(f"Scanned at {res['time'].strftime('%H:%M:%S')} IST. Sell the far strike at its bid, buy the near "
               "strike at its ask. Margin is Kite's basket margin with hedge benefit, cached for 3 minutes. "
               "Only the top pairs by profit at tradable lots get a margin lookup. "
               "Quotes like these are often stale or tiny in size, so check before trading, and place both legs "
               "as one basket.")


if view == "ROI screener":
    st.fragment(run_every=interval if auto else None)(run)()
else:
    free_money()
