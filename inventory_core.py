#!/usr/bin/env python3
"""庫存查詢核心引擎：輸入型號 → 整合三地庫存；支援「任何顏色」跨色比較。

三個資料來源各自「載入一次、記憶體查多次」：
  - HubSpotCatalog：一次抓整個系列(如 K51M-400*)的 product，含 wh_configuration(拆解) + wh_erp(料號)。
  - USInventoryDB ：美國表（成品套組 + 零散零件，各倉）。
  - TWInventory   ：台灣 AU1 工廠庫存（用 ERP 料號比對，算可組裝組數）。

主要函式：
  - lookup(model)              單一顏色 → 三地明細（美國現成/散片/拆組、台灣 1CA→2CA 可組數與瓶頸）。
  - us_ship(r)                 美國實際可出 = max(現成套組, 散片湊組, 拆組)；三種共用散片，取最大不相加。
  - lookup_all_colors(base)    任何顏色 → 每色一列（美國可出、台灣可組、瓶頸），可出多的排前面。
  - color_alternatives(model)  美國出不了貨時的替代顏色；-316 時同色 304 排第一。

設計邏輯與業務規則見 ARCHITECTURE.md；各系列教學脈絡見 ../learning/。
"""
import os
import csv
import json
import ssl
import urllib.request
from collections import Counter

import re

import certifi

from us_inventory import USInventoryDB, to_int

# 顏色碼 → 友善名稱（對照 how-to-order；316=Marine grade 另計）
COLOR_NAMES = {"US32D": "Satin Stainless", "US19": "Flat Black", "695": "Dark Bronze",
               "US4": "Satin Brass", "US10": "Satin Bronze"}
# 「純顏色」變體：方角(SQ,名稱不含 14R/58R) + 304(名稱不含 -316)，finish 就是單一顏色碼
_PURE_COLOR = re.compile(r"^(US\d+[A-Z]?|\d{3})$")
# 尺寸段：純數字（400/450），或三位數＋一個字母的款式尺寸（400Z 鋸齒、500D、545D）。
_SIZE_RE = re.compile(r"^\d{3}[A-Z]$")


def _is_size(p):
    """型號裡的一段是不是尺寸。只認 isdigit 會把 400Z 當成套組碼，拆單片組出 K51M-DS-B3-… 這種錯名。"""
    return p.isdigit() or bool(_SIZE_RE.match(p))

HUBSPOT_TOKEN = os.environ.get("HUBSPOT_API_TOKEN", "")
# 台灣 AU1 庫存：工廠每天把最新一份匯出（庫存現量.xlsx）丟進這個 Drive 資料夾。
# 一律讀資料夾裡「最新」的那份 → 每次查都是最新資料，不再指死一張會過期的 sheet。
TW_FOLDER_ID = os.environ.get("TW_FOLDER_ID", "1smPY7HOXIa7Z0XgpgwTANqwN5AkKkVgE")
# 舊版單一 sheet：預設留空；只有明確設 TW_SHEET_ID 才用（資料可能過期，純救急備援）。
TW_SHEET_ID = os.environ.get("TW_SHEET_ID", "")
DEFAULT_SA_KEY = ("/Users/weichuchen/Desktop/03Project/PC202602 ask for shipping quote/"
                  "shipping-quote-486901-dbd435d38327.json")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
_SSL = ssl.create_default_context(cafile=certifi.where())


# Swing Clear：K51L-SWRH / K51L SWRH / K51LSWLH … 全部視為黏在一起的單一 token K51LSWRH，
# 且 LH 一律當 RH 查（庫存只有 RH）。正規化後型號結構就跟 K51M 同構（前綴-尺寸-功能-色）。
_SW_RE = re.compile(r"K51L[\s-]*SW(?:RH|LH)", re.I)


def normalize_model(model):
    """正規化型號：把 swing clear 的各種寫法（含「swing clear」文字、K51L-SWRH/SWLH）收斂成 K51LSWRH，
    並把型號內的空白統一成連字號（讓 `swing clear 545 A3 US32D` 這種空白寫法也能解析）。"""
    m = (model or "").strip().upper()
    # 「swing clear」字樣（可含 K51L 前綴、RH/LH 尾）→ K51LSWRH
    m = re.sub(r"(?:K51L[\s-]*)?SWING[\s-]*CLEAR(?:[\s-]*(?:RH|LH))?", "K51LSWRH", m)
    m = _SW_RE.sub("K51LSWRH", m)
    m = re.sub(r"\s*-\s*", "-", m)   # 連字號旁空白
    m = re.sub(r"\s+", "-", m)       # 其餘空白 → 連字號
    return m


def set_code_of(model):
    """型號裡的套組／單片碼：跳過系列、尺寸（含 400Z/500D 這種帶字母的）、顏色、鋼級，取第一個剩下的段。
    K51M-450-C4-US19 → C4；K51GG-SA-US32D → SA；K51GG-600-B2-US32D → B2；K51M-400Z-B3-58R-US32D → B3。"""
    parts = normalize_model(model).split("-")
    for p in parts[1:]:
        if _is_size(p) or _PURE_COLOR.match(p) or p in ("SQ", "304", "316"):
            continue
        return p
    return ""


_COLOR_TAIL_RE = re.compile(r"^(.*?)-((?:US\d+[A-Z]?|\d{3}|WHITE|TBD)(?:-316)?)$")


def split_color(model):
    """型號 → (base, 顏色段)。K51M-450-C4-US19 → (K51M-450-C4, US19)；K51GG-B2-US32D-316 →
    (K51GG-B2, US32D-316)；K51M-450-C4（沒打顏色）→ (K51M-450-C4, "")。base 必須含套組碼，
    所以 K51M-450 不會被誤拆成 (K51M, 450)。"""
    m = normalize_model(model)
    mm = _COLOR_TAIL_RE.match(m)
    if mm and set_code_of(mm.group(1)):
        return mm.group(1), mm.group(2)
    return m, ""


