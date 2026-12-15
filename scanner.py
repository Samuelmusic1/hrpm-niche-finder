from __future__ import annotations
import html
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

YT_BASE = "https://www.googleapis.com/youtube/v3"
DATA_DIR = Path("data")
DOCS_DIR = Path("docs")
DB_PATH = DATA_DIR / "hrpm.db"
OUT_JSON = DOCS_DIR / "data.json"

RPM_RULES = [
    (16.5, "Insurance & Claims", r"\b(insurance|insurer|medicare|medigap|irmaa|underwrit|adjuster|reinsurance|deductible|policyholder|claim denied|nonrenewal|non-renewal|telematics|subrogation|fair plan)\b"),
    (15.5, "Tax, IRS & SBA Debt", r"\b(irs|s-corp|llc|tax write|deduction|cpa|eidl|sba loan|treasury offset|audit|capital gains|1031|depreciation|payroll tax)\b"),
    (14.5, "Legal, Probate & Estate", r"\b(probate|living trust|irrevocable|estate plan|lawsuit|class action|fiduciary|bankruptcy|chapter 11|chapter 7|subchapter v|medicaid lookback|lien)\b"),
    (14.0, "Finance, Retirement & Banking", r"\b(401k|401\(k\)|roth ira|social security|fers|tsp|pension|compound interest|credit bureau|fico|federal reserve|bail-in|bank run|mortgage|annuity|dividends?)\b"),
    (13.0, "B2B Tech, SaaS & Security", r"\b(claude code|n8n|saas|opsec|osint|data broker|lexisnexis|cybersecurity|network protocol|cloud architecture|webhook|api|automation workflow|b2b)\b"),
    (12.5, "Real Estate & HOA", r"\b(hoa|special assessment|condo|dscr|real estate|landlord|commercial property|foreclosure|escrow|triple net)\b"),
    (11.5, "Industrial, Energy & Logistics", r"\b(monopoly|duopoly|oligopoly|supply chain|power grid|transformer|turbine|double brokering|freight|trucking|private equity|roll-up|leveraged buyout|sec filing|10-k)\b"),
    (10.5, "Business & Economics", r"\b(franchise|margin|earnings|valuation|stock|wall street|economic|inflation|shrinkflation|debt|revenue)\b"),
]

US_SIGNALS = re.compile(
    r"\b(us|u\.s\.|usa|america|american|irs|sec|ftc|fcc|fdic|medicare|medicaid|401k|401\(k\)|sba|eidl|hoa|va disability|fers|tsp|social security|california|florida|texas|new york|wall street)\b|\$\d+",
    re.IGNORECASE,
)

LOW_RPM_COUNTRIES = {"IN", "PK", "BD", "NG", "PH", "ID", "VN", "BR", "MX", "EG", "KE", "GH", "ZA"}
TIER1_COUNTRIES = {"US", "CA", "GB", "AU", "NZ", "IE"}

SATURATION_PATTERNS = re.compile(
    r"(is \(?finally\)? getting what they deserve|why only three companies can build a jet engine|five guys|mcdonald'?s|wendy'?s)",
    re.IGNORECASE,
)


def parse_iso_duration(iso_str: str) -> int:
    match = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso_str or "")
    if not match:
        return 0
    h, m, s = (int(x) if x else 0 for x in match.groups())
    return h * 3600 + m * 60 + s


def parse_dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class QuotaBudget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def can_spend(self, cost: int) -> bool:
        return (self.used + cost) <= self.limit

    def spend(self, cost: int) -> None:
        self.used += cost


