"""EmbedScope 主窗口、后台调用、审批与可查询日志。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import time
from PySide6.QtCore import Qt,QTimer,QSettings,QLockFile
from PySide6.QtGui import QAction,QColor,QIcon,QPixmap,QPainter,QPen
from PySide6.QtWidgets import (QApplication,QMainWindow,QMessageBox,QTabWidget,QSplitter,QCheckBox,QDialog,
    QDialogButtonBox,QFileDialog,QPlainTextEdit,QInputDialog,QScrollArea,QVBoxLayout,QPushButton)
from widgets import STYLE,box,combo,button,edit,label,Table,export_rows
from backend import TARGETS,EXE
from access import hx
from core import Core,SIM
from history import stamp
from descriptions import parse_file,number
from inspectors import Inspectors
from monitor import Monitor
from service import Service

PAGES=['寄存器管理','内存管理','数据监控','快照对比']
HOME=Path(os.environ.get('EMBEDSCOPE_HOME',Path(os.environ['LOCALAPPDATA'])/'EmbedScope'))


class Window(QMainWindow,Inspectors,Monitor):
    def __init__(self,home=HOME):
        super().__init__()
        self.setWindowTitle('EmbedScope   ·   嵌入式调试')
        self.resize(1450,920)
        self.core=Core(home)
        self.service=Service(self.core)
        self.settings=QSettings(str(home/'layout.ini'),QSettings.IniFormat)
        self.pool=ThreadPoolExecutor(4)
        self.events=queue.SimpleQueue()
        self.dialogs={}
        self.catalog=[]
        self.pref={}
        self.binding=''
        self.last_log=None
        self.last_snap=0
        self.snap_seq=0
        self.gen=-1
        self.write_seen=0
        self.last_state=''
        self.data_views={}
        self.tabs=QTabWidget()
        self.tabs.setTabsClosable(True)
        self.pages=[self.registers_page(),self.memory_page(),self.monitor_page(),self.snapshot_page()]
        self.tabs.tabCloseRequested.connect(self._close_page)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.nav=[]
        self.left=self._sidebar()
        self.logs=self._logs()
        self.vsplit=QSplitter(Qt.Vertical)
        self.vsplit.addWidget(self.tabs)
        self.vsplit.addWidget(self.logs)
        self.vsplit.setSizes([640,230])
        self.vsplit.setChildrenCollapsible(False)
        self.back_log=button('⌃   展开日志区',lambda:self.log_action.setChecked(True),tip='恢复上次日志高度')
        self.back_log.setFixedHeight(28)
        self.split=QSplitter()
        self.split.addWidget(self.left)
        self.split.addWidget(box((self.vsplit,1),self.back_log,vertical=True))
        self.split.setSizes([248,1150])
        self.split.setStretchFactor(1,1)
        self.split.setChildrenCollapsible(False)
        self.back_left=button('❯',lambda:self.left_action.setChecked(True),tip='展开设备与工具栏')
        self.back_left.setFixedWidth(29)
        self.setCentralWidget(box(self.back_left,(self.split,1)))
        self._menus()
        self.open_page(0)
        self._restore()
        self.statusBar().showMessage('就绪   ·   请选择探针，或连接模拟设备')
        self.timer=QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(160)
        self.sync_snaps()
        if '--demo' in sys.argv:
            self.probe.addItem('模拟设备 · DEMO-01','sim1')
            self.target.setCurrentText('自动')
            self.connect_device()
        else:
            self.refresh()

    def _sidebar(self):
        self.probe=combo()
        self.target=combo(TARGETS)
        self.target.setEditable(True)
        self.protocol=combo(['SWD','JTAG'])
        self.speed=edit('1000','配置速率 kHz')
        self.device_state=label('未连接','status')
        self.device_state.setWordWrap(True)
        self.mcp_state=label()
        self.mcp_state.setWordWrap(True)
        self.fold_device=button('设备配置',role='fold')
        self.fold_tools=button('工具选择',role='fold')
        self.connect_button=button('连接',self.connect_device,'primary')
        config=box(box('调试器',None,button('刷新',self.refresh)),self.probe,'目标芯片',self.target,
            box('协议',None,'速率 kHz'),box((self.protocol,1),(self.speed,1)),
            box((self.connect_button,1),(button('断开',self.disconnect_device),1)),
            button('导入文件…',self.import_files),vertical=True)
        for i,name in enumerate(PAGES):
            b=button(['▤   ','▦   ','∿   ','◫   '][i]+name,lambda i=i:self.open_page(i),'nav')
            b.setCheckable(True)
            self.nav.append(b)
        tools=box(*self.nav,vertical=True)
        for b,panel,title in [(self.fold_device,config,'设备配置'),(self.fold_tools,tools,'工具选择')]:
            b.setCheckable(True)
            b.toggled.connect(lambda state,panel=panel,b=b,title=title:(panel.setVisible(state),b.setText(('▾   ' if state else '▸   ')+title)))
            b.setChecked(True)
        inner=box(box(label('EmbedScope','brand'),None,button('❮',lambda:self.left_action.setChecked(False),tip='隐藏左栏')),
            self.fold_device,config,self.fold_tools,tools,None,self.device_state,self.mcp_state,
            button('会话权限与审批',self.permissions),vertical=True,margin=10)
        scroll=QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        scroll.setMinimumWidth(207)
        return scroll

    def _menus(self):
        for title,entries in [('文件',[('导入文件…',self.import_files),('已加载文件',self.files_dialog),('退出',self.close)]),
                ('设备',[('刷新探针',self.refresh),('连接',self.connect_device),('断开',self.disconnect_device),
                         ('重新识别',self.reidentify),('确认 HC32 型号',self.confirm_device),
                         ('暂停 CPU',lambda:self.cpu('halt')),('恢复 CPU',lambda:self.cpu('resume')),('复位运行',lambda:self.cpu('reset'))]),
                ('视图',[(n,lambda i=i:self.open_page(i)) for i,n in enumerate(PAGES)]),
                ('设置',[('连接参数',lambda:(self.left_action.setChecked(True),self.fold_device.setChecked(True))),
                         ('采集与日志保留',self.options),('MCP 会话权限',self.permissions)]),
                ('帮助',[('版本、配置与排障',self.about)])]:
            menu=self.menuBar().addMenu(title)
            for name,fn in entries:
                action=menu.addAction(name)
                action.triggered.connect(lambda checked=False,fn=fn:fn())
            if title=='视图':
                menu.addSeparator()
                self.left_action=menu.addAction('左栏')
                self.log_action=menu.addAction('日志区')
                for a,w,b in [(self.left_action,self.left,self.back_left),(self.log_action,self.logs,self.back_log)]:
                    a.setCheckable(True)
                    a.toggled.connect(lambda on,w=w,b=b:(w.setVisible(on),b.setVisible(not on)))

    def _restore(self):
        s=self.settings
        if s.contains('geometry'):
            self.restoreGeometry(s.value('geometry'))
            self.split.restoreState(s.value('split'))
            self.vsplit.restoreState(s.value('vsplit'))
        if not any(self.frameGeometry().intersects(screen.availableGeometry()) for screen in QApplication.screens()):
            self.move(QApplication.primaryScreen().availableGeometry().topLeft())
        for k,w in [('left',self.left_action),('logs',self.log_action),('config',self.fold_device),('tools',self.fold_tools)]:
            w.setChecked(True)
            w.setChecked(s.value(k,True,bool))
        self.target.setCurrentText(s.value('target','自动'))
        self.protocol.setCurrentText(s.value('protocol','SWD'))
        self.speed.setText(s.value('speed','1000'))
        self.period.setText(s.value('period','50'))
        self.core.capacity=s.value('capacity',10000,int)
        self.core.journal.limit=s.value('limit',100000,int)
        self.core.journal.verbose=s.value('verbose',False,bool)

    def _save_binding(self):
        if self.binding:
            self.pref['channels']=self.channel_config()
            self.settings.setValue(self.binding,json.dumps(self.pref,ensure_ascii=False))

    def _bind(self):
        self._save_binding()
        previous=self.channel_config()
        c=self.core
        self.gen=c.generation
        self.binding=('targets/'+c.target+'/'+'_'.join(sorted(c.mapping.values()))+'prefs') if c.session else ''
        self.pref=json.loads(self.settings.value(self.binding,'{}')) if self.binding else {}
        self.channels.setRowCount(0)
        for row in self.pref.get('channels',[]):
            self.channels.put(self.channels.rowCount(),row)
        if previous and previous!=self.pref.get('channels',[]):
            self.unbound=previous
            self.rebind.show()
        self._expire_mem()
        self.mem.clearSelection()
        self.snap_items.clear()
        self.addr.clear()
        self.rebuild()
        self.data_views.clear()
        if self.gen:
            self.statusBar().showMessage('会话或文件已变化，已废弃待写内容。监控项需核对后手动启动。',7000)

    def open_page(self,i):
        page=self.pages[i]
        if self.tabs.indexOf(page)<0:
            self.tabs.addTab(page,PAGES[i])
        self.tabs.setCurrentWidget(page)
        self._tab_changed()

    def _tab_changed(self,*_):
        for i,b in enumerate(self.nav):
            b.setChecked(self.tabs.currentWidget() is self.pages[i])
        if self.tabs.currentWidget() is self.pages[3]:
            self.sync_snaps()

    def _close_page(self,i):
        if self.tabs.count()==1:
            return
        if self.tabs.widget(i) is self.pages[0] and self.draft:
            if not self.ask('丢弃全部未提交的寄存器预览？'):
                return
            self.draft.clear()
            self.bases.clear()
            self._render_bits()
        self.tabs.removeTab(i)

    def ask(self,text):
        return QMessageBox.question(self,'请核对操作',text,QMessageBox.Yes|QMessageBox.No,QMessageBox.No)==QMessageBox.Yes

    def notice(self,text):
        self.statusBar().showMessage(str(text)[:200],12000)
        msg=QMessageBox(QMessageBox.Warning,'EmbedScope',str(text)[:4000],parent=self)
        msg.setTextFormat(Qt.PlainText)
        msg.setAttribute(Qt.WA_DeleteOnClose)
        msg.show()

    def async_run(self,fn,done):
        future=self.pool.submit(fn)
        future.add_done_callback(lambda f:self.events.put((f,done)))

    def call(self,op,p=None,done=None,key=None):
        gen=self.core.generation
        params=dict(p or {},session=self.core.session,_generation=gen)
        def result(r):
            if op in ('memory_read','batch_read','register_read') and gen!=self.core.generation:
                return
            if r['status']=='pending':
                self._approve(r['request'],done)
            else:
                self._finish(r,done)
        self.async_run(lambda:self.core.call(op,params,request=key),result)

    def _finish(self,r,done=None):
        if r.get('rows') and r.get('bound_session',self.core.session)!=self.core.session:
            self.notice('原会话已结束。操作状态 '+r['status']+'，请在通信日志核对 '+r['request'])
            return
        if r.get('rows') and any('requested' in x for x in r['rows']):
            self.write_seen=self.core.write_count
            self._expire_mem()
            for row in r['rows']:
                for reg in self.core.by_address.get(row['address'],[]):
                    self._set_value(dict(name=reg['name'],raw=row.get('readback'),status='过期' if row.get('readback') is None else 'ok',time=time.time()))
        if r['status'] not in ('ok','partial'):
            self.notice(r.get('error') or json.dumps(r,ensure_ascii=False,indent=2))
        if done and ('rows' in r or r['status']=='ok'):
            done(r)
        if r['status']=='partial':
            details=[f"{hx(x.get('address'))}  {x['status']}  {x.get('error','')}" for x in r.get('rows',[]) if x['status']!='ok']
            self.notice('部分项目未完成，请查看逐项状态与通信日志。\n'+'\n'.join(details[:12]))
        if 'request' in r:
            self.statusBar().showMessage(f"{r['request']}   ·   {r['status']}",6000)

    # ========================【第 2 层】设备和授权 ========================
    def refresh(self):
        def show(r):
            prev=self.probe.currentData() or self.settings.value('probe','')
            self.probe.clear()
            for d in r['probes']+SIM:
                self.probe.addItem(d['model']+' · '+d['serial'],d['id'])
            if len(r['probes'])>1 and self.probe.findData(prev)<0:
                self.probe.setPlaceholderText('请选择探针序列号')
                self.probe.setCurrentIndex(-1)
            elif len(r['probes'])!=1 and self.probe.findData(prev)>=0:
                self.probe.setCurrentIndex(self.probe.findData(prev))
            if not r['probes']:
                self.statusBar().showMessage('未发现物理探针，请检查 USB、驱动及设备占用后刷新。可选择模拟设备。')
        self.call('device_list',done=show)

    def connect_device(self):
        if not self.probe.currentData():
            raise ValueError('请先刷新探针')
        self.call('device_connect',dict(probe=self.probe.currentData(),protocol=self.protocol.currentText().lower(),
            speed_khz=number(self.speed.text()),target=self.target.currentText()),lambda r:self.confirm_device() if r['level']=='需人工核对' else None)

    def confirm_device(self):
        if self.core.level=='需人工核对' and self.ask('只确认到 Cortex-M4。请核对实物为 HC32F460 且 SRAM 映射正确。确认后开放该配置读写？'):
            self.call('device_confirm')

    def disconnect_device(self):
        if self.core.device and self.ask('断开目标将停止全部采集并撤销授权，继续？'):
            self.core.revoke()
            self.call('device_disconnect')

    def reidentify(self):
        if not self.core.device:
            self.connect_device()
        elif self.ask('按左侧参数重新连接？这会终止采集和原会话。'):
            self.call('device_disconnect',done=lambda _:self.connect_device())

    def cpu(self,action):
        if self.ask('执行 '+action+' 将改变 CPU 状态，可能影响外部执行器。继续？'):
            self.call('cpu_control',dict(action=action))

    def _approve(self,key,done=None):
        r=self.core.requests[key]
        if key in self.dialogs or r['status']!='pending':
            return
        dialog=QDialog(self)
        dialog.setWindowTitle('操作审批   ·   '+key)
        dialog.resize(660,430)
        self.dialogs[key]=dialog
        info=QPlainTextEdit()
        info.setReadOnly(True)
        c=self.core
        lines=[f"{r['source']}  {r['client']}   {r['op']}   {key}",
               f"{c.target}  {c.connection.get('probe',{}).get('serial','')}  {c.session}",
               '原因  '+str(r['params'].get('reason','未提供')),'']
        for item in r['preview']:
            if 'address' in item:
                lines.extend([f"{item['name']}   {hx(item['address'])}   {item['width']} bit   {item['mode']}",
                    f"安全旧值 {hx(item.get('old'))}   {stamp(item.get('observed'))}   拟写 {hx(item.get('bus'))}   变化/清除 {hx(item.get('changed'))}",
                    '读取影响  '+(item['effect'] or '无已知副作用')])
            else:
                lines.append(json.dumps({k:v for k,v in item.items() if not k.startswith('_')},ensure_ascii=False))
        info.setPlainText('\n'.join(lines))
        grant=QCheckBox('限该客户端、会话、操作和位宽授权')
        sec=edit('60','1~3600 秒',64)
        lo,hi=edit('','下界'),edit('','上界')
        extra=box(grant,sec,'秒')
        area=box('含首尾地址',lo,hi)
        can=bool(r['client'] and len(r['items'])==1 and r['op'].endswith('_write') and r['items'][0]['mode']=='normal')
        extra.setVisible(can)
        area.setVisible(can)
        if can:
            a=r['items'][0]
            lo.setText(hx(a['address']))
            hi.setText(hx(a['address']+a['width']//8-1))
        approve=button('批准执行',dialog.accept)
        deny=button('拒绝',dialog.reject,'primary')
        deny.setDefault(True)
        QVBoxLayout(dialog).addWidget(box(label('可能改变程序、外设或 CPU 状态。90 秒后自动拒绝。','status'),info,
            extra,area,box(None,approve,deny),vertical=True))
        def resolve(code):
            self.dialogs.pop(key,None)
            if r['status']=='pending':
                seconds=sec.text() if grant.isChecked() and code else 0
                args=(key,bool(code),seconds,lo.text(),hi.text())
                self.async_run(lambda:c.decide(*args),lambda res:self._finish(res,done) if code else None)
            dialog.deleteLater()
        dialog.finished.connect(resolve)
        dialog.show()
        deny.setFocus()

    def permissions(self):
        c=self.core
        if self.ask(f"连接客户端 {len(c.clients)}，授权 {len(c.grants)}，等待 {len(self.dialogs)}\n"+
                    json.dumps(c.grants,ensure_ascii=False,indent=2)+'\n撤销全部授权和待执行操作？'):
            c.revoke()

    def options(self):
        cap,ok=QInputDialog.getInt(self,'新任务缓存','每通道记录数',self.core.capacity,100,200000)
        if ok:
            self.core.capacity=cap
            val,ok=QInputDialog.getInt(self,'日志保留','最多保留条数（分批清理）',self.core.journal.limit,1000,2000000)
            if ok:
                self.core.journal.limit=val
                self.core.journal.verbose=self.ask('记录每次采样？可能使日志更快滚动。')

    def about(self):
        v=subprocess.run([str(EXE),'-v'],capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW)
        QMessageBox.information(self,'关于 EmbedScope','EmbedScope 1.0.0\n'+(v.stderr+v.stdout).decode(errors='replace')+
            '\n'+str(self.core.home)+'\n'+json.dumps(self.core.status(),ensure_ascii=False,indent=1)[:1200]+
            '\n连接异常时检查占用、驱动、供电与 SWD/JTAG 接线。详细步骤见 docs/README.md。')

    # ========================【第 3 层】文件目录 ========================
    def import_files(self):
        names,_=QFileDialog.getOpenFileNames(self,'导入 SVD / ELF / AXF',filter='所有文件 (*)')
        if not names:
            return
        def load():
            for path in names:
                try:
                    file=parse_file(path)
                    self.core.log('import',path=path,note=file['note'])
                except Exception as exc:
                    file=dict(path=path,kind='失败',note=str(exc))
                    self.core.log('import',status='error',path=path,error=str(exc))
                self.catalog.append(file)
        self.async_run(load,lambda _:self.files_dialog())

    def files_dialog(self):
        d=QDialog(self)
        d.setWindowTitle('文件与映射   ·   导入不写入芯片')
        d.resize(960,420)
        table=Table(['类型','型号 / 架构','条目','状态','说明','路径'],[70,140,64,85,240])
        files=list(self.core.files.values())+[f for f in self.catalog if f not in self.core.files.values()]
        def fill():
            for i,f in enumerate(files):
                active=self.core.files.get(f['kind']) is f
                table.put(i,[f['kind'],f.get('model'),f.get('count'),'生效' if active else '未使用',f['note'],f['path']])
        def apply(on):
            if table.currentRow()<0:
                return
            f=files[table.currentRow()]
            if 'items' not in f:
                return
            if not on and self.core.files.get(f['kind']) is not f:
                return
            if self.ask(f"{f['path']}\n{f['note']}\n请核对目标、地址与固件版本。切换将停止采集并撤销授权。继续？"):
                self.core.activate(f['kind'],f if on else None)
                fill()
        fill()
        QVBoxLayout(d).addWidget(box(table,box(button('应用所选',lambda:apply(True),'primary'),
            button('卸载所选',lambda:apply(False)),None,button('完成',d.accept)),vertical=True))
        d.exec()

    # ========================【第 4 层】日志、视图同步与退出 ========================
    def _logs(self):
        self.log_type=combo(['系统日志','通信日志'],111)
        self.log_filter=edit('','关键词，或 JSON 多条件筛选')
        self.log_sender=combo(['全部来源','用户','AI','采集','系统'],108)
        self.log_op=combo(['全部','READ','WRITE','CHANGE','error','warning','info','debug','failed','denied'],106)
        self.log_format=combo(['HEX','DEC','BIN'],82)
        self.log_pause=QCheckBox('暂停滚动')
        self.log_table=Table(['本地时间','来源','操作','对象 / 地址','值 / 说明','结果','关联标识'],[115,67,127,162,210,86])
        self.log_table.cellDoubleClicked.connect(self._details)
        self.log_table.setWordWrap(False)
        self.log_rows=[]
        self.after={'system':0,'io':0}
        self.log_busy=False
        return box(box(self.log_type,self.log_sender,self.log_op,(self.log_filter,1),self.log_format,self.log_pause,
                       button('清屏',self._clear),button('导出',self._export_logs),
                       button('×',lambda:self.log_action.setChecked(False),tip='隐藏日志区')),
                   (self.log_table,1),vertical=True,margin=5)

    def _criteria(self):
        kind=['system','io'][self.log_type.currentIndex()]
        q=self.log_filter.text()
        p=json.loads(q) if q.startswith('{') else {'q':q}
        p.update(kind=kind,after=self.after[kind],limit=400)
        if self.log_sender.currentIndex():
            p['source']=self.log_sender.currentText()
        i=self.log_op.currentIndex()
        if i==8:
            p['failed']=True
        elif i:
            p['op' if i<4 else 'level' if i<8 else 'status']=self.log_op.currentText()
        return p

    def _clear(self):
        self.after[self._criteria()['kind']]=self.core.journal.seq
        self.last_log=None
        self.log_table.setRowCount(0)

    def _details(self,i,_):
        d=QDialog(self)
        d.setWindowTitle('日志详情')
        d.resize(650,440)
        text=QPlainTextEdit(json.dumps(self.log_rows[i],ensure_ascii=False,indent=2))
        text.setReadOnly(True)
        QVBoxLayout(d).addWidget(text)
        d.exec()

    def _export_logs(self):
        p=self._criteria()
        def load():
            rows=[]
            while True:
                r=self.core.journal.query(p)
                rows.extend(r['rows'])
                if not r['before']:
                    return list(reversed(rows))
                p['before']=r['before']
        self.async_run(load,lambda rows:export_rows(self,rows))

    def _update_logs(self):
        if self.log_busy or not self.logs.isVisible() or self.log_pause.isChecked():
            return
        try:
            p=self._criteria()
        except ValueError:
            self.statusBar().showMessage('请补全 JSON 日志过滤条件',2000)
            return
        sig=self.core.journal.seq,p,self.log_format.currentIndex()
        if sig==self.last_log:
            return
        self.last_log=sig
        self.log_busy=True
        def show(result):
            self.log_busy=False
            if self.log_pause.isChecked() or sig!=self.last_log:
                self.last_log=None
                return
            self.log_rows=result['rows'][::-1]
            self.log_table.setRowCount(len(self.log_rows))
            self.log_table.setUpdatesEnabled(False)
            for i,r in enumerate(self.log_rows):
                obj=r.get('name') or r.get('path') or r.get('target') or hx(r.get('address'))
                value=r.get('error') or r.get('reason') or r.get('raw',r.get('requested',r.get('note','')))
                if isinstance(value,int):
                    value=[hx(value,r.get('width',32)),str(value),bin(value)][sig[2]]
                color={'AI':'#c899ff','采集':'#83cfee'}.get(r['source'])
                self.log_table.put(i,[stamp(r['time'])[11:],r['source'],r['op'],obj,str(value)[:150],
                    r['status'],r.get('request') or r.get('task','')],'#ff8886' if r['level']=='error' else color)
            self.log_table.setUpdatesEnabled(True)
            self.log_table.scrollToBottom()
            self.log_table.setToolTip('双击查看完整记录 · 保留序号 '+str(result['retained']))
        self.async_run(lambda:self.core.journal.query(p),show)

    def _tick(self):
        while not self.events.empty():
            f,fn=self.events.get()
            try:
                fn(f.result())
            except Exception as exc:
                self.log_busy=False
                self.notice(exc)
        c=self.core
        self._update_logs()
        if not c.lock.acquire(False):
            return
        try:
            if self.gen!=c.generation:
                self._bind()
            if self.write_seen!=c.write_count:
                self.write_seen=c.write_count
                self._expire_mem()
                for name,row in list(self.reg_values.items()):
                    self._set_value(dict(name=name,status='过期',time=row['time']))
            state={'running':'运行','halted':'暂停','offline':'未连接','error':'异常'}.get(c.cpu,'未知')
            msg=(f"{c.target}   ·   {state}\n{c.level}\n"+c.connection.get('probe',{}).get('serial','')).strip()
            if c.level=='有多个候选':
                msg+='\n手选型号后点设备 → 重新识别'
            self.device_state.setText(msg)
            self.device_state.setToolTip(c.connection.get('evidence','')+'  '+str(c.connection.get('candidates','')))
            self.mcp_state.setText(f"MCP   {len(c.clients)} 个客户端    ·    采集 {sum(j['state']=='running' for j in c.jobs.values())}")
            self.connect_button.setEnabled(not bool(c.device))
            if c.device and self.tabs.currentWidget() is self.pages[3] and self.snap_seq!=c.snapshot_seq:
                self.snap_seq=c.snapshot_seq
                self.sync_snaps()
            err=c.journal.error or c.error
            if err and self.last_state!=err:
                self.notice(err)
            self.last_state=err
            for key,r in list(c.requests.items()):
                if r['status']=='pending' and r['client']:
                    self._approve(key)
                elif r['status']!='pending' and key in self.dialogs:
                    self.dialogs[key].reject()
            for key,j in list(c.jobs.items()):
                if self.task.findData(key)<0:
                    self.track(key)
                if j['state']=='running' and self.data_views.get(key)!=j['count']:
                    self.data_views[key]=j['count']
                    for ch,rows in zip(j['channels'],j['_rows']):
                        if rows and ch['address'] in c.by_address:
                            self._set_value(dict(rows[-1],name=c.by_address[ch['address']][0]['name']))
                if j['events'] and j['events'][-1]['time']>self.last_snap:
                    self.last_snap=j['events'][-1]['time']
                    self.statusBar().showMessage('触发 '+key+'   '+str(j['events'][-1]),10000)
        finally:
            c.lock.release()
        if self.tabs.currentWidget() is self.pages[2]:
            try:
                self.draw()
            except ValueError:
                self.statusBar().showMessage('检查时间范围',2000)

    def closeEvent(self,event):
        if self.draft and not self.ask('存在未提交的寄存器预览，丢弃并退出？'):
            event.ignore()
            return
        self.timer.stop()
        self._save_binding()
        for k,v in dict(geometry=self.saveGeometry(),split=self.split.saveState(),vsplit=self.vsplit.saveState(),
            left=self.left_action.isChecked(),logs=self.log_action.isChecked(),config=self.fold_device.isChecked(),
            tools=self.fold_tools.isChecked(),probe=self.probe.currentData(),speed=self.speed.text(),
            target=self.target.currentText(),protocol=self.protocol.currentText(),period=self.period.text(),
            capacity=self.core.capacity,limit=self.core.journal.limit,verbose=self.core.journal.verbose).items():
            self.settings.setValue(k,v)
        self.settings.sync()
        self.core.closing=True
        self.core.revoke()
        self.service.close()
        self.pool.shutdown(wait=True,cancel_futures=True)
        self.core.close()
        event.accept()


def run():
    """单用户目录只允许一个 GUI 持有调试会话。"""
    app=QApplication(sys.argv)
    app.setStyle('Fusion')
    app.setStyleSheet(STYLE)
    HOME.mkdir(parents=True,exist_ok=True)
    lock=QLockFile(str(HOME/'gui.lock'))
    if not lock.tryLock(50):
        QMessageBox.information(None,'EmbedScope','当前用户已有运行实例，请切换至已有窗口。')
        return
    pix=QPixmap(64,64)
    pix.fill(QColor('#246acc'))
    painter=QPainter(pix)
    painter.setPen(QPen(QColor('white'),5))
    for a,b in zip([(6,36),(18,36),(26,12),(37,51),(45,30)],[(18,36),(26,12),(37,51),(45,30),(58,30)]):
        painter.drawLine(*a,*b)
    painter.end()
    app.setWindowIcon(QIcon(pix))
    win=Window()
    sys.excepthook=lambda typ,val,tb:win.notice(val)
    win.show()
    app.exec()


if __name__=='__main__':
    run()
