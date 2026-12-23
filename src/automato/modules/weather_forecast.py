# require python3
# -*- coding: utf-8 -*-

"""
Weather forecast for a location, from a provider, published in a common format.

Providers:
- "meteoam": Aeronautica Militare (www.meteoam.it), the json of the meteogram of their site. No key.
- "meteoblue": meteoblue Forecast API, packages basic-1h and basic-day. Needs an "apikey"; the free (non commercial) key
  has a yearly quota of credits, so it's fetched every 12 hours by default.

Payload of ./forecast (retained):
{
  "time": 1797500000,             # when it has been fetched
  "model_time": 1797465600,       # run of the forecast model, if known
  "source": "meteoam", "source_caption": "Aeronautica Militare", "source_url": "https://...", "location": "Faenza",
  "condition": "overcast", "is_day": true, "temperature": 7,   # the current hour
  "temperature_min": 0, "temperature_max": 8,                   # today
  "daily": [ { "date": "2026-12-17", "time": 1797462000, "condition": "...", "is_day": true, "icon_source": "08",
               "temperature_min": 0, "temperature_max": 8, "precipitation_probability": 60, "precipitation": 1.2, "wind_speed": 13 }, ... ],
  "hourly": [ { "time": 1797501600, "condition": "...", "is_day": false, "icon_source": "34", "temperature": 6,
                "temperature_perceived": 4, "humidity": 90, "precipitation_probability": 60, "precipitation": 0.4,
                "wind_speed": 7, "wind_direction": 135 }, ... ],
}
Temperatures in °C, wind speed in km/h, wind direction in degrees, precipitation in mm. Fields not given by the provider are missing; "is_day" is null when the provider doesn't tell day and night apart.
"condition" is one of CONDITIONS; "icon_source" is the code of the provider (pictocode for meteoblue).
"""

import datetime
import logging
import threading

import requests
import urllib.parse

from automato.core import system
from automato.core import utils

CONDITIONS = [
  'clear', 'few-clouds', 'high-clouds', 'partly-cloudy', 'mostly-cloudy', 'overcast', 'haze', 'fog',
  'light-rain', 'rain', 'heavy-rain', 'showers', 'thunderstorm-possible', 'thunderstorm', 'sleet', 'freezing-rain',
  'light-snow', 'snow', 'snow-showers', 'hail', 'tornado', 'smoke', 'dust',
]

definition = {
  'config': {
    'provider': 'meteoam',
    'latitude': None,
    'longitude': None,
    'elevation': None, # meteoblue: metres above sea level (optional)
    'timezone': 'Europe/Rome', # meteoblue
    'apikey': '', # meteoblue
    'location': '', # Caption of the location, for the clients
    'link': '', # Page of the forecast for the location, for the clients
    'hourly_hours': 72, # Hours of the hourly forecast to publish
    'request_timeout': 20,
  },

  'description': _('Weather forecast'),
  'topic_root': 'weather',
  'notify_level': 'debug',

  'publish': {
    './forecast': {
      'type': 'object',
      'description': _('Weather forecast (daily and hourly)'),
      'qos': 1,
      'retain': True,
      'run_throttle': 'skip',
      'handler': 'publish',
      # run_interval: by default 30 minutes for meteoam and 12 hours for meteoblue (see load)
      'events': {
        'weather': "js:({ value: payload['condition'], is_day: payload['is_day'], temperature: payload['temperature'], temperature_min: payload['temperature_min'], temperature_max: payload['temperature_max'], forecast_time: payload['time'], model_time: payload['model_time'], source: payload['source'], source_caption: payload['source_caption'], source_url: payload['source_url'], location: payload['location'], daily: payload['daily'], hourly: payload['hourly'] })",
        'weather:init': { 'temperature:unit': '°C', 'temperature_min:unit': '°C', 'temperature_max:unit': '°C' },
      },
    },
  },
  'subscribe': {
    './forecast/get': {
      'description': _('Publish the latest weather forecast'),
      'response': [ './forecast' ],
      'handler': 'on_get',
      'actions': {
        'weather-get': '',
      },
    },
  },
}

