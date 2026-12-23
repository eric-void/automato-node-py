# require python3
# -*- coding: utf-8 -*-

import http.server
import threading
import time
import unittest

try:
  import influxdb_client
except ImportError:
  influxdb_client = None

from node_helpers import NodeTestCase

class FakeInflux(object):
  """
  Http server answering to writes with the status in "status", and collecting the lines accepted
  """
  def __init__(self):
    self.status = 204
    self.requests = 0
    self.lines = []
    fake = self
    class Handler(http.server.BaseHTTPRequestHandler):
      def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode()
        fake.requests += 1
        status = fake.status(body) if callable(fake.status) else fake.status
        if status == 204:
          fake.lines += body.split('\n')
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.end_headers()
      def log_message(self, *args):
        pass
    self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    self.url = 'http://127.0.0.1:' + str(self.server.server_address[1])
    threading.Thread(target = self.server.serve_forever, daemon = True).start()

  def close(self):
    self.server.shutdown()
    self.server.server_close()

@unittest.skipIf(influxdb_client is None, 'influxdb-client not installed')
class InfluxdbTest(NodeTestCase):
  config = { 'listen_all_events': True }
  entries = [
    { 'module': 'influxdb', 'config': { 'influxdb_org': 'o', 'influxdb_bucket': 'b', 'influxdb_token': 't', 'influxdb2_org': 'o', 'influxdb2_bucket': 'b', 'influxdb2_token': 't', 'influxdb_queue_max': 1200 } },
    { 'device': 'dev', 'publish': { '@/t': { 'events': { 'temperature': "js:({value: payload['v'], port: payload['port'], on: true, label: 'a b', list: [1], 'value:unit': 'C'})", 'temperature:keys': ['port'], 'clock': 'js:({value: 1})' } } } },
  ]

  def setUp(self):
    super().setUp()
    self.influx = FakeInflux()
    self.influx2 = FakeInflux()
    self.e = self.entry('influxdb')
    self.e.config['influxdb_url'] = self.influx.url

  def tearDown(self):
    self.influx.close()
    self.influx2.close()
    super().tearDown()

  def send(self, v, port = 'x'):
    self.receive('device/dev/t', {'v': v, 'port': port})

  def run_module(self):
    self.e.module.run(self.e)

  def values(self, influx = None):
    return [float(l.split('value=')[1].split(' ')[0].split(',')[0]) for l in (influx or self.influx).lines]

  def test_line(self):
    t = time.time()
    self.send(20)
    self.run_module()
    self.assertEqual(len(self.influx.lines), 1)
    data, timestamp = self.influx.lines[0].rsplit(' ', 1)
    self.assertEqual(data, 'dev@test.temperature,port=x label="a b",on=1,port="x",value=20')
    self.assertAlmostEqual(int(timestamp) / 1e9, t, delta = 5)
    self.run_module()
    self.assertEqual(self.influx.requests, 1)

  def test_events_are_kept_until_written(self):
    for status in [503, 401]:
      self.influx.status = status
      self.send(status)
      self.run_module()
    self.assertEqual(self.influx.lines, [])
    self.assertTrue(self.e.influxdb_failing['influxdb'])
    self.influx.status = 204
    self.send(1)
    self.run_module()
    self.assertEqual(self.values(), [503, 401, 1])
    self.assertEqual(self.e.influxdb_queue['influxdb'], [])
    self.assertFalse(self.e.influxdb_failing['influxdb'])

  def test_server_not_reachable(self):
    self.e.config['influxdb_url'] = 'http://127.0.0.1:1'
    self.send(1)
    self.run_module()
    self.e.config['influxdb_url'] = self.influx.url
    self.run_module()
    self.assertEqual(self.values(), [1])

  def test_refused_events_do_not_block_the_queue(self):
    self.influx.status = lambda body: 422 if 'value=13' in body else 204
    self.send(13)
    self.run_module()
    self.send(14)
    self.run_module()
    self.assertEqual(self.values(), [14])

  def test_batches_restart_from_the_failed_one(self):
    for i in range(1100):
      self.send(i)
    self.influx.status = lambda body: 503 if self.influx.requests > 1 else 204
    self.run_module()
    self.assertEqual(len(self.influx.lines), 500)
    self.influx.status = 204
    self.run_module()
    self.assertEqual(self.values(), list(range(1100)))

  def test_queue_max(self):
    self.influx.status = 503
    for i in range(1300):
      self.send(i)
    self.run_module()
    self.influx.status = 204
    self.run_module()
    self.assertEqual(self.values(), list(range(100, 1300)))

  def test_destinations_are_independent(self):
    self.e.config['influxdb2_url'] = self.influx2.url
    self.influx.status = 503
    self.send(1)
    self.run_module()
    self.assertEqual((self.values(), self.values(self.influx2)), ([], [1]))
    self.influx.status = 204
    self.run_module()
    self.assertEqual((self.values(), self.values(self.influx2)), ([1], [1]))

  def test_last_events_are_written_on_destroy(self):
    self.send(1)
    self.e.module.destroy(self.e)
    self.assertEqual(self.values(), [1])
    self.send(2) # The old handler must not collect events anymore
    self.run_module()
    self.assertEqual(self.values(), [1])

  def test_destroy_does_not_wait_a_failing_server(self):
    self.influx.status = 500
    self.send(1)
    self.run_module()
    requests = self.influx.requests
    self.e.module.destroy(self.e)
    self.assertEqual(self.influx.requests, requests)

  def test_event_keys_are_not_changed(self):
    from automato.core import system
    data = {'name': 'x', 'time': system.time(), 'params': {'value': 1, 'temporary': True}, 'changed_params': {}, 'keys': {}}
    self.e.module.on_all_events(self.e, self.entry('dev'), 'x', data, None, None)
    self.run_module()
    self.assertEqual(data['keys'], {})
    self.assertTrue(self.influx.lines[0].startswith('dev@test.x,temporary=True value=1 '))
