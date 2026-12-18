#!/usr/bin/env python3
"""抓財政部統計處「海關進出口貿易統計」出口資料，給 export 網頁用（放在 booth repo，跟 ETF 成分強弱台同一套做法）。

資料來源：https://web02.mof.gov.tw/njswww/（財政部共通性查詢）
  - i8121 主要貨品別出口
  - i8111 洲別／國別出口
  - i9203 國家/地區 × 貨品細分類交叉表（網站限制每次最多 8 個國家 × 20 項貨品，照限制分批查）
  - i8201 國家/地區 × 主要貨品大類交叉表（同樣分批）

輸出（存回 repo，網頁直接讀）：
  exportdata/export_data.json   全部資料
  exportdata/meta.json          更新時間、資料到哪個月
  exportdata/health.json        最近幾次雲端執行紀錄（網頁「叫雲端重抓」用來判斷跑完沒）

什麼時候會真的重抓（每次約 20 分鐘）：
  - 財政部出了新的月份
  - 每月 16 日以後還沒重抓過（財政部約 15–18 日公布修正後的正式數字）
  - 手動按 Run workflow、網頁按「叫雲端立刻重抓」、或改了程式
  其他時候只花幾秒檢查一下就結束。
"""
import datetime as dt
import json
import os
import re
import sys
import time
from html.parser import HTMLParser

import requests

BASE = "https://web02.mof.gov.tw/njswww/webMain.aspx"
START = "10501"          # 民國 105 年 1 月 = 2016-01
OUT_DIR = "exportdata"
CROSS_COUNTRIES = 75     # i9203 統計項（國家/地區）數量
CROSS_GOODS = 56         # i9203 複分類（貨品細分類）數量
CROSS2_COUNTRIES = 75    # i8201 統計項（國家/地區）數量
CROSS2_GOODS = 42        # i8201 複分類（主要貨品大類＋細項）數量
LIMIT_C, LIMIT_G = 8, 20 # 網站每次查詢上限：8 個國家 × 20 項貨品
SLEEP = 3                # 每次查詢之間休息幾秒，別給網站太大負擔
RECENT_MONTHS = 24       # 平常只重抓最近幾個月（第一次或名單變了才全部重抓）

S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (export dashboard updater)"


class Rows(HTMLParser):
    """把 HTML 表格拆成一列一列，每格記下文字、是不是 th、colspan。"""

    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            a = dict(attrs)
            try:
                span = int(a.get("colspan") or 1)
            except ValueError:
                span = 1
            self.cell = {"th": tag == "th", "span": span, "text": ""}

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.cell["text"] = re.sub(r"\s+", " ", self.cell["text"].replace("\u3000", " ")).strip()
            self.row.append(self.cell)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell["text"] += data


YM = re.compile(r"^(\d{2,3})年\s*(\d{1,2})月$")


def month_key(label):
    m = YM.match(label)
    if not m:
        return None
    return f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}"


