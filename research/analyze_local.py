#!/usr/bin/env python3
"""Read-only analysis of local wedge.db for research report."""
from __future__ import annotations
import json, math, sqlite3, statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DB = Path(__file__).resolve().parents[1] / 'data' / 'wedge.db'
STATIONS = {
    'KLGA': ('America/New_York','F'), 'KORD':('America/Chicago','F'), 'KDAL':('America/Chicago','F'),
    'KMIA':('America/New_York','F'), 'KSEA':('America/Los_Angeles','F'), 'KATL':('America/New_York','F'),
    'EGLC':('Europe/London','C'), 'RKSI':('Asia/Seoul','C')
}

def connect():
    conn = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn

def logloss(p, y):
    p = min(max(p, 1e-6), 1-1e-6)
    return -(y*math.log(p) + (1-y)*math.log(1-p))

def brier(p,y):
    return (p-y)**2

def mean(xs):
    return sum(xs)/len(xs) if xs else None

def pct(n,d):
    return 100*n/d if d else None

def summarize(name, rows):
    return {
        'name': name,
        'n': len(rows),
        'brier': mean([r['brier'] for r in rows]),
        'logloss': mean([r['logloss'] for r in rows]),
    }

def main():
    conn = connect()
    out = {}

    # settled city-days
    settled = conn.execute("""
        SELECT m.id market_id, m.target_date_local, m.icao, m.city, m.unit,
               b.id bracket_id, b.label,b.low,b.high,b.kind, s.outcome, s.observed_high
        FROM markets m JOIN brackets b ON b.market_id=m.id
        JOIN settlements s ON s.bracket_id=b.id
        ORDER BY m.target_date_local,m.icao,b.id
    """).fetchall()
    out['settled_rows'] = len(settled)
    out['settled_city_days'] = len({(r['target_date_local'],r['icao']) for r in settled})
    out['settled_dates'] = sorted({r['target_date_local'] for r in settled})

    # latest scan row per bracket before/around settlement context: use all scan rows joined to settlement
    rows = conn.execute("""
        SELECT sr.id, sr.scan_id, sc.scan_bucket, sc.scanned_at, sc.market_id,
               m.target_date_local, m.icao, m.city, m.unit,
               b.id bracket_id, b.label, b.low,b.high,b.kind,
               sr.p_model, sr.best_bid,sr.best_ask,sr.mid,sr.spread,sr.depth_at_bid,sr.tick_size,
               sr.qualifies,sr.reason_rejected,
               st.outcome, st.observed_high
        FROM scan_rows sr
        JOIN scans sc ON sc.id=sr.scan_id
        JOIN markets m ON m.id=sc.market_id
        JOIN brackets b ON b.id=sr.bracket_id
        JOIN settlements st ON st.bracket_id=b.id
        WHERE sr.mid IS NOT NULL
    """).fetchall()
    out['settled_scan_rows_with_mid'] = len(rows)

    # compute per-row scores
    scored=[]
    for r in rows:
        y = 1.0 if r['outcome']=='yes' else 0.0
        pm = r['p_model']
        mid = float(r['mid']) if r['mid'] is not None else None
        bid = float(r['best_bid']) if r['best_bid'] is not None else None
        ask = float(r['best_ask']) if r['best_ask'] is not None else None
        # lead hours: local noon reference? use scanned_at to local midnight of target
        scanned = datetime.fromisoformat(r['scanned_at'].replace('Z','+00:00'))
        tz = ZoneInfo(STATIONS[r['icao']][0])
        target = datetime.fromisoformat(r['target_date_local'] + 'T00:00:00').replace(tzinfo=tz)
        # approximate lead: hours until local end-of-day 23:59 as rough; better use local midnight next day
        target_end = target.replace(hour=23, minute=59)
        lead_h = (target_end.astimezone(timezone.utc) - scanned).total_seconds()/3600
        scored.append({
            'market_id':r['market_id'],'target_date_local':r['target_date_local'],'icao':r['icao'],'city':r['city'],
            'bracket_id':r['bracket_id'],'label':r['label'],'kind':r['kind'],'unit':r['unit'],
            'bucket':r['scan_bucket'],'scanned_at':r['scanned_at'],'lead_h':lead_h,
            'y':y,'p_model':pm,'mid':mid,'bid':bid,'ask':ask,
            'brier_model': brier(pm,y) if pm is not None else None,
            'brier_mid': brier(mid,y) if mid is not None else None,
            'logloss_model': logloss(pm,y) if pm is not None else None,
            'logloss_mid': logloss(mid,y) if mid is not None else None,
        })
    out['scored_n']=len(scored)

    # by lead bucket
    def lead_bucket(h):
        if h < 0: return 'past'
        if h <= 6: return '0-6h'
        if h <= 12: return '6-12h'
        if h <= 24: return '12-24h'
        if h <= 48: return '24-48h'
        return '>48h'
    buckets=defaultdict(list)
    for r in scored:
        b=lead_bucket(r['lead_h']); buckets[b].append(r)
    out['by_lead']={}
    for b in ['>48h','24-48h','12-24h','6-12h','0-6h','past']:
        rs=buckets.get(b,[])
        if not rs: continue
        out['by_lead'][b]={
            'n':len(rs),
            'brier_model':mean([x['brier_model'] for x in rs if x['brier_model'] is not None]),
            'brier_market_mid':mean([x['brier_mid'] for x in rs]),
            'logloss_model':mean([x['logloss_model'] for x in rs if x['logloss_model'] is not None]),
            'logloss_market_mid':mean([x['logloss_mid'] for x in rs]),
        }

    # overall
    out['overall']={
        'n':len(scored),
        'brier_model':mean([x['brier_model'] for x in scored if x['brier_model'] is not None]),
        'brier_market_mid':mean([x['brier_mid'] for x in scored]),
        'logloss_model':mean([x['logloss_model'] for x in scored if x['logloss_model'] is not None]),
        'logloss_market_mid':mean([x['logloss_mid'] for x in scored]),
    }

    # forecast bias (mu vs observed_high) for settled markets
    # get one forecast run per scan? use latest forecast run per market-scan (they're same per scan) and compare mu to observed_high
    fr = conn.execute("""
        SELECT fr.scan_id,fr.market_id,fr.mu,fr.sigma_ens,fr.sigma_final,fr.n_ecmwf,fr.n_gfs,fr.running_max,fr.fetched_at,
               sc.scanned_at,sc.scan_bucket,m.target_date_local,m.icao,m.city,m.unit
        FROM forecast_runs fr
        JOIN scans sc ON sc.id=fr.scan_id
        JOIN markets m ON m.id=fr.market_id
        JOIN settlements st ON st.bracket_id IN (SELECT id FROM brackets WHERE market_id=m.id)
        GROUP BY fr.id
    """).fetchall()
    # get observed high per market
    obs = conn.execute("""
        SELECT m.id market_id,m.icao,m.target_date_local,m.unit,MAX(s.observed_high) observed_high
        FROM markets m JOIN brackets b ON b.market_id=m.id JOIN settlements s ON s.bracket_id=b.id
        GROUP BY m.id
    """).fetchall()
    obs_map={(r['market_id']):r['observed_high'] for r in obs}
    bias_rows=[]
    for r in fr:
        oh=obs_map.get(r['market_id'])
        if oh is None: continue
        scanned = datetime.fromisoformat(r['scanned_at'].replace('Z','+00:00'))
        tz = ZoneInfo(STATIONS[r['icao']][0])
        target = datetime.fromisoformat(r['target_date_local'] + 'T00:00:00').replace(tzinfo=tz)
        target_end = target.replace(hour=23, minute=59)
        lead_h = (target_end.astimezone(timezone.utc) - scanned).total_seconds()/3600
        bias_rows.append({'market_id':r['market_id'],'date':r['target_date_local'],'icao':r['icao'],'unit':r['unit'],'lead_h':lead_h,'mu':r['mu'],'sigma_final':r['sigma_final'],'obs':oh,'err':r['mu']-oh,'abs_err':abs(r['mu']-oh)})
    out['forecast_bias_n']=len(bias_rows)
    for unit in ['F','C']:
        urs=[x for x in bias_rows if x['unit']==unit]
        if not urs: continue
        out[f'bias_{unit}']={'n':len(urs),'mean_err_mu_minus_obs':mean([x['err'] for x in urs]),'mae':mean([x['abs_err'] for x in urs]),'mean_sigma_final':mean([x['sigma_final'] for x in urs])}
    # by lead
    out['bias_by_lead']={}
    for b in ['>48h','24-48h','12-24h','6-12h','0-6h','past']:
        rs=[x for x in bias_rows if lead_bucket(x['lead_h'])==b]
        if not rs: continue
        out['bias_by_lead'][b]={'n':len(rs),'mean_err':mean([x['err'] for x in rs]),'mae':mean([x['abs_err'] for x in rs]),'mean_sigma':mean([x['sigma_final'] for x in rs])}

    # running max effect
    rm = conn.execute("""
        SELECT fr.market_id,m.icao,m.target_date_local,m.unit,fr.running_max,fr.mu,fr.sigma_final,sc.scanned_at
        FROM forecast_runs fr JOIN scans sc ON sc.id=fr.scan_id JOIN markets m ON m.id=fr.market_id
        WHERE fr.running_max IS NOT NULL
    """).fetchall()
    out['running_max_rows']=len(rm)
    same_day=[]
    for r in rm:
        oh=obs_map.get(r['market_id'])
        if oh is None: continue
        same_day.append({'icao':r['icao'],'date':r['target_date_local'],'unit':r['unit'],'running_max':r['running_max'],'mu':r['mu'],'obs':oh,'mu_above_running_max':r['mu']-r['running_max'],'obs_minus_running_max':oh-r['running_max']})
    out['same_day_running_max_n']=len(same_day)
    out['same_day_mu_above_running_max']=mean([x['mu_above_running_max'] for x in same_day]) if same_day else None
    out['same_day_obs_minus_running_max']=mean([x['obs_minus_running_max'] for x in same_day]) if same_day else None
    out['same_day_warm_after_scan_count']=sum(1 for x in same_day if x['obs_minus_running_max']>0)

    # paper orders outcomes
    po = conn.execute("""
        SELECT po.id,po.status,po.limit_price,po.shares,po.created_at,po.filled_at,po.fill_basis,
               sr.p_model,sr.best_bid,sr.best_ask,sr.mid,sc.scanned_at,sc.scan_bucket,
               m.target_date_local,m.icao,m.city,b.label,b.id bracket_id,
               st.outcome, st.observed_high
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id=po.scan_row_id
        JOIN scans sc ON sc.id=sr.scan_id
        JOIN markets m ON m.id=sc.market_id
        JOIN brackets b ON b.id=sr.bracket_id
        LEFT JOIN settlements st ON st.bracket_id=b.id
        ORDER BY po.id
    """).fetchall()
    orders=[]
    for r in po:
        y = None if r['outcome'] is None else (1.0 if r['outcome']=='yes' else 0.0)
        limit=float(r['limit_price']); shares=float(r['shares']); cost=limit*shares
        pnl = None if y is None else (shares - cost if y==1.0 else -cost)
        orders.append({'id':r['id'],'status':r['status'],'date':r['target_date_local'],'icao':r['icao'],'label':r['label'],'limit':limit,'shares':shares,'cost':cost,'p_model':r['p_model'],'mid':float(r['mid']) if r['mid'] else None,'ask':float(r['best_ask']) if r['best_ask'] else None,'y':y,'pnl':pnl,'fill_basis':r['fill_basis']})
    out['orders_n']=len(orders)
    for status in ['filled','unfilled','open']:
        os=[o for o in orders if o['status']==status]
        settled_os=[o for o in os if o['y'] is not None]
        out[f'orders_{status}']={'n':len(os),'settled':len(settled_os),'wins':sum(1 for o in settled_os if o['y']==1),'losses':sum(1 for o in settled_os if o['y']==0),'pnl':sum(o['pnl'] for o in settled_os), 'cost':sum(o['cost'] for o in settled_os)}
    # unfilled winners
    unfilled=out['orders_unfilled']
    filled=out['orders_filled']
    out['unfilled_winners_note']={'unfilled_winners':unfilled['wins'],'unfilled_losers':unfilled['losses'],'filled_wins':filled['wins'],'filled_losses':filled['losses']}

    # bracket consistency / arbitrage from scan rows on settled markets
    # for each scan, sum best_ask over all brackets (buy-yes full cover) and sum (1-best_bid) for buy-no full cover
    scan_market = conn.execute("""
        SELECT sc.id scan_id, sc.scan_bucket, sc.scanned_at, m.id market_id, m.target_date_local, m.icao
        FROM scans sc JOIN markets m ON m.id=sc.market_id
        JOIN settlements st ON st.bracket_id IN (SELECT id FROM brackets WHERE market_id=m.id)
        GROUP BY sc.id
    """).fetchall()
    arb=[]
    for sm in scan_market:
        srows = conn.execute("""SELECT sr.best_bid,sr.best_ask,sr.mid,sr.depth_at_bid,b.id bracket_id
            FROM scan_rows sr JOIN brackets b ON b.id=sr.bracket_id WHERE sr.scan_id=? ORDER BY b.id""",(sm['scan_id'],)).fetchall()
        if len(srows) != 11: continue
        if any(r['best_ask'] is None or r['best_bid'] is None for r in srows): continue
        asks=[float(r['best_ask']) for r in srows]
        bids=[float(r['best_bid']) for r in srows]
        mids=[float(r['mid']) for r in srows]
        depth_ok = all((float(r['depth_at_bid']) if r['depth_at_bid'] is not None else 0) >= 5 for r in srows)
        buy_yes_cost=sum(asks) # buy 1 yes share in every bracket => exactly one pays $1
        buy_no_cost=sum(1-b for b in bids) # buy 1 no share in every bracket => 10 pay $1
        arb.append({'date':sm['target_date_local'],'icao':sm['icao'],'bucket':sm['scan_bucket'],'buy_yes_all_cost':buy_yes_cost,'buy_yes_profit':1-buy_yes_cost,'buy_no_all_cost':buy_no_cost,'buy_no_profit':10-buy_no_cost,'sum_mids':sum(mids),'depth_ge5_all':depth_ok,'min_depth':min((float(r['depth_at_bid']) if r['depth_at_bid'] is not None else 0) for r in srows)})
    out['arb_scan_rows']=len(arb)
    out['arb_buy_yes_profitable']=sum(1 for a in arb if a['buy_yes_profit']>0)
    out['arb_buy_no_profitable']=sum(1 for a in arb if a['buy_no_profit']>0)
    out['arb_buy_yes_profitable_depth5']=sum(1 for a in arb if a['buy_yes_profit']>0 and a['depth_ge5_all'])
    out['arb_buy_no_profitable_depth5']=sum(1 for a in arb if a['buy_no_profit']>0 and a['depth_ge5_all'])
    if arb:
        out['arb_buy_yes_cost_min']=min(a['buy_yes_all_cost'] for a in arb)
        out['arb_buy_no_cost_min']=min(a['buy_no_all_cost'] for a in arb)
        out['arb_sum_mids_min']=min(a['sum_mids'] for a in arb)
        out['arb_sum_mids_max']=max(a['sum_mids'] for a in arb)
        out['arb_sum_mids_mean']=mean([a['sum_mids'] for a in arb])
        # examples
        out['arb_best_yes_examples']=sorted([a for a in arb if a['buy_yes_profit']>0], key=lambda x:-x['buy_yes_profit'])[:5]
        out['arb_best_no_examples']=sorted([a for a in arb if a['buy_no_profit']>0], key=lambda x:-x['buy_no_profit'])[:5]

    Path(__file__).with_name('local_analysis.json').write_text(json.dumps(out, indent=2, default=str))
    print(json.dumps(out, indent=2, default=str))

if __name__=='__main__':
    main()
