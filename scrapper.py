#!/usr/bin/env python3
# s_scraper_fixed_final_with_buttons_v2.py
# Upgraded scraper: real-time Pyrogram listener + history scraping + periodic sender
# - JSON storage only
# - Buttons: "High Quality" -> https://t.me/+wnVHO9TLWo4xZTg9 , "DEV" -> https://t.me/technopile
# - All outgoing messages/animations/documents include these buttons
# - Extra commands: /status, /stats, /pause, /resume, /list_groups, /remove_group
# - Optional instant send (config["instant_send"]): new found cards are sent immediately

import asyncio
import aiofiles
import aiohttp
import json
import os
import re
import sys
from datetime import datetime
from typing import Optional

# Pyrogram and PTB
from pyrogram import Client, filters as py_filters
from pyrogram.handlers import MessageHandler as PyroMessageHandler
from pyrogram.errors import UserAlreadyParticipant, InviteRequestSent
from telegram import Update, InputFile, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes, CommandHandler, Application
from telegram.request import HTTPXRequest
from telegram import error as telegram_error

# ---------- CONFIG ----------
API_ID = int(os.environ.get("API_ID", "30622857"))
API_HASH = os.environ.get("API_HASH", "3ec47c0f05d8096fdbd8527c8a89655c")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "8478887314:AAFMIswtmKqBj02ijzXLINyIzQPxrRD5pqM")

GROUPS_FILE = "groups.json"
SCRAPED_FILE = "scraped.json"
CONFIG_FILE = "config.json"
ADMINS_FILE = "admins.json"

DEFAULT_DELAY_SECONDS = 1800
SCRAPE_LIMIT = 50

# keep the original pattern as a fallback
pattern = r"\d{16}\D*\d{2}\D*\d{2,4}\D*\d{3,4}"

OWNER_ID = int(os.environ.get("OWNER_ID", "8409970602"))

# default GIF (you changed it) — override with env ANIMATION_FILE_URL if desired
ANIMATION_FILE_URL = os.environ.get(
    "ANIMATION_FILE_URL",
    "https://media.giphy.com/media/giZzZI8W6RtlBVdGiB/giphy.gif",
)
VBV_LINK = os.environ.get("VBV_LINK", "https://t.me/+wnVHO9TLWo4xZTg9")

# ---------- Inline buttons (global) ----------
extra_buttons = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton("PREMIUM", url="https://t.me/premiumscraper"),
            InlineKeyboardButton("PAY HERE", url="https://t.me/tittigateway"),
        ],
        [
            InlineKeyboardButton("CC CHECKER", url="https://t.me/+wYgnlULgpRMyMDI1"),
            InlineKeyboardButton("OWNER", url="https://t.me/landchatle"),
        ]
    ]
)

# ---------- helpers (JSON storage) ----------
def load_json(path: str, default):
    try:
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(default, f)
            return default
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[load_json-error] {path} -> {e}")
        return default


def save_json(path: str, data) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"[save_json-error] {path} -> {e}")


def load_admins() -> dict:
    try:
        return load_json(ADMINS_FILE, {})
    except Exception as e:
        print(f"[load_admins-error] {e}")
        return {}


def save_admins(m: dict) -> None:
    save_json(ADMINS_FILE, m)


def is_owner_uid(uid) -> bool:
    try:
        return int(uid) == int(OWNER_ID)
    except Exception:
        return False


def is_admin_uid(uid) -> bool:
    try:
        if is_owner_uid(uid):
            return True
        admins = load_admins()
        return str(int(uid)) in admins
    except Exception:
        return False


# ---------- Global state ----------
groups = load_json(GROUPS_FILE, [])
scraped = load_json(SCRAPED_FILE, [])
# Build dedupe set for fast checks
scraped_set = set()
for e in scraped:
    try:
        scraped_set.add(f"{e['card']}|{e['mo']}|{e['yr']}|{e['cvv']}")
    except Exception:
        pass

# Main config: add instant_send default False (set to True to send immediately)
config = load_json(CONFIG_FILE, {
    "output_group": None,  # Free/Charged cards output
    "premium_output_group": None,  # Premium cards output
    "delay_seconds": DEFAULT_DELAY_SECONDS, 
    "last_checked": {}, 
    "paused": False, 
    "instant_send": False,
    "button_links": {
        "premium": "https://t.me/premiumscraper",
        "pay_here": "https://t.me/tittigateway",
        "cc_checker": "https://t.me/+wYgnlULgpRMyMDI1",
        "owner": "https://t.me/landchatle"
    }
})
# ensure paused key exists
if "paused" not in config:
    config["paused"] = False
if "instant_send" not in config:
    config["instant_send"] = False
if "premium_output_group" not in config:
    config["premium_output_group"] = None
if "button_links" not in config:
    config["button_links"] = {
        "premium": "https://t.me/premiumscraper",
        "pay_here": "https://t.me/tittigateway",
        "cc_checker": "https://t.me/+wYgnlULgpRMyMDI1",
        "owner": "https://t.me/landchatle"
    }

pyro: Optional[Client] = None

# simple in-memory bin cache
bin_cache = {}

# Card cache for copy functionality (hash -> full card details)
card_copy_cache = {}

# Function to get dynamic button markup
def get_button_markup():
    """Get inline keyboard markup with dynamic links from config"""
    links = config.get("button_links", {})
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("PREMIUM", url=links.get("premium", "https://t.me/premiumscraper")),
                InlineKeyboardButton("PAY HERE", url=links.get("pay_here", "https://t.me/tittigateway")),
            ],
            [
                InlineKeyboardButton("CC CHECKER", url=links.get("cc_checker", "https://t.me/+wYgnlULgpRMyMDI1")),
                InlineKeyboardButton("OWNER", url=links.get("owner", "https://t.me/landchatle")),
            ]
        ]
    )

# ---------- Helper wrappers to always include buttons ----------
async def send_message_with_buttons(bot, chat_id, text, parse_mode=None):
    try:
        return await bot.send_message(chat_id=chat_id, text=text, parse_mode=parse_mode, reply_markup=get_button_markup())
    except Exception as e:
        try:
            return await bot.send_message(chat_id=chat_id, text=text, parse_mode=parse_mode)
        except Exception as e2:
            print(f"[send_message_failed] {chat_id} -> {e} / {e2}")
            raise


async def send_document_with_buttons(bot, chat_id, document, caption=None, parse_mode=None):
    try:
        return await bot.send_document(chat_id=chat_id, document=document, caption=caption, parse_mode=parse_mode, reply_markup=get_button_markup())
    except Exception as e:
        try:
            return await bot.send_document(chat_id=chat_id, document=document, caption=caption)
        except Exception as e2:
            print(f"[send_document_failed] {chat_id} -> {e} / {e2}")
            raise


async def reply_with_buttons(message, text, parse_mode=None):
    try:
        return await message.reply_text(text, parse_mode=parse_mode, reply_markup=get_button_markup())
    except Exception:
        try:
            return await message.reply_text(text, parse_mode=parse_mode)
        except Exception as e:
            print(f"[reply_failed] -> {e}")
            raise


async def reply_html_with_buttons(message, html):
    try:
        return await message.reply_html(html, reply_markup=get_button_markup())
    except Exception:
        try:
            return await message.reply_html(html)
        except Exception as e:
            print(f"[reply_html_failed] -> {e}")
            raise


async def edit_message_with_buttons(bot, chat_id, message_id, text, parse_mode=None):
    try:
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode=parse_mode, reply_markup=get_button_markup())
    except Exception:
        try:
            return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode=parse_mode)
        except Exception as e:
            print(f"[edit_message_failed] -> {e}")
            raise


