# require python3
# -*- coding: utf-8 -*-

import json
import time

from automato.core import system

from node_helpers import NodeTestCase

DEAD = {'value': 'dead', 'reason': 'disconnected for too long', 'flags': ['dead'], 'changed': 1000, 'time': 1000}

def device(name, **kwargs):
  return { 'device': name, 'publish': {
    '@/connected': { 'events': { 'connected': 'js:({value: 1})' } },
    '@/disconnected': { 'events': { 'connected': 'js:({value: 0})' } },
    '@/state': {},
  }, **kwargs }

class HealthTestCase(NodeTestCase):
  def health(self, name = 'dev', wait = 0, count = 1):
    """
    Health values published by the entry (waits until there are "count" values, or the time passes)
    """
    topic = self.entry(name).topic('health')
    end = time.time() + wait
    while True:
      res = [json.loads(m['payload'])['value'] for m in self.broker.published if m['topic'] == topic]
      if len(res) >= count or time.time() >= end:
        return res
      time.sleep(.05)

class HealthRestartTest(HealthTestCase):
  """
  The health retained on the broker was published before the start of the node
  """
  entries = [
    { 'module': 'health', 'config': { 'health-dead-disconnected-timeout': 1, 'health-checker-secs': .05 } },
    device('dev'),
    { 'item': 'dependent', 'required': ['dev'] },
  ]

  def value(self, name = 'dev'):
    return self.entry('health').module.entry_health_status(self.entry(name))['value']

  def test_retained_dead_then_connected(self):
    self.receive('device/dev/health', DEAD, retain = True)
    self.assertEqual(self.value(), 'dead')
    self.assertEqual(self.value('dependent'), 'failure')
    self.assertEqual(self.entry('dev').health_changed, 1000)
    self.assertEqual(self.health(), [])
    self.receive('device/dev/connected', {})
    self.assertEqual(self.health(), ['alive'])
    self.receive('device/dev/state', {})
    self.assertEqual(self.health(), ['alive'])

  def test_connected_then_retained_dead(self):
    self.receive('device/dev/connected', {})
    self.assertEqual(self.health(), [])
    self.receive('device/dev/health', DEAD, retain = True)
    self.assertEqual(self.health(), ['alive'])
    self.assertEqual(self.value(), 'alive')
    self.assertEqual(self.entry('dependent').health_required, {})

  def test_retained_failure_then_message(self):
    self.receive('device/dev/health', {'value': 'failure', 'reason': 'no response', 'flags': ['response']}, retain = True)
    self.assertEqual(self.value(), 'failure')
    self.receive('device/dev/state', {})
    self.assertEqual(self.health(), ['alive'])

  def test_still_dead_is_not_published_again(self):
    self.receive('device/dev/health', DEAD, retain = True)
    self.receive('device/dev/disconnected', {})
    self.assertEqual(self.health(wait = 1.5), [])
    self.assertEqual(self.value(), 'dead')

  def test_retained_alive_or_invalid_changes_nothing(self):
    for payload in [{'value': 'alive', 'reason': '', 'flags': []}, 'x', {}]:
      self.receive('device/dev/health', payload, retain = True)
    self.receive('device/dev/connected', {})
    self.assertEqual(self.health(), [])

  def test_retained_received_again_is_ignored(self):
    # Reconnection to the broker: the last known state is the one of the node
    self.receive('device/dev/health', DEAD, retain = True)
    self.receive('device/dev/connected', {})
    self.receive('device/dev/health', DEAD, retain = True)
    self.assertEqual(self.value(), 'alive')
    self.assertEqual(self.health(), ['alive'])

  def test_short_disconnections_publish_nothing(self):
    self.receive('device/dev/connected', {})
    for i in range(3):
      self.receive('device/dev/disconnected', {})
      self.receive('device/dev/connected', {})
    self.assertEqual(self.health(wait = 1.3), [])

  def test_dead_while_a_required_entry_has_problems(self):
    # The problem of the required entry is not published, the one of the entry must be
    health = self.entry('health').module
    e = self.entry('dependent')
    e.health_required['dev@test'] = 'dead'
    health.check_health_status(self.entry('health'), e)
    self.assertEqual(self.health('dependent'), [])
    e.health_dead = 'silent for too long'
    health.check_health_status(self.entry('health'), e)
    self.assertEqual(self.health('dependent'), ['dead'])
    # Own problem solved, and then the one of the required entry
    e.health_dead = ''
    health.check_health_status(self.entry('health'), e)
    e.health_required = {}
    health.check_health_status(self.entry('health'), e)
    self.assertEqual(self.health('dependent')[-1], 'alive')

class HealthStartTest(HealthTestCase):
  """
  Entries already disconnected when the node starts
  """
  entries = [
    { 'module': 'health', 'config': { 'health-dead-disconnected-timeout': 1, 'health-dead-start-timeout': 1, 'health-checker-secs': .05 } },
    device('dev'),
    device('dev_seen'),
    device('dev_disabled', config = { 'health-dead-start-timeout': 0 }),
    device('dev_no_timeout', config = { 'health-dead-disconnected-timeout': 0 }),
    device('dev_momentary', net_connection_momentary = True),
    device('dev_silent', config = { 'health-dead-disconnected-timeout': 0, 'health-dead-message-timeout': 1 }),
    { 'item': 'dependent', 'required': ['dev'] },
    { 'item': 'not_checked' },
  ]

  def test_never_seen(self):
    self.receive('device/dev_seen/state', {})
    self.assertEqual(self.health('dev', wait = 3), ['dead'])
    self.assertEqual(self.health('dev_silent', wait = 3), ['dead'])
    for name in ['dev_seen', 'dev_disabled', 'dev_no_timeout', 'dev_momentary', 'dependent', 'not_checked']:
      self.assertEqual(self.health(name), [], name)
    self.receive('device/dev/connected', {})
    self.assertEqual(self.health('dev'), ['dead', 'alive'])

class HealthStartTimeoutTest(HealthTestCase):
  entries = [
    { 'module': 'health' },
    device('dev'),
    device('dev_long', config = { 'health-dead-disconnected-timeout': '1h' }),
  ]

  def test_start_timeout(self):
    checker = self.entry('health').health_dead_checker
    self.assertAlmostEqual(checker['dev@test'][0] - system.time(), 600, delta = 5)
    self.assertAlmostEqual(checker['dev_long@test'][0] - system.time(), 3600, delta = 5)
    # A disconnection uses the normal timeout
    self.receive('device/dev/disconnected', {})
    self.assertAlmostEqual(checker['dev@test'][0] - system.time(), 60, delta = 5)

class HealthQueueDelayTest(HealthTestCase):
  entries = [ { 'module': 'health', 'config': { 'health-checker-secs': .05 } }, device('dev') ]

  def test_delay_of_the_queue_is_in_ms(self):
    # 500 ms of delay in the queue add 1 second, not 1000
    from unittest import mock
    now = system.time()
    self.entry('health').health_publish_checker['device/dev/state'] = { 'dev@test': { 'last_published': now - 100, 'interval': 60 } }
    with mock.patch.object(system.broker(), 'queueDelay', lambda: 500):
      end = time.time() + 3
      while not self.entry('dev').health_publish and time.time() < end:
        time.sleep(.05)
    self.assertEqual(self.entry('dev').health_publish['device/dev/state'][3], 1)
