# require python3
# -*- coding: utf-8 -*-

import importlib
import time
import unittest

from automato.core import system
from automato.core import utils
from automato.node import node_system
from automato.modules import scripting

import fake_notifier
from node_helpers import NodeTestCase

class NotificationsTest(NodeTestCase):
  entries = [
    { 'module': 'notifications', 'config': { 'history_max_items': 3, 'history_length': 100 } },
    { 'module': 'fake_notifier' },
    {
      'item': 'sensor',
      'publish': {
        'sensor/value': { 'type': 'int', 'notify': 'Sensor value is {payload}' },
        'sensor/telemetry': { 'type': 'int', 'notify': 'Sensor telemetry is {payload}', 'notify_level': 'debug' },
      },
    },
  ]

  def setUp(self):
    super().setUp()
    system.time_pause()
    fake_notifier.sent.clear()

  def tearDown(self):
    system.time_resume()
    super().tearDown()

  def history(self):
    return [(h['topic'], h['message']) for h in self.entry('notifications').data['history']]

  def test_history_contains_info_notifications(self):
    self.receive('sensor/value', '1')
    self.receive('sensor/telemetry', '2')
    self.receive('sensor/value', '3', retain = True)
    self.assertEqual(self.history(), [('sensor/value', 'Sensor value is 1')])

  def test_history_max_items(self):
    for i in range(5):
      self.receive('sensor/value', str(i))
    self.assertEqual(self.history(), [('sensor/value', 'Sensor value is ' + str(i)) for i in [2, 3, 4]])

  def test_history_length(self):
    self.receive('sensor/value', '1')
    system.time_offset(101)
    self.receive('sensor/value', '2')
    self.assertEqual(self.history(), [('sensor/value', 'Sensor value is 2')])

  def test_notifications_below_used_levels_are_not_built(self):
    from unittest import mock
    from automato.core import notifications as core_notifications
    with mock.patch.object(core_notifications, 'notification_build', wraps = core_notifications.notification_build) as build:
      self.receive('sensor/telemetry', '1')
      self.assertEqual(build.call_count, 0)
      self.receive('sensor/value', '1')
      self.assertEqual(build.call_count, 1)
      # A subscription to all levels needs also debug notifications
      self.receive('notifications/subscribe/_', 'fake:chat1')
      self.receive('sensor/telemetry', '2')
      self.assertEqual(build.call_count, 2)
    self.assertIn(('chat1', 'sensor/telemetry', 'Sensor telemetry is 2', 'debug'), fake_notifier.sent)
    self.assertEqual(self.history(), [('sensor/value', 'Sensor value is 1')])

  def test_notify_if_level_is_considered(self):
    system.entry_load([{ 'item': 'cond', 'publish': { 'cond/value': { 'type': 'int', 'notify': 'Cond {payload}', 'notify_level': 'debug', 'notify_if': { 'js: payload > 5': { 'notify_level': 'warn' } } } } }], id_from_definition = True)
    self.receive('cond/value', '1')
    self.receive('cond/value', '10')
    self.assertEqual(self.history(), [('cond/value', 'Cond 10')])

  def test_subscribe_send_unsubscribe(self):
    self.receive('notifications/subscribe/info', 'fake:chat1')
    self.receive('notifications/subscribe/info', 'fake:chat2')
    self.assertEqual([s['data'] for s in self.entry('notifications').notification_subscriptions], ['chat1', 'chat2'])
    self.receive('sensor/value', '1')
    self.assertEqual(sorted(s[0] for s in fake_notifier.sent), ['chat1', 'chat2'])
    self.receive('notifications/unsubscribe/info', 'fake:chat1')
    self.assertEqual([s['data'] for s in self.entry('notifications').notification_subscriptions], ['chat2'])
    with open(self.storage_path('notifications-subscribptions.db')) as f:
      lines = f.read().split('\n')
    self.assertEqual(len([l for l in lines if l.strip()]), 1)
    self.assertNotIn('', lines[:-1])

