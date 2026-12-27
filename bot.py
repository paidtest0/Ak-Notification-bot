import html
import logging
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp
import feedparser
from bs4 import BeautifulSoup
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

try:
    import psycopg2
except ImportError:
    psycopg2 = None

# ================= CONFIGURATION (Render Env Variables se aayega) =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "30"))
# ==================================================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

DB_NAME = "monitor.db"
USE_PG = bool(DATABASE_URL and psycopg2)

# RAM Cache (Database par load kam rakhne aur speed badhane ke liye)
CACHED_SITES = set()
CACHED_SEEN = set()


# ================= RENDER KEEP-ALIVE WEB SERVER =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Telegram Monitor Bot is Running!")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass  # Logs saaf rakhne ke liye


def start_web_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    logger.info(f"HTTP server listening on port {port}")
    server.serve_forever()


# ================= DATABASE FUNCTIONS =================
def get_conn():
    if USE_PG:
        return psycopg2.connect(DATABASE_URL, connect_timeout=15)
    return sqlite3.connect(DB_NAME)


def init_db():
    conn = get_conn()
    try:
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS sites (url TEXT PRIMARY KEY)")
        c.execute("CREATE TABLE IF NOT EXISTS seen_posts (link TEXT PRIMARY KEY)")
        conn.commit()

        c.execute("SELECT url FROM sites")
        CACHED_SITES.update(r[0] for r in c.fetchall())

        c.execute("SELECT link FROM seen_posts")
        CACHED_SEEN.update(r[0] for r in c.fetchall())
        logger.info(f"DB Loaded ({'PostgreSQL' if USE_PG else 'SQLite'}): {len(CACHED_SITES)} sites, {len(CACHED_SEEN)} posts")
    finally:
        conn.close()


def add_site_db(url):
    CACHED_SITES.add(url)
    conn = get_conn()
    try:
        c = conn.cursor()
        if USE_PG:
            c.execute("INSERT INTO sites (url) VALUES (%s) ON CONFLICT (url) DO NOTHING", (url,))
        else:
            c.execute("INSERT OR IGNORE INTO sites (url) VALUES (?)", (url,))
        conn.commit()
    finally:
        conn.close()


def remove_site_db(url):
    if url not in CACHED_SITES:
        return False
    CACHED_SITES.discard(url)
    conn = get_conn()
    try:
        c = conn.cursor()
        if USE_PG:
            c.execute("DELETE FROM sites WHERE url = %s", (url,))
        else:
            c.execute("DELETE FROM sites WHERE url = ?", (url,))
        conn.commit()
        return True
    finally:
        conn.close()


def mark_post_seen(link):
    if link in CACHED_SEEN:
        return
    CACHED_SEEN.add(link)
    conn = get_conn()
    try:
        c = conn.cursor()
        if USE_PG:
            c.execute("INSERT INTO seen_posts (link) VALUES (%s) ON CONFLICT (link) DO NOTHING", (link,))
        else:
            c.execute("INSERT OR IGNORE INTO seen_posts (link) VALUES (?)", (link,))
        conn.commit()
    finally:
        conn.close()


# ================= FEED FETCHER =================
async def fetch_feed(session, url):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 200:
                text = await resp.text()
                parsed = feedparser.parse(text)
                if parsed.entries:
                    return parsed.entries
    except Exception as e:
        logger.error(f"Error fetching {url}: {e}")
    return []


async def resolve_feed_url(raw_url):
    raw_url = raw_url.strip().rstrip("/")
    if not raw_url.startswith(("http://", "https://")):
        raw_url = "https://" + raw_url

    candidates = [raw_url]
    if not raw_url.endswith(("/feed", ".xml", ".rss")):
        candidates.append(f"{raw_url}/feed/")
        candidates.append(f"{raw_url}/rss/")

    async with aiohttp.ClientSession() as session:
        for test_url in candidates:
            entries = await fetch_feed(session, test_url)
            if entries:
                return test_url, entries
    return None, []


def clean_html(raw_html):
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    return text[:400] + "..." if len(text) > 400 else text


