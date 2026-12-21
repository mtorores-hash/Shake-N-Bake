import copy
import tempfile
import threading
import unittest
from unittest.mock import patch
import numpy as np
import analysis
import server
from frame_motion import MAXINE_SITES, frame_motion
from sweep_timing import capture_coverage, record_marker, sweep_markers

class AnalysisTests(unittest.TestCase):
    def setUp(self):self.s=analysis.demo()

    def test_standard_sweep_uses_bounds_and_configured_klipper_defaults(self):
        before={'configuration':{'resonance_tester':{'probe_points':'\n150, 150, 10','hz_per_sec':'1'}}}
        script,names,duration,speed=server.make_klipper_sweep(before,{'axes':'XY','start_hz':5,'end_hz':133},'abc')
        self.assertIn('TEST_RESONANCES AXIS=X FREQ_START=5 FREQ_END=133 OUTPUT=resonances NAME=snb_x_abc',script)
        self.assertIn('TEST_RESONANCES AXIS=Y FREQ_START=5 FREQ_END=133 OUTPUT=resonances NAME=snb_y_abc',script)
        self.assertNotIn('HZ_PER_SEC=',script)
        self.assertNotIn('SAVE_CONFIG',script)
        self.assertEqual((set(names),duration,speed),({'x','y'},481,1))

    def test_pi_timed_sweep_requires_each_axis_end_and_final_frequency(self):
        marks={}
        rows=[('SNB_SWEEP_other x START',9),('// SNB_SWEEP_abc x START',10),
              ('// Testing frequency 133 Hz',200),('// SNB_SWEEP_abc x END',210),
              ('// SNB_SWEEP_abc y START',211),('// Testing frequency 133 Hz',400),
              ('// SNB_SWEEP_abc y END',410)]
        for message,stamp in rows:
            record_marker(message,stamp,marks,'abc')
        self.assertEqual((marks['x_start'],marks['x_end'],marks['y_start'],marks['y_end']),(10,210,211,410))
        windows={'x':{'start':10,'end':210},'y':{'start':211,'end':410}}
        def session(high):return {'sensors':[{'samples':[[0],[high]]} for _ in range(8)]}
        self.assertFalse(capture_coverage(session(297),marks,windows,133))
        self.assertTrue(capture_coverage(session(481),marks,windows,133))
        self.assertFalse(capture_coverage(session(481),marks,windows,134))
        self.assertFalse(capture_coverage(session(481),marks,{'x':windows['x'],'y':{}},133))

    def test_legacy_watcher_ignores_echoed_script(self):
        marks={}
        sweep_markers([{'type':'command','time':1,'message':'Testing X Resonances\nSweep X complete'},
                       {'type':'response','time':2,'message':'// Testing X Resonances'}],marks,0)
        self.assertEqual(marks,{'x_start':2})

    def test_frame_motion_removes_common_motion_and_retains_local_deflection(self):
        time = np.arange(0, 16, 1 / 400)
        positions = [(-1,-1,1),(-1,1,2),(-1,-1,0),(1,-1,1),
                     (1,-1,0),(1,1,2),(-1,-1,2),(1,-1,2)]
        vibration = np.where(time >= 2, np.sin(2 * np.pi * 50 * time), 0)
        sensors = []
        for i, (site, position) in enumerate(zip(MAXINE_SITES, positions)):
            local_x = np.array([0, 0, 1])
            local_z = np.array([-1 if site.endswith('L') else 1, 0, 0])
            rotation = np.column_stack((local_x, np.cross(local_z, local_x), local_z))
            global_samples = np.column_stack((vibration * (2 if i == 5 else 1),
                                               np.zeros_like(time), np.full_like(time, 9.81)))
            sensors.append({'id': f'S{i + 1:02d}', 'mux_channel': i, 'location_id': site,
                            'position_mm': (np.array(position) * 200).tolist(),
                            'samples': np.column_stack((time, global_samples @ rotation))})
        report = frame_motion({'sensors': sensors}, 2, 15, 2, [(50, 4), (51, 5)])
        self.assertAlmostEqual(report['total']['spectra']['S01']['peak_hz'], 50, delta=.5)
        self.assertLess(report['residual']['response'][0]['bins'][0]['rms'], 1e-10)
        self.assertAlmostEqual(report['residual']['response'][5]['bins'][0]['rms'], 2**-.5, places=2)
        self.assertEqual(len(report['residual']['shapes']['50']['nodes']), 8)
    def test_known_phase_and_psd(self):
        r=analysis.analyze(self.s)
        self.assertTrue(r['phase_allowed'])
        self.assertAlmostEqual(r['spectra']['S01']['peak_hz'],50,delta=.5)
        phases={s['id']:s['phase_deg'] for s in r['shape']}
        self.assertAlmostEqual(phases['S02']-phases['S01'],np.rad2deg(.25),delta=.2)
        self.assertAlmostEqual(r['shape'][0]['amplitude_m'],1.1/(2*np.pi*50)**2,delta=1e-7)
    def test_unqualified_real_withholds_shape_keeps_spectra(self):
        self.s['source']='pi';self.s['time_domain']='pi_monotonic';self.s['timing']['qualified']=False
        r=analysis.analyze(self.s);self.assertFalse(r['phase_allowed']);self.assertFalse(r['shape']);self.assertTrue(r['spectra']['S01']['psd'])
    def test_failed_excitation_withholds_shape(self):
        self.s['metadata']['orchestration']={'command_error':'timeout','full_excitation_coverage_verified':False}
        r=analysis.analyze(self.s)
        self.assertFalse(r['phase_allowed']);self.assertIn('Excitation incomplete',r['blocked_reasons'][0]);self.assertTrue(r['spectra']['S01']['psd'])
    def test_residual_needs_bounds(self):
        for s,p in zip(self.s['sensors'],analysis.POINTS):s['position_mm']=(np.asarray(p)*200).tolist()
        self.s.pop('calibration')
        r=analysis.analyze(self.s,remove_rigid=True)
        self.assertFalse(r['phase_allowed']);self.assertIn('bounded relative gain',r['blocked_reasons'][0])
    def test_integrity_clipping_axis_and_band(self):
        for key,value in [('clipped_samples',1),('possible_overflows',1),('axes_verified',False),('gaps',1)]:
            with self.subTest(key=key):
                s=copy.deepcopy(self.s);s['sensors'][0]['quality'][key]=value
                self.assertFalse(analysis.analyze(s)['phase_allowed'])
        self.assertFalse(analysis.analyze(self.s,120)['phase_allowed'])
    def test_timestamp_gap_and_unit_rejection(self):
        self.s['sensors'][0]['samples'][40][0]+=.001
        self.assertEqual(analysis.analyze(self.s)['spectra']['S01']['psd'],[])
        self.s['units']='g'
        with self.assertRaises(ValueError):analysis.validate(self.s)
    def test_rigid_requires_geometry_and_removes_translation_rotation(self):
        with self.assertRaises(ValueError):analysis.analyze(self.s,remove_rigid=True)
        for s,p in zip(self.s['sensors'],analysis.POINTS):
            p=np.asarray(p)*200;s['position_mm']=p.tolist();t=np.asarray(s['samples'])[:,0]
            v=np.array([.4,.2,.1])+np.cross(np.array([.1,.05,.2]),p/1000)
            s['samples']=np.column_stack((t,np.cos(2*np.pi*50*t)[:,None]*v)).tolist()
        r=analysis.analyze(self.s,remove_rigid=True)
        self.assertFalse(r['phase_allowed']);self.assertEqual(r['shape'],[])
    def test_window_custom_location_and_noise(self):
        r=analysis.analyze(self.s,window=[1,2]);self.assertEqual(r['window_s'],[1.,2.])
        self.s['sensors'][0]['location_id']='X-motor'
        self.assertFalse(analysis.analyze(self.s)['phase_allowed'])
        self.s['sensors'][0]['position_mm']=[0,0,0]
        self.assertTrue(analysis.analyze(self.s)['phase_allowed'])
        rng=np.random.default_rng(9)
        for s in self.s['sensors']:
            a=np.asarray(s['samples']);a[:,1:]=rng.normal(size=a[:,1:].shape);s['samples']=a.tolist()
        self.assertFalse(analysis.analyze(self.s)['phase_allowed'])

