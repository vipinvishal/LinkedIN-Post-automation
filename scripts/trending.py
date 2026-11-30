"""
Trending-news picker for the "news" slot.

Instead of choosing a random generic topic, this looks at what AI engineers are actually paying attention to
right now, using two free, keyless public signals:

  - Hacker News (Algolia API): stories from the last ~48h with real points + comment counts
  - Hugging Face: models with the highest live "trendingScore" (likes/downloads momentum)

Candidates are de-duplicated against topics we already posted about (scripts/posted_topics.json), then the
LLM picks the single biggest story that has real technical substance (architecture, training, inference,
benchmarks, systems) — never funding/business/drama, which is out of scope for this account.

Everything is best-effort: if a source is down or nothing qualifies, pick_trending_topic() returns None and
the caller falls back to the old static topic list so a post still goes out.
"""

import json
import os
import re
import time
import pathlib
import datetime

import requests

_HERE = pathlib.Path(__file__).parent
POSTED_FILE = _HERE / "posted_topics.json"

HN_QUERIES = [
    "LLM", "AI model", "open-weight model", "GPU inference", "transformer", "Claude", "Gemini",
    "GPT", "DeepSeek", "Qwen", "Llama", "AI agents", "benchmark", "quantization", "reasoning model",
]
HN_WINDOW_HOURS = 48
HN_MIN_POINTS = 60
HF_LIMIT = 20
AVOID_DAYS = 14

_UA = {"User-Agent": "linkedin-post-automation/1.0"}


def _fmt_count(n: int) -> str:
    """6811 -> '6.8K', 1200000 -> '1.2M' (used for the image's social-proof badge)."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1_000:.1f}K".replace(".0K", "K")
    return str(n)


# ── candidate sources ──────────────────────────────────────────────────────────

def fetch_hn() -> list[dict]:
    since = int(time.time()) - HN_WINDOW_HOURS * 3600
    seen: dict[str, dict] = {}
    for q in HN_QUERIES:
        try:
            r = requests.get(
                "https://hn.algolia.com/api/v1/search",
                params={
                    "query": q, "tags": "story",
                    "numericFilters": f"created_at_i>{since},points>{HN_MIN_POINTS}",
                    "hitsPerPage": 15,
                },
                headers=_UA, timeout=15,
            )
            r.raise_for_status()
        except Exception as exc:
            print(f"  [trending] HN query '{q}' failed: {exc}")
            continue
        for h in r.json().get("hits", []):
            oid = h.get("objectID")
            if not oid or oid in seen:
                continue
            seen[oid] = {
                "source": "Hacker News",
                "title": (h.get("title") or "").strip(),
                "url": h.get("url") or f"https://news.ycombinator.com/item?id={oid}",
                "key": f"hn:{oid}",
                "score": int(h.get("points") or 0) + 2 * int(h.get("num_comments") or 0),
                "detail": f"{h.get('points', 0)} points, {h.get('num_comments', 0)} comments on Hacker News",
                "badge": f"{_fmt_count(int(h.get('points') or 0))} POINTS ON HACKER NEWS",
            }
    return sorted(seen.values(), key=lambda c: c["score"], reverse=True)[:25]


def fetch_hf_models() -> list[dict]:
    try:
        r = requests.get(
            "https://huggingface.co/api/models",
            params={"sort": "trendingScore", "direction": -1, "limit": HF_LIMIT},
            headers=_UA, timeout=15,
        )
        r.raise_for_status()
    except Exception as exc:
        print(f"  [trending] Hugging Face fetch failed: {exc}")
        return []
    out = []
    for m in r.json():
        mid = m.get("id")
        if not mid:
            continue
        tag = m.get("pipeline_tag") or "model"
        out.append({
            "source": "Hugging Face trending",
            "title": f"{mid} ({tag})",
            "url": f"https://huggingface.co/{mid}",
            "key": f"hf:{mid}",
            "score": int(m.get("trendingScore") or 0),
            "detail": f"trending score {m.get('trendingScore', 0)}, {m.get('likes', 0)} likes on Hugging Face",
            "badge": f"{_fmt_count(int(m.get('likes') or 0))} LIKES ON HUGGING FACE",
        })
    return out


# ── de-duplication against what we already posted ──────────────────────────────

def _load_posted() -> list[dict]:
    try:
        return json.loads(POSTED_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def recent_keys(days: int = AVOID_DAYS) -> set[str]:
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    keys: set[str] = set()
    for e in _load_posted():
        if e.get("date", "") >= cutoff:
            keys.update(e.get("keys", []))
    return keys


def record_posted(topic: str, keys: list[str], slot: str, url: str = "") -> None:
    """Append a posted topic so tomorrow's run doesn't repeat the same story."""
    data = _load_posted()
    data.append({
        "date": datetime.date.today().isoformat(), "slot": slot,
        "topic": topic, "url": url, "keys": keys,
    })
    POSTED_FILE.write_text(json.dumps(data[-200:], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ── the pick ───────────────────────────────────────────────────────────────────

_PICK_PROMPT = """
You are choosing today's topic for an AI/ML engineer's LinkedIn post. Below are items that people in the AI
community are paying the MOST attention to right now (real numbers from Hacker News and Hugging Face).

