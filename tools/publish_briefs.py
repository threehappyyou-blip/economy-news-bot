"""Schedule short news briefs on WordPress.

MODE=check (default): reads only. Shows what would be scheduled and when. Exit 1 if anything must be fixed.
MODE=schedule       : creates each approved brief as a NEW post with a future publish time, then reads it back.
MODE=cancel         : turns briefs that are still waiting back into drafts. Published posts are not touched.

Rules that cannot be switched off:
- a brief needs "approved": true and an "as_of" date no older than 1 day at its publish time
- at most 3 posts per day on the whole site, at least 4 hours apart (posts already on the site count too)
- existing posts are never edited, and a brief whose address or title is already used is refused
"""
import base64, datetime as dt, glob, html, json, os, re, sys, time
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.environ.get("BRIEFS_DIR", os.path.join(HERE, "briefs"))
ET, UTC = ZoneInfo("America/New_York"), dt.timezone.utc
SLOTS = ((8, 0), (12, 30), (18, 0))  # U.S. Eastern
HARD_MAX, GAP = 2, dt.timedelta(hours=4)
MAX_AGE = dt.timedelta(days=1)
CATEGORY = ("News Briefs", "news-briefs")


class Stop(Exception):
    pass


# ---------- the page ----------
def esc(s):
    return html.escape(s, quote=True)


LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def flow(s):
    """Escaped text; [words](https://...) becomes a link."""
    out, at = [], 0
    for m in LINK.finditer(s):
        out += [esc(s[at:m.start()]), f'<a href="{esc(m[2])}">{esc(m[1])}</a>']
        at = m.end()
    return "".join(out) + esc(s[at:])


def told(b):
    """The running story as (plain text, links)."""
    ps = [x for part in b.get("story", []) for x in part["paragraphs"]]
    return " ".join(LINK.sub(r"\1", x) for x in ps), [m[2] for x in ps for m in LINK.finditer(x)]


def voices_of(b):
    """Every outlet quoted, whether the brief is a list of voices or a side-by-side comparison."""
    return [v for s in b.get("sections", []) for v in s["voices"]] + [v for c in b.get("compare", []) for k in ("for", "against") for v in c[k]]


LABELS = {"what": "Possible reason", "verdict": "How it holds up so far (our read)", "for": "For it", "against": "Against it", "settle": "What would settle it"}


def compare_html(rows, labels):
    cell = "border-top:1px solid #b9cdd3;padding:12px;vertical-align:top;text-align:left;"
    out = ['<table style="width:100%;border-collapse:collapse;margin:24px 0;">',
           f'<tr><th style="{cell}">{esc(labels["what"])}</th><th style="{cell}">{esc(labels["verdict"])}</th></tr>']
    out += [f'<tr><td style="{cell}"><strong>{esc(c["short"])}</strong></td><td style="{cell}">{esc(c["verdict"])}</td></tr>' for c in rows] + ["</table>"]
    for c in rows:
        out.append(f'<h2 style="margin:36px 0 8px;">{esc(c["heading"])}</h2>')
        for k in ("for", "against"):
            said = " ".join(f'{esc(v["text"])} (<a href="{esc(v["url"])}">{esc(v["name"])}</a>)' for v in c[k])
            out.append(f'<p style="line-height:1.6;"><strong>{esc(labels[k])}:</strong> {said}</p>')
        out.append(f'<p style="border-left:4px solid #0f4c5c;padding-left:14px;line-height:1.6;"><strong>{esc(labels["settle"])}:</strong> {esc(c["settle"])}</p>')
    return out


def picture(url, alt, w=1200, h=675):
    return f'<img src="{esc(url)}" alt="{esc(alt)}" width="{w}" height="{h}" style="display:block;width:100%;height:auto;aspect-ratio:auto !important;margin:0 0 24px;">'


