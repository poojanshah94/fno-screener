import math
import datetime as dt

import pandas as pd
import streamlit as st

from common import IST, now_ist, password_ok, get_kite, load_instruments, apply_theme

st.set_page_config(page_title="Options screener", layout="wide")
apply_theme()

SPOT = {"NIFTY": "NSE:NIFTY 50", "BANKNIFTY": "NSE:NIFTY BANK"}
RATE = 0.07


@st.cache_resource
def oi_baseline():
    return {}


# ---------- Black-Scholes helpers (Kite gives no IV or greeks) ----------
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(S, K, T, r, s, cp):
    d1 = (math.log(S / K) + (r + 0.5 * s * s) * T) / (s * math.sqrt(T))
    d2 = d1 - s * math.sqrt(T)
    if cp == "CE":
        return S * ncdf(d1) - K * math.exp(-r * T) * ncdf(d2)
    return K * math.exp(-r * T) * ncdf(-d2) - S * ncdf(-d1)


def implied_vol(price, S, K, T, r, cp):
    if price <= 0 or T <= 0:
        return None
    intrinsic = max(0.0, (S - K) if cp == "CE" else (K - S))
    if price < intrinsic * 0.999:
        return None
    lo, hi = 0.01, 3.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(S, K, T, r, mid, cp) > price:
            hi = mid
        else:
            lo = mid
    return mid


def bs_delta(S, K, T, r, s, cp):
    d1 = (math.log(S / K) + (r + 0.5 * s * s) * T) / (s * math.sqrt(T))
    return ncdf(d1) if cp == "CE" else ncdf(d1) - 1


# ---------- chain ----------
def build_chain(kite, symbol, expiry, n_strikes):
    inst = load_instruments(kite, now_ist().date().isoformat())
    inst = inst[(inst["name"] == symbol) & (inst["expiry"] == expiry)]

    spot_key = SPOT[symbol]
    spot = kite.quote([spot_key])[spot_key]["last_price"]

    strikes = sorted(inst["strike"].unique())
    nearest = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    keep = strikes[max(0, nearest - n_strikes): nearest + n_strikes + 1]
    inst = inst[inst["strike"].isin(keep)]

    keys = ["NFO:" + t for t in inst["tradingsymbol"]]
    quotes = {}
    for i in range(0, len(keys), 400):
        quotes.update(kite.quote(keys[i:i + 400]))

    expiry_dt = dt.datetime.combine(expiry, dt.time(15, 30), tzinfo=IST)
    T = max((expiry_dt - now_ist()).total_seconds() / (365 * 24 * 3600), 1e-6)

    base = oi_baseline()
    today = now_ist().date().isoformat()
    rows = []
    for _, r in inst.iterrows():
        q = quotes.get("NFO:" + r["tradingsymbol"])
        if not q:
            continue
        ltp, oi = q["last_price"], q.get("oi", 0)
        cp, K = r["instrument_type"], float(r["strike"])
        iv = implied_vol(ltp, spot, K, T, RATE, cp)
        delta = bs_delta(spot, K, T, RATE, iv, cp) if iv else None
        b = base.setdefault((today, r["tradingsymbol"]), oi)
        oi_chg = ((oi - b) / b * 100) if b else 0.0
        rows.append({
            "Strike": K, "Type": cp, "LTP": ltp,
            "IV %": round(iv * 100, 1) if iv else None,
            "Delta": round(delta, 2) if delta is not None else None,
            "OI (lakh)": round(oi / 1e5, 2),
            "OI chg % (since first load)": round(oi_chg, 1),
            "Volume": q.get("volume", 0),
        })
    return spot, pd.DataFrame(rows), T


# ---------- UI ----------
st.title("Options screener")
if not password_ok():
    st.stop()

kite = get_kite()
if kite is None:
    st.stop()

with st.sidebar:
    st.header("Filters")
    symbol = st.selectbox("Index", list(SPOT))
    inst_all = load_instruments(kite, now_ist().date().isoformat())
    expiries = sorted(inst_all[inst_all["name"] == symbol]["expiry"].unique())
    expiries = [e for e in expiries if e >= now_ist().date()][:4]
    expiry = st.selectbox("Expiry", expiries, format_func=lambda d: d.strftime("%d %b %Y"))
    n_strikes = st.slider("Strikes each side of spot", 5, 25, 15)
    side = st.radio("Side", ["Both", "CE", "PE"], horizontal=True)
    iv_min = st.number_input("Min IV %", value=0.0)
    d_lo, d_hi = st.slider("Absolute delta", 0.0, 1.0, (0.10, 0.20), 0.01)
    oi_min = st.number_input("Min OI (lakh)", value=0.0)
    prem_min = st.number_input("Min premium", value=0.0)
    refresh = st.select_slider("Auto refresh (seconds)", [10, 15, 30, 60], value=15)


def screener():
    spot, df, T = build_chain(kite, symbol, expiry, n_strikes)
    if df.empty:
        st.warning("No data returned. Market may be closed.")
        return

    ce_oi = df.loc[df["Type"] == "CE", "OI (lakh)"].sum()
    pe_oi = df.loc[df["Type"] == "PE", "OI (lakh)"].sum()
    pcr = round(pe_oi / ce_oi, 2) if ce_oi else None

    f = df.copy()
    if side != "Both":
        f = f[f["Type"] == side]
    f = f[
        (f["IV %"].fillna(0) >= iv_min)
        & (f["Delta"].abs().between(d_lo, d_hi))
        & (f["OI (lakh)"] >= oi_min)
        & (f["LTP"] >= prem_min)
    ].sort_values("IV %", ascending=False)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(symbol, f"{spot:,.1f}")
    c2.metric("PCR (loaded strikes)", pcr)
    c3.metric("Matches", len(f))
    c4.metric("Days to expiry", round(T * 365, 1))
    st.dataframe(f, use_container_width=True, hide_index=True)
    st.caption(f"Updated {now_ist().strftime('%H:%M:%S')} IST. IV and delta are computed from LTP with Black-Scholes.")


st.fragment(run_every=refresh)(screener)()
