# require python3
# -*- coding: utf-8 -*-

"""
Check often that a device answers on the network, to know quickly when it stops working (a camera with a cut cable, a router without power).

Unlike net_sniffer (presence of a device on the network, with timeouts of minutes), every target is checked on its own, every few seconds, with a
request to a service of the device: by default a TCP connection, or an RTSP/HTTP request, so a device that keeps its network connection while its service
is frozen is detected too. No credentials are needed: any answer of the service (even "401 Unauthorized") means the device is working.

A device is considered down after "down_failures" consecutive failed checks spanning at least "down_time" seconds, and up again after "up_successes"
consecutive good checks. Failure streaks shorter than that are published too (as "glitch"), to measure how often a device has short interruptions.

Entry definition:
  "net_probe": {
    "host": "192.168.1.241",      # required
    "protocol": "rtsp",           # tcp (default) | rtsp (OPTIONS request) | http (HEAD request)
    "port": 80,                   # default: 554 for rtsp, 80 for http (required for tcp)
    "path": "/",                  # path of the RTSP/HTTP request
    "interval": 5, "timeout": 2, "down_failures": 3, "down_time": "15s", "up_successes": 2, "publish_every": "10m", # override module config
    "quiet": ["tue 02:00-04:00"], # time windows (local time, days mon..sun or "*", comma separated) where "quiet_down_time" is used instead of "down_time" (e.g. a scheduled reboot)
    "quiet_down_time": "5m",
  }

Published on the entry: "@/reachable" with event "reachable" { value: 0|1, changed, glitch, quiet, failures, duration, [latency_ms], [error] }
Module config "groups": { "NAME": { "caption": "...", "entries": ["entry_id", ...] } } publishes "./net_probe/group" (event "reachable" with port = NAME): value 0 when all the entries of the group are down.
With "down_time" in the group, an entry that has been failing for that time counts as down for the group even if its own "down_time" is longer: devices with an unstable
connection can have a long "down_time", and the group (all of them failing at the same time, much less likely by chance) can still be fast.
"""

import logging
import re
import socket
import threading
import time

from automato.core import system
from automato.core import utils

definition = {
  'description': _('Check often that a device answers on the network'),
  'install_on': {
    'net_probe': (),
  },
  'topic_root': 'home',
  'config': {
    'interval': 5, # seconds between two checks of a target
    'timeout': 2, # seconds, for the connection and for the answer
    'down_failures': 3, # consecutive failed checks needed to consider a target down ...
    'down_time': '15s', # ... and minimum time from the first failed check
    'up_successes': 2, # consecutive good checks needed to consider a target up again
    'publish_every': '10m', # the state is published again after this time, even if not changed
    'groups': {}, # NAME: { "caption": "...", "entries": [ENTRY_ID, ...], "down_time": "30s" (optional) }
  },
  'publish': {
    './net_probe/group': {
      'type': 'object',
      'description': _('State of a group of devices checked by net_probe: down when all of them are down'),
      'notify_level': 'debug',
      'notify': _('{payload[caption]}: {payload[up]} devices of {payload[total]} answer'),
      'notify_if': {
        "js:payload['changed'] && payload['value'] == 0": { 'notify_level': 'critical', 'notify_type': 'problem', 'notify': _('{payload[caption]}: ALL the devices do not answer ({payload[members]})') },
        "js:payload['changed'] && payload['value'] == 1": { 'notify_level': 'warn', 'notify_type': 'recovery', 'notify': _('{payload[caption]}: at least one device answers again ({payload[members]})') },
      },
      'events': {
        'reachable': "js:({ port: payload['name'], value: payload['value'] })",
      },
    },
  },
}

DEFAULT_PORTS = { 'rtsp': 554, 'http': 80 }
TARGET_CONFIG_KEYS = ['interval', 'timeout', 'down_failures', 'down_time', 'up_successes', 'publish_every']
DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']

def load(installer_entry):
  installer_entry.net_probe_targets = {} # entry_id: target
  installer_entry.net_probe_groups = {} # name: { 'value': None|0|1 }
  installer_entry.net_probe_groups_missing = set() # (name, entry_id) already logged
  installer_entry.net_probe_lock = threading.RLock()
  installer_entry.net_probe_started = False

