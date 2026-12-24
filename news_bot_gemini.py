"""Daily India + World news -> Instagram feed + story.
Usage: python news_bot.py make     (research, write, render into out/)
       python news_bot.py publish  (post out/ to Instagram)"""
import base64, html, io, json, os, re, sys, textwrap, time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import zip_longest
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel

TEXT_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-3.8-flash"]  # free tier text quota with fallback
CHECK_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]  # strongest first
CF_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"  # Cloudflare Workers AI free tier
OUT = Path("out")
PUBLISHED = OUT / "published.json"  # what already went to Instagram, so a rerun skips it
FONT = r"C:\Windows\Fonts\arialbd.ttf" if os.name == "nt" else "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
EDITIONS = {"india": ("INDIA", "#FF9933"), "world": ("WORLD", "#2563EB")}
RSS_FEEDS = {
    "india": [
        ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
        ("The Hindu", "https://www.thehindu.com/business/feeder/default.rss"),
        ("Times of India", "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms"),
        ("LiveMint", "https://www.livemint.com/rss/news"),
        ("NDTV", "https://feeds.feedburner.com/ndtvnews-india-news"),
    ],
    "world": [
        ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
        ("The Hindu", "https://www.thehindu.com/news/international/feeder/default.rss"),
        ("NPR", "https://feeds.npr.org/1004/rss.xml"),
    ],
}


class Item(BaseModel):
    lead: str
    sentence: str
    id: int  # number of the RSS headline this story came from


class Post(BaseModel):
    hook: str
    items: list[Item]
    question: str
    hashtags: list[str]
    image_idea: str


class Verdict(BaseModel):
    supported: list[int]  # ids whose claim the source fully backs
    hook_ok: bool


def verify(client, types, post, entries):
    """Second pass: ask a model which claims their own source really backs."""
    claims = {}
    for i in post.items:
        if 0 <= i.id < len(entries):
            claims.setdefault(i.id, f"ID {i.id}\nSOURCE: {entries[i.id]['title']} - {entries[i.id]['summary']}\n"
                                    f"CLAIM: {i.lead}: {i.sentence}")
    prompt = ("You are a strict fact checker. Compare each CLAIM only with its own SOURCE, not with what you know.\n"
              "List an ID in supported only if every fact in the claim is stated by the source. Reject a claim that\n"
              "reverses the outcome, or adds a number, date, name, cause, ranking or next step. When unsure, reject.\n"
              f"hook_ok is true only if the HOOK is backed by the source of ID {post.items[0].id}.\n"
              f"HOOK: {post.hook}\n\n" + "\n\n".join(claims.values()))
    for model in CHECK_MODELS:
        try:
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", response_schema=Verdict))
            return Verdict.model_validate_json(r.text)
        except Exception as e:
            print(f"Fact check with {model} failed: {e}")
            time.sleep(15)
    raise ValueError("fact check unavailable, so nothing is approved")


def is_recent(pub):
    try:
        when = parsedate_to_datetime(pub)
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when <= timedelta(hours=24)


def clean(text):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text or "")).split())


