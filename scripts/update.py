"""Daily/periodic update: pull new posts from the Telegram channel, work out which titles they
mention, add titles typed on the site, then rebuild the catalog.

Runs on GitHub Actions (see .github/workflows/update.yml) and also works locally.
Steps:
  1. new channel posts  -> lines in data/manual_titles.txt
  2. retry unrecognised posts (video, carousel, or failed AI text/photo posts)
  3. titles typed on the site for unrecognised posts (Supabase) -> lines too
  4. build_draft.py + enrich.py -> site/data/catalog.json
"""
import asyncio, base64, datetime, json, os, re, shutil, ssl, subprocess, sys, tempfile, time, urllib.request, urllib.parse, urllib.error
from pathlib import Path
from env import load_env, ROOT

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

env = load_env()
DATA = ROOT / "data"
SOURCES = DATA / "sources.json"
MANUAL = DATA / "manual_titles.txt"
CHANNEL_ID = 2117114565
GEMINI_MODELS = [env["GEMINI_MODEL"]] if env.get("GEMINI_MODEL") else []

try:
    import certifi
    SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL = ssl.create_default_context()


def http_json(url, data=None, headers=None, method=None, timeout=60):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "RecommendationsBot/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw else None


# ---------- video compression helper ----------

VIDEO_LIMIT = 14_500_000     # Gemini inline limit (~20 MB base64 -> ~14.5 MB raw)
TG_RAW_VIDEO_LIMIT = 60_000_000  # download up to 60 MB if ffmpeg can compress it


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def compress_video_bytes(data: bytes) -> bytes | None:
    """Return video bytes under VIDEO_LIMIT, compressing with ffmpeg if needed, or None."""
    if not data:
        return None
    if len(data) <= VIDEO_LIMIT:
        return data
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "in.mp4"
    out = tmp / "out.mp4"
    try:
        src.write_bytes(data)
        presets = [
            ("scale='min(480,iw)':-2", "12", "30", "48k"),
            ("scale='min(360,iw)':-2", "8", "34", "32k"),
            ("scale='min(320,iw)':-2", "5", "38", "24k"),
        ]
        for vf, fps, crf, ab in presets:
            cmd = [
                ffmpeg, "-y", "-i", str(src),
                "-vf", f"{vf},fps={fps}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
                "-c:a", "aac", "-b:a", ab, "-ac", "1",
                "-movflags", "+faststart",
                str(out),
            ]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if res.returncode == 0 and out.exists() and out.stat().st_size <= VIDEO_LIMIT:
                print(f"    видео сжато {len(data) / 1e6:.1f} → {out.stat().st_size / 1e6:.1f} МБ")
                return out.read_bytes()
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 1. reading the channel ----------

