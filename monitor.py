import hashlib
import json
import re
import os
import sys
import time
import requests
import anthropic
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
TWELVE_DATA_KEY = os.environ["TWELVE_DATA_API_KEY"]
MARKETAUX_API_KEY = os.environ.get("MARKETAUX_API_KEY", "")

TD_BASE = "https://api.twelvedata.com"
MARKETAUX_BASE = "https://api.marketaux.com/v1/news/all"
YAHOO_SUFFIXES = {".MC", ".PA", ".AS", ".DE", ".L", ".MI", ".SW", ".BR", ".LS", ".OL", ".ST", ".HE", ".CO"}
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
PORTFOLIO_FILE = "portfolio.json"
STATE_FILE = "portfolio_state.json"
ALERTS_LOG_FILE = "alerts_log.json"
SWING_HISTORY_FILE = "swing_history.json"
PORTFOLIO_HISTORY_FILE = "portfolio_history.json"
MAX_PORTFOLIO_HISTORY_DAYS = 1500
MAX_ALERTS_LOG = 200
MAX_SWING_HISTORY_DAYS = 250
NEWS_LOOKBACK_HOURS = 24
URGENT_NEWS_LOOKBACK_MINUTES = 20
URGENT_NEWS_INTERVAL_MINUTES = 30
URGENT_NEWS_MIN_INTERVAL_MINUTES = 30   # mínimo forzado: protege el cupo diario de Marketaux (100/día en plan gratuito)
MAX_URGENT_NEWS_SEEN = 300
PLANS_FILE = "plans.json"
SIGNAL_STATS_FILE = "signal_stats.json"
MUTE_HOURS = 24
REGIME_REFRESH_MINUTES = 60
REGIME_INDICES = [("^GSPC", "S&P 500"), ("^STOXX50E", "Euro Stoxx 50"), ("^IBEX", "IBEX 35")]
DASHBOARD_URL = ""   # se rellena en main() desde portfolio.json / plans.json ("dashboard_url")
URGENT_NEWS_KEYWORDS: dict[str, int] = {
    # Resultados / guidance
    "earnings": 3, "results": 2, "revenue": 2, "profit": 2,
    "guidance": 4, "outlook": 3, "forecast": 2, "profit warning": 5,
    "misses": 3, "beats": 2, "cuts forecast": 4, "raises forecast": 3,
    # Dirección / gobierno corporativo
    "ceo": 3, "cfo": 3, "resigns": 4, "steps down": 4, "appointed": 2,
    # Legal / regulatorio
    "lawsuit": 4, "sues": 3, "investigation": 4, "probe": 3, "sec": 4,
    "doj": 4, "ftc": 4, "antitrust": 4, "regulator": 3, "fine": 3,
    "sanction": 4, "ban": 4,
    # M&A / balance
    "merger": 4, "acquisition": 4, "takeover": 4, "buyout": 4,
    "bankruptcy": 5, "default": 5, "debt": 3, "restructuring": 4,
    "layoffs": 3, "job cuts": 3,
    # Producto / seguridad / trading halt
    "recall": 4, "halts": 4, "halted": 4, "suspends": 4,
    "cyberattack": 4, "data breach": 4,
    # Rating / movimientos fuertes
    "downgrade": 4, "upgrade": 3, "price target": 2,
    "plunges": 4, "tumbles": 4, "crashes": 5, "slumps": 4,
    "surges": 3, "jumps": 3, "soars": 4,
}


def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: str, data) -> None:
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def calculate_ma(closes: list[float], period: int) -> float | None:
    if len(closes) < period:
        return None
    return round(sum(closes[-period:]) / period, 4)


def calculate_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    recent = deltas[-period:]
    gains = [d for d in recent if d > 0]
    losses = [-d for d in recent if d < 0]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    return round(100 - (100 / (1 + avg_gain / avg_loss)), 1)


def calculate_ema(closes: list[float], period: int) -> float | None:
    if len(closes) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(closes[:period]) / period
    for price in closes[period:]:
        ema = price * k + ema * (1 - k)
    return round(ema, 4)


def calculate_ema_series(closes: list[float], period: int) -> list[float | None]:
    """Serie EMA del mismo length que closes; los primeros (period-1) valores son None."""
    if len(closes) < period:
        return [None] * len(closes)
    result: list[float | None] = [None] * len(closes)
    k = 2 / (period + 1)
    ema = sum(closes[:period]) / period
    result[period - 1] = round(ema, 4)
    for i in range(period, len(closes)):
        ema = closes[i] * k + ema * (1 - k)
        result[i] = round(ema, 4)
    return result


def build_swing_history(values: list[dict], limit: int = MAX_SWING_HISTORY_DAYS) -> list[dict]:
    """Construye historial OHLCV + EMA20/50 desde registros Twelve Data (cronológicos, más antiguo primero)."""
    valid = [d for d in values
             if d.get("close") is not None
             and d.get("high")  is not None
             and d.get("low")   is not None]
    if not valid:
        return []
    closes = [float(d["close"]) for d in valid]
    ema20_series = calculate_ema_series(closes, 20)
    ema50_series = calculate_ema_series(closes, 50)
    history: list[dict] = []
    start = max(0, len(valid) - limit)
    for i, d in enumerate(valid[start:], start=start):
        close = float(d["close"])
        history.append({
            "date":   d.get("datetime") or d.get("date") or "",
            "open":   float(d.get("open") or close),
            "high":   float(d["high"]),
            "low":    float(d["low"]),
            "close":  close,
            "volume": int(float(d.get("volume") or 0)),
            "ema20":  ema20_series[i],
            "ema50":  ema50_series[i],
        })
    return history


def build_swing_history_from_rows(rows: list[dict], limit: int = MAX_SWING_HISTORY_DAYS) -> list[dict]:
    """Construye historial OHLCV + EMA20/50 desde rows de Yahoo Finance (ya alineados, con campo 'date')."""
    if not rows:
        return []
    closes = [r["close"] for r in rows]
    ema20_series = calculate_ema_series(closes, 20)
    ema50_series = calculate_ema_series(closes, 50)
    history: list[dict] = []
    start = max(0, len(rows) - limit)
    for i, r in enumerate(rows[start:], start=start):
        history.append({
            "date":   r.get("date", ""),
            "open":   r.get("open", r["close"]),
            "high":   r["high"],
            "low":    r["low"],
            "close":  r["close"],
            "volume": r.get("volume", 0),
            "ema20":  ema20_series[i],
            "ema50":  ema50_series[i],
        })
    return history


def calculate_atr(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    period: int = 14,
) -> float | None:
    if len(highs) < period + 1 or len(lows) < period + 1 or len(closes) < period + 1:
        return None
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    if len(trs) < period:
        return None
    return round(sum(trs[-period:]) / period, 4)