class ControlTests(unittest.TestCase):
    def setUp(self):server.JOB={'state':'starting'};self.calls=[]

    def test_klipper_sweep_homes_before_capture_and_stops_if_homing_fails(self):
        request={'macro':server.KLIPPER_SWEEP,'axes':'XY','start_hz':5,'end_hz':133}
        before={'info':{'state':'ready'},'print_stats':{'state':'standby'},
                'toolhead':{'homed_axes':''},'macros':['TEST_RESONANCES_GRAPHS'],
                'configuration':{'resonance_tester':{'probe_points':'150,150,10'}}}
        def fake(base,path,body=None,timeout=8):
            if path=='/status':return {'state':'idle','source':'pi','max_duration_s':600}
            if path=='/printer/gcode/help':return {'result':dict.fromkeys(['TEST_RESONANCES','RUN_SHELL_COMMAND','RESPOND'])}
            if path=='/printer/gcode/script':
                self.calls.append(body['script'])
                return {'result':'ok'}
            self.fail(f'Unexpected call: {path}')
        for homed in ('', 'xyz'):
            with self.subTest(homed=homed):
                self.calls.clear()
                after={**before,'toolhead':{'homed_axes':homed}}
                def capture(*args):
                    self.calls.append('capture')
                    raise RuntimeError('Stop after confirming capture order')
                with patch.object(server,'remote',fake),patch.object(server,'printer_info',side_effect=[before,after]),patch.object(server,'capture_from_pi',capture):
                    server.run_capture(request)
                self.assertEqual(self.calls,['G28\nM400','capture'] if homed else ['G28\nM400'])
                if not homed:self.assertIn('homing did not finish',server.JOB['message'])
    def test_printing_rejects_before_capture_or_macro(self):
        def fake(base,path,body=None,timeout=8):
            self.calls.append(path)
            if path=='/status':return {'state':'idle','source':'pi','max_duration_s':600}
            raise AssertionError(path)
        with patch.object(server,'remote',fake),patch.object(server,'printer_info',return_value={'info':{'state':'ready'},'print_stats':{'state':'printing'},'macros':['TEST_RESONANCES_GRAPHS']}):server.run_capture({'duration_s':400,'macro':'TEST_RESONANCES_GRAPHS'})
        self.assertEqual(server.JOB['state'],'error');self.assertEqual(self.calls,['/status'])
    def test_synthetic_cannot_start_printer(self):
        with patch.object(server,'remote',return_value={'state':'idle','source':'synthetic','max_duration_s':600}):server.run_capture({'duration_s':400,'macro':'TEST_RESONANCES_GRAPHS'})
        self.assertEqual(server.JOB['state'],'error');self.assertIn('synthetic',server.JOB['message'])
    def test_conflicting_project_macro_never_arms_or_moves(self):
        calls=[]
        def fake(base,path,body=None,timeout=8):
            calls.append(path)
            if path=='/status':return {'state':'idle','source':'pi','max_duration_s':600}
            raise AssertionError('Unexpected side effect '+path)
        before={'info':{'state':'ready'},'print_stats':{'state':'standby'},'macros':['SNB_FRAME_X'],'macro_definitions':{'SNB_FRAME_X':{'gcode':'G1 X300'}}}
        with patch.object(server,'remote',fake),patch.object(server,'printer_info',return_value=before):server.run_capture({'duration_s':220,'macro':'SNB_FRAME_X'})
        self.assertEqual(server.JOB['state'],'error');self.assertEqual(calls,['/status']);self.assertIn('definitions changed',server.JOB['message'])
    def test_failed_channel_raw_data_survives_validation_and_export(self):
        s=analysis.demo();s['sensors'][0]['samples']=[]
        with tempfile.TemporaryDirectory() as tmp,patch.object(server,'STORE',__import__('pathlib').Path(tmp)):
            ident=server.archive(s)
            saved=__import__('json').loads((server.STORE/(ident+'.json')).read_text())
            self.assertEqual(saved['sensors'][0]['samples'],[]);self.assertIn('analysis_validation_error',saved['metadata'])
            manifest=server.artifacts.create_bundle(server.STORE,ident,s)
            self.assertIn('frame-samples.csv',[f['name'] for f in manifest['files']]);self.assertTrue((server.STORE/(ident+'.zip')).exists())
            preview=server.recording_catalog.write_preview(server.STORE,ident,s)
            self.assertNotIn('samples',preview['sensors'][1])
            self.assertEqual(preview['sensors'][1]['location_id'],s['sensors'][1]['location_id'])
    def test_arms_before_command_and_saves_coverage(self):
        started=threading.Event();finish=threading.Event();ident=[None];captured=[]
        def fake(base,path,body=None,timeout=8):
            self.calls.append(path)
            if path=='/status':return {'state':'capturing' if started.is_set() else 'idle','source':'pi','max_duration_s':600,'armed':started.is_set(),'capture_id':ident[0]}
            if path=='/capture':
                ident[0]=body['capture_id'];started.set();finish.wait(2);return analysis.demo()
            if path=='/printer/gcode/script':
                self.assertTrue(started.is_set());threading.Timer(.2,finish.set).start();return {'result':'ok'}
            if path=='/printer/info':return {'result':{'state':'ready'}}
            if path=='/server/gcode_store?count=24':return {'result':{'gcode_store':[]}}
            raise AssertionError(path)
        def save(s,**kwargs):captured.append(s);return 'test'
        with tempfile.TemporaryDirectory() as tmp,patch.object(server,'STORE',__import__('pathlib').Path(tmp)),patch.object(server,'collect_graphs',return_value=[]),patch.object(server,'remote',fake),patch.object(server,'archive',save),patch.object(server,'printer_info',return_value={'info':{'state':'ready'},'print_stats':{'state':'standby'},'macros':['TEST_RESONANCES_GRAPHS']}):server.run_capture({'duration_s':400,'macro':'TEST_RESONANCES_GRAPHS'})
        self.assertEqual(server.JOB['state'],'complete');self.assertTrue(captured[0]['metadata']['orchestration']['full_excitation_coverage_verified'])

if __name__=='__main__':unittest.main()
