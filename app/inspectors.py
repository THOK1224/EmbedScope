"""寄存器预览、内存解码与快照页。"""
import math
import struct
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QTreeWidget,QTreeWidgetItem,QSplitter,QAbstractItemView,QInputDialog,
    QCheckBox,QGridLayout,QWidget,QPushButton)
from widgets import box,button,edit,label,combo,Table,export_rows
from access import hx
from descriptions import number
from history import stamp
from core import uid


class Inspectors:
    def registers_page(self):
        self.reg_query=edit('', '搜索外设、寄存器、字段或 0x 地址')
        self.only_star=QCheckBox('只看收藏')
        self.only_star.toggled.connect(self._filter)
        self.reg_query.textChanged.connect(self._filter)
        self.tree=QTreeWidget()
        self.tree.setHeaderLabels(['外设 / 寄存器','物理地址','当前值','访问','复位值','更新时间','说明'])
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for i,w in enumerate([218,118,119,105,106,112]):
            self.tree.setColumnWidth(i,w)
        self.tree.currentItemChanged.connect(self._select_reg)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(lambda pos:self.copy_register())
        self.reg_nodes={}
        self.reg_values={}
        self.reg_name=''
        self.draft={}
        self.bases={}
        self.value=edit('', '十六进制预览',140)
        self.value.textEdited.connect(self._preview)
        self.delta=label('选择寄存器查看位域')
        self.fields=Table(['字段','高:低','当前','待写','枚举选择','访问','说明'],[155,62,80,80,154,115])
        self.bits=QWidget()
        grid=QGridLayout(self.bits)
        grid.setContentsMargins(0,0,0,0)
        grid.setSpacing(2)
        self.bit_buttons=[]
        for i in range(32):
            b=button(str(i),lambda i=i:self._flip(i),'bit',f'bit {i}')
            b.setCheckable(True)
            self.bit_buttons.append(b)
            grid.addWidget(b,0,31-i)
        self.hint=label('尚未载入设备描述。导入 SVD，或连接模拟设备体验寄存器编辑。','status')
        self.reg_split=QSplitter(Qt.Vertical)
        self.reg_split.addWidget(box(self.hint,(self.tree,1),vertical=True))
        self.reg_split.addWidget(box(box('待写',self.value,button('应用',self._apply,'primary'),button('取消',self._cancel_edit),
            self.delta,None),self.bits,(self.fields,1),vertical=True))
        self.reg_split.setSizes([360,235])
        self.reg_split.setChildrenCollapsible(False)
        return box(box((self.reg_query,1),self.only_star,button('★ 收藏',self._star),
                       button('导入文件',self.import_files),button('转到内存',self._jump)),
                   box(button('读取单项',self._single,'primary'),button('刷新所选',self._refresh),
                       button('定时刷新',lambda:self.add_channels(self._selected_regs(),True)),
                       button('加入监控',lambda:self.add_channels(self._selected_regs())),
                       button('加入快照',lambda:self.add_snapshot(self._selected_regs())),None),
                   (self.reg_split,1),vertical=True,margin=9)

    def rebuild(self):
        self.tree.clear()
        self.reg_nodes.clear()
        for b in self.bit_buttons:
            b.setEnabled(False)
            b.setChecked(False)
        self.reg_values.clear()
        self.draft.clear()
        self.bases.clear()
        self.reg_name=''
        self.fields.setRowCount(0)
        self.value.clear()
        self.delta.setText('选择寄存器查看位域')
        self.hint.setVisible(not self.core.regs)
        groups={}
        for path,r in self.core.regs.items():
            name=path.split('.')[0]
            if name not in groups:
                groups[name]=QTreeWidgetItem(self.tree,[name])
            node=QTreeWidgetItem(groups[name],[path,hx(r['address']),'未读取',r.get('access','未知'),
                hx(r['reset'],r['width']),'—',r.get('description','')])
            node.setData(0,Qt.UserRole,path)
            node.setToolTip(6,r.get('description',''))
            self.reg_nodes[path]=node
        self._filter()
        if len(groups)==1:
            self.tree.expandAll()

    def _filter(self,*_):
        if not hasattr(self,'reg_nodes'):
            return
        q=self.reg_query.text().lower()
        favorites=self.pref.get('stars',[])
        for path,node in self.reg_nodes.items():
            r=self.core.regs[path]
            match=next((path+'.'+f for f in r['fields'] if q in (path+'.'+f).lower()),'')
            show=not self.only_star.isChecked() or path in favorites
            node.setHidden(not show or not (match or q in (path+hx(r['address'])).lower()))
            node.setText(0,('★ ' if path in favorites else '')+(match if q and q not in path.lower() and match else path))
        for i in range(self.tree.topLevelItemCount()):
            parent=self.tree.topLevelItem(i)
            parent.setHidden(all(parent.child(j).isHidden() for j in range(parent.childCount())))
            if q and not parent.isHidden():
                parent.setExpanded(True)

    def copy_register(self):
        from PySide6.QtWidgets import QApplication
        node=self.tree.currentItem()
        if node:
            QApplication.clipboard().setText(node.text(self.tree.currentColumn()))

    def _selected_regs(self):
        names=[]
        for node in self.tree.selectedItems():
            for n in [node.child(i) for i in range(node.childCount())] or [node]:
                if not n.isHidden():
                    names.append(n.data(0,Qt.UserRole))
        if not names:
            raise ValueError('请选择寄存器')
        if len(names)==1 and self.fields.selected():
            return [dict(name=names[0]+'.'+self.fields.item(i,0).text()) for i in self.fields.selected()]
        return [dict(name=n) for n in dict.fromkeys(names)]

    def _star(self):
        saved=self.pref.setdefault('stars',[])
        for s in self._selected_regs():
            name=s['name']
            if name not in self.core.regs:
                name=name.rpartition('.')[0]
            saved.remove(name) if name in saved else saved.append(name)
        self._filter()

    def _select_reg(self,node,*_):
        path=node.data(0,Qt.UserRole) if node else ''
        self.reg_name=path
        self.fields.setRowCount(0)
        self.value.clear()
        if not path:
            for b in self.bit_buttons:
                b.setEnabled(False)
            return
        r=self.core.regs[path]
        for i,(k,f) in enumerate(r['fields'].items()):
            self.fields.put(i,[k,f"{f['shift']+f['bits']-1}:{f['shift']}",'—','—','—',f.get('access','?'),f.get('description','')])
            if f['enums']:
                c=combo()
                c.addItem('—')
                for v,name in f['enums'].items():
                    c.addItem(v+' · '+name,int(v))
                c.activated.connect(lambda _,c=c,f=f:self._enum(c,f))
                self.fields.setCellWidget(i,4,c)
        self._render_bits()

    def _current(self):
        return self.reg_values.get(self.reg_name,{}).get('raw')

    def _render_bits(self):
        if not self.reg_name:
            return
        r=self.core.regs[self.reg_name]
        old=self._current()
        val=self.draft.get(self.reg_name,0 if r.get('modifiedWriteValues')=='oneToClear' else old)
        try:
            item=self.core.bind(dict(name=self.reg_name,value=0),write=True)
            writable=item['mask'] if old is not None or item['mode']=='oneToClear' else 0
        except (ValueError,PermissionError):
            writable=0
        self.value.setText(hx(val,r['width']) if val is not None else '')
        for i,b in enumerate(self.bit_buttons):
            b.setVisible(i<r['width'])
            b.setEnabled(bool(writable & (1<<i)))
            b.setChecked(bool((val or 0)>>i & 1))
        for i,f in enumerate(r['fields'].values()):
            for j,v in ((2,old),(3,val)):
                x=(v>>f['shift']) & ((1<<f['bits'])-1) if v is not None else None
                self.fields.item(i,j).setText(str(x) if x is not None else '—')
            c=self.fields.cellWidget(i,4)
            if c:
                mask=((1<<f['bits'])-1)<<f['shift']
                c.setEnabled(writable & mask == mask)
                c.setCurrentIndex(max(0,c.findData(x)))
        if r.get('modifiedWriteValues')=='oneToClear':
            self.delta.setText('写 1 清零   掩码 '+hx(val,r['width']))
        elif old is None:
            self.delta.setText(r.get('readAction','请先读取，再编辑位或枚举'))
        else:
            self.delta.setText('旧值 '+hx(old,r['width'])+'   变化 '+hx(old^val,r['width']))

    def _preview(self,text):
        if not self.reg_name:
            return
        try:
            value=int(text,16)
            if not 0<=value<1<<self.core.regs[self.reg_name]['width']:
                raise ValueError()
            self.bases.setdefault(self.reg_name,self._current())
            self.draft[self.reg_name]=value
            self._render_bits()
            self.value.setText(text)
        except ValueError:
            self.draft.pop(self.reg_name,None)
            self.delta.setText('无效十六进制或超宽')

    def _flip(self,i):
        if not self.value.text() or not self.bit_buttons[i].isEnabled():
            raise ValueError('请先读取可安全编辑的寄存器')
        self._preview(hex(int(self.value.text(),16) ^ (1<<i)))

    def _enum(self,c,f):
        if c.currentData() is not None:
            if not self.value.text() or not c.isEnabled():
                raise ValueError('请先读取可安全编辑的寄存器')
            v=int(self.value.text() or '0',16)
            self._preview(hex((v & ~(((1<<f['bits'])-1)<<f['shift'])) | c.currentData()<<f['shift']))

    def _cancel_edit(self):
        self.draft.pop(self.reg_name,None)
        self.bases.pop(self.reg_name,None)
        self._render_bits()

    def _apply(self):
        name=self.reg_name
        if name not in self.draft:
            raise ValueError('请先输入有效的待写值')
        self.call('register_write',dict(name=name,value=self.draft[name],expected=self.bases.get(name)),self._written)

    def _written(self,res):
        for row in res.get('rows',[]):
            name=row['name']
            self.draft.pop(name,None)
            self.bases.pop(name,None)
            self._set_value(dict(name=name,raw=row.get('readback'),time=__import__('time').time(),
                                status='ok' if row.get('readback') is not None else '过期'))

    def _single(self):
        if not self.reg_name:
            raise ValueError('请选择寄存器')
        self.call('register_read',dict(name=self.reg_name),lambda r:self._set_value(r['rows'][0]))

    def _refresh(self):
        self.call('batch_read',dict(items=self._selected_regs()),lambda r:[self._set_value(x) for x in r['rows']])

    def _set_value(self,row):
        name=row['name']
        if name not in self.reg_nodes:
            name=name.rpartition('.')[0]
        if name not in self.reg_nodes:
            return
        node=self.reg_nodes[name]
        prev=self.reg_values.get(name,{}).get('raw')
        self.reg_values[name]=row
        raw=row.get('raw')
        from PySide6.QtGui import QColor
        node.setText(2,hx(raw,self.core.regs[name]['width']) if raw is not None else row['status'])
        node.setToolTip(2,row.get('error',''))
        node.setText(5,stamp(row['time'])[11:])
        node.setForeground(2,QColor('#ff8886' if raw is None else '#ffc568' if prev is not None and raw!=prev else '#a4d8ff'))
        if name==self.reg_name:
            self._render_bits()

    def _jump(self):
        if self.reg_name:
            r=self.core.regs[self.reg_name]
            self.addr.setText(hx(r['address']))
            self.width.setCurrentText(str(r['width']))
            self.length.setText(str(r['width']//8))
        self.open_page(1)

    # ========================【第 2 层】内存与变量 ========================
    def memory_page(self):
        self.addr=edit('', '起始地址 / 静态符号 / 别名')
        self.length=edit('64','字节长度',69)
        self.width=combo([32,16,8],74)
        self.fmt=combo(['HEX','BIN','uint','int','float','ASCII'],100)
        self.byteorder=combo(['little','big'],95)
        self.mem=Table(['地址','偏移','位宽','原始字节','显示值','ASCII','时间','状态'],[125,70,58,132,175,74,119])
        self.memory=[]
        self.mem_key=''
        self.fmt.currentIndexChanged.connect(self._show_mem)
        self.byteorder.currentIndexChanged.connect(self._show_mem)
        return box(box((self.addr,1),button('查符号',self._symbols),button('别名',self._alias),
                       '长度 B',self.length,'位宽',self.width,button('读取',self._memory,'primary'),
                       button('取消',lambda:self.core.cancelled.add(self.mem_key))),
                   box(self.fmt,self.byteorder,button('编辑所选',self._edit_mem),
                       button('加入监控',lambda:self.add_channels(self._mem_specs())),
                       button('加入快照',lambda:self.add_snapshot(self._mem_specs())),
                       None,button('BIN',lambda:self._save_mem(True)),button('CSV',lambda:self._save_mem(False))),
                   (self.mem,1),label('按地址递增排列。切换显示格式不会访问目标。Ctrl+C 复制所选行。'),vertical=True,margin=9)

    def _symbols(self):
        def show(r):
            rows=r['rows']
            if not rows:
                raise ValueError('无匹配静态符号，请导入 ELF 或调整搜索')
            choices=[f"{s['path']}  |  {s['type']}  {s['size']} B  {s['source']}" for s in rows]
            v,ok=QInputDialog.getItem(self,'静态符号','选择符号（最多显示 500 项）',choices,0,False)
            if ok:
                s=rows[choices.index(v)]
                self.addr.setText(s['path'])
                self.length.setText(str(s['size']))
                self.width.setCurrentText(str(s['width'] if s['width'] in (8,16,32) else 8))
                self.fmt.setCurrentText(s['type'] if s['type'] in ('float','int','uint') else 'HEX')
        self.call('symbol_search',dict(q=self.addr.text(),limit=500),show)

    def _alias(self):
        aliases=self.pref.setdefault('alias',{})
        text,ok=QInputDialog.getItem(self,'地址别名','输入新名称绑定当前地址，或选择已有名称',list(aliases),0,True)
        if ok and text:
            if text not in aliases:
                aliases[text]=number(self.addr.text())
            self.addr.setText(text)

    def _memory(self):
        key=self.addr.text().strip()
        if key in self.core.symbols:
            addr=self.core.symbols[key]['address']
        else:
            try:
                addr=number(self.pref.get('alias',{}).get(key,key))
            except ValueError:
                addr=self.core.bind(dict(name=key))['address']
        w=number(self.width.currentText())
        length=number(self.length.text())
        if length<=0 or length%(w//8):
            raise ValueError('长度须为位宽对应字节数的正整数倍')
        self.mem_key=uid()
        def show(r):
            if r['request']!=self.mem_key:
                return
            prev={(x['address'],x['width']):x.get('raw') for x in self.memory if x['status']=='ok'}
            self.memory=r['rows']
            for row in self.memory:
                old=prev.get((row['address'],row['width']))
                row['changed']=old is not None and row.get('raw') is not None and old!=row['raw']
            self._show_mem()
        self.call('memory_read',dict(address=addr,width=w,count=length//(w//8)),show,self.mem_key)

    def _show_mem(self,*_):
        self.mem.setRowCount(len(self.memory))
        for i,r in enumerate(self.memory):
            raw=r.get('raw')
            w=r['width']
            data=raw.to_bytes(w//8,'little') if raw is not None else b''
            order=self.byteorder.currentText()
            val=int.from_bytes(data,order)
            ascii_text=''.join(chr(x) if 32<=x<127 else '.' for x in data)
            r.update(format=self.fmt.currentText(),byteorder=order)
            r['display']={'HEX':hx(val,w),'BIN':f'{val:0{w}b}','uint':val,'int':int.from_bytes(data,order,signed=True),
                'float':struct.unpack('<f' if order=='little' else '>f',data)[0] if len(data)==4 else '需要 32 位',
                'ASCII':ascii_text}[self.fmt.currentText()] if data else '—'
            self.mem.put(i,[hx(r['address']),f'+{i*w//8:04X}',w,data.hex(' ').upper(),r['display'],ascii_text,
                stamp(r.get('time'))[11:],r.get('error',r['status'])],'#ffcc73' if r['changed'] else None)

    def _mem_specs(self):
        if not self.mem.selected():
            raise ValueError('请先选中内存行')
        if any(self.memory[i]['status']!='ok' for i in self.mem.selected()):
            raise ValueError('选中范围含过期或无效数据，请重新读取')
        return [dict(address=self.memory[i]['address'],width=self.memory[i]['width']) for i in self.mem.selected()]

    def _edit_mem(self):
        gen=self.core.generation
        specs=self._mem_specs()
        order,fmt=self.byteorder.currentText(),self.fmt.currentText()
        w=specs[0]['width']
        text,ok=QInputDialog.getText(self,'写入预览',f"{hx(specs[0]['address'])} 起 · {len(specs)} 项 · {w} bit · {fmt} {order}，逗号分隔")
        if not ok:
            return
        if self.core.generation!=gen:
            raise ValueError('设备或映射已变化，已丢弃编辑')
        vals=text.split(',')
        if len(vals)!=len(specs):
            raise ValueError('所选项与输入数量不符')
        for s,v in zip(specs,vals):
            if fmt=='float':
                if w!=32 or not math.isfinite(float(v)):
                    raise ValueError('仅支持有限 float32')
                b=struct.pack('<f' if order=='little' else '>f',float(v))
            elif fmt=='ASCII':
                b=v.encode('ascii')
                if len(b)!=w//8:
                    raise ValueError('ASCII 长度与位宽不匹配')
            else:
                b=int(v,{'HEX':16,'BIN':2}.get(fmt,10)).to_bytes(w//8,order,signed=fmt=='int')
            s['value']=int.from_bytes(b,'little')
        self.call('batch_write',dict(items=specs),lambda _:self._expire_mem())

    def _expire_mem(self):
        for row in self.memory:
            row['status']='过期'
        self._show_mem()

    def _save_mem(self,binary):
        indices=self.mem.selected() or list(range(len(self.memory)))
        rows=[self.memory[i] for i in indices]
        if binary and (not rows or indices!=list(range(indices[0],indices[-1]+1)) or any(r['status']!='ok' for r in rows)):
            raise ValueError('BIN 要求连续且全部有效')
        export_rows(self,rows,b''.join(r['raw'].to_bytes(r['width']//8,'little') for r in rows) if binary else None)

    # ========================【第 3 层】快照 ========================
    def snapshot_page(self):
        self.snap_items=edit('','逗号分隔路径或 0x地址:位宽')
        self.note=edit('','快照备注',170)
        self.left_snap=combo()
        self.right_snap=combo()
        self.only_diff=QCheckBox('仅差异')
        self.diff=Table(['对象','地址','位宽','前值','后值','变化掩码','变化位 / 字段','状态'],[168,112,53,113,113,115,165])
        self.diff_rows=[]
        self.snap_msg=label('依次读取安全项目，不暂停 CPU。可离线查看已保存快照。')
        return box(box((self.snap_items,1),self.note,button('保存快照',self._snapshot,'primary')),
            box((self.left_snap,1),(self.right_snap,1),self.only_diff,button('查看左侧',self._view_snap),
                button('对比',self._diff),button('导出 CSV',lambda:export_rows(self,self.diff_rows))),
            self.snap_msg,(self.diff,1),vertical=True,margin=9)

    def add_snapshot(self,items):
        old=self.snap_items.text()
        self.snap_items.setText(','.join(([old] if old else [])+[s.get('name') or hx(s['address'])+':'+str(s['width']) for s in items]))
        self.open_page(3)

    def sync_snaps(self):
        rows=self.core.journal.snapshots()
        for c in (self.left_snap,self.right_snap):
            last=c.currentData()
            c.clear()
            for r in rows:
                c.addItem(stamp(r['start'])+'  '+r['note']+'  '+r['target']+'  '+r['id'],r['id'])
            if last and c is self.left_snap:
                c.setCurrentIndex(c.findData(last))

    def _snapshot(self):
        items=[]
        for key in self.snap_items.text().split(','):
            s=key.strip()
            items.append(dict(address=number(s.split(':')[0]),width=number(s.partition(':')[2] or '32'))
                         if s.lower().startswith('0x') else dict(name=s))
        self.call('snapshot_create',dict(items=items,note=self.note.text()),lambda r:(self.sync_snaps(),self._draw_snap(r)))

    def _view_snap(self):
        self._draw_snap(self.core.journal.snapshots(self.left_snap.currentData()) if self.left_snap.currentData() else {})

    def _diff(self):
        if self.left_snap.currentData() and self.right_snap.currentData():
            self._draw_snap(self.core.journal.diff(self.left_snap.currentData(),self.right_snap.currentData(),self.only_diff.isChecked()))

    def _draw_snap(self,r):
        self.diff_rows=r.get('rows',[])
        self.snap_msg.setText(r.get('warning') or f"{len(self.diff_rows)} 项   {r.get('target','')}   {r.get('id','')}")
        self.diff.setRowCount(0)
        for i,x in enumerate(self.diff_rows):
            w=x.get('width') or 32
            self.diff.put(i,[x['name'],hx(x.get('address')),w,hx(x.get('old',x.get('raw')),w),hx(x.get('new'),w),
                hx(x.get('mask'),w),str(x.get('bits',''))+' '+str(x.get('fields',''))+' '+' '.join(hx(addr) for addr in x.get('bytes',[])),x.get('state',x.get('error',x.get('status')))],
                '#ffc568' if x.get('mask') else None)
