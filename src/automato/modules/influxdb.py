# require python3
# -*- coding: utf-8 -*-

import logging
import datetime
import threading

from automato.core import system

# @see https://github.com/influxdata/influxdb-client-python https://influxdb-client.readthedocs.io/en/stable/api.html
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS
from influxdb_client.rest import ApiException

# TODO Al momento funziona solo con listen_all_events = TRUE (oppure inserendo i listen degli eventi che si vogliono esportare)

definition = {
  "config": {
    "influxdb_url": "",
    "influxdb_org": "",
    "influxdb_bucket": "",
    "influxdb_token": "",
    "influxdb_debug": False,
    "influxdb_verify_ssl": False,
    
    "influxdb2_url": "",
    "influxdb2_org": "",
    "influxdb2_bucket": "",
    "influxdb2_token": "",
    "influxdb2_debug": False,
    "influxdb2_verify_ssl": False,

    # Max events kept in memory, for each destination, when the server can't be reached. Older ones are lost
    "influxdb_queue_max": 200000,

    "ignore_events": ["clock", "stats"],
  },
  "run_interval": 60,
}

# Events written with a single request
BATCH_SIZE = 500
# Http status of requests refused because of their data (other errors, like a wrong token or a server error, could be solved: events are kept)
REJECTED_STATUS = [400, 413, 422]

def load(entry):
  entry.influxdb_destroyed = False
  entry.influxdb_event_buffer = {}
  entry.influxdb_event_buffer_lock = threading.Lock()
  entry.influxdb_run_lock = threading.Lock()
  entry.influxdb_queue = { 'influxdb': [], 'influxdb2': [] }
  entry.influxdb_failing = { 'influxdb': False, 'influxdb2': False }
  system.on_all_events(lambda _entry, eventname, eventdata, caller, published_message: on_all_events(entry, _entry, eventname, eventdata, caller, published_message))

def on_all_events(installer_entry, entry, eventname, eventdata, caller, published_message):
  # The handler can't be removed: when the entry is reloaded, the old one must not collect events anymore
  if not installer_entry.influxdb_destroyed and eventname not in installer_entry.config['ignore_events']:
    with installer_entry.influxdb_event_buffer_lock:
      if entry.id not in installer_entry.influxdb_event_buffer:
        installer_entry.influxdb_event_buffer[entry.id] = {}
      if eventname not in installer_entry.influxdb_event_buffer[entry.id]:
        installer_entry.influxdb_event_buffer[entry.id][eventname] = {}
      k = system.entry_event_keys_index(eventdata['keys'])
      if k not in installer_entry.influxdb_event_buffer[entry.id][eventname]:
        installer_entry.influxdb_event_buffer[entry.id][eventname][k] = []
      installer_entry.influxdb_event_buffer[entry.id][eventname][k].append(eventdata)

def run(entry):
  """
  Moves the events collected from the last run in the queue of each destination, and writes the queues.
  Queues are emptied only by successful writes: if a server is down, events are kept in memory and written when it comes back
  """
  # A write can last longer than run_interval (server not responding)
  if not entry.influxdb_run_lock.acquire(blocking = False):
    return
  try:
    # The lock is held only to take the events: on_all_events must not wait for the server
    with entry.influxdb_event_buffer_lock:
      event_buffer = entry.influxdb_event_buffer
      entry.influxdb_event_buffer = {}

    destinations = [prefix for prefix in ['influxdb', 'influxdb2'] if entry.config[prefix + '_url']]
    lines = _influxdb_lines(entry, event_buffer) if destinations else []
    for prefix in destinations:
      queue = entry.influxdb_queue[prefix]
      queue.extend(lines)
      exceeding = len(queue) - entry.config['influxdb_queue_max']
      if exceeding > 0:
        del queue[:exceeding]
        logging.error("#{id}> {prefix}: too many events waiting to be written, {count} old events lost".format(id = entry.id, prefix = prefix, count = exceeding))
      if queue:
        _influxdb_write(entry, prefix, queue)
  finally:
    entry.influxdb_run_lock.release()

def destroy(entry):
  """
  Writes the last events collected (but not if servers are not responding: the stop of the node must be fast)
  """
  entry.influxdb_destroyed = True
  # A write can be running
  if entry.influxdb_run_lock.acquire(timeout = 10):
    entry.influxdb_run_lock.release()
    if not any(entry.influxdb_failing.values()):
      run(entry)

