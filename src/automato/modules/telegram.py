# require python3
# -*- coding: utf-8 -*-

# https://core.telegram.org/bots
# https://github.com/python-telegram-bot/python-telegram-bot

"""
Telegram bot, using python-telegram-bot v22 (asyncio).

The library runs in its own asyncio event loop, in a dedicated thread (the node is not asyncio based):
- telegram commands handlers run the (sync) code of this module in a worker thread (asyncio.to_thread)
- every message is sent with _send(), that only adds it to a queue: it never waits, so it can be called by any thread (usually it's the mqtt one,
  that must not be blocked). The sender thread sends the messages in order, and if telegram servers can't be reached it tries again until they are sent

Commands are accepted only by the chats (or users) listed in "allowed_chats": everyone can write to a bot, and commands can publish every topic on the broker.
The others receive the id to add to the configuration.

@see https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html (manual start/stop, without run_polling)
"""

import asyncio
import collections
import datetime
import logging
import json
import re
import threading
import concurrent.futures
from logging.handlers import TimedRotatingFileHandler

import telegram
from telegram import ReplyParameters
from telegram.ext import Application
from telegram.ext import filters
from telegram.ext import CommandHandler
from telegram.ext import MessageHandler

from automato.core import system
from automato.core import utils
from automato.core.notifications import notifications_levels
from automato.node import node_system as node

definition = {
  'config': {
    "notifications_client_id": "telegram",
    "token": "",
    "connect": True,
    "allowed_chats": [], # Ids of the chats, or of the users, that can send commands to the bot. With an empty list no command is accepted (notifications are sent anyway)
    "exclude_topic_prefixes_in_quick_commands": "home/", # regexp part, example: "home/|net/"
    "quick_commands": True,
    "quick_commands_regexp": "^(?:home/)?(?:get-)?(.*?)(?:/get)?$",
    "log": False,
    # Limits on the notifications up to "threshold_level" (the higher ones are always sent immediately). @see notifications_send
    "threshold_level": "warn",
    "burst_time": "60s", # Notifications are sent together this time after the first one, as a single message (e.g. many devices disconnected at the same moment). Use 0 to disable
    "threshold_entry_max": 4, # Over this number of notifications of the same entry in "threshold_duration", the ones of that entry are collapsed. Use 0 to disable
    "threshold_max": 12, # Over this number of messages in "threshold_duration", all of them are collapsed. Use 0 to disable
    "threshold_duration": "4h",
    "threshold_duration_max": "12h", # Collapsed notifications are sent after this time, even if there are still too many
    # Icon at the beginning of notifications: by type (the "notify_type" of the definition) if it's here, by level otherwise (so a "problem" has the icon of its level). Use {} to disable
    "icons": { "debug": "\u26aa", "info": "\U0001f535", "warn": "\U0001f7e0", "error": "\U0001f534", "critical": "\U0001f6a8", "recovery": "\U0001f7e2", "event": "\U0001f535" },
    "ip_level": "warn", # Notifications of this level (or higher) contain the ip address of the device, if known. Use "" to disable
    "reduce_http_log": True, # Hide INFO logs of httpx/httpcore (a line for each request to telegram servers)
    "send_timeout": 30, # Max seconds to wait for a message to be sent, before trying again
    "send_queue_max": 500, # Max number of messages waiting to be sent (when telegram servers can't be reached). Older ones are lost
    "api_base_url": "", # Bot API server (default: "https://api.telegram.org/bot"; used by tests)
  },
  'run_interval': 600,
}

commands = {}
topics_help = {}