PROVIDERS_RUN_INTERVAL = { 'meteoam': '30m', 'meteoblue': '12h' }
PROVIDERS_CAPTION = { 'meteoam': 'Aeronautica Militare', 'meteoblue': 'meteoblue' }
PROVIDERS_URL = { 'meteoam': 'https://www.meteoam.it/', 'meteoblue': 'https://www.meteoblue.com/' }

def load(entry):
  provider = entry.definition['config'].get('provider', 'meteoam')
  if provider not in PROVIDERS_RUN_INTERVAL:
    logging.error('#{id}> unknown weather provider: {provider}'.format(id = entry.id, provider = provider))
  tdef = entry.definition.get('publish', {}).get('./forecast', {})
  if 'run_interval' not in tdef and 'run_cron' not in tdef:
    return { 'publish': { './forecast': { 'run_interval': PROVIDERS_RUN_INTERVAL.get(provider, '1h') } } }

def init(entry):
  entry.weather_last = None
  entry.weather_lock = threading.Lock()

def publish(entry, topic, topic_definition):
  with entry.weather_lock:
    result = fetch(entry.config, system.time())
    if result:
      entry.weather_last = result
      entry.publish('./forecast', result)

def on_get(entry, subscribed_message):
  if entry.weather_last:
    entry.publish('./forecast', entry.weather_last)
  elif entry.config.get('provider', 'meteoam') != 'meteoblue':
    # Without data (just started), fetch them. Not for meteoblue: its calls are limited (the broker has the retained message)
    threading.Thread(target = lambda: publish(entry, './forecast', None), daemon = True).start()

def fetch(config, now):
  """
  Fetch and parse the forecast. Returns the payload, or None (the error is logged)
  """
  provider = config.get('provider', 'meteoam')
  if config.get('latitude') is None or config.get('longitude') is None:
    logging.error('weather_forecast> latitude and longitude are required')
    return None
  try:
    if provider == 'meteoam':
      url = 'https://api.meteoam.it/deda-meteograms/api/GetMeteogram/preset1/{lat},{lon}'.format(lat = config['latitude'], lon = config['longitude'])
      params = None
    elif provider == 'meteoblue':
      if not config.get('apikey'):
        logging.error('weather_forecast> meteoblue needs an apikey')
        return None
      url = 'https://my.meteoblue.com/packages/basic-1h_basic-day'
      params = { 'lat': config['latitude'], 'lon': config['longitude'], 'apikey': config['apikey'], 'format': 'json', 'timeformat': 'timestamp_utc' }
      if config.get('elevation') is not None:
        params['asl'] = config['elevation']
      if config.get('timezone'):
        params['timezone'] = config['timezone']
    else:
      logging.error('weather_forecast> unknown provider: {provider}'.format(provider = provider))
      return None
    response = requests.get(url, params = params, timeout = utils.read_duration(config.get('request_timeout', 20)), headers = { 'User-Agent': 'automato' })
    data = response.json() if response.content else None
    if response.status_code != 200 or not isinstance(data, dict):
      logging.error('weather_forecast> {provider} request failed: HTTP {status} {error}'.format(provider = provider, status = response.status_code, error = data.get('error_message', '') if isinstance(data, dict) else ''))
      return None
    result = parse_meteoam(data, now, config.get('hourly_hours', 72)) if provider == 'meteoam' else parse_meteoblue(data, now, config.get('hourly_hours', 72))
  except requests.RequestException as e:
    # The error contains the url of the request, with the apikey: it must not be logged
    error = str(e)
    for key in [str(config.get('apikey') or ''), urllib.parse.quote_plus(str(config.get('apikey') or ''))]:
      error = error.replace(key, '***') if key else error
    logging.error('weather_forecast> failed fetching the forecast from {provider}: {type} {error}'.format(provider = provider, type = type(e).__name__, error = error))
    return None
  except Exception:
    logging.exception('weather_forecast> failed fetching the forecast from {provider}'.format(provider = provider))
    return None
  if not result['daily'] and not result['hourly']:
    logging.error('weather_forecast> no forecast from {provider}'.format(provider = provider))
    return None
  result['time'] = now
  result['source'] = provider
  result['source_caption'] = PROVIDERS_CAPTION[provider]
  result['source_url'] = config.get('link') or PROVIDERS_URL[provider]
  result['location'] = config.get('location', '')
  _summary(result, now)
  return result

