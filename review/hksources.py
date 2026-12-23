"""The sources of HK-specific data: what to request, and how to read the reply.

Standard library only (yfinance, when it is used at all, is imported inside a function). Every fetcher takes
the request function `get(url, timeout, data=None, headers=None) -> text`, so the tests never touch the
network, and either returns a dict of plain values or raises SourceError. A reply is data: only numbers and
codes are read out of it, never free text that could end up in a prompt."""

import csv
import http.client
import io
import json
import math
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
MAX_BYTES = 3 * 1024 * 1024   # the largest page used here is the CCASS result (255 KB); HKEX also serves 23 MB tables
DEFAULT_TIMEOUT = 10
CCASS_TIMEOUT = 20            # the CCASS form and result took 12 s each from China on 2026-12-23
KINDS = ("timeout", "http", "parse", "empty", "error")

AASTOCKS_URL = "https://www.aastocks.com/en/stocks/market/shortselling/stock-short-selling-ratio.aspx?symbol={code}"
EASTMONEY_URL = ("https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_MUTUAL_STOCK_HOLDRANKS"
                 "&columns=ALL&filter=(SECURITY_CODE%3D%22{code}%22)&pageNumber=1&pageSize=14"
                 "&sortColumns=HOLD_DATE&sortTypes=-1&source=WEB&client=WEB")
EASTMONEY_HEADERS = {"Referer": "https://data.eastmoney.com/"}
CCASS_URL = "https://www3.hkexnews.hk/sdw/search/searchsdw.aspx"
SFC_LATEST_URL = ("https://www.sfc.hk/en/Regulatory-functions/Market/Short-position-reporting/"
                  "Aggregated-reportable-short-positions-of-specified-shares/Latest-CSV")
SFC_FILE_URL = ("https://www.sfc.hk/-/media/EN/pdf/spr/{y:04d}/{m:02d}/{d:02d}/"
                "Short_Position_Reporting_Aggregated_Data_{y:04d}{m:02d}{d:02d}.csv")
TENCENT_URL = "https://qt.gtimg.cn/q=us{ticker},hk{code},whUSDCNY,whHKDCNY"
CLEARING = "CHINA SECURITIES DEPOSITORY AND CLEARING"   # the CCASS participant that holds the Stock Connect shares


class SourceError(Exception):
    """Why a source gave nothing. `kind` is one of KINDS (how it failed), `detail` is one line for the log."""

    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind, self.detail = kind, str(detail)[:200]


# ------------------------------------------------------------------ the request
def http_get(url, timeout=DEFAULT_TIMEOUT, data=None, headers=None):
    """One GET, or a POST when `data` is given. Returns the decoded text."""
    request = urllib.request.Request(url, data=data, headers=dict(
        {"User-Agent": UA, "Accept-Language": "en,zh;q=0.8", "Accept": "*/*"}, **(headers or {})))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type, body = response.headers.get("Content-Type", ""), response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise SourceError("http", f"HTTP {exc.code}") from None
    except (socket.timeout, TimeoutError):
        raise SourceError("timeout", f"no reply within {timeout:g} s") from None
    except urllib.error.URLError as exc:
        timed_out = isinstance(exc.reason, (socket.timeout, TimeoutError))
        raise SourceError("timeout" if timed_out else "http", str(exc.reason)[:120] or type(exc.reason).__name__) from None
    except (http.client.HTTPException, OSError, ValueError) as exc:
        raise SourceError("error", f"{type(exc).__name__}: {str(exc)[:120]}") from None
    if len(body) > MAX_BYTES:
        raise SourceError("error", f"response larger than {MAX_BYTES // (1024 * 1024)} MB")
    return decode(body, content_type)


def decode(body, content_type=""):
    """The charset the header names, else utf-8, else gb18030 (Tencent's quotes); never raises."""
    named = re.search(r"charset=[\"']?([\w-]+)", content_type or "", re.I)
    for charset in ([named.group(1)] if named else []) + ["utf-8", "gb18030"]:
        try:
            return bytes(body).decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return bytes(body).decode("utf-8", "replace")