def _has_size(m):
    parts = normalize_model(m).split("-")
    return len(parts) >= 2 and _is_size(parts[1])


def base_of(model):
    """any-color 用的 base。有尺寸的系列沿用前三段（K51M-450-C4-14R-US19 → K51M-450-C4）；
    名稱無尺寸的系列（K51GG-B2-US32D）去掉顏色段 → K51GG-B2。"""
    m = normalize_model(model)
    if m.endswith("-316"):
        m = m[:-4]
    return "-".join(m.split("-")[:3]) if _has_size(m) else split_color(m)[0]


def wants_316(model):
    """型號尾端 -316（客戶要 316 海洋級）。"""
    return normalize_model(model).endswith("-316")


def is_base_only(model):
    """使用者沒打顏色（K51M-450-C4、K51GG-B3、K51M-450-C4-316）→ 走 any-color。"""
    m = normalize_model(model)
    if m.endswith("-316"):
        m = m[:-4]
    return len(m.split("-")) <= 3 if _has_size(m) else not split_color(m)[1]


def sku_alias(sku):
    """HubSpot SKU → 乾淨型號別名：去 -SQ（方角預設）、去尾端 -304（預設鋼級；-316 保留）。
    K51GG-600-SA-SQ-US32D-304 → K51GG-600-SA-US32D。讓「系列-尺寸-碼-色」的打法對得上
    名稱不含尺寸的系列（K51GG 的 HubSpot 名稱是 K51GG-SA-US32D）。"""
    parts = [p for p in normalize_model(sku).split("-") if p != "SQ"]
    if parts and parts[-1] == "304":
        parts = parts[:-1]
    return "-".join(parts)


def is_swing_clear(model):
    return "K51LSWRH" in normalize_model(model)


def finish_color(model):
    """抓型號的顏色碼（US32D / 695 …，忽略尾端 -316 鋼級）。"""
    m = re.search(r"-(US\d+[A-Z]?|\d{3})(?:-316)?$", normalize_model(model))
    return m.group(1) if m else ""


# 從貼上的訂單/報價明細抽型號（每行常同時有連字號型號＋無連字號 SKU；抓連字號那種較穩）
_MODEL_TOKEN_RE = re.compile(
    r'K51[A-Za-z]{1,3}-\d{3}[A-Za-z]?-[A-Za-z]\d[A-Za-z]?-(?:US\d{1,2}[A-Za-z]?|\d{2,3}[A-Za-z]?)', re.I)


def _fix_finish(model):
    """裸色碼補 US 前綴（32D→US32D）；純數字色（695/304 之類）保留不動。"""
    parts = model.split("-")
    if parts and re.match(r'^\d{2}D$', parts[-1], re.I):
        parts[-1] = "US" + parts[-1].upper()
    return "-".join(parts)


def extract_models(text, limit=10):
    """一段貼上的文字 → 去重型號清單（保序，最多 limit 個）。找不到回空。"""
    seen, out = set(), []
    for tok in _MODEL_TOKEN_RE.findall(text or ""):
        nm = normalize_model(_fix_finish(tok))
        if nm not in seen:
            seen.add(nm)
            out.append(nm)
        if len(out) >= limit:
            break
    return out


def family_of(model):
    """型號 → 系列前綴（抓前兩段）。K51M-400-A3-US32D → K51M-400；K51M-400Z-B3-US32D → K51M-400Z；
    K51LSWRH-450-A3-US32D → K51LSWRH-450。"""
    parts = normalize_model(model).split("-")
    if len(parts) >= 2 and not _is_size(parts[1]):
        return parts[0]        # 名稱不含尺寸的系列（K51GG-B3-US19）→ 用系列前綴 K51GG 撈，單片才撈得到
    return "-".join(parts[:2]) if len(parts) >= 2 else normalize_model(model)


# ---------- specification（第三層 BOM）：1CA 單片 → 2CA 半成品 ----------
# 部分系列（如 K51P）的單片 1CA 其實是「組合件」，台灣工廠不備 1CA 成品、只備底下的
# 2CA 半成品。單片 product 的 specification 欄位記錄拆法，例：
#   K51P-500-SA-黑色 6"/5"-304
#   2CADP50013124B | 背板黑色x2
#   2CADP50600G0B | K51P ( SA) 黑色 半成品x1
# 只取「2CA料號 | 描述xN」行；跳過標題行與「支撐柱12pcs」這類組裝備註。無此格式者回空 → 行為同舊版。
_SUB_LINE_RE = re.compile(r'^\s*(2CA\S+)\s*\|\s*(.*?)\s*$')
# 用量後綴：容許空白與 ×/*（「背板黑色 x 2」「×2」都要讀成 2；漏判會靜默當 1 → 多報可組數）
_SUB_QTY_RE = re.compile(r'\s*[xX×＊*]\s*(\d+)\s*$')


def parse_sub_parts(spec):
    """specification 文字 → [{erp, desc, qty}]（qty 未標 xN 時預設 1）。"""
    out = []
    for line in (spec or "").splitlines():
        m = _SUB_LINE_RE.match(line)
        if not m:
            continue
        erp, desc = m.group(1).strip(), m.group(2).strip()
        qm = _SUB_QTY_RE.search(desc)
        qty = int(qm.group(1)) if qm else 1
        out.append({"erp": erp, "desc": _SUB_QTY_RE.sub("", desc).strip(), "qty": qty})
    return out


# ---------- 門檔等配件（WP）：獨立單件，無 BOM，美國走 SKU、台灣走 ERP ----------
# 名稱/ SKU 帶 -WP01/-WP02（Door Stop 90°/120°）。SKU 例：K51M-450-WP01-90-US32D-304
# （中間多了角度 90 與 -304 鋼級）→ 乾淨型號 K51M-450-WP01-US32D 需靠別名對上。
_WP_RE = re.compile(r'-WP\d', re.I)
_WP_SKU_RE = re.compile(r'^(.+-WP\d+)-\d+-(.+)$', re.I)


def is_wp(s):
    return bool(_WP_RE.search(s or ""))


