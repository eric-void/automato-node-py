# require python3
# -*- coding: utf-8 -*-

"""
The node must keep working (and stop when requested) even if there are errors in the handlers
"""

import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from automato.core import system
from automato.node import launcher, node_system, storage

from node_helpers import NodeTestCase

class RunTest(NodeTestCase):
  entries = [
    { 'item': 'bad', 'run_interval': 1 },
    { 'item': 'good', 'run_interval': 1 },
    { 'item': 'sub', 'subscribe': { 'sub/set': {} } },
    { 'item': 'sub2', 'subscribe': { 'sub/set': {} } },
  ]

  def run_node(self):
    """ Runs the node in a thread, that must end """
    thread = threading.Thread(target = node_system.run, daemon = True)
    with mock.patch.object(node_system, 'destroy'), mock.patch.object(system, 'sleep', lambda s: time.sleep(.005)):
      thread.start()
      thread.join(5)
    self.assertFalse(thread.is_alive())

  def test_error_in_run_step_does_not_stop_the_node(self):
    calls = []
    def step():
      calls.append(1)
      if len(calls) == 3:
        node_system.request_stop()
      raise Exception('test')
    with mock.patch.object(node_system, 'run_step', step):
      self.run_node()
    self.assertEqual(len(calls), 3)

  def test_stop_request_is_not_lost(self):
    # The KeyboardInterrupt raised by the signal has been swallowed by a handler
    node_system.request_stop()
    self.run_node()

  def test_error_in_an_entry_does_not_stop_the_others(self):
    done = []
    original = node_system._run_step_entry
    def step(entry, now):
      if entry.id == 'bad@test':
        raise Exception('test')
      done.append(entry.id)
      original(entry, now)
    with mock.patch.object(node_system, '_run_step_entry', step):
      node_system.run_step()
    self.assertIn('good@test', done)

  def test_error_in_subscribe_handler_does_not_stop_the_others(self):
    calls = []
    def handler(name):
      def f(entry, subscribed_message):
        calls.append(name)
        raise Exception('test')
      return f
    for name in ['sub', 'sub2']:
      self.entry(name).subscription_handlers['sub/set'] = [ (handler(name), self.entry(name)) ]
    self.receive('sub/set', '1')
    self.assertEqual(sorted(calls), ['sub', 'sub2'])

  def test_interrupt_is_not_swallowed(self):
    def interrupted(*args, **kwargs):
      raise KeyboardInterrupt()
    entry = self.entry('good')
    with mock.patch.object(node_system, 'get_handler', lambda *args: interrupted), self.assertRaises(KeyboardInterrupt):
      node_system.entry_invoke(entry, 'interrupted')
    with mock.patch.object(storage, '_storeDataTo', interrupted):
      entry.data['x'] = 1
      with self.assertRaises(KeyboardInterrupt):
        storage.storeData(entry, blocking = True)

  def test_shorter_interval_is_applied(self):
    now = system.time()
    entry = self.entry('good')
    entry.data['next_run'] = now + 86400
    node_system._run_plan_check_interval(entry, entry.definition, '', now)
    self.assertEqual(entry.data['next_run'], now + 1)

class TimersTest(NodeTestCase):
  entries = [ { 'item': 'x' } ]

  def test_timers_are_cancelled_on_unload(self):
    calls = []
    entry = self.entry('x')
    node_system.entry_invoke_delayed(entry, 'k', .1, lambda entry: calls.append(1))
    timer = entry.timers['k']
    self.assertTrue(timer.daemon)
    system.entry_unload('x@test')
    timer.join(2)
    self.assertFalse(timer.is_alive())
    self.assertEqual(calls, [])

class LauncherTest(unittest.TestCase):
  def setUp(self):
    logging.disable(logging.CRITICAL)
    self.tmp = tempfile.mkdtemp(prefix = 'automato-unit-')

  def tearDown(self):
    logging.disable(logging.NOTSET)
    if self.tmp in sys.path:
      sys.path.remove(self.tmp)
    shutil.rmtree(self.tmp, ignore_errors = True)

  def write(self, name, data):
    path = os.path.join(self.tmp, name)
    with open(path, 'w') as f:
      json.dump(data, f)
    return path

  def test_file_included_twice(self):
    main = self.write('main.conf', { 'name': 'x', 'include': [ 'a*.conf', '*a.conf' ], 'entries': [ { 'item': 'main' } ] })
    self.write('a.conf', { 'entries': [ { 'item': 'a' } ] })
    self.write('a2.conf', { 'entries': [ { 'item': 'a2' } ] })
    config = self.load(main)
    self.assertEqual(sorted(e['item'] for e in config['entries']), ['a', 'a2', 'main'])

  def test_sender_mode(self):
    main = self.write('main.conf', { 'name': 'x' })
    published = []
    with mock.patch.object(sys, 'argv', ['automato', '-c', main, '-t', 'a/b', '-p', '1']), mock.patch('automato.core.mqtt.publish', lambda *args: published.append(args)):
      self.assertTrue(launcher.boot())
    self.assertEqual(published, [('a/b', '1', 0, False)])

  def load(self, path):
    argv = sys.argv
    sys.argv = ['automato', '-c', path]
    try:
      self.assertNotEqual(launcher.init_config(), False)
      return launcher.config
    finally:
      sys.argv = argv

if __name__ == '__main__':
  unittest.main()