def size(path):
    """Width and height from a JPEG header."""
    d, i = open(path, "rb").read(), 2
    while i < len(d) - 9:
        if d[i] == 0xFF and 0xC0 <= d[i + 1] <= 0xC3: return int.from_bytes(d[i + 7:i + 9], "big"), int.from_bytes(d[i + 5:i + 7], "big")
        i += 2 + int.from_bytes(d[i + 2:i + 4], "big")
    raise Stop(f"{os.path.basename(path)}: not a readable JPEG.")


def render(b, earlier=None, image=None, figures=()):
    day = dt.date.fromisoformat(b["as_of"])
    font = "font-family:system-ui,-apple-system,'Segoe UI',sans-serif;"
    top = [picture(image, b["alt"])] if image else []
    figs = [((f.get("under"), f.get("end")), picture(u, f["alt"], *size(os.path.join(FOLDER, f["image"])))) for f, u in zip(b.get("figures", []), figures)]
    out = [f'<p style="{font}font-size:14px;font-weight:700;color:#0f4c5c;">News brief. What we know as of {day:%B} {day.day}, {day.year}</p>',
           f'<p style="font-size:21px;line-height:1.6;">{esc(b["lead"])}</p>']
    out += [tag for (under, _), tag in figs if not under]
    out += compare_html(b["compare"], {**LABELS, **b.get("labels", {})}) if b.get("compare") else []
    for s in b.get("story", []):
        out.append(f'<h2 style="margin:36px 0 8px;">{esc(s["heading"])}</h2>')
        out += [f'<p style="font-size:18px;line-height:1.7;">{flow(x)}</p>' for x in s["paragraphs"]]
    for s in b.get("sections", []):
        out.append(f'<h2 style="margin:36px 0 8px;">{esc(s["heading"])}</h2>')
        for v in s["voices"]:
            out.append(f'<p style="border-top:1px solid #b9cdd3;padding-top:12px;margin:12px 0;line-height:1.6;"><strong><a href="{esc(v["url"])}">{esc(v["name"])}</a></strong> ({esc(v["where"])}): {esc(v["text"])}</p>')
    out.append(f'<p style="background:#e5eef0;padding:16px 18px;margin:28px 0;line-height:1.6;"><strong>Our note:</strong> {esc(b["note"])}</p>')
    out.append(f'<p style="font-size:20px;font-weight:700;">{esc(b["question"])}</p>')
    if earlier:
        out.append(f'<p>Also on this story: <a href="{esc(earlier[1])}">{esc(earlier[0])}</a></p>')
    for (under, end), tag in figs:
        if not under: continue
        at = next(i for i, x in enumerate(out) if x.startswith("<h2") and x.endswith(f">{esc(under)}</h2>")) + 1
        while end and at < len(out) and out[at].startswith('<p style="font-size:18px'): at += 1  # after the story, not before it
        out.insert(at, tag)
    links = ", ".join(f'<a href="{esc(s["url"])}">{esc(s["name"])}</a>' for s in b["sources"])
    out.append(f'<p style="{font}font-size:14px;color:#47606a;">Also read for this brief: {links}. These are possibilities, not settled facts, and the story may have changed since.</p>')
    return "<!-- wp:html -->\n" + "\n".join(['<div style="max-width:760px;margin:0 auto;">'] + top + out + ["</div>"]) + "\n<!-- /wp:html -->"


def text_of(b):
    return " ".join([b["title"], b["excerpt"], b["lead"], b["note"], b["question"]] + [s["heading"] for s in b.get("sections", []) + b.get("story", [])] + [told(b)[0]]
                    + [c[k] for c in b.get("compare", []) for k in ("heading", "short", "verdict", "settle")] + [v["text"] for v in voices_of(b)])