def _text(page):
    """A page with its scripts, styles and tags removed and its whitespace collapsed."""
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", str(page or ""))
    return re.sub(r"\s+", " ", unescape(re.sub(r"(?s)<[^>]+>", " ", page))).strip()


def _number(value):
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _amount(value):
    """"761.46K" and "78.18M" as a number of shares or dollars."""
    number = _number(str(value).rstrip("KM"))
    if number is None:
        return None
    return number * {"K": 1e3, "M": 1e6}.get(str(value)[-1:], 1)


def _read(parser, what):
    """Run a parser: a SourceError passes, anything else is a parse error."""
    try:
        return parser()
    except SourceError:
        raise
    except Exception as exc:
        raise SourceError("parse", f"{what}: {type(exc).__name__}: {str(exc)[:120]}") from None


# ------------------------------------------------------------------ short-selling turnover (AAStocks)
_AS_AT = re.compile(r"Short Selling Data as at\s+(\d{4})/(\d{2})/(\d{2})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?")
# 12/22 100.800 -1.800 -1.754% 761.46K 78.18M 344.61M 0.244% 22.687% 29.326% 27.967%
# date, price, change, change %, short volume, short turnover, turnover, % of the market's short selling, SSR, 3-day SMA, 5-day SMA
_ROW = re.compile(r"(\d{2})/(\d{2}) ([\d.]+) ([+-][\d.]+) ([+-][\d.]+)% ([\d.]+[KM]?) ([\d.]+[KM]?) ([\d.]+[KM]?) "
                  r"([\d.]+)% ([\d.]+)% ([\d.]+)% ([\d.]+)%")


def parse_short_selling(page):
    """The last 15 trading days of one stock; None when the page has no such table."""
    text = _text(page)
    as_at, start = _AS_AT.search(text), text.find("Historical Short Selling Data")
    if not as_at or start < 0:
        return None
    year, month = int(as_at.group(1)), int(as_at.group(2))
    end = text.find("Short Selling Data as at", start)
    history, ma3 = [], None
    for match in _ROW.finditer(text[start:end if end > start else len(text)]):
        row_month = int(match.group(1))
        if ma3 is None:
            ma3 = float(match.group(11))
        # December's rows on a January page belong to the year before.
        row_year = year - 1 if row_month > month else year
        history.append({"date": f"{row_year:04d}-{match.group(1)}-{match.group(2)}", "price": float(match.group(3)),
                        "change_pct": float(match.group(5)), "ssr": float(match.group(10)), "ma5": float(match.group(12)),
                        "short_turnover": _amount(match.group(7)), "turnover": _amount(match.group(8))})
    if not history:
        return None
    latest = history[0]
    clock = f"T{as_at.group(4)}:{as_at.group(5)}" + (f":{as_at.group(6)}" if as_at.group(6) else "") if as_at.group(4) else ""
    # During the HK session the page already carries today's row, with half a day of turnover in it.
    return {"as_of": f"{year:04d}-{month:02d}-{as_at.group(3)}", "as_at": f"{year:04d}-{month:02d}-{as_at.group(3)}{clock}" or None,
            "ssr": latest["ssr"], "prev": history[1]["ssr"],
            "ma3": ma3, "ma5": latest["ma5"], "short_turnover": latest["short_turnover"], "turnover": latest["turnover"],
            "history": history}


def fetch_short_selling(hk_code, get=None, timeout=DEFAULT_TIMEOUT):
    page = (get or http_get)(AASTOCKS_URL.format(code=hk_code), timeout)
    data = _read(lambda: parse_short_selling(page), "AAStocks page")
    if not data:
        raise SourceError("empty", "no short-selling table for this stock")
    return data


