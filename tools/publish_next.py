#!/usr/bin/env python3
"""Publish the next blog post waiting in blog-queue/.

How it works (run once a week by .github/workflows/publish-weekly.yml):
  1. Finds the oldest Word document (.docx) in blog-queue/.
  2. Converts it to a web page in blog/, using tools/post-template.html.
  3. Uses the photo with the same name (jpg, jpeg, png, webp or heic) as the
     cover, resized and saved in assets/blog/. No photo -> a soft lotus cover.
  4. Adds a card for it at the top of blog.html and turns on the Blog links.
  5. Removes the .docx and photo from blog-queue/.

Options:
  --dry-run    build everything into a temporary copy and change nothing
  --force      publish now even if it is not Wednesday 7 am Pacific
"""
import datetime as dt
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE = os.path.join(ROOT, "blog-queue")
LOG = os.path.join(ROOT, "tools", "published.json")
TZ = ZoneInfo("America/Los_Angeles")
RELEASE_WEEKDAYS = (2, 6)  # Wednesday and Sunday (Monday is 0)
RELEASE_HOUR = 7
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")
DEFAULT_COVER = "/assets/blog/default-cover.jpg"


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw).stdout


def slugify(text):
    text = text.lower().replace("&", " and ").replace("’", "").replace("'", "")
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "post"


def strip_number(name):
    # "01 - Love of Self" / "1. Love of Self" / "2_Self as Love" -> title without the number
    return re.sub(r"^\s*\d+\s*[-._)]*\s*", "", name).strip() or name


def added_time(path):
    """When the file first arrived in the repository (falls back to file time)."""
    try:
        out = run(["git", "log", "--diff-filter=A", "--follow", "--format=%ct", "--", path], cwd=ROOT).split()
        if out:
            return int(out[-1])
    except Exception:
        pass
    return int(os.path.getmtime(path))


def next_in_queue():
    if not os.path.isdir(QUEUE):
        return None
    docs = [f for f in os.listdir(QUEUE) if f.lower().endswith(".docx") and not f.startswith("~$")]
    if not docs:
        return None
    docs.sort(key=lambda f: (added_time(os.path.join(QUEUE, f)), f.lower()))
    return os.path.join(QUEUE, docs[0])


def find_image(doc_path):
    base = os.path.splitext(os.path.basename(doc_path))[0].lower()
    for f in os.listdir(QUEUE):
        stem, ext = os.path.splitext(f)
        if stem.lower() == base and ext.lower() in IMAGE_EXTS:
            return os.path.join(QUEUE, f)
    return None


def docx_to_html(path):
    full = run(["pandoc", path, "-f", "docx", "-t", "html5", "-s", "--wrap=none",
                "--metadata", "pagetitle=post"])
    # A paragraph in Word's "Title" style becomes the post title
    m = re.search(r'<h1 class="title">(.*?)</h1>', full, re.S)
    body = full[full.index("<body>") + 6: full.index("</body>")]
    body = re.sub(r'<header id="title-block-header">.*?</header>', "", body, flags=re.S)
    if m:
        body = f"<h1>{m.group(1)}</h1>" + body
    body = re.sub(r"<img[^>]*>", "", body)  # pictures inside the document are not used
    body = re.sub(r"<p>\s*</p>", "", body)
    return body.strip()


def text_of(fragment):
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def shape_body(body, fallback_title):
    # Title: the first Heading 1 (or a "Title" style paragraph), else the file name
    title = fallback_title
    m = re.match(r"\s*<h1[^>]*>(.*?)</h1>", body, re.S)
    if m:
        title = text_of(m.group(1)) or fallback_title
        body = body[m.end():]
    # If the same title also appears as the first heading, don't show it twice
    m = re.match(r"\s*<h[12][^>]*>(.*?)</h[12]>", body, re.S)
    if m and text_of(m.group(1)).lower() == title.lower():
        body = body[m.end():]
    # Headings inside the post: Heading 1 -> section heading, Heading 2 -> sub-heading
    body = re.sub(r"<(/?)h2([^>]*)>", r"<\1h3\2>", body)
    body = re.sub(r"<(/?)h1([^>]*)>", r"<\1h2\2>", body)
    # Pandoc adds ids to headings; keep the page tidy
    body = re.sub(r'<(h[23]) id="[^"]*"', r"<\1", body)
    # "A practice for this week" section -> gold practice box to the end of the post
    m = re.search(r"<h[23][^>]*>\s*(A practice[^<]*)</h[23]>", body, re.I)
    if m:
        heading = html.escape(text_of(m.group(1)))
        words = heading.split(" ", 2)
        h3 = heading
        if len(words) == 3:
            h3 = f"{words[0]} {words[1]} <em>{words[2]}</em>"
        body = body[: m.start()] + f'<aside class="practice"><h3>{h3}</h3>' + body[m.end():] + "</aside>"
    # Closing blessing gets the gentle italic style
    body = re.sub(r"<p>((?:I honor you\.)?[^<]*And so it is\.?)</p>", r'<p class="closing">\1</p>', body)
    return title, body.strip()


