#!/usr/bin/env python3
"""
Daily after-market updater for all 4 Pocket apps (FZROX, FZILX, VT, QNDX) and the unified Hub (index.html).
Fetches settled closes, FX rates, stock prices, and corporate actions directly from Yahoo Finance chart endpoints,
rebalances weights with Hamilton largest-remainder allocation, updates static HTML previews, and validates all
inline <script> blocks with `node --check`.

Exit codes:
  0 - Updated one or more apps successfully.
  2 - Markets closed / all apps already up to date (no files modified).
  1 - Unexpected error.
"""

import argparse
import html as html_lib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import zoneinfo

import requests
from requests.adapters import HTTPAdapter

ET = zoneinfo.ZoneInfo("America/New_York")
YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_host_ctr = 0


def make_session(pool_size=26):
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size, max_retries=3)
    s.mount("https://", adapter)
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    return s


def yahoo_get(session, path, timeout=12, retries=4):
    global _host_ctr
    idx = _host_ctr
    _host_ctr += 1
    last_resp = None
    for attempt in range(retries):
        host = YAHOO_HOSTS[(idx + attempt) % len(YAHOO_HOSTS)]
        url = f"https://{host}{path}"
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code == 200:
                return r
            last_resp = r
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.0 * (2 ** attempt))
                continue
            return r
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.8 * (attempt + 1))
    return last_resp


def fmt_usd(x, small_digits=4):
    a = abs(x)
    if a >= 0.01 or a == 0:
        s = f"{a:,.2f}"
    elif a < 0.0001 and small_digits >= 5:
        s = f"{a:.5f}"
    else:
        s = f"{a:.{small_digits}f}"
    return ("−$" if x < 0 else "$") + s


def fmt_shr(x):
    if not (x > 0):
        return "0"
    return f"{x:,.4f}" if x >= 0.0001 else f"{x:.3g}"


def fmt_chg(c):
    if abs(c) < 0.005:
        return "0.00%"
    return ("+" if c > 0 else "−") + f"{abs(c):.2f}%"


def fmt_mcap(v):
    if v >= 1e12:
        return f"{v / 1e12:.2f}T"
    if v >= 1e9:
        return f"{v / 1e9:.2f}B"
    if v >= 1e6:
        return f"{v / 1e6:.1f}M"
    return str(int(round(v)))


def d_short(iso):
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%b %-d")


def d_full(iso):
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%b %-d, %Y")


