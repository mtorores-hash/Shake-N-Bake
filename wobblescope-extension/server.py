"""Local companion to the pinned Wobblescope fork. No commands run at startup."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import hashlib
import math
import re
from ipaddress import ip_address, ip_network
from pathlib import Path
import threading
import time
import uuid
import os
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.request import Request, urlopen
from urllib.parse import urlparse,parse_qs,quote
from urllib.error import HTTPError
import analysis
import artifacts
from frame_motion import frame_motion
from fixed_mounts import axis_map
from sweep_timing import PiSweepEvents, capture_coverage, sweep_markers
from toolhead import Recorder
import printer_setup
from print_monitor import PrintMonitor
from printer_profiles import Profiles
import recording_catalog
from storage import atomic_json
import comparison
import qualification
import numpy as np

ROOT=Path(__file__).resolve().parent
STORE=Path(os.environ.get('SNB_DATA_DIR',str(ROOT/'sessions'))).expanduser().resolve()
LOCK=threading.Lock()
JOB={'state':'idle'}
RECIPES={'TEST_RESONANCES_GRAPHS','SNB_FRAME_X','SNB_FRAME_Y','SNB_FRAME_XY'}
NATIVE_Y_SWEEP='NATIVE_Y_5_100'
KLIPPER_SWEEP='KLIPPER_SWEEP'
PROFILES=Profiles(STORE)

def capture_profile(payload):
    profile=PROFILES.get(payload.get('printer_id','k1-max'))
    if payload.get('printer_url'):profile['moonraker_url']=payload['printer_url']
    if payload.get('pi_url'):profile['pi_url']=payload['pi_url']
    return profile

def remote(base,path,body=None,timeout=8):
    parsed=urlparse(base)
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Use an HTTP(S) service URL without credentials')
    data=None if body is None else json.dumps(body).encode()
    req=Request(base.rstrip('/')+path,data=data,headers={'Content-Type':'application/json'})
    with urlopen(req,timeout=timeout) as r:
        if r.headers.get('Content-Encoding')=='gzip':
            with gzip.GzipFile(fileobj=r) as stream:return json.load(stream)
        return json.load(r)

def capture_from_pi(base,request,timeout=0):
    # Capture time excludes Pi timestamp reconstruction, durable JSON and delivery.
    # Keep a full-sized Pi4 record recoverable without repeating its excitation.
    timeout=max(timeout,float(request.get('duration_s',0))+180)
    deadline=time.monotonic()+timeout+15
    try:return remote(base,'/capture',request,timeout)
    except HTTPError as exc:
        if 400<=exc.code<500 and exc.code!=408:raise
        original=exc
    except (OSError,ValueError) as exc:original=exc
    ident=quote(request['capture_id'],safe='')
    while time.monotonic()<deadline:
        try:
            state=remote(base,'/captures/'+ident+'/status')
            if state.get('state')=='complete':
                result=remote(base,'/captures/'+ident,timeout=45)
                result.setdefault('metadata',{})['capture_delivery']={'recovered_by_capture_id':True,'initial_error':str(original),'motion_retried':False}
                return result
            if state.get('state') in ('unknown','failed','interrupted'):raise ValueError('Pi capture recovery: '+str(state))
        except HTTPError as exc:
            if exc.code in (400,403,404):raise ValueError('The Pi did not provide a recoverable capture') from original
        except OSError:pass
        time.sleep(.5)
    raise ValueError('Pi capture delivery failed; retain the Pi spool and recover capture '+request['capture_id']) from original

def monitoring_remote(base,path,body=None,timeout=8):
    return capture_from_pi(base,body,timeout) if path=='/capture' else remote(base,path,body,timeout)

def saved_session(ident):
    if not isinstance(ident,str) or len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('Select a saved recording')
    return json.loads((STORE/(ident+'.json')).read_text(encoding='utf-8'))

def printer_info(base):
    info=remote(base,'/printer/info')['result']
    selected=['print_stats','toolhead','configfile','virtual_sdcard']
    telemetry_error=None
    try:
        available=remote(base,'/printer/objects/list')['result']['objects']
        selected.extend(name for name in available if name in ('extruder','heater_bed','fan','input_shaper') or name.startswith(('temperature_sensor ','temperature_fan ','heater_fan ','fan_generic ','output_pin fan')))
    except Exception as exc:telemetry_error=str(exc)
    snapshot=remote(base,'/printer/objects/query?'+'&'.join(quote(name,safe='') for name in selected))['result']
    obj=snapshot['status']
    macros=sorted(k[12:] for k in obj.get('configfile',{}).get('config',{}) if k.startswith('gcode_macro '))
    config=obj.get('configfile',{}).get('config',{})
    definitions={name:config.get('gcode_macro '+name,{}) for name in RECIPES if name in macros}
    return {'info':info,'print_stats':obj.get('print_stats',{}),'toolhead':obj.get('toolhead',{}),'virtual_sdcard':obj.get('virtual_sdcard',{}),'macros':macros,'macro_definitions':definitions,'configuration':{k:v for k,v in config.items() if k.startswith(('adxl345','input_shaper','resonance_tester','printer'))},'environment':{name:value for name,value in obj.items() if name not in ('print_stats','toolhead','configfile','virtual_sdcard')},'telemetry_eventtime':snapshot.get('eventtime'),'telemetry_error':telemetry_error}

def make_klipper_sweep(before, payload, capture_id):
    axes = payload.get('axes', 'XY')
    start, end = payload.get('start_hz'), payload.get('end_hz')
    if axes not in ('X', 'Y', 'XY') or type(start) is not int or type(end) is not int or not 5 <= start < end <= 150:
        raise ValueError('Select X, Y or both and enter increasing frequencies from 5 to 150 Hz')
    settings = before['configuration'].get('resonance_tester', {})
    speed = float(settings.get('hz_per_sec', 1))
    points = sum(bool(line.strip()) for line in str(settings.get('probe_points', '')).splitlines())
    if not 0 < speed <= 2 or not points:
        raise ValueError('Could not read the configured Klipper sweep rate and probe points')
    # Maxine's last native sweep spent 69 s on X and 84 s on Y between
    # the final frequency response and completion of the corresponding test.
    duration = math.ceil(len(axes) * (points * (end-start)/speed + 100) + 25)
    names = {axis.lower(): f'snb_{axis.lower()}_{capture_id}' for axis in axes}
    motion = []
    for axis, name in names.items():
        motion.extend((
            f'RESPOND TYPE=command MSG="SNB_SWEEP_{capture_id} {axis} START"',
            f'TEST_RESONANCES AXIS={axis.upper()} FREQ_START={start} FREQ_END={end} OUTPUT=resonances NAME={name}',
            'M400',
            f'RESPOND TYPE=command MSG="SNB_SWEEP_{capture_id} {axis} END"',
        ))
    return '\n'.join(motion), names, duration, speed

GRAPH_DIRECTORY='/usr/data/printer_data/config/Helper-Script/improved-shapers'

def collect_graphs(base,ident,started,names=None):
    artifacts=[]
    export_csv=False
    folder=STORE/ident
    if names:
        try:
            root=base.rstrip('/')+'/server/files/config/Helper-Script/improved-shapers/scripts/'
            with urlopen(root+'shaper_calibrate.py',timeout=5) as response:
                normalizer=response.read(100_000).decode()
            export_csv=('psd /= self.freq_bins + .1' in normalizer
                        and 'psd[self.freq_bins < MIN_FREQ] = 0.' in normalizer
                        and bool(re.search(r'^MIN_FREQ\s*=\s*5(?:\.0*)?\s*$',normalizer,re.MULTILINE)))
        except (OSError,ValueError):
            pass
    for axis in ('x','y') if names is None else names:
        name = f'resonances_{axis}' if names is None else names[axis]
        path=f'/server/files/config/Helper-Script/improved-shapers/{name}.png'
        try:
            if names is not None:
                csv_flag=f' -c {GRAPH_DIRECTORY}/{name}.csv' if export_csv else ''
                command = f'RUN_SHELL_COMMAND CMD=resonance_graph PARAMS="/tmp/resonances_{axis}_{name}.csv -w 10 -l 4.6 -o {GRAPH_DIRECTORY}/{name}.png{csv_flag}"'
                remote(base,'/printer/gcode/script',{'script':command},90)
            with urlopen(base.rstrip('/')+path,timeout=15) as response:
                modified = response.headers.get('Last-Modified')
                data=response.read(10_000_001)
            if names is None and (not modified or parsedate_to_datetime(modified).timestamp() < int(started)):
                raise ValueError('No newly generated Klipper graph verified for this sweep')
            if len(data)>10_000_000 or not data.startswith(b'\x89PNG\r\n\x1a\n'):raise ValueError('Expected PNG under10MB')
            name=f'{ident}-{axis}.png';(STORE/name).write_bytes(data)
            artifacts.append({'axis':axis,'url':'/api/graphs/'+name,'sha256':hashlib.sha256(data).hexdigest(),'source_path':path,'last_modified':modified})
        except Exception as exc:artifacts.append({'axis':axis,'error':str(exc),'source_path':path})
        else:
            if export_csv:
                try:
                    with urlopen(base.rstrip('/')+path[:-4]+'.csv',timeout=8) as response:
                        numeric=response.read(1_000_001)
                    if len(numeric)>1_000_000 or not numeric.startswith(b'freq,psd_x,psd_y,psd_z,psd_xyz'):
                        raise ValueError('Unexpected Klipper calibration CSV')
                    folder.mkdir(exist_ok=True)
                    (folder/f'klipper-calibration-{axis}.csv').write_bytes(numeric)
                except (OSError,ValueError) as exc:
                    artifacts[-1]['rms_error']=str(exc)
                else:
                    # Some Klipper installs send the native result JSON to the
                    # console. Only use a recommendation tied to this run's CSV.
                    try:
                        rows=remote(base,'/server/gcode_store?count=32',timeout=3)['result']['gcode_store']
                        for row in reversed(rows):
                            message=row.get('message','').strip().removeprefix('//').strip()
                            if row.get('type')!='response' or not message.startswith('{'):
                                continue
                            native=json.loads(message)
                            if (native.get('logfile') == '/tmp/resonances_'+axis+'_'+path.split('/')[-1][:-4]+'.csv'
                                    and isinstance(native.get('best'),str)):
                                artifacts[-1]['recommended_shaper']=native['best']
                                break
                    except (OSError,ValueError,TypeError,KeyError):
                        pass
    return artifacts

def archive(session, live=False):
    STORE.mkdir(parents=True,exist_ok=True)
    ident=uuid.uuid4().hex
    session.setdefault('metadata',{}).setdefault('saved_utc',datetime.now(timezone.utc).isoformat())
    # Retain the response before analytical checks: failed channels are evidence too.
    atomic_json(STORE/(ident+'.json'),session)
    try:
        artifacts.apply_layout(session)
        if live and session.get('source') == 'pi':
            profile = session['metadata'].get('printer_profile', {})
            artifacts.apply_fixed_mount_axes(session, axis_map(profile))
        analysis.validate(session)
    except Exception as exc:session.setdefault('metadata',{})['analysis_validation_error']=str(exc)
    atomic_json(STORE/(ident+'.json'),session)
    recording_catalog.write_index(STORE,ident,session)
    recording_catalog.record_sensor_status(STORE,ident,session)
    recording_catalog.write_preview(STORE,ident,session)
    return ident


def watch_graph_sweeps(printer, stop, markers, since=None):
    """Retain the installed helper's X/Y motion markers as the console rolls over."""
    if since is None:
        since = time.time() - 3
    while True:
        finished = stop.is_set()
        try:
            entries = remote(printer, '/server/gcode_store?count=24', timeout=3)['result']['gcode_store']
            sweep_markers(entries, markers, since)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if finished:
            return
        stop.wait(1)