def init(entry):
  if entry.config["connect"]:
    if entry.config["log"]:
      h = TimedRotatingFileHandler(entry.config["log"], when='midnight')
      h.setFormatter(logging.Formatter('%(asctime)s - %(name)s/%(module)s - %(levelname)s - %(message)s'))
      l = logging.getLogger('telegram')
      l.propagate = False
      l.addHandler(h)
    if entry.config["reduce_http_log"]:
      logging.getLogger('httpx').setLevel(logging.WARNING)
      logging.getLogger('httpcore').setLevel(logging.WARNING)
      
    if not _allowed_chats(entry):
      logging.warning("{id}> no allowed_chats in configuration: commands sent to the bot will be refused".format(id = entry.id))
    entry.telegram_refused_chats = set()

    _limits_init(entry)
    
    # https://docs.python-telegram-bot.org/en/stable/telegram.ext.applicationbuilder.html
    builder = Application.builder().token(entry.config['token'])
    if entry.config["api_base_url"]:
      builder = builder.base_url(entry.config["api_base_url"]).base_file_url(entry.config["api_base_url"] + '/file')
    entry.application = builder.build()

    # https://docs.python-telegram-bot.org/en/stable/telegram.ext.commandhandler.html
    entry.application.add_handler(CommandHandler('help', _sync_handler(entry, telegram_help_handler)))
    entry.application.add_handler(CommandHandler('show_setcommands', _sync_handler(entry, telegram_show_setcommands_handler)))
    entry.application.add_handler(CommandHandler('notify_sub', _sync_handler(entry, telegram_notify_sub_handler)))
    entry.application.add_handler(CommandHandler('collapsed', _sync_handler(entry, telegram_collapsed_handler)))
    entry.application.add_handler(MessageHandler(filters.COMMAND, _sync_handler(entry, telegram_generic_message_handler)))
    entry.application.add_error_handler(_sync_error_handler(entry))

    entry.telegram_ready = False
    entry.telegram_failed = False
    entry.telegram_stopping = False
    _sender_init(entry)
    entry.telegram_loop = asyncio.new_event_loop()
    entry.telegram_thread = threading.Thread(target = _telegram_loop_thread, args = [entry], name = 'telegram', daemon = True)
    entry.telegram_thread.start()
    # Not waiting: the bot connects (and retries if telegram servers are unreachable) in background
    entry.telegram_start_future = asyncio.run_coroutine_threadsafe(_telegram_start(entry), entry.telegram_loop)

def _telegram_loop_thread(entry):
  asyncio.set_event_loop(entry.telegram_loop)
  try:
    entry.telegram_loop.run_forever()
  finally:
    entry.telegram_loop.close()

async def _telegram_start(entry):
  delay = 5
  while not entry.telegram_stopping:
    try:
      # Calls get_me (needed for bot.username): fails if telegram servers are not reachable (or token is invalid)
      await entry.application.initialize()
      break
    except telegram.error.InvalidToken:
      logging.error("{id}> telegram token rejected, bot not started".format(id = entry.id))
      entry.telegram_failed = True
      return
    except Exception as e:
      logging.warning("{id}> failed connecting to telegram ({e}), will retry in {delay} seconds ...".format(id = entry.id, e = e, delay = delay))
      await asyncio.sleep(delay)
      delay = min(delay * 2, 300)
  if entry.telegram_stopping:
    return
  try:
    await entry.application.start()
    # bootstrap_retries = -1: retries forever the initial delete_webhook. Errors during polling are logged and retried by the library
    await entry.application.updater.start_polling(bootstrap_retries = -1)
  except Exception:
    logging.exception("{id}> error starting telegram bot".format(id = entry.id))
    entry.telegram_failed = True
    return
  entry.telegram_ready = True
  logging.debug("{id}> telegram bot @{username} started".format(id = entry.id, username = entry.application.bot.username))

async def _telegram_stop(entry):
  app = entry.application
  if app.updater and app.updater.running:
    await app.updater.stop()
  if app.running:
    await app.stop()
  await app.shutdown()

def _sync_handler(entry, handler):
  """
  Returns an async callback for telegram handlers, that executes handler(entry, update, context) in a worker thread, if the sender is authorized
  """
  async def callback(update, context):
    if (update.message or update.edited_message) and _check_authorization(entry, update): # Channel posts have no message
      await asyncio.to_thread(handler, entry, update, context)
  return callback

