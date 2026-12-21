"""Pi session validation and frequency-domain operating deflection shapes.

Shapes are complex Fourier response patterns under the recorded excitation,
not force-normalised FRFs or identified normal modes. NumPy is required.
"""
from __future__ import annotations
import math
import numpy as np

SCHEMA='snb.pi.session.v1'
LOCATIONS=['U-FL','U-FR','U-RR','B-FL','B-FR','B-RR','M-FL','M-RR']
POINTS=[[-1,-1,1],[1,-1,1],[1,1,1],[-1,-1,0],[1,-1,0],[1,1,0],[-1,-1,.5],[1,1,.5]]
EDGES=[['U-FL','U-FR'],['U-FR','U-RR'],['B-FL','B-FR'],['B-FR','B-RR'],['B-FR','U-FR'],['B-FL','M-FL'],['M-FL','U-FL'],['B-RR','M-RR'],['M-RR','U-RR']]

def validate(session):
    if not isinstance(session,dict):raise ValueError('Session must be an object')
    if session.get('schema',SCHEMA)!=SCHEMA:raise ValueError('Unsupported session schema')
    if session.get('units')!='m/s^2':raise ValueError('Acceleration units must explicitly be m/s^2')
    if session.get('time_domain') not in ('pi_monotonic','synthetic_monotonic'):raise ValueError('Explicit Pi or synthetic monotonic time domain required')
    if session.get('source') not in ('pi','synthetic'):raise ValueError('Source must be pi or synthetic')
    sensors=session.get('sensors',[])
    if not 1<=len(sensors)<=32:raise ValueError('Require 1–32 mapped sensors')
    seen=set();locations=set()
    for sensor in sensors:
        ident=sensor.get('id')
        if not isinstance(ident,str) or not ident or ident in seen:raise ValueError('Unique nonempty sensor IDs required')
        seen.add(ident);loc=sensor.get('location_id',ident)
        if loc in locations:raise ValueError('Location IDs must be unique within one capture')
        locations.add(loc)
        a=np.asarray(sensor.get('samples',[]),dtype=float)
        if a.ndim!=2 or a.shape[1]!=4 or not 32<=len(a)<=1_000_000:raise ValueError(f'{ident}: samples must be N×4, at least32 rows')
        if not np.isfinite(a).all() or not (np.diff(a[:,0])>0).all():raise ValueError(f'{ident}: finite, strictly increasing timestamps required')
        orient=np.asarray(sensor.get('orientation',np.eye(3)),dtype=float)
        if orient.shape!=(3,3) or not np.isfinite(orient).all() or not np.allclose(orient@orient.T,np.eye(3),atol=1e-5):raise ValueError(f'{ident}: orientation must be orthonormal')
        if abs(np.linalg.det(orient)-1)>1e-5:raise ValueError(f'{ident}: orientation must preserve handedness')
        pos=sensor.get('position_mm')
        if pos is not None and (np.asarray(pos).shape!=(3,) or not np.isfinite(pos).all()):raise ValueError(f'{ident}: position must be three finite mm values')
    return session

def blocked_reasons(session,freq):
    reasons=[];timing=session.get('timing',{})
    if not timing.get('qualified') or not timing.get('qualification_id'):reasons.append('Common-clock / phase qualification is missing')
    limit=timing.get('qualified_max_frequency_hz')
    if not isinstance(limit,(int,float)) or not math.isfinite(limit) or freq>limit:reasons.append('Selected frequency is outside the qualified phase band')
    for s in session['sensors']:
        q=s.get('quality',{})
        if not q.get('timing_qualified',False):reasons.append(s['id']+': timing unqualified')
        if q.get('gaps',0) or q.get('overflows',0) or q.get('possible_overflows',0) or q.get('clipped_samples',0) or q.get('errors'):reasons.append(s['id']+': gaps, overflow, clipping or capture errors')
        if not q.get('axes_verified',False):reasons.append(s['id']+': axis orientation unverified')
    return reasons