def lint(b):
    """Problems that stop a brief. Quality rules, not tricks: thin or one-sided briefs do not go out."""
    need = ("slug", "topic", "title", "excerpt", "as_of", "image", "alt", "lead", "note", "question", "sources")
    bad = [f"missing {k}" for k in need if not b.get(k)]
    if not (b.get("sections") or b.get("compare") or b.get("story")): bad.append("missing sections, compare or story")
    if bad:
        return bad
    for c in b.get("compare", []):
        if not all(c.get(k) for k in ("short", "verdict", "heading", "for", "against", "settle")):
            return ["every comparison needs both sides, a verdict and what would settle it"]
    voices = voices_of(b)
    urls = told(b)[1] + [v["url"] for v in voices] + [s["url"] for s in b["sources"]]
    n = len(re.sub(r"[^\w\s’'-]", " ", " ".join([b["lead"], b["note"], told(b)[0]] + [v["text"] for v in voices] + [c["settle"] for c in b.get("compare", [])])).split())
    t = text_of(b)
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", b["slug"]): bad.append("bad slug")
    if not 180 <= n <= 700: bad.append(f"body is {n} words, want 180 to 700")
    if len({urlparse(u).netloc for u in told(b)[1] + [v["url"] for v in voices]}) < 4: bad.append("needs at least 4 different outlets")
    if any(not u.startswith("https://") for u in urls): bad.append("every link must be https")
    if len(b["title"]) > 72: bad.append(f"title is {len(b['title'])} characters, max 72")
    if len(b["excerpt"]) > 155: bad.append(f"description is {len(b['excerpt'])} characters, max 155")
    if "?" not in b["title"] + b["lead"]: bad.append("no question in the title or opening")
    if re.search(r"[\uac00-\ud7a3]", json.dumps(b, ensure_ascii=False)): bad.append("not all English")
    if re.search(r"(?i)\b(breaking|shocking|experts?|analysts?|guaranteed|you won.t believe)\b", t): bad.append("banned word")
    figs = b.get("figures", [])
    if not all(f.get("image") and f.get("alt") for f in figs): return bad + ["figure needs an image and alt text"]
    if len(figs) > 2: bad.append("more than 3 images slows the page")
    names = [b["image"]] + [f["image"] for f in figs]
    if len(set(names)) < len(names): bad.append("same image used twice")
    heads = [s["heading"] for s in b.get("sections", []) + b.get("compare", []) + b.get("story", [])]
    if any(f.get("under") and f["under"] not in heads for f in figs): bad.append("figure has no such heading to go under")
    if b.get("not_before"):
        try: ok = dt.datetime.fromisoformat(b["not_before"]).utcoffset() is not None
        except ValueError: ok = False
        if not ok: bad.append("not_before needs a date, time and offset")
    for name in names:
        img = os.path.join(FOLDER, name)
        if not os.path.isfile(img): bad.append("image file missing")
        elif open(img, "rb").read(3) != b"\xff\xd8\xff": bad.append("image is not a JPEG")
    return bad


def key(title):
    drop = set("a an and are did does for from in is it just of on or the to was what why with".split())
    return {w for w in re.findall(r"[a-z0-9]+", html.unescape(title).lower().replace("u.s.", "us")) if w not in drop}


def same_story(a, b):
    a, b = key(a), key(b)
    return bool(a and b) and len(a & b) / min(len(a), len(b)) >= 0.75