class ZigbeeNotificationsTest(NodeTestCase):
  entries = [
    { 'module': 'zigbee2mqtt' },
    { 'device': 'z_temp', 'caption': 'Temp', 'device_type': 'zigbee_temperature', 'zigbee_id': 'temp1' },
    { 'device': 'z_plug', 'caption': 'Plug', 'device_type': 'zigbee_plug', 'zigbee_id': 'plug1', 'publish': { 'status': { 'notify_level': 'info' } } },
  ]

  def test_raw_data_notifications_are_debug(self):
    self.assertEqual(system.entry_get('z_temp').definition['publish']['zigbee2mqtt/temp1']['notify_level'], 'debug')
    # The level can be changed in the entry definition
    self.assertEqual(system.entry_get('z_plug').definition['publish']['zigbee2mqtt/plug1']['notify_level'], 'info')

class ZigbeeEventsTest(NodeTestCase):
  entries = [
    { 'module': 'zigbee2mqtt' },
    { 'device': 'z_door', 'caption': 'Door', 'device_type': 'zigbee_contact', 'zigbee_id': 'door1' },
    { 'device': 'z_presence', 'caption': 'Presence', 'device_type': 'zigbee_presence', 'zigbee_id': 'presence1' },
    { 'device': 'z_button', 'caption': 'Button', 'device_type': 'zigbee_button', 'zigbee_id': 'button1' },
  ]

  def capture(self, entry_id, eventname):
    events = []
    # Without the ":init" params (value:def, ...)
    system.on_event(entry_id + '.' + eventname, lambda entry, eventname, eventdata, caller, pm: events.append({k: v for k, v in eventdata['params'].items() if ':' not in k}), self.entry(entry_id))
    return events

  def test_contact_input_events(self):
    # The "contact" and "contact-open" input channels never fired: the type check was 'typeof payload == "contact"'
    inputs, contact = self.capture('z_door', 'input'), self.capture('z_door', 'contact')
    self.receive('zigbee2mqtt/door1', {'contact': False, 'battery': 90})
    self.assertIn({'value': 0, 'channel': 'contact'}, inputs)
    self.assertIn({'value': 1, 'channel': 'contact-open'}, inputs)
    self.assertEqual(contact, [{'value': 0}])

  def test_occupancy_input_event(self):
    inputs = self.capture('z_presence', 'input')
    self.receive('zigbee2mqtt/presence1', {'occupancy': True, 'illuminance': 95})
    self.assertEqual(inputs, [{'value': 1, 'channel': 'occupancy'}])

  def test_button_input_event(self):
    inputs = self.capture('z_button', 'input')
    self.receive('zigbee2mqtt/button1', {'action': 'single', 'battery': 100})
    self.assertEqual(inputs, [{'value': 1, 'temporary': True, 'channel': 'single', 'x_duration': -1}])

class ZigbeeStaleDataTest(NodeTestCase):
  """
  At startup zigbee2mqtt publishes the cached state of every device (not retained): the last values of a dead sensor must not arrive as fresh measurements
  """
  entries = [
    { 'module': 'zigbee2mqtt', 'config': { 'zigbee2mqtt-stale-data-timeout': '1h' } },
    { 'device': 'z_temp', 'caption': 'Temp', 'device_type': 'zigbee_temperature', 'zigbee_id': 'temp1' },
    { 'device': 'z_temp_nocheck', 'caption': 'Temp', 'device_type': 'zigbee_temperature', 'zigbee_id': 'temp2', 'zigbee_stale_data_timeout': 0 },
    { 'device': 'z_door', 'caption': 'Door', 'device_type': 'zigbee_contact', 'zigbee_id': 'door1' },
  ]

  capture = ZigbeeEventsTest.capture

  def last_seen(self, ago):
    return int((time.time() - ago) * 1000)

  def test_recent_measurements_are_used(self):
    temperature, humidity, battery = self.capture('z_temp', 'temperature'), self.capture('z_temp', 'humidity'), self.capture('z_temp', 'battery')
    self.receive('zigbee2mqtt/temp1', {'temperature': 20.5, 'humidity': 50, 'battery': 90, 'last_seen': self.last_seen(60)})
    self.assertEqual(temperature, [{'value': 20.5}])
    self.assertEqual(humidity, [{'value': 50}])
    self.assertEqual(battery, [{'value': 90}])

  def test_stale_measurements_are_ignored(self):
    temperature, humidity, battery = self.capture('z_temp', 'temperature'), self.capture('z_temp', 'humidity'), self.capture('z_temp', 'battery')
    self.receive('zigbee2mqtt/temp1', {'temperature': 28.1, 'humidity': 50, 'battery': 40, 'last_seen': self.last_seen(2 * 3600)})
    self.assertEqual(temperature, [])
    self.assertEqual(humidity, [])
    self.assertEqual(battery, [])
    self.assertIsNone(system.entry_event_get('z_temp', 'temperature', keys = ['value']))

  def test_measurements_without_last_seen_are_used(self):
    temperature = self.capture('z_temp', 'temperature')
    self.receive('zigbee2mqtt/temp1', {'temperature': 20.5})
    self.assertEqual(temperature, [{'value': 20.5}])

  def test_check_disabled_per_entry(self):
    temperature = self.capture('z_temp_nocheck', 'temperature')
    self.receive('zigbee2mqtt/temp2', {'temperature': 28.1, 'last_seen': self.last_seen(2 * 3600)})
    self.assertEqual(temperature, [{'value': 28.1}])

  def test_stale_states_are_used(self):
    # The last known state is still useful (measurements in the same payload are ignored)
    contact, battery = self.capture('z_door', 'contact'), self.capture('z_door', 'battery')
    self.receive('zigbee2mqtt/door1', {'contact': True, 'battery': 90, 'last_seen': self.last_seen(2 * 3600)})
    self.assertEqual(contact, [{'value': 1}])
    self.assertEqual(battery, [])