def num(s):
    s = s.replace(",", "").strip()
    if s in ("", "-", "－", "...", "…"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def get(params, tries=4, fatal=True):
    for i in range(tries):
        try:
            r = S.get(BASE, params=params, timeout=180)
            r.raise_for_status()
            r.encoding = "utf-8"
            if "查詢結果" not in r.text:
                raise RuntimeError("網站沒有回傳查詢結果（可能參數錯誤或超過查詢上限）")
            return r.text
        except Exception as e:  # noqa: BLE001
            print(f"  第 {i + 1} 次失敗：{e}", file=sys.stderr)
            time.sleep(10 * (i + 1))
    if fatal:
        raise SystemExit("連續失敗，停止更新（舊的資料保留不動）")
    return None


def parse_simple(html):
    """單層表頭：回傳 (欄名, {月份: [值...]})。"""
    names, data = None, {}
    for row in Rows_feed(html):
        first = row[0]["text"] if row else ""
        mk = month_key(first)
        if mk:
            data[mk] = [num(c["text"]) for c in row[1:]]
        elif row and len(row) > 2 and not first:
            names = [c["text"] for c in row[1:]]
    if not names:
        raise SystemExit("看不懂表格欄名，網站格式可能改了")
    return names, data


def parse_cross(html):
    """兩層表頭（國家 → 貨品）：回傳 {(國家, 貨品): {月份: 值}}。"""
    out, countries, goods, expect_country = {}, [], [], True
    for row in Rows_feed(html):
        if not row:
            continue
        first = row[0]["text"]
        mk = month_key(first)
        if mk:
            expect_country = True
            for (c, g), cell in zip(zip(countries, goods), row[1:]):
                out.setdefault((c, g), {})[mk] = num(cell["text"])
            continue
        if first or len(row) < 2 or not any(c["text"] for c in row[1:]):
            continue
        labels = []
        for c in row[1:]:
            labels += [c["text"]] * c["span"]
        if expect_country:
            countries, expect_country = labels, False
        else:
            goods = labels
    return out


def Rows_feed(html):
    p = Rows()
    p.feed(html)
    return p.rows


def roc(d):
    return f"{d.year - 1911}{d.month:02d}"


def clean(s):
    s = re.sub(r"\s*\(全選\)", "", s)
    return re.sub(r"\(註\d+\)", "", s).strip()


def prev_month(d, n=1):
    y, m = d.year, d.month - n
    while m <= 0:
        y, m = y - 1, m + 12
    return dt.date(y, m, 1)


def detect_latest():
    """問財政部最新有到哪個月（只查一個月、一個欄位，幾秒鐘）。"""
    today = dt.date.today()
    for n in (1, 2, 3):
        d = prev_month(today, n)
        html = get(dict(sys="220", ym=roc(d), ymt=roc(d), kind="21", type="1", cycle="1", outmode="0",
                        compmode="00", outkind="1", utf="1", funid="i8121", fld0="1", codlst0="11"), tries=2, fatal=False)
        if html:
            try:
                _, data = parse_simple(html)
            except SystemExit:
                continue
            if f"{d.year}-{d.month:02d}" in data:
                return d
    raise SystemExit("問不到財政部最新月份，可能網站暫時有問題")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:  # noqa: BLE001
        return default


def write_health(note, full, ok=True):
    path = os.path.join(OUT_DIR, "health.json")
    h = read_json(path, {"runs": []})
    h["runs"] = ([{"t": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   "trigger": os.environ.get("GITHUB_EVENT_NAME", "manual"), "full": full, "note": note, "ok": ok}]
                 + h.get("runs", []))[:20]
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(h, fp, ensure_ascii=False, indent=1)


def fetch_all(start, end):
    common = dict(sys="220", ym=start, ymt=end, kind="21", type="1", cycle="1",
                  outmode="0", compmode="00", outkind="1", utf="1")

    print("1/4 主要貨品別出口…")
    g_names, g_data = parse_simple(get({**common, "funid": "i8121", "fld0": "1", "codlst0": "1" * 60}))
    time.sleep(SLEEP)

    print("2/4 洲別／國別出口…")
    c_names, c_data = parse_simple(get({**common, "funid": "i8111", "fld0": "1", "codlst0": "1" * 300}))
    c_names = [n.replace("/ 出口", "").replace("/出口", "").strip() for n in c_names]
    time.sleep(SLEEP)

    print("3/4 國家 × 貨品細分類（分批）…")
    cross = {}
    for f in range(0, CROSS_COUNTRIES, LIMIT_C):
        for g in range(0, CROSS_GOODS, LIMIT_G):
            nf, ng = min(LIMIT_C, CROSS_COUNTRIES - f), min(LIMIT_G, CROSS_GOODS - g)
            print(f"  國家 {f + 1}-{f + nf}、貨品 {g + 1}-{g + ng}")
            html = get({**common, "funid": "i9203", "fldspc": f"{f},{nf},", "codspc0": f"{g},{ng},"})
            cross.update(parse_cross(html))
            time.sleep(SLEEP)

    print("4/4 國家 × 主要貨品大類（分批，給「其他」拆大類用）…")
    cross2 = {}
    for f in range(0, CROSS2_COUNTRIES, LIMIT_C):
        for g in range(0, CROSS2_GOODS, LIMIT_G):
            nf, ng = min(LIMIT_C, CROSS2_COUNTRIES - f), min(LIMIT_G, CROSS2_GOODS - g)
            print(f"  國家 {f + 1}-{f + nf}、大類 {g + 1}-{g + ng}")
            html = get({**common, "funid": "i8201", "fldspc": f"{f},{nf},", "codspc0": f"{g},{ng},"})
            cross2.update(parse_cross(html))
            time.sleep(SLEEP)

    months = sorted(set(g_data) & set(c_data))
    if not months:
        raise SystemExit("沒有抓到任何月份")
    xc, xg = [], []
    for c, g in cross:
        if c not in xc:
            xc.append(c)
        if g not in xg:
            xg.append(g)

    yc, yg = [], []
    for c, g in cross2:
        if c not in yc:
            yc.append(c)
        if g not in yg:
            yg.append(g)

    r1 = lambda v: round(v, 1)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    data = {
        "updated": now,
        "source": "財政部統計處 海關進出口貿易統計（web02.mof.gov.tw/njswww）",
        "unit": "百萬美元",
        "months": months,
        "goods": {"names": g_names, "values": [[r1(v) for v in g_data[m]] for m in months]},
        # 國別表單位是千美元 → 換成百萬美元
        "countries": {"names": c_names, "values": [[r1(v / 1000) for v in c_data[m]] for m in months]},
        "cross": {
            "countries": [clean(c) for c in xc],
            "goods": [clean(g) for g in xg],
            # 千美元 → 百萬美元；values[國家][月份][貨品]
            "values": [[[r1(cross.get((c, g), {}).get(m, 0) / 1000) for g in xg] for m in months] for c in xc],
        },
        # 國家 × 主要貨品大類（單位同上，百萬美元）；給「其他」拆大類用
        "cross2": {
            "countries": [clean(c) for c in yc],
            "goods": [clean(g) for g in yg],
            "values": [[[r1(cross2.get((c, g), {}).get(m, 0) / 1000) for g in yg] for m in months] for c in yc],
        },
    }
    return data


def merge(old, new):
    """把新抓的月份接到舊資料上（同一個月份以新的為準）。名單對不上就回傳 None。"""
    for k in ("goods", "countries"):
        if old[k]["names"] != new[k]["names"]:
            return None
    for k in ("cross", "cross2"):
        if old[k]["countries"] != new[k]["countries"] or old[k]["goods"] != new[k]["goods"]:
            return None
    nm = set(new["months"])
    keep = [i for i, m in enumerate(old["months"]) if m not in nm]
    months = [old["months"][i] for i in keep] + new["months"]
    order = sorted(range(len(months)), key=lambda i: months[i])
    def cat(ov, nv):
        rows = [ov[i] for i in keep] + nv
        return [rows[i] for i in order]
    out = dict(new)
    out["months"] = [months[i] for i in order]
    for k in ("goods", "countries"):
        out[k] = {"names": new[k]["names"], "values": cat(old[k]["values"], new[k]["values"])}
    for k in ("cross", "cross2"):
        out[k] = {"countries": new[k]["countries"], "goods": new[k]["goods"],
                  "values": [cat(o, n) for o, n in zip(old[k]["values"], new[k]["values"])]}
    return out



# ===== 關稅：每個月更新一次 =====
# 1) WTO《World Tariff Profiles》各國各類貨品平均稅率（WTO 每年更新一次，檔名固定）
# 2) 美國對台灣的特別關稅（301／232）是政策，沒辦法自動讀；改成每月查美國《聯邦公報》
#    有沒有提到台灣的新關稅公告，有的話網頁跳提醒。稅率本身放在 exportdata/tariff_us.json，可以手動改。
TARIFF_FILE = os.path.join(OUT_DIR, "tariffs.json")
US_FILE = os.path.join(OUT_DIR, "tariff_us.json")
WTO_URL = "https://www.wto.org/english/res_e/statis_e/daily_update_e/tariff_profiles/{}_e.pdf"
WTO_CODES = ["US", "CN", "HK", "JP", "KR", "SG", "VN", "MY", "TH", "PH", "ID", "KH", "MM", "IN", "PK", "BD", "LK",
             "AU", "NZ", "CA", "MX", "BR", "CL", "PE", "GB", "CH", "TR", "SA", "AE", "KW", "QA", "ZA", "NG", "KE",
             "RU", "UA", "IL", "OM", "NP", "BN", "LA", "KZ", "AO", "PG", "E28"]
WTO_GROUPS = ["Fruits and vegetables", "Fish and fish", "Minerals and metals", "Petroleum", "Chemicals", "Wood, paper",
              "Textiles", "Clothing", "Rubber, leather", "Mechanical, office", "Electrical machinery",
              "Transport equipment", "Other Manufactures"]
US_DEFAULT = {
    "updated": "2026-12-18",
    "general": 10, "generalNote": "強迫勞動 301：10%（不疊加原本稅率）",
    "next": 15, "nextNote": "產能過剩 301 建議 15%（不疊加），公聽會 2027/1/25 起，2027 年初定案；美方保留最高 25% 備案",
    "steel": 50, "steelNote": "鋼鐵、鋁、銅和製品（含螺絲扣件）：232 關稅 50%",
    "autoParts": 15, "autoPartsNote": "汽車零件：232 台美協議 15%",
}


def parse_wto_pdf(blob):
    """讀 WTO 國家資料頁第 1 頁，回傳 13 類的「MFN 實施稅率平均」。讀不懂回傳 None。"""
    import io
    import pdfplumber
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        words = pdf.pages[0].extract_words(use_text_flow=False, keep_blank_chars=False)
    num = re.compile(r"^\d+(\.\d+)?$")
    # 同一行的字串起來，找類別名稱的位置
    lines = {}
    for w in words:
        lines.setdefault(round(w["top"]), []).append(w)
    labels = []
    for top, ws in lines.items():
        ws.sort(key=lambda w: w["x0"])
        text = " ".join(w["text"] for w in ws if not num.match(w["text"]))
        labels.append((top, text))
    nums = [w for w in words if num.match(w["text"])]
    cx = lambda w: (w["x0"] + w["x1"]) / 2

    def row_nums(top):
        return sorted([w for w in nums if abs(w["top"] - top) < 4], key=cx)

    def find(label):
        for top, text in labels:
            if text.strip().startswith(label):
                return top
        return None

    ft = find("Fruits and vegetables")
    if ft is None:
        return None
    ref = row_nums(ft)
    if len(ref) < 9:
        ref = row_nums(ft + 9)
    if len(ref) < 9:
        return None
    col = cx(ref[4])                     # 第 5 欄＝MFN 實施稅率平均
    out = []
    for g in WTO_GROUPS:
        top = find(g)
        if top is None:
            out.append(None)
            continue
        cand = [w for w in nums if top - 4 <= w["top"] <= top + 12 and abs(cx(w) - col) < 10]
        cand.sort(key=lambda w: abs(w["top"] - top))
        out.append(float(cand[0]["text"]) if cand else None)
    if sum(v is not None for v in out) < 10:
        return None
    return out


def us_alerts(since):
    """美國聯邦公報：since 之後提到 Taiwan、而且跟 301／232／關稅有關的公告"""
    url = "https://www.federalregister.gov/api/v1/documents.json"
    params = {"conditions[term]": "Taiwan tariff", "conditions[publication_date][gte]": since,
              "per_page": 50, "order": "newest", "fields[]": ["title", "html_url", "publication_date", "type"]}
    r = requests.get(url, params=params, timeout=60)
    r.raise_for_status()
    hits = []
    for d in r.json().get("results", []):
        t = d.get("title", "")
        if re.search(r"Section 301|Section 232|Reciprocal", t, re.I) and not re.search(r"Antidumping|Countervailing", t, re.I):
            hits.append({"date": d.get("publication_date"), "title": t, "url": d.get("html_url")})
    return hits


def update_tariffs():
    old = read_json(TARIFF_FILE, {})
    month = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
    if not os.path.exists(US_FILE):
        with open(US_FILE, "w", encoding="utf-8") as fp:
            json.dump(US_DEFAULT, fp, ensure_ascii=False, indent=1)
    if old.get("checked", "")[:7] == month and not old.get("failed") and not os.environ.get("FULL"):
        print("關稅：這個月已經更新過")
        return
    rates, fail, why = dict(old.get("rates", {})), [], {}
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
           "Accept": "application/pdf,*/*", "Accept-Language": "en-US,en;q=0.9",
           "Referer": "https://www.wto.org/english/res_e/publications_e/world_tariff_profiles25_e.htm"}
    for c in WTO_CODES:
        try:
            r = requests.get(WTO_URL.format(c), timeout=60, headers=hdr)
            if r.status_code != 200 or not r.content[:5] == b"%PDF-":
                why[c] = f"HTTP {r.status_code} {r.headers.get('content-type', '')} {r.content[:60]!r}"
                fail.append(c)
                continue
            v = parse_wto_pdf(r.content)
            if v:
                rates["EU" if c == "E28" else c] = v
            else:
                why[c] = "讀得到 PDF 但看不懂表格"
                fail.append(c)
        except Exception as e:
            why[c] = repr(e)[:200]
            fail.append(c)
        time.sleep(1)
    alerts = old.get("usAlerts", [])
    alerts = [x for x in alerts if re.search(r"Section 301|Section 232|Reciprocal", x.get("title", ""), re.I)
              and not re.search(r"Antidumping|Countervailing", x.get("title", ""), re.I)]
    try:
        since = old.get("checked", "2026-12-01")[:10]
        new = us_alerts(since)
        seen = {a["url"] for a in alerts}
        alerts = ([a for a in new if a["url"] not in seen] + alerts)[:20]
    except Exception as e:
        print("聯邦公報查詢失敗", e)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    ok = len(fail) < len(WTO_CODES) / 2
    out = {"checked": now if ok else old.get("checked", ""), "lastTry": now, "why": why, "source": "WTO World Tariff Profiles（每年更新）", "groups": WTO_GROUPS,
           "rates": rates, "failed": fail, "usAlerts": alerts}
    with open(TARIFF_FILE, "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, separators=(",", ":"))
    print(f"關稅：更新 {len(rates)} 國，失敗 {fail}，美國新公告 {len(alerts)} 則")


# ===== 經貿解析（主要市場）：每個月更新一次 =====
# 1) 台灣從各國進口（財政部 i8111，codlst1=01 是進口）→ 算雙邊貿易、順差逆差
# 2) 各市場從哪些國家進口最多、台灣排第幾（聯合國 Comtrade 月資料，台灣在裡面的代碼是 490）
# 3) 總經：IMF 經濟成長率、通膨（含預測）
# 4) 匯率：美元、新台幣對當地貨幣，跟一年前比
MARKETS_FILE = os.path.join(OUT_DIR, "markets.json")
MKT = {  # 中文名: (Comtrade 代碼, ISO3, 貨幣)
    "美國": (842, "USA", "usd"), "中國大陸": (156, "CHN", "cny"), "香港": (344, "HKG", "hkd"),
    "新加坡": (702, "SGP", "sgd"), "日本": (392, "JPN", "jpy"), "南韓": (410, "KOR", "krw"),
    "越南": (704, "VNM", "vnd"), "馬來西亞": (458, "MYS", "myr"), "墨西哥": (484, "MEX", "mxn"),
    "泰國": (764, "THA", "thb"), "荷蘭": (528, "NLD", "eur"), "德國": (276, "DEU", "eur"),
    "印度": (699, "IND", "inr"), "菲律賓": (608, "PHL", "php"), "澳大利亞": (36, "AUS", "aud"),
    "印尼": (360, "IDN", "idr"), "加拿大": (124, "CAN", "cad"), "英國": (826, "GBR", "gbp"),
    "土耳其": (792, "TUR", "try"), "阿拉伯聯合大公國": (784, "ARE", "aed"), "法國": (251, "FRA", "eur"),
    "義大利": (380, "ITA", "eur"), "沙烏地阿拉伯": (682, "SAU", "sar"), "以色列": (376, "ISR", "ils"),
    "巴西": (76, "BRA", "brl"), "波蘭": (616, "POL", "pln"), "匈牙利": (348, "HUN", "huf"),
    "捷克": (203, "CZE", "czk"), "愛爾蘭": (372, "IRL", "eur"), "西班牙": (724, "ESP", "eur"),
    "瑞士": (757, "CHE", "chf"), "紐西蘭": (554, "NZL", "nzd"), "柬埔寨": (116, "KHM", "khr"),
    "孟加拉": (50, "BGD", "bdt"), "南非": (710, "ZAF", "zar"), "比利時": (56, "BEL", "eur"),
}
ALWAYS = ["土耳其"]     # 駐處所在，一定要有
TOP_N = 20
PARTNER_ZH = {0: "全球", 490: "台灣", 156: "中國大陸", 842: "美國", 392: "日本", 410: "南韓", 276: "德國", 344: "香港",
              702: "新加坡", 704: "越南", 458: "馬來西亞", 764: "泰國", 360: "印尼", 608: "菲律賓", 699: "印度",
              484: "墨西哥", 124: "加拿大", 826: "英國", 251: "法國", 380: "義大利", 528: "荷蘭", 56: "比利時",
              724: "西班牙", 757: "瑞士", 616: "波蘭", 203: "捷克", 348: "匈牙利", 372: "愛爾蘭", 792: "土耳其",
              643: "俄羅斯", 682: "沙烏地阿拉伯", 784: "阿聯", 36: "澳大利亞", 554: "紐西蘭", 76: "巴西",
              710: "南非", 376: "以色列", 818: "埃及", 368: "伊拉克", 364: "伊朗", 398: "哈薩克", 40: "奧地利",
              752: "瑞典", 208: "丹麥", 246: "芬蘭", 578: "挪威", 620: "葡萄牙", 300: "希臘", 642: "羅馬尼亞",
              100: "保加利亞", 703: "斯洛伐克", 705: "斯洛維尼亞", 191: "克羅埃西亞", 116: "柬埔寨", 50: "孟加拉",
              586: "巴基斯坦", 144: "斯里蘭卡", 104: "緬甸", 418: "寮國", 634: "卡達", 414: "科威特", 512: "阿曼",
              48: "巴林", 32: "阿根廷", 152: "智利", 170: "哥倫比亞", 604: "秘魯", 566: "奈及利亞", 12: "阿爾及利亞",
              504: "摩洛哥", 788: "突尼西亞", 804: "烏克蘭", 112: "白俄羅斯", 860: "烏茲別克", 31: "亞塞拜然",
              268: "喬治亞", 51: "亞美尼亞", 97: "歐盟其他", 899: "未列明地區", 838: "自由區"}
CT = "https://comtradeapi.un.org/public/v1"


def _ym_add(ym, k):
    y, m = int(ym[:4]), int(ym[4:])
    m += k
    while m <= 0:
        m += 12
        y -= 1
    while m > 12:
        m -= 12
        y += 1
    return f"{y}{m:02d}"


def ct_get(path, params, tries=3):
    for i in range(tries):
        try:
            r = requests.get(CT + path, params=params, timeout=90, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 429:
                time.sleep(10 * (i + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            print("  Comtrade", path, e)
            time.sleep(4 * (i + 1))
    return None


def ct_partners(rep, period):
    """某國某月從各國進口多少（美元）→ {夥伴代碼: 金額}"""
    j = ct_get("/preview/C/M/HS", {"reporterCode": rep, "period": period, "cmdCode": "TOTAL",
                                     "flowCode": "M", "customsCode": "C00", "motCode": "0"})
    out = {}
    for d in (j or {}).get("data") or []:
        try:
            if d.get("partner2Code") not in (0, None):
                continue
            out[int(d["partnerCode"])] = out.get(int(d["partnerCode"]), 0) + float(d.get("primaryValue") or 0)
        except Exception:  # noqa: BLE001
            pass
    return out


CT_AVAIL = {}      # 期間 → 有資料的國家代碼（用 getDA 一次查全部國家，省得每國一個一個試）
CT_DEADLINE = [0.0]


def ct_available(period):
    if period not in CT_AVAIL:
        j = ct_get("/getDA/C/M/HS", {"period": period})
        CT_AVAIL[period] = {int(d.get("reporterCode")) for d in (j or {}).get("data") or [] if d.get("reporterCode") is not None}
        time.sleep(1.2)
    return CT_AVAIL[period]


def comtrade_block(rep):
    """找這個國家在 Comtrade 最近有資料的 3 個月，算各進口來源國的排名（跟去年同期比）"""
    now = dt.datetime.now(dt.timezone.utc)
    ym = f"{now.year}{now.month:02d}"
    latest = next((_ym_add(ym, -k) for k in range(2, 16) if rep in ct_available(_ym_add(ym, -k))), None)
    if not latest:
        return None
    pers = [_ym_add(latest, -i) for i in range(3)]
    cur, prev = {}, {}
    for p in pers:
        if time.time() > CT_DEADLINE[0]:
            raise TimeoutError("聯合國資料這次花太久，剩下的國家下次再抓")
        a = ct_partners(rep, p)
        time.sleep(1.2)
        b = ct_partners(rep, _ym_add(p, -12))
        time.sleep(1.2)
        for k, v in a.items():
            cur[k] = cur.get(k, 0) + v
        for k, v in b.items():
            prev[k] = prev.get(k, 0) + v
    world = cur.get(0) or sum(v for k, v in cur.items() if k != 0)
    if not world:
        return None
    skip = {0, 899, 838, 97}
    rank = sorted([(k, v) for k, v in cur.items() if k not in skip and v > 0], key=lambda x: -x[1])
    rows = []
    for i, (k, v) in enumerate(rank):
        if i < 10 or k in (490, 156, 392, 410, 842, 276):
            rows.append({"code": k, "name": PARTNER_ZH.get(k, str(k)), "rank": i + 1, "v": round(v / 1e6, 1),
                         "prev": round(prev.get(k, 0) / 1e6, 1), "share": round(v / world * 100, 2)})
    tw_rank = next((i + 1 for i, (k, _) in enumerate(rank) if k == 490), None)
    return {"from": pers[-1], "to": pers[0], "world": round(world / 1e6, 1),
            "worldPrev": round((prev.get(0) or 0) / 1e6, 1), "twRank": tw_rank, "partners": len(rank), "rows": rows}


def update_markets(data):
    old = read_json(MARKETS_FILE, {})
    month = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
    if (old.get("checked", "")[:7] == month and old.get("dataMonth") == data["months"][-1]
            and not old.get("todo") and not os.environ.get("FULL")):
        print("經貿解析：這個月已經更新過")
        return
    # 前 N 大市場：用最近 12 個月台灣出口排
    names, vals = data["countries"]["names"], data["countries"]["values"][-12:]
    tot = {n: sum(r[i] or 0 for r in vals) for i, n in enumerate(names)}
    top = [n for n in sorted(tot, key=lambda n: -tot[n]) if n in MKT][:TOP_N]
    for n in ALWAYS:
        if n not in top:
            top.append(n)
    out = {"markets": top, "imports": {}, "comtrade": dict(old.get("comtrade", {})), "macro": {}, "fx": {}}
    todo = []
    # 1) 台灣從各國進口（最近 36 個月）
    try:
        end = data["months"][-1]
        st = _ym_add(end.replace("-", ""), -35)
        roc = lambda yyyymm: f"{int(yyyymm[:4]) - 1911}{yyyymm[4:]}"
        html = get(dict(sys="220", ym=roc(st), ymt=roc(end.replace("-", "")), kind="21", type="1", cycle="1",
                        outmode="0", compmode="00", outkind="1", utf="1", funid="i8111", fld0="1",
                        codlst0="1" * 300, codlst1="01"), fatal=False)
        if html:
            inames, idata = parse_simple(html)
            inames = [n.split("/")[0].strip() for n in inames]
            ms = sorted(idata)
            out["imports"] = {"months": ms, "values": {n: [round((idata[m][i] or 0) / 1000, 2) for m in ms]
                                                       for i, n in enumerate(inames) if n in top}}  # 百萬美元
        else:
            todo.append("imports")
    except Exception as e:  # noqa: BLE001
        print("進口資料失敗", e)
        todo.append("imports")
    # 2) Comtrade（最多花 20 分鐘；沒抓完的下次再抓）
    CT_DEADLINE[0] = time.time() + 20 * 60
    for n in top:
        try:
            b = comtrade_block(MKT[n][0])
            if b:
                out["comtrade"][n] = b
            else:
                out.setdefault("nodata", []).append(n)   # 聯合國近 15 個月都沒有這國資料：下個月再看，不用每天重試
        except Exception as e:  # noqa: BLE001
            print("Comtrade", n, e)
            todo.append("ct:" + n)
        if time.time() > CT_DEADLINE[0] and "ct:" + n not in todo and n not in out["comtrade"]:
            todo.append("ct:" + n)
    # 3) IMF
    try:
        for ind, key in (("NGDP_RPCH", "gdp"), ("PCPIPCH", "cpi")):
            j = requests.get(f"https://www.imf.org/external/datamapper/api/v1/{ind}", timeout=90).json()
            vals_ = j.get("values", {}).get(ind, {})
            for n in top:
                iso = MKT[n][1]
                if iso in vals_:
                    out["macro"].setdefault(n, {})[key] = {y: vals_[iso][y] for y in vals_[iso] if y >= "2023"}
    except Exception as e:  # noqa: BLE001
        print("IMF 失敗", e)
        todo.append("imf")
    # 4) 匯率（每 1 美元 = 多少當地貨幣；一年前同一天）
    try:
        def rates(day):
            for u in (f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{day}/v1/currencies/usd.json",
                      f"https://{day}.currency-api.pages.dev/v1/currencies/usd.json"):
                try:
                    r = requests.get(u, timeout=60)
                    if r.ok:
                        return r.json().get("usd", {})
                except Exception:  # noqa: BLE001
                    pass
            return {}
        today = dt.date.today()
        now_r, ago_r = rates("latest"), rates((today - dt.timedelta(days=365)).isoformat())
        for n in top:
            c = MKT[n][2]
            if c in now_r:
                out["fx"][n] = {"cur": c.upper(), "now": now_r[c], "ago": ago_r.get(c),
                                "twdNow": now_r.get("twd"), "twdAgo": ago_r.get("twd")}
    except Exception as e:  # noqa: BLE001
        print("匯率失敗", e)
        todo.append("fx")
    out["checked"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    out["todo"] = todo
    out["dataMonth"] = data["months"][-1]
    with open(MARKETS_FILE, "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, separators=(",", ":"))
    print(f"經貿解析：{len(top)} 個市場，Comtrade {len(out['comtrade'])} 國，待補 {todo}")


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        update_tariffs()
    except Exception as e:
        print('關稅更新失敗（不影響出口資料）', e)
    try:
        _d = read_json(os.path.join(OUT_DIR, "export_data.json"), None)
        if _d and _d.get("months"):
            update_markets(_d)
    except Exception as e:  # noqa: BLE001
        print('經貿解析更新失敗（不影響出口資料）', e)
    os.makedirs(OUT_DIR, exist_ok=True)
    meta = read_json(os.path.join(OUT_DIR, "meta.json"), {})
    today = dt.date.today()
    latest = detect_latest()
    latest_key = f"{latest.year}-{latest.month:02d}"
    event = os.environ.get("GITHUB_EVENT_NAME", "manual")
    mid = dt.date(today.year, today.month, 16).isoformat()
    reasons = []
    if event in ("workflow_dispatch", "push", "manual") or os.environ.get("FORCE"):
        reasons.append("手動／程式更新")
    if latest_key > meta.get("lastMonth", ""):
        reasons.append(f"財政部出了新月份 {latest_key}")
    if today.day >= 16 and meta.get("fullAt", "")[:10] < mid:
        reasons.append("抓修正後的正式數字")
    if not reasons:
        print(f"財政部最新 {latest_key}，雲端已經有了（{meta.get('fullAt', '')}），不用重抓")
        write_health(f"檢查：最新 {latest_key}，不用重抓", False)
        return
    print("要重抓：" + "、".join(reasons))

    old = read_json(os.path.join(OUT_DIR, "export_data.json"), None)
    full = bool(os.environ.get("FULL")) or not old or "cross2" not in old or not old.get("months")
    if full:
        start = START
        print("模式：全部重抓（2016 年起），約 45 分鐘")
    else:
        # 只補最近兩年：舊年份不會再變；財政部的年度修正（2 月、9 月）也只動前一年，涵蓋得到
        start = roc(prev_month(latest, RECENT_MONTHS - 1))
        print(f"模式：只補最近 {RECENT_MONTHS} 個月（{start} 起），其他月份沿用原本的資料")
    data = fetch_all(start, roc(latest))
    if not full:
        merged = merge(old, data)
        if merged is None:
            print("國家或貨品的名單跟原本的不一樣（財政部可能改了分類），改成全部重抓")
            data = fetch_all(START, roc(latest))
        else:
            data = merged
    months = data["months"]
    now = data["updated"]
    xc, xg = data["cross"]["countries"], data["cross"]["goods"]
    with open(os.path.join(OUT_DIR, "export_data.json"), "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(OUT_DIR, "meta.json"), "w", encoding="utf-8") as fp:
        json.dump({"updated": now, "lastMonth": months[-1], "fullAt": now}, fp, ensure_ascii=False)
    try:
        update_markets(data)          # 新月份進來 → 經貿解析也跟著補
    except Exception as e:  # noqa: BLE001
        print('經貿解析更新失敗（不影響出口資料）', e)
    write_health(f"重抓完成：{months[0]}～{months[-1]}（" + "、".join(reasons) + "）", True)
    print(f"完成：{months[0]} 到 {months[-1]}，{len(xc)} 個國家/地區 × {len(xg)} 項細分類")

if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # noqa: BLE001  失敗也留紀錄，網頁看得到原因
        if isinstance(e, SystemExit) and (e.code in (None, 0)):
            raise
        msg = str(e.code if isinstance(e, SystemExit) else repr(e))[:300]
        try:
            write_health("失敗：" + msg, False, ok=False)
        except Exception:  # noqa: BLE001
            pass
        raise