def wp_alias(sku):
    """WP 產品 SKU → 乾淨型號別名（去角度、去 -304；-316 保留）。查不到回 None。"""
    m = _WP_SKU_RE.match((sku or "").strip().upper())
    if not m:
        return None
    base, rest = m.group(1), re.sub(r'-304$', '', m.group(2))
    return normalize_model(f"{base}-{rest}")


# ---------- HubSpot：整個系列一次載入 ----------
class HubSpotCatalog:
    """一次抓 family*（如 K51M-400*）所有 product 進記憶體。之後拆解/找料號全在本機。"""

    def __init__(self, family, token=None):
        self.family = family.upper()
        self.token = token or HUBSPOT_TOKEN
        self.by_name = {}
        self.by_sku = {}
        for term in self._search_terms(self.family):
            self._load(term)
        # 有些系列（K51GG）HubSpot 名稱不含尺寸（K51GG-SA-US32D），用「系列-尺寸」搜只會撈到門檔。
        # 撈不到任何非門檔 product 時，改用系列前綴再撈一次（靠 sku_alias 對回「系列-尺寸-…」）。
        if "-" in self.family and not any(not is_wp(p.get("hs_sku") or "") for p in self.by_sku.values()):
            self._load(self.family.split("-")[0])

    def _search_terms(self, family):
        """swing clear 的 product 名稱在 HubSpot 同時有 K51LSWRH-… 與 K51L-SWRH-… 兩種寫法，
        CONTAINS_TOKEN 的 token 切法不同，兩種都搜才不漏。"""
        terms = [family]
        if "K51LSWRH" in family:
            terms.append(family.replace("K51LSWRH", "K51L-SWRH"))
        return terms

    def _load(self, family):
        after = None
        while True:
            body = {"filterGroups": [{"filters": [
                {"propertyName": "name", "operator": "CONTAINS_TOKEN", "value": family + "*"}]}],
                "properties": ["name", "hs_sku", "wh_erp", "wh_configuration", "specification"],
                "limit": 100}
            if after:
                body["after"] = after
            req = urllib.request.Request(
                "https://api.hubapi.com/crm/v3/objects/products/search",
                data=json.dumps(body).encode(),
                headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
                method="POST")
            with urllib.request.urlopen(req, context=_SSL, timeout=30) as r:
                resp = json.loads(r.read())
            for it in resp.get("results", []):
                p = it["properties"]
                if p.get("name"):
                    nm = p["name"].strip().upper()
                    self.by_name[nm] = p
                    self.by_name[normalize_model(nm)] = p  # 同時存正規化 key，dash/無dash 都對得上
                if p.get("hs_sku"):
                    sk = p["hs_sku"].strip().upper()
                    self.by_sku[sk] = p
                    self.by_sku[normalize_model(sk)] = p
                    if is_wp(sk):  # 門檔配件：也以乾淨型號別名建索引（K51M-450-WP01-US32D）
                        alias = wp_alias(sk)
                        if alias:
                            self.by_name.setdefault(alias, p)
                    elif p.get("name"):  # SKU 乾淨別名（K51GG-600-SA-US32D）；真名稱優先，不覆蓋
                        self.by_name.setdefault(sku_alias(sk), p)
            after = resp.get("paging", {}).get("next", {}).get("after")
            if not after:
                break

    def _find(self, model):
        m = (model or "").strip().upper()
        nm = normalize_model(m)
        return (self.by_name.get(m) or self.by_name.get(nm)
                or self.by_sku.get(m) or self.by_sku.get(nm))

    def get_bom(self, model):
        """回 {found, set:{name,sku}, components:[{code,count,model,sku,erp}], note}。"""
        p = self._find(model)
        if not p:
            return {"found": False, "note": f"HubSpot 找不到 {model}", "set": {}, "components": []}
        set_name = p.get("name") or model
        config = (p.get("wh_configuration") or "").strip()
        out = {"found": True, "set": {"name": set_name, "sku": p.get("hs_sku")}, "components": [], "note": ""}
        if not config or "." not in config:
            out["components"] = [{"code": config or set_name, "count": 1, "model": set_name,
                                  "sku": p.get("hs_sku"), "erp": p.get("wh_erp"),
                                  "sub_parts": parse_sub_parts(p.get("specification"))}]
            return out
        counts = Counter(c.strip() for c in config.split(".") if c.strip())
        # 用正規化型號定位功能碼（swing clear 多一段 SWRH，正規化後黏成單 token → parts[2] 仍是功能碼）
        nname = normalize_model(set_name)
        func = set_code_of(nname)   # K51M-450-C4-US19 → C4；K51GG-B3-US19（名稱無尺寸）→ B3
        for code, cnt in counts.items():
            comp_model = nname.replace(f"-{func}-", f"-{code}-", 1) if func else nname
            cp = self._find(comp_model)
            out["components"].append({"code": code, "count": cnt, "model": comp_model,
                                      "sku": cp.get("hs_sku") if cp else None,
                                      "erp": cp.get("wh_erp") if cp else None,
                                      "sub_parts": parse_sub_parts(cp.get("specification") if cp else None)})
        return out

    def list_variants(self, base, colors_only=True, include_316=False):
        """base 如 K51M-400-A3 → 該套組變體。colors_only=True 只留純顏色（方角 SQ + 304），
        排除圓角(14R/58R)與 316 海洋級——客戶不挑色時的預設。
        include_316=True（客戶要 316）→ 另外加入各色 316（finish 如 US32D-316）。"""
        base = base.strip().upper()
        seen, out = set(), []
        for name, p in self.by_name.items():
            if not name.startswith(base + "-"):
                continue
            if "OR" in name or "TBD" in name:
                continue
            if "." not in (p.get("wh_configuration") or ""):
                continue  # 只要套組
            finish = name[len(base) + 1:]
            is316 = finish.endswith("-316")
            color = finish[:-4] if is316 else finish
            if colors_only and not _PURE_COLOR.match(color):
                continue
            if is316 and not include_316:
                continue
            if finish in seen:
                continue
            seen.add(finish)
            cname = COLOR_NAMES.get(color, color)
            out.append({"finish": finish, "model": name, "grade": "316" if is316 else "304",
                        "color": cname + (" 316" if is316 else " 304" if include_316 else "")})
        return out