def save_frame_shaper_spectra(folder, session, markers, pi_timed=False):
    acquisition = session.get('metadata', {}).get('acquisition', {})
    requested = acquisition.get('requested_window_s')
    started = acquisition.get('window_started_utc')
    result = {}
    rms_axes = {}
    motion_axes = {}
    if not requested or not started:
        return set()
    bounds = [(sensor['samples'][0][0],sensor['samples'][-1][0])
              for sensor in session['sensors'] if sensor.get('samples')]
    if not bounds:
        return set()
    captured_start = max(requested[0], *(a for a, _ in bounds))
    captured_end = min(requested[1], *(b for _, b in bounds))
    offset = 0 if pi_timed else requested[0] - datetime.fromisoformat(started).timestamp()
    for axis in ('x', 'y'):
        start, end = markers.get(axis + '_start'), markers.get(axis + '_end')
        if start is None or end is None or not captured_start <= start + offset < end + offset <= captured_end:
            continue
        frequency_marks = sorted((int(hz), stamp + offset) for hz, stamp in markers.get(axis + '_frequencies', {}).items())
        low, high = start + offset, end + offset
        if len(frequency_marks)>1:
            # Exclude Klipper's long quiet CSV-processing tail from the PSD.
            first, last = frequency_marks[0][1], frequency_marks[-1][1]
            last_step = last - frequency_marks[-2][1]
            low, high = max(low,first), min(high,last+max(.1,last_step))
        if high - low < .25:
            continue
        spectra = {}
        rms_series = []
        for sensor in session['sensors']:
            if any(sensor.get('quality', {}).get(key) for key in ('gaps', 'overflows', 'possible_overflows', 'clipped_samples')):
                continue
            rows = [row for row in sensor['samples'] if low <= row[0] <= high]
            if len(rows) < 32:
                continue
            data = analysis.spectrum({**sensor, 'samples': rows}, 3)
            if not data.get('warning') and data.get('psd'):
                spectra[sensor['id']] = data
            if frequency_marks:
                samples = np.asarray(rows)
                bins = []
                for index, (frequency, tick) in enumerate(frequency_marks):
                    if index + 1 < len(frequency_marks) and frequency_marks[index + 1][0] == frequency + 1:
                        next_tick = frequency_marks[index + 1][1]
                        a, b = np.searchsorted(samples[:, 0], (tick + 0.2 * (next_tick-tick), tick + 0.8 * (next_tick-tick)))
                    else:
                        a = b = 0
                    value = float(np.sqrt(np.var(samples[a:b, 1:], axis=0).sum())) if b-a >= 32 else None
                    bins.append({'freq': frequency, 'rms': value})
                if any(row['rms'] is not None for row in bins):
                    rms_series.append({'sensor': sensor['id'], 'bins': bins, 'timedAmplitudeUsable': True})
        if spectra:
            result[axis] = {'window_s': [low, high], 'spectra': spectra,
                            'basis': 'Klipper responses timed on the Pi' if pi_timed else 'Klipper console timing'}
        if rms_series:
            rms_axes[axis] = {'bandHz': [frequency_marks[0][0], frequency_marks[-1][0]], 'response': rms_series}
        first_sweep = min(markers.get(key, start) for key in ('x_start', 'y_start')) + offset
        motion = frame_motion(session, low, high, first_sweep, frequency_marks)
        if motion:
            motion_axes[axis] = motion
    if result:
        atomic_json(folder / 'frame-shaper-spectra.json', result)
    if rms_axes:
        atomic_json(folder / 'sweep-response.json', {'axisResponses': rms_axes,
            'timingNote': 'RMS bins use acceleration between consecutive Klipper frequency markers. Missing console markers leave empty bins.'})
    if motion_axes:
        atomic_json(folder / 'frame-motion.json', motion_axes)
    return {axis for axis,data in result.items() if len(data['spectra'])==len(session['sensors'])}

