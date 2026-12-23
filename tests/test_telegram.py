# require python3
# -*- coding: utf-8 -*-

import unittest
from unittest import mock

try:
  import telegram
except ImportError:
  telegram = None

from node_helpers import NodeTestCase

@unittest.skipIf(telegram is None, 'python-telegram-bot not installed')
class TelegramNotificationTest(NodeTestCase):
  entries = [
    { 'module': 'health' },
    { 'module': 'telegram', 'config': { 'connect': False } },
    { 'device': 'cam', 'publish': {
      '@/connected': { 'events': { 'connected': "js:({value: 1, ip_address: payload['ip_address']})" } },
      '@/disconnected': { 'events': { 'connected': "js:({value: 0, ip_address: null, prev_ip_address: payload['prev_ip_address']})" } },
    } },
  ]

  def text(self, level, topic = 'device/cam/health', message = 'msg'):
    e = self.entry('telegram')
    return e.module.notification_text(e, topic, message, level)

  def test_icons(self):
    self.assertEqual(self.text('info'), '\U0001f535 msg (info notification from device/cam/health)')
    icons = [self.text(l)[0] for l in ['debug', 'info', 'warn', 'error', 'critical']]
    self.assertEqual(len(set(icons)), 5)
    self.assertEqual(self.text('unknown'), 'msg (unknown notification from device/cam/health)')
    self.entry('telegram').config['icons'] = {}
    self.assertEqual(self.text('warn'), 'msg (warn notification from device/cam/health)')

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

  def test_collapsed_messages(self):
    e = self.entry('telegram')
    e.config['connect'] = True
    e.threshold_level, e.threshold_max, e.threshold_duration, e.threshold_duration_max = 60, 1, 3600, 3600
    e.threshold_lock, e.threshold_collapsed, e.threshold_queue_collapsed, e.threshold_queue_win = {}, {}, {}, {}
    try:
      with mock.patch.object(e.module, '_send') as send:
        for i in range(3):
          e.module.notifications_send(e, 'telegram', '1', '#', 'device/cam/health', 'msg' + str(i), 'warn')
        e.module.threshold_queue_collapsed_send(e, '1')
    finally:
      e.config['connect'] = False
    sent = [c.args[2] for c in send.call_args_list]
    self.assertEqual(sent[0], '\U0001f7e0 msg0 (warn notification from device/cam/health)')
    self.assertIn('> \U0001f7e0 msg1 (warn notification from device/cam/health)\n', sent[-1])
    self.assertEqual(sent[-1].count('notification from'), 2)
