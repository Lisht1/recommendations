"""Watch unrecognised videos & Instagram reels with Gemini (video + sound) and pull out the titles.

Runs on your computer: downloads each reel or Telegram video (Instagram works fine from home),
compresses it with ffmpeg if >14 MB, puts it into a temporary private Supabase bucket, and the
cloud function shows it to Gemini (which is not reachable from Belarus directly).
The video is deleted right after.

Usage:
  python scripts/analyze_reels.py                 # all unrecognised ig: and tg: posts with video/links
  python scripts/analyze_reels.py ig:46 tg:156    # only these
Then: python scripts/build_draft.py && python scripts/enrich.py
"""
import asyncio, base64, datetime, json, re, shutil, ssl, subprocess, sys, time, urllib.request, urllib.error
from pathlib import Path
from env import load_env, ROOT

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

env = load_env()
try:
    import certifi
    SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL = ssl.create_default_context()

URL = env["SUPABASE_URL"].rstrip("/")
KEY = env["SUPABASE_SERVICE_KEY"].strip()
ADMIN = env.get("ADMIN_KEY", "").strip()
DATA = ROOT / "data"
MANUAL = DATA / "manual_titles.txt"
SOURCES_PATH = DATA / "sources.json"
TMP = DATA / "cache" / "reels"
BUCKET = "reels"
CHANNEL_ID = 2117114565
VIDEO_LIMIT = 14_500_000  # Supabase Edge Function / Gemini inline limit (~15 MB)


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def compress_video(path: Path) -> Path:
    """Compress video to fit under VIDEO_LIMIT while keeping text readable and speech clear."""
    if path.stat().st_size <= VIDEO_LIMIT:
        return path
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(f"видео {path.stat().st_size // 1_000_000} МБ — слишком большое (нет ffmpeg для сжатия)")
    out = path.with_name(path.stem + "_small.mp4")
    presets = [
        ("scale='min(480,iw)':-2", "12", "30", "48k"),
        ("scale='min(360,iw)':-2", "8", "34", "32k"),
        ("scale='min(320,iw)':-2", "5", "38", "24k"),
    ]
    for vf, fps, crf, ab in presets:
        cmd = [
            ffmpeg, "-y", "-i", str(path),
            "-vf", f"{vf},fps={fps}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
            "-c:a", "aac", "-b:a", ab, "-ac", "1",
            "-movflags", "+faststart",
            str(out),
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if res.returncode == 0 and out.exists() and out.stat().st_size <= VIDEO_LIMIT:
            print(f"    сжато {path.stat().st_size / 1e6:.1f} → {out.stat().st_size / 1e6:.1f} МБ")
            path.unlink(missing_ok=True)
            return out
    size_mb = (out.stat().st_size if out.exists() else path.stat().st_size) / 1e6
    out.unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    raise RuntimeError(f"даже после сжатия видео {size_mb:.1f} МБ — слишком большое")


def request(url, data=None, method=None, headers=None, timeout=60, raw=False):
    body = data if isinstance(data, (bytes, type(None))) else json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method=method, headers={
        "apikey": KEY, "Authorization": f"Bearer {KEY}",
        **({} if raw else {"Content-Type": "application/json"}), **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
            text = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(text) if text.strip().startswith(("{", "[")) else text)
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(text)
        except ValueError:
            return e.code, text


def download_url(url, name):
    import yt_dlp
    TMP.mkdir(parents=True, exist_ok=True)
    out = TMP / f"{name}.mp4"
    ffmpeg = find_ffmpeg()
    opts = {
        "format": "b[ext=mp4][filesize<14M]/b[ext=mp4]/bv*[height<=720][ext=mp4]+ba[ext=m4a]/b",
        "outtmpl": str(out),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "overwrites": True,
        "merge_output_format": "mp4",
    }
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    with yt_dlp.YoutubeDL(opts) as y:
        y.download([url])
    return out


async def fetch_tg_post(post_id: int, name: str):
    """Fetch a Telegram post (video, text, links, comments) for local analysis."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import PeerChannel

    client = TelegramClient(
        StringSession(env["TELEGRAM_SESSION"]),
        int(env["TELEGRAM_API_ID"]),
        env["TELEGRAM_API_HASH"],
    )
    await client.connect()
    try:
        channel = await client.get_entity(PeerChannel(CHANNEL_ID))
        m = await client.get_messages(channel, ids=post_id)
        if not m:
            return None
        links = []
        for ent, txt in (m.get_entities_text() or []):
            u = getattr(ent, "url", None) or (txt if txt.startswith("http") else None)
            if u:
                links.append(u)
        video_path = None
        if m.video or m.gif:
            TMP.mkdir(parents=True, exist_ok=True)
            video_path = TMP / f"{name}.mp4"
            await client.download_media(m, str(video_path))
        frm = None
        comments = []
        if m.fwd_from:
            try:
                chat = await m.forward.get_chat()
                frm = getattr(chat, "title", None)
            except Exception:
                frm = m.fwd_from.from_name
            orig_id = m.fwd_from.channel_post
            if orig_id and m.forward and m.forward.chat_id:
                try:
                    async for c in client.iter_messages(m.forward.chat_id, reply_to=orig_id, limit=20):
                        if c.message:
                            comments.append(c.message[:300])
                except Exception:
                    pass
        return {
            "text": m.message or "",
            "links": links,
            "from": frm or "",
            "comments": comments,
            "video_path": video_path,
        }
    finally:
        await client.disconnect()


def analyse_carousel(url, caption, author):
    """Photo carousel: send all pictures to the cloud function in one request."""
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "ignore_no_formats_error": True}) as y:
        info = y.extract_info(url, download=False)
    images = []
    for entry in (info.get("entries") or [info])[:10]:
        thumbs = entry.get("thumbnails") or []
        link = thumbs[-1]["url"] if thumbs else entry.get("thumbnail")
        if link:
            req = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0"})
            images.append(base64.b64encode(urllib.request.urlopen(req, timeout=30, context=SSL).read()).decode())
    if not images:
        raise RuntimeError("в посте нет ни видео, ни картинок")
    st, res = request(f"{URL}/functions/v1/recommend", {"images": images, "caption": caption, "author": author},
                      "POST", {"x-admin-key": ADMIN}, timeout=300)
    if st >= 300:
        raise RuntimeError(res.get("error") if isinstance(res, dict) else res)
    return res["result"]


def send_video_file(path: Path, name: str, caption: str, author: str):
    path = compress_video(path)
    st, res = request(f"{URL}/storage/v1/object/{BUCKET}/{name}.mp4", path.read_bytes(), "POST",
                      {"Content-Type": "video/mp4", "x-upsert": "true"}, raw=True, timeout=180)
    path.unlink(missing_ok=True)
    if st >= 300:
        raise RuntimeError(f"не загрузилось в хранилище: {st} {res}")
    try:
        st, signed = request(f"{URL}/storage/v1/object/sign/{BUCKET}/{name}.mp4", {"expiresIn": 600}, "POST")
        video_url = f"{URL}/storage/v1{signed['signedURL']}"
        for attempt in range(3):
            st, res = request(f"{URL}/functions/v1/recommend", {"video_url": video_url, "caption": caption, "author": author},
                              "POST", {"x-admin-key": ADMIN}, timeout=300)
            if st < 300:
                return res["result"]
            err = res.get("error") if isinstance(res, dict) else str(res)
            if attempt < 2 and (st in (429, 502, 503, 504) or "перегружен" in str(err) or "503" in str(err)):
                wait = 15 * (attempt + 1)
                print(f"    Gemini занят, жду {wait} с...")
                time.sleep(wait)
                continue
            raise RuntimeError(err)
    finally:
        request(f"{URL}/storage/v1/object/{BUCKET}/{name}.mp4", method="DELETE")


def analyse(src, url, caption, author):
    name = src.replace(":", "_")
    if src.startswith("tg:"):
        post = asyncio.run(fetch_tg_post(int(src.split(":")[1]), name))
        if not post:
            raise RuntimeError("пост не найден в канале")
        full_caption = post["text"]
        if post["comments"]:
            full_caption += "\n\nКомментарии:\n" + "\n".join(post["comments"][:10])
        full_author = post["from"] or author
        if post["video_path"] and post["video_path"].exists():
            return send_video_file(post["video_path"], name, full_caption[:3000], full_author)
        link = next((l for l in post["links"] if re.search(r"instagram\.com/(reel|p)/|youtu", l)), None)
        if not link:
            raise RuntimeError("в посте нет видео и поддерживаемых ссылок")
        url = link
        caption = full_caption[:2000]
        author = full_author

    try:
        path = download_url(url, name)
    except Exception as e:
        if "No video formats" in str(e) and "/p/" in url:
            return analyse_carousel(url, caption, author)
        raise
    return send_video_file(path, name, caption, author)


def strip_year_suffix(name):
    s = str(name or "").replace("|", "/").replace("\n", " ").strip()
    m = re.search(r"\s*\(((?:19|20)\d{2})\)\s*$", s)
    if m:
        return s[:m.start()].strip(), int(m.group(1))
    return s, None


def to_line(src, t, note):
    ru, y1 = strip_year_suffix(t.get("title_ru"))
    orig, y2 = strip_year_suffix(t.get("title_orig"))
    year = t.get("year") if isinstance(t.get("year"), int) else (y1 or y2 or "")
    typ = t.get("type") if t.get("type") in ("F", "S", "A", "C", "D") else "?"
    conf = "+" if t.get("confidence") == "+" else "?"
    extra = str(t.get("note") or "").replace("|", "/").replace("\n", " ").strip()
    full_note = "; ".join(filter(None, [extra, str(note or "").replace("|", "/").replace("\n", " ").strip()]))
    return f"{src}|{ru}|{orig}|{year}|{typ}|{conf}|{full_note}"


def main():
    if not ADMIN:
        sys.exit("Нет ADMIN_KEY в .env — сначала запусти scripts/deploy_function.py")
    request(f"{URL}/storage/v1/bucket", {"id": BUCKET, "name": BUCKET, "public": False}, "POST")  # 409 если уже есть

    sources_all = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    ig_sources = sources_all["instagram"]
    tried = sources_all.setdefault("video_tried", {})
    captions_file = DATA / "instagram_items.json"
    captions = json.loads(captions_file.read_text(encoding="utf-8")) if captions_file.exists() else []
    catalog = json.loads((ROOT / "site/data/catalog.json").read_text(encoding="utf-8"))
    wanted = set(sys.argv[1:])
    todo = [u for u in catalog["unknown"] if (not wanted or u["src"] in wanted)]
    print(f"Постов к разбору: {len(todo)} (ffmpeg: {'да' if find_ffmpeg() else 'нет'})")

    found_total = 0
    for n, u in enumerate(todo, 1):
        src = u["src"]
        if src.startswith("ig:"):
            i = int(src.split(":")[1])
            caption = captions[i]["caption"][:2000] if i < len(captions) else ""
            author = ig_sources[i].get("author", "")
        else:
            caption = u.get("note", "")
            author = u.get("from", "")
        try:
            result = analyse(src, u["url"], caption, author)
        except Exception as e:
            err = str(e).splitlines()[0]
            print(f"[{n}/{len(todo)}] {src}: ✗ {err[:140]}")
            if "exceeded your current quota" in err.lower():
                print("Дневная квота Gemini закончилась — останавливаюсь, попробуй позже.")
                break
            if "isn't available to everyone" in err or "empty media response" in err:
                tried[src] = "недоступно"
            continue
        titles = [t for t in result.get("titles", []) if t.get("title_ru") or t.get("title_orig")]
        summary = re.sub(r"\s+", " ", result.get("summary", "")).strip()[:150]
        lines = MANUAL.read_text(encoding="utf-8").splitlines()
        new = ([to_line(src, t, f"из видео: {summary}") for t in titles] if titles
               else [f"{src}|!unknown|||||в ролике: {summary or 'названий не нашлось'}".replace("\n", " ")])
        out, replaced = [], False
        for line in lines:
            if line.startswith(src + "|!unknown|"):
                if not replaced:
                    out += new
                    replaced = True
                continue
            out.append(line)
        if not replaced:
            out += new
        MANUAL.write_text("\n".join(out) + "\n", encoding="utf-8")
        tried[src] = datetime.date.today().isoformat()
        SOURCES_PATH.write_text(json.dumps(sources_all, ensure_ascii=False, indent=0), encoding="utf-8")
        found_total += len(titles)
        names = ", ".join(t.get("title_ru") or t.get("title_orig") for t in titles) or "—"
        print(f"[{n}/{len(todo)}] {src} ({summary[:60]}): {names}")
        time.sleep(5)
    SOURCES_PATH.write_text(json.dumps(sources_all, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"\nГотово: найдено названий — {found_total}. Дальше: python scripts/build_draft.py && python scripts/enrich.py")


if __name__ == "__main__":
    main()
