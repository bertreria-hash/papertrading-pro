// Vercel Serverless Function: /api/options
// Compatible con Node.js 18+ sin dependencias externas

function normCdf(x) {
    const a1 =  0.254829592, a2 = -0.284496736, a3 =  1.421413741;
    const a4 = -1.453152027, a5 =  1.061405429, p  =  0.3275911;
    const sign = x < 0 ? -1 : 1;
    x = Math.abs(x) / Math.sqrt(2.0);
    const t = 1.0 / (1.0 + p * x);
    const y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * Math.exp(-x * x);
    return 0.5 * (1.0 + sign * y);
}

function normPdf(x) {
    return Math.exp(-0.5 * x * x) / Math.sqrt(2.0 * Math.PI);
}

function calculateGreeks(S, K, T, v, r = 0.045) {
    if (T <= 0.0001) T = 0.0001;
    if (v <= 0.001) v = 0.001;

    const sqrtT = Math.sqrt(T);
    const d1 = (Math.log(S / K) + (r + 0.5 * v * v) * T) / (v * sqrtT);
    const d2 = d1 - v * sqrtT;

    const callDelta = normCdf(d1);
    const putDelta = callDelta - 1.0;
    const gamma = normPdf(d1) / (S * v * sqrtT);
    const vega = (S * sqrtT * normPdf(d1)) / 100.0;

    const callTheta = (-(S * normPdf(d1) * v) / (2.0 * sqrtT) - r * K * Math.exp(-r * T) * normCdf(d2)) / 365.0;
    const putTheta = (-(S * normPdf(d1) * v) / (2.0 * sqrtT) + r * K * Math.exp(-r * T) * normCdf(-d2)) / 365.0;

    return {
        callDelta: Number(callDelta.toFixed(3)),
        putDelta: Number(putDelta.toFixed(3)),
        gamma: Number(gamma.toFixed(4)),
        vega: Number(vega.toFixed(3)),
        callTheta: Number(callTheta.toFixed(3)),
        putTheta: Number(putTheta.toFixed(3))
    };
}

let cachedCrumb = null;
let cachedCookie = null;
let lastCrumbTime = 0;

async function getYahooAuth() {
    const now = Date.now();
    if (cachedCrumb && (now - lastCrumbTime < 1800000)) {
        return { crumb: cachedCrumb, cookie: cachedCookie };
    }

    const headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
    };

    const resHome = await fetch('https://fc.yahoo.com', { headers });
    cachedCookie = resHome.headers.get('set-cookie') || '';

    const resCrumb = await fetch('https://query2.finance.yahoo.com/v1/test/getcrumb', {
        headers: {
            ...headers,
            'Cookie': cachedCookie
        }
    });

    if (resCrumb.ok) {
        cachedCrumb = (await resCrumb.text()).trim();
        lastCrumbTime = now;
    }
    return { crumb: cachedCrumb, cookie: cachedCookie };
}

