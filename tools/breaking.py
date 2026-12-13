"""General breaking news, cheaply.

The association alerts read hundreds of sources and ask Claude about every story. This does the
opposite: it lets the newsrooms decide what is big. It reads the front-page feeds of about fifteen
major outlets, groups headlines that are about the same event, and counts how many different outlets
are leading with it. Only an event that several outlets carry at once is put to Claude, in one short
question for the whole batch: is this one event, is it major, is it new? Most days that is a handful
of small calls. If Claude is unavailable, only events that nearly every outlet is leading with alert.
"""
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

OTTAWA = ZoneInfo("America/Toronto")
# (outlet, front-page feed). Two feeds from one outlet still count as one outlet.
FEEDS = [
    ("CBC", "https://www.cbc.ca/webfeed/rss/rss-topstories"), ("CBC", "https://www.cbc.ca/webfeed/rss/rss-world"),
    ("CTV News", "https://www.ctvnews.ca/arc/outboundfeeds/rss/category/canada/?outputType=xml"),
    ("CTV News", "https://www.ctvnews.ca/arc/outboundfeeds/rss/category/world/?outputType=xml"),
    ("Global News", "https://globalnews.ca/feed/"), ("Global News", "https://globalnews.ca/world/feed/"),
    ("The Globe and Mail", "https://www.theglobeandmail.com/arc/outboundfeeds/rss/category/canada/"),
    ("The Globe and Mail", "https://www.theglobeandmail.com/arc/outboundfeeds/rss/category/world/"),
    # (CP24 is left out: it carries CTV's stories word for word, which would count one newsroom twice.)
    ("BBC", "https://feeds.bbci.co.uk/news/rss.xml"), ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("The Guardian", "https://www.theguardian.com/international/rss"),
    ("The New York Times", "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml"),
    ("The New York Times", "https://rss.nytimes.com/services/xml/rss/nyt/World.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"), ("NPR", "https://feeds.npr.org/1001/rss.xml"),
    ("France 24", "https://www.france24.com/en/rss"), ("DW", "https://rss.dw.com/rdf/rss-en-top"),
    ("ABC News", "https://abcnews.go.com/abcnews/topstories"), ("CBS News", "https://www.cbsnews.com/latest/rss/main"),
    # Google's own front pages: each item counts for the outlet Google credits.
    ("", "https://news.google.com/rss?hl=en-CA&gl=CA&ceid=CA:en"),
    ("", "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-CA&gl=CA&ceid=CA:en"),
    ("", "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-CA&gl=CA&ceid=CA:en"),
]
PER_FEED = 15            # only the top of each front page
MAX_AGE_HOURS = 6
MIN_OUTLETS = 4          # outlets leading with the same event before Claude is asked
MIN_OUTLETS_NO_AI = 8    # without Claude, only near-unanimous events alert
MAX_PER_DAY = 8          # alerts a day (exceptional events are exempt)
REMEMBER_HOURS = 48
PREFER = ["CBC", "The Globe and Mail", "CTV News", "Global News", "BBC", "The New York Times", "The Guardian"]
LABELS = {"canada": "Canada", "world": "World", "politics": "Politics", "economy": "Economy", "conflict": "Conflict",
          "disaster": "Disaster", "science_tech": "Science/tech", "other": "Breaking"}
TOPIC = {"key": "general", "assoc": "GENERAL", "label": "Breaking", "base": 4}

STOP = set("""the and for with from that this these those after over amid into about says said say new will would could
may might has have had not more than how why what who when where his her their they you your our out off down just now
still year years day days week weeks month months first last one two three man woman men women people report reports
live update updates video watch here against between during before being also are was were been its but can all
news latest breaking top amp per cent percent""".split())