{items}

Pick the ONE item that most AI engineers are watching right now AND that has real technical substance to
explain (model architecture, training method, inference/serving tricks, benchmarks, chips/GPUs, evaluation,
or how a system works).

Hard rules:
- Prefer the highest real attention. A story that shows up in more than one place beats a single mention.
- It must be something a reader can learn a technical idea from. Skip: funding, valuations, company drama,
  lawsuits, politics, layoffs, product pricing, security incidents/malware, hardware gossip, non-AI items,
  and "Show HN" side projects that are not about AI technology.
- Do not invent anything. Only use what the item title/numbers tell you.

Return ONLY valid JSON, no markdown:
{{"index": <number of the chosen item>, "topic": "<one specific topic line, 12-25 words, naming the actual model/system/technique and the technical angle to explain>", "reason": "<one short sentence on why it is what people are watching>"}}
""".strip()


def pick_trending_topic(generate_text_fn) -> dict | None:
    """Return {"topic", "reason", "url", "keys", "detail"} for the biggest eligible trending story, or None."""
    print("[ Step 0 ] Finding what AI engineers are watching right now...")
    avoid = recent_keys()
    candidates = fetch_hn() + fetch_hf_models()
    candidates = [c for c in candidates if c["key"] not in avoid and c["title"]]
    if not candidates:
        print("  [trending] No fresh candidates — falling back to the static topic list.\n")
        return None

    # Hacker News comment+point scores and HF trending scores are on different scales, so only the
    # shortlist order is by source score; the LLM weighs the real numbers shown to it.
    hn = [c for c in candidates if c["source"] == "Hacker News"][:12]
    hf = [c for c in candidates if c["source"] != "Hacker News"][:10]
    shortlist = hn + hf
    lines = [f"{i}. [{c['source']}] {c['title']} — {c['detail']}" for i, c in enumerate(shortlist)]
    print(f"  Considering {len(shortlist)} trending items ({len(hn)} HN, {len(hf)} Hugging Face).")

    try:
        raw = generate_text_fn(
            _PICK_PROMPT.format(items="\n".join(lines)),
            "You select topics for a technical AI LinkedIn account. Return only valid JSON.",
        ).strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
        choice = json.loads(raw)
        chosen = shortlist[int(choice["index"])]
        topic = str(choice["topic"]).strip()
        if not topic:
            raise ValueError("empty topic")
    except Exception as exc:
        print(f"  [trending] Topic pick failed ({exc}) — falling back to the static topic list.\n")
        return None

    print(f"  Picked : {chosen['title']}")
    print(f"  Signal : {chosen['detail']}")
    print(f"  Why    : {choice.get('reason', '')}\n")
    return {
        "topic": topic,
        "reason": str(choice.get("reason", "")),
        "url": chosen["url"],
        "keys": [chosen["key"]],
        "detail": f"{chosen['title']} — {chosen['detail']}",
        "badge": chosen.get("badge", ""),
    }