def run_capture(payload):
    global JOB
    capture_id=uuid.uuid4().hex
    recorder=None;toolhead_result=None;toolhead_csv=None
    try:
        duration=float(payload.get('duration_s',30))
        profile=capture_profile(payload)
        JOB.update(printer_id=profile['id'],capture_id=capture_id)
        if not 1<=duration<=600:raise ValueError('Capture duration must be1–600 seconds')
        pi=payload.get('pi_url','http://127.0.0.1:8765')
        pstatus=remote(pi,'/status')
        if pstatus.get('state')!='idle':raise ValueError('Pi is busy')
        macro=payload.get('macro')
        standard = macro==KLIPPER_SWEEP
        graph_names = None
        capture_options={}
        if pstatus.get('source')=='pi' and pstatus.get('boundary_gc') and 400 in pstatus.get('supported_sample_rates_hz', []):
            capture_options={'sample_rate_hz':400,'defer_gc':True}
        graph_markers={}
        graph_start = None
        timing_error = None
        native_y=macro==NATIVE_Y_SWEEP
        printer=payload.get('printer_url','http://127.0.0.1:7125')
        before=None
        if not macro and payload.get('printer_url'):
            try:before=printer_info(printer)
            except Exception as exc:before={'telemetry_error':str(exc)}
        if macro:
            if macro not in RECIPES and not native_y and not standard:raise ValueError('Select an installed test recipe')
            if pstatus.get('source')!='pi':raise ValueError('Printer motion cannot be paired with synthetic acquisition')
            before=printer_info(printer)
            if before['info'].get('state')!='ready' or before['print_stats'].get('state') not in ('standby','complete','cancelled','error'):
                raise ValueError('Printer must be ready and not printing or paused')
            if standard:
                if urlparse(pi).hostname not in ('127.0.0.1','localhost','::1'):
                    raise ValueError('The workspace and frame acquisition must use the same Pi')
                commands=remote(printer,'/printer/gcode/help')['result']
                if not all(name in commands for name in ('TEST_RESONANCES','RUN_SHELL_COMMAND','RESPOND')) or 'TEST_RESONANCES_GRAPHS' not in before['macros']:
                    raise ValueError('The printer needs Klipper resonance testing and the shaper graph helper')
                script,graph_names,duration,speed=make_klipper_sweep(before,payload,capture_id)
            elif native_y:
                if duration<200:raise ValueError('Allow at least 200 seconds for the sweep and toolhead file generation')
                if before['toolhead'].get('homed_axes')!='xyz':raise ValueError('Home the printer before running the 5–100 Hz sweep')
                if 'TEST_RESONANCES' not in remote(printer,'/printer/gcode/help')['result']:
                    raise ValueError('The printer does not expose TEST_RESONANCES')
            elif macro not in before['macros']:raise ValueError('Selected macro is not installed')
            if macro.startswith('SNB_'):
                for name,expected in printer_setup.GCODE.items():
                    definition=before.get('macro_definitions',{}).get(name,{}).get('gcode','')
                    if tuple(line.strip() for line in definition.splitlines() if line.strip())!=expected:
                        raise ValueError('Test macro definitions changed or are incomplete. Reconnect and review printer setup.')
                STORE.mkdir(parents=True,exist_ok=True);toolhead_csv=STORE/(capture_id+'.toolhead.csv')
                chips=[name for name in before.get('configuration',{}) if name.startswith('adxl345')]
                if len(chips)!=1:raise ValueError('This setup requires one configured toolhead ADXL345')
                JOB.update(message='Connecting toolhead accelerometer')
                recorder=Recorder(printer,toolhead_csv,chips[0]).start()
        if duration>min(600,pstatus.get('max_duration_s',60)):
            raise ValueError('The sweep exceeds the Pi’s capture limit. Choose a narrower frequency range or one axis.')
        if standard and before['toolhead'].get('homed_axes') != 'xyz':
            JOB.update(state='homing', message='Homing XYZ before recording')
            remote(printer, '/printer/gcode/script', {'script':'G28\nM400'}, 120)
            before = printer_info(printer)
            if (before['info'].get('state')!='ready'
                    or before['toolhead'].get('homed_axes')!='xyz'
                    or before['print_stats'].get('state') not in ('standby','complete','cancelled','error')):
                raise ValueError('XYZ homing did not finish with the printer ready and idle. Sweep not started.')
        JOB.update(state='arming',capture_id=capture_id)
        with ThreadPoolExecutor(max_workers=1) as pool:
            if not standard:
                script='\n'.join(printer_setup.GCODE[macro]) if macro in printer_setup.GCODE else before.get('macro_definitions',{}).get(macro,{}).get('gcode',macro) if before else 'record_sensors_only'
            if native_y:
                script=('TEST_RESONANCES AXIS=Y POINT=150,150,10 FREQ_START=5 FREQ_END=100 '
                        f'HZ_PER_SEC=1 INPUT_SHAPING=0 OUTPUT=raw_data,resonances NAME=snb_ui_y_{capture_id}\nM400')
            recipe={'macro':'Y sweep · 5–100 Hz' if native_y else macro,'id':macro or 'record_sensors_only',
                    'duration_s':duration,'command_sha256':hashlib.sha256(script.encode()).hexdigest()}
            if native_y:recipe.update(axis='Y',start_hz=5,end_hz=100,hz_per_sec=1,point_mm=[150,150,10],command=script)
            if standard:
                recipe.update(macro='Klipper '+payload.get('axes','XY')+' sweep',
                              axis=payload.get('axes','XY'),start_hz=payload['start_hz'],
                              end_hz=payload['end_hz'],hz_per_sec=speed,command=script)
            requested_at=time.monotonic()
            future=pool.submit(capture_from_pi,pi,{'duration_s':duration,'capture_id':capture_id,'metadata':{'test_recipe':recipe,'printer_before':before,'conditions':payload.get('conditions',{})},**capture_options},duration+30)
            command_error=None;completed=None;coverage=False
            if macro:
                # A failed arm/status check must not discard a completed Pi recording.
                try:
                    deadline=time.monotonic()+15
                    while True:
                        if future.done():future.result();raise ValueError('Capture ended before it could be armed')
                        try:status=remote(pi,'/status')
                        except OSError:status={}
                        if status.get('armed') and status.get('capture_id')==capture_id:break
                        if time.monotonic()>deadline:raise ValueError('Pi did not confirm this capture armed; no printer command sent')
                        time.sleep(.1)
                    JOB.update(state='capturing',message='Pi armed; checking live toolhead and printer')
                    # Both dependencies may change while the Pi initializes.
                    current=printer_info(printer)
                    if current['info'].get('state')!='ready' or current['print_stats'].get('state') not in ('standby','complete','cancelled','error'):raise ValueError('Printer became busy before the test; no command sent')
                    if native_y and current['toolhead'].get('homed_axes')!='xyz':
                        raise ValueError('Printer lost its homed position while acquisition armed; no command sent')
                    if standard and current['toolhead'].get('homed_axes')!='xyz':
                        raise ValueError('Home the printer before running a Klipper sweep')
                    if macro.startswith('SNB_'):
                        for name,expected in printer_setup.GCODE.items():
                            definition=current.get('macro_definitions',{}).get(name,{}).get('gcode','')
                            if tuple(line.strip() for line in definition.splitlines() if line.strip())!=expected:raise ValueError('Test macros changed while acquisition armed; no command sent')
                    status=remote(pi,'/status')
                    if not status.get('armed') or status.get('capture_id')!=capture_id or future.done():raise ValueError('Pi recording is no longer armed; no printer command sent')
                    if standard:
                        armed_at=status.get('armed_monotonic_s')
                        if type(armed_at) not in (int,float) or not requested_at-.1 <= armed_at <= time.monotonic()+.1:
                            raise ValueError('The acquisition clock did not match the workspace clock; sweep not started')
                    if recorder:recorder.check_ready()
                    if standard:
                        time.sleep(.35)
                    JOB.update(message='Recording; frequency sweep running')
                    # Exactly one motion submission; never retry an uncertain response.
                    graph_stop = threading.Event()
                    graph_watch = None
                    frame_events = None
                    if standard:
                        try:
                            frame_events = PiSweepEvents(printer,capture_id,graph_markers,next(reversed(graph_names)))
                        except (OSError, ValueError) as exc:
                            timing_error = str(exc)
                    elif macro == 'TEST_RESONANCES_GRAPHS':
                        graph_start = time.time()
                        graph_watch = threading.Thread(target=watch_graph_sweeps,
                            args=(printer, graph_stop, graph_markers, graph_start-2), daemon=True)
                        graph_watch.start()
                    try:
                        remote(printer,'/printer/gcode/script',{'script':script if native_y or standard else macro},650)
                        completed=time.monotonic()
                    finally:
                        if frame_events:
                            frame_events.close(wait_for_end=completed is not None)
                            timing_error=frame_events.error
                        if graph_watch:
                            graph_stop.set()
                            graph_watch.join(timeout=4)
                    if not standard:
                        after=remote(pi,'/status')
                        coverage=bool(after.get('armed') and after.get('capture_id')==capture_id and not future.done())
                except Exception as exc:
                    command_error=str(exc)
                    JOB.update(message='Test incomplete; retaining available sensor recording: '+command_error)
                if recorder:
                    try:
                        tail=printer_info(printer)['toolhead'].get('print_time') if completed is not None else None
                    except Exception:tail=None
                    toolhead_result=recorder.finish(tail)
                JOB.update(message='Receiving recorded sensor data')
            if not macro:JOB.update(state='capturing',message='Recording sensors')
            session=future.result()
            session.setdefault('metadata',{}).update(printer_id=profile['id'],printer_profile=profile)
            if standard:
                windows={axis:{'start':graph_markers.get(axis+'_start'),'end':graph_markers.get(axis+'_end')}
                         for axis in graph_names}
                coverage=bool(completed is not None and capture_coverage(
                    session,graph_markers,windows,payload['end_hz']))
            if macro:
                try:still=remote(printer,'/printer/info') if completed is not None else None
                except Exception as exc:still={'error':str(exc)}
                session.setdefault('metadata',{})['orchestration']={'macro':macro,'command_error':command_error,'command_returned':completed is not None,'printer_after':still,'capture_window_must_be_checked':True,'toolhead':toolhead_result}
                # A blocking macro response may arrive after capture ends. Preserve this as an incomplete test.
                session['metadata']['orchestration']['full_excitation_coverage_verified']=coverage
                if standard:
                    session['metadata']['orchestration']['frame_timing']={'source':'pi_monotonic', 'error':timing_error}
                session['metadata']['orchestration']['collection_complete']=bool(coverage and (not recorder or toolhead_result and not toolhead_result['failure'] and not toolhead_result['errors'] and not toolhead_result['overflows'] and toolhead_result['motion_tail_covered']))
                if native_y:
                    session['metadata']['orchestration'].update(
                        native_toolhead_pending=completed is not None,
                        collection_complete=False,
                    )
            JOB.update(state='packaging',message='Packaging run on the Pi · saving the recording')
            ident=archive(session, live=True)
            JOB.update(session_id=ident)
            if (standard or macro=='TEST_RESONANCES_GRAPHS') and completed is not None:
                JOB.update(message='Packaging run on the Pi · generating X/Y graphs')
                session['metadata']['orchestration']['graphs']=collect_graphs(printer,ident,graph_start,graph_names)
                session['metadata']['orchestration']['sweep_console_markers']=graph_markers
                folder=STORE/ident
                folder.mkdir(exist_ok=True)
                try:
                    recommendations={item['axis']:item['recommended_shaper']
                                     for item in session['metadata']['orchestration']['graphs'] if item.get('recommended_shaper')}
                    artifacts.native_toolhead_spectra(folder,recommendations)
                except (OSError,ValueError) as exc:
                    session['metadata']['orchestration']['toolhead_rms_error']=str(exc)
                saved_axes = save_frame_shaper_spectra(folder,session,graph_markers,pi_timed=standard)
                expected_axes = set(graph_names or ('x','y'))
                if saved_axes != expected_axes or any(g.get('error') for g in session['metadata']['orchestration']['graphs']):
                    session['metadata']['orchestration']['collection_complete']=False
                atomic_json(STORE/(ident+'.json'),session)
                recording_catalog.write_preview(STORE,ident,session)
            JOB.update(message='Packaging run on the Pi · building the download')
            try:
                manifest=artifacts.create_bundle(STORE,ident,session,toolhead_csv,session_is_current=True)
                saved_message='Recording and files saved' if session.get('metadata',{}).get('orchestration',{}).get('collection_complete',True) else 'Incomplete collection saved; review recording details'
                if native_y and completed is not None:saved_message='Pi recording saved; native toolhead files await collection'
                JOB.update(state='complete',session_id=ident,message=saved_message,command_error=command_error,bundle_url='/api/bundles/'+ident,file_count=len(manifest['files']))
            except Exception as exc:
                session.setdefault('metadata',{})['export_error']=str(exc)
                recording_catalog.write_preview(STORE,ident,session)
                JOB.update(state='complete',session_id=ident,message='Raw recording saved; file export needs attention',export_error=str(exc))
    except Exception as exc:JOB.update(state='error',message=str(exc))
    finally:
        if recorder and toolhead_result is None:recorder.finish()

