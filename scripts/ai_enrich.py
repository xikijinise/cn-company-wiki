#!/usr/bin/env python3
"""用 OpenAI 兼容的 LLM API 对 Wikipedia 独有条目做语义清洗与字段补全。

功能：
1. 判别条目是否真实企业/机构（剔除展品、武器、概念、人物、事件等非机构噪音）并精准归类；
2. 从维基百科导言纯文本中语义抽取缺失的 province / city / founded / industry；
3. 结果按 id 持久化缓存在 data/ai_cache.json，每次只处理未缓存的新条目，每批落盘防中断。

环境变量：
  AI_API_KEY     必填（未设置时自动跳过并返回 0）
  AI_BASE_URL    默认 https://openrouter.ai/api/v1
  AI_MODEL       模型名（支持逗号分隔多个备选模型）
  AI_MAX_ITEMS   单次最多处理条数（默认 300；设为 0 表示不限制）
  AI_BATCH_SIZE  每批条数（默认 50）
  AI_MAX_MINUTES 单次运行最长分钟数（默认 45；设为 0 表示不限制，用于防止 CI 超时）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_wikipedia as fw

WD_PATH = ROOT / "data" / "companies.json"
MERGED_PATH = ROOT / "data" / "companies-merged.json"
CACHE_PATH = ROOT / "data" / "ai_cache.json"

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
FALLBACK_FREE_MODELS = [
    "baidu/ernie-5.5-flash-preview:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "openrouter/free",
]

VALID_TYPES = {"企业", "教育机构", "医院", "博物馆", "图书馆", "品牌", "网站", "政府机构", "研究机构", "文化遗产"}
VALID_PROVS = {p for _, p in fw.PROV_ALIASES}
VALID_CITIES_BY_PROV: dict[str, set[str]] = {}
for _, _prov, _city in fw.CITY_ALIASES:
    VALID_CITIES_BY_PROV.setdefault(_prov, set()).add(_city)

SYSTEM_PROMPT = """你是一个严谨的中国企业与机构数据清洗助手。
你会收到一批来自维基百科的条目（含 id、名称、现有总部、导言摘要）。
请对每条做出判断，并严格返回一个 JSON 数组，每个元素格式如下：
{"id":"...","keep":true/false,"type":"企业|教育机构|医院|博物馆|图书馆|品牌|网站|政府机构|研究机构|文化遗产","province":"标准省级行政区全称或null","city":"标准地级市全称或null","founded":整数年份或null,"dissolved":整数年份或true或null,"industry":["行业1","行业2"]}

