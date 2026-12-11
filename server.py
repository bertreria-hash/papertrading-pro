import http.server
import socketserver
import urllib.request
import urllib.parse
import json
import time
import os
import re
import uuid
import base64
import subprocess
import threading
import urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PORT = int(os.environ.get("PORT", 8055))
DIRECTORY = os.path.dirname(os.path.abspath(__file__))
PORTFOLIO_FILE = os.path.join(DIRECTORY, "portfolio.json")

ALPACA_KEY = os.environ.get("ALPACA_KEY", "PKY7JEMHUP2DTGC2O6JRKYVBIL")
ALPACA_SECRET = os.environ.get("ALPACA_SECRET", "4HTAbku5sSLXedthNtsbp9KN42Khovu9eDuuL1ULfHbG")
STATE_REPO = os.environ.get("STATE_REPO", "bertreria-hash/papertrading-state")


def _resolve_github_token() -> str:
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    try:
        url = subprocess.check_output(["git", "-C", DIRECTORY, "remote", "get-url", "origin"], text=True, stderr=subprocess.DEVNULL).strip()
        m = re.match(r"https://([^@]+)@github\.com/", url)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


GITHUB_TOKEN = _resolve_github_token()
NY_TZ = ZoneInfo("America/New_York")

GRIAL_TICKERS = ["SPY", "QQQ", "BAC", "SLV", "USO", "LYFT", "CCL", "WULF", "IREN", "IBIT"]
GEMINI_TICKERS = ["DKNG", "NFLX", "HL", "AA", "NKE", "CMG", "CLF", "SOFI"]
ALL_TICKERS = GRIAL_TICKERS + GEMINI_TICKERS


def ny_now() -> datetime:
    return datetime.now(NY_TZ)


def is_market_open(dt_ny: datetime | None = None) -> bool:
    dt_ny = dt_ny or ny_now()
    if dt_ny.weekday() >= 5:
        return False
    mins = dt_ny.hour * 60 + dt_ny.minute
    return 9 * 60 + 30 <= mins < 16 * 60


def parse_occ(occ: str) -> dict | None:
    if not occ or len(occ) < 15:
        return None
    try:
        sym = occ[:-15].upper()
        exp_str = f"20{occ[-15:-13]}-{occ[-13:-11]}-{occ[-11:-9]}"
        opt_type = "CALL" if occ[-9].upper() == "C" else "PUT"
        strike = int(occ[-8:]) / 1000.0
        return {"ticker": sym, "expiration": exp_str, "opt_type": opt_type, "strike": strike}
    except Exception:
        return None


