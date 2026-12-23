# require python3
# -*- coding: utf-8 -*-

import datetime
import threading
import time
import unittest
from unittest import mock

from automato.core import system
from automato.core import utils
from automato.node import node_system

from node_helpers import NodeTestCase

def install(name):
  try:
    __import__(name)
    return True
  except ImportError:
    return False

class PausedTestCase(NodeTestCase):
  def setUp(self):
    system.time_pause()
    self.offset = 0
    super().setUp()

  def offset_time(self, seconds):
    self.offset += seconds
    system.time_offset(seconds)

  def tearDown(self):
    system.time_offset(- self.offset)
    system.time_resume()
    super().tearDown()

class ToggleTest(PausedTestCase):
  entries = [
    { 'module': 'toggle' },
    { 'device': 'relay', 'publish': { 'relay/state': { 'type': 'int', 'events': { 'output': 'js:({value: parseInt(payload)})' } } },
      'subscribe': { 'relay/set': { 'actions': { 'output-set': "js:params['value']" } } } },
    { 'device': 'relay2', 'publish': { 'relay2/state': { 'type': 'int', 'events': { 'output': 'js:({value: parseInt(payload)})' } } },
      'subscribe': { 'relay2/set': { 'actions': { 'output-set': "js:params['value']" } } } },
    { 'item': 'light', 'toggle_devices': [ 'relay', 'relay2' ], 'config': { 'toggle_defaults': { 'timer-to-1': 60 } } },
  ]

  def commands(self):
    return [(p['topic'], p['payload']) for p in self.broker.published if p['topic'].endswith('/set')]

  def test_entry_without_caption(self):
    self.assertEqual(self.entry('light').caption, 'light')
    self.assertTrue(len(self.entry('light').definition['publish']) > 0)

  def test_press_after_a_long_silence(self):
    self.receive('relay/state', 0)
    self.offset_time(3 * 3600)
    self.receive('relay/state', 1)
    self.assertIn(('relay2/set', '1'), self.commands())

  def test_same_value_after_a_long_silence(self):
    self.receive('relay/state', 0)
    self.offset_time(3 * 3600)
    self.receive('relay/state', 0)
    self.assertEqual(self.commands(), [])

  def test_first_value_is_an_initialization(self):
    self.receive('relay/state', 1)
    self.assertEqual(self.commands(), [])

  def test_retained_after_a_long_silence_is_an_initialization(self):
    self.receive('relay/state', 0)
    self.offset_time(3 * 3600)
    self.receive('relay/state', 1, retain = True)
    self.assertEqual(self.commands(), [])

class SchedulerTest(PausedTestCase):
  entries = [
    { 'module': 'scheduler', 'config': { 'scheduler_enabled': True }, 'jobs': [
      { 'id': 'often', 'run_interval': 60, 'do': 'x.y' },
      { 'id': 'cron', 'run_cron': '*/10 * * * *', 'max_delay': 0, 'do': 'x.y' },
    ] },
  ]

  def test_missed_runs_are_skipped(self):
    e = self.entry('scheduler')
    first = e.data['jobs']['often']['next_run']
    self.offset_time(3 * 3600 + 25)
    runs = []
    with mock.patch.object(e.module, 'run_job', lambda entry, job: runs.append(job['do'][0])):
      for i in range(5):
        e.module.run(e)
    self.assertEqual(len(runs), 2) # One for each job
    for job in e.data['jobs'].values():
      self.assertGreater(job['next_run'], system.time())
    self.assertLessEqual(e.data['jobs']['often']['next_run'], system.time() + 60)
    self.assertAlmostEqual((e.data['jobs']['often']['next_run'] - first) % 60 % 59.999999, 0, places = 3)

  def load_again(self, job):
    e = self.entry('scheduler')
    e.scheduler_oldjobs = e.data['jobs']
    e.data['jobs'] = {}
    e.module.job_load(e, job)
    return e.data['jobs'][job['id']]

  def test_only_the_state_is_restored(self):
    e = self.entry('scheduler')
    e.data['jobs']['often'].update({ 'enabled': False, 'last_run': 5, 'if': 'removed from the configuration' })
    next_run = e.data['jobs']['often']['next_run']
    definition = { 'id': 'often', 'run_interval': 60, 'do': 'x.z' }
    job = self.load_again(definition)
    self.assertEqual((job['enabled'], job['last_run'], job['do'], 'if' in job, job['next_run']), (False, 5, ['x.z'], False, next_run))
    self.assertEqual(definition, { 'id': 'often', 'run_interval': 60, 'do': 'x.z' })

  def test_changed_schedule(self):
    self.assertAlmostEqual(self.load_again({ 'id': 'often', 'run_interval': 10, 'do': 'x.y' })['next_run'], system.time() + 10, places = 3)
    self.assertNotIn('run_interval', self.load_again({ 'id': 'often', 'run_cron': '* * * * *', 'do': 'x.y' }))

