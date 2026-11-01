# -*- coding: utf-8 -*-
"""使用者設定檔：改這裡就好，不用動 main.py"""

# SQLite 資料庫檔案（累積每日三大法人資料）
DB_PATH = "chips.db"

# 網頁要讀的資料檔（main.py 每天會更新這兩個檔，網頁與它們放在同一個資料夾）
OUTPUT_JSON_PATH = "data.json"
OUTPUT_JS_PATH = "data.js"   # 給「直接用瀏覽器開 .html」用（file:// 打開時讀不了 json）

# 每次請求之間的等待秒數（對官方網站客氣一點，避免被擋）
REQUEST_DELAY_SECONDS = 3

# 回補歷史資料：往前看幾個「平日」（約等於 14~19 個交易日，Stage A 需要至少 11 天）
BACKFILL_WEEKDAYS = 20

# ---- Stage A 最低門檻（單位：張）。0 = 不設門檻（會有大量小額雜訊）----
# 用 2026/10/27 真實資料試算（掃描 1,863 檔）：
#   0/0 → 688 檔   0/100 → 282 檔   500/100 → 153 檔   500/300 → 101 檔   1000/500 → 67 檔
MIN_SPIKE_LOTS = 500        # 巨量：今日外資買賣超絕對值至少要有這麼多張
MIN_STREAK_DAY_LOTS = 100   # 連續：連續的每一天，買賣超絕對值都至少要有這麼多張

# ---- Stage B：券商分點自動判斷（來源：富邦 e 財網公開頁面，每檔股票 1 次請求）----
# 規則：外資買超的股票 → 高盛要在「買超前 15 名」；外資賣超 → 高盛要在「賣超前 15 名」。
# 另外至少要有 BRANCH_MIN_PARTNERS 家「BRANCH_PARTNERS 名單」裡的券商也在同方向。
# 名單是用「券商名稱包含的字」比對，可自行增減。想改成「任何其他券商都算」就把 BRANCH_PARTNERS 設成 [""]。
BRANCH_MUST_INCLUDE = ["高盛"]
BRANCH_PARTNERS = ["摩根大通", "摩根士丹利", "美林", "花旗環球", "瑞銀", "野村", "麥格理",
                   "德意志", "匯豐", "瑞士信貸", "法興", "巴克萊", "大和國泰", "星展"]
BRANCH_MIN_PARTNERS = 1     # 至少幾家指定外資券商也在同方向
BRANCH_GS_MAX_RANK = 15     # 高盛要排在同方向的前幾名（最大 15）
BRANCH_GS_MIN_LOTS = 0      # 高盛的買（賣）超至少幾張
BRANCH_DELAY_SECONDS = 2   # 每檔之間等幾秒（約 130 檔 ≈ 4~5 分鐘）

# LINE 推播（先關閉；之後建好 LINE 官方帳號再開）
ENABLE_LINE_NOTIFY = False
LINE_CHANNEL_ACCESS_TOKEN = ""
LINE_GROUP_ID = ""