def title_html(title):
    t = html.escape(title)
    if ":" in t:
        a, b = t.split(":", 1)
        return f"{a}: <em>{b.strip()}</em>"
    return t


def excerpt(body, words=34):
    paras = re.findall(r"<p>(.*?)</p>", body, re.S)
    text = " ".join(text_of(p) for p in paras[:2])
    w = text.split()
    out = " ".join(w[:words])
    return out + ("…" if len(w) > words else "")


def save_cover(src, slug, dest_root):
    from PIL import Image, ImageOps
    if src.lower().endswith((".heic", ".heif")):
        import pillow_heif
        pillow_heif.register_heif_opener()
    os.makedirs(os.path.join(dest_root, "assets", "blog"), exist_ok=True)
    im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
    if im.width > 1600:
        im = im.resize((1600, round(im.height * 1600 / im.width)), Image.LANCZOS)
    rel = f"assets/blog/{slug}.jpg"
    im.save(os.path.join(dest_root, rel), quality=85, optimize=True, progressive=True)
    return "/" + rel


def turn_on_blog_links(dest_root):
    nav = '<!--BLOG-LINK--><a href="/blog.html">Blog</a><!--/BLOG-LINK-->'
    foot = '<!--BLOG-FOOT--><a href="/blog.html">Blog</a><!--/BLOG-FOOT-->'
    files = [os.path.join(dest_root, f) for f in os.listdir(dest_root) if f.endswith(".html")]
    bdir = os.path.join(dest_root, "blog")
    if os.path.isdir(bdir):
        files += [os.path.join(bdir, f) for f in os.listdir(bdir) if f.endswith(".html")]
    files.append(os.path.join(dest_root, "tools", "post-template.html"))
    for f in files:
        s = open(f, encoding="utf-8").read()
        t = re.sub(r"<!--BLOG-LINK-->.*?<!--/BLOG-LINK-->", nav, s, flags=re.S)
        t = re.sub(r"<!--BLOG-FOOT-->.*?<!--/BLOG-FOOT-->", foot, t, flags=re.S)
        if t != s:
            open(f, "w", encoding="utf-8").write(t)


def update_latest_link(dest_root, slug, title):
    """Point the home page's "Latest blog post" button at the newest post."""
    path = os.path.join(dest_root, "index.html")
    if not os.path.exists(path):
        return
    short = html.escape(title.split(":")[0].strip() or title)
    link = (f'<!--LATEST-POST--><a class="latest" href="/blog/{slug}.html">'
            '<span class="lotus-ico" aria-hidden="true"></span>'
            f'<span>Latest blog post: <em>{short}</em></span>'
            '<span class="arr" aria-hidden="true">&rarr;</span></a><!--/LATEST-POST-->')
    s = open(path, encoding="utf-8").read()
    t = re.sub(r"<!--LATEST-POST-->.*?<!--/LATEST-POST-->", lambda m: link, s, flags=re.S)
    if t != s:
        open(path, "w", encoding="utf-8").write(t)


def update_home_feature(dest_root, slug, cover, alt, meta, title, desc):
    """Show the newest post in the home page's "From the blog" section."""
    path = os.path.join(dest_root, "index.html")
    if not os.path.exists(path):
        return
    block = (f'<!--LATEST-FEATURE--><a class="bf-card" href="/blog/{slug}.html">\n'
             f'        <span class="bf-img"><img src="{cover}" alt="{alt}" loading="lazy"></span>\n'
             '        <span class="bf-body">\n'
             '          <span class="bf-label">Latest reflection</span>\n'
             f'          <span class="bf-meta">{meta}</span>\n'
             f'          <h3>{title_html(title)}</h3>\n'
             f'          <p>{html.escape(desc)}</p>\n'
             '          <span class="bf-more">Read the reflection &rarr;</span>\n'
             '        </span>\n'
             '      </a><!--/LATEST-FEATURE-->')
    s = open(path, encoding="utf-8").read()
    t = re.sub(r"<!--LATEST-FEATURE-->.*?<!--/LATEST-FEATURE-->", lambda m: block, s, flags=re.S)
    if t != s:
        open(path, "w", encoding="utf-8").write(t)


SITE = "https://veronicasilva.org"