def _allowed_chats(entry):
  allowed = entry.config['allowed_chats']
  return set(str(v) for v in (allowed if isinstance(allowed, (list, tuple)) else [ allowed ]) if v)

def _check_authorization(entry, update):
  """
  @return True if the chat, or the user, is in "allowed_chats"
  """
  chat_id = str(update.effective_chat.id) if update.effective_chat else ''
  user_id = str(update.effective_user.id) if update.effective_user else ''
  allowed = _allowed_chats(entry)
  if (chat_id and chat_id in allowed) or (user_id and user_id in allowed):
    return True
  # Logged and answered only once for each chat: a stranger must not be able to flood logs and queue
  if chat_id and chat_id not in entry.telegram_refused_chats and len(entry.telegram_refused_chats) < 100:
    entry.telegram_refused_chats.add(chat_id)
    logging.warning("{id}> telegram command refused, chat {chat_id} (user {user_id}) is not in allowed_chats".format(id = entry.id, chat_id = chat_id, user_id = user_id))
    _send(entry, chat_id, _("This chat is not authorized. To authorize it, add its id to \"allowed_chats\" in the configuration of the telegram module: {id}").format(id = chat_id))
  return False

def _sync_error_handler(entry):
  async def callback(update, context):
    telegram_error_handler(entry, update, context)
  return callback

def _send(entry, chat_id, text, reply_to_message_id = None):
  """
  Adds a message to the queue of the messages to send. It never waits, and can be called by any thread
  """
  lost = None
  with entry.telegram_queue_cond:
    if len(entry.telegram_queue) >= entry.config['send_queue_max']:
      lost = entry.telegram_queue.popleft()
    entry.telegram_queue.append({ 'chat_id': chat_id, 'text': text, 'reply_to_message_id': reply_to_message_id, 'time': system.time() })
    entry.telegram_queue_cond.notify_all()
  if lost:
    logging.error("{id}> too many telegram messages waiting to be sent, message to {chat_id} lost: {text}".format(id = entry.id, chat_id = lost['chat_id'], text = lost['text']))

# Seconds to wait before trying again to send a message (doubled at every failure)
SEND_RETRY_DELAY = 5
SEND_RETRY_DELAY_MAX = 300
# A message sent later than this (seconds) contains its original time
SEND_LATE_TIME = 60
# Max seconds to wait, when the module is stopped, for the messages still in queue
SEND_STOP_TIMEOUT = 10

def _sender_init(entry):
  entry.telegram_queue = collections.deque()
  entry.telegram_queue_cond = threading.Condition()
  entry.telegram_sender_stop = threading.Event()
  entry.telegram_sender = threading.Thread(target = _sender_thread, args = [entry], name = 'telegram_sender', daemon = True)
  entry.telegram_sender.start()

def _sender_thread(entry):
  while True:
    with entry.telegram_queue_cond:
      while not entry.telegram_queue and not entry.telegram_sender_stop.is_set():
        entry.telegram_queue_cond.wait()
      if not entry.telegram_queue:
        return
      message = entry.telegram_queue.popleft()
    try:
      _sender_deliver(entry, message)
    except Exception:
      # This thread must never die: without it no message is sent
      logging.exception("{id}> error sending telegram message".format(id = entry.id))

