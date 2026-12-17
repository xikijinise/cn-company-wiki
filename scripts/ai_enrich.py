#!/usr/bin/env python3
"""用 OpenAI 兼容的 LLM API 对 Wikipedia 独有条目做语义清洗与字段补全。

功能：
1. 判别条目是否真实企业/机构（剔除展品、武器、概念、人物、事件等非机构噪音）并精准归类；
2. 从维基百科导言纯文本中语义抽取缺失的 province / city / founded / dissolved / industry；
3. 结果按 id 持久化缓存在 data/ai_cache.json，每次只处理未缓存的新条目，每批落盘防中断。

环境变量：
  AI_API_KEY           必填（未设置时自动跳过并返回 0）
  AI_BASE_URL          默认 https://openrouter.ai/api/v1
  AI_MODEL             模型名（支持逗号分隔多个备选模型；OpenRouter 下自动追加免费回退模型）
  AI_MAX_ITEMS         单次最多处理条数（默认 0，表示不限制直到清完或触发时长上限）
  AI_BATCH_SIZE        每批条数（默认 50，实测稳跑 50/50 且输入远低于 128K 按次门槛）
  AI_CONCURRENCY       并发请求数（默认 6，连续线程池持续吞吐）
  AI_SLEEP_SECONDS     串行每批间隔秒数（默认 0.0）
  AI_MAX_MINUTES       单次运行最长分钟数（默认 45；设为 0 表示不限制，用于防止 CI 超时）
  AI_REASONING_EFFORT  可选传给兼容网关的 reasoning_effort（默认 none；留空则不传）
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import random
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
import urllib3.util.connection

# 部分环境无公网 IPv6 路由，禁用 IPv6 避免请求挂起
urllib3.util.connection.HAS_IPV6 = False

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_wikipedia as fw

_LLM_TLS = threading.local()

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


def _fetch_intro_chunk(lang: str, titles: list[str], todo: dict[str, list[str]]) -> dict[str, str]:
    """拉取单个 MediaWiki 20 篇批次的导言纯文本。"""
    session = fw.get_session()
    data = fw.api_get(session, lang, {
        "action": "query",
        "titles": "|".join(titles),
        "prop": "extracts",
        "exintro": "1",
        "explaintext": "1",
        "exchars": "240",
        "redirects": "1",
    })
    if not data:
        return {}
    out: dict[str, str] = {}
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
        cleaned = re.sub(r"\s+", " ", ext)[:240]
        for cid in todo.get(orig, []) or todo.get(p["title"], []):
            out[cid] = cleaned
    return out


def fetch_extracts(records: list[dict], max_workers: int = 12) -> dict[str, str]:
    """并发批量拉取导言纯文本（每批 20 篇，只取前 240 字）。"""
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
        if not titles:
            continue
        chunks = [titles[i:i + 20] for i in range(0, len(titles), 20)]
        workers = min(max(1, max_workers), len(chunks))
        if workers == 1:
            for chunk in chunks:
                extracts.update(_fetch_intro_chunk(lang, chunk, todo))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for res in pool.map(lambda b: _fetch_intro_chunk(lang, b, todo), chunks):
                    extracts.update(res)
    return extracts


def get_llm_session() -> requests.Session:
    s = getattr(_LLM_TLS, "session", None)
    if s is None:
        s = requests.Session()
        _LLM_TLS.session = s
    return s


def discover_models(api_key: str, base_url: str) -> list[str]:
    """向 OpenAI 兼容网关请求 /models，返回可用的对话模型 ID 列表。"""
    url = base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        r = get_llm_session().get(url, headers=headers, timeout=20)
        if r.status_code != 200:
            print(f"  [/models] HTTP {r.status_code}: {r.text[:160]}", file=sys.stderr, flush=True)
            return []
        data = r.json().get("data") or []
        ids = [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]
        skip_kw = ("embed", "rerank", "whisper", "tts", "dall-e", "flux", "image", "audio", "moderation", "asr", "realtime")
        chat_ids = [m for m in ids if not any(k in m.lower() for k in skip_kw)]
        prefer = ("qwen3.6", "glm", "deepseek", "qwen", "minimax", "kimi", "step", "gemini", "gpt-4o", "claude")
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


def _extract_json_array(content: str) -> list | None:
    """剥离思考标签并提取合法 JSON 数组；若流在末尾截断，抢救已完整输出的元素对象。"""
    cleaned = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    decoder = json.JSONDecoder()
    pos = 0
    first_bracket = -1
    while True:
        idx = cleaned.find("[", pos)
        if idx < 0:
            break
        if first_bracket < 0:
            first_bracket = idx
        try:
            parsed, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            pass
        pos = idx + 1

    # 末尾截断兜底：从第一个 '[' 之后逐个抢救完整 JSON 对象
    if first_bracket >= 0:
        objs: list[dict] = []
        p = first_bracket + 1
        while True:
            oi = cleaned.find("{", p)
            if oi < 0:
                break
            try:
                obj, end = decoder.raw_decode(cleaned, oi)
                if isinstance(obj, dict) and isinstance(obj.get("id"), str):
                    objs.append(obj)
                p = end
            except ValueError:
                p = oi + 1
        if objs:
            return objs
    return None


def call_llm(
    api_key: str,
    base_url: str,
    models: list[str],
    items: list[dict],
    reasoning_effort: str = "none",
) -> list[dict] | None:
    """调用 OpenAI 兼容 chat/completions 接口（SSE 流式防超时），支持多模型回退与 JSON 提取。"""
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
        use_effort = reasoning_effort
        for attempt in range(8):
            wait_s = min(0.6 * (attempt + 1), 3.0) + random.uniform(0.05, 0.45)
            try:
                t0 = time.monotonic()
                payload: dict = {
                    "model": model,
                    "temperature": 0,
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_content},
                    ],
                }
                if use_effort:
                    payload["reasoning_effort"] = use_effort

                r = session.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=(15, 60),
                    stream=True,
                )
                if r.status_code == 400:
                    err_low = r.text.lower()
                    if use_effort and "reasoning" in err_low:
                        r.close()
                        use_effort = ""
                        continue
                    # 中转网关偶发把某个上游渠道的鉴权异常透传为 400，重打可命中正常节点
                    if "api key" in err_low:
                        print(f"  [{model}] transient HTTP 400 (relay key glitch), retrying…",
                              file=sys.stderr, flush=True)
                        r.close()
                        time.sleep(wait_s)
                        continue
                if r.status_code in retryable:
                    print(f"  [{model}] HTTP {r.status_code} ({time.monotonic() - t0:.1f}s), retrying…",
                          file=sys.stderr, flush=True)
                    r.close()
                    time.sleep(wait_s)
                    continue
                if r.status_code >= 400:
                    print(f"  [{model}] HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr, flush=True)
                    r.close()
                    break

                ctype = (r.headers.get("Content-Type") or "").lower()
                finish_reason = None
                chunks: list[str] = []
                stream_err: Exception | None = None
                if "text/event-stream" in ctype:
                    try:
                        for raw_line in r.iter_lines(chunk_size=1, decode_unicode=False):
                            if not raw_line:
                                continue
                            line = raw_line.decode("utf-8", errors="replace").strip()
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
                    except requests.RequestException as e:
                        stream_err = e
                    content = "".join(chunks)
                else:
                    body = r.json()
                    choice = body["choices"][0]
                    content = choice["message"].get("content") or ""
                    finish_reason = choice.get("finish_reason")
                r.close()

                elapsed = time.monotonic() - t0
                parsed = _extract_json_array(content)
                if parsed is None:
                    if stream_err is not None:
                        raise stream_err
                    print(f"  [{model}] No JSON array ({elapsed:.1f}s, finish_reason={finish_reason}): {content[:160]}",
                          file=sys.stderr, flush=True)
                    time.sleep(wait_s)
                    continue
                tag = f"partial after {type(stream_err).__name__}" if stream_err else f"finish_reason={finish_reason}"
                print(f"  [{model}] OK ({elapsed:.1f}s, {len(parsed)} items, {tag})", file=sys.stderr, flush=True)
                return parsed
            except (requests.RequestException, ValueError, KeyError) as e:
                print(f"  [{model}] error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                time.sleep(wait_s)
    return None


def validate_entry(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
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
    if prov not in VALID_PROVS and isinstance(city, str):
        p2, c2 = fw.match_location(city, allow_hmt=True)
        if p2:
            prov = p2
            city = c2 or city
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
    tmp_path = CACHE_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp_path.replace(CACHE_PATH)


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


def _env_float(name: str, default: float) -> float:
    val = os.environ.get(name, "").strip()
    if not val:
        return default
    try:
        return float(val)
    except ValueError:
        return default


def _process_batch(
    batch_idx: int,
    batch: list[dict],
    extracts: dict[str, str],
    api_key: str,
    base_url: str,
    models: list[str],
    reasoning_effort: str,
) -> tuple[int, list[dict], dict[str, dict] | None]:
    req_items = []
    for c in batch:
        item: dict = {"id": c["id"], "name": c.get("zh") or c.get("en") or c["id"]}
        if c.get("type"):
            item["type_now"] = c["type"]
        if c.get("hq"):
            item["hq"] = c["hq"]
        intro = extracts.get(c["id"], "")
        if intro:
            item["intro"] = intro
        req_items.append(item)
    res = call_llm(api_key, base_url, models, req_items, reasoning_effort=reasoning_effort)
    if not res:
        return batch_idx, batch, None
    batch_ids = {x["id"] for x in batch}
    parsed_map: dict[str, dict] = {}
    for raw in res:
        v = validate_entry(raw)
        if v and raw["id"] in batch_ids:
            parsed_map[raw["id"]] = v
    return batch_idx, batch, parsed_map


def _run_batch_pool(
    batches: list[list[dict]],
    extracts: dict[str, str],
    cache: dict[str, dict],
    *,
    api_key: str,
    base_url: str,
    models: list[str],
    reasoning_effort: str,
    workers: int,
    sleep_s: float,
    deadline: float | None,
    max_minutes: int,
    label: str,
) -> int:
    total_batches = len(batches)
    total_items = sum(len(b) for b in batches)
    done_items = 0
    consecutive_failures = 0
    next_idx = 0
    in_flight: dict = {}
    t_pool = time.monotonic()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        def submit_more() -> None:
            nonlocal next_idx
            while next_idx < total_batches and len(in_flight) < workers:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if next_idx > 0:
                    if workers == 1 and sleep_s > 0:
                        time.sleep(sleep_s)
                    elif next_idx < workers:
                        # 错峰微延迟起池，避免同毫秒并发握手撞中转限流
                        time.sleep(0.15)
                b = batches[next_idx]
                fut = pool.submit(
                    _process_batch, next_idx + 1, b, extracts, api_key, base_url, models, reasoning_effort,
                )
                in_flight[fut] = next_idx + 1
                next_idx += 1

        submit_more()
        while in_flight:
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for fut in done:
                bidx = in_flight.pop(fut)
                try:
                    _, _, parsed_map = fut.result()
                except Exception as e:
                    print(f"  [{label}] Batch {bidx}/{total_batches} crashed: {e}", file=sys.stderr, flush=True)
                    parsed_map = None
                if not parsed_map:
                    consecutive_failures += 1
                    print(
                        f"  [{label}] Batch {bidx}/{total_batches} failed ({consecutive_failures}/12).",
                        file=sys.stderr, flush=True,
                    )
                    if consecutive_failures >= 12:
                        print(
                            "  Too many consecutive failures; stopping early (cache preserved).",
                            file=sys.stderr, flush=True,
                        )
                        for pending in list(in_flight):
                            pending.cancel()
                        in_flight.clear()
                        break
                else:
                    consecutive_failures = 0
                    cache.update(parsed_map)
                    save_cache(cache)
                    done_items += len(parsed_map)
                    elapsed = max(0.1, time.monotonic() - t_pool)
                    rate = done_items / elapsed
                    eta = (total_items - done_items) / rate if rate > 0 else 0.0
                    print(
                        f"  [{label}] Batch {bidx}/{total_batches}: +{len(parsed_map)} "
                        f"({done_items}/{total_items}, {rate:.1f} items/s, eta={eta:.0f}s, cache={len(cache)})",
                        file=sys.stderr, flush=True,
                    )
            if in_flight and deadline is not None and time.monotonic() >= deadline:
                print(
                    f"  Reached --max-minutes={max_minutes}; draining active batches (cache preserved).",
                    file=sys.stderr, flush=True,
                )
            elif consecutive_failures < 12:
                submit_more()
    return done_items


def main() -> int:
    parser = argparse.ArgumentParser(description="AI enrichment for Wikipedia-only entries")
    parser.add_argument("--limit", type=int, default=_env_int("AI_MAX_ITEMS", 0),
                        help="Max items to process (0 = unlimited)")
    parser.add_argument("--batch-size", type=int, default=_env_int("AI_BATCH_SIZE", 50))
    parser.add_argument("--workers", type=int, default=_env_int("AI_CONCURRENCY", 6))
    parser.add_argument("--sleep", type=float, default=_env_float("AI_SLEEP_SECONDS", 0.0),
                        help="Polite delay in seconds between serial batches")
    parser.add_argument("--max-minutes", type=int, default=_env_int("AI_MAX_MINUTES", 45),
                        help="Stop gracefully after N minutes so CI can commit progress (0 = unlimited)")
    parser.add_argument("--reasoning-effort", default=os.environ.get("AI_REASONING_EFFORT", "none").strip())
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
            models = list(env_models) or discover_models(api_key, base_url)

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
        batch_size = max(1, args.batch_size)
        workers = max(1, args.workers)
        print(
            f"AI endpoint={base_url}, models={models}, batch_size={batch_size}, workers={workers}, "
            f"candidates={len(candidates)}, processing={len(todo)} (cache={len(cache)})…",
            file=sys.stderr, flush=True,
        )

        if todo:
            t_pre = time.monotonic()
            extracts = fetch_extracts(todo)
            print(
                f"Prefetched {len(extracts)}/{len(todo)} Wikipedia intros in {time.monotonic() - t_pre:.1f}s",
                file=sys.stderr, flush=True,
            )
            deadline = (time.monotonic() + args.max_minutes * 60) if args.max_minutes > 0 else None
            batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]
            _run_batch_pool(
                batches, extracts, cache,
                api_key=api_key, base_url=base_url, models=models,
                reasoning_effort=args.reasoning_effort, workers=workers,
                sleep_s=args.sleep, deadline=deadline, max_minutes=args.max_minutes, label="pass1",
            )
            # 对偶发漏返回或失败批自动折半拆批做 1 次补漏清扫
            left = [c for c in todo if c["id"] not in cache]
            if left and (deadline is None or time.monotonic() < deadline):
                sweep_size = max(10, min(25, batch_size // 2) if batch_size > 20 else batch_size)
                sweep_batches = [left[i:i + sweep_size] for i in range(0, len(left), sweep_size)]
                print(f"Sweeping {len(left)} remaining items ({len(sweep_batches)} batches, size={sweep_size})…",
                      file=sys.stderr, flush=True)
                _run_batch_pool(
                    sweep_batches, extracts, cache,
                    api_key=api_key, base_url=base_url, models=models,
                    reasoning_effort=args.reasoning_effort, workers=workers,
                    sleep_s=args.sleep, deadline=deadline, max_minutes=args.max_minutes, label="sweep",
                )

    updated, stats = apply_cache(records, cache)
    payload["companies"] = updated
    payload["count"] = len(updated)
    MERGED_PATH.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("AI apply stats: " + ", ".join(f"{k}={v}" for k, v in stats.items()), file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