def td_get(endpoint: str, params: dict) -> dict:
    params["apikey"] = TWELVE_DATA_KEY
    r = requests.get(f"{TD_BASE}/{endpoint}", params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    if data.get("status") == "error":
        raise ValueError(data.get("message", "Twelve Data API error"))
    return data


def is_yahoo_ticker(ticker: str) -> bool:
    return any(ticker.upper().endswith(s) for s in YAHOO_SUFFIXES)


def fetch_yahoo(ticker: str) -> dict:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
    r = requests.get(url, params={"interval": "1d", "range": "1y"}, headers=YAHOO_HEADERS, timeout=15)
    r.raise_for_status()
    data = r.json()
    result = data["chart"]["result"][0]
    meta = result["meta"]
    q = result["indicators"]["quote"][0]

    # Alinear por índice: solo filas donde close, high y low estén presentes
    raw_timestamps = result.get("timestamp", [])
    raw_closes  = q.get("close",  [])
    raw_volumes = q.get("volume", [])
    raw_highs   = q.get("high",   [])
    raw_lows    = q.get("low",    [])
    raw_opens   = q.get("open",   [])

    # Rellenar listas cortas para que zip no corte filas
    n = max(len(raw_closes), len(raw_highs), len(raw_lows))
    while len(raw_timestamps) < n: raw_timestamps.append(None)
    while len(raw_opens)      < n: raw_opens.append(None)

    rows = []
    for ts, close, volume, high, low, open_ in zip(
        raw_timestamps, raw_closes, raw_volumes, raw_highs, raw_lows, raw_opens
    ):
        if close is None or high is None or low is None:
            continue
        date_str = (
            datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
            if ts is not None else ""
        )
        rows.append({
            "date":   date_str,
            "open":   open_ if open_ is not None else close,
            "close":  close,
            "volume": volume or 0,
            "high":   high,
            "low":    low,
        })

    closes  = [r["close"]  for r in rows]
    volumes = [r["volume"] for r in rows]
    highs   = [r["high"]   for r in rows]
    lows    = [r["low"]    for r in rows]

    current    = closes[-1]
    prev_close = closes[-2]
    return {
        "current":    current,
        "prev_close": prev_close,
        "change_pct": ((current - prev_close) / prev_close) * 100,
        "volume":     volumes[-1] if volumes else 0,
        "avg_volume": int(sum(volumes[-30:]) / min(30, len(volumes))) if volumes else 0,
        "week52_high": max(highs) if highs else None,
        "week52_low":  min(lows)  if lows  else None,
        "name":     meta.get("longName") or meta.get("shortName") or ticker,
        "currency": meta.get("currency", "USD"),
        "closes":   closes,
        "highs":    highs,
        "lows":     lows,
        "rows":     rows,
    }


def get_fx_rate(from_currency: str, to_currency: str) -> float | None:
    if from_currency == to_currency:
        return 1.0
    try:
        data = td_get("price", {"symbol": f"{from_currency}/{to_currency}"})
        return float(data["price"])
    except Exception as e:
        print(f"[WARN] FX rate {from_currency}/{to_currency} failed: {e}")
        return None


def get_ticker_data(ticker_config, thresholds: dict, fx_cache: dict) -> dict | None:
    if isinstance(ticker_config, str):
        ticker_sym = ticker_config
        purchase_price = None
        purchase_currency = None
        shares = None
    else:
        ticker_sym = ticker_config["ticker"]
        purchase_price = ticker_config.get("purchase_price")
        purchase_currency = ticker_config.get("purchase_currency")
        shares = ticker_config.get("shares")

    try:
        closes_hist = None   # historial para MA/RSI/EMA (solo disponible en Yahoo de entrada)
        highs_hist  = None
        lows_hist   = None
        rows_hist   = None   # rows con fecha+open para historial de velas del gráfico EMA
        quote_info  = None   # datos del día de Twelve Data (para actualizar el histórico en caché)

        if is_yahoo_ticker(ticker_sym):
            # Acciones europeas: Yahoo Finance directo
            q = fetch_yahoo(ticker_sym)
            current     = q["current"]
            prev_close  = q["prev_close"]
            change_pct  = q["change_pct"]
            volume      = q["volume"]
            avg_volume  = q["avg_volume"]
            week52_high = q["week52_high"]
            week52_low  = q["week52_low"]
            name        = q["name"]
            currency    = q["currency"]
            closes_hist = q["closes"]   # año completo disponible gratis
            highs_hist  = q["highs"]
            lows_hist   = q["lows"]
            rows_hist   = q["rows"]     # OHLCV + fecha para gráfico EMA
        else:
            # Acciones US y principales internacionales: Twelve Data
            quote = td_get("quote", {"symbol": ticker_sym})
            current     = float(quote["close"])
            prev_close  = float(quote["previous_close"])
            change_pct  = float(quote.get("percent_change", 0))
            volume      = int(float(quote.get("volume") or 0))
            avg_volume  = int(float(quote.get("average_volume") or 0))
            w52         = quote.get("fifty_two_week", {})
            week52_high = float(w52["high"]) if w52.get("high") else None
            week52_low  = float(w52["low"])  if w52.get("low")  else None
            name        = quote.get("name", ticker_sym)
            currency    = quote.get("currency", "USD")
            def _f(v):
                try:
                    return float(v) if v not in (None, "") else None
                except (TypeError, ValueError):
                    return None
            quote_info = {"date": str(quote.get("datetime") or "")[:10], "open": _f(quote.get("open")),
                          "high": _f(quote.get("high")), "low": _f(quote.get("low"))}
            # closes_hist para TD se obtiene en enrich_with_technical_indicators()

        # RSI y MAs se calculan en enrich_with_technical_indicators() ANTES de evaluate_triggers()
        rsi  = None
        ma20 = None
        ma50 = None

        # Convertir precio actual a la divisa de compra si es necesario
        fx_rate_to_purchase_currency = 1.0
        current_in_purchase_currency = current
        if purchase_currency and purchase_currency != currency:
            pair = f"{currency}/{purchase_currency}"
            if pair not in fx_cache:
                time.sleep(8)
                fx_cache[pair] = get_fx_rate(currency, purchase_currency)
            rate = fx_cache.get(pair)
            if rate:
                fx_rate_to_purchase_currency = rate
                current_in_purchase_currency = current * rate

        pnl_pct = None
        pnl_value = None
        if purchase_price and purchase_price > 0:
            pnl_pct = round(((current_in_purchase_currency - purchase_price) / purchase_price) * 100, 2)
            if shares:
                pnl_value = round((current_in_purchase_currency - purchase_price) * shares, 2)

        data = {
            "ticker": ticker_sym,
            "name": name,
            "current": round(current, 4),
            "prev_close": round(prev_close, 4),
            "change_pct": round(change_pct, 2),
            "currency": currency,                          # divisa de cotización
            "purchase_currency": purchase_currency,        # divisa en que se compró
            "current_in_purchase_currency": round(current_in_purchase_currency, 4),
            "volume": volume,
            "avg_volume": avg_volume,
            "week52_high": week52_high,
            "week52_low": week52_low,
            "rsi": rsi,
            "ma20": ma20,
            "ma50": ma50,
            "ema20": None,
            "ema50": None,
            "atr": None,
            "ema20_in_purchase_currency": None,
            "ema50_in_purchase_currency": None,
            "atr_in_purchase_currency": None,
            "fx_rate_to_purchase_currency": fx_rate_to_purchase_currency,
            "ema_swing": None,
            "purchase_price": purchase_price,
            "shares": shares,
            "pnl_pct": pnl_pct,
            "pnl_value": pnl_value,
            "history": None,           # se rellena en enrich_with_technical_indicators()
            "_closes": closes_hist,   # prefijo _ = no se persiste en el estado
            "_highs":  highs_hist,
            "_lows":   lows_hist,
            "_rows":   rows_hist,
            "_quote":  quote_info,
        }

        return data

    except Exception as e:
        print(f"[WARN] Error fetching {ticker_sym}: {e}")
        return None


MIN_CACHED_CANDLES = 60


def _load_cached_history(data: dict, swing_history: dict) -> bool:
    """Reutiliza el histórico diario de Twelve Data guardado hoy en swing_history.json.

    El histórico solo cambia al cierre de cada sesión, así que se descarga una vez al día por valor
    (ahorra ~6 créditos por ejecución). En cada ejecución se actualiza la vela de hoy con la
    cotización actual: si la sesión de hoy aún no está en la caché, se añade como vela nueva.
    """
    ticker = data["ticker"]
    entry = (swing_history.get("tickers") or {}).get(ticker) or {}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = entry.get("history") or []
    if entry.get("td_fetched_date") != today or len(rows) < MIN_CACHED_CANDLES:
        return False
    try:
        rows = [dict(r) for r in rows if r.get("close") is not None and r.get("high") is not None and r.get("low") is not None]
        cur = float(data["current"])
        q = data.get("_quote") or {}
        qdate = q.get("date") or ""
        last = rows[-1]
        if qdate and qdate > last.get("date", ""):
            rows.append({"date": qdate, "open": q.get("open") or cur, "high": max(q.get("high") or cur, cur),
                         "low": min(q.get("low") or cur, cur), "close": cur, "volume": int(data.get("volume") or 0)})
        else:                                   # misma sesión: solo cambian cierre provisional, máximo y mínimo
            last["close"] = cur
            last["high"] = max(float(last["high"]), q.get("high") or cur, cur)
            last["low"] = min(float(last["low"]), q.get("low") or cur, cur)
        data["_closes"] = [float(r["close"]) for r in rows]
        data["_highs"]  = [float(r["high"])  for r in rows]
        data["_lows"]   = [float(r["low"])   for r in rows]
        data["history"] = build_swing_history(rows, limit=MAX_SWING_HISTORY_DAYS)
        return True
    except Exception as e:
        print(f"[WARN] Cached history unusable for {ticker}: {e}")
        return False


def enrich_with_technical_indicators(data: dict, swing_history: dict | None = None) -> None:
    """Calcula RSI, MA20, MA50, EMA20, EMA50 y ATR in-place en data antes de evaluate_triggers().

    Reutiliza closes/highs/lows de Yahoo si están disponibles; si no, pide
    time_series a Twelve Data (outputsize 80 para tener margen en EMA50/ATR).
    """
    ticker = data["ticker"]
    closes = data.get("_closes")
    highs  = data.get("_highs")
    lows   = data.get("_lows")

    if not closes and swing_history is not None and _load_cached_history(data, swing_history):
        closes, highs, lows = data["_closes"], data["_highs"], data["_lows"]

    if not closes:
        try:
            time.sleep(8)
            ts     = td_get("time_series", {"symbol": ticker, "interval": "1day", "outputsize": MAX_SWING_HISTORY_DAYS})
            values = list(reversed(ts.get("values", [])))
            # Alinear: solo filas con close, high y low presentes para que ATR sea correcto
            valid  = [d for d in values
                      if d.get("close") is not None
                      and d.get("high")  is not None
                      and d.get("low")   is not None]
            closes = [float(d["close"]) for d in valid]
            highs  = [float(d["high"])  for d in valid]
            lows   = [float(d["low"])   for d in valid]
            data["_closes"] = closes
            data["_highs"]  = highs
            data["_lows"]   = lows
            # Historial de velas para el gráfico EMA (Twelve Data tiene fecha en "datetime")
            data["history"] = build_swing_history(valid, limit=MAX_SWING_HISTORY_DAYS)
            data["_td_fetched"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")   # marca: histórico bajado hoy
        except Exception as e:
            print(f"[WARN] Historical prices fetch failed for {ticker}: {e}")
            return

    if closes:
        data["rsi"]  = calculate_rsi(closes)
        data["ma20"] = calculate_ma(closes, 20)
        data["ma50"] = calculate_ma(closes, 50)
        data["ema20"] = calculate_ema(closes, 20)
        data["ema50"] = calculate_ema(closes, 50)

    if highs and lows and closes:
        data["atr"] = calculate_atr(highs, lows, closes)

    # Historial de velas para Yahoo (rows ya tienen fecha y open)
    if data.get("_rows") and not data.get("history"):
        data["history"] = build_swing_history_from_rows(data["_rows"], limit=MAX_SWING_HISTORY_DAYS)

    # Convertir indicadores a divisa operativa (purchase_currency)
    rate = data.get("fx_rate_to_purchase_currency") or 1.0
    if rate != 1.0:
        if data.get("ema20") is not None:
            data["ema20_in_purchase_currency"] = round(data["ema20"] * rate, 4)
        if data.get("ema50") is not None:
            data["ema50_in_purchase_currency"] = round(data["ema50"] * rate, 4)
        if data.get("atr") is not None:
            data["atr_in_purchase_currency"] = round(data["atr"] * rate, 4)


def evaluate_triggers(data: dict, thresholds: dict) -> list[str]:
    triggers = []

    price_thr = thresholds.get("price_change_pct", 3.0)
    if abs(data["change_pct"]) >= price_thr:
        direction = "Subida" if data["change_pct"] > 0 else "Caída"
        triggers.append(f"{direction} del {abs(data['change_pct']):.2f}% hoy (umbral: {price_thr}%)")

    vol_mult = thresholds.get("volume_spike_multiplier", 2.0)
    if data["volume"] and data["avg_volume"] and data["avg_volume"] > 0:
        ratio = data["volume"] / data["avg_volume"]
        if ratio >= vol_mult:
            triggers.append(f"Volumen inusual: {ratio:.1f}x la media")

    if data["rsi"] is not None:
        if data["rsi"] >= thresholds.get("rsi_overbought", 70):
            triggers.append(f"RSI en sobrecompra: {data['rsi']}")
        elif data["rsi"] <= thresholds.get("rsi_oversold", 30):
            triggers.append(f"RSI en sobreventa: {data['rsi']}")

    prox = thresholds.get("week52_proximity_pct", 2.0)
    if data["week52_high"] and data["current"]:
        dist = ((data["week52_high"] - data["current"]) / data["week52_high"]) * 100
        if dist <= prox:
            triggers.append(f"Cerca del máximo de 52 semanas ({data['week52_high']:.2f}, a {dist:.1f}%)")
    if data["week52_low"] and data["current"]:
        dist = ((data["current"] - data["week52_low"]) / data["week52_low"]) * 100
        if dist <= prox:
            triggers.append(f"Cerca del mínimo de 52 semanas ({data['week52_low']:.2f}, a {dist:.1f}%)")

    if data["pnl_pct"] is not None:
        pc_label = data.get("purchase_currency") or data.get("currency") or ""
        if data["pnl_pct"] >= thresholds.get("profit_alert_pct", 20.0):
            triggers.append(
                f"Beneficio del {data['pnl_pct']:.1f}% sobre precio de compra "
                f"({data['purchase_price']} {pc_label})"
            )
        elif data["pnl_pct"] <= -thresholds.get("stop_loss_pct", 10.0):
            triggers.append(
                f"Stop loss activado: pérdida del {abs(data['pnl_pct']):.1f}% "
                f"sobre precio de compra ({data['purchase_price']} {pc_label})"
            )

    return triggers


def _parse_source(raw) -> str:
    """Marketaux puede devolver source como str o como {"name": ...}."""
    if isinstance(raw, dict):
        return raw.get("name", "")
    return raw or ""


def get_news_marketaux(ticker: str, name: str, lookback_hours: int = NEWS_LOOKBACK_HOURS) -> list[dict]:
    """Obtiene noticias de Marketaux con sentimiento por entidad.
    Devuelve lista de artículos: {title, description, url, source, published_at, sentiment}.
    """
    if not MARKETAUX_API_KEY:
        return []

    from datetime import timedelta
    base_ticker = ticker.split(".")[0].upper()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M")

    params_base = {
        "api_token": MARKETAUX_API_KEY,
        "filter_entities": "true",
        "language": "en",
        "published_after": cutoff,
        "limit": 5,
    }

    articles: list[dict] = []

    # Intento 1: búsqueda por símbolo exacto
    try:
        r = requests.get(MARKETAUX_BASE, params={**params_base, "symbols": base_ticker}, timeout=12)
        raw = r.json().get("data", [])
        articles = raw
    except Exception as e:
        print(f"[WARN] Marketaux symbol fetch failed for {ticker}: {e}")

    # Intento 2: si no hay resultados, buscar por nombre de empresa
    if not articles and name:
        search_term = name.split()[0]
        try:
            r = requests.get(MARKETAUX_BASE, params={**params_base, "search": search_term}, timeout=12)
            articles = r.json().get("data", [])
        except Exception as e:
            print(f"[WARN] Marketaux name search failed for {ticker}: {e}")

    # Normalizar: añadir campo 'sentiment' resuelto para nuestro ticker
    result = []
    for a in articles:
        entities = a.get("entities", [])
        score = 0.0
        # Buscar la entidad que coincide con nuestro símbolo
        for e in entities:
            if e.get("symbol", "").upper() == base_ticker:
                score = float(e.get("sentiment_score", 0.0))
                break
        else:
            # Fallback: media de todas las entidades del artículo
            scores = [float(e.get("sentiment_score", 0.0)) for e in entities]
            if scores:
                score = sum(scores) / len(scores)

        result.append({
            "title":        a.get("title", ""),
            "description":  (a.get("description") or "")[:200],
            "url":          a.get("url", ""),
            "source":       _parse_source(a.get("source")),
            "published_at": a.get("published_at", ""),
            "sentiment":    round(score, 3),
        })
    return result


def _sentiment_emoji(score: float) -> str:
    if score >= 0.25:
        return "🟢"
    if score <= -0.25:
        return "🔴"
    return "⚪"


def _sentiment_line(articles: list[dict]) -> str:
    """Devuelve una línea de texto con el sentimiento neto del conjunto de artículos."""
    scores = [a["sentiment"] for a in articles if a.get("sentiment", 0) != 0]
    if not scores:
        return "📊 Sentimiento: ⚪ Sin datos de sentimiento"
    net = sum(scores) / len(scores)
    emoji = _sentiment_emoji(net)
    label = "Positivo" if net >= 0.25 else "Negativo" if net <= -0.25 else "Neutral"
    return f"📊 Sentimiento: {emoji} {label} ({net:+.2f})"


def _headline_hash(h: str) -> str:
    """Hash determinista (MD5 truncado) para deduplicación persistente entre ejecuciones."""
    return hashlib.md5(h.encode("utf-8")).hexdigest()[:12]


_URGENT_RE = [(re.compile(r"\b" + re.escape(k) + r"\b"), w) for k, w in URGENT_NEWS_KEYWORDS.items()]
ETF_NAME_RE = re.compile(r"\b(etf|ucits|ishares|amundi|xtrackers|wisdomtree|vanguard|spdr|lyxor|invesco)\b", re.I)
URGENT_PUSH_MIN_SCORE = 6        # por debajo, la noticia va al resumen del día
URGENT_SYMBOL_COOLDOWN_H = 6     # máximo un aviso de noticias por valor cada 6 h (salvo noticias muy graves)


def _urgent_news_score(article: dict) -> int:
    """Puntuación por palabras clave completas («sec» no debe coincidir con «second» ni «ban» con «bank»)."""
    text = f"{article.get('title', '')} {article.get('description', '')}".lower()
    return sum(w for rx, w in _URGENT_RE if rx.search(text))


def _news_symbol(ticker: str) -> str:
    """Símbolo para Marketaux: los valores de EE. UU. van sin sufijo; los europeos conservan el de su bolsa
    (sin él, «AIR» de Airbus coincidiría con otra empresa de EE. UU.)."""
    return ticker.upper()


def get_urgent_news_for_all_tickers(tickers: list[str], lookback_minutes: int = URGENT_NEWS_LOOKBACK_MINUTES) -> list[dict]:
    """Consulta Marketaux una sola vez para todos los valores y devuelve solo noticias de impacto."""
    if not MARKETAUX_API_KEY or not tickers:
        return []
    symbols = sorted({_news_symbol(t) for t in tickers if t})
    if not symbols:
        return []
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)).strftime("%Y-%m-%dT%H:%M")
    try:
        r = requests.get(
            MARKETAUX_BASE,
            params={"api_token": MARKETAUX_API_KEY, "filter_entities": "true", "language": "en",
                    "published_after": cutoff, "symbols": ",".join(symbols), "sort": "published_on", "limit": 20},
            timeout=12,
        )
        r.raise_for_status()
        raw = r.json().get("data", [])
    except Exception as e:
        print(f"[WARN] Urgent Marketaux fetch failed: {e}")
        return []

    out: list[dict] = []
    for article in raw:
        title = (article.get("title") or "").strip()
        if not title:
            continue
        score = _urgent_news_score(article)
        if score < 3:
            continue
        entities = [e for e in article.get("entities", []) if (e.get("symbol") or "").upper() in symbols]
        if not entities:
            continue
        matched = sorted({e["symbol"].upper() for e in entities})
        sc = [float(e["sentiment_score"]) for e in entities if e.get("sentiment_score") is not None]
        out.append({
            "title": title, "description": (article.get("description") or "")[:220], "url": article.get("url", ""),
            "source": _parse_source(article.get("source")), "published_at": article.get("published_at", ""),
            "sentiment": round(sum(sc) / len(sc), 3) if sc else 0.0, "symbols": matched,
            "urgency_score": score, "hash": _headline_hash(title),
        })
    out.sort(key=lambda a: a.get("urgency_score", 0), reverse=True)
    return out


