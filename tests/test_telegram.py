# require python3
# -*- coding: utf-8 -*-

import asyncio
import threading
import time
import unittest
from unittest import mock

try:
  import telegram
except ImportError:
  telegram = None

from automato.core import system

from node_helpers import NodeTestCase

@unittest.skipIf(telegram is None, 'python-telegram-bot not installed')
class TelegramNotificationTest(NodeTestCase):
  entries = [
    { 'module': 'health', 'config': { 'health-checker-secs': .05 } },
    { 'module': 'telegram', 'config': { 'connect': False } },
    { 'device': 'cam', 'publish': {
      '@/connected': { 'events': { 'connected': "js:({value: 1, ip_address: payload['ip_address']})" } },
      '@/disconnected': { 'events': { 'connected': "js:({value: 0, ip_address: null, prev_ip_address: payload['prev_ip_address']})" } },
    } },
  ]

  def text(self, level, topic = 'device/cam/health', message = 'msg', notify_type = None):
    e = self.entry('telegram')
    return e.module.notification_text(e, topic, message, level, notify_type)

  def test_icons(self):
    self.assertEqual(self.text('info'), '\U0001f535 msg (info notification from device/cam/health)')
    icons = [self.text(l)[0] for l in ['debug', 'info', 'warn', 'error', 'critical']]
    self.assertEqual(len(set(icons)), 5)
    self.assertEqual(self.text('unknown'), 'msg (unknown notification from device/cam/health)')
    self.entry('telegram').config['icons'] = {}
    self.assertEqual(self.text('warn'), 'msg (warn notification from device/cam/health)')

  def test_icon_of_the_type(self):
    self.assertEqual(self.text('warn', notify_type = 'recovery'), '\U0001f7e2 msg (warn notification from device/cam/health)')
    self.assertEqual(self.text('critical', notify_type = 'recovery')[0], '\U0001f7e2')
    self.assertEqual(self.text('warn', notify_type = 'event')[0], '\U0001f535')
    # A problem, or an unknown type, has the icon of its level
    for level in ['warn', 'error', 'critical']:
      self.assertEqual(self.text(level, notify_type = 'problem'), self.text(level))
      self.assertEqual(self.text(level, notify_type = 'other'), self.text(level))
    self.entry('telegram').config['icons'] = {}
    self.assertEqual(self.text('warn', notify_type = 'recovery'), 'msg (warn notification from device/cam/health)')

  def test_ip(self):
    self.assertNotIn('[', self.text('warn'))
    self.receive('device/cam/connected', {'ip_address': '192.168.1.5'})
    self.assertEqual(self.text('warn'), '\U0001f7e0 msg [192.168.1.5] (warn notification from device/cam/health)')
    self.assertNotIn('[', self.text('info'))
    self.assertNotIn('[', self.text('warn', topic = 'other/topic'))
    self.receive('device/cam/disconnected', {'prev_ip_address': '192.168.1.5'})
    self.assertIn('[192.168.1.5]', self.text('critical'))
    self.entry('telegram').config['ip_level'] = ''
    self.assertNotIn('[', self.text('critical'))