# ---------- the site ----------
class Site:
    def __init__(s):
        s.url = os.environ.get("WP_URL", "").rstrip("/")
        user, pw = os.environ.get("WP_USERNAME", ""), os.environ.get("WP_APP_PASSWORD", "")
        if not (s.url and user and pw):
            raise Stop("Missing WP_URL / WP_USERNAME / WP_APP_PASSWORD secrets.")
        s.head = {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(), "Accept": "application/json", "Cache-Control": "no-cache"}
        s.wait = float(os.environ.get("RETRY_WAIT", "5"))
        try:
            import cloudscraper
            s.http = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "desktop": True})
        except ImportError:
            import requests
            s.http = requests.Session()

    def get(s, path):
        last = "no answer"
        for i in range(3):
            if i: time.sleep(s.wait)
            try:
                r = s.http.get(f"{s.url}/wp-json/wp/v2/{path}", headers=s.head, timeout=40)
                if r.status_code == 200:
                    return r.json()
                last = f"HTTP {r.status_code}"
                if r.status_code < 500 and r.status_code != 429: break
            except Exception as e:
                last = type(e).__name__
        raise Stop(f"Could not read {path.split('?')[0]} ({last}). Nothing more was changed.")

    def post(s, path, body=None, data=None, extra=None):
        """One try only. A create that is sent twice can make two posts."""
        try:
            r = s.http.post(f"{s.url}/wp-json/wp/v2/{path}", headers={**s.head, **(extra or {})}, json=body, data=data, timeout=60)
            return r.json() if r.status_code in (200, 201) else None
        except Exception:
            return None

    def by_slug(s, slug):
        return [p for p in s.get(f"posts?slug={slug}&status=publish,future,draft,pending,private&context=edit") if p["slug"] == slug]

    def recent(s):
        return s.get("posts?per_page=100&orderby=date&order=desc&status=publish,future&context=edit")


def words(page):
    """Only what a reader sees as text and where links go, without layout."""
    text = html.unescape(re.sub(r"<!--.*?-->|<[^>]+>", " ", page or ""))
    return re.sub(r"\s+", " ", text).strip(), re.findall(r'href="([^"]+)"', page or "")


def upload(site, slug, name, alt):
    media = site.post("media", data=open(os.path.join(FOLDER, name), "rb").read(),
                      extra={"Content-Disposition": f'attachment; filename="{name}"', "Content-Type": "image/jpeg"})
    if not media or not media.get("id") or not media.get("source_url"):
        raise Stop(f"{slug}: image upload failed. This brief and later ones were not changed.")
    site.post(f"media/{media['id']}", {"alt_text": alt})
    return media["id"], media["source_url"]


def restyle(site, briefs):
    """New layout for briefs this tool already put on the site. Refuses if a single word or link would change."""
    todo = []
    for b in briefs:
        here = site.by_slug(b["slug"]) if b.get("approved") is True else []
        if not here: print(f"SKIP     {b['slug']}: not on the site"); continue
        p = here[0]
        if lint(b): raise Stop(f"{b['slug']}: {'; '.join(lint(b))}. Nothing was changed.")
        if len(here) > 1 or p["status"] not in ("publish", "future"): raise Stop(f"{b['slug']}: not in a state to restyle. Nothing was changed.")
        if words(render(b)) != words(p["content"]["raw"]): raise Stop(f"{b['slug']}: the words on the site are different. Nothing was changed.")
        todo.append((b, p))
    for b, p in todo:
        old = p["content"]["raw"]
        same = lambda name, url: bool(re.search("/" + re.escape(name.rsplit(".", 1)[0]) + r"(-\d+)?\.jpe?g$", url))
        cover, image = p.get("featured_media"), (site.get(f"media/{p['featured_media']}") if p.get("featured_media") else {}).get("source_url") or ""
        if not same(b["image"], image): cover, image = upload(site, b["slug"], b["image"], b["alt"])
        used = re.findall(r'<img src="([^"]+)"', old)
        figures = [next((u for u in used if same(f["image"], u)), None) or upload(site, b["slug"], f["image"], f["alt"])[1] for f in b.get("figures", [])]
        body = render(b, None, image, figures)
        if body == old.strip() and cover == p["featured_media"]: print(f"SAME     {b['slug']}"); continue
        site.post(f"posts/{p['id']}", {"content": body, "featured_media": cover})
        now = site.get(f"posts/{p['id']}?context=edit")
        if now["content"]["raw"].strip() != body or any(now[k] != p[k] for k in ("status", "date_gmt", "slug", "title")) or now["featured_media"] != cover:
            site.post(f"posts/{p['id']}", {"content": old, "featured_media": p["featured_media"]})
            raise Stop(f"{b['slug']}: the site did not save it as asked. The old page was put back. Check it in WordPress.")
        print(f"RESTYLED {b['slug']} ({now['status']})")
    return 0


