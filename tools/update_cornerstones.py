"""Update the 6 cornerstone posts in place and 301 their duplicates.

MODE=check (default): reads only. Prints what would change. Exit 1 if something must be fixed first.
MODE=apply          : for each cornerstone post, in this order:
                      1) back up, update title/content/excerpt/Rank Math fields (same URL, date, author)
                      2) read the post back and confirm the change was really saved
                      3) only then, for each of its duplicates: add a 301, confirm the 301 works
                         on the public site, and only then set the duplicate to draft
                      If a post is not saved exactly as asked, its old text is put back at once.
                      ONLY_SLUG limits a run to one cornerstone post and its duplicates.
MODE=restore        : puts back every post saved in backup/, then switches off the 301s this tool created for them
Nothing is ever deleted.
"""
import base64
import html
import json
import os
import re
import sys
import time
from urllib.parse import quote, urljoin, urlparse

try:
    import cloudscraper
    http = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "desktop": True})
except ImportError:
    import requests
    http = requests.Session()

WP_URL = os.environ.get("WP_URL", "").rstrip("/")
USER = os.environ.get("WP_USERNAME", "")
APP_PASS = os.environ.get("WP_APP_PASSWORD", "")
MODE = (os.environ.get("MODE") or "check").strip().lower()
WAIT = float(os.environ.get("RETRY_WAIT", "5"))
BACKUP = os.environ.get("BACKUP_DIR", "backup")
HERE = os.path.dirname(os.path.abspath(__file__))
RM_KEYS = ("rank_math_title", "rank_math_description", "rank_math_focus_keyword")
TAG = "cornerstone merge"  # title of every 301 this tool creates
ONLY = (os.environ.get("ONLY_SLUG") or "").strip().strip("/")

if not (WP_URL and USER and APP_PASS):
    sys.exit("Missing WP_URL / WP_USERNAME / WP_APP_PASSWORD secrets.")
if MODE not in ("check", "apply", "restore"):
    sys.exit(f"Unknown MODE '{MODE}'. Use check, apply or restore.")

AUTH = "Basic " + base64.b64encode(f"{USER}:{APP_PASS}".encode()).decode()
HEADERS = {"Authorization": AUTH, "Accept": "application/json", "Cache-Control": "no-cache"}


class LookupFailed(Exception):
    """The site did not give a usable answer. Never treat this as 'nothing there'."""


# ---------- HTTP ----------
def send(method, path, body=None):
    """One request, no retry. Returns the response, or None on a network error."""
    url = f"{WP_URL}/wp-json/{path.lstrip('/')}"
    try:
        if method == "GET":
            return http.get(url, headers=HEADERS, timeout=40)
        return http.post(url, headers=HEADERS, json=body, timeout=60)
    except Exception as e:
        print(f"      network error ({type(e).__name__})")
        return None


def code(r):
    return "no answer" if r is None else f"HTTP {r.status_code}"


def pause(r):
    """Wait as long as the site asks (up to a minute), otherwise the normal wait."""
    asked = str(r.headers.get("Retry-After", "")) if r is not None else ""
    return min(float(asked), 60) if asked.isdigit() else WAIT


def retry(method, path, body=None):
    """For reads and for writes that are safe to repeat (setting a post to a fixed value)."""
    r = None
    for attempt in range(3):
        if attempt:
            time.sleep(pause(r))
        r = send(method, path, body)
        if r is not None and r.status_code < 500 and r.status_code != 429:
            return r
    return r


def get_json(path, kind):
    r = retry("GET", path)
    if r is None or r.status_code != 200:
        raise LookupFailed(code(r))
    try:
        data = r.json()
    except ValueError:
        raise LookupFailed("answer was not JSON")
    if not isinstance(data, kind):
        raise LookupFailed("unexpected answer")
    return data


# ---------- posts ----------
def find_post(slug):
    """The post, or None if the site clearly says there is none."""
    items = get_json(f"wp/v2/posts?slug={quote(slug)}&status=publish,draft,private,pending,future&context=edit", list)
    items = [i for i in items if i.get("slug") == slug]
    if len(items) > 1:
        raise LookupFailed(f"{len(items)} posts share this slug")
    return items[0] if items else None