class NutTest(NodeTestCase):
  entries = []

  @unittest.skipUnless(install('PyNUTClient') or install('pynutclient') or install('PyNUT'), 'nut client not installed')
  def test_server_down_during_load(self):
    from automato.modules import nut
    values = [ None ]
    with mock.patch.object(nut, 'nut_GetUPSVars', lambda *args: dict(values[0]) if values[0] else None):
      self.load({ 'nut@test': { 'module': 'nut' } })
      e = self.entry('nut@test')
      nut_module = e.module
      with mock.patch.object(nut_module, 'nut_GetUPSVars', lambda *args: dict(values[0]) if values[0] else None):
        nut_module.run(e)
        self.assertEqual(self.broker.published, [])
        values[0] = { 'battery.charge': 90, 'my.variable': 'x' }
        nut_module.run(e)
    published = { p['topic'].split('/var/')[1]: p for p in self.broker.published if '/var/' in p['topic'] }
    self.assertEqual((published['battery_charge']['payload'], published['my_variable']['payload']), ('90', 'x'))
    self.assertEqual(bool(published['my_variable']['retain']), bool(e.nut_template['retain']))

  def load(self, definitions):
    system.entry_load(definitions, 'test', False, False)

class SpeedtestTest(NodeTestCase):
  @unittest.skipUnless(install('speedtest'), 'speedtest not installed')
  def test_results(self):
    self.load_module()
    e = self.entry('speedtest')
    e.module.on_speedtest_get(e, None)
    with mock.patch.object(e.module.speedtest, 'Speedtest', side_effect = Exception('no connection')):
      e.module.publish(e, '', {})
    payloads = [utils.json_import(p['payload']) for p in self.broker.published]
    self.assertEqual([p['topic'] for p in self.broker.published], [e.topic('./speedtest')] * 2)
    self.assertTrue(payloads[0]['error'])
    self.assertIn('no connection', payloads[1]['error'])
    self.assertEqual([p['download_bps'] for p in payloads], [-1, -1])

  def load_module(self):
    system.entry_load({ 'speedtest@test': { 'module': 'speedtest' } }, 'test', False, False)

class HttpRequestTest(NodeTestCase):
  def test_expressions(self):
    import importlib
    m = importlib.import_module('automato.modules.http-request')
    self.assertEqual(m.decode_http_fetch_expression(None, 'temp=12', ['a', ['>', { 'regexp': 'temp=([0-9]+)', 'expr': 'parseInt(v) + 1' }]]), ['a', 13])
    self.assertEqual(m.decode_http_fetch_expression(None, 'x', []), [])

class PresenceLocationTest(NodeTestCase):
  def test_is_location(self):
    from automato.modules import presence
    self.assertTrue(presence._is_location(-33.8, 151.2))
    self.assertTrue(presence._is_location(51.4, 0))
    for v in [(None, 1), (0, 0), ('a', 1)]:
      self.assertFalse(presence._is_location(*v))

class NotificationsPatternsTest(PausedTestCase):
  entries = [ { 'module': 'notifications' }, { 'module': 'fake_notifier' } ]

  def test_topic_with_slashes(self):
    from automato.modules import notifications
    m = lambda topic, level, pattern: bool(notifications.topic_matches(topic, level, pattern, self.entry('notifications')))
    self.assertTrue(m('home/light/state', 'info', 'info_/home/light/state'))
    self.assertTrue(m('home/light/state', 'warn', '_/_'))
    self.assertTrue(m('home/light/state', 'warn', 'info_'))
    self.assertFalse(m('home/light', 'info', 'info_/home/light/state'))
    self.assertFalse(m('home/light/state', 'debug', 'info_/home/light/state'))

