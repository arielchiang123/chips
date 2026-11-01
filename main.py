# -*- coding: utf-8 -*-
"""
股票籌碼分析代理人 - 主程式
==========================
每日流程：
  1. 抓全市場（上市 + 上櫃）三大法人買賣超，存進 SQLite，並自動補齊缺的歷史日期
  2. Stage A：用「外資巨量」「外資連續買賣」兩個條件篩候選股
       條件① 巨量：當日外資買賣超 |今日| > |近10個交易日均值| + 2 × 標準差
       條件② 連續：連續 3 天以上同方向（5 天以上標記為強訊號）
       分類：僅巨量 / 僅連續 / 雙重符合（兩者都符合，重點關注）
  3. 輸出 data.json / data.js 給網頁讀取
  4. （選用）推播 LINE：外資買超 Top10 / 賣超 Top10

Stage B（分點驗證）：自動。從富邦 e 財網的公開頁面讀「當日買超／賣超前 15 名券商」，
  判斷「高盛在同方向，且至少有 N 家指定外資券商也在同方向」（名單與 N 可在 config.py 改）。
  該頁面只提供最新一個交易日，所以要等分點資料更新後（約 18:30 以後）才抓得到。

資料來源（欄位皆已用真實回傳驗證，2026/10）：
  上市：https://www.twse.com.tw/fund/T86
  上櫃：https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php

執行：python3 main.py
建議排程：每個交易日 17:00 後（證交所約 16:30 後才完整公布）
"""

import datetime
import json
import sqlite3
import time

import pandas as pd
import requests

import config

# 使用者的 config.py 可能是舊版（沒有分點設定），缺的就用預設值，免得程式當掉
for _k, _v in {
    "BRANCH_MUST_INCLUDE": ["高盛"],
    "BRANCH_PARTNERS": ["摩根大通", "摩根士丹利", "美林", "花旗環球", "瑞銀", "野村", "麥格理",
                        "德意志", "匯豐", "瑞士信貸", "法興", "巴克萊", "大和國泰", "星展"],
    "BRANCH_MIN_PARTNERS": 1,
    "BRANCH_GS_MAX_RANK": 15,
    "BRANCH_GS_MIN_LOTS": 0,
    "BRANCH_DELAY_SECONDS": 2,
}.items():
    if not hasattr(config, _k):
        setattr(config, _k, _v)

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "zh-TW,zh;q=0.9",
}


# ==================== 資料庫 ====================

