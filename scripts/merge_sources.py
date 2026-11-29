#!/usr/bin/env python3
"""合并 Wikidata（data/companies.json）与 Wikipedia（data/companies-wp.json）双源数据，
输出 data/companies-merged.json。

合并与补全规则：
1. 按 QID、zhwiki URL、enwiki URL 去重对齐；
2. 清洗所有畸形官网链接（如截断 {{dead 等模板残片）；
3. 对缺失 province / city 但有 hq 的条目，用修复后的地名匹配器补齐省市；
4. 对 Wikipedia 独有但带 QID 且仍缺官网 / 省市 / 成立年份的条目，按 QID 批量向 QLever（Wikidata）
   反查补全 P856 / P571 / P576 / P414 / P159 / P131（网络不可用时自动降级跳过）；
5. 结构化字段优先取 Wikidata，缺失时用 Wikipedia 补齐；industry 取并集（最多 3 个）；listed 取逻辑或。
"""

from __future__ import annotations

import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_companies as fc
import fetch_wikipedia as fw

WD_PATH = ROOT / "data" / "companies.json"
WP_PATH = ROOT / "data" / "companies-wp.json"
OUT_PATH = ROOT / "data" / "companies-merged.json"


def norm_url(u: str | None) -> str | None:
    if not u:
        return None
    return unquote(u).rstrip("/")


def sanitize_record(c: dict) -> dict:
    """清洗官网、用修复后的地名匹配器补齐有 hq 但缺省市的条目。"""
    rec = dict(c)
    if rec.get("website"):
        cleaned = fw.clean_url(rec["website"])
        rec["website"] = cleaned if (cleaned and not fw.NOT_OFFICIAL.search((fw.urlparse(cleaned).hostname or "").lower())) else None
    is_hmt = bool(rec.get("hmt"))
    hq = rec.get("hq")
    if hq and (not rec.get("province") or (not is_hmt and not rec.get("city"))):
        p, ci = fw.match_location(hq, allow_hmt=True)
        if p:
            if not rec.get("province"):
                if (is_hmt and p in fw.HMT_PROVINCES) or (not is_hmt and p not in fw.HMT_PROVINCES):
                    rec["province"] = p
                    if not is_hmt and ci:
                        rec["city"] = ci
            elif not is_hmt and not rec.get("city") and p == rec["province"] and ci:
                rec["city"] = ci
    if is_hmt:
        rec["city"] = None
    return rec


def merge_pair(wd: dict, wp: dict) -> dict:
    industry: list[str] = []
    for ind in (wd.get("industry") or []) + (wp.get("industry") or []):
        if ind and ind not in industry:
            industry.append(ind)
        if len(industry) >= 3:
            break

    is_hmt = bool(wd.get("hmt"))
    province = wd.get("province") or wp.get("province")
    city = None if is_hmt else (wd.get("city") or wp.get("city"))

    rec: dict = {
        "id": wd["id"],
        "type": wd.get("type") or wp.get("type") or "企业",
        "zh": wd.get("zh") or wp.get("zh"),
        "en": wd.get("en") or wp.get("en"),
        "zhwiki": wd.get("zhwiki") or wp.get("zhwiki"),
        "enwiki": wd.get("enwiki") or wp.get("enwiki"),
        "website": wd.get("website") or wp.get("website"),
        "hq": wd.get("hq") or wp.get("hq"),
        "province": province,
        "city": city,
        "industry": industry,
        "founded": wd.get("founded") if wd.get("founded") is not None else wp.get("founded"),
        "dissolved": wd.get("dissolved") if wd.get("dissolved") is not None else wp.get("dissolved"),
        "listed": bool(wd.get("listed") or wp.get("listed")),
    }
    succ = wd.get("successor") or wp.get("successor")
    if succ:
        rec["successor"] = dict(succ)
    if is_hmt:
        rec["hmt"] = True
    return sanitize_record(rec)