class NodesTest(PausedTestCase):
  entries = [ { 'module': 'nodes', 'config': { 'compress': False } } ]

  def metadata(self, from_node, nodes):
    e = self.entry('nodes')
    self.receive(e.topic('./metadata'), { 'from_node': from_node, 'time': system.time(), 'nodes': { n: { 'time': t, 'description': '' } for n, t in nodes.items() },
      'entries': utils.b64_compress_data({ 'dev@' + n: { 'device': 'dev' } for n in nodes }) })

  def test_dead_node_is_not_loaded_again_from_others(self):
    e = self.entry('nodes')
    e.module.start(e)
    t = system.time()
    self.metadata('b', { 'b': t })
    self.metadata('c', { 'c': t, 'b': t })
    self.assertIsNotNone(self.entry('dev@b'))
    dead_time = utils.read_duration(e.config['dead_time'])
    self.offset_time(dead_time - 10)
    self.metadata('c', { 'c': t, 'b': t })
    self.offset_time(20)
    e.module.run(e)
    self.assertIsNone(self.entry('dev@b'))
    # "c" still knows it
    self.metadata('c', { 'c': t, 'b': t })
    self.assertIsNone(self.entry('dev@b'))
    self.assertNotIn('b', e.data['nodes'])
    # It was only disconnected
    self.metadata('b', { 'b': t })
    self.assertIsNotNone(self.entry('dev@b'))

class NetSnifferThreadsTest(NodeTestCase):
  def test_iw_event_is_restarted(self):
    from automato.modules import net_sniffer
    lines = []
    entry = mock.Mock(id = 'x', config = { 'iw_event_command': 'echo new' }, thread_iwevent_proc = None)
    with mock.patch.object(net_sniffer, 'IWEVENT_RESTART_DELAY', .01), mock.patch.object(net_sniffer, '_iwevent_process_line', lambda e, line: lines.append(line)):
      entry.thread_iwevent = threading.Thread(target = net_sniffer._iwevent_thread, args = [entry], daemon = True)
      entry.thread_iwevent._destroyed = threading.Event()
      entry.thread_iwevent.start()
      end = time.time() + 5
      while len(lines) < 3 and time.time() < end:
        time.sleep(.01)
      entry.thread_iwevent._destroyed.set()
      net_sniffer._iwevent_thread_kill(entry)
      entry.thread_iwevent.join(3)
    self.assertGreaterEqual(len(lines), 3)
    self.assertFalse(entry.thread_iwevent.is_alive())

  def test_destroy_is_fast_and_errors_do_not_stop_polling(self):
    from automato.modules import net_sniffer
    calls = []
    def check(entry):
      calls.append(1)
      raise Exception('test')
    entry = mock.Mock(id = 'x', config = { 'connection_time': '1s' })
    with mock.patch.object(net_sniffer, 'status_check', check):
      thread = threading.Thread(target = net_sniffer._thread_polling, args = [entry], daemon = True)
      thread._destroyed = threading.Event()
      thread.start()
      time.sleep(.35)
      entry.config['connection_time'] = '1h'
      time.sleep(.15)
      start = time.time()
      thread._destroyed.set()
      thread.join(3)
    self.assertFalse(thread.is_alive())
    self.assertLess(time.time() - start, 1)
    self.assertGreaterEqual(len(calls), 2)

class NetTest(NodeTestCase):
  entries = [ { 'module': 'net', 'config': { 'wan-ip-detect-method': 'module', 'wan-ip-module': 'net', 'wan-ip-method': 'my_ip', 'wan-ip-reconnect-method': 'my_reconnect' } } ]

  def test_external_ip_not_detected(self):
    e = self.entry('net')
    with mock.patch.object(e.module.requests, 'get', side_effect = e.module.requests.ConnectionError('x')) as get:
      e.module.publish_external_ip(e, '', None)
    self.assertIn('timeout', get.call_args.kwargs)
    self.assertEqual(self.broker.published, [])

  def test_wan_ip_from_module(self):
    e = self.entry('net')
    e.module.my_ip = lambda *args: '1.2.3.4'
    try:
      e.module.publish_wan_ip(e, '', {})
    finally:
      del e.module.my_ip
    self.assertEqual(utils.json_import(self.broker.published[-1]['payload'])['wan-ip'], '1.2.3.4')

class AstralTest(PausedTestCase):
  entries = [ { 'module': 'astral2', 'config': { 'latitude': 45.0, 'longitude': 9.0, 'city': 'x', 'timezone': 'Europe/Rome' } } ] if install('astral') else []

  @unittest.skipUnless(install('astral'), 'astral not installed')
  def test_current_time_is_updated_at_every_run(self):
    e = self.entry('astral2')
    for i in range(2):
      e.module.run(e)
      self.assertEqual(int(e.exports['ts']), int(system.time()))
      self.offset_time(600)

if __name__ == '__main__':
  unittest.main()
