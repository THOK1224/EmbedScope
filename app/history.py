"""异步本地日志、采样统计与离线快照对比。"""
import json
from contextlib import closing
import queue
import sqlite3
import threading
import time
from datetime import datetime
from statistics import fmean


def stamp(t):
    return datetime.fromtimestamp(t).isoformat(' ', timespec='milliseconds') if t else '—'


def stats(rows):
    valid = [r['value'] for r in rows if r['status'] == 'ok']
    times = [r['time'] for r in rows if r['status'] != 'gap']
    gaps = [(b-a)*1000 for a, b in zip(times, times[1:])]
    return dict(valid=len(valid), missing=sum(r.get('lost', 1) for r in rows if r['status'] != 'ok'),
                minimum=min(valid, default=None), maximum=max(valid, default=None),
                average=fmean(valid) if valid else None, peak=max(valid)-min(valid) if valid else None,
                start=rows[0]['time'] if rows else None, end=rows[-1]['time'] if rows else None,
                mean_ms=fmean(gaps) if gaps else None, max_ms=max(gaps, default=None))


class Journal:
    def __init__(self, home):
        self.path = home / 'history.sqlite'
        self.queue = queue.Queue(50000)
        self.limit = 100000
        self.error = ''
        self.dropped = 0
        self.verbose = False
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL, kind TEXT, payload TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY, payload TEXT)')
            self.seq = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
        self.worker = threading.Thread(target=self._write, daemon=True)
        self.worker.start()

    def put(self, session, op, source='系统', status='ok', kind='system', **extra):
        event = dict(session=session, op=op, source=source, status=status,
                     level=extra.pop('level', 'info' if status in ('ok','pending','submitted') else 'error'), **extra)
        try:
            self.queue.put_nowait((time.time(), kind, json.dumps(event, ensure_ascii=False, default=str)))
        except queue.Full:
            self.dropped += 1
            self.error = f'日志队列已满，已丢失 {self.dropped} 条，最近 {stamp(time.time())}'

    def _write(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            while True:
                entry = self.queue.get()
                if entry is None:
                    return
                rows = [entry]
                while len(rows) < 512 and not self.queue.empty():
                    item = self.queue.get()
                    if item is None:
                        self.queue.put(None)
                        break
                    rows.append(item)
                try:
                    with db:
                        db.executemany('INSERT INTO events(time,kind,payload) VALUES(?,?,?)', rows)
                        seq = db.execute('SELECT last_insert_rowid()').fetchone()[0]
                        if seq//250 != self.seq//250:
                            db.execute('DELETE FROM events WHERE id<=?', (seq-self.limit,))
                    self.seq = seq
                except sqlite3.Error as exc:
                    self.error = f'{stamp(rows[0][0])} 起 {len(rows)} 条日志写入失败: {exc}'
                finally:
                    for _ in rows:
                        self.queue.task_done()

    def close(self):
        self.queue.join()
        self.queue.put(None)
        self.worker.join()

    def query(self, p):
        clauses, vals = ['id > ?'], [int(p.get('after', 0))]
        for key, col, op in [('kind','kind','='), ('start','time','>='), ('end','time','<='),
                             ('low','address','>='), ('high','address','<='), ('before','id','<')]:
            if key in p:
                field = col if col != 'address' else "json_extract(payload,'$.address')"
                clauses.append(f'{field} {op} ?')
                vals.append(p[key])
        for key in ('session','op','level','status','source','task','request','client'):
            if p.get(key):
                clauses.append(f"json_extract(payload,'$.{key}')=?")
                vals.append(p[key])
        if p.get('failed'):
            clauses.append("json_extract(payload,'$.status') NOT IN ('ok','submitted','pending')")
        if p.get('q'):
            clauses.append('instr(lower(payload),lower(?))>0')
            vals.append(p['q'])
        limit = min(1000, max(1, int(p.get('limit',100))))
        with closing(sqlite3.connect(self.path)) as db, db:
            span = db.execute('SELECT min(id),max(id) FROM events').fetchone()
            rows = db.execute('SELECT * FROM events WHERE '+' AND '.join(clauses)+' ORDER BY id DESC LIMIT ?',
                              vals+[limit+1]).fetchall()
        data = [dict(json.loads(payload), seq=i, time=t, kind=k) for i,t,k,payload in rows[:limit]]
        return dict(rows=data, before=data[-1]['seq'] if len(rows)>limit else None, retained=span, error=self.error)

    def save(self, snap):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO snapshots VALUES(?,?)', (snap['id'], json.dumps(snap, ensure_ascii=False)))

    def snapshots(self, key=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if key:
                row = db.execute('SELECT payload FROM snapshots WHERE id=?', (key,)).fetchone()
                if not row:
                    raise ValueError('找不到快照')
                return json.loads(row[0])
            return [json.loads(r[0]) for r in db.execute(
                "SELECT json_remove(payload,'$.rows') FROM snapshots ORDER BY rowid DESC")]

    def diff(self, first, second, only=False):
        a, b = self.snapshots(first), self.snapshots(second)
        same = a['target'] == b['target'] and a['mapping'] == b['mapping']
        def index(s):
            return {(r.get('address') if r.get('address') is not None else r['name'], r.get('width')): r for r in s['rows']}
        left, right = index(a), index(b)
        positions = {r['name']: k for k,r in right.items()}
        result = []
        for k in dict.fromkeys([*left, *right]):
            x, y = left.get(k), right.get(k)
            row = dict(name=(x or y)['name'], address=(x or y).get('address'), width=k[1],
                       old=(x or {}).get('raw'), new=(y or {}).get('raw'))
            if not x or not y:
                row['state'] = '地址变化' if x and x['name'] in positions else '仅左侧' if x else '仅右侧'
            elif x['status'] != 'ok' or y['status'] != 'ok':
                row['state'] = ' / '.join(r['status']+' '+r.get('error','') for r in (x,y))
            else:
                mask = x['raw'] ^ y['raw']
                if only and not mask:
                    continue
                row.update(state='变化' if mask else '相同', mask=mask,
                           bits=[i for i in range(k[1]) if mask >> i & 1],
                           bytes=[k[0]+i for i in range(k[1]//8) if mask >> (8*i) & 255])
                if same:
                    row['fields'] = [f for f in x.get('fields', {}) if x['fields'][f] != y.get('fields', {}).get(f)]
            result.append(row)
        return dict(rows=result, warning='' if same else '目标或描述不一致，仅对照原始位')
