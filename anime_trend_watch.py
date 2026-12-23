#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ANIME TOP10
「複数のランキングを独自集計した、今期アニメの人気TOP10」

J-MUSIC TOP10(邦楽版)と同じ仕組みのアニメ版です。好きなタイミングで手動実行します。

実行すると:
  1. 今期放送中のアニメの人気を、複数のデータから集める
       - Annict(日本のアニメ視聴記録サービス)の「見てる・見たい・見た」人数 … 国内の人気
       - AniList のトレンド(公開API・キー不要)                                  … 海外を含む話題度
       - manual_charts/anime/ に置いたCSV(dアニメストア、ABEMA など手入力)
  2. 作品を突き合わせて、重み付きポイントで総合順位を算出
  3. 各作品の公式PV(YouTube)を特定し、Claudeがデータに基づく一言分析とキャラのセリフを作成
     (Claude APIが使えないときは、データから定型文を作って最後まで出力します)
  4. 前回実行時からの順位変動を付けて、SNS用・YouTube用の文面と動画を一度に書き出す
  5. アニメ専用YouTubeチャンネルの固定プレイリスト(公式PV 1位→10位)を入れ替え、
     Googleドライブ「ANIME TOP10/日付/」に保存

権利面の配慮:
  動画・投稿には、作品の映像・キービジュアル・キャラクター画像・音声を一切使いません。
  登場するのはオリジナルキャラクター(カチ丸・コン・ペン子)と文字だけで、
  各作品は公式PVへのリンクで紹介します。ネタバレになる内容は書かせません。

使い方:
  必須: なし(デモは --demo)
  推奨: ANNICT_TOKEN(Annictの個人用アクセストークン)/ YOUTUBE_API_KEY / ANTHROPIC_API_KEY
  チャンネル: ANIME_YOUTUBE_CHANNEL_URL / ANIME_YOUTUBE_PLAYLIST_ID / ANIME_YOUTUBE_TOKEN_JSON
  ドライブ:   GOOGLE_TOKEN_JSON(邦楽版と共通)

    python3 anime_trend_watch.py --demo --video        # APIキーなしで見た目を確認
    python3 anime_trend_watch.py --video --update-playlist --upload-drive
    python3 anime_trend_watch.py --youtube-login       # (初回だけ)アニメ用チャンネルのトークンを作る
