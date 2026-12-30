"""将所有访问入口解析到受限的 RAM 或经核对的外设寄存器。"""
import math
import struct
from backend import DEMO, F1, F4, RAM, RAM_SIZE
from descriptions import number


def hx(v, w=32):
    return f'0x{v:0{w//4}X}' if isinstance(v, int) else '—'


def decode(raw, item):
    value = (raw >> item['shift']) & ((1 << item['bits'])-1)
    kind = item['type']
    if kind == 'float':
        value = struct.unpack('<f', value.to_bytes(4, 'little'))[0]
        if not math.isfinite(value):
            raise ValueError('非有限浮点数')
    if kind == 'int' and value >= 1 << (item['bits']-1):
        value -= 1 << item['bits']
    return value


def _check_constraint(field, value):
    c = field.get('constraint')
    if c == 'blocked' or c == 'enum' and str(value) not in field.get('enums', {}) or (
            isinstance(c, list) and not c[0] <= value <= c[1]):
        raise PermissionError('SVD 写入约束不允许此值')


class Access:
    def bind(self, spec, write=False, single=False):
        """先校验实际总线访问，再处理字段与显示类型。"""
        if self.level != '型号已确认':
            raise PermissionError('需确认目标型号，当前为 '+self.level)
        name = spec.get('name', '')
        reg, field, symbol = None, None, None
        if name in self.regs:
            reg = self.regs[name]
        elif name and name.rpartition('.')[0] in self.regs:
            reg = self.regs[name.rpartition('.')[0]]
            field = reg['fields'].get(name.rpartition('.')[2])
            if not field:
                raise ValueError('位域不存在 '+name)
        elif name:
            if name in self.symbols:
                symbol = self.symbols[name]
            else:
                matches = [s for s in self.symbols.values() if s['name'] == name]
                if len(matches) > 1:
                    raise ValueError('重名，请使用 name@0x地址')
                if not matches:
                    raise ValueError('无静态地址，检查导入、下标、动态位置或优化: '+name)
                symbol = matches[0]
            if symbol['type'] in ('structure_type', 'union_type', 'array_type'):
                raise ValueError('请指定成员或下标')
        source = reg or symbol or spec
        addr, width = number(source['address']), number(source.get('width', 32))
        if width not in (8, 16, 32) or addr % (width//8) or not 0 <= addr <= 2**32-width//8:
            raise ValueError('非法位宽、地址越界或未对齐')
        if name and ('address' in spec and number(spec['address']) != addr or
                     'width' in spec and number(spec['width']) != width):
            raise ValueError('映射已变化，请重新核对地址及位宽')
        end = addr+width//8
        ram_end = RAM + RAM_SIZE[self.target]
        mask = (1 << width)-1
        effect, mode = '', 'normal'
        if RAM <= addr < end <= ram_end:
            if reg:
                raise PermissionError('SVD 与 RAM 映射冲突')
        else:
            if self.target == DEMO:
                authorized = addr in (0x40000000, 0x40000004, 0x40000008, 0x4000000c)
            elif self.target in F1:
                authorized = 0x40010800 <= addr < 0x40011800 and addr % 1024 in (0,4,8,12)
            elif self.target in F4:
                authorized = 0x40020000 <= addr < 0x40022400 and addr % 1024 in (0,4,8,12,16,20,32,36)
            else:
                authorized = False
            candidates = self.by_address.get(addr, [])
            if not authorized or len(candidates) != 1 or width != 32 or candidates[0]['width'] != width:
                raise PermissionError(hx(addr)+' 不在已核准 RAM / 唯一安全外设范围，禁止 Flash、保护区和未知映射')
            reg = candidates[0]
            access = reg.get('access')
            if access not in ('read-only', 'read-write', 'write-only'):
                raise PermissionError('寄存器权限不明确或仅可写一次')
            fields = reg['fields']
            effect = reg.get('readAction', '')
            modes = set()
            mask, used = 0, 0
            for key, f in fields.items():
                effect = effect or f.get('readAction', '')
                bits = ((1 << f['bits'])-1) << f['shift']
                if used & bits and write:
                    raise PermissionError('重叠位域')
                used |= bits
                if f.get('access') in ('write-only', 'writeOnce', 'read-writeOnce') and access != 'write-only':
                    raise PermissionError('混合写入语义，禁止通用访问')
                if f.get('access') in ('read-write', 'write-only') and 'reserved' not in key.lower():
                    mask |= bits
                    modes.add(f.get('modifiedWriteValues', 'normal'))
            mode = next(iter(modes)) if len(modes) == 1 else 'mixed'
            if not write and (access == 'write-only' or field and field.get('access') == 'write-only'):
                raise PermissionError('只写寄存器禁止读取')
            if effect and (write or not single):
                raise PermissionError('读取有副作用 '+effect+'，仅允许确认后单次读取')
            if write:
                if access == 'read-only' or not mask or mode not in ('normal', 'oneToClear'):
                    raise PermissionError('只读、保留位、混合语义或缺少可写字段')
                if self.target.startswith('STM'):
                    input_offset = 8 if self.target in F1 else 16
                    if addr % 1024 == input_offset or mode != 'normal' or access != 'read-write':
                        raise PermissionError('GPIO 输入寄存器或语义冲突')
                    if addr % 1024 in ((12,) if self.target in F1 else (4,20)):
                        mask &= 0xffff
                if access == 'write-only' and mode != 'oneToClear':
                    raise PermissionError('只写寄存器无安全通用编辑方式')
        shift, bits = (field['shift'], field['bits']) if field else (0, width)
        kind = spec.get('type', (symbol or {}).get('type', 'uint'))
        if kind == 'float' and bits != 32:
            raise ValueError('float 需要 32 位')
        item = dict(address=addr, width=width, name=name or (reg or {}).get('name', hx(addr)),
                    shift=shift, bits=bits, type=kind, effect=effect, mode=mode, mask=mask,
                    fields=(reg or {}).get('fields', {}))
        if write:
            val = number(spec['value'])
            if not 0 <= val < 1 << bits:
                raise ValueError('数值超出位宽，写入使用无符号原始位模式')
            affected = ((1 << bits)-1) << shift
            if field and affected & ~mask:
                raise PermissionError('不可改写保留位或只读位')
            if field:
                _check_constraint(field, val)
            if mode == 'oneToClear' and (val << shift) & ~mask:
                raise PermissionError('W1C 只允许选中的可写位')
            item.update(value=val, affected=affected, constraint=(reg or {}).get('constraint'))
        return item

    def preview(self, item, old):
        """生成总线写值。W1C 无读改写，普通写入保留只读位。"""
        shift, value = item['shift'], item['value']
        if item['mode'] == 'oneToClear':
            result = value << shift
        else:
            result = (old & ~item['affected']) | (value << shift)
            if (old ^ result) & ~item['mask']:
                raise PermissionError('不可更改保留位或只读位')
        _check_constraint(item, result)
        for f in item['fields'].values():
            _check_constraint(f, (result >> f['shift']) & ((1 << f['bits'])-1))
        return result