def raw(post, field):
    return (post.get(field) or {}).get("raw") or ""


def words(text):
    return len(re.sub(r"<[^>]+>", " ", text or "").split())


def norm(text):
    return re.sub(r"\s+", " ", html.unescape(html.unescape(text or ""))).strip()


def path_of(url):
    return "/" + urlparse(url).path.strip("/") + "/"


def differences(post, want):
    """Names of the fields whose saved value is not what we asked for."""
    bad = [f for f in ("title", "content", "excerpt") if norm(raw(post, f)) != norm(want[f])]
    meta = post.get("meta") or {}
    bad += [k for k in want["meta"] if norm(str(meta.get(k) or "")) != norm(want["meta"][k])]
    if "status" in want and post.get("status") != want["status"]:
        bad.append("status")
    return bad


def write_post(post_id, slug, body):
    """Save, then read back. Returns '' on success or a reason."""
    r = retry("POST", f"wp/v2/posts/{post_id}", body)
    if r is None or r.status_code not in (200, 201):
        return f"save failed ({code(r)})"
    try:
        saved = find_post(slug)
    except LookupFailed as e:
        return f"saved, but could not read it back ({e})"
    if not saved or saved["id"] != post_id:
        return "saved, but the post was not found afterwards"
    if set(body) == {"status"}:
        return "" if saved.get("status") == body["status"] else "status did not change"
    bad = differences(saved, body)
    return f"site did not keep: {', '.join(bad)}" if bad else ""


def save_backup(post):
    os.makedirs(BACKUP, exist_ok=True)
    f = os.path.join(BACKUP, f"post-{post['id']}.json")
    if os.path.exists(f):  # keep the oldest copy
        return
    meta = post.get("meta") or {}
    keep = {"id": post["id"], "slug": post["slug"], "status": post["status"], "link": post["link"],
            "title": raw(post, "title"), "content": raw(post, "content"), "excerpt": raw(post, "excerpt"),
            "meta": {k: meta.get(k) or "" for k in RM_KEYS if k in meta}}
    with open(f, "w", encoding="utf-8") as fh:
        json.dump(keep, fh, ensure_ascii=False, indent=1)


# ---------- redirects ----------
def after_file(post_id):
    return os.path.join(BACKUP, f"after-{post_id}.json")


def redirect_group():
    items = get_json("redirection/v1/group?per_page=50", dict).get("items")
    if not isinstance(items, list):
        raise LookupFailed("no group list")
    usable = [g for g in items if (g.get("moduleId") or g.get("module_id")) == 1 and g.get("enabled", True)]
    if not usable:
        raise LookupFailed("no enabled WordPress redirect group")
    usable.sort(key=lambda g: not str(g.get("name", "")).lower().startswith("redirection"))
    return usable[0]["id"]


def existing_redirects(src):
    data = get_json(f"redirection/v1/redirect?filterBy%5Burl%5D={quote(src.rstrip('/'), safe='')}&per_page=100", dict)
    if not isinstance(data.get("items"), list):
        raise LookupFailed("no redirect list")
    return [i for i in data["items"] if str(i.get("url", "")).rstrip("/").lower() == src.rstrip("/").lower()]


def redirect_target(item):
    data = item.get("action_data")
    return path_of((data.get("url") or "") if isinstance(data, dict) else str(data or ""))


def is_good_redirect(item, to):
    return (int(item.get("action_code") or 0) == 301 and item.get("enabled", True)
            and item.get("status", "enabled") == "enabled" and redirect_target(item) == path_of(to))


def is_on(item):
    return bool(item.get("enabled", item.get("status", "enabled") == "enabled"))


def is_ours_but_off(item, to):
    """A 301 this tool made earlier and restore switched off. Safe to switch on again."""
    return item.get("title") == TAG and not is_on(item) and redirect_target(item) == path_of(to)