def enrich_qids_from_wikidata(records: list[dict], wd_ids: set[str]) -> None:
    """对 Wikipedia 独有但带 QID 的条目，按 QID 向 QLever 补拉官网 / 成立年 / 省市 / 上市。"""
    targets = [
        c for c in records
        if c["id"].startswith("Q") and c["id"] not in wd_ids
        and (not c.get("website") or not c.get("province") or (not c.get("hmt") and not c.get("city")) or c.get("founded") is None)
    ]
    if not targets:
        return
    print(f"Enriching {len(targets)} Wikipedia-only QIDs from Wikidata (QLever)…", file=sys.stderr, flush=True)
    by_id = {c["id"]: c for c in targets}
    qids = list(by_id)

    sites: dict[str, dict[str, tuple[bool, frozenset[str], bool]]] = {}
    locs: dict[str, tuple[str, str | None, int]] = {}
    basics: dict[str, dict] = {}

    prov_vals = " ".join("wd:" + q for q in {**fc.PROVINCES, **fc.REGIONS})
    city_vals = " ".join("wd:" + q for q in fc.CITY_CLASSES)

    for i in range(0, len(qids), 1500):
        chunk = qids[i:i + 1500]
        vals = " ".join("wd:" + q for q in chunk)
        try:
            # 1) 官网 P856
            q_site = fc.PREFIXES + f"""
            SELECT ?c ?site ?rank ?lang ?end WHERE {{
              VALUES ?c {{ {vals} }}
              ?c p:P856 ?st . ?st ps:P856 ?site ; wikibase:rank ?rank .
              FILTER(?rank != wikibase:DeprecatedRank)
              OPTIONAL {{ ?st pq:P407 ?lang }}
              OPTIONAL {{ ?st pq:P582 ?end }}
            }}"""
            for r in fc.sparql(q_site):
                u = fw.clean_url(r["site"]["value"])
                if not u:
                    continue
                slot = sites.setdefault(fc.qid(r["c"]["value"]), {})
                pref, langs, ended = slot.get(u, (False, frozenset(), False))
                lang = r.get("lang", {}).get("value")
                slot[u] = (pref or r["rank"]["value"].endswith("PreferredRank"),
                           langs | {fc.qid(lang)} if lang else langs, ended or "end" in r)

            # 2) 成立 / 解散 / 上市
            q_basic = fc.PREFIXES + f"""
            SELECT ?c ?inception ?dissolved ?exch WHERE {{
              VALUES ?c {{ {vals} }}
              OPTIONAL {{ ?c wdt:P571 ?inception }}
              OPTIONAL {{ ?c wdt:P576 ?dissolved }}
              OPTIONAL {{ ?c wdt:P414 ?exch }}
            }}"""
            for r in fc.sparql(q_basic):
                cid = fc.qid(r["c"]["value"])
                b = basics.setdefault(cid, {"founded": None, "dissolved": None, "listed": False})
                for src_k, dst_k in (("inception", "founded"), ("dissolved", "dissolved")):
                    y = fc.year(r.get(src_k, {}).get("value"))
                    if y is not None and (b[dst_k] is None or y < b[dst_k]):
                        b[dst_k] = y
                if "exch" in r:
                    b["listed"] = True

            # 3) 省市定位
            q_loc = fc.PREFIXES + f"""
            SELECT DISTINCT ?c ?prov ?city ?cityLabel WHERE {{
              VALUES ?c {{ {vals} }}
              ?c wdt:P159|wdt:P131 ?loc .
              VALUES ?prov {{ {prov_vals} }}
              ?loc wdt:P131* ?prov .
              OPTIONAL {{
                ?loc wdt:P131* ?city . ?city wdt:P31 ?cityClass . VALUES ?cityClass {{ {city_vals} }}
                ?city rdfs:label ?cityLabel FILTER(LANG(?cityLabel) IN ("zh-cn", "zh-hans", "zh"))
              }}
            }}"""
            for r in fc.sparql(q_loc):
                cid = fc.qid(r["c"]["value"])
                prov = fc.qid(r["prov"]["value"])
                pname = fc.PROVINCES.get(prov) or fc.REGIONS[prov]
                label = r.get("cityLabel", {})
                city = pname if prov in fc.MUNICIPALITIES else None if prov in fc.REGIONS else label.get("value")
                rank = -1 if prov in fc.MUNICIPALITIES or prov in fc.REGIONS else (fc.ZH_ORDER.index(label["xml:lang"]) if city else 99)
                if city and "city" in r and fc.qid(r["city"]["value"]) in fc.CITY_DEMOTE:
                    rank += len(fc.ZH_ORDER)
                if cid not in locs or rank < locs[cid][2]:
                    locs[cid] = (pname, city, rank)
        except Exception as e:
            print(f"  QLever enrich chunk {i} skipped: {e}", file=sys.stderr)
            break

    n_web = n_loc = n_yr = 0
    for cid, c in by_id.items():
        if not c.get("website") and cid in sites:
            picked = fc.pick_site(sites[cid])
            if picked:
                c["website"] = picked
                n_web += 1
        b = basics.get(cid)
        if b:
            if c.get("founded") is None and b["founded"] is not None:
                c["founded"] = b["founded"]
                n_yr += 1
            if c.get("dissolved") is None and b["dissolved"] is not None:
                c["dissolved"] = b["dissolved"]
            if b["listed"]:
                c["listed"] = True
        if cid in locs:
            pname, city, _ = locs[cid]
            is_hmt = bool(c.get("hmt"))
            ok = (is_hmt and pname in fw.HMT_PROVINCES) or (not is_hmt and pname not in fw.HMT_PROVINCES)
            if ok:
                if not c.get("province"):
                    c["province"] = pname
                    n_loc += 1
                if not is_hmt and not c.get("city") and city and c["province"] == pname:
                    c["city"] = city
    print(f"  Enriched: +{n_web} websites, +{n_loc} provinces, +{n_yr} founded years", file=sys.stderr, flush=True)


