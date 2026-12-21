"""Klipper ADXL345 bridge recorder. Pi and Klipper clocks stay separate."""
from __future__ import annotations
import base64
import csv
import hashlib
import json
import math
import os
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlparse

class WebSocket:
    def __init__(self,base,endpoint='/klippysocket'):
        self.sock=None
        try:self._connect(base,endpoint)
        except Exception:
            if self.sock:self.sock.close()
            raise
    def _connect(self,base,endpoint):
        u=urlparse(base)
        if u.scheme not in ('http','https') or not u.hostname or u.username:raise ValueError('Invalid printer URL')
        port=u.port or (443 if u.scheme=='https' else 80)
        self.sock=socket.create_connection((u.hostname,port),timeout=8);self.pending=b''
        if u.scheme=='https':self.sock=ssl.create_default_context().wrap_socket(self.sock,server_hostname=u.hostname)
        key=base64.b64encode(os.urandom(16)).decode();path=u.path.rstrip('/')+endpoint
        request=f'GET {path} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n'
        self.sock.sendall(request.encode());reply=b''
        while b'\r\n\r\n' not in reply:
            b=self.sock.recv(4096)
            if not b:raise ConnectionError('Bridge closed during handshake')
            reply+=b
            if len(reply)>65536:raise ValueError('Oversized bridge handshake')
        header,self.pending=reply.split(b'\r\n\r\n',1);lines=header.decode().split('\r\n')
        if ' 101 ' not in lines[0]:raise ConnectionError('Bridge '+lines[0])
        h={k.strip().lower():v.strip() for k,v in (line.split(':',1) for line in lines[1:] if ':' in line)}
        expected=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        if h.get('sec-websocket-accept')!=expected:raise ConnectionError('Invalid bridge handshake')
    def exact(self,n):
        while len(self.pending)<n:
            b=self.sock.recv(max(4096,n-len(self.pending)))
            if not b:raise ConnectionError('Bridge closed')
            self.pending+=b
        b,self.pending=self.pending[:n],self.pending[n:];return b
    def send(self,payload,opcode=1):
        payload=payload if isinstance(payload,bytes) else json.dumps(payload).encode();n=len(payload);mask=os.urandom(4)
        size=bytes([0x80|n]) if n<126 else b'\xfe'+struct.pack('!H',n) if n<65536 else b'\xff'+struct.pack('!Q',n)
        self.sock.sendall(bytes([0x80|opcode])+size+mask+bytes(v^mask[i%4] for i,v in enumerate(payload)))
    def recv(self):
        fragments=b''
        while True:
            first,second=self.exact(2);opcode=first&15;n=second&127
            if n==126:n=struct.unpack('!H',self.exact(2))[0]
            if n==127:n=struct.unpack('!Q',self.exact(8))[0]
            if n>16_000_000:raise ValueError('Oversized bridge frame')
            if second&128:raise ValueError('Server sent a masked bridge frame')
            payload=self.exact(n)
            if opcode==8:raise ConnectionError('Bridge closed')
            if opcode==9:self.send(payload,10);continue
            if opcode==10:continue
            if opcode not in (0,1):raise ValueError('Unexpected bridge frame type')
            fragments+=payload
            if len(fragments)>16_000_000:raise ValueError('Oversized bridge message')
            if first&128:return json.loads(fragments)
    def close(self):
        try:self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:pass
        self.sock.close()

class Recorder:
    def __init__(self,base,path,sensor='adxl345',socket_factory=WebSocket):
        self.base=base;self.path=path;self.sensor=sensor;self.factory=socket_factory
        self.ready=threading.Event();self.stopped=threading.Event();self.condition=threading.Condition()
        self.ws=None;self.thread=None;self.count=0;self.last_time=None;self.failure=None;self.errors=0;self.overflows=0;self.header=None;self.last_received_monotonic=None
    def start(self):
        self.thread=threading.Thread(target=self._record,daemon=True);self.thread.start()
        if not self.ready.wait(10):self.finish();raise ValueError('No valid toolhead samples received; printer test was not started')
        if self.failure:self.finish();raise ValueError(self.failure)
        return self
    def check_ready(self):
        if self.failure:raise ValueError('Toolhead stream failed: '+self.failure)
        if self.stopped.is_set() or not self.thread or not self.thread.is_alive():raise ValueError('Toolhead stream stopped; printer test was not started')
        if self.last_received_monotonic is None or time.monotonic()-self.last_received_monotonic>3:raise ValueError('Toolhead stream has no recent samples; printer test was not started')
        if self.errors or self.overflows:raise ValueError('Toolhead stream reports sample errors/overflows; printer test was not started')
    def _record(self):
        try:
            self.ws=self.factory(self.base)
            params={'response_template':{},'sensor':self.sensor.split(' ',1)[-1]}
            self.ws.send({'id':1,'method':'adxl345/dump_adxl345','params':params})
            answered=False
            with self.path.open('w',newline='',encoding='utf-8') as file:
                writer=csv.writer(file);writer.writerow(['time_klipper_s','x_mm_s2','y_mm_s2','z_mm_s2'])
                while not self.stopped.is_set():
                    msg=self.ws.recv()
                    if msg.get('id')==1:
                        if 'error' in msg:raise ValueError('Toolhead subscription: '+str(msg['error']))
                        self.header=msg.get('result',{}).get('header')
                        if self.header not in (['time','x_accel','y_accel','z_accel'],['time','x_acceleration','y_acceleration','z_acceleration']):raise ValueError('Unexpected toolhead sample header: '+str(self.header))
                        answered=True
                    params=msg.get('params',{})
                    if not isinstance(params,dict) or 'data' not in params:continue
                    for row in params['data']:
                        if not isinstance(row,list) or len(row)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in row):raise ValueError('Invalid toolhead sample')
                        if self.last_time is not None and row[0]<=self.last_time:raise ValueError('Non-increasing toolhead sample time')
                        writer.writerow(row);self.count+=1;self.last_time=row[0]
                        self.last_received_monotonic=time.monotonic()
                    self.errors=max(self.errors,int(params.get('errors',0)));self.overflows=max(self.overflows,int(params.get('overflows',0)))
                    with self.condition:self.condition.notify_all()
                    if answered and self.count:self.ready.set()
        except Exception as exc:
            if not self.stopped.is_set():self.failure=str(exc)
            self.ready.set()
        finally:
            if self.ws:self.ws.close()
    def finish(self,target_print_time=None):
        covered=False
        if target_print_time is not None and self.thread:
            deadline=time.monotonic()+3
            with self.condition:
                while not self.failure and (self.last_time is None or self.last_time<target_print_time) and time.monotonic()<deadline:self.condition.wait(.1)
                covered=self.last_time is not None and self.last_time>=target_print_time
        self.stopped.set()
        if self.ws:self.ws.close()
        if self.thread:self.thread.join(9)
        if self.thread and self.thread.is_alive():self.failure='Toolhead recorder did not close cleanly'
        return {'sensor':self.sensor,'time_domain':'klipper_print_time','units':'mm/s^2','sample_count':self.count,'header':self.header,'errors':self.errors,'overflows':self.overflows,'failure':self.failure,'motion_tail_covered':covered,'last_sample_time':self.last_time,'target_print_time':target_print_time,'synchronized_to_pi':False}