def _sender_deliver(entry, message):
  """
  Sends a message, trying again if the failure is temporary. When the module is stopping there is only one try
  @return True if sent
  """
  delay = SEND_RETRY_DELAY
  while True:
    error = 'bot not connected'
    wait = 1
    if entry.telegram_ready:
      late = system.time() - message['time'] > SEND_LATE_TIME
      text = (utils.strftime(message['time']) + '> ' if late else '') + message['text']
      try:
        _send_message(entry, message['chat_id'], text, message['reply_to_message_id'])
        return True
      except telegram.error.RetryAfter as e:
        error = repr(e)
        wait = e.retry_after.total_seconds() if isinstance(e.retry_after, datetime.timedelta) else e.retry_after
      except Exception as e:
        error = repr(e)
        # BadRequest (wrong chat, wrong text ...) is a NetworkError for the library, but trying again is useless
        if isinstance(e, telegram.error.BadRequest) or not isinstance(e, (telegram.error.NetworkError, TimeoutError, concurrent.futures.TimeoutError)):
          break
        wait = delay
        delay = min(delay * 2, SEND_RETRY_DELAY_MAX)
      if not entry.telegram_sender_stop.is_set():
        logging.warning("{id}> failed sending telegram message to {chat_id} ({e}), will retry in {delay} seconds ...".format(id = entry.id, chat_id = message['chat_id'], e = error, delay = wait))
    if entry.telegram_failed or entry.telegram_sender_stop.wait(wait):
      break
  logging.error("{id}> telegram message to {chat_id} not sent ({e}): {text}".format(id = entry.id, chat_id = message['chat_id'], e = error, text = message['text']))
  return False

def _send_message(entry, chat_id, text, reply_to_message_id = None):
  """
  Sends a message, waiting for the result. Called only by the sender thread
  """
  future = asyncio.run_coroutine_threadsafe(entry.application.bot.send_message(chat_id = chat_id, text = text, reply_parameters = ReplyParameters(message_id = reply_to_message_id) if reply_to_message_id else None), entry.telegram_loop)
  try:
    return future.result(timeout = entry.config['send_timeout'])
  except BaseException:
    future.cancel()
    raise

def system_entries_change(entry, entry_ids_loaded, entry_ids_unloaded):
  global commands, topics_help
  
  commands = {}
  topics_help = {}
  l = system.topic_subscription_list()
  
  for t in l:
    if not system.topic_subscription_is_internal(t):
      tm = system.topic_subscription_definition(t, strict_match = True)
      command = False
      if entry.config["quick_commands"] and not re.search('^/', t) and not re.search('#', t):
        m = re.search(entry.config['quick_commands_regexp'], t)
        command = re.sub('[^a-z0-9]', '', (t if not m else m.group(1)))
        if not command in commands and not command in l:
          commands[command] = {'topic' : t, 'help': (tm['description'] if 'description' in tm else "N/A") + (" - " + _("Syntax: ") + (t if 'topic_syntax' not in tm else tm['topic_syntax']) + ((" " + tm['payload_syntax']) if 'payload_syntax' in tm else "") + ((" (" + tm['topic_syntax_description'] + ")") if 'topic_syntax_description' in tm else "") if 'topic_syntax' in tm or 'payload_syntax' in tm else "")}
        else:
          command = False
      topics_help[t] = ("/" + command + ", " if command else "") + "/" + (t if 'topic_syntax' not in tm else tm['topic_syntax']) + ((" " + tm['payload_syntax']) if 'payload_syntax' in tm else "") + ((": " + tm['description']) if 'description' in tm else "") + ((" (" + tm['topic_syntax_description'] + ")") if 'topic_syntax_description' in tm else "")
  
def destroy(entry):
  if entry.config["connect"] and not entry.telegram_stopping:
    # Notifications waiting for the end of the burst are sent now
    for chat_id in list(entry.telegram_limits):
      _burst_flush(entry, chat_id)
    entry.telegram_stopping = True
    entry.telegram_sender_stop.set()
    with entry.telegram_queue_cond:
      entry.telegram_queue_cond.notify_all()
    entry.telegram_sender.join(timeout = SEND_STOP_TIMEOUT)
    entry.telegram_ready = False
    entry.telegram_start_future.cancel()
    try:
      asyncio.run_coroutine_threadsafe(_telegram_stop(entry), entry.telegram_loop).result(timeout = 30)
    except Exception:
      logging.exception("{id}> error stopping telegram bot".format(id = entry.id))
    entry.telegram_loop.call_soon_threadsafe(entry.telegram_loop.stop)
    entry.telegram_thread.join(timeout = 10)