def check_urgent_news(config: dict, portfolio_state: dict, alerts_log: list) -> None:
    """Noticias de impacto: aviso inmediato solo si afectan a una posición de tu cartera y son relevantes;
    el resto (radar, relevancia media) va al resumen del día. Una sola consulta a Marketaux por intervalo."""
    if not portfolio_state.get("urgent_news_alerts", False):
        return
    now = datetime.now(timezone.utc)
    interval_minutes = max(URGENT_NEWS_MIN_INTERVAL_MINUTES,
                           int(portfolio_state.get("urgent_news_interval_minutes", URGENT_NEWS_INTERVAL_MINUTES)))
    last_check = portfolio_state.get("last_urgent_news_check")
    if last_check:
        try:
            if (now - datetime.fromisoformat(last_check)).total_seconds() < interval_minutes * 60 - 120:
                print("[URGENT] Skipping urgent news check; interval not elapsed")
                return
        except ValueError:
            pass

    states = portfolio_state.get("tickers") or {}
    held, radar = set(), set()
    for key, bucket in (("portfolio", held), ("watchlist", radar)):
        for item in config.get(key, []):
            t = item["ticker"] if isinstance(item, dict) else item
            if t and not ETF_NAME_RE.search((states.get(t) or {}).get("name", "")):   # los ETF no tienen noticias propias
                bucket.add(t)
    radar -= held
    by_symbol = {_news_symbol(t): t for t in held | radar}

    lookback_minutes = max(int(portfolio_state.get("urgent_news_lookback_minutes", URGENT_NEWS_LOOKBACK_MINUTES)),
                           interval_minutes + 5)
    articles = get_urgent_news_for_all_tickers(sorted(held | radar), lookback_minutes=lookback_minutes)
    portfolio_state["last_urgent_news_check"] = now.isoformat()
    if not articles:
        print("[URGENT] No urgent news")
        return

    seen = set(portfolio_state.get("urgent_news_seen", []))
    new_articles = [a for a in articles if a["hash"] not in seen]
    portfolio_state["urgent_news_seen"] = list(seen | {a["hash"] for a in articles})[-MAX_URGENT_NEWS_SEEN:]
    if not new_articles:
        print("[URGENT] No new urgent news")
        return

    last_sym = portfolio_state.setdefault("urgent_symbol_last", {})
    blocks, pushed_syms = [], set()
    for art in new_articles:
        tks = [by_symbol.get(s, s) for s in art["symbols"]]
        in_portfolio = [t for t in tks if t in held]
        tone = "negativa" if art["sentiment"] <= -0.2 else "positiva" if art["sentiment"] >= 0.2 else "neutra"
        icon = "🔴" if tone == "negativa" else "🟢" if tone == "positiva" else "⚪"
        recent = any(
            last_sym.get(t) and now - datetime.fromisoformat(last_sym[t]) < timedelta(hours=URGENT_SYMBOL_COOLDOWN_H)
            for t in in_portfolio)
        push = (in_portfolio and art["urgency_score"] >= URGENT_PUSH_MIN_SCORE
                and (not recent or art["urgency_score"] >= 9)
                and not all(is_muted(t, portfolio_state) for t in in_portfolio)
                and len(blocks) < 3)
        if not push:
            queue_digest(portfolio_state, ",".join(tks), f"📰 {', '.join(tks)}: {art['title'][:110]}")
            continue
        for t in in_portfolio:
            last_sym[t] = now.isoformat()
            pushed_syms.add(t)
        moves = []
        for t in in_portfolio:
            st = states.get(t) or {}
            if st.get("change_pct") is not None:
                moves.append(f"{t} {'+' if st['change_pct'] > 0 else ''}{_n(st['change_pct'], 1)} % hoy")
        link = f"\n[Leer noticia]({art['url']})" if art.get("url") else ""
        blocks.append(f"{icon} *{', '.join(in_portfolio)}* (en cartera) · noticia {tone}\n{art['title']}"
                      + (f"\n_{art['source']}_" if art.get("source") else "")
                      + (f"\nPrecio: {', '.join(moves)}" if moves else "") + link)
        alerts_log.append({
            "timestamp": now.isoformat(), "ticker": ",".join(in_portfolio), "name": "Noticia de impacto",
            "price": None, "change_pct": None, "pnl_pct": None, "triggers": [f"Noticia {tone}"],
            "recommendation": "—", "analysis": art["title"], "type": "urgent_news", "url": art.get("url", ""),
        })

    if blocks:
        text = ("🚨 *NOTICIA DE IMPACTO EN TU CARTERA*\n\n" + "\n\n".join(blocks)
                + "\n\n*Qué hacer:* comprueba si la noticia cambia el motivo por el que tienes la posición. "
                  "Si no lo cambia, no hace falta reaccionar al titular.")
        if len(pushed_syms) == 1:
            send_telegram_with_button(text, next(iter(pushed_syms)), analyze=True)
        else:
            send_telegram(text)
        print(f"[URGENT] Sent {len(blocks)} urgent news block(s)")
    if len(alerts_log) > MAX_ALERTS_LOG:
        alerts_log[:] = alerts_log[-MAX_ALERTS_LOG:]


def build_claude_prompt(data: dict, triggers: list[str], articles: list[dict], role: str) -> str:
    triggers_block = "\n".join(f"• {t}" for t in triggers)

    if articles:
        news_lines = []
        for a in articles:
            emoji = _sentiment_emoji(a["sentiment"])
            src = f" [{a['source']}]" if a["source"] else ""
            desc = f"\n  {a['description']}" if a["description"] else ""
            news_lines.append(f"{emoji}{src} {a['title']}{desc}")
        news_block = "\n".join(news_lines)
    else:
        news_block = "Sin noticias recientes disponibles."

    purchase_info = ""
    if data.get("purchase_price"):
        pc_label  = data.get("purchase_currency") or data.get("currency") or ""
        qty_label = data.get("currency") or ""
        pnl_str = f" ({data['pnl_pct']:+.1f}% P&L)" if data.get("pnl_pct") is not None else ""
        purchase_info = f"\n- Precio de compra: {data['purchase_price']:.2f} {pc_label}{pnl_str}"
        # Si hay conversión de divisa, mostrar también el precio actual convertido
        cip = data.get("current_in_purchase_currency")
        if pc_label and qty_label and pc_label != qty_label and cip is not None:
            purchase_info += (
                f"\n- Cotización actual: {data['current']:.2f} {qty_label}"
                f" → {cip:.2f} {pc_label} (convertido)"
            )

    return f"""Eres un analista financiero conciso. El usuario tiene {role} en {data['name']} ({data['ticker']}).

DATOS DE MERCADO HOY:
- Precio actual: {data['current']:.2f} {data.get('currency', '')}
- Cierre anterior: {data['prev_close']:.2f} {data.get('currency', '')}
- Variación: {data['change_pct']:+.2f}%{purchase_info}
- RSI: {data['rsi'] if data['rsi'] is not None else 'N/D'}

ALERTAS ACTIVADAS:
{triggers_block}

NOTICIAS RECIENTES (🟢 positivo | ⚪ neutral | 🔴 negativo):
{news_block}

Proporciona un análisis breve (máximo 3 oraciones) explicando el contexto de las alertas y termina con una recomendación clara: COMPRAR, VENDER o MANTENER, justificada en una frase.
Responde en español."""


def get_claude_analysis(data: dict, triggers: list[str], articles: list[dict], role: str) -> str:
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    message = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=350,
        messages=[{"role": "user", "content": build_claude_prompt(data, triggers, articles, role)}],
    )
    return message.content[0].text.strip()


def extract_recommendation(analysis: str | None) -> str:
    if not analysis:
        return "—"
    upper = analysis.upper()
    if "COMPRAR" in upper:
        return "COMPRAR"
    if "VENDER" in upper:
        return "VENDER"
    return "MANTENER"


def synthesize_signal(data: dict) -> str | None:
    """Combina RSI, MAs, volumen y extremos anuales en una orientación alcista/bajista."""
    bullish: list[str] = []
    bearish: list[str] = []

    current = data.get("current", 0)
    change  = data.get("change_pct", 0)
    rsi     = data.get("rsi")
    ma20    = data.get("ma20")
    ma50    = data.get("ma50")
    volume  = data.get("volume")
    avg_vol = data.get("avg_volume")
    w52h    = data.get("week52_high")
    w52l    = data.get("week52_low")

    # RSI
    if rsi is not None:
        if rsi <= 35:
            bullish.append(f"RSI en sobreventa ({rsi})")
        elif rsi >= 65:
            bearish.append(f"RSI en sobrecompra ({rsi})")

    # Precio vs MAs (tolerancia 0.1% para evitar ruido en zona plana)
    if current and ma20:
        if current > ma20 * 1.001:
            bullish.append(f"precio sobre MA20 ({ma20:.2f})")
        elif current < ma20 * 0.999:
            bearish.append(f"precio bajo MA20 ({ma20:.2f})")

    if current and ma50:
        if current > ma50 * 1.001:
            bullish.append(f"precio sobre MA50 ({ma50:.2f})")
        elif current < ma50 * 0.999:
            bearish.append(f"precio bajo MA50 ({ma50:.2f})")

    # Cruce MA20/MA50 — señal de tendencia de mayor peso
    if ma20 and ma50:
        if ma20 > ma50 * 1.002:
            bullish.append("MA20 por encima de MA50")
        elif ma20 < ma50 * 0.998:
            bearish.append("MA20 por debajo de MA50")

    # Volumen con dirección: amplifica el movimiento del día
    if volume and avg_vol and avg_vol > 0:
        ratio = volume / avg_vol
        if ratio >= 1.8:
            if change > 0:
                bullish.append(f"volumen {ratio:.1f}× la media acompañando subida")
            elif change < 0:
                bearish.append(f"volumen {ratio:.1f}× la media acompañando caída")

    # Extremos anuales + dirección del día
    if w52l and current:
        dist_l = ((current - w52l) / w52l) * 100
        if dist_l <= 5:
            if change >= 0:
                bullish.append(f"rebote en zona de mínimo anual ({w52l:.2f})")
            else:
                bearish.append(f"presión bajista cerca del mínimo anual ({w52l:.2f})")

    if w52h and current:
        dist_h = ((w52h - current) / w52h) * 100
        if dist_h <= 5:
            if change >= 0:
                bullish.append(f"posible ruptura del máximo anual ({w52h:.2f})")
            else:
                bearish.append(f"rechazo en zona del máximo anual ({w52h:.2f})")

    if not bullish and not bearish:
        return None

    nb, nd = len(bullish), len(bearish)
    if nb > nd:
        params = ", ".join(bullish[:3])
        return f"📈 La variación actual de {params} podría ser señal de posible subida o recuperación."
    elif nd > nb:
        params = ", ".join(bearish[:3])
        return f"📉 La variación actual de {params} podría ser señal de posible bajada o corrección."
    else:
        # Señales equilibradas — mostrar ambos lados
        params = " y ".join(bullish[:1] + bearish[:1])
        return f"⚖️ Señales mixtas — {params}. Sin orientación clara."


def evaluate_ema_swing_strategy(data: dict) -> dict:
    """Evalúa la estructura EMA20/EMA50 y devuelve un dict con trend, setup, score y riesgo."""
    current    = data.get("current")
    ema20      = data.get("ema20")
    ema50      = data.get("ema50")
    rsi        = data.get("rsi")
    volume     = data.get("volume")
    avg_volume = data.get("avg_volume")
    atr        = data.get("atr")

    if not current or not ema20 or not ema50:
        return {
            "trend": "SIN_DATOS",
            "setup": "SIN_DATOS",
            "score": 0,
            "risk": "No hay suficientes datos históricos.",
            "reason": "Faltan EMA20/EMA50.",
            "dist_ema20_pct": None,
            "dist_ema50_pct": None,
            "volume_ratio": None,
            "suggested_stop": None,
            "display_currency": data.get("purchase_currency") or data.get("currency"),
            "display_price": data.get("current_in_purchase_currency") or current,
            "display_ema20": None,
            "display_ema50": None,
            "display_atr": None,
        }

    dist_ema20    = ((current - ema20) / ema20) * 100
    dist_ema50    = ((current - ema50) / ema50) * 100
    volume_ratio  = volume / avg_volume if volume and avg_volume else None

    score   = 50
    reasons = []
    setup   = "NEUTRAL"
    trend   = "NEUTRAL"
    risk    = "Riesgo normal."

    # ── Tendencia ─────────────────────────────────────────────────────────────
    if ema20 > ema50 and current > ema50:
        trend = "ALCISTA"
        score += 20
        reasons.append("EMA20 por encima de EMA50")
    elif ema20 < ema50 and current < ema50:
        trend = "DEBIL"
        score -= 20
        reasons.append("EMA20 por debajo de EMA50")
    else:
        trend = "CONSOLIDANDO"
        reasons.append("Estructura mixta entre EMA20 y EMA50")

    # ── Setup ─────────────────────────────────────────────────────────────────
    if trend == "ALCISTA" and -2 <= dist_ema20 <= 3:
        setup  = "PULLBACK_EMA20"
        score += 15
        reasons.append("Precio cerca de EMA20 en tendencia alcista")
    elif trend == "ALCISTA" and dist_ema20 > 10:
        setup  = "EXTENDIDO"
        score -= 10
        risk   = f"Activo extendido: {dist_ema20:.1f}% sobre EMA20"
        reasons.append("Precio demasiado alejado de EMA20")
    elif ema20 > ema50 and abs(dist_ema50) < 3:
        setup  = "CRUCE_RECIENTE"
        score += 8
        reasons.append("Cruce o estructura reciente sobre EMA50")
    elif current < ema50:
        setup  = "PERDIDA_ESTRUCTURA"
        score -= 20
        risk   = "Precio por debajo de EMA50"
        reasons.append("Pérdida de estructura EMA50")

    # ── RSI ───────────────────────────────────────────────────────────────────
    if rsi is not None:
        if 45 <= rsi <= 65:
            score += 8
            reasons.append("RSI saludable para swing")
        elif rsi > 75:
            score -= 8
            reasons.append("RSI sobrecomprado")
        elif rsi < 35:
            score -= 8
            reasons.append("RSI débil o en sobreventa")

    # ── Volumen ───────────────────────────────────────────────────────────────
    if volume_ratio is not None:
        if volume_ratio >= 1.5 and current > ema20:
            score += 7
            reasons.append("Volumen superior a la media acompañando fortaleza")
        elif volume_ratio < 0.8 and setup == "PULLBACK_EMA20":
            score += 5
            reasons.append("Volumen decreciente durante pullback")

    score = max(0, min(100, round(score)))

    # Stop en divisa operativa (purchase_currency si existe)
    current_display  = data.get("current_in_purchase_currency") or current
    atr_display      = data.get("atr_in_purchase_currency") or atr
    suggested_stop   = round(current_display - 1.5 * atr_display, 2) if atr_display and current_display else None
    display_currency = data.get("purchase_currency") or data.get("currency")
    display_ema20    = data.get("ema20_in_purchase_currency") or ema20
    display_ema50    = data.get("ema50_in_purchase_currency") or ema50

    return {
        "trend": trend,
        "setup": setup,
        "score": score,
        "risk": risk,
        "reason": "; ".join(reasons),
        "dist_ema20_pct": round(dist_ema20, 2),
        "dist_ema50_pct": round(dist_ema50, 2),
        "volume_ratio": round(volume_ratio, 2) if volume_ratio is not None else None,
        "suggested_stop": suggested_stop,
        "display_currency": display_currency,
        "display_price": round(current_display, 4),
        "display_ema20": round(display_ema20, 4) if display_ema20 else None,
        "display_ema50": round(display_ema50, 4) if display_ema50 else None,
        "display_atr": round(atr_display, 4) if atr_display else None,
    }