# ------------------------------------------------------------------ declared short positions (the SFC, weekly)
def parse_sfc_csv(text):
    """The SFC's aggregated reportable short positions: one row per stock, codes without their leading zeros."""
    try:
        rows = list(csv.reader(io.StringIO(str(text or ""))))
    except csv.Error as exc:
        raise SourceError("parse", f"csv: {exc}") from None
    if not rows:
        raise SourceError("empty", "empty file")
    if len(rows) < 2 or [cell.strip() for cell in rows[0][:3]] != ["Date", "Stock Code", "Stock Name"]:
        raise SourceError("parse", "not the SFC's aggregated short-position table")
    positions, first = {}, None
    for row in rows[1:]:
        if len(row) < 4:
            continue
        try:
            day, month, year = (int(part) for part in row[0].split("/"))
            code, shares = str(int(row[1])).zfill(5), int(row[3])
        except ValueError:
            continue
        first = first or f"{year:04d}-{month:02d}-{day:02d}"
        positions[code] = {"shares": shares, "value": _number(row[4]) if len(row) > 4 else None}
    if not positions:
        raise SourceError("empty", "no rows")
    return {"date": first, "positions": positions}


def fetch_sfc_positions(get=None, timeout=DEFAULT_TIMEOUT, days_back=0, latest_date=None):
    """The latest weekly file, or the one `days_back` days before `latest_date` (the files are named by their date)."""
    if days_back:
        try:
            day = date.fromisoformat(str(latest_date)) - timedelta(days=days_back)
        except (TypeError, ValueError):
            raise SourceError("parse", "latest date unknown, cannot name the previous file") from None
        url = SFC_FILE_URL.format(y=day.year, m=day.month, d=day.day)
    else:
        url = SFC_LATEST_URL
    return _read(lambda: parse_sfc_csv((get or http_get)(url, timeout)), "SFC file")


# ------------------------------------------------------------------ southbound holdings (Stock Connect)
def parse_eastmoney_json(text):
    """One row per trading day, newest first. The reply carries two rows per day with the same numbers; the
    larger holding is kept."""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        raise SourceError("parse", "not JSON") from None
    rows = (payload.get("result") or {}).get("data") if isinstance(payload, dict) and payload.get("success") else None
    if not isinstance(rows, list) or not rows:
        raise SourceError("empty", "no holdings rows")
    best = {}
    for row in rows:
        try:
            item = {"date": str(row["TRADE_DATE"])[:10], "shares": int(row["HOLD_SHARES"]),
                    "ratio": float(row["HOLD_SHARES_RATIO"]), "change": int(row.get("HOLD_SHARES_CHANGE") or 0)}
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if item["date"] not in best or item["shares"] > best[item["date"]]["shares"]:
            best[item["date"]] = item
    if not best:
        raise SourceError("parse", "rows without the expected fields")
    return sorted(best.values(), key=lambda item: item["date"], reverse=True)


def fetch_eastmoney_southbound(hk_code, get=None, timeout=DEFAULT_TIMEOUT):
    text = (get or http_get)(EASTMONEY_URL.format(code=hk_code), timeout, headers=EASTMONEY_HEADERS)
    rows = _read(lambda: parse_eastmoney_json(text), "Eastmoney reply")
    latest = rows[0]
    # The reply gives the ratio, not the share count it is computed from.
    total = latest["shares"] / (latest["ratio"] / 100) if latest["ratio"] > 0 else None
    return {"source": "eastmoney", "date": latest["date"], "shares": latest["shares"], "ratio": latest["ratio"],
            "change": latest["change"], "total_shares": round(total) if total else None, "history": rows}


_INPUT = re.compile(r"<input\b[^>]*>")
_HIDDEN, _NAME, _VALUE = (re.compile(r'type="hidden" name="([^"]+)"'), re.compile(r'name="([^"]+)"'),
                          re.compile(r'value="([^"]*)"'))
_CCASS_DATE = re.compile(r"Shareholding Date: (\d{4})/(\d{2})/(\d{2})")
_CCASS_TOTAL = re.compile(r"Total number of Issued Shares/Warrants/Units \(last updated figure\) ([\d,]+)")
_CCASS_ROW = re.compile(r"Participant ID: (\S+) Name of CCASS Participant \([^)]*\): (.*?) Address: .*? "
                        r"Shareholding: ([\d,]+) % of the total number of Issued Shares/ Warrants/ Units: ([\d.]+)%")