@unittest.skipIf(telegram is None, 'python-telegram-bot not installed')
class TelegramLimitsTest(NodeTestCase):
  entries = [
    { 'module': 'health', 'config': { 'health-checker-secs': .05 } },
    { 'module': 'telegram', 'config': { 'connect': False } },
    { 'device': 'cam', 'caption': 'Camera', 'publish': { 'cam/status': { 'type': 'string' } } },
  ] + [ { 'device': 'dev' + str(i) } for i in range(20) ]

  def setUp(self):
    super().setUp()
    system.time_pause()
    self.e = self.entry('telegram')
    self.m = self.e.module
    self.e.config['connect'] = True
    self.limits()
    self.sent = []
    self.timers = []
    for p in [
      mock.patch.object(self.m, '_send', side_effect = lambda entry, chat_id, text, reply_to_message_id = None: self.sent.append(text)),
      mock.patch.object(self.m.node, 'entry_invoke_delayed', side_effect = lambda entry, key, delay, method, *args: self.timers.append((delay, lambda: method(entry, *args)))),
    ]:
      p.start()
      self.addCleanup(p.stop)

  def tearDown(self):
    self.e.config['connect'] = False
    system.time_resume()
    super().tearDown()

  def limits(self, **config):
    self.e.config.update(config)
    self.m._limits_init(self.e)

  def notify(self, message, topic = 'device/cam/health', level = 'warn', notify_type = None):
    self.m.notifications_send(self.e, 'telegram', '1', '#', topic, message, level, notify_type)

  def burst_end(self):
    timers, self.timers[:] = list(self.timers), []
    for delay, f in timers:
      f()

  def test_burst_is_a_single_message(self):
    for i in range(13):
      self.notify('dead' + str(i), 'device/dev' + str(i) + '/health')
    self.assertEqual((self.sent, [delay for delay, f in self.timers]), ([], [60]))
    self.burst_end()
    self.assertEqual(len(self.sent), 1)
    self.assertEqual([l.split(' ')[1] for l in self.sent[0].strip().split('\n')], ['dead' + str(i) for i in range(13)])
    # The burst counts as a single message, and the next one has its own timer
    self.assertEqual(len(self.e.telegram_limits['1']['all']['times']), 1)
    self.notify('alone')
    self.burst_end()
    self.assertEqual(self.sent[1:], ['\U0001f7e0 alone (warn notification from device/cam/health)'])

  def test_higher_levels_are_immediate(self):
    self.limits(threshold_max = 1, threshold_entry_max = 1)
    for i in range(5):
      self.notify('fire' + str(i), level = 'critical')
    self.notify('err', level = 'error')
    self.assertEqual((len(self.sent), self.timers), (6, []))

  def test_entry_limit(self):
    self.limits(burst_time = 0, threshold_max = 0)
    # The limit is for all the topics of an entry
    for i in range(3):
      self.notify('health' + str(i))
      self.notify('status' + str(i), 'cam/status')
    self.assertEqual(len(self.sent), 5)
    self.assertEqual(self.sent[4], 'Started collapsing messages of Camera...')
    # The other entries are not collapsed
    self.notify('other', 'device/dev1/health')
    self.assertIn('other', self.sent[5])
    # Nothing until it calms down
    system.time_offset(3600)
    self.m.run(self.e)
    self.assertEqual(len(self.sent), 6)
    system.time_offset(3 * 3600 + 1)
    self.m.run(self.e)
    self.assertEqual(len(self.sent), 7)
    self.assertTrue(self.sent[6].startswith('Stopped collapsing messages of Camera. Collapsed messages: 2\n- warn: 2 (device/cam/health: 1, cam/status: 1)\n'))
    self.assertIn('> \U0001f7e0 health2 (warn', self.sent[6])
    self.m.run(self.e)
    self.assertEqual(self.e.telegram_limits['1']['entries'], {})
    self.notify('again')
    self.assertIn('again', self.sent[7])

  def test_entry_always_noisy_is_sent_after_duration_max(self):
    self.limits(burst_time = 0, threshold_max = 0)
    for i in range(30):
      self.notify('msg' + str(i))
      system.time_offset(1800)
      self.m.run(self.e)
    self.assertEqual(self.sent[5].split('\n')[0], 'Camera. Collapsed messages: ' + str(self.sent[5].count('notification from')))
    self.assertTrue(all(c['collapsed'] for c in self.e.telegram_limits['1']['entries'].values()))

  def test_global_limit(self):
    self.limits(burst_time = 0, threshold_max = 4)
    for i in range(7):
      self.notify('msg' + str(i), 'device/dev' + str(i) + '/health')
    self.assertEqual(len(self.sent), 5)
    self.assertEqual(self.sent[4], 'Started collapsing messages...')
    system.time_offset(4 * 3600)
    self.m.run(self.e)
    self.assertTrue(self.sent[5].startswith('Stopped collapsing messages. Collapsed messages: 3\n'))

  def test_collapsed_command(self):
    self.limits(burst_time = 0, threshold_entry_max = 1, threshold_max = 2)
    for i in range(3):
      self.notify('a' + str(i))
      self.notify('b' + str(i), 'device/dev1/health')
      system.time_offset(1)
    self.sent.clear()
    update = mock.Mock()
    update.effective_chat.id = 1 # A number, in the subscriptions it's a string
    self.m.telegram_collapsed_handler(self.e, update, None)
    self.assertEqual([x for x in ['a1', 'b1', 'a2', 'b2'] if x + ' (warn' in self.sent[0]], ['a1', 'b1', 'a2', 'b2'])
    self.assertIn('Collapsed messages: 4\n', self.sent[0])
    self.m.telegram_collapsed_handler(self.e, update, None)
    self.assertEqual(self.sent[1:], ['No collapsed messages'])

  def test_limits_disabled(self):
    self.limits(threshold_level = '')
    for i in range(20):
      self.notify('msg' + str(i))
    self.assertEqual((len(self.sent), self.timers), (20, []))

  def test_burst_is_sent_by_the_real_timer(self):
    self.limits(burst_time = '1s')
    mock.patch.stopall()
    with mock.patch.object(self.m, '_send') as send:
      self.notify('a')
      self.notify('b')
      self.assertEqual(send.call_count, 0)
      end = time.time() + 5
      while not send.call_count and time.time() < end:
        time.sleep(.05)
      self.assertEqual(send.call_count, 1)

