# require python3
# -*- coding: utf-8 -*-

import json
import os
import unittest
from unittest import mock

from node_helpers import NodeTestCase

from automato.core import system
from automato.core import system_extra
from automato.core import utils

# The module uses _() at import, installed by the boot of the node
system_extra.init_locale({})
from automato.modules import weather_forecast

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')

def meteoam_fixture():
  # Response of api.meteoam.it for Faenza, model run 2026-12-17 00 UTC
  with open(os.path.join(FIXTURES, 'weather_meteoam.json')) as f:
    return json.load(f)

# 2026-12-17 16:30 UTC (17:30 in Italy)
NOW = 1797525000

def meteoblue_fixture():
  # Response of my.meteoblue.com (basic-1h_basic-day, timeformat=timestamp_utc, timezone=Europe/Rome) for Faenza, 2026-12-17 21:13 UTC
  with open(os.path.join(FIXTURES, 'weather_meteoblue.json')) as f:
    return json.load(f)

# Built from the meteoblue OpenAPI schema (basic-1h_basic-day, timeformat=timestamp_utc): not a real response
METEOBLUE_RESPONSE = {
  'metadata': { 'name': '', 'latitude': 44.29, 'longitude': 11.88, 'height': 35, 'timezone_abbrevation': 'CET', 'utc_timeoffset': 1.0, 'modelrun_utc': '2026-12-17 00:00', 'modelrun_updatetime_utc': '2026-12-17 05:12' },
  'units': { 'time': 'YYYY-MM-DD hh:mm', 'temperature': 'C', 'windspeed': 'ms-1', 'precipitation': 'mm', 'relativehumidity': 'percent' },
  'data_1h': {
    'time': [1797519600, 1797523200, 1797526800, 1797530400],
    'pictocode': [22, 33, 4, 31],
    'isdaylight': [1, 1, 0, 0],
    'temperature': [7.4, 6.8, 5.2, 4.9],
    'felttemperature': [5.1, 4.2, 3.0, 2.5],
    'relativehumidity': [90, 92, 95, 96],
    'precipitation': [0, 0.4, 0, 1.25],
    'precipitation_probability': [10, 60, 20, 70],
    'windspeed': [2, 2.5, 1, 5],
    'winddirection': [120, 135, 140, 150],
  },
  'data_day': {
    'time': [1797462000, 1797548400],
    'pictocode': [12, 4],
    'temperature_min': [0.2, 4.6],
    'temperature_max': [8.1, 12.4],
    'precipitation': [1.6, 0],
    'precipitation_probability': [70, 5],
    'windspeed_max': [5, 3],
    'predictability': [80, 65],
  },
}