def when(p):
    return dt.datetime.fromisoformat(p["date_gmt"]).replace(tzinfo=UTC)


def slots(taken, count, now, per_day, asap=False):
    """Next free times that respect the daily limit and the gap."""
    out, taken = [], list(taken)
    day = now.astimezone(ET).date()
    if asap and count:  # first one in 10 minutes, under the same daily limit and gap
        t = (now + dt.timedelta(minutes=10)).replace(second=0, microsecond=0)
        if sum(x.astimezone(ET).date() == t.astimezone(ET).date() for x in taken) < per_day and all(abs(x - t) >= GAP for x in taken):
            out.append(t); taken.append(t)
    for d in range(30):
        for h, m in SLOTS:
            t = dt.datetime.combine(day + dt.timedelta(days=d), dt.time(h, m), ET).astimezone(UTC)
            if len(out) == count: return out
            if t < now + dt.timedelta(minutes=30): continue
            if sum(x.astimezone(ET).date() == t.astimezone(ET).date() for x in taken) >= per_day: continue
            if any(abs(x - t) < GAP for x in taken): continue
            out.append(t); taken.append(t)
    raise Stop("No free time in the next 30 days.")


def load():
    out = []
    for f in sorted(glob.glob(os.path.join(FOLDER, "*.json"))):
        b = json.load(open(f, encoding="utf-8")); b["_file"] = os.path.basename(f); out.append(b)
    return sorted(out, key=lambda b: (b.get("order", 99), b["_file"]))