def _summary(result, now):
  """
  Condition and temperature of the current hour, min and max of today, at the top level
  """
  current = None
  for row in result['hourly']:
    if row['time'] <= now:
      current = row
  if not current and result['hourly']:
    current = result['hourly'][0]
  today = result['daily'][0] if result['daily'] else None
  result['condition'] = current['condition'] if current else (today['condition'] if today else None)
  result['is_day'] = current['is_day'] if current else None
  result['temperature'] = current.get('temperature') if current else None
  result['temperature_min'] = today.get('temperature_min') if today else None
  result['temperature_max'] = today.get('temperature_max') if today else None

def _number(v):
  return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

def _round(v, digits = 0):
  v = _number(v)
  if v is None:
    return None
  return int(round(v)) if digits == 0 else round(v, digits)

def _set(row, key, value):
  if value is not None:
    row[key] = value

def _hourly_filter(rows, now, hours):
  # The current hour, and the next "hours"
  return [r for r in rows if r['time'] > now - 3600 and r['time'] <= now + int(hours) * 3600]

def _daily_aggregate(daily, hourly_all):
  """
  Daily values missing in the provider data, from the hourly ones of the day: max precipitation probability and wind speed, sum of precipitation
  """
  for i, day in enumerate(daily):
    end = daily[i + 1]['time'] if i + 1 < len(daily) else day['time'] + 86400
    rows = [r for r in hourly_all if r['time'] >= day['time'] and r['time'] < end]
    for key, func in (('precipitation_probability', max), ('wind_speed', max), ('precipitation', sum)):
      values = [r[key] for r in rows if key in r]
      if key not in day and values:
        day[key] = round(func(values), 1) if key == 'precipitation' else func(values)

def _iso_timestamp(v):
  return int(datetime.datetime.fromisoformat(v.replace('Z', '+00:00')).timestamp())



###############################################################################################################################################################
#
# METEOAM
#
###############################################################################################################################################################

# Icon codes of meteoam ("awi", www-static.meteoam.it/maps/img/icon_web_v2/NN.svg), from their legend: 01-19 day, 31-36 night
METEOAM_CONDITIONS = {
  '01': 'clear', # Sereno
  '02': 'few-clouds', # Parzialmente velato
  '03': 'high-clouds', # Velato
  '04': 'partly-cloudy', # Poco nuvoloso
  '05': 'mostly-cloudy', # Molto nuvoloso
  '06': 'overcast', # Coperto
  '07': 'overcast', # (same icon of 06)
  '08': 'light-rain', # Pioggia debole
  '09': 'heavy-rain', # Pioggia forte
  '10': 'thunderstorm', # Temporale
  '11': 'sleet', # Pioggia mista a neve
  '12': 'freezing-rain', # Pioggia che gela
  '13': 'haze', # Foschia
  '14': 'fog', # Nebbia
  '15': 'hail', # Grandine
  '16': 'snow', # Neve
  '17': 'tornado', # Tromba d'aria o marina
  '18': 'smoke', # Fumo
  '19': 'dust', # Tempesta di sabbia
  '31': 'clear', # Sereno notte
  '32': 'few-clouds', # Parzialmente velato notte
  '33': 'high-clouds', # Velato notte
  '34': 'partly-cloudy', # Poco nuvoloso notte
  '35': 'mostly-cloudy', # Molto nuvoloso notte
  '36': 'haze', # Foschia notte
}

def _meteoam_condition(code):
  """
  Condition and is_day: only clear and cloudy skies have a night icon, for the others day or night is unknown (None)
  """
  code = str(code) if code is not None else ''
  if code in METEOAM_CONDITIONS:
    return METEOAM_CONDITIONS[code], (code <= '05') if code <= '05' or code >= '31' else None
  return None, None

def _meteoam_value(dataset, param_index, time_index):
  values = dataset[str(param_index)] if isinstance(dataset, dict) else dataset[param_index]
  v = values[str(time_index)] if isinstance(values, dict) else values[time_index]
  return None if v == '-' else v

