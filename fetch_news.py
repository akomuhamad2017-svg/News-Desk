import json, re, html, os, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
KEEP = timedelta(days=3)
MAX_ITEMS = 2500
PER_SOURCE = 40
LANG = {"en": ("en-US", "US", "US:en"), "ar": ("ar", "IQ", "IQ:ar")}
COMMON = ["/feed", "/feed/", "/rss", "/rss.xml", "/rss/", "/index.xml", "/feeds/posts/default"]


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        return r.read()


def clean(t):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()


def to_dt(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def child(el, *names):
    for c in el:
        if c.tag.split("}")[-1] in names:
            return c
    return None


def parse_xml(data, strip_suffix=False):
    out = []
    for el in ET.fromstring(data).iter():
        if el.tag.split("}")[-1] not in ("item", "entry"):
            continue
        t, l = child(el, "title"), child(el, "link")
        d = child(el, "pubDate", "published", "updated", "date")
        title = clean(t.text if t is not None else "")
        link = (l.get("href") or l.text or "").strip() if l is not None else ""
        if strip_suffix and " - " in title:
            title = title.rsplit(" - ", 1)[0]
        if title and link:
            out.append((title, link, to_dt(d.text if d is not None else None)))
    return out[:PER_SOURCE]


def parse_telegram(channel):
    page = get(f"https://t.me/s/{channel}").decode("utf-8", "ignore")
    out = []
    for chunk in page.split("tgme_widget_message_wrap")[1:]:
        m = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', chunk, re.S)
        u = re.search(r'href="(https://t\.me/[^"/]+/\d+)"', chunk)
        d = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        if m and u:
            text = clean(re.sub(r"<br\s*/?>", " ", m.group(1)))[:220]
            out.append((text, u.group(1), to_dt(d.group(1)) if d else None))
    return out[-PER_SOURCE:]


def scrape(base, page):
    host = urllib.parse.urlparse(base).netloc.replace("www.", "")
    out, seen = [], set()
    for m in re.finditer(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', page, re.S | re.I):
        link = urllib.parse.urljoin(base, html.unescape(m.group(1))).split("#")[0]
        text = clean(m.group(2))
        p = urllib.parse.urlparse(link)
        if host not in p.netloc or len(text) < 25 or len(p.path) < 12 or link in seen:
            continue
        seen.add(link)
        out.append((text, link, None))
    return out[:PER_SOURCE]


def discover(site):
    base = "https://" + site.split("/")[0]
    page, urls, herr = "", [], ""
    try:
        page = get(base).decode("utf-8", "ignore")
        for m in re.finditer(r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]*>', page, re.I):
            h = re.search(r'href=["\']([^"\']+)', m.group(0))
            if h:
                urls.append(urllib.parse.urljoin(base, html.unescape(h.group(1))))
    except Exception as e:
        herr = str(e)[:50]
    urls += [base + p for p in COMMON]
    for u in urls[:8]:
        try:
            r = parse_xml(get(u))
            if r:
                return r, False
        except Exception:
            pass
    if not page:
        raise Exception("home: " + herr)
    return scrape(base, page), True


def load(f):
    tries = []
    if f.get("telegram"):
        tries.append(lambda: (parse_telegram(f["telegram"]), False))
    if f.get("rss"):
        tries.append(lambda: (parse_xml(get(f["rss"])), False))
    if f.get("site"):
        h, g, c = LANG[f.get("lang", "en")]
        q = urllib.parse.quote(f"site:{f['site']} when:2d")
        url = f"https://news.google.com/rss/search?q={q}&hl={h}&gl={g}&ceid={c}"
        tries.append(lambda: (parse_xml(get(url), True), False))
        tries.append(lambda: discover(f["site"]))
    errs = []
    for t in tries:
        try:
            r, scraped = t()
            if r:
                return f, r, scraped, errs
            errs.append("empty")
        except Exception as e:
            errs.append(str(e)[:50])
    return f, None, False, errs


def main():
    now = datetime.now(timezone.utc)
    feeds = json.load(open("feeds.json", encoding="utf-8"))
    old = {}
    if os.path.exists("news.json"):
        try:
            old = json.load(open("news.json", encoding="utf-8"))
        except Exception:
            pass
    items = {i["u"]: i for i in old.get("items", [])}
    seen = dict.fromkeys(old.get("seen", []))
    seeded = set(old.get("seeded", []))
    failed, reasons = [], {}
    with ThreadPoolExecutor(12) as ex:
        for f, res, scraped, errs in ex.map(load, feeds):
            if not res:
                failed.append(f["name"])
                reasons[f["name"]] = " | ".join(errs)
                continue
            first = f["name"] not in seeded
            if scraped:
                seeded.add(f["name"])
            for title, link, dt in res:
                if link in items:
                    continue
                if scraped:
                    if link in seen:
                        continue
                    seen[link] = 1
                    if first:
                        continue
                    dt = now
                dt = min(dt or now, now)
                items[link] = {"t": title, "u": link, "s": f["name"], "c": f["cat"], "x": f.get("sub", ""), "d": dt.isoformat()}
    out, keys = [], set()
    for i in sorted(items.values(), key=lambda x: datetime.fromisoformat(x["d"]), reverse=True):
        if datetime.fromisoformat(i["d"]) < now - KEEP:
            continue
        k = re.sub(r"\W+", " ", i["t"].lower())[:90]
        if k in keys:
            continue
        keys.add(k)
        out.append(i)
    data = {"updated": now.isoformat(), "failed": failed, "errors": reasons, "items": out[:MAX_ITEMS],
            "seen": list(seen)[-6000:], "seeded": sorted(seeded)}
    with open("news.json", "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    print(len(out), "items. failed:", failed)


if __name__ == "__main__":
    main()