EXTLINK_TMPL_RE = re.compile(
    r"\{\{\s*(?:official website|official site|官方网站|官方網站|官网|官網)\s*\|\s*(?:1=|url=)?([^|}\n]+)",
    re.I,
)
EXTLINK_BRACKET_RE = re.compile(
    r"\[\s*(https?://[^\s\]]+)\s+[^\]\n]{0,20}(?:官方[网網]站|官[网網]|官方主[页頁]|official\s+(?:web)?site)[^\]\n]{0,20}\]",
    re.I,
)


def extract_extlink_site(wikitext: str) -> str | None:
    """只从条目「外部链接」章节（或末尾 3000 字）提取明确标注为官网的链接。"""
    if not wikitext:
        return None
    m_sec = re.search(r"==\s*(?:外部[链連]接|外部[链連]結|External links)\s*==", wikitext, re.I)
    tail = wikitext[m_sec.start():] if m_sec else wikitext[-3000:]
    tail = re.sub(r"<!--.*?-->", "", tail, flags=re.S)
    for pat in (EXTLINK_TMPL_RE, EXTLINK_BRACKET_RE):
        for m in pat.finditer(tail):
            u = fw.clean_url(m.group(1))
            if u and not fw.NOT_OFFICIAL.search((urlparse(u).hostname or "").lower()):
                return u
    return None


def fetch_extlink_batch(lang: str, titles: list[str]) -> dict[str, str]:
    session = fw.get_session()
    data = fw.api_get(session, lang, {
        "action": "query",
        "titles": "|".join(titles),
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "redirects": "1",
    })
    if not data:
        return {}
    q = data.get("query", {})
    alias: dict[str, str] = {}
    for k in ("normalized", "redirects"):
        for x in q.get(k, []):
            alias[x["to"]] = alias.get(x["from"], x["from"])
    found: dict[str, str] = {}
    for p in q.get("pages", []):
        revs = p.get("revisions")
        if not revs:
            continue
        site = extract_extlink_site(revs[0].get("slots", {}).get("main", {}).get("content", ""))
        if site:
            orig = alias.get(p["title"], p["title"])
            found[orig] = site
            found[p["title"]] = site
    return found


