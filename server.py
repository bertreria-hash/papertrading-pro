import http.server
import socketserver
import urllib.request
import urllib.parse
import http.cookiejar
import json
import time
import math
import os
import sys
import webbrowser
import threading

PORT = 8000
DIRECTORY = os.path.dirname(os.path.abspath(__file__))

# ----------------- CÁLCULO BLACK-SCHOLES Y GRIEGA -----------------
def norm_cdf(x):
    """Función de distribución acumulada normal estándar."""
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0

def norm_pdf(x):
    """Función de densidad de probabilidad normal estándar."""
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)

def calculate_greeks(S, K, T, v, r=0.045):
    """
    Calcula precio teórico y griegas exactas (Black-Scholes-Merton)
    S: Precio actual subyacente
    K: Strike
    T: Tiempo en años (DTE / 365)
    v: Volatilidad implícita (anualizada, ej 0.35 = 35%)
    r: Tasa libre de riesgo (aprox 4.5% = 0.045)
    """
    if T <= 0.0001:
        T = 0.0001
    if v <= 0.001:
        v = 0.001

    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * v * v) * T) / (v * sqrt_T)
    d2 = d1 - v * sqrt_T

    # Precios Teóricos
    call_theo = S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)
    put_theo = K * math.exp(-r * T) * norm_cdf(-d2) - S * norm_cdf(-d1)

    # Griegas
    call_delta = norm_cdf(d1)
    put_delta = call_delta - 1.0
    gamma = norm_pdf(d1) / (S * v * sqrt_T)
    vega = (S * sqrt_T * norm_pdf(d1)) / 100.0  # Por cada 1% de cambio en IV

    # Theta por día (división entre 365)
    call_theta = (-(S * norm_pdf(d1) * v) / (2.0 * sqrt_T) - r * K * math.exp(-r * T) * norm_cdf(d2)) / 365.0
    put_theta = (-(S * norm_pdf(d1) * v) / (2.0 * sqrt_T) + r * K * math.exp(-r * T) * norm_cdf(-d2)) / 365.0

    return {
        "call_theo": round(max(0.01, call_theo), 2),
        "put_theo": round(max(0.01, put_theo), 2),
        "call_delta": round(call_delta, 3),
        "put_delta": round(put_delta, 3),
        "gamma": round(gamma, 4),
        "vega": round(vega, 3),
        "call_theta": round(call_theta, 3),
        "put_theta": round(put_theta, 3)
    }