def build_feed(dest_root, log):
    """Write feed.xml (RSS) from the cards on blog.html, newest first.
    Email services (MailerLite, Mailchimp, Kit, follow.it...) read this to email subscribers."""
    import email.utils
    b = open(os.path.join(dest_root, "blog.html"), encoding="utf-8").read()
    dates = {e["url"].rstrip("/"): e["date"] for e in log}
    items = []
    for m in re.finditer(r'<a class="post-card[^"]*" href="([^"]+)">\s*<span class="img"><img src="([^"]+)"[^>]*></span>'
                         r'\s*<span class="body">\s*<span class="meta">.*?</span>\s*<h2>(.*?)</h2>\s*<p>(.*?)</p>', b, re.S):
        href, img, title, desc = m.groups()
        url = SITE + href.replace(".html", "")
        d = dates.get(href.replace(".html", ""))
        pub = ""
        if d:
            day = dt.datetime.fromisoformat(d).replace(hour=7, tzinfo=TZ)
            pub = f"<pubDate>{email.utils.format_datetime(day)}</pubDate>"
        t = html.escape(text_of(title))
        items.append(f"""  <item>
    <title>{t}</title>
    <link>{url}</link>
    <guid isPermaLink="true">{url}</guid>
    {pub}
    <description>{html.escape(text_of(desc))}</description>
    <enclosure url="{SITE + img}" type="image/jpeg" length="0"/>
  </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
<channel>
  <title>Reflections on the journey | Rev. Veronica Silva</title>
  <link>{SITE}/blog</link>
  <atom:link href="{SITE}/feed.xml" rel="self" type="application/rss+xml"/>
  <description>Stories, teachings and simple practices from Rev. Veronica Silva's talks, for finding your way back to love.</description>
  <language>en-us</language>
{chr(10).join(items)}
</channel>
</rss>
"""
    open(os.path.join(dest_root, "feed.xml"), "w", encoding="utf-8").write(feed)


def is_release_time(now):
    return now.weekday() in RELEASE_WEEKDAYS and now.hour >= RELEASE_HOUR


def main():
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    now = dt.datetime.now(TZ)
    log = json.load(open(LOG)) if os.path.exists(LOG) else []

    if not force:
        if not is_release_time(now):
            print(f"Not release time yet ({now:%A %H:%M} Pacific). Nothing to do.")
            return
        if any(e.get("date") == now.date().isoformat() for e in log):
            print("A post was already published today. Nothing to do.")
            return

    doc = next_in_queue()
    if not doc:
        print("blog-queue is empty. Nothing to publish this week.")
        return

    dest = ROOT
    if dry:
        dest = tempfile.mkdtemp(prefix="blog-dry-")
        shutil.copytree(ROOT, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))

    name = strip_number(os.path.splitext(os.path.basename(doc))[0])
    title, body = shape_body(docx_to_html(doc), name)
    slug = slugify(name)  # web address comes from the file name, e.g. "Love of Self.docx" -> /blog/love-of-self
    # never overwrite an existing post
    base_slug, n = slug, 2
    while os.path.exists(os.path.join(dest, "blog", f"{slug}.html")):
        slug, n = f"{base_slug}-{n}", n + 1

    words = len(text_of(body).split())
    minutes = max(1, math.ceil(words / 220))
    date_txt = f"{now:%B} {now.day}, {now.year}"
    meta = f"{date_txt} &middot; {minutes} min read"
    desc = excerpt(body)

    img = find_image(doc)
    cover = save_cover(img, slug, dest) if img else DEFAULT_COVER
    alt = html.escape(title)

    tpl = open(os.path.join(dest, "tools", "post-template.html"), encoding="utf-8").read()
    page = (tpl.replace("{{TITLE_PLAIN}}", html.escape(title))
               .replace("{{TITLE_HTML}}", title_html(title))
               .replace("{{DESC}}", html.escape(desc))
               .replace("{{META}}", meta)
               .replace("{{IMAGE}}", cover)
               .replace("{{ALT}}", alt)
               .replace("{{BODY}}", body))
    os.makedirs(os.path.join(dest, "blog"), exist_ok=True)
    open(os.path.join(dest, "blog", f"{slug}.html"), "w", encoding="utf-8").write(page)

    card = f'''
      <a class="post-card reveal" href="/blog/{slug}.html">
        <span class="img"><img src="{cover}" alt="{alt}" loading="lazy"></span>
        <span class="body">
          <span class="meta">{meta}</span>
          <h2>{title_html(title)}</h2>
          <p>{html.escape(desc)}</p>
          <span class="more">Read the reflection &rarr;</span>
        </span>
      </a>'''
    bpath = os.path.join(dest, "blog.html")
    b = open(bpath, encoding="utf-8").read()
    b = b.replace("<!--POSTS:START-->", "<!--POSTS:START-->" + card, 1)
    b = re.sub(r"<!--EMPTY-->.*?<!--/EMPTY-->", "", b, flags=re.S)
    open(bpath, "w", encoding="utf-8").write(b)

    turn_on_blog_links(dest)
    update_latest_link(dest, slug, title)
    update_home_feature(dest, slug, cover, alt, meta, title, desc)

    if dry:
        print(f"DRY RUN: would publish '{title}' as /blog/{slug} ({minutes} min read, cover {cover}).")
        print(f"Preview files are in {dest}")
        return

    os.remove(doc)
    if img:
        os.remove(img)
    log.append({"date": now.date().isoformat(), "title": title, "url": f"/blog/{slug}"})
    json.dump(log, open(LOG, "w"), indent=2)
    build_feed(dest, log)
    print(f"Published '{title}' as /blog/{slug}.")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as fh:
        fh.write(f"title={title}\n")


if __name__ == "__main__":
    main()