def run(entry):
  if not entry.config["connect"]:
    return
  for chat_id in list(entry.telegram_limits):
    _limits_check(entry, chat_id)

def telegram_buffsend(mbuffer = None, message = None, init_entry = None, init_chat_id = None):
  if init_chat_id:
    mbuffer = { 'entry': init_entry, 'chat_id': init_chat_id, 'text': ""}
    return mbuffer

  if (message == None and mbuffer['text']) or (message != None and len(mbuffer['text']) + len(message) + 2 >= 4096):
    _send(mbuffer['entry'], mbuffer['chat_id'], mbuffer['text'])
    mbuffer['text'] = ""
  if message != None:
    mbuffer['text'] += message + "\n"
  return mbuffer

# Chiamato al subscribe, può verificare i dati passati (in data, in formato stringa) e eventualmente sostituirli (in modo da salvare per le chiamate successive dei dati diversi)
# @return i dati da salvare (in formato stringa)
def notifications_subscribe(entry, driver, data, pattern):
  if driver == entry.config["notifications_client_id"]:
    return data

# Usato per l'unsubscribe, verifica che i dati passati dalla chiamata mqtt e i dati di un record su db siano equivalenti (e quindi nel caso può eliminare tale record)
def notifications_matches(entry, driver, data_passed, data_saved, pattern):
  if driver == entry.config["notifications_client_id"]:
    return data_passed == data_saved

# Effettua l'invio di una notifica (definitiva da topic + message)
def notifications_send(entry, driver, chat_id, pattern, topic, message, notify_level, notify_type = None):
  """
  Notifications over "threshold_level" are sent immediately. The other ones pass through these limits, in order:
  - an entry with too many notifications (threshold_entry_max) is collapsed: its notifications are kept, and sent together when it calms down
  - notifications close in time (burst_time) are sent as a single message
  - if there are too many messages (threshold_max) all of them are collapsed
  """
  if driver == entry.config["notifications_client_id"] and entry.config["connect"]:
    #logging.debug("{id}> sending telegram message ...".format(id = entry.id))
    text = notification_text(entry, topic, message, notify_level, notify_type)
    if entry.threshold_level >= 0 and notify_level in notifications_levels and notifications_levels[notify_level] <= entry.threshold_level:
      limits = _limits(entry, chat_id)
      with limits['lock']:
        item = { 'time': system.time(), 'level': notify_level, 'topic': topic, 'text': text }
        if not _limits_entry_collapse(entry, chat_id, limits, item):
          _burst_add(entry, chat_id, limits, item)
    else:
      _send(entry, chat_id, text)

def _limits_init(entry):
  entry.threshold_level = notifications_levels[entry.config["threshold_level"]] if entry.config["threshold_level"] in notifications_levels else -1
  entry.threshold_entry_max = entry.config["threshold_entry_max"]
  entry.threshold_max = entry.config["threshold_max"]
  entry.threshold_duration = utils.read_duration(entry.config["threshold_duration"])
  entry.threshold_duration_max = utils.read_duration(entry.config["threshold_duration_max"])
  entry.burst_time = utils.read_duration(entry.config["burst_time"])
  entry.telegram_limits = {} # State of the limits, by chat_id
  entry.telegram_limits_lock = threading.Lock()

def _limits_counter(caption = None):
  # times: of the last notifications (or messages), queue: the collapsed ones
  return { 'caption': caption, 'times': [], 'collapsed': False, 'queue': [] }

def _limits(entry, chat_id):
  chat_id = str(chat_id) # It's a string in subscriptions, a number in commands
  with entry.telegram_limits_lock:
    if chat_id not in entry.telegram_limits:
      entry.telegram_limits[chat_id] = { 'lock': threading.RLock(), 'burst': [], 'all': _limits_counter(), 'entries': {} }
    return entry.telegram_limits[chat_id]

