"""Readable, per-day trip archives. Independent of encrypted disaster recovery."""
import csv
import hashlib
import io
import re
import textwrap
from datetime import timedelta
import pdf_report


def reports(day, trips):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, delimiter=';')
    writer.writerow(['rit_id','ritsoort','doel','klant','stop','datum_tijd','teller_km',
                     'afstand_km','adres','segment','notitie','ritnotitie','omweg_km','route'])
    pages = []
    def line(value, bold=False):
        for part in textwrap.wrap(value, width=78) or ['']:
            if not pages or pages[-1].y < 54:
                p = pdf_report._SimplePdfPage('Rit & Tank  /  Dagarchief ' + day)
                p.y = 765
                p.text('Rittenadministratie   /   pagina '+str(len(pages)+1),36,30,9)
                pages.append(p)
            page = pages[-1]
            page.text(part,36,page.y,10,bold=bold)
            page.y -= 16
    def cell(value):
        return "'"+value if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@')) else value
    for t, stops in trips:
        kind = {'business':'Zakelijk','private':'Privé','mixed':'Gemengd'}.get(t.get('trip_type'),'Onbekend')
        line(f"Rit {t['id']}  /  {kind}  /  {t.get('purpose') or '-'}  /  {t.get('client') or '-'}",True)
        prev = None
        for s in stops:
            km = round(s['odometer']-prev,1) if prev is not None else 0
            prev = s['odometer']
            address = s['address']
            writer.writerow(map(cell,[t['id'],kind,t.get('purpose'),t.get('client'),s['sequence_no'],
                s['created_at'],prev,km,address,s.get('segment_trip_type'),s.get('note'),
                t.get('note'),t.get('private_detour_km'),t.get('deviating_route')]))
            line(f"{s['created_at'][:16].replace('T',' ')}   /   {prev:g} km   /   {km:g} km   /   {address}")
            if s.get('note'):
                line(s['note'])
        if t.get('note'):
            line(t['note'])
        pages[-1].y -= 12
    return {'csv':stream.getvalue().encode('utf-8-sig'),'pdf':pdf_report._build_pdf(pages)}


def upload(service, folder, day, files, media_factory=None):
    if media_factory is None:
        from googleapiclient.http import MediaIoBaseUpload as media_factory
    if not re.fullmatch('[a-zA-Z0-9_-]+',folder):
        raise ValueError('Ongeldige map')
    api = service.files()
    for ext, raw in files.items():
        name = f'Rittenadministratie-{day}.{ext}'
        tag = 'daily_'+day+'_'+ext
        query = (f"'{folder}' in parents and trashed=false and "
                 f"appProperties has {{ key='rit_tank_kind' and value='{tag}' }}")
        matches = api.list(q=query,fields='files(id,md5Checksum),nextPageToken',pageSize=2).execute()
        existing = matches.get('files',[])
        if len(existing)>1 or matches.get('nextPageToken'):
            raise ValueError('Meerdere dagbestanden')
        checksum = hashlib.md5(raw,usedforsecurity=False).hexdigest()
        if existing and existing[0].get('md5Checksum')==checksum:
            continue
        media = media_factory(io.BytesIO(raw),mimetype='application/pdf' if ext=='pdf' else 'text/csv')
        if existing:
            result = api.update(fileId=existing[0]['id'],media_body=media,fields='id,md5Checksum').execute()
        else:
            result = api.create(body={'name':name,'parents':[folder],'appProperties':{'rit_tank_kind':tag}},
                                media_body=media,fields='id,md5Checksum').execute()
        if result.get('md5Checksum')!=checksum:
            raise ValueError('Bestandscontrole mislukt')


def inventory(service, folder):
    tags = set()
    token = None
    while True:
        page = service.files().list(q=f"'{folder}' in parents and trashed=false",
            fields='nextPageToken,files(appProperties)',pageSize=1000,pageToken=token).execute()
        for item in page.get('files', []):
            tags.add(item.get('appProperties', {}).get('rit_tank_kind'))
        token = page.get('nextPageToken')
        if not token:
            return tags


def run(app, now, mode='auto'):
    cfg = app.backup_config()
    folder = cfg['daily_folder']
    if mode not in ('today','missing','auto'):
        raise ValueError('Onbekende actie')
    if not cfg['daily'] or not cfg['oauth'] or not re.fullmatch('[a-zA-Z0-9_-]+',folder):
        return 'Controleer de instellingen van het dagarchief.'
    state = app.assistant_state_get('daily_archive',{}) or {}
    if state.get('folder')!=folder:
        state = {'folder':folder,'start':now.date().isoformat(),'sent':{}}
        app.assistant_state_set('daily_archive',state)
    cutoff = now.date() if (now.hour,now.minute)>=(23,59) else now.date()-timedelta(days=1)
    start = state['start']
    if mode=='today':
        start, cutoff = now.date().isoformat(), now.date()
    elif mode=='missing':
        start, cutoff = '', now.date()-timedelta(days=1)
    by_day = {}
    deps = app._report_dependencies()
    for t, stops in app.business_trips_raw():
        if not stops or t['status']!='completed':
            continue
        day = app.parse_dt(t['ended_at'] or stops[-1]['created_at']).astimezone(now.tzinfo).date().isoformat()
        if not start<=day<=cutoff.isoformat():
            continue
        by_day.setdefault(day,[]).append((t,stops))
    service = None
    count = 0
    try:
        if mode=='missing' and by_day:
            service = app.drive_service(dict(cfg,enabled=True,folder_id=folder))
            tags = inventory(service,folder)
        for day, trips in sorted(by_day.items()):
            fingerprint = hashlib.sha256(repr(trips).encode()).hexdigest()
            if mode=='auto' and state['sent'].get(day)==fingerprint:
                continue
            needed = ['csv','pdf']
            if mode=='missing':
                needed = [ext for ext in needed if f'daily_{day}_{ext}' not in tags]
                if not needed:
                    continue
            for _, stops in trips:
                for s in stops:
                    s['address'] = pdf_report.report_stop_address(s,dependencies=deps)
            files = reports(day,trips)
            if service is None:
                service = app.drive_service(dict(cfg,enabled=True,folder_id=folder))
            upload(service,folder,day,{ext:files[ext] for ext in needed})
            if len(needed)==2:
                state['sent'][day]=fingerprint
            state['last']=day
            state['last_ok_at']=app.now_local().isoformat()
            count += 1
            app.assistant_state_set('daily_archive',state)
    except Exception:
        state['error']=True
        state['failed_mode']=mode
        app.assistant_state_set('daily_archive',state)
        return f'Opslaan mislukt na {count} dag(en). Controleer de map en Google-toegang en probeer opnieuw.'
    if state.get('error') and state.get('failed_mode','auto')==mode:
        state['error']=False
        app.assistant_state_set('daily_archive',state)
    if mode=='today':
        return 'CSV en PDF van vandaag staan in Drive.' if count else 'Vandaag nog geen afgeronde ritten.'
    return f'Dagen aangevuld: {count}.' if count else 'Geen ontbrekende dagbestanden.'
