import json
import logging
import asyncio
import os
from datetime import datetime, time
import pytz

from telegram import Update, Message
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes, JobQueue

from aiohttp import web
import requests

# Configuration
BOT_TOKEN = os.getenv('BOT_TOKEN')
OWNER_USER_ID = int(os.getenv('OWNER_USER_ID'))  # Replace with your actual owner user ID
SETTINGS_FILE = 'bot_settings.json'
RENDER_EXTERNAL_HOSTNAME = os.getenv('RENDER_EXTERNAL_HOSTNAME')

# Enable logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Default settings
default_settings = {
    'source_channels': [],
    'destination_channel': None,
    'blacklist': [],
    'authorized_users': [OWNER_USER_ID],
    'allowed_media_types': ['text', 'photo', 'video', 'document', 'audio', 'animation', 'sticker'],
    'forward_delay': 0,
    'replace_rules': {},
    'stats': {'forwarded_posts': 0, 'blocked_posts': 0, 'blocked_by_blacklist': 0, 'blocked_by_media_type': 0},
    'schedule_enabled': False,
    'start_hour': 0,
    'end_hour': 23,
    'timezone': 'UTC',
    'queued_posts': []
}
settings = {}

# --- Persistence Functions ---
def load_settings():
    global settings
    try:
        with open(SETTINGS_FILE, 'r') as f:
            loaded_settings = json.load(f)
        # Merge loaded settings with default settings to handle new keys
        settings = default_settings.copy()
        for key, value in loaded_settings.items():
            if key in settings:
                settings[key] = value
        logger.info("Settings loaded successfully.")
    except FileNotFoundError:
        settings = default_settings.copy()
        logger.warning("Settings file not found. Using default settings.")
    except json.JSONDecodeError:
        settings = default_settings.copy()
        logger.error("Error decoding settings file. Using default settings.")
    save_settings() # Save to ensure file exists and is valid

def save_settings():
    with open(SETTINGS_FILE, 'w') as f:
        json.dump(settings, f, indent=4)
    logger.info("Settings saved successfully.")

# --- Authorization Decorator ---
def authorized_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        if user_id not in settings['authorized_users']:
            await update.message.reply_text("You are not authorized to use this command.")
            logger.warning(f"Unauthorized access attempt by user {user_id} to command {func.__name__}")
            return
        return await func(update, context)
    return wrapper

def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        if user_id != OWNER_USER_ID:
            await update.message.reply_text("This command can only be used by the bot owner.")
            logger.warning(f"Unauthorized owner-only access attempt by user {user_id} to command {func.__name__}")
            return
        return await func(update, context)
    return wrapper

# --- Helper Functions ---
def get_media_type(message: Message) -> str:
    if message.text:
        return 'text'
    elif message.photo:
        return 'photo'
    elif message.video:
        return 'video'
    elif message.document:
        return 'document'
    elif message.audio:
        return 'audio'
    elif message.animation:
        return 'animation'
    elif message.sticker:
        return 'sticker'
    return 'unknown'

def get_current_time_in_timezone() -> datetime:
    tz = pytz.timezone(settings['timezone'])
    return datetime.now(tz)

def is_active_hours() -> bool:
    if not settings['schedule_enabled']:
        return True

    current_time = get_current_time_in_timezone()
    current_hour = current_time.hour

    start = settings['start_hour']
    end = settings['end_hour']

    if start <= end:
        return start <= current_hour <= end
    else:  # Schedule spans across midnight
        return current_hour >= start or current_hour <= end

