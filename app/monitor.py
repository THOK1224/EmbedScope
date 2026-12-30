"""多通道时域显示与历史导出。"""
import time
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox,QSplitter,QInputDialog,QTableWidgetItem
from PySide6.QtGui import QColor
from widgets import box,label,button,edit,combo,Table,export_rows
from access import hx
from descriptions import number
from history import stats,stamp

COLORS=['#59adff','#40d9ac','#ffb962','#c395ff','#ff717f','#c4df62','#54dae8']


class Monitor:
    def monitor_page(self):
        self.task=combo()
        self.task.addItem('新建任务')
        self.task.currentIndexChanged.connect(self._switch_task)
        self.period=edit('50','采样周期 ms',60)
        self.duration=edit('0','0 为连续采集',62)
        self.channels=Table(['路径 / 地址','位宽','类型','别名','单位','系数','偏移'],[224,72,86,153,87,92],True)
        self.channels.setMaximumHeight(170)
        self.trig=combo(['不触发','超过','低于','变化'],106)
        self.trig_index=edit('0','通道序号，从 0 开始',42)
        self.threshold=edit('0','阈值',70)
        self.basis=combo(['换算值','原始值'],101)
        self.pre=edit('1','触发前秒数',54)
        self.post=edit('1','触发后秒数',54)
        self.stop_trigger=QCheckBox('触发后停止')
        self.rebind=button('待重新绑定',self._rebind)
        self.rebind.hide()
        self.clip=combo(['全部样本'],124)
        self.clip.currentIndexChanged.connect(lambda _:self.draw(True))
        self.editor=box(box(self.rebind,button('＋ 通道',self._append),button('移除',self._remove),button('模拟三通道',self._demo),
                            None,'周期 ms',self.period,'时长 s',self.duration,button('开始采集',self._start,'primary')),
            self.channels,box(self.trig,'通道',self.trig_index,self.basis,self.threshold,
                '前 / 后 s',self.pre,self.post,self.stop_trigger,None),vertical=True)
        self.pause=QCheckBox('暂停显示')
        self.follow=QCheckBox('跟随')
        self.follow.setChecked(True)
        self.mode=combo(['混合','曲线','数值'],85)
        self.mode.currentIndexChanged.connect(self._mode)
        self.start_s=edit('','起始 s',75)
        self.end_s=edit('','结束 s',75)
        self.graph=pg.PlotWidget(background='#15191f')
        self.graph.showGrid(x=True,y=True,alpha=.18)
        self.graph.setLabel('bottom','相对时间',units='s')
        self.graph.setMinimumHeight(100)
        self.graph.getViewBox().sigRangeChangedManually.connect(lambda *_:self.follow.setChecked(False))
        self.metrics=Table(['通道','当前','原始','最小','最大','平均','峰峰','有效 / 缺失','最近时间','来源'],[184,84,96,72,72,85,75,105,117])
        self.metrics.itemChanged.connect(self._visibility)
        self.metrics.setWordWrap(False)
        self.chart_split=QSplitter(Qt.Vertical)
        self.chart_split.addWidget(self.graph)
        self.chart_split.addWidget(self.metrics)
        self.chart_split.setSizes([270,136])
        self.chart_split.setChildrenCollapsible(False)
        self.info=label('添加寄存器、变量或 RAM 地址。双击单元格可编辑。')
        self.info.setWordWrap(True)
        self.measure=label('拖动双游标测量，滚轮缩放，左键平移。')
        self.lines=[]
        self.traces=[]
        self.cached=[]
        self.current_job=''
        self.seen_event=None
        return box(box((self.task,1),button('＋ 新建',lambda:self.task.setCurrentIndex(0)),self.pause,self.follow,
                       self.mode,button('停止任务',self._stop)),self.editor,
                   box(self.clip,'范围',self.start_s,self.end_s,button('查看',lambda:self.draw(True)),
                       button('全程',self._full),button('双游标',self._cursors),button('CSV',self._export_data),None),
                   self.info,(self.chart_split,1),self.measure,vertical=True,margin=9)

    def _visibility(self,item):
        if item.column()==0 and item.row()<len(self.traces):
            self.traces[item.row()].setVisible(item.checkState()==Qt.Checked)

    def _rebind(self):
        preview=[]
        for key,w,*_ in self.unbound:
            spec=dict(address=number(key)) if key.lower().startswith('0x') else dict(name=key)
            if w:
                spec['width']=number(w)
            item=self.core.bind(spec)
            preview.append(f"{key}  →  {hx(item['address'])}   {item['width']} bit   {item['type']}")
        if self.ask('请核对新目标地址与权限。确认后加入编辑列表，需手动开始。\n'+'\n'.join(preview)):
            for row in self.unbound:
                self.channels.put(self.channels.rowCount(),row)
            self.rebind.hide()

    def _mode(self,*_):
        self.graph.setVisible(self.mode.currentIndex()!=2)
        self.metrics.setVisible(self.mode.currentIndex()!=1)

    def _switch_task(self,*_):
        self.editor.setVisible(not self.task.currentData())
        self.current_job=''
        self.pause.setChecked(False)
        self.clip.blockSignals(True)
        self.clip.clear()
        self.clip.addItem('全部样本')
        self.clip.blockSignals(False)
        self.graph.clear()
        self.metrics.setRowCount(0)
        self.lines=[]
        self.traces=[]
        self.cached=[]
        self.start_s.clear()
        self.end_s.clear()
        self.info.setText('通道按任务配置周期。输入路径、静态符号或十六进制地址。')
        self.draw(True)

    def _append(self,s=None):
        s=s or {}
        self.channels.put(self.channels.rowCount(),[s.get('name') or hx(s.get('address')) if s else '',
            s.get('width','') if s.get('name') else s.get('width',32),s.get('type','' if s.get('name') else 'uint'),
            s.get('alias',''),s.get('unit',''),s.get('scale',1),s.get('offset',0)])

    def _remove(self):
        for i in reversed(self.channels.selected()):
            self.channels.removeRow(i)

    def _demo(self):
        from backend import DEMO
        if self.core.target!=DEMO:
            raise ValueError('请先连接模拟设备')
        self.channels.setRowCount(0)
        for i,name in enumerate(['目标转速','实际转速','PWM']):
            self._append(dict(address=0x20000100+i*4,alias=name,unit='rpm' if i<2 else '%'))

    def add_channels(self,items,auto=False):
        if auto:
            ms,ok=QInputDialog.getInt(self,'定时刷新','周期 ms',500,1,3600000)
            if ok:
                self.call('monitor_start',dict(channels=items,period_ms=ms),lambda r:self.track(r['id']))
            return
        self.task.setCurrentIndex(0)
        for spec in items:
            self._append(spec)
        self.open_page(2)

    def channel_config(self):
        return [[self.channels.item(i,j).text() for j in range(7)] for i in range(self.channels.rowCount())]

    def _start(self):
        items=[]
        for key,w,kind,alias,unit,scale,offset in self.channel_config():
            key=key.strip()
            s=dict(address=number(key)) if key.lower().startswith('0x') else dict(name=key)
            if w:
                s['width']=number(w)
            if kind:
                s['type']=kind
            items.append(dict(s,alias=alias,unit=unit,scale=float(scale),offset=float(offset)))
        p=dict(channels=items,period_ms=float(self.period.text()),duration_s=float(self.duration.text()))
        if self.trig.currentIndex():
            p['trigger']=dict(channel=int(self.trig_index.text()),op=['','above','below','change'][self.trig.currentIndex()],
                basis='raw' if self.basis.currentIndex() else 'value',threshold=float(self.threshold.text()),
                pre_s=float(self.pre.text()),post_s=float(self.post.text()),stop=self.stop_trigger.isChecked())
        self.call('monitor_start',p,lambda r:self.track(r['id']))

    def track(self,key):
        j=self.core.jobs[key]
        if self.task.findData(key)<0:
            self.task.addItem(j['source']+' · '+stamp(j['start'])[11:]+' · '+key,key)
        self.task.setCurrentIndex(self.task.findData(key))

    def _stop(self):
        if self.task.currentData():
            self.call('monitor_stop',dict(task=self.task.currentData()))

    def _full(self):
        self.start_s.clear()
        self.end_s.clear()
        self.follow.setChecked(True)
        self.draw(True)

    def _cursors(self):
        if not self.cached:
            return
        a,b=self.graph.viewRange()[0]
        if not self.lines:
            for i in range(2):
                line=pg.InfiniteLine(angle=90,movable=True,pen=pg.mkPen(['#f7c26b','#b891ff'][i],width=2))
                self.graph.addItem(line)
                self.lines.append(line)
                line.sigPositionChanged.connect(self._measure)
        for i,line in enumerate(self.lines):
            line.setPos(a+(b-a)*(i+1)/3)
        self._measure()

    def _measure(self,*_):
        if len(self.lines)!=2:
            return
        a,b=[l.value() for l in self.lines]
        text=f'A {a:.4f} s   B {b:.4f} s   Δt {b-a:.4f} s'
        for i,rows in enumerate(self.cached):
            if rows and self.traces[i].isVisible():
                x,y=[min(rows,key=lambda r:abs(r['seconds']-t))['value'] for t in (a,b)]
                if None not in (x,y):
                    text+=f'   #{i}  {x:.5g} → {y:.5g}  Δ {y-x:.5g}'
        self.measure.setWordWrap(True)
        self.measure.setText(text[:145])
        self.measure.setToolTip(text)

    def _export_data(self):
        job=self.core.jobs[self.task.currentData()]
        export_rows(self,[dict(task=job['id'],channel=i,alias=job['channels'][i]['alias'],unit=job['channels'][i]['unit'],
                           local=stamp(r['time']),**r) for i,rows in enumerate(self.cached) for r in rows])

    def draw(self,force=False):
        key=self.task.currentData()
        if not key or self.pause.isChecked() and not force:
            return
        if not self.core.lock.acquire(False):
            return
        try:
            job=self.core.jobs[key]
            if not force and self.current_job==(key,job['count'],job['state']):
                return
            for n in range(self.clip.count()-1,len(job['_clips'])):
                self.clip.addItem('触发 '+str(n+1))
            index=self.clip.currentIndex()-1
            arrays=[list(d) for d in (job['_clips'][index] if index>=0 else job['_rows'])]
        finally:
            self.core.lock.release()
        lo,hi=float(self.start_s.text() or '-inf'),float(self.end_s.text() or 'inf')
        self.current_job=(key,job['count'],job['state'])
        self.info.setText(f"{job['target']}  ·  {job['reason'] or '采集中'}   请求 {job['period_ms']} ms   平均 {job['actual_ms'] or '—'} ms   最大 {job['max_ms']} ms   漏采 {job['missed']}   失败 {job['failed']}   触发 {len(job['events'])}"+('   早期样本已淘汰' if job['truncated'] else ''))
        if index>=0:
            event=job['events'][index]
            self.info.setText(self.info.text()+'   '+stamp(event['time'])+('  覆盖不完整' if event['incomplete'] else ''))
        self.cached=[]
        for i,(c,arr) in enumerate(zip(job['channels'],arrays)):
            color=COLORS[i%len(COLORS)]
            if i>=len(self.traces):
                self.traces.append(self.graph.plot(pen=pg.mkPen(color,width=1.7)))
                self.metrics.setRowCount(i+1)
                title=QTableWidgetItem(f"{i}  {c['alias']}  {c['unit']}")
                title.setCheckState(Qt.Checked)
                title.setForeground(QColor(color))
                self.metrics.setItem(i,0,title)
            rows=[dict(r,seconds=r['time']-job['start']) for r in arr if lo<=r['time']-job['start']<=hi]
            self.cached.append(rows)
            stat=stats(rows)
            last=rows[-1] if rows else {}
            def fmt(v):
                return f'{v:.6g}' if v is not None else '—'
            self.metrics.put(i,[self.metrics.item(i,0).text(),fmt(last.get('value')),hx(last.get('raw'),c['width']),
                *[fmt(stat[k]) for k in ('minimum','maximum','average','peak')],f"{stat['valid']} / {stat['missing']}",
                stamp(last.get('time'))[11:],c['name']+' '+c['type']+' '+last.get('status','')],color)
            self.traces[i].setVisible(self.metrics.item(i,0).checkState()==Qt.Checked)
            self.traces[i].setData([r['seconds'] for r in rows],[r['value'] if r['value'] is not None else float('nan') for r in rows],connect='finite')
        if self.follow.isChecked() or force:
            self.graph.autoRange()
        if self.lines:
            self._measure()
