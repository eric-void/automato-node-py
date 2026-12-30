# require python3
# -*- coding: utf-8 -*-

import json
import logging
import socket
import threading
import time
import unittest

from automato.core import system

import fake_notifier
from node_helpers import NodeTestCase

OK = (True, 5, None)
FAIL = (False, None, 'timeout')

class FakeServer(object):
  """
  A TCP server on 127.0.0.1 that answers every connection with "answer" (None: accepts and stays silent)
  """
  def __init__(self, answer):
    self.answer = answer
    self.requests = []
    self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    self.sock.bind(('127.0.0.1', 0))
    self.sock.listen(5)
    self.port = self.sock.getsockname()[1]
    self.stopped = False
    self.thread = threading.Thread(target = self.run, daemon = True)
    self.thread.start()

  def run(self):
    while not self.stopped:
      try:
        conn, addr = self.sock.accept()
      except OSError:
        return
      with conn:
        conn.settimeout(2)
        try:
          self.requests.append(conn.recv(1024).decode())
          if self.answer is not None:
            conn.sendall(self.answer)
          else:
            time.sleep(1.5)
        except OSError:
          pass

  def close(self):
    self.stopped = True
    self.sock.close()

class NetProbeProbeTest(NodeTestCase):
  entries = [ { 'module': 'net_probe' } ]

  def setUp(self):
    super().setUp()
    self.ns = self.entry('net_probe@test').module
    self.servers = []

  def tearDown(self):
    for s in self.servers:
      s.close()
    super().tearDown()

  def server(self, answer):
    s = FakeServer(answer)
    self.servers.append(s)
    return s

  def target(self, **conf):
    return self.ns.target_build(self.entry('net_probe@test'), 'x@test', { 'host': '127.0.0.1', 'timeout': 1, **conf })

  def test_rtsp_any_answer_is_ok(self):
    s = self.server(b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\n\r\n')
    ok, latency, error = self.ns.probe(self.target(protocol = 'rtsp', port = s.port, path = '/ch0_0.264'))
    self.assertTrue(ok, error)
    self.assertIsInstance(latency, int)
    self.assertTrue(s.requests[0].startswith('OPTIONS rtsp://127.0.0.1:%d/ch0_0.264 RTSP/1.0\r\n' % s.port), s.requests[0])

  def test_http_head(self):
    s = self.server(b'HTTP/1.0 200 OK\r\n\r\n')
    self.assertEqual(self.ns.probe(self.target(protocol = 'http', port = s.port))[0], True)
    self.assertTrue(s.requests[0].startswith('HEAD / HTTP/1.0\r\n'))

  def test_wrong_protocol_answer_fails(self):
    s = self.server(b'HTTP/1.0 200 OK\r\n\r\n')
    self.assertEqual(self.ns.probe(self.target(protocol = 'rtsp', port = s.port)), (False, None, 'unexpected answer'))

  def test_silent_service_fails(self):
    # The connection is accepted but the service does not answer (a frozen camera)
    s = self.server(None)
    self.assertEqual(self.ns.probe(self.target(protocol = 'rtsp', port = s.port)), (False, None, 'timeout'))

  def test_tcp_connection_only(self):
    s = self.server(None)
    self.assertEqual(self.ns.probe(self.target(port = s.port))[0], True)

  def test_closed_port_fails(self):
    # a port with nothing listening on it
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    ok, latency, error = self.ns.probe(self.target(port = port))
    self.assertFalse(ok)
    self.assertTrue(error)

  def test_invalid_definitions(self):
    self.assertIsNone(self.ns.target_build(self.entry('net_probe@test'), 'x@test', { 'port': 80 }))
    self.assertIsNone(self.ns.target_build(self.entry('net_probe@test'), 'x@test', { 'host': 'h', 'protocol': 'tcp' }))
    self.assertIsNone(self.ns.target_build(self.entry('net_probe@test'), 'x@test', { 'host': 'h', 'protocol': 'ftp' }))
    self.assertEqual(self.ns.target_build(self.entry('net_probe@test'), 'x@test', { 'host': 'h', 'protocol': 'rtsp' })['port'], 554)

class NetProbeStateTest(NodeTestCase):
  config = { 'listen_all_events': True }
  entries = [
    { 'module': 'notifications', 'config': { 'history_length': 100 } },
    { 'module': 'fake_notifier' },
    { 'module': 'net_probe', 'config': { 'groups': { 'line': { 'caption': 'Back line', 'entries': ['camera', 'router'] } } } },
    { 'device': 'camera', 'caption': 'Camera', 'net_probe': { 'host': '192.0.2.1', 'protocol': 'rtsp', 'quiet': ['tue 02:00-04:00'], 'quiet_down_time': '2m' } },
    { 'device': 'router', 'caption': 'Router', 'net_probe': { 'host': '192.0.2.2', 'protocol': 'http', 'down_time': '10s' } },
  ]

  def setUp(self):
    super().setUp()
    # a wednesday at noon (local time)
    system.time_set(int(time.mktime((2026, 12, 16, 12, 0, 0, 0, 0, -1))))
    system.time_pause()
    self.probe = self.entry('net_probe@test')
    self.ns = self.probe.module
    self.broker.published.clear()
    fake_notifier.sent.clear()
    fake_notifier.sent_types.clear()
    self.receive('notifications/subscribe/_', 'fake:chat1')

  def tearDown(self):
    system.time_resume()
    system.time_set(int(time.time()))
    super().tearDown()

  def target(self, entry_id):
    return self.probe.net_probe_targets[entry_id + '@test']

  def run_checks(self, entry_id, results, step = 5):
    """
    Executes a check for every result, "step" seconds apart, re-injecting the published messages (so events and notifications are processed)
    """
    out = []
    for r in results:
      self.broker.published.clear()
      self.ns.check(self.probe, self.target(entry_id), r)
      for m in self.broker.published:
        self.receive(m['topic'], m['payload'])
        out.append((m['topic'], json.loads(m['payload'])))
      system.time_offset(step)
    return out

  def reachable(self, out):
    return [p for t, p in out if t.endswith('/reachable')]

  def notified(self, level = None):
    return [(s[2], s[3]) for s in fake_notifier.sent if s[1].endswith('/reachable') or s[1].endswith('/group') if level is None or s[3] == level]

  def test_first_success_is_published_without_notification(self):
    out = self.reachable(self.run_checks('camera', [OK, OK]))
    self.assertEqual([(p['value'], p['changed']) for p in out], [(1, False)])
    self.assertEqual(self.notified('critical') + self.notified('warn'), [])

  def test_short_failure_streak_is_a_glitch(self):
    self.run_checks('camera', [OK])
    out = self.reachable(self.run_checks('camera', [FAIL, FAIL, FAIL, OK]))
    # 3 failures but only 10 seconds (down_time is 15s)
    self.assertEqual(len(out), 1)
    self.assertEqual((out[0]['value'], out[0]['glitch'], out[0]['failures'], out[0]['error']), (1, True, 3, 'timeout'))
    self.assertEqual(self.notified('info'), [('Camera did not answer for 15.0 seconds (3 failed checks, timeout), not enough to consider it down', 'info')])
    self.assertEqual(self.target('camera')['value'], 1)

  def test_down_and_up_again(self):
    self.run_checks('camera', [OK])
    out = self.reachable(self.run_checks('camera', [FAIL, FAIL, FAIL, FAIL, FAIL]))
    self.assertEqual([(p['value'], p['changed'], p['failures'], p['duration']) for p in out], [(0, True, 4, 15.0)])
    self.assertEqual(self.notified('critical'), [('Camera does not answer for 15.0 seconds (4 failed checks, timeout)', 'critical')])
    # a single good check is not enough
    out = self.reachable(self.run_checks('camera', [OK, FAIL, OK, OK]))
    self.assertEqual([(p['value'], p['changed']) for p in out], [(1, True)])
    self.assertEqual(self.notified('warn'), [('Camera answers again, after 40.0 seconds', 'warn')])
    self.assertEqual([t for s, t in zip(fake_notifier.sent, fake_notifier.sent_types) if s[3] in ['critical', 'warn']], ['problem', 'recovery'])
    self.assertEqual(system.entry_event_get('camera@test', 'reachable')['value'], 1)

  def test_state_is_published_again_without_new_notifications(self):
    self.run_checks('camera', [OK])
    self.run_checks('camera', [FAIL] * 4)
    fake_notifier.sent.clear()
    out = self.reachable(self.run_checks('camera', [FAIL] * 130))
    self.assertEqual([(p['value'], p['changed']) for p in out], [(0, False)])
    self.assertEqual(self.notified('critical'), [])

  def test_quiet_window_needs_more_time(self):
    # tuesday 02:30
    system.time_set(int(time.mktime((2026, 12, 15, 2, 30, 0, 0, 0, -1))))
    self.run_checks('camera', [OK])
    out = self.reachable(self.run_checks('camera', [FAIL] * 10 + [OK, OK]))
    self.assertEqual([(p['value'], p['glitch']) for p in out], [(1, True)])
    out = self.reachable(self.run_checks('camera', [FAIL] * 26))
    self.assertEqual([(p['value'], p['quiet'], p['duration']) for p in out], [(0, True, 120.0)])

  def test_quiet_parse(self):
    days, start, end = self.ns.quiet_parse('mon,sun 23:30-01:00')
    self.assertEqual((days, start, end), ({0, 6}, 1410, 60))
    target = { 'quiet': [(days, start, end)] }
    self.assertTrue(self.ns.quiet_active(target, time.mktime((2026, 12, 14, 23, 45, 0, 0, 0, -1)))) # monday
    self.assertTrue(self.ns.quiet_active(target, time.mktime((2026, 12, 15, 0, 30, 0, 0, 0, -1)))) # tuesday, after midnight of monday
    self.assertFalse(self.ns.quiet_active(target, time.mktime((2026, 12, 16, 0, 30, 0, 0, 0, -1)))) # wednesday
    self.assertIsNone(self.ns.quiet_parse('xyz 02:00-03:00'))

  def test_group_down_when_all_down(self):
    self.run_checks('camera', [OK])
    out = self.run_checks('router', [OK])
    groups = [p for t, p in out if t.endswith('/group')]
    self.assertEqual([(p['name'], p['value'], p['changed']) for p in groups], [('line', 1, False)])
    out = self.run_checks('camera', [FAIL] * 4)
    self.assertEqual([p for t, p in out if t.endswith('/group')], [])
    out = self.run_checks('router', [FAIL] * 3)
    groups = [p for t, p in out if t.endswith('/group')]
    self.assertEqual([(p['value'], p['changed'], p['up'], p['total']) for p in groups], [(0, True, 0, 2)])
    self.assertEqual(self.notified('critical')[-1], ('Back line: ALL the devices do not answer (Camera: down, Router: down)', 'critical'))
    self.assertEqual(system.entry_event_get('net_probe@test', 'reachable', condition = "js: params['port'] == 'line'"), {'port': 'line', 'value': 0})
    out = self.run_checks('router', [OK, OK])
    groups = [p for t, p in out if t.endswith('/group')]
    self.assertEqual([(p['value'], p['changed']) for p in groups], [(1, True)])

  def groups(self, out):
    return [p for t, p in out if t.endswith('/group')]

  def test_group_down_time_is_faster_than_the_entries(self):
    self.probe.config['groups']['line']['down_time'] = '30s'
    self.target('camera')['down_time'] = 90
    self.run_checks('router', [OK])
    self.run_checks('camera', [OK])
    # the camera alone, failing for longer than the down_time of the group: nothing happens
    out = self.run_checks('camera', [FAIL] * 10 + [OK])
    self.assertEqual(self.groups(out), [])
    self.assertEqual([(p['value'], p['glitch']) for p in self.reachable(out)], [(1, True)])
    # both of them: the group is down when the last one has been failing for 30s, before the camera is down on its own
    self.run_checks('router', [FAIL] * 7)
    self.assertEqual(self.target('router')['value'], 0)
    out = self.run_checks('camera', [FAIL] * 6)
    self.assertEqual(self.groups(out), [])
    out = self.run_checks('camera', [FAIL])
    self.assertEqual([(p['value'], p['changed'], p['up']) for p in self.groups(out)], [(0, True, 0)])
    self.assertEqual(self.target('camera')['value'], 1)
    self.assertEqual(self.notified('critical')[-1][0], 'Back line: ALL the devices do not answer (Camera: down, Router: down)')
    # published once
    self.assertEqual(self.groups(self.run_checks('camera', [FAIL] * 3)), [])
    out = self.run_checks('camera', [OK])
    self.assertEqual([(p['value'], p['changed']) for p in self.groups(out)], [(1, True)])

  def test_group_with_unknown_entry_is_logged_once(self):
    self.probe.config['groups']['line'].update({ 'down_time': '30s', 'entries': ['camera', 'router', 'nothing'] })
    logging.disable(logging.NOTSET) # disabled by NodeTestCase
    with self.assertLogs(level = 'ERROR') as logs:
      self.run_checks('camera', [OK] * 5)
      self.run_checks('router', [OK] * 5)
    self.assertEqual(len([l for l in logs.output if 'is not checked by net_probe' in l]), 1)

class NetProbeThreadTest(NodeTestCase):
  def setUp(self):
    self.srv = FakeServer(b'RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n')
    self.entries = [
      { 'module': 'net_probe' },
      { 'device': 'cam', 'net_probe': { 'host': '127.0.0.1', 'port': self.srv.port, 'protocol': 'rtsp', 'interval': 1, 'timeout': 1 } },
    ]
    super().setUp()

  def tearDown(self):
    super().tearDown()
    self.srv.close()

  def test_thread_checks_until_destroyed(self):
    probe = self.entry('net_probe@test')
    probe.module.start(probe)
    limit = time.time() + 5
    while len(self.srv.requests) < 2 and time.time() < limit:
      time.sleep(0.05)
    self.assertGreaterEqual(len(self.srv.requests), 2)
    published = [json.loads(m['payload']) for m in self.broker.published if m['topic'].endswith('/reachable')]
    self.assertEqual([(p['value'], p['changed']) for p in published], [(1, False)])
    target = probe.net_probe_targets['cam@test']
    probe.module.destroy(probe)
    self.assertFalse(target['thread'].is_alive())

if __name__ == '__main__':
  unittest.main()