def archive_print_window(session):
    return archive(session, live=True)


MONITOR=PrintMonitor(STORE,monitoring_remote,printer_info,archive_print_window,artifacts.create_bundle,Recorder)

def monitor_active():return MONITOR.status()['state'] in ('waiting','recording','paused','stopping')

class DirectWorkspace(ThreadingHTTPServer):
    def __init__(self, address, handler, network):
        self.network = network
        super().__init__(address, handler)

    def verify_request(self, request, client_address):
        return ip_address(client_address[0]) in self.network

class Handler(SimpleHTTPRequestHandler):
    def __init__(self,*a,**kw):super().__init__(*a,directory=str(ROOT/'web'),**kw)
    def log_message(self,*args):pass
    def end_headers(self):
        self.send_header('Cache-Control','no-store')
        super().end_headers()
    def output(self,value,status=200):
        data=json.dumps(value,allow_nan=False).encode();self.send_response(status)
        self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def file_response(self,file,mime):
        if not file.is_file():
            return self.output({'error':'This recording does not contain that file'},404)
        size=file.stat().st_size
        self.send_response(200);self.send_header('Content-Type',mime)
        self.send_header('Content-Disposition',f'attachment; filename="{file.name}"')
        self.send_header('Content-Length',str(size));self.end_headers()
        with file.open('rb') as source:
            while block:=source.read(1024*1024):self.wfile.write(block)
    def do_GET(self):
        try:
            path=urlparse(self.path).path
            query=parse_qs(urlparse(self.path).query)
            if path=='/api/job':return self.output(dict(JOB))
            if path=='/api/profiles':return self.output(PROFILES.list())
            if path=='/api/sensor-status':
                profile = PROFILES.get(query.get('printer_id', ['k1-max'])[0])
                try:
                    acquisition = remote(profile['pi_url'], '/status', timeout=2)
                except (OSError, ValueError):
                    acquisition = None
                latest = recording_catalog.sensor_status_path(STORE, profile['id'])
                batch = json.loads(latest.read_text(encoding='utf-8')) if latest.exists() else None
                axes = axis_map(profile)
                return self.output({'acquisition': acquisition, 'last_capture': batch, 'axes': axes})
            if path=='/api/monitor/status':return self.output(MONITOR.status())
            if path=='/api/monitors':
                recordings=[]
                for folder in sorted(STORE.glob('*.monitor'),key=lambda p:p.stat().st_mtime,reverse=True):
                    summary=folder/'monitor-summary.json'
                    if summary.exists():
                        value=json.loads(summary.read_text(encoding='utf-8'))
                        if query.get('printer_id') and value.get('printer_id','k1-max')!=query['printer_id'][0]:continue
                        recordings.append({k:value.get(k) for k in ('monitor_id','printer_id','printer_name','filename','window_count','state','started_utc','ended_utc','demo','conditions')})
                return self.output(recordings)
            if path.startswith('/api/monitors/'):
                ident=path.rsplit('/',1)[1]
                if len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('Invalid print recording ID')
                return self.output(json.loads((STORE/(ident+'.monitor')/'monitor-summary.json').read_text(encoding='utf-8')))
            if path=='/api/demo':return self.output(analysis.demo())
            if path=='/api/sessions':
                return self.output(recording_catalog.list_recordings(STORE,query.get('printer_id',[None])[0]))
            if path.startswith('/api/recordings/') and path.endswith('/files'):
                ident=path.split('/')[3]
                if len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('Invalid recording ID')
                if not (STORE/ident/'manifest.json').exists():
                    if JOB.get('state')=='packaging' and JOB.get('session_id')==ident:
                        return self.output({'error':'The Pi is still packaging this run'},409)
                    session=json.loads((STORE/(ident+'.json')).read_text(encoding='utf-8'));artifacts.create_bundle(STORE,ident,session)
                return self.output(json.loads((STORE/ident/'manifest.json').read_text(encoding='utf-8')))
            if path.startswith('/api/bundles/') or path.startswith('/api/artifacts/'):
                parts=path.strip('/').split('/');ident=parts[2]
                if len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('Invalid recording ID')
                if parts[1]=='bundles':
                    file=STORE/(ident+'.zip');mime='application/zip'
                    if not file.exists():
                        if JOB.get('state')=='packaging' and JOB.get('session_id')==ident:
                            return self.output({'error':'The Pi is still packaging this run'},409)
                        session=json.loads((STORE/(ident+'.json')).read_text(encoding='utf-8'));artifacts.create_bundle(STORE,ident,session)
                else:
                    if len(parts)!=4 or Path(parts[3]).name!=parts[3] or parts[3] in ('.','..'):raise ValueError('Invalid recording filename')
                    file=STORE/ident/parts[3];mime='image/svg+xml' if file.suffix=='.svg' else 'application/json' if file.suffix=='.json' else 'text/csv' if file.suffix=='.csv' else 'application/octet-stream'
                return self.file_response(file,mime)
            if path.startswith('/api/graphs/'):
                name=path.rsplit('/',1)[1]
                if len(name)!=38 or name[32:] not in ('-x.png','-y.png') or any(c not in '0123456789abcdef' for c in name[:32]):raise ValueError('Invalid graph name')
                data=(STORE/name).read_bytes();self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
            if path.startswith('/api/sessions/'):
                ident=path.rsplit('/',1)[1]
                if len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('Invalid session ID')
                session=json.loads((STORE/(ident+'.json')).read_text(encoding='utf-8'))
                if not session.get('metadata',{}).get('printer_id'):
                    session.setdefault('metadata',{}).update(printer_id='k1-max',printer_profile=PROFILES.get('k1-max'),printer_profile_provenance='Reconstructed current K1 Max defaults; an original capture profile was not recorded',legacy_profile_reconstruction=True)
                return self.output(session)
            if path.startswith('/api/recording-preview/') or path.startswith('/api/raw/'):
                ident=path.rsplit('/',1)[1]
                if not recording_catalog.valid_id(ident):raise ValueError('Select a saved recording')
                if path.startswith('/api/raw/'):
                    return self.file_response(STORE/(ident+'.json'),'application/json')
                view=STORE/'previews'/(ident+'.json')
                preview=json.loads(view.read_text(encoding='utf-8')) if view.is_file() else recording_catalog.write_preview(STORE,ident,saved_session(ident))
                return self.output(preview)
            if path.startswith('/api/'):return self.output({'error':'Not found'},404)
            return super().do_GET()
        except (BrokenPipeError,ConnectionResetError):return
        except Exception as exc:self.output({'error':str(exc)},400)
    def do_POST(self):
        global JOB
        try:
            origin=self.headers.get('Origin')
            if origin and origin != 'http://' + self.headers.get('Host', ''):
                return self.output({'error':'Cross-origin requests rejected'},403)
            if self.headers.get('Content-Type','').split(';')[0]!='application/json':raise ValueError('JSON content type required')
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=512_000_000:raise ValueError('Request must be1byte–512MB')
            body=json.loads(self.rfile.read(length))
            path=urlparse(self.path).path
            if path=='/api/profiles/save':return self.output(PROFILES.save(body))
            if path=='/api/analyze':
                session=saved_session(body['recording_id']) if 'recording_id' in body else body['session']
                return self.output(analysis.analyze(session,float(body.get('frequency_hz',50)),int(body.get('axis',0)),bool(body.get('remove_rigid',False)),body.get('geometry'),body.get('window')))
            if path=='/api/audit':return self.output(qualification.audit_session(saved_session(body['session_id'])))
            if path=='/api/common-motion':
                report=qualification.common_motion_report(saved_session(body['fit_id']),saved_session(body['validation_id']),saved_session(body['idle_id']),band=tuple(body.get('band',[35,75])),target_hz=float(body.get('frequency_hz',50)),axis=int(body.get('axis',0)))
                return self.output(report)
            if path=='/api/compare':
                report=comparison.compare_sessions(saved_session(body['baseline_id']),saved_session(body['current_id']),[saved_session(i) for i in body.get('repeat_ids',[])],axis=int(body.get('axis',0)),band=tuple(body.get('band',[35,75])),window=body.get('window'),observed=body.get('observed',False))
                return self.output(report)
            if path=='/api/import':
                ident=archive(body);artifacts.create_bundle(STORE,ident,body)
                return self.output({'session_id':ident,'bundle_url':'/api/bundles/'+ident})
            if path=='/api/pi/status':return self.output(remote(body['url'],'/status'))
            if path=='/api/printer':return self.output(printer_info(body['url']))
            if path=='/api/setup/check':return self.output(printer_setup.inspect_setup(body['url'],body.get('pi_url'),remote))
            if path=='/api/setup/prepare':return self.output(printer_setup.prepare_install(body['url'],remote))
            if path in ('/api/setup/install','/api/setup/activate'):
                with LOCK:
                    if monitor_active() or JOB['state'] not in ('idle','complete','error'):return self.output({'error':'Another operation is active'},409)
                    JOB={'state':'setup','message':'Applying printer setup'}
                try:
                    result=printer_setup.install(body['url'],body['token'],remote) if path.endswith('/install') else printer_setup.activate(body['url'],remote)
                    return self.output(result)
                finally:JOB={'state':'idle'}
            if path=='/api/monitor/start':
                with LOCK:
                    if JOB['state'] not in ('idle','complete','error') or monitor_active():return self.output({'error':'Another recording or setup operation is active'},409)
                    body['printer_profile']=capture_profile(body)
                    return self.output(MONITOR.start(body),202)
            if path=='/api/monitor/stop':return self.output(MONITOR.stop())
            if path=='/api/capture':
                with LOCK:
                    if monitor_active() or JOB['state'] not in ('idle','complete','error'):return self.output({'error':'Another operation is active'},409)
                    JOB={'state':'starting','message':'Checking services'}
                    threading.Thread(target=run_capture,args=(body,),daemon=True).start()
                return self.output(dict(JOB),202)
            self.output({'error':'Not found'},404)
        except (ValueError,KeyError,TypeError) as exc:self.output({'error':str(exc)},400)
        except Exception as exc:self.output({'error':str(exc)},502)

if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8870)
    parser.add_argument('--lan-bind')
    parser.add_argument('--lan-port', type=int, default=8870)
    parser.add_argument('--lan-network', type=ip_network)
    args = parser.parse_args()
    if args.lan_bind:
        if not args.lan_network or ip_address(args.lan_bind) not in args.lan_network:
            parser.error('The browser listener must bind to an address in the configured LAN subnet')
        lan = DirectWorkspace((args.lan_bind, args.lan_port), Handler, args.lan_network)
        threading.Thread(target=lan.serve_forever, daemon=True).start()
        print(f'Shake-n-Bake direct workspace: http://{args.lan_bind}:{args.lan_port}', flush=True)
    print(f'Shake-n-Bake workspace: http://127.0.0.1:{args.port}', flush=True)
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
