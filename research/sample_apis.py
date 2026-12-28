import json, os, time
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parent / 'raw'
ROOT.mkdir(parents=True, exist_ok=True)
HEADERS = {'User-Agent': 'weather-edge-research/0.1 (+paper-trading research)'}

def save(name, obj):
    p = ROOT / name
    p.write_text(json.dumps(obj, indent=2, ensure_ascii=False)[:200000])
    print('saved', name, p.stat().st_size)

def get_json(name, url, params=None):
    try:
        r = httpx.get(url, params=params, headers=HEADERS, timeout=30, follow_redirects=True)
        info = {'url': str(r.url), 'status': r.status_code, 'headers': dict(r.headers)}
        body = None
        try:
            body = r.json()
        except Exception as e:
            body = {'_text_head': r.text[:4000], '_json_error': str(e)}
        save(name, {'meta': info, 'body': body})
    except Exception as e:
        save(name, {'error': repr(e), 'url': url, 'params': params})

# Gamma: resolved/closed events by slug pattern? try known event
get_json('gamma_event_known.json', 'https://gamma-api.polymarket.com/events/slug/highest-temperature-in-nyc-on-december-22-2026')
# Gamma: list events closed?
get_json('gamma_events_closed_weather.json', 'https://gamma-api.polymarket.com/events', params={'closed':'true','limit':5,'offset':0,'tag_id':'','order':'id','ascending':'false'})
# try query by series/slug contains not supported; try tag
get_json('gamma_tags.json', 'https://gamma-api.polymarket.com/tags', params={'limit':20})
# CLOB prices history for known token (NYC Dec 22 first bracket)
# get token from local db
import sqlite3
conn = sqlite3.connect('file:data/wedge.db?mode=ro', uri=True)
row = conn.execute("""
select b.token_id_yes, b.label, m.target_date_local, m.icao, m.event_id
from brackets b join markets m on m.id=b.market_id
where m.icao='KLGA' and m.target_date_local='2026-12-22'
order by b.id limit 1
""").fetchone()
conn.close()
token=row[0]
print('sample token', token, row[1:])
get_json('clob_prices_history.json', 'https://clob.polymarket.com/prices-history', params={'market': token, 'interval': 'max', 'fidelity': 60})
get_json('clob_book_now.json', 'https://clob.polymarket.com/book', params={'token_id': token})

# Open-Meteo previous runs / historical forecast?
get_json('openmeteo_previous_runs_sample.json', 'https://previous-runs-api.open-meteo.com/v1/forecast', params={
    'latitude':40.776927,'longitude':-73.873966,'hourly':'temperature_2m','models':'gfs_seamless','past_days':2,'forecast_days':3,'temperature_unit':'fahrenheit','timezone':'America/New_York'
})
get_json('openmeteo_historical_forecast_sample.json', 'https://historical-forecast-api.open-meteo.com/v1/forecast', params={
    'latitude':40.776927,'longitude':-73.873966,'start_date':'2026-12-20','end_date':'2026-12-22','hourly':'temperature_2m','models':'ecmwf_ifs025,gfs025','temperature_unit':'fahrenheit','timezone':'America/New_York'
})
# NWS: check station obs and NDFD/NBM? 
get_json('nws_points_klga.json', 'https://api.weather.gov/points/40.7769,-73.8740')
get_json('nws_stations_klga_obs.json', 'https://api.weather.gov/stations/KLGA/observations', params={'limit':2})