def parse_ccass_form(page):
    """The hidden fields a CCASS search must post back, and the date the form offers by default."""
    inputs = _INPUT.findall(str(page or ""))
    fields = {}
    for tag in inputs:
        hidden, name, value = _HIDDEN.search(tag), _NAME.search(tag), _VALUE.search(tag)
        if hidden and name:
            fields[name.group(1)] = unescape(value.group(1)) if value else ""
    if "__VIEWSTATE" not in fields:
        raise SourceError("parse", "no form on the CCASS search page")
    value = _VALUE.search(next((tag for tag in inputs if 'name="txtShareholdingDate"' in tag), ""))
    if not value or not re.fullmatch(r"\d{4}/\d{2}/\d{2}", value.group(1)):
        raise SourceError("parse", "no shareholding date on the form")
    return {"fields": fields, "date": value.group(1)}


def parse_ccass_result(page, hk_code):
    """What China Clearing's two participant accounts hold together: that is the Stock Connect holding."""
    text = _text(page)
    total, when = _CCASS_TOTAL.search(text), _CCASS_DATE.search(text)
    if not total:
        raise SourceError("empty", "no holdings for this stock on that date")
    if hk_code and hk_code not in text:
        raise SourceError("parse", "another stock's page")
    shares = participants = 0
    for _participant, name, holding, _percent in _CCASS_ROW.findall(text):
        if name.strip().upper().startswith(CLEARING):
            shares += int(holding.replace(",", ""))
            participants += 1
    if not shares:
        raise SourceError("empty", "no China Clearing participant in the list")
    total_shares = int(total.group(1).replace(",", ""))
    return {"source": "hkex", "date": f"{when.group(1)}-{when.group(2)}-{when.group(3)}" if when else None,
            "shares": shares, "ratio": round(shares / total_shares * 100, 2), "total_shares": total_shares,
            "participants": participants}


def fetch_ccass_southbound(hk_code, get=None, timeout=CCASS_TIMEOUT):
    """Two requests: the form, then the search posted back with it, for the date the form offers."""
    get = get or http_get
    form = fetch_ccass_form(get, timeout)
    body = urllib.parse.urlencode(dict(form["fields"], txtShareholdingDate=form["date"], txtStockCode=hk_code,
                                       sortBy="shareholding", sortDirection="desc", btnSearch="Search")).encode("ascii")
    page = get(CCASS_URL, timeout, data=body,
               headers={"Referer": CCASS_URL, "Content-Type": "application/x-www-form-urlencoded"})
    return _read(lambda: parse_ccass_result(page, hk_code), "CCASS result page")


def fetch_ccass_form(get=None, timeout=CCASS_TIMEOUT):
    return _read(lambda: parse_ccass_form((get or http_get)(CCASS_URL, timeout)), "CCASS search page")


def fetch_southbound(hk_code, get=None, timeout=DEFAULT_TIMEOUT, ccass_timeout=CCASS_TIMEOUT):
    """Eastmoney (fast, a week of history), and CCASS (the exchange's own record, one day) when that fails."""
    get = get or http_get
    try:
        return fetch_eastmoney_southbound(hk_code, get, timeout)
    except SourceError as first:
        try:
            return fetch_ccass_southbound(hk_code, get, ccass_timeout)
        except SourceError as second:
            raise SourceError(second.kind, f"eastmoney: {first.kind}; hkex: {second.detail}") from None


# ------------------------------------------------------------------ the US counterpart (Tencent, Yahoo)
def parse_tencent_quotes(text):
    """`v_usBILI="…~…";` lines as {name: [fields]}."""
    return {name: body.split("~") for name, body in re.findall(r'v_(\w+)="([^"]*)"', str(text or ""))}


def _session(when, market):
    """close, intraday or outside, read from the quote's own time stamp (the market's local clock)."""
    match = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2}) (\d{2}):(\d{2})", when or "")
    if not match:
        return "unknown"
    minutes = int(match.group(4)) * 60 + int(match.group(5))
    if market == "hk":
        return "intraday" if 9 * 60 + 30 <= minutes < 16 * 60 + 10 else "close"
    if minutes >= 16 * 60:
        return "close"
    return "intraday" if 9 * 60 + 30 <= minutes < 16 * 60 else "outside"