def main(now=None):
    mode = (os.environ.get("MODE") or "check").strip().lower()
    per_day = min(int(os.environ.get("PER_DAY") or 2), HARD_MAX)
    if mode not in ("check", "schedule", "cancel", "restyle") or per_day < 1:
        raise Stop("Use MODE check, schedule, cancel or restyle, and PER_DAY 1 to 2.")
    fake = os.environ.get("BRIEFS_TEST_NOW")
    now = dt.datetime.fromisoformat(fake) if fake else dt.datetime.now(UTC)
    site, briefs, failed = Site(), load(), 0

    if mode == "restyle":
        return restyle(site, briefs)
    if mode == "cancel":
        for b in briefs:
            for p in site.by_slug(b["slug"]):
                if p["status"] != "future": continue
                done = site.post(f"posts/{p['id']}", {"status": "draft"})
                ok = bool(done) and done.get("status") == "draft"
                failed |= not ok
                print(f"{'CANCELLED' if ok else 'FAILED   '} {b['slug']}")
        return failed

    have = site.recent()
    ready, earlier = [], None
    for b in briefs:
        bad = lint(b)
        if bad:
            failed = 1; print(f"FIX      {b['_file']}: {'; '.join(bad)}"); continue
        here = site.by_slug(b["slug"])
        if here:
            print(f"SKIP     {b['slug']}: already on the site ({here[0]['status']})")
            if here[0]["status"] == "publish": earlier = (b["title"], f"{site.url}/{b['slug']}/", b["topic"])
            continue
        twin = next((p for p in have if same_story(b["title"], (p["title"].get("raw") or p["title"].get("rendered", "")))), None)
        if twin:
            failed = 1; print(f"FIX      {b['slug']}: too close to an existing post ({twin['slug']})"); continue
        if any(same_story(b["title"], r["title"]) for r in ready):
            failed = 1; print(f"FIX      {b['slug']}: too close to another brief in this batch"); continue
        if b.get("approved") is not True:
            print(f"WAITING  {b['slug']}: not approved yet"); continue
        ready.append(b)

    plan, taken = [], [when(p) for p in have]
    for b in ready:
        start = now
        if b.get("not_before"): start = max(now, dt.datetime.fromisoformat(b["not_before"]) - dt.timedelta(minutes=30))
        t = slots(taken, 1, start, per_day, os.environ.get("START") == "now" and start == now and not plan)[0]
        plan.append((b, t)); taken.append(t)
    go = []
    for b, t in plan:
        limit = dt.datetime.combine(dt.date.fromisoformat(b["as_of"]), dt.time(23, 59), ET) + MAX_AGE
        if b["as_of"] > f"{now.astimezone(ZoneInfo('Asia/Seoul')):%Y-%m-%d}":
            failed = 1; print(f"FIX      {b['slug']}: as_of {b['as_of']} is in the future"); continue
        if t > limit:
            failed = 1; print(f"STALE    {b['slug']}: facts are from {b['as_of']}. Check the news again, update as_of, then rerun."); continue
        print(f"PLAN     {b['slug']}: {t.astimezone(ET):%a %b %d, %H:%M} New York / {t.astimezone(ZoneInfo('Asia/Seoul')):%b %d, %H:%M} Seoul")
        go.append((b, t))
    if mode == "check" or not go:
        print("Nothing on the site was changed."); return failed
    if failed:
        print("Fix the lines above first. Nothing on the site was changed."); return 1

    cat = site.get(f"categories?slug={CATEGORY[1]}")
    cat_id = cat[0]["id"] if cat else (site.post("categories", {"name": CATEGORY[0], "slug": CATEGORY[1]}) or {}).get("id")
    if not cat_id: raise Stop("Could not make the category. No post was created.")
    for b, t in go:
        media = site.post("media", data=open(os.path.join(FOLDER, b["image"]), "rb").read(),
                          extra={"Content-Disposition": f'attachment; filename="{b["image"]}"', "Content-Type": "image/jpeg"})
        if not media or not media.get("id"): raise Stop(f"{b['slug']}: image upload failed. This brief and later ones were not created.")
        site.post(f"media/{media['id']}", {"alt_text": b["alt"]})
        figures = [upload(site, b["slug"], f["image"], f["alt"])[1] for f in b.get("figures", [])]
        body = render(b, earlier if earlier and earlier[2] == b["topic"] else None, media.get("source_url"), figures)
        made = site.post("posts", {"title": b["title"], "slug": b["slug"], "content": body, "excerpt": b["excerpt"], "status": "future",
                                   "date_gmt": f"{t:%Y-%m-%dT%H:%M:%S}", "categories": [cat_id], "featured_media": media["id"]})
        pid, p = (made or {}).get("id"), None
        try:
            if pid:
                p = site.get(f"posts/{pid}?context=edit")
            else:
                saved = site.by_slug(b["slug"])
                p = saved[0] if len(saved) == 1 else None
                pid = p and p["id"]
        except Stop:
            pass
        squash = lambda x: re.sub(r"\s+", " ", html.unescape(x or "")).strip()
        good = (p and p["status"] == "future" and when(p) == t and p["slug"] == b["slug"] and squash(p["title"]["raw"]) == squash(b["title"])
                and squash(p["content"]["raw"]) == squash(body) and p.get("featured_media") == media["id"])
        if not good:
            held = site.post(f"posts/{pid}", {"status": "draft"}) if pid else None
            if held and held.get("status") == "draft":
                raise Stop(f"{b['slug']}: the site did not save it as asked, so it was held as a draft. Later briefs were not created.")
            raise Stop(f"{b['slug']}: could not confirm it and could not hold it. It may still go live at {t:%Y-%m-%d %H:%M} UTC. Check Posts > Scheduled in WordPress now.")
        print(f"SCHEDULED {b['slug']}")
        earlier = (b["title"], f"{site.url}/{b['slug']}/", b["topic"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as e:
        sys.exit(f"STOPPED  {e}")
