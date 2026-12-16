"""Extractor diario de Meta Marketing API + IG/FB Graph API (desde 2026-09-01 hasta hoy)."""

import argparse
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
AD_ACCOUNT_ID = "act_2169549460223989"
FB_PAGE_ID = "102684522836714"
IG_USER_ID = "17841400783739438"


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def _is_retryable_meta_error(http_code: int, body: str) -> bool:
    if http_code in (429, 500, 502, 503, 504):
        return True
    if http_code == 400:
        try:
            err = (json.loads(body) or {}).get("error") or {}
        except Exception:
            err = {}
        if err.get("is_transient") is True:
            return True
        if err.get("code") in (1, 2, 4, 17, 32, 613, 80004):
            return True
        msg = (err.get("message") or "").lower()
        if "reduce the amount of data" in msg or "temporarily unavailable" in msg:
            return True
    return False


def _http_get_json(url: str, label: str, attempts: int = 4) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    delays = (5, 12, 25)
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if _is_retryable_meta_error(exc.code, body) and i < attempts - 1:
                wait_s = delays[min(i, len(delays) - 1)]
                print(f"    [retry {i + 1}/{attempts - 1}] HTTP {exc.code} en {label}, reintentando en {wait_s}s...")
                time.sleep(wait_s)
                last_exc = RuntimeError(f"HTTP {exc.code} en {label}: {body}")
                continue
            raise RuntimeError(f"HTTP {exc.code} en {label}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if i < attempts - 1:
                wait_s = delays[min(i, len(delays) - 1)]
                print(f"    [retry {i + 1}/{attempts - 1}] Error de red en {label} ({exc}), reintentando en {wait_s}s...")
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"Error de red en {label}: {exc}") from exc
    raise RuntimeError(f"Falló {label}: {last_exc}")


def graph_get(endpoint: str, token: str, version: str, params: dict | None = None) -> dict:
    query = dict(params or {})
    query["access_token"] = token
    url = f"https://graph.facebook.com/{version}/{endpoint.lstrip('/')}?{urllib.parse.urlencode(query)}"
    return _http_get_json(url, endpoint)


def graph_get_all(endpoint: str, token: str, version: str, params: dict | None = None, max_pages: int = 25) -> list:
    data: list = []
    res = graph_get(endpoint, token, version, params)
    data.extend(res.get("data", []))
    pages = 1
    next_url = (res.get("paging") or {}).get("next")
    while next_url and pages < max_pages:
        res = _http_get_json(next_url, f"{endpoint} (page {pages + 1})")
        data.extend(res.get("data", []))
        next_url = (res.get("paging") or {}).get("next")
        pages += 1
    return data


def sf(val) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def extract_action(actions: list | None, types: tuple[str, ...]) -> float:
    if not actions:
        return 0.0
    for target in types:
        for item in actions:
            if item.get("action_type") == target:
                return sf(item.get("value"))
    return 0.0


def compact_row(row: dict, extra_key: str | None = None) -> dict:
    actions = row.get("actions") or []
    avals = row.get("action_values") or []
    purch = extract_action(actions, ("purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase"))
    rev = extract_action(avals, ("purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase"))
    out = {
        "d": row.get("date_start", ""),
        "sp": round(sf(row.get("spend")), 2),
        "im": int(sf(row.get("impressions"))),
        "lc": int(sf(row.get("inline_link_clicks"))),
        "lp": int(extract_action(actions, ("landing_page_view", "omni_landing_page_view"))),
        "ac": int(extract_action(actions, ("add_to_cart", "omni_add_to_cart", "offsite_conversion.fb_pixel_add_to_cart"))),
        "ic": int(extract_action(actions, ("initiate_checkout", "omni_initiated_checkout", "offsite_conversion.fb_pixel_initiate_checkout"))),
        "p": int(purch) if purch == int(purch) else round(purch, 2),
        "rv": round(rev, 2),
    }
    if extra_key:
        out["k"] = row.get(extra_key, "")
    if "ad_id" in row:
        out["id"] = row["ad_id"]
    return out


def date_chunks(since: str, until: str, chunk_days: int = 30) -> list[tuple[str, str]]:
    """Divide [since, until] en bloques inclusivos de hasta chunk_days días."""
    d_start = datetime.strptime(since, "%Y-%m-%d").date()
    d_end = datetime.strptime(until, "%Y-%m-%d").date()
    chunks: list[tuple[str, str]] = []
    cur = d_start
    while cur <= d_end:
        nxt = min(d_end, cur + timedelta(days=chunk_days - 1))
        chunks.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt + timedelta(days=1)
    return chunks