def parse_us_counterpart(quotes, ticker, hk_code, ratio=None):
    """The US quote, the HK quote, the exchange rate and the ADS ratio, out of Tencent's four records."""
    us = quotes.get("us" + str(ticker).upper()) or []
    if len(us) < 43 or not _number(us[3]) or not _number(us[4]):
        raise SourceError("empty", f"no US quote for {ticker}")
    when = us[30] if len(us) > 30 else ""
    quoted_ratio = re.fullmatch(r"1:(\d+)", str(us[42] or ""))
    quoted_ratio = int(quoted_ratio.group(1)) if quoted_ratio and int(quoted_ratio.group(1)) > 0 else None
    hk = quotes.get("hk" + hk_code) or []
    usd, hkd = quotes.get("whUSDCNY") or [], quotes.get("whHKDCNY") or []
    rate = _number(usd[3]) / _number(hkd[3]) if len(usd) > 3 and len(hkd) > 3 and _number(hkd[3]) else None
    return {"source": "tencent", "price": float(us[3]), "previous_close": float(us[4]),
            "change_pct": _number(us[32]) if len(us) > 32 else None,
            "quoted_at": f"{when[:10]}T{when[11:19]}" if when else None, "session": _session(when, "us"),
            "ratio": quoted_ratio or (int(ratio) if ratio else None),
            "ratio_from": "quote" if quoted_ratio else ("config" if ratio else None),
            "hk_close": float(hk[3]) if len(hk) > 3 and _number(hk[3]) else None,
            "hk_session": _session(hk[30] if len(hk) > 30 else "", "hk"),
            "usd_hkd": rate if rate and 5 <= rate <= 10 else None}


def yahoo_counterpart(ticker, hk_code, ratio, first):
    """yfinance, for when Tencent cannot be reached. It has no ADS ratio; `ratio` comes from the configuration."""
    try:
        import yfinance as yf
    except Exception:
        raise SourceError(first.kind, first.detail) from None   # nothing to fall back to: report Tencent's failure
    try:
        price, previous = float(yf.Ticker(ticker).fast_info["last_price"]), float(yf.Ticker(ticker).fast_info["previous_close"])
        rate, hk_close = float(yf.Ticker("HKD=X").fast_info["last_price"]), float(yf.Ticker(f"{hk_code}.HK").fast_info["last_price"])
    except Exception as exc:
        raise SourceError("http", f"{type(exc).__name__}: {str(exc)[:120]}") from None
    minutes = datetime.now(ZoneInfo("America/New_York"))
    clock = minutes.hour * 60 + minutes.minute
    session = "close" if clock >= 16 * 60 else ("intraday" if clock >= 9 * 60 + 30 else "outside")
    return {"source": "yahoo", "price": price, "previous_close": previous,
            "change_pct": round((price / previous - 1) * 100, 2) if previous else None,
            "quoted_at": minutes.strftime("%Y-%m-%dT%H:%M"), "session": session,
            "ratio": int(ratio) if ratio else None, "ratio_from": "config" if ratio else None,
            "hk_close": hk_close, "hk_session": "unknown",
            "usd_hkd": rate if 5 <= rate <= 10 else None}


def fetch_us_counterpart(hk_code, ticker, get=None, timeout=DEFAULT_TIMEOUT, ratio=None):
    get = get or http_get
    url = TENCENT_URL.format(ticker=urllib.parse.quote(str(ticker).upper(), safe=""), code=hk_code)
    try:
        return _read(lambda: parse_us_counterpart(parse_tencent_quotes(get(url, timeout)), ticker, hk_code, ratio),
                     "Tencent quotes")
    except SourceError as first:
        try:
            return yahoo_counterpart(ticker, hk_code, ratio, first)
        except SourceError as second:
            raise SourceError(first.kind, f"tencent: {first.kind}; yahoo: {second.detail}") from None
