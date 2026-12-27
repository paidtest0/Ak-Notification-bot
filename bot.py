import html
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlparse

import aiohttp
import feedparser
from bs4 import BeautifulSoup
from pymongo import MongoClient
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

# ================= CONFIGURATION =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID") or 0)
CHANNEL_ID = os.environ.get("CHANNEL_ID", "").strip()
MONGO_URI = os.environ.get("MONGO_URI", "").strip()
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL") or 30)
# =================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# RAM Cache: { site_key: {"mode": "rss|wp_json|sitemap|html", "fetch_url": "..."} }
CACHED_SITES = {}
CACHED_SEEN = set()

sites_col = None
seen_col = None

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# ================= RENDER KEEP-ALIVE WEB SERVER =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Advance Telegram Monitor Bot is Running!")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_web_server():
    port = int(os.environ.get("PORT") or 10000)
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    logger.info(f"HTTP server listening on port {port}")
    server.serve_forever()


# ================= MONGODB FUNCTIONS =================
def init_db():
    global sites_col, seen_col
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=15000)
    client.admin.command("ping")

    db = client["tg_monitor_db"]
    sites_col = db["sites"]
    seen_col = db["seen_posts"]

    for doc in sites_col.find({}):
        key = doc["_id"]
        CACHED_SITES[key] = {
            "mode": doc.get("mode", "rss"),
            "fetch_url": doc.get("fetch_url", key),
        }

    CACHED_SEEN.update(doc["_id"] for doc in seen_col.find({}, {"_id": 1}))
    logger.info(f"MongoDB Connected! {len(CACHED_SITES)} sites, {len(CACHED_SEEN)} posts")


def add_site_db(site_key, mode, fetch_url):
    CACHED_SITES[site_key] = {"mode": mode, "fetch_url": fetch_url}
    sites_col.update_one(
        {"_id": site_key},
        {"$set": {"_id": site_key, "mode": mode, "fetch_url": fetch_url}},
        upsert=True,
    )


def remove_site_db(query):
    query = query.strip().rstrip("/")
    target = None
    for key, info in CACHED_SITES.items():
        if key.rstrip("/") == query or info["fetch_url"].rstrip("/") == query or query in key:
            target = key
            break
    if not target:
        return None
    CACHED_SITES.pop(target, None)
    sites_col.delete_one({"_id": target})
    return target


def mark_post_seen(link):
    if link in CACHED_SEEN:
        return
    CACHED_SEEN.add(link)
    seen_col.update_one({"_id": link}, {"$set": {"_id": link}}, upsert=True)


# ================= HELPERS & PARSERS =================
def clean_html(raw_html, limit=400):
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    return text[:limit] + "..." if len(text) > limit else text


def clean_domain(netloc):
    return netloc.lower().removeprefix("www.")


def extract_urls(raw_url):
    raw_url = raw_url.strip()
    if not raw_url.startswith(("http://", "https://")):
        raw_url = "https://" + raw_url
    parsed = urlparse(raw_url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    return raw_url.rstrip("/"), root


def is_cloudflare_block(status, text):
    lower = text.lower()
    if status in (403, 503) and (
        "cloudflare" in lower
        or "just a moment" in lower
        or "cf-browser-verification" in lower
        or "enable javascript and cookies" in lower
    ):
        return True
    return False


async def fetch_raw(session, url):
    try:
        async with session.get(
            url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=15), allow_redirects=True
        ) as resp:
            text = await resp.text(errors="ignore")
            return resp.status, str(resp.url), text, None
    except Exception as e:
        return 0, url, "", str(e)


def parse_rss_entries(text):
    parsed = feedparser.parse(text)
    items = []
    for entry in parsed.entries[:15]:
        link = entry.get("link")
        if not link:
            continue
        items.append({
            "title": entry.get("title", "New Post"),
            "link": link,
            "summary": clean_html(entry.get("summary", "") or entry.get("description", "")),
            "published": entry.get("published", ""),
        })
    return items