def fetch_insights_chunked(
    token: str,
    version: str,
    since: str,
    until: str,
    extra_params: dict,
    label: str,
    chunk_days: int = 30,
) -> list:
    """Consulta Meta Insights en bloques de 30 días con subdivisión automática ante límite de payload."""
    rows: list = []
    for c_since, c_until in date_chunks(since, until, chunk_days):
        params = dict(extra_params)
        params["time_range"] = json.dumps({"since": c_since, "until": c_until})
        try:
            rows.extend(graph_get_all(f"{AD_ACCOUNT_ID}/insights", token, version, params))
        except RuntimeError as exc:
            span = (datetime.strptime(c_until, "%Y-%m-%d").date() - datetime.strptime(c_since, "%Y-%m-%d").date()).days + 1
            msg = str(exc).lower()
            if span > 7 and ("reduce the amount of data" in msg or "http 500" in msg or "http 504" in msg):
                half = max(7, span // 2)
                print(f"    [chunk-split] {label} ({c_since}..{c_until}) dividido en bloques de {half}d...")
                rows.extend(fetch_insights_chunked(token, version, c_since, c_until, extra_params, label, chunk_days=half))
            else:
                raise
    return rows


def fetch_daily_series(token: str, version: str, since: str, until: str) -> dict:
    tr = json.dumps({"since": since, "until": until})
    f_full = "spend,impressions,inline_link_clicks,actions,action_values"

    print(f"  - Cuenta diaria ({since}..{until}, bloques de 30d)...")
    acct_rows = fetch_insights_chunked(
        token, version, since, until,
        {"time_increment": 1, "fields": f_full, "limit": 200},
        label="cuenta diaria",
    )
    daily_account = sorted([compact_row(r) for r in acct_rows], key=lambda x: x["d"])

    print("  - Campañas diarias (bloques de 30d)...")
    camp_rows = fetch_insights_chunked(
        token, version, since, until,
        {"time_increment": 1, "level": "campaign", "fields": f"campaign_name,{f_full}", "limit": 500},
        label="campañas diarias",
    )
    daily_campaigns = sorted(
        [compact_row(r, "campaign_name") for r in camp_rows if sf(r.get("spend")) > 0],
        key=lambda x: (x["d"], x.get("k", "")),
    )

    print("  - Anuncios diarios (bloques de 30d)...")
    ad_rows = fetch_insights_chunked(
        token, version, since, until,
        {"time_increment": 1, "level": "ad", "fields": f"ad_id,ad_name,{f_full}", "limit": 500},
        label="anuncios diarios",
    )
    daily_ads = sorted(
        [compact_row(r, "ad_name") for r in ad_rows if sf(r.get("spend")) > 0],
        key=lambda x: (x["d"], x.get("id", "")),
    )

    print("  - Edad diaria (bloques de 30d)...")
    age_rows = fetch_insights_chunked(
        token, version, since, until,
        {"time_increment": 1, "breakdowns": "age", "fields": f_full, "limit": 500},
        label="edad diaria",
    )
    daily_age = sorted(
        [compact_row(r, "age") for r in age_rows if sf(r.get("spend")) > 0],
        key=lambda x: (x["d"], x.get("k", "")),
    )

    print("  - Regiones (resumen período)...")
    reg_rows = graph_get_all(
        f"{AD_ACCOUNT_ID}/insights", token, version,
        {"time_range": tr, "breakdowns": "region", "fields": "spend,impressions,inline_link_clicks", "limit": 100},
    )
    regions = sorted(
        [{"region": r.get("region", ""), "spend": round(sf(r.get("spend")), 2), "clicks": int(sf(r.get("inline_link_clicks")))} for r in reg_rows],
        key=lambda x: x["spend"], reverse=True,
    )[:15]

    print("  - Miniaturas de anuncios...")
    ad_objs = graph_get_all(
        f"{AD_ACCOUNT_ID}/ads", token, version,
        {"fields": "id,creative{thumbnail_url,image_url}", "limit": 100},
        max_pages=3,
    )
    ad_thumbs = {}
    for obj in ad_objs:
        cr = obj.get("creative") or {}
        u = cr.get("thumbnail_url") or cr.get("image_url") or ""
        if u:
            ad_thumbs[obj["id"]] = u

    return {
        "since": since,
        "until": until,
        "daily_account": daily_account,
        "daily_campaigns": daily_campaigns,
        "daily_ads": daily_ads,
        "daily_age": daily_age,
        "regions": regions,
        "ad_thumbs": ad_thumbs,
    }


def cache_story_thumb(story_id: str, url: str, thumbs_dir: Path) -> str:
    """Descarga y guarda localmente la miniatura de una Historia para evitar que venza el CDN de Meta."""
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    for ext in (".jpg", ".jpeg", ".webp", ".png"):
        existing = thumbs_dir / f"{story_id}{ext}"
        if existing.exists() and existing.stat().st_size > 200:
            return f"assets/story_thumbs/{existing.name}"
    if not url or not url.startswith("http"):
        return url if (url and (BASE_DIR / url).exists()) else ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("image/"):
                return ""
            raw = resp.read(5 * 1024 * 1024)
            if len(raw) < 200:
                return ""
        try:
            from PIL import Image  # Opcional: comprime si Pillow está instalado
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            im.thumbnail((180, 320))
            dest = thumbs_dir / f"{story_id}.jpg"
            im.save(dest, format="JPEG", quality=78, optimize=True)
            return f"assets/story_thumbs/{dest.name}"
        except Exception:
            ext = ".png" if "png" in ctype else (".webp" if "webp" in ctype else ".jpg")
            dest = thumbs_dir / f"{story_id}{ext}"
            dest.write_bytes(raw)
            return f"assets/story_thumbs/{dest.name}"
    except urllib.error.HTTPError as exc:
        # URL firmada vencida (403/404/410): limpiar para renderizar fallback elegante sin errores 403
        if exc.code in (403, 404, 410):
            return ""
        return url
    except Exception:
        return url


def fetch_instagram_organic(token: str, version: str, start: str, end: str) -> dict:
    profile = graph_get(IG_USER_ID, token, version, {"fields": "id,username,followers_count,follows_count,media_count"})
    dt_start = datetime.strptime(start, "%Y-%m-%d")
    dt_end = datetime.strptime(end, "%Y-%m-%d")
    chunks = []
    cur = dt_start
    while cur <= dt_end:
        nxt = min(dt_end, cur + timedelta(days=27))
        chunks.append((int(cur.timestamp()), int(nxt.timestamp()) + 86399))
        cur = nxt + timedelta(days=1)

    insights_summary = {}
    for metric in ("reach", "views", "accounts_engaged", "total_interactions"):
        try:
            total = 0
            for since_ts, until_ts in chunks:
                res = graph_get(
                    f"{IG_USER_ID}/insights", token, version,
                    {"metric": metric, "period": "day", "metric_type": "total_value", "since": since_ts, "until": until_ts},
                )
                data = res.get("data", [])
                if data:
                    total += int((data[0].get("total_value") or {}).get("value") or 0)
            insights_summary[metric] = total
        except Exception as exc:
            insights_summary[f"{metric}_error"] = str(exc)

    media_list = graph_get_all(
        f"{IG_USER_ID}/media", token, version,
        {"fields": "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink,thumbnail_url,media_url", "limit": 50},
        max_pages=2,
    )
    enriched_media = []
    for m in media_list[:45]:
        ts = (m.get("timestamp") or "")[:10]
        if ts < "2026-09-01":
            continue
        thumb = m.get("thumbnail_url") or m.get("media_url") or ""
        likes = int(m.get("like_count") or 0)
        comments = int(m.get("comments_count") or 0)
        reach = views = saved = shares = 0
        total_int = likes + comments
        try:
            ins = graph_get(f"{m['id']}/insights", token, version, {"metric": "reach,views,saved,shares,total_interactions"})
            vals = {x["name"]: int((x.get("values") or [{}])[0].get("value") or 0) for x in ins.get("data", [])}
            reach = vals.get("reach", 0)
            views = vals.get("views", 0)
            saved = vals.get("saved", 0)
            shares = vals.get("shares", 0)
            total_int = vals.get("total_interactions", likes + comments + saved + shares)
        except Exception:
            pass
        enriched_media.append({
            "id": m["id"],
            "d": ts,
            "type": m.get("media_product_type") or m.get("media_type") or "FEED",
            "caption": (m.get("caption") or "")[:140],
            "permalink": m.get("permalink") or "",
            "thumb": thumb,
            "likes": likes,
            "comments": comments,
            "saved": saved,
            "shares": shares,
            "reach": reach,
            "views": views,
            "interactions": total_int,
        })

    # Historias activas (últimas 24h) acumuladas en history/stories_history.json para no perder histórico
    hist_dir = BASE_DIR / "history"
    hist_dir.mkdir(exist_ok=True)
    thumbs_dir = BASE_DIR / "assets" / "story_thumbs"
    hist_path = hist_dir / "stories_history.json"
    stories_map: dict[str, dict] = {}
    if hist_path.exists():
        try:
            for item in json.loads(hist_path.read_text(encoding="utf-8")):
                if item.get("id"):
                    stories_map[item["id"]] = item
        except Exception:
            pass

    try:
        active_stories = graph_get(
            f"{IG_USER_ID}/stories", token, version,
            {"fields": "id,caption,media_type,timestamp,thumbnail_url,media_url,permalink", "limit": 50},
        ).get("data", [])
        for st in active_stories:
            sid = st["id"]
            reach = views = replies = shares = 0
            try:
                ins = graph_get(f"{sid}/insights", token, version, {"metric": "reach,views,replies,shares"})
                vals = {x["name"]: int((x.get("values") or [{}])[0].get("value") or 0) for x in ins.get("data", [])}
                reach = vals.get("reach", 0)
                views = vals.get("views", 0)
                replies = vals.get("replies", 0)
                shares = vals.get("shares", 0)
            except Exception:
                pass
            prev_s = stories_map.get(sid) or {}
            raw_thumb = st.get("thumbnail_url") or st.get("media_url") or prev_s.get("thumb") or ""
            thumb = cache_story_thumb(sid, raw_thumb, thumbs_dir)
            stories_map[sid] = {
                "id": sid,
                "d": (st.get("timestamp") or "")[:10],
                "ts": (st.get("timestamp") or "")[:16].replace("T", " "),
                "type": st.get("media_type") or "STORY",
                "caption": (st.get("caption") or prev_s.get("caption") or "")[:90],
                "thumb": thumb,
                "permalink": st.get("permalink") or prev_s.get("permalink") or "",
                "reach": max(reach, int(prev_s.get("reach") or 0)),
                "views": max(views, int(prev_s.get("views") or 0)),
                "replies": max(replies, int(prev_s.get("replies") or 0)),
                "shares": max(shares, int(prev_s.get("shares") or 0)),
            }
    except Exception:
        pass

    # Rescatar localmente cualquier miniatura histórica cuya URL temporal siga vigente
    for sid, item in stories_map.items():
        cur_thumb = item.get("thumb") or ""
        if cur_thumb.startswith("http"):
            item["thumb"] = cache_story_thumb(sid, cur_thumb, thumbs_dir)

    stories_list = sorted(stories_map.values(), key=lambda x: x.get("ts", ""), reverse=True)
    hist_path.write_text(json.dumps(stories_list, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "profile": profile,
        "insights_summary": insights_summary,
        "media": enriched_media,
        "stories": stories_list,
    }


def fetch_facebook_organic(token: str, version: str) -> dict:
    page = graph_get(FB_PAGE_ID, token, version, {"fields": "id,name,fan_count,followers_count"})
    return {"page": page}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2026-09-01")
    parser.add_argument("--until", default=date.today().isoformat())
    args = parser.parse_args()

    load_env(BASE_DIR / ".env")
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    version = os.environ.get("META_API_VERSION", "v21.0").strip() or "v21.0"
    if not token:
        raise SystemExit("Falta META_ACCESS_TOKEN")

    print(f"Extrayendo Meta Ads diario desde {args.since} hasta {args.until}...")
    meta_daily = fetch_daily_series(token, version, args.since, args.until)

    # Orgánico últimos 30 días
    org_start = (datetime.strptime(args.until, "%Y-%m-%d") - timedelta(days=29)).strftime("%Y-%m-%d")
    print(f"Extrayendo Orgánico IG/FB ({org_start}..{args.until})...")
    ig = fetch_instagram_organic(token, version, org_start, args.until)
    fb = fetch_facebook_organic(token, version)

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "meta_daily": meta_daily,
        "organic": {"instagram": ig, "facebook": fb, "period": {"since": org_start, "until": args.until}},
    }
    data_dir = BASE_DIR / "data"
    data_dir.mkdir(exist_ok=True)
    out_file = data_dir / "meta_daily.json"
    out_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"Guardado {out_file} ({round(out_file.stat().st_size/1024, 1)} KB) | días={len(meta_daily['daily_account'])}")


if __name__ == "__main__":
    main()