class WeatherParseTest(unittest.TestCase):
  def test_meteoam(self):
    r = weather_forecast.parse_meteoam(meteoam_fixture(), NOW, 24)
    self.assertEqual(r['model_time'], 1797465600)
    # The last day has no data ("-")
    self.assertEqual([d['date'] for d in r['daily']], ['2026-12-17', '2026-12-18', '2026-12-19', '2026-12-20', '2026-12-21'])
    self.assertEqual(r['daily'][0], { 'date': '2026-12-17', 'time': 1797462000, 'condition': 'light-rain', 'is_day': True, 'icon_source': '08',
      'temperature_min': 0, 'temperature_max': 8, 'precipitation_probability': 60, 'wind_speed': 7 })
    self.assertEqual(r['daily'][1]['condition'], 'heavy-rain')
    # From the current hour, for 24 hours
    self.assertEqual(r['hourly'][0], { 'time': 1797523200, 'condition': 'overcast', 'is_day': None, 'icon_source': '07', 'temperature': 7, 'humidity': 95,
      'pressure': 1022, 'precipitation_probability': 30, 'wind_speed': 4, 'wind_direction': 124 })
    self.assertEqual(len(r['hourly']), 25)
    # Night icons (31-36)
    night = [h for h in r['hourly'] if h['icon_source'] == '36']
    self.assertTrue(night and all(h['condition'] == 'haze' and not h['is_day'] for h in night))
    self.assertTrue(all(h['condition'] in weather_forecast.CONDITIONS for h in r['hourly']))
    self.assertTrue(all(h['is_day'] for h in r['hourly'] if h['icon_source'] in ('01', '02', '03', '04', '05')))

  def test_meteoam_past_days_removed(self):
    r = weather_forecast.parse_meteoam(meteoam_fixture(), NOW + 2 * 86400, 24)
    self.assertEqual(r['daily'][0]['date'], '2026-12-19')

  def test_meteoblue(self):
    r = weather_forecast.parse_meteoblue(METEOBLUE_RESPONSE, NOW, 24)
    self.assertEqual(r['model_time'], 1797465600)
    self.assertEqual([h['time'] for h in r['hourly']], [1797523200, 1797526800, 1797530400])
    self.assertEqual(r['hourly'][0], { 'time': 1797523200, 'condition': 'light-rain', 'is_day': True, 'icon_source': 33, 'temperature': 7, 'temperature_perceived': 4,
      'humidity': 92, 'precipitation_probability': 60, 'precipitation': 0.4, 'wind_speed': 9, 'wind_direction': 135 })
    self.assertEqual((r['hourly'][1]['condition'], r['hourly'][1]['is_day']), ('few-clouds', False))
    self.assertEqual(r['daily'][0], { 'date': '2026-12-17', 'time': 1797462000, 'condition': 'light-rain', 'is_day': True, 'icon_source': 12,
      'temperature_min': 0, 'temperature_max': 8, 'precipitation_probability': 70, 'precipitation': 1.6, 'wind_speed': 18, 'predictability': 80 })
    self.assertEqual(r['daily'][1]['date'], '2026-12-18')

  def test_meteoblue_real_response(self):
    # 2026-12-17 21:30 UTC
    now = 1797543000
    r = weather_forecast.parse_meteoblue(meteoblue_fixture(), now, 24)
    self.assertEqual(r['model_time'], 1797542003)
    # Days start at the local midnight (data_day times are at 05:00 UTC)
    self.assertEqual([(d['date'], d['time']) for d in r['daily'][0:2]], [('2026-12-17', 1797462000), ('2026-12-18', 1797548400)])
    self.assertEqual(len(r['daily']), 7)
    self.assertEqual(r['daily'][0], { 'date': '2026-12-17', 'time': 1797462000, 'condition': 'light-rain', 'is_day': True, 'icon_source': 16,
      'temperature_min': 2, 'temperature_max': 8, 'precipitation_probability': 36, 'precipitation': 0.4, 'wind_speed': 2, 'predictability': 70 })
    self.assertEqual(r['hourly'][0], { 'time': 1797541200, 'condition': 'showers', 'is_day': False, 'icon_source': 31, 'temperature': 7, 'temperature_perceived': 6,
      'humidity': 94, 'pressure': 1020, 'precipitation_probability': 65, 'precipitation': 0.1, 'wind_speed': 1, 'wind_direction': 126 })
    self.assertEqual(len(r['hourly']), 25)
    self.assertTrue(all(x['condition'] in weather_forecast.CONDITIONS for x in r['hourly'] + r['daily']))

  def test_meteoblue_local_times(self):
    data = json.loads(json.dumps(METEOBLUE_RESPONSE))
    data['data_1h']['time'] = ['2026-12-17 16:00', '2026-12-17 17:00', '2026-12-17 18:00', '2026-12-17 19:00']
    data['data_day']['time'] = ['2026-12-17', '2026-12-18']
    data['units']['windspeed'] = 'kmh'
    r = weather_forecast.parse_meteoblue(data, NOW, 24)
    self.assertEqual(r['hourly'][0]['time'], 1797523200)
    self.assertEqual(r['hourly'][0]['wind_speed'], 2)
    self.assertEqual((r['daily'][0]['date'], r['daily'][0]['time']), ('2026-12-17', 1797462000))

class FakeResponse(object):
  def __init__(self, data, status_code = 200):
    self.status_code = status_code
    self.content = json.dumps(data).encode('utf-8')
    self._data = data

  def json(self):
    return self._data