async def process_queue(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not settings['queued_posts']:
        logger.info("Queue is empty. Nothing to forward.")
        return

    logger.info(f"Processing {len(settings['queued_posts'])} queued posts...")
    posts_to_process = list(settings['queued_posts'])
    settings['queued_posts'].clear()
    save_settings()

    for post_data in posts_to_process:
        try:
            destination_chat_id = settings['destination_channel']
            if not destination_chat_id:
                logger.warning("Destination channel not set. Cannot forward queued message.")
                continue

            # Reconstruct message for forwarding or sending
            if post_data.get('replaced_text'): # If text was replaced, send as new message
                await context.bot.send_message(
                    chat_id=destination_chat_id,
                    text=post_data['replaced_text'],
                    parse_mode=post_data.get('parse_mode')
                )
            else: # Otherwise, forward the original message
                await context.bot.forward_message(
                    chat_id=destination_chat_id,
                    from_chat_id=post_data['source_chat_id'],
                    message_id=post_data['message_id']
                )
            settings['stats']['forwarded_posts'] += 1
            logger.info(f"Forwarded queued message {post_data['message_id']} from {post_data['source_chat_id']} to {destination_chat_id}")
            await asyncio.sleep(settings['forward_delay']) # Apply delay between queued posts
        except Exception as e:
            logger.error(f"Error forwarding queued message {post_data.get('message_id')}: {e}")
            await context.bot.send_message(OWNER_USER_ID, f"Error forwarding queued message from {post_data.get('source_chat_id')}: {e}")
    save_settings()
    logger.info("Finished processing queued posts.")

# --- Command Handlers ---
@authorized_only
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Hello! I'm your forwarding bot. Use /help to see available commands.")

@authorized_only
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    help_text = (
        "Here are the commands you can use:\n\n"
        "*Channel Management*\n"
        "/add_source <channel_id or @username> - Add a source channel\n"
        "/remove_source <channel_id or @username> - Remove a source channel\n"
        "/list_sources - List all source channels\n"
        "/set_destination <channel_id or @username> - Set destination channel\n"
        "/show_destination - Show current destination channel\n\n"
        "*Blacklist Management*\n"
        "/add_blacklist <word/phrase> - Add to blacklist\n"
        "/remove_blacklist <word/phrase> - Remove from blacklist\n"
        "/list_blacklist - Show all blacklisted words\n\n"
        "*Media Type Filter*\n"
        "/allow_media <type> - Allow a media type (e.g., text, photo, video, document, audio, animation, sticker)\n"
        "/block_media <type> - Block a media type\n"
        "/list_media - Show allowed/blocked media types\n\n"
        "*Forward Delay*\n"
        "/set_delay <seconds> - Set delay in seconds (0 = no delay)\n"
        "/show_delay - Show current delay\n\n"
        "*Caption/Text Replacement*\n"
        "/add_replace <old_word> | <new_word> - Add a replacement rule\n"
        "/remove_replace <old_word> - Remove a replacement rule\n"
        "/list_replace - Show all replacement rules\n\n"
        "*Schedule Forward*\n"
        "/set_schedule <start_hour> <end_hour> - Set active forwarding hours (24h format, e.g., 8 22)\n"
        "/disable_schedule - Disable schedule (forward 24/7)\n"
        "/show_schedule - Show current schedule settings\n"
        "/set_timezone <timezone> - Set timezone (e.g., Asia/Yangon, America/New_York)\n"
        "/show_queue - Show how many posts are queued waiting to be forwarded\n\n"
        "*Statistics*\n"
        "/stats - Show forwarding statistics\n"
        "/reset_stats - Reset statistics\n\n"
        "*User Management (Owner Only)*\n"
        "/add_user <user_id> - Add authorized user\n"
        "/remove_user <user_id> - Remove authorized user\n"
        "/list_users - List authorized users\n\n"
        "/help - Show this help message"
    )
    await update.message.reply_text(help_text, parse_mode='Markdown')

@authorized_only
async def add_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /add_source <channel_id or @username>")
        return
    
    channel_identifier = context.args[0]
    if channel_identifier not in settings['source_channels']:
        settings['source_channels'].append(channel_identifier)
        save_settings()
        await update.message.reply_text(f"Source channel '{channel_identifier}' added.")
    else:
        await update.message.reply_text(f"Source channel '{channel_identifier}' is already in the list.")

@authorized_only
async def remove_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /remove_source <channel_id or @username>")
        return
    
    channel_identifier = context.args[0]
    if channel_identifier in settings['source_channels']:
        settings['source_channels'].remove(channel_identifier)
        save_settings()
        await update.message.reply_text(f"Source channel '{channel_identifier}' removed.")
    else:
        await update.message.reply_text(f"Source channel '{channel_identifier}' not found in the list.")

@authorized_only
async def list_sources(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings['source_channels']:
        sources = "\n".join(settings['source_channels'])
        await update.message.reply_text(f"Current source channels:\n{sources}")
    else:
        await update.message.reply_text("No source channels added yet.")

@authorized_only
async def set_destination(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /set_destination <channel_id or @username>")
        return
    
    channel_identifier = context.args[0]
    settings['destination_channel'] = channel_identifier
    save_settings()
    await update.message.reply_text(f"Destination channel set to '{channel_identifier}'.")

@authorized_only
async def show_destination(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings['destination_channel']:
        await update.message.reply_text(f"Current destination channel: '{settings['destination_channel']}'.")
    else:
        await update.message.reply_text("Destination channel is not set.")

@authorized_only
async def add_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /add_blacklist <word/phrase>")
        return
    
    phrase = " ".join(context.args).lower()
    if phrase not in settings['blacklist']:
        settings['blacklist'].append(phrase)
        save_settings()
        await update.message.reply_text(f"'{phrase}' added to blacklist.")
    else:
        await update.message.reply_text(f"'{phrase}' is already in the blacklist.")

@authorized_only
async def remove_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /remove_blacklist <word/phrase>")
        return
    
    phrase = " ".join(context.args).lower()
    if phrase in settings['blacklist']:
        settings['blacklist'].remove(phrase)
        save_settings()
        await update.message.reply_text(f"'{phrase}' removed from blacklist.")
    else:
        await update.message.reply_text(f"'{phrase}' not found in blacklist.")

@authorized_only
async def list_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings['blacklist']:
        blacklist_items = "\n".join(settings['blacklist'])
        await update.message.reply_text(f"Current blacklist:\n{blacklist_items}")
    else:
        await update.message.reply_text("Blacklist is empty.")

@owner_only
async def add_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /add_user <user_id>")
        return
    
    try:
        user_id = int(context.args[0])
        if user_id not in settings['authorized_users']:
            settings['authorized_users'].append(user_id)
            save_settings()
            await update.message.reply_text(f"User {user_id} added to authorized users.")
        else:
            await update.message.reply_text(f"User {user_id} is already an authorized user.")
    except ValueError:
        await update.message.reply_text("Invalid user ID. Please provide a numeric user ID.")

@owner_only
async def remove_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /remove_user <user_id>")
        return
    
    try:
        user_id = int(context.args[0])
        if user_id == OWNER_USER_ID:
            await update.message.reply_text("The owner cannot be removed from authorized users.")
            return
        if user_id in settings['authorized_users']:
            settings['authorized_users'].remove(user_id)
            save_settings()
            await update.message.reply_text(f"User {user_id} removed from authorized users.")
        else:
            await update.message.reply_text(f"User {user_id} is not an authorized user.")
    except ValueError:
        await update.message.reply_text("Invalid user ID. Please provide a numeric user ID.")

@authorized_only
async def list_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings['authorized_users']:
        users = "\n".join(map(str, settings['authorized_users']))
        await update.message.reply_text(f"Authorized users:\n{users}")
    else:
        await update.message.reply_text("No authorized users found (this should not happen as owner is always authorized).")

@authorized_only
async def allow_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /allow_media <type> (e.g., text, photo, video, document, audio, animation, sticker)")
        return
    
    media_type = context.args[0].lower()
    if media_type not in default_settings['allowed_media_types']:
        await update.message.reply_text(f"Invalid media type: {media_type}. Allowed types are: {', '.join(default_settings['allowed_media_types'])}")
        return
    
    if media_type not in settings['allowed_media_types']:
        settings['allowed_media_types'].append(media_type)
        save_settings()
        await update.message.reply_text(f"Media type '{media_type}' allowed.")
    else:
        await update.message.reply_text(f"Media type '{media_type}' is already allowed.")

@authorized_only
async def block_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /block_media <type> (e.g., text, photo, video, document, audio, animation, sticker)")
        return
    
    media_type = context.args[0].lower()
    if media_type not in default_settings['allowed_media_types']:
        await update.message.reply_text(f"Invalid media type: {media_type}. Allowed types are: {', '.join(default_settings['allowed_media_types'])}")
        return

    if media_type in settings['allowed_media_types']:
        settings['allowed_media_types'].remove(media_type)
        save_settings()
        await update.message.reply_text(f"Media type '{media_type}' blocked.")
    else:
        await update.message.reply_text(f"Media type '{media_type}' is already blocked.")

@authorized_only
async def list_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    allowed = ", ".join(settings['allowed_media_types'])
    blocked_types = [t for t in default_settings['allowed_media_types'] if t not in settings['allowed_media_types']]
    blocked = ", ".join(blocked_types) if blocked_types else "None"
    await update.message.reply_text(f"Allowed media types: {allowed}\nBlocked media types: {blocked}")

@authorized_only
async def set_delay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /set_delay <seconds>")
        return
    
    try:
        delay = int(context.args[0])
        if delay < 0:
            await update.message.reply_text("Delay cannot be negative.")
            return
        settings['forward_delay'] = delay
        save_settings()
        await update.message.reply_text(f"Forward delay set to {delay} seconds.")
    except ValueError:
        await update.message.reply_text("Invalid delay. Please provide a numeric value.")

@authorized_only
async def show_delay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Current forward delay: {settings['forward_delay']} seconds.")

@authorized_only
async def add_replace(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or '|' not in " ".join(context.args):
        await update.message.reply_text("Usage: /add_replace <old_word> | <new_word>")
        return
    
    parts = " ".join(context.args).split('|', 1)
    if len(parts) != 2:
        await update.message.reply_text("Usage: /add_replace <old_word> | <new_word>")
        return
    
    old_word = parts[0].strip()
    new_word = parts[1].strip()

    if old_word and new_word:
        settings['replace_rules'][old_word] = new_word
        save_settings()
        await update.message.reply_text(f"Replacement rule added: '{old_word}' -> '{new_word}'.")
    else:
        await update.message.reply_text("Both old and new words must be non-empty.")

@authorized_only
async def remove_replace(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /remove_replace <old_word>")
        return
    
    old_word = " ".join(context.args).strip()
    if old_word in settings['replace_rules']:
        del settings['replace_rules'][old_word]
        save_settings()
        await update.message.reply_text(f"Replacement rule removed for '{old_word}'.")
    else:
        await update.message.reply_text(f"Replacement rule for '{old_word}' not found.")

@authorized_only
async def list_replace(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings['replace_rules']:
        rules = "\n".join([f"'{k}' -> '{v}'" for k, v in settings['replace_rules'].items()])
        await update.message.reply_text(f"Current replacement rules:\n{rules}")
    else:
        await update.message.reply_text("No replacement rules set.")

@authorized_only
async def set_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) != 2:
        await update.message.reply_text("Usage: /set_schedule <start_hour> <end_hour> (24h format, e.g., 8 22)")
        return
    
    try:
        start_hour = int(context.args[0])
        end_hour = int(context.args[1])
        if not (0 <= start_hour <= 23 and 0 <= end_hour <= 23):
            await update.message.reply_text("Hours must be between 0 and 23.")
            return
        
        settings['start_hour'] = start_hour
        settings['end_hour'] = end_hour
        settings['schedule_enabled'] = True
        save_settings()
        await update.message.reply_text(f"Forwarding schedule set from {start_hour}:00 to {end_hour}:00. Scheduling enabled.")
    except ValueError:
        await update.message.reply_text("Invalid hours. Please provide numeric values.")

@authorized_only
async def disable_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings['schedule_enabled'] = False
    save_settings()
    await update.message.reply_text("Forwarding schedule disabled. Bot will forward 24/7.")

@authorized_only
async def show_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if settings['schedule_enabled']:
        await update.message.reply_text(f"Schedule enabled: Yes\nActive hours: {settings['start_hour']}:00 - {settings['end_hour']}:00\nTimezone: {settings['timezone']}")
    else:
        await update.message.reply_text("Schedule enabled: No (Bot forwards 24/7)")

@authorized_only
async def set_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /set_timezone <timezone> (e.g., Asia/Yangon, America/New_York). Find valid timezones at https://en.wikipedia.org/wiki/List_of_tz_database_time_zones")
        return
    
    tz_name = " ".join(context.args)
    try:
        pytz.timezone(tz_name)
        settings['timezone'] = tz_name
        save_settings()
        await update.message.reply_text(f"Timezone set to '{tz_name}'.")
    except pytz.exceptions.UnknownTimeZoneError:
        await update.message.reply_text(f"Unknown timezone: '{tz_name}'. Please provide a valid timezone from the list.")

@authorized_only
async def show_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"There are {len(settings['queued_posts'])} posts in the queue.")

@authorized_only
async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    s = settings['stats']
    stats_text = (
        f"*Bot Statistics*\n"
        f"Forwarded Posts: {s['forwarded_posts']}\n"
        f"Blocked Posts: {s['blocked_posts']}\n"
        f"  - By Blacklist: {s['blocked_by_blacklist']}\n"
        f"  - By Media Type: {s['blocked_by_media_type']}"
    )
    await update.message.reply_text(stats_text, parse_mode='Markdown')

@authorized_only
async def reset_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings['stats'] = {'forwarded_posts': 0, 'blocked_posts': 0, 'blocked_by_blacklist': 0, 'blocked_by_media_type': 0}
    save_settings()
    await update.message.reply_text("Statistics have been reset.")

# --- Message Handler ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.channel_post:
        message = update.channel_post
    elif update.message:
        message = update.message
    else:
        return

    # Ignore messages from the bot itself
    if message.from_user and message.from_user.id == context.bot.id:
        return

    # Check if message is from a source channel
    if str(message.chat.id) not in settings['source_channels'] and message.chat.username not in settings['source_channels']:
        # logger.info(f"Ignoring message from non-source chat {message.chat.id}")
        return

    # Check if destination channel is set
    if not settings['destination_channel']:
        logger.warning("Destination channel not set. Cannot forward message.")
        if message.from_user: # Only reply if it's a user message, not channel post
            await message.reply_text("Error: Destination channel is not set. Please use /set_destination.")
        return

    # Blacklist check
    text_content = message.text or message.caption or ""
    for phrase in settings['blacklist']:
        if phrase.lower() in text_content.lower():
            settings['stats']['blocked_posts'] += 1
            settings['stats']['blocked_by_blacklist'] += 1
            save_settings()
            logger.info(f"Blocked message {message.message_id} due to blacklist phrase: '{phrase}'")
            return

    # Media type check
    media_type = get_media_type(message)
    if media_type not in settings['allowed_media_types']:
        settings['stats']['blocked_posts'] += 1
        settings['stats']['blocked_by_media_type'] += 1
        save_settings()
        logger.info(f"Blocked message {message.message_id} due to disallowed media type: '{media_type}'")
        return

    # Apply replacement rules
    replaced_text = text_content
    if settings['replace_rules']:
        for old, new in settings['replace_rules'].items():
            replaced_text = replaced_text.replace(old, new)
    
    # If scheduling is enabled and it's outside active hours, queue the post
    if settings['schedule_enabled'] and not is_active_hours():
        post_data = {
            'source_chat_id': message.chat.id,
            'message_id': message.message_id,
            'replaced_text': replaced_text if replaced_text != text_content else None, # Only store if changed
            'parse_mode': 'Markdown' if message.parse_mode == 'Markdown' else None # Preserve parse mode if text changed
        }
        settings['queued_posts'].append(post_data)
        save_settings()
        settings['stats']['blocked_posts'] += 1 # Count as blocked for now, will be forwarded later
        logger.info(f"Queued message {message.message_id} for later forwarding due to schedule.")
        return

    # Forward or send message
    try:
        destination_chat_id = settings['destination_channel']
        if replaced_text != text_content: # If text was replaced, send as new message
            await context.bot.send_message(
                chat_id=destination_chat_id,
                text=replaced_text,
                parse_mode='Markdown' if message.parse_mode == 'Markdown' else None
            )
        else: # Otherwise, forward the original message
            await context.bot.forward_message(
                chat_id=destination_chat_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id
            )
        settings['stats']['forwarded_posts'] += 1
        save_settings()
        logger.info(f"Forwarded message {message.message_id} from {message.chat.id} to {destination_chat_id}")
        if settings['forward_delay'] > 0:
            await asyncio.sleep(settings['forward_delay'])
    except Exception as e:
        logger.error(f"Error forwarding message {message.message_id}: {e}")
        if message.from_user: # Only reply if it's a user message
            await message.reply_text(f"Error forwarding message: {e}")
        await context.bot.send_message(OWNER_USER_ID, f"Error forwarding message {message.message_id} from {message.chat.id}: {e}")

# --- Health Check and Keep-Alive ---
async def health_check(request):
    return web.Response(text="Bot is running!")

async def keep_alive():
    if RENDER_EXTERNAL_HOSTNAME:
        health_check_url = f"http://{RENDER_EXTERNAL_HOSTNAME}/health"
        while True:
            try:
                response = requests.get(health_check_url)
                if response.status_code == 200:
                    logger.info(f"Keep-alive ping successful to {health_check_url}")
                else:
                    logger.warning(f"Keep-alive ping failed with status {response.status_code} to {health_check_url}")
            except requests.exceptions.RequestException as e:
                logger.error(f"Keep-alive ping error: {e}")
            await asyncio.sleep(600) # Ping every 10 minutes (600 seconds)
    else:
        logger.warning("RENDER_EXTERNAL_HOSTNAME not set. Keep-alive mechanism disabled.")

async def main():
    # Load settings at startup
    load_settings()

    # Create the Application and pass your bot's token.
    application = Application.builder().token(BOT_TOKEN).build()

    # Get the job queue
    job_queue = application.job_queue

    # Add handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("add_source", add_source))
    application.add_handler(CommandHandler("remove_source", remove_source))
    application.add_handler(CommandHandler("list_sources", list_sources))
    application.add_handler(CommandHandler("set_destination", set_destination))
    application.add_handler(CommandHandler("show_destination", show_destination))
    application.add_handler(CommandHandler("add_blacklist", add_blacklist))
    application.add_handler(CommandHandler("remove_blacklist", remove_blacklist))
    application.add_handler(CommandHandler("list_blacklist", list_blacklist))
    application.add_handler(CommandHandler("add_user", add_user))
    application.add_handler(CommandHandler("remove_user", remove_user))
    application.add_handler(CommandHandler("list_users", list_users))
    application.add_handler(CommandHandler("allow_media", allow_media))
    application.add_handler(CommandHandler("block_media", block_media))
    application.add_handler(CommandHandler("list_media", list_media))
    application.add_handler(CommandHandler("set_delay", set_delay))
    application.add_handler(CommandHandler("show_delay", show_delay))
    application.add_handler(CommandHandler("add_replace", add_replace))
    application.add_handler(CommandHandler("remove_replace", remove_replace))
    application.add_handler(CommandHandler("list_replace", list_replace))
    application.add_handler(CommandHandler("set_schedule", set_schedule))
    application.add_handler(CommandHandler("disable_schedule", disable_schedule))
    application.add_handler(CommandHandler("show_schedule", show_schedule))
    application.add_handler(CommandHandler("set_timezone", set_timezone))
    application.add_handler(CommandHandler("show_queue", show_queue))
    application.add_handler(CommandHandler("stats", stats))
    application.add_handler(CommandHandler("reset_stats", reset_stats))

    application.add_handler(MessageHandler(filters.ALL, handle_message))

    # Schedule the queue processing to run periodically
    job_queue.run_repeating(process_queue, interval=60, first=10) # Run every 60 seconds

    # Start the bot
    await application.run_polling(allowed_updates=Update.ALL_TYPES)

async def start_web_server():
    app = web.Application()
    app.router.add_get('/health', health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', os.getenv('PORT', 8080))
    await site.start()
    logger.info(f"Web server started on port {os.getenv('PORT', 8080)}")
    # Keep the web server running indefinitely
    while True:
        await asyncio.sleep(3600)

if __name__ == '__main__':
    # Run both the bot and the web server concurrently
    loop = asyncio.get_event_loop()
    loop.create_task(main())
    loop.create_task(start_web_server())
    loop.create_task(keep_alive())
    loop.run_forever()
