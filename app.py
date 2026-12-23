import time
from io import BytesIO

import pandas as pd
import streamlit as st

from common import now_ist, password_ok, get_kite, load_instruments, apply_theme

st.set_page_config(page_title="F&O sell screener", layout="wide")
apply_theme()

INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
MARGIN_TTL = 1800  # seconds; margin per lot barely changes intraday

st.title("F&O option-selling screener")
if not password_ok():
    st.stop()
kite = get_kite()
if kite is None:
    st.stop()


@st.cache_resource
def margin_cache():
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
    """SELL margin per lot from Kite's order margin API, cached for 30 min."""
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
    return {i["ts"]: cache[i["ts"]][1] for i in items if i["ts"] in cache}


today = now_ist().date()
inst = load_instruments(kite, today.isoformat())
inst = inst[~inst["name"].isin(INDICES)]
expiries = sorted(e for e in inst["expiry"].unique() if e >= today)[:3]

with st.sidebar:
    with st.form("filters"):
        st.header("Filters")
        expiry = st.selectbox("Expiry", expiries, format_func=lambda d: d.strftime("%d %b %Y"))
        side = st.radio("Side", ["Both", "CE", "PE"], horizontal=True)
        d_lo, d_hi = st.slider("Distance from spot (% OTM)", 0, 100, (20, 100))
        roi_lo, roi_hi = st.slider("ROI % (bid premium / margin)", 0.0, 20.0, (1.0, 20.0), 0.1)
        min_lots = st.number_input("Min lots available at bid", value=1, step=1)
        min_oi = st.number_input("Min OI (lots)", value=0, step=10)
        min_vol = st.number_input("Min volume (lots)", value=0, step=10)
        min_bid = st.number_input("Min bid price", value=0.05, step=0.05)
        search = st.text_input("Stock name contains")
        max_cand = st.number_input("Max candidates for margin lookup", value=300, step=50)
        auto = st.checkbox("Auto refresh")
        interval = st.select_slider("Refresh every (seconds)", [60, 120, 300], value=120)
        st.form_submit_button("Run screener")


def run():
    opts = inst[inst["expiry"] == expiry].copy()
    names = sorted(opts["name"].unique())

    # spot prices
    keys = ["NSE:" + n for n in names]
    spots = {}
    for i in range(0, len(keys), 500):
        spots.update(kite.ltp(keys[i:i + 500]))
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

    # market depth for every candidate
    qkeys = ["NFO:" + t for t in opts["tradingsymbol"]]
    quotes = {}
    with st.spinner(f"Fetching depth for {len(qkeys)} contracts..."):
        for i in range(0, len(qkeys), 500):
            quotes.update(kite.quote(qkeys[i:i + 500]))
            time.sleep(1.1)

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

    with st.spinner(f"Fetching margins for {len(df)} contracts..."):
        items = [{"ts": r["ts"], "lot": r["Lot size"], "bid": r["Bid"]} for _, r in df.iterrows()]
        margins = fetch_margins(items)
    df["Margin/lot"] = df["ts"].map(margins)
    df = df.dropna(subset=["Margin/lot"])
    df["ROI %"] = (df["Premium/lot"] / df["Margin/lot"] * 100).round(2)
    df = df[df["ROI %"].between(roi_lo, roi_hi)].sort_values("ROI %", ascending=False)
    if df.empty:
        st.warning("No contracts match the ROI range. Try lowering the minimum ROI.")
        return

    c1, c2, c3 = st.columns(3)
    c1.metric("Matches", len(df))
    c2.metric("Stocks", df["Stock"].nunique())
    c3.metric("Expiry", expiry.strftime("%d %b"))
    show = df.drop(columns=["ts"])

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
        column_config={
            "ROI %": st.column_config.ProgressColumn(
                "ROI %", format="%.2f%%", min_value=0.0, max_value=float(max(df["ROI %"].max(), 1.0))),
            "Bid": st.column_config.NumberColumn("Bid", format="₹%.2f"),
            "Ask": st.column_config.NumberColumn("Ask", format="₹%.2f"),
            "Premium/lot": st.column_config.NumberColumn("Premium/lot", format="₹%d"),
            "Margin/lot": st.column_config.NumberColumn("Margin/lot", format="₹%d"),
            "OTM %": st.column_config.NumberColumn("OTM %", format="%.1f%%"),
        },
    )
    st.caption(f"Updated {now_ist().strftime('%H:%M:%S')} IST. ROI = bid x lot size / SELL margin per lot. "
               "Margin is standalone (no hedge benefit) and cached for 30 minutes.")


st.fragment(run_every=interval if auto else None)(run)()
