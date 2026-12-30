"""Windows 探针、OpenOCD Tcl RPC 与离线测试设备。"""
import json
import math
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import deque

ROOT = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
RUNTIME = ROOT / 'runtime'
EXE = RUNTIME / 'bin/openocd.exe'
SCRIPTS = RUNTIME / 'share/openocd/scripts'
F4 = ['STM32F405', 'STM32F407', 'STM32F415', 'STM32F417']
F1 = ['STM32F103C8', 'STM32F103CB']
TARGETS = ['自动', *F4, *F1, 'HC32F460']
DRIVERS = {'ST-Link': 'stlink', 'J-Link': 'jlink', 'DAPLink': 'cmsis-dap'}
RAM = 0x20000000
DEMO = '模拟 • Cortex-M4'
RAM_SIZE = {**dict.fromkeys(F1, 20*1024), **dict.fromkeys(F4, 128*1024), 'HC32F460':65536, DEMO:65536}


def probes():
    """只枚举 USB 设备，避免占用探针。"""
    cmd = r"""Get-CimInstance Win32_PnPEntity | Where-Object {
    $_.PNPDeviceID -like 'USB\VID_*' -and ($_.PNPDeviceID -match 'VID_0483&PID_37|VID_1366|VID_0D28&PID_0204' -or $_.Name -match 'ST-?Link|J-?Link|CMSIS.DAP|DAPLink')
    } | Select-Object PNPDeviceID,Name,Status | ConvertTo-Json -Compress"""
    rows = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', cmd],
                                   creationflags=subprocess.CREATE_NO_WINDOW, timeout=12).decode('mbcs', 'replace')
    data = json.loads(rows or '[]')
    result = []
    for row in data if isinstance(data, list) else [data]:
        uid = row['PNPDeviceID']
        model = 'ST-Link' if 'VID_0483' in uid else 'J-Link' if 'VID_1366' in uid else 'DAPLink'
        serial = uid.split('\\')[-1]
        if '&MI_' in uid and any(x['model'] == model and '&MI_' not in x['id'] for x in result):
            continue
        result.append(dict(id=uid, model=model, serial=serial, state=row['Status'], protocols=['swd', 'jtag']))
    return [x for x in result if '&MI_' not in x['id'] or not any(
        y['model'] == x['model'] and '&MI_' not in y['id'] for y in result)]