# ================= BOT COMMANDS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    msg = (
        "👋 <b>Website Monitor Bot Ready Hai!</b>\n\n"
        "<b>Commands:</b>\n"
        "• <code>/add https://example.com</code> - Website add karein\n"
        "• <code>/list</code> - Added websites dekhein\n"
        "• <code>/remove feed_url</code> - Website hatayein"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def add_website(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/add https://website.com</code>", parse_mode=ParseMode.HTML)
        return

    raw_url = context.args[0]
    status_msg = await update.message.reply_text("🔍 Website check ki ja rahi hai...")

    feed_url, entries = await resolve_feed_url(raw_url)
    if not feed_url:
        await status_msg.edit_text(
            "❌ Is website par valid RSS Feed nahi mila (ya Cloudflare ne block kiya hai).\n"
            "Tip: Direct <code>/feed/</code> link try karein.",
            parse_mode=ParseMode.HTML,
        )
        return

    add_site_db(feed_url)

    # Purane posts save kar lein taaki channel spam na ho
    for entry in entries:
        link = entry.get("link")
        if link:
            mark_post_seen(link)

    latest_title = html.escape(entries[0].get("title", "No Title"))
    await status_msg.edit_text(
        f"✅ <b>Website Add Ho Gayi!</b>\n"
        f"🔗 Feed: <code>{html.escape(feed_url)}</code>\n"
        f"📌 Latest Post: {latest_title}\n\n"
        f"Ab naya post aate hi turant channel par alert aayega.",
        parse_mode=ParseMode.HTML,
    )


async def list_websites(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not CACHED_SITES:
        await update.message.reply_text("Abhi koi website add nahi hai.")
        return

    text = "📋 <b>Monitored Websites:</b>\n\n" + "\n".join(
        [f"{i+1}. <code>{html.escape(s)}</code>" for i, s in enumerate(sorted(CACHED_SITES))]
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def remove_website(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/remove feed_url</code>", parse_mode=ParseMode.HTML)
        return

    url = context.args[0].strip()
    if remove_site_db(url):
        await update.message.reply_text(f"🗑 Removed: <code>{html.escape(url)}</code>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("❌ Ye URL list me nahi mila. <code>/list</code> se exact URL copy karein.", parse_mode=ParseMode.HTML)


# ================= BACKGROUND CHECKER =================
async def check_all_sites(context: ContextTypes.DEFAULT_TYPE):
    if not CACHED_SITES:
        return

    async with aiohttp.ClientSession() as session:
        for feed_url in list(CACHED_SITES):
            entries = await fetch_feed(session, feed_url)
            if not entries:
                continue

            for entry in reversed(entries[:10]):
                post_link = entry.get("link")
                if not post_link or post_link in CACHED_SEEN:
                    continue

                mark_post_seen(post_link)

                title = html.escape(entry.get("title", "New Post"))
                summary = html.escape(clean_html(entry.get("summary", "")))
                published = html.escape(entry.get("published", ""))

                message = (
                    f"🆕 <b>{title}</b>\n\n"
                    f"📝 {summary}\n\n"
                    f"🕒 {published}\n"
                    f"🔗 <b>Direct Post Link:</b>\n{post_link}"
                )

                try:
                    await context.bot.send_message(
                        chat_id=CHANNEL_ID,
                        text=message,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False,
                    )
                except Exception as e:
                    logger.error(f"Channel par send karne me error: {e}")


def main():
    if not BOT_TOKEN or not ADMIN_ID or not CHANNEL_ID:
        raise ValueError("BOT_TOKEN, ADMIN_ID, aur CHANNEL_ID Render Environment Variables me set karein!")

    init_db()

    # Render ke PORT check ko satisfy karne ke liye dummy web server
    threading.Thread(target=start_web_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("add", add_website))
    app.add_handler(CommandHandler("list", list_websites))
    app.add_handler(CommandHandler("remove", remove_website))

    app.job_queue.run_repeating(check_all_sites, interval=CHECK_INTERVAL, first=5)

    logger.info("Bot chal raha hai...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