def switch(ids, action):
    return retry("POST", f"redirection/v1/bulk/redirect/{action}", {"items": ids})


def ensure_redirect(src, to, group_id):
    """Create the 301 once. Looks before every attempt, so a retry never makes a second one."""
    body = {"status": "enabled", "url": src, "regex": False, "match_type": "url", "action_type": "url",
            "action_code": 301, "action_data": {"url": to}, "group_id": group_id, "title": TAG}
    tried, last = False, None
    for attempt in range(4):
        found = existing_redirects(src)
        if found:
            if len(found) == 1 and is_good_redirect(found[0], to):
                return ""
            if len(found) == 1 and is_ours_but_off(found[0], to) and not tried:
                last, tried = switch([found[0]["id"]], "enable"), True
                continue
            return "another redirect already exists for this address; left as is"
        if attempt == 3 or (tried and last is not None and last.status_code < 500 and last.status_code != 429):
            break
        if tried:
            time.sleep(pause(last))
        last, tried = send("POST", "redirection/v1/redirect", body), True
    return f"redirect was not created ({code(last)})"


def public_redirect_works(src, to):
    for attempt in range(3):
        if attempt:
            time.sleep(WAIT)
        try:
            r = http.get(WP_URL + src, allow_redirects=False, timeout=40)
        except Exception:
            continue
        if r.status_code == 301:
            loc = urljoin(WP_URL + src, r.headers.get("Location", ""))
            if urlparse(loc).netloc == urlparse(WP_URL).netloc and path_of(loc) == path_of(to):
                return True
    return False


# ---------- undo and restore ----------
def state(post):
    """The fields this tool may change, as saved right now."""
    meta = post.get("meta") or {}
    return {**{f: raw(post, f) for f in ("title", "content", "excerpt")},
            "meta": {k: meta.get(k) or "" for k in RM_KEYS if k in meta}}


def flat(st):
    return {**{f: norm(st[f]) for f in ("title", "content", "excerpt")},
            **{k: norm(str(v)) for k, v in st["meta"].items()}}


def note_state(post_id, st):
    """Remember what this tool left on the site, so restore can tell it from a later edit by a person."""
    rows = json.load(open(after_file(post_id), encoding="utf-8")) if os.path.exists(after_file(post_id)) else []
    with open(after_file(post_id), "w", encoding="utf-8") as fh:
        json.dump(rows + [st], fh, ensure_ascii=False)


def undo(post):
    """Put a post back right after a failed save. Returns a sentence for the summary."""
    old = state(post)
    try:
        now = find_post(post["slug"])
        if now and not differences(now, old):
            return "old text is still in place"
    except LookupFailed:
        pass
    err = write_post(post["id"], post["slug"], old)
    if not err:
        return "old text was put back"
    try:
        now = find_post(post["slug"])
        if now:
            note_state(post["id"], state(now))
    except LookupFailed:
        pass
    return f"old text could NOT be put back ({err}), run restore"


def restore_cornerstone(b):
    now = find_post(b["slug"])
    if not now or now["id"] != b["id"]:
        return "post not found; not restored"
    known = [flat(b)]
    if os.path.exists(after_file(b["id"])):
        known += [flat(x) for x in json.load(open(after_file(b["id"]), encoding="utf-8"))]
    edited = [k for k, v in flat(state(now)).items() if v not in [x.get(k) for x in known]]
    if edited:
        return f"changed by someone after apply ({', '.join(edited)}); not overwritten"
    return write_post(b["id"], b["slug"], {k: b[k] for k in ("title", "content", "excerpt", "meta", "status")})


def switch_off(src, to):
    """Turn off this tool's 301 for an address. Returns '' or a reason."""
    on = [i for i in existing_redirects(src) if is_on(i)]
    ours = [i["id"] for i in on if i.get("title") == TAG]
    if ours:
        switch(ours, "disable")
        on = [i for i in existing_redirects(src) if is_on(i)]
    if any(i["id"] in ours for i in on):
        return "301 is still on; turn it off in Tools > Redirection"
    if any(redirect_target(i) == path_of(to) for i in on):
        return "a 301 to the cornerstone post is on but is not marked as ours; check it in Tools > Redirection"
    return ""