# ---------- BIN lookup (with cache) ----------
async def bin_lookup(bin6: str) -> dict:
    if not bin6:
        return {"scheme": "UNKNOWN", "type": "UNKNOWN", "brand": "UNKNOWN", "bank": "UNKNOWN", "country": "UNKNOWN", "emoji": "🌍"}
    bin6 = str(bin6)[:6]
    if bin6 in bin_cache:
        return bin_cache[bin6]
    url = f"https://lookup.binlist.net/{bin6}"
    headers = {"Accept": "application/json", "User-Agent": "neo-scraper/1.0"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=8) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    scheme = (data.get("scheme") or "UNKNOWN")
                    card_type = (data.get("type") or "UNKNOWN")
                    brand = (data.get("brand") or "UNKNOWN")
                    bank_name = (data.get("bank", {}) or {}).get("name") or "UNKNOWN"
                    country_name = (data.get("country", {}) or {}).get("name") or "UNKNOWN"
                    emoji = "🌍"
                    try:
                        alpha2 = (data.get("country", {}) or {}).get("alpha2")
                        if alpha2 and len(alpha2) == 2:
                            base = 127397
                            emoji = "".join(chr(base + ord(c)) for c in alpha2.upper())
                    except Exception:
                        emoji = "🌍"
                    obj = {
                        "scheme": str(scheme).upper(),
                        "type": str(card_type).upper(),
                        "brand": str(brand).upper(),
                        "bank": str(bank_name).upper(),
                        "country": str(country_name).upper(),
                        "emoji": emoji,
                    }
                    bin_cache[bin6] = obj
                    return obj
                else:
                    obj = {"scheme": "UNKNOWN", "type": "UNKNOWN", "brand": "UNKNOWN", "bank": "UNKNOWN", "country": "UNKNOWN", "emoji": "🌍", "error": f"status_{resp.status}"}
                    bin_cache[bin6] = obj
                    return obj
    except Exception as e:
        obj = {"scheme": "UNKNOWN", "type": "UNKNOWN", "brand": "UNKNOWN", "bank": "UNKNOWN", "country": "UNKNOWN", "emoji": "🌍", "error": str(e)}
        bin_cache[bin6] = obj
        return obj


# ---------- extraction helper (support multiple formats) ----------
# Enhanced card extraction with better quality and format support
def extract_cards_from_text(text: str):
    entries = []
    if not text:
        return entries
    
    # Clean text for better extraction
    text = text.replace('\n', ' ').replace('\r', ' ')
    
    # 1) Pipe format: 16|MM|YY|CVV or 16|MM|YYYY|CVV
    for m in re.findall(r"(\d{15,16})\s*[|:/]\s*(\d{1,2})\s*[|:/]\s*(\d{2,4})\s*[|:/]\s*(\d{3,4})", text):
        card, mo, yr, cvv = m
        if len(card) == 16:
            yr = yr[-2:] if len(yr) > 2 else yr.zfill(2)
            mo = mo.zfill(2)
            if 1 <= int(mo) <= 12:
                entries.append({"card": card, "mo": mo, "yr": yr, "cvv": cvv})
    
    # 2) Space separated: 16 MM YY CVV
    for m in re.findall(r"(\d{15,16})\s+(\d{1,2})\s+(\d{2,4})\s+(\d{3,4})", text):
        card, mo, yr, cvv = m
        if len(card) == 16:
            yr = yr[-2:] if len(yr) > 2 else yr.zfill(2)
            mo = mo.zfill(2)
            if 1 <= int(mo) <= 12:
                entries.append({"card": card, "mo": mo, "yr": yr, "cvv": cvv})
    
    # 3) Dash/colon format: 16-MM-YY-CVV
    for m in re.findall(r"(\d{15,16})[-:/](\d{1,2})[-:/](\d{2,4})[-:/](\d{3,4})", text):
        card, mo, yr, cvv = m
        if len(card) == 16:
            yr = yr[-2:] if len(yr) > 2 else yr.zfill(2)
            mo = mo.zfill(2)
            if 1 <= int(mo) <= 12:
                entries.append({"card": card, "mo": mo, "yr": yr, "cvv": cvv})
    
    # 4) Contiguous format with any separators
    for matched in re.findall(pattern, text):
        nums = re.findall(r"\d+", matched)
        if len(nums) == 4:
            card, mo, yr, cvv = nums
            if len(card) == 16:
                yr = yr[-2:] if len(yr) > 2 else yr.zfill(2)
                mo = mo.zfill(2)
                if 1 <= int(mo) <= 12:
                    entries.append({"card": card, "mo": mo, "yr": yr, "cvv": cvv})
    
    # Dedupe and validate entries
    seen = set()
    out = []
    for e in entries:
        try:
            # Validate card number (Luhn algorithm)
            if not validate_luhn(e['card']):
                continue
            k = f"{e['card']}|{e['mo']}|{e['yr']}|{e['cvv']}"
            if k not in seen:
                seen.add(k)
                out.append(e)
        except Exception:
            continue
    return out


def validate_luhn(card_number: str) -> bool:
    """Validate card number using Luhn algorithm for better quality"""
    try:
        digits = [int(d) for d in card_number]
        checksum = 0
        for i, d in enumerate(reversed(digits)):
            if i % 2 == 1:
                d *= 2
                if d > 9:
                    d -= 9
            checksum += d
        return checksum % 10 == 0
    except Exception:
        return False


def is_premium_card(bininfo: dict) -> bool:
    """Determine if card is premium based on type, brand, and bank"""
    try:
        card_type = bininfo.get("type", "").upper()
        brand = bininfo.get("brand", "").upper()
        scheme = bininfo.get("scheme", "").upper()
        bank = bininfo.get("bank", "").upper()
        
        # If we have complete BIN info, it's likely premium
        if bank != "UNKNOWN" and brand != "UNKNOWN" and card_type != "UNKNOWN":
            # Premium card types
            if "CREDIT" in card_type:
                return True
            if any(premium_word in card_type for premium_word in ["PLATINUM", "SIGNATURE", "INFINITE", "WORLD", "ELITE", "GOLD", "PREMIUM"]):
                return True
        
        # Known premium brands
        premium_brands = ["VISA", "MASTERCARD", "AMEX", "AMERICAN EXPRESS", "DISCOVER", "JCB", "DINERS"]
        if any(pb in brand for pb in premium_brands):
            # If it's a known brand with bank info, it's premium
            if bank != "UNKNOWN":
                return True
        
        # Major banks indicate premium
        premium_banks = [
            "CHASE", "CITI", "CAPITAL ONE", "BANK OF AMERICA", "WELLS FARGO", "USAA",
            "DISCOVER", "AMERICAN EXPRESS", "BARCLAYS", "HSBC", "GOLDMAN SACHS",
            "NAVY FEDERAL", "PNC", "TD BANK", "US BANK", "TRUIST", "BMO HARRIS",
            "DEUTSCHE", "SANTANDER", "BNP", "REVOLUT", "N26", "MONZO"
        ]
        if bank != "UNKNOWN" and any(bank_name in bank for bank_name in premium_banks):
            return True
        
        # Default to charged if we don't have enough info
        return False
    except Exception:
        return False


# ---------- Scraping (history) ----------
async def scrape_messages(client: Client, chat_id, limit, start_number=None, bank_name=None):
    messages = []
    count = 0
    try:
        async for message in client.get_chat_history(chat_id, limit=limit * 4):
            if count >= limit:
                break
            text = (getattr(message, "text", None) or getattr(message, "caption", None) or "")
            if not text:
                continue
            if bank_name and bank_name.lower() not in text.lower():
                continue
            found_entries = extract_cards_from_text(text)
            if not found_entries:
                continue
            for entry in found_entries:
                card = entry["card"]
                mo = entry["mo"]
                yr = entry["yr"]
                cvv = entry["cvv"]
                if start_number and not str(card).startswith(str(start_number)[:6]):
                    continue
                e = {
                    "card": card,
                    "mo": mo,
                    "yr": yr,
                    "cvv": cvv,
                    "src_chat_id": str(chat_id),
                    "src_text": text,
                    "msg_id": getattr(message, "message_id", None),
                    "date": message.date.isoformat() if getattr(message, "date", None) else datetime.utcnow().isoformat(),
                }
                messages.append(e)
                count += 1
                if count >= limit:
                    break
    except Exception as e:
        print(f"[scrape_messages-error] {chat_id} -> {e}")
    return messages[:limit]


def entry_to_string(e: dict) -> str:
    return f"{e['card']}|{e['mo']}|{e['yr']}|{e['cvv']}"


async def join_private_chat(pyro_client: Client, link: str) -> bool:
    try:
        await pyro_client.join_chat(link)
        return True
    except UserAlreadyParticipant:
        return True
    except InviteRequestSent:
        return False
    except Exception as e:
        print(f"[join_private_chat-error] {link} -> {e}")
        return False