def _influxdb_lines(entry, event_buffer):
  """
  Converts events to line protocol (strings are much smaller than events data, and the queue can be long)
  """
  lines = []
  for entry_id in event_buffer:
    for eventname in event_buffer[entry_id]:
      for k in event_buffer[entry_id][eventname]:
        for d in event_buffer[entry_id][eventname][k]:
          # Keep only eventdata of really published messages
          if d['time'] > 0:
            try:
              params = d['params']
              # Keep only primitive values and convert values
              params = {x: _influxdb_type_conversion(params[x], x, d['params']) for x in params if x != "temporary" and (":" not in x) and isinstance(params[x], (int, str, bool, float))}
              # Use keys and "temporary" as tags
              tags = dict(d['keys'])
              if 'temporary' in d['params'] and d['params']['temporary']:
                tags['temporary'] = True
              if params:
                line = Point.from_dict({
                  "measurement": entry_id + "." + eventname,
                  "tags": tags,
                  "fields": params,
                  "time": datetime.datetime.fromtimestamp(d['time'], datetime.timezone.utc),
                }).to_line_protocol()
                if line:
                  lines.append(line)
            except Exception:
              logging.exception("#{id}> failed converting event {entry_id}.{eventname}, skipped".format(id = entry.id, entry_id = entry_id, eventname = eventname))
  return lines

def _influxdb_write(entry, prefix, queue):
  """
  Writes the queue, in batches, removing the written events. Stops at the first error: remaining events will be written by next runs.
  """
  config = entry.config
  try:
    with InfluxDBClient(url = config[prefix + '_url'], token = config[prefix + '_token'], org = config[prefix + '_org'], debug = config[prefix + '_debug'], verify_ssl = config[prefix + '_verify_ssl']) as client:
      # Synchronous: the batching mode writes in background and never reports errors
      with client.write_api(write_options = SYNCHRONOUS) as write_client:
        while queue:
          batch = queue[:BATCH_SIZE]
          try:
            write_client.write(config[prefix + '_bucket'], config[prefix + '_org'], batch)
          except ApiException as e:
            if e.status not in REJECTED_STATUS:
              raise
            # The data itself is refused (@see TROUBLESHOOTING below): writing it again is useless, and would block the queue forever. Usually only the wrong events of the batch are discarded by the server
            logging.error("#{id}> {prefix}: events refused by the server ({status}): {body}".format(id = entry.id, prefix = prefix, status = e.status, body = str(e.body)[:500]))
          del queue[:len(batch)]
    if entry.influxdb_failing[prefix]:
      entry.influxdb_failing[prefix] = False
      logging.warning("#{id}> {prefix}: server is working again, waiting events written".format(id = entry.id, prefix = prefix))
  except Exception as e:
    entry.influxdb_failing[prefix] = True
    logging.error("#{id}> {prefix}: write failed, {count} events waiting for next run: {e}".format(id = entry.id, prefix = prefix, count = len(queue), e = (str(e.status) + ' ' + str(e.reason)) if isinstance(e, ApiException) else repr(e)))

def _influxdb_type_conversion(value, name, params):
  # If there is a type definition, enforce that one
  """
  if name + ":def" in params:
    if params[name + ":def"] == "int":
      try:
        return int(value)
      except:
        return 0
    if params[name + ":def"] == "float":
      try:
        return float(value)
      except:
        return 0
  """
  # Else, convert every number or boolean to float (to avoid type conflicts)
  if isinstance(value, (int, bool, float)):
    return float(value)
  return value

"""
Codice di test (occorre mettere SYNCHRONOUS altrimenti quando esce lo script non ha ancora inviato)

from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

client = InfluxDBClient(url="https://eu-central-1-1.aws.cloud2.influxdata.com", token=token, debug = True)
write_api = client.write_api(write_options=SYNCHRONOUS)
t = datetime.utcfromtimestamp(time.time() - 3600)
#t = datetime.fromtimestamp(time.time(), timezone.utc)
point = Point("memx").tag("host", "host").field("x", 4.0).time(t)
write_api.write(bucket, org, point)


TROUBLESHOOTING:

Se da errori del tipo:
HTTP response body: {"code":"unprocessable entity","message":"failure writing points to database: partial write: field type conflict: input field \"value\" on measurement \"telemetry-bot@golconda.humidity\" is type float, already exists as type integer dropped=1"}

Significa che è cambiato il tipo di dato di uno degli eventi. (_influxdb_type_conversion cerca di evitarlo castando tutto a float, ma non sempre si riesce)
Nel caso va eliminato TUTTO il dato precedente con il comando:
influx delete --bucket #BUCKET# --predicate '_measurement="#NOME"' --start '1970-01-01T00:00:00Z' --stop '2030-12-31T00:00:00Z' -o #ORG#
Es: 
influx delete --bucket automato --predicate '_measurement="zigbee_sensor_x2_test@golconda.humidity"' --start '1970-01-01T00:00:00Z' --stop '2030-12-31T00:00:00Z' -o default
Per cancellare tutti i dati di un bucket:
influx delete --bucket #BUCKET# --start '1970-01-01T00:00:00Z' --stop '2030-12-31T00:00:00Z' -o #ORG#

"""