def start(installer_entry):
  with installer_entry.net_probe_lock:
    installer_entry.net_probe_started = True
    for entry_id in installer_entry.net_probe_targets:
      _thread_start(installer_entry, installer_entry.net_probe_targets[entry_id])

def destroy(installer_entry):
  with installer_entry.net_probe_lock:
    installer_entry.net_probe_started = False
    targets = list(installer_entry.net_probe_targets.values())
  for target in targets:
    _thread_stop(target)

def entry_install(installer_entry, entry, conf):
  target = target_build(installer_entry, entry.id, conf['net_probe'])
  if not target:
    return
  system.entry_definition_add_default(entry, {
    'publish': {
      '@/reachable': {
        'description': _('Device answers on the network (checked every few seconds by net_probe)'),
        'type': 'object',
        'notify_level': 'debug',
        'notify': _('{caption} answers (latency {payload[latency_ms]} ms)'),
        # Conditions are applied in order: the last matching one wins
        'notify_if': {
          "js:payload['value'] == 0": { 'notify': _('{caption} does not answer for {payload[duration]} seconds ({payload[failures]} failed checks, {payload[error]})') },
          "js:payload['changed'] && payload['value'] == 0": { 'notify_level': 'critical', 'notify_type': 'problem' },
          "js:payload['changed'] && payload['value'] == 1": { 'notify_level': 'warn', 'notify_type': 'recovery', 'notify': _('{caption} answers again, after {payload[duration]} seconds') },
          "js:payload['glitch']": { 'notify_level': 'info', 'notify': _('{caption} did not answer for {payload[duration]} seconds ({payload[failures]} failed checks, {payload[error]}), not enough to consider it down') },
        },
        'events': {
          'reachable': 'js:payload_transfer({value: payload["value"]}, payload, ["changed", "glitch", "quiet", "failures", "duration", "latency_ms", "error"])',
        },
      },
    },
  })
  with installer_entry.net_probe_lock:
    old = installer_entry.net_probe_targets.get(entry.id)
    installer_entry.net_probe_targets[entry.id] = target
    if installer_entry.net_probe_started:
      _thread_start(installer_entry, target)
  if old:
    _thread_stop(old)

def entry_uninstall(installer_entry, entry, conf):
  with installer_entry.net_probe_lock:
    target = installer_entry.net_probe_targets.pop(entry.id, None)
  if target:
    _thread_stop(target)

def target_build(installer_entry, entry_id, conf):
  if not isinstance(conf, dict) or not conf.get('host'):
    logging.error("#{id}> {entry}: net_probe definition needs at least a 'host'".format(id = installer_entry.id, entry = entry_id))
    return None
  protocol = conf.get('protocol', 'tcp')
  if protocol not in ['tcp', 'rtsp', 'http']:
    logging.error("#{id}> {entry}: unknown net_probe protocol '{protocol}'".format(id = installer_entry.id, entry = entry_id, protocol = protocol))
    return None
  port = conf.get('port', DEFAULT_PORTS.get(protocol))
  if not port:
    logging.error("#{id}> {entry}: net_probe needs a 'port' for protocol '{protocol}'".format(id = installer_entry.id, entry = entry_id, protocol = protocol))
    return None
  target = {
    'entry_id': entry_id,
    'host': conf['host'],
    'protocol': protocol,
    'port': int(port),
    'path': conf.get('path', '/'),
    'quiet': [quiet_parse(q) for q in (conf.get('quiet') or [])],
    'quiet_down_time': utils.read_duration(conf.get('quiet_down_time', '5m')),
    # state
    'value': None, # None (not known yet) | 1 (up) | 0 (down)
    'failures': 0, # consecutive failed checks
    'first_failure': 0, # time of the first failed check of the current streak
    'last_error': None,
    'successes': 0, # consecutive good checks
    'last_published': 0,
    'thread': None,
    'stop': None,
  }
  for k in TARGET_CONFIG_KEYS:
    v = conf[k] if k in conf else installer_entry.config[k]
    target[k] = utils.read_duration(v) if k in ['interval', 'timeout', 'down_time', 'publish_every'] else int(v)
  target['quiet'] = [q for q in target['quiet'] if q]
  return target

