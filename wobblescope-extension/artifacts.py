"""Durable local recording files and a downloadable, checksummed ZIP."""
import csv
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import zipfile
from threading import RLock
import numpy as np
import analysis
from storage import atomic_json
from uuid import uuid4
BUNDLE_LOCK=RLock()

def native_toolhead_spectra(folder, recommendations=None):
    """Restore physical PSD units from the supported Klipper helper's CSV."""
    spectra = {}
    for axis in ('x','y'):
        path = folder / f'klipper-calibration-{axis}.csv'
        if not path.exists():
            continue
        with path.open(encoding='utf-8',newline='') as source:
            rows = csv.DictReader(source)
            if (rows.fieldnames or [])[:5] != ['freq','psd_x','psd_y','psd_z','psd_xyz']:
                raise ValueError('Unexpected Klipper calibration columns')
            columns = [re.fullmatch(r'([a-z0-9_]+)\(([0-9.]+)\)', header, re.I)
                       for header in rows.fieldnames[5:]]
            shapers = [{'name':col[1],'tuning_hz':float(col[2]),'ratio':[]}
                       for col in columns if col]
            values = [(float(row['freq']),float(row['psd_xyz']),
                       [float(row[col[0]]) for col in columns if col]) for row in rows]
        # This helper divides PSD by frequency + .1 and blanks values below
        # 5 Hz. Retain the measured band and convert mm²/s⁴ per Hz to SI.
        included = [(frequency,power*(frequency+.1)*1e-6,ratios) for frequency,power,ratios in values
                    if 5 <= frequency <= 200 and np.isfinite(power) and power >= 0]
        if len(included)>1:
            for index,shaper in enumerate(shapers):
                shaper['ratio']=[row[2][index] for row in included]
            spectra[axis] = {'frequency_hz':[row[0] for row in included],
                             'psd':[row[1] for row in included],'shapers':shapers}
            best=(recommendations or {}).get(axis)
            if any(shaper['name']==best for shaper in shapers):
                spectra[axis]['recommended']=best
                spectra[axis]['recommendation_source']='native Klipper result'
    if spectra:
        atomic_json(folder/'toolhead-psd.json', spectra)
    return spectra

def file_hash(path):
    digest=hashlib.sha256()
    with path.open('rb') as file:
        while block:=file.read(1024*1024):digest.update(block)
    return digest.hexdigest()

def apply_layout(session):
    profile=session.get('metadata',{}).get('analysis_layout',{}).get('layout') or session.get('metadata',{}).get('printer_profile',{}).get('layout')
    if profile is None:profile=json.loads((Path(__file__).parent/'web/k1-max-layout.json').read_text(encoding='utf-8'))
    for sensor in session['sensors']:
        preset=next((p for p in profile['sensors'] if p['id']==sensor.get('id')),None)
        if sensor.get('position_mm') is None and preset:
            sensor['location_id']=preset['location_id']
            if preset.get('position_mm') is not None:sensor.update(position_mm=preset['position_mm'].copy(),coordinate_source=preset.get('coordinate_source',profile.get('coordinate_source','user_entered')),coordinate_frame=profile['coordinate_frame'])
            if not sensor.get('quality',{}).get('axes_verified') and preset.get('orientation'):sensor['orientation']=preset['orientation']
    return session

def apply_fixed_mount_axes(session, axes):
    for sensor in session['sensors']:
        mapping = axes.get(sensor.get('id'), {})
        if (mapping.get('source') != 'fixed_mount'
                or mapping.get('site') != sensor.get('location_id')
                or mapping.get('mux_port') != sensor.get('mux_channel')
                or sensor.get('quality', {}).get('axes_verified')):
            continue
        sensor['orientation'] = mapping['orientation']
        sensor['orientation_source'] = 'fixed_mount'
        sensor['orientation_verified'] = True
        sensor.setdefault('quality', {})['axes_verified'] = True

def svg_plot(series,title):
    colors=['#1683c5','#df9734','#785cb6','#2a9f8a','#cd6781','#587ca3','#a78b31','#9d6a46']
    valid=[s for s in series if s.get('frequency_hz') and s.get('psd')]
    if not valid:return None
    vals=np.concatenate([np.asarray(s['psd']) for s in valid]);vals=vals[vals>0]
    if not len(vals):return None
    high=float(np.ceil(np.log10(vals.max())));low=max(high-7,float(np.floor(np.log10(vals.min()))));low=min(low,high-1)
    out=['<svg xmlns="http://www.w3.org/2000/svg" width="960" height="480" viewBox="0 0 960 480"><rect width="960" height="480" fill="white"/>',f'<text x="65" y="30" font-family="sans-serif" font-size="18">{html.escape(title)}</text>']
    for exponent in range(int(low),int(high)+1):
        y=420-(exponent-low)/(high-low)*350
        out.append(f'<path d="M65,{y}H920" stroke="#e2e8ef"/><text x="8" y="{y+4}" font-size="11">10^{exponent}</text>')
    for i,s in enumerate(valid):
        points=' '.join(f'{65+(f-1)/149*855:.2f},{420-(np.log10(max(p,10**low))-low)/(high-low)*350:.2f}' for f,p in zip(s['frequency_hz'],s['psd']) if 1<=f<=150)
        out.append(f'<polyline points="{points}" fill="none" stroke="{colors[i%8]}" stroke-width="1.3"/><text x="{65+i%4*200}" y="{450+i//4*17}" font-size="11" fill="{colors[i%8]}">{html.escape(s.get("label",str(i+1)))}</text>')
    out.append('<text x="780" y="55" font-size="11">Frequency: 1–150 Hz</text><text x="65" y="55" font-size="11">Acceleration PSD: (m/s²)²/Hz</text></svg>')
    return ''.join(out)