def parse_wp_json_entries(text):
    try:
        data = json.loads(text)
        if not isinstance(data, list):
            return []
        items = []
        for post in data[:15]:
            link = post.get("link")
            title_obj = post.get("title", {})
            title = clean_html(title_obj.get("rendered", "")) if isinstance(title_obj, dict) else str(title_obj)
            excerpt_obj = post.get("excerpt", {})
            summary = clean_html(excerpt_obj.get("rendered", "")) if isinstance(excerpt_obj, dict) else ""
            if link and title:
                items.append({
                    "title": title,
                    "link": link,
                    "summary": summary,
                    "published": post.get("date", ""),
                })
        return items
    except Exception:
        return []


def parse_sitemap_entries(text, root):
    soup = BeautifulSoup(text, "html.parser")
    items = []
    root_clean = root.rstrip("/")
    for url_tag in soup.find_all("url"):
        loc_tag = url_tag.find("loc")
        if not loc_tag:
            continue
        loc = loc_tag.get_text(strip=True)
        if not loc or loc.rstrip("/") == root_clean:
            continue
        lastmod_tag = url_tag.find("lastmod")
        lastmod = lastmod_tag.get_text(strip=True) if lastmod_tag else ""
        slug = loc.rstrip("/").split("/")[-1].replace("-", " ").title()
        items.append({
            "title": slug or "New Post",
            "link": loc,
            "summary": "",
            "published": lastmod,
        })
    if items and any(i["published"] for i in items):
        items.sort(key=lambda x: x["published"], reverse=True)
    return items[:15]


def extract_link_title(a_tag, parsed_url):
    title = a_tag.get("title") or a_tag.get_text(" ", strip=True)
    if not title or len(title.strip()) < 4:
        img = a_tag.find("img")
        if img:
            title = img.get("alt") or img.get("title") or ""
    title = " ".join((title or "").split())
    if len(title) < 4:
        slug = parsed_url.path.strip("/").split("/")[-1]
        if len(slug) >= 6 and "-" in slug:
            title = slug.replace("-", " ").title()
    return title


def parse_html_entries(text, base_url):
    soup = BeautifulSoup(text, "html.parser")
    base_dom = clean_domain(urlparse(base_url).netloc)
    skip_words = (
        "/category/", "/tag/", "/author/", "/page/", "/genre/", "/year/",
        "/actor/", "/director/", "/contact", "/privacy", "/dmca", "/about",
        "/terms", "/login", "/register", "wp-login", "wp-content", "/feed",
        "javascript:", "mailto:", "tel:", "#"
    )

    def collect_from_tags(tags, require_slug=False):
        found = []
        seen = set()
        for a in tags:
            if a.find_parent(["nav", "footer"]):
                continue
            href = (a.get("href") or "").strip()
            if not href or any(sw in href.lower() for sw in skip_words):
                continue
            full_url = urljoin(base_url, href)
            parsed = urlparse(full_url)
            if parsed.scheme not in ("http", "https") or clean_domain(parsed.netloc) != base_dom:
                continue
            path_clean = parsed.path.strip("/")
            if not path_clean and not parsed.query:
                continue
            if require_slug and len(path_clean) < 8 and "-" not in path_clean and not parsed.query:
                continue

            title = extract_link_title(a, parsed)
            if len(title) < 5 or full_url in seen:
                continue
            seen.add(full_url)
            found.append({
                "title": title[:150],
                "link": full_url,
                "summary": "",
                "published": "",
            })
            if len(found) >= 15:
                break
        return found

    # Tier 1: <article> cards
    art_links = []
    for art in soup.find_all("article"):
        a_tag = art.select_one("h1 a, h2 a, h3 a, h4 a") or art.find("a", href=True)
        if a_tag:
            art_links.append(a_tag)
    items = collect_from_tags(art_links)
    if len(items) >= 2:
        return items

    # Tier 2: Headings (h1-h5)
    head_links = soup.select("h1 a, h2 a, h3 a, h4 a, h5 a")
    items = collect_from_tags(head_links)
    if len(items) >= 2:
        return items

    # Tier 3: Universal Grid/Card Links (images/divs inside <a>)
    all_links = soup.find_all("a", href=True)
    items = collect_from_tags(all_links, require_slug=True)
    return items