def detect_ema_alerts(ticker: str, data: dict, portfolio_state: dict) -> list[dict]:
    """Detecta alertas inteligentes basadas en EMA20/EMA50 y Swing Score."""
    if not portfolio_state.get("ema_alerts", True):
        return []
    s = data.get("ema_swing") or {}
    if not s or s.get("trend") == "SIN_DATOS":
        return []

    current_setup  = s.get("setup")
    current_trend  = s.get("trend")
    current_score  = s.get("score") or 0
    dist_ema20     = s.get("dist_ema20_pct")
    volume_ratio   = s.get("volume_ratio")

    previous       = portfolio_state.get("ema_swing_last", {}).get(ticker, {})
    previous_score = previous.get("score")
    previous_setup = previous.get("setup")

    min_score     = portfolio_state.get("ema_alert_min_score",        70)
    extension_pct = portfolio_state.get("ema_alert_extension_pct",    10.0)
    improve_from  = portfolio_state.get("ema_alert_score_improve_from", 60)
    improve_to    = portfolio_state.get("ema_alert_score_improve_to",   75)
    drop_from     = portfolio_state.get("ema_alert_score_drop_from",    70)
    drop_to       = portfolio_state.get("ema_alert_score_drop_to",      45)

    alerts: list[dict] = []

    if (current_setup == "PULLBACK_EMA20" and current_trend == "ALCISTA"
            and current_score >= min_score and previous_setup != "PULLBACK_EMA20"):
        alerts.append({"type": "PULLBACK_EMA20", "title": "Pullback EMA20", "emoji": "📌",
                        "severity": "opportunity",
                        "message": "Precio cerca de EMA20 en tendencia alcista. Posible setup de continuación."})

    if (current_setup == "PERDIDA_ESTRUCTURA" and previous_setup != "PERDIDA_ESTRUCTURA"
            and current_score <= drop_to):
        msg = "Precio por debajo de EMA50. La estructura swing se debilita."
        if volume_ratio and volume_ratio >= 1.3:
            msg += f" Volumen relativo elevado: {volume_ratio:.1f}×."
        alerts.append({"type": "PERDIDA_ESTRUCTURA", "title": "Pérdida de estructura",
                        "emoji": "⚠️", "severity": "risk", "message": msg})

    if (current_setup == "EXTENDIDO" and current_trend == "ALCISTA"
            and dist_ema20 is not None and dist_ema20 >= extension_pct
            and previous_setup != "EXTENDIDO"):
        alerts.append({"type": "EXTENDIDO", "title": "Activo extendido", "emoji": "🔥",
                        "severity": "risk",
                        "message": f"Precio {dist_ema20:+.1f}% sobre EMA20. Aumenta el riesgo de entrada por FOMO."})

    if (current_setup == "CRUCE_RECIENTE" and current_score >= 60
            and previous_setup != "CRUCE_RECIENTE"):
        alerts.append({"type": "CRUCE_RECIENTE", "title": "Cruce EMA20/EMA50", "emoji": "🟡",
                        "severity": "watch",
                        "message": "Posible cambio de tendencia swing. Vigilar confirmación con precio y volumen."})

    if (previous_score is not None and previous_score < improve_from and current_score >= improve_to):
        alerts.append({"type": "SCORE_MEJORA", "title": "Mejora de setup", "emoji": "📈",
                        "severity": "opportunity",
                        "message": f"Swing Score sube de {previous_score} a {current_score}."})

    if (previous_score is not None and previous_score >= drop_from and current_score <= drop_to):
        alerts.append({"type": "SCORE_DETERIORO", "title": "Deterioro de setup", "emoji": "📉",
                        "severity": "risk",
                        "message": f"Swing Score cae de {previous_score} a {current_score}."})

    return alerts


def ema_alert_should_send(ticker: str, alert: dict, data: dict, portfolio_state: dict) -> bool:
    """Evita repetir la misma alerta EMA demasiado a menudo."""
    last = portfolio_state.get("last_ema_alerts", {}).get(ticker)
    if not last:
        return True

    now = datetime.now(timezone.utc)
    if last.get("alert_type") != alert.get("type"):
        return True

    realert_hours = portfolio_state.get("ema_alert_realert_hours", 12)
    last_time_raw = last.get("timestamp")
    if last_time_raw:
        try:
            last_time = datetime.fromisoformat(last_time_raw)
            if (now - last_time).total_seconds() / 3600 >= realert_hours:
                return True
        except ValueError:
            return True

    last_price    = last.get("price")
    current_price = data.get("current")
    realert_pct   = portfolio_state.get("ema_alert_realert_move_pct", 3.0)
    if last_price and current_price and last_price > 0:
        if abs((current_price - last_price) / last_price) * 100 >= realert_pct:
            return True

    return False


def format_ema_alert_message(data: dict, alert: dict) -> str:
    s = data.get("ema_swing") or {}
    ticker   = data.get("ticker", "")
    name     = data.get("name", "")
    display_currency = data.get("purchase_currency") or data.get("currency") or ""
    display_price    = data.get("current_in_purchase_currency") or data.get("current") or 0
    score     = s.get("score", 0)
    trend     = s.get("trend", "SIN_DATOS")
    setup     = s.get("setup", "SIN_DATOS")
    dist_ema20     = s.get("dist_ema20_pct")
    volume_ratio   = s.get("volume_ratio")
    suggested_stop = s.get("suggested_stop")

    dist_line = f"\nDistancia EMA20: {dist_ema20:+.1f}%" if dist_ema20 is not None else ""
    vol_line  = f"\nVolumen relativo: {volume_ratio:.1f}×" if volume_ratio is not None else ""
    stop_line = f"\nStop sugerido: {suggested_stop:.2f} {display_currency}" if suggested_stop is not None else ""

    return (
        f"{alert.get('emoji','📌')} *{ticker}* — {alert.get('title','Alerta EMA')}\n"
        f"{name}\n\n"
        f"Precio: {display_price:.2f} {display_currency} | {data.get('change_pct',0):+.2f}% hoy\n"
        f"Tendencia: {trend}\n"
        f"Setup: {setup}\n"
        f"Swing Score: {score}"
        f"{dist_line}{vol_line}{stop_line}\n\n"
        f"{alert.get('message','')}"
    )


def update_ema_swing_last(ticker: str, data: dict, portfolio_state: dict) -> None:
    """Guarda la última lectura EMA por ticker para comparar en la siguiente ejecución."""
    s = data.get("ema_swing") or {}
    portfolio_state.setdefault("ema_swing_last", {})[ticker] = {
        "timestamp":     datetime.now(timezone.utc).isoformat(),
        "price":         data.get("current"),
        "setup":         s.get("setup"),
        "trend":         s.get("trend"),
        "score":         s.get("score"),
        "dist_ema20_pct": s.get("dist_ema20_pct"),
        "dist_ema50_pct": s.get("dist_ema50_pct"),
    }


def merge_swing_history(
    swing_history: dict,
    ticker: str,
    data: dict,
    max_days: int = MAX_SWING_HISTORY_DAYS,
) -> None:
    """Fusiona el history actual del ticker con swing_history.json.

    Deduplica por date y conserva solo las últimas max_days sesiones.
    Los campos de la última vela se enriquecen con setup/score/atr/rsi del run actual.
    """
    history = data.get("history") or []
    if not history:
        return

    now = datetime.now(timezone.utc).isoformat()
    root = swing_history.setdefault("tickers", {})
    entry = root.setdefault(ticker, {
        "ticker":             ticker,
        "name":               data.get("name", ticker),
        "currency":           data.get("currency", ""),
        "last_seen_in_config": now,
        "last_updated":        now,
        "active":              True,
        "history":             [],
    })

    # Actualizar metadatos
    entry["ticker"]              = ticker
    entry["name"]                = data.get("name", entry.get("name", ticker))
    entry["currency"]            = data.get("currency", entry.get("currency", ""))
    entry["last_seen_in_config"] = now
    entry["last_updated"]        = now
    entry["active"]              = True
    if data.get("_td_fetched"):
        entry["td_fetched_date"] = data["_td_fetched"]

    # Índice existente por fecha
    existing_by_date: dict[str, dict] = {
        row["date"]: row
        for row in entry.get("history", [])
        if row.get("date")
    }

    # Vela más reciente del run actual para añadir indicadores del día
    last_date = history[-1].get("date") if history else None
    s = data.get("ema_swing") or {}

    for row in history:
        date = row.get("date")
        if not date:
            continue
        enriched = dict(row)
        if date == last_date:
            enriched["atr"]   = data.get("atr")
            enriched["rsi"]   = data.get("rsi")
            enriched["setup"] = s.get("setup")
            enriched["score"] = s.get("score")
        existing_by_date[date] = enriched

    merged = sorted(existing_by_date.values(), key=lambda r: r.get("date", ""))
    entry["history"] = merged[-max_days:]
    swing_history["last_update"] = now


def mark_inactive_swing_history_tickers(
    swing_history: dict,
    active_tickers: set[str],
) -> None:
    """Marca active=False en tickers que ya no están en portfolio/watchlist."""
    now = datetime.now(timezone.utc).isoformat()
    for ticker, entry in swing_history.get("tickers", {}).items():
        if ticker in active_tickers:
            entry["active"] = True
            entry["last_seen_in_config"] = now
        else:
            entry["active"] = False


def format_telegram_message(data: dict, triggers: list[str], analysis: str | None,
                            role: str, signal: str | None = None) -> str:
    arrow = "🔴" if data["change_pct"] < 0 else "🟢"
    sign = "+" if data["change_pct"] > 0 else ""
    tag = "📁 CARTERA" if role == "posición" else "👁 RADAR"

    pnl_line = ""
    if data.get("pnl_pct") is not None:
        pnl_sign = "+" if data["pnl_pct"] > 0 else ""
        pnl_line = f"\n💰 P&L: {pnl_sign}{data['pnl_pct']:.1f}%"
        if data.get("pnl_value") is not None:
            # pnl_value está en divisa de compra, no de cotización
            pc_label = data.get("purchase_currency") or data.get("currency") or ""
            pnl_line += f" ({pnl_sign}{data['pnl_value']:.0f} {pc_label})"

    ma_parts = []
    if data.get("ma20"): ma_parts.append(f"MA20 {data['ma20']:.2f}")
    if data.get("ma50"): ma_parts.append(f"MA50 {data['ma50']:.2f}")
    ma_line = f"\n📐 {' | '.join(ma_parts)}" if ma_parts else ""

    triggers_block = "\n".join(f"  • {t}" for t in triggers)
    analysis_block = f"\n\n📊 *Análisis:*\n{analysis}" if analysis else ""
    signal_block   = f"\n\n{signal}" if signal else ""

    return (
        f"{arrow} *{data['ticker']}* | {data['name']} | {sign}{data['change_pct']:.2f}% hoy\n"
        f"{tag} | Precio: {data['current']:.2f} {data['currency']}{pnl_line}{ma_line}\n\n"
        f"⚡ *Alertas:*\n{triggers_block}{analysis_block}{signal_block}"
    )


def send_telegram(text: str) -> bool:
    """Envía un mensaje Telegram con Markdown; reintenta como texto plano si el parse falla.
    Devuelve True si el mensaje se entregó, False en caso contrario (nunca lanza excepción).
    """
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
        if resp.ok:
            return True
        # Telegram rechaza el Markdown (400 "can't parse entities") → reintentar sin formato
        print(f"[WARN] Telegram Markdown failed ({resp.status_code}); retrying as plain text")
        resp2 = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=10,
        )
        if resp2.ok:
            return True
        print(f"[ERROR] Telegram plain text also failed: {resp2.status_code} {resp2.text[:200]}")
        return False
    except Exception as e:
        print(f"[ERROR] Telegram send failed: {e}")
        return False


def alert_keyboard(ticker: str, analyze: bool = True) -> list[list[dict]]:
    """Botones de una alerta: ficha en el dashboard, silenciar 24 h, ya actuado y (opcional) análisis Claude."""
    rows: list[list[dict]] = []
    first: list[dict] = []
    if DASHBOARD_URL.startswith("https://"):
        first.append({"text": "🧭 Ficha", "url": f"{DASHBOARD_URL.rstrip('/')}/#ficha={ticker}"})
    if analyze:
        first.append({"text": "🤖 Analizar", "callback_data": f"analyze:{ticker}"})
    if first:
        rows.append(first)
    rows.append([
        {"text": f"🔕 Silenciar {MUTE_HOURS} h", "callback_data": f"mute:{ticker}"},
        {"text": "✅ Ya actuado", "callback_data": f"done:{ticker}"},
    ])
    return rows


def send_telegram_with_button(text: str, ticker: str, analyze: bool = True) -> bool:
    """Envía un mensaje con botones inline (ficha, análisis Claude, silenciar, ya actuado).
    Reintenta sin Markdown si el parse falla. Devuelve True si se entregó.
    """
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
        "reply_markup": {"inline_keyboard": alert_keyboard(ticker, analyze)},
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        if resp.ok:
            return True
        print(f"[WARN] Telegram button Markdown failed ({resp.status_code}); retrying as plain text")
        payload_plain = {k: v for k, v in payload.items() if k != "parse_mode"}
        resp2 = requests.post(url, json=payload_plain, timeout=10)
        if resp2.ok:
            return True
        print(f"[ERROR] Telegram button plain also failed: {resp2.status_code} {resp2.text[:200]}")
        return False
    except Exception as e:
        print(f"[ERROR] Telegram button send failed: {e}")
        return False


def is_muted(ticker: str, portfolio_state: dict) -> bool:
    until = (portfolio_state.get("muted") or {}).get(ticker)
    if not until:
        return False
    try:
        return datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except Exception:
        return False


def _clear_buttons(cb: dict, note: str) -> None:
    """Quita los botones del mensaje pulsado y añade una nota al final del texto."""
    msg = cb.get("message") or {}
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageText",
            json={"chat_id": msg.get("chat", {}).get("id"), "message_id": msg.get("message_id"),
                  "text": (msg.get("text") or "")[:3900] + "\n\n" + note},
            timeout=10,
        )
    except Exception as e:
        print(f"[WARN] editMessageText failed: {e}")


def _answer_callback(callback_query_id: str, text: str = "") -> None:
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery",
            json={"callback_query_id": callback_query_id, "text": text, "show_alert": False},
            timeout=10,
        )
        result = r.json()
        if not result.get("ok"):
            # Expirado (>60s) — normal si el monitor tarda en ejecutarse; el análisis se sigue enviando
            print(f"[INFO] answerCallbackQuery expirado o fallido: {result.get('description', '')}")
    except Exception as e:
        print(f"[WARN] answerCallbackQuery exception: {e}")


