import csv
import hashlib
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
import zipfile
import analysis
import artifacts
import recording_catalog
from fixed_mounts import axis_map, k1_max_layout
from printer_profiles import _seed_layout
from toolhead import Recorder

class FakeBridge:
    def __init__(self,base):
        self.messages=queue.Queue();self.closed=False
        self.messages.put({'id':1,'result':{'header':['time','x_accel','y_accel','z_accel']}})
        self.messages.put({'params':{'data':[[1,1000,0,0],[1.0025,2000,0,0]],'errors':0,'overflows':0}})
    def send(self,message):self.subscription=message
    def recv(self):
        value=self.messages.get(timeout=2)
        if value is None:raise ConnectionError('closed')
        return value
    def close(self):
        if not self.closed:self.closed=True;self.messages.put(None)

class RecordingTests(unittest.TestCase):
    def test_printer_history_is_separate_and_custom_geometry_is_not_k1(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Path(tmp)
            for ident,printer_id in [('a'*32,'printer-a'),('b'*32,'printer-b')]:
                s=analysis.demo();s['metadata']['printer_id']=printer_id;s['metadata']['printer_profile']={'name':printer_id}
                (store/(ident+'.json')).write_text(json.dumps(s))
                recording_catalog.write_index(store,ident,s)
            self.assertEqual([r['id'] for r in recording_catalog.list_recordings(store,'printer-b')],['b'*32])
            s=analysis.demo();s['metadata']['printer_profile']={'layout':{'coordinate_frame':{'units':'mm'},'coordinate_source':'unknown','sensors':[{'id':sensor['id'],'location_id':'Custom-'+sensor['id'],'position_mm':None} for sensor in s['sensors']]}}
            artifacts.apply_layout(s)
            self.assertTrue(all(sensor['position_mm'] is None for sensor in s['sensors']))
            self.assertEqual(s['sensors'][0]['location_id'],'Custom-S01')
    def test_toolhead_preserves_clock_units_and_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'raw.csv'
            recorder=Recorder('http://fake',path,socket_factory=FakeBridge).start()
            result=recorder.finish(1.0025)
            self.assertTrue(result['motion_tail_covered']);self.assertFalse(result['synchronized_to_pi']);self.assertIsNone(result['failure'])
            with path.open() as file:rows=list(csv.reader(file))
            self.assertEqual(rows[0],['time_klipper_s','x_mm_s2','y_mm_s2','z_mm_s2']);self.assertEqual(float(rows[1][1]),1000)
    def test_toolhead_bad_time_is_flagged(self):
        class BadBridge(FakeBridge):
            def __init__(self,base):
                super().__init__(base);self.messages.put({'params':{'data':[[.9,0,0,0]]}})
        with tempfile.TemporaryDirectory() as tmp:
            recorder=Recorder('http://fake',Path(tmp)/'raw.csv',socket_factory=BadBridge)
            try:recorder.start()
            except ValueError:pass
            deadline=time.monotonic()+2
            while not recorder.failure and time.monotonic()<deadline:time.sleep(.01)
            self.assertIn('Non-increasing',recorder.finish()['failure'])
    def test_bundle_has_one_frame_csv_for_all_eight_sensors_and_verified_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Path(tmp);s=analysis.demo();s['sensors'][0]['position_mm']=[1,2,3]
            manifest=artifacts.create_bundle(store,'a'*32,s)
            self.assertEqual(s['sensors'][0]['position_mm'],[1,2,3]);self.assertEqual(s['sensors'][1]['position_mm'],[223.6,-221,174])
            with zipfile.ZipFile(store/('a'*32+'.zip')) as bundle:
                self.assertFalse(any(name.startswith('pi-sensor-') for name in bundle.namelist()))
                rows = list(csv.DictReader(bundle.read('frame-samples.csv').decode().splitlines()))
                self.assertEqual({row['sensor_id'] for row in rows}, {sensor['id'] for sensor in s['sensors']})
                self.assertEqual(len(rows), sum(len(sensor['samples']) for sensor in s['sensors']))
                self.assertIn('session.json',bundle.namelist());self.assertIn('pi-spectra.svg',bundle.namelist());self.assertIn('manifest.json',bundle.namelist())
                for item in manifest['files']:self.assertEqual(hashlib.sha256(bundle.read(item['name'])).hexdigest(),item['sha256'])

    def test_fixed_mount_axes_apply_only_to_the_configured_port_and_site(self):
        profile = {'model':'k1-max','layout':k1_max_layout(_seed_layout('k1-max'))}
        axes = axis_map(profile)
        self.assertEqual(len(axes), 8)
        sensor = {'id':'S01','location_id':'M-FL','mux_channel':1,
                  'quality':{'axes_verified':False,'timing_qualified':False}}
        session = {'sensors':[sensor]}
        artifacts.apply_fixed_mount_axes(session, axes)
        self.assertNotIn('orientation', sensor)
        sensor['mux_channel'] = 0
        artifacts.apply_fixed_mount_axes(session, axes)
        self.assertEqual(sensor['orientation'], [[0, 0, -1], [0, 1, 0], [1, 0, 0]])
        self.assertTrue(sensor['quality']['axes_verified'])
        self.assertFalse(sensor['quality']['timing_qualified'])
        profile['layout']['sensors'][0]['location_id'] = 'Other'
        self.assertEqual(axis_map(profile), {})

class NativeToolheadSpectraTests(unittest.TestCase):
    def test_native_psd_restores_physical_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/'klipper-calibration-x.csv').write_text(
                'freq,psd_x,psd_y,psd_z,psd_xyz,mzv(40.0)\n'
                '2.0,0,0,0,0,1\n10.0,0,0,0,100,0.5\n20.0,0,0,0,100,0.2\n')
            spectra=artifacts.native_toolhead_spectra(folder,{'x':'mzv'})
            self.assertEqual(spectra['x']['frequency_hz'],[10,20])
            self.assertAlmostEqual(spectra['x']['psd'][0],.00101)
            self.assertAlmostEqual(spectra['x']['psd'][1],.00201)
            self.assertEqual(spectra['x']['recommended'],'mzv')
            self.assertEqual(spectra['x']['shapers'][0]['ratio'],[.5,.2])
            self.assertTrue((folder/'toolhead-psd.json').is_file())

if __name__=='__main__':unittest.main()