def fetch_rss(edition_key):
    hdr = {"User-Agent": "Mozilla/5.0"}
    by_outlet = {}
    for outlet, url in RSS_FEEDS[edition_key]:
        try:
            r = requests.get(url, headers=hdr, timeout=15)
            r.raise_for_status()
            items = ET.fromstring(r.content).findall(".//item")
            found = []
            for it in items:
                title = clean(it.findtext("title"))
                link = (it.findtext("link") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                if title and link and is_recent(pub):
                    found.append({"outlet": outlet, "title": title, "link": link, "pubDate": pub,
                                  "summary": clean(it.findtext("description"))[:300]})
            print(f"RSS {outlet} {url}: {len(items)} items, {len(found[:10])} used")
            by_outlet.setdefault(outlet, []).extend(found[:10])
        except Exception as e:
            print(f"RSS warn ({outlet} {url}): {e}")
    # take one per outlet in turn, so the cap never cuts a whole outlet
    return [e for row in zip_longest(*by_outlet.values()) for e in row if e]


def pick(items, entries):
    """From the model's ranked list, keep the first 10 that fit the rules."""
    chosen, used, count = [], set(), {}
    for item in items:
        if not 0 <= item.id < len(entries) or item.id in used:
            continue
        outlet = entries[item.id]["outlet"]
        # 155 characters a story keeps the caption under Instagram's 2200
        if count.get(outlet, 0) == 4 or len(item.lead) + len(item.sentence) > 155:
            continue
        chosen.append(item)
        used.add(item.id)
        count[outlet] = count.get(outlet, 0) + 1
    # the hook, question and image are all about the first story, so it must survive
    if len(chosen) < 10 or chosen[0] is not items[0]:
        raise ValueError(f"only {len(chosen)} usable stories, or story 1 was rejected")
    return chosen[:10]


def research(client, types, edition, today, avoid):
    entries = fetch_rss(edition.lower())[:45]
    if len(entries) < 10:
        raise SystemExit(f"{edition}: only {len(entries)} RSS items from the last 24 hours, not publishing")
    headlines = "\n".join(f"{n}. [{e['outlet']}] {e['title']} ({e['pubDate']}) - {e['summary']}"
                          for n, e in enumerate(entries))
    prompt = f"""Today is {today} (India time). From the RSS items below, rank the best 20 {edition} news
stories, most important first. World means outside India. Spread them evenly across the outlets.
Do not repeat these stories: {avoid}
Never invent numbers, quotes, dates or rankings such as "first". Only state what that item's
headline and summary say.
Write like a sharp journalist talking to a smart friend:
plain English, active voice, no hype words. hook: max 80 characters, about story 1.
items: 20; lead = a complete mini headline of 3-7 words that makes sense on its own;
sentence 14-18 words, under 110 characters; id = the number of the RSS item used.
question: one question about story 1. hashtags: exactly 5.
image_idea: a symbolic scene for story 1, with no real people, logos or text.

RSS ITEMS:
{headlines}"""
    last_err = None
    for model in TEXT_MODELS * 2:
        try:
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", response_schema=Post))
            post = Post.model_validate_json(r.text)
            verdict = verify(client, types, post, entries)
            for i in post.items:
                if i.id not in verdict.supported:
                    print(f"Fact check rejected: {i.lead}: {i.sentence}")
            if not verdict.hook_ok or post.items[0].id not in verdict.supported:
                raise ValueError("fact check rejected the hook or story 1")
            post.items = pick([i for i in post.items if i.id in verdict.supported], entries)
            text = caption(post, entries, edition, today)
            break
        except Exception as e:
            print(f"Model {model} failed: {e}")
            last_err = e
            time.sleep(15)  # gives a busy (503) model time to recover
    else:
        raise SystemExit(f"{edition}: all text models failed: {last_err}")
    return post, text, [entries[i.id]["link"] for i in post.items]


def generate_image_cf(prompt):
    account_id = os.environ["CF_ACCOUNT_ID"]
    token = os.environ["CF_API_TOKEN"]
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{CF_IMAGE_MODEL}"
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json={"prompt": prompt},
        timeout=90,
    )
    if not r.ok:
        raise SystemExit(f"Cloudflare AI error ({r.status_code}): {r.text}")
    b64 = r.json()["result"]["image"]
    return Image.open(io.BytesIO(base64.b64decode(b64)))


def caption(post, entries, label, date):
    lines = [f"[{label} EDITION | {date}]", post.hook, "",
             "10 stories you need to know today. 60-second read.", ""]
    lines += [f"{n}. {i.lead}: {i.sentence} ({entries[i.id]['outlet']})" for n, i in enumerate(post.items, 1)]
    lines += ["", post.question, "Save this and send it to a friend who skips long articles.",
              "Image: AI illustration.", "",
              " ".join("#" + h.lstrip("#") for h in post.hashtags[:5])]
    text = "\n".join(lines)
    if len(text) > 2200:
        raise ValueError(f"{label}: caption is {len(text)} characters, Instagram allows 2200")
    return text


