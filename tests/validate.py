"""Run only with the disposable 34.10 fixture in CI."""
import base64
import io
import sys
from pathlib import Path
from unittest.mock import patch
from PIL import Image

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import app

folder = Path(sys.argv[2]).resolve()
app.DATA_DIR = folder
app.DB_PATH = folder / 'test.db'
app.RECEIPT_DIR = folder / 'receipts'
app.OPTIONS_PATH = folder / 'options.json'
app.publish_sensors_async = lambda: None
app.init_db()
picture = io.BytesIO()
Image.new('RGB', (160, 300), 'white').save(picture, 'JPEG')
photo = 'data:image/jpeg;base64,' + base64.b64encode(picture.getvalue()).decode()

def fill(km, day, liters=30, **extra):
    if app.APP_VERSION=="34.11": extra.setdefault("receipt_data_url",photo)
    return app.add_fuel(dict(odometer=km, liters=liters, price_per_liter=2,
                             created_at=f'2026-03-{day:02d}T12:00:00', **extra))

if app.APP_VERSION == '34.10':
    fill(1000, 1, receipt_data_url=photo)
    fill(1500, 2)
    fill(2000, 3)
    app.start_business_trip(dict(created_at='2026-03-03T13:00:00', odometer=2000,
                                 latitude=52, longitude=5, manual_label='Test', purpose='Test'))
    assert app.summary()['fuel_estimate'] is None
    sys.exit()

assert app.APP_VERSION == '34.11'
assert app.active_business_trip()
assert (app.RECEIPT_DIR / app.summary()['fuel_history'][-1]['receipt_path']).read_bytes() == picture.getvalue()
assert 'Instellingen' in app.summary()['fuel_reason']
app.set_settings({'tank_capacity_l':'50'})

def check(liters, km):
    estimate = app.summary()['fuel_estimate']
    assert round(estimate['liters']) == liters and round(estimate['range_km']) == km, estimate
    assert round(estimate['percent']) == 2 * liters

check(50,833)
app.add_odometer(dict(odometer=2200,created_at='2026-03-04T10:00:00'))
check(38,633)
fill(2200, 4, 8, full_tank=False)
check(46,767)
fill(2500, 5, 22)
check(50,833)
assert app.full_tank_cycles(app.rows_events())[-1]['liters'] == 30
fill(2600, 6, 30)
assert app.summary()['fuel_outlier']
check(50,833)
original_audit = app.audit
def fail_after_photo(action, *args, **kwargs):
    if action == 'receipt':
        raise ValueError('test')
    return original_audit(action, *args, **kwargs)

with patch.object(app, 'audit', side_effect=fail_after_photo):
    try:
        fill(2700, 7, receipt_data_url=photo)
    except ValueError as error:
        assert str(error)=='test'
    else:
        raise AssertionError('Expected rollback')
assert len(list(app.RECEIPT_DIR.iterdir())) == 4
first = fill(2700, 7, submission='a'*32, receipt_data_url=photo)
assert fill(2700, 7, submission='a'*32, receipt_data_url=photo)['id']==first['id']
assert len(list(app.RECEIPT_DIR.iterdir())) == 5
assert len(app.summary()['fuel_history']) == 7
assert app.active_business_trip()
print('PASS upgrade, range, partial fills, outlier, rollback and retry', flush=True)
def validation():
    return app.business_report_validation(app.business_report('month','2026','2'))

def decision(items, action):
    with app.db() as con:
        app.report_validation.decide(validation(), dict(keys={i['key']:i['revision'] for i in items},
            decision=action,reason='Testcontrole'), con, app.iso_local())

with app.db() as con:
    ids=[]
    for day in range(1,5):
        dt=f'2026-02-0{day}T08:00:00'
        tid=con.execute("INSERT INTO business_trips(started_at,ended_at,status,trip_type,purpose) VALUES(?,?,'completed','business',?)",
            (dt,dt.replace('08:', '09:'),'Testafspraak' if day!=3 else '')).lastrowid
        ids.append(tid)
        for n in range(2):
            con.execute("""INSERT INTO trip_stops(trip_id,sequence_no,created_at,odometer,manual_label,segment_trip_type)
                VALUES(?,?,?,?,?,'business')""",(tid,n,dt.replace('08:', '09:') if n else dt,day*100+(10 if n and day>2 else 0),
                ['Testweg 1, 1234 AB Teststad','Proeflaan 2, 1234 CD Teststad'][n]))
    con.commit()