def _limits_count(entry, chat_id, counter, max_count, add = False):
  """
  Updates a counter (adding one, if requested). When it's calm again (half of the limit) its collapsed notifications are sent
  @return True if it's over the limit from now
  """
  now = system.time()
  counter['times'] = [t for t in counter['times'] if now - t < entry.threshold_duration]
  if add:
    counter['times'].append(now)
  if counter['collapsed'] and len(counter['times']) <= max_count / 2:
    counter['collapsed'] = False
    _collapsed_send(entry, chat_id, counter, stopped = True)
  elif not counter['collapsed'] and len(counter['times']) > max_count:
    counter['collapsed'] = True
    return True
  return False

def _limits_entry_collapse(entry, chat_id, limits, item):
  """
  @return True if the notification is collapsed, because its entry has too many notifications
  """
  if not entry.threshold_entry_max:
    return False
  key, caption = notification_entry(item['topic'])
  if key not in limits['entries']:
    limits['entries'][key] = _limits_counter(caption)
  counter = limits['entries'][key]
  if _limits_count(entry, chat_id, counter, entry.threshold_entry_max, add = True):
    _burst_add(entry, chat_id, limits, { 'time': item['time'], 'level': None, 'topic': item['topic'], 'text': _("Started collapsing messages of {caption}...").format(caption = caption) })
  if counter['collapsed']:
    counter['queue'].append(item)
  return counter['collapsed']

def _burst_add(entry, chat_id, limits, item):
  limits['burst'].append(item)
  if not entry.burst_time:
    _burst_flush(entry, chat_id)
  elif len(limits['burst']) == 1:
    node.entry_invoke_delayed(entry, 'telegram_burst_' + str(chat_id), entry.burst_time, _burst_flush, chat_id)

def _burst_flush(entry, chat_id):
  """
  Sends the notifications of the burst, as a single message (that is also a single one for "threshold_max")
  """
  limits = _limits(entry, chat_id)
  with limits['lock']:
    burst = limits['burst']
    limits['burst'] = []
    if not burst:
      return
    if entry.threshold_max:
      if _limits_count(entry, chat_id, limits['all'], entry.threshold_max, add = True):
        _send(entry, chat_id, _("Started collapsing messages..."))
      if limits['all']['collapsed']:
        limits['all']['queue'].extend(burst)
        return
    if len(burst) == 1:
      _send(entry, chat_id, burst[0]['text'])
    else:
      _b = telegram_buffsend(init_entry = entry, init_chat_id = chat_id)
      for item in burst:
        telegram_buffsend(_b, item['text'])
      telegram_buffsend(_b)

def _limits_check(entry, chat_id):
  """
  Periodic check: sends the collapsed notifications if there are no more too many of them, or if they are waiting for too long
  """
  limits = _limits(entry, chat_id)
  with limits['lock']:
    for counter, max_count in [(limits['entries'][k], entry.threshold_entry_max) for k in limits['entries']] + [(limits['all'], entry.threshold_max)]:
      _limits_count(entry, chat_id, counter, max_count)
      if counter['queue'] and system.time() - counter['queue'][0]['time'] >= entry.threshold_duration_max:
        _collapsed_send(entry, chat_id, counter)
    # Forget the entries with nothing recent
    limits['entries'] = { k: c for k, c in limits['entries'].items() if c['times'] or c['queue'] or c['collapsed'] }

def notification_entry(topic):
  """
  @return (id, caption) of the entry publishing the topic: a device can have more topics (its health, its status ...). If it's not known, or there are many of them, the topic is used
  """
  try:
    publishers = system.entries_publishers_of(topic)
    if len(publishers) == 1:
      entry_id = list(publishers)[0]
      return entry_id, publishers[entry_id]['entry'].caption
  except Exception:
    logging.exception("TELEGRAM> error looking for the entry of {topic}".format(topic = topic))
  return topic, topic

