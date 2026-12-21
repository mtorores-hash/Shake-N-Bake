"""Small per-recording indexes; listing history never reloads every raw capture."""
from datetime import datetime,timezone
import json
from pathlib import Path
from uuid import uuid4
from storage import atomic_json

def valid_id(value):return isinstance(value,str) and len(value)==32 and all(c in '0123456789abcdef' for c in value)

def write_preview(store, ident, session):
    def compact(value):
        if isinstance(value, dict):
            return {key:compact(item) for key,item in value.items() if key not in ('samples','raw_counts')}
        if isinstance(value, list):
            return [compact(item) for item in value] if len(value)<=32 else {'count':len(value)}
        return value
    result = compact(session)
    if result.get('metadata', {}).get('orchestration'):
        orchestration = result['metadata']['orchestration']
        # Older packaging requests sometimes replaced the session metadata while
        # the native graphs of that same recording were already on disk.
        if not orchestration.get('graphs'):
            graphs = [
                {'axis': axis, 'url': f'/api/graphs/{ident}-{axis}.png'}
                for axis in ('x','y') if (store / f'{ident}-{axis}.png').is_file()
            ]
            if graphs:
                orchestration['graphs'] = graphs
    atomic_json(store / 'previews' / (ident+'.json'), result)
    return result

def sensor_status_path(store, printer_id):
    return store / 'sensor-status' / (printer_id + '.json')

def record_sensor_status(store, ident, session):
    if session.get('source') != 'pi':
        return
    metadata = session.get('metadata', {})
    captured_at = metadata.get('acquisition', {}).get('window_ended_utc')
    if not isinstance(captured_at, str):
        return
    try:
        captured_time = datetime.fromisoformat(captured_at)
    except ValueError:
        return
    if captured_time.tzinfo is None:
        return
    path = sensor_status_path(store, metadata.get('printer_id', 'k1-max'))
    if path.exists():
        previous = json.loads(path.read_text(encoding='utf-8'))
        if datetime.fromisoformat(previous['captured_at']) > captured_time:
            return
    sensors = {}
    for sensor in session['sensors']:
        port = sensor.get('mux_channel')
        if not isinstance(port, int):
            continue
        quality = sensor.get('quality', {})
        issues = [
            label for field, label in (
                ('overflows', 'FIFO overrun'), ('possible_overflows', 'Possible FIFO overrun'),
                ('gaps', 'Timing gap'), ('gpio_sequence_gaps', 'GPIO sequence gap'),
                ('clipped_samples', 'Clipping'),
            ) if quality.get(field)
        ]
        issues.extend(message for message in quality.get('errors', [])
                      if isinstance(message,str) and not message.endswith('GPIO edge(s) overlapped a FIFO drain'))
        count = len(sensor['samples'])
        status = 'No samples' if not count else 'Check data' if issues else 'OK'
        sensors[f'{port:02}'] = {'status': status, 'samples': count, 'issues': issues}
    atomic_json(path, {'recording_id': ident, 'captured_at': captured_at,
                       'rate_hz': session.get('sample_rate_hz'), 'sensors': sensors})

def write_index(store,ident,session):
    meta=session.get('metadata',{})
    profile=meta.get('printer_profile',{})
    monitor=meta.get('print_monitor',{})
    value={'id':ident,'printer_id':meta.get('printer_id','k1-max'),'printer_name':profile.get('name','K1 Max'),'session_id':session.get('session_id'),'source':session.get('source'),'monitor_id':monitor.get('monitor_id'),'print_filename':monitor.get('print_before',{}).get('filename'),'test_recipe':meta.get('test_recipe'),'created_utc':meta.get('saved_utc'),'intervention':(meta.get('conditions') or {}).get('intervention')}
    folder=store/'index';folder.mkdir(exist_ok=True)
    target=folder/(ident+'.json');staging=folder/(ident+'.'+uuid4().hex+'.tmp')
    staging.write_text(json.dumps(value,allow_nan=False),encoding='utf-8');staging.replace(target)

def list_recordings(store,printer_id=None):
    result=[]
    for file in store.glob('*.json'):
        if not valid_id(file.stem):continue
        index=store/'index'/(file.stem+'.json')
        try:
            if not index.exists():write_index(store,file.stem,json.loads(file.read_text(encoding='utf-8')))
            item=json.loads(index.read_text(encoding='utf-8'))
            if not isinstance(item,dict) or not isinstance(item.get('printer_id'),str) or item.get('id')!=file.stem:raise ValueError('Invalid recording index')
        except (ValueError,OSError,TypeError,AttributeError) as exc:
            if not printer_id:result.append({'id':file.stem,'printer_id':None,'source':'unknown','modified':file.stat().st_mtime,'bytes':file.stat().st_size,'error':'Unreadable recording/index: '+str(exc)})
            continue
        if printer_id and item['printer_id']!=printer_id:continue
        stat=file.stat();result.append({**item,'modified':stat.st_mtime,'bytes':stat.st_size})
    return sorted(result,key=lambda r:r['modified'],reverse=True)
