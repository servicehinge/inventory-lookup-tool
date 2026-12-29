#!/usr/bin/env python3
"""庫存查詢回歸測試：拿真實 HubSpot＋美國表＋台灣 AU1，查 cases.json 裡的型號，跟 golden.json 比。

比的是「不該每天變」的結構，不比庫存數量（數量每天變，只印出來給人看）：
  - 找不找得到、HubSpot 套組名稱、套組碼
  - 拆成哪幾片、每片幾個、每片的 ERP 料號
  - 台灣是否「無法確認」、缺料號的是哪幾片
  - 任何顏色：列出哪些顏色/鋼級
另外每個型號都檢查一條規則（不靠 golden）：拆出來的單片一定要在 HubSpot 找得到。
（2026-12-29 的 400Z 錯誤就是這條會抓到的：拆出 K51M-DS-B3-… 這種不存在的名稱。）

用法（在 app/ 目錄）：
  python3 tests/run_regression.py            # 跑全部，跟 golden 比
  python3 tests/run_regression.py --update   # 重寫 golden（人工確認結果正確後才用）
憑證讀 app/.streamlit/secrets.toml（HUBSPOT_API_TOKEN＋gcp_service_account），或已設好的環境變數。
"""
import argparse
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)


def _load_credentials():
    path = os.path.join(APP, ".streamlit", "secrets.toml")
    if os.path.exists(path):
        import tomllib
        with open(path, "rb") as f:
            sec = tomllib.load(f)
        os.environ.setdefault("HUBSPOT_API_TOKEN", sec.get("HUBSPOT_API_TOKEN", ""))
        if "gcp_service_account" in sec and not os.environ.get("GOOGLE_SA_KEY"):
            tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
            json.dump(dict(sec["gcp_service_account"]), tmp)
            tmp.close()
            os.environ["GOOGLE_SA_KEY"] = tmp.name
            return tmp.name
    return None


def snapshot_single(ic, r, model):
    """lookup 結果 → 拿來比對的結構（不含數量）＋給人看的數量。"""
    tw = r.get("tw") or {}
    snap = {
        "found": r["found"],
        "set_name": (r.get("set") or {}).get("name"),
        "set_code": ic.set_code_of(model),
        "pieces": [[d["code"], d["count"], d["erp"]] for d in r.get("decomposition", [])],
        "tw_unconfirmable": bool(tw.get("unconfirmable")),
        "missing_erp": sorted(tw.get("missing_erp") or []),
    }
    ship, how = ic.us_ship(r) if r["found"] else (0, None)
    info = {"tw_sets": tw.get("assemblable_sets"),
            "tw_qty": {c["code"]: c["qty"] for c in tw.get("components", [])},
            "us_ship": ship, "us_how": how}
    return snap, info


def rule_violations(r):
    """不靠 golden 的規則：多片套組拆出來的單片都要在 HubSpot 找得到（有 SKU）。"""
    bad = []
    pieces = r.get("decomposition", [])
    if r["found"] and len(pieces) > 1:
        for d in pieces:
            if not d.get("sku"):
                bad.append(f"單片 {d['code']} 組出的名稱 {d['model']} 在 HubSpot 找不到")
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="用這次結果重寫 golden.json")
    ap.add_argument("--only", help="只跑型號含這段文字的 case")
    a = ap.parse_args()

    tmp_key = _load_credentials()
    try:
        import inventory_core as ic
        cases = json.load(open(os.path.join(HERE, "cases.json"), encoding="utf-8"))
        golden_path = os.path.join(HERE, "golden.json")
        golden = json.load(open(golden_path, encoding="utf-8")) if os.path.exists(golden_path) else {}
        us_db, tw_db = ic.USInventoryDB(), ic.TWInventory()
        catalogs = {}

        def cat(fam):
            if fam not in catalogs:
                catalogs[fam] = ic.HubSpotCatalog(fam)
            return catalogs[fam]

        new_golden, fails = {}, 0
        for c in cases:
            model, kind = c["model"], c.get("kind", "single")
            if a.only and a.only.upper() not in model.upper():
                continue
            key = f"{kind}:{model}"
            problems = []
            if kind == "any_color":
                base = ic.base_of(model)
                g = ic.lookup_all_colors(base, catalog=cat(ic.family_of(base)), us_db=us_db, tw_db=tw_db,
                                         include_316=ic.wants_316(model))
                snap = {"base": base, "found": g["found"],
                        "rows": [[x["finish"], x["grade"]] for x in g["rows"]]}
                info = {x["finish"]: [x["us_ship"], x["in_process"]] for x in g["rows"]}
                snap["rows"].sort()
            else:
                r = ic.lookup(model, catalog=cat(ic.family_of(ic.normalize_model(model))), us_db=us_db, tw_db=tw_db)
                snap, info = snapshot_single(ic, r, model)
                problems += rule_violations(r)
            new_golden[key] = snap
            if not a.update:
                if key not in golden:
                    problems.append("golden 沒有這個 case（先人工確認後跑 --update）")
                elif golden[key] != snap:
                    for k in snap:
                        if golden[key].get(k) != snap[k]:
                            problems.append(f"{k}: 預期 {golden[key].get(k)!r} → 實際 {snap[k]!r}")
            for k in c.get("expect", {}):   # cases.json 裡人工寫死的關鍵答案
                if snap.get(k) != c["expect"][k]:
                    problems.append(f"[人工答案] {k}: 預期 {c['expect'][k]!r} → 實際 {snap.get(k)!r}")
            status = "FAIL" if problems else "ok  "
            fails += bool(problems)
            print(f"{status} {model:34} {c.get('note', '')}")
            print(f"       數量（僅供參考）: {json.dumps(info, ensure_ascii=False)}")
            for p in problems:
                print(f"       ✗ {p}")
        if a.update:
            golden.update(new_golden)
            with open(golden_path, "w", encoding="utf-8") as f:
                json.dump(golden, f, ensure_ascii=False, indent=1, sort_keys=True)
            print(f"\n已寫入 golden.json（{len(new_golden)} 個 case）")
        print(f"\n共 {len(new_golden)} 個，失敗 {fails} 個")
        return 1 if fails and not a.update else 0
    finally:
        if tmp_key:
            os.unlink(tmp_key)


if __name__ == "__main__":
    sys.exit(main())