# ----------------- CLIENTE DE MERCADO YAHOO FINANCE -----------------
class YahooFinanceService:
    def __init__(self):
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5'
        }
        self.crumb = None
        self.last_crumb_time = 0
        self.cache = {}
        self.cache_ttl = 5 # segundos

    def get_crumb(self):
        now = time.time()
        if self.crumb and (now - self.last_crumb_time < 3600):
            return self.crumb
        try:
            req_init = urllib.request.Request('https://fc.yahoo.com', headers=self.headers)
            try:
                self.opener.open(req_init)
            except:
                pass
            req_crumb = urllib.request.Request('https://query2.finance.yahoo.com/v1/test/getcrumb', headers=self.headers)
            with self.opener.open(req_crumb, timeout=6) as resp:
                self.crumb = resp.read().decode('utf-8').strip()
                self.last_crumb_time = now
                return self.crumb
        except Exception as e:
            print(f"[Aviso] No se pudo obtener crumb: {e}")
            return None

    def get_options_chain(self, symbol, date_timestamp=None):
        symbol = symbol.upper().strip()
        aliases = {
            'MODERNA': 'MRNA',
            'SLVR': 'SLV',
            'S&P500': 'SPY',
            'SP500': 'SPY',
            'BYD': 'BYDDY',
            'SPACEX': 'SPY'
        }
        symbol = aliases.get(symbol, symbol)
        cache_key = f"opt_{symbol}_{date_timestamp}"
        now = time.time()

        if cache_key in self.cache and (now - self.cache[cache_key]['time'] < self.cache_ttl):
            return self.cache[cache_key]['data']

        crumb = self.get_crumb()
        url = f"https://query2.finance.yahoo.com/v7/finance/options/{symbol}"
        params = []
        if crumb:
            params.append(f"crumb={crumb}")
        if date_timestamp:
            params.append(f"date={date_timestamp}")
        if params:
            url += "?" + "&".join(params)

        req = urllib.request.Request(url, headers=self.headers)
        with self.opener.open(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))

        # Procesar y enriquecer con Griegas
        chain_res = data.get('optionChain', {}).get('result', [])
        if not chain_res:
            raise ValueError(f"Símbolo {symbol} no encontrado o sin opciones disponibles.")

        result_item = chain_res[0]
        quote = result_item.get('quote', {})
        stock_price = quote.get('regularMarketPrice') or quote.get('ask') or 100.0
        exp_dates = result_item.get('expirationDates', [])
        options_data = result_item.get('options', [])

        current_exp = None
        if options_data:
            current_exp = options_data[0].get('expirationDate')

        # DTE
        dte_days = 1
        if current_exp:
            dte_days = max(0.5, (current_exp - now) / 86400.0)

        # Enriquecer contratos con Griegas
        calls_enriched = []
        puts_enriched = []

        if options_data:
            raw_calls = options_data[0].get('calls', [])
            raw_puts = options_data[0].get('puts', [])

            # Diccionario de puts por strike para indexado rápido
            puts_by_strike = {p.get('strike'): p for p in raw_puts}

            for c in raw_calls:
                strike = c.get('strike')
                raw_bid = c.get('bid') or 0.0
                raw_ask = c.get('ask') or 0.0
                raw_last = c.get('lastPrice') or 0.0
                iv = c.get('impliedVolatility') or 0.30
                if iv <= 0.01:
                    iv = 0.30
                greeks = calculate_greeks(stock_price, strike, dte_days / 365.0, iv)

                # Si el mercado está cerrado o la API devuelve 0, calcular Bid/Ask realistas con Black-Scholes / Last
                est_price = raw_last if raw_last > 0.01 else greeks['call_theo']
                if est_price <= 0.01:
                    est_price = greeks['call_theo']

                if raw_bid > 0.0 and raw_ask > 0.0:
                    bid_val = raw_bid
                    ask_val = raw_ask
                else:
                    spread = max(0.02, round(est_price * 0.04, 2))
                    bid_val = max(0.01, round(est_price - (spread / 2.0), 2))
                    ask_val = round(bid_val + spread, 2)

                c_item = {
                    'contractSymbol': c.get('contractSymbol'),
                    'strike': strike,
                    'bid': bid_val,
                    'ask': ask_val,
                    'lastPrice': round(est_price, 2),
                    'volume': c.get('volume') or 0,
                    'openInterest': c.get('openInterest') or 0,
                    'iv': round(iv * 100, 1),
                    'inTheMoney': c.get('inTheMoney', False),
                    'delta': greeks['call_delta'],
                    'theta': greeks['call_theta'],
                    'gamma': greeks['gamma'],
                    'vega': greeks['vega']
                }
                calls_enriched.append(c_item)

            for p in raw_puts:
                strike = p.get('strike')
                raw_bid = p.get('bid') or 0.0
                raw_ask = p.get('ask') or 0.0
                raw_last = p.get('lastPrice') or 0.0
                iv = p.get('impliedVolatility') or 0.30
                if iv <= 0.01:
                    iv = 0.30
                greeks = calculate_greeks(stock_price, strike, dte_days / 365.0, iv)

                est_price = raw_last if raw_last > 0.01 else greeks['put_theo']
                if est_price <= 0.01:
                    est_price = greeks['put_theo']

                if raw_bid > 0.0 and raw_ask > 0.0:
                    bid_val = raw_bid
                    ask_val = raw_ask
                else:
                    spread = max(0.02, round(est_price * 0.04, 2))
                    bid_val = max(0.01, round(est_price - (spread / 2.0), 2))
                    ask_val = round(bid_val + spread, 2)

                p_item = {
                    'contractSymbol': p.get('contractSymbol'),
                    'strike': strike,
                    'bid': bid_val,
                    'ask': ask_val,
                    'lastPrice': round(est_price, 2),
                    'volume': p.get('volume') or 0,
                    'openInterest': p.get('openInterest') or 0,
                    'iv': round(iv * 100, 1),
                    'inTheMoney': p.get('inTheMoney', False),
                    'delta': greeks['put_delta'],
                    'theta': greeks['put_theta'],
                    'gamma': greeks['gamma'],
                    'vega': greeks['vega']
                }
                puts_enriched.append(p_item)

        clean_payload = {
            'symbol': symbol,
            'quote': {
                'name': quote.get('shortName') or quote.get('longName') or symbol,
                'price': stock_price,
                'bid': quote.get('bid', stock_price),
                'ask': quote.get('ask', stock_price),
                'change': round(quote.get('regularMarketChange', 0.0), 2),
                'changePercent': round(quote.get('regularMarketChangePercent', 0.0), 2),
                'high': quote.get('regularMarketDayHigh', stock_price),
                'low': quote.get('regularMarketDayLow', stock_price),
                'volume': quote.get('regularMarketVolume', 0),
                'marketState': quote.get('marketState', 'CLOSED'), # REGULAR, PRE, POST, CLOSED
                'currency': quote.get('currency', 'USD')
            },
            'expirations': exp_dates,
            'selectedExpiration': current_exp,
            'dte': round(dte_days, 1),
            'calls': calls_enriched,
            'puts': puts_enriched
        }

        self.cache[cache_key] = {'time': now, 'data': clean_payload}
        return clean_payload

    def get_batch_quotes(self, symbols_list):
        if not symbols_list:
            return {}
        symbols_str = ",".join([s.strip().upper() for s in symbols_list if s.strip()])
        crumb = self.get_crumb()
        url = f"https://query2.finance.yahoo.com/v7/finance/quote?symbols={symbols_str}"
        if crumb:
            url += f"&crumb={crumb}"

        req = urllib.request.Request(url, headers=self.headers)
        with self.opener.open(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))

        quotes_dict = {}
        for item in data.get('quoteResponse', {}).get('result', []):
            quotes_dict[item['symbol']] = {
                'price': item.get('regularMarketPrice') or item.get('ask') or 0.0,
                'change': item.get('regularMarketChange', 0.0),
                'changePercent': item.get('regularMarketChangePercent', 0.0),
                'marketState': item.get('marketState', 'CLOSED')
            }
        return quotes_dict