def restore(posts, redirects):
    names = sorted(n for n in os.listdir(BACKUP) if re.fullmatch(r"post-\d+\.json", n)) if os.path.isdir(BACKUP) else []
    if not names:
        return [f"no saved posts in {BACKUP}/; nothing was changed"]
    failed, new = [], {p["slug"]: p for p in posts}
    # Order matters: a duplicate is made public first and its 301 goes off afterwards, so no address turns into a 404.
    print("1) Put the posts back")
    for name in names:
        b = json.load(open(os.path.join(BACKUP, name), encoding="utf-8"))
        try:
            err = restore_cornerstone(b) if b["slug"] in new else write_post(b["id"], b["slug"], {"status": b["status"]})
        except LookupFailed as e:
            err = f"lookup failed ({e}); not restored"
        if not err and b["slug"] not in new and b["status"] != "publish":
            to = next((d["to"] for d in redirects if path_of(d["from"]) == f"/{b['slug']}/"), "")
            try:
                err = switch_off(f"/{b['slug']}/", to)  # was not public before apply either
            except LookupFailed as e:
                err = f"301 could not be checked ({e})"
        print(f"   {'❌ ' + err if err else '✅ restored'} {b['slug']}")
        if err:
            failed.append(f"{b['slug']}: {err}")
    print("2) Switch off the 301s of duplicates that are public again, and look for leftovers")
    for d in redirects:
        src = path_of(d["from"])
        try:
            now = find_post(src.strip("/"))
            if not now or now["status"] == "publish":
                err = switch_off(src, d["to"])
            else:
                ours = [i for i in existing_redirects(src) if is_on(i) and redirect_target(i) == path_of(d["to"])]
                err = "still merged; restore the backup of the earlier apply run too" if ours else ""
        except LookupFailed as e:
            err = f"could not be checked ({e})"
        if err:
            failed.append(f"{src}: {err}")
    for s, p in new.items():
        try:
            now = find_post(s)
        except LookupFailed as e:
            failed.append(f"{s}: final check failed ({e})")
            continue
        if now and norm(raw(now, "content")) == norm(p["content"]):
            failed.append(f"{s}: still has the new text; restore the backup of the earlier apply run too")
    return failed