def notification_text(entry, topic, message, notify_level, notify_type = None):
  """
  Text of a notification: icon of the type or of the level (to recognize problems at a glance), message, ip address of the device (if known, from "ip_level" up), level and topic
  """
  icons = entry.config['icons'] if isinstance(entry.config['icons'], dict) else {}
  icon = icons[notify_type] if notify_type and notify_type in icons else (icons[notify_level] if notify_level in icons else '')
  ip = notification_ip(topic) if entry.config['ip_level'] in notifications_levels and notify_level in notifications_levels and notifications_levels[notify_level] >= notifications_levels[entry.config['ip_level']] else None
  return (icon + ' ' if icon else '') + message + (' [' + ip + ']' if ip else '') + ' ' + _("({level} notification from {f})").format(f = topic, level = notify_level)

def notification_ip(topic):
  """
  Last known ip address of the entry publishing the topic (@see net_sniffer: a disconnected device has only prev_ip_address)
  """
  try:
    publishers = system.entries_publishers_of(topic)
    for entry_id in publishers:
      ip = system.entry_event_get(publishers[entry_id]['entry'], 'connected', keys = ['ip_address', 'prev_ip_address'])
      if ip and (ip[0] or ip[1]):
        return str(ip[0] or ip[1])
  except Exception:
    logging.exception("TELEGRAM> error looking for the ip address of {topic}".format(topic = topic))
  return None

def _collapsed_send(entry, chat_id, counter, stopped = False):
  """
  Sends the collapsed notifications of a counter, and clears them
  @param stopped True if the next ones will not be collapsed
  """
  queue = counter['queue']
  counter['queue'] = []
  title = ''
  if stopped:
    title = _("Stopped collapsing messages of {caption}.").format(caption = counter['caption']) if counter['caption'] else _("Stopped collapsing messages.")
  elif counter['caption']:
    title = counter['caption'] + '.'
  if queue:
    _collapsed_send_items(entry, chat_id, queue, title)
  elif title:
    _send(entry, chat_id, title)

def _collapsed_send_items(entry, chat_id, items, title = ''):
  _b = telegram_buffsend(init_entry = entry, init_chat_id = chat_id)
  by_level = {}
  count = 0
  for item in items:
    if item['level']: # Not set for the messages of this module ("Started collapsing ...")
      count += 1
      topics = by_level.setdefault(item['level'], {})
      topics[item['topic']] = (topics[item['topic']] if item['topic'] in topics else 0) + 1
  telegram_buffsend(_b, (title + ' ' if title else '') + _("Collapsed messages") + ': ' + str(count))
  for level in sorted(by_level, key = lambda l: notifications_levels[l], reverse = True):
    telegram_buffsend(_b, '- ' + level + ': ' + str(sum(by_level[level].values())) + ' (' + ', '.join([topic + ': ' + str(by_level[level][topic]) for topic in by_level[level]]) + ')')
  telegram_buffsend(_b, '')
  for item in items:
    telegram_buffsend(_b, utils.strftime(item['time']) + "> " + item['text'])
  telegram_buffsend(_b)

def telegram_help_handler(entry, update, context):
  # https://core.telegram.org/bots/api#sendmessage
  _b = telegram_buffsend(init_entry = entry, init_chat_id = update.effective_chat.id)
  telegram_buffsend(_b, "/notify_sub <LEVEL:(debug|info|warn|error|critical)[_]|_>/<TOPIC|_>: " + _("subscribe to notifications described by pattern"))
  telegram_buffsend(_b, "/show_setcommands - " + _("Show commands description, use this for botfather's /setcommands"))
  telegram_buffsend(_b, "/collapsed - " + _("Show collapsed messages, if present, and clear collapsed messages queue"))
  for t in topics_help:
    telegram_buffsend(_b, topics_help[t])
  telegram_buffsend(_b, "/TOPIC MESSAGE: " + _("send a generic TOPIC+MESSAGE to MQTT broker"))
  telegram_buffsend(_b)

