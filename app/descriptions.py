"""只读解析 SVD / ELF。所有路径解析为物理地址后再走核心权限检查。"""
import hashlib
from io import BytesIO
from pathlib import Path
import re
from defusedxml import ElementTree
from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection


def number(value):
    if type(value) is int:
        return value
    if isinstance(value, str):
        value = value.strip().replace('#', '0b')
        return int(value, 10 if value.isdecimal() else 0)
    raise ValueError('需要整数或带 0x/0b 的整数')


def _text(node, key, default=''):
    return (node.findtext(key) or default).strip()


def _props(node, parent):
    p = dict(parent)
    for key in ('access', 'size', 'resetValue', 'readAction', 'modifiedWriteValues', 'description'):
        if node.find(key) is not None:
            p[key] = _text(node, key)
    wc = node.find('writeConstraint')
    if wc is not None:
        if wc.find('range') is not None:
            p['constraint'] = [number(_text(wc, 'range/minimum')), number(_text(wc, 'range/maximum'))]
        elif _text(wc, 'useEnumeratedValues') == 'true':
            p['constraint'] = 'enum'
        else:
            p['constraint'] = 'blocked'
    return p


def _elements(nodes, lookup, prefix):
    def inherit(node, seen):
        ref = node.get('derivedFrom')
        if not ref:
            return node
        if ref in seen or len(seen) > 32:
            raise ValueError('SVD 循环继承')
        base = lookup.get(ref if '.' in ref else prefix + ref)
        if base is None:
            raise ValueError('无法解析继承 ' + ref)
        base = inherit(base, seen | {ref})
        merged = type(node)(node.tag)
        merged.extend([x for x in base if node.find(x.tag) is None])
        merged.extend(node)
        return merged

    for node in nodes:
        n = inherit(node, set())
        count = number(_text(n, 'dim', '1'))
        if not 1 <= count <= 8192:
            raise ValueError('SVD 数组长度异常')
        indices = _text(n, 'dimIndex')
        labels = indices.split(',') if ',' in indices else []
        if '-' in indices:
            a, b = indices.split('-', 1)
            if a.isdecimal() and b.isdecimal():
                labels = [str(int(a)+k) for k in range(count)]
            elif len(a) == len(b) == 1:
                labels = [chr(ord(a)+k) for k in range(count)]
        for i in range(count):
            name = _text(n, 'name').replace('%s', labels[i].strip() if labels else str(i))
            yield n, name, i * number(_text(n, 'dimIncrement', '0'))


def _svd(data):
    root = ElementTree.fromstring(data, forbid_dtd=True)
    for n in root.iter():
        n.tag = n.tag.split('}')[-1]
    if root.tag != 'device' or root.find('peripherals') is None:
        raise ValueError('非 CMSIS-SVD 设备描述')
    lookup, regs = {}, {}

    def index(node, prefix):
        for child in node:
            if child.tag in ('peripheral', 'register', 'cluster', 'field'):
                key = prefix + _text(child, 'name')
                lookup[key] = child
                index(child, key + '.')
            elif child.tag in ('registers', 'fields', 'peripherals'):
                index(child, prefix)
    index(root, '')

    def expand(nodes, prefix, base, parent, ref):
        for n, name, offset in _elements(nodes, lookup, ref):
            if len(regs) >= 60000:
                raise ValueError('SVD 展开条目过多')
            path = prefix + name
            address = base + offset + number(_text(n, 'addressOffset'))
            props = _props(n, parent)
            sub = ref + _text(n, 'name') + '.'
            if n.tag == 'cluster':
                expand([x for x in n if x.tag in ('register', 'cluster')], path+'.', address, props, sub)
                continue
            width = number(props.get('size', '32'))
            if not 1 <= width <= 64 or not 0 <= address < 2**32:
                raise ValueError(path + ' 地址或位宽异常')
            fields = {}
            for f, fn, inc in _elements(n.findall('fields/field'), lookup, sub):
                if f.find('bitRange') is not None:
                    hi, lo = map(int, _text(f, 'bitRange').strip('[]').split(':'))
                elif f.find('lsb') is not None:
                    lo, hi = number(_text(f, 'lsb')), number(_text(f, 'msb'))
                else:
                    lo = number(_text(f, 'bitOffset'))
                    hi = lo + number(_text(f, 'bitWidth', '1')) - 1
                if not 0 <= lo+inc <= hi+inc < width or len(fields) >= 256:
                    raise ValueError(path+' 非法位域')
                enums = {}
                for ev in f.findall('enumeratedValues/enumeratedValue'):
                    try:
                        enums[str(number(_text(ev, 'value')))] = _text(ev, 'name')
                    except ValueError:
                        continue
                fields[fn] = dict(_props(f, props), shift=lo+inc, bits=hi-lo+1, enums=enums)
            if path in regs:
                raise ValueError('重复寄存器 '+path)
            regs[path] = dict(props, name=path, address=address, width=width, fields=fields,
                              reset=number(props['resetValue']) if 'resetValue' in props else None)
    for p, name, delta in _elements(root.findall('peripherals/peripheral'), lookup, ''):
        source = p.get('derivedFrom', _text(p, 'name'))
        expand([n for n in p.findall('registers/*') if n.tag in ('register', 'cluster')],
               name+'.', number(_text(p, 'baseAddress'))+delta, _props(p, _props(root, {})), source+'.')
    if not regs:
        raise ValueError('没有可解析寄存器')
    return _text(root, 'name', '未知'), regs, '须核对厂商访问语义'