规则：
1. keep=false 的情况：文物/展品/画作、武器/军备/车型/手机型号、人物、历史事件/概念/列表、桥梁/道路/机场/车站/单纯建筑、体育/电竞俱乐部。博物馆/医院/学校/企业本体 keep=true。
2. province 必须是标准全称（如 北京市、广东省、江苏省、广西壮族自治区、香港特别行政区、台湾省），无法确定填 null；港澳台的 city 必须填 null，直辖市 city 同 province。
3. dissolved：若该企业/机构已关闭、停运、倒闭、解散或注销（即使维基导言未及时更新），填关闭年份整数；确定已关闭但年份不详填 true；仍存续或不确定填 null。
4. industry 最多 2 个简短中文行业词（非企业可填 []）。
5. 只输出合法 JSON 数组，不要输出任何额外解释或 markdown 代码块。"""


def fetch_extracts(records: list[dict]) -> dict[str, str]:
    """用 MediaWiki API 批量拉取导言纯文本（每批 20 篇，只取前 240 字）。"""
    extracts: dict[str, str] = {}
    for lang, field in (("zh", "zhwiki"), ("en", "enwiki")):
        todo: dict[str, list[str]] = {}
        for c in records:
            if c["id"] in extracts or not c.get(field):
                continue
            path = urlparse(c[field]).path
            if "/wiki/" not in path:
                continue
            title = unquote(path.split("/wiki/", 1)[1]).replace("_", " ")
            todo.setdefault(title, []).append(c["id"])
        titles = list(todo)
        session = fw.get_session()
        for i in range(0, len(titles), 20):
            batch = titles[i:i + 20]
            data = fw.api_get(session, lang, {
                "action": "query",
                "titles": "|".join(batch),
                "prop": "extracts",
                "exintro": "1",
                "explaintext": "1",
                "exchars": "240",
                "redirects": "1",
            })
            if not data:
                continue
            q = data.get("query", {})
            alias: dict[str, str] = {}
            for k in ("normalized", "redirects"):
                for x in q.get(k, []):
                    alias[x["to"]] = alias.get(x["from"], x["from"])
            for p in q.get("pages", []):
                ext = (p.get("extract") or "").strip()
                if not ext:
                    continue
                orig = alias.get(p["title"], p["title"])
                for cid in todo.get(orig, []) or todo.get(p["title"], []):
                    extracts[cid] = re.sub(r"\s+", " ", ext)[:240]
    return extracts


def discover_models(api_key: str, base_url: str) -> list[str]:
    """向 OpenAI 兼容网关请求 /models，返回可用模型 ID 列表（优先挑选常用对话模型）。"""
    url = base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        r = fw.get_session().get(url, headers=headers, timeout=20)
        if r.status_code != 200:
            print(f"  [/models] HTTP {r.status_code}: {r.text[:160]}", file=sys.stderr, flush=True)
            return []
        data = r.json().get("data") or []
        ids = [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]
        if not ids:
            return []
        # 过滤掉明显非对话的模型（embedding / tts / whisper / image / rerank）
        skip_kw = ("embed", "rerank", "whisper", "tts", "dall-e", "flux", "image", "audio", "moderation")
        chat_ids = [m for m in ids if not any(k in m.lower() for k in skip_kw)]
        # 优先选择中文能力强、速度快的模型家族
        prefer = ("deepseek", "qwen", "glm", "kimi", "step", "minimax", "gemini", "gpt-4o", "claude")
        chat_ids.sort(key=lambda m: (
            next((i for i, kw in enumerate(prefer) if kw in m.lower()), len(prefer)),
            "flash" not in m.lower() and "mini" not in m.lower() and "turbo" not in m.lower(),
            m,
        ))
        print(f"  Discovered {len(chat_ids)} chat models from /models (top 8: {', '.join(chat_ids[:8])})",
              file=sys.stderr, flush=True)
        return chat_ids[:8]
    except (requests.RequestException, ValueError) as e:
        print(f"  [/models] error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return []


_LLM_SESSION: requests.Session | None = None


def get_llm_session() -> requests.Session:
    global _LLM_SESSION
    if _LLM_SESSION is None:
        _LLM_SESSION = requests.Session()
    return _LLM_SESSION


def call_llm(api_key: str, base_url: str, models: list[str], items: list[dict]) -> list[dict] | None:
    """调用 OpenAI 兼容 chat/completions 接口（流式防超时），支持多模型回退与 JSON 提取。"""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if "openrouter.ai" in urlparse(base_url).netloc.lower():
        headers["HTTP-Referer"] = "https://github.com/xikijinise/cn-company-wiki"
        headers["X-Title"] = "cn-company-wiki"
    user_content = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    session = get_llm_session()
    retryable = (429, 500, 502, 503, 504, 520, 521, 522, 524)

    for model in models:
        for attempt in range(4):
            try:
                t0 = time.monotonic()
                r = session.post(
                    url,
                    headers=headers,
                    json={
                        "model": model,
                        "temperature": 0,
                        "stream": True,
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_content},
                        ],
                    },
                    timeout=(20, 90),
                    stream=True,
                )
                if r.status_code in retryable:
                    print(f"  [{model}] HTTP {r.status_code} ({time.monotonic() - t0:.1f}s), backing off…",
                          file=sys.stderr, flush=True)
                    r.close()
                    time.sleep(3 * (attempt + 1))
                    continue
                if r.status_code >= 400:
                    print(f"  [{model}] HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr, flush=True)
                    r.close()
                    break

                ctype = (r.headers.get("Content-Type") or "").lower()
                finish_reason = None
                stream_timed_out = False
                if "text/event-stream" in ctype:
                    chunks: list[str] = []
                    for raw_line in r.iter_lines(decode_unicode=True):
                        if time.monotonic() - t0 > 150:
                            stream_timed_out = True
                            break
                        if not raw_line:
                            continue
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            ev = json.loads(data_str)
                        except ValueError:
                            continue
                        choices = ev.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        if delta.get("content"):
                            chunks.append(delta["content"])
                        if choices[0].get("finish_reason"):
                            finish_reason = choices[0]["finish_reason"]
                    content = "".join(chunks)
                else:
                    body = r.json()
                    choice = body["choices"][0]
                    content = choice["message"].get("content") or ""
                    finish_reason = choice.get("finish_reason")
                r.close()

                elapsed = time.monotonic() - t0
                if stream_timed_out:
                    print(f"  [{model}] stream wall-clock timeout ({elapsed:.1f}s), retrying…",
                          file=sys.stderr, flush=True)
                    time.sleep(3 * (attempt + 1))
                    continue

                # 剥离可能的 ```json ... ``` 包裹或思考标签
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
                m = re.search(r"\[.*\]", content, flags=re.S)
                if not m:
                    print(f"  [{model}] No JSON array ({elapsed:.1f}s, finish_reason={finish_reason}): {content[:160]}",
                          file=sys.stderr, flush=True)
                    continue
                parsed = json.loads(m.group(0))
                if isinstance(parsed, list):
                    print(f"  [{model}] OK ({elapsed:.1f}s, {len(parsed)} items)", file=sys.stderr, flush=True)
                    return parsed
            except (requests.RequestException, ValueError, KeyError) as e:
                print(f"  [{model}] error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                time.sleep(3 * (attempt + 1))
    return None


def validate_entry(raw: dict) -> dict | None:
    cid = raw.get("id")
    if not isinstance(cid, str) or not cid:
        return None
    keep = bool(raw.get("keep", True))
    typ = raw.get("type") if raw.get("type") in VALID_TYPES else "企业"

    prov = raw.get("province")
    city = raw.get("city")
    if isinstance(prov, str) and prov not in VALID_PROVS:
        prov, c2 = fw.match_location(prov, allow_hmt=True)
        if not city and c2:
            city = c2
    if prov not in VALID_PROVS:
        prov = None
    if prov in fw.HMT_PROVINCES:
        city = None
    elif prov in fw.MUNICIPALITIES:
        city = prov
    elif isinstance(city, str) and prov:
        if city not in VALID_CITIES_BY_PROV.get(prov, set()):
            p2, c2 = fw.match_location(city, allow_hmt=False)
            city = c2 if p2 == prov else None
    else:
        city = None

    founded = raw.get("founded")
    if isinstance(founded, str) and re.match(r"^\d{4}$", founded.strip()):
        founded = int(founded.strip())
    if not isinstance(founded, int) or isinstance(founded, bool) or not (1600 <= founded <= 2030):
        founded = None

    dissolved = raw.get("dissolved")
    if isinstance(dissolved, str) and re.match(r"^\d{4}$", dissolved.strip()):
        dissolved = int(dissolved.strip())
    if isinstance(dissolved, bool):
        dissolved = True if dissolved else None
    elif isinstance(dissolved, int):
        if not (1600 <= dissolved <= 2030):
            dissolved = None
    else:
        dissolved = None

    ind_raw = raw.get("industry")
    industry: list[str] = []
    if isinstance(ind_raw, list):
        for x in ind_raw:
            if isinstance(x, str) and 1 <= len(x.strip()) <= 20 and x.strip() not in industry:
                industry.append(x.strip())
            if len(industry) >= 2:
                break

    return {
        "keep": keep,
        "type": typ,
        "province": prov,
        "city": city,
        "founded": founded,
        "dissolved": dissolved,
        "industry": industry,
    }


def load_cache() -> dict[str, dict]:
    if CACHE_PATH.exists():
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    return {}


def save_cache(cache: dict[str, dict]) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def apply_cache(records: list[dict], cache: dict[str, dict]) -> tuple[list[dict], dict[str, int]]:
    out: list[dict] = []
    stats = {"dropped": 0, "retyped": 0, "prov_added": 0, "city_added": 0, "founded_added": 0, "dissolved_added": 0, "ind_added": 0}
    for c in records:
        ai = cache.get(c["id"])
        if not ai:
            out.append(c)
            continue
        if not ai.get("keep", True):
            stats["dropped"] += 1
            continue
        rec = dict(c)
        if ai.get("type") and ai["type"] != rec.get("type"):
            rec["type"] = ai["type"]
            stats["retyped"] += 1
        is_hmt = bool(rec.get("hmt"))
        if not rec.get("province") and ai.get("province"):
            p = ai["province"]
            if (is_hmt and p in fw.HMT_PROVINCES) or (not is_hmt and p not in fw.HMT_PROVINCES):
                rec["province"] = p
                stats["prov_added"] += 1
        if not is_hmt and not rec.get("city") and ai.get("city") and rec.get("province"):
            if ai["city"] in VALID_CITIES_BY_PROV.get(rec["province"], set()):
                rec["city"] = ai["city"]
                stats["city_added"] += 1
        if rec.get("founded") is None and ai.get("founded") is not None:
            rec["founded"] = ai["founded"]
            stats["founded_added"] += 1
        if rec.get("dissolved") is None and ai.get("dissolved") is not None:
            rec["dissolved"] = ai["dissolved"]
            stats["dissolved_added"] += 1
        if not rec.get("industry") and ai.get("industry"):
            rec["industry"] = ai["industry"]
            stats["ind_added"] += 1
        out.append(rec)
    return out, stats


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name, "").strip()
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


def main() -> int:
    parser = argparse.ArgumentParser(description="AI enrichment for Wikipedia-only entries")
    parser.add_argument("--limit", type=int, default=_env_int("AI_MAX_ITEMS", 300),
                        help="Max items to process (0 = unlimited)")
    parser.add_argument("--batch-size", type=int, default=_env_int("AI_BATCH_SIZE", 20))
    parser.add_argument("--max-minutes", type=int, default=_env_int("AI_MAX_MINUTES", 45),
                        help="Stop gracefully after N minutes so CI can commit progress (0 = unlimited)")
    parser.add_argument("--apply-only", action="store_true", help="Only apply existing data/ai_cache.json")
    args = parser.parse_args()

    if not MERGED_PATH.exists():
        print("data/companies-merged.json not found.", file=sys.stderr)
        return 1

    payload = json.loads(MERGED_PATH.read_text(encoding="utf-8"))
    records = payload["companies"]
    cache = load_cache()

    if not args.apply_only:
        api_key = os.environ.get("AI_API_KEY", "").strip()
        if not api_key:
            print("AI_API_KEY not set; skipping AI enrichment.", file=sys.stderr)
            return 0

        base_url = os.environ.get("AI_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        is_openrouter = "openrouter.ai" in urlparse(base_url).netloc.lower()
        env_models = [m.strip() for m in os.environ.get("AI_MODEL", "").split(",") if m.strip()]
        if is_openrouter:
            models = env_models + [m for m in FALLBACK_FREE_MODELS if m not in env_models]
        else:
            models = list(env_models)
            if not models:
                models = discover_models(api_key, base_url)

        if not models:
            print(f"No models configured or discovered for {base_url}; skipping.", file=sys.stderr)
            return 0

        wd_ids = {c["id"] for c in json.loads(WD_PATH.read_text(encoding="utf-8"))["companies"]} if WD_PATH.exists() else set()
        # 优先处理 Wikipedia 独有且缺省市 / 缺年份 / 疑似噪音的条目
        candidates = [c for c in records if c["id"] not in wd_ids and c["id"] not in cache]
        candidates.sort(key=lambda c: (
            bool(c.get("province")),
            c.get("founded") is not None,
            bool(c.get("website")),
            c.get("hmt", False),
        ))
        todo = candidates if args.limit <= 0 else candidates[:args.limit]
        print(
            f"AI endpoint={base_url}, models={models}, batch_size={args.batch_size}, "
            f"candidates={len(candidates)}, processing={len(todo)} (cache={len(cache)})…",
            file=sys.stderr, flush=True,
        )

        if todo:
            deadline = (time.monotonic() + args.max_minutes * 60) if args.max_minutes > 0 else None
            total_batches = (len(todo) + args.batch_size - 1) // args.batch_size
            consecutive_failures = 0
            for i in range(0, len(todo), args.batch_size):
                if deadline is not None and time.monotonic() >= deadline:
                    print(f"  Reached --max-minutes={args.max_minutes}; stopping gracefully (cache preserved).",
                          file=sys.stderr, flush=True)
                    break
                batch = todo[i:i + args.batch_size]
                extracts = fetch_extracts(batch)
                req_items = [
                    {
                        "id": c["id"],
                        "name": c.get("zh") or c.get("en") or c["id"],
                        "type_now": c.get("type"),
                        "hq": c.get("hq"),
                        "intro": extracts.get(c["id"], ""),
                    }
                    for c in batch
                ]
                res = call_llm(api_key, base_url, models, req_items)
                if not res:
                    consecutive_failures += 1
                    print(f"  Batch {i // args.batch_size + 1}/{total_batches} failed ({consecutive_failures}/3).",
                          file=sys.stderr, flush=True)
                    if consecutive_failures >= 3:
                        print("  Too many consecutive failures; stopping early (cache preserved).",
                              file=sys.stderr, flush=True)
                        break
                    continue
                consecutive_failures = 0
                got = 0
                batch_ids = {x["id"] for x in batch}
                for raw in res:
                    v = validate_entry(raw)
                    if v and raw["id"] in batch_ids:
                        cache[raw["id"]] = v
                        got += 1
                save_cache(cache)
                print(f"  Batch {i // args.batch_size + 1}/{total_batches}: +{got} cached (total={len(cache)})",
                      file=sys.stderr, flush=True)
                time.sleep(1.0)

    updated, stats = apply_cache(records, cache)
    payload["companies"] = updated
    payload["count"] = len(updated)
    MERGED_PATH.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("AI apply stats: " + ", ".join(f"{k}={v}" for k, v in stats.items()), file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