def render(art, size, label, color, date, hook, footer, path):
    w, h = size
    img = ImageOps.fit(art.convert("RGB"), size)
    top = h - (900 if h > 1500 else 560)
    shade = Image.new("L", (1, h), 0)
    for y in range(top - 200, h):
        shade.putpixel((0, y), min(235, int(235 * (y - top + 200) / 200)))
    img.paste((18, 20, 23), (0, 0), shade.resize(size))
    d = ImageDraw.Draw(img)
    big, small = ImageFont.truetype(FONT, 62), ImageFont.truetype(FONT, 32)
    badge_y = 260 if h > 1500 else 60  # stories: keep clear of the Instagram header
    badge = f"{label} EDITION  |  {date}"
    d.rectangle((60, badge_y, 100 + d.textlength(badge, small), badge_y + 70), fill=color)
    d.text((80, badge_y + 18), badge, font=small, fill="white")
    d.multiline_text((60, top + 30), textwrap.fill(hook, 22), font=big, fill="#F5F3EE", spacing=16)
    d.text((60, top + 440), footer, font=small, fill=color)
    img.save(path, "JPEG", quality=92)  # the Instagram API accepts JPEG only


def make():
    from google import genai
    from google.genai import types
    client = genai.Client(http_options={"api_version": "v1beta"})  # reads GEMINI_API_KEY; v1beta enables JSON mode for all models
    OUT.mkdir(exist_ok=True)
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    date = now.strftime("%d %b %Y")
    sent = load_published()
    started = {key for key, (label, _) in EDITIONS.items()
               if any(s.startswith(f"[{label} EDITION | {date}]") for s in sent)}
    avoid = []  # stories from the last captions: yesterday's, or today's if already posted
    for key in EDITIONS:
        path = OUT / f"{key}_caption.txt"
        if path.exists():
            old = path.read_text(encoding="utf-8")
            if key in started or date not in old.splitlines()[0]:
                avoid += re.findall(r"^\d+\. (.+)$", old, re.M)
    for key, (label, color) in EDITIONS.items():
        if key in started:
            print(f"{label}: already posted today, keeping the same files")
            continue
        post, text, links = research(client, types, label, date, avoid)
        avoid += [i.lead + ": " + i.sentence for i in post.items]
        art = generate_image_cf(
            f"Matte editorial illustration, dark charcoal mood, main subject centred in "
            f"the upper half, uncluttered dark lower half, no text, no logos, no real people: {post.image_idea}"
        )
        render(art, (1080, 1350), label, color, date, post.hook,
               "TOP 10 IN THE CAPTION", OUT / f"{key}_feed.jpg")
        render(art, (1080, 1920), label, color, date, post.hook,
               "ALL 10 STORIES ON OUR FEED", OUT / f"{key}_story.jpg")
        (OUT / f"{key}_caption.txt").write_text(text, encoding="utf-8")
        (OUT / f"{key}_sources.json").write_text(json.dumps(links, indent=2))


def ig(path, **data):
    data["access_token"] = os.environ["IG_TOKEN"]
    r = requests.post(f"https://graph.facebook.com/v27.0/{os.environ['IG_USER_ID']}/{path}",
                      data=data, timeout=60)
    if not r.ok:
        raise SystemExit(f"Instagram error: {r.text}")
    return r.json()["id"]


def post_media(**data):
    cid = ig("media", **data)
    for _ in range(30):
        status = requests.get(f"https://graph.facebook.com/v27.0/{cid}", timeout=60, params={
            "fields": "status_code", "access_token": os.environ["IG_TOKEN"]}).json()
        if status.get("status_code") == "FINISHED":
            return ig("media_publish", creation_id=cid)
        time.sleep(5)
    raise SystemExit(f"Instagram did not finish processing: {status}")


def load_published():
    return json.loads(PUBLISHED.read_text()) if PUBLISHED.exists() else []


def publish():
    base = os.environ["BASE_URL"]  # public URL of the out/ folder
    for key in EDITIONS:
        text = (OUT / f"{key}_caption.txt").read_text(encoding="utf-8")
        for kind, data in (("feed", {"caption": text}), ("story", {"media_type": "STORIES"})):
            mark = f"{text.splitlines()[0]} {kind}"
            sent = load_published()
            if mark in sent:
                print(f"Already posted: {mark}")
                continue
            post_media(image_url=f"{base}/{key}_{kind}.jpg", **data)
            PUBLISHED.write_text(json.dumps((sent + [mark])[-40:], indent=2))


if __name__ == "__main__":
    {"make": make, "publish": publish}[sys.argv[1]]()