def parse_meteoam(data, now, hourly_hours = 72):
  result = { 'model_time': None, 'daily': [], 'hourly': [] }
  extrainfo = data.get('extrainfo', {})
  models = extrainfo.get('models', {})
  run = models.get('icon_it') or models.get('ecmwf')
  if run:
    try:
      result['model_time'] = int(datetime.datetime.strptime(run, '%Y%m%d%H').replace(tzinfo = datetime.timezone.utc).timestamp())
    except ValueError:
      pass

  params = data.get('paramlist', [])
  dataset = data.get('datasets', {}).get('0') if isinstance(data.get('datasets'), dict) else data.get('datasets', [None])[0]
  hourly_all = []
  if dataset is not None:
    for ti, t in enumerate(data.get('timeseries', [])):
      v = lambda name: _meteoam_value(dataset, params.index(name), ti) if name in params else None
      condition, is_day = _meteoam_condition(v('icon'))
      row = { 'time': _iso_timestamp(t), 'condition': condition, 'is_day': is_day, 'icon_source': v('icon') }
      _set(row, 'temperature', _round(v('2t')))
      _set(row, 'humidity', _round(v('r')))
      _set(row, 'pressure', _round(v('pmsl')))
      _set(row, 'precipitation_probability', _round(v('tpp')))
      _set(row, 'wind_speed', _round(v('wkmh')))
      _set(row, 'wind_direction', _round(v('wdir')))
      hourly_all.append(row)

  for stat in extrainfo.get('stats', []):
    if stat.get('icon') in (None, '-') and _number(stat.get('minCelsius')) is None:
      continue
    condition, is_day = _meteoam_condition(stat.get('icon'))
    day = { 'date': stat['localDate'][0:10], 'time': _iso_timestamp(stat['localDate']), 'condition': condition, 'is_day': True, 'icon_source': stat.get('icon') }
    _set(day, 'temperature_min', _round(stat.get('minCelsius')))
    _set(day, 'temperature_max', _round(stat.get('maxCelsius')))
    result['daily'].append(day)
  _daily_aggregate(result['daily'], hourly_all)
  # Days already ended are removed
  result['daily'] = [d for i, d in enumerate(result['daily']) if (result['daily'][i + 1]['time'] if i + 1 < len(result['daily']) else d['time'] + 86400) > now]
  result['hourly'] = _hourly_filter(hourly_all, now, hourly_hours)
  return result



###############################################################################################################################################################
#
# METEOBLUE
#
###############################################################################################################################################################

# Hourly pictocodes (1-35), https://content.meteoblue.com/en/research-education/specifications/standards/symbols-and-pictograms
METEOBLUE_CONDITIONS_1H = {
  1: 'clear', 2: 'few-clouds', 3: 'high-clouds', 4: 'few-clouds', 5: 'few-clouds', 6: 'few-clouds',
  7: 'partly-cloudy', 8: 'partly-cloudy', 9: 'partly-cloudy',
  10: 'thunderstorm-possible', 11: 'thunderstorm-possible', 12: 'thunderstorm-possible',
  13: 'haze', 14: 'haze', 15: 'haze', 16: 'fog', 17: 'fog', 18: 'fog',
  19: 'mostly-cloudy', 20: 'mostly-cloudy', 21: 'mostly-cloudy', 22: 'overcast',
  23: 'rain', 24: 'snow', 25: 'heavy-rain', 26: 'snow', 27: 'thunderstorm', 28: 'thunderstorm', 29: 'snow', 30: 'thunderstorm',
  31: 'showers', 32: 'snow-showers', 33: 'light-rain', 34: 'light-snow', 35: 'sleet',
}
# Daily pictocodes (1-17)
METEOBLUE_CONDITIONS_DAY = {
  1: 'clear', 2: 'few-clouds', 3: 'partly-cloudy', 4: 'overcast', 5: 'fog', 6: 'rain', 7: 'showers', 8: 'thunderstorm',
  9: 'snow', 10: 'snow-showers', 11: 'sleet', 12: 'light-rain', 13: 'light-snow', 14: 'rain', 15: 'snow', 16: 'light-rain', 17: 'light-snow',
}
METEOBLUE_WIND_KMH = { 'kmh': 1, 'km/h': 1, 'ms-1': 3.6, 'm/s': 3.6, 'kn': 1.852, 'kt': 1.852, 'mph': 1.609344 }