def quiet_parse(s):
  """
  "tue 02:00-04:00", "mon,thu 23:00-01:00", "* 02:00-03:00" => (set of weekdays 0..6, start minute, end minute). A window that ends before its start crosses midnight (the day is the one of the start)
  """
  m = re.match(r'^\s*([a-z*,]+)\s+(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$', str(s), re.IGNORECASE)
  if not m:
    logging.error("net_probe> invalid quiet window: {s}".format(s = s))
    return None
  days = set()
  for d in m.group(1).lower().split(','):
    if d == '*':
      days = set(range(7))
    elif d in DAYS:
      days.add(DAYS.index(d))
    else:
      logging.error("net_probe> invalid day in quiet window: {s}".format(s = s))
      return None
  return (days, int(m.group(2)) * 60 + int(m.group(3)), int(m.group(4)) * 60 + int(m.group(5)))

def quiet_active(target, t):
  lt = time.localtime(t)
  minute = lt.tm_hour * 60 + lt.tm_min
  for days, start, end in target['quiet']:
    if start <= end:
      if lt.tm_wday in days and start <= minute < end:
        return True
    elif (lt.tm_wday in days and minute >= start) or ((lt.tm_wday - 1) % 7 in days and minute < end):
      return True
  return False

def probe(target):
  """
  @return (ok, latency_ms, error)
  """
  start = time.monotonic()
  try:
    with socket.create_connection((target['host'], target['port']), timeout = target['timeout']) as s:
      s.settimeout(target['timeout'])
      if target['protocol'] in ['rtsp', 'http']:
        if target['protocol'] == 'rtsp':
          request = 'OPTIONS rtsp://{host}:{port}{path} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: automato\r\n\r\n'
          expect = b'RTSP/'
        else:
          request = 'HEAD {path} HTTP/1.0\r\nHost: {host}\r\nUser-Agent: automato\r\nConnection: close\r\n\r\n'
          expect = b'HTTP/'
        s.sendall(request.format(host = target['host'], port = target['port'], path = target['path']).encode())
        data = b''
        while len(data) < len(expect):
          chunk = s.recv(256)
          if not chunk:
            break
          data += chunk
        if not data.startswith(expect):
          return (False, None, 'unexpected answer' if data else 'connection closed without answer')
    return (True, int(round((time.monotonic() - start) * 1000)), None)
  except socket.timeout:
    return (False, None, 'timeout')
  except OSError as e:
    return (False, None, e.strerror or str(e))

def check(installer_entry, target, result = None):
  """
  Execute a check of the target (or use the passed result) and update its state, publishing what's needed
  """
  if result is None:
    result = probe(target)
  ok, latency_ms, error = result
  now = system.time()
  data = None

  with installer_entry.net_probe_lock:
    prev_value = target['value']
    if ok:
      target['successes'] += 1
      if target['value'] != 1 and (target['value'] is None or target['successes'] >= target['up_successes']):
        data = { 'value': 1, 'changed': target['value'] == 0, 'glitch': False, 'failures': target['failures'], 'duration': _seconds(now - target['first_failure']) if target['value'] == 0 else 0.0 }
        target['value'] = 1
        target['failures'] = 0
      elif target['value'] == 1 and target['failures'] > 0:
        data = { 'value': 1, 'changed': False, 'glitch': True, 'failures': target['failures'], 'duration': _seconds(now - target['first_failure']), 'error': target['last_error'] }
        target['failures'] = 0
      elif target['value'] == 1 and now - target['last_published'] >= target['publish_every']:
        data = { 'value': 1, 'changed': False, 'glitch': False, 'failures': 0, 'duration': 0.0 }
      if data is not None:
        data['latency_ms'] = latency_ms
    else:
      target['successes'] = 0
      if target['failures'] == 0:
        target['first_failure'] = now
      target['failures'] += 1
      target['last_error'] = error
      quiet = quiet_active(target, target['first_failure']) or quiet_active(target, now)
      down_time = target['quiet_down_time'] if quiet else target['down_time']
      if target['value'] != 0 and target['failures'] >= target['down_failures'] and now - target['first_failure'] >= down_time:
        data = { 'value': 0, 'changed': True, 'glitch': False, 'quiet': quiet, 'failures': target['failures'], 'duration': _seconds(now - target['first_failure']), 'error': error }
        target['value'] = 0
      elif target['value'] == 0 and now - target['last_published'] >= target['publish_every']:
        data = { 'value': 0, 'changed': False, 'glitch': False, 'failures': target['failures'], 'duration': _seconds(now - target['first_failure']), 'error': error }
    if data is not None:
      data.setdefault('quiet', False)
      target['last_published'] = now

  if data is not None:
    if data['changed'] or data['glitch']:
      logging.info("#{id}> {entry}: {data}".format(id = installer_entry.id, entry = target['entry_id'], data = data))
    entry = system.entry_get(target['entry_id'])
    if entry:
      entry.publish('@/reachable', data)
  if target['value'] != prev_value or _in_timed_group(installer_entry, target['entry_id']):
    groups_check(installer_entry)
  return data