v=validation()
assert v['summary']['trip_count']==4 and v['summary']['clean_trips']==1,v
group=[i for i in v['issues'] if i['code']=='zero_distance_different_addresses']
assert len(group)==2
decision(group,'resolved')
app.init_db()
assert len(validation()['reviewed'])==2
decision(validation()['reviewed'],'open')
decision([validation()['issues'][0]],'dismissed')
app.edit_business_trip(ids[0],dict(purpose='Testbezoek'))
assert not validation()['reviewed']
app.edit_business_trip(ids[3],dict(trip_type='private'))
assert validation()['summary']['trip_count']==3
app.edit_business_trip(ids[3],dict(trip_type='business'))
assert validation()['summary']['business_km']==20
v=app.business_report_validation(app.business_report('month','2026','3'))
assert v['issues'][0]['code']=='active'
try:
    app.checked_business_report('month','2026','3',True)
except app.ReportValidationError as e:
    assert e.status_code==422
else:
    raise AssertionError('active trip accepted')
try:
    with app.db() as con:
        app.report_validation.decide(v,dict(decision='resolved',keys={v['issues'][0]['key']:0},reason='test'),con,app.iso_local())
except ValueError:
    pass
else:
    raise AssertionError('error dismissed')
assert b'/ImLogo' in app.business_pdf('month','2026','2')[0]
assert b'3410' in app.SERVICE_WORKER and b'34.11' in app.SERVICE_WORKER
print('PASS grouping, history, reopening, classification, active trip, PDF',flush=True)
from datetime import datetime
import hashlib
from unittest.mock import MagicMock
import daily
for bad in ('','data:image/jpeg;base64,YQ=='):
    try:
        fill(3200,8,receipt_data_url=bad)
    except ValueError:
        pass
    else:
        raise AssertionError('Geen leesbare bon')
assert len(app.summary()['fuel_history'])==7

def at(day,hour=23,minute=59):
    return datetime(2026,2,day,hour,minute,tzinfo=app.tz())

cfg=dict(app.backup_config(),oauth='test',daily_folder='testfolder')
assert cfg['daily']
stored={}
def capture(service,folder,day,files):
    assert files['pdf'].startswith(b'%PDF-') and b'Testweg' in files['pdf']
    assert b'Testweg' in files['csv']
    stored[day]=files

with patch.object(app,'backup_config',return_value=cfg), patch.object(app,'drive_service',return_value=object()), patch.object(daily,'upload',side_effect=capture) as send:
    daily.run(app,at(1,23,58))
    assert not stored
    daily.run(app,at(1))
    daily.run(app,at(1))
    assert send.call_count==1
    send.side_effect=OSError()
    daily.run(app,at(2))
    assert app.assistant_state_get('daily_archive')['error']
    send.side_effect=capture
    daily.run(app,at(5,1))
    daily.run(app,at(5))
    assert len(stored)==4 and send.call_count==5
    assert not app.assistant_state_get('daily_archive')['error']
    cfg['daily']=False
    daily.run(app,at(6))
    assert send.call_count==5
drive=MagicMock()
api=drive.files.return_value
api.list.return_value.execute.return_value={'files':[]}
files=stored['2026-02-01']
checks=[hashlib.md5(raw,usedforsecurity=False).hexdigest() for raw in files.values()]
api.create.return_value.execute.side_effect=[{'md5Checksum':c} for c in checks]
daily.upload(drive,'testfolder','2026-02-01',files,lambda stream,**kw:stream)
assert api.create.call_count==2
api.list.return_value.execute.side_effect=[{'files':[{'id':'test','md5Checksum':c}]} for c in checks]
daily.upload(drive,'testfolder','2026-02-01',files,lambda stream,**kw:stream)
assert api.create.call_count==2 and api.update.call_count==0
print('PASS mandatory image, daily CSV/PDF, no trips, retry, deduplication',flush=True)


assert app.summary()['oil_insight']['last_ok_date'] is None
with app.db() as con:
    for day,km,status in [('2025-01-10',2000,'normal'),('2025-01-11',2100,'below_min')]:
        app.oil_history.add_check(con,dict(checked_on=day,odometer=km,level_status=status),app.iso_local())
    con.commit()
oil=app.summary()['oil_insight']
assert oil['last_ok_date']=='2025-01-10' and oil['since_ok_km']==700 and oil['warning_status']=='below_min'
with app.db() as con:
    con.execute('DELETE FROM oil_level_checks WHERE level_status=\'below_min\'')
    con.commit()
print('PASS last normal check and later warning',flush=True)

class LocalHandler(app.Handler):
    def _is_ingress(self):
        return True

with app.ThreadingHTTPServer(('127.0.0.1', 8971), LocalHandler) as server:
    server.serve_forever()
