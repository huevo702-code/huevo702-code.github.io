#!/usr/bin/env python3
"""
Builds a consolidated 4-fund portfolio dataset (`data/portfolio.json`) by merging all holdings,
after-market closes, prices, yields, sectors, and countries across:
  0: FZROX (FZROX_Pocket.html)
  1: FZILX (FZILX_Pocket.html)
  2: VT    (VT_Pocket.html)
  3: QNDX  (QNDX_Pocket_v2.html)
"""

import json
import os
import re

UNIFIED_SECS = [
    "Information Technology",
    "Financials",
    "Health Care",
    "Consumer Discretionary",
    "Communication Services",
    "Industrials",
    "Consumer Staples",
    "Energy",
    "Utilities",
    "Real Estate",
    "Materials",
    "Cash & Equivalents",
    "Other / Unclassified",
]
SEC_IDX = {name: i for i, name in enumerate(UNIFIED_SECS)}

SUF_CC = {
    "TW": "TW", "TWO": "TW", "KS": "KR", "KQ": "KR", "T": "JP", "L": "GB", "AS": "NL",
    "SW": "CH", "DE": "DE", "HK": "HK", "TO": "CA", "AX": "AU", "PA": "FR", "CO": "DK",
    "ST": "SE", "OL": "NO", "HE": "FI", "MI": "IT", "MC": "ES", "BR": "BE", "VI": "AT",
    "LS": "PT", "SI": "SG", "NS": "IN", "BO": "IN", "SA": "BR", "MX": "MX", "JO": "ZA",
    "IS": "TR", "SR": "SA", "QA": "QA", "TA": "IL", "WA": "PL", "BK": "TH", "KL": "MY",
    "JK": "ID", "NZ": "NZ", "PR": "CZ", "BD": "HU", "AT": "GR", "SN": "CL", "CL": "CO",
    "AD": "AE", "PS": "PH", "KW": "KW", "CA": "EG", "RO": "RO",
}

DM_COUNTRIES = {
    "AU", "AT", "BE", "CA", "DK", "FI", "FR", "DE", "HK", "IE", "IL", "IT", "JP",
    "NL", "NZ", "NO", "PT", "SG", "ES", "SE", "CH", "GB",
}

CORP_WORDS = {
    "inc", "corp", "corporation", "ltd", "limited", "plc", "co", "company", "holdings",
    "holding", "group", "sa", "se", "ag", "nv", "as", "asa", "ab", "oyj", "spa", "srl",
    "kgaa", "bhd", "tbk", "pcl", "pjsc", "jsc", "sab", "cv", "de", "the", "a", "s", "pbc",
}


def map_sec(name):
    if name in SEC_IDX:
        return SEC_IDX[name]
    if "Cash" in name:
        return SEC_IDX["Cash & Equivalents"]
    return SEC_IDX["Other / Unclassified"]


def norm_ticker_key(ticker, cc, is_cash=False):
    if is_cash or ticker == "CF.TAXMM":
        return "CASH:CF.TAXMM"
    t = ticker.upper().strip()
    if cc == "US" and "." not in t:
        return "US:" + t.replace("/", ".")
    if "." in t:
        base, suf = t.rsplit(".", 1)
        if suf in SUF_CC and not (cc == "US" and len(suf) == 1):
            ex_cc = SUF_CC[suf]
            if ex_cc == "HK" and base.isdigit():
                base = str(int(base))
            base = base.replace("-", "").rstrip("/")
            return f"{ex_cc}:{base}"
    if cc == "US":
        return "US:" + t.replace("/", ".")
    base = t.replace("-", "").rstrip("/")
    if cc == "HK" and base.isdigit():
        base = str(int(base))
    return f"{cc}:{base}"