def process_callback_queries(portfolio_state: dict, config: dict) -> None:
    """Al inicio de cada run, procesa peticiones de análisis pendientes del botón de Telegram."""
    offset = portfolio_state.get("last_update_id", 0)
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
            params={"offset": offset + 1, "timeout": 3},
            timeout=10,
        )
        updates = r.json().get("result", [])
    except Exception as e:
        print(f"[WARN] getUpdates failed: {e}")
        return

    print(f"[CALLBACK] {len(updates)} update(s) pendiente(s)")
    if not updates:
        return

    # Guardar el update_id más alto para no reprocesarlo en el siguiente run
    portfolio_state["last_update_id"] = max(u["update_id"] for u in updates)

    thresholds = config.get("thresholds", {})
    fx_cache: dict = {}

    for update in updates:
        cb = update.get("callback_query")
        if not cb:
            continue

        # Verificar que el botón fue pulsado en nuestro chat autorizado
        # (comparamos el chat del mensaje, no el user_id del pulsador)
        chat_id = str(cb.get("message", {}).get("chat", {}).get("id", ""))
        if chat_id != str(TELEGRAM_CHAT_ID):
            print(f"[WARN] Callback ignorado de chat no autorizado: {chat_id}")
            _answer_callback(cb["id"])
            continue

        cb_id   = cb["id"]
        cb_data = cb.get("data", "")
        if cb_data.startswith(("mute:", "done:")):
            action, tk = cb_data.split(":", 1)
            until = (datetime.now(timezone.utc) + timedelta(hours=MUTE_HOURS)).isoformat()
            portfolio_state.setdefault("muted", {})[tk] = until
            if action == "done":
                portfolio_state.setdefault("acted", {})[tk] = datetime.now(timezone.utc).isoformat()
                note = f"✅ Marcado como actuado · alertas de {tk} en pausa {MUTE_HOURS} h"
            else:
                note = f"🔕 Alertas de {tk} silenciadas {MUTE_HOURS} h"
            _answer_callback(cb_id, note)
            _clear_buttons(cb, note)
            print(f"[CALLBACK] {action} {tk} hasta {until}")
            continue
        if not cb_data.startswith("analyze:"):
            _answer_callback(cb_id)
            continue

        ticker = cb_data.split(":", 1)[1].upper()
        print(f"[CALLBACK] Análisis Claude solicitado para {ticker}")
        _answer_callback(cb_id, f"Analizando {ticker}… recibirás el resultado en breve ⏳")

        # Localizar config del ticker (cartera o radar)
        ticker_config = None
        role = "seguimiento"
        for item in config.get("portfolio", []):
            if isinstance(item, dict) and item.get("ticker", "").upper() == ticker:
                ticker_config = item
                role = "posición"
                break
        if ticker_config is None:
            wl = config.get("watchlist", [])
            if ticker in [w.upper() if isinstance(w, str) else w.get("ticker","").upper() for w in wl]:
                ticker_config = ticker
                role = "seguimiento"

        if ticker_config is None:
            send_telegram(f"⚠️ *{ticker}* no está en la configuración actual.")
            continue

        try:
            # Obtener datos actuales
            print(f"[CALLBACK] Obteniendo datos de mercado para {ticker}…")
            data = get_ticker_data(ticker_config, thresholds, fx_cache)
            if data is None:
                send_telegram(f"⚠️ No se pudieron obtener datos de *{ticker}*.")
                continue

            # Calcular RSI, MAs, EMAs y ATR (reutiliza closes si ya están en data)
            enrich_with_technical_indicators(data)
            data["ema_swing"] = evaluate_ema_swing_strategy(data)
            data["triggers"]  = evaluate_triggers(data, thresholds)
            print(f"[CALLBACK] RSI={data['rsi']} MA20={data['ma20']} MA50={data['ma50']} "
                  f"EMA20={data['ema20']} EMA50={data['ema50']} score={( data['ema_swing'] or {}).get('score')}")

            # Noticias
            print(f"[CALLBACK] Obteniendo noticias para {ticker}…")
            articles = get_news_marketaux(ticker, data["name"])
            print(f"[CALLBACK] {len(articles)} artículo(s) encontrado(s)")

            # Misma lectura que las alertas + contexto de Claude (sin recomendaciones contradictorias)
            plan = (PLANS.get("plans") or {}).get(ticker)
            regime = (portfolio_state.get("market_regime") or {}).get("overall")
            verdict = assess(data, role, plan, regime, config.get("ema_alert_min_score", 70),
                             ((portfolio_state.get("verdicts") or {}).get(ticker) or {}).get("code"))
            print(f"[CALLBACK] Lectura {verdict['code']}; llamando a Claude para {ticker}…")
            analysis = _claude_context(data, verdict, articles, role)
            msg = format_signal_message(data, role, verdict, "Análisis solicitado desde Telegram.", analysis)
            send_telegram(msg)
            print(f"[SENT] On-demand Claude analysis for {ticker}")

        except Exception as e:
            err = f"[ERROR] Callback {ticker}: {e}"
            print(err)
            try:
                send_telegram(f"⚠️ Error generando análisis de *{ticker}*: {e}")
            except Exception:
                pass


def _trigger_type(trigger: str) -> str:
    """Extrae el tipo de trigger ignorando los valores numéricos concretos.
    Así "Subida del 3.12%" y "Subida del 3.18%" son el mismo trigger."""
    t = trigger.lower()
    if "subida" in t:       return "price_up"
    if "caída" in t:        return "price_down"
    if "volumen" in t:      return "volume_spike"
    if "sobrecompra" in t:  return "rsi_overbought"
    if "sobreventa" in t:   return "rsi_oversold"
    if "máximo de 52" in t: return "near_52w_high"
    if "mínimo de 52" in t: return "near_52w_low"
    if "beneficio" in t:    return "profit_alert"
    if "stop loss" in t:    return "stop_loss"
    return t


def triggers_changed(ticker: str, current_triggers: list[str], current_price: float,
                     portfolio_state: dict, thresholds: dict) -> bool:
    """Re-alerta si:
    - Cambia el TIPO de trigger.
    - Han pasado >= 6 horas con el mismo trigger activo.
    - El precio se ha movido >= realert_change_pct% desde la última alerta.
    """
    last = portfolio_state.get("last_alerts", {}).get(ticker, {})
    if not last:
        return True

    current_types = {_trigger_type(t) for t in current_triggers}
    last_types    = {_trigger_type(t) for t in last.get("triggers", [])}
    if current_types != last_types:
        return True

    last_time   = datetime.fromisoformat(last["timestamp"])
    hours_since = (datetime.now(timezone.utc) - last_time).total_seconds() / 3600
    if hours_since >= 6:
        return True

    last_price   = last.get("price")
    realert_pct  = thresholds.get("realert_change_pct", 2.0)
    if last_price and last_price > 0 and realert_pct > 0:
        move = abs((current_price - last_price) / last_price) * 100
        if move >= realert_pct:
            return True

    return False


def check_news(ticker: str, name: str, portfolio_state: dict, use_claude: bool,
               articles: list[dict] | None = None) -> str | None:
    """Evalúa noticias nuevas para un ticker."""
    if articles is None:
        articles = get_news_marketaux(ticker, name)
    if not articles:
        return None

    seen = portfolio_state.setdefault("seen_headlines", {})
    seen_hashes = set(seen.get(ticker, []))
    new_articles = [a for a in articles if _headline_hash(a["title"]) not in seen_hashes]

    all_hashes = list(seen_hashes | {_headline_hash(a["title"]) for a in articles})
    seen[ticker] = all_hashes[-50:]

    if not new_articles:
        return None

    if use_claude:
        articles_block = "\n\n".join(
            f"{i+1}. {_sentiment_emoji(a['sentiment'])} [{a['source']}] {a['title']}"
            + (f"\n   {a['description']}" if a["description"] else "")
            for i, a in enumerate(new_articles)
        )
        prompt = f"""Eres un analista financiero especializado en bolsa. Evalúa estas noticias nuevas sobre {name} ({ticker}).

NOTICIAS (🟢 positivo | ⚪ neutral | 🔴 negativo según fuente financiera):
{articles_block}

CRITERIOS para considerar una noticia RELEVANTE para un inversor:
- Afecta directamente a resultados financieros, ingresos o beneficios
- Cambio en liderazgo ejecutivo (CEO, CFO, etc.)
- Fusiones, adquisiciones, desinversiones o restructuraciones
- Problemas regulatorios, legales o sanciones importantes
- Lanzamiento de producto o servicio con impacto significativo en ingresos
- Cambio en guidance o previsiones de la empresa

NO son relevantes: artículos de opinión genéricos, listas ("mejores acciones para..."), noticias de sector sin mención directa.

Si alguna noticia cumple los criterios, responde con un resumen concreto en 2-3 frases de por qué importa para el inversor.
Si ninguna es relevante, responde ÚNICAMENTE: NO_RELEVANTE
Responde en español."""
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(
            model="claude-sonnet-4-6", max_tokens=250,
            messages=[{"role": "user", "content": prompt}],
        )
        assessment = msg.content[0].text.strip()
        return None if "NO_RELEVANTE" in assessment.upper() else assessment

    significant = []
    for a in new_articles:
        if abs(a["sentiment"]) >= 0.25:
            emoji = _sentiment_emoji(a["sentiment"])
            line = f"{emoji} *{a['title']}*"
            if a["source"]:
                line += f"\n_{a['source']}_"
            if a["description"]:
                line += f"\n{a['description']}"
            if a["url"]:
                line += f"\n[Leer →]({a['url']})"
            significant.append(line)

    return "\n\n".join(significant) if significant else None


def note_fetch_failure(ticker_config, portfolio_state: dict) -> None:
    """Avisa por Telegram (máx. 1 vez al día por valor) si una posición de la cartera
    no se puede descargar en 2 ejecuciones seguidas: suele ser un ticker mal escrito."""
    sym = ticker_config if isinstance(ticker_config, str) else ticker_config.get("ticker", "?")
    failures = portfolio_state.setdefault("fetch_failures", {})
    entry = failures.setdefault(sym, {"count": 0, "last_alert": None})
    entry["count"] += 1
    now = datetime.now(timezone.utc)
    last = entry.get("last_alert")
    due = last is None or (now - datetime.fromisoformat(last)).total_seconds() > 24 * 3600
    if entry["count"] >= 2 and due:
        hint = ("Los ETF europeos necesitan sufijo de bolsa (por ejemplo .MI, .DE, .PA o .AS)."
                if "." not in sym else "Comprueba que el ticker existe en Yahoo Finance.")
        msg = (f"⚠️ *Sin precio para {sym}* (posición de cartera)\n"
               f"No se puede descargar su cotización desde hace {entry['count']} ejecuciones.\n{hint}")
        if send_telegram(msg):
            entry["last_alert"] = now.isoformat()


def process_ticker(ticker_config, thresholds: dict, role: str, portfolio_state: dict,
                   alerts_log: list, fx_cache: dict,
                   swing_history: dict | None = None) -> None:
    data = get_ticker_data(ticker_config, thresholds, fx_cache)
    if data is None:
        if role == "posición":
            note_fetch_failure(ticker_config, portfolio_state)
        return
    portfolio_state.get("fetch_failures", {}).pop(data["ticker"], None)

    enrich_with_technical_indicators(data, swing_history)
    data["ema_swing"] = evaluate_ema_swing_strategy(data)
    data["triggers"]  = evaluate_triggers(data, thresholds)

    # Persistir historial de velas en swing_history.json
    if swing_history is not None:
        merge_swing_history(swing_history, data["ticker"], data)

    ticker = data["ticker"]
    print(f"[INFO] {ticker}: {data['change_pct']:+.2f}%, RSI={data['rsi']}, "
          f"EMA20={data['ema20']}, score={( data['ema_swing'] or {}).get('score')}, "
          f"triggers={len(data['triggers'])}")

    state_entry = {k: v for k, v in data.items() if k not in ("triggers", "_closes", "_highs", "_lows", "_rows", "_quote", "_td_fetched")}
    state_entry["role"] = "portfolio" if role == "posición" else "watchlist"
    portfolio_state["tickers"][ticker] = state_entry
    use_claude = portfolio_state.get("use_claude", False)

    # ── Señal clara (sustituye a las antiguas alertas de precio y EMA) ──────
    signal_alerts(ticker, data, role, thresholds, portfolio_state, alerts_log)

    # ── Alertas de noticias sin alerta de precio activa ──────────────────────
    if not portfolio_state.get("news_alerts", True):
        update_ema_swing_last(ticker, data, portfolio_state)
        return

    lookback = portfolio_state.get("news_lookback_hours", NEWS_LOOKBACK_HOURS)
    news_articles = get_news_marketaux(ticker, data["name"], lookback_hours=lookback)
    news_assessment = check_news(ticker, data["name"], portfolio_state, use_claude, articles=news_articles)

    if news_assessment:
        tag = "📁 CARTERA" if role == "posición" else "👁 RADAR"
        first_url = next((a["url"] for a in news_articles if a.get("url")), "")
        url_line = f"\n[Ver noticia →]({first_url})" if first_url else ""
        sent_line = _sentiment_line(news_articles)
        msg = f"📰 *{ticker}* — {data['name']}\n{tag}\n{sent_line}\n\n{news_assessment}{url_line}"
        send_telegram(msg)
        alerts_log.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "ticker": ticker,
            "name": data["name"],
            "price": data["current"],
            "change_pct": data["change_pct"],
            "pnl_pct": data.get("pnl_pct"),
            "triggers": ["Noticias relevantes"],
            "recommendation": "—",
            "analysis": news_assessment,
            "type": "news",
        })

        if len(alerts_log) > MAX_ALERTS_LOG:
            alerts_log[:] = alerts_log[-MAX_ALERTS_LOG:]

        print(f"[SENT] News alert for {ticker}")

    update_ema_swing_last(ticker, data, portfolio_state)


def fetch_global_news(lookback_hours: int = 10, limit: int = 25) -> list[dict]:
    """Obtiene noticias financieras globales de Marketaux sin filtro de ticker."""
    if not MARKETAUX_API_KEY:
        return []

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M")

    try:
        r = requests.get(MARKETAUX_BASE, params={
            "api_token":      MARKETAUX_API_KEY,
            "filter_entities": "true",
            "language":       "en",
            "published_after": cutoff,
            "sort":           "relevance_score",
            "limit":          limit,
        }, timeout=15)
        raw = r.json().get("data", [])
    except Exception as e:
        print(f"[WARN] fetch_global_news failed: {e}")
        return []

    articles = []
    for a in raw:
        entities = a.get("entities", [])
        scores = [float(e.get("sentiment_score", 0)) for e in entities]
        sentiment = round(sum(scores) / len(scores), 3) if scores else 0.0
        category = next((e.get("type", "") for e in entities if e.get("type")), "")

        articles.append({
            "title":        a.get("title", ""),
            "description":  (a.get("description") or "")[:250],
            "url":          a.get("url", ""),
            "source":       _parse_source(a.get("source")),
            "published_at": a.get("published_at", ""),
            "sentiment":    sentiment,
            "category":     category,
        })

    return articles