def enrich_websites_from_extlinks(records: list[dict]) -> None:
    """对信息框与 Wikidata 仍缺官网的企业，读维基百科「外部链接」章节兜底。"""
    total_added = 0
    for lang, field in (("zh", "zhwiki"), ("en", "enwiki")):
        todo: dict[str, dict] = {}
        for c in records:
            if c.get("website") or c.get("type") != "企业" or not c.get(field):
                continue
            path = urlparse(c[field]).path
            if "/wiki/" not in path:
                continue
            title = unquote(path.split("/wiki/", 1)[1]).replace("_", " ")
            todo[title] = c
        if not todo:
            continue
        titles = list(todo)
        batches = [titles[i:i + 20] for i in range(0, len(titles), 20)]
        print(f"Scanning {len(titles)} {lang}wiki External Links for missing websites…", file=sys.stderr, flush=True)
        added = 0
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(fetch_extlink_batch, lang, b) for b in batches]
            for fut in as_completed(futs):
                for title, site in fut.result().items():
                    c = todo.get(title)
                    if c and not c.get("website"):
                        c["website"] = site
                        added += 1
        total_added += added
        print(f"  [{lang}] +{added} websites from External Links", file=sys.stderr, flush=True)
    if total_added:
        print(f"  Total +{total_added} websites from External Links", file=sys.stderr, flush=True)


def main() -> int:
    t0 = time.time()
    if not WD_PATH.exists() or not WP_PATH.exists():
        print("Need both data/companies.json and data/companies-wp.json to merge.", file=sys.stderr)
        return 1

    wd_payload = json.loads(WD_PATH.read_text(encoding="utf-8"))
    wp_payload = json.loads(WP_PATH.read_text(encoding="utf-8"))
    wd_list = [sanitize_record(c) for c in wd_payload["companies"]]
    wp_list = [sanitize_record(c) for c in wp_payload["companies"]]
    wd_ids = {c["id"] for c in wd_list}

    merged: list[dict] = [dict(c) for c in wd_list]
    by_qid: dict[str, int] = {}
    by_zh: dict[str, int] = {}
    by_en: dict[str, int] = {}

    for idx, c in enumerate(merged):
        if c["id"].startswith("Q"):
            by_qid[c["id"]] = idx
        zh_u = norm_url(c.get("zhwiki"))
        en_u = norm_url(c.get("enwiki"))
        if zh_u:
            by_zh[zh_u] = idx
        if en_u:
            by_en[en_u] = idx

    matched = 0
    added = 0
    for wp in wp_list:
        idx = None
        if wp["id"].startswith("Q") and wp["id"] in by_qid:
            idx = by_qid[wp["id"]]
        else:
            zh_u = norm_url(wp.get("zhwiki"))
            en_u = norm_url(wp.get("enwiki"))
            if zh_u and zh_u in by_zh:
                idx = by_zh[zh_u]
            elif en_u and en_u in by_en:
                idx = by_en[en_u]

        if idx is not None:
            merged[idx] = merge_pair(merged[idx], wp)
            matched += 1
        else:
            rec = dict(wp)
            if "successor" in rec:
                rec["successor"] = dict(rec["successor"])
            new_idx = len(merged)
            merged.append(rec)
            if rec["id"].startswith("Q"):
                by_qid[rec["id"]] = new_idx
            zh_u = norm_url(rec.get("zhwiki"))
            en_u = norm_url(rec.get("enwiki"))
            if zh_u:
                by_zh[zh_u] = new_idx
            if en_u:
                by_en[en_u] = new_idx
            added += 1

    # 1) 用 Wikidata QLever 反查补全 Wikipedia 独有条目的官网、省市、成立年
    enrich_qids_from_wikidata(merged, wd_ids)
    # 2) 对 Wikidata 也没有官网的企业，读维基百科「外部链接」章节兜底
    enrich_websites_from_extlinks(merged)

    merged.sort(key=lambda x: (x.get("zh") or x.get("en") or x["id"], x["id"]))

    ids = {x["id"] for x in merged}
    names = {x["zh"] for x in merged if x.get("zh")} | {x["en"] for x in merged if x.get("en")}
    for x in merged:
        if "successor" in x:
            s = x["successor"]
            s["here"] = s["id"] in ids or s["name"] in names

    gen = max(wd_payload.get("generated", ""), wp_payload.get("generated", "")) or \
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "generated": gen,
        "source": "merged",
        "count": len(merged),
        "companies": merged,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Merged in {time.time() - t0:.0f}s: wd={len(wd_list)}, wp={len(wp_list)}, matched={matched}, wp_only_added={added} -> total={len(merged)}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