def arrays(sensor):
    a=np.asarray(sensor['samples'],dtype=float)
    return a[:,0],a[:,1:]@np.asarray(sensor.get('orientation',np.eye(3)),dtype=float).T

def spectrum(sensor,axis):
    if axis==3:
        components=[spectrum(sensor,k) for k in range(3)]
        result=dict(components[0])
        if any(c['warning'] for c in components):return result
        result['psd']=np.sum([c['psd'] for c in components],axis=0).tolist()
        result['peak_hz']=result['frequency_hz'][int(np.argmax(result['psd']))]
        result['axis']='XYZ total';return result
    t,y=arrays(sensor);dt=float(np.median(np.diff(t)));rate=1/dt
    n=min(1024,len(t));n=2**int(math.log2(n));step=max(1,n//2)
    w=np.hanning(n);psd=[]
    # Interpolate only bounded timestamp jitter. Never silently bridge an acquisition gap.
    uniformity=float(np.max(np.abs(np.diff(t)-dt))/dt)
    if uniformity>.05:return {'frequency_hz':[],'psd':[],'rate_hz':rate,'warning':'Nonuniform timestamps: spectrum withheld; inspect timing/gaps'}
    for start in range(0,len(t)-n+1,step):
        seg=y[start:start+n,axis];seg=(seg-seg.mean())*w
        p=np.abs(np.fft.rfft(seg))**2/(rate*np.sum(w*w));p[1:-1]*=2
        psd.append(p)
    p=np.mean(psd,axis=0);f=np.fft.rfftfreq(n,dt);mask=(f>=1)&(f<=min(150,rate/2))
    ff=f[mask];pp=p[mask];peak=int(np.argmax(pp))
    return {'frequency_hz':ff.tolist(),'psd':pp.tolist(),'peak_hz':float(ff[peak]),'rate_hz':rate,'psd_units':'(m/s^2)^2/Hz','warning':None}

def analyze(session,freq=50,axis=0,remove_rigid=False,geometry=None,window=None):
    validate(session)
    if not math.isfinite(freq) or freq<=0:raise ValueError('Frequency must be positive and finite')
    if axis not in (0,1,2,3):raise ValueError('Axis must be X, Y, Z or XYZ total')
    sensors=session['sensors']
    if window is not None:
        lo,hi=map(float,window)
        if not math.isfinite(lo+hi) or hi<=lo:raise ValueError('Window must be increasing finite session times')
        sensors=[dict(s,samples=[row for row in s['samples'] if lo<=row[0]<=hi]) for s in sensors]
        validate(dict(session,sensors=sensors))
    spectra={s['id']:spectrum(s,axis) for s in sensors}
    start=max(float(s['samples'][0][0]) for s in sensors);end=min(float(s['samples'][-1][0]) for s in sensors)
    reasons=blocked_reasons(session,freq)
    if axis==3:reasons.append('XYZ total combines directional power. Select X, Y or Z for a signed motion shape.')
    orchestration=session.get('metadata',{}).get('orchestration')
    if orchestration and (orchestration.get('command_error') or not orchestration.get('full_excitation_coverage_verified')):
        reasons.append('Excitation incomplete or recording coverage unverified; spectra retained for diagnosis')
    if end-start<4/freq:reasons.append('Shared observation window is shorter than four cycles')
    for s in sensors:
        if s.get('position_mm') is None and s.get('location_id') not in LOCATIONS:reasons.append(s['id']+': custom location requires coordinates')
    for s in sensors:
        if freq>=.45*spectra[s['id']]['rate_hz']:reasons.append(s['id']+': selected frequency too close to Nyquist')
        if spectra[s['id']]['warning']:reasons.append(s['id']+': invalid spectral timebase')
    layout={s['id']:{'location_id':s.get('location_id',s['id']),'position_mm':s.get('position_mm')} for s in sensors}
    # Geometry overrides are display/calibration records, not replacements for measured data.
    if geometry:
        for ident,item in geometry.items():
            if ident in layout:layout[ident].update(item)
        points=[v.get('position_mm') for v in layout.values()]
        if any(p is None or np.asarray(p).shape!=(3,) or not np.isfinite(p).all() for p in points):raise ValueError('Geometry requires three finite mm coordinates for every selected sensor')
        if len({v['location_id'] for v in layout.values()})!=len(layout):raise ValueError('Duplicate locations in geometry')
    measured_geometry=all(v['position_mm'] is not None for v in layout.values())
    result={'frequency_hz':freq,'axis':'XYZ'[axis] if axis<3 else 'XYZ total','source':session['source'],'spectra':spectra,'phase_allowed':not reasons,'blocked_reasons':reasons,'shape':[],'window_s':[start,end],'geometry_supplied':measured_geometry,'shape_kind':'Operating deflection shape (Fourier response), not an eigenmode','displacement_units':'m','normalization':'One global vector maximum; visual scale exaggerated'}
    if reasons:return result
    response=[];fit_quality=[];uncertainty=[]
    for s in sensors:
        t,y=arrays(s);m=(t>=start)&(t<=end);tt=t[m]-start
        b=np.column_stack((np.cos(2*np.pi*freq*tt),np.sin(2*np.pi*freq*tt),np.ones(len(tt))))
        fit=np.linalg.lstsq(b,y[m],rcond=None)[0]
        residual=y[m]-b@fit
        stderr=np.sqrt(np.sum(residual*residual,axis=0)/max(1,len(tt)-3)*np.trace(np.linalg.inv(b.T@b)[:2,:2]))
        amplitude=np.abs(fit[0]-1j*fit[1])
        uncertainty.append(stderr/(2*np.pi*freq)**2)
        fit_quality.append({'id':s['id'],'axis_amplitude_m_s2':float(amplitude[axis]),'axis_fit_stderr_m_s2':float(stderr[axis]),'resolved':bool(amplitude[axis]>max(3*stderr[axis],1e-9))})
        response.append(-(fit[0]-1j*fit[1])/(2*np.pi*freq)**2)
    response=np.asarray(response)
    result['fit_quality']=fit_quality
    if not any(q['resolved'] for q in fit_quality):
        result.update(phase_allowed=False,blocked_reasons=['Selected-frequency response is not resolved above Fourier fit uncertainty']);return result
    result['caution']='Fit uncertainty assumes stationary uncorrelated residuals; it does not qualify a sweep, timing or modal identification.'
    # Rotate by a common reference phase, never independently align sensors.
    reference=next((i for i,s in enumerate(sensors) if layout[s['id']]['location_id']=='B-FL'),0)
    ref=response[reference,axis]
    if abs(ref)<1e-15:ref=response[np.unravel_index(np.argmax(np.abs(response)),response.shape)]
    response*=np.exp(-1j*np.angle(ref))
    if remove_rigid:
        result['residual_caution']='Conditional fit/gain/phase screening only; coordinate and orientation uncertainty are not propagated. Lower nodes are a best-fit reference, not a proven rigid base.'
        if not measured_geometry:raise ValueError('Rigid-body subtraction requires measured coordinates, not the schematic map')
        idx=[i for i,s in enumerate(sensors) if layout[s['id']]['location_id'] in ('B-FL','B-FR','B-RR')]
        if len(idx)!=3:raise ValueError('Three named lower reference points required for rigid-body fit')
        positions=np.asarray([layout[s['id']]['position_mm'] for s in sensors],float)/1000
        def mat(p):
            x,y,z=p;return np.hstack((np.eye(3),np.array([[0,z,-y],[-z,0,x],[y,-x,0]])))
        A=np.vstack([mat(positions[i]) for i in idx])
        if np.linalg.matrix_rank(A)<6:raise ValueError('Lower reference geometry cannot resolve rigid-body motion')
        original_response=response.copy()
        q=np.linalg.lstsq(A,response[idx].reshape(-1),rcond=None)[0]
        response-=np.asarray([mat(p)@q for p in positions])
        phase_bound=session.get('timing',{}).get('max_phase_error_deg')
        gain_bound=session.get('calibration',{}).get('max_relative_gain_error')
        if not isinstance(phase_bound,(int,float)) or not isinstance(gain_bound,(int,float)) or not 0<=phase_bound<=180 or not 0<=gain_bound<1:
            result.update(phase_allowed=False,blocked_reasons=['Rigid subtraction requires bounded relative gain and phase error; residual interpretation withheld']);return result
        # Conservative absolute-sum propagation through the lower-reference fit.
        H=np.vstack([mat(p) for p in positions])@np.linalg.pinv(A)
        R=np.eye(len(sensors)*3)
        for j,i in enumerate(idx):R[:,i*3:i*3+3]-=H[:,j*3:j*3+3]
        input_bound=3*np.asarray(uncertainty).reshape(-1)+(gain_bound+2*np.sin(np.deg2rad(phase_bound)/2))*np.abs(original_response.reshape(-1))
        bounds=(np.abs(R)@input_bound).reshape(-1,3)
        if not np.any(np.abs(response)>bounds+1e-15):
            result.update(phase_allowed=False,blocked_reasons=['Rigid-subtracted residual is below the propagated fit/calibration bound']);return result
        for i,item in enumerate(fit_quality):item['resolved']=bool(abs(response[i,axis])>bounds[i,axis]+1e-15)
    maximum=float(np.max(np.abs(response)))
    if maximum<1e-15:
        result.update(phase_allowed=False,blocked_reasons=['No resolvable response at the selected frequency']);return result
    for s,v in zip(sensors,response):
        item=layout[s['id']];loc=item['location_id']
        pos=item['position_mm']
        if pos is None:pos=POINTS[LOCATIONS.index(loc)] if loc in LOCATIONS else [len(result['shape']),0,0]
        result['shape'].append({'id':s['id'],'location_id':loc,'position':pos,'real':v.real.tolist(),'imag':v.imag.tolist(),'normalized_real':(v.real/maximum).tolist(),'normalized_imag':(v.imag/maximum).tolist(),'amplitude_m':float(abs(v[axis])),'phase_deg':float(np.angle(v[axis],deg=True)) if fit_quality[len(result['shape'])]['resolved'] else None,'phase_resolved':fit_quality[len(result['shape'])]['resolved']})
    return result

def demo():
    rate=400;t=np.arange(0,6,1/rate);sensors=[]
    for i,loc in enumerate(LOCATIONS):
        gain=[1.1,1.4,1.2,.3,.35,.32,.7,.85][i];phase=[.35,.6,.85,0,.08,.2,.2,.6][i]
        xyz=np.column_stack([gain*np.sin(2*np.pi*50*t+phase),.6*gain*np.sin(2*np.pi*50*t+phase+.3),.15*gain*np.sin(2*np.pi*50*t+phase+.1)])
        xyz+=.08*np.sin(2*np.pi*72*t)[:,None]
        sensors.append({'id':f'S{i+1:02}','location_id':loc,'position_mm':None,'orientation':np.eye(3).tolist(),'samples':np.column_stack((t,xyz)).round(9).tolist(),'quality':{'gaps':0,'overflows':0,'errors':[],'timing_qualified':True,'axes_verified':True}})
    return {'schema':SCHEMA,'session_id':'SYNTHETIC-frame-response','source':'synthetic','time_domain':'synthetic_monotonic','units':'m/s^2','sample_rate_hz':rate,'timing':{'qualified':True,'qualification_id':'synthetic-known-clock-NOT-HARDWARE','qualified_max_frequency_hz':100,'max_phase_error_deg':0},'calibration':{'max_relative_gain_error':0},'sensors':sensors,'metadata':{'geometry':'schematic only; no measured frame dimensions','test_recipe':{'type':'synthetic_tone','frequency_hz':50}}}