class ScriptingTest(NodeTestCase):
  entries = [
    { 'module': 'scripting' },
    {
      'item': 'a',
      'data': { 'counter': 0, 'items': [] },
      'methods': {
        'inc': [ 'counter = counter + args[0]', 'return counter' ],
        'inc_twice': [ 'inc(1)', 'inc(1)' ],
        'add_item': 'items.append(args[0])',
        'call_b': "return entry_invoke('b', 'get_value')",
        'with_py_prefix': [ 'py:', 'return 7' ],
        'new_var': 'not_declared = 1',
      },
    },
    {
      'item': 'b',
      'data': { 'value': 'b' },
      'methods': { 'get_value': 'return value' },
    },
  ]

  def call(self, entry_id, method, *args):
    return self.entry(entry_id).methods[method](*args)

  def test_data_is_updated(self):
    self.assertEqual(self.call('a', 'inc', 2), 2)
    self.assertEqual(self.call('a', 'inc', 3), 5)
    self.assertEqual(self.entry('a').data['counter'], 5)

  def test_nested_calls_of_the_same_entry_share_data(self):
    self.assertIsNone(self.call('a', 'inc_twice'))
    self.assertEqual(self.entry('a').data['counter'], 2)

  def test_mutable_data(self):
    self.call('a', 'add_item', 'x')
    self.assertEqual(self.entry('a').data['items'], ['x'])

  def test_nested_call_of_another_entry_uses_its_data(self):
    self.assertEqual(self.call('a', 'call_b'), 'b')

  def test_py_prefix(self):
    self.assertEqual(self.call('a', 'with_py_prefix'), 7)

  def test_not_declared_vars_are_not_stored(self):
    self.call('a', 'new_var')
    self.assertNotIn('not_declared', self.entry('a').data)

  def test_compiled_scripts_are_cached(self):
    self.call('a', 'inc', 1)
    n = len(scripting._compiled_scripts)
    for i in range(5):
      self.call('a', 'inc', 1)
    self.assertEqual(len(scripting._compiled_scripts), n)

  def test_error_in_script_releases_lock(self):
    e = self.entry('a')
    self.assertIsNone(scripting.exec_script(e, 'raise ValueError("x")'))
    self.assertTrue(e.data_lock.acquire(False))
    e.data_lock.release()

class HealthTest(NodeTestCase):
  entries = [
    { 'module': 'health' },
    { 'item': 'required_one', 'publish': { 'required_one/health': {} } },
    { 'item': 'dependent', 'required': ['required_one'] },
  ]

  def test_required_entry_event_without_received_message(self):
    # An "alive" event not generated by a received message (current_received_message() is None)
    required = self.entry('required_one')
    system._entry_event_invoke_listeners(required, {'name': 'alive', 'params': {'value': False}, 'changed_params': {}, 'keys': {}, 'time': system.time()}, 'group')
    self.assertEqual(self.entry('dependent').health_required, {'required_one@test': 'dead'})