def create_bundle(store,ident,session,toolhead_csv=None,*,session_is_current=False):
    with BUNDLE_LOCK:return _create_bundle(store,ident,session,toolhead_csv,session_is_current)

def _create_bundle(store,ident,session,toolhead_csv,session_is_current):
    folder=store/ident;folder.mkdir(exist_ok=True)
    path = store / (ident+'.json')
    if not session_is_current:
        apply_layout(session)
        atomic_json(path,session)
    shutil.copyfile(path,folder/'session.json')
    ports = session.get('metadata', {}).get('mux_ports', {})
    with (folder / 'frame-samples.csv').open('w', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        writer.writerow(['sensor_id', 'mux_port', 'location_id', 'time_pi_s',
                         'local_x_m_s2', 'local_y_m_s2', 'local_z_m_s2'])
        for sensor in session['sensors']:
            sensor_id = sensor['id']
            port = ports.get(sensor_id, sensor.get('mux_channel'))
            if isinstance(port, int):
                port = f'{port:02d}'
            prefix = (sensor_id, port, sensor.get('location_id', ''))
            writer.writerows((*prefix, *sample) for sample in sensor['samples'])
    spectra=[];spectral_record={'units':'(m/s^2)^2/Hz','time_domain':session['time_domain'],'sensors':{}}
    spectrum_errors = {}
    for sensor in session['sensors']:
        try:
            axes={name:analysis.spectrum(sensor,axis) for axis,name in enumerate('XYZ')}
            spectral_record['sensors'][sensor['id']]={'location_id':sensor.get('location_id'),'axes':axes,'quality':sensor.get('quality',{})}
            s=axes['X']
            port=ports.get(sensor['id'], sensor.get('mux_channel'))
            label=f'{port:02d}' if isinstance(port,int) else str(port) if port is not None else sensor['id']
            s['label']=label+' '+sensor.get('location_id','')
            spectra.append(s)
        except Exception as exc:
            spectrum_errors[sensor['id']] = str(exc)
    if spectrum_errors:
        spectral_record['errors'] = spectrum_errors
    (folder/'spectra.json').write_text(json.dumps(spectral_record,allow_nan=False),encoding='utf-8')
    intervention = session.get('metadata', {}).get('conditions', {}).get('intervention')
    plot=svg_plot(spectra,'Pi array · X acceleration spectra'+(f' · {intervention}' if intervention else ''))
    if plot:(folder/'pi-spectra.svg').write_text(plot,encoding='utf-8')
    if toolhead_csv and toolhead_csv.exists():
        shutil.move(str(toolhead_csv),str(folder/'toolhead.csv'))
        try:
            data=np.loadtxt(folder/'toolhead.csv',delimiter=',',skiprows=1,ndmin=2)
            # Original CSV remains mm/s² on Klipper print time; only plot calculations use SI.
            converted=np.column_stack((data[:,0],data[:,1:]/1000))
            spec=[]
            for axis in range(3):
                s=analysis.spectrum({'samples':converted},axis);s['label']='XYZ'[axis];spec.append(s)
            plot=svg_plot(spec,'Toolhead · acceleration spectra')
            if plot:(folder/'toolhead-spectra.svg').write_text(plot,encoding='utf-8')
        except Exception as exc:(folder/'toolhead-plot-error.txt').write_text(str(exc),encoding='utf-8')
    for axis in ('x','y'):
        file=store/f'{ident}-{axis}.png'
        if file.exists():shutil.copyfile(file,folder/f'printer-{axis}.png')
    manifest={'recording_id':ident,'source':session['source'],'time_domains':{'pi':session['time_domain'],'toolhead':'klipper_print_time' if (folder/'toolhead.csv').exists() else None},'clocks_aligned':False,'files':[]}
    for file in sorted(folder.iterdir()):
        if file.name=='manifest.json':continue
        manifest['files'].append({'name':file.name,'bytes':file.stat().st_size,'sha256':file_hash(file)})
    atomic_json(folder/'manifest.json',manifest)
    staging=store/(ident+'.'+uuid4().hex+'.building')
    try:
        with zipfile.ZipFile(staging,'w',zipfile.ZIP_DEFLATED) as bundle:
            for file in sorted(folder.iterdir()):bundle.write(file,file.name)
        staging.replace(store/(ident+'.zip'))
    finally:staging.unlink(missing_ok=True)
    return manifest