@unittest.skipIf(telegram is None, 'python-telegram-bot not installed')
class TelegramAuthorizationTest(NodeTestCase):
  entries = [ { 'module': 'health', 'config': { 'health-checker-secs': .05 } }, { 'module': 'telegram', 'config': { 'connect': False } } ]

  def setUp(self):
    super().setUp()
    self.e = self.entry('telegram')
    self.e.telegram_refused_chats = set()

  def command(self, chat_id, user_id = 5, message = True):
    """ @return (command executed, messages sent) """
    calls = []
    update = mock.Mock(effective_chat = mock.Mock(id = chat_id), effective_user = mock.Mock(id = user_id), message = mock.Mock() if message else None, edited_message = None)
    with mock.patch.object(self.e.module, '_send') as send:
      asyncio.run(self.e.module._sync_handler(self.e, lambda *args: calls.append(args))(update, None))
    return (len(calls) == 1, [(str(c.args[1]), c.args[2]) for c in send.call_args_list])

  def test_nobody_by_default(self):
    done, sent = self.command(123)
    self.assertFalse(done)
    self.assertEqual(sent[0][0], '123')
    self.assertIn('123', sent[0][1])
    # Answered only once
    self.assertEqual(self.command(123), (False, []))

  def test_allowed(self):
    self.e.config['allowed_chats'] = [ 123, '-456' ]
    self.assertEqual(self.command(123), (True, []))
    self.assertEqual(self.command(-456), (True, []))
    self.assertFalse(self.command(12)[0])
    # A user in a group
    self.assertEqual(self.command(-789, user_id = 123), (True, []))
    self.assertFalse(self.command(123, message = False)[0])
    self.e.config['allowed_chats'] = 123
    self.assertTrue(self.command(123)[0])

  def test_json_payload(self):
    message = mock.Mock(text = '/test/topic {"a": 1}', text_html = '/test/topic {&quot;a&quot;: 1}', message_id = 1, chat_id = 123)
    update = mock.Mock(message = message, edited_message = None, effective_message = message)
    with mock.patch.object(self.e.module, '_send'):
      self.e.module.telegram_generic_message_handler(self.e, update, mock.Mock(bot = mock.Mock(username = 'test_bot')))
    self.assertEqual([(p['topic'], p['payload']) for p in self.broker.published], [('test/topic', '{"a": 1}')])

@unittest.skipIf(telegram is None, 'python-telegram-bot not installed')
class TelegramQueueTest(NodeTestCase):
  entries = [ { 'module': 'health', 'config': { 'health-checker-secs': .05 } }, { 'module': 'telegram', 'config': { 'connect': False, 'send_queue_max': 3 } } ]

  def setUp(self):
    super().setUp()
    self.e = self.entry('telegram')
    self.m = self.e.module
    self.e.telegram_ready = True
    self.e.telegram_failed = False
    self.sent = []
    self.errors = []
    def send(entry, chat_id, text, reply = None):
      if self.errors:
        raise self.errors.pop(0)
      self.sent.append(text)
    self.patches = [ mock.patch.object(self.m, '_send_message', send), mock.patch.object(self.m, 'SEND_RETRY_DELAY', .01) ]
    for p in self.patches:
      p.start()

  def tearDown(self):
    self.e.telegram_sender_stop.set()
    with self.e.telegram_queue_cond:
      self.e.telegram_queue_cond.notify_all()
    self.e.telegram_sender.join(3)
    for p in self.patches:
      p.stop()
    super().tearDown()

  def wait(self, check):
    end = time.time() + 3
    while not check() and time.time() < end:
      time.sleep(.01)
    return check()

  def test_retry_in_order(self):
    self.m._sender_init(self.e)
    self.errors = [ telegram.error.NetworkError('x'), telegram.error.TimedOut(), TimeoutError() ]
    for t in ['a', 'b', 'c']:
      self.m._send(self.e, '1', t)
    self.assertTrue(self.wait(lambda: self.sent == ['a', 'b', 'c']))

  def test_refused_message_does_not_block_the_queue(self):
    self.m._sender_init(self.e)
    self.errors = [ telegram.error.BadRequest('chat not found'), telegram.error.Forbidden('blocked') ]
    for t in ['a', 'b', 'c']:
      self.m._send(self.e, '1', t)
    self.assertTrue(self.wait(lambda: self.sent == ['c']))

  def test_oldest_messages_are_lost(self):
    with mock.patch.object(self.m, '_sender_thread', lambda entry: None):
      self.m._sender_init(self.e)
    for t in ['a', 'b', 'c', 'd']:
      self.m._send(self.e, '1', t)
    self.assertEqual([m['text'] for m in self.e.telegram_queue], ['b', 'c', 'd'])

  def test_late_message_has_its_time(self):
    self.m._sender_init(self.e)
    self.m._sender_deliver(self.e, { 'chat_id': '1', 'text': 'a', 'reply_to_message_id': None, 'time': system.time() - 3600 })
    self.assertTrue(self.sent[0].endswith('> a'))
    self.assertGreater(len(self.sent[0]), 10)