def fetch_fund_closes(session, sym, rng="1mo"):
    path = f"/v8/finance/chart/{sym}?range={rng}&interval=1d&events=div"
    r = yahoo_get(session, path, timeout=15, retries=5)
    if r is None:
        raise RuntimeError(f"Failed to fetch chart for {sym}")
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    closes = {}
    for t, c in zip(res.get("timestamp", []), res["indicators"]["quote"][0].get("close", [])):
        if c is not None and c > 0:
            closes[datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d")] = round(float(c), 2)
    meta = res.get("meta", {})
    mp = meta.get("regularMarketPrice")
    mt = meta.get("regularMarketTime")
    if mp and mp > 0 and mt:
        md = datetime.fromtimestamp(mt, ET).strftime("%Y-%m-%d")
        closes[md] = round(float(mp), 2)
    divs = []
    for _, dv in res.get("events", {}).get("dividends", {}).items():
        divs.append((datetime.fromtimestamp(dv["date"], ET).strftime("%Y-%m-%d"), float(dv["amount"])))
    divs.sort()
    return closes, divs


def hamilton_allocate(mvs, tickers, total_units=1_000_000):
    total_mv = sum(mvs)
    quotas = [(mv / total_mv) * total_units for mv in mvs]
    bases = [int(q) for q in quotas]
    rems = [q - b for q, b in zip(quotas, bases)]
    shortfall = total_units - sum(bases)
    order = sorted(range(len(mvs)), key=lambda i: (-rems[i], -mvs[i], tickers[i]))
    for idx in order[:shortfall]:
        bases[idx] += 1
    assert sum(bases) == total_units
    return bases


def validate_html_scripts(html_str, label):
    scripts = list(re.finditer(r"<script([^>]*)>(.*?)</script>", html_str, re.DOTALL))
    assert scripts, f"{label}: no script tags found"
    for idx, m in enumerate(scripts):
        attrs, code = m.group(1), m.group(2)
        if 'type="application/json"' in attrs:
            json.loads(code)
        else:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(code)
                tmp_path = tf.name
            try:
                res = subprocess.run(["node", "--check", tmp_path], capture_output=True, text=True)
                if res.returncode != 0:
                    raise RuntimeError(f"{label} script[{idx}] syntax error:\n{res.stderr}")
            finally:
                os.remove(tmp_path)


def update_fzrox(session, site_dir, force=False):
    path = os.path.join(site_dir, "FZROX_Pocket.html")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    fz = json.loads(re.search(r"window\.FZROXP\s*=\s*(\{.*?\});\s*</script>", content, re.DOTALL).group(1))
    holdings = json.loads(re.search(r'<script id="fzrox-holdings" type="application/json">(.*?)</script>', content, re.DOTALL).group(1))
    prev_asof = fz["ASOF_CLOSE"]
    prev_nav = float(fz["NAV"])

    closes, divs = fetch_fund_closes(session, "FZROX")
    dates = sorted(closes.keys())
    new_asof = dates[-1]
    new_nav = closes[new_asof]
    prev_date = dates[-2]
    prev_close = closes[prev_date]
    day_chg = round(new_nav - prev_close, 2)
    day_chg_pct = round((new_nav - prev_close) / prev_close * 100.0, 3)

    if not force and new_asof <= prev_asof and abs(new_nav - prev_nav) < 0.005:
        dps = sum((r[8] / 1e6 * prev_nav / r[9]) * (r[9] * r[11] / 100.0) for r in holdings if r[11] > 0 and r[9] > 0)
        return {
            "updated": False, "asof": prev_asof, "prevDate": prev_date, "price": prev_nav, "prev": prev_close,
            "chg": day_chg, "chgPct": day_chg_pct, "dps": dps,
            "top25": [[r[1], r[2], round(r[8] / 10000, 4)] for r in holdings[:25]],
        }

    # Check for newly paid annual distribution
    for ex_dt, amt in divs:
        if ex_dt > fz["NEXT"]["lastEx"] and amt > 0:
            reinv_nav = closes.get(ex_dt, new_nav)
            fz["PAYOUTS"].append({"ex": ex_dt, "pay": ex_dt, "a": round(amt, 4), "nav": reinv_nav})
            fz["NEXT"]["lastEx"] = ex_dt
            fz["NEXT"]["lastPay"] = ex_dt
            fz["NEXT"]["lastAmt"] = round(amt, 4)
            fz["NEXT"]["lastReinvNav"] = reinv_nav

    equities = [h for h in holdings if h[3] != "C"]
    def fetch_eq(h):
        sym = re.sub(r"\.([A-Z])$", r"-\1", h[1])
        try:
            r = yahoo_get(session, f"/v8/finance/chart/{sym}?range=15d&interval=1d&events=div,split", timeout=12, retries=3)
            if r is not None and r.status_code == 200:
                arr = r.json()["chart"]["result"]
                if arr:
                    return h[1], arr[0]
        except Exception:
            pass
        return h[1], None

    with ThreadPoolExecutor(max_workers=16) as pool:
        data_map = dict(pool.map(fetch_eq, equities))

    updated, splits_found = [], []
    for h in holdings:
        row = list(h)
        if row[3] == "C":
            row[7] = int(round(row[6]))
            row[9] = 1.0
            row[10] = 0.0
            updated.append(row)
            continue
        sym, sh, old_px, old_dy = row[1], row[6], row[9], row[11]
        ann_div = old_px * (old_dy / 100.0)
        res = data_map.get(sym)
        px, chg_pct = old_px, 0.0
        if res:
            for _, sv in res.get("events", {}).get("splits", {}).items():
                sd = datetime.fromtimestamp(sv["date"], ET).strftime("%Y-%m-%d")
                if prev_asof < sd <= new_asof:
                    ratio = float(sv["numerator"]) / float(sv["denominator"])
                    if ratio > 0 and abs(ratio - 1.0) > 1e-6:
                        sh = round(sh * ratio, 4) if isinstance(sh, float) else int(round(sh * ratio))
                        ann_div /= ratio
                        row[13] = 3
                        splits_found.append((sym, sd, ratio))
            ts = res.get("timestamp", [])
            cl = res.get("indicators", {}).get("quote", [{}])[0].get("close", [])
            valid = [(datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d"), float(c)) for t, c in zip(ts, cl) if c is not None and c > 0]
            if valid:
                last_dt, c_last = valid[-1]
                px = round(c_last, 2) if c_last >= 1.0 else round(c_last, 4)
                if last_dt == new_asof and len(valid) >= 2:
                    c_prev = valid[-2][1]
                    chg_pct = round((c_last - c_prev) / c_prev * 100.0, 3)
        mv = int(round(sh * px))
        dy = round(ann_div / px * 100.0, 3) if (ann_div > 0 and px > 0) else 0.0
        row[6], row[7], row[9], row[10], row[11] = sh, mv, px, chg_pct, dy
        updated.append(row)

    updated.sort(key=lambda r: (-r[7], r[1]))
    for i, r in enumerate(updated):
        r[0] = i + 1
    wus = hamilton_allocate([r[7] for r in updated], [r[1] for r in updated])
    for r, wu in zip(updated, wus):
        r[8] = wu

    total_mv = sum(r[7] for r in updated)
    fz["TNA"] = total_mv
    fz["NAV"] = new_nav
    fz["ASOF_CLOSE"] = new_asof
    fz["CLOSES"] = {d: closes[d] for d in dates[-14:]}
    for sym, sd, ratio in splits_found:
        if sym not in fz.get("UPDATES", {}):
            note = (f"Adjusted for 1-for-{int(round(1/ratio))} reverse stock split completed {d_full(sd)}."
                    if ratio < 1.0 else f"Adjusted for {int(round(ratio))}-for-1 forward stock split completed {d_full(sd)}.")
            fz.setdefault("UPDATES", {})[sym] = {"tag": "SPLIT", "code": 3, "note": note}

    alias = fz.get("ALIAS", {})
    stocks_only = [r for r in updated if r[3] != "C"]
    comp_set = set(alias.get(r[1], r[2]) for r in stocks_only)
    top10 = round(sum(r[8] for r in updated[:10]) / 10000.0, 2)
    fz["SUMMARY"] = {
        "count": len(updated),
        "stocksCount": len(stocks_only),
        "companies": len(comp_set),
        "multiCount": len(stocks_only) - len(comp_set),
        "secs": len(fz["SECS"]) - 1,
        "subs": len(fz["SUBS"]),
        "top10": top10,
        "top25": round(sum(r[8] for r in updated[:25]) / 10000.0, 2),
        "top100": round(sum(r[8] for r in updated[:100]) / 10000.0, 2),
        "stocksPct": round(sum(r[8] for r in updated if r[3] != "C") / 10000.0, 4),
        "cashPct": round(sum(r[8] for r in updated if r[3] == "C") / 10000.0, 4),
        "divPaying": sum(1 for r in updated if r[11] > 0),
        "updCount": sum(1 for r in updated if r[13] > 0),
        "portDayChgPct": round(sum(r[8] * r[10] for r in updated) / 1_000_000.0, 3),
    }

    gross_dps = sum((r[8] / 1e6 * new_nav / r[9]) * (r[9] * r[11] / 100.0) for r in updated if r[11] > 0 and r[9] > 0)
    n_shs = 10000.0 / new_nav
    kch_val = day_chg * n_shs
    est_div = n_shs * gross_dps
    div_yld = (gross_dps / new_nav) * 100.0
    last_paid = n_shs * fz["NEXT"]["lastAmt"]
    last_ex_lbl = d_short(fz["NEXT"]["lastEx"])

    new_fz_str = "window.FZROXP=" + json.dumps(fz, separators=(",", ":"), ensure_ascii=False) + ";"
    content = re.sub(r"window\.FZROXP\s*=\s*\{.*?\};\s*(?=</script>)", lambda _: new_fz_str + "\n", content, count=1, flags=re.DOTALL)
    new_h_str = json.dumps(updated, separators=(",", ":"), ensure_ascii=False)
    content = re.sub(r'(<script id="fzrox-holdings" type="application/json">).*?(</script>)', lambda m: m.group(1) + new_h_str + m.group(2), content, count=1, flags=re.DOTALL)

    sign_char = "−" if day_chg < 0 else "+"
    ch_cls = "down" if day_chg < 0 else "up"
    nl, pl, nf_d = d_short(new_asof), d_short(prev_date), d_full(new_asof)
    quote_html = (
        f'<div class="quote" id="quote">\n'
        f'   <span class="q1">FZROX ${new_nav:.2f}</span>\n'
        f'   <span class="src">{nl} close</span>\n'
        f'   <span class="{ch_cls}">{sign_char}${abs(day_chg):.2f} ({sign_char}{abs(day_chg_pct):.2f}%)</span>\n'
        f'   <span class="mkt-pill" id="mktPill"><span class="mkt-dot" id="mktDot"></span><span id="mktTxt">After-Market · {nl} Close Settled</span></span>\n'
        f'  </div>'
    )
    content = re.sub(r'<div class="quote" id="quote">.*?</div>', quote_html, content, count=1, flags=re.DOTALL)
    content = re.sub(r'(<input id="shs"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{n_shs:.4f}\g<2>', content, count=1)
    content = re.sub(r'(<input id="px"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{new_nav:.2f}\g<2>', content, count=1)
    content = re.sub(r'<p class="status" id="pxStatus">.*?</p>', f'<p class="status" id="pxStatus">{nl} official NAV close, built in · Daily after-market sync enabled.</p>', content, count=1)
    content = re.sub(r'(<div class="kpi"><h2>Your FZROX shares</h2><div class="v" id="kSh">)[^<]*(</div><div class="s" id="kShS">)[^<]*(</div></div>)',
                     rf'\g<1>{n_shs:.4f}\g<2>at ${new_nav:.2f} NAV\g<3>', content, count=1)
    kch_s = "−" if kch_val < 0 else "+"
    kch_c = "down" if kch_val < 0 else "up"
    content = re.sub(r'<div class="kpi"><h2 id="kChT">Day\'s change</h2>.*?</div></div>',
                     f'<div class="kpi"><h2 id="kChT">Day\'s change</h2><div class="v {kch_c}" id="kCh">{kch_s}${abs(kch_val):.2f}</div><div class="s" id="kChS">{sign_char}{abs(day_chg_pct):.2f}% · {nl} vs {pl}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi res"><h2>Est\. dividends</h2>.*?</div></div>',
                     f'<div class="kpi res"><h2>Est. dividends</h2><div class="v" id="kDv">${est_div:.2f}</div><div class="s" id="kDvS">est. a year ({div_yld:.2f}%) · {last_ex_lbl} paid ${last_paid:.2f}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi"><h2>Total U\.S\. Market slice</h2>.*?</div></div>',
                     f'<div class="kpi"><h2>Total U.S. Market slice</h2><div class="v" id="kW">{len(updated):,} holdings</div><div class="s" id="kWS">{len(comp_set):,} companies + cash · top 10 = {top10:.2f}%</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<p id="asofHdr">.*?</p>', f'<p id="asofHdr">{nf_d} mark-to-market · {len(stocks_only):,} stocks + cash · 0.00% expense ratio</p>', content, count=1)
    content = re.sub(r'reconciled through [A-Z][a-z]+ \d+, \d{4}', f'reconciled through {nf_d}', content, count=1)
    content = re.sub(r'and [A-Z][a-z]+ \d+, \d{4} closing prices\.', f'and {nf_d} closing prices.', content, count=1)
    content = re.sub(r'Updated Nov–Dec ’26 \(\d+\)', f'Updated Nov–Dec ’26 ({fz["SUMMARY"]["updCount"]})', content, count=1)
    content = re.sub(r'Dividend payers \([0-9,]+\)', f'Dividend payers ({fz["SUMMARY"]["divPaying"]:,})', content, count=1)

    subs, cats = fz["SUBS"], fz["CATS"]
    rows_html = []
    for r in updated[:15]:
        rk, tk, nm, cat, sub_i, _, _, _, wu, px, chg, dy, _, _ = r
        w = wu / 1e6
        stake = 10000.0 * w
        per = (w * new_nav / px) if px > 0 else 0
        user_sh = n_shs * per
        div_amt = user_sh * (px * dy / 100.0) if dy > 0 else 0
        c_cls = "up" if chg > 0.005 else ("down" if chg < -0.005 else "")
        dv_html = (f'<span class="num dv"><i>Dividend</i>{fmt_usd(div_amt, 5)}/yr<small>{dy:.2f}% yield</small></span>'
                   if dy > 0 else '<span class="num dv zero"><i>Dividend</i>None<small>no dividend</small></span>')
        rows_html.append(
            f'<div class="row"><span class="rk">{rk}</span>'
            f'<span class="who"><span class="tk">{html_lib.escape(tk)}</span><span class="cc">{cats[cat][1]}</span>'
            f'<span class="nm">{html_lib.escape(nm)}</span>'
            f'<span class="meta">{html_lib.escape(subs[sub_i])} · <span class="{c_cls}">{fmt_chg(chg)}</span></span></span>'
            f'<span class="num usd"><i>Your stake</i>{fmt_usd(stake, 5)}<small>{w*100:.2f}% of FZROX</small></span>'
            f'<span class="num sh"><i>Your shares</i>{fmt_shr(user_sh)} sh<small>@{fmt_usd(px, 5)}</small></span>{dv_html}</div>'
        )
    new_la = (
        '<div id="listArea">\n'
        f'   <p class="count">Top 15 of {len(updated):,} holdings (preview; open in Safari or Chrome for interactive search &amp; all pages)</p>'
        '<div class="lhead"><span>#</span><span>Company</span><span>Your stake</span><span>Your shares</span><span>Est. dividend</span></div>'
        '<div class="list">' + "".join(rows_html) + '</div>\n  </div>'
    )
    content = re.sub(r'<div id="listArea">.*?</div>\s*(?=</section>)', lambda _: new_la + '\n ', content, count=1, flags=re.DOTALL)

    validate_html_scripts(content, "FZROX_Pocket.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

    return {
        "updated": True, "asof": new_asof, "prevDate": prev_date, "price": new_nav, "prev": prev_close,
        "chg": day_chg, "chgPct": day_chg_pct, "k10Chg": round(kch_val, 2), "k10Div": round(est_div, 2),
        "dps": gross_dps, "splits": splits_found,
        "topMovers": [(r[1], r[9], r[10]) for r in sorted(updated[:25], key=lambda x: abs(x[10]), reverse=True)[:4]],
        "top25": [[r[1], r[2], round(r[8] / 10000, 4)] for r in updated[:25]],
    }


def update_fzilx(session, site_dir, force=False):
    path = os.path.join(site_dir, "FZILX_Pocket.html")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    fz = json.loads(re.search(r"window\.FZILXP\s*=\s*(\{.*?\});\s*</script>", content, re.DOTALL).group(1))
    holdings = json.loads(re.search(r'<script id="fzilx-holdings" type="application/json">(.*?)</script>', content, re.DOTALL).group(1))
    prev_asof = fz["ASOF_CLOSE"]
    prev_nav = float(fz["NAV"])

    closes, divs = fetch_fund_closes(session, "FZILX")
    dates = sorted(closes.keys())
    new_asof = dates[-1]
    new_nav = closes[new_asof]
    prev_date = dates[-2]
    prev_close = closes[prev_date]
    day_chg = round(new_nav - prev_close, 2)
    day_chg_pct = round((new_nav - prev_close) / prev_close * 100.0, 3)

    if not force and new_asof <= prev_asof and abs(new_nav - prev_nav) < 0.005:
        return {
            "updated": False, "asof": prev_asof, "prevDate": prev_date, "price": prev_nav, "prev": prev_close,
            "chg": day_chg, "chgPct": day_chg_pct, "dps": fz["NEXT"]["lastAmt"],
            "top25": [[r[1], r[2], round(r[9] / 10000, 4)] for r in holdings[:25]],
        }

    for ex_dt, amt in divs:
        if ex_dt > fz["NEXT"]["lastEx"] and amt > 0:
            reinv_nav = closes.get(ex_dt, new_nav)
            fz["PAYOUTS"].append({"ex": ex_dt, "pay": ex_dt, "a": round(amt, 4), "nav": reinv_nav})
            fz["NEXT"]["lastEx"] = ex_dt
            fz["NEXT"]["lastPay"] = ex_dt
            fz["NEXT"]["lastAmt"] = round(amt, 4)
            fz["NEXT"]["lastReinvNav"] = reinv_nav
            fz["TTM_DIST"] = round(amt, 4)

    old_fx = dict(fz["FX"])
    def fetch_fx(cur):
        if cur == "USD":
            return cur, 1.0, 1.0
        sym = f"USD{cur}=X" if cur in ("EUR", "GBP", "AUD", "NZD") else f"{cur}=X"
        try:
            r = yahoo_get(session, f"/v8/finance/chart/{sym}?range=10d&interval=1d", timeout=12, retries=3)
            if r is not None and r.status_code == 200:
                res = r.json()["chart"]["result"][0]
                vals = [float(c) for c in res["indicators"]["quote"][0].get("close", []) if c is not None and c > 0]
                if not vals and res["meta"].get("regularMarketPrice"):
                    vals = [float(res["meta"]["regularMarketPrice"])]
                if len(vals) >= 2:
                    return cur, round(vals[-1], 6), round(vals[-2], 6)
                if len(vals) == 1:
                    return cur, round(vals[-1], 6), old_fx[cur]
        except Exception:
            pass
        return cur, old_fx[cur], old_fx[cur]

    with ThreadPoolExecutor(max_workers=12) as pool:
        fx_res = list(pool.map(fetch_fx, sorted(old_fx.keys())))
    new_fx = {c: lat for c, lat, _ in fx_res}
    prev_fx = {c: (new_fx[c] if c in ("AED", "QAR", "SAR") else prv) for c, _, prv in fx_res}

    def to_usd(loc_px, cur, fx_map):
        if cur == "USD": return loc_px
        if cur in ("GBp", "GBX"): return (loc_px / 100.0) / fx_map["GBP"]
        if cur == "ILA": return (loc_px / 100.0) / fx_map["ILS"]
        if cur == "ZAc": return (loc_px / 100.0) / fx_map["ZAR"]
        if cur == "KWF": return (loc_px / 1000.0) / fx_map["KWD"]
        return loc_px / fx_map[cur]

    yahoo_rows = [r for r in holdings if r[4] != "C" and not (r[1].endswith(".AD") or r[1].endswith(".PS"))]
    def fetch_eq(r):
        try:
            resp = yahoo_get(session, f"/v8/finance/chart/{r[1]}?range=15d&interval=1d&events=div,split", timeout=12, retries=3)
            if resp is not None and resp.status_code == 200:
                arr = resp.json()["chart"]["result"]
                if arr:
                    return r[1], arr[0]
        except Exception:
            pass
        return r[1], None

    with ThreadPoolExecutor(max_workers=16) as pool:
        data_map = dict(pool.map(fetch_eq, yahoo_rows))

    updated, splits_found = [], []
    for h in holdings:
        row = list(h)
        if row[4] == "C":
            row[8], row[10], row[11], row[13] = int(round(row[7])), 1.0, 1.0, 0.0
            updated.append(row)
            continue
        sym, sh, old_usd, old_loc, cur, old_dy = row[1], row[7], row[10], row[11], row[12], row[14]
        ann_div = old_usd * (old_dy / 100.0)
        if sym.endswith(".AD") or sym.endswith(".PS"):
            new_loc = old_loc
            new_usd = to_usd(new_loc, cur, new_fx)
            prv_usd = to_usd(new_loc, cur, prev_fx)
            chg_pct = round((new_usd - prv_usd) / prv_usd * 100.0, 3) if prv_usd > 0 else 0.0
        else:
            res = data_map.get(sym)
            new_loc, new_usd, chg_pct = old_loc, to_usd(old_loc, cur, new_fx), 0.0
            if res:
                for _, sv in res.get("events", {}).get("splits", {}).items():
                    sd = datetime.fromtimestamp(sv["date"], ET).strftime("%Y-%m-%d")
                    if prev_asof < sd <= new_asof:
                        ratio = float(sv["numerator"]) / float(sv["denominator"])
                        if ratio > 0 and abs(ratio - 1.0) > 1e-6:
                            sh = round(sh * ratio, 4) if isinstance(sh, float) else int(round(sh * ratio))
                            ann_div /= ratio
                            row[16] = 3
                            splits_found.append((sym, sd, ratio))
                ts = res.get("timestamp", [])
                cl = res.get("indicators", {}).get("quote", [{}])[0].get("close", [])
                valid = [(datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d"), float(c)) for t, c in zip(ts, cl) if c is not None and c > 0]
                if valid:
                    last_dt, c_last = valid[-1]
                    cur_use = cur
                    y_cur = res.get("meta", {}).get("currency")
                    if y_cur and y_cur != cur and (y_cur in ("USD", "GBp", "GBX", "ILA", "ZAc", "KWF") or y_cur in new_fx):
                        cand_old, cand_new = to_usd(c_last, cur, new_fx), to_usd(c_last, y_cur, new_fx)
                        if old_usd > 0 and abs(cand_new / old_usd - 1.0) < abs(cand_old / old_usd - 1.0) * 0.2:
                            cur_use = y_cur
                            row[12] = y_cur
                    new_loc = round(c_last, 2) if c_last >= 1.0 else round(c_last, 4)
                    new_usd = to_usd(c_last, cur_use, new_fx)
                    if len(valid) >= 2 and last_dt >= prev_date:
                        prv_usd = to_usd(valid[-2][1], cur_use, prev_fx)
                    else:
                        prv_usd = to_usd(c_last, cur_use, prev_fx)
                    chg_pct = round((new_usd - prv_usd) / prv_usd * 100.0, 3) if prv_usd > 0 else 0.0

        usd_px_r = round(new_usd, 4) if new_usd >= 0.1 else round(new_usd, 6)
        mv = int(round(sh * new_usd))
        dy = round(ann_div / new_usd * 100.0, 3) if (ann_div > 0 and new_usd > 0) else 0.0
        row[7], row[8], row[10], row[11], row[13], row[14] = sh, mv, usd_px_r, new_loc, chg_pct, dy
        updated.append(row)

    updated.sort(key=lambda r: (-r[8], r[1]))
    for i, r in enumerate(updated):
        r[0] = i + 1
    wus = hamilton_allocate([r[8] for r in updated], [r[1] for r in updated])
    for r, wu in zip(updated, wus):
        r[9] = wu

    total_mv = sum(r[8] for r in updated)
    fz["TNA"] = total_mv
    fz["NAV"] = new_nav
    fz["ASOF_CLOSE"] = new_asof
    fz["CLOSES"] = {d: closes[d] for d in dates[-14:]}
    fz["FX"] = new_fx
    for sym, sd, ratio in splits_found:
        if sym not in fz.get("UPDATES", {}):
            note = (f"Adjusted for 1-for-{int(round(1/ratio))} reverse stock split completed {sd}."
                    if ratio < 1.0 else f"Adjusted for {int(round(ratio))}-for-1 forward stock split completed {sd}.")
            fz.setdefault("UPDATES", {})[sym] = {"tag": "SPLIT", "code": 3, "note": note}

    stocks_only = [r for r in updated if r[4] != "C"]
    alias = fz.get("ALIAS", {})
    grp_counts = {}
    for r in stocks_only:
        gk = ("GRP:" + alias[r[1]]) if r[1] in alias else ("ROW:" + r[1])
        grp_counts[gk] = grp_counts.get(gk, 0) + 1
    dm_pct = round(sum(r[9] for r in updated if r[4] == "DM") / 10000.0, 2)
    em_pct = round(sum(r[9] for r in updated if r[4] == "EM") / 10000.0, 2)
    cash_pct = round(sum(r[9] for r in updated if r[4] == "C") / 10000.0, 4)
    fz["SUMMARY"] = {
        "count": len(updated),
        "stocksCount": len(stocks_only),
        "companies": len(grp_counts),
        "countries": len(set(r[3] for r in stocks_only)),
        "multiCount": sum(1 for v in grp_counts.values() if v > 1),
        "secs": len(fz["SECS"]) - 1,
        "subs": len(fz["SUBS"]),
        "top10": round(sum(r[9] for r in updated[:10]) / 10000.0, 2),
        "top25": round(sum(r[9] for r in updated[:25]) / 10000.0, 2),
        "top100": round(sum(r[9] for r in updated[:100]) / 10000.0, 2),
        "dmPct": dm_pct,
        "emPct": em_pct,
        "stocksPct": round(sum(r[9] for r in updated if r[4] != "C") / 10000.0, 4),
        "cashPct": cash_pct,
        "divPaying": sum(1 for r in updated if r[14] > 0),
        "updCount": sum(1 for r in updated if r[16] > 0),
        "portDayChgPct": round(sum(r[9] * r[13] for r in updated) / 1_000_000.0, 3),
    }

    n_shs = 10000.0 / new_nav
    kch_val = day_chg * n_shs
    gross_dps = sum((r[9] / 1e6 * new_nav / r[10]) * (r[10] * r[14] / 100.0) for r in updated if r[14] > 0 and r[10] > 0)
    last_amt = fz["NEXT"]["lastAmt"]
    net_div, gross_div = n_shs * last_amt, n_shs * gross_dps
    net_yld = (last_amt / new_nav) * 100.0
    last_ex_lbl = d_short(fz["NEXT"]["lastEx"])

    new_fz_str = "window.FZILXP=" + json.dumps(fz, separators=(",", ":"), ensure_ascii=False) + ";"
    content = re.sub(r"window\.FZILXP\s*=\s*\{.*?\};\s*(?=</script>)", lambda _: new_fz_str, content, count=1, flags=re.DOTALL)
    new_h_str = json.dumps(updated, separators=(",", ":"), ensure_ascii=False)
    content = re.sub(r'(<script id="fzilx-holdings" type="application/json">).*?(</script>)', lambda m: m.group(1) + new_h_str + m.group(2), content, count=1, flags=re.DOTALL)

    sign_char = "−" if day_chg < 0 else "+"
    ch_cls = "down" if day_chg < 0 else "up"
    nl, pl, nf_d = d_short(new_asof), d_short(prev_date), d_full(new_asof)
    quote_html = (
        f'<div class="quote" id="quote">\n'
        f'   <span class="q1">FZILX ${new_nav:.2f}</span>\n'
        f'   <span class="src">{nl} close</span>\n'
        f'   <span class="{ch_cls}">{sign_char}${abs(day_chg):.2f} ({sign_char}{abs(day_chg_pct):.2f}%)</span>\n'
        f'   <span class="mkt-pill" id="mktPill"><span class="mkt-dot" id="mktDot"></span><span id="mktTxt">After-Market · {nl} Close Settled</span></span>\n'
        f'  </div>'
    )
    content = re.sub(r'<div class="quote" id="quote">.*?</div>', quote_html, content, count=1, flags=re.DOTALL)
    content = re.sub(r'(<input id="shs"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{n_shs:.4f}\g<2>', content, count=1)
    content = re.sub(r'(<input id="px"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{new_nav:.2f}\g<2>', content, count=1)
    content = re.sub(r'<p class="status" id="pxStatus">.*?</p>', f'<p class="status" id="pxStatus">{nl} official NAV close, built in · Daily after-market sync enabled.</p>', content, count=1)
    content = re.sub(r'(<div class="kpi"><h2>Your FZILX shares</h2><div class="v" id="kSh">)[^<]*(</div><div class="s" id="kShS">)[^<]*(</div></div>)',
                     rf'\g<1>{n_shs:.4f}\g<2>at ${new_nav:.2f} NAV\g<3>', content, count=1)
    kch_s = "−" if kch_val < 0 else "+"
    kch_c = "down" if kch_val < 0 else "up"
    content = re.sub(r'<div class="kpi"><h2 id="kChT">Day\'s change</h2>.*?</div></div>',
                     f'<div class="kpi"><h2 id="kChT">Day\'s change</h2><div class="v {kch_c}" id="kCh">{kch_s}${abs(kch_val):.2f}</div><div class="s" id="kChS">{sign_char}{abs(day_chg_pct):.2f}% · {nl} vs {pl}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi res"><h2>Annual dividend</h2>.*?</div></div>',
                     f'<div class="kpi res"><h2>Annual dividend</h2><div class="v" id="kDv">${net_div:.2f}</div><div class="s" id="kDvS">{last_ex_lbl} paid ${last_amt:.3f}/sh ({net_yld:.2f}%) · ${gross_div:.2f} gross</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi"><h2>Global ex-U\.S\. slice</h2>.*?</div></div>',
                     f'<div class="kpi"><h2>Global ex-U.S. slice</h2><div class="v" id="kW">{len(updated):,} holdings</div><div class="s" id="kWS">{fz["SUMMARY"]["countries"]} countries · {dm_pct:.1f}% Dev / {em_pct:.1f}% EM</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<p id="asofHdr">.*?</p>',
                     f'<p id="asofHdr">{nf_d} mark-to-market · {len(stocks_only):,} stocks across {fz["SUMMARY"]["countries"]} countries + cash · 0.00% fee</p>',
                     content, count=1)
    content = re.sub(r'converted across 36 currencies to [A-Z][a-z]+ \d+ USD closes', f'converted across 36 currencies to {nl} USD closes', content, count=1)
    content = re.sub(r'marked to market at [A-Z][a-z]+ \d+, \d{4} closing prices', f'marked to market at {nf_d} closing prices', content, count=1)
    content = re.sub(r'<p id="worldSub">.*?</p>',
                     f'<p id="worldSub">{fz["SUMMARY"]["countries"]} countries · {dm_pct:.2f}% Developed · {em_pct:.2f}% Emerging · {cash_pct:.2f}% Cash</p>',
                     content, count=1)
    content = re.sub(r'Dividend payers \([0-9,]+\)', f'Dividend payers ({fz["SUMMARY"]["divPaying"]:,})', content, count=1)

    cty_map, subs = fz["COUNTRIES"], fz["SUBS"]
    rows_html = []
    for r in updated[:15]:
        rk, tk, nm, cc, mkt, sub_i, _, _, _, wu, upx, _, _, chg, dy, _, _ = r
        w = wu / 1e6
        stake = 10000.0 * w
        per = (w * new_nav / upx) if upx > 0 else 0
        user_sh = n_shs * per
        div_amt = user_sh * (upx * dy / 100.0) if dy > 0 else 0
        c_cls = "up" if chg > 0.005 else ("down" if chg < -0.005 else "")
        sh_str = fmt_usd(stake, 5) if mkt == "C" else (fmt_shr(user_sh) + " sh")
        dv_html = (f'<span class="num dv"><i>Gross div</i>{fmt_usd(div_amt, 5)}/yr<small>{dy:.2f}% yield</small></span>'
                   if dy > 0 else '<span class="num dv zero"><i>Gross div</i>None<small>no dividend</small></span>')
        rows_html.append(
            f'<div class="row"><span class="rk">{rk}</span>'
            f'<span class="who"><span class="tk">{html_lib.escape(tk)}</span><span class="cc">{html_lib.escape(cc)}</span>'
            f'<span class="nm">{html_lib.escape(nm)}</span>'
            f'<span class="meta">{html_lib.escape(subs[sub_i])} · {html_lib.escape(cty_map.get(cc, [cc])[0])} · <span class="{c_cls}">{fmt_chg(chg)}</span></span></span>'
            f'<span class="num usd"><i>Your stake</i>{fmt_usd(stake, 5)}<small>{w*100:.2f}% of FZILX</small></span>'
            f'<span class="num sh"><i>Your shares</i>{sh_str}<small>@{fmt_usd(upx, 5)}</small></span>{dv_html}</div>'
        )
    new_la = (
        '<div id="listArea">\n'
        f'   <p class="count">Top 15 of {len(updated):,} holdings (preview; open in Safari or Chrome for interactive search &amp; all pages)</p>'
        '<div class="lhead"><span>#</span><span>Company</span><span>Your stake</span><span>Your shares</span><span>Est. dividend</span></div>'
        '<div class="list">' + "".join(rows_html) + '</div>\n  </div>'
    )
    content = re.sub(r'<div id="listArea">.*?</div>\s*(?=</section>)', lambda _: new_la + '\n ', content, count=1, flags=re.DOTALL)

    validate_html_scripts(content, "FZILX_Pocket.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

    fx_moves = sorted(
        [(c, round(new_fx[c], 4), round((new_fx[c] - prev_fx[c]) / prev_fx[c] * 100.0, 2))
         for c in new_fx if c != "USD" and prev_fx[c] > 0],
        key=lambda x: abs(x[2]), reverse=True
    )[:4]
    return {
        "updated": True, "asof": new_asof, "prevDate": prev_date, "price": new_nav, "prev": prev_close,
        "chg": day_chg, "chgPct": day_chg_pct, "k10Chg": round(kch_val, 2), "k10Div": round(net_div, 2),
        "dps": last_amt, "splits": splits_found, "fxMoves": fx_moves,
        "topMovers": [(r[1], r[10], r[13]) for r in sorted(updated[:25], key=lambda x: abs(x[13]), reverse=True)[:4]],
        "top25": [[r[1], r[2], round(r[9] / 10000, 4)] for r in updated[:25]],
    }


def update_qndx(session, site_dir, force=False):
    path = os.path.join(site_dir, "QNDX_Pocket_v2.html")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    cfg = json.loads(re.search(r"window\.QNDXP\s*=\s*(\{.*?\});\s*</script>", content, re.DOTALL).group(1))
    holdings = json.loads(re.search(r'<script id="qndx-holdings" type="application/json">(.*?)</script>', content, re.DOTALL).group(1))
    m_cl = re.search(r"const CLOSES0 = (\{.*?\});", content)
    old_closes = json.loads(m_cl.group(1).replace("'", '"'))
    prev_asof = sorted(old_closes.keys())[-1]
    prev_nav = float(old_closes[prev_asof])

    closes, divs = fetch_fund_closes(session, "QNDX")
    dates = sorted(closes.keys())
    new_asof = dates[-1]
    new_nav = closes[new_asof]
    prev_date = dates[-2]
    prev_close = closes[prev_date]
    day_chg = round(new_nav - prev_close, 2)
    day_chg_pct = round((new_nav - prev_close) / prev_close * 100.0, 3)

    Q_cur = cfg["TNA"] / cfg["NAV"]
    divs_map = cfg["DIVS"]
    if not force and new_asof <= prev_asof and abs(new_nav - prev_nav) < 0.005:
        gross = sum((r[6] / Q_cur) * divs_map[r[1]]["d"] for r in holdings if r[1] in divs_map and divs_map[r[1]]["d"] > 0)
        net_dps = max(0.0, gross - cfg["NAV"] * (cfg["EXPENSE"] / 100.0))
        return {
            "updated": False, "asof": prev_asof, "prevDate": prev_date, "price": prev_nav, "prev": prev_close,
            "chg": day_chg, "chgPct": day_chg_pct, "dps": net_dps,
            "top25": [[r[1], r[2], round(r[7] / cfg["TNA"] * 100, 4)] for r in holdings[:25]],
        }

    def fetch_eq(row):
        sym = re.sub(r"\.([A-Z])$", r"-\1", row[1])
        try:
            r = yahoo_get(session, f"/v8/finance/chart/{sym}?range=15d&interval=1d&events=div,split", timeout=12, retries=3)
            if r is not None and r.status_code == 200:
                arr = r.json()["chart"]["result"]
                if arr:
                    return row[1], arr[0]
        except Exception:
            pass
        return row[1], None

    with ThreadPoolExecutor(max_workers=16) as pool:
        data_map = dict(pool.map(fetch_eq, holdings))

    updated, splits_found, movers = [], [], []
    for h in holdings:
        row = list(h)
        sym, sh, old_mv, old_px, old_mcap = row[1], row[6], row[7], row[8], row[9]
        res = data_map.get(sym)
        px, chg_pct = old_px, 0.0
        if res:
            for _, sv in res.get("events", {}).get("splits", {}).items():
                sd = datetime.fromtimestamp(sv["date"], ET).strftime("%Y-%m-%d")
                if prev_asof < sd <= new_asof:
                    ratio = float(sv["numerator"]) / float(sv["denominator"])
                    if ratio > 0 and abs(ratio - 1.0) > 1e-6:
                        sh = round(sh * ratio, 4)
                        if sym in divs_map and divs_map[sym]["d"] > 0:
                            divs_map[sym]["d"] = round(divs_map[sym]["d"] / ratio, 4)
                        splits_found.append((sym, sd, ratio))
            ts = res.get("timestamp", [])
            cl = res.get("indicators", {}).get("quote", [{}])[0].get("close", [])
            valid = [(datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d"), float(c)) for t, c in zip(ts, cl) if c is not None and c > 0]
            if valid:
                c_last = valid[-1][1]
                px = round(c_last, 2) if c_last >= 1.0 else round(c_last, 4)
                if len(valid) >= 2 and valid[-1][0] == new_asof:
                    chg_pct = round((c_last - valid[-2][1]) / valid[-2][1] * 100.0, 2)
        mv = round(sh * px, 1)
        mcap = int(round(old_mcap * (mv / old_mv))) if old_mv > 0 else old_mcap
        if sym in divs_map and divs_map[sym]["d"] > 0 and px > 0:
            divs_map[sym]["y"] = round(divs_map[sym]["d"] / px * 100.0, 3)
        row[6], row[7], row[8], row[9], row[10] = sh, mv, px, mcap, fmt_mcap(mcap)
        updated.append(row)
        movers.append((sym, px, chg_pct))

    updated.sort(key=lambda r: (-r[7], r[1]))
    for i, r in enumerate(updated):
        r[0] = i + 1

    sum_mv = sum(r[7] for r in updated)
    new_tna = int(round(sum_mv / 0.9998))
    cfg["TNA"] = new_tna
    cfg["NAV"] = new_nav
    top10_pct = round(sum(r[7] for r in updated[:10]) / new_tna * 100.0, 2)
    cfg["SUMMARY"]["top10"] = top10_pct
    cfg["SUMMARY"]["stocks"] = round(sum_mv / new_tna * 100.0, 2)

    Q = new_tna / new_nav
    gross_dps = sum((r[6] / Q) * divs_map[r[1]]["d"] for r in updated if r[1] in divs_map and divs_map[r[1]]["d"] > 0)
    net_dps = max(0.0, gross_dps - new_nav * (cfg["EXPENSE"] / 100.0))
    n_shs = 10000.0 / new_nav
    kch_val = day_chg * n_shs
    est_div = n_shs * net_dps
    div_yld = (net_dps / new_nav) * 100.0
    m_next = re.search(r"const NEXT = \{[^}]*lastPay:'([^']+)',\s*lastAmt:([0-9.]+)\};", content)
    last_pay_lbl = d_short(m_next.group(1)) if m_next else "Dec 23"
    last_amt = float(m_next.group(2)) if m_next else 0.04712
    last_paid = n_shs * last_amt

    new_cfg_str = "window.QNDXP=" + json.dumps(cfg, separators=(",", ":"), ensure_ascii=False) + ";"
    content = re.sub(r"window\.QNDXP\s*=\s*\{.*?\};\s*(?=</script>)", lambda _: new_cfg_str, content, count=1, flags=re.DOTALL)
    new_h_str = json.dumps(updated, separators=(",", ":"), ensure_ascii=False)
    content = re.sub(r'(<script id="qndx-holdings" type="application/json">).*?(</script>)', lambda m: m.group(1) + new_h_str + m.group(2), content, count=1, flags=re.DOTALL)
    last14 = {d: closes[d] for d in dates[-14:]}
    content = re.sub(r"const CLOSES0 = \{.*?\};", "const CLOSES0 = " + json.dumps(last14, separators=(",", ":")) + ";", content, count=1)
    content = re.sub(r"(const S = \{value: 10000, shares: 0, price: )[0-9.]+", rf"\g<1>{new_nav:.2f}", content, count=1)

    sign_char = "−" if day_chg < 0 else "+"
    ch_cls = "down" if day_chg < 0 else "up"
    nl, pl = d_short(new_asof), d_short(prev_date)
    content = re.sub(r'<p class="quote" id="quote">.*?</p>',
                     f'<p class="quote" id="quote"><span class="q1">QNDX ${new_nav:.2f}</span><span class="src">{nl} close</span><span class="{ch_cls}">{sign_char}${abs(day_chg):.2f} ({sign_char}{abs(day_chg_pct):.2f}%)</span></p>',
                     content, count=1)
    content = re.sub(r'(<input id="shs"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{n_shs:.4f}\g<2>', content, count=1)
    content = re.sub(r'(<input id="px"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{new_nav:.2f}\g<2>', content, count=1)
    content = re.sub(r'<p class="status" id="pxStatus">.*?</p>', f'<p class="status" id="pxStatus">{nl} close, built in.</p>', content, count=1)
    content = re.sub(r'(<div class="kpi"><h2>Your QNDX shares</h2><div class="v" id="kSh">)[^<]*(</div><div class="s" id="kShS">)[^<]*(</div></div>)',
                     rf'\g<1>{n_shs:.4f}\g<2>at ${new_nav:.2f} a share\g<3>', content, count=1)
    kch_s = "−" if kch_val < 0 else "+"
    kch_c = "down" if kch_val < 0 else "up"
    content = re.sub(r'<div class="kpi"><h2 id="kChT">Day\'s change</h2>.*?</div></div>',
                     f'<div class="kpi"><h2 id="kChT">Day\'s change</h2><div class="v {kch_c}" id="kCh">{kch_s}${abs(kch_val):.2f}</div><div class="s" id="kChS">{sign_char}{abs(day_chg_pct):.2f}% · {nl} vs {pl}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi res"><h2>Est\. dividends</h2>.*?</div></div>',
                     f'<div class="kpi res"><h2>Est. dividends</h2><div class="v" id="kDv">${est_div:.2f}</div><div class="s" id="kDvS">est. a year ({div_yld:.2f}%) · {last_pay_lbl} paid ${last_paid:.2f}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi"><h2>Nasdaq-100 slice</h2>.*?</div></div>',
                     f'<div class="kpi"><h2>Nasdaq-100 slice</h2><div class="v" id="kW">{len(updated)} stocks</div><div class="s" id="kWS">{cfg["SUMMARY"]["companies"]} companies · top 10 = {top10_pct:.2f}%</div></div>',
                     content, count=1, flags=re.DOTALL)

    subs = cfg["SUBS"]
    rows_html = []
    for r in updated[:15]:
        rk, tk, nm, cc, sub_i, _, sh, mv, px, _, mcap_s, _ = r
        w = mv / new_tna
        stake = 10000.0 * w
        user_sh = n_shs * (sh / Q)
        d = divs_map.get(tk)
        dv_html = (f'<span class="num dv"><i>Dividend</i>{fmt_usd(user_sh * d["d"])}/yr<small>{d["y"]:.2f}% yield</small></span>'
                   if (d and d["d"] > 0) else '<span class="num dv zero"><i>Dividend</i>None<small>no dividend</small></span>')
        rows_html.append(
            f'<div class="row"><span class="rk">{rk}</span>'
            f'<span class="who"><span class="tk">{html_lib.escape(tk)}</span><span class="cc">{html_lib.escape(cc)}</span>'
            f'<span class="nm">{html_lib.escape(nm)}</span>'
            f'<span class="meta">{html_lib.escape(subs[sub_i])} · Mkt cap ${html_lib.escape(mcap_s)}</span></span>'
            f'<span class="num usd"><i>Your stake</i>{fmt_usd(stake)}<small>{w*100:.2f}% of QNDX</small></span>'
            f'<span class="num sh"><i>Your shares</i>{fmt_shr(user_sh)} sh<small>@{fmt_usd(px)}</small></span>{dv_html}</div>'
        )
    new_la = (
        '<div id="listArea">\n'
        f'   <p class="count">Top 15 of {len(updated)} holdings (preview; open in Safari or Chrome for interactive search &amp; all pages)</p>'
        '<div class="lhead"><span>#</span><span>Company</span><span>Your stake</span><span>Your shares</span><span>Est. dividend</span></div>'
        '<div class="list">' + "".join(rows_html) + '</div>\n  </div>'
    )
    content = re.sub(r'<div id="listArea">.*?</div>\s*(?=</section>)', lambda _: new_la + '\n ', content, count=1, flags=re.DOTALL)

    validate_html_scripts(content, "QNDX_Pocket_v2.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

    return {
        "updated": True, "asof": new_asof, "prevDate": prev_date, "price": new_nav, "prev": prev_close,
        "chg": day_chg, "chgPct": day_chg_pct, "k10Chg": round(kch_val, 2), "k10Div": round(est_div, 2),
        "dps": net_dps, "splits": splits_found,
        "topMovers": sorted(movers, key=lambda x: abs(x[2]), reverse=True)[:4],
        "top25": [[r[1], r[2], round(r[7] / new_tna * 100, 4)] for r in updated[:25]],
    }


def update_vt(session, site_dir, force=False):
    path = os.path.join(site_dir, "VT_Pocket.html")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    cfg = json.loads(re.search(r"window\.VTP\s*=\s*(\{.*?\});\s*</script>", content, re.DOTALL).group(1))
    holdings = json.loads(re.search(r'<script id="vt-holdings" type="application/json">(.*?)</script>', content, re.DOTALL).group(1))
    m_cl = re.search(r"const CLOSES0 = (\{.*?\});", content)
    old_closes = json.loads(m_cl.group(1).replace("'", '"'))
    prev_asof = sorted(old_closes.keys())[-1]
    prev_px_stored = float(old_closes[prev_asof])

    closes, _ = fetch_fund_closes(session, "VT")
    dates = sorted(closes.keys())
    new_asof = dates[-1]
    new_px = closes[new_asof]
    prev_date = dates[-2]
    prev_close = closes[prev_date]
    day_chg = round(new_px - prev_close, 2)
    day_chg_pct = round((new_px - prev_close) / prev_close * 100.0, 3)

    ttm = 0.3272 + 0.5627 + 0.4084 + 1.1642
    top25 = [[(r[1] if r[1] != "2330" else "2330.TW"), r[2], round(r[7] / cfg["TNA"] * 100, 4)] for r in holdings[:25]]

    if not force and new_asof <= prev_asof and abs(new_px - prev_px_stored) < 0.005:
        return {
            "updated": False, "asof": prev_asof, "prevDate": prev_date, "price": prev_px_stored, "prev": prev_close,
            "chg": day_chg, "chgPct": day_chg_pct, "dps": ttm, "top25": top25,
        }

    merged_closes = {"2026-10-30": 155.33}
    for d in dates[-18:]:
        merged_closes[d] = closes[d]
    content = re.sub(r"const CLOSES0 = \{.*?\};", "const CLOSES0 = " + json.dumps(merged_closes, separators=(",", ":")) + ";", content, count=1)
    content = re.sub(r"(const S = \{value: 10000, shares: 0, price: )[0-9.]+", rf"\g<1>{new_px:.2f}", content, count=1)

    n_shs = 10000.0 / new_px
    kch_val = day_chg * n_shs
    est_div = n_shs * ttm
    dec22_paid = n_shs * 1.1642
    sign_char = "−" if day_chg < 0 else "+"
    ch_cls = "down" if day_chg < 0 else "up"
    nl, pl, nf_d = d_short(new_asof), d_short(prev_date), d_full(new_asof)

    content = re.sub(r'<p class="quote" id="quote">.*?</p>',
                     f'<p class="quote" id="quote"><span class="q1">VT ${new_px:.2f}</span><span class="src">{nl} close</span><span class="{ch_cls}">{sign_char}${abs(day_chg):.2f} ({sign_char}{abs(day_chg_pct):.2f}%)</span></p>',
                     content, count=1)
    content = re.sub(r'(<input id="shs"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{n_shs:.4f}\g<2>', content, count=1)
    content = re.sub(r'(<input id="px"[^>]*\bvalue=")[^"]*(")', rf'\g<1>{new_px:.2f}\g<2>', content, count=1)
    content = re.sub(r'<p class="status" id="pxStatus">.*?</p>', f'<p class="status" id="pxStatus">{nl} close, built in.</p>', content, count=1)
    content = re.sub(r'(<div class="kpi"><h2>Your VT shares</h2><div class="v" id="kSh">)[^<]*(</div><div class="s" id="kShS">)[^<]*(</div></div>)',
                     rf'\g<1>{n_shs:.4f}\g<2>at ${new_px:.2f} a share\g<3>', content, count=1)
    kch_s = "−" if kch_val < 0 else "+"
    kch_c = "down" if kch_val < 0 else "up"
    content = re.sub(r'<div class="kpi"><h2>Day\'s change</h2>.*?</div></div>',
                     f'<div class="kpi"><h2>Day\'s change</h2><div class="v {kch_c}" id="kCh">{kch_s}${abs(kch_val):.2f}</div><div class="s" id="kChS">{sign_char}{abs(day_chg_pct):.2f}% · {nl} vs {pl}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'<div class="kpi res"><h2>Est\. dividends</h2>.*?</div></div>',
                     f'<div class="kpi res"><h2>Est. dividends</h2><div class="v" id="kDv">${est_div:.2f}</div><div class="s" id="kDvS">a year · Dec 22 paid ${dec22_paid:.2f}</div></div>',
                     content, count=1, flags=re.DOTALL)
    content = re.sub(r'VT closes through [A-Z][a-z]+ \d+, \d{4}', f'VT closes through {nf_d}', content, count=1)

    Q = cfg["TNA"] / cfg["NAV"]
    subs, divs_map = cfg["SUBS"], cfg["DIVS"]
    rows_html = []
    for r in holdings[:15]:
        rk, tk, nm, cc, sub_i, _, sh, mv, _ = r
        w = mv / cfg["TNA"]
        stake = 10000.0 * w
        user_sh = n_shs * (sh / Q)
        d = divs_map.get(f"{tk}|{cc}")
        if d and d["d"] > 0:
            dv_html = f'<span class="num dv"><i>Dividend</i>{fmt_usd(user_sh * d["d"])}/yr<small>{d["y"]:.2f}% yield</small></span>'
        elif d and d["d"] == 0:
            dv_html = '<span class="num dv zero"><i>Dividend</i>None<small>no dividend</small></span>'
        else:
            dv_html = '<span class="num dv na"><i>Dividend</i>—<small>not listed</small></span>'
        rows_html.append(
            f'<div class="row"><span class="rk">{rk}</span>'
            f'<span class="who"><span class="tk">{html_lib.escape(tk)}</span><span class="cc">{html_lib.escape(cc)}</span>'
            f'<span class="nm">{html_lib.escape(nm)}</span><span class="meta">{html_lib.escape(subs[sub_i])}</span></span>'
            f'<span class="num usd"><i>Your stake</i>{fmt_usd(stake)}<small>{w*100:.2f}% of VT</small></span>'
            f'<span class="num sh"><i>Your shares</i>{fmt_shr(user_sh)} sh</span>{dv_html}</div>'
        )
    new_la = (
        '<div id="listArea">\n'
        f'   <p class="count">Top 15 of {len(holdings):,} holdings (preview; open in Safari or Chrome for interactive search &amp; all pages)</p>'
        '<div class="lhead"><span>#</span><span>Company</span><span>Your stake</span><span>Your shares</span><span>Est. dividend</span></div>'
        '<div class="list">' + "".join(rows_html) + '</div>\n  </div>'
    )
    content = re.sub(r'<div id="listArea">.*?</div>\s*(?=</section>)', lambda _: new_la + '\n ', content, count=1, flags=re.DOTALL)

    validate_html_scripts(content, "VT_Pocket.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

    return {
        "updated": True, "asof": new_asof, "prevDate": prev_date, "price": new_px, "prev": prev_close,
        "chg": day_chg, "chgPct": day_chg_pct, "k10Chg": round(kch_val, 2), "k10Div": round(est_div, 2),
        "dps": ttm, "splits": [], "top25": top25,
    }


def update_hub_index(site_dir, results):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    from build_consolidated import build_consolidated

    payload = build_consolidated(site_dir)
    path = os.path.join(site_dir, "index.html")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    boot_meta = {
        "asof": payload["asof"],
        "prevDate": payload["prevDate"],
        "funds": [{k: v for k, v in f.items() if k != "closes"} for f in payload["funds"]],
    }
    boot_js = "const BOOT_META = " + json.dumps(boot_meta, separators=(",", ":"), ensure_ascii=False) + ";"
    content, n_b = re.subn(r"const BOOT_META = \{.*?\};", lambda _: boot_js, content, count=1)
    assert n_b == 1, "Failed to update BOOT_META in index.html"

    # Update static after-market ticker strip
    tot_chg, tot_div, tot_fee = 0.0, 0.0, 0.0
    for f in boot_meta["funds"]:
        i = f["idx"]
        px, prev, dps, er = float(f["price"]), float(f["prev"]), float(f["dps"]), float(f["er"])
        d_px = px - prev
        d_pct = (d_px / prev * 100.0) if prev > 0 else 0.0
        sgn = "−" if d_px < 0 else "+"
        cls = "down" if d_px < 0 else "up"
        content, n_p = re.subn(rf'(<span id="ts-{i}">)[^<]*(</span>)', rf'\g<1>${px:.2f}\g<2>', content, count=1)
        assert n_p == 1, f"Failed to update #ts-{i}"
        content, n_c = re.subn(rf'<span class="(?:up|down)" id="tc-{i}">[^<]*</span>',
                               f'<span class="{cls}" id="tc-{i}">{sgn}{abs(d_pct):.2f}%</span>', content, count=1)
        assert n_c == 1, f"Failed to update #tc-{i}"
        shs = 10000.0 / px if px > 0 else 0.0
        tot_chg += d_px * shs
        tot_div += shs * dps
        tot_fee += 10000.0 * (er / 100.0)

    asof = boot_meta["asof"]
    prev_d = boot_meta["prevDate"]
    nl, pl, nf_d = d_short(asof), d_short(prev_d), d_full(asof)
    content, n_a = re.subn(r'(<span id="asofPill">)[^<]*(</span>)',
                           rf'\g<1>{nf_d} Close Settled · Auto-updates Mon–Fri\g<2>', content, count=1)
    assert n_a == 1, "Failed to update #asofPill"

    # Update static $40K default KPIs
    tot_val = 40000.0
    prev_tv = tot_val - tot_chg
    chg_pct = (tot_chg / prev_tv * 100.0) if prev_tv > 0 else 0.0
    c_sgn = "−" if tot_chg < 0 else "+"
    c_cls = "down" if tot_chg < 0 else "up"
    content = re.sub(r'<div class="kv(?: up| down)?" id="kChg">[^<]*</div><div class="ks" id="kChgS">[^<]*</div>',
                     f'<div class="kv {c_cls}" id="kChg">{c_sgn}${abs(tot_chg):,.2f}</div><div class="ks" id="kChgS">{c_sgn}{abs(chg_pct):.2f}% · {nl} vs {pl}</div>',
                     content, count=1)
    yld = tot_div / tot_val * 100.0
    content = re.sub(r'<div class="kv acc" id="kDiv">[^<]*</div><div class="ks" id="kDivS">[^<]*</div>',
                     f'<div class="kv acc" id="kDiv">${tot_div:,.2f}</div><div class="ks" id="kDivS">{yld:.2f}% yield · ${tot_div/12:,.2f}/mo avg</div>',
                     content, count=1)
    bl_er = tot_fee / tot_val * 100.0
    content = re.sub(r'<div class="kv" id="kEr">[^<]*</div><div class="ks" id="kErS">[^<]*</div>',
                     f'<div class="kv" id="kEr">{bl_er:.3f}%</div><div class="ks" id="kErS">${tot_fee:,.2f}/yr fee drag</div>',
                     content, count=1)

    validate_html_scripts(content, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", default=".", help="Directory containing the 4 Pocket HTML files and index.html")
    parser.add_argument("--force", action="store_true", help="Force update even if latest date matches current file")
    args = parser.parse_args()

    t0 = time.time()
    session = make_session(26)

    results = {}
    results["VT"] = update_vt(session, args.dir, force=args.force)
    results["QNDX"] = update_qndx(session, args.dir, force=args.force)
    results["FZROX"] = update_fzrox(session, args.dir, force=args.force)
    results["FZILX"] = update_fzilx(session, args.dir, force=args.force)

    any_updated = any(r["updated"] for r in results.values())
    if any_updated:
        update_hub_index(args.dir, results)

    summary = {
        "any_updated": any_updated,
        "elapsed_sec": round(time.time() - t0, 2),
        "funds": {k: {fk: fv for fk, fv in v.items() if fk != "top25"} for k, v in results.items()},
    }
    print(json.dumps(summary, indent=2))
    sys.exit(0 if any_updated else 2)


if __name__ == "__main__":
    main()