async def fetch_posts(last_id, ids=None):
    """Return new posts (or the given post ids), albums merged: text, links, author, images/video bytes, comments."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import PeerChannel

    client = TelegramClient(StringSession(env["TELEGRAM_SESSION"]), int(env["TELEGRAM_API_ID"]), env["TELEGRAM_API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Telegram-сессия недействительна: запусти scripts/telegram_login.py заново")
    channel = await client.get_entity(PeerChannel(CHANNEL_ID))

    raw_limit = TG_RAW_VIDEO_LIMIT if find_ffmpeg() else VIDEO_LIMIT
    groups = {}

    if ids:
        fetched = await client.get_messages(channel, ids=ids)
        expanded = []
        seen_ids = set()
        for m in fetched:
            if not m or m.id in seen_ids:
                continue
            if m.grouped_id:
                near = await client.get_messages(channel, ids=list(range(max(1, m.id - 10), m.id + 11)))
                for x in near:
                    if x and x.grouped_id == m.grouped_id and x.id not in seen_ids:
                        seen_ids.add(x.id)
                        expanded.append(x)
            else:
                seen_ids.add(m.id)
                expanded.append(m)

        async def _aiter(xs):
            for x in xs:
                yield x
        messages = _aiter(expanded)
    else:
        messages = client.iter_messages(channel, min_id=last_id, reverse=True)

    async for m in messages:
        key = m.grouped_id or m.id
        g = groups.setdefault(key, {
            "id": m.id, "all_ids": [], "date": m.date.date().isoformat(), "text": "", "links": [],
            "from": None, "image": None, "images": [], "video": None, "video_too_big": False,
            "comments": [],
        })
        g["all_ids"].append(m.id)
        if m.id < g["id"]:
            g["id"] = m.id
        if g["video"] is None and (m.video or m.gif):
            size = getattr(m.file, "size", 0) or 0
            if size <= raw_limit:
                try:
                    raw = await client.download_media(m, bytes)
                    compressed = compress_video_bytes(raw)
                    if compressed:
                        g["video"] = compressed
                    elif raw:
                        g["video_too_big"] = True
                except Exception:
                    pass
            else:
                g["video_too_big"] = True
        if m.message:
            g["text"] = (g["text"] + "\n" + m.message).strip() if g["text"] else m.message
        for ent, txt in (m.get_entities_text() or []):
            url = getattr(ent, "url", None) or (txt if txt.startswith("http") else None)
            if url and url not in g["links"]:
                g["links"].append(url)
        if len(g["images"]) < 10 and (m.photo or (m.video and g["video"] is None) or m.document):
            try:
                img = await client.download_media(m, bytes, thumb=-1 if not m.photo else None)
                if img:
                    g["images"].append(img)
                    if g["image"] is None:
                        g["image"] = img
            except Exception:
                pass
        if m.fwd_from and not g["from"]:
            try:
                chat = await m.forward.get_chat()
                g["from"] = getattr(chat, "title", None)
            except Exception:
                g["from"] = m.fwd_from.from_name
            # names are often in the comments under the original post (e.g. ШишКИНО)
            post_id = m.fwd_from.channel_post
            if post_id and m.forward and m.forward.chat_id:
                try:
                    async for c in client.iter_messages(m.forward.chat_id, reply_to=post_id, limit=30):
                        if c.message:
                            g["comments"].append(c.message[:300])
                except Exception:
                    pass  # source channel has no comments or they are closed
    await client.disconnect()
    return list(groups.values())


def instagram_author(url):
    """Reel/post author from the public page preview, e.g. 'kinop_es'."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        page = urllib.request.urlopen(req, timeout=20, context=SSL).read().decode("utf-8", "replace")
        m = re.search(r'og:description" content="[^"]*? - ([\w.]+) on ', page) or re.search(r'og:title" content="([\w.]+) on Instagram', page)
        return m.group(1) if m else None
    except Exception:
        return None


# ---------- 2. working out titles ----------

PROMPT = """Ты помогаешь вести каталог рекомендаций фильмов, сериалов и аниме.
Ниже пост из Telegram-канала (текст, ссылки, иногда картинки/видео и комментарии под оригинальным постом).
Определи, какие тайтлы в нём рекомендуют или обсуждают. Новости о наградах и цифровых релизах тоже считаются: добавь упомянутый тайтл.
Если пост вообще не про кино — верни пустой список.

Ответь строго JSON:
{"titles": [{"title_ru": "...", "title_orig": "официальное английское или оригинальное название", "year": 2024,
             "type": "F|S|A|C|D", "confidence": "+|?", "note": "опционально: например '2 сезон'"}]}
Правила:
- type: F фильм, S сериал, A аниме, C мультфильм/мультсериал, D документальное.
- confidence: "+" если уверен, "?" если угадываешь. year — целое число или null, если не уверен.
- НЕ дописывай год в скобках внутрь title_ru или title_orig (год пиши только в поле year).
- Для аниме и сериалов в title_orig пиши официальное английское название для поиска на TMDB (например "Kaiju No. 8", "Heavenly Delusion"), БЕЗ приписок "2nd Season", "Season 2", "Part 2" — номер сезона укажи в поле note.

Пост от: <<AUTHOR>>
Текст:
<<TEXT>>

Ссылки: <<LINKS>>
Комментарии под оригинальным постом:
<<COMMENTS>>"""