class NodesVersionsTest(NodeTestCase):
  entries = [
    { 'module': 'nodes', 'config': { 'master': True, 'compress': False } },
  ]

  def test_versions_in_metadata_and_data(self):
    from automato.core import version as core_version
    from automato.modules import nodes
    from automato.node import version
    nodes.start(self.entry('nodes'))
    expected = version.versions()
    self.assertEqual(expected['node'], version.VERSION)
    self.assertEqual(expected['core'], core_version.VERSION)
    self.assertEqual(expected['scripting_engine'], 'quickjs')
    metadata = [m for m in self.broker.published if m['topic'] == 'automato/metadata']
    self.assertTrue(metadata)
    self.assertEqual(utils.json_import(metadata[-1]['payload'])['nodes']['test']['versions'], expected)
    nodes.publish_data(self.entry('nodes'), 'automato/data')
    data = [m for m in self.broker.published if m['topic'] == 'automato/data']
    self.assertEqual(utils.json_import(data[-1]['payload'])['nodes']['test']['versions'], expected)

class NotificationTypesTest(NodeTestCase):
  """
  notify_type in the definitions of the modules: passed to the drivers, and stored in the history
  """
  entries = [ { 'module': 'notifications' }, { 'module': 'fake_notifier' }, { 'module': 'health', 'config': { 'health-checker-secs': .05 } }, { 'device': 'dev' } ]

  def setUp(self):
    super().setUp()
    fake_notifier.sent.clear()
    fake_notifier.sent_types.clear()
    self.receive('notifications/subscribe/info_', 'fake:chat1')

  def load_rule(self, module, rule, topic):
    # Only the publish rule of the module, on a generic item: the module itself would use the network
    try:
      definition = importlib.import_module('automato.modules.' + module).definition['publish'][rule]
    except ImportError as e:
      self.skipTest(str(e))
    keys = ['type', 'notify', 'notify_level', 'notify_change_level', 'notify_type', 'notify_if', 'payload']
    system.entry_load([{ 'item': module + '_rule', 'publish': { topic: { k: definition[k] for k in keys if k in definition } } }], id_from_definition = True)

  def types(self, topic, payloads):
    fake_notifier.sent.clear()
    fake_notifier.sent_types.clear()
    for p in payloads:
      self.receive(topic, p)
    return [(s[3], t) for s, t in zip(fake_notifier.sent, fake_notifier.sent_types) if s[1] == topic]

  def test_health(self):
    topic = self.entry('dev').topic('health')
    self.assertEqual(self.types(topic, [{ 'value': 'dead', 'reason': 'x' }, { 'value': 'alive', 'reason': '' }]), [('warn', 'problem'), ('warn', 'recovery')])
    self.assertEqual([h.get('type') for h in self.entry('notifications').data['history'] if h['topic'] == topic], ['problem', 'recovery'])

  def test_no_type(self):
    system.entry_load([{ 'item': 'plain', 'publish': { 'plain/value': { 'type': 'int', 'notify': 'Plain {payload}' } } }], id_from_definition = True)
    self.assertEqual(self.types('plain/value', [1]), [('info', None)])
    self.assertNotIn('type', self.entry('notifications').data['history'][-1])

  def test_net_wan_connected(self):
    self.load_rule('net', './wan-connected', 'net/wan-connected')
    self.assertEqual(self.types('net/wan-connected', [1, 0, 1]), [('info', 'recovery'), ('warn', 'problem'), ('warn', 'recovery')])

  def test_nut_ups_status(self):
    self.load_rule('nut', './var/ups_status', 'nut/ups_status')
    self.assertEqual([t for l, t in self.types('nut/ups_status', ['OL CHRG', 'OB DISCHRG', 'OL', 'OL RB', 'BYPASS'])], ['recovery', 'problem', 'recovery', 'problem', None])

if __name__ == '__main__':
  unittest.main()