class AlpacaClient:
    def __init__(self):
        self.headers = {
            "APCA-API-KEY-ID": ALPACA_KEY,
            "APCA-API-SECRET-KEY": ALPACA_SECRET,
            "Accept": "application/json",
        }
        self._cache = {}
        self._lock = threading.Lock()

    def _get_json(self, url: str, timeout: int = 12) -> dict:
        req = urllib.request.Request(url, headers=self.headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get_stock_snapshots(self, symbols: list[str], ttl: float = 5.0) -> dict:
        clean = sorted(set(s.upper().strip() for s in symbols if s))
        if not clean:
            return {}
        key = ("stocks", ",".join(clean))
        now = time.time()
        with self._lock:
            if key in self._cache and now - self._cache[key][0] < ttl:
                return self._cache[key][1]

        url = f"https://data.alpaca.markets/v2/stocks/snapshots?symbols={urllib.parse.quote(','.join(clean))}"
        data = self._get_json(url)
        with self._lock:
            self._cache[key] = (now, data)
        return data

    def get_watchlist(self, extra_symbols: list[str] | None = None) -> list[dict]:
        syms = list(ALL_TICKERS)
        if extra_symbols:
            for s in extra_symbols:
                su = s.upper().strip()
                if su and su not in syms:
                    syms.append(su)
        snaps = self.get_stock_snapshots(syms, ttl=5.0)
        out = []
        for sym in syms:
            s = snaps.get(sym) or {}
            trade = s.get("latestTrade") or {}
            quote = s.get("latestQuote") or {}
            daily = s.get("dailyBar") or {}
            prev = s.get("prevDailyBar") or {}

            price = float(trade.get("p") or daily.get("c") or prev.get("c") or 0)
            prev_close = float(prev.get("c") or daily.get("o") or price or 0)
            # When market is closed, dailyBar is the latest session and prevDailyBar is the prior session
            if not is_market_open() and daily.get("c") and prev.get("c"):
                price = float(daily.get("c"))
                prev_close = float(prev.get("c"))

            chg = round(price - prev_close, 2) if prev_close else 0.0
            chg_pct = round((chg / prev_close) * 100, 2) if prev_close else 0.0
            out.append({
                "symbol": sym,
                "group": "GrialTrading" if sym in GRIAL_TICKERS else ("GeminiTradingBot" if sym in GEMINI_TICKERS else "Personalizado"),
                "price": round(price, 2),
                "prev_close": round(prev_close, 2),
                "change": chg,
                "change_pct": chg_pct,
                "bid": round(float(quote.get("bp") or 0), 2),
                "ask": round(float(quote.get("ap") or 0), 2),
                "high": round(float(daily.get("h") or price), 2),
                "low": round(float(daily.get("l") or price), 2),
                "volume": int(daily.get("v") or 0),
            })
        return out

    def get_option_snapshots_by_occ(self, occs: list[str], ttl: float = 4.0) -> dict:
        clean = sorted(set(o.strip().upper() for o in occs if o))
        if not clean:
            return {}
        key = ("occ", ",".join(clean))
        now = time.time()
        with self._lock:
            if key in self._cache and now - self._cache[key][0] < ttl:
                return self._cache[key][1]

        result = {}
        # Alpaca supports up to ~100 symbols per request
        for i in range(0, len(clean), 80):
            chunk = clean[i:i + 80]
            url = f"https://data.alpaca.markets/v1beta1/options/snapshots?symbols={urllib.parse.quote(','.join(chunk))}"
            try:
                payload = self._get_json(url, timeout=12)
                result.update(payload.get("snapshots") or {})
            except Exception as e:
                print(f"[Alpaca OCC error] {e}")

        with self._lock:
            self._cache[key] = (now, result)
        return result

    def get_option_chain(self, symbol: str, expiration: str | None = None) -> dict:
        sym = symbol.upper().strip()
        snaps_stock = self.get_stock_snapshots([sym], ttl=5.0)
        st = snaps_stock.get(sym) or {}
        trade = st.get("latestTrade") or {}
        daily = st.get("dailyBar") or {}
        prev = st.get("prevDailyBar") or {}
        spot = float(trade.get("p") or daily.get("c") or prev.get("c") or 0)
        if not is_market_open() and daily.get("c"):
            spot = float(daily.get("c"))
        if spot <= 0:
            raise ValueError(f"Sin cotización para {sym}")

        today_ny = ny_now().date()
        exp_min = today_ny.strftime("%Y-%m-%d")
        exp_max = (today_ny + timedelta(days=38)).strftime("%Y-%m-%d")

        cache_key = ("chain", sym, expiration or "auto", round(spot, 1))
        now = time.time()
        with self._lock:
            if cache_key in self._cache and now - self._cache[cache_key][0] < 8.0:
                return self._cache[cache_key][1]

        # 1. Discover ALL available expirations using a tight ATM strike band so daily-expiry tickers (SPY/QQQ) don't truncate
        exp_list_key = ("exps", sym, exp_min, exp_max)
        expirations = []
        with self._lock:
            cached_exps = self._cache.get(exp_list_key)
        if cached_exps and now - cached_exps[0] < 120.0:
            expirations = list(cached_exps[1])
        else:
            exp_set = set()
            pad = 2.0
            atm_min = round(max(0.5, spot - pad), 2)
            atm_max = round(spot + pad, 2)
            page_token = None
            for _ in range(10):
                url_exp = (
                    f"https://data.alpaca.markets/v1beta1/options/snapshots/{urllib.parse.quote(sym)}"
                    f"?type=call&strike_price_gte={atm_min}&strike_price_lte={atm_max}"
                    f"&expiration_date_gte={exp_min}&expiration_date_lte={exp_max}&limit=1000"
                )
                if page_token:
                    url_exp += f"&page_token={urllib.parse.quote(page_token)}"
                p_exp = self._get_json(url_exp, timeout=12)
                for occ in (p_exp.get("snapshots") or {}):
                    parsed = parse_occ(occ)
                    if parsed:
                        exp_set.add(parsed["expiration"])
                page_token = p_exp.get("next_page_token")
                if not page_token:
                    break
            expirations = sorted(exp_set)
            if expirations:
                with self._lock:
                    self._cache[exp_list_key] = (now, expirations)

        if not expirations:
            return {"symbol": sym, "spot": round(spot, 2), "expirations": [], "selected_expiration": None, "calls": [], "puts": []}

        # 2. Pick selected_exp: user choice or L-M -> Friday / X-J-V -> next Friday rule
        selected_exp = expiration if expiration in expirations else None
        if not selected_exp:
            wd = today_ny.weekday()
            target_days = (4 - wd) if wd in (0, 1) else (11 - wd)
            target_dt = (today_ny + timedelta(days=target_days)).strftime("%Y-%m-%d")
            if target_dt in expirations:
                selected_exp = target_dt
            else:
                future_exps = [e for e in expirations if e >= target_dt]
                selected_exp = future_exps[0] if future_exps else expirations[0]

        # 3. Fetch full option chain ONLY for selected_exp (keeps ~+-14% strikes in one fast call)
        s_min = round(spot * 0.86, 2)
        s_max = round(spot * 1.14, 2)
        raw_snaps = {}
        page_token = None
        for _ in range(3):
            url = (
                f"https://data.alpaca.markets/v1beta1/options/snapshots/{urllib.parse.quote(sym)}"
                f"?strike_price_gte={s_min}&strike_price_lte={s_max}&expiration_date={selected_exp}&limit=500"
            )
            if page_token:
                url += f"&page_token={urllib.parse.quote(page_token)}"
            payload = self._get_json(url, timeout=15)
            raw_snaps.update(payload.get("snapshots") or {})
            page_token = payload.get("next_page_token")
            if not page_token:
                break

        items = []
        for occ, snap in raw_snaps.items():
            parsed = parse_occ(occ)
            if not parsed or parsed["expiration"] != selected_exp:
                continue
            q = snap.get("latestQuote") or {}
            t = snap.get("latestTrade") or {}
            db = snap.get("dailyBar") or {}
            g = snap.get("greeks") or {}

            bp = float(q.get("bp") or 0)
            ap = float(q.get("ap") or 0)
            tp = float(t.get("p") or db.get("c") or 0)
            mark = round((bp + ap) / 2.0, 2) if (bp > 0 and ap > 0) else round(tp if tp > 0 else (ap or bp), 2)
            eff_ask = round(ap if ap > 0 else mark, 2)
            eff_bid = round(bp if bp > 0 else mark, 2)

            strike = parsed["strike"]
            otm_pct = ((strike - spot) / spot * 100.0) if parsed["opt_type"] == "CALL" else ((spot - strike) / spot * 100.0)
            signed_pct = ((strike - spot) / spot) * 100.0

            items.append({
                "occ": occ,
                "ticker": sym,
                "opt_type": parsed["opt_type"],
                "strike": strike,
                "expiration": selected_exp,
                "pct_from_spot": round(signed_pct, 2),
                "otm_pct": round(otm_pct, 2),
                "bid": round(bp, 2),
                "ask": round(ap, 2),
                "eff_bid": eff_bid,
                "eff_ask": eff_ask,
                "mark": mark,
                "last": round(tp, 2),
                "volume": int(db.get("v") or 0),
                "iv": round(float(snap.get("impliedVolatility") or 0) * 100, 1),
                "delta": round(float(g.get("delta") or 0), 3),
                "theta": round(float(g.get("theta") or 0), 3),
            })

        calls = sorted([x for x in items if x["opt_type"] == "CALL"], key=lambda x: x["strike"])
        puts = sorted([x for x in items if x["opt_type"] == "PUT"], key=lambda x: x["strike"])
        dte = (datetime.strptime(selected_exp, "%Y-%m-%d").date() - today_ny).days

        exp_meta = []
        for e in expirations:
            ed = datetime.strptime(e, "%Y-%m-%d").date()
            exp_meta.append({
                "date": e,
                "label": f"{ed.strftime('%d/%m/%Y')} ({(ed - today_ny).days}d)",
                "dte": (ed - today_ny).days,
            })

        res = {
            "symbol": sym,
            "spot": round(spot, 2),
            "expirations": exp_meta,
            "selected_expiration": selected_exp,
            "selected_dte": dte,
            "calls": calls,
            "puts": puts,
        }
        with self._lock:
            self._cache[cache_key] = (now, res)
        return res


alpaca = AlpacaClient()


class PortfolioEngine:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self.last_sync_ok = None
        self.last_sync_error = None
        self.data = self._load()

    def _default_data(self, initial_cash: float = 25000.0) -> dict:
        return {
            "initial_cash": round(initial_cash, 2),
            "cash": round(initial_cash, 2),
            "positions": [],
            "orders": [],
            "history": [],
        }

    def _github_headers(self) -> dict:
        return {
            "Authorization": f"token {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "papertrading-pro",
        }

    def _load_from_github(self) -> dict | None:
        if not GITHUB_TOKEN or not STATE_REPO:
            return None
        url = f"https://api.github.com/repos/{STATE_REPO}/contents/portfolio.json"
        try:
            req = urllib.request.Request(url, headers=self._github_headers())
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            raw = base64.b64decode(payload["content"]).decode("utf-8")
            d = json.loads(raw)
            for k in ("initial_cash", "cash", "positions", "orders", "history"):
                if k not in d:
                    return None
            return d
        except Exception as e:
            print(f"[GitHub State Load] {e}")
            return None

    def _push_to_github(self, snapshot_json: str):
        if not GITHUB_TOKEN or not STATE_REPO:
            return
        url = f"https://api.github.com/repos/{STATE_REPO}/contents/portfolio.json"
        with self._sync_lock:
            try:
                sha = None
                try:
                    with urllib.request.urlopen(urllib.request.Request(url, headers=self._github_headers()), timeout=10) as r:
                        sha = json.loads(r.read().decode("utf-8")).get("sha")
                except urllib.error.HTTPError:
                    pass
                body = {
                    "message": f"Sync portfolio {ny_now().strftime('%Y-%m-%d %H:%M:%S NY')}",
                    "content": base64.b64encode(snapshot_json.encode("utf-8")).decode("ascii"),
                }
                if sha:
                    body["sha"] = sha
                req = urllib.request.Request(
                    url,
                    data=json.dumps(body).encode("utf-8"),
                    headers={**self._github_headers(), "Content-Type": "application/json"},
                    method="PUT",
                )
                with urllib.request.urlopen(req, timeout=12):
                    self.last_sync_ok = ny_now().isoformat(timespec="seconds")
                    self.last_sync_error = None
            except Exception as e:
                self.last_sync_error = str(e)
                print(f"[GitHub State Save] {e}")

    def _load(self) -> dict:
        remote = self._load_from_github()
        if remote is not None:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(remote, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.path)
            return remote
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                for k in ("initial_cash", "cash", "positions", "orders", "history"):
                    if k not in d:
                        return self._default_data()
                return d
            except Exception:
                pass
        d = self._default_data()
        self._save_unlocked(d)
        return d

    def _save_unlocked(self, d: dict | None = None):
        target = d if d is not None else self.data
        raw_json = json.dumps(target, indent=2, ensure_ascii=False)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(raw_json)
        os.replace(tmp, self.path)
        if GITHUB_TOKEN and STATE_REPO:
            threading.Thread(target=self._push_to_github, args=(raw_json,), daemon=True).start()

    def _extract_live_prices(self, snap: dict) -> dict:
        q = snap.get("latestQuote") or {}
        t = snap.get("latestTrade") or {}
        db = snap.get("dailyBar") or {}
        g = snap.get("greeks") or {}

        bp = float(q.get("bp") or 0)
        ap = float(q.get("ap") or 0)
        tp = float(t.get("p") or db.get("c") or 0)

        if bp > 0 and ap > 0:
            mark = round((bp + ap) / 2.0, 2)
            sell_px = round(bp, 2)
            buy_px = round(ap, 2)
        else:
            fallback = round(tp if tp > 0 else (ap or bp), 2)
            mark = fallback
            sell_px = fallback
            buy_px = fallback

        return {
            "bid": round(bp, 2),
            "ask": round(ap, 2),
            "mark": mark,
            "last": round(tp, 2),
            "sell_px": sell_px,
            "buy_px": buy_px,
            "delta": round(float(g.get("delta") or 0), 3),
            "theta": round(float(g.get("theta") or 0), 3),
            "iv": round(float(snap.get("impliedVolatility") or 0) * 100, 1),
        }

    def _close_position_unlocked(self, pos: dict, exit_price: float, reason: str, closed_at_iso: str):
        qty = int(pos["qty"])
        entry_price = float(pos["avg_price"])
        proceeds = round(exit_price * 100.0 * qty, 2)
        cost = round(entry_price * 100.0 * qty, 2)
        pnl_usd = round(proceeds - cost, 2)
        pnl_pct = round((pnl_usd / cost) * 100.0, 2) if cost > 0 else 0.0

        self.data["cash"] = round(self.data["cash"] + proceeds, 2)
        self.data["positions"] = [p for p in self.data["positions"] if p["id"] != pos["id"]]
        # Remove any pending TP/SL sell orders linked to this position
        self.data["orders"] = [o for o in self.data["orders"] if o.get("position_id") != pos["id"]]

        self.data["history"].insert(0, {
            "id": str(uuid.uuid4())[:8],
            "occ": pos["occ"],
            "ticker": pos["ticker"],
            "opt_type": pos["opt_type"],
            "strike": pos["strike"],
            "expiration": pos["expiration"],
            "qty": qty,
            "entry_price": round(entry_price, 2),
            "exit_price": round(exit_price, 2),
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
            "bought_at": pos["bought_at"],
            "closed_at": closed_at_iso,
            "reason": reason,
        })

    def evaluate_automation(self):
        """Revisa vencimientos, Take Profit, Stop Loss y órdenes Limit pendientes con datos reales de Alpaca."""
        with self.lock:
            positions = list(self.data["positions"])
            orders = list(self.data["orders"])
        if not positions and not orders:
            return

        now_ny = ny_now()
        today_str = now_ny.strftime("%Y-%m-%d")
        now_iso = now_ny.isoformat(timespec="seconds")

        # 0. Expire DAY orders after market close (>= 16:00 NY or prior day) and drop orphaned sell orders WITHOUT adding to history
        with self.lock:
            before_cnt = len(self.data["orders"])
            pos_ids = {p["id"] for p in self.data["positions"]}
            kept_orders = []
            for o in self.data["orders"]:
                kind = o.get("order_kind")
                if kind in ("SELL_LIMIT", "SELL_TP", "SELL_SL") and o.get("position_id") not in pos_ids:
                    continue
                if o.get("tif") == "DAY":
                    c_date = o.get("created_date") or str(o.get("created_at", ""))[:10]
                    if c_date and (c_date < today_str or (c_date == today_str and now_ny.hour >= 16)):
                        continue
                kept_orders.append(o)
            if len(kept_orders) != before_cnt:
                self.data["orders"] = kept_orders
                self._save_unlocked()
            positions = list(self.data["positions"])
            orders = list(self.data["orders"])
        if not positions and not orders:
            return

        # 1. Check expired positions first
        expired = []
        for p in positions:
            exp = p["expiration"]
            if exp < today_str or (exp == today_str and now_ny.hour >= 16):
                expired.append(p)

        if expired:
            exp_tickers = list({p["ticker"] for p in expired})
            try:
                stock_snaps = alpaca.get_stock_snapshots(exp_tickers, ttl=3.0)
            except Exception:
                stock_snaps = {}

            with self.lock:
                changed = False
                for p in list(self.data["positions"]):
                    exp = p["expiration"]
                    if exp < today_str or (exp == today_str and now_ny.hour >= 16):
                        st = stock_snaps.get(p["ticker"]) or {}
                        spot = float((st.get("dailyBar") or {}).get("c") or (st.get("latestTrade") or {}).get("p") or 0)
                        if spot > 0:
                            intrinsic = max(0.0, spot - p["strike"]) if p["opt_type"] == "CALL" else max(0.0, p["strike"] - spot)
                            intrinsic = round(intrinsic, 2)
                        else:
                            intrinsic = 0.0
                        reason = f"Vencimiento ITM (${intrinsic:.2f})" if intrinsic > 0 else "Vencimiento OTM ($0.00)"
                        self._close_position_unlocked(p, intrinsic, reason, now_iso)
                        changed = True
                if changed:
                    self._save_unlocked()

        # 2. Check live quotes for TP / SL / Pending Limit Orders
        with self.lock:
            occs = [p["occ"] for p in self.data["positions"]] + [o["occ"] for o in self.data["orders"]]
        if not occs:
            return

        opt_snaps = alpaca.get_option_snapshots_by_occ(occs, ttl=4.0)
        if not opt_snaps:
            return

        with self.lock:
            changed = False
            # Evaluate TP / SL on open positions
            for p in list(self.data["positions"]):
                snap = opt_snaps.get(p["occ"])
                if not snap:
                    continue
                px = self._extract_live_prices(snap)
                sell_px = px["sell_px"]
                if sell_px <= 0:
                    continue
                tp = p.get("tp_price")
                sl = p.get("sl_price")
                if tp is not None and sell_px >= float(tp):
                    self._close_position_unlocked(p, max(float(tp), sell_px), f"Take Profit (${float(tp):.2f})", now_iso)
                    changed = True
                elif sl is not None and sell_px <= float(sl):
                    self._close_position_unlocked(p, sell_px, f"Stop Loss (${float(sl):.2f})", now_iso)
                    changed = True

            # Evaluate pending BUY_LIMIT and SELL_LIMIT orders
            for o in list(self.data["orders"]):
                kind = o.get("order_kind")
                if kind not in ("BUY_LIMIT", "SELL_LIMIT"):
                    continue
                snap = opt_snaps.get(o["occ"])
                if not snap:
                    continue
                px = self._extract_live_prices(snap)
                if kind == "BUY_LIMIT":
                    buy_px = px["buy_px"]
                    if buy_px > 0 and buy_px <= float(o["limit_price"]):
                        fill_px = min(buy_px, float(o["limit_price"]))
                        cost = round(fill_px * 100.0 * int(o["qty"]), 2)
                        if self.data["cash"] >= cost:
                            self.data["cash"] = round(self.data["cash"] - cost, 2)
                            self._open_or_add_position_unlocked(
                                occ=o["occ"],
                                ticker=o["ticker"],
                                opt_type=o["opt_type"],
                                strike=o["strike"],
                                expiration=o["expiration"],
                                qty=int(o["qty"]),
                                fill_price=fill_px,
                                tp_price=None,
                                sl_price=None,
                                now_iso=now_iso,
                            )
                            self.data["orders"] = [x for x in self.data["orders"] if x["id"] != o["id"]]
                            changed = True
                elif kind == "SELL_LIMIT":
                    sell_px = px["sell_px"]
                    if sell_px > 0 and sell_px >= float(o["limit_price"]):
                        pos = next((p for p in self.data["positions"] if p["id"] == o.get("position_id")), None)
                        if pos:
                            fill_px = max(sell_px, float(o["limit_price"]))
                            qty_sell = min(int(o["qty"]), int(pos["qty"]))
                            if qty_sell == int(pos["qty"]):
                                self._close_position_unlocked(pos, fill_px, f"Orden Límite (${float(o['limit_price']):.2f})", now_iso)
                            else:
                                proceeds = round(fill_px * 100.0 * qty_sell, 2)
                                cost = round(pos["avg_price"] * 100.0 * qty_sell, 2)
                                pnl_usd = round(proceeds - cost, 2)
                                pnl_pct = round((pnl_usd / cost) * 100.0, 2) if cost > 0 else 0.0
                                self.data["cash"] = round(self.data["cash"] + proceeds, 2)
                                pos["qty"] = int(pos["qty"]) - qty_sell
                                self.data["history"].insert(0, {
                                    "id": str(uuid.uuid4())[:8],
                                    "occ": pos["occ"],
                                    "ticker": pos["ticker"],
                                    "opt_type": pos["opt_type"],
                                    "strike": pos["strike"],
                                    "expiration": pos["expiration"],
                                    "qty": qty_sell,
                                    "entry_price": round(pos["avg_price"], 2),
                                    "exit_price": round(fill_px, 2),
                                    "pnl_usd": pnl_usd,
                                    "pnl_pct": pnl_pct,
                                    "bought_at": pos["bought_at"],
                                    "closed_at": now_iso,
                                    "reason": f"Orden Límite (${float(o['limit_price']):.2f})",
                                })
                                self.data["orders"] = [x for x in self.data["orders"] if x["id"] != o["id"]]
                            changed = True

            if changed:
                self._save_unlocked()

    def _open_or_add_position_unlocked(self, occ: str, ticker: str, opt_type: str, strike: float, expiration: str, qty: int, fill_price: float, tp_price, sl_price, now_iso: str) -> dict:
        # Merge into existing open position if same OCC so average price updates cleanly like a real broker
        for p in self.data["positions"]:
            if p["occ"] == occ:
                old_qty = int(p["qty"])
                new_qty = old_qty + qty
                p["avg_price"] = round(((p["avg_price"] * old_qty) + (fill_price * qty)) / new_qty, 4)
                p["qty"] = new_qty
                if tp_price is not None:
                    p["tp_price"] = round(float(tp_price), 2)
                if sl_price is not None:
                    p["sl_price"] = round(float(sl_price), 2)
                self._sync_tp_sl_orders_unlocked(p, now_iso)
                return p

        pos = {
            "id": str(uuid.uuid4())[:8],
            "occ": occ,
            "ticker": ticker,
            "opt_type": opt_type,
            "strike": float(strike),
            "expiration": expiration,
            "qty": int(qty),
            "avg_price": round(float(fill_price), 4),
            "bought_at": now_iso,
            "tp_price": round(float(tp_price), 2) if tp_price is not None else None,
            "sl_price": round(float(sl_price), 2) if sl_price is not None else None,
        }
        self.data["positions"].insert(0, pos)
        self._sync_tp_sl_orders_unlocked(pos, now_iso)
        return pos

    def _sync_tp_sl_orders_unlocked(self, pos: dict, now_iso: str):
        # Keep Orders tab synced with active TP / SL orders for this position
        self.data["orders"] = [o for o in self.data["orders"] if o.get("position_id") != pos["id"]]
        if pos.get("tp_price") is not None:
            self.data["orders"].insert(0, {
                "id": str(uuid.uuid4())[:8],
                "position_id": pos["id"],
                "order_kind": "SELL_TP",
                "occ": pos["occ"],
                "ticker": pos["ticker"],
                "opt_type": pos["opt_type"],
                "strike": pos["strike"],
                "expiration": pos["expiration"],
                "qty": pos["qty"],
                "limit_price": round(float(pos["tp_price"]), 2),
                "created_at": now_iso,
            })
        if pos.get("sl_price") is not None:
            self.data["orders"].insert(0, {
                "id": str(uuid.uuid4())[:8],
                "position_id": pos["id"],
                "order_kind": "SELL_SL",
                "occ": pos["occ"],
                "ticker": pos["ticker"],
                "opt_type": pos["opt_type"],
                "strike": pos["strike"],
                "expiration": pos["expiration"],
                "qty": pos["qty"],
                "limit_price": round(float(pos["sl_price"]), 2),
                "created_at": now_iso,
            })

    def get_snapshot(self) -> dict:
        self.evaluate_automation()
        with self.lock:
            positions = [dict(p) for p in self.data["positions"]]
            orders = [dict(o) for o in self.data["orders"]]
            history = [dict(h) for h in self.data["history"]]
            cash = round(self.data["cash"], 2)
            initial_cash = round(self.data["initial_cash"], 2)

        occs = [p["occ"] for p in positions] + [o["occ"] for o in orders]
        opt_snaps = alpaca.get_option_snapshots_by_occ(occs, ttl=4.0) if occs else {}

        total_market_val = 0.0
        total_cost_basis = 0.0
        for p in positions:
            snap = opt_snaps.get(p["occ"]) or {}
            px = self._extract_live_prices(snap) if snap else {
                "bid": p["avg_price"], "ask": p["avg_price"], "mark": p["avg_price"],
                "last": p["avg_price"], "sell_px": p["avg_price"], "buy_px": p["avg_price"],
                "delta": 0.0, "theta": 0.0, "iv": 0.0,
            }
            cur_px = px["sell_px"] if px["sell_px"] > 0 else px["mark"]
            if cur_px <= 0:
                cur_px = p["avg_price"]
            qty = int(p["qty"])
            cost = round(p["avg_price"] * 100.0 * qty, 2)
            mkt_val = round(cur_px * 100.0 * qty, 2)
            pnl_usd = round(mkt_val - cost, 2)
            pnl_pct = round((pnl_usd / cost) * 100.0, 2) if cost > 0 else 0.0

            p["current_price"] = round(cur_px, 2)
            p["bid"] = px["bid"]
            p["ask"] = px["ask"]
            p["mark"] = px["mark"]
            p["delta"] = px["delta"]
            p["theta"] = px["theta"]
            p["iv"] = px["iv"]
            p["cost_basis"] = cost
            p["market_value"] = mkt_val
            p["pnl_usd"] = pnl_usd
            p["pnl_pct"] = pnl_pct

            total_cost_basis += cost
            total_market_val += mkt_val

        for o in orders:
            snap = opt_snaps.get(o["occ"]) or {}
            px = self._extract_live_prices(snap) if snap else {"mark": 0.0, "bid": 0.0, "ask": 0.0}
            o["current_price"] = px["mark"]
            o["bid"] = px["bid"]
            o["ask"] = px["ask"]

        realized_pnl = round(sum(float(h.get("pnl_usd", 0)) for h in history), 2)
        open_pnl = round(total_market_val - total_cost_basis, 2)
        total_equity = round(cash + total_market_val, 2)
        wins = sum(1 for h in history if float(h.get("pnl_usd", 0)) > 0)
        win_rate = round((wins / len(history)) * 100.0, 1) if history else 0.0

        now_ny = ny_now()
        return {
            "account": {
                "initial_cash": initial_cash,
                "cash": cash,
                "positions_value": round(total_market_val, 2),
                "total_equity": total_equity,
                "open_pnl": open_pnl,
                "realized_pnl": realized_pnl,
                "total_pnl": round(total_equity - initial_cash, 2),
                "total_pnl_pct": round(((total_equity - initial_cash) / initial_cash) * 100.0, 2) if initial_cash else 0.0,
                "closed_count": len(history),
                "win_rate": win_rate,
            },
            "positions": positions,
            "orders": orders,
            "history": history,
            "ny_time": now_ny.strftime("%H:%M:%S NY"),
            "ny_date": now_ny.strftime("%d/%m/%Y"),
            "market_open": is_market_open(now_ny),
        }

    def buy(self, payload: dict) -> dict:
        occ = str(payload.get("occ", "")).upper().strip()
        parsed = parse_occ(occ)
        if not parsed:
            raise ValueError("Símbolo OCC inválido")

        qty = int(payload.get("qty", 1))
        if qty < 1 or qty > 500:
            raise ValueError("Cantidad inválida (1-500)")

        order_type = str(payload.get("order_type", "MARKET")).upper()
        tif = str(payload.get("tif", "DAY")).upper()
        if tif not in ("DAY", "GTC"):
            tif = "DAY"
        auto_tp_100 = bool(payload.get("auto_tp_100", False))
        tp_price = payload.get("tp_price")
        sl_price = payload.get("sl_price")
        tp_val = round(float(tp_price), 2) if tp_price not in (None, "", 0, "0") else None
        sl_val = round(float(sl_price), 2) if sl_price not in (None, "", 0, "0") else None

        snaps = alpaca.get_option_snapshots_by_occ([occ], ttl=2.0)
        snap = snaps.get(occ)
        px = self._extract_live_prices(snap) if snap else {}
        live_ask = float(payload.get("fallback_ask") or 0)
        if px.get("buy_px", 0) > 0:
            live_ask = px["buy_px"]
        if live_ask <= 0:
            raise ValueError("No hay precio Ask disponible en Alpaca para este contrato")

        now_iso = ny_now().isoformat(timespec="seconds")

        if order_type == "LIMIT":
            limit_px = round(float(payload.get("limit_price") or live_ask), 2)
            if limit_px <= 0:
                raise ValueError("Precio límite inválido")
            # Fill immediately if live ask <= limit_price
            if live_ask <= limit_px:
                fill_px = live_ask
            else:
                with self.lock:
                    need = round(limit_px * 100.0 * qty, 2)
                    if self.data["cash"] < need:
                        raise ValueError(f"Cash insuficiente (necesitas ${need:.2f}, tienes ${self.data['cash']:.2f})")
                    if auto_tp_100 and tp_val is None:
                        tp_val = round(limit_px * 2.0, 2)
                    self.data["orders"].insert(0, {
                        "id": str(uuid.uuid4())[:8],
                        "position_id": None,
                        "order_kind": "BUY_LIMIT",
                        "occ": occ,
                        "ticker": parsed["ticker"],
                        "opt_type": parsed["opt_type"],
                        "strike": parsed["strike"],
                        "expiration": parsed["expiration"],
                        "qty": qty,
                        "limit_price": limit_px,
                        "tif": tif,
                        "created_date": ny_now().strftime("%Y-%m-%d"),
                        "tp_price": tp_val,
                        "sl_price": sl_val,
                        "created_at": now_iso,
                    })
                    self._save_unlocked()
                return {"status": "PENDING_ORDER", "message": f"Orden Limit de compra ({tif}) creada a ${limit_px:.2f}"}
        else:
            fill_px = live_ask

        if auto_tp_100 and tp_val is None:
            tp_val = round(fill_px * 2.0, 2)

        cost = round(fill_px * 100.0 * qty, 2)
        with self.lock:
            if self.data["cash"] < cost:
                raise ValueError(f"Cash insuficiente (necesitas ${cost:.2f}, tienes ${self.data['cash']:.2f})")
            self.data["cash"] = round(self.data["cash"] - cost, 2)
            pos = self._open_or_add_position_unlocked(
                occ=occ,
                ticker=parsed["ticker"],
                opt_type=parsed["opt_type"],
                strike=parsed["strike"],
                expiration=parsed["expiration"],
                qty=qty,
                fill_price=fill_price if False else fill_px,
                tp_price=tp_val,
                sl_price=sl_val,
                now_iso=now_iso,
            )
            self._save_unlocked()
        return {"status": "FILLED", "position": pos, "fill_price": fill_px}

    def sell(self, payload: dict) -> dict:
        pos_id = str(payload.get("position_id", "")).strip()
        order_type = str(payload.get("order_type", "MARKET")).upper()
        with self.lock:
            pos = next((p for p in self.data["positions"] if p["id"] == pos_id), None)
            if not pos:
                raise ValueError("Posición no encontrada (puede haberse cerrado ya)")
            pos_copy = dict(pos)

        qty_req = int(payload.get("qty") or pos_copy["qty"])
        if qty_req < 1 or qty_req > int(pos_copy["qty"]):
            raise ValueError("Cantidad a vender inválida")

        snaps = alpaca.get_option_snapshots_by_occ([pos_copy["occ"]], ttl=2.0)
        snap = snaps.get(pos_copy["occ"])
        px = self._extract_live_prices(snap) if snap else {}
        sell_px = float(px.get("sell_px") or px.get("mark") or payload.get("fallback_price") or pos_copy["avg_price"])
        if sell_px < 0:
            sell_px = 0.0

        now_iso = ny_now().isoformat(timespec="seconds")

        if order_type == "LIMIT":
            limit_px = round(float(payload.get("limit_price") or 0), 2)
            tif = str(payload.get("tif", "GTC")).upper()
            if tif not in ("DAY", "GTC"):
                tif = "GTC"
            if limit_px <= 0:
                raise ValueError("Precio Límite de venta inválido")
            if sell_px < limit_px:
                with self.lock:
                    pos = next((p for p in self.data["positions"] if p["id"] == pos_id), None)
                    if not pos:
                        raise ValueError("Posición no encontrada")
                    self.data["orders"].insert(0, {
                        "id": str(uuid.uuid4())[:8],
                        "position_id": pos["id"],
                        "order_kind": "SELL_LIMIT",
                        "occ": pos["occ"],
                        "ticker": pos["ticker"],
                        "opt_type": pos["opt_type"],
                        "strike": pos["strike"],
                        "expiration": pos["expiration"],
                        "qty": qty_req,
                        "limit_price": limit_px,
                        "tif": tif,
                        "created_date": ny_now().strftime("%Y-%m-%d"),
                        "created_at": now_iso,
                    })
                    self._save_unlocked()
                return {"status": "PENDING_ORDER", "message": f"Orden Límite ({tif}) creada a ${limit_px:.2f}"}

        with self.lock:
            pos = next((p for p in self.data["positions"] if p["id"] == pos_id), None)
            if not pos:
                raise ValueError("Posición ya cerrada")
            if qty_req == int(pos["qty"]):
                self._close_position_unlocked(pos, sell_px, "Venta Manual", now_iso)
            else:
                proceeds = round(sell_px * 100.0 * qty_req, 2)
                cost = round(pos["avg_price"] * 100.0 * qty_req, 2)
                pnl_usd = round(proceeds - cost, 2)
                pnl_pct = round((pnl_usd / cost) * 100.0, 2) if cost > 0 else 0.0
                self.data["cash"] = round(self.data["cash"] + proceeds, 2)
                pos["qty"] = int(pos["qty"]) - qty_req
                self._sync_tp_sl_orders_unlocked(pos, now_iso)
                self.data["history"].insert(0, {
                    "id": str(uuid.uuid4())[:8],
                    "occ": pos["occ"],
                    "ticker": pos["ticker"],
                    "opt_type": pos["opt_type"],
                    "strike": pos["strike"],
                    "expiration": pos["expiration"],
                    "qty": qty_req,
                    "entry_price": round(pos["avg_price"], 2),
                    "exit_price": round(sell_px, 2),
                    "pnl_usd": pnl_usd,
                    "pnl_pct": pnl_pct,
                    "bought_at": pos["bought_at"],
                    "closed_at": now_iso,
                    "reason": "Venta Parcial",
                })
            self._save_unlocked()
        return {"status": "SOLD", "exit_price": sell_px}

    def update_targets(self, payload: dict) -> dict:
        pos_id = str(payload.get("position_id", "")).strip()
        tp = payload.get("tp_price")
        sl = payload.get("sl_price")
        tp_val = round(float(tp), 2) if tp not in (None, "", 0, "0") else None
        sl_val = round(float(sl), 2) if sl not in (None, "", 0, "0") else None

        now_iso = ny_now().isoformat(timespec="seconds")
        with self.lock:
            pos = next((p for p in self.data["positions"] if p["id"] == pos_id), None)
            if not pos:
                raise ValueError("Posición no encontrada")
            pos["tp_price"] = tp_val
            pos["sl_price"] = sl_val
            self._sync_tp_sl_orders_unlocked(pos, now_iso)
            self._save_unlocked()
        # Evaluate immediately in case current market price already meets TP/SL
        self.evaluate_automation()
        return {"status": "UPDATED", "tp_price": tp_val, "sl_price": sl_val}

    def cancel_order(self, payload: dict) -> dict:
        order_id = str(payload.get("order_id", "")).strip()
        with self.lock:
            order = next((o for o in self.data["orders"] if o["id"] == order_id), None)
            if not order:
                raise ValueError("Orden no encontrada")
            pos_id = order.get("position_id")
            kind = order.get("order_kind")
            if pos_id:
                pos = next((p for p in self.data["positions"] if p["id"] == pos_id), None)
                if pos:
                    if kind == "SELL_TP":
                        pos["tp_price"] = None
                    elif kind == "SELL_SL":
                        pos["sl_price"] = None
            self.data["orders"] = [o for o in self.data["orders"] if o["id"] != order_id]
            self._save_unlocked()
        return {"status": "CANCELLED"}

    def reset_account(self, initial_cash: float = 25000.0) -> dict:
        if initial_cash < 500 or initial_cash > 10000000:
            raise ValueError("Saldo inicial debe estar entre $500 y $10,000,000")
        with self.lock:
            self.data = self._default_data(initial_cash)
            self._save_unlocked()
        return {"status": "RESET", "cash": self.data["cash"]}


portfolio = PortfolioEngine(PORTFOLIO_FILE)


def _automation_worker():
    while True:
        try:
            portfolio.evaluate_automation()
        except Exception as e:
            print(f"[Automation Worker Error] {e}")
        time.sleep(15)


class PaperTradingHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def log_message(self, format, *args):
        pass

    def _send_json(self, obj: dict, code: int = 200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw else {}

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/api/health", "/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8" if parsed.path == "/api/health" else "text/html; charset=utf-8")
            self.end_headers()
            return
        return super().do_HEAD()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path == "/api/health":
                return self._send_json({
                    "ok": True,
                    "remote_sync": bool(GITHUB_TOKEN),
                    "last_sync_ok": portfolio.last_sync_ok,
                    "last_sync_error": portfolio.last_sync_error,
                    "ny_time": ny_now().isoformat(timespec="seconds"),
                })
            if path == "/api/watchlist":
                extra = qs.get("extra", [""])[0].split(",")
                return self._send_json({"tickers": alpaca.get_watchlist(extra)})
            if path == "/api/options":
                sym = qs.get("symbol", ["USO"])[0]
                exp = qs.get("expiration", [None])[0]
                return self._send_json(alpaca.get_option_chain(sym, exp))
            if path == "/api/portfolio":
                return self._send_json(portfolio.get_snapshot())
        except Exception as e:
            return self._send_json({"error": str(e)}, code=400)

        if path == "/" or path == "/index.html":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
            if path == "/api/trade/buy":
                return self._send_json(portfolio.buy(body))
            if path == "/api/trade/sell":
                return self._send_json(portfolio.sell(body))
            if path == "/api/position/targets":
                return self._send_json(portfolio.update_targets(body))
            if path == "/api/order/cancel":
                return self._send_json(portfolio.cancel_order(body))
            if path == "/api/account/reset":
                return self._send_json(portfolio.reset_account(float(body.get("initial_cash", 25000))))
            return self._send_json({"error": "Endpoint no encontrado"}, code=404)
        except Exception as e:
            return self._send_json({"error": str(e)}, code=400)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    t = threading.Thread(target=_automation_worker, daemon=True)
    t.start()
    print("=======================================================")
    print("💼 PAPERTRADING PRO (CLON uCHARTS · ALPACA EN VIVO)")
    print(f"📡 URL Local: http://localhost:{PORT}")
    print(f"📊 14 Tickers: {', '.join(ALL_TICKERS)}")
    print("=======================================================")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), PaperTradingHandler)
    server.serve_forever()
