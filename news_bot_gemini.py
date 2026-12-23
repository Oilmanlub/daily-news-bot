"""Daily India + World news -> Instagram feed + story.
Usage: python news_bot.py make     (research, write, render into out/)
       python news_bot.py publish  (post out/ to Instagram)"""
import base64, io, json, os, sys, textwrap, time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel

TEXT_MODELS = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-3.8-flash"]  # free tier text quota with fallback
CF_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"  # Cloudflare Workers AI free tier
OUT = Path("out")
FONT = r"C:\Windows\Fonts\arialbd.ttf" if os.name == "nt" else "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
EDITIONS = {"india": ("INDIA", "#FF9933"), "world": ("WORLD", "#2563EB")}
RSS_FEEDS = {
    "india": [
        ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
        ("The Hindu", "https://www.thehindu.com/business/feeder/default.rss"),
        ("Indian Express", "https://indianexpress.com/section/india/feed/"),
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
    source: str


class Post(BaseModel):
    hook: str
    items: list[Item]
    question: str
    hashtags: list[str]
    image_idea: str


def fetch_rss(edition_key):
    hdr = {"User-Agent": "Mozilla/5.0"}
    entries = []
    for outlet, url in RSS_FEEDS[edition_key]:
        try:
            r = requests.get(url, headers=hdr, timeout=15)
            root = ET.fromstring(r.content)
            for it in root.findall(".//item")[:10]:
                title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                if title and link:
                    entries.append({"outlet": outlet, "title": title, "link": link, "pubDate": pub})
        except Exception as e:
            print(f"RSS warn ({outlet}): {e}")
    return entries


def research(client, types, edition, today, avoid):
    edition_key = edition.lower()
    entries = fetch_rss(edition_key)
    if len(entries) < 10:
        raise SystemExit(f"{edition}: only fetched {len(entries)} RSS items, not publishing")
    headlines = "\n".join(f"- [{e['outlet']}] {e['title']} ({e['pubDate']}) | {e['link']}" for e in entries[:45])
    prompt = f"""Today is {today} (India time). From the RSS headlines below, pick the top 10 {edition} news
stories from the last 24 hours. World means outside India.
Do not repeat these stories: {avoid}
Never invent numbers, quotes or dates. Only use facts supported by the headlines below.
Write like a sharp journalist talking to a smart friend:
plain English, active voice, no hype words. hook: max 80 characters, about story 1.
items: exactly 10; lead 3-5 words; sentence 18-26 words; source = outlet name from the list.
question: one question about story 1. hashtags: exactly 5.
image_idea: a symbolic scene for story 1, with no real people, logos or text.

RSS HEADLINES:
{headlines}"""
    r = None
    last_err = None
    for model in TEXT_MODELS:
        try:
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", response_schema=Post))
            break
        except Exception as e:
            print(f"Model {model} failed: {e}")
            last_err = e
            time.sleep(3)
    if r is None:
        raise SystemExit(f"{edition}: all text models failed: {last_err}")
    post = Post.model_validate_json(r.text)
    links = list(dict.fromkeys(e["link"] for e in entries[:45]))
    if len(post.items) != 10 or not links:
        raise SystemExit(f"{edition}: need 10 items and real RSS links, not publishing")
    return post, links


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


def caption(post, label, date):
    lines = [f"[{label} EDITION | {date}]", post.hook, "",
             "10 stories you need to know today. 60-second read.", ""]
    lines += [f"{n}. {i.lead}: {i.sentence} ({i.source})" for n, i in enumerate(post.items, 1)]
    lines += ["", post.question, "Save this and send it to a friend who skips long articles.",
              "Image: AI illustration.", "",
              " ".join("#" + h.lstrip("#") for h in post.hashtags[:5])]
    text = "\n".join(lines)
    if len(text) > 2200:
        raise SystemExit(f"{label}: caption is {len(text)} characters, Instagram allows 2200")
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
    avoid = []
    for key, (label, color) in EDITIONS.items():
        post, links = research(client, types, label, date, avoid)
        avoid = [i.lead + ": " + i.sentence for i in post.items]
        art = generate_image_cf(
            f"Matte editorial illustration, dark charcoal mood, main subject centred in "
            f"the upper half, uncluttered dark lower half, no text, no logos, no real people: {post.image_idea}"
        )
        render(art, (1080, 1350), label, color, date, post.hook,
               "TOP 10 IN THE CAPTION", OUT / f"{key}_feed.jpg")
        render(art, (1080, 1920), label, color, date, post.hook,
               "ALL 10 STORIES ON OUR FEED", OUT / f"{key}_story.jpg")
        (OUT / f"{key}_caption.txt").write_text(caption(post, label, date), encoding="utf-8")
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


def publish():
    base = os.environ["BASE_URL"]  # public URL of the out/ folder
    for key in EDITIONS:
        text = (OUT / f"{key}_caption.txt").read_text(encoding="utf-8")
        post_media(image_url=f"{base}/{key}_feed.jpg", caption=text)
        post_media(image_url=f"{base}/{key}_story.jpg", media_type="STORIES")


if __name__ == "__main__":
    {"make": make, "publish": publish}[sys.argv[1]]()
