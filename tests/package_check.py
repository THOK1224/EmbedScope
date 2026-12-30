"""启动打包后的窗口和独立 MCP。仅使用隔离目录和模拟目标，自动关闭自己的窗口。"""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import win32gui
import win32process
from mcp.client import ClientSession
from mcp.client.stdio import stdio_client,StdioServerParameters

ROOT=Path(__file__).resolve().parents[1]
DIST=ROOT/'dist/EmbedScope'
MCP=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else DIST/'mcp/embedscope_mcp.exe'


async def _exercise(home):
    cfg=StdioServerParameters(command=str(MCP),env=dict(EMBEDSCOPE_HOME=str(home)))
    async with stdio_client(cfg) as streams:
        async with ClientSession(*streams) as c:
            version=(await c.initialize()).protocol_version
            tools=(await c.list_tools()).tools
            assert len(tools)==23
            async def tool(method,**args):
                result=(await c.call_tool(method,args)).structured_content
                assert result['status']=='ok',result
                return result
            st=await tool('device_status')
            assert st['probe']['id']=='sim1' and st['cpu']=='running',st
            s=st['session']
            r=await tool('register_read',session=s,name='DEMO.CTRL')
            assert r['rows'][0]['raw']==4
            assert (await tool('memory_read',session=s,address='0x20000000',count=1))['rows'][0]['raw']==0
            print('MCP',MCP,version,len(tools),st['target'])
            evidence=[]
            cases=[([dict(address=0x20000100)],1),
                   ([dict(name='DEMO.CTRL.MODE'),dict(name='DEMO.CTRL.ENABLE')],1),
                   ([dict(address=0x20000100+i*4,alias=name) for i,name in enumerate(['目标转速','实际转速','PWM'])],10)]
            for channels,seconds in cases:
                r=await tool('monitor_start',session=s,period_ms=20,duration_s=seconds,channels=channels)
                task=r['id']
                await asyncio.sleep(seconds+.25)
                summary=await tool('monitor_data',task=task)
                j=summary['job']
                assert j['state']=='stopped' and j['count']>0 and j['failed']==0
                print(len(channels),seconds,{k:j[k] for k in ('actual_ms','max_ms','count','missed','failed')})
                result=await tool('monitor_data',task=task,samples=True,limit=1000)
                for a,b in zip(summary['channels'],result['channels']):
                    assert a['stats']==b['stats']
                    assert len(b['rows'])==b['total']
                    assert a['stats']['valid']==sum(x['status']=='ok' for x in b['rows'])
                log=await tool('log_query',task=task,kind='io',limit=1000)
                assert log['rows']
                evidence.append(dict(samples=result,io=log['rows']))
            a=await tool('snapshot_create',session=s,items=[dict(name='DEMO.CTRL')])
            b=await tool('snapshot_create',session=s,items=[dict(name='DEMO.CTRL')])
            diff=await tool('snapshot_diff',first=a['id'],second=b['id'])
            assert diff['rows'][0]['mask']==0
            (ROOT/'local/simulation.json').write_text(json.dumps(evidence,ensure_ascii=False),encoding='utf8')


def run():
    runtime=DIST/'_internal/runtime'
    exe=runtime/'bin/openocd.exe'
    check=subprocess.run([str(exe),'-s',str(runtime/'share/openocd/scripts'),'-f','interface/cmsis-dap.cfg',
        '-c','transport select swd','-c','set stm_chain 0','-c','proc init {} {}','-f',str(runtime/'attach.cfg'),
        '-c','shutdown'],capture_output=True,timeout=10)
    assert not check.returncode,check.stderr
    print(check.stderr.decode().splitlines()[0])
    with tempfile.TemporaryDirectory(prefix='EmbedScope with spaces ') as temp:
        home=Path(temp)
        si=subprocess.STARTUPINFO()
        si.dwFlags|=subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow=subprocess.SW_HIDE
        proc=subprocess.Popen([str(DIST/'EmbedScope.exe'),'--demo'],cwd=home,
            env=dict(os.environ,EMBEDSCOPE_HOME=temp),startupinfo=si)
        try:
            end=time.monotonic()+30
            while not (home/'endpoint.json').exists():
                assert proc.poll() is None and time.monotonic()<end,'GUI 启动失败'
                time.sleep(.1)
            time.sleep(1)
            asyncio.run(_exercise(home))
        finally:
            def close_window(hwnd,_):
                if win32process.GetWindowThreadProcessId(hwnd)[1]==proc.pid and win32gui.GetWindowText(hwnd).startswith('EmbedScope'):
                    win32gui.PostMessage(hwnd,0x10,0,0)
                return True
            win32gui.EnumWindows(close_window,None)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait()
                raise
        assert proc.returncode==0
        with closing(sqlite3.connect(home/'history.sqlite')) as db:
            events=[json.loads(x[0])['op'] for x in db.execute('select payload from events')]
            assert {'connect','disconnect','MCP open','MCP close','shutdown'}.issubset(events)
        print('GUI normal exit, history OK')


if __name__=='__main__':
    run()