# ================= 5-LAYER AUTO DETECTOR =================
async def smart_detect_site(raw_url):
    given_url, root = extract_urls(raw_url)

    async with aiohttp.ClientSession() as session:
        # Direct RSS/XML link agar diya ho
        if given_url.endswith((".xml", ".rss", "/feed")):
            status, final_url, text, _ = await fetch_raw(session, given_url)
            if status == 200:
                items = parse_rss_entries(text)
                if items:
                    return root, "rss", final_url, items, "Direct RSS Feed"

        # Homepage fetch
        status, final_home, home_html, err = await fetch_raw(session, root)
        if err:
            return None, None, None, [], f"Connection Error: {err}"
        if is_cloudflare_block(status, home_html):
            return None, None, None, [], f"Cloudflare Bot Protection (HTTP {status})"

        parsed_home = urlparse(final_home)
        actual_root = f"{parsed_home.scheme}://{parsed_home.netloc}"

        # Layer 1 & 2: RSS Auto-discovery + Standard feeds
        feed_candidates = []
        soup_home = BeautifulSoup(home_html, "html.parser") if home_html else None
        if soup_home:
            for link_tag in soup_home.find_all("link", rel=lambda r: r and "alternate" in r):
                ltype = (link_tag.get("type") or "").lower()
                if "rss" in ltype or "atom" in ltype or "xml" in ltype:
                    href = link_tag.get("href")
                    if href:
                        feed_candidates.append(urljoin(final_home, href))

        feed_candidates.extend([
            f"{actual_root}/feed/",
            f"{actual_root}/rss/",
            f"{actual_root}/atom.xml",
            f"{actual_root}/feed.xml",
        ])

        for f_url in dict.fromkeys(feed_candidates):
            st, f_final, f_text, _ = await fetch_raw(session, f_url)
            if st == 200:
                items = parse_rss_entries(f_text)
                if items:
                    return actual_root, "rss", f_final, items, "RSS Feed Detected"

        # Layer 3: WordPress REST API
        wp_url = f"{actual_root}/wp-json/wp/v2/posts?per_page=10"
        st, wp_final, wp_text, _ = await fetch_raw(session, wp_url)
        if st == 200:
            items = parse_wp_json_entries(wp_text)
            if items:
                return actual_root, "wp_json", wp_final, items, "WordPress JSON API Detected"

        # Layer 4: Sitemaps (robots.txt + standard paths)
        sitemap_candidates = []
        r_st, _, r_text, _ = await fetch_raw(session, f"{actual_root}/robots.txt")
        if r_st == 200 and r_text:
            for line in r_text.splitlines():
                if line.lower().startswith("sitemap:"):
                    sm_u = line.split(":", 1)[1].strip()
                    if sm_u:
                        sitemap_candidates.append(sm_u)

        sitemap_candidates.extend([
            f"{actual_root}/post-sitemap.xml",
            f"{actual_root}/sitemap-posts.xml",
            f"{actual_root}/sitemap.xml",
        ])

        for sm_url in dict.fromkeys(sitemap_candidates):
            st, sm_final, sm_text, _ = await fetch_raw(session, sm_url)
            if st == 200:
                if "<sitemapindex" in sm_text.lower():
                    sm_soup = BeautifulSoup(sm_text, "html.parser")
                    all_locs = [t.get_text(strip=True) for t in sm_soup.find_all("loc") if t.get_text(strip=True)]
                    preferred = [u for u in all_locs if any(k in u.lower() for k in ("post", "movie", "blog", "article", "news"))]
                    if not preferred:
                        preferred = [u for u in all_locs if not any(k in u.lower() for k in ("category", "tag", "author", "page", "image"))]
                    if preferred:
                        st2, sm2_final, sm2_text, _ = await fetch_raw(session, preferred[-1])
                        if st2 == 200:
                            items = parse_sitemap_entries(sm2_text, actual_root)
                            if items:
                                return actual_root, "sitemap", sm2_final, items, "Sitemap XML Detected"
                else:
                    items = parse_sitemap_entries(sm_text, actual_root)
                    if items:
                        return actual_root, "sitemap", sm_final, items, "Sitemap XML Detected"

        # Layer 5: Universal HTML Scraper
        if status == 200 and home_html:
            items = parse_html_entries(home_html, final_home)
            if len(items) >= 2:
                return actual_root, "html", final_home, items, "Smart HTML Scraper Mode"

        # Exact Diagnostics agar kuch na mile
        page_title = "N/A"
        total_a = 0
        if soup_home:
            t_tag = soup_home.find("title")
            if t_tag:
                page_title = t_tag.get_text(strip=True)[:80]
            total_a = len(soup_home.find_all("a", href=True))

        diag = (
            f"Koi post detect nahi hui.\n"
            f"• HTTP Status: {status}\n"
            f"• Page Title: {page_title}\n"
            f"• HTML Size: {len(home_html)} bytes\n"
            f"• Total Links Found: {total_a}"
        )
        return None, None, None, [], diag