def norm_name(nm):
    s = nm.lower()
    s = re.sub(r"\bbkg\b", "banking", s)
    s = re.sub(r"\b(class [a-z]|series [a-z]|cl [a-z]|reg|registered|common|ordinary|shares|adr|ads)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    toks = s.split()
    while len(toks) > 1 and toks[-1] in CORP_WORDS:
        toks.pop()
    return " ".join(toks)


def load_html_data(path, cfg_var, hold_id):
    with open(path, "r", encoding="utf-8") as f:
        s = f.read()
    cfg = json.loads(re.search(rf"window\.{cfg_var}\s*=\s*(\{{.*?\}});\s*</script>", s, re.DOTALL).group(1))
    rows = json.loads(re.search(rf'<script id="{hold_id}" type="application/json">(.*?)</script>', s, re.DOTALL).group(1))
    return s, cfg, rows


def build_consolidated(site_dir):
    fz_s, fz_c, fz_h = load_html_data(os.path.join(site_dir, "FZROX_Pocket.html"), "FZROXP", "fzrox-holdings")
    fi_s, fi_c, fi_h = load_html_data(os.path.join(site_dir, "FZILX_Pocket.html"), "FZILXP", "fzilx-holdings")
    vt_s, vt_c, vt_h = load_html_data(os.path.join(site_dir, "VT_Pocket.html"), "VTP", "vt-holdings")
    qn_s, qn_c, qn_h = load_html_data(os.path.join(site_dir, "QNDX_Pocket_v2.html"), "QNDXP", "qndx-holdings")

    # Parse CLOSES0 for VT and QNDX
    vt_closes = json.loads(re.search(r"const CLOSES0 = (\{.*?\});", vt_s).group(1).replace("'", '"'))
    qn_closes = json.loads(re.search(r"const CLOSES0 = (\{.*?\});", qn_s).group(1).replace("'", '"'))
    fz_closes = fz_c["CLOSES"]
    fi_closes = fi_c["CLOSES"]

    def latest_pair(cl_map):
        ds = sorted(cl_map.keys())
        return ds[-1], float(cl_map[ds[-1]]), ds[-2], float(cl_map[ds[-2]])

    fz_d, fz_px, fz_pd, fz_ppx = latest_pair(fz_closes)
    fi_d, fi_px, fi_pd, fi_ppx = latest_pair(fi_closes)
    vt_d, vt_px, vt_pd, vt_ppx = latest_pair(vt_closes)
    qn_d, qn_px, qn_pd, qn_ppx = latest_pair(qn_closes)

    # Exact dividend per share metrics
    fz_dps = sum((r[8] / 1e6 * fz_c["NAV"] / r[9]) * (r[9] * r[11] / 100.0) for r in fz_h if r[11] > 0 and r[9] > 0)
    fi_net_dps = float(fi_c["NEXT"]["lastAmt"])
    fi_gross_dps = sum((r[9] / 1e6 * fi_c["NAV"] / r[10]) * (r[10] * r[14] / 100.0) for r in fi_h if r[14] > 0 and r[10] > 0)
    vt_dps = 0.3272 + 0.5627 + 0.4084 + 1.1642
    qn_Q = qn_c["TNA"] / qn_c["NAV"]
    qn_gross = sum((r[6] / qn_Q) * qn_c["DIVS"][r[1]]["d"] for r in qn_h if r[1] in qn_c["DIVS"] and qn_c["DIVS"][r[1]]["d"] > 0)
    qn_net_dps = max(0.0, qn_gross - qn_c["NAV"] * (qn_c["EXPENSE"] / 100.0))

    # Build unified country dictionary
    countries = {"US": "United States"}
    for cmap in (vt_c.get("COUNTRIES", {}), fi_c.get("COUNTRIES", {}), qn_c.get("COUNTRIES", {})):
        for cc, val in cmap.items():
            countries[cc] = val[0] if isinstance(val, list) else str(val)

    # Consolidated security store keyed by canonical ID
    items = {}
    name_index = {}  # norm_name -> list of canon_ids

    def register_item(cid, ticker, name, cc, mkt, sec_i, px, chg, dy, fund_idx, w_pct, per_sh):
        rec = items.get(cid)
        if rec is None:
            rec = {
                "t": ticker, "n": name, "cc": cc, "mkt": mkt, "sec": sec_i,
                "px": px, "chg": chg, "dy": dy, "f": {}, "has_fresh": (fund_idx in (0, 1)),
            }
            items[cid] = rec
            nn = norm_name(name)
            if nn and len(nn) >= 3:
                name_index.setdefault(nn, []).append(cid)
        else:
            # Prefer fresh daily pricing & yield from FZROX/FZILX over filing snapshots
            if fund_idx in (0, 1) and not rec["has_fresh"]:
                rec["px"] = px
                rec["chg"] = chg
                rec["dy"] = dy
                rec["has_fresh"] = True
            elif rec["px"] <= 0 and px > 0:
                rec["px"] = px
            if rec["chg"] is None and chg is not None:
                rec["chg"] = chg
            if rec["dy"] <= 0 and dy > 0:
                rec["dy"] = dy
            if rec["sec"] == SEC_IDX["Other / Unclassified"] and sec_i != SEC_IDX["Other / Unclassified"]:
                rec["sec"] = sec_i
        # Aggregate if same fund somehow maps twice to same cid
        fk = str(fund_idx)
        if fk in rec["f"]:
            rec["f"][fk][0] = round(rec["f"][fk][0] + w_pct, 5)
            rec["f"][fk][1] = round(rec["f"][fk][1] + per_sh, 8)
        else:
            rec["f"][fk] = [round(w_pct, 5), round(per_sh, 8)]

    def find_existing(cid, name, cc, fund_idx):
        fk = str(fund_idx)
        if cid in items and fk not in items[cid]["f"]:
            return cid
        if cid in items:
            return cid
        nn = norm_name(name)
        if not nn or nn not in name_index:
            return cid
        cands = [c for c in name_index[nn] if fk not in items[c]["f"]]
        if not cands:
            return cid
        # Prefer exact country match when name >= 3 chars
        for c in cands:
            if items[c]["cc"] == cc and items[c]["mkt"] != "C":
                return c
        # Otherwise accept unique global company name match when >= 5 chars (e.g. Airbus NL/FR, Spotify SE/US)
        if len(nn) >= 5 and len(cands) == 1 and items[cands[0]]["mkt"] != "C":
            return cands[0]
        return cid

    # 1. Seed with FZROX (fund_idx = 0) — fresh US prices & yields
    for r in fz_h:
        rk, tk, nm, cat, sub_i, sec_i, sh, mv, wu, px, chg, dy, df, up = r
        is_cash = (cat == "C")
        cc = "US"
        mkt = "C" if is_cash else ("US" if cat == "D" else cat)
        cid = norm_ticker_key(tk, cc, is_cash)
        w_pct = wu / 10000.0
        per_sh = ((wu / 1e6) * fz_c["NAV"] / px) if px > 0 else (sh / (fz_c["TNA"] / fz_c["NAV"]))
        sec_u = map_sec(fz_c["SECS"][sec_i])
        register_item(cid, tk, nm, cc, mkt, sec_u, px, chg, dy, 0, w_pct, per_sh)

    # 2. Merge FZILX (fund_idx = 1) — fresh international USD prices & yields
    for r in fi_h:
        rk, tk, nm, cc, mkt, sub_i, sec_i, sh, mv, wu, upx, lpx, cur, chg, dy, df, up = r
        is_cash = (mkt == "C")
        cid = find_existing(norm_ticker_key(tk, cc, is_cash), nm, cc, 1)
        w_pct = wu / 10000.0
        per_sh = ((wu / 1e6) * fi_c["NAV"] / upx) if upx > 0 else (sh / (fi_c["TNA"] / fi_c["NAV"]))
        sec_u = map_sec(fi_c["SECS"][sec_i])
        register_item(cid, tk, nm, cc, mkt, sec_u, upx, chg, dy, 1, w_pct, per_sh)

    # 3. Merge QNDX (fund_idx = 3) — fresh Nasdaq-100 prices & yields
    for r in qn_h:
        rk, tk, nm, cc, sub_i, sec_i, sh, mv, px, mcap, mcap_s, is_new = r
        cid = find_existing(norm_ticker_key(tk, cc, False), nm, cc, 3)
        w_pct = (mv / qn_c["TNA"]) * 100.0
        per_sh = sh / qn_Q
        d_info = qn_c["DIVS"].get(tk)
        dy = float(d_info["y"]) if (d_info and d_info.get("d", 0) > 0) else 0.0
        mkt = "US" if cc == "US" else ("DM" if cc in DM_COUNTRIES else "EM")
        sec_u = map_sec(qn_c["SECS"][sec_i])
        register_item(cid, tk, nm, cc, mkt, sec_u, px, None, dy, 3, w_pct, per_sh)

    # 4. Merge VT (fund_idx = 2) — all 9,996 global holdings
    vt_Q = vt_c["TNA"] / vt_c["NAV"]
    vt_divs = vt_c.get("DIVS", {})
    for r in vt_h:
        rk, tk, nm, cc, sub_i, sec_i, sh, mv, rec = r
        cid = find_existing(norm_ticker_key(tk, cc, False), nm, cc, 2)
        w_pct = (mv / vt_c["TNA"]) * 100.0
        per_sh = sh / vt_Q
        px = round(mv / sh, 4) if sh > 0 else 0.0
        d_info = vt_divs.get(f"{tk}|{cc}")
        dy = float(d_info["y"]) if (d_info and d_info.get("d", 0) > 0) else 0.0
        mkt = "US" if cc == "US" else ("DM" if cc in DM_COUNTRIES else "EM")
        sec_u = map_sec(vt_c["SECS"][sec_i])
        register_item(cid, tk, nm, cc, mkt, sec_u, px, None, dy, 2, w_pct, per_sh)

    # Add VT cash/residual line (~1.44%) so VT sums cleanly to 100.00%
    vt_eq_w = sum(v["f"]["2"][0] for v in items.values() if "2" in v["f"])
    if 100.0 - vt_eq_w > 0.01:
        register_item(
            "CASH:VT.RESIDUAL", "VT.CASH", "VT Cash & Short-Term Residual", "US", "C",
            SEC_IDX["Cash & Equivalents"], 1.0, 0.0, 3.9, 2, round(100.0 - vt_eq_w, 5), round((100.0 - vt_eq_w) / 100.0 * vt_px, 6)
        )

    # Sort rows descending by equal-weight sum across all 4 funds (so biggest companies appear first)
    def sort_score(rec):
        return -sum(pair[0] for pair in rec["f"].values())

    compact_rows = []
    for rec in sorted(items.values(), key=sort_score):
        px_out = round(rec["px"], 2) if rec["px"] >= 1.0 else round(rec["px"], 4)
        chg_out = round(rec["chg"], 2) if rec["chg"] is not None else None
        dy_out = round(rec["dy"], 2) if rec["dy"] > 0 else 0
        # Compact fund map: keep 4-decimal weight & compact per-share
        f_compact = {}
        for fk, (wp, ps) in rec["f"].items():
            f_compact[fk] = [round(wp, 4), float(f"{ps:.6g}")]
        compact_rows.append([
            rec["t"], rec["n"], rec["cc"], rec["mkt"], rec["sec"], px_out, chg_out, dy_out, f_compact
        ])

    # Build multi-class company alias map (combining dual-class tickers across the consolidated table)
    aliases = {
        "GOOGL": "Alphabet Inc", "GOOG": "Alphabet Inc",
        "FOXA": "Fox Corp", "FOX": "Fox Corp",
        "NWSA": "News Corp", "NWS": "News Corp",
        "BRK.A": "Berkshire Hathaway Inc", "BRK.B": "Berkshire Hathaway Inc",
        "HEI.A": "HEICO Corp", "HEI": "HEICO Corp",
        "LEN": "Lennar Corp", "LEN.B": "Lennar Corp",
        "BF.B": "Brown-Forman Corp", "BF.A": "Brown-Forman Corp",
        "UHAL.B": "U-Haul Holding Co", "UHAL": "U-Haul Holding Co",
        "Z": "Zillow Group Inc", "ZG": "Zillow Group Inc",
        "FWONK": "Liberty Media Corp", "FWONA": "Liberty Media Corp",
        "005930.KS": "Samsung Electronics Co Ltd", "005935.KS": "Samsung Electronics Co Ltd",
        "ROG.SW": "Roche Holding AG", "RO.SW": "Roche Holding AG",
    }

    fund_counts = [sum(1 for r in compact_rows if str(fi) in r[8]) for fi in range(4)]
    latest_asof, latest_prev = max((fz_d, fz_pd), (fi_d, fi_pd), (vt_d, vt_pd), (qn_d, qn_pd))

    payload = {
        "asof": latest_asof,
        "prevDate": latest_prev,
        "secs": UNIFIED_SECS,
        "countries": countries,
        "aliases": aliases,
        "funds": [
            {
                "idx": 0, "id": "FZROX", "name": "Fidelity ZERO Total Market Index Fund",
                "file": "FZROX_Pocket.html", "key": "fzrox-pocket:v1", "color": "#059669",
                "er": 0.0, "price": fz_px, "prev": fz_ppx, "asof": fz_d, "prevDate": fz_pd,
                "dps": round(fz_dps, 6), "count": fund_counts[0],
                "payFreq": "Annual (Mid-Dec)", "lastPay": fz_c["NEXT"]["lastEx"],
                "lastAmt": fz_c["NEXT"]["lastAmt"], "nextWindow": fz_c["NEXT"]["window"],
                "closes": fz_closes,
            },
            {
                "idx": 1, "id": "FZILX", "name": "Fidelity ZERO International Index Fund",
                "file": "FZILX_Pocket.html", "key": "fzilx-pocket:v1", "color": "#7c3aed",
                "er": 0.0, "price": fi_px, "prev": fi_ppx, "asof": fi_d, "prevDate": fi_pd,
                "dps": round(fi_net_dps, 6), "grossDps": round(fi_gross_dps, 6), "count": fund_counts[1],
                "payFreq": "Annual (Mid-Dec)", "lastPay": fi_c["NEXT"]["lastEx"],
                "lastAmt": fi_c["NEXT"]["lastAmt"], "nextWindow": fi_c["NEXT"]["window"],
                "closes": fi_closes,
            },
            {
                "idx": 2, "id": "VT", "name": "Vanguard Total World Stock ETF",
                "file": "VT_Pocket.html", "key": "vt-pocket:v1", "color": "#2563eb",
                "er": 0.06, "price": vt_px, "prev": vt_ppx, "asof": vt_d, "prevDate": vt_pd,
                "dps": round(vt_dps, 6), "count": fund_counts[2],
                "payFreq": "Quarterly (Mar/Jun/Sep/Dec)", "lastPay": "2026-12-22",
                "lastAmt": 1.1642, "nextWindow": "Late Mar 2027",
                "closes": vt_closes,
            },
            {
                "idx": 3, "id": "QNDX", "name": "SPDR Portfolio Nasdaq 100 ETF",
                "file": "QNDX_Pocket_v2.html", "key": "qndx-pocket:v1", "color": "#0284c7",
                "er": 0.10, "price": qn_px, "prev": qn_ppx, "asof": qn_d, "prevDate": qn_pd,
                "dps": round(qn_net_dps, 6), "count": fund_counts[3],
                "payFreq": "Quarterly (Mar/Jun/Sep/Dec)", "lastPay": "2026-12-23",
                "lastAmt": 0.04712, "nextWindow": "Late Mar 2027",
                "closes": qn_closes,
            },
        ],
        "rows": compact_rows,
    }

    data_dir = os.path.join(site_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    out_path = os.path.join(data_dir, "portfolio.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)

    overlap_cnt = sum(1 for r in compact_rows if len(r[8]) >= 2)
    import sys
    print(f"Built {out_path}: {len(compact_rows):,} unique securities ({overlap_cnt:,} held in 2+ funds), {os.path.getsize(out_path):,} bytes", file=sys.stderr)
    return payload


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default=".")
    a = p.parse_args()
    build_consolidated(a.dir)