yahoo_service = YahooFinanceService()

# ----------------- SERVIDOR HTTP / REST API -----------------
class AppRequestHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def end_headers(self):
        # Deshabilitar cache para endpoints dinámicos
        if self.path.startswith('/api/'):
            self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Expires', '0')
            self.send_header('Access-Control-Allow-Origin', '*')
        super().end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == '/api/options':
            symbol = query.get('symbol', ['SPY'])[0]
            date_val = query.get('date', [None])[0]
            try:
                data = yahoo_service.get_options_chain(symbol, date_val)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(json.dumps(data).encode('utf-8'))
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(json.dumps({'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/batch-quotes':
            symbols = query.get('symbols', [''])[0].split(',')
            try:
                data = yahoo_service.get_batch_quotes(symbols)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(json.dumps(data).encode('utf-8'))
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(json.dumps({'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/health':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'status': 'ok', 'time': time.time()}).encode('utf-8'))
            return

        # Servir archivos estáticos normales (index.html, etc.)
        return super().do_GET()

def start_server():
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("", PORT), AppRequestHandler) as httpd:
        print("="*65)
        print("[*] OPTIONSIM PRO - Servidor de Mercado en Tiempo Real")
        print(f"[*] Corriendo en: http://localhost:{PORT}")
        print("[*] Conexion directa a Yahoo Finance Options Engine")
        print("="*65)
        
        # Abrir navegador automaticamente tras 1 segundo
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nDeteniendo servidor...")
            httpd.server_close()

if __name__ == '__main__':
    start_server()