def telegram_show_setcommands_handler(entry, update, context):
  _b = telegram_buffsend(init_entry = entry, init_chat_id = update.effective_chat.id)
  telegram_buffsend(_b, "notify_sub - " + _("subscribe to notifications described by pattern") + " - " + _("Syntax") + ": <LEVEL:(debug|info|warn|error|critical)[_]|_>/<TOPIC|_>")
  telegram_buffsend(_b, "show_setcommands - " + _("Show commands description, use this for botfather's /setcommands"))
  telegram_buffsend(_b, "collapsed - " + _("Show collapsed messages, if present, and clear collapsed messages queue"))
  for t in commands:
    telegram_buffsend(_b, t + " - " + commands[t]['help'])
  telegram_buffsend(_b)
  
def telegram_collapsed_handler(entry, update, context):
  chat_id = update.effective_chat.id
  items = []
  limits = _limits(entry, chat_id)
  with limits['lock']:
    for counter in [limits['all']] + list(limits['entries'].values()):
      items += counter['queue']
      counter['queue'] = []
  if items:
    _collapsed_send_items(entry, chat_id, sorted(items, key = lambda item: item['time']))
  else:
    _send(entry, chat_id, _("No collapsed messages"))

def telegram_notify_sub_handler(entry, update, context):
  message = update.message or update.edited_message
  if not context.args:
    _send(entry, message.chat_id, _("Syntax error"), reply_to_message_id = message.message_id)
  else:
    telegram_command_handler(entry, update, context, "notifications/subscribe/" + context.args[0], entry.config["notifications_client_id"] + ":" + str(message.chat_id), 'notifications/subscribe/#')

def telegram_generic_message_handler(entry, update, context):
  message = update.message or update.edited_message
  if message.text and message.text.startswith('/') and len(message.text) > 1:
    # The plain text (text_html is escaped: json payloads would be broken)
    parts = message.text.split(None, 1)
    if len(parts[0]) > 1 and parts[0].startswith('/'):
      command = parts[0][1:].split('@')
      command.append(context.bot.username) # in case the command was sent without a username
      if command[1].lower() == context.bot.username.lower():
        command = command[0]
        return telegram_command_handler(entry, update, context, command, parts[1] if len(parts) > 1 else None)
      
  return False

def telegram_command_handler(entry, update, context, command, args, command_def_string = False):
  message = update.message or update.edited_message
  if command in commands:
    command = commands[command]['topic']
  if not command_def_string:
    command_def_string = command
  #username = message.from_user.name
  
  topic_metadata = system.topic_subscription_definition(command_def_string, strict_match = True)
  if not topic_metadata:
    _send(entry, message.chat_id, _("Command not recognized, i'll send it to the broker, but i can't show any response"), reply_to_message_id = message.message_id)
  response_callback = lambda entry, id, message, final, response_to_message: _on_telegram_command_response_handler(entry, update, id, message, final, response_to_message)
  no_response_callback = lambda entry, id, response_to_message: _on_telegram_command_no_response_handler(entry, update, id, response_to_message)
  entry.publish(command, args, response_callback = response_callback, no_response_callback = no_response_callback)

def _on_telegram_command_response_handler(entry, update, id, message, final, response_to_message):
  pm = message.firstPublishedMessage()
  message = update.message or update.edited_message
  _send(entry, message.chat_id, pm.topic + ": " + ((pm.notificationString() + " (" + pm.notificationLevelString() + ")" + (" [" + str(pm.payload) + "]" if pm.payload is not None else "")) if pm.notificationString() else str(pm.payload)), reply_to_message_id = message.message_id)

def _on_telegram_command_no_response_handler(entry, update, id, response_to_message):
  message = update.message or update.edited_message
  _send(entry, message.chat_id, _("No response received for {command}").format(command = message.text), reply_to_message_id = message.message_id)

def telegram_error_handler(entry, update, context):
  logging.error(_("Telegram update '{update}' caused error '{error}'").format(update = update, error = context.error))