def send_daily_briefing() -> None:
    """Envía el resumen diario de mercados por Telegram."""
    now_utc  = datetime.now(timezone.utc)
    hour_utc = now_utc.hour

    lookback = 14 if hour_utc < 12 else 8
    session_emoji = "🌅" if hour_utc < 12 else "🌆"
    session_label = "Apertura" if hour_utc < 12 else "Cierre europeo"

    print(f"[BRIEFING] Fetching global news (last {lookback}h)…")
    articles = fetch_global_news(lookback_hours=lookback)
    if not articles:
        print("[BRIEFING] No articles — aborting.")
        return

    scores = [a["sentiment"] for a in articles if a["sentiment"] != 0]
    global_score = round(sum(scores) / len(scores), 3) if scores else 0.0
    global_emoji = _sentiment_emoji(global_score)
    global_label = "Positivo" if global_score >= 0.25 else "Negativo" if global_score <= -0.25 else "Neutral"

    articles_block = "\n\n".join(
        f"{i+1}. [{a['source']}] {a['title']}"
        + (f"\n   {a['description']}" if a["description"] else "")
        for i, a in enumerate(articles)
    )

    prompt = f"""Eres un analista financiero de mercados globales. Analiza estas noticias financieras publicadas en las últimas {lookback} horas.

NOTICIAS ({len(articles)} artículos):
{articles_block}

Tu tarea:
1. Selecciona las 5-7 noticias más relevantes para inversores en bolsa.
2. Para cada una, escribe en UNA frase el posible impacto en mercados.
3. Termina con un bloque "ANÁLISIS" de 3 frases: sentimiento general, sectores/mercados a vigilar hoy, y principal riesgo o catalizador.

Responde con este formato exacto:
NOTICIAS CLAVE:
• [emoji] Resumen de noticia e impacto
• ...

ANÁLISIS:
Texto del análisis.

Responde en español. Sé directo y concreto."""

    print("[BRIEFING] Calling Claude for market summary…")
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=700,
        messages=[{"role": "user", "content": prompt}],
    )
    summary = msg.content[0].text.strip()

    date_str = now_utc.strftime("%d/%m/%Y %H:%M UTC")
    text = (
        f"{session_emoji} *RESUMEN DE MERCADOS — {session_label}*\n"
        f"_{date_str}_\n"
        f"📊 Sentimiento global: {global_emoji} *{global_label}* ({global_score:+.2f})\n\n"
        f"{summary}"
    )
    send_telegram(text)
    print(f"[BRIEFING] Sent. Articles analyzed: {len(articles)}")


def _to_eur(amount: float, currency: str | None, fx_cache: dict) -> float | None:
    """Convierte un importe a EUR usando la caché de divisas (consulta una vez por divisa)."""
    if not currency or currency == "EUR":
        return amount
    pair = f"{currency}/EUR"
    if pair not in fx_cache:
        time.sleep(8)
        fx_cache[pair] = get_fx_rate(currency, "EUR")
    rate = fx_cache.get(pair)
    return amount * rate if rate else None


def update_portfolio_history(history: dict, portfolio_state: dict, fx_cache: dict) -> None:
    """Guarda/actualiza la foto de hoy (fecha de Madrid): valor y coste de la cartera en EUR.

    Se sobrescribe la entrada del día en cada ejecución, de modo que la última del día
    queda como valor de cierre. Si falta algún precio, la posición se omite y se anota.
    """
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/Madrid")).strftime("%Y-%m-%d")

    positions: dict = {}
    total_value = 0.0
    total_cost = 0.0
    missing: list[str] = []
    for ticker, t in (portfolio_state.get("tickers") or {}).items():
        if t.get("role") != "portfolio" or not t.get("shares"):
            continue
        pc = t.get("purchase_currency") or t.get("currency")
        price = t.get("current_in_purchase_currency") or t.get("current")
        cost_unit = t.get("purchase_price")
        value = _to_eur(price * t["shares"], pc, fx_cache) if price else None
        cost = _to_eur(cost_unit * t["shares"], pc, fx_cache) if cost_unit else None
        if value is None:
            missing.append(ticker)
            continue
        positions[ticker] = {"value": round(value, 2), "cost": round(cost, 2) if cost is not None else None}
        total_value += value
        total_cost += cost or 0.0

    if not positions:
        return

    entry = {
        "date": today,
        "value_eur": round(total_value, 2),
        "cost_eur": round(total_cost, 2),
        "positions": positions,
        "missing": missing,
    }
    days = history.setdefault("days", [])
    if days and days[-1].get("date") == today:
        days[-1] = entry
    else:
        days.append(entry)
    if len(days) > MAX_PORTFOLIO_HISTORY_DAYS:
        del days[:-MAX_PORTFOLIO_HISTORY_DAYS]
    history["version"] = 1
    history["last_update"] = datetime.now(timezone.utc).isoformat()


# ══════════════════════════════════════════════════════════════════════════════
#  Ayuda a la decisión: planes por posición, semáforo de mercado y backtest
# ══════════════════════════════════════════════════════════════════════════════

def _plan_price(entry: dict) -> float | None:
    """Precio en la misma divisa que el plan (la de la ficha: divisa de compra si existe)."""
    s = entry.get("ema_swing") or {}
    return s.get("display_price") or entry.get("current_in_purchase_currency") or entry.get("current")


def check_plans(plans: dict, portfolio_state: dict, alerts_log: list) -> None:
    """Vigila stop, objetivo y fecha de revisión de cada plan. Un aviso por tipo y día;
    el de stop/objetivo se rearma cuando el precio vuelve al otro lado del nivel."""
    plan_map = (plans or {}).get("plans") or {}
    if not plan_map:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    st = portfolio_state.setdefault("plan_alerts", {})
    for ticker, plan in plan_map.items():
        entry = (portfolio_state.get("tickers") or {}).get(ticker)
        if not entry or entry.get("role") != "portfolio":
            continue
        price = _plan_price(entry)
        if not price:
            continue
        cur = plan.get("currency") or ""
        mem = st.setdefault(ticker, {})
        stop, target = plan.get("stop"), plan.get("target")
        atr = (entry.get("ema_swing") or {}).get("display_atr")
        msgs = []

        if stop:
            if price <= stop:
                if not mem.get("stop_hit"):
                    msgs.append(("plan_stop", f"🔴 *SALIR SEGÚN TU PLAN* · *{ticker}*\n{entry.get('name', '')}\n\n"
                                              f"El precio ({_n(price)} {cur}) ha tocado tu stop ({_n(stop)} {cur}). Resultado: {_n(entry.get('pnl_pct') or 0, 1)} %.\n"
                                              f"*Qué hacer:* tu plan era vender aquí. Si decides mantener, fija un stop nuevo hoy mismo."))
                    mem["stop_hit"] = today
            else:
                mem.pop("stop_hit", None)
                near = atr and price - stop <= 0.5 * atr
                if near and mem.get("stop_near") != today:
                    msgs.append(("plan_near", f"🟠 *CERCA DE TU STOP* · *{ticker}*\n{entry.get('name', '')}\n\n"
                                              f"Precio {_n(price)} {cur}, a solo {_n((price - stop) / price * 100, 1)} % de tu stop ({_n(stop)} {cur}).\n"
                                              f"*Qué hacer:* nada por ahora; ten preparada la orden si lo pierde."))
                    mem["stop_near"] = today
        if target:
            if price >= target:
                if not mem.get("target_hit"):
                    msgs.append(("plan_target", f"🎯 *OBJETIVO ALCANZADO* · *{ticker}*\n{entry.get('name', '')}\n\n"
                                                f"Precio {_n(price)} {cur} (objetivo {_n(target)} {cur}). Resultado: +{_n(entry.get('pnl_pct') or 0, 1)} %.\n"
                                                f"*Qué hacer:* recoge beneficio (todo o parte) o, si la tendencia sigue fuerte, sube el stop para no devolverlo."))
                    mem["target_hit"] = today
            else:
                mem.pop("target_hit", None)
        rd = plan.get("review_date")
        if rd and today >= rd and not mem.get("review_sent"):
            pnl = entry.get("pnl_pct") or 0
            msgs.append(("plan_review", f"⏳ *TOCA REVISAR* · *{ticker}*\n{entry.get('name', '')}\n\n"
                                        f"Has llegado a tu fecha de revisión ({rd}). Resultado: {_n(pnl, 1)} %.\n"
                                        + (f"Tu motivo: {plan.get('note')}\n" if plan.get("note") else "")
                                        + "*Qué hacer:* si la idea ya no se cumple o no ha avanzado, valora cerrar y usar el dinero en otra cosa."))
            mem["review_sent"] = today

        for kind, text in msgs:
            if kind == "plan_near":                       # informativo: va al resumen del día
                queue_digest(portfolio_state, ticker, f"🟠 {ticker}: cerca de tu stop ({_n(stop)} {cur})")
                continue
            if is_muted(ticker, portfolio_state) and kind == "plan_review":
                continue
            if send_telegram_with_button(text, ticker, analyze=False):
                alerts_log.append({
                    "timestamp": datetime.now(timezone.utc).isoformat(), "ticker": ticker, "name": entry.get("name", ticker),
                    "role": "portfolio", "price": entry.get("current"), "display_price": price, "display_currency": cur,
                    "change_pct": entry.get("change_pct"), "pnl_pct": entry.get("pnl_pct"),
                    "triggers": [text.split("\n")[0].replace("*", "")], "recommendation": "—",
                    "analysis": text.replace("*", ""), "type": kind,
                })
                print(f"[SENT] {kind} {ticker}")
    if len(alerts_log) > MAX_ALERTS_LOG:
        alerts_log[:] = alerts_log[-MAX_ALERTS_LOG:]
    # limpiar memoria de planes borrados
    for t in list(st):
        if t not in plan_map:
            st.pop(t)


def _index_status(closes: list[float]) -> tuple[str, str]:
    price = closes[-1]
    ma50, ma200 = calculate_ma(closes, 50), calculate_ma(closes, 200)
    if not ma50 or not ma200:
        return "ambar", "Datos insuficientes"
    d50, d200 = (price / ma50 - 1) * 100, (price / ma200 - 1) * 100
    if price > ma50 and price > ma200:
        status = "verde"
    elif price < ma50 and price < ma200:
        status = "rojo"
    else:
        status = "ambar"
    return status, f"{d50:+.1f} % vs MA50 · {d200:+.1f} % vs MA200"


def compute_market_regime() -> dict | None:
    items = []
    for sym, label in REGIME_INDICES:
        try:
            closes = fetch_yahoo(sym)["closes"]
            status, text = _index_status(closes)
            items.append({"symbol": sym, "label": label, "status": status, "text": text})
        except Exception as e:
            print(f"[WARN] regime {sym}: {e}")
    try:
        vix = fetch_yahoo("^VIX")["current"]
        vs = "verde" if vix < 20 else "ambar" if vix <= 28 else "rojo"
        items.append({"symbol": "^VIX", "label": "VIX (miedo)", "status": vs,
                      "text": f"{vix:.1f} · " + ("calma" if vs == "verde" else "tensión" if vs == "ambar" else "pánico")})
    except Exception as e:
        print(f"[WARN] regime VIX: {e}")
    if not items:
        return None
    reds = sum(i["status"] == "rojo" for i in items)
    greens = sum(i["status"] == "verde" for i in items)
    vix_red = any(i["symbol"] == "^VIX" and i["status"] == "rojo" for i in items)
    overall = "rojo" if vix_red or reds >= 2 else "verde" if greens == len(items) or (greens >= len(items) - 1 and reds == 0) else "ambar"
    return {"overall": overall, "items": items, "updated": datetime.now(timezone.utc).isoformat()}


def update_market_regime(portfolio_state: dict, prev_state: dict) -> None:
    prev = prev_state.get("market_regime") or {}
    portfolio_state["market_regime"] = prev
    try:
        if prev.get("updated"):
            age = datetime.now(timezone.utc) - datetime.fromisoformat(prev["updated"])
            if age < timedelta(minutes=REGIME_REFRESH_MINUTES):
                return
    except Exception:
        pass
    reg = compute_market_regime()
    if not reg:
        return
    old = prev.get("overall")
    new = reg["overall"]
    # El cambio de color solo se confirma si se repite en dos cálculos seguidos (≈ 1 hora)
    if old and new != old:
        if prev.get("pending") == new:
            pass                                  # confirmado: se aplica abajo
        else:
            reg["pending"], reg["overall"] = new, old
            portfolio_state["market_regime"] = reg
            print(f"[REGIME] posible cambio {old} → {new}; pendiente de confirmar")
            return
    portfolio_state["market_regime"] = reg
    print(f"[REGIME] {reg['overall']} · " + " | ".join(f"{i['label']} {i['status']}" for i in reg["items"]))
    if old and old != new:
        names = {"verde": "🟢 FAVORABLE", "ambar": "🟡 MIXTO", "rojo": "🔴 DESFAVORABLE"}
        if "rojo" in (old, new):
            lines = "\n".join(f"• {i['label']}: {i['text']}" for i in reg["items"])
            meaning = ("La mayoría de índices están por debajo de sus medias o hay miedo alto (VIX). "
                       "*Qué hacer:* sé más selectivo con las compras, reduce tamaño y revisa los stops de tu cartera."
                       if new == "rojo" else
                       "El mercado sale de la fase desfavorable. *Qué hacer:* las señales de entrada vuelven a ser más fiables; sin prisas.")
            send_telegram(f"🚦 *MERCADO {names[new]}* (antes {names[old].lower()})\n\n{meaning}\n\n{lines}")
        else:
            queue_digest(portfolio_state, "MERCADO", f"🚦 Mercado: {names[old].lower()} → *{names[new].lower()}*")


BACKTEST_HORIZONS = (5, 10, 20)
BACKTEST_LABELS = {
    "PULLBACK_EMA20": "Pullback a EMA20 (tendencia alcista)",
    "CRUCE_RECIENTE": "Cruce / estructura reciente sobre EMA50",
    "EXTENDIDO": "Extendido (>10 % sobre EMA20)",
    "PERDIDA_ESTRUCTURA": "Pérdida de estructura (bajo EMA50)",
    "SCORE70": "Swing score ≥ 70",
    "CROSS_UP": "Cruce alcista EMA20 > EMA50 (día del cruce)",
}


def _group_stats(fwd: list[dict]) -> dict:
    out = {"n": len(fwd)}
    for h in BACKTEST_HORIZONS:
        vals = [f[h] for f in fwd if f.get(h) is not None]
        if len(vals) >= 5:
            out[f"h{h}"] = {"hit": round(sum(v > 0 for v in vals) / len(vals) * 100, 1),
                            "avg": round(sum(vals) / len(vals), 2), "n": len(vals)}
    return out


