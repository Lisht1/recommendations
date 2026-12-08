"""Merge the manual title list with post metadata, drop duplicates, write draft files."""
import json, re
from pathlib import Path

root = Path(__file__).resolve().parent.parent
data = root / "data"
CHANNEL_ID = 2117114565
TYPES = {"F": "Фильм", "S": "Сериал", "A": "Аниме", "C": "Мультфильм", "D": "Документальное", "?": "?"}

# minimal post metadata (date, author) — safe to publish, unlike the raw exports
sources = json.loads((data / "sources.json").read_text(encoding="utf-8"))
tg = sources["telegram"]
ig = sources["instagram"]

def source_info(src):
    kind, num = src.split(":", 1)
    if kind == "sugg":
        return {"src": src, "date": sources.get("sugg", {}).get(num, {}).get("date"),
                "url": f"https://www.themoviedb.org/{num.replace('-', '/', 1)}",
                "from": "Добавлено на сайте"}
    if kind == "tg":
        post = tg.get(num, {})
        return {"src": src, "date": post.get("date"), "url": f"https://t.me/c/{CHANNEL_ID}/{num}",
                "from": post.get("from") or "Свои посты", "via": "Telegram"}
    item = ig[int(num)]
    if item.get("author"):
        return {"src": src, "date": None, "url": item["url"], "from": "@" + item["author"], "via": "Instagram"}
    return {"src": src, "date": None, "url": item["url"], "from": "Instagram: " + item["collection"]}

def tmdb_override(note):
    for part in (x.strip() for x in note.split(";")):
        if part.startswith("tmdb="):
            return part.split("=", 1)[1]
    return None

def types_conflict(t1, t2):
    if "?" in (t1, t2) or "" in (t1, t2) or t1 == t2:
        return False
    # Animation categories ("A"/"C") can occasionally overlap in manual tags, others are distinct works
    if {t1, t2} == {"A", "C"}:
        return False
    return True

titles, unknown, skipped = {}, [], []
for line in (data / "manual_titles.txt").read_text(encoding="utf-8").splitlines():
    if not line.strip() or line.startswith("#"):
        continue
    src, ru, orig, year, typ, conf, note = (line.split("|") + [""] * 7)[:7]
    info = source_info(src)
    if ru == "!skip":
        skipped.append({**info, "note": note}); continue
    if ru == "!unknown":
        unknown.append({**info, "note": note}); continue
    base_key = orig.lower().strip() or ru.lower().strip()
    base_key = re.sub(r"[^\w:]+", " ", base_key).strip()
    yr = int(year) if year.isdigit() else None
    ov = tmdb_override(note)
    key = base_key
    idx = 1
    while key in titles:
        ex = titles[key]
        ex_ov = tmdb_override("; ".join(ex["notes"]))
        ov_conflict = (ov == "none") != (ex_ov == "none") or (ov and ex_ov and ov != ex_ov)
        film_year_conflict = (typ == "F" and ex["_raw_type"] == "F" and yr and ex["year"] and abs(yr - ex["year"]) > 2)
        if ov_conflict or types_conflict(typ, ex["_raw_type"]) or film_year_conflict:
            idx += 1
            key = f"{base_key}#{idx}"
        else:
            break
    if key not in titles:
        titles[key] = {"title_ru": ru, "title_orig": orig, "year": yr,
                       "type": TYPES.get(typ, typ), "_raw_type": typ,
                       "confidence": "high" if conf == "+" else "check",
                       "kp_id": orig[3:] if orig.startswith("kp:") else None,
                       "notes": [], "sources": []}
    t = titles[key]
    if not t["year"] and yr:
        t["year"] = yr
    if t["type"] == "?" and typ != "?":
        t["type"] = TYPES.get(typ, typ)
        t["_raw_type"] = typ
    for n in filter(None, (x.strip() for x in note.split(";"))):
        if n not in t["notes"]:
            t["notes"].append(n)
    if conf != "+":
        t["confidence"] = "check"
    if info["url"] not in [s["url"] for s in t["sources"]]:
        t["sources"].append(info)

items = list(titles.values())
for t in items:
    t.pop("_raw_type", None)
# a post that later got a title (typed on the site) is no longer "unknown"
known = {s["src"] for t in items for s in t["sources"]} | {s["src"] for s in skipped}
REASONS = {"недоступно": "Ролик закрыт или удалён в Instagram — открой и впиши название сам",
           "ig_blocked": "Instagram не отдал видео серверу — разбери скриптом дома (analyze_reels.py) или впиши название сам",
           "большое": "Видео слишком большое даже после сжатия — открой и впиши название сам",
           "без видео": "Видео недоступно — открой и впиши название сам",
           "нет поста": "Пост не найден в канале"}
tried = sources.get("video_tried", {})
for u in unknown:
    t = tried.get(u["src"])
    u["reason"] = REASONS.get(t) or ("ИИ посмотрел пост, но названий не нашёл" if t else "Ждёт разбора ИИ — разберётся на ближайшем обновлении")
unknown = [u for u in unknown if u["src"] not in known]
(data / "draft.json").write_text(json.dumps({"titles": items, "unknown": unknown, "skipped": skipped},
                                            ensure_ascii=False, indent=1), encoding="utf-8")

def row(t):
    name = t["title_ru"] or "—"
    if t["title_orig"] and t["title_orig"] != t["title_ru"] and not t["kp_id"]:
        name += f" / {t['title_orig']}"
    if t["year"]:
        name += f" ({t['year']})"
    links = ", ".join(f"[{s['src']}]({s['url']})" for s in t["sources"])
    note = "; ".join(t["notes"])
    return f"| {name} | {links} | {note} |"

md = ["# Черновой список рекомендаций", "",
      f"Найдено **{len(items)}** уникальных названий, из них проверить: "
      f"**{sum(1 for t in items if t['confidence']=='check' and not t['kp_id'])}**, "
      f"ссылок на Кинопоиск без названия: **{sum(1 for t in items if t['kp_id'])}**. "
      f"Не распознано постов: **{len(unknown)}**, пропущено (не про кино): **{len(skipped)}**.", "",
      "Как поправить: напиши в чат номер источника и правильное название, например `tg:89 — Куб (1997)`.", ""]

check = [t for t in items if t["confidence"] == "check" and not t["kp_id"]]
md += ["## Проверить (название угадано)", "", "| Название | Источник | Заметка |", "|---|---|---|"]
md += [row(t) for t in check] + [""]

for typ in ["Фильм", "Сериал", "Аниме", "Мультфильм", "Документальное"]:
    group = sorted([t for t in items if t["type"] == typ and t not in check and not t["kp_id"]],
                   key=lambda t: t["title_ru"].lower())
    md += [f"## {typ} ({len(group)})", "", "| Название | Источник | Заметка |", "|---|---|---|"]
    md += [row(t) for t in group] + [""]

md += ["## Ссылки на Кинопоиск (названия подтянутся автоматически)", ""]
md += [f"- [kp {t['kp_id']}](https://www.kinopoisk.ru/film/{t['kp_id']}/) — {t['sources'][0]['src']}" for t in items if t["kp_id"]] + [""]

md += ["## Неразобранное", "", "Если помнишь, что там, напиши название.", ""]
md += [f"- [{u['src']}]({u['url']}) {u['note']}" for u in unknown] + [""]
(data / "draft.md").write_text("\n".join(md), encoding="utf-8")

print(len(items), "unique titles;", len(check), "to check;",
      sum(1 for t in items if t["kp_id"]), "kp links;", len(unknown), "unknown;", len(skipped), "skipped")
print("dupes merged:", sum(len(t["sources"]) - 1 for t in items))