def _meteoblue_time(v, offset_h):
  """
  timestamp_utc gives numbers; the default format is a local time ("2026-12-17 13:00" or "2026-12-17")
  """
  if _number(v) is not None:
    return int(v)
  v = str(v)
  dt = datetime.datetime.strptime(v, '%Y-%m-%d %H:%M' if len(v) > 10 else '%Y-%m-%d')
  return int(dt.replace(tzinfo = datetime.timezone(datetime.timedelta(hours = offset_h or 0))).timestamp())

def parse_meteoblue(data, now, hourly_hours = 72):
  result = { 'model_time': None, 'daily': [], 'hourly': [] }
  metadata = data.get('metadata', {})
  offset_h = _number(metadata.get('utc_timeoffset')) or 0
  run = metadata.get('modelrun_utc')
  if _number(run) is not None:
    # timestamp_utc
    result['model_time'] = int(run)
  elif isinstance(run, str):
    try:
      result['model_time'] = int(datetime.datetime.strptime(run[0:16], '%Y-%m-%d %H:%M').replace(tzinfo = datetime.timezone.utc).timestamp())
    except ValueError:
      pass
  wind_factor = METEOBLUE_WIND_KMH.get(str(data.get('units', {}).get('windspeed', 'ms-1')), 3.6)

  def series(section, key, i):
    values = section.get(key)
    return values[i] if isinstance(values, list) and i < len(values) else None

  d1h = data.get('data_1h', {})
  hourly_all = []
  for i, t in enumerate(d1h.get('time', [])):
    code = series(d1h, 'pictocode', i)
    isdaylight = series(d1h, 'isdaylight', i)
    row = { 'time': _meteoblue_time(t, offset_h), 'condition': METEOBLUE_CONDITIONS_1H.get(code), 'is_day': bool(isdaylight) if isdaylight is not None else True, 'icon_source': code }
    _set(row, 'temperature', _round(series(d1h, 'temperature', i)))
    _set(row, 'temperature_perceived', _round(series(d1h, 'felttemperature', i)))
    _set(row, 'humidity', _round(series(d1h, 'relativehumidity', i)))
    _set(row, 'pressure', _round(series(d1h, 'sealevelpressure', i)))
    _set(row, 'precipitation_probability', _round(series(d1h, 'precipitation_probability', i)))
    _set(row, 'precipitation', _round(series(d1h, 'precipitation', i), 1))
    ws = _number(series(d1h, 'windspeed', i))
    _set(row, 'wind_speed', _round(ws * wind_factor) if ws is not None else None)
    _set(row, 'wind_direction', _round(series(d1h, 'winddirection', i)))
    hourly_all.append(row)

  dday = data.get('data_day', {})
  for i, t in enumerate(dday.get('time', [])):
    code = series(dday, 'pictocode', i)
    ts = _meteoblue_time(t, offset_h)
    # With timestamps, a day is at a time of the local day (05:00 UTC for Europe/Rome): one hour more is still in the local date
    date = t[0:10] if isinstance(t, str) else datetime.datetime.fromtimestamp(ts + offset_h * 3600 + 3600, datetime.timezone.utc).strftime('%Y-%m-%d')
    # The day starts at its first hourly value (the local midnight)
    start = series(dday, 'indexto1hvalues_start', i)
    if isinstance(start, int) and 0 <= start < len(hourly_all):
      ts = hourly_all[start]['time']
    day = { 'date': date, 'time': ts, 'condition': METEOBLUE_CONDITIONS_DAY.get(code), 'is_day': True, 'icon_source': code }
    _set(day, 'temperature_min', _round(series(dday, 'temperature_min', i)))
    _set(day, 'temperature_max', _round(series(dday, 'temperature_max', i)))
    _set(day, 'precipitation_probability', _round(series(dday, 'precipitation_probability', i)))
    _set(day, 'precipitation', _round(series(dday, 'precipitation', i), 1))
    ws = _number(series(dday, 'windspeed_max', i))
    _set(day, 'wind_speed', _round(ws * wind_factor) if ws is not None else None)
    _set(day, 'predictability', _round(series(dday, 'predictability', i)))
    result['daily'].append(day)
  _daily_aggregate(result['daily'], hourly_all)
  result['daily'] = [d for i, d in enumerate(result['daily']) if (result['daily'][i + 1]['time'] if i + 1 < len(result['daily']) else d['time'] + 86400) > now]
  result['hourly'] = _hourly_filter(hourly_all, now, hourly_hours)
  return result
