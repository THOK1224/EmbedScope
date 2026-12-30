"""单调时钟采样，按物理地址合并同一调度周期的订阅。"""
from collections import deque
import math
import time
from access import decode
from history import stats


def summary(job):
    return {k:v for k,v in job.items() if not k.startswith('_')}


def page(rows, p):
    start = max(0, int(p.get('offset', 0)))
    limit = min(1000, max(1, int(p.get('limit', 100))))
    return dict(rows=rows[start:start+limit], total=len(rows), next=start+limit if start+limit < len(rows) else None)


class Sampling:
    def start_job(self, p, source, request):
        channels = p['channels']
        if not isinstance(channels, list) or not 1 <= len(channels) <= 64:
            raise ValueError('每个任务支持 1~64 个通道')
        if len(self.jobs) >= 64:
            raise ValueError('本次启动的任务数量达到上限 64，请导出数据后重启')
        period = float(p['period_ms'])
        duration = float(p.get('duration_s', 0))
        trig = p.get('trigger')
        if not 1 <= period <= 3600000 or not 0 <= duration <= 86400:
            raise ValueError('周期范围 1~3600000 ms，时长 0~86400 秒')
        if trig:
            if trig['op'] not in ('above','below','change') or not 0 <= int(trig['channel']) < len(channels):
                raise ValueError('无效触发条件')
            if trig.get('basis','value') not in ('value','raw') or not math.isfinite(float(trig.get('threshold',0))):
                raise ValueError('触发阈值或依据无效')
            if any(not 0 <= float(trig.get(k,0)) <= 86400 for k in ('pre_s','post_s')):
                raise ValueError('触发窗口无效')
        public, bound = [], []
        for spec in channels:
            item = self.bind(spec)
            bound.append(item)
            c = {key:item[key] for key in ('name','address','width','type','bits','shift')}
            c.update(alias=str(spec.get('alias') or c['name']), unit=str(spec.get('unit','')),
                     scale=float(spec.get('scale', 1)), offset=float(spec.get('offset',0)))
            if not all(math.isfinite(c[k]) for k in ('offset','scale')):
                raise ValueError('无效换算系数')
            public.append(c)
        tick = time.monotonic()
        dt = period/1000
        job = dict(id=request, source=source, session=self.session, target=self.target, mapping=self.mapping,
                   channels=public, period_ms=period, duration_s=duration, trigger=trig, events=[],
                   start=time.time(), end=None, state='running', reason='', count=0, missed=0,
                   failed=0, truncated=False, actual_ms=None, max_ms=0,
                   _rows=[deque(maxlen=self.capacity) for _ in bound], _items=bound,
                   _due=math.ceil(tick/dt)*dt, _deadline=tick+duration if duration else math.inf,
                   _last=[None]*len(bound), _tick=None, _first=None, _n=0, _post=None, _clips=[])
        self.jobs[request] = job
        self.log('monitor_start', source, task=request, channels=public, period_ms=period)
        return summary(job)

    def stop_job(self, job, reason):
        if job['state'] == 'running':
            job.update(state='stopped', reason=reason, end=time.time())
            if job['_post'] is not None:
                self._clip(job, True)
            self.log('monitor_stop', task=job['id'], reason=reason, missed=job['missed'], failed=job['failed'])
        return summary(job)

    def _clip(self, job, short):
        event = job['events'][-1]
        rows = [[r for r in channel if event['from'] <= r['time'] <= event['to']] for channel in job['_rows']]
        event.update(incomplete=short or not rows[0] or rows[0][0]['time'] > event['from']+job['period_ms']/1000,
                     span=[rows[0][0]['time'], rows[0][-1]['time']] if rows[0] else [])
        job['_clips'].append(rows)
        job['_post'] = None

    def _observe(self, job, i, item, row, now):
        prev = job['_last'][i]
        data = job['_rows'][i]
        if len(data) == data.maxlen:
            job['truncated'] = True
        data.append(row)
        event = dict(task=job['id'], creator=job['source'], address=item['address'], name=item['name'],
                     width=item['width'], length=item['width']//8, channel=i, sample_seq=row['seq'], sample_time=row['time'], **row)
        if row['status'] != 'ok':
            job['failed'] += 1
            self.log('READ', '采集', kind='io', **event)
            return
        if prev and prev['raw'] != row['raw']:
            self.log('CHANGE', '采集', kind='io', previous=prev['raw'], previous_time=prev['time'],
                     mask=prev['raw'] ^ row['raw'], gap=prev['seq']+1 != row['seq'], **event)
        elif not prev or self.journal.verbose:
            self.log('READ', '采集', kind='io', **event)
        job['_last'][i] = row
        trig = job['trigger']
        if not trig or i != int(trig['channel']) or job['_post'] is not None or not prev:
            return
        key = trig.get('basis','value')
        x, y, v = prev[key], row[key], float(trig.get('threshold',0))
        if {'above':x <= v < y, 'below':x >= v > y, 'change':x != y}[trig['op']]:
            start = row['time']-float(trig.get('pre_s',0))
            post = float(trig.get('post_s',0))
            job['events'].append({'time':row['time'], 'from':start, 'to':row['time']+post, 'incomplete':True})
            if len(job['events']) > 4:
                job['events'].pop(0)
                job['_clips'].pop(0)
            job['_post'] = now+post
            self.log('trigger', task=job['id'], value=y, channel=i)

    def sample(self, now):
        cache = {}
        for job in list(self.jobs.values()):
            if job['state'] != 'running':
                continue
            if now >= job['_deadline']:
                self.stop_job(job, '已到时')
                continue
            if now < job['_due']:
                continue
            dt = job['period_ms']/1000
            skipped = int((now-job['_due'])/dt)
            job['_due'] += dt*(skipped+1)
            if skipped:
                job['missed'] += skipped
                job['count'] += skipped
                for data in job['_rows']:
                    data.append(dict(seq=job['count'],time=time.time()-.000001,raw=None,value=None,status='gap',lost=skipped))
                self.log('overrun', status='missed', task=job['id'], lost=skipped, level='warning')
            job['count'] += 1
            job['_n'] += 1
            if job['_tick'] is not None:
                job['actual_ms'] = round((now-job['_first'])*1000/(job['_n']-1), 3)
                job['max_ms'] = max(job['max_ms'], round((now-job['_tick'])*1000, 3))
            else:
                job['_first'] = now
            job['_tick'] = now
            for i,item in enumerate(job['_items']):
                if self.closing or job['id'] in self.cancelled:
                    self.stop_job(job, '用户停止')
                    break
                key = item['address'],item['width']
                if key not in cache:
                    started=time.perf_counter()
                    try:
                        sample = self.device.read(*key), time.time(), ''
                    except ValueError as exc:
                        sample = None, time.time(), str(exc)
                    except OSError as exc:
                        self._observe(job,i,item,dict(time=time.time(),seq=job['count'],raw=None,value=None,
                                      status='error',error=str(exc)),now)
                        raise
                    cache[key]=(*sample,(time.perf_counter()-started)*1000)
                raw, t, error, elapsed = cache[key]
                row = dict(time=t, seq=job['count'], raw=raw, value=None, status='error',elapsed_ms=elapsed)
                try:
                    if error:
                        raise ValueError(error)
                    c = job['channels'][i]
                    val = decode(raw,item)*c['scale']+c['offset']
                    if not math.isfinite(val):
                        raise ValueError('数值溢出')
                    row.update(value=val, status='ok')
                except (ValueError, OverflowError) as exc:
                    row['error'] = str(exc)
                self._observe(job, i, item, row, now)
            if job['_post'] is not None and job['_post'] <= now:
                self._clip(job, False)
                if job['trigger'].get('stop'):
                    self.stop_job(job, '触发结束')

    def data(self, p):
        job = self.jobs[p['task']]
        result = []
        arrays = job['_clips'][int(p['clip'])] if 'clip' in p else job['_rows']
        for i, channel in enumerate(arrays):
            if 'channel' in p and i != int(p['channel']):
                continue
            rows = [r for r in channel if p.get('start',0) <= r['time'] <= p.get('end',math.inf)]
            latest=dict(rows[-1]) if rows else None
            if latest:
                latest['stale']=(job['session']!=self.session or job['state']!='running'
                                 or latest['status']!='ok' or time.time()-latest['time']>max(.1,3*job['period_ms']/1000))
            info = dict(channel=i, config=job['channels'][i], stats=stats(rows), latest=latest)
            if p.get('samples'):
                info.update(page(rows,p))
            result.append(info)
        if not result:
            raise ValueError('通道不存在')
        return dict(job=summary(job), channels=result,session=job['session'],target=job['target'])