SYSTEM = """You screen candidate breaking-news events for a busy professional in Ottawa, Canada who wants a phone \
alert only for major news. Each candidate is a group of headlines that several major outlets are leading with.

For each candidate decide:
- "one_event": true if the headlines are about the same single event (not just the same subject or person).
- "major": true only if this would lead a national newscast and most well-informed Canadians would want to know \
within the hour. Major: an election call or result, a resignation or death of a head of government or other globally \
or nationally prominent figure, a landmark court ruling or law, a federal or provincial budget, an attack, a war \
starting or sharply escalating, a peace deal, a natural disaster or accident with many casualties or large \
evacuations, a market crash or other economic shock, a major public-safety emergency in Canada, a historic \
scientific or space event. NOT major: sports results, entertainment and celebrity news, weather forecasts, routine \
political statements and polls, local crime and ordinary court cases, features, analysis and opinion, anniversaries, \
U.S. or foreign domestic politics without a decisive event, and ongoing stories with no decisive new development.
- "new": false if it is the same event as one of the events already alerted (listed for you), unless there is a \
decisive new development that changes the story.
- "exceptional": true only for events of historic scale that justify waking someone at night (a war involving \
Canada or NATO, a mass-casualty attack or disaster in Canada, the death of a prime minister, monarch or U.S. \
president, a nuclear incident).
- "category": canada, world, politics, economy, conflict, disaster, science_tech or other.
- "headline": a neutral headline of at most 14 words stating what happened.
- "summary": at most 35 words, using only facts in the headlines given. Never add facts.
Be strict: most candidates are not major."""

SCHEMA = {"type": "object", "properties": {"events": {"type": "array", "items": {
    "type": "object",
    "properties": {"n": {"type": "integer"}, "one_event": {"type": "boolean"}, "major": {"type": "boolean"},
                   "new": {"type": "boolean"}, "exceptional": {"type": "boolean"},
                   "category": {"type": "string", "enum": list(LABELS)},
                   "headline": {"type": "string"}, "summary": {"type": "string"}},
    "required": ["n", "one_event", "major", "new", "exceptional", "category", "headline", "summary"],
    "additionalProperties": False}}}, "required": ["events"], "additionalProperties": False}


