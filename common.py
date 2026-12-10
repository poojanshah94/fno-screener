import datetime as dt

import pandas as pd
import streamlit as st
from kiteconnect import KiteConnect

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def now_ist():
    return dt.datetime.now(IST)


def apply_theme():
    st.markdown("""
<style>
.stApp {background: radial-gradient(1200px 600px at 10% -10%, #1b2440 0%, #0b0f1a 55%);}
[data-testid="stSidebar"] {background:#0e1424; border-right:1px solid #1f2a44;}
[data-testid="stMetric"] {
    background: linear-gradient(145deg,#141b2f,#10172a);
    border:1px solid #223055; border-radius:14px; padding:14px 16px;
    box-shadow:0 4px 18px rgba(0,0,0,.35);
}
[data-testid="stMetricLabel"] p {color:#8fa0c7; font-size:.78rem; text-transform:uppercase; letter-spacing:.06em;}
[data-testid="stMetricValue"] {color:#e8eefc;}
h1 {background:linear-gradient(90deg,#5eead4,#60a5fa); -webkit-background-clip:text;
    -webkit-text-fill-color:transparent; font-weight:700;}
.stButton>button, .stFormSubmitButton>button, .stLinkButton>a {
    background:linear-gradient(90deg,#14b8a6,#3b82f6); color:white; border:0;
    border-radius:10px; font-weight:600;
}
[data-testid="stDataFrame"] {border:1px solid #223055; border-radius:12px; overflow:hidden;}
footer {visibility:hidden;}
</style>
""", unsafe_allow_html=True)


def password_ok():
    pw = st.secrets.get("APP_PASSWORD")
    if not pw:
        return True
    if st.session_state.get("pw_ok"):
        return True
    typed = st.text_input("Password", type="password")
    if typed and typed == pw:
        st.session_state["pw_ok"] = True
        st.rerun()
    elif typed:
        st.error("Wrong password")
    return False


@st.cache_resource
def token_store():
    return {}


def _login(kite, store, request_token):
    data = kite.generate_session(request_token.strip(), api_secret=st.secrets["KITE_API_SECRET"])
    store["date"] = now_ist().date().isoformat()
    store["token"] = data["access_token"]


def get_kite():
    kite = KiteConnect(api_key=st.secrets["KITE_API_KEY"])
    store = token_store()
    today = now_ist().date().isoformat()
    if store.get("date") == today and store.get("token"):
        kite.set_access_token(store["token"])
        return kite

    # If Kite redirects back to this app, the token arrives in the URL.
    rt = st.query_params.get("request_token")
    if rt:
        try:
            _login(kite, store, rt)
            st.query_params.clear()
            st.rerun()
        except Exception as e:
            st.query_params.clear()
            st.error(f"Login failed: {e}")

    st.info("Daily Zerodha login needed. Log in, then paste the request_token if you are not redirected back automatically.")
    st.link_button("Log in to Zerodha", kite.login_url())
    typed = st.text_input("request_token")
    if typed:
        try:
            _login(kite, store, typed)
            st.rerun()
        except Exception as e:
            st.error(f"Login failed: {e}")
    return None


@st.cache_data(ttl=3600)
def load_instruments(_kite, day):
    df = pd.DataFrame(_kite.instruments("NFO"))
    return df[df["instrument_type"].isin(["CE", "PE"])]