def compute_signal_stats(swing_history: dict) -> dict:
    """Backtest sencillo de las señales EMA sobre el histórico guardado: para cada día y valor se
    reconstruye el setup con la misma lógica que las alertas y se mide la rentabilidad a 5/10/20 sesiones."""
    groups: dict[str, list] = {k: [] for k in BACKTEST_LABELS}
    baseline: list[dict] = []
    n_tickers, max_days = 0, 0
    for ticker, entry in (swing_history.get("tickers") or {}).items():
        rows = [r for r in entry.get("history") or [] if r.get("close")]
        if len(rows) < 80:
            continue
        n_tickers += 1
        max_days = max(max_days, len(rows))
        closes = [r["close"] for r in rows]
        vols = [r.get("volume") or 0 for r in rows]
        e20, e50 = calculate_ema_series(closes, 20), calculate_ema_series(closes, 50)
        for i in range(60, len(rows)):
            if e20[i] is None or e50[i] is None:
                continue
            fwd = {h: ((closes[i + h] / closes[i] - 1) * 100 if i + h < len(rows) else None) for h in BACKTEST_HORIZONS}
            if all(v is None for v in fwd.values()):
                continue
            avg_vol = sum(vols[max(0, i - 30):i]) / max(1, min(30, i)) if i else 0
            ev = evaluate_ema_swing_strategy({
                "current": closes[i], "ema20": e20[i], "ema50": e50[i],
                "rsi": calculate_rsi(closes[: i + 1]), "volume": vols[i], "avg_volume": avg_vol or None,
            })
            baseline.append(fwd)
            if ev["setup"] in groups:
                groups[ev["setup"]].append(fwd)
            if ev["score"] >= 70:
                groups["SCORE70"].append(fwd)
            if e20[i - 1] is not None and e50[i - 1] is not None and e20[i - 1] <= e50[i - 1] and e20[i] > e50[i]:
                groups["CROSS_UP"].append(fwd)
    return {
        "version": 1, "updated": datetime.now(timezone.utc).isoformat(), "tickers": n_tickers, "days": max_days,
        "groups": [{"key": k, "label": BACKTEST_LABELS[k], **_group_stats(v)} for k, v in groups.items() if v],
        "baseline": _group_stats(baseline),
    }


def update_signal_stats(swing_history: dict) -> None:
    """Una vez al día (el cálculo no gasta llamadas a APIs: usa swing_history.json)."""
    prev = load_json(SIGNAL_STATS_FILE, {})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if str(prev.get("updated", ""))[:10] == today:
        return
    stats = compute_signal_stats(swing_history)
    save_json(SIGNAL_STATS_FILE, stats)
    print(f"[BACKTEST] {stats['tickers']} valores · " + " | ".join(f"{g['key']} n={g['n']}" for g in stats["groups"]))



# ══════════════════════════════════════════════════════════════════════════════
#  Señales claras: una lectura por valor, pocos avisos inmediatos y resumen diario
# ══════════════════════════════════════════════════════════════════════════════
MADRID = ZoneInfo("Europe/Madrid")
DIGEST_HOUR_MADRID = 22          # primer run a partir de esta hora envía el resumen del día
MAX_PUSHES_PER_TICKER_DAY = 2    # tope de avisos inmediatos por valor y día (sin contar planes)
ENTRY_REALERT_HOURS = 72         # no repetir «posible entrada» del mismo valor antes de 3 días
PLANS: dict = {}                 # plans.json, cargado en main()
SIGNAL_STATS: dict = {}          # signal_stats.json, cargado en main()

VERDICT_LEVEL = {"MANTENER": 0, "ENTRADA": 0, "ENTRADA_CAUTA": 1, "VIGILAR": 1, "PROTEGER": 1,
                 "NO_PERSEGUIR": 1, "ESPERAR": 1, "EVITAR": 1, "REVISAR": 2}


def _n(x, d: int = 2) -> str:
    """Número en formato español: 1.234,56"""
    if x is None:
        return "—"
    return f"{x:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _cur_symbol(c: str | None) -> str:
    return {"EUR": "€", "USD": "$", "GBP": "£", "GBp": "p"}.get(c or "", c or "")


def _atr_pct(data: dict) -> float | None:
    atr, cur = data.get("atr"), data.get("current")
    return atr / cur * 100 if atr and cur else None


def _backtest_line(keys: tuple[str, ...]) -> str:
    """Fiabilidad histórica de la señal con tus valores (signal_stats.json), si hay datos."""
    groups = {g["key"]: g for g in (SIGNAL_STATS.get("groups") or [])}
    base = (SIGNAL_STATS.get("baseline") or {}).get("h10")
    for k in keys:
        g = (groups.get(k) or {}).get("h10")
        if g and base and g.get("n", 0) >= 20:
            better = g["hit"] - base["hit"]
            tag = "mejor que" if better >= 3 else "peor que" if better <= -3 else "similar a"
            return (f"Fiabilidad histórica: tras esta señal el precio estaba más alto 10 sesiones después "
                    f"el {_n(g['hit'], 0)} % de las veces ({tag} un día cualquiera: {_n(base['hit'], 0)} %).")
    return ""


def assess(data: dict, role: str, plan: dict | None, regime: str | None, min_score: int = 70,
           sticky: str | None = None) -> dict:
    """Lectura única y clara de un valor. Devuelve code, icon, verdict, reason, action."""
    s = data.get("ema_swing") or {}
    trend, setup, score = s.get("trend"), s.get("setup"), s.get("score") or 0
    cur = _cur_symbol(s.get("display_currency") or data.get("currency"))
    price = s.get("display_price") or data.get("current")
    ema20, ema50 = s.get("display_ema20"), s.get("display_ema50")
    d20 = s.get("dist_ema20_pct")
    rsi, pnl = data.get("rsi"), data.get("pnl_pct")
    held = role == "posición"
    plan_stop = (plan or {}).get("stop")
    ref_stop = plan_stop or s.get("suggested_stop")

    def out(code, icon, verdict, reason, action, trend_txt=None):
        return {"code": code, "icon": icon, "verdict": verdict, "reason": reason, "action": action,
                "trend": trend_txt or {"ALCISTA": "alcista", "DEBIL": "bajista", "CONSOLIDANDO": "lateral"}.get(trend, "sin datos")}

    if not trend or trend == "SIN_DATOS" or not price:
        return out("SIN_DATOS", "⚪", "SIN DATOS SUFICIENTES", "Aún no hay histórico para calcular la tendencia.", "")

    # Margen (histéresis) para no cambiar de lectura cuando el precio está justo en la media:
    # entrar en «revisar» exige estar ≥1 % bajo la EMA50; salir exige estar ≥1 % por encima.
    d50 = s.get("dist_ema50_pct")
    bearish = trend == "DEBIL" or setup == "PERDIDA_ESTRUCTURA"
    if sticky == "REVISAR":
        bearish = bearish or (d50 is not None and d50 < 1.0)
    elif d50 is not None:
        bearish = bearish and d50 <= -1.0
    stretched = setup == "EXTENDIDO" or (rsi or 0) >= 75
    if sticky == "PROTEGER":
        stretched = stretched or (rsi or 0) >= 70 or (d20 or 0) >= 7

    if held:
        if bearish:
            if trend == "DEBIL":
                reason = f"Tendencia bajista: el precio y su media de 20 sesiones están por debajo de la de 50 ({_n(ema50)} {cur})."
                ttxt = "bajista"
            else:
                reason = f"Pierde la tendencia: el precio ha caído por debajo de su media de 50 sesiones ({_n(ema50)} {cur})."
                ttxt = "debilitándose"
            if pnl is not None and pnl <= -10:
                reason += f" La posición acumula {_n(pnl, 0)} %."
            if plan_stop:
                action = f"Tu stop está en {_n(plan_stop)} {cur} ({_n((price - plan_stop) / price * 100, 1)} % por debajo). Si lo toca, tu plan es salir."
            else:
                action = (f"No tienes stop definido. Decide hoy: mantener con un stop (referencia técnica {_n(ref_stop)} {cur}) "
                          f"o reducir la posición.") if ref_stop else "No tienes stop definido: decide un nivel de salida."
            return out("REVISAR", "🟠", "REVISAR POSICIÓN", reason, action, ttxt)
        if trend == "ALCISTA" and stretched:
            why = f"{_n(d20, 1)} % por encima de su media de 20 sesiones" if setup == "EXTENDIDO" and d20 is not None else f"RSI {_n(rsi, 0)} (sobrecompra)"
            return out("PROTEGER", "🟡", "MANTENER Y PROTEGER BENEFICIO",
                       f"Sigue en tendencia alcista, pero la subida está muy estirada: {why}. Es habitual que corrija.",
                       f"Valora subir el stop a {_n(ema20)} {cur} (media de 20) o vender una parte.")
        if trend == "ALCISTA":
            return out("MANTENER", "🟢", "MANTENER",
                       "Tendencia alcista intacta: el precio está por encima de sus medias de 20 y 50 sesiones.",
                       f"Stop de referencia: {_n(ref_stop)} {cur}." if ref_stop else "")
        return out("VIGILAR", "🟡", "MANTENER Y VIGILAR",
                   "Sin tendencia clara: el precio está cerca de sus medias de 20 y 50 sesiones.",
                   f"Nivel clave: {_n(ema50)} {cur}. Si cierra por debajo, la tendencia pasaría a bajista.")

    # ── Radar (lista de seguimiento) ──
    if trend == "ALCISTA" and setup in ("PULLBACK_EMA20", "CRUCE_RECIENTE") and score >= min_score:
        stop = s.get("suggested_stop")
        reason = ("Tendencia alcista y el precio ha vuelto a su media de 20 sesiones: zona de entrada habitual dentro de una tendencia."
                  if setup == "PULLBACK_EMA20" else
                  "La media de 20 sesiones acaba de situarse por encima de la de 50: posible inicio de tendencia alcista.")
        action = ""
        if stop and stop < price:
            target = price + 2 * (price - stop)
            action = (f"Entrada ≈ {_n(price)} {cur} · stop {_n(stop)} {cur} (−{_n((price - stop) / price * 100, 1)} %) · "
                      f"objetivo {_n(target)} {cur} (2 a 1). Calcula el tamaño en la ficha.")
        bt = _backtest_line((setup, "SCORE70"))
        if bt:
            reason += "\n" + bt
        if regime == "rojo":
            return out("ENTRADA_CAUTA", "🟡", "POSIBLE ENTRADA, CON CAUTELA",
                       reason + "\nEl mercado general está en fase desfavorable: si entras, con menos tamaño.", action)
        return out("ENTRADA", "🟢", "POSIBLE ENTRADA", reason, action)
    if trend == "ALCISTA" and setup == "EXTENDIDO":
        return out("NO_PERSEGUIR", "🟡", "NO PERSEGUIR",
                   f"Ha subido mucho en poco tiempo ({_n(d20, 1)} % sobre su media de 20 sesiones). Entrar ahora tiene mal ratio beneficio/riesgo.",
                   f"Espera un retroceso hacia {_n(ema20)} {cur}.")
    if trend == "DEBIL":
        return out("EVITAR", "⚪", "EVITAR POR AHORA", "Tendencia bajista: el precio está por debajo de su media de 50 sesiones.",
                   f"Esperar a que recupere {_n(ema50)} {cur}.")
    return out("ESPERAR", "⚪", "ESPERAR", "Sin señal clara de entrada.",
               f"Vigilar si se apoya en su media de 20 sesiones ({_n(ema20)} {cur}) con la tendencia a favor.")


def _big_move(data: dict, thresholds: dict) -> float | None:
    """Movimiento del día anormal para ESTE valor: ≥ umbral y ≥ 2 veces su volatilidad diaria (ATR %)."""
    chg = data.get("change_pct") or 0
    thr = max(thresholds.get("price_change_pct", 3.0), 2 * (_atr_pct(data) or 0))
    return chg if abs(chg) >= thr else None


def format_signal_message(data: dict, role: str, a: dict, headline: str | None = None,
                          analysis: str | None = None, extra: str | None = None) -> str:
    s = data.get("ema_swing") or {}
    cur = _cur_symbol(s.get("display_currency") or data.get("currency"))
    price = s.get("display_price") or data.get("current")
    tag = "en cartera" if role == "posición" else "en seguimiento"
    pnl = data.get("pnl_pct")
    pnl_txt = f" · tu resultado {'+' if pnl > 0 else ''}{_n(pnl, 1)} %" if pnl is not None and role == "posición" else ""
    lines = [
        f"{a['icon']} *{a['verdict']}* · *{data['ticker']}*",
        f"{data.get('name', '')} ({tag})",
        "",
    ]
    if headline:
        lines += [headline, ""]
    lines += [
        f"Precio {_n(price)} {cur} ({'+' if (data.get('change_pct') or 0) > 0 else ''}{_n(data.get('change_pct'), 1)} % hoy){pnl_txt}",
        f"Tendencia: {a['trend']}",
        "",
        f"*Por qué:* {a['reason']}",
    ]
    if a.get("action"):
        lines.append(f"*Qué hacer:* {a['action']}")
    if extra:
        lines += ["", extra]
    if analysis:
        lines += ["", f"🤖 {analysis}"]
    return "\n".join(lines)


def _claude_context(data: dict, a: dict, articles: list[dict], role: str) -> str | None:
    """Contexto breve de Claude que apoya o matiza la lectura técnica (nunca otra recomendación distinta)."""
    news = "\n".join(f"- {x['title']}" for x in articles[:6]) or "Sin noticias recientes."
    prompt = (f"Valor: {data.get('name')} ({data['ticker']}), {('posición en cartera' if role == 'posición' else 'en seguimiento')}.\n"
              f"Variación hoy: {data.get('change_pct', 0):+.2f} %. RSI: {data.get('rsi')}. P&L: {data.get('pnl_pct')}.\n"
              f"Lectura técnica del sistema: {a['verdict']} — {a['reason']}\n\nNoticias recientes:\n{news}\n\n"
              "Escribe como máximo 2 frases en español que expliquen el contexto (noticias, sector o mercado). "
              "Si los datos o las noticias contradicen la lectura técnica, empieza por «Ojo:» y di por qué. "
              "No des otra recomendación ni uses las palabras COMPRAR o VENDER.")
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(model="claude-sonnet-4-6", max_tokens=200,
                                     messages=[{"role": "user", "content": prompt}])
        return msg.content[0].text.strip()
    except Exception as e:
        print(f"[WARN] Claude context failed: {e}")
        return None


def _today_madrid() -> str:
    return datetime.now(MADRID).strftime("%Y-%m-%d")


def _push_allowed(ticker: str, ps: dict) -> bool:
    day = _today_madrid()
    rec = ps.setdefault("pushes", {}).get(ticker) or {}
    return rec.get("day") != day or rec.get("n", 0) < MAX_PUSHES_PER_TICKER_DAY


def _note_push(ticker: str, ps: dict) -> None:
    day = _today_madrid()
    rec = ps.setdefault("pushes", {}).get(ticker) or {}
    ps["pushes"][ticker] = {"day": day, "n": (rec.get("n", 0) + 1) if rec.get("day") == day else 1}