# ---------- 台灣 AU1 ----------
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_GSHEET_MIME = "application/vnd.google-apps.spreadsheet"


def _sa_credentials():
    from google.oauth2.service_account import Credentials
    key = os.environ.get("GOOGLE_SA_KEY", DEFAULT_SA_KEY)
    return Credentials.from_service_account_file(key, scopes=SCOPES)


def _sa_email():
    try:
        return _sa_credentials().service_account_email
    except Exception:
        return "(service account)"


def _rows_from_xlsx(session, file_id):
    """下載 Drive 上的 .xlsx（工廠原始匯出）並轉成字串二維陣列。"""
    import io
    from openpyxl import load_workbook
    r = session.get("https://www.googleapis.com/drive/v3/files/%s" % file_id,
                    params={"alt": "media", "supportsAllDrives": "true"})
    r.raise_for_status()
    wb = load_workbook(io.BytesIO(r.content), read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append(["" if c is None else str(c).strip() for c in row])
    wb.close()
    return rows


def _tw_rows_from_folder(folder_id):
    """讀資料夾裡最新一份 AU1 庫存：優先原始 .xlsx（工廠來源、不靠轉檔），
    沒有 .xlsx 才退讀已轉成 Google Sheet 的鏡像。回字串二維陣列；讀不到回 None。"""
    from google.auth.transport.requests import AuthorizedSession
    sess = AuthorizedSession(_sa_credentials())
    r = sess.get("https://www.googleapis.com/drive/v3/files",
                 params={"q": "'%s' in parents and trashed=false" % folder_id,
                         "orderBy": "modifiedTime desc",
                         "fields": "files(id,name,mimeType,modifiedTime)",
                         "pageSize": 100, "supportsAllDrives": "true",
                         "includeItemsFromAllDrives": "true"})
    r.raise_for_status()
    files = r.json().get("files", [])
    xlsx = [f for f in files if f["mimeType"] == _XLSX_MIME]
    if xlsx:                                    # 取最新一份原始匯出
        return _rows_from_xlsx(sess, xlsx[0]["id"])
    sheets = [f for f in files if f["mimeType"] == _GSHEET_MIME]
    if sheets:                                  # 退：已轉好的 Google Sheet 鏡像
        import gspread
        gc = gspread.authorize(_sa_credentials())
        return gc.open_by_key(sheets[0]["id"]).sheet1.get_all_values()
    return None


def _tw_rows():
    csv_path = os.environ.get("TW_CSV")
    if csv_path and os.path.exists(csv_path):    # 本機測試用 CSV
        with open(csv_path, encoding="utf-8") as f:
            return list(csv.reader(f))
    folder = os.environ.get("TW_FOLDER_ID", TW_FOLDER_ID)
    if folder:
        try:
            rows = _tw_rows_from_folder(folder)
        except Exception as e:
            if not TW_SHEET_ID:
                raise RuntimeError(
                    "無法讀取台灣 AU1 庫存資料夾 %s：%s。"
                    "請確認服務帳號 %s 已被授權讀取該資料夾。" % (folder, e, _sa_email()))
            rows = None
        if rows:
            return rows
    if TW_SHEET_ID:                              # 明確設定的舊 sheet 備援（可能過期）
        import gspread
        gc = gspread.authorize(_sa_credentials())
        return gc.open_by_key(TW_SHEET_ID).sheet1.get_all_values()
    raise RuntimeError(
        "找不到台灣 AU1 庫存來源：資料夾 %s 無可用檔案，也未設 TW_SHEET_ID 備援。" % folder)


class TWInventory:
    """料號 → {name, safety, qty}。欄位：4料號 5名稱1 9安全存量 10庫存量。"""

    def __init__(self):
        self.by_erp = {}
        for r in _tw_rows():
            if len(r) < 10 or not r[3].strip() or r[3].strip() == "料號":
                continue
            self.by_erp[r[3].strip()] = {"name": r[4].strip(), "safety": to_int(r[8]), "qty": to_int(r[9])}

    def get(self, erp):
        return self.by_erp.get(erp)


# ---------- 台灣 AU1：Swing Clear 專用（工廠用 K51SW 命名，HubSpot ERP 殘缺，改解析工廠名稱）----------
# 工廠名稱範例：K51SW-6*4.5*4.5"-RH-SA-霧面 / K51SW-6*5*4.5"-RH-SA1-黑色
_TWSW_RE = re.compile(r'^K51SW-\d+\*([\d.]+)\*([\d.]+)"?-RH-([A-Z0-9]+)-(.+)$', re.I)
# 葉片尺寸 (高*寬) → 銷售尺寸碼
_SIZE_BY_DIMS = {("4.5", "4.5"): "450", ("5", "4.5"): "545"}
# 工廠中文色 → 表面碼（無字母霧面=US32D、A古銅=695、B黑=US19、G金=US4）
SW_COLORS = ["US32D", "US19", "695", "US4"]


def _sw_color_code(zh):
    if "霧面" in zh:
        return "US32D"
    if "古銅" in zh:
        return "695"
    if "黑" in zh:
        return "US19"
    if "金" in zh:  # 金色 / P.V.D 金
        return "US4"
    return None


class TWSwingClear:
    """工廠表 K51SW 列 → (尺寸, 單片碼, 顏色碼) → 庫存。一次解析、記憶體查；天生含全顏色 → 缺色提示。"""

    def __init__(self, rows=None):
        self.idx = {}
        for r in (rows or _tw_rows()):
            if len(r) < 10:
                continue
            m = _TWSW_RE.match(r[4].strip())
            if not m:
                continue
            size = _SIZE_BY_DIMS.get((m.group(1), m.group(2)))
            color = _sw_color_code(m.group(4))
            if not size or not color:
                continue
            self.idx[(size, m.group(3).upper(), color)] = {
                "qty": to_int(r[9]), "safety": to_int(r[8]), "name": r[4].strip(), "erp": r[3].strip()}

    def get(self, size, piece, color):
        return self.idx.get((size, piece, color))

    def assemblable(self, size, components, color):
        """給定一組 components(code,count) 與顏色，回 (可組數, 各片明細)；任一片缺料則該色可組數受限。"""
        sets, comps = None, []
        for c in components:
            rec = self.get(size, c["code"], color)
            qty = rec["qty"] if rec else 0
            cap = qty // c["count"] if c["count"] else 0
            sets = cap if sets is None else min(sets, cap)
            comps.append({"code": c["code"], "count": c["count"], "qty": qty,
                          "safety": rec["safety"] if rec else 0, "erp": rec["erp"] if rec else None,
                          "below_safety": bool(rec) and rec["qty"] < rec["safety"]})
        return (sets or 0), comps


# ---------- Metal Door Shim（配件・包裝品・雙單位）----------
# 業務打自然語（Metal Door Shim / door shim(s)）；美國以「包」計(10pcs/包，讀墊片庫存分頁)，
# 台灣以單片計(ERP 3PS14150)。兩者統一換算成「包」比較。
SHIM_ERP = "3PS14150"
SHIM_PACK = 10


def is_shim_query(text):
    return "SHIM" in (text or "").upper()


def lookup_shim(us_db=None, tw_db=None):
    us_db = us_db or USInventoryDB()
    tw_db = tw_db or TWInventory()
    us_by_wh = us_db.shim_stock()  # 各倉包數
    set_stock = [{"warehouse": w, "qty": q} for w, q in us_by_wh.items() if q]
    us_total = sum(us_by_wh.values())
    rec = tw_db.get(SHIM_ERP)
    pcs = rec["qty"] if rec else 0
    safety_pcs = rec["safety"] if rec else 0
    packs = pcs // SHIM_PACK
    below = bool(rec) and pcs < safety_pcs
    return {
        "model": "Metal Door Shim (10pcs/pack)", "found": bool(rec) or bool(set_stock), "note": "",
        "set": {"name": "Metal Door Shim", "sku": "MetalDoorShim10"},
        "decomposition": [{"code": "SHIM", "count": 1, "model": "Metal Door Shim",
                           "sku": "MetalDoorShim10", "erp": SHIM_ERP}],
        "us": {"set_stock": set_stock, "set_total": us_total, "components": [], "alt_colors": []},
        "tw": {"components": [{"code": "SHIM", "erp": SHIM_ERP, "name": rec["name"] if rec else None,
                               "qty": pcs, "safety": safety_pcs, "need": SHIM_PACK, "below_safety": below}],
               "assemblable_sets": packs, "sets_1ca": packs, "sets_from_sub": 0, "sub_parts": [],
               "bottleneck": None, "low_stock": (["SHIM"] if below else []), "alt_colors": [],
               "is_accessory": True, "is_shim": True, "pack_size": SHIM_PACK,
               "pcs": pcs, "safety_pcs": safety_pcs, "packs": packs},
    }


# ---------- 美國優先『拆組出貨』 ----------
def _us_decompose(model, target_components, catalog, us_db):
    """完整套組美國無現貨時，看能否用「較小的現成套組 ＋ 散裝單片」在美國湊出整組出貨，
    避免動用台灣。做法：找同尺寸／同色／同角型鋼級、配置為目標『真子集』的最大現成套組
    （如 C4 找到 C3），差集單片（DS）用美國散片補；可拆組組數 = min(子集套組數, 各差集散片÷每套需求)。
    target_components = lookup 的 result['decomposition']（[{code,count,...}]）。
    全在記憶體算（已載入的 catalog + 已讀入的美國表），不打任何 API。回 None 表示無可行拆組。"""
    nname = normalize_model(model)
    parts = nname.split("-")
    if len(parts) < 4:
        return None
    func, suffix = parts[2], parts[3:]        # 功能碼(C4) 與 顏色/角型/鋼級後段(必須完全相同)
    target = Counter()
    for c in target_components:
        target[c["code"]] += c["count"]
    if sum(target.values()) < 2:
        return None                           # 單片本身無可拆
    best, seen = None, set()
    for name, p in catalog.by_name.items():
        cfg = (p.get("wh_configuration") or "")
        if "." not in cfg:
            continue                          # 只考慮「套組」（有拆解）
        nn = normalize_model(name)
        if nn in seen:
            continue
        seen.add(nn)
        pp = nn.split("-")
        if len(pp) < 4 or pp[:2] != parts[:2] or pp[3:] != suffix or pp[2] == func:
            continue                          # 尺寸/顏色/角型/鋼級須一致，且非完整套組本身
        cand = Counter(x.strip() for x in cfg.split(".") if x.strip())
        if any(cand[k] > target.get(k, 0) for k in cand):
            continue                          # 必須是目標的真子集（每片數量 ≤ 目標）
        remainder = target - cand
        if not remainder:
            continue                          # 配置與目標相同，非拆解
        set_r = us_db.lookup(nn)              # 子集套組美國現貨
        set_rows = [{"warehouse": s["warehouse"], "qty": to_int(s["qty"])}
                    for s in set_r["stock"] if to_int(s["qty"]) > 0]
        set_total = sum(x["qty"] for x in set_rows)
        if set_total <= 0:
            continue
        cap, extra, ok = set_total, [], True  # 差集散片美國須全部有貨
        for code, cnt in remainder.items():
            pm = nn.replace(f"-{pp[2]}-", f"-{code}-", 1)
            pr = us_db.lookup(pm)
            rows = [{"warehouse": s["warehouse"], "qty": to_int(s["qty"])}
                    for s in pr["stock"] if to_int(s["qty"]) > 0]
            ptot = sum(x["qty"] for x in rows)
            if ptot <= 0:
                ok = False
                break
            cap = min(cap, ptot // cnt)
            extra.append({"code": code, "model": pm, "per_set": cnt, "stock": rows, "total": ptot})
        if not ok or cap <= 0:
            continue
        score = (sum(cand.values()), cap)     # 子集越大(越接近完整)越優先，其次可組數越多
        if best is None or score > best["_score"]:
            best = {"_score": score, "sets": cap,
                    "via": {"code": pp[2], "model": nn, "stock": set_rows, "total": set_total},
                    "extra_pieces": extra}
    if not best:
        return None
    # bottleneck：限制可組數的那一項（子集套組 或 某差集散片）
    b = best["via"]["code"] if best["via"]["total"] == best["sets"] else None
    if b is None:
        for e in best["extra_pieces"]:
            if e["total"] // e["per_set"] == best["sets"]:
                b = e["code"]
                break
    best["bottleneck"] = b or best["via"]["code"]
    best.pop("_score")
    return best


# ---------- 單一顏色 ----------
def lookup(model, catalog=None, us_db=None, tw_db=None, tw_sw_db=None):
    if is_shim_query(model):
        return lookup_shim(us_db=us_db, tw_db=tw_db)
    model = normalize_model(model)
    catalog = catalog or HubSpotCatalog(family_of(model))
    bom = catalog.get_bom(model)
    result = {"model": model, "found": bom["found"], "note": bom.get("note", ""),
              "set": bom.get("set", {}), "decomposition": [], "us": {}, "tw": {}}
    if not bom["found"]:
        return result
    us_db = us_db or USInventoryDB()
    set_name = bom["set"].get("name", model)
    set_sku = bom["set"].get("sku") or ""

    # ── 門檔等配件（WP）：獨立單件、無 BOM。美國用 SKU 查、台灣用 ERP 查，數量＝件數 ──
    if is_wp(set_sku) or is_wp(set_name):
        prod = catalog._find(model) or {}
        erp = prod.get("wh_erp")
        us_r = us_db.lookup(set_sku) if set_sku else {"stock": []}
        set_stock = [{"warehouse": s["warehouse"], "qty": to_int(s["qty"])} for s in us_r["stock"]]
        result["decomposition"] = [{"code": "WP", "count": 1, "model": set_name, "sku": set_sku, "erp": erp}]
        result["us"] = {"set_stock": set_stock, "set_total": sum(x["qty"] for x in set_stock),
                        "components": [], "alt_colors": []}
        tw_db = tw_db or TWInventory()
        rec = tw_db.get(erp) if erp else None
        qty = rec["qty"] if rec else 0
        safety = rec["safety"] if rec else 0
        result["tw"] = {"components": [{"code": "WP", "erp": erp, "name": rec["name"] if rec else None,
                                        "qty": qty, "safety": safety, "need": 1,
                                        "below_safety": bool(rec) and qty < safety}],
                        "assemblable_sets": qty, "sets_1ca": qty, "sets_from_sub": 0, "sub_parts": [],
                        "bottleneck": None, "low_stock": (["WP"] if rec and qty < safety else []),
                        "alt_colors": [], "is_accessory": True}
        return result

    result["decomposition"] = [{"code": c["code"], "count": c["count"], "model": c["model"],
                                "sku": c["sku"], "erp": c["erp"]} for c in bom["components"]]

    # 美國：成品 + 零散零件
    set_us = us_db.lookup(set_name)
    set_stock = [{"warehouse": s["warehouse"], "qty": to_int(s["qty"])} for s in set_us["stock"]]
    comp_us = []
    for c in bom["components"]:
        if c["model"] == set_name:
            continue
        r = us_db.lookup(c["model"])
        rows = [{"warehouse": s["warehouse"], "qty": to_int(s["qty"])} for s in r["stock"] if to_int(s["qty"]) > 0]
        if rows:
            comp_us.append({"code": c["code"], "model": c["model"], "stock": rows,
                            "total": sum(x["qty"] for x in rows)})
    result["us"] = {"set_stock": set_stock, "set_total": sum(x["qty"] for x in set_stock),
                    "components": comp_us, "alt_colors": []}
    # 美國優先『拆組出貨』：完整套組美國無現貨時，看能否用「較小現成套組＋散片」在美國湊出整組。
    result["us"]["decomposed"] = (
        _us_decompose(model if len(model.split("-")) >= 4 or not set_sku else sku_alias(set_sku),
                      result["decomposition"], catalog, us_db)   # 名稱無尺寸（K51GG-B3-US19）→ 用 SKU 別名
        if result["us"]["set_total"] <= 0 else None)
    # 全用美國散片能湊幾組（每片 total÷每組需，取最小；有片缺貨＝0）
    result["us"]["loose_sets"] = _us_loose_sets(result["decomposition"], comp_us)

    sw = is_swing_clear(model)
    color = finish_color(set_name) or finish_color(model)

    if sw:
        # Swing Clear：台灣靠工廠 K51SW 名稱解析（HubSpot ERP 殘缺），順便拿全顏色 → 缺色提示。
        # 工廠 K51SW 全是 304；316 海洋級客製品台灣無料 → 不可拿 304 庫存冒充，直接 0（缺色提示也僅限同為 304 的顏色）。
        size = normalize_model(set_name).split("-")[1]
        is_316 = normalize_model(set_name).endswith("-316") or normalize_model(model).endswith("-316")
        tw_sw_db = tw_sw_db or TWSwingClear()
        if is_316:
            result["tw"] = {"components": [{"code": c["code"], "erp": None, "name": None, "qty": 0,
                                            "safety": 0, "need": c["count"], "below_safety": False}
                                           for c in bom["components"]],
                            "assemblable_sets": 0, "bottleneck": None, "low_stock": [],
                            "alt_colors": [], "note": "316 海洋級客製品，台灣無常備庫存"}
            result["us"]["alt_colors"] = []
            return result
        sets_possible, comps = tw_sw_db.assemblable(size, bom["components"], color)
        tw_comps = [{"code": c["code"], "erp": c["erp"], "name": None, "qty": c["qty"],
                     "safety": c["safety"], "need": c["count"], "below_safety": c["below_safety"]} for c in comps]
        low = [c["code"] for c in comps if c["below_safety"]]
        bottleneck = (min(comps, key=lambda x: x["qty"] // x["count"] if x["count"] else 0)["code"]
                      if comps else None)
        alt = []
        for ac in SW_COLORS:
            if ac == color:
                continue
            s2, _ = tw_sw_db.assemblable(size, bom["components"], ac)
            if s2 > 0:
                alt.append({"color": ac, "color_name": COLOR_NAMES.get(ac, ac), "sets": s2})
        alt.sort(key=lambda x: x["sets"], reverse=True)
        result["tw"] = {"components": tw_comps, "assemblable_sets": sets_possible,
                        "bottleneck": bottleneck, "low_stock": low, "alt_colors": alt}

        # 美國缺色提示：其他顏色的成品套組現貨
        nname = normalize_model(set_name)
        us_alt = []
        for ac in SW_COLORS:
            if ac == color or not color:
                continue
            r = us_db.lookup(nname.replace(f"-{color}", f"-{ac}", 1))
            by_wh = {s["warehouse"]: to_int(s["qty"]) for s in r["stock"] if to_int(s["qty"]) > 0}
            if by_wh:
                us_alt.append({"color": ac, "color_name": COLOR_NAMES.get(ac, ac),
                               "total": sum(by_wh.values()), "by_wh": by_wh})
        us_alt.sort(key=lambda x: x["total"], reverse=True)
        result["us"]["alt_colors"] = us_alt
        return result

    # 台灣（非 swing clear）：用 HubSpot ERP 料號比對工廠表，算可組裝組數
    tw_db = tw_db or TWInventory()
    # ── 第一層：1CA 成品單片直接配對（有現成 1CA 就先湊套，夠了根本不碰 2CA）──
    tw_comps, sets_1ca, low = [], None, []
    for c in bom["components"]:
        rec = tw_db.get(c["erp"]) if c["erp"] else None
        qty = rec["qty"] if rec else 0
        safety = rec["safety"] if rec else 0
        need = c["count"]
        # 「無法確認」單片：既無 1CA 料號、也無 2CA 半成品 → 根本查不到它的庫存。
        unverifiable = (not c["erp"]) and (not c.get("sub_parts"))
        tw_comps.append({"code": c["code"], "erp": c["erp"], "name": rec["name"] if rec else None,
                         "qty": qty, "safety": safety, "need": need,
                         "below_safety": bool(rec) and qty < safety,
                         "unverifiable": unverifiable})
        cap = qty // need if need else 0
        sets_1ca = cap if sets_1ca is None else min(sets_1ca, cap)
        if rec and qty < safety:
            low.append(c["code"])
    sets_1ca = sets_1ca or 0

    # ── 第二層：1CA 不足時，用 2CA 半成品「補組」。共用件（如背板 SA/SA1 都用）以整套需求
    #    彙總扣料，避免各單片獨立計算重複計背板而超賣。一整套的 2CA 需求 = Σ(單片用量×該片在套組數量)。──
    set_demand, sub_desc, used_by = {}, {}, {}
    for c in bom["components"]:
        for sp in c.get("sub_parts", []):
            set_demand[sp["erp"]] = set_demand.get(sp["erp"], 0) + sp["qty"] * c["count"]
            sub_desc.setdefault(sp["erp"], sp["desc"])
            # 記錄這個 2CA 是哪片單片在用（每片用幾個 × 套組裡幾片），讓輸出講清楚「卡在哪片」
            used_by.setdefault(sp["erp"], []).append(
                {"code": c["code"], "pieces": c["count"], "per_piece": sp["qty"]})
    sub_parts, sets_from_sub, sub_bottleneck = [], None, None
    for erp, per_set in set_demand.items():
        rec = tw_db.get(erp)
        qty = rec["qty"] if rec else 0
        safety = rec["safety"] if rec else 0
        below = bool(rec) and qty < safety
        cap = qty // per_set if per_set else 0
        if sets_from_sub is None or cap < sets_from_sub:
            sets_from_sub, sub_bottleneck = cap, erp
        sub_parts.append({"erp": erp, "desc": sub_desc.get(erp, ""), "name": rec["name"] if rec else None,
                          "qty": qty, "safety": safety, "per_set": per_set,
                          "below_safety": below, "in_table": bool(rec),
                          "used_by": used_by.get(erp, [])})
        if below:
            low.append(f"半成品·{sub_desc.get(erp, erp)}")
    sets_from_sub = sets_from_sub or 0

    # 「無法確認」判定：只要有任一單片既無 1CA 料號、也無 2CA 半成品路徑，就查不到它的庫存。
    # 出貨需「全部單片」都齊備，故整組可組數無法確認——絕不能拿有貨的單片假裝整組能出（會超賣）。
    missing_erp = [c["code"] for c in bom["components"]
                   if (not c["erp"]) and (not c.get("sub_parts"))]
    if missing_erp:
        result["tw"] = {"components": tw_comps, "assemblable_sets": None,
                        "sets_1ca": sets_1ca, "sets_from_sub": sets_from_sub, "sub_parts": sub_parts,
                        "bottleneck": None, "low_stock": low, "alt_colors": [],
                        "unconfirmable": True, "missing_erp": missing_erp}
        return result

    total_sets = sets_1ca + sets_from_sub
    # bottleneck：有用到 2CA 補組（或完全沒 1CA）時，再多組就是卡在最緊的半成品
    # （1CA 成品已全部用完）；只有 1CA 能組、2CA 補不出任何一組時，才報最緊的單片。
    if not sub_parts or (sets_from_sub == 0 and sets_1ca > 0):
        bottleneck = (min(tw_comps, key=lambda x: x["qty"] // x["need"] if x["need"] else 0)["code"]
                      if tw_comps else None)
    else:
        bottleneck = sub_bottleneck
    result["tw"] = {"components": tw_comps, "assemblable_sets": total_sets,
                    "sets_1ca": sets_1ca, "sets_from_sub": sets_from_sub, "sub_parts": sub_parts,
                    "bottleneck": bottleneck, "low_stock": low, "alt_colors": [],
                    "unconfirmable": False, "missing_erp": []}
    return result


# ---------- 任何顏色：顏色 × 倉庫 矩陣 ----------
def _us_loose_sets(decomposition, comp_us):
    have = {c["code"]: c["total"] for c in comp_us or []}
    caps = [have.get(d["code"], 0) // d["count"] for d in decomposition or [] if d.get("count")]
    return min(caps) if caps else 0


def us_ship(r):
    """美國實際可出組數＝max(現成套組, 全散片湊, 子集套組＋散片拆組)。三種共用散片，取最大、不相加。
    回 (組數, 方式)：方式 ready / loose / split / None。"""
    us = r.get("us") or {}
    opts = [(us.get("set_total") or 0, "ready"), (us.get("loose_sets") or 0, "loose"),
            (((us.get("decomposed") or {}).get("sets")) or 0, "split")]
    n, how = max(opts, key=lambda x: x[0])
    return (n, how) if n > 0 else (0, None)


def lookup_all_colors(base, catalog=None, us_db=None, tw_db=None, tw_sw_db=None, include_316=False):
    """任何顏色。include_316=True（客戶要 316）→ 316 與 304 各色一起列，316 排前面。"""
    base = normalize_model(base)
    catalog = catalog or HubSpotCatalog(family_of(base))
    us_db = us_db or USInventoryDB()
    if is_swing_clear(base):
        tw_sw_db = tw_sw_db or TWSwingClear()
    else:
        tw_db = tw_db or TWInventory()
    variants = catalog.list_variants(base, include_316=include_316)
    rows = []
    for v in variants:
        r = lookup(v["model"], catalog=catalog, us_db=us_db, tw_db=tw_db, tw_sw_db=tw_sw_db)
        if not r["found"]:
            continue
        us_by_wh = {x["warehouse"]: x["qty"] for x in r["us"]["set_stock"]}
        ship, how = us_ship(r)
        rows.append({
            "finish": v["finish"], "color": v.get("color", v["finish"]), "model": v["model"],
            "grade": v.get("grade", "304"),
            "us_by_wh": us_by_wh, "us_total": r["us"]["set_total"],
            "us_ship": ship, "us_ship_how": how,
            "us_loose_sets": r["us"].get("loose_sets") or 0,
            "us_split": ((r["us"].get("decomposed") or {}).get("sets")) or 0,
            "in_process": r["tw"]["assemblable_sets"], "tw_low": bool(r["tw"]["low_stock"]),
            "tw_unconfirmable": bool(r["tw"].get("unconfirmable")),
            "missing_erp": r["tw"].get("missing_erp") or [],
            "bottleneck": r["tw"]["bottleneck"],
            "tw_components": r["tw"]["components"],   # 每色的 SA/SA1 料號+台灣庫存
            "tw_sub_parts": r["tw"].get("sub_parts") or [],
            "tw_sets_1ca": r["tw"].get("sets_1ca", 0),
            "us_loose": r["us"]["components"],         # 美國零散零件
            "us_set_stock": r["us"]["set_stock"],      # 美國現成套組各倉
            "us_decomposed": r["us"].get("decomposed"),  # 拆組（子集套組＋散片）明細
            "decomposition": r["decomposition"],
        })
    # 排序：美國可出（含散片/拆組）多的在前，其次台灣可組多的（無法確認的 in_process=None 視為 -1 排最後）
    rows.sort(key=lambda x: (x["grade"] == "316", x["us_ship"],
                             x["in_process"] if x["in_process"] is not None else -1),
              reverse=True)   # 316 先（只有 include_316 才會有），各組內美國可出多的在前
    # 有貨的倉（任一顏色 >0）才當欄位
    whs = set()
    for r in rows:
        for w, q in r["us_by_wh"].items():
            if q > 0:
                whs.add(w)
    return {"base": base, "found": bool(rows), "rows": rows, "warehouses": sorted(whs)}


def color_alternatives(model, catalog=None, us_db=None, tw_db=None, tw_sw_db=None):
    """查的型號沒貨時的替代建議：同套組其他顏色（304 方角純色）＋ 316 時的「同色 304」。
    回 [{finish, color, model, us_ship, us_ship_how, tw_sets, same_color_304}]，只含有貨者；
    同色 304 排最前，其餘依美國可出、台灣可組排序。"""
    m = normalize_model(model)
    base = base_of(m)
    is_316 = m.endswith("-316")
    color = finish_color(m)
    grid = lookup_all_colors(base, catalog=catalog, us_db=us_db, tw_db=tw_db, tw_sw_db=tw_sw_db,
                             include_316=is_316)   # 316：316 與 304 各色都看
    out = []
    for r in grid["rows"]:
        if normalize_model(r["model"]) == m:
            continue
        tw_sets = r["in_process"] or 0
        if r["us_ship"] <= 0 and tw_sets <= 0:
            continue
        out.append({"finish": r["finish"], "color": r["color"], "model": r["model"],
                    "grade": r.get("grade", "304"),
                    "us_ship": r["us_ship"], "us_ship_how": r["us_ship_how"], "tw_sets": tw_sets,
                    "same_color_304": bool(is_316 and r["finish"] == color)})
    # 316：同色 304 第一，其次其他顏色 316，再來其他顏色 304；各組內美國可出多的在前
    out.sort(key=lambda a: (a["same_color_304"], a["grade"] == "316", a["us_ship"], a["tw_sets"]),
             reverse=True)
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--all-colors", action="store_true")
    a = ap.parse_args()
    out = (lookup_all_colors(base_of(a.model), include_316=wants_316(a.model)) if a.all_colors
           else lookup(a.model))
    print(json.dumps(out, ensure_ascii=False, indent=2))