def init_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(exist_ok=True)
    DOCS_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_channels (
            channel_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            last_checked TEXT NOT NULL,
            reason TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS channels (
            channel_id TEXT PRIMARY KEY,
            title TEXT,
            handle TEXT,
            country TEXT,
            subscribers INTEGER,
            video_count INTEGER,
            total_views INTEGER,
            oldest_upload TEXT,
            oldest_upload_days INTEGER,
            newest_upload TEXT,
            avg_duration_sec INTEGER,
            long_video_count INTEGER,
            shorts_count INTEGER,
            avg_views INTEGER,
            max_views INTEGER,
            outlier_score REAL,
            views_per_sub REAL,
            views_per_day REAL,
            est_rpm REAL,
            rpm_category TEXT,
            is_faceless TEXT,
            sub_niche TEXT,
            saturation_risk TEXT,
            ai_summary TEXT,
            seed_query TEXT,
            thumbnail TEXT,
            videos_json TEXT,
            first_discovered TEXT,
            last_updated TEXT
        )
        """
    )
    conn.commit()
    return conn


def get_cursor(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM state WHERE key='seed_cursor'").fetchone()
    return int(row[0]) if row else 0


def set_cursor(conn: sqlite3.Connection, idx: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO state (key, value) VALUES ('seed_cursor', ?)",
        (str(idx),),
    )
    conn.commit()


def yt_get(endpoint: str, params: dict[str, Any], api_key: str, budget: QuotaBudget, cost: int) -> dict[str, Any] | None:
    if not budget.can_spend(cost):
        return None
    params = {**params, "key": api_key}
    resp = requests.get(f"{YT_BASE}/{endpoint}", params=params, timeout=25)
    budget.spend(cost)
    if resp.status_code != 200:
        print(f"[WARN] YT {endpoint} HTTP {resp.status_code}: {resp.text[:220]}")
        return None
    return resp.json()


def estimate_rpm_heuristic(
    channel_title: str,
    channel_desc: str,
    country: str,
    video_titles: list[str],
    avg_duration_sec: int,
) -> tuple[float, str, str]:
    blob = " ".join([channel_title, channel_desc, *video_titles]).lower()
    base_rpm = 6.5
    category = "General"

    best_hits = 0
    for rpm_val, cat_name, pattern in RPM_RULES:
        hits = len(re.findall(pattern, blob))
        if hits > 0 and (rpm_val > base_rpm or (rpm_val == base_rpm and hits > best_hits)):
            base_rpm = rpm_val
            category = cat_name
            best_hits = hits

    if avg_duration_sec < 480:
        dur_mult = 0.65
    elif avg_duration_sec < 900:
        dur_mult = 1.0
    elif avg_duration_sec < 1500:
        dur_mult = 1.18
    else:
        dur_mult = 1.28

    country_upper = (country or "").upper()
    us_hits = len(US_SIGNALS.findall(blob))
    if country_upper == "US":
        geo_mult = 1.1
    elif country_upper in TIER1_COUNTRIES:
        geo_mult = 1.0
    elif country_upper in LOW_RPM_COUNTRIES:
        geo_mult = 0.35
    else:
        geo_mult = 1.02 if us_hits >= 2 else 0.78

    est = round(min(26.0, max(1.5, base_rpm * dur_mult * geo_mult)), 1)
    sat_risk = "high" if SATURATION_PATTERNS.search(" ".join(video_titles)) else "low"
    return est, category, sat_risk


def classify_channel_ai(
    openrouter_key: str,
    mistral_key: str,
    channel_title: str,
    channel_desc: str,
    country: str,
    video_titles: list[str],
    heuristic_rpm: float,
) -> dict[str, Any] | None:
    if openrouter_key:
        url = "https://openrouter.ai/api/v1/chat/completions"
        api_key = openrouter_key
        model = "openrouter/free"
    elif mistral_key:
        url = "https://api.mistral.ai/v1/chat/completions"
        api_key = mistral_key
        model = "mistral-small-latest"
    else:
        return None

    prompt = f"""Analyze this small YouTube channel for a high-RPM faceless niche researcher.
Channel Title: {channel_title}
Country: {country or 'Unknown'}
Description: {channel_desc[:500]}
Video Titles: {json.dumps(video_titles)}
Heuristic US RPM Estimate: ${heuristic_rpm}

Return ONLY a raw JSON object (no markdown, no backticks) with these exact keys:
- "is_faceless": "yes" | "likely" | "no"
- "sub_niche": concise 4-to-8 word ultra-specific sub-niche label
- "est_rpm": number (realistic US long-form RPM in USD, 2 to 25)
- "saturation_risk": "low" | "medium" | "high" (high if cloning viral fast-food/jet-engine/generic AI templates)
- "ai_summary": one concrete sentence explaining why this channel is getting traction or what its angle is
"""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=35)
        if r.status_code != 200:
            print(f"[WARN] AI HTTP {r.status_code}: {r.text[:180]}")
            return None
        content = r.json()["choices"][0]["message"]["content"].strip()
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if not match:
            return None
        return json.loads(match.group(0))
    except Exception as exc:
        print(f"[WARN] AI parse failed: {exc}")
        return None


def should_skip_channel(conn: sqlite3.Connection, channel_id: str, now: datetime) -> bool:
    row = conn.execute(
        "SELECT status, last_checked FROM seen_channels WHERE channel_id=?",
        (channel_id,),
    ).fetchone()
    if not row:
        return False
    status, last_checked = row
    age_days = (now - parse_dt(last_checked)).days
    if status == "rejected_permanent":
        return True
    if status == "too_small" and age_days < 7:
        return True
    if status == "matched" and age_days < 3:
        return True
    return False


def mark_seen(conn: sqlite3.Connection, channel_id: str, status: str, reason: str, now_iso: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO seen_channels (channel_id, status, last_checked, reason) VALUES (?, ?, ?, ?)",
        (channel_id, status, now_iso, reason),
    )


def export_dashboard_json(conn: sqlite3.Connection, quota_used: int) -> None:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM channels ORDER BY est_rpm DESC, views_per_day DESC"
    ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["videos"] = json.loads(d.pop("videos_json") or "[]")
        items.append(d)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "last_run_quota_used": quota_used,
        "total_channels": len(items),
        "channels": items,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[OK] Exported {len(items)} channels to {OUT_JSON}")



def send_telegram_message(bot_token: str, chat_id: str, html_text: str) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=20)
        if r.status_code != 200:
            print(f"[WARN] Telegram HTTP {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as exc:
        print(f"[WARN] Telegram request failed: {exc}")
        return False


def format_channel_alert(c: dict[str, Any]) -> str:
    title = html.escape(str(c.get("title", "Unknown")))
    country = html.escape(str(c.get("country", "Unknown")))
    niche = html.escape(str(c.get("sub_niche") or c.get("rpm_category") or "High-RPM"))
    face = html.escape(str(c.get("is_faceless", "unverified")))
    sat = html.escape(str(c.get("saturation_risk", "low")))
    ch_url = f"https://www.youtube.com/channel/{c['channel_id']}"

    lines = [
        f'<b><a href="{ch_url}">{title}</a></b> ({country})',
        f"Niche: <b>{niche}</b>",
        f"Est. RPM: <b>${c.get('est_rpm')}</b> | Subs: <b>{int(c.get('subscribers', 0)):,}</b> | Vids: <b>{c.get('video_count')}</b> | Age: <b>{c.get('oldest_upload_days')}d</b>",
        f"Avg Views: <b>{int(c.get('avg_views', 0)):,}</b> | Views/Day: <b>{int(round(c.get('views_per_day', 0))):,}</b>",
        f"Faceless: <code>{face}</code> | Saturation: <code>{sat}</code>",
    ]
    summary = (c.get("ai_summary") or "").strip()
    if summary:
        lines.append(f"Note: {html.escape(summary)}")

    vids = c.get("videos") or []
    if vids:
        top_v = max(vids, key=lambda v: v.get("views", 0))
        v_title = html.escape(str(top_v.get("title", ""))[:90])
        v_url = f"https://www.youtube.com/watch?v={top_v['id']}"
        lines.append(f'Top Vid: <a href="{v_url}">{v_title}</a> ({int(top_v.get("views", 0)):,} views)')

    return "\n".join(lines)


def notify_telegram_new_channels(bot_token: str, chat_id: str, new_channels: list[dict[str, Any]]) -> None:
    if not bot_token or not chat_id or not new_channels:
        return
    header = f"<b>HRPM Niche Finder</b> — {len(new_channels)} new high-RPM micro-channel(s) found\n"
    chunk = header
    for c in new_channels:
        block = "\n" + format_channel_alert(c) + "\n"
        if len(chunk) + len(block) > 3800:
            send_telegram_message(bot_token, chat_id, chunk)
            chunk = block.lstrip()
        else:
            chunk += block
    if chunk.strip():
        send_telegram_message(bot_token, chat_id, chunk)
    print(f"[OK] Sent Telegram alert for {len(new_channels)} new channel(s)")


def main() -> None:
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if "--test-tg" in sys.argv:
        if not tg_token or not tg_chat_id:
            raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID before running --test-tg.")
        sample = []
        if OUT_JSON.exists():
            sample = (json.loads(OUT_JSON.read_text(encoding="utf-8")).get("channels") or [])[:2]
        if sample:
            notify_telegram_new_channels(tg_token, tg_chat_id, sample)
        else:
            ok = send_telegram_message(tg_token, tg_chat_id, "<b>HRPM Niche Finder</b> — Telegram alerts connected.")
            print("[OK] Test message sent" if ok else "[ERR] Test message failed")
        return

    yt_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    mistral_key = os.environ.get("MISTRAL_API_KEY", "").strip()
    if not yt_key:
        raise SystemExit("Missing YOUTUBE_API_KEY environment variable.")

    config = json.loads(Path("config.json").read_text(encoding="utf-8"))
    seeds: list[str] = json.loads(Path("seeds.json").read_text(encoding="utf-8"))
    flt = config["filters"]

    conn = init_db()
    budget = QuotaBudget(config["max_daily_quota"])
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    published_after = (now - timedelta(days=config["search_lookback_days"])).strftime("%Y-%m-%dT%H:%M:%SZ")

    cursor = get_cursor(conn)
    count = min(config["queries_per_run"], len(seeds))
    selected_seeds = [seeds[(cursor + i) % len(seeds)] for i in range(count)]
    set_cursor(conn, (cursor + count) % len(seeds))

    candidate_channels: dict[str, str] = {}
    for idx, query in enumerate(selected_seeds):
        if not budget.can_spend(120):
            break
        order_mode = "date" if idx % 2 == 0 else "relevance"
        for duration_bucket in ("medium", "long"):
            data = yt_get(
                "search",
                {
                    "part": "snippet",
                    "type": "video",
                    "q": query,
                    "regionCode": "US",
                    "relevanceLanguage": "en",
                    "videoDuration": duration_bucket,
                    "publishedAfter": published_after,
                    "order": order_mode,
                    "maxResults": 50,
                },
                yt_key,
                budget,
                cost=100,
            )
            if not data:
                break
            for item in data.get("items", []):
                cid = item.get("snippet", {}).get("channelId")
                if cid and cid not in candidate_channels and not should_skip_channel(conn, cid, now):
                    candidate_channels[cid] = query

    print(f"[INFO] Discovered {len(candidate_channels)} fresh candidate channels (quota used: {budget.used})")

    channel_ids = list(candidate_channels.keys())
    survivors: list[dict[str, Any]] = []

    for i in range(0, len(channel_ids), 50):
        batch = channel_ids[i : i + 50]
        data = yt_get(
            "channels",
            {"part": "snippet,statistics,contentDetails", "id": ",".join(batch)},
            yt_key,
            budget,
            cost=1,
        )
        if not data:
            break

        for ch in data.get("items", []):
            cid = ch["id"]
            stats = ch.get("statistics", {})
            snippet = ch.get("snippet", {})
            if stats.get("hiddenSubscriberCount"):
                mark_seen(conn, cid, "rejected_permanent", "hidden_subs", now_iso)
                continue

            subs = int(stats.get("subscriberCount", 0))
            vcount = int(stats.get("videoCount", 0))
            uploads_pl = ch.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")

            if vcount == 0 or vcount > flt["max_videos"]:
                mark_seen(conn, cid, "rejected_permanent", f"video_count={vcount}", now_iso)
                continue
            if subs > flt["max_subs"]:
                mark_seen(conn, cid, "rejected_permanent", f"subs={subs}", now_iso)
                continue
            if subs < flt["store_min_subs"]:
                mark_seen(conn, cid, "too_small", f"subs={subs}", now_iso)
                continue
            if not uploads_pl:
                continue

            survivors.append(
                {
                    "channel_id": cid,
                    "title": snippet.get("title", ""),
                    "description": snippet.get("description", ""),
                    "handle": snippet.get("customUrl", ""),
                    "country": snippet.get("country", ""),
                    "thumbnail": snippet.get("thumbnails", {}).get("default", {}).get("url", ""),
                    "subscribers": subs,
                    "video_count": vcount,
                    "total_views": int(stats.get("viewCount", 0)),
                    "uploads_playlist": uploads_pl,
                    "seed_query": candidate_channels[cid],
                }
            )

    conn.commit()
    print(f"[INFO] {len(survivors)} channels passed subs/video-count gate (quota used: {budget.used})")

    matched_count = 0
    new_matches: list[dict[str, Any]] = []
    for ch in survivors:
        cid = ch["channel_id"]
        pl_data = yt_get(
            "playlistItems",
            {"part": "snippet,contentDetails", "playlistId": ch["uploads_playlist"], "maxResults": 50},
            yt_key,
            budget,
            cost=1,
        )
        if not pl_data:
            continue

        pl_items = pl_data.get("items", [])
        if not pl_items:
            continue

        video_ids = [x["contentDetails"]["videoId"] for x in pl_items if x.get("contentDetails", {}).get("videoId")]
        if not video_ids:
            continue

        v_data = yt_get(
            "videos",
            {"part": "snippet,contentDetails,statistics", "id": ",".join(video_ids[:50])},
            yt_key,
            budget,
            cost=1,
        )
        if not v_data:
            continue

        videos = []
        for v in v_data.get("items", []):
            dur = parse_iso_duration(v.get("contentDetails", {}).get("duration", ""))
            pub = v.get("snippet", {}).get("publishedAt", "")
            views = int(v.get("statistics", {}).get("viewCount", 0))
            if not pub:
                continue
            videos.append(
                {
                    "id": v["id"],
                    "title": v.get("snippet", {}).get("title", ""),
                    "published_at": pub,
                    "duration_sec": dur,
                    "views": views,
                }
            )

        if not videos:
            continue

        videos.sort(key=lambda x: x["published_at"])
        oldest_dt = parse_dt(videos[0]["published_at"])
        oldest_days = max(1, (now - oldest_dt).days)

        if oldest_days > flt["max_oldest_upload_days"]:
            mark_seen(conn, cid, "rejected_permanent", f"oldest_days={oldest_days}", now_iso)
            continue

        long_vids = [v for v in videos if v["duration_sec"] >= 180]
        shorts_count = len([v for v in videos if 0 < v["duration_sec"] < 65])
        if not long_vids:
            mark_seen(conn, cid, "rejected_permanent", "shorts_only", now_iso)
            continue

        avg_dur = int(sum(v["duration_sec"] for v in long_vids) / len(long_vids))
        if avg_dur < flt["min_avg_duration_sec"]:
            mark_seen(conn, cid, "rejected_permanent", f"avg_dur={avg_dur}", now_iso)
            continue

        total_long_views = sum(v["views"] for v in long_vids)
        avg_views = int(total_long_views / len(long_vids))
        max_views = max(v["views"] for v in long_vids)
        outlier_score = round(max_views / max(1, avg_views), 2)
        views_per_sub = round(ch["total_views"] / max(1, ch["subscribers"]), 2)
        views_per_day = round(ch["total_views"] / oldest_days, 1)

        titles = [v["title"] for v in long_vids]
        est_rpm, rpm_cat, sat_risk = estimate_rpm_heuristic(
            ch["title"], ch["description"], ch["country"], titles, avg_dur
        )

        is_faceless = "unverified"
        sub_niche = rpm_cat
        ai_summary = ""
        if est_rpm >= (flt["min_est_rpm"] - 1.5):
            ai = classify_channel_ai(
                openrouter_key,
                mistral_key,
                ch["title"],
                ch["description"],
                ch["country"],
                titles,
                est_rpm,
            )
            if ai:
                is_faceless = str(ai.get("is_faceless", "likely")).lower()
                sub_niche = str(ai.get("sub_niche", rpm_cat))[:80]
                if isinstance(ai.get("est_rpm"), (int, float)):
                    est_rpm = round((est_rpm + float(ai["est_rpm"])) / 2.0, 1)
                sat_risk = str(ai.get("saturation_risk", sat_risk)).lower()
                ai_summary = str(ai.get("ai_summary", ""))[:260]

        if est_rpm < flt["min_est_rpm"]:
            mark_seen(conn, cid, "rejected_permanent", f"low_rpm={est_rpm}", now_iso)
            continue

        existing = conn.execute(
            "SELECT first_discovered FROM channels WHERE channel_id=?", (cid,)
        ).fetchone()
        first_discovered = existing[0] if existing else now_iso

        conn.execute(
            """
            INSERT OR REPLACE INTO channels (
                channel_id, title, handle, country, subscribers, video_count, total_views,
                oldest_upload, oldest_upload_days, newest_upload, avg_duration_sec,
                long_video_count, shorts_count, avg_views, max_views, outlier_score,
                views_per_sub, views_per_day, est_rpm, rpm_category, is_faceless,
                sub_niche, saturation_risk, ai_summary, seed_query, thumbnail,
                videos_json, first_discovered, last_updated
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid, ch["title"], ch["handle"], ch["country"] or "Unknown",
                ch["subscribers"], ch["video_count"], ch["total_views"],
                videos[0]["published_at"], oldest_days, videos[-1]["published_at"],
                avg_dur, len(long_vids), shorts_count, avg_views, max_views,
                outlier_score, views_per_sub, views_per_day, est_rpm, rpm_cat,
                is_faceless, sub_niche, sat_risk, ai_summary, ch["seed_query"],
                ch["thumbnail"], json.dumps(list(reversed(videos))), first_discovered, now_iso,
            ),
        )
        mark_seen(conn, cid, "matched", f"rpm={est_rpm}", now_iso)
        if existing is None:
            new_matches.append(
                {
                    "channel_id": cid,
                    "title": ch["title"],
                    "country": ch["country"] or "Unknown",
                    "subscribers": ch["subscribers"],
                    "video_count": ch["video_count"],
                    "oldest_upload_days": oldest_days,
                    "avg_views": avg_views,
                    "views_per_day": views_per_day,
                    "est_rpm": est_rpm,
                    "rpm_category": rpm_cat,
                    "is_faceless": is_faceless,
                    "sub_niche": sub_niche,
                    "saturation_risk": sat_risk,
                    "ai_summary": ai_summary,
                    "videos": list(reversed(videos)),
                }
            )
        matched_count += 1

    conn.commit()
    export_dashboard_json(conn, budget.used)
    notify_telegram_new_channels(tg_token, tg_chat_id, new_matches)
    print(f"[DONE] Saved {matched_count} high-RPM micro-channels. Total quota used: {budget.used}/{budget.limit}")


if __name__ == "__main__":
    main()