def pick_models(force=False):
    """Ordered list of Flash models available to the key (full Flash newest->oldest, then Lite as fallback)."""
    global GEMINI_MODELS
    if GEMINI_MODELS and not force:
        return GEMINI_MODELS
    try:
        res = http_json(f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key={env['GEMINI_KEY']}")
        names = [m["name"].replace("models/", "") for m in res.get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        flash = [n for n in names if "flash" in n and not re.search(r"preview|exp|image|tts|live|audio|thinking", n)]
        ver = lambda n: float((re.search(r"gemini-(\d+(?:\.\d+)?)", n) or [0, 0])[1])
        flash.sort(key=lambda n: ("lite" in n, -ver(n)))
        GEMINI_MODELS = flash[:4]
    except Exception:
        GEMINI_MODELS = []
    if not GEMINI_MODELS:
        GEMINI_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest"]
    print(f"  модели Gemini: {', '.join(GEMINI_MODELS)}")
    return GEMINI_MODELS


def ask_gemini(post):
    prompt = (PROMPT.replace("<<AUTHOR>>", post["from"] or "автор канала")
              .replace("<<TEXT>>", post["text"] or "(без текста)")
              .replace("<<LINKS>>", ", ".join(post["links"]) or "нет")
              .replace("<<COMMENTS>>", "\n".join(post["comments"][:20]) or "нет"))
    parts = [{"text": prompt}]
    has_video = bool(post.get("video"))
    if has_video:
        parts[0]["text"] += "\n\nК посту приложено видео: посмотри его целиком и послушай звук — названия часто звучат голосом или показаны на экране."
        parts.append({"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(post["video"]).decode()}})
    elif post.get("images"):
        if len(post["images"]) > 1:
            parts[0]["text"] += "\n\nК посту приложено несколько картинок — прочитай названия на каждой (постеры, подписи, списки)."
        parts += [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(img).decode()}} for img in post["images"][:10]]
    elif post.get("image"):
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(post["image"]).decode()}})

    body = {"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}}
    timeout = 150 if has_video else 60
    models = list(pick_models())
    last_err = None

    for model in models:
        for attempt in range(2):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={env['GEMINI_KEY']}"
            try:
                res = http_json(url, body, timeout=timeout)
                text = res["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text).get("titles", [])
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (429, 500, 503):
                    if attempt == 0:
                        wait = min(int(e.headers.get("Retry-After") or 0) or 8, 20)
                        print(f"    {model} занят ({e.code}), жду {wait} с")
                        time.sleep(wait)
                        continue
                    print(f"    {model} недоступен ({e.code}), пробую запасную модель")
                    if model in GEMINI_MODELS:
                        GEMINI_MODELS.append(GEMINI_MODELS.pop(GEMINI_MODELS.index(model)))
                    break
                if e.code in (400, 404):
                    print(f"    {model} вернул {e.code}, пропускаю")
                    if model in GEMINI_MODELS:
                        GEMINI_MODELS.remove(model)
                    break
                raise
            except (TimeoutError, urllib.error.URLError) as e:
                last_err = e
                if attempt == 0:
                    print(f"    {model} не ответил вовремя, пробую ещё раз")
                    time.sleep(5)
                    continue
                print(f"    {model} снова таймаут, пробую запасную модель")
                if model in GEMINI_MODELS:
                    GEMINI_MODELS.append(GEMINI_MODELS.pop(GEMINI_MODELS.index(model)))
                break
    raise last_err or RuntimeError("Ни одна модель Gemini не ответила")


VIDEO_NOISE = r"official|officiel|trailer|teaser|clip|promo|season|сезон|официальн|трейлер|тизер|русский|дубляж|netflix|prime video|apple tv|hbo|max|disney|hulu|crunchyroll|4k|hd"

def clean_video_title(title):
    """'The Rings of Power - Season 3 Official Trailer | Prime Video' -> 'The Rings of Power'"""
    parts = [x.strip() for x in re.split(r"\s+[|—–-]\s+|\s*\|\s*", title) if x.strip()]
    name = parts[0] if parts else title
    if re.match(r"(official|trailer|teaser|трейлер|тизер)\b", name, flags=re.I) and len(parts) > 1:
        name = parts[1]
    name = re.sub(r"\s*[\(\[][^\)\]]*(" + VIDEO_NOISE + r")[^\)\]]*[\)\]]", "", name, flags=re.I)
    name = re.sub(r"\s*(season|сезон)\s*\d+.*$", "", name, flags=re.I)
    name = re.sub(r"\s*(official\s+)?(trailer|teaser|трейлер|тизер).*$", "", name, flags=re.I)
    return name.strip(" -–—:|") or title

def youtube_title(url):
    try:
        res = http_json("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe=""))
        return clean_video_title(res["title"])
    except Exception:
        return None

def guess_without_ai(post):
    """Simple rules for when there is no Gemini key."""
    out = []
    for link in post["links"]:
        m = re.search(r"kinopoisk\.ru/(?:film|series)/(\d+)", link)
        if m:
            out.append({"title_ru": "", "title_orig": f"kp:{m.group(1)}", "year": None, "type": "?", "confidence": "+"})
        elif "youtu" in link:
            t = youtube_title(link)
            if t:
                out.append({"title_ru": t, "title_orig": t, "year": None, "type": "?", "confidence": "?"})
    text = re.sub(r"https?://\S+", "", post["text"] or "").strip()
    lines = [l.strip(" •-—\t") for l in text.splitlines() if l.strip()]
    if lines and len(text) <= 120 and all(len(l) <= 50 and not l.startswith("#") for l in lines):
        out += [{"title_ru": l, "title_orig": l, "year": None, "type": "?", "confidence": "?"} for l in lines]
    return out

def candidates(post):
    """Names in «quotes» — shown as hints next to an unrecognised post."""
    names = re.findall(r"«([^»]{2,60})»", post["text"] or "")
    return list(dict.fromkeys(names))[:5]

def strip_year_suffix(name):
    """'Karōshi (2027)' -> ('Karōshi', 2027)"""
    s = str(name or "").replace("|", "/").replace("\n", " ").strip()
    m = re.search(r"\s*\(((?:19|20)\d{2})\)\s*$", s)
    if m:
        return s[:m.start()].strip(), int(m.group(1))
    return s, None

def to_line(src, t, note=""):
    ru, y1 = strip_year_suffix(t.get("title_ru"))
    orig, y2 = strip_year_suffix(t.get("title_orig"))
    year = t.get("year") if isinstance(t.get("year"), int) else (y1 or y2 or "")
    typ = t.get("type") if t.get("type") in ("F", "S", "A", "C", "D") else "?"
    conf = "+" if t.get("confidence") == "+" else "?"
    extra = str(t.get("note") or "").replace("|", "/").replace("\n", " ").strip()
    full_note = "; ".join(filter(None, [extra, str(note or "").replace("|", "/").replace("\n", " ").strip()]))
    return f"{src}|{ru}|{orig}|{year}|{typ}|{conf}|{full_note}"


# ---------- 3. titles typed on the site ----------

def supabase(path, method="GET", data=None):
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        return None
    headers = {"apikey": key, "Prefer": "return=minimal"}
    if not key.startswith("sb_"):  # legacy service_role JWT also goes in Authorization
        headers["Authorization"] = f"Bearer {key}"
    return http_json(f"{url}/rest/v1/{path}", data, method=method, headers=headers)

def parse_typed(text):
    """What a person typed on the site -> (title_ru, title_orig, year, extra note).
    Understands an exact pick '[tmdb=movie/603]' and pasted TMDB / Kinopoisk / IMDb links."""
    text = text.strip()
    m = re.search(r"\[tmdb=(movie|tv)/(\d+)\]", text) or re.search(r"themoviedb\.org/(movie|tv)/(\d+)", text)
    if m:
        name, year = split_title(re.sub(r"\[tmdb=[^\]]+\]|https?://\S+", "", text))
        name = name or f"tmdb {m.group(1)}/{m.group(2)}"  # real title comes from TMDB later
        return name, name, year, f"tmdb={m.group(1)}/{m.group(2)}"
    m = re.search(r"kinopoisk\.ru/(?:film|series)/(\d+)", text)
    if m:
        return "", f"kp:{m.group(1)}", "", ""
    m = re.search(r"imdb\.com/title/(tt\d+)", text) or re.fullmatch(r"(tt\d+)", text)
    if m:
        return m.group(1), m.group(1), "", f"imdb={m.group(1)}"
    name, year = split_title(text)
    return name, name, year, ""

def split_title(title):
    """'Куб 1997' -> ('Куб', 1997)"""
    title = title.strip()
    m = re.search(r"\b(19|20)\d{2}\b", title)
    if not m:
        return title, ""
    return re.sub(r"\(?\b(19|20)\d{2}\b\)?", "", title).strip(" ,.-"), int(m.group(0))

def apply_fix(item_id, title):
    """A card was matched wrongly: rewrite the manual lines that produced it."""
    catalog = json.loads((ROOT / "site" / "data" / "catalog.json").read_text(encoding="utf-8"))
    item = next((i for i in catalog["items"] if i["id"] == item_id), None)
    if not item:
        return 0
    srcs = {x["src"] for x in item["sources"] if x.get("src")}
    drafts = {tuple(d) for d in item.get("draft", [])}
    ru, orig, year, extra = parse_typed(title)
    note = "исправлено на сайте" + (f"; {extra}" if extra else "")
    lines, changed = MANUAL.read_text(encoding="utf-8").splitlines(), 0
    for i, line in enumerate(lines):
        parts = line.split("|")
        if len(parts) >= 7 and parts[0] in srcs and (parts[1], parts[2]) in drafts:
            lines[i] = f"{parts[0]}|{ru}|{orig}|{year}|{parts[4]}|+|{note}"
            changed += 1
    MANUAL.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changed

def site_titles():
    rows = supabase("manual_titles?processed=eq.false&select=id,src,title") or []
    lines = []
    for r in rows:
        if r["src"].startswith("fix:"):
            n = apply_fix(r["src"][4:], r["title"])
            print(f"  исправление {r['src']} → «{r['title']}»: строк {n}")
            continue
        if r["title"].strip() == "!skip":
            lines.append(f"{r['src']}|!skip|||||убрано на сайте: не про кино")
            continue
        ru, orig, year, extra = parse_typed(r["title"])
        lines.append(f"{r['src']}|{ru}|{orig}|{year}|?|+|вписано на сайте" + (f"; {extra}" if extra else ""))
    if rows:
        ids = ",".join(str(r["id"]) for r in rows)
        supabase(f"manual_titles?id=in.({ids})", "PATCH", {"processed": True})
    return lines


SUGG_DATES = {}

def added_on_site():
    """Titles added with «В список» (from «Может понравиться» or AI picks) become full catalog cards."""
    rows = supabase("suggestions?status=eq.added&select=id,data,created_at") or []
    have = MANUAL.read_text(encoding="utf-8")
    lines = []
    for r in rows:
        src = f"sugg:{r['id']}"
        if src + "|" in have:
            continue
        d = r.get("data") or {}
        title = str(d.get("title") or "").replace("|", "/")
        media, tid = r["id"].split("-", 1)
        SUGG_DATES[r["id"]] = (r.get("created_at") or "")[:10]
        why = "; ".join(d.get("because") or []).replace("|", "/")
        lines.append(f"{src}|{title}|{title}|{d.get('year') or ''}|?|+|tmdb={media}/{tid}; добавлено на сайте{': ' + why if why else ''}")
    return lines


# ---------- 4. second chance for unrecognised posts ----------

RETRY_PER_RUN = 15

def download_video(url):
    """Reel / YouTube video via yt-dlp -> (bytes|None, fail_reason|None)."""
    try:
        import yt_dlp
    except ImportError:
        return None, "без видео"
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "v.mp4"
    ffmpeg = find_ffmpeg()
    opts = {
        "format": "b[ext=mp4][filesize<14M]/b[ext=mp4]/bv*[height<=720][ext=mp4]+ba[ext=m4a]/b",
        "outtmpl": str(path),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "merge_output_format": "mp4",
    }
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            y.download([url])
        if not path.exists():
            return None, "без видео"
        raw = path.read_bytes()
        data = compress_video_bytes(raw)
        if not data:
            return None, "большое"
        return data, None
    except Exception as e:
        msg = str(e)
        print(f"    не удалось скачать видео: {msg[:120]}")
        if "isn't available to everyone" in msg:
            return None, "недоступно"
        if "instagram.com" in url and any(k in msg.lower() for k in ("login", "cookies", "rate-limit", "empty media", "403", "429")):
            return None, "ig_blocked"
        return None, "без видео"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def download_carousel(url, limit=10):
    """All photos of an Instagram carousel post (yt-dlp can list them without logging in)."""
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "ignore_no_formats_error": True}) as y:
            info = y.extract_info(url, download=False)
    except Exception as e:
        print(f"    не удалось получить карусель: {str(e)[:100]}")
        return []
    images = []
    for entry in (info.get("entries") or [info])[:limit]:
        thumbs = entry.get("thumbnails") or []
        link = thumbs[-1]["url"] if thumbs else entry.get("thumbnail")
        if not link:
            continue
        try:
            req = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0"})
            images.append(urllib.request.urlopen(req, timeout=30, context=SSL).read())
        except Exception:
            pass
    return images

def replace_unknown(src, new_lines):
    lines = MANUAL.read_text(encoding="utf-8").splitlines()
    out, done = [], False
    for line in lines:
        if line.startswith(src + "|!unknown|"):
            if not done:
                out += new_lines
                done = True
            continue
        out.append(line)
    if not done:
        out += new_lines
    MANUAL.write_text("\n".join(out) + "\n", encoding="utf-8")

def retry_unknown(sources):
    """Unrecognised posts get another look — with video, carousel, or full text+photos if AI failed earlier."""
    if not env.get("GEMINI_KEY"):
        return
    catalog_path = ROOT / "site" / "data" / "catalog.json"
    if not catalog_path.exists():
        return
    tried = sources.setdefault("video_tried", {})
    todo = [u for u in json.loads(catalog_path.read_text(encoding="utf-8")).get("unknown", [])
            if u["src"] not in tried and u["src"].split(":")[0] in ("tg", "ig")][:RETRY_PER_RUN]
    if not todo:
        return
    print(f"Повторный разбор: {len(todo)}")
    tg_ids = [int(u["src"].split(":")[1]) for u in todo if u["src"].startswith("tg:")]
    tg_posts = {}
    if tg_ids and env.get("TELEGRAM_SESSION"):
        for p in asyncio.run(fetch_posts(0, ids=tg_ids)):
            for pid in p.get("all_ids", [p["id"]]):
                tg_posts[pid] = p

    for u in todo:
        kind, num = u["src"].split(":")
        fail_reason = None
        if kind == "tg":
            post = tg_posts.get(int(num))
            if not post:
                tried[u["src"]] = "нет поста"; continue
            if not post.get("video"):
                link = next((l for l in post["links"] if re.search(r"instagram\.com/(reel|p)/|youtu", l)), None)
                if link:
                    post["video"], fail_reason = download_video(link)
                    if not post["video"] and "instagram.com/p/" in link:
                        post["images"] = download_carousel(link) or post.get("images") or []
                elif post.get("video_too_big"):
                    fail_reason = "большое"
        else:
            meta = sources["instagram"][int(num)]
            vid, fail_reason = download_video(u["url"])
            post = {"id": num, "text": meta.get("caption", ""), "links": [u["url"]],
                    "from": "@" + meta["author"] if meta.get("author") else None,
                    "image": None, "images": [], "comments": [], "video": vid}
            if not post["video"] and "instagram.com/p/" in u["url"]:
                post["images"] = download_carousel(u["url"])

        # Decide whether we actually have anything meaningful to show Gemini
        has_media = bool(post.get("video") or post.get("images") or post.get("image"))
        plain_text = re.sub(r"https?://\S+", "", post.get("text") or "").strip()
        has_text = bool(plain_text or post.get("comments"))
        if not has_media and not has_text:
            tried[u["src"]] = fail_reason or "без видео"
            print(f"  {u['src']}: {tried[u['src']]}")
            continue
        if kind == "ig" and not has_media:
            tried[u["src"]] = fail_reason or "без видео"
            print(f"  {u['src']}: {tried[u['src']]}")
            continue

        try:
            time.sleep(4)
            titles = [t for t in ask_gemini(post) if t.get("title_ru") or t.get("title_orig")]
        except Exception as e:
            print(f"  {u['src']}: ИИ не ответил ({str(e)[:100]})")
            continue  # not marked as tried — next run will try again
        tried[u["src"]] = datetime.date.today().isoformat()
        if titles:
            tag = "из видео" if post.get("video") else "из карусели" if len(post.get("images") or []) > 1 else ""
            replace_unknown(u["src"], [to_line(u["src"], t, tag) for t in titles])
            print(f"  {u['src']}: " + ", ".join(t.get("title_ru") or t.get("title_orig") for t in titles))
        else:
            print(f"  {u['src']}: названий не нашлось")


# ---------- main ----------

def main():
    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    new_lines = []

    if env.get("TELEGRAM_SESSION"):
        posts = asyncio.run(fetch_posts(sources["last_tg_id"]))
        print(f"Новых постов в канале: {len(posts)}")
        for p in posts:
            if not p["from"]:
                ig = next((l for l in p["links"] if "instagram.com/" in l), None)
                author = instagram_author(ig) if ig else None
                if author:
                    p["from"] = "@" + author
            sources["telegram"][str(p["id"])] = {"date": p["date"], "from": p["from"]}
            # If the post is just a link to an IG reel / YouTube video, try downloading it right away
            ext_link = next((l for l in p["links"] if re.search(r"instagram\.com/(reel|p)/|youtu", l)), None)
            if env.get("GEMINI_KEY") and not p.get("video") and not p.get("images") and ext_link:
                vid, _ = download_video(ext_link)
                if vid:
                    p["video"] = vid
                elif "instagram.com/p/" in ext_link:
                    p["images"] = download_carousel(ext_link)
            ai_ok = True
            try:
                if env.get("GEMINI_KEY") and p is not posts[0]:
                    time.sleep(4)
                titles = ask_gemini(p) if env.get("GEMINI_KEY") else guess_without_ai(p)
            except Exception as e:
                ai_ok = False
                print(f"  пост {p['id']}: ИИ не ответил ({e}), пробую простые правила")
                titles = guess_without_ai(p)
            src = f"tg:{p['id']}"
            if titles:
                new_lines += [to_line(src, t) for t in titles]
                print(f"  {src}: " + ", ".join(t.get("title_ru") or t.get("title_orig") or "?" for t in titles))
            else:
                # Avoid re-running Gemini 4h later if AI already saw the full post (no missing video)
                fully_seen = ai_ok and bool(env.get("GEMINI_KEY")) and not p.get("video_too_big") and (
                    not ext_link or bool(p.get("video")) or len(p.get("images") or []) > 1
                )
                if fully_seen:
                    sources.setdefault("video_tried", {})[src] = datetime.date.today().isoformat()
                snippet = re.sub(r"\s+", " ", p["text"] or "")[:80] or "пост без текста"
                hints = candidates(p)
                if hints:
                    snippet += " — возможно: " + ", ".join(f"«{h}»" for h in hints)
                new_lines.append(f"{src}|!unknown|||||{snippet.replace('|', '/')}")
                print(f"  {src}: не распознан" + (" (повторим на следующем запуске)" if not fully_seen else ""))
        if posts:
            sources["last_tg_id"] = max(max(p.get("all_ids", [p["id"]])) for p in posts)
    else:
        print("TELEGRAM_SESSION не задан — канал не читаю")

    retry_unknown(sources)

    typed = site_titles() + added_on_site()
    if typed:
        print(f"Названий, вписанных на сайте: {len(typed)}")
    new_lines += typed

    if new_lines:
        with MANUAL.open("a", encoding="utf-8") as f:
            f.write(f"\n# автообновление {datetime.date.today().isoformat()}\n" + "\n".join(new_lines) + "\n")
    sources.setdefault("sugg", {}).update({k: {"date": v} for k, v in SUGG_DATES.items()})
    SOURCES.write_text(json.dumps(sources, ensure_ascii=False, indent=0), encoding="utf-8")

    import build_draft  # noqa: F401  (runs on import)
    import enrich
    enrich.main()

if __name__ == "__main__":
    main()