class Simulator:
    def __init__(self, probe, protocol, speed, target):
        self.cpu = 'halted' if probe['id'] == 'sim2' else 'running'
        self.target = DEMO
        self.evidence = '软件模拟，无物理目标'
        self.candidates = [DEMO]
        self.level = '型号已确认' if target in ('自动', DEMO) else '与手选冲突'
        self.mem = bytearray(65536)
        self.regs = {0x40000000: 4, 0x40000004: 7, 0x40000008: 3, 0x4000000C: 0}
        self.trace = deque(maxlen=4096)
        self.start = time.monotonic()
        self.version = 'Simulator 1'

    def read(self, addr, width):
        self.trace.append(('r', addr, width))
        if addr in self.regs:
            v = self.regs[addr]
            if addr == 0x40000004:
                self.regs[addr] = 0
            return v
        pos = addr - RAM
        if 0x100 <= pos < 0x10c and self.cpu == 'running':
            t = time.monotonic() - self.start
            for i, v in enumerate([1500, int(1490+120*math.sin(t*4)), int(50+24*math.cos(t*4))]):
                self.mem[256+i*4:260+i*4] = v.to_bytes(4, 'little')
        return int.from_bytes(self.mem[pos:pos+width//8], 'little')

    def write(self, addr, width, value):
        self.trace.append(('w', addr, width, value))
        if addr in self.regs:
            self.regs[addr] = self.regs[addr] & ~value if addr == 0x40000008 else value
        else:
            self.mem[addr-RAM:addr-RAM+width//8] = value.to_bytes(width//8, 'little')

    def poll(self):
        return self.cpu

    def control(self, action):
        self.cpu = 'halted' if action == 'halt' else 'running'
        return self.cpu

    def close(self):
        self.cpu = 'offline'


class OpenOcd:
    """只启动本包实例。通过随机会话标识检测端口误连。"""
    def __init__(self, probe, protocol, speed, target):
        driver = DRIVERS[probe['model']]
        interface = SCRIPTS / f'interface/{driver}.cfg'
        for f in [EXE, interface, SCRIPTS/'target/swj-dp.tcl', RUNTIME/'attach.cfg']:
            if not f.is_file():
                raise FileNotFoundError(str(f))
        serial = probe['serial']
        if not re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', serial):
            raise ValueError('未获取可选取的 USB 序列号，检查驱动及设备标识')
        if protocol not in ('swd', 'jtag') or not 1 <= speed <= 50000:
            raise ValueError('协议或速率无效')
        if protocol == 'jtag' and target == '自动':
            raise ValueError('JTAG 链需要先选择目标型号')
        with socket.socket() as tmp:
            tmp.bind(('127.0.0.1', 0))
            port = tmp.getsockname()[1]
        nonce = secrets.token_hex(16)
        args = [str(EXE), '-s', str(SCRIPTS), '-c', 'bindto 127.0.0.1',
                '-c', 'gdb port disabled', '-c', 'telnet port disabled', '-c', f'tcl port {port}',
                '-f', str(interface), '-c', f'adapter serial {serial}', '-c', f'transport select {protocol}',
                '-c', f'adapter speed {speed}', '-c', f'set stm_chain {int(target.startswith("STM"))}',
                '-c', f'set scope_token {nonce}', '-f', str(RUNTIME/'attach.cfg')]
        self.lines = deque(maxlen=40)
        self.proc = subprocess.Popen(args, cwd=RUNTIME, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        self.sock = None
        self.owned = False
        self.buffer = b''
        threading.Thread(target=self._drain, daemon=True).start()
        try:
            end = time.monotonic()+9
            while time.monotonic() < end and self.proc.poll() is None:
                try:
                    self.sock = socket.create_connection(('127.0.0.1', port), .3)
                    break
                except OSError:
                    time.sleep(.05)
            if not self.sock:
                raise ConnectionError('OpenOCD 启动失败或 RPC 超时')
            self.sock.settimeout(2)
            if self._rpc('set scope_token') != nonce:
                raise ConnectionError('端口被其他实例占用')
            self.owned = True
            self.version = self._rpc('version')
            self.cpu = self.poll()
            core = self.read(0xe000ed00, 32)
            self.evidence = f'CPUID={core:#010x}'
            self.candidates = []
            self.target, self.level = '未知', '未知'
            part = (core >> 4) & 0xfff
            if part not in (0xc23,0xc24):
                if target != '自动':
                    self.level = '与手选冲突'
                return
            self.target, self.level = ('Cortex-M3' if part==0xc23 else 'Cortex-M4'), '仅确认内核'
            try:
                chip = self.read(0xe0042000, 32) & 0xfff
                self.evidence += f' DBGMCU={chip:#05x}'
            except ValueError:
                chip = None
            if (chip,part) in ((0x413,0xc24),(0x410,0xc23)):
                self.candidates = F4 if chip==0x413 else F1
                self.target, self.level = ('STM32F4' if chip==0x413 else 'STM32F1 中容量'), '有多个候选'
                if target != '自动':
                    self.level = '与手选冲突'
                    if target in self.candidates:
                        self.target, self.level = target, '型号已确认'
                        self.evidence += ' + 手选'
            elif target.startswith('STM'):
                self.level = '与手选冲突' if chip else '未知'
            elif target == 'HC32F460' and (part!=0xc24 or chip not in (None,0,0xfff)):
                self.level = '与手选冲突'
            elif target == 'HC32F460':
                self.evidence += ' · 待人工核对型号，未验证厂商 ID'
                self.target, self.level = target, '需人工核对'
        except Exception as exc:
            self.close()
            raise ConnectionError(f'{exc}。请检查占用、驱动、供电、接线、速率及型号。\n' +
                                  '\n'.join(list(self.lines)[-12:])) from exc

    def _drain(self):
        for line in self.proc.stdout:
            self.lines.append(line.decode(errors='replace').strip())

    def _rpc(self, cmd):
        try:
            self.sock.sendall(('if {[catch {' + cmd + '} msg]} {format "ERR %s" $msg} else {format "OK %s" $msg}\x1a').encode())
            while b'\x1a' not in self.buffer:
                part = self.sock.recv(4096)
                if not part or len(self.buffer) > 65536:
                    raise ConnectionError('RPC 连接断开或响应异常')
                self.buffer += part
            raw, self.buffer = self.buffer.split(b'\x1a', 1)
            reply = raw.decode(errors='replace')
        except OSError as exc:
            raise ConnectionError(f'OpenOCD RPC: {exc}') from exc
        if not reply.startswith('OK '):
            raise ValueError(reply or 'RPC 空响应')
        return reply[3:].strip()

    def read(self, addr, width):
        return int(self._rpc(f'read_memory {addr:#x} {width} 1'), 0)

    def write(self, addr, width, value):
        self._rpc(f'write_memory {addr:#x} {width} {{{value:#x}}}')

    def poll(self):
        try:
            self._rpc('poll')
            state = self._rpc('scope.cpu curstate')
            if state not in ('running', 'halted'):
                raise ConnectionError('CPU 状态异常 ' + state)
            self.read(0xe000ed00, 32)
            return state
        except ValueError as exc:
            raise ConnectionError(str(exc)) from exc

    def control(self, action):
        self._rpc({'halt': 'halt', 'resume': 'resume', 'reset': 'reset run'}[action])
        return self.poll()

    def close(self):
        if self.sock:
            if self.owned:
                try:
                    self.sock.sendall(b'shutdown\x1a')
                except OSError:
                    pass
            self.sock.close()
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait()
        self.proc.stdout.close()