async def fetch_by_mode(session, site_key, mode, fetch_url):
    status, final_url, text, _ = await fetch_raw(session, fetch_url)
    if status != 200 or not text:
        return []
    if mode == "rss":
        return parse_rss_entries(text)
    if mode == "wp_json":
        return parse_wp_json_entries(text)
    if mode == "sitemap":
        return parse_sitemap_entries(text, site_key)
    if mode == "html":
        return parse_html_entries(text, final_url)
    return []


# ================= BOT COMMANDS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    msg = (
        "👋 <b>Advance Website Monitor Bot Ready Hai!</b>\n\n"
        "<b>Commands:</b>\n"
        "• <code>/add https://example.com</code> - Website add karein\n"
        "• <code>/test https://example.com</code> - Bina add kiye check karein\n"
        "• <code>/list</code> - Added websites dekhein\n"
        "• <code>/remove https://example.com</code> - Website hatayein\n"
        "• <code>/check</code> - Abhi turant sabhi sites check karein"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def test_website(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/test https://website.com</code>", parse_mode=ParseMode.HTML)
        return

    status_msg = await update.message.reply_text("🧪 Website ko 5 tariko se scan kiya ja raha hai...")
    site_key, mode, fetch_url, items, info = await smart_detect_site(context.args[0])

    if not site_key:
        await status_msg.edit_text(f"❌ <b>Failed!</b>\n📌 <b>Diagnostics:</b>\n{html.escape(info)}", parse_mode=ParseMode.HTML)
        return

    latest = items[0]
    await status_msg.edit_text(
        f"✅ <b>Site Supported Hai!</b>\n"
        f"🌐 Site: <code>{html.escape(site_key)}</code>\n"
        f"⚙️ Mode: <b>{mode.upper()}</b> ({html.escape(info)})\n"
        f"📰 Posts Found: {len(items)}\n"
        f"📌 Latest: {html.escape(latest['title'])}\n"
        f"🔗 {latest['link']}\n\n"
        f"Add karne ke liye bhejein:\n<code>/add {html.escape(site_key)}</code>",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def add_website(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/add https://website.com</code>", parse_mode=ParseMode.HTML)
        return

    status_msg = await update.message.reply_text("🔍 Advance scan chal raha hai (RSS / API / Sitemap / HTML)...")
    site_key, mode, fetch_url, items, info = await smart_detect_site(context.args[0])

    if not site_key:
        await status_msg.edit_text(
            f"❌ <b>Website Add Nahi Ho Payi</b>\n"
            f"📌 <b>Diagnostics:</b>\n{html.escape(info)}",
            parse_mode=ParseMode.HTML,
        )
        return

    add_site_db(site_key, mode, fetch_url)
    for item in items:
        mark_post_seen(item["link"])

    latest_title = html.escape(items[0]["title"])
    await status_msg.edit_text(
        f"✅ <b>Website Add Ho Gayi!</b>\n"
        f"🌐 Site: <code>{html.escape(site_key)}</code>\n"
        f"⚙️ Mode: <b>{mode.upper()}</b> ({html.escape(info)})\n"
        f"📌 Latest Post: {latest_title}\n\n"
        f"Ab naya post aate hi turant channel par link aa jayega.",
        parse_mode=ParseMode.HTML,
    )


async def list_websites(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not CACHED_SITES:
        await update.message.reply_text("Abhi koi website add nahi hai.")
        return

    lines = [
        f"{i+1}. <code>{html.escape(k)}</code> [<b>{v['mode'].upper()}</b>]"
        for i, (k, v) in enumerate(sorted(CACHED_SITES.items()))
    ]
    await update.message.reply_text("📋 <b>Monitored Websites:</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


async def remove_website(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/remove website.com</code>", parse_mode=ParseMode.HTML)
        return

    removed = remove_site_db(context.args[0])
    if removed:
        await update.message.reply_text(f"🗑 Removed: <code>{html.escape(removed)}</code>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("❌ Ye website list me nahi mili. <code>/list</code> dekhein.", parse_mode=ParseMode.HTML)


async def manual_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    msg = await update.message.reply_text("🔄 Sabhi websites abhi check ki ja rahi hain...")
    sent_count = await run_check_cycle(context)
    await msg.edit_text(f"✅ Check complete! Naye posts bheje gaye: <b>{sent_count}</b>", parse_mode=ParseMode.HTML)


# ================= BACKGROUND CHECKER =================
async def run_check_cycle(context: ContextTypes.DEFAULT_TYPE):
    if not CACHED_SITES:
        return 0

    sent_count = 0
    async with aiohttp.ClientSession() as session:
        for site_key, info in list(CACHED_SITES.items()):
            items = await fetch_by_mode(session, site_key, info["mode"], info["fetch_url"])
            if not items:
                continue

            for item in reversed(items[:10]):
                post_link = item["link"]
                if not post_link or post_link in CACHED_SEEN:
                    continue

                mark_post_seen(post_link)

                title = html.escape(item["title"])
                summary = html.escape(item["summary"])
                published = html.escape(item["published"])

                parts = [f"🆕 <b>{title}</b>"]
                if summary:
                    parts.append(f"\n📝 {summary}")
                if published:
                    parts.append(f"\n🕒 {published}")
                parts.append(f"\n🔗 <b>Direct Post Link:</b>\n{post_link}")

                try:
                    await context.bot.send_message(
                        chat_id=CHANNEL_ID,
                        text="\n".join(parts),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False,
                    )
                    sent_count += 1
                except Exception as e:
                    logger.error(f"Channel par send karne me error: {e}")
    return sent_count


async def check_all_sites(context: ContextTypes.DEFAULT_TYPE):
    await run_check_cycle(context)


def main():
    if not BOT_TOKEN or not ADMIN_ID or not CHANNEL_ID or not MONGO_URI:
        raise ValueError("BOT_TOKEN, ADMIN_ID, CHANNEL_ID, aur MONGO_URI Render Environment Variables me set karein!")

    init_db()
    threading.Thread(target=start_web_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("add", add_website))
    app.add_handler(CommandHandler("test", test_website))
    app.add_handler(CommandHandler("list", list_websites))
    app.add_handler(CommandHandler("remove", remove_website))
    app.add_handler(CommandHandler("check", manual_check))

    app.job_queue.run_repeating(check_all_sites, interval=CHECK_INTERVAL, first=5)

    logger.info("Advance Bot chal raha hai...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