"""

import argparse
import csv
import json
import math
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import music_trend_watch as base
from music_trend_watch import (JST, ClaudeUnavailable, attach_movement, claude_messages, fmt_ts,
                               file_updated_at, jst_now, load_json, move_tag, norm_key, parse_json_lenient,
                               playlist_note, playlist_url, save_json, warn, yt_search, yt_videos)

# ============================================================
# 設定
# ============================================================

CONFIG = {
    "brand": "ANIME TOP10",
    "tagline": "複数のランキングを独自集計した、今期アニメの人気TOP10",
    "hashtags": "#今期アニメ #アニメ #アニメランキング #アニメ好きと繋がりたい",
    "tiktok_hashtags": "#今期アニメ #アニメランキング #アニメ好きと繋がりたい #おすすめアニメ",
    "youtube_hashtags": "#今期アニメ #アニメランキング #アニメ",
    "youtube_tags": ["今期アニメ", "アニメランキング", "アニメ", "人気アニメ", "おすすめアニメ", "ランキング",
                     "TOP10", "カウントダウン", "新作アニメ", "ANIME TOP10"],
    "youtube_playlist_title": "今期アニメTOP10 公式PV【毎回更新】｜ANIME TOP10",
    "drive_folder_name": "ANIME TOP10",
    "video_word": "公式PV",
    "top_n": 10,
    "stale_days": 14,

    # 重み: 総合順位への影響度 / max_rank: 何位まで使うか
    "annict": {"enabled": True, "id": "annict", "label": "Annict 視聴者数", "weight": 3.0, "max_rank": 50},
    "anilist": {"enabled": True, "id": "anilist", "label": "AniList トレンド", "weight": 2.0, "max_rank": 50},
    # 手動CSV(manual_charts/anime/ファイル名.csv、列は rank,title)
    "csv_sources": {
        "danime": {"label": "dアニメストア 視聴ランキング", "weight": 2.5, "max_rank": 30},
        "abema": {"label": "ABEMA アニメランキング", "weight": 2.0, "max_rank": 30},
        "netflix": {"label": "Netflix 日本 TOP10(アニメ)", "weight": 1.5, "max_rank": 10},
    },
    "csv_default_weight": 1.5,
    # Annictで対象にする媒体(映画・OVAは除く)
    "annict_media": {"tv", "web"},
}

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
OUT_DIR = BASE_DIR / "outputs" / "anime"
CHARTS_DIR = BASE_DIR / "manual_charts" / "anime"
RANKINGS_FILE = DATA_DIR / "anime_rankings.json"

GENRE_JA = {
    "Action": "アクション", "Adventure": "冒険", "Comedy": "コメディ", "Drama": "ドラマ", "Ecchi": "お色気",
    "Fantasy": "ファンタジー", "Horror": "ホラー", "Mahou Shoujo": "魔法少女", "Mecha": "ロボット",
    "Music": "音楽", "Mystery": "ミステリー", "Psychological": "サイコ", "Romance": "恋愛", "Sci-Fi": "SF",
    "Slice of Life": "日常", "Sports": "スポーツ", "Supernatural": "超常", "Thriller": "サスペンス",
}
SOURCE_JA = {"MANGA": "漫画", "LIGHT_NOVEL": "ライトノベル", "NOVEL": "小説", "ORIGINAL": "オリジナル",
             "VIDEO_GAME": "ゲーム", "WEB_NOVEL": "Web小説", "VISUAL_NOVEL": "ノベルゲーム"}


def apply_channel_settings() -> None:
    """邦楽版の部品(プレイリスト更新・ドライブ保存など)を、アニメ用の設定で動かす"""
    base.CONFIG.update({k: CONFIG[k] for k in ("brand", "youtube_playlist_title", "drive_folder_name",
                                               "video_word")})
    os.environ["YOUTUBE_CHANNEL_URL"] = os.environ.get("ANIME_YOUTUBE_CHANNEL_URL", "")
    os.environ["YOUTUBE_PLAYLIST_ID"] = os.environ.get("ANIME_YOUTUBE_PLAYLIST_ID", "")
    base.TOKENS["youtube"].update({"file": DATA_DIR / "anime_youtube_token.json", "env": "ANIME_YOUTUBE_TOKEN_JSON",
                                   "label": "YouTube(アニメ用チャンネル)", "login": "--youtube-login"})


def current_season(now: datetime) -> tuple[int, str]:
    """(年, winter/spring/summer/autumn)。1〜3月=冬、4〜6月=春、7〜9月=夏、10〜12月=秋"""
    return now.year, ["winter", "spring", "summer", "autumn"][(now.month - 1) // 3]


SEASON_JA = {"winter": "冬", "spring": "春", "summer": "夏", "autumn": "秋"}

# ============================================================
# 1. データ収集
# ============================================================

# 通信時の名乗り。Python標準の名乗り(Python-urllib)はAniListなどに自動で拒否されるため、用途を明記する
UA = "ANIME-TOP10/1.0 (anime ranking digest; +https://github.com/)"


def http_get_json_h(url: str, headers: dict) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def fetch_annict(src: dict, now: datetime) -> dict:
    token = (os.environ.get("ANNICT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("ANNICT_TOKEN が未設定です(Annictの設定 → アプリ → 個人用アクセストークン で作成)")
    year, season = current_season(now)
    params = urllib.parse.urlencode({
        "filter_season": f"{year}-{season}", "sort_watchers_count": "desc", "per_page": 50,
        "fields": "id,title,media,mal_anime_id,watchers_count,official_site_url,twitter_username,twitter_hashtag",
    })
    data = http_get_json_h(f"https://api.annict.com/v1/works?{params}", {"Authorization": f"Bearer {token}"})
    entries = []
    for w in data.get("works", []):
        if (w.get("media") or "").lower() not in CONFIG["annict_media"]:
            continue
        entries.append({"rank": len(entries) + 1, "title": w.get("title", ""),
                        "mal": int(w["mal_anime_id"]) if str(w.get("mal_anime_id") or "").isdigit() else None,
                        "watchers": w.get("watchers_count"), "official": w.get("official_site_url") or None,
                        "hashtag": w.get("twitter_hashtag") or None})
    return {"period": f"{year}年{SEASON_JA[season]}アニメ(取得日 {now:%Y-%m-%d})",
            "published_date": now.strftime("%Y-%m-%d"), "entries": entries}


ANILIST_QUERY = """
query ($perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(type: ANIME, status: RELEASING, countryOfOrigin: "JP", isAdult: false,
          format_in: [TV, TV_SHORT, ONA], sort: [TRENDING_DESC]) {
      id idMal title { native romaji } genres source format averageScore trending popularity
      studios(isMain: true) { nodes { name } }
      trailer { id site }
      nextAiringEpisode { episode }
      siteUrl
    }
  }
}"""


def fetch_anilist(src: dict, now: datetime) -> dict:
    data = base.http_post_json("https://graphql.anilist.co", {"query": ANILIST_QUERY,
                                                              "variables": {"perPage": src["max_rank"]}},
                               {"Accept": "application/json", "User-Agent": UA})
    entries = []
    for m in (data.get("data") or {}).get("Page", {}).get("media", []):
        t = m.get("title") or {}
        trailer = m.get("trailer") or {}
        entries.append({
            "rank": len(entries) + 1, "title": t.get("native") or t.get("romaji") or "",
            "romaji": t.get("romaji"), "mal": m.get("idMal"),
            "studio": ", ".join(n["name"] for n in (m.get("studios") or {}).get("nodes", [])[:2]) or None,
            "genres": [GENRE_JA.get(g, g) for g in (m.get("genres") or [])][:3],
            "source": SOURCE_JA.get(m.get("source") or ""),
            "score": m.get("averageScore"), "trending": m.get("trending"),
            "trailer": trailer.get("id") if (trailer.get("site") or "").lower() == "youtube" else None,
            "episode": ((m.get("nextAiringEpisode") or {}).get("episode") or 1) - 1 or None,
        })
    return {"period": f"放送中の作品(取得日 {now:%Y-%m-%d})", "published_date": now.strftime("%Y-%m-%d"),
            "entries": entries}


def read_anime_csvs(now: datetime) -> list[dict]:
    if not CHARTS_DIR.exists():
        CHARTS_DIR.mkdir(parents=True)
        (CHARTS_DIR / "_template.csv").write_text("rank,title\n1,作品名\n", encoding="utf-8-sig")
        print(f"[info] {CHARTS_DIR} を作成しました(danime.csv などを置くと集計に入ります)")
    out = []
    for f in sorted(CHARTS_DIR.glob("*.csv")):
        if f.name.startswith("_"):
            continue
        conf = CONFIG["csv_sources"].get(f.stem, {})
        updated = file_updated_at(f)
        age = (now - updated).days
        if age > CONFIG["stale_days"]:
            warn(f"anime/{f.name} は{age}日前の更新のため集計から外しました(最新の順位に更新してください)")
            continue
        entries = []
        with f.open(encoding="utf-8-sig", newline="") as fp:
            for row in csv.DictReader(fp):
                row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
                rank, title = row.get("rank") or row.get("順位"), row.get("title") or row.get("作品名")
                if rank and rank.isdigit() and title:
                    entries.append({"rank": int(rank), "title": title})
        out.append({"id": f.stem, "label": conf.get("label", f.stem),
                    "weight": conf.get("weight", CONFIG["csv_default_weight"]),
                    "max_rank": conf.get("max_rank", max([e["rank"] for e in entries] or [1])),
                    "period": f"手動入力({updated:%Y-%m-%d}更新)", "entries": entries})
    return out


def gather_sources(now: datetime) -> list[dict]:
    results = []

    def run(src, fn):
        try:
            print(f"[info] 取得中: {src['label']}")
            r = {**{k: src[k] for k in ("id", "label", "weight", "max_rank")}, **fn()}
            r["entries"] = [e for e in r["entries"] if e.get("title") and 1 <= e["rank"] <= src["max_rank"]]
            if not r["entries"]:
                warn(f"{src['label']}: 作品を取得できませんでした(集計から除外)")
                return
            print(f"[info]   → {len(r['entries'])}作品 / {r.get('period')}")
            results.append(r)
        except Exception as e:
            warn(f"{src['label']} の取得に失敗しました(集計から除外): {e}")

    for key, fn in (("annict", fetch_annict), ("anilist", fetch_anilist)):
        if CONFIG[key]["enabled"]:
            run(CONFIG[key], lambda s=CONFIG[key], f=fn: f(s, now))
    for c in read_anime_csvs(now):
        run(c, lambda c=c: {k: c[k] for k in ("period", "entries")})
    return results

# ============================================================
# 2. 突き合わせ・総合ポイント
# ============================================================

INFO_KEYS = ("studio", "genres", "source", "score", "trending", "trailer", "episode", "watchers", "official",
             "hashtag", "romaji")


def title_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 4 and long_.startswith(short)


def merge_sources(sources: list[dict]) -> list[dict]:
    """MyAnimeListのIDがあればそれで、なければ正規化したタイトルで同じ作品をまとめる"""
    works: list[dict] = []
    for src in sorted(sources, key=lambda s: s["weight"], reverse=True):  # 表記は国内(重い)ソースを優先
        for e in src["entries"]:
            tk = norm_key(e["title"])
            rk = norm_key(e.get("romaji") or "")
            hit = None
            if e.get("mal"):
                hit = next((w for w in works if w.get("mal") == e["mal"]), None)
            if hit is None:
                hit = next((w for w in works if title_match(w["tk"], tk) or (rk and title_match(w.get("rk"), rk))),
                           None)
            if hit is None:
                hit = {"tk": tk, "rk": rk, "title": e["title"], "mal": e.get("mal"), "ranks": {}, "points": 0.0}
                works.append(hit)
            hit["mal"] = hit.get("mal") or e.get("mal")
            hit["rk"] = hit.get("rk") or rk
            for k in INFO_KEYS:
                if e.get(k) is not None and hit.get(k) is None:
                    hit[k] = e[k]
            if src["id"] in hit["ranks"]:
                continue
            hit["ranks"][src["id"]] = e["rank"]
            hit["points"] += src["weight"] * (src["max_rank"] + 1 - e["rank"]) / src["max_rank"]
    for w in works:
        w["key"] = f"mal:{w['mal']}" if w.get("mal") else f"t:{w['tk']}"
        w["points"] = round(w["points"], 3)
        w["artist"] = w.get("studio") or ""              # 動画カードの2行目(制作スタジオ)
        w["genre"] = "・".join((w.get("genres") or [])[:2]) or None
        w["tieup"] = None
    works.sort(key=lambda w: (w["points"], len(w["ranks"])), reverse=True)
    return works

# ============================================================
# 3. 公式PVの特定
# ============================================================

PV_HINTS = re.compile(r"(PV|予告|ティザー|ティーザー|Trailer|CM|本PV|ノンクレジット|OP|ED)", re.IGNORECASE)
PV_NG = re.compile(r"(切り抜き|反応|リアクション|reaction|考察|解説|まとめ|MAD|AMV|歌ってみた|弾いてみた|full)",
                   re.IGNORECASE)


def find_pv(work: dict, api_key: str | None) -> None:
    q = f"{work['title']} PV"
    work["url"] = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q)
    work["video_id"] = None
    if work.get("trailer"):  # AniListに登録された公式トレーラー
        work["video_id"] = work["trailer"]
        work["url"] = f"https://www.youtube.com/watch?v={work['trailer']}"
        if not api_key:
            return
        try:  # 非公開・削除されていないか確認
            v = yt_videos(api_key, [work["trailer"]])
            if v:
                work["views"] = int(v[0].get("statistics", {}).get("viewCount", 0) or 0)
                return
            work["video_id"] = None
            work["url"] = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q)
        except Exception:
            return
    if not api_key:
        return
    try:
        vids = yt_videos(api_key, yt_search_any(api_key, q))
    except Exception as e:
        warn(f"PV検索失敗 {q}: {e}")
        return
    best, best_score = None, 0
    for v in vids:
        title = v.get("snippet", {}).get("title", "")
        ch = v.get("snippet", {}).get("channelTitle", "")
        if PV_NG.search(title) or work["tk"][:6] not in norm_key(title):
            continue
        score = 2 + (2 if PV_HINTS.search(title) else 0)
        if re.search(r"(公式|official|アニメ|anime|channel|ch$)", ch, re.IGNORECASE):
            score += 1
        if score > best_score:
            best, best_score = v, score
    if best and best_score >= 4:
        work["video_id"] = best["id"]
        work["url"] = f"https://www.youtube.com/watch?v={best['id']}"
        work["views"] = int(best.get("statistics", {}).get("viewCount", 0) or 0)


def yt_search_any(api_key: str, q: str) -> list[str]:
    """音楽カテゴリに絞らずに検索(PVは「映画とアニメ」など別カテゴリのため)"""
    params = urllib.parse.urlencode({"part": "id", "q": q, "type": "video", "regionCode": "JP",
                                     "relevanceLanguage": "ja", "order": "relevance", "maxResults": 8,
                                     "key": api_key})
    data = base.http_get_json("https://www.googleapis.com/youtube/v3/search?" + params)
    return [it["id"]["videoId"] for it in data.get("items", []) if it.get("id", {}).get("videoId")]

# ============================================================
# 4. 一言分析とセリフ(Claude。使えなければデータから定型文)
# ============================================================

ANALYSIS_SYSTEM = """あなたはアニメ情報メディア「ANIME TOP10」の編集AIです。
今期放送中のアニメについて、各ランキングでの順位・視聴者数などの実データと、作品の基本情報から
掲載用の文章を作ってください。