def queue_digest(ps: dict, ticker: str, text: str) -> None:
    q = ps.setdefault("digest_queue", [])
    q.append({"ts": datetime.now(timezone.utc).isoformat(), "ticker": ticker, "text": text})
    ps["digest_queue"] = q[-60:]


def update_verdict(ticker: str, a: dict, ps: dict) -> str | None:
    """Confirma la lectura si se repite en 2 ejecuciones seguidas (evita avisos por vaivenes de unos minutos).
    Devuelve el código anterior si hay un cambio confirmado; None si no hay cambio."""
    v = ps.setdefault("verdicts", {}).get(ticker)
    code = a["code"]
    if not v:
        ps["verdicts"][ticker] = {"code": code, "since": datetime.now(timezone.utc).isoformat(), "cand": code, "n": 2}
        return None
    if code == v.get("cand"):
        v["n"] = v.get("n", 1) + 1
    else:
        v["cand"], v["n"] = code, 1
    if v["n"] >= 2 and code != v["code"]:
        prev = v["code"]
        v["code"], v["since"] = code, datetime.now(timezone.utc).isoformat()
        return prev
    return None


def signal_alerts(ticker: str, data: dict, role: str, thresholds: dict, ps: dict, alerts_log: list) -> None:
    """Sustituye las antiguas alertas de precio y EMA: un aviso inmediato solo cuando cambia de verdad
    la lectura de una posición, aparece una posible entrada en el radar o hay un movimiento anormal."""
    plan = (PLANS.get("plans") or {}).get(ticker)
    regime = (ps.get("market_regime") or {}).get("overall")
    sticky = ((ps.get("verdicts") or {}).get(ticker) or {}).get("code")
    a = assess(data, role, plan, regime, ps.get("ema_alert_min_score", 70), sticky)
    ps["tickers"][ticker]["verdict"] = {k: a[k] for k in ("code", "icon", "verdict", "reason", "action")}
    if a["code"] == "SIN_DATOS":
        return
    prev = update_verdict(ticker, a, ps)
    held = role == "posición"

    push, headline = False, None
    if prev:
        change_txt = f"Cambio de lectura: antes «{prev.replace('_', ' ').lower()}»."
        if held and ({prev, a["code"]} & {"REVISAR", "PROTEGER"}):
            push, headline = True, change_txt
        elif not held and a["code"] in ("ENTRADA", "ENTRADA_CAUTA"):
            last = (ps.setdefault("entry_alerts", {}).get(ticker))
            fresh = not last or datetime.now(timezone.utc) - datetime.fromisoformat(last) >= timedelta(hours=ENTRY_REALERT_HOURS)
            if fresh:
                push = True
                ps["entry_alerts"][ticker] = datetime.now(timezone.utc).isoformat()
        if not push:
            queue_digest(ps, ticker, f"{a['icon']} {ticker}: {prev.replace('_', ' ').lower()} → *{a['verdict'].lower()}*")

    mv = _big_move(data, thresholds)
    if mv is not None:
        day = _today_madrid()
        mem = ps.setdefault("big_moves", {}).get(ticker) or {}
        if mem.get("day") != day or abs(mv) >= 2 * abs(mem.get("move", 0)):   # una vez al día, o si el movimiento se duplica
            ps["big_moves"][ticker] = {"day": day, "move": mv}
            atrp = _atr_pct(data)
            move_txt = (f"{'📈 Sube' if mv > 0 else '📉 Cae'} {_n(abs(mv), 1)} % hoy"
                        + (f", unas {_n(abs(mv) / atrp, 1)} veces lo que se mueve en un día normal." if atrp else "."))
            if held:
                push, headline = True, (headline + "\n" + move_txt) if headline else move_txt
            else:
                queue_digest(ps, ticker, f"{a['icon']} {ticker}: {move_txt.lower()} · lectura: {a['verdict'].lower()}")

    if not push:
        return
    if is_muted(ticker, ps):
        print(f"[MUTED] {ticker}: aviso silenciado ({a['code']})")
        return
    if not _push_allowed(ticker, ps):
        queue_digest(ps, ticker, f"{a['icon']} {ticker}: {(headline or a['verdict']).splitlines()[0]} (tope diario de avisos)")
        return
    analysis = None
    if ps.get("use_claude", False):
        arts = get_news_marketaux(ticker, data.get("name", ticker)) if ps.get("news_alerts", False) else []
        analysis = _claude_context(data, a, arts, role)
    text = format_signal_message(data, role, a, headline, analysis)
    if send_telegram_with_button(text, ticker, analyze=not ps.get("use_claude", False)):
        _note_push(ticker, ps)
        alerts_log.append({
            "timestamp": datetime.now(timezone.utc).isoformat(), "ticker": ticker, "name": data.get("name", ticker),
            "role": "portfolio" if held else "watchlist", "price": data.get("current"),
            "display_price": (data.get("ema_swing") or {}).get("display_price") or data.get("current"),
            "display_currency": (data.get("ema_swing") or {}).get("display_currency") or data.get("currency", ""),
            "change_pct": data.get("change_pct"), "pnl_pct": data.get("pnl_pct"), "rsi": data.get("rsi"),
            "ema_swing": data.get("ema_swing"), "triggers": [headline] if headline else [a["reason"].splitlines()[0]],
            "recommendation": a["verdict"], "verdict_code": a["code"], "level": VERDICT_LEVEL.get(a["code"], 1),
            "analysis": a["reason"] + (("\n" + a["action"]) if a.get("action") else "") + (("\n\n" + analysis) if analysis else ""),
            "type": "signal",
        })
        if len(alerts_log) > MAX_ALERTS_LOG:
            alerts_log[:] = alerts_log[-MAX_ALERTS_LOG:]
        print(f"[SENT] Señal {a['code']} {ticker}")


def maybe_send_digest(ps: dict) -> None:
    """Resumen diario (primer run desde las 22:00 Madrid): estado de cada posición + cambios del día."""
    now_m = datetime.now(MADRID)
    today = now_m.strftime("%Y-%m-%d")
    if ps.get("last_digest_date") == today or now_m.hour < DIGEST_HOUR_MADRID:
        return
    tickers = ps.get("tickers") or {}
    order = {"REVISAR": 0, "PROTEGER": 1, "VIGILAR": 2, "MANTENER": 3}
    held = sorted([t for t in tickers.values() if t.get("role") == "portfolio" and t.get("verdict")],
                  key=lambda t: (order.get(t["verdict"]["code"], 9), t.get("pnl_pct") or 0))
    plans = PLANS.get("plans") or {}
    lines = [f"🗓 *Resumen del día* · {now_m.strftime('%d/%m')}"]
    reg = ps.get("market_regime") or {}
    if reg.get("overall"):
        lines.append({"verde": "🟢 Mercado favorable", "ambar": "🟡 Mercado mixto", "rojo": "🔴 Mercado desfavorable"}[reg["overall"]])
    if held:
        lines += ["", "*Tu cartera*"]
        for t in held:
            v = t["verdict"]
            pnl = t.get("pnl_pct")
            extra = "" if t["ticker"] in plans or v["code"] not in ("REVISAR",) else " · sin stop"
            lines.append(f"{v['icon']} {t['ticker']} — {v['verdict'].lower()}"
                         + (f" · {'+' if (pnl or 0) > 0 else ''}{_n(pnl, 1)} %" if pnl is not None else "") + extra)
    entries = [t for t in tickers.values() if t.get("role") == "watchlist" and (t.get("verdict") or {}).get("code") in ("ENTRADA", "ENTRADA_CAUTA")]
    if entries:
        lines += ["", "*Radar: posibles entradas*"]
        for t in entries:
            s = t.get("ema_swing") or {}
            lines.append(f"{t['verdict']['icon']} {t['ticker']} · {_n(s.get('display_price'))} · stop {_n(s.get('suggested_stop'))}")
    q = ps.get("digest_queue") or []
    if q:
        lines += ["", "*Otros cambios del día*"]
        seen = set()
        for e in q[-20:]:
            if e["text"] not in seen:
                seen.add(e["text"])
                lines.append(f"• {e['text']}")
    if len(lines) <= 2:
        ps["last_digest_date"] = today
        return
    lines += ["", "Lectura técnica orientativa; la decisión es tuya."]
    if send_telegram("\n".join(lines)):
        ps["last_digest_date"] = today
        ps["digest_queue"] = []
        print("[DIGEST] Resumen diario enviado")


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    print(f"[RUN] {now_utc.isoformat()}")

    config = load_json(PORTFOLIO_FILE, {})
    thresholds = config.get("thresholds", {})
    alerts_log = load_json(ALERTS_LOG_FILE, [])
    prev_state = load_json(STATE_FILE, {})
    swing_history = load_json(SWING_HISTORY_FILE, {"version": 1, "last_update": None, "tickers": {}})
    portfolio_history = load_json(PORTFOLIO_HISTORY_FILE, {"version": 1, "last_update": None, "days": []})

    portfolio_state = {
        "last_update": now_utc.isoformat(),
        "use_claude": config.get("use_claude", False),
        "news_alerts": config.get("news_alerts", True),
        "news_lookback_hours": config.get("news_lookback_hours", NEWS_LOOKBACK_HOURS),
        "urgent_news_alerts": config.get("urgent_news_alerts", False),
        "urgent_news_interval_minutes": config.get("urgent_news_interval_minutes", URGENT_NEWS_INTERVAL_MINUTES),
        "urgent_news_lookback_minutes": config.get("urgent_news_lookback_minutes", URGENT_NEWS_LOOKBACK_MINUTES),
        # Configuración alertas EMA (leída desde portfolio.json)
        "ema_alerts":                   config.get("ema_alerts", True),
        "ema_alert_min_score":          config.get("ema_alert_min_score", 70),
        "ema_alert_realert_hours":      config.get("ema_alert_realert_hours", 12),
        "ema_alert_realert_move_pct":   config.get("ema_alert_realert_move_pct", 3.0),
        "ema_alert_extension_pct":      config.get("ema_alert_extension_pct", 10.0),
        "ema_alert_score_improve_from": config.get("ema_alert_score_improve_from", 60),
        "ema_alert_score_improve_to":   config.get("ema_alert_score_improve_to", 75),
        "ema_alert_score_drop_from":    config.get("ema_alert_score_drop_from", 70),
        "ema_alert_score_drop_to":      config.get("ema_alert_score_drop_to", 45),
        "tickers": {},
        # Estado persistente — general
        "last_alerts":           prev_state.get("last_alerts", {}),
        "seen_headlines":        prev_state.get("seen_headlines", {}),
        "urgent_news_seen":      prev_state.get("urgent_news_seen", []),
        "last_urgent_news_check": prev_state.get("last_urgent_news_check"),
        "last_update_id":        prev_state.get("last_update_id", 0),
        "fetch_failures":        prev_state.get("fetch_failures", {}),
        # Estado persistente — EMA (imprescindible para anti-spam entre ejecuciones)
        "ema_swing_last":  prev_state.get("ema_swing_last", {}),
        "last_ema_alerts": prev_state.get("last_ema_alerts", {}),
        # Estado persistente — ayuda a la decisión
        "muted":        {k: v for k, v in (prev_state.get("muted") or {}).items() if v > now_utc.isoformat()},
        "acted":        prev_state.get("acted", {}),
        "plan_alerts":  prev_state.get("plan_alerts", {}),
        "market_regime": prev_state.get("market_regime", {}),
        "verdicts":       prev_state.get("verdicts", {}),
        "pushes":         prev_state.get("pushes", {}),
        "big_moves":      prev_state.get("big_moves", {}),
        "entry_alerts":   prev_state.get("entry_alerts", {}),
        "digest_queue":   prev_state.get("digest_queue", []),
        "last_digest_date": prev_state.get("last_digest_date"),
        "urgent_symbol_last": prev_state.get("urgent_symbol_last", {}),
    }

    plans = load_json(PLANS_FILE, {"version": 1, "plans": {}})
    global DASHBOARD_URL, PLANS, SIGNAL_STATS
    PLANS = plans
    SIGNAL_STATS = load_json(SIGNAL_STATS_FILE, {})
    DASHBOARD_URL = str(config.get("dashboard_url") or plans.get("dashboard_url") or os.environ.get("DASHBOARD_URL", ""))

    # ── Callbacks pendientes de los botones de Telegram ──────────────────────
    process_callback_queries(portfolio_state, config)

    try:
        update_market_regime(portfolio_state, prev_state)
    except Exception as e:
        print(f"[WARN] market regime not updated: {e}")

    fx_cache: dict = {}

    # Conjunto de tickers activos para marcar inactivos en swing_history
    active_tickers: set[str] = set()
    for item in config.get("portfolio", []):
        sym = item["ticker"] if isinstance(item, dict) else item
        active_tickers.add(sym)
    for item in config.get("watchlist", []):
        sym = item["ticker"] if isinstance(item, dict) else item
        active_tickers.add(sym)

    for item in config.get("portfolio", []):
        process_ticker(item, thresholds, "posición", portfolio_state, alerts_log, fx_cache,
                       swing_history=swing_history)
        time.sleep(8)

    portfolio_syms = {(i["ticker"] if isinstance(i, dict) else i) for i in config.get("portfolio", [])}
    for item in config.get("watchlist", []):
        sym = item["ticker"] if isinstance(item, dict) else item
        if sym in portfolio_syms:
            # Ya procesado como posición: si se repitiera, el rol pasaría a "seguimiento"
            # y desaparecería de la pestaña Cartera.
            print(f"[SKIP] {sym}: ya está en la cartera, no se procesa como seguimiento")
            continue
        process_ticker(item, thresholds, "seguimiento", portfolio_state, alerts_log, fx_cache,
                       swing_history=swing_history)
        time.sleep(8)

    check_urgent_news(config, portfolio_state, alerts_log)

    try:
        check_plans(plans, portfolio_state, alerts_log)
    except Exception as e:
        print(f"[WARN] plans not checked: {e}")

    mark_inactive_swing_history_tickers(swing_history, active_tickers)

    try:
        update_portfolio_history(portfolio_history, portfolio_state, fx_cache)
    except Exception as e:  # el histórico nunca debe tumbar el monitor
        print(f"[WARN] portfolio_history not updated: {e}")

    try:
        maybe_send_digest(portfolio_state)
    except Exception as e:
        print(f"[WARN] digest not sent: {e}")

    try:
        update_signal_stats(swing_history)
    except Exception as e:
        print(f"[WARN] signal stats not updated: {e}")

    save_json(STATE_FILE, portfolio_state)
    save_json(PORTFOLIO_HISTORY_FILE, portfolio_history)
    save_json(ALERTS_LOG_FILE, alerts_log)
    save_json(SWING_HISTORY_FILE, swing_history)
    print(f"[DONE] State saved. Alerts logged: {len(alerts_log)}")


if __name__ == "__main__":
    if "--briefing" in sys.argv:
        send_daily_briefing()
    else:
        main()