class WeatherModuleTest(NodeTestCase):
  entries = [
    { 'module': 'weather_forecast', 'config': { 'latitude': 44.295029, 'longitude': 11.89186, 'location': 'Faenza' } },
    { 'module': 'weather_forecast', 'id': 'weather_mb', 'topic_root': 'weather_mb', 'config': { 'provider': 'meteoblue', 'apikey': 'k', 'latitude': 44.29, 'longitude': 11.88 } },
  ]

  def forecasts(self, topic = 'weather/forecast'):
    return [m for m in self.broker.published if m['topic'] == topic]

  def test_default_run_interval(self):
    self.assertEqual(self.entry('weather_forecast').definition['publish']['weather/forecast']['run_interval'], '30m')
    self.assertEqual(self.entry('weather_mb').definition['publish']['weather_mb/forecast']['run_interval'], '12h')

  def test_publish_and_event(self):
    events = []
    system.on_event('weather_forecast.weather', lambda entry, eventname, eventdata, caller, pm: events.append(eventdata['params']), self.entry('weather_forecast'))
    with mock.patch.object(weather_forecast.requests, 'get', return_value = FakeResponse(meteoam_fixture())) as get, mock.patch.object(weather_forecast.system, 'time', return_value = NOW):
      weather_forecast.publish(self.entry('weather_forecast'), './forecast', None)
    self.assertIn('api.meteoam.it', get.call_args[0][0])
    published = self.forecasts()
    self.assertEqual(len(published), 1)
    self.assertTrue(published[0]['retain'])
    payload = utils.json_import(published[0]['payload'])
    self.assertEqual((payload['source'], payload['location'], payload['time']), ('meteoam', 'Faenza', NOW))
    self.assertEqual((payload['condition'], payload['temperature'], payload['temperature_min'], payload['temperature_max']), ('overcast', 7, 0, 8))
    self.assertEqual(len(payload['hourly']), 73)
    # Events are decoded from the messages received by the broker
    self.receive('weather/forecast', payload, retain = True)
    self.assertEqual(len(events), 1)
    self.assertEqual((events[0]['value'], events[0]['temperature_max'], events[0]['source']), ('overcast', 8, 'meteoam'))
    self.assertEqual(events[0]['daily'][0]['date'], '2026-12-17')
    self.assertEqual(events[0]['hourly'][0]['time'], 1797523200)

    # The get action publishes the last forecast again, with no request
    with mock.patch.object(weather_forecast.requests, 'get') as get:
      self.receive('weather/forecast/get', '')
    get.assert_not_called()
    self.assertEqual(len(self.forecasts()), 2)
    self.assertEqual(self.forecasts()[1]['payload'], published[0]['payload'])

  def test_apikey_is_not_logged(self):
    from unittest import mock
    config = { 'provider': 'meteoblue', 'latitude': 1, 'longitude': 2, 'apikey': 'SECRET/1' }
    error = weather_forecast.requests.ConnectionError('Max retries exceeded with url: /x?apikey=SECRET%2F1&a=SECRET/1')
    with mock.patch.object(weather_forecast.requests, 'get', side_effect = error), mock.patch.object(weather_forecast.logging, 'error') as log:
      self.assertIsNone(weather_forecast.fetch(config, 0))
    self.assertIn('Max retries', log.call_args.args[0])
    self.assertNotIn('SECRET', log.call_args.args[0])

  def test_failed_request_publishes_nothing(self):
    with mock.patch.object(weather_forecast.requests, 'get', return_value = FakeResponse({ 'error': True, 'error_message': 'Invalid API key' }, 403)):
      weather_forecast.publish(self.entry('weather_mb'), './forecast', None)
    self.assertEqual(self.forecasts('weather_mb/forecast'), [])
    # Without data, the get action doesn't call meteoblue (limited calls)
    with mock.patch.object(weather_forecast.requests, 'get') as get:
      self.receive('weather_mb/forecast/get', '')
    get.assert_not_called()

  def test_meteoblue_request(self):
    with mock.patch.object(weather_forecast.requests, 'get', return_value = FakeResponse(METEOBLUE_RESPONSE)) as get, mock.patch.object(weather_forecast.system, 'time', return_value = NOW):
      weather_forecast.publish(self.entry('weather_mb'), './forecast', None)
    self.assertEqual(get.call_args[0][0], 'https://my.meteoblue.com/packages/basic-1h_basic-day')
    self.assertEqual(get.call_args[1]['params']['apikey'], 'k')
    payload = utils.json_import(self.forecasts('weather_mb/forecast')[0]['payload'])
    self.assertEqual((payload['source'], payload['condition'], payload['is_day']), ('meteoblue', 'light-rain', True))

if __name__ == '__main__':
  unittest.main()
