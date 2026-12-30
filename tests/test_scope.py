"""无硬件回归。仅连接 sim1/sim2，不访问真实探针。"""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
from core import Core
from backend import RAM,OpenOcd,RUNTIME,EXE,SCRIPTS
from history import stats
from descriptions import parse_file
from service import Service


class Scope(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.home=Path(self.temp.name)
        self.core=Core(self.home)
        self.core.clients.add('test')
        self.connect()

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def connect(self,probe='sim1',target='自动'):
        result=self.core.call('device_connect',dict(probe=probe,protocol='swd',speed_khz=1000,target=target))
        self.assertEqual(result['status'],'ok',result)
        self.dev=self.core.device

    def run_op(self,tool,**p):
        if tool!='log_query':
            p['session']=self.core.session
        return self.core.call(tool,p,'test')

    def test_session(self):
        self.assertEqual(self.core.cpu,'running')
        old=self.core.session
        self.core.disconnect('拔线')
        self.connect('sim2','STM32F407')
        self.assertEqual(self.core.cpu,'halted')
        self.assertEqual(self.core.level,'与手选冲突')
        self.assertEqual(self.run_op('memory_write',address=RAM,values=[5])['status'],'denied')
        self.assertEqual(self.core.call('memory_read',dict(address=RAM,session=old))['status'],'stale')
        self.assertFalse(self.dev.trace)

    def test_guard(self):
        items=[dict(name='DEMO.EVENT'),dict(address=0x4000000c),dict(name='DEMO.CTRL')]
        for op in ('batch_read','snapshot_create'):
            r=self.run_op(op,items=items)
            self.assertEqual([x['status'] for x in r['rows']],['skipped','skipped','ok'])
        self.assertTrue(all(t[1]==0x40000000 for t in self.dev.trace))
        self.assertEqual(self.run_op('monitor_start',period_ms=1,channels=items)['status'],'denied')
        req=self.run_op('memory_read',address=0x40000004)
        self.assertEqual(req['status'],'pending')
        self.core.decide(req['request'],False)
        self.assertEqual(self.dev.regs[0x40000004],7)
        for addr in (RAM-1,RAM+65536,0x8000000,0x40023c10,0x1fffc000,0xffffffff):
            self.assertIn(self.run_op('batch_write',items=[dict(address=RAM,value=0),dict(address=addr,value=1)])['status'],('denied','invalid'))
        self.assertFalse(any(t[0]=='w' for t in self.dev.trace))

    def test_register(self):
        req=self.run_op('register_write',name='DEMO.CTRL.MODE',value=2)
        self.assertEqual(req['preview'][0]['bus'],6)
        self.dev.regs[0x40000000]=5
        self.assertEqual(self.core.decide(req['request'],True)['status'],'stale')
        self.assertEqual(self.run_op('register_write',name='DEMO.CTRL',value=9)['status'],'denied')
        req=self.run_op('register_write',name='DEMO.FLAGS.ERR',value=1)
        self.dev.trace.clear()
        self.core.decide(req['request'],True)
        self.assertEqual(list(self.dev.trace),[('w',0x40000008,32,2)])
        self.assertEqual(self.dev.regs[0x40000008],1)

    def test_grants(self):
        def write(addr):
            return self.run_op('memory_write',address=addr,values=[0x1234])
        req=write(RAM)
        self.core.decide(req['request'],True,60)
        self.assertEqual(write(RAM)['status'],'ok')
        self.assertEqual(write(RAM+4)['status'],'pending')
        self.assertEqual(self.run_op('memory_write',address=RAM,width=16,values=[2])['status'],'pending')
        self.assertEqual(self.run_op('memory_read',address=RAM,width=8,count=2)['rows'][0]['raw'],0x34)
        self.core.disconnect('切换')
        self.connect()
        self.assertEqual(write(RAM)['status'],'pending')
        self.assertFalse(any(t[0]=='w' for t in self.dev.trace))

    def test_unknown(self):
        original=self.dev.write
        def lost(*args):
            original(*args)
            raise TimeoutError('lost')
        self.dev.write=lost
        key=self.run_op('memory_write',address=RAM,values=[3])['request']
        self.assertEqual(self.core.decide(key,True)['status'],'unknown')
        self.assertEqual(self.run_op('request_status',request=key)['status'],'unknown')
        self.core.decide(key,True)
        self.assertEqual(sum(t[0]=='w' for t in self.dev.trace),1)
        self.assertFalse(self.core.device)

    def test_file(self):
        path=self.home/'symbols.axf'
        subprocess.run(['arm-none-eabi-gcc','-mcpu=cortex-m4','-mthumb','-g','-O0','-nostdlib',
            '-Wl,-Ttext=0x08000000,-Tdata=0x20000000,-e,fixture_read',str(ROOT/'tests/fixture.c'),
            str(ROOT/'tests/second.c'),'-o',str(path)],check=True)
        self.core.activate('ELF',parse_file(path))
        self.assertEqual(self.core.bind(dict(name='MotorHandler.speed'))['address'],RAM+4)
        self.assertEqual(self.core.bind(dict(name='AdcBuffer[2]'))['address'],RAM+16)
        for name in ('AdcBuffer[5]','LocalValue','MotorHandler.invalid'):
            with self.assertRaises(ValueError):
                self.core.bind(dict(name=name))
        task=self.run_op('monitor_start',channels=[dict(name='AdcBuffer[2]')],period_ms=10)
        self.core.activate('ELF')
        self.assertEqual(self.core.jobs[task['id']]['state'],'stopped')
        for content in (b'not supported',b'\x7fELF',b'<device><peripherals>'):
            path.write_bytes(content)
            with self.assertRaises(Exception):
                parse_file(path)
        path.write_bytes((RUNTIME/'demo.svd').read_bytes())
        self.assertEqual(parse_file(path)['count'],4)

    def test_merge(self):
        channels=[dict(name='DEMO.CTRL.'+field) for field in ('MODE','ENABLE')]
        with self.core.lock:
            a=self.run_op('monitor_start',channels=channels,period_ms=1000)
            b=self.core.call('monitor_start',dict(channels=[dict(address=0x40000000)],period_ms=1000,session=self.core.session))
            for j in self.core.jobs.values():
                j['_due']=time.monotonic()
            self.core.sample(time.monotonic())
            self.assertEqual(len(self.dev.trace),1)
            arrays=[self.core.jobs[x['id']]['_rows'][0] for x in (a,b)]
            self.assertEqual(arrays[0][0]['time'],arrays[1][0]['time'])
        res=stats([dict(time=i,status='ok' if x else 'error',value=x) for i,x in enumerate([2,4,None,6])])
        self.assertEqual([res[k] for k in ('valid','missing','minimum','maximum','average','peak')],[3,1,2,6,4,4])

    def test_trigger(self):
        task=self.run_op('monitor_start',channels=[dict(address=RAM)],period_ms=8,
                         trigger=dict(op='above',channel=0,threshold=3,pre_s=.01,post_s=.02,stop=True))
        time.sleep(.06)
        self.dev.write(RAM,32,7)
        time.sleep(.1)
        r=self.run_op('monitor_data',task=task['id'],samples=True,clip=0)
        self.assertEqual(len(r['job']['events']),1)
        self.assertEqual(r['job']['state'],'stopped')
        self.assertGreater(r['channels'][0]['stats']['valid'],1)

    def test_snap_logs(self):
        def snap():
            return self.run_op('snapshot_create',items=[dict(name='DEMO.CTRL'),dict(name='DEMO.EVENT')])['id']
        a=snap()
        self.dev.regs[0x40000000]=6
        b=snap()
        self.core.disconnect('offline')
        rows=self.run_op('snapshot_diff',first=a,second=b)['rows']
        self.assertEqual(rows[0]['mask'],2)
        self.assertEqual(rows[0]['bits'],[1])
        self.assertNotIn('mask',rows[1])
        self.core.journal.queue.join()
        self.assertTrue(self.run_op('log_query',source='AI',op='READ',request=a)['rows'])

    def test_limits_and_loss(self):
        self.core.capacity=3
        original=self.dev.read
        def slow(a,w):
            time.sleep(.016)
            return original(a,w)
        self.dev.read=slow
        key=self.run_op('monitor_start',channels=[dict(address=RAM)],period_ms=2)['id']
        time.sleep(.14)
        j=self.run_op('monitor_stop',task=key)
        self.assertGreater(j['missed'],0)
        self.assertTrue(j['truncated'])
        seen=len(self.dev.trace)
        time.sleep(.05)
        self.assertEqual(seen,len(self.dev.trace))
        latest=self.run_op('monitor_data',task=key)['channels'][0]['latest']
        self.assertTrue(latest['stale'])
        def dropped(*args):
            raise ConnectionError('模拟掉线')
        self.dev.read=dropped
        key=self.run_op('monitor_start',channels=[dict(address=RAM)],period_ms=2)['id']
        time.sleep(.1)
        data=self.run_op('monitor_data',task=key)
        self.assertEqual(data['job']['state'],'stopped')
        self.assertEqual(data['channels'][0]['stats']['missing'],1+data['job']['missed'])
        self.assertFalse(self.core.device)
        self.connect()
        self.assertEqual(self.run_op('memory_read',address=RAM)['status'],'ok')

    def test_f1_map(self):
        self.core.target='STM32F103C8'
        self.assertEqual(self.core.status()['ram'][1],0x20004fff)
        with self.assertRaises(PermissionError):
            self.core.bind(dict(address=RAM+20480))
        self.assertEqual(self.core.bind(dict(address=RAM+20476))['width'],32)
        path=Path(r'O:\SCM\Keil5\ARM\PACK\Keil\STM32F1xx_DFP\2.2.0\SVD\STM32F103xx.svd')
        if path.exists():
            self.core.activate('SVD',parse_file(path))
            self.assertEqual(self.core.bind(dict(name='GPIOA.ODR.ODR0',value=1),True)['address'],0x4001080c)
            for name in ('GPIOA.IDR','GPIOA.BRR','GPIOA.LCKR','FLASH.CR'):
                with self.assertRaises(PermissionError):
                    self.core.bind(dict(name=name,value=1),True)
        self.assertFalse(self.dev.trace)

    def test_rpc(self):
        a,b=socket.socketpair()
        try:
            dev=OpenOcd.__new__(OpenOcd)
            dev.sock=a
            dev.buffer=b''
            b.sendall(b'OK 0x00000004\x1aERR denied\x1a')
            self.assertEqual(dev.read(RAM,32),4)
            with self.assertRaises(ValueError):
                dev.read(RAM,32)
        finally:
            a.close()
            b.close()
        for driver in ('stlink','cmsis-dap','jlink'):
            for transport in ('jtag','swd'):
                cmd=[str(EXE),'-s',str(SCRIPTS),'-f',f'interface/{driver}.cfg','-c','transport select '+transport,
                     '-c','set stm_chain 1','-c','proc init {} {}','-f',str(RUNTIME/'attach.cfg'),'-c','shutdown']
                r=subprocess.run(cmd,capture_output=True,timeout=5)
                self.assertEqual(r.returncode,0,r.stderr)

    def test_mcp(self):
        from mcp.client import ClientSession
        from mcp.client.stdio import stdio_client,StdioServerParameters
        service=Service(self.core)
        async def check():
            cfg=StdioServerParameters(command=sys.executable,args=[str(ROOT/'mcp/embedscope_mcp.py')],
                env=dict(EMBEDSCOPE_HOME=str(self.home),LOCALAPPDATA=os.environ['LOCALAPPDATA']))
            async with stdio_client(cfg) as streams:
                async with ClientSession(*streams) as c:
                    await c.initialize()
                    self.assertEqual(len((await c.list_tools()).tools),23)
                    async def tool(name,**args):
                        return (await c.call_tool(name,args)).structured_content
                    sid=(await tool('device_status'))['session']
                    j=await tool('monitor_start',session=sid,period_ms=10,channels=[dict(address=RAM)])
                    await asyncio.sleep(.1)
                    self.assertGreater((await tool('monitor_data',task=j['id']))['channels'][0]['stats']['valid'],1)
                    req=await tool('memory_write',session=sid,address=RAM,values=[42])
                    self.assertEqual(req['status'],'pending')
                    return req['request']
        try:
            key=asyncio.run(check())
            time.sleep(.15)
            self.assertEqual(self.core.requests[key]['status'],'denied')
            self.assertEqual(self.dev.read(RAM,32),0)
        finally:
            service.close()


if __name__=='__main__':
    unittest.main()