# ---------- main ----------
def main():
    posts = json.load(open(os.path.join(HERE, "cornerstone_posts.json"), encoding="utf-8"))
    redirects = json.load(open(os.path.join(HERE, "redirects.json"), encoding="utf-8"))
    slugs = {p["slug"] for p in posts}
    sources = [path_of(d["from"]) for d in redirects]
    if len(set(sources)) != len(sources) or any(
            path_of(d["to"]).strip("/") not in slugs or path_of(d["from"]).strip("/") in slugs for d in redirects):
        sys.exit("redirects.json is wrong: repeated source, or a target that is not one of the cornerstone posts.")

    print(f"=== MODE: {MODE.upper()} ===\n")
    if MODE == "restore":
        if ONLY:
            sys.exit("ONLY_SLUG is for check and apply only. Leave it empty to restore.")
        return restore(posts, redirects)
    if ONLY:
        if ONLY not in slugs:
            sys.exit(f"ONLY_SLUG '{ONLY}' is not one of the cornerstone posts.")
        posts = [p for p in posts if p["slug"] == ONLY]
        redirects = [d for d in redirects if path_of(d["to"]) == f"/{ONLY}/"]
        print(f"Only this post and its duplicates: {ONLY}\n")

    problems, blocking, targets, dups = [], [], {}, {}

    print("1) Cornerstone posts")
    for p in posts:
        s = p["slug"]
        try:
            post = find_post(s)
        except LookupFailed as e:
            problems.append(f"{s}: lookup failed ({e})")
            print(f"   ❌ {problems[-1]}")
            continue
        if not post or post["status"] != "publish" or path_of(post["link"]) != f"/{s}/":
            why = "not found" if not post else f"status is {post['status']}, link is {post['link']}"
            problems.append(f"{s}: {why}; this post and its duplicates will be left alone")
            print(f"   ❌ {problems[-1]}")
            continue
        missing = [k for k in RM_KEYS if k not in (post.get("meta") or {})]
        if missing:
            blocking.append(f"{s}: Rank Math fields not available ({', '.join(missing)})")
        targets[s] = post
        print(f"   • id {post['id']} [{post['status']}] last changed {post.get('modified')} {post['link']}")
        print(f"       now : {raw(post, 'title')}  ({words(raw(post, 'content'))} words)")
        print(f"       new : {p['title']}  ({words(p['content'])} words)")

    print("\n2) Redirection plugin")
    group_id = None
    try:
        group_id = redirect_group()
        print(f"   group id {group_id}")
    except LookupFailed as e:
        blocking.append(f"Redirection plugin not usable ({e})")
        print(f"   ❌ {blocking[-1]}")

    print("\n3) Duplicates -> 301")
    for d in redirects:
        src = path_of(d["from"])
        try:
            post = find_post(src.strip("/"))
            found = existing_redirects(src) if group_id is not None else []
        except LookupFailed as e:
            problems.append(f"{src}: lookup failed ({e}); will be left alone")
            print(f"   ❌ {problems[-1]}")
            continue
        if found and not (len(found) == 1 and (is_good_redirect(found[0], d["to"]) or is_ours_but_off(found[0], d["to"]))):
            problems.append(f"{src}: another redirect already exists; will be left alone")
            print(f"   ❌ {problems[-1]}")
            continue
        dups[src] = post
        print(f"   • {src}  post: {'none' if not post else post['status']}  | 301: {'none yet' if not found else 'on' if is_on(found[0]) else 'ours, switched off'}")

    if MODE == "check":
        print("\nCHECK finished. Nothing was changed.")
        return blocking + problems
    if blocking:
        print("\nSTOPPED before changing anything.")
        return blocking + problems

    print("\n=== APPLY ===")
    failed = list(problems)
    for p in posts:
        s = p["slug"]
        post = targets.get(s)
        if not post:
            continue
        want = {"title": p["title"], "content": p["content"], "excerpt": p["excerpt"],
                "meta": dict(zip(RM_KEYS, (p["seo_title"], p["excerpt"], p["focus_keyword"])))}
        if not differences(post, want):
            err = ""
            print(f"   = already updated by an earlier run (its backup is in that run): {s}")
        else:
            save_backup(post)
            note_state(post["id"], want)
            err = write_post(post["id"], s, want)
            if err:
                err += "; " + undo(post)
        if err:
            failed.append(f"{s}: {err}; its duplicates were left alone")
            print(f"   ❌ {failed[-1]}")
            continue
        print(f"   ✅ confirmed {post['link']}")

        for d in redirects:
            src = path_of(d["from"])
            if path_of(d["to"]) != f"/{s}/" or src not in dups:
                continue
            dup = dups[src]
            try:
                if dup and not any(is_on(i) for i in existing_redirects(src)):
                    save_backup(dup)  # its state before this tool touched the address
                err = ensure_redirect(src, d["to"], group_id)
            except LookupFailed as e:
                err = f"redirect could not be checked ({e})"
            if not err and not public_redirect_works(src, d["to"]):
                err = "301 saved but the public page does not redirect yet (cache?); post stays published, run again later"
            if not err and dup and dup["status"] == "publish":
                save_backup(dup)
                err = write_post(dup["id"], dup["slug"], {"status": "draft"})
            if err:
                failed.append(f"{src}: {err}")
            print(f"      {'❌ ' + err if err else '✅ 301 works, old post is not public'}: {src}")
    return failed


if __name__ == "__main__":
    issues = main()
    print("\n=== SUMMARY ===")
    if issues:
        print("Needs attention:")
        for x in issues:
            print("   - " + x)
        sys.exit(1)
    print("All steps finished and confirmed." if MODE != "check" else "Ready. No problems found.")