# ========================【第 2 层】ELF 类型与静态地址 ========================
def _attr(die, key, default=None):
    attr = die.attributes.get('DW_AT_'+key)
    if attr is None:
        return default
    v = attr.value
    return v.decode(errors='replace') if isinstance(v, bytes) else v


def _type(die):
    for _ in range(32):
        if 'DW_AT_type' not in die.attributes:
            return None
        die = die.get_DIE_from_attribute('DW_AT_type')
        if die.tag not in ('DW_TAG_typedef', 'DW_TAG_const_type', 'DW_TAG_volatile_type', 'DW_TAG_restrict_type'):
            return die
    raise ValueError('DWARF 类型循环引用')


def _elf(data):
    elf = ELFFile(BytesIO(data))
    if elf['e_type'] != 'ET_EXEC':
        raise ValueError('需要有固定地址的可执行 ELF')
    symbols = {}
    for sec in elf.iter_sections():
        if isinstance(sec, SymbolTableSection):
            for s in sec.iter_symbols():
                if s.name and s['st_info']['type'] == 'STT_OBJECT' and isinstance(s['st_shndx'], int):
                    symbols[s.name, s['st_value']] = dict(name=s.name, address=s['st_value'],
                        size=s['st_size'], type='unknown', source='symtab')
    has_debug = elf.has_dwarf_info(strict=True)
    if has_debug:
        def add(name, addr, typ, source, depth=0):
            if depth > 12 or len(symbols) > 100000:
                raise ValueError('DWARF 展开超限')
            if typ is None:
                return
            tag = typ.tag[7:]
            size = _attr(typ, 'byte_size', 0)
            encoding = _attr(typ, 'encoding')
            kind = {4: 'float', 5: 'int', 6: 'int', 7: 'uint', 8: 'uint', 2: 'uint'}.get(encoding, tag)
            symbols[name, addr] = dict(name=name, address=addr, size=size, type=kind, source=source,
                                       typename=_attr(typ, 'name', tag))
            if tag in ('structure_type', 'union_type'):
                for m in typ.iter_children():
                    offset = _attr(m, 'data_member_location', 0 if tag == 'union_type' else None)
                    if m.tag == 'DW_TAG_member' and _attr(m, 'name') and isinstance(offset, int) and _attr(m, 'bit_size') is None:
                        add(name+'.'+_attr(m, 'name'), addr+offset, _type(m), source, depth+1)
            if tag == 'array_type':
                item = _type(typ)
                dims = [d for d in typ.iter_children() if d.tag == 'DW_TAG_subrange_type']
                if item is None or len(dims) != 1 or _attr(dims[0], 'lower_bound', 0) != 0:
                    return
                d = dims[0]
                count = _attr(d, 'count', _attr(d, 'upper_bound', -1)+1)
                stride = _attr(item, 'byte_size', 0)
                if stride and isinstance(count, int):
                    symbols[name, addr]['size'] = stride * count
                    for j in range(min(count, 8192)):
                        add(f'{name}[{j}]', addr+j*stride, item, source, depth+1)
        dwarf = elf.get_dwarf_info()
        for cu in dwarf.iter_CUs():
            source = _attr(cu.get_top_DIE(), 'name', '?')
            for die in cu.iter_DIEs():
                if die.tag != 'DW_TAG_variable' or not _attr(die, 'name'):
                    continue
                loc = _attr(die, 'location')
                if isinstance(loc, (bytes, list)) and len(loc) == 1+cu['address_size'] and loc[0] == 3:
                    addr = int.from_bytes(bytes(loc[1:]), 'little' if elf.little_endian else 'big')
                    add(_attr(die, 'name'), addr, _type(die), source)
    if not symbols:
        raise ValueError('没有可用的静态地址符号')
    items = {}
    for (name, addr), item in symbols.items():
        item['width'] = item['size']*8
        items[f'{name}@{addr:#x}'] = item
    return f"{elf['e_machine']} {elf.elfclass} {'LE' if elf.little_endian else 'BE'}", items, (
        '静态 DWARF + 符号，固件一致性未知' if has_debug else '仅符号与长度，无 DWARF，固件一致性未知')


def parse_file(path):
    """纯数据导入，成功后再由本地用户选择生效版本。"""
    path = Path(path).resolve()
    if not path.is_file() or path.stat().st_size > 64*1024*1024:
        raise ValueError('请选择 64 MiB 以内的常规文件')
    data = path.read_bytes()
    kind = 'ELF' if data.startswith(b'\x7fELF') else 'SVD'
    model, items, note = (_elf if kind == 'ELF' else _svd)(data)
    return dict(kind=kind, model=model, items=items, note=note, path=str(path),
                digest=hashlib.sha256(data).hexdigest(), count=len(items))