def words(title: str) -> set:
    out = set()
    for w in re.findall(r"[a-z0-9][a-z0-9\-]+", re.sub(r"['’]s\b", "", title.lower())):
        if len(w) < 3 or w in STOP:
            continue
        out.add(w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def alike(a: set, b: set) -> bool:
    shared = len(a & b)
    return shared >= 3 and shared / max(1, min(len(a), len(b))) >= 0.5


def outlet_key(name: str) -> str:
    n = re.sub(r"\b(the|news|online|\.com|\.ca|\.co\.uk)\b", " ", name.lower())
    return re.sub(r"[^a-z0-9]+", "", n) or name.lower()


def strip_outlet(title: str) -> str:
    return re.sub(r"\s+[-|]\s+[^-|]{2,40}$", "", title).strip() or title


def read_fronts(na, now):
    """Headlines currently at the top of the front pages: [{title, link, outlet, ts, w}]."""
    def one(feed):
        outlet, url = feed
        try:
            items = list(na.parse(na.fetch(url, tries=1), outlet))[:PER_FEED]
        except Exception:
            return []
        out = []
        for it in items:
            name = outlet or it.get("source") or ""
            title = strip_outlet(it["title"]) if not outlet else it["title"]
            ts = it["ts"] if 0 < it["ts"] <= now + 3600 else now
            if not name or now - ts > MAX_AGE_HOURS * 3600:
                continue
            w = words(title)
            if len(w) >= 3:
                out.append({"title": title, "link": it["link"], "outlet": name, "ts": ts, "w": w, "direct": bool(outlet)})
        return out
    with ThreadPoolExecutor(max_workers=12) as pool:
        return [it for batch in pool.map(one, FEEDS) for it in batch]


def cluster(items):
    """Group headlines about the same event. Returns clusters as lists of items, biggest first."""
    groups = []
    for it in sorted(items, key=lambda i: i["ts"]):
        home = next((g for g in groups if any(alike(it["w"], other["w"]) for other in g)), None)
        if home is None:
            groups.append([it])
        else:
            home.append(it)
    return sorted(groups, key=lambda g: -len({outlet_key(i["outlet"]) for i in g}))


def describe(group):
    outlets = {}
    for it in group:
        outlets.setdefault(outlet_key(it["outlet"]), it["outlet"])
    count = {}
    for it in group:
        for w in it["w"]:
            count[w] = count.get(w, 0) + 1
    core = {w for w, n in count.items() if n >= 2} or set(count)
    direct = [it for it in group if it["direct"]] or group
    lead = min(direct, key=lambda it: (PREFER.index(it["outlet"]) if it["outlet"] in PREFER else len(PREFER), -it["ts"]))
    return {"outlets": sorted(outlets.values(), key=lambda n: (PREFER.index(n) if n in PREFER else len(PREFER), n)),
            "w": core, "lead": lead, "newest": max(it["ts"] for it in group),
            "heads": list(dict.fromkeys(f"{it['outlet']}: {it['title']}" for it in sorted(direct, key=lambda it: -it["ts"])))[:6]}


def ask_claude(cands, alerted):
    """Claude's verdict on each candidate, or None if unavailable."""
    if not os.environ.get("ANTHROPIC_API_KEY") or not cands:
        return None
    import anthropic
    lines = ["Events already alerted in the last two days:"] + ([f"- {t}" for t in alerted[:15]] or ["- (none)"]) + ["", "Candidates:"]
    for n, c in enumerate(cands):
        lines.append(f"{n}. Leading {len(c['outlets'])} outlets")
        lines += [f"   - {h}" for h in c["heads"]]
    resp = anthropic.Anthropic(timeout=45, max_retries=1).beta.messages.create(
        model=(os.environ.get("CLAUDE_MODEL") or "").strip() or "claude-opus-5-5", max_tokens=3000, system=SYSTEM,
        messages=[{"role": "user", "content": "\n".join(lines)}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    if resp.stop_reason in ("refusal", "max_tokens"):
        return None
    return json.loads(next(b.text for b in resp.content if b.type == "text"))["events"]


def run(state, now, na, quiet, held, sent_recent, notify, fronts=None, asker=None):
    """Find new major events. Sends the alerts and returns page items for them. Never raises."""
    box = state.setdefault("breaking", {"seeded": False, "seen": [], "day": "", "count": 0})
    box["seen"] = [s for s in box["seen"] if now - s["at"] < REMEMBER_HOURS * 3600]
    try:
        items = fronts if fronts is not None else read_fronts(na, now)
    except Exception as e:
        print(f"breaking: {type(e).__name__}: {e}", file=sys.stderr)
        return []
    found = [describe(g) for g in cluster(items)]
    found = [c for c in found if len(c["outlets"]) >= MIN_OUTLETS and now - c["newest"] < 2 * 3600]

    def remembered(c):
        return next((s for s in box["seen"] if alike(c["w"], set(s["w"]))), None)

    if not box["seeded"]:   # first run: what is already on the front pages is not news to you
        box["seeded"] = True
        for c in found:
            box["seen"].append({"w": sorted(c["w"]), "at": int(now), "n": len(c["outlets"]), "v": "seed", "t": c["lead"]["title"][:120]})
        print(f"breaking: started; {len(found)} current front-page events noted silently")
        return []

    fresh = []
    for c in found:
        s = remembered(c)
        # Ask again only if a story Claude passed over has since spread to many more outlets.
        if s and not (s["v"] == "skipped" and len(c["outlets"]) >= s["n"] + 4):
            continue
        if s:
            box["seen"].remove(s)
        # Already alerted under one of the associations: no second alert for the same story.
        if any(lvl >= 3 and now - ts < 12 * 3600 and alike(c["w"], words(title)) for _, ts, lvl, title in sent_recent):
            box["seen"].append({"w": sorted(c["w"]), "at": int(now), "n": len(c["outlets"]), "v": "covered", "t": c["lead"]["title"][:120]})
            continue
        fresh.append(c)
    fresh = fresh[:8]
    if not fresh:
        return []

    verdicts = None
    try:
        verdicts = (asker or ask_claude)(fresh, [s["t"] for s in box["seen"] if s["v"] == "alerted"])
    except Exception as e:
        print(f"breaking: Claude unavailable ({type(e).__name__}: {e}); using outlet count alone", file=sys.stderr)
    by_n = {v.get("n"): v for v in verdicts or []}

    today = datetime.fromtimestamp(now, OTTAWA).strftime("%Y-%m-%d")
    if box["day"] != today:
        box["day"], box["count"] = today, 0
    out = []
    for n, c in enumerate(fresh):
        v = by_n.get(n)
        if v is None:   # no verdict: fall back to how many outlets carry it
            ok = verdicts is None and len(c["outlets"]) >= MIN_OUTLETS_NO_AI
            v = {"exceptional": False, "category": "other", "headline": c["lead"]["title"], "summary": ""}
        else:
            ok = v["one_event"] and v["major"] and v["new"]
        exceptional = bool(v.get("exceptional")) and ok
        if ok and not exceptional and box["count"] >= MAX_PER_DAY:
            ok = False
        headline = re.sub(r"\s+", " ", v.get("headline") or c["lead"]["title"]).strip()[:160]
        box["seen"].append({"w": sorted(c["w"]), "at": int(now), "n": len(c["outlets"]),
                            "v": "alerted" if ok else "skipped", "t": headline[:120]})
        if not ok:
            print(f"  breaking, passed over ({len(c['outlets'])} outlets): {c['lead']['title'][:90]}")
            continue
        box["count"] += 1
        names = ", ".join(c["outlets"][:4]) + (f" + {len(c['outlets']) - 4} more" if len(c["outlets"]) > 4 else "")
        label = LABELS.get(v.get("category"), "Breaking")
        summary = re.sub(r"\s+", " ", v.get("summary") or "").strip()[:320]
        it = {"title": headline, "link": c["lead"]["link"], "desc": summary, "source": c["lead"]["outlet"], "source_url": "",
              "ts": float(c["newest"]), "guid": "breaking:" + "-".join(sorted(c["w"])[:8]),
              "topic": dict(TOPIC, label=label), "level": 5 if exceptional else 4, "by_ai": True, "official": False,
              "summary": summary, "why": f"Leading {len(c['outlets'])} major outlets: {names}", "development": True, "story": ""}
        out.append(it)
        if quiet and not exceptional:
            held.append({"assoc": "GENERAL", "level": 4, "title": headline})
            print(f"  breaking, held until morning: {headline}")
            continue
        try:
            notify(f"BREAKING · {label}", headline + "\n" + (summary + "\n" if summary else "") + f"Leading {names}",
                   na.PAGE_URL + "go.html?go=" + na.item_id(it), 5 if exceptional else 4)
            print(f"sent BREAKING ({len(c['outlets'])} outlets): {headline}")
        except Exception as e:
            print(f"breaking: could not send: {e}", file=sys.stderr)
    return out


def debug(na):
    """Show what is on the front pages right now and what Claude makes of it (sends nothing)."""
    import time
    now = time.time()
    items = read_fronts(na, now)
    found = [describe(g) for g in cluster(items)]
    print(f"BRK {len(items)} headlines from {len({outlet_key(i['outlet']) for i in items})} outlets; "
          f"{sum(1 for c in found if len(c['outlets']) >= MIN_OUTLETS)} events with {MIN_OUTLETS}+ outlets")
    top = [c for c in found if len(c["outlets"]) >= 3][:10]
    verdicts = {v["n"]: v for v in (ask_claude([c for c in top if len(c["outlets"]) >= MIN_OUTLETS], []) or [])}
    k = 0
    for c in top:
        v = None
        if len(c["outlets"]) >= MIN_OUTLETS:
            v, k = verdicts.get(k), k + 1
        mark = "" if v is None else f" => one_event={v['one_event']} major={v['major']} exceptional={v['exceptional']} [{v['category']}] {v['headline']!r}"
        print(f"BRK {len(c['outlets'])} outlets ({', '.join(c['outlets'][:5])}){mark}")
        for h in c["heads"][:3]:
            print(f"BRK      {h[:110]}")
    return 0