def _in_timed_group(installer_entry, entry_id):
  """
  The entry is in a group with its own "down_time": the state of the group can change even if the state of the entry doesn't
  """
  for group in (installer_entry.config['groups'] or {}).values():
    if group.get('down_time'):
      for member_id in group.get('entries', []):
        entry = system.entry_get(member_id)
        if entry and entry.id == entry_id:
          return True
  return False

def _group_member_value(target, down_time, now):
  if target['value'] == 1 and down_time and target['failures'] >= target['down_failures'] and now - target['first_failure'] >= down_time:
    return 0
  return target['value']

def groups_check(installer_entry):
  now = system.time()
  for name, group in (installer_entry.config['groups'] or {}).items():
    members = []
    down_time = utils.read_duration(group['down_time']) if group.get('down_time') else 0
    with installer_entry.net_probe_lock:
      for entry_id in group.get('entries', []):
        entry = system.entry_get(entry_id)
        target = installer_entry.net_probe_targets.get(entry.id) if entry else None
        if not target:
          if (name, entry_id) not in installer_entry.net_probe_groups_missing: # groups can be checked every few seconds
            installer_entry.net_probe_groups_missing.add((name, entry_id))
            logging.error("#{id}> net_probe group {name}: {entry} is not checked by net_probe".format(id = installer_entry.id, name = name, entry = entry_id))
          continue
        members.append((entry, _group_member_value(target, down_time, now)))
      if not members or any(v is None for e, v in members):
        continue
      up = len([1 for e, v in members if v == 1])
      value = 1 if up > 0 else 0
      state = installer_entry.net_probe_groups.setdefault(name, { 'value': None })
      if state['value'] == value:
        continue
      changed = state['value'] is not None
      state['value'] = value
    installer_entry.publish('./net_probe/group', {
      'name': name,
      'caption': group.get('caption', name),
      'value': value,
      'changed': changed,
      'up': up,
      'total': len(members),
      'members': ', '.join('{caption}: {state}'.format(caption = e.caption, state = _('up') if v == 1 else _('down')) for e, v in members),
    })

def _seconds(s):
  return float(round(s, 1))

def _thread_start(installer_entry, target):
  if target['thread'] and target['thread'].is_alive():
    return
  target['stop'] = threading.Event()
  target['thread'] = threading.Thread(target = _thread_run, args = [installer_entry, target, target['stop']], daemon = True, name = 'net_probe:' + target['entry_id'])
  target['thread'].start()

def _thread_stop(target):
  if target['stop']:
    target['stop'].set()
  if target['thread'] and target['thread'] is not threading.current_thread():
    target['thread'].join(target['timeout'] * 2 + 1)

def _thread_run(installer_entry, target, stop):
  logging.debug("#{id}> {entry}: checking {protocol}://{host}:{port} every {interval} seconds".format(id = installer_entry.id, entry = target['entry_id'], protocol = target['protocol'], host = target['host'], port = target['port'], interval = target['interval']))
  while not stop.is_set():
    start = time.monotonic()
    try:
      check(installer_entry, target)
    except Exception:
      logging.exception("#{id}> {entry}: net_probe check failed".format(id = installer_entry.id, entry = target['entry_id']))
    stop.wait(max(0.1, target['interval'] - (time.monotonic() - start)))
