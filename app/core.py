"""桌面端唯一设备会话。AI 只可进入 call，批准、映射与授权仅在本地执行。"""
from collections import defaultdict
from copy import deepcopy
import re
import threading
import time
import uuid
from access import Access, decode, hx
from backend import DEMO, TARGETS, RAM, RAM_SIZE, RUNTIME, Simulator, OpenOcd, probes
from descriptions import parse_file, number
from history import Journal
from sampling import Sampling, summary, page

READS = ('memory_read','register_read','variable_read','batch_read','snapshot_create')
WRITES = ('memory_write','register_write','batch_write')
CONTROL = ('device_connect','device_disconnect','cpu_control','device_confirm')
SIM = [dict(id='sim'+str(i), model='模拟设备', serial=f'DEMO-0{i}', state=state, protocols=['swd','jtag'])
       for i,state in ((1,'running'),(2,'halted'))]


def uid():
    return uuid.uuid4().hex[:16]


class Core(Access, Sampling):
    def __init__(self, home):
        home.mkdir(exist_ok=True, parents=True)
        self.home = home
        self.lock = threading.RLock()
        self.journal = Journal(home)
        self.session = ''
        self.target, self.level, self.cpu = '未连接', '未知', 'offline'
        self.connection, self.clients, self.devices = {}, set(), []
        self.jobs, self.requests, self.grants = {}, {}, []
        self.cancelled = set()
        self.files, self.regs, self.symbols = {}, {}, {}
        self.by_address = defaultdict(list)
        self.device = None
        self.capacity = 10000
        self.closing = False
        self.error = ''
        self.generation = 0
        self.write_count = 0
        self.snapshot_seq = 0
        self.log('startup')
        self.worker = threading.Thread(target=self._loop, daemon=True)
        self.worker.start()

    @property
    def mapping(self):
        return {k:v['digest'] for k,v in self.files.items()}

    def log(self, op, source='系统', status='ok', kind='system', **extra):
        self.journal.put(self.session, op, source, status, kind, **extra)

    def _loop(self):
        check = 0
        while not self.closing:
            delay = .03
            with self.lock:
                now = time.monotonic()
                self.grants[:] = [g for g in self.grants if g['expires']>now]
                for key, r in list(self.requests.items()):
                    if r['status'] not in ('pending','executing') and now-r['expires']>3600:
                        self.requests.pop(key,None)
                        self.cancelled.discard(key)
                    if r['status'] == 'pending' and now >= r['expires']:
                        self._reject(key, 'timeout')
                try:
                    if self.device:
                        if now >= check:
                            self.cpu = self.device.poll()
                            check = now+.8
                        self.sample(now)
                        for j in self.jobs.values():
                            if j['state'] == 'running':
                                delay = min(delay, j['_due']-time.monotonic())
                except Exception as exc:
                    self.disconnect(str(exc), True)
            time.sleep(max(.001, delay))

    def close(self):
        self.closing = True
        self.worker.join()
        with self.lock:
            self.disconnect('退出')
            self.log('shutdown')
            self.journal.close()

    def invalidate(self, reason):
        self.generation += 1
        self.revoke(reason=reason)
        for job in self.jobs.values():
            self.stop_job(job, reason)

    def disconnect(self, reason, failed=False):
        self.invalidate(reason)
        dev, self.device = self.device, None
        if dev:
            dev.close()
            self.log('disconnect', status='error' if failed else 'ok', reason=reason)
        self.error = reason if failed else ''
        self.session, self.connection = '', {}
        self.target, self.level, self.cpu = '未连接', '未知', 'error' if failed else 'offline'
        self.files, self.regs, self.symbols = {}, {}, {}
        self.by_address.clear()

    def activate(self, kind, file=None):
        with self.lock:
            if file:
                model = file['model'].upper()
                if kind == 'ELF' and model != 'EM_ARM 32 LE':
                    raise ValueError('只支持 32 位小端 ARM ELF')
                if kind == 'ELF' and self.level=='型号已确认':
                    for s in file['items'].values():
                        if RAM <= s['address'] < 0x30000000 and s['address']+s['size'] > RAM+RAM_SIZE[self.target]:
                            raise ValueError(f"{s['name']} 的地址超出当前已核对的 SRAM 范围")
                if kind == 'SVD' and self.device:
                    if (self.target == DEMO) != (model == 'EMBEDSCOPE DEMO'):
                        raise ValueError('模拟与实机映射冲突')
                    if self.target == DEMO and file['digest'] != parse_file(RUNTIME/'demo.svd')['digest']:
                        raise ValueError('模拟设备仅使用随包寄存器映射')
                    if self.target != DEMO:
                        part = re.match(r'(STM32F\d{3}|HC32F\d{3})', model)
                        if (part and not self.target.startswith(part.group()) or model[:2] != self.target[:2]
                            or self.target.startswith('STM') and not model.startswith(self.target[:7])
                            or self.target.startswith('HC') and not model.startswith('HC32F460')):
                            raise ValueError('目标与 SVD 名称冲突')
                if kind == 'SVD' and any(RAM <= r['address'] < RAM+0x20000 for r in file['items'].values()):
                    raise ValueError('SVD 外设与 RAM 地址冲突')
            self.invalidate('文件映射变化，需重新绑定')
            if file:
                self.files[kind] = file
            else:
                self.files.pop(kind, None)
            self.regs = self.files.get('SVD',{}).get('items',{})
            self.symbols = self.files.get('ELF',{}).get('items',{})
            self.by_address.clear()
            for reg in self.regs.values():
                self.by_address[reg['address']].append(reg)
            self.log('mapping', files=self.mapping, note=file['note'] if file else '已卸载')

    def _connect(self, p):
        if self.device:
            raise ValueError('已有目标，请先明确断开')
        probe = next((x for x in self.devices+SIM if x['id'] == p['probe']), None)
        if not probe:
            raise ValueError('请刷新并选择探针')
        speed, protocol, target = number(p['speed_khz']), p['protocol'], p.get('target','自动')
        if target not in TARGETS or protocol not in ('swd','jtag') or not 1 <= speed <= 50000:
            raise ValueError('目标、协议或配置速率无效')
        cls = Simulator if probe in SIM else OpenOcd
        dev = cls(probe, protocol, speed, target)
        self.invalidate('新设备会话')
        self.device, self.session, self.error = dev, uid(), ''
        self.target, self.level, self.cpu = dev.target, dev.level, dev.cpu
        self.connection = dict(probe=probe, protocol=protocol, speed_khz=speed, candidates=dev.candidates,
                               evidence=dev.evidence, backend=dev.version)
        previous = self.files
        self.files, self.regs, self.symbols = {}, {}, {}
        self.by_address.clear()
        if cls == Simulator:
            self.activate('SVD', parse_file(RUNTIME/'demo.svd'))
        for kind,file in previous.items():
            if self.level == '型号已确认' and kind not in self.files:
                try:
                    self.activate(kind, file)
                except ValueError as exc:
                    self.log('mapping', status='error', error=str(exc))
        self.log('connect', target=self.target, level_match=self.level, **self.connection)
        return self.status()

    def status(self):
        return dict(session=self.session,target=self.target, level=self.level,cpu=self.cpu, **self.connection,
                    mapping=self.mapping, files=[{k:v for k,v in f.items() if k!='items'} for f in self.files.values()],
                    clients=len(self.clients), running=[k for k,j in self.jobs.items() if j['state']=='running'],
                    error=self.error or self.journal.error, policy='安全读，写入和控制需本机批准',
                    ram=[RAM,RAM+RAM_SIZE[self.target]-1]
                    if self.level=='型号已确认' else None)

    # ========================【第 2 层】统一总线操作 ========================
    def _specs(self, op, p):
        if op.startswith('memory_'):
            values = p.get('values', [p.get('value')])
            count = len(values) if op in WRITES else number(p.get('count',1))
            width, addr = number(p.get('width',32)), number(p['address'])
            if not 1 <= count <= 4096 or width not in (8,16,32) or addr+count*(width//8)>2**32:
                raise ValueError('单次范围 1~4096 项，请检查位宽与边界')
            return [dict(address=addr+i*(width//8),width=width,value=values[i] if op in WRITES else None)
                    for i in range(count)]
        items = p['items'] if op.startswith('batch_') or op=='snapshot_create' else [p]
        if not isinstance(items,list) or not 1 <= len(items) <= 4096:
            raise ValueError('操作列表需要 1~4096 项')
        return items

    def _read(self, item, source, request, purpose='READ'):
        t = time.perf_counter()
        addr, width = item['address'], item['width']
        r = dict(name=item['name'], address=addr, width=width, status='ok')
        try:
            raw = self.device.read(addr,width)
            r.update(raw=raw, value=decode(raw,item), fields={
                k:(raw >> f['shift']) & ((1<<f['bits'])-1) for k,f in item['fields'].items()})
        except (ValueError, OSError) as exc:
            r.update(status='error',error=str(exc))
            if isinstance(exc,OSError):
                raise
        finally:
            r['time'] = time.time()
            self.log(purpose,source,kind='io',request=request,elapsed_ms=(time.perf_counter()-t)*1000,
                     length=width//8, **r)
        return r

    def _reads(self, op, items, p, source, request):
        start, rows, cache = time.time(), [], {}
        info = self.status()
        for item in items:
            if 'error' in item:
                rows.append(item)
                self.log('READ',source,kind='io',request=request,**item)
                continue
            if self.closing or request in self.cancelled:
                rows.append(dict(status='cancelled',name=item['name'],address=item['address'],width=item['width']))
                continue
            key = item['address'], item['width']
            if key in cache:
                r = dict(cache[key],name=item['name'])
                if r['status']=='ok':
                    r['value'] = decode(r['raw'],item)
            else:
                try:
                    r = self._read(item,source,request)
                except OSError as exc:
                    r = dict(name=item['name'],address=key[0],width=key[1],status='error',error=str(exc),time=time.time())
                    self.cancelled.add(request)
                    self.disconnect(str(exc),True)
                cache[key] = r
            rows.append(r)
        status = 'ok' if all(r['status']=='ok' for r in rows) else 'partial' if any(r['status']=='ok' for r in rows) else 'failed'
        if op=='snapshot_create':
            snap = dict(id=request,session=info['session'],target=info['target'],probe=info['probe'],
                        cpu=info['cpu'],mapping=info['mapping'],note=str(p.get('note',''))[:256],start=start,end=time.time(),
                        rows=rows,status=status)
            self.journal.save(snap)
            self.snapshot_seq += 1
            self.log(op,source,status,request=request)
            return snap
        return dict(rows=rows,status=status,session=info['session'],target=info['target'])

    def _prepare(self, items, source, request):
        seen = set()
        for item in items:
            area = set(range(item['address'],item['address']+item['width']//8))
            if seen & area:
                raise ValueError('批次含重叠写入，请合并后提交')
            seen |= area
        for item in items:
            if self.closing or request in self.cancelled:
                raise PermissionError('已取消写入')
            old = None
            if item['mode'] != 'oneToClear':
                read = self._read(item,source,request,'BASE')
                if read['status'] != 'ok':
                    raise ValueError('安全基值读取失败')
                old = read['raw']
                item['observed'] = read['time']
            val = self.preview(item,old)
            item.update(old=old, bus=val, changed=old^val if old is not None else val)

    def _writes(self, r):
        rows, bad = [], ''
        request, source = r['request'],r['source']
        for item in r['items']:
            addr, width, val = item['address'],item['width'],item['bus']
            row = dict(name=item['name'],address=addr,width=width,requested=val,length=width//8,status='unexecuted')
            rows.append(row)
            if bad or self.closing or request in self.cancelled or r['generation'] != self.generation:
                bad = bad or 'cancelled'
                continue
            start = time.perf_counter()
            sent = False
            try:
                if item['old'] is not None:
                    base = self._read(item,source,request,'BASE')
                    if base.get('raw') != item['old']:
                        row.update(status='stale',current=base.get('raw'),error='基值已变化，请重新核对')
                        bad = 'stale'
                        continue
                if request in self.cancelled or self.closing or (r['client'] and r['client'] not in self.clients):
                    bad = 'cancelled'
                    continue
                if r.get('grant_until') is not None and time.monotonic() >= r['grant_until']:
                    bad = 'timeout'
                    continue
                sent = True
                self.write_count += 1
                self.device.write(addr,width,val)
                row.update(status='ok',verification='未校验')
                self.log('WRITE',source,'submitted','io',request=request,address=addr,width=width,requested=val)
                if item['old'] is not None:
                    verify = self._read(item,source,request,'VERIFY')
                    row['readback'] = verify.get('raw')
                    row['verification'] = '已校验' if row['readback']==val else '校验失败'
                    if row['readback']!=val:
                        row['status'] = bad = 'failed'
            except (OSError,ValueError) as exc:
                bad = 'unknown' if sent else 'failed'
                row.update(status=bad,error=str(exc))
                if isinstance(exc,OSError):
                    self.disconnect(str(exc),True)
            finally:
                self.log('WRITE',source,kind='io',request=request,elapsed_ms=(time.perf_counter()-start)*1000,**row)
        return dict(rows=rows,status='partial' if bad and bad!='unknown' and any(x['status']=='ok' for x in rows) else bad or 'ok')

    # ========================【第 3 层】审批与会话 ========================
    def _reject(self, key, status='denied'):
        r = self.requests[key]
        if r['status']=='pending':
            r['status'] = status
            self.log(r['op'],r['source'],status,'io',request=key,client=r['client'],preview=r['preview'])
            r['items']=[]
            r['preview']=[]

    def revoke(self, client=None, reason='用户撤权'):
        for key,r in list(self.requests.items()):
            if client is None or client == r['client']:
                if r['status'] in ('pending','executing'):
                    self.cancelled.add(key)
                self._reject(key)
        self.grants = [g for g in self.grants if client and g['client']!=client]
        self.log('revoke',client=client,reason=reason)

    def decide(self, key, allow, seconds=0, low=None, high=None):
        """只允许本机界面批准。批准后即消费，不重试写入。"""
        with self.lock:
            r = self.requests[key]
            if r['status']!='pending':
                return self.result(key)
            if time.monotonic()>=r['expires']:
                self._reject(key,'timeout')
            elif (not allow or key in self.cancelled or r['generation']!=self.generation
                  or r['client'] and r['client'] not in self.clients):
                self._reject(key)
            else:
                op, items, p = r['op'],r['items'],r['params']
                if seconds:
                    try:
                        seconds,low,high=number(seconds),number(low) if low is not None else None,number(high) if high is not None else None
                    except ValueError:
                        self._reject(key)
                        raise ValueError('授权时间或边界不是有效整数，已拒绝')
                if seconds and r['client'] and op in WRITES and len(items)==1 and items[0]['mode']=='normal':
                    item = items[0]
                    a,w = item['address'],item['width']
                    lo = a if low is None else number(low)
                    hi = a+w//8-1 if high is None else number(high)
                    if not 0 <= lo <= a <= a+w//8-1 <= hi < 2**32 or not 1 <= seconds <= 3600:
                        self._reject(key)
                        raise ValueError('授权范围或时长无效，已拒绝')
                    self.grants.append(dict(client=r['client'],session=self.session,low=lo,high=hi,width=w,
                                            op=op,expires=time.monotonic()+seconds))
                    self.log('grant',grant=self.grants[-1])
                r['status']='executing'
                self.log('approved',r['source'],request=key,client=r['client'])
                if key in self.cancelled or self.closing or r['client'] and r['client'] not in self.clients:
                    r['status']='denied'
                    return self.result(key)
                try:
                    if op in WRITES:
                        res = self._writes(r)
                    elif op in READS:
                        res = self._reads(op,items,p,r['source'],key)
                    elif op=='device_connect':
                        res = self._connect(p)
                    elif op=='device_disconnect':
                        self.disconnect('主动断开')
                        res = self.status()
                    elif op=='device_confirm':
                        self.invalidate('确认型号')
                        self.level='型号已确认'
                        self.connection['evidence']='手动确认 HC32F460，厂商 ID 未验证'
                        res = self.status()
                    else:
                        self.cpu = self.device.control(p['action'])
                        res = dict(cpu=self.cpu)
                    r.update(result=res,status=res.get('status','ok'))
                    if res.get('status')=='stale':
                        r['error']='基值已变化，请重新读取并编辑'
                except Exception as exc:
                    if isinstance(exc,OSError) and self.device:
                        self.disconnect(str(exc), True)
                    r.update(status='unknown' if op in WRITES or op=='cpu_control' else 'failed',error=str(exc))
                self.log(op,r['source'],r['status'],request=key,error=r.get('error',''))
                r['items']=[]
                r['preview']=[]
            return self.result(key)

    def result(self, key):
        r = self.requests[key]
        return dict(r.get('result',{}),request=key,status=r['status'],error=r.get('error',''),
                    preview=r['preview'] if r['status']=='pending' else None,
                    bound_session=r['bound_session'],bound_target=r['bound_target'])

    def _pending(self, op, items, p, source, client, key):
        if client and sum(r['status']=='pending' for r in self.requests.values())>=20:
            raise PermissionError('待审批列表已满')
        preview = [{k:v for k,v in item.items() if k in ('name','address','width','bus','old','observed','changed','effect','mode','value')}
                   for item in items] or [p]
        self.requests[key] = dict(request=key,bound_session=self.session,bound_target=self.target,op=op,source=source,client=client,generation=self.generation,
                                  items=items,params=p,preview=preview,status='pending',expires=time.monotonic()+90)
        self.log(op,source,'pending','io',request=key,client=client,preview=preview)
        if op in WRITES and len(items)==1 and items[0]['mode']=='normal':
            item = items[0]
            a,w = item['address'],item['width']
            for g in self.grants:
                if (g['client']==client and g['session']==self.session and g['op']==op and g['width']==w
                        and g['low']<=a and a+w//8-1<=g['high'] and time.monotonic()<g['expires']):
                    self.requests[key]['grant_until']=g['expires']
                    return self.decide(key, True)
        return self.result(key)

    # ========================【第 4 层】GUI / MCP 共用入口 ========================
    def call(self, op, params=None, client='', request=None):
        key = request or uid()
        p = deepcopy(params or {})
        source = 'AI' if client else '用户'
        origin = 'cache'
        try:
            generation = self.generation
            if op=='device_list':
                self.devices = probes()
            if op=='monitor_stop' and isinstance(p.get('task'),str) and p['task'] in self.jobs:
                self.cancelled.add(p['task'])
            with self.lock:
                if self.closing or client and client not in self.clients:
                    raise PermissionError('客户端已离线')
                if op=='request_status':
                    key = p['request']
                    if self.requests[key]['client'] != client:
                        raise PermissionError('无权查看其他客户端的审批')
                    res = self.result(key)
                elif op=='device_list':
                    res = dict(probes=self.devices, simulators=SIM, targets=TARGETS)
                elif op=='device_status':
                    res = self.status()
                    res['grants'] = [g for g in self.grants if g['client']==client and g['expires']>time.monotonic()]
                elif op in ('register_search','symbol_search'):
                    q = p.get('q','').lower()
                    rows=[]
                    if op=='register_search':
                        for name,r in self.regs.items():
                            for path,desc in [(name,r)]+[(name+'.'+k,v) for k,v in r['fields'].items()]:
                                if q in path.lower() or q in hx(r['address']).lower():
                                    rows.append(dict({k:v for k,v in desc.items() if k!='fields'},
                                                     path=path,address=r['address'],width=r['width']))
                    else:
                        rows = [dict(s,path=k) for k,s in self.symbols.items() if q in k.lower()]
                    res = page(rows,p)
                    if not rows:
                        res['note']='无匹配项，请核对文件、类型、下标或优化情况'
                elif op=='monitor_list':
                    res = page([summary(j) for j in reversed(self.jobs.values())],p)
                elif op=='monitor_stop':
                    res = self.stop_job(self.jobs[p['task']],source+'停止')
                elif op=='monitor_data':
                    res = self.data(p)
                elif op=='log_query':
                    res = self.journal.query(p)
                elif op=='snapshot_list':
                    if p.get('id'):
                        snap=self.journal.snapshots(p['id'])
                        res=dict(snap,**page(snap['rows'],p))
                    else:
                        res = page(self.journal.snapshots(),p)
                elif op=='snapshot_diff':
                    res=self.journal.diff(p['first'],p['second'],p.get('only',False))
                    res.update(page(res['rows'],p))
                else:
                    if generation!=self.generation or p.get('_generation',generation)!=self.generation:
                        raise PermissionError('会话或映射已更换，请重新查询')
                    if op!='device_connect':
                        if not self.device:
                            raise ConnectionError('未连接设备')
                        if p.get('session')!=self.session:
                            return dict(status='stale',error='缺少有效 session，请先查询 device_status',request=key,
                                        target=self.target,time=time.time(),origin='cache')
                    origin = 'simulator' if isinstance(self.device,Simulator) or op=='device_connect' and p.get('probe') in ('sim1','sim2') else 'hardware'
                    if op=='monitor_start':
                        res = self.start_job(p,source,key)
                    elif op in CONTROL:
                        if op=='cpu_control' and self.level!='型号已确认':
                            raise PermissionError('确认目标型号后才能控制 CPU')
                        if op=='cpu_control' and p['action'] not in ('halt','resume','reset'):
                            raise ValueError('CPU 操作无效')
                        if op=='device_confirm' and (client or self.level!='需人工核对'):
                            raise PermissionError('请在 GUI 核对设备')
                        if op=='device_connect' and self.device:
                            raise ValueError('已有目标，禁止自动切换')
                        if client:
                            res=self._pending(op,[],p,source,client,key)
                        else:
                            self._pending(op,[],p,source,client,key)
                            res=self.decide(key,True)
                    elif op in READS+WRITES:
                        specs=self._specs(op,p)
                        items=[]
                        for spec in specs:
                            try:
                                items.append(self.bind(spec,op in WRITES,op in ('register_read','memory_read','variable_read') and len(specs)==1))
                            except (ValueError,PermissionError) as exc:
                                if op not in ('snapshot_create','batch_read'):
                                    raise
                                name = spec.get('name','')
                                desc = self.regs.get(name) or self.regs.get(name.rpartition('.')[0]) or spec
                                items.append(dict(name=name or str(spec.get('address','?')), status='skipped',
                                                  address=desc.get('address'),width=desc.get('width'),error=str(exc),time=time.time()))
                        if op in WRITES:
                            self._prepare(items,source,key)
                            if op=='register_write' and p.get('expected') is not None and items[0]['mode']=='normal' and p['expected']!=items[0]['old']:
                                raise ValueError('寄存器基值已变化，当前值 '+hx(items[0]['old'])+'，请重新读取并编辑')
                            res=self._pending(op,items,p,source,client,key)
                        elif any(i.get('effect') for i in items):
                            res=self._pending(op,items,p,source,client,key)
                        else:
                            res=self._reads(op,items,p,source,key)
                    else:
                        raise ValueError('未知工具')
                result = dict(status='ok',request=key,origin=origin,time=time.time(),target=self.target,session=self.session)
                result.update(deepcopy(res))
                return result
        except Exception as exc:
            if isinstance(exc,ConnectionError) and origin!='cache' and self.device:
                with self.lock:
                    self.disconnect(str(exc),True)
            state = 'denied' if isinstance(exc,PermissionError) else 'offline' if isinstance(exc,ConnectionError) else 'invalid'
            self.log(op,source,state,'io' if op in READS+WRITES else 'system',request=key,error=str(exc),
                     client=client,params=str(p)[:2048])
            return dict(status=state,error=str(exc),request=key,time=time.time(),origin=origin,target=self.target,session=self.session)