厳守:
- ネタバレ禁止。物語の展開・結末・正体・死亡などに一切触れない
- 一言分析は与えられたデータに基づく切り口にする(例:「国内の視聴者数で首位、海外トレンドも上位」)
- 作品の評価を断定しない(「神作画」などの決めつけより、データで分かる人気の理由)
- 確認できないことは書かない
- 動画ではオリジナルキャラクターがセリフを話す。quick_line は熱血監督「カチ丸」の口調
  (「〜だッ!」「アクション!」)で10〜20文字、絵文字なし

出力はJSON配列のみ:
[{"key": "入力と同じ", "genre": "ジャンル(日本語で1〜2語)", "keywords": ["2〜4語"],
  "hitokoto": "15〜40文字の一言分析", "quick_line": "10〜20文字のセリフ"}]"""


def source_labels(ctx_labels: dict, w: dict) -> dict:
    return {ctx_labels[k]: f"{v}位" for k, v in w["ranks"].items()}


def fallback_text(w: dict, labels: dict) -> None:
    """Claudeが使えないときの、データだけで作る一言分析"""
    parts = []
    if "annict" in w["ranks"]:
        watch = f"{w['watchers']:,}人" if w.get("watchers") else ""
        parts.append(f"国内の視聴者数{w['ranks']['annict']}位" + (f"({watch})" if watch else ""))
    if "anilist" in w["ranks"]:
        parts.append(f"海外トレンド{w['ranks']['anilist']}位")
    for k, v in w["ranks"].items():
        if k not in ("annict", "anilist") and len(parts) < 3:
            parts.append(f"{labels[k]}{v}位")
    w["hitokoto"] = "、".join(parts[:2]) + ("。" if parts else "") + (f"原作は{w['source']}" if w.get("source") else "")
    w["hitokoto"] = w["hitokoto"].rstrip("。") or "複数のランキングで上位"
    w.setdefault("keywords", (w.get("genres") or [])[:3])
    w.setdefault("quick_line", "")


def analyze_top(top: list[dict], labels: dict) -> None:
    payload = [{"key": w["key"], "title": w["title"], "studio": w.get("studio"), "genres": w.get("genres"),
                "original_source": w.get("source"), "rankings": source_labels(labels, w),
                "annict_watchers": w.get("watchers"), "anilist_score": w.get("score"),
                "aired_episodes": w.get("episode")} for w in top]
    try:
        if not base.has_claude():
            raise RuntimeError("ANTHROPIC_API_KEY がありません")
        resp = claude_messages({"model": base.CONFIG["claude_model"], "max_tokens": 2500,
                                "system": ANALYSIS_SYSTEM,
                                "messages": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]})
        text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
        got = {a["key"]: a for a in parse_json_lenient(text, "[") if isinstance(a, dict) and a.get("key")}
    except (ClaudeUnavailable, Exception) as e:  # 残高切れでも止めずに定型文で続ける
        msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        warn(f"Claudeの一言分析を使えなかったため、データから定型文を作ります({msg})")
        got = {}
    for w in top:
        a = got.get(w["key"])
        if a:
            w.update({"genre": a.get("genre") or w.get("genre"), "keywords": a.get("keywords") or [],
                      "hitokoto": a.get("hitokoto") or "", "quick_line": a.get("quick_line") or ""})
        if not w.get("hitokoto"):
            fallback_text(w, labels)

# ============================================================
# 5. 投稿文
# ============================================================

def name(w: dict) -> str:
    return f"『{w['title']}』"


def short_credit(ctx: dict) -> str:
    return f"{ctx['n_sources']}つのランキング({'、'.join(ctx['labels'].values())})を独自集計"


def rank_label(i: int) -> str:
    return {0: "🥇第1位", 1: "🥈第2位", 2: "🥉第3位"}.get(i, f"{i + 1}位")


def podium(top):
    return [i for i in (2, 1, 0) if i < len(top)]


def endpoint(head="📺") -> list[str]:
    ch = base.channel_url()
    if not ch:
        return []
    out = [f"{head} 毎回のアニメランキング動画はYouTubeチャンネルで!", ch]
    if base.latest_playlist_url():
        out += ["🎬 今期TOP10の公式PVプレイリスト(毎回更新)", base.latest_playlist_url()]
    return out


def pv_block(top, head="🎬") -> list[str]:
    pl = playlist_url(top)
    if not pl:
        return []
    out = [f"{head} 1位→{len(top)}位の公式PVを連続再生", pl]
    if playlist_note(top):
        out.append(playlist_note(top))
    return out


DISCLAIMER = ["※作品の権利は各権利者に帰属します。本ランキングは公開データを参照した独自集計です。",
              "※作品の映像・画像・音声は使用していません。各作品は公式PV・配信サービスでお楽しみください。"]


def render_x(top, ctx) -> str:
    n = len(top)
    lines = [f"◤ 今期アニメ人気TOP{n} ◢ {ctx['date_s']}", "", "複数のランキングを独自集計!3位からカウントダウン🧵", "",
             CONFIG["hashtags"], "\n--- ↓2ツイート目以降(スレッドに続ける) ---\n"]
    for i in podium(top):
        w = top[i]
        lines += [f"{rank_label(i)} {name(w)} {move_tag(w)}".rstrip()]
        if w.get("studio"):
            lines.append(f"🎨 {w['studio']}" + (f" / {w['genre']}" if w.get("genre") else ""))
        lines += [f"💬 {w['hitokoto']}", w["url"], "\n---\n"]
    if top[3:]:
        lines += [f"続いて4位〜{n}位👇", ""]
        lines += [f"{i}位 {name(w)} {move_tag(w)}".rstrip() for i, w in enumerate(top[3:], start=4)]
    tail = pv_block(top) + ([""] if pv_block(top) else []) + endpoint()
    if tail:
        lines += ["\n--- 最後のツイート(スレッドの締め) ---\n", *tail, "", "推しアニメは何位でしたか?リプで教えて🙌"]
    return "\n".join(lines)


def render_threads(top, ctx) -> str:
    n = len(top)
    lines = [f"🎬 今期アニメ人気TOP{n}({ctx['date_s']})", "3位からカウントダウン!", ""]
    for i in podium(top):
        w = top[i]
        lines += [f"{rank_label(i)} {name(w)} {move_tag(w)}".rstrip(), f"　{w['hitokoto']}", f"　{w['url']}", ""]
    if top[3:]:
        lines.append(f"— 4位〜{n}位 —")
        lines += [f"{i}位 {name(w)} {move_tag(w)}".rstrip() for i, w in enumerate(top[3:], start=4)]
        lines.append("")
    for blk in (pv_block(top), endpoint()):
        if blk:
            lines += blk + [""]
    lines.append(f"※{short_credit(ctx)}")
    return "\n".join(lines)


def profile_section(top, platform) -> list[str]:
    ch, pl = base.channel_url(), playlist_url(top)
    where = ("プロフィール →「プロフィールを編集」→ リンクの「追加」" if platform == "tiktok"
             else "プロフィールを編集 →「リンク」(ストーリーズのリンクスタンプにも使えます)")
    if ch:
        return ["── プロフィールのリンク欄(最初に1回設定するだけ) ──",
                f"{where} に、アニメ用YouTubeチャンネルのURLを設定してください。", ch]
    if not pl:
        return []
    return ["── プロフィールのリンク欄に設定するURL(毎回差し替え) ──",
            "※ANIME_YOUTUBE_CHANNEL_URL を設定すると、チャンネルURLの固定設定に切り替わります",
            f"{where} に貼ってください。", pl]


def render_instagram(top, ctx) -> str:
    n, d = len(top), ctx["date_s"]
    out = ["■ Instagramカルーセル原稿", "", "── スライド1(表紙) ──", f"今期アニメ人気TOP{n}", d, CONFIG["brand"], ""]
    slide = 2
    for i in podium(top):
        w = top[i]
        out += [f"── スライド{slide}({rank_label(i)}) ──", f"{rank_label(i)} {move_tag(w)}".rstrip(), w["title"]]
        if w.get("studio"):
            out.append(f"制作: {w['studio']}")
        if w.get("genre"):
            out.append(f"ジャンル: {w['genre']}")
        out += [f"注目ポイント: {w['hitokoto']}", ""]
        slide += 1
    if top[3:]:
        out.append(f"── スライド{slide}(4位〜{n}位一覧) ──")
        out += [f"{i}位 {name(w)} {move_tag(w)}".rstrip() for i, w in enumerate(top[3:], start=4)]
        out.append("")
        slide += 1
    out += [f"── スライド{slide}(最終) ──", "続きはYouTubeチャンネルで!" if base.channel_url() else "公式PVはプロフィールから",
            "フォローして最新ランキングをチェック", "", "── キャプション ──", f"今期アニメ人気TOP{n}({d})",
            "3位からカウントダウンで発表!", ""]
    out += [f"{i + 1}位 {name(w)}" for i, w in enumerate(top)]
    out += ["", f"▶️ 1位→{n}位の公式PV連続再生は、プロフィールのリンクから", "", f"※{short_credit(ctx)}", "",
            CONFIG["hashtags"] + " #アニメ好きさんと繋がりたい"]
    sec = profile_section(top, "instagram")
    if sec:
        out += ["", "(Instagramはキャプション内のURLがタップできないため、リンクはプロフィールに置きます)", *sec]
    return "\n".join(out)


def render_tiktok(top, ctx) -> str:
    n, d = len(top), ctx["date_s"]
    out = ["■ TikTok投稿用", "", "動画は reel.mp4(縦型 9:16 / 約1分)をそのまま投稿してください。", "",
           "── 動画の構成 ──", "・オープニング: カチ丸・コン・ペン子が登場して番組スタート",
           *([f"・{n}位〜4位: テンポよく発表(キャラのひとことリアクション付き)"] if n > 3 else []),
           "・「ここからがクライマックスだッ!」→ 3位・2位: コンがデータで解説",
           "・「ゴクリ…」劇画顔のカットイン → 1位: 紙吹雪とファンファーレ", "・エンディング: YouTubeへ誘導", "",
           "── 音について ──", "動画には控えめな効果音(オリジナル合成音)だけが入っています。",
           "BGMはTikTokアプリの楽曲ライブラリから選んで重ねてください。",
           "作品の映像・音声・キービジュアルは権利上使わない構成にしています。", "",
           "── キャプション ──", f"今期アニメ人気TOP{n}({d})🎬 あなたの推しアニメは何位?コメントで教えて!", ""]
    out += [f"{i + 1}位 {name(w)}" for i, w in enumerate(top)]
    out += ["", f"🎬 1位から{n}位までの公式PVは、プロフィールのYouTubeから!", "", f"※{short_credit(ctx)}", "",
            CONFIG["tiktok_hashtags"]]
    if base.channel_url() or playlist_url(top):
        out += ["", "── 固定(ピン留め)コメント ──", "投稿したら自分でこのコメントを書き、長押し→「固定」してください。",
                "(コメント欄のURLもタップできないため、URLは書かずプロフィールへ誘導します)", "",
                f"📌 今期TOP{n}の公式PVをまとめて見るなら、プロフィールのYouTubeへ🎬", "あなたの推しは何位だった?👇", ""]
        out += profile_section(top, "tiktok")
    return "\n".join(out)


def render_note(top, ctx) -> str:
    n = len(top)
    lines = [f"# 【{ctx['date_s']}】今期アニメ人気TOP{n}|{CONFIG['brand']}", "", f"{CONFIG['tagline']}です。",
             "国内の視聴記録サービス・海外のトレンドなど複数のランキングをポイント化して合算しました。"
             "今回は3位からのカウントダウンで発表します。ネタバレはありません。", ""]
    for i in podium(top):
        w = top[i]
        lines += [f"## {rank_label(i)} {name(w)} {move_tag(w)}".rstrip(), ""]
        for label, key in (("制作", "studio"), ("ジャンル", "genre"), ("原作", "source")):
            if w.get(key):
                lines.append(f"- {label}: {w[key]}")
        lines += [f"- 集計: {len(w['ranks'])}/{ctx['n_sources']}ランキングに登場(総合 {w['points']}pt)",
                  "", f"**一言分析**: {w['hitokoto']}", "", f"▶️ [公式PVを見る]({w['url']})", ""]
    if top[3:]:
        lines += [f"## 4位〜{n}位", ""]
        for i, w in enumerate(top[3:], start=4):
            lines += [f"**{i}位 {name(w)}** {move_tag(w)} — {w['hitokoto']}", f"　▶️ [公式PVを見る]({w['url']})", ""]
    if playlist_url(top):
        lines += [f"## 🎬 1位から{n}位までの公式PVを連続で見る", "", f"▶️ [公式PV 連続再生(YouTube)]({playlist_url(top)})", ""]
    if base.channel_url():
        lines += ["## 📺 YouTubeチャンネル", "", "毎回のランキングは、キャラクターたちが盛り上げるカウントダウン動画でも公開しています。",
                  "", f"▶️ [{CONFIG['brand']} のYouTubeチャンネル]({base.channel_url()})", ""]
    lines += ["---", "", "### 集計方法", "", "以下のランキングを、重みを付けてポイント化し合算しました。", ""]
    lines += [f"- {s['label']}({s.get('period') or '期間不明'})" for s in ctx["sources"]]
    lines += ["", *DISCLAIMER, "※一言分析はデータに基づくAI生成(または定型文)です。"]
    return "\n".join(lines)


def youtube_chapters(top):
    try:
        import make_video
        make_video.set_profile("anime")
        return make_video.chapters(top)
    except Exception as e:
        warn(f"チャプターを計算できませんでした: {e}")
        return []


def render_youtube(top, ctx) -> str:
    n, d, first = len(top), ctx["date_s"], top[0]
    title = f"【今期アニメ】人気ランキングTOP{n}|1位は{name(first)}({d})【{CONFIG['brand']}】"
    if len(title) > 100:
        title = f"【今期アニメ】人気ランキングTOP{n}|1位は{name(first)}"[:100]
    pl, latest, sub = playlist_url(top), base.latest_playlist_url(), base.subscribe_url()
    desc = [f"{d} 版・今期アニメの人気ランキングTOP{n}!",
            f"{short_credit(ctx)}し、カチ丸・コン・ペン子の3人がカウントダウンで発表します(ネタバレなし)。", ""]
    if pl:
        desc += [f"▶ 1位→{n}位の公式PVを連続再生", pl] + ([playlist_note(top)] if playlist_note(top) else []) + [""]
    if latest:
        desc += ["🎬 今期TOP10 公式PVプレイリスト(毎回更新)", latest, ""]
    if sub:
        desc += ["📺 チャンネル登録はこちら", sub, ""]
    ch = youtube_chapters(top)
    if ch:
        desc += ["■ チャプター"] + [f"{fmt_ts(t)} {label}" for t, label in ch] + [""]
    desc += [f"■ 今回のTOP{n}(公式PV)"]
    for i, w in enumerate(top):
        desc.append(f"{i + 1}位 {name(w)} {move_tag(w)}".rstrip())
        if w.get("video_id"):
            desc.append(w["url"])
    desc += ["", "■ 集計方法", "以下のランキングを、重みを付けてポイント化し合算しました。"]
    desc += [f"・{s['label']}({s.get('period') or '期間不明'})" for s in ctx["sources"]]
    desc += ["", *DISCLAIMER, "※キャラクターのコメントはデータに基づくAI生成です。", "", CONFIG["youtube_hashtags"]]
    tags, total = [], 0
    for t in CONFIG["youtube_tags"] + [w["title"] for w in top] + [w.get("studio") or "" for w in top[:5]]:
        t = t.replace(",", " ").strip()
        if t and t not in tags and total + len(t) + 1 <= 480:
            tags.append(t)
            total += len(t) + 1
    out = ["■ YouTube 本編(youtube.mp4 / 16:9)", "", "── タイトル ──", title, "", "── 概要欄 ──", *desc, "",
           "── タグ(カンマ区切りでそのまま貼れます) ──", ", ".join(tags), "",
           "── サムネイル ──", "thumbnail.jpg(1280×720)を設定してください。", "",
           "── 固定コメント(投稿後に自分で書き込み、「固定」) ──",
           f"🎬 1位→{n}位の公式PVをまとめて見るならこちら👇", *([pl] if pl else []), "",
           "あなたの推しアニメは何位でしたか?コメントで教えてください!", "",
           "── 終了画面(最後の5秒) ──", "YouTube Studio の「終了画面」で「チャンネル登録」と「プレイリスト(今期TOP10 公式PV)」を配置してください。",
           "", "", "■ YouTube ショート(reel.mp4 / 9:16)", "", "── タイトル ──",
           f"今期アニメTOP{n}、1位はまさかの…!? #shorts #今期アニメ", "", "── 説明 ──",
           f"今期アニメの人気TOP{n}をキャラクターたちがカウントダウン!", "フル版と公式PVの連続再生はチャンネルから🎬", "",
           "※投稿画面の「関連動画」に本編を設定すると、ショートから本編へ飛べるリンクが付きます。", "", "",
           "■ アップロードの流れ",
           "1. アニメ用チャンネルの YouTube Studio で youtube.mp4 をアップロードし、タイトル・概要欄・タグを貼り付け、thumbnail.jpg を設定",
           "2. 終了画面を設定して公開 → 固定コメントを書き込んで固定",
           "3. reel.mp4 をショートとして投稿し、関連動画に本編を設定",
           "4. X・Threads・Instagram・TikTok・note の投稿で、YouTubeへ誘導", "",
           "※動画には作品の映像・音声・画像を入れていません(効果音のみ)。BGMを付ける場合は",
           "　YouTube Studio のオーディオライブラリの曲を使ってください。アニソンなど市販の楽曲は著作権の申し立て対象になります。"]
    return "\n".join(out)


def render_playlist(top, ctx) -> str:
    n, pl = len(top), playlist_url(top)
    lines = [f"■ {CONFIG['brand']} {ctx['date_s']} 1位〜{n}位 公式PVリンク集", ""]
    if pl:
        lines += [f"▶️ 1位→{n}位 公式PV連続再生", pl] + ([playlist_note(top)] if playlist_note(top) else [])
    else:
        lines.append("※公式PVが2本以上見つからなかったため、連続再生リンクは作れませんでした")
    lines += ["", "── 各作品 ──"] + [f"{i + 1}位 {name(w)}\n{w['url']}" for i, w in enumerate(top)]
    return "\n".join(lines)


def render_digest(top, ctx) -> str:
    lines = [f"📋 {CONFIG['brand']} {ctx['date_s']} 生成完了(TOP{len(top)})", "", "■ 集計に使ったランキング"]
    lines += [f"・{s['label']}: {len(s['entries'])}作品 / {s.get('period')} (重み{s['weight']})" for s in ctx["sources"]]
    lines += ["", f"■ TOP{len(top)}"]
    for i, w in enumerate(top):
        ranks = " / ".join(f"{ctx['labels'][k]} {v}位" for k, v in w["ranks"].items())
        lines += [f"{i + 1}位 {move_tag(w)} {name(w)} {w['points']}pt", f"　{ranks}",
                  f"　{w['url']}" + ("" if w.get("video_id") else "  ←公式PV未特定(検索リンク)")]
    if playlist_url(top):
        lines += ["", f"▶️ 公式PV連続再生(投稿前に確認): {playlist_url(top)}"]
    if base.LIVE["latest_playlist"]:
        lines += [f"🎬 固定プレイリストを更新しました: {base.LIVE['latest_playlist']}"]
    lines += ["", "SNS: x.txt / threads.txt / instagram.txt / tiktok.txt / note.md / playlist.txt",
              "YouTube: youtube.txt / youtube.mp4 / thumbnail.jpg", "SNS動画: reel.mp4(ショート兼用)/ feed.mp4"]
    return "\n".join(lines)

# ============================================================
# 6. デモデータ(架空の作品。実在の作品・数値ではありません)
# ============================================================

def _d(rank, title, studio, genres, source, watchers=None, trending=None):
    return {"rank": rank, "title": title, "studio": studio, "genres": genres, "source": source,
            "watchers": watchers, "trending": trending}


DEMO_SOURCES = [
    {"id": "annict", "label": "Annict 視聴者数", "weight": 3.0, "max_rank": 50, "period": "(デモ)2026年秋アニメ",
     "entries": [_d(1, "蒼穹のリフレイン", "スタジオ・ハルカゼ", ["SF", "ドラマ"], "オリジナル", 18200),
                 _d(2, "月夜のパン屋と七人の魔女", "アトリエ彩", ["ファンタジー", "日常"], "漫画", 16900),
                 _d(3, "放課後ドラゴン同好会", "ミナト動画", ["コメディ"], "漫画", 15400),
                 _d(4, "ネオン・サムライ2099", "鉄火スタジオ", ["アクション", "SF"], "Web小説", 13100),
                 _d(5, "恋はロスタイムに", "ひだまり工房", ["恋愛", "スポーツ"], "漫画", 11800),
                 _d(6, "星を編む図書館", "スタジオ・ハルカゼ", ["ファンタジー"], "ライトノベル", 10200),
                 _d(7, "ミッドナイト探偵局", "クロノ・ピクチャーズ", ["ミステリー"], "小説", 9800),
                 _d(8, "ひだまり農園ぐらし", "ひだまり工房", ["日常"], "漫画", 8700)]},
    {"id": "anilist", "label": "AniList トレンド", "weight": 2.0, "max_rank": 50, "period": "(デモ)放送中の作品",
     "entries": [_d(1, "ネオン・サムライ2099", "鉄火スタジオ", ["アクション", "SF"], "Web小説", trending=410),
                 _d(2, "蒼穹のリフレイン", "スタジオ・ハルカゼ", ["SF", "ドラマ"], "オリジナル", trending=388),
                 _d(3, "鋼鉄のプリマ", "ギア・アニメーション", ["ロボット"], "オリジナル", trending=301),
                 _d(4, "放課後ドラゴン同好会", "ミナト動画", ["コメディ"], "漫画", trending=280),
                 _d(5, "ゲーム開発部は眠らない", "ピクセル舎", ["日常", "コメディ"], "漫画", trending=232),
                 _d(6, "月夜のパン屋と七人の魔女", "アトリエ彩", ["ファンタジー", "日常"], "漫画", trending=201)]},
    {"id": "danime", "label": "dアニメストア 視聴ランキング", "weight": 2.5, "max_rank": 30, "period": "手動入力(デモ)",
     "entries": [_d(1, "月夜のパン屋と七人の魔女", None, None, None), _d(2, "蒼穹のリフレイン", None, None, None),
                 _d(3, "恋はロスタイムに", None, None, None), _d(4, "鋼鉄のプリマ", None, None, None),
                 _d(5, "ゲーム開発部は眠らない", None, None, None)]},
]
DEMO_TEXT = {
    "蒼穹のリフレイン": ("国内の視聴者数1位、配信と海外トレンドでも上位の全方位型", "3つのランキングで上位だッ!"),
    "月夜のパン屋と七人の魔女": ("配信ランキング1位、国内の注目度も2位と安定", "配信で首位!勢いがあるッ!"),
    "ネオン・サムライ2099": ("海外トレンド1位、国内でも4位と国内外で話題", "海外トレンド首位だッ!"),
    "放課後ドラゴン同好会": ("国内3位・海外4位、コメディ枠でトップの人気", "コメディ枠の大本命だッ!"),
    "恋はロスタイムに": ("配信ランキング3位、恋愛×スポーツで支持を集める", "配信で急上昇だッ!"),
    "鋼鉄のプリマ": ("オリジナルのロボット作品で海外トレンド3位", "ロボット枠の希望だッ!"),
    "ゲーム開発部は眠らない": ("配信と海外トレンドの両方で5位に食い込む", "じわじわ来てるッ!"),
    "星を編む図書館": ("国内の視聴者数で6位、ライトノベル原作のファンタジー", "国内で根強い人気だッ!"),
    "ミッドナイト探偵局": ("国内の視聴者数7位、ミステリー好きに刺さる1本", "謎解き枠の注目株だッ!"),
    "ひだまり農園ぐらし": ("国内8位、癒やし系の日常アニメとして定着", "癒やし枠の定番だッ!"),
}

# ============================================================
# メイン
# ============================================================

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="APIキーなしで架空データを使い出力を確認")
    ap.add_argument("--video", action="store_true", help="動画も生成(SNS用 reel/feed + YouTube用 youtube.mp4・サムネイル)")
    ap.add_argument("--update-playlist", action="store_true", help="アニメ用チャンネルの固定プレイリストを入れ替える")
    ap.add_argument("--upload-drive", action="store_true", help="Googleドライブ「ANIME TOP10/日付/」に保存")
    ap.add_argument("--youtube-login", action="store_true", help="(パソコンで1回だけ)アニメ用チャンネルのトークンを作る")
    args = ap.parse_args()
    apply_channel_settings()
    if args.youtube_login:
        base.google_login_local(["youtube"])
        return

    now = jst_now()
    today_s, date_s = now.strftime("%Y-%m-%d"), now.strftime("%Y/%m/%d")
    out_dir = OUT_DIR / today_s
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "sources").mkdir(parents=True)
    rankings: dict = load_json(RANKINGS_FILE, {})
    yt_key = os.environ.get("YOUTUBE_API_KEY")

    if args.demo:
        print("[info] デモモード: 架空の作品データで出力を生成します")
        sources = DEMO_SOURCES
    else:
        sources = gather_sources(now)
        if not yt_key:
            warn("YOUTUBE_API_KEY 未設定: 公式PVはAniListに登録されたものだけを使います")
    if not sources:
        sys.exit("どのランキングも取得できませんでした(ANNICT_TOKEN の設定を確認してください)")
    for s in sources:
        save_json(out_dir / "sources" / f"{s['id']}.json", s)

    merged = merge_sources(sources)
    top = merged[:CONFIG["top_n"]]
    labels = {s["id"]: s["label"] for s in sources}
    if args.demo:
        for i, w in enumerate(top):
            hito, ql = DEMO_TEXT.get(w["title"], ("複数のランキングで上位", ""))
            w.update({"hitokoto": hito, "quick_line": ql, "keywords": w.get("genres") or [],
                      "video_id": f"demoPV{i + 1}", "url": f"https://www.youtube.com/watch?v=demoPV{i + 1}"})
        rankings = {"2026-11-30": [merged[k]["key"] for k in (1, 0, 3, 2, 6, 5)]}
    else:
        print("[info] 公式PVを特定中...")
        for w in top:
            find_pv(w, yt_key)
        print("[info] 一言分析を作成中...")
        analyze_top(top, labels)
    attach_movement(top, rankings, today_s)

    if args.update_playlist:
        if args.demo:
            print("[info] デモモードのため、YouTubeプレイリストは更新しません")
        else:
            try:
                base.LIVE["latest_playlist"] = base.update_youtube_playlist(
                    top, date_s, playlist_env="ANIME_YOUTUBE_PLAYLIST_ID",
                    desc=(f"{date_s} 更新。複数のランキングを独自集計した今期アニメの人気TOP{len(top)}を、"
                          "1位から順番に公式PVで連続再生できます。毎回のランキング発表に合わせて中身を入れ替えています。"))
            except Exception as e:
                warn(f"YouTubeプレイリストの更新に失敗しました: {e}")

    ctx = {"date_s": date_s, "labels": labels, "n_sources": len(sources), "sources": sources}
    files = {"x.txt": render_x(top, ctx), "threads.txt": render_threads(top, ctx),
             "instagram.txt": render_instagram(top, ctx), "tiktok.txt": render_tiktok(top, ctx),
             "note.md": render_note(top, ctx), "youtube.txt": render_youtube(top, ctx),
             "playlist.txt": render_playlist(top, ctx), "digest.txt": render_digest(top, ctx)}
    for fname, text in files.items():
        (out_dir / fname).write_text(text, encoding="utf-8")
    save_json(out_dir / "ranking.json", [{k: v for k, v in w.items() if k not in ("tk", "rk")} for w in top])
    save_json(out_dir / "meta.json", {"show": "anime", "date_s": date_s, "brand": CONFIG["brand"],
                                      "n_sources": len(sources), "credit": f"※{short_credit(ctx)}",
                                      "has_playlist": bool(playlist_url(top)), "channel_url": base.channel_url()})
    print(f"[info] 出力: {out_dir}")

    if args.video:
        print("[info] 動画を生成中...")
        from make_video import make_videos
        make_videos(out_dir)

    if not args.demo:
        rankings[today_s] = [w["key"] for w in top]
        cutoff = (now - timedelta(days=183)).strftime("%Y-%m-%d")
        save_json(RANKINGS_FILE, {d: v for d, v in rankings.items() if d >= cutoff})

    base.copy_to_sync_dir(out_dir, today_s)
    if args.upload_drive:
        try:
            base.upload_with_drive_api(out_dir, today_s)
        except Exception as e:
            warn(f"Googleドライブへのアップロードに失敗: {e}")
    print("[info] " + base.usage_line())
    with (out_dir / "digest.txt").open("a", encoding="utf-8") as f:
        f.write("\n\n" + base.usage_line())
    base.notify_discord(files["digest.txt"] + "\n\n" + base.usage_line())
    print("\n" + files["digest.txt"] + "\n\n" + base.usage_line())


if __name__ == "__main__":
    main()