# ---------- Bot command handlers ----------
async def cmd_promote(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_owner_uid(user.id):
        await reply_with_buttons(update.message, "⛔ Only the owner can promote admins.")
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await reply_with_buttons(update.message, "Usage: /promote <user_id> <nickname>")
        return
    try:
        uid = str(int(parts[1].strip()))
    except Exception:
        await reply_with_buttons(update.message, "Invalid user id.")
        return
    nick = parts[2].strip()
    admins = load_admins()
    admins[uid] = nick
    save_admins(admins)
    await reply_with_buttons(update.message, f"✅ Promoted {nick} ({uid}) to admin.")


async def cmd_demote(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_owner_uid(user.id):
        await reply_with_buttons(update.message, "⛔ Only the owner can demote admins.")
        return
    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await reply_with_buttons(update.message, "Usage: /demote <user_id>")
        return
    try:
        uid = str(int(parts[1].strip()))
    except Exception:
        await reply_with_buttons(update.message, "Invalid user id.")
        return
    admins = load_admins()
    if uid in admins:
        nick = admins.pop(uid)
        save_admins(admins)
        await reply_with_buttons(update.message, f"✅ Demoted {nick} ({uid}).")
    else:
        await reply_with_buttons(update.message, "❌ That user id is not in admin list.")


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    admins = load_admins()
    lines = [f"👑 Owner: {OWNER_ID}"]
    if not admins:
        lines.append("No admins set.")
    else:
        lines.append("Admins:")
        for uid, nick in admins.items():
            lines.append(f"• {nick} — {uid}")
    await reply_with_buttons(update.message, "\n".join(lines))


async def add_group_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not (is_admin_uid(user.id) or is_owner_uid(user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can use this command")
        return
    if len(context.args) != 1:
        # escape the angle brackets: use code formatting
        return await reply_html_with_buttons(update.message, "<b>Usage:</b>\n/add_group <code>group_username_or_invite_or_id</code>")
    raw = context.args[0].strip()
    if raw.startswith("https://t.me/"):
        raw = raw.split("/")[-1]
    if raw in groups:
        return await reply_html_with_buttons(update.message, "<b>Group already in scraper list ✅</b>")
    groups.append(raw)
    save_json(GROUPS_FILE, groups)
    await reply_html_with_buttons(update.message, "<b>Added group to scraper list ✅</b>")


async def set_output_group_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not (is_admin_uid(user.id) or is_owner_uid(user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can use this command")
        return
    if len(context.args) != 1:
        return await reply_html_with_buttons(update.message, "<b>Usage:</b>\n/set_output_group <code>group_id_or_username</code>\n\n<i>This sets the FREE/CHARGED cards output</i>")
    target = context.args[0].strip()
    config["output_group"] = target
    save_json(CONFIG_FILE, config)
    await reply_html_with_buttons(update.message, "<b>✅ Free cards output group set</b>")


async def set_premium_output_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not (is_admin_uid(user.id) or is_owner_uid(user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can use this command")
        return
    if len(context.args) != 1:
        return await reply_html_with_buttons(update.message, "<b>Usage:</b>\n/set_premium_output <code>group_id_or_username</code>\n\n<i>This sets the PREMIUM cards output</i>")
    target = context.args[0].strip()
    config["premium_output_group"] = target
    save_json(CONFIG_FILE, config)
    await reply_html_with_buttons(update.message, "<b>✅ Premium cards output group set</b>")


async def delay_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not (is_admin_uid(user.id) or is_owner_uid(user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can use this command")
        return
    if len(context.args) != 1:
        return await reply_html_with_buttons(update.message, "<b>Usage:</b>\n/delay 30min OR /delay 1200sec")
    text = context.args[0].lower()
    try:
        if text.endswith("min"):
            mins = int(text[:-3])
            seconds = mins * 60
        elif text.endswith("sec"):
            seconds = int(text[:-3])
        else:
            seconds = int(text)
    except Exception:
        return await reply_html_with_buttons(update.message, "<b>Invalid value</b>")
    config["delay_seconds"] = seconds
    save_json(CONFIG_FILE, config)
    await reply_html_with_buttons(update.message, f"<b>Delay set to {seconds} seconds ✅</b>")


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    is_admin = is_admin_uid(user.id) or is_owner_uid(user.id)
    is_owner = is_owner_uid(user.id)
    
    # Get current configuration status
    free_output = config.get("output_group")
    premium_output = config.get("premium_output_group")
    num_groups = len(groups)
    is_paused = config.get("paused", False)
    delay_sec = config.get("delay_seconds", DEFAULT_DELAY_SECONDS)
    
    # Format delay nicely
    if delay_sec >= 60:
        delay_str = f"{delay_sec // 60}min"
    else:
        delay_str = f"{delay_sec}s"
    
    # Create button layout based on user role
    buttons = []
    
    # User buttons (everyone can see)
    buttons.append([
        InlineKeyboardButton("📊 Status", callback_data="cmd_status"),
        InlineKeyboardButton("📈 Stats", callback_data="cmd_stats")
    ])
    
    if is_admin:
        # View all configuration button
        buttons.append([
            InlineKeyboardButton("⚙️ View Full Config", callback_data="cmd_view_config")
        ])
        # Input Groups Management
        buttons.append([
            InlineKeyboardButton(f"📥 Input Groups ({num_groups})", callback_data="cmd_list_groups")
        ])
        buttons.append([
            InlineKeyboardButton("➕ Add Input Group", callback_data="cmd_add_group"),
            InlineKeyboardButton("➖ Remove Group", callback_data="cmd_remove_group")
        ])
        
        # Output Channels Management
        free_icon = "✅" if free_output else "❌"
        premium_icon = "✅" if premium_output else "❌"
        buttons.append([
            InlineKeyboardButton(f"{free_icon} Free Output", callback_data="cmd_set_output")
        ])
        buttons.append([
            InlineKeyboardButton(f"{premium_icon} Premium Output", callback_data="cmd_set_premium_output")
        ])
        
        # Bot Control
        pause_text = "▶️ Resume" if is_paused else "⏸️ Pause"
        buttons.append([
            InlineKeyboardButton(pause_text, callback_data="cmd_toggle_pause"),
            InlineKeyboardButton(f"⏱️ Delay ({delay_str})", callback_data="cmd_set_delay")
        ])
        
        # Manual Scrape
        buttons.append([
            InlineKeyboardButton("🔍 Manual Scrape", callback_data="cmd_manual_scrape")
        ])
    
    if is_owner:
        # Owner only buttons
        buttons.append([
            InlineKeyboardButton("👑 Manage Admins", callback_data="cmd_manage_admins"),
            InlineKeyboardButton("🔗 Manage Links", callback_data="cmd_manage_links")
        ])
    
    # Add refresh button
    buttons.append([
        InlineKeyboardButton("🔄 Refresh Menu", callback_data="cmd_refresh")
    ])
    
    keyboard = InlineKeyboardMarkup(buttons)
    
    # Build comprehensive status message
    status_icon = "🟢" if not is_paused else "🟡"
    
    ui = (
        f"<b>🔥 PREMIUM SCRAPER BOT</b> {status_icon}\n\n"
        f"<b>📊 Current Status:</b>\n"
        f"• Status: <b>{'PAUSED' if is_paused else 'ACTIVE'}</b>\n"
        f"• Input Groups: <b>{num_groups}</b>\n"
        f"• Free Output: <b>{'✅ Set' if free_output else '❌ Not Set'}</b>\n"
        f"• Premium Output: <b>{'✅ Set' if premium_output else '❌ Not Set'}</b>\n"
        f"• Send Delay: <b>{delay_str}</b>\n"
        f"• Scraped Cards: <b>{len(scraped)}</b>\n\n"
        f"<b>🎯 Quick Setup Guide:</b>\n"
        f"1️⃣ Add input groups to monitor\n"
        f"2️⃣ Set free cards output channel\n"
        f"3️⃣ Set premium cards output channel\n"
        f"4️⃣ Bot auto-scrapes and routes cards!\n\n"
        f"<b>💡 Features:</b>\n"
        f"• Real-time card scraping\n"
        f"• Smart Premium/Free routing\n"
        f"• Auto Luhn validation\n"
        f"• BIN lookup integration\n\n"
        f"<b>📌 Use buttons below to manage</b>"
    )
    
    try:
        await update.message.reply_html(ui, reply_markup=keyboard)
    except Exception:
        await update.message.reply_text("Welcome! Use /start to see the menu.")


# ---------- Format and send ----------
def format_neo_card(entry_str: str, bininfo: dict, is_premium_output: bool = False, vbv_link: str = VBV_LINK, dev_tag: str = "@landchatle") -> tuple:
    """Format card with masked number, showing country and details, return (text, keyboard, hash, full_card)"""
    info_scheme = bininfo.get("scheme", "N/A").upper() if bininfo.get("scheme") else "N/A"
    info_type = bininfo.get("type", "N/A").upper() if bininfo.get("type") else "N/A"
    info_brand = bininfo.get("brand", "N/A").upper() if bininfo.get("brand") else "N/A"
    bank = bininfo.get("bank", {}).get("name", "N/A") if isinstance(bininfo.get("bank"), dict) else (bininfo.get("bank", "N/A") or "N/A")
    country_name = bininfo.get("country", {}).get("name", "N/A") if isinstance(bininfo.get("country"), dict) else (bininfo.get("country", "N/A") or "N/A")
    country_emoji = bininfo.get("country", {}).get("emoji", "🌍") if isinstance(bininfo.get("country"), dict) else "🌍"
    
    # Extract card parts
    parts = entry_str.split('|')
    card_number = parts[0] if len(parts) > 0 else "****"
    exp_month = parts[1] if len(parts) > 1 else "**"
    exp_year = parts[2] if len(parts) > 2 else "****"
    cvv = parts[3] if len(parts) > 3 else "***"
    
    # Mask card number - show only last 4 digits
    if len(card_number) >= 4:
        masked_card = "**** **** **** " + card_number[-4:]
    else:
        masked_card = "**** **** **** ****"
    
    # Determine card quality
    is_quality = is_premium_card(bininfo)
    
    # Different headers based on output channel
    if is_premium_output:
        if is_quality:
            header = "╔═══════════════════════╗\n║  💎 <b>PREMIUM QUALITY</b> 💎  ║\n╚═══════════════════════╝"
            card_emoji = "💳"
        else:
            header = "╔═══════════════════════╗\n║  ⚡ <b>CHARGED CARD</b> ⚡  ║\n╚═══════════════════════╝"
            card_emoji = "🔋"
    else:
        header = "╔═══════════════════════╗\n║  ✨ <b>HIGH QUALITY</b> ✨  ║\n╚═══════════════════════╝"
        card_emoji = "💳"
    
    divider = "━━━━━━━━━━━━━━━━━━━━━━━━━"
    
    # Build card text with country and details, but hide full card number
    text = f"{header}\n\n"
    text += f"{card_emoji} <b>Card Details:</b>\n"
    text += f"<code>{masked_card}</code>\n"
    text += f"<b>Exp:</b> <code>{exp_month}/{exp_year}</code> | <b>CVV:</b> <code>***</code>\n\n"
    text += f"{divider}\n\n"
    text += f"<b>🏦 Bank:</b> <code>{bank}</code>\n"
    text += f"<b>🌐 Network:</b> <code>{info_scheme}</code>\n"
    text += f"<b>🔖 Type:</b> <code>{info_type}</code>\n"
    text += f"<b>💳 Brand:</b> <code>{info_brand}</code>\n"
    text += f"<b>{country_emoji} Country:</b> <code>{country_name}</code>\n\n"
    text += f"{divider}\n"
    text += f"<i>💡 Click 'Copy Card' button below to get full details</i>\n"

    # Create keyboard with copy button
    import hashlib
    import time
    card_hash = hashlib.md5(f"{entry_str}{time.time()}".encode()).hexdigest()[:12]
    
    links = config.get("button_links", {})
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Copy Card", callback_data=f"cpy_{card_hash}")],
        [
            InlineKeyboardButton("PREMIUM", url=links.get("premium", "https://t.me/premiumscraper")),
            InlineKeyboardButton("PAY HERE", url=links.get("pay_here", "https://t.me/tittigateway")),
        ],
        [
            InlineKeyboardButton("CC CHECKER", url=links.get("cc_checker", "https://t.me/+wYgnlULgpRMyMDI1")),
            InlineKeyboardButton("OWNER", url=links.get("owner", "https://t.me/landchatle")),
        ]
    ])

    return text, keyboard, card_hash, entry_str


# send animation with fallback to file (keeps reply_markup)
async def send_animation_with_fallback(bot, chat_id, animation_url, caption=None, parse_mode="HTML") -> bool:
    try:
        # Try direct URL with buttons
        await bot.send_animation(chat_id=chat_id, animation=animation_url, caption=caption, parse_mode=parse_mode, reply_markup=get_button_markup())
        return True
    except Exception as e_direct:
        print(f"[send_animation-url-failed] {e_direct} -> attempting download fallback")
        fname = f"temp_anim_{int(datetime.utcnow().timestamp())}.gif"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(animation_url, timeout=20) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        async with aiofiles.open(fname, "wb") as f:
                            await f.write(data)
                        try:
                            await bot.send_animation(chat_id=chat_id, animation=InputFile(fname), caption=caption, parse_mode=parse_mode, reply_markup=extra_buttons)
                            return True
                        finally:
                            try:
                                os.remove(fname)
                            except Exception:
                                pass
                    else:
                        print(f"[download-fallback-error] got status {resp.status}")
        except Exception as e_download:
            print(f"[download-fallback-exception] {e_download}")
    return False


async def send_card_to_output(pyro_client: Client, app: Application, entry: dict) -> bool:
    # Get BIN info first to determine card type
    entry_str = entry_to_string(entry)
    bin6 = entry.get("card", "")[:6]
    bininfo = await bin_lookup(bin6)
    
    # Determine if premium or free card based on quality
    is_premium = is_premium_card(bininfo)
    
    # Select appropriate output channel
    if is_premium:
        # Premium/high quality cards go to premium channel (or free if no premium set)
        out = config.get("premium_output_group") or config.get("output_group")
        if not out:
            print("[send_card] no premium_output_group configured, skipping premium card")
            return False
        is_premium_channel = True  # Sending to premium channel
    else:
        # Charged cards - DO NOT send to free channel, only to premium
        out = config.get("premium_output_group")
        if not out:
            print("[send_card] no premium_output_group configured for charged card, skipping")
            return False
        is_premium_channel = True  # Charged cards go to premium channel only
    
    # Format card with appropriate header based on output channel
    caption, keyboard, card_hash, full_card = format_neo_card(entry_str, bininfo, is_premium_output=is_premium_channel, vbv_link=VBV_LINK, dev_tag="@landchatle")

    # Store card in cache for copy functionality
    card_copy_cache[card_hash] = full_card
    print(f"[send_card] Stored card in cache - hash: {card_hash}, card: {full_card}")

    # Resolve target id or username
    target = out
    try:
        if isinstance(out, str) and out.startswith("@"):
            target = out
        else:
            target = int(out)
    except Exception:
        target = out

    try:
        sent = False
        if ANIMATION_FILE_URL:
            # Send animation with custom keyboard
            try:
                await app.bot.send_animation(
                    chat_id=target, 
                    animation=ANIMATION_FILE_URL, 
                    caption=caption, 
                    parse_mode="HTML",
                    reply_markup=keyboard
                )
                sent = True
            except Exception as e:
                print(f"[send_animation-failed] {e}")
        
        if not sent:
            await app.bot.send_message(
                chat_id=target, 
                text=caption, 
                parse_mode="HTML",
                reply_markup=keyboard
            )
        
        channel_type = "PREMIUM" if is_premium_channel else "FREE"
        card_quality = "PREMIUM" if is_premium else "CHARGED"
        print(f"[send] Sent {card_quality} card to {channel_type} channel: {entry_str} -> {target}")
        return True
    except Exception as e:
        print(f"[send-failed] Could not send card {entry_str} to {out}: {e}")
        # Notify owner
        try:
            await send_message_with_buttons(app.bot, OWNER_ID, f"Failed to send card to {out}. Error: {e}\nCard: {entry_str}")
        except Exception:
            pass
        return False


# ---------- Pyrogram real-time listener ----------
# This function will run for every incoming message that Pyrogram user-client receives.
async def pyro_message_handler(client, message):
    try:
        text = (getattr(message, "text", None) or getattr(message, "caption", None) or "")
        if not text:
            return
        # filter out bot messages by checking if message.from_user is a bot (best-effort)
        if getattr(message, "from_user", None) and getattr(message.from_user, "is_bot", False):
            return

        found = extract_cards_from_text(text)
        if not found:
            return

        new_added = 0
        for e in found:
            k = entry_to_string(e)
            if k not in scraped_set:
                e["src_chat_id"] = str(getattr(message, "chat", None) and getattr(message.chat, "id", None))
                e["src_text"] = text
                e["msg_id"] = getattr(message, "message_id", None)
                e["date"] = getattr(message, "date", datetime.utcnow()).isoformat()
                scraped.append(e)
                scraped_set.add(k)
                new_added += 1

                # If instant_send is enabled, send immediately through PTB bot
                if config.get("instant_send", False):
                    # we need the PTB Application instance — stored in global when main() runs
                    try:
                        if 'PTB_APP_GLOBAL' in globals() and globals()['PTB_APP_GLOBAL'] is not None:
                            app = globals()['PTB_APP_GLOBAL']
                            asyncio.create_task(send_card_to_output(client, app, e))
                        else:
                            print("[pyro_handler] PTB app not ready for instant send. Will enqueue.")
                    except Exception as ex:
                        print(f"[pyro_handler-send-error] {ex}")

        if new_added:
            save_json(SCRAPED_FILE, scraped)
            print(f"[pyro_listener] Added {new_added} new entries from chat {getattr(message, 'chat', None)}")
    except Exception as e:
        print(f"[pyro_message_handler-exception] {e}")


# ---------- Background tasks ----------
async def background_scraper(pyro_client: Client, app: Application):
    # This task only collects new entries into scraped + scraped_set and persists to JSON.
    while True:
        try:
            for g in list(groups):
                try:
                    chat_identifier = g
                    start_number = None
                    bank = None
                    results = await scrape_messages(pyro_client, chat_identifier, SCRAPE_LIMIT, start_number, bank)
                    new_entries = []
                    for e in results:
                        key = entry_to_string(e)
                        if key not in scraped_set:
                            scraped.append(e)
                            scraped_set.add(key)
                            new_entries.append(e)
                    if new_entries:
                        save_json(SCRAPED_FILE, scraped)
                        print(f"[background_scraper] Added {len(new_entries)} new entries from {g}")
                except Exception as ex:
                    print(f"[scrape-chat-error] {g} -> {ex}")
                    continue
        except Exception as ex:
            print(f"[background-scraper-exception] {ex}")
        await asyncio.sleep(20)  # configurable if needed


async def periodic_sender(app: Application):
    # This task is the only sender. It pops from scraped and sends according to delay.
    while True:
        try:
            if config.get("paused", False):
                await asyncio.sleep(5)
                continue
            delay = config.get("delay_seconds", DEFAULT_DELAY_SECONDS)
            if scraped:
                entry = scraped.pop(0)
                # remove from set
                try:
                    scraped_set.discard(entry_to_string(entry))
                except Exception:
                    pass
                save_json(SCRAPED_FILE, scraped)
                await send_card_to_output(pyro, app, entry)
        except Exception as ex:
            print(f"[periodic-sender-exception] {ex}")
        await asyncio.sleep(config.get("delay_seconds", DEFAULT_DELAY_SECONDS))


# ---------- Manual scrape command ----------
async def scr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not (is_admin_uid(user.id) or is_owner_uid(user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can use /scr")
        return
    args = context.args
    if len(args) < 2:
        return await reply_html_with_buttons(update.message, "<b>Usage:</b>\n/scr <code>username</code> <code>limit</code>\n/scr <code>username</code> <code>limit</code> <code>123456</code>\n/scr <code>username</code> <code>limit</code> <code>123456 BANKNAME</code>")
    raw = args[0]
    try:
        limit = int(args[1])
    except Exception:
        await reply_html_with_buttons(update.message, "<b>Invalid limit</b>")
        return

    temp = await reply_html_with_buttons(update.message, "<code>Scanning…</code>")

    if raw.startswith("https://t.me/"):
        raw = raw.split("/")[-1]
    if raw.startswith("+") or "joinchat" in raw:
        link = "https://t.me/" + raw
        ok = await join_private_chat(pyro, link)
        if not ok:
            return await reply_html_with_buttons(update.message, "<b>Cannot join chat ❌</b>")
        try:
            chat = await pyro.get_chat(link)
        except Exception:
            return await reply_html_with_buttons(update.message, "<b>Cannot access chat ❌</b>")
    else:
        try:
            chat = await pyro.get_chat(raw)
        except Exception:
            return await reply_html_with_buttons(update.message, "<b>Cannot access chat ❌</b>")

    start_num = None
    bank = None
    binf = None
    if len(args) >= 3:
        if args[2].isdigit():
            start_num = args[2]
            binf = args[2][:6]
        else:
            bank = " ".join(args[2:])

    results = await scrape_messages(pyro, chat.id, limit, start_num, bank)

    unique_map = {}
    unique = []
    for e in results:
        k = entry_to_string(e)
        if k not in unique_map:
            unique_map[k] = e
            unique.append(e)
    removed = len(results) - len(unique)

    if unique:
        added = 0
        for e in unique:
            k = entry_to_string(e)
            if k not in scraped_set:
                scraped.append(e)
                scraped_set.add(k)
                added += 1
        if added:
            save_json(SCRAPED_FILE, scraped)

    # prepare and send file with results
    if unique:
        filename = f"x{len(unique)}_{str(getattr(chat, 'title', str(chat))).replace(' ', '')}.txt"
        try:
            async with aiofiles.open(filename, "w") as f:
                await f.write("\n".join([entry_to_string(x) for x in unique]))
            # send document with buttons
            try:
                await send_document_with_buttons(context.bot, update.effective_chat.id, filename, caption=(
                    f"<b>Scrape Done ✅</b>\n"
                    f"<b>Source:</b> {getattr(chat, 'title', str(chat))}\n"
                    f"<b>Total:</b> {len(unique)}\n"
                    f"<b>Duplicates:</b> {removed}\n"
                    + (f"<b>BIN:</b> {binf}\n" if binf else "") + (f"<b>Bank:</b> {bank}\n" if bank else "")
                    + f"\nBy: <a href='tg://user?id={update.effective_user.id}'>{update.effective_user.first_name}</a>"
                ), parse_mode="HTML")
            except Exception:
                try:
                    await context.bot.send_document(update.effective_chat.id, document=filename)
                except Exception:
                    pass
        finally:
            try:
                os.remove(filename)
            except Exception:
                pass
    else:
        try:
            if getattr(temp, "message_id", None) is not None:
                try:
                    await edit_message_with_buttons(context.bot, update.effective_chat.id, temp.message_id, "<b>No cards found ❌</b>", parse_mode="HTML")
                except Exception:
                    pass
            else:
                await reply_html_with_buttons(update.message, "<b>No cards found ❌</b>")
        except Exception:
            pass


# ---------- New small admin/user features (non-invasive) ----------
async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qlen = len(scraped)
    out = (
        f"🔎 Status\n"
        f"Queue length: {qlen}\n"
        f"Output group: {config.get('output_group')}\n"
        f"Delay seconds: {config.get('delay_seconds')}\n"
        f"Paused: {config.get('paused', False)}\n"
        f"Instant send: {config.get('instant_send', False)}"
    )
    await reply_with_buttons(update.message, out)


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    total = len(scraped)
    await reply_with_buttons(update.message, f"📊 Stats\nTotal scraped entries stored: {total}")


async def pause_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not (is_admin_uid(update.effective_user.id) or is_owner_uid(update.effective_user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can pause.")
        return
    config["paused"] = True
    save_json(CONFIG_FILE, config)
    await reply_with_buttons(update.message, "⏸️ Periodic sender paused.")


async def resume_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not (is_admin_uid(update.effective_user.id) or is_owner_uid(update.effective_user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can resume.")
        return
    config["paused"] = False
    save_json(CONFIG_FILE, config)
    await reply_with_buttons(update.message, "▶️ Periodic sender resumed.")


async def list_groups_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not groups:
        await reply_with_buttons(update.message, "No groups configured.")
        return
    out = "Configured groups:\n" + "\n".join(f"- {g}" for g in groups)
    await reply_with_buttons(update.message, out)


async def remove_group_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not (is_admin_uid(update.effective_user.id) or is_owner_uid(update.effective_user.id)):
        await reply_with_buttons(update.message, "⛔ Only admins/owner can remove groups.")
        return
    if len(context.args) != 1:
        await reply_with_buttons(update.message, "Usage: /remove_group <group_username_or_id>")
        return
    raw = context.args[0].strip()
    if raw.startswith("https://t.me/"):
        raw = raw.split("/")[-1]
    if raw in groups:
        groups.remove(raw)
        save_json(GROUPS_FILE, groups)
        await reply_with_buttons(update.message, f"Removed group {raw}")
    else:
        await reply_with_buttons(update.message, "That group is not in the list.")


# ---------- Callback query handler for button interactions ----------
async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    data = query.data
    
    # Check permissions for admin/owner commands
    is_admin = is_admin_uid(user.id) or is_owner_uid(user.id)
    is_owner = is_owner_uid(user.id)
    
    try:
        # Handle copy button first (before answering callback)
        if data.startswith("copy_card_") or data.startswith("cpy_"):
            card_hash = data.replace("copy_card_", "").replace("cpy_", "")
            print(f"[copy_button] User {user.id} clicked copy button - hash: {card_hash}")
            print(f"[copy_button] Cache contains {len(card_copy_cache)} cards")
            
            # Retrieve full card from cache
            full_card = card_copy_cache.get(card_hash)
            print(f"[copy_button] Retrieved card: {full_card}")
            
            if full_card:
                # Show card in popup alert only
                print(f"[copy_button] Showing card in popup to user {user.id}")
                
                # Parse card details
                parts = full_card.split('|')
                card_num = parts[0] if len(parts) > 0 else "****"
                exp_m = parts[1] if len(parts) > 1 else "**"
                exp_y = parts[2] if len(parts) > 2 else "****"
                cvv = parts[3] if len(parts) > 3 else "***"
                
                # Compact popup
                popup_text = (
                    f"💳 {card_num}\n"
                    f"📅 {exp_m}/{exp_y} | 🔐 {cvv}\n\n"
                    f"📋 {full_card}\n\n"
                )
                
                await query.answer(popup_text, show_alert=True)
            else:
                print(f"[copy_button] Card not found in cache for hash: {card_hash}")
                await query.answer("❌ Card expired or not found", show_alert=True)
            return
        
        # Answer callback to remove loading state for other buttons
        await query.answer()
        
        if data == "cmd_status":
            qlen = len(scraped)
            text = (
                f"<b>🔎 Bot Status</b>\n\n"
                f"<b>Queue:</b> {qlen} cards\n"
                f"<b>Output:</b> {config.get('output_group', 'Not set')}\n"
                f"<b>Delay:</b> {config.get('delay_seconds')} sec\n"
                f"<b>Paused:</b> {'✅ Yes' if config.get('paused', False) else '❌ No'}\n"
                f"<b>Instant Send:</b> {'✅ On' if config.get('instant_send', False) else '❌ Off'}"
            )
            await query.edit_message_text(text, parse_mode="HTML")
            
        elif data == "cmd_stats":
            total = len(scraped)
            text = (
                f"<b>📈 Statistics</b>\n\n"
                f"<b>Total Scraped:</b> {total} cards\n"
                f"<b>Groups Monitored:</b> {len(groups)}\n"
                f"<b>Bot Status:</b> {'🟢 Running' if not config.get('paused', False) else '🔴 Paused'}"
            )
            await query.edit_message_text(text, parse_mode="HTML")
        
        elif data == "cmd_view_config":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            
            # Build comprehensive config view
            free_out = config.get('output_group')
            prem_out = config.get('premium_output_group')
            
            text = (
                "<b>⚙️ Complete Configuration</b>\n\n"
                "<b>📥 INPUT GROUPS:</b>\n"
            )
            
            if groups:
                for idx, g in enumerate(groups, 1):
                    text += f"{idx}. <code>{g}</code>\n"
            else:
                text += "❌ No groups configured\n"
            
            text += (
                f"\n<b>📤 OUTPUT CHANNELS:</b>\n"
                f"🆓 Free Output: {f'<code>{free_out}</code>' if free_out else '❌ Not set'}\n"
                f"💎 Premium Output: {f'<code>{prem_out}</code>' if prem_out else '❌ Not set'}\n"
                f"\n<b>⚙️ BOT SETTINGS:</b>\n"
                f"• Status: <b>{'🔴 PAUSED' if config.get('paused', False) else '🟢 ACTIVE'}</b>\n"
                f"• Delay: <b>{config.get('delay_seconds', DEFAULT_DELAY_SECONDS)}s</b>\n"
                f"• Instant Send: <b>{'✅ On' if config.get('instant_send', False) else '❌ Off'}</b>\n"
                f"• Scraped Cards: <b>{len(scraped)}</b>\n"
            )
            
            buttons = [
                [InlineKeyboardButton("📥 Manage Inputs", callback_data="cmd_list_groups")],
                [
                    InlineKeyboardButton("🆓 Manage Free", callback_data="cmd_set_output"),
                    InlineKeyboardButton("💎 Manage Premium", callback_data="cmd_set_premium_output")
                ],
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")]
            ]
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            
        elif data == "cmd_list_groups":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            
            # Create inline keyboard with remove buttons for each group
            if not groups:
                text = "<b>📥 Input Groups Management</b>\n\n❌ No groups configured.\n\n<i>Use 'Add Input Group' to start monitoring.</i>"
                buttons = [[InlineKeyboardButton("➕ Add Group", callback_data="cmd_add_group")],
                          [InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")]]
            else:
                text = f"<b>📥 Input Groups ({len(groups)})</b>\n\n<b>Monitored Groups:</b>\n"
                buttons = []
                
                for idx, g in enumerate(groups):
                    text += f"\n{idx+1}. <code>{g}</code>"
                    # Add remove button for each group (max 8 buttons per row to avoid limit)
                    buttons.append([InlineKeyboardButton(f"❌ Remove #{idx+1}", callback_data=f"remove_input_{idx}")])
                
                text += "\n\n<i>Click button below to remove a group</i>"
                buttons.append([InlineKeyboardButton("➕ Add New Group", callback_data="cmd_add_group")])
                buttons.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")])
            
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            
        elif data == "cmd_toggle_pause":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            config["paused"] = not config.get("paused", False)
            save_json(CONFIG_FILE, config)
            status = "⏸️ Paused" if config["paused"] else "▶️ Resumed"
            await query.edit_message_text(f"<b>{status}</b>\n\nPeriodic sender has been {status.lower()}.", parse_mode="HTML")
            
        elif data == "cmd_add_group":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            text = (
                "<b>➕ Add Group</b>\n\n"
                "Send the group username, ID, or invite link:\n\n"
                "<b>Format:</b>\n"
                "<code>@groupname</code>\n"
                "<code>-1001234567890</code>\n"
                "<code>https://t.me/+invitelink</code>\n\n"
                "<i>Send it as a reply to this message or just send it.</i>"
            )
            await query.edit_message_text(text, parse_mode="HTML")
            context.user_data['awaiting'] = 'add_group'
            
        elif data.startswith("remove_input_"):
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            try:
                idx = int(data.split("_")[2])
                if 0 <= idx < len(groups):
                    removed = groups.pop(idx)
                    save_json(GROUPS_FILE, groups)
                    await query.answer(f"✅ Removed: {removed}", show_alert=True)
                    # Show updated list
                    await button_callback_handler(update, context) if data == "cmd_list_groups" else None
                    # Refresh to show updated list
                    text = f"<b>✅ Group Removed</b>\n\n<code>{removed}</code>\n\n<b>Remaining:</b> {len(groups)} groups"
                    buttons = [[InlineKeyboardButton("📋 View All Groups", callback_data="cmd_list_groups")],
                              [InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")]]
                    keyboard = InlineKeyboardMarkup(buttons)
                    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
                else:
                    await query.answer("❌ Invalid group index", show_alert=True)
            except Exception as e:
                await query.answer(f"❌ Error: {e}", show_alert=True)
            
        elif data == "cmd_set_output":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            current = config.get('output_group')
            status = f"<code>{current}</code>" if current else "❌ <b>Not configured</b>"
            
            text = (
                "<b>🆓 Free Cards Output Channel</b>\n\n"
                f"<b>Current Setting:</b>\n{status}\n\n"
                "<b>To change:</b>\n"
                "Send channel/group ID or username:\n\n"
                "<b>Examples:</b>\n"
                "<code>@channelname</code>\n"
                "<code>-1001234567890</code>\n\n"
                "<i>💡 Make sure bot is admin in the channel!</i>"
            )
            
            buttons = []
            if current:
                buttons.append([InlineKeyboardButton("🗑️ Remove Output", callback_data="remove_free_output")])
            buttons.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")])
            
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            context.user_data['awaiting'] = 'set_output'
            
        elif data == "cmd_set_premium_output":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            current = config.get('premium_output_group')
            status = f"<code>{current}</code>" if current else "❌ <b>Not configured</b>"
            
            text = (
                "<b>💎 Premium Cards Output Channel</b>\n\n"
                f"<b>Current Setting:</b>\n{status}\n\n"
                "<b>To change:</b>\n"
                "Send channel/group ID or username:\n\n"
                "<b>Examples:</b>\n"
                "<code>@channelname</code>\n"
                "<code>-1001234567890</code>\n\n"
                "<i>💡 Make sure bot is admin in the channel!</i>"
            )
            
            buttons = []
            if current:
                buttons.append([InlineKeyboardButton("🗑️ Remove Output", callback_data="remove_premium_output")])
            buttons.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")])
            
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            context.user_data['awaiting'] = 'set_premium_output'
            
        elif data == "cmd_set_delay":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            text = (
                "<b>⏱️ Set Send Delay</b>\n\n"
                "Send the delay time:\n\n"
                "<b>Format:</b>\n"
                "<code>30min</code> or <code>1800sec</code>\n\n"
                f"<b>Current:</b> {config.get('delay_seconds')} seconds"
            )
            await query.edit_message_text(text, parse_mode="HTML")
            context.user_data['awaiting'] = 'set_delay'
            
        elif data == "cmd_manual_scrape":
            if not is_admin:
                await query.edit_message_text("⛔ Only admins can use this.")
                return
            text = (
                "<b>🔍 Manual Scrape</b>\n\n"
                "Send scrape parameters in this format:\n\n"
                "<code>username limit [BIN/BANK]</code>\n\n"
                "<b>Examples:</b>\n"
                "<code>@cardgroup 50</code>\n"
                "<code>cardchannel 100 123456</code>\n"
                "<code>@group 30 CHASE</code>"
            )
            await query.edit_message_text(text, parse_mode="HTML")
            context.user_data['awaiting'] = 'manual_scrape'
            
        elif data == "cmd_manage_admins":
            if not is_owner:
                await query.edit_message_text("⛔ Only owner can use this.")
                return
            admins = load_admins()
            admin_list = "\n".join([f"• {nick} — <code>{uid}</code>" for uid, nick in admins.items()]) if admins else "No admins set."
            text = (
                f"<b>👑 Admin Management</b>\n\n"
                f"<b>Owner:</b> <code>{OWNER_ID}</code>\n\n"
                f"<b>Admins:</b>\n{admin_list}\n\n"
                "<b>Commands:</b>\n"
                "<code>/promote [id] [nickname]</code>\n"
                "<code>/demote [id]</code>"
            )
            await query.edit_message_text(text, parse_mode="HTML")
            
        elif data == "cmd_manage_links":
            if not is_owner:
                await query.edit_message_text("⛔ Only owner can use this.")
                return
            
            links = config.get("button_links", {})
            text = (
                "<b>🔗 Message Button Links Management</b>\n\n"
                "<b>Current Button Links:</b>\n\n"
                f"1️⃣ <b>PREMIUM:</b>\n<code>{links.get('premium', 'Not set')}</code>\n\n"
                f"2️⃣ <b>PAY HERE:</b>\n<code>{links.get('pay_here', 'Not set')}</code>\n\n"
                f"3️⃣ <b>CC CHECKER:</b>\n<code>{links.get('cc_checker', 'Not set')}</code>\n\n"
                f"4️⃣ <b>OWNER:</b>\n<code>{links.get('owner', 'Not set')}</code>\n\n"
                "<i>Click below to modify a button link</i>"
            )
            
            buttons = [
                [InlineKeyboardButton("1️⃣ Edit PREMIUM", callback_data="edit_link_premium")],
                [InlineKeyboardButton("2️⃣ Edit ADD BOT TO YOUR  GROUP", callback_data="edit_link_pay_here")],
                [InlineKeyboardButton("3️⃣ Edit CC CHECKER", callback_data="edit_link_cc_checker")],
                [InlineKeyboardButton("4️⃣ Edit OWNER", callback_data="edit_link_owner")],
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")]
            ]
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            
        elif data.startswith("edit_link_"):
            if not is_owner:
                await query.answer("⛔ Only owner can use this.", show_alert=True)
                return
            
            link_type = data.replace("edit_link_", "")
            link_names = {
                "premium": "PREMIUM",
                "pay_here": "PAY HERE",
                "cc_checker": "CC CHECKER",
                "owner": "OWNER"
            }
            
            current = config.get("button_links", {}).get(link_type, "Not set")
            
            text = (
                f"<b>✏️ Edit {link_names.get(link_type, 'Link')}</b>\n\n"
                f"<b>Current Link:</b>\n<code>{current}</code>\n\n"
                "<b>Send new link:</b>\n"
                "Format: <code>https://t.me/channel</code>\n\n"
                "<i>💡 Make sure it's a valid Telegram link!</i>"
            )
            
            buttons = [
                [InlineKeyboardButton("🔙 Back to Links", callback_data="cmd_manage_links")],
                [InlineKeyboardButton("🏠 Main Menu", callback_data="cmd_refresh")]
            ]
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            context.user_data['awaiting'] = f'edit_link_{link_type}'
            
        elif data == "remove_free_output":
            if not is_admin:
                await query.answer("⛔ Only admins can use this.", show_alert=True)
                return
            config["output_group"] = None
            save_json(CONFIG_FILE, config)
            await query.answer("✅ Free output channel removed", show_alert=True)
            text = (
                "<b>✅ Free Output Removed</b>\n\n"
                "Free cards output channel has been removed.\n\n"
                "<i>Set a new channel to resume sending free cards.</i>"
            )
            buttons = [[InlineKeyboardButton("➕ Set New Output", callback_data="cmd_set_output")],
                      [InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")]]
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            
        elif data == "remove_premium_output":
            if not is_admin:
                await query.answer("⛔ Only admins can use this.", show_alert=True)
                return
            config["premium_output_group"] = None
            save_json(CONFIG_FILE, config)
            await query.answer("✅ Premium output channel removed", show_alert=True)
            text = (
                "<b>✅ Premium Output Removed</b>\n\n"
                "Premium cards output channel has been removed.\n\n"
                "<i>Set a new channel to resume sending premium cards.</i>"
            )
            buttons = [[InlineKeyboardButton("➕ Set New Output", callback_data="cmd_set_premium_output")],
                      [InlineKeyboardButton("🔙 Back to Menu", callback_data="cmd_refresh")]]
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            
        elif data == "cmd_refresh":
            # Show the main menu again
            await start_handler(update, context)
            
    except Exception as e:
        print(f"[button_callback_error] {e}")
        await query.edit_message_text(f"❌ Error: {str(e)}")


# ---------- Text message handler for awaiting inputs ----------
async def text_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    
    user = update.effective_user
    is_admin = is_admin_uid(user.id) or is_owner_uid(user.id)
    
    awaiting = context.user_data.get('awaiting')
    if not awaiting:
        return
    
    text = update.message.text.strip()
    
    try:
        if awaiting == 'add_group' and is_admin:
            raw = text
            if raw.startswith("https://t.me/"):
                raw = raw.split("/")[-1]
            if raw in groups:
                await update.message.reply_text("<b>✅ Group already in list</b>", parse_mode="HTML")
            else:
                groups.append(raw)
                save_json(GROUPS_FILE, groups)
                await update.message.reply_text(f"<b>✅ Added group:</b> <code>{raw}</code>", parse_mode="HTML")
            context.user_data['awaiting'] = None
            
        elif awaiting == 'remove_group' and is_admin:
            raw = text
            if raw.startswith("https://t.me/"):
                raw = raw.split("/")[-1]
            if raw in groups:
                groups.remove(raw)
                save_json(GROUPS_FILE, groups)
                await update.message.reply_text(f"<b>✅ Removed group:</b> <code>{raw}</code>", parse_mode="HTML")
            else:
                await update.message.reply_text("<b>❌ Group not in list</b>", parse_mode="HTML")
            context.user_data['awaiting'] = None
            
        elif awaiting == 'set_output' and is_admin:
            config["output_group"] = text
            save_json(CONFIG_FILE, config)
            await update.message.reply_text(f"<b>✅ Free cards output set to:</b> <code>{text}</code>", parse_mode="HTML")
            context.user_data['awaiting'] = None
            
        elif awaiting == 'set_premium_output' and is_admin:
            config["premium_output_group"] = text
            save_json(CONFIG_FILE, config)
            await update.message.reply_text(f"<b>✅ Premium cards output set to:</b> <code>{text}</code>", parse_mode="HTML")
            context.user_data['awaiting'] = None
            
        elif awaiting == 'set_delay' and is_admin:
            try:
                if text.endswith("min"):
                    seconds = int(text[:-3]) * 60
                elif text.endswith("sec"):
                    seconds = int(text[:-3])
                else:
                    seconds = int(text)
                config["delay_seconds"] = seconds
                save_json(CONFIG_FILE, config)
                await update.message.reply_text(f"<b>✅ Delay set to:</b> {seconds} seconds", parse_mode="HTML")
            except Exception:
                await update.message.reply_text("<b>❌ Invalid format</b>\nUse: 30min or 1800sec", parse_mode="HTML")
            context.user_data['awaiting'] = None
            
        elif awaiting == 'manual_scrape' and is_admin:
            parts = text.split()
            if len(parts) < 2:
                await update.message.reply_text("<b>❌ Invalid format</b>\nUse: username limit [BIN/BANK]", parse_mode="HTML")
                context.user_data['awaiting'] = None
                return
            
            # Simulate /scr command
            context.args = parts
            await scr_cmd(update, context)
            context.user_data['awaiting'] = None
        
        elif awaiting.startswith('edit_link_'):
            is_owner = is_owner_uid(user.id)
            if not is_owner:
                await update.message.reply_text("⛔ Only owner can modify button links.", parse_mode="HTML")
                context.user_data['awaiting'] = None
                return
            
            link_type = awaiting.replace('edit_link_', '')
            new_link = text.strip()
            
            # Basic validation
            if not (new_link.startswith('https://t.me/') or new_link.startswith('http://t.me/')):
                await update.message.reply_text(
                    "<b>❌ Invalid Link Format</b>\n\n"
                    "Link must start with <code>https://t.me/</code>\n\n"
                    "<b>Examples:</b>\n"
                    "✅ <code>https://t.me/channel</code>\n"
                    "✅ <code>https://t.me/+invitelink</code>",
                    parse_mode="HTML"
                )
                return
            
            # Update the link
            if "button_links" not in config:
                config["button_links"] = {}
            
            config["button_links"][link_type] = new_link
            save_json(CONFIG_FILE, config)
            
            link_names = {
                "premium": "PREMIUM",
                "pay_here": "PAY HERE",
                "cc_checker": "CC CHECKER",
                "owner": "OWNER"
            }
            
            await update.message.reply_text(
                f"<b>✅ Link Updated Successfully!</b>\n\n"
                f"<b>{link_names.get(link_type, 'Button')}:</b>\n"
                f"<code>{new_link}</code>\n\n"
                "<i>This link will now appear in all bot messages!</i>",
                parse_mode="HTML"
            )
            context.user_data['awaiting'] = None
            
    except Exception as e:
        print(f"[text_input_handler_error] {e}")
        await update.message.reply_text(f"❌ Error: {str(e)}")
        context.user_data['awaiting'] = None


# ---------- MAIN ----------
async def main():
    global pyro
    # quick info about TgCrypto
    try:
        import tgcrypto  # type: ignore
    except Exception:
        print("WARNING: TgCrypto is missing. Pyrogram will work, but slower. Install with: pip install TgCrypto")

    SESSION = os.environ.get("PYRO_SESSION", "AQJcl90AvP3D69MoFcD9ow9_3UkcvphgDEPx4HNHDqcUhJ35SitGZMUQZo4SJSA6wOK7uHKLz4gDEfnRDHHb86n1g5Wu02_zU4LUyypfzvsbhkpexcISTUkDzsNvYD3WKllYRPu7YD0VYzQByQW79EXgQl0zDudwxIdiuLVSUIvSyYIz8veTSblOTjW4WQFu1l-_a0Hlcs8bI9edu1xYcmAN5mozu6DTg2eyB_2I9G7OcOzunWFrfYZcyBYzCyt1Km9sL-Uf0ezNOpNwbh1lZ8p6bx6HkJ0x7_BwBpz20TDCY63dnccPYlZMhnsFciIzwxNuy9h7oHFxphDNREO5hWm_jOX3PQAAAAH1RfeqAA")
    if not SESSION:
        print("ERROR: Set PYRO_SESSION environment variable to your Pyrogram session string.")
        return

    pyro = Client(name="S-crapper", api_id=API_ID, api_hash=API_HASH, session_string=SESSION)
    await pyro.start()
    print("[pyro] Pyrogram started")

    # register pyrogram message handler for real-time scraping
    try:
        pyro.add_handler(PyroMessageHandler(pyro_message_handler, py_filters.text | py_filters.caption))
        print("[pyro] realtime message handler registered")
    except Exception as e:
        print(f"[pyro-handler-register] {e}")

    request = HTTPXRequest(connection_pool_size=20)
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .get_updates_request(request)
        .build()
    )

    # store PTB app globally so pyro handler can access it for instant sends
    globals()['PTB_APP_GLOBAL'] = app

    # register original handlers + new ones
    app.add_handler(CommandHandler("add_group", add_group_handler))
    app.add_handler(CommandHandler("set_output_group", set_output_group_handler))
    app.add_handler(CommandHandler("set_premium_output", set_premium_output_handler))
    app.add_handler(CommandHandler("delay", delay_handler))
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("scr", scr_cmd))
    app.add_handler(CommandHandler("promote", cmd_promote))
    app.add_handler(CommandHandler("demote", cmd_demote))
    app.add_handler(CommandHandler("admins", cmd_admins))

    # new helpers
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("pause", pause_cmd))
    app.add_handler(CommandHandler("resume", resume_cmd))
    app.add_handler(CommandHandler("list_groups", list_groups_cmd))
    app.add_handler(CommandHandler("remove_group", remove_group_cmd))
    
    # Add callback query handler for buttons
    from telegram.ext import CallbackQueryHandler, MessageHandler, filters as ptb_filters
    app.add_handler(CallbackQueryHandler(button_callback_handler))
    app.add_handler(MessageHandler(ptb_filters.TEXT & ~ptb_filters.COMMAND, text_input_handler))

    await app.initialize()
    await app.start()
    print("[ptb] Bot started")

    try:
        try:
            await app.updater.start_polling()
        except Exception as e:
            print(f"[updater-start-polling] {e}")

        # Notify owner that bot is online
        try:
            startup_message = (
                "🟢 <b>BOT IS NOW ONLINE</b> 🟢\n\n"
                "═══════════════════\n"
                "🤖 <b>Premium Scraper Bot</b>\n"
                f"⏰ <b>Started:</b> {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC\n\n"
                "✅ All systems operational\n"
                "🔍 Real-time scraping: <b>ACTIVE</b>\n"
                f"📊 Groups monitored: <b>{len(groups)}</b>\n"
                f"💾 Scraped cards: <b>{len(scraped)}</b>\n"
                f"⏱️ Send delay: <b>{config.get('delay_seconds', DEFAULT_DELAY_SECONDS)}s</b>\n"
                "═══════════════════\n"
                "💎 Ready to scrape premium cards!"
            )
            await send_message_with_buttons(app.bot, OWNER_ID, startup_message, parse_mode="HTML")
            print(f"[startup] Notified owner {OWNER_ID} that bot is online")
        except Exception as e:
            print(f"[startup-notification-failed] {e}")

        # start background tasks
        loop = asyncio.get_event_loop()
        loop.create_task(background_scraper(pyro, app))
        loop.create_task(periodic_sender(app))

        # run forever
        while True:
            await asyncio.sleep(1)
    finally:
        try:
            await app.updater.stop()
        except Exception:
            pass
        try:
            await app.stop()
        except Exception:
            pass
        try:
            await pyro.stop()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