def init_db():
    conn = sqlite3.connect(config.DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_institutional (
            date TEXT, stock_id TEXT, stock_name TEXT, market TEXT,
            foreign_net REAL, trust_net REAL, dealer_net REAL, total_net REAL,
            PRIMARY KEY (date, stock_id)
        )
    """)
    # 記錄哪些日期已抓過（rows=0 代表休市或尚未公布），避免每天重抓
    cur.execute("""
        CREATE TABLE IF NOT EXISTS fetch_log (
            date TEXT PRIMARY KEY, rows INTEGER, fetched_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_price (
            date TEXT, stock_id TEXT, market TEXT, close REAL, change REAL, volume_lots REAL,
            PRIMARY KEY (date, stock_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_market (
            date TEXT PRIMARY KEY, index_close REAL, index_change REAL, index_pct REAL,
            turnover_yi REAL, up INTEGER, down INTEGER, flat INTEGER
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS fundamentals (
            stock_id TEXT PRIMARY KEY, pe REAL, yield_pct REAL, as_of TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS branch_flow (
            date TEXT, stock_id TEXT, side TEXT, rank INTEGER, broker TEXT,
            buy REAL, sell REAL, net REAL,
            PRIMARY KEY (date, stock_id, side, rank)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS branch_log (
            date TEXT, stock_id TEXT, rows INTEGER, fetched_at TEXT,
            PRIMARY KEY (date, stock_id)
        )
    """)
    try:   # 舊資料庫沒有 fetched_at 欄位，補上
        cur.execute("ALTER TABLE fetch_log ADD COLUMN fetched_at TEXT")
    except sqlite3.OperationalError:
        pass
    conn.commit()
    return conn


# ==================== 抓資料：上市 ====================

def _check_sums(df: pd.DataFrame, label: str):
    """自我檢查：外資 + 投信 + 自營商 應該等於三大法人合計。
    如果大部分列對不上，代表官方欄位順序改了，直接報錯而不是寫入錯資料。"""
    if df.empty:
        return
    diff = (df["foreign_net"] + df["trust_net"] + df["dealer_net"] - df["total_net"]).abs()
    bad = (diff > 0.01).mean()   # 單位是張，容許 0.01 張的誤差
    if bad > 0.05:
        raise ValueError(f"{label} 欄位加總對不上（{bad:.0%} 的列不符），官方格式可能已改變")


def fetch_twse(date_str: str) -> pd.DataFrame:
    """上市三大法人（T86）。date_str: YYYYMMDD。無資料回傳空表。單位：張。"""
    resp = requests.get("https://www.twse.com.tw/fund/T86",
                        params={"response": "json", "date": date_str, "selectType": "ALLBUT0999"},
                        headers=HEADERS, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    if data.get("stat") != "OK" or not data.get("data"):
        return pd.DataFrame()

    df = pd.DataFrame(data["data"], columns=data["fields"])

    def num(col):
        return pd.to_numeric(df[col].astype(str).str.replace(",", ""), errors="coerce")

    out = pd.DataFrame({
        "stock_id": df["證券代號"].astype(str).str.strip(),
        "stock_name": df["證券名稱"].astype(str).str.strip(),
        "market": "上市",
        # 外資 = 外陸資(不含外資自營商) + 外資自營商
        "foreign_net": (num("外陸資買賣超股數(不含外資自營商)") + num("外資自營商買賣超股數")) / 1000,
        "trust_net": num("投信買賣超股數") / 1000,
        "dealer_net": num("自營商買賣超股數") / 1000,
        "total_net": num("三大法人買賣超股數") / 1000,
    })
    out = out[out["stock_id"].str.fullmatch(r"[1-9]\d{3}")].dropna().reset_index(drop=True)
    _check_sums(out, "上市 T86")
    return out


# ==================== 抓資料：上櫃 ====================

def fetch_tpex(date_str: str) -> pd.DataFrame:
    """上櫃三大法人。date_str: YYYYMMDD。無資料回傳空表。單位：張。
    回傳的 fields 欄位名稱都叫「買進/賣出/買賣超股數」無法區分，所以用位置取值
    （已用 2026/10/27 真實資料驗證）：
      [10] 外資合計買賣超   [13] 投信買賣超   [22] 自營商合計買賣超   [23] 三大法人合計
    """
    d = datetime.datetime.strptime(date_str, "%Y%m%d")
    roc = f"{d.year - 1911}/{d.month:02d}/{d.day:02d}"
    resp = requests.get(
        "https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php",
        params={"l": "zh-tw", "se": "EW", "t": "D", "d": roc, "o": "json"},
        headers=HEADERS, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    tables = data.get("tables") or []
    rows = tables[0].get("data") if tables else None
    if data.get("stat") != "ok" or not rows:
        return pd.DataFrame()
    if data.get("date") and str(data["date"]) != date_str:
        return pd.DataFrame()   # 該日無資料時，網站可能回傳別天的資料，不能收

    def n(x):
        try:
            return float(str(x).replace(",", ""))
        except ValueError:
            return float("nan")

    recs = []
    for r in rows:
        if len(r) < 24:
            continue
        recs.append({
            "stock_id": str(r[0]).strip(), "stock_name": str(r[1]).strip(), "market": "上櫃",
            "foreign_net": n(r[10]) / 1000, "trust_net": n(r[13]) / 1000,
            "dealer_net": n(r[22]) / 1000, "total_net": n(r[23]) / 1000,
        })
    out = pd.DataFrame(recs)
    if out.empty:
        return out
    out = out[out["stock_id"].str.fullmatch(r"[1-9]\d{3}")].dropna().reset_index(drop=True)
    _check_sums(out, "上櫃")
    return out


# ==================== 回補歷史 / 每日更新 ====================

def save_day(conn, date_display: str, df: pd.DataFrame):
    cur = conn.cursor()
    cur.executemany("""
        INSERT OR REPLACE INTO daily_institutional
        (date, stock_id, stock_name, market, foreign_net, trust_net, dealer_net, total_net)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, [(date_display, r.stock_id, r.stock_name, r.market, r.foreign_net,
           r.trust_net, r.dealer_net, r.total_net) for r in df.itertuples()])
    cur.execute("INSERT OR REPLACE INTO fetch_log (date, rows, fetched_at) VALUES (?, ?, ?)",
                (date_display, len(df), datetime.datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def update_history(conn, weekdays: int, today=None, sleep=None):
    """從今天往前掃 weekdays 個平日，補齊資料庫缺的日期。已抓過的日期會跳過。"""
    today = today or datetime.date.today()
    sleep = sleep or time.sleep
    logged = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT date, rows, fetched_at FROM fetch_log")}
    d, seen, fetched = today, 0, 0
    while seen < weekdays:
        if d.weekday() < 5:
            seen += 1
            disp = d.strftime("%Y-%m-%d")
            rows_n, at = logged.get(disp, (None, None))
            # 已有資料 → 完成。查無資料的日子，只有「在那天之後的日子查過」才確定是休市；
            # 當天（或更早、沒記錄時間）查無資料可能只是還沒公布，之後要再查一次。
            done = rows_n is not None and (rows_n > 0 or (at is not None and at[:10] > disp))
            if not done:
                api = d.strftime("%Y%m%d")
                try:
                    tw = fetch_twse(api)
                    sleep(config.REQUEST_DELAY_SECONDS)
                    tp = fetch_tpex(api)
                    sleep(config.REQUEST_DELAY_SECONDS)
                except Exception as e:
                    print(f"[警告] {disp} 抓取失敗，下次再試：{e!r}")
                else:
                    if tw.empty and tp.empty:
                        conn.execute("INSERT OR REPLACE INTO fetch_log (date, rows, fetched_at) VALUES (?, 0, ?)",
                                     (disp, datetime.datetime.now().isoformat(timespec="seconds")))
                        conn.commit()
                        print(f"  {disp} 無資料（休市或尚未公布）")
                    elif tw.empty or tp.empty:
                        print(f"[警告] {disp} 只有{'上櫃' if tw.empty else '上市'}有資料，"
                              f"視為尚未公布完整，下次再試")
                    else:
                        save_day(conn, disp, pd.concat([tw, tp], ignore_index=True))
                        fetched += 1
                        print(f"  {disp} 上市 {len(tw)} 檔 + 上櫃 {len(tp)} 檔 已寫入")
        d -= datetime.timedelta(days=1)
    return fetched


# ==================== 股價 / 大盤指數 / 本益比 ====================
# 來源（欄位皆已用 2026/10/28 真實回傳驗證）：
#   上市收盤行情＋大盤指數＋漲跌家數：https://www.twse.com.tw/exchangeReport/MI_INDEX（可指定日期）
#   上櫃收盤行情：https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php（可指定日期）
#   本益比/殖利率：證交所 OpenAPI BWIBBU_ALL、櫃買 OpenAPI tpex_mainboard_peratio_analysis（只有最新一天）

import re

NAN = float("nan")


def _num(x) -> float:
    """'1,234.50' / '+35.00' → 數字；'--'、''、'---' → NaN"""
    try:
        return float(str(x).replace(",", "").replace("+", "").strip())
    except ValueError:
        return NAN


def _sign_html(s) -> int:
    """證交所用 HTML 標漲跌：紅色 = 漲(+1)、綠色 = 跌(-1)、其他 = 0"""
    s = str(s)
    return 1 if "red" in s else (-1 if "green" in s else 0)


def _nn(x):
    """NaN → None（JSON 不能放 NaN）"""
    return None if x is None or (isinstance(x, float) and x != x) else x


def _table(tables, title_part):
    for tb in tables:
        if title_part in str(tb.get("title", "")):
            return tb
    return None


def fetch_twse_prices(date_str: str):
    """上市：回傳 (個股收盤 DataFrame, 大盤 dict)；該日無資料回傳 (空表, None)。"""
    resp = requests.get("https://www.twse.com.tw/exchangeReport/MI_INDEX",
                        params={"response": "json", "date": date_str, "type": "ALLBUT0999"},
                        headers=HEADERS, timeout=40)
    resp.raise_for_status()
    data = resp.json()
    if data.get("stat") != "OK" or not data.get("tables") or str(data.get("date")) != date_str:
        return pd.DataFrame(), None
    tables = data["tables"]

    # ---- 個股收盤行情 ----
    qt = _table(tables, "每日收盤行情")
    if not qt or not qt.get("data"):
        return pd.DataFrame(), None
    ix = {f: i for i, f in enumerate(qt["fields"])}
    recs = []
    for r in qt["data"]:
        sid = str(r[ix["證券代號"]]).strip()
        if not re.fullmatch(r"[1-9]\d{3}", sid):
            continue
        close = _num(r[ix["收盤價"]])
        diff = _num(r[ix["漲跌價差"]])
        sign = _sign_html(r[ix["漲跌(+/-)"]])
        if close != close or close <= 0:
            continue                       # 當天沒成交
        if diff != diff:
            change = NAN
        elif diff == 0:
            change = 0.0
        else:
            change = diff * sign if sign != 0 else NAN
        recs.append({"stock_id": sid, "market": "上市", "close": close, "change": change,
                     "volume_lots": _num(r[ix["成交股數"]]) / 1000})
    px = pd.DataFrame(recs)

    # ---- 大盤：加權指數、成交金額、漲跌家數 ----
    mk = {"index_close": None, "index_change": None, "index_pct": None,
          "turnover_yi": None, "up": None, "down": None, "flat": None}
    it = _table(tables, "價格指數(臺灣證券交易所)")
    if it:
        for r in it["data"]:
            if str(r[0]).strip() == "發行量加權股價指數":
                sign = _sign_html(r[2])
                mk["index_close"] = _nn(_num(r[1]))
                pts, pct = _num(r[3]), _num(r[4])
                mk["index_change"] = _nn(abs(pts) * sign) if pts == pts else None
                mk["index_pct"] = _nn(abs(pct) * sign) if pct == pct else None
    st = _table(tables, "大盤統計資訊")
    if st:
        for r in st["data"]:
            if "總計" in str(r[0]):
                v = _num(r[1])
                mk["turnover_yi"] = _nn(round(v / 1e8, 1)) if v == v else None
    bt = _table(tables, "漲跌證券數合計")
    if bt:
        for r in bt["data"]:
            label = str(r[0])
            m = re.match(r"[\d,]+", str(r[2]).strip())          # 第 3 欄 = 股票
            n = int(m.group(0).replace(",", "")) if m else None
            if label.startswith("上漲"):
                mk["up"] = n
            elif label.startswith("下跌"):
                mk["down"] = n
            elif label.startswith("持平"):
                mk["flat"] = n
    return px, mk


def fetch_tpex_prices(date_str: str) -> pd.DataFrame:
    """上櫃個股收盤行情（可指定日期的新版接口）；該日無資料回傳空表。"""
    d = datetime.datetime.strptime(date_str, "%Y%m%d")
    resp = requests.get(
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc",
        params={"date": f"{d.year}/{d.month:02d}/{d.day:02d}", "type": "EW", "response": "json"},
        headers=HEADERS, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    tables = data.get("tables") or []
    tb = tables[0] if tables else None
    if data.get("stat") != "ok" or not tb or not tb.get("data") or str(data.get("date")) != date_str:
        return pd.DataFrame()
    ix = {str(f).strip(): i for i, f in enumerate(tb["fields"])}  # 欄位名稱尾端有空白
    recs = []
    for r in tb["data"]:
        sid = str(r[ix["代號"]]).strip()
        if not re.fullmatch(r"[1-9]\d{3}", sid):
            continue
        close, change = _num(r[ix["收盤"]]), _num(r[ix["漲跌"]])
        if close != close or close <= 0:
            continue
        recs.append({"stock_id": sid, "market": "上櫃", "close": close, "change": change,
                     "volume_lots": _num(r[ix["成交股數"]]) / 1000})
    return pd.DataFrame(recs)


def update_prices(conn, max_days: int = 16, sleep=None):
    """為資料庫裡已有三大法人資料的最近 max_days 個交易日，補齊缺少的收盤價與大盤資料。"""
    sleep = sleep or time.sleep
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM daily_institutional ORDER BY date DESC LIMIT ?", (max_days,))]
    have = {r[0] for r in conn.execute("SELECT DISTINCT date FROM daily_price")}
    n = 0
    for disp in sorted(set(dates) - have, reverse=True):
        api = disp.replace("-", "")
        try:
            tw, mk = fetch_twse_prices(api)
            sleep(config.REQUEST_DELAY_SECONDS)
            tp = fetch_tpex_prices(api)
            sleep(config.REQUEST_DELAY_SECONDS)
        except Exception as e:
            print(f"[警告] {disp} 股價抓取失敗，下次再試：{e!r}")
            continue
        if tw.empty or tp.empty:
            print(f"[警告] {disp} 股價資料不完整（上市{len(tw)}、上櫃{len(tp)}），下次再試")
            continue
        df = pd.concat([tw, tp], ignore_index=True)
        cur = conn.cursor()
        cur.executemany(
            "INSERT OR REPLACE INTO daily_price (date, stock_id, market, close, change, volume_lots) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(disp, r.stock_id, r.market, r.close, _nn(r.change), r.volume_lots) for r in df.itertuples()])
        cur.execute(
            "INSERT OR REPLACE INTO daily_market (date, index_close, index_change, index_pct, "
            "turnover_yi, up, down, flat) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (disp, mk["index_close"], mk["index_change"], mk["index_pct"],
             mk["turnover_yi"], mk["up"], mk["down"], mk["flat"]))
        conn.commit()
        n += 1
        print(f"  {disp} 股價：上市 {len(tw)} 檔 + 上櫃 {len(tp)} 檔，加權指數 {mk['index_close']}")
    return n


def update_fundamentals(conn):
    """本益比、殖利率（官方只提供最新一天，每次整批覆蓋）。失敗就保留舊資料。"""
    rows = []
    try:
        r = requests.get("https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL", headers=HEADERS, timeout=40)
        r.raise_for_status()
        for x in r.json():
            rows.append((str(x["Code"]).strip(), _nn(_num(x.get("PEratio"))), _nn(_num(x.get("DividendYield"))),
                         str(x.get("Date"))))
        time.sleep(config.REQUEST_DELAY_SECONDS)
        r = requests.get("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
                         headers=HEADERS, timeout=40)
        r.raise_for_status()
        for x in r.json():
            rows.append((str(x["SecuritiesCompanyCode"]).strip(), _nn(_num(x.get("PriceEarningRatio"))),
                         _nn(_num(x.get("YieldRatio"))), str(x.get("Date"))))
    except Exception as e:
        print(f"[警告] 本益比/殖利率抓取失敗，沿用舊資料：{e!r}")
        return 0
    rows = [r for r in rows if re.fullmatch(r"[1-9]\d{3}", r[0])]
    if not rows:
        return 0
    conn.execute("DELETE FROM fundamentals")
    conn.executemany("INSERT OR REPLACE INTO fundamentals (stock_id, pe, yield_pct, as_of) VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    return len(rows)


# ==================== Stage A ====================

def classify_stage_a(conn, lookback_days: int = 10) -> pd.DataFrame:
    """
    以資料庫裡「最新一個交易日」為基準，逐檔判斷（只看外資）：
      ① 巨量：|今日| > |前10日均值| + 2×標準差
      ② 連續：連續 3 天以上同方向；5 天以上為強訊號
      分類：雙重符合 / 僅巨量 / 僅連續；兩者皆無則不列入
    前10日資料不足（<3 天）時不判巨量；剛開始累積資料的前幾天結果會偏少，屬正常。
    """
    df = pd.read_sql_query(
        "SELECT date, stock_id, stock_name, market, foreign_net FROM daily_institutional ORDER BY date",
        conn)
    # 舊資料庫可能含 0050、0056 等 4 位數 ETF，這裡一併排除（一般個股代號都是 1~9 開頭）
    df = df[df["stock_id"].str.fullmatch(r"[1-9]\d{3}")]
    if df.empty:
        return pd.DataFrame()
    latest = df["date"].max()
    results = []
    for stock_id, g in df.groupby("stock_id"):
        g = g.sort_values("date").reset_index(drop=True)
        if g["date"].iloc[-1] != latest or len(g) < 2:
            continue   # 最新交易日沒有這檔（停牌等）就略過
        today_net = float(g["foreign_net"].iloc[-1])

        window = g["foreign_net"].iloc[-(lookback_days + 1):-1]
        is_spike = False
        if len(window) >= 3:
            mean_v, std_v = window.mean(), window.std()
            is_spike = bool(std_v > 0 and abs(today_net) > abs(mean_v) + 2 * std_v
                            and abs(today_net) >= config.MIN_SPIKE_LOTS)

        direction = 1 if today_net > 0 else (-1 if today_net < 0 else 0)
        streak = 0
        if direction != 0 and abs(today_net) >= config.MIN_STREAK_DAY_LOTS:
            for v in reversed(g["foreign_net"].tolist()):
                same = (1 if v > 0 else -1 if v < 0 else 0) == direction
                if same and abs(v) >= config.MIN_STREAK_DAY_LOTS:
                    streak += 1
                else:
                    break
        is_streak = streak >= 3
        is_strong = streak >= 5

        if is_spike and is_streak:
            category = "雙重符合"
        elif is_spike:
            category = "僅巨量"
        elif is_streak:
            category = "僅連續"
        else:
            continue
        results.append({
            "stock_id": stock_id, "stock_name": g["stock_name"].iloc[-1],
            "market": g["market"].iloc[-1], "foreign_net": today_net,
            "direction": "buy" if direction > 0 else "sell",
            "streak_days": streak, "is_spike": is_spike, "is_streak": is_streak,
            "is_strong_streak": is_strong, "category": category,
        })
    return pd.DataFrame(results)


# ==================== 輸出給網頁 ====================

CATEGORY_RANK = {"雙重符合": 0, "僅巨量": 1, "僅連續": 2}


def build_payload(conn, candidates: pd.DataFrame, history_days: int = 14) -> dict:
    latest = conn.execute("SELECT MAX(date) FROM daily_institutional").fetchone()[0]
    scanned = conn.execute("SELECT COUNT(*) FROM daily_institutional WHERE date=? "
                           "AND stock_id GLOB '[1-9][0-9][0-9][0-9]'",
                           (latest,)).fetchone()[0] if latest else 0
    px = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT stock_id, close, change, volume_lots FROM daily_price WHERE date=?", (latest,))}
    fund = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT stock_id, pe, yield_pct FROM fundamentals")}
    stocks = []
    if not candidates.empty:
        cand = candidates.copy()
        cand["_rank"] = cand["category"].map(CATEGORY_RANK)
        cand["_abs"] = cand["foreign_net"].abs()
        cand = cand.sort_values(["_rank", "_abs"], ascending=[True, False])
        for r in cand.itertuples():
            h = pd.read_sql_query(
                "SELECT date, foreign_net, trust_net, dealer_net, total_net FROM daily_institutional "
                "WHERE stock_id=? ORDER BY date DESC LIMIT ?", conn, params=(r.stock_id, history_days))
            h = h.sort_values("date")
            t = conn.execute("SELECT trust_net, dealer_net FROM daily_institutional "
                             "WHERE stock_id=? AND date=?", (r.stock_id, latest)).fetchone()
            hist_px = dict(conn.execute("SELECT date, close FROM daily_price WHERE stock_id=?", (r.stock_id,)))
            close, change, vol = px.get(r.stock_id, (None, None, None))
            prev = round(close - change, 2) if close is not None and change is not None else None
            pct = round(change / prev * 100, 2) if prev and prev > 0 else None
            pe, yld = fund.get(r.stock_id, (None, None))
            stocks.append({
                "id": r.stock_id, "name": r.stock_name, "market": r.market,
                "closePrice": close, "prevClose": prev, "changePct": pct,
                "volume": round(vol) if vol is not None else None,
                "pe": pe, "dividendYield": yld,
                "direction": r.direction, "category": r.category,
                "branch": load_branch(conn, latest, r.stock_id, r.direction),
                "isSpike": bool(r.is_spike), "isStreak": bool(r.is_streak),
                "isStrongStreak": bool(r.is_strong_streak), "streakDays": int(r.streak_days),
                "foreignNet": round(r.foreign_net, 1),
                "trustNet": round(t[0], 1) if t else None,
                "dealerNet": round(t[1], 1) if t else None,
                "history": [{"date": x.date, "foreign": round(x.foreign_net, 1),
                             "trust": round(x.trust_net, 1), "dealer": round(x.dealer_net, 1),
                             "total": round(x.total_net, 1), "price": hist_px.get(x.date)}
                            for x in h.itertuples()],
            })
    # 全市場外資概況（只算一般個股，單位：張）
    mk = conn.execute(
        "SELECT COALESCE(SUM(foreign_net),0), COALESCE(SUM(trust_net),0), COALESCE(SUM(dealer_net),0), "
        "COALESCE(SUM(total_net),0), COALESCE(SUM(foreign_net>0),0), COALESCE(SUM(foreign_net<0),0), "
        "COALESCE(SUM(foreign_net=0),0) FROM daily_institutional "
        "WHERE date=? AND stock_id GLOB '[1-9][0-9][0-9][0-9]'", (latest,)).fetchone() if latest else (0,) * 7
    # 大盤（加權指數、成交金額、漲跌家數）；沒有就是 None
    dm = conn.execute("SELECT index_close, index_change, index_pct, turnover_yi, up, down, flat "
                      "FROM daily_market WHERE date=?", (latest,)).fetchone() if latest else None
    dm = dm or (None,) * 7
    # 全部個股的 名稱/收盤/昨收，給「我的損益」查任何一檔的現價用
    quotes = {}
    for sid, name, close, change in conn.execute(
            "SELECT i.stock_id, i.stock_name, p.close, p.change FROM daily_institutional i "
            "JOIN daily_price p ON p.date=i.date AND p.stock_id=i.stock_id WHERE i.date=?", (latest,)):
        quotes[sid] = [name, close, round(close - change, 2) if change is not None else None]
    return {
        "generatedAt": datetime.datetime.now().isoformat(timespec="seconds"),
        "dataDate": latest, "scannedCount": scanned,
        "market": {"foreignNet": round(mk[0], 1), "trustNet": round(mk[1], 1),
                   "dealerNet": round(mk[2], 1), "totalNet": round(mk[3], 1),
                   "buyers": int(mk[4]), "sellers": int(mk[5]), "flat": int(mk[6]),
                   "indexClose": dm[0], "indexChange": dm[1], "indexPct": dm[2],
                   "turnoverYi": dm[3], "advancers": dm[4], "decliners": dm[5], "unchanged": dm[6]},
        "quotes": quotes,
        "params": {"minSpikeLots": config.MIN_SPIKE_LOTS, "minStreakDayLots": config.MIN_STREAK_DAY_LOTS,
                   "branchMinPartners": config.BRANCH_MIN_PARTNERS,
                   "branchGsMaxRank": config.BRANCH_GS_MAX_RANK, "branchGsMinLots": config.BRANCH_GS_MIN_LOTS},
        "stocks": stocks,
    }


def export_files(payload: dict):
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    with open(config.OUTPUT_JSON_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    # 直接雙擊 .html 時（file://），瀏覽器不讓網頁讀 .json，所以另存成 .js 用 <script> 載入
    with open(config.OUTPUT_JS_PATH, "w", encoding="utf-8") as f:
        f.write("window.STOCK_DATA = " + text + ";\n")


# ==================== Stage B：券商分點（富邦 e 財網公開頁面）====================

BRANCH_URL = "https://fubon-ebrokerdj.fbs.com.tw/z/zc/zco/zco.djhtm?a={}"


def _int(x) -> int:
    return int(str(x).replace(",", "").strip())


def parse_branch_page(html: str):
    """解析「券商分點進出」頁。回傳 (頁面日期 'YYYY-MM-DD', 買超列表, 賣超列表)。
    每個列表元素 = (券商名稱, 買進張, 賣出張, 買賣超張)；買賣超一律為正數（方向看列表）。
    解析不出來或合計對不上就丟 ValueError，避免把壞資料存進去。"""
    m = re.search(r"最後更新日：\s*(\d{4})/(\d{2})/(\d{2})", html)
    if not m:
        raise ValueError("找不到頁面日期（網站可能改版或被擋）")
    page_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    num = re.compile(r"^-?[\d,]+$")
    buys, sells = [], []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.I | re.S):
        cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).replace("&nbsp;", " ").strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.I | re.S)]
        if len(cells) != 10:
            continue
        for lst, c in ((buys, cells[0:4]), (sells, cells[5:9])):
            if c[0] and all(num.match(v) for v in c[1:]):
                lst.append((c[0], _int(c[1]), _int(c[2]), _int(c[3])))
    tot = {}
    for key, label in (("buy", "合計買超張數"), ("sell", "合計賣超張數")):
        mt = re.search(label + r"</td>\s*<td[^>]*>\s*([\d,]+)", html, flags=re.I)
        if mt:
            tot[key] = _int(mt.group(1))
    for key, lst in (("buy", buys), ("sell", sells)):
        if key in tot:
            diff = abs(sum(x[3] for x in lst) - tot[key])
            if diff > max(3, tot[key] * 0.02):
                raise ValueError(f"{'買' if key == 'buy' else '賣'}超合計對不上（列表 {sum(x[3] for x in lst)}，頁面 {tot[key]}）")
    if not buys and not sells and tot.get("buy", 0) + tot.get("sell", 0) > 0:
        raise ValueError("頁面有合計但解析不到任何券商（網站可能改版）")
    return page_date, buys, sells


def fetch_branch(stock_id: str):
    resp = requests.get(BRANCH_URL.format(stock_id), headers=HEADERS, timeout=30)
    resp.raise_for_status()
    raw = resp.content
    for enc in ("utf-8", "big5hkscs", "cp950"):
        try:
            html = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        html = raw.decode("utf-8", "replace")
    if "Just a moment" in html or "cf-chl" in html:
        raise ValueError("被網站的機器人驗證擋住")
    return parse_branch_page(html)


def update_branches(conn, stock_ids, data_date: str, sleep=None):
    """為候選股抓當日分點（只抓還沒有的）。頁面日期不等於資料日期（分點尚未更新）就整批延後。"""
    sleep = sleep or time.sleep
    done = {r[0] for r in conn.execute("SELECT stock_id FROM branch_log WHERE date=?", (data_date,))}
    todo = [s for s in stock_ids if s not in done]
    if not todo:
        return 0
    print(f"  分點：{len(todo)} 檔待抓（已有 {len(done)} 檔）")
    saved = fails = 0
    for sid in todo:
        try:
            page_date, buys, sells = fetch_branch(sid)
        except Exception as e:
            fails += 1
            print(f"[警告] {sid} 分點抓取失敗，下次再試：{e}")
            if fails >= 5:
                print("[警告] 連續失敗太多次，這次先停止，下次排程再試")
                break
            sleep(config.BRANCH_DELAY_SECONDS)
            continue
        if page_date != data_date:
            print(f"  分點資料尚未更新（網站是 {page_date}，需要 {data_date}），約 18:30 後才會有，下次排程再試")
            break
        fails = 0
        cur = conn.cursor()
        cur.execute("DELETE FROM branch_flow WHERE date=? AND stock_id=?", (data_date, sid))
        for side, lst in (("buy", buys), ("sell", sells)):
            cur.executemany("INSERT INTO branch_flow VALUES (?,?,?,?,?,?,?,?)",
                            [(data_date, sid, side, i, n, b, sl, net) for i, (n, b, sl, net) in enumerate(lst, 1)])
        cur.execute("INSERT OR REPLACE INTO branch_log VALUES (?,?,?,?)",
                    (data_date, sid, len(buys) + len(sells), datetime.datetime.now().isoformat(timespec="seconds")))
        conn.commit()
        saved += 1
        sleep(config.BRANCH_DELAY_SECONDS)
    print(f"  分點：本次新增 {saved} 檔")
    return saved


def evaluate_branch(buys, sells, direction: str) -> dict:
    """依外資方向判斷：高盛要在同方向的前 N 名（且買賣超至少 M 張），
    並且至少 K 家指定外資券商也在同方向。N、M、K 見 config.py。"""
    same = buys if direction == "buy" else sells
    other = sells if direction == "buy" else buys
    must = config.BRANCH_MUST_INCLUDE
    is_gs = lambda x: any(k in x[0] for k in must)
    gs_any = next((x for x in same if is_gs(x)), None)
    gs_rank = same.index(gs_any) + 1 if gs_any else None
    gs_weak = bool(gs_any) and (gs_rank > config.BRANCH_GS_MAX_RANK or gs_any[3] < config.BRANCH_GS_MIN_LOTS)
    gs = gs_any if gs_any and not gs_weak else None
    gs_opp = next((x for x in other if is_gs(x)), None)
    partners = [x for x in same if x is not gs_any and not is_gs(x)
                and any(k in x[0] for k in config.BRANCH_PARTNERS)]
    ok = gs is not None and len(partners) >= config.BRANCH_MIN_PARTNERS
    row = lambda x: {"name": x[0], "buy": x[1], "sell": x[2], "net": x[3]}
    found = gs_any or gs_opp
    return {
        "status": "ok" if ok else "no",
        "gsSide": direction if gs_any else (("sell" if direction == "buy" else "buy") if gs_opp else None),
        "gsNet": found[3] if found else None,
        "gsRank": gs_rank, "gsWeak": gs_weak,
        "partners": [row(x) for x in partners],
        "buy": [row(x) for x in buys[:10]], "sell": [row(x) for x in sells[:10]],
    }


def load_branch(conn, date: str, stock_id: str, direction: str):
    """從資料庫取出該股當日分點並判斷；沒抓過就回 None（網頁顯示「未取得」）。"""
    if not conn.execute("SELECT 1 FROM branch_log WHERE date=? AND stock_id=?", (date, stock_id)).fetchone():
        return None
    q = lambda side: [(r[0], r[1], r[2], r[3]) for r in conn.execute(
        "SELECT broker, buy, sell, net FROM branch_flow WHERE date=? AND stock_id=? AND side=? ORDER BY rank",
        (date, stock_id, side))]
    return evaluate_branch(q("buy"), q("sell"), direction)


# ==================== LINE ====================

def build_line_text(payload: dict) -> str:
    stocks = payload["stocks"]
    key = lambda s: (CATEGORY_RANK[s["category"]], -abs(s["foreignNet"]))
    buys = sorted([s for s in stocks if s["direction"] == "buy"], key=key)[:10]
    sells = sorted([s for s in stocks if s["direction"] == "sell"], key=key)[:10]

    def line(i, s):
        star = "★" if s["category"] == "雙重符合" else ""
        return f"{i}. {star}{s['id']} {s['name']} {s['foreignNet']:+,.0f}張 連{s['streakDays']}天"

    out = [f"📊 {payload['dataDate']} 外資籌碼日報", "", "🔴 外資買超 Top10"]
    out += [line(i, s) for i, s in enumerate(buys, 1)] or ["（無）"]
    out += ["", "🟢 外資賣超 Top10"]
    out += [line(i, s) for i, s in enumerate(sells, 1)] or ["（無）"]
    out += ["", "★=巨量且連續。分點請自行確認。"]
    return "\n".join(out)


def send_line_message(payload: dict):
    resp = requests.post(
        "https://api.line.me/v2/bot/message/push",
        headers={"Authorization": f"Bearer {config.LINE_CHANNEL_ACCESS_TOKEN}",
                 "Content-Type": "application/json"},
        data=json.dumps({"to": config.LINE_GROUP_ID,
                         "messages": [{"type": "text", "text": build_line_text(payload)}]}),
        timeout=15)
    print("LINE 推播成功" if resp.status_code == 200
          else f"[警告] LINE 推播失敗：{resp.status_code} {resp.text}")


# ==================== 主流程 ====================

def main():
    conn = init_db()
    print("=== 更新三大法人資料（上市+上櫃，自動補齊缺的日期）===")
    update_history(conn, config.BACKFILL_WEEKDAYS)

    print("=== 更新股價與大盤指數 ===")
    update_prices(conn)
    n_f = update_fundamentals(conn)
    print(f"  本益比/殖利率 {n_f} 檔")

    print("=== Stage A 篩選 ===")
    cands = classify_stage_a(conn)

    print("=== Stage B：券商分點（富邦 e 財網）===")
    latest = conn.execute("SELECT MAX(date) FROM daily_institutional").fetchone()[0]
    if latest and not cands.empty:
        try:
            update_branches(conn, list(cands["stock_id"]), latest)
        except Exception as e:   # 分點失敗不能影響其他資料
            print(f"[警告] 分點更新失敗，其餘資料照常輸出：{e}")
    payload = build_payload(conn, cands)
    counts = cands["category"].value_counts().to_dict() if not cands.empty else {}
    print(f"資料日期 {payload['dataDate']}，掃描 {payload['scannedCount']} 檔，候選 {len(cands)} 檔 {counts}")

    export_files(payload)
    print(f"已輸出 {config.OUTPUT_JSON_PATH} / {config.OUTPUT_JS_PATH}")

    if config.ENABLE_LINE_NOTIFY and payload["stocks"]:
        send_line_message(payload)
    conn.close()
    print("=== 完成 ===")


if __name__ == "__main__":
    main()