export default async function handler(req, res) {
    // Manejo de CORS
    res.setHeader('Access-Control-Allow-Origin', '*');
    res.setHeader('Access-Control-Allow-Methods', 'GET, OPTIONS');
    res.setHeader('Cache-Control', 'no-cache, no-store, must-revalidate');

    if (req.method === 'OPTIONS') {
        return res.status(200).end();
    }

    try {
        const urlParams = new URL(req.url, `http://${req.headers.host || 'localhost'}`).searchParams;
        let symbol = (urlParams.get('symbol') || 'SPY').toUpperCase().trim();
        const aliases = {
            'MODERNA': 'MRNA',
            'SLVR': 'SLV',
            'S&P500': 'SPY',
            'SP500': 'SPY',
            'BYD': 'BYDDY',
            'SPACEX': 'SPY'
        };
        symbol = aliases[symbol] || symbol;
        const dateVal = urlParams.get('date');

        const { crumb, cookie } = await getYahooAuth();

        let yUrl = `https://query2.finance.yahoo.com/v7/finance/options/${symbol}`;
        const queryParts = [];
        if (crumb) queryParts.push(`crumb=${encodeURIComponent(crumb)}`);
        if (dateVal) queryParts.push(`date=${encodeURIComponent(dateVal)}`);
        if (queryParts.length > 0) yUrl += `?${queryParts.join('&')}`;

        const yRes = await fetch(yUrl, {
            headers: {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Cookie': cookie || ''
            }
        });

        if (!yRes.ok) {
            throw new Error(`Yahoo Finance respondió con código: ${yRes.status}`);
        }

        const data = await yRes.json();
        const chainRes = data?.optionChain?.result?.[0];
        if (!chainRes) {
            throw new Error(`No se encontraron opciones para el ticker: ${symbol}`);
        }

        const quote = chainRes.quote || {};
        const stockPrice = quote.regularMarketPrice || quote.ask || 100.0;
        const expDates = chainRes.expirationDates || [];
        const optData = chainRes.options?.[0] || {};
        const currentExp = optData.expirationDate;

        const nowSec = Date.now() / 1000;
        const dteDays = currentExp ? Math.max(0.5, (currentExp - nowSec) / 86400.0) : 1;

        const callsEnriched = (optData.calls || []).map(c => {
            let iv = c.impliedVolatility || 0.30;
            if (iv <= 0.01) iv = 0.30;
            const g = calculateGreeks(stockPrice, c.strike, dteDays / 365.0, iv);
            const rawLast = c.lastPrice || 0.0;
            const rawBid = c.bid || 0.0;
            const rawAsk = c.ask || 0.0;

            const estPrice = (rawLast > 0.01) ? rawLast : Math.max(0.01, g.callTheo || (stockPrice > c.strike ? (stockPrice - c.strike) + 0.15 : 0.15));
            let bidVal, askVal;
            if (rawBid > 0.0 && rawAsk > 0.0) {
                bidVal = rawBid;
                askVal = rawAsk;
            } else {
                const spread = Math.max(0.02, Number((estPrice * 0.04).toFixed(2)));
                bidVal = Math.max(0.01, Number((estPrice - spread / 2.0).toFixed(2)));
                askVal = Number((bidVal + spread).toFixed(2));
            }

            return {
                contractSymbol: c.contractSymbol,
                strike: c.strike,
                bid: bidVal,
                ask: askVal,
                lastPrice: Number(estPrice.toFixed(2)),
                volume: c.volume || 0,
                openInterest: c.openInterest || 0,
                iv: Number((iv * 100).toFixed(1)),
                inTheMoney: c.inTheMoney || false,
                delta: g.callDelta,
                theta: g.callTheta,
                gamma: g.gamma,
                vega: g.vega
            };
        });

        const putsEnriched = (optData.puts || []).map(p => {
            let iv = p.impliedVolatility || 0.30;
            if (iv <= 0.01) iv = 0.30;
            const g = calculateGreeks(stockPrice, p.strike, dteDays / 365.0, iv);
            const rawLast = p.lastPrice || 0.0;
            const rawBid = p.bid || 0.0;
            const rawAsk = p.ask || 0.0;

            const estPrice = (rawLast > 0.01) ? rawLast : Math.max(0.01, g.putTheo || (c.strike > stockPrice ? (p.strike - stockPrice) + 0.15 : 0.15));
            let bidVal, askVal;
            if (rawBid > 0.0 && rawAsk > 0.0) {
                bidVal = rawBid;
                askVal = rawAsk;
            } else {
                const spread = Math.max(0.02, Number((estPrice * 0.04).toFixed(2)));
                bidVal = Math.max(0.01, Number((estPrice - spread / 2.0).toFixed(2)));
                askVal = Number((bidVal + spread).toFixed(2));
            }

            return {
                contractSymbol: p.contractSymbol,
                strike: p.strike,
                bid: bidVal,
                ask: askVal,
                lastPrice: Number(estPrice.toFixed(2)),
                volume: p.volume || 0,
                openInterest: p.openInterest || 0,
                iv: Number((iv * 100).toFixed(1)),
                inTheMoney: p.inTheMoney || false,
                delta: g.putDelta,
                theta: g.putTheta,
                gamma: g.gamma,
                vega: g.vega
            };
        });

        return res.status(200).json({
            symbol: symbol,
            quote: {
                name: quote.shortName || quote.longName || symbol,
                price: stockPrice,
                bid: quote.bid || stockPrice,
                ask: quote.ask || stockPrice,
                change: Number((quote.regularMarketChange || 0.0).toFixed(2)),
                changePercent: Number((quote.regularMarketChangePercent || 0.0).toFixed(2)),
                high: quote.regularMarketDayHigh || stockPrice,
                low: quote.regularMarketDayLow || stockPrice,
                volume: quote.regularMarketVolume || 0,
                marketState: quote.marketState || 'CLOSED',
                currency: quote.currency || 'USD'
            },
            expirations: expDates,
            selectedExpiration: currentExp,
            dte: Number(dteDays.toFixed(1)),
            calls: callsEnriched,
            puts: putsEnriched
        });
    } catch (error) {
        return res.status(500).json({ error: error.message });
    }
}
