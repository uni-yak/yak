"""构建并定向验证首批 full 待确认候选，不生成确认或发布收据。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import sys
import subprocess
import tempfile

OK = {
    'batch_drop': b'ok\n', 'chained_actions': b'33\n',
    'closed_range': b'24\n', 'loop_basic': b'10\n',
    'tuple_values': b'1234\ntuple-values\n', 'tuple_owning': b'tuple-owning\n',
    'tuple_rollback': b'12\ntuple-rollback\n', 'tuple_stage1': b'tuple-stage1\n',
}
BAD = {
    'chain_arity': 2001, 'drop_arity': 2001, 'drop_expr_in_value': 2001,
    'if_let_fallible': 3004, 'closed_range_u8_max': 3005, 'if_let_non_fallible': 3008,
}
TUPLE_BAD = {
    'tuple_single': (5824, b'(17u8,)', None), 'tuple_view': (5825, b'&u64', None),
    'tuple_bounds': (5826, b'.2', None), 'tuple_radix': (5826, b'0x1', None),
    'tuple_copy': (5827, b'owning);', 6), 'tuple_local_move': (5827, b'.0', None),
    'tuple_borrow_part': (5827, b'borrowed.0', 8), 'tuple_borrow_move': (6204, b'borrowed);', 8),
}
TUPLE_UNITS = ('tuple_left', 'tuple_right', 'tuple_bridge', 'tuple_cross')
BASE = Path('test/ok/flow/labeled_break.yak')
DYNAMIC_RANGE = Path('test/full/ok/range_runtime.yak')
OBS_SOURCE = Path('test/full/obs/tuple_observe.yak')
OBS_HARNESS = Path('test/full/obs/observe.c')
OWNED = (
    Path('compiler/min/build.sh'), Path('compiler/min/lib'), Path('compiler/min/src'),
    Path('compiler/min/host/stream'), Path('compiler/full/build.sh'),
    Path('compiler/full/selfhost.sh'), Path('compiler/full/src/driver'),
    Path('compiler/full/src/desugar'), Path('spec'), Path('tools/target.sh'),
    Path('tools/native_stream.sh'),
    Path('tools/link.sh'), Path('tools/coff_sections.py'), Path('tools/elf_headers.py'),
    Path('tools/error_codes.py'), Path('tools/pe_digest.py'), Path('tools/symgen'), Path('versions.lock'), BASE,
)


def require(condition, context):
    if not condition:
        raise RuntimeError(context)


def copy_source(source, destination):
    if source.is_dir():
        shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__'))
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def run(root, args, data=None, *, env=None):
    return subprocess.run(args, cwd=root, input=data, env=env, capture_output=True, timeout=120)


def success(proc, label):
    require(proc.returncode == 0, f'{label}: 退出 {proc.returncode}\n{proc.stdout!r}\n{proc.stderr!r}')


def frame(data):
    return struct.pack('<I', len(data)) + data


def tool(root, executable, args, src, inputs=()):
    argv = b''.join(a.encode('ascii') + b'\0' for a in args)
    data = b''.join(frame(key) + frame(value) for key, value in ((b'src', src), *inputs))
    return run(root, [str(executable)], b'YKH1' + frame(argv) + data)


def frames(raw):
    def field(pos):
        require(pos + 4 <= len(raw), 'YKH1 帧长度截断')
        end = pos + 4 + struct.unpack_from('<I', raw, pos)[0]
        require(end <= len(raw), 'YKH1 帧载荷截断')
        return raw[pos + 4:end], end

    result = {}
    pos = 0
    while pos < len(raw):
        name, pos = field(pos)
        payload, pos = field(pos)
        require(name and name not in result, f'无效响应帧名 {name!r}')
        result[name] = payload
    return result


def compile_source(root, executable, target, name, source, *, role='root', audit=False, interfaces=()):
    args = ['--diag=jsonl']
    if target == 'linux-x64':
        args.append('--target=linux-x64')
    args += ['src', name, role]
    if audit:
        args.append('--emit-ysm')
    inputs = [(f'iface{i}', value) for i, value in enumerate(interfaces)]
    return tool(root, executable, args + [key for key, _ in inputs], source,
                [(key.encode('ascii'), value) for key, value in inputs])


def reject(proc, name, codes=None):
    require(proc.returncode == 1, f'{name}：预期诊断退出 1，实际 {proc.returncode}: {proc.stderr!r}')
    outputs = frames(proc.stdout)
    require(not proc.stderr and set(outputs) == {b'diag'},
            f'{name}：拒绝只允许诊断帧，实际 {list(outputs)!r}，stderr={proc.stderr!r}')
    raw = outputs[b'diag']
    require(raw.endswith(b'\n') and b'\r' not in raw, f'{name}：预期 LF 结尾的 JSONL')
    rows = [json.loads(line) for line in raw.splitlines()]
    errors = [row for row in rows if row['severity'] == 'error']
    actual = [row['code'] for row in errors]
    require(actual and (codes is None or actual == codes), f'{name}：预期 {codes}，实际 {actual}')
    return errors


def reject_at(root, executable, target, name, source, code, marker, length=None):
    require(source.count(marker) == 1, f'{name}：诊断定位标记必须唯一：{marker!r}')
    row, = reject(compile_source(root, executable, target, name, source), name, [code])
    expected = {'off': source.index(marker), 'len': len(marker) if length is None else length}
    require(row['unit'] == name and row['span'] == expected,
            f"{name}：预期 E{code} 位置 {expected}，实际 {row!r}")
    print(f'通过：{executable.stem} {name} E{code}，位置精确且无编译产物', flush=True)


def closed_program(upper):
    return (b'function main(): void { let arr: [u8; 4] = [1u8, 2u8, 3u8, 4u8]; '
            b'let view: &[u8] = &arr[0u8..=' + upper + b']; @assert(@len(view) == 0u64); return; }\n')


def regressions(root, target, minimum, full):
    for name, upper in (
        ('range_cast_sum', b'((255u16 as u8) + 0u8)'),
        ('range_signed_max', b'((126i16 as i8) + 1i8)'),
        ('range_wide_max', b'(18446744073709551614u64 + 1u64)'),
    ):
        reject_at(root, full, target, name, closed_program(upper), 3005, upper)

    move_call = (b'function take(x: u8[]): void { @drop(x); return; } '
                 b'function main(): void { var x: u8[] = []; take((x.move())); return; }\n')
    reject_at(root, full, target, 'chain_grouped_move', move_call, 6201, b'(x.move())', 1)
    prefixed_move = move_call.replace(b'x.move()', b'@move(x)')
    reject_at(root, minimum, target, 'base_grouped_move', prefixed_move, 6201, b'(@move(x))', 1)

    for name, statement, marker in (
        ('chain_grouped_drop', b'(x.drop());', b'x.drop()'),
        ('chain_drop_target', b'x.drop() = x;', b'x.drop()'),
        ('chain_move_arity_target', b'x.move(1u8) = x;', b'x.move(1u8)'),
    ):
        source = b'function main(): void { var x: u8[] = []; ' + statement + b' return; }\n'
        reject_at(root, full, target, name, source, 2001, marker)

    batch = (b'function main(): void { let x: u8 = 0u8; let arr: [u8; 1] = [1u8]; '
             b'@drop(x, arr[0]); return; }\n')
    reject_at(root, full, target, 'batch_projection', batch, 6206, b'arr[0]')
    repeat = b'function main(): void { var x: u8[] = []; @drop(x, x); return; }\n'
    reject_at(root, full, target, 'batch_duplicate', repeat, 6003, b'x, x', 1)

    def borrowed(statement):
        return (b'function bad(r: &u8[]:ReadWrite): void { ' + statement +
                b' return; } function main(): void { return; }\n')

    base_drop = borrowed(b'@drop(*r);')
    reject_at(root, minimum, target, 'base_borrowed_drop', base_drop, 6204, b'@drop')
    reject_at(root, full, target, 'batch_borrowed_drop',
              borrowed(b'let x: u8 = 0u8; @drop(x, *r);'), 6204, b'*r')
    reject_at(root, full, target, 'chain_borrowed_drop', borrowed(b'(*r).drop();'), 6204, b'(*r).drop()')

    for name, compiler, loop, jump in (
        ('base_unknown_break', minimum, b'while true', b'break'),
        ('base_unknown_continue', minimum, b'while true', b'continue'),
        ('full_unknown_break', full, b'loop', b'break'),
        ('full_unknown_continue', full, b'loop', b'continue'),
    ):
        source = b'function main(): void { outer: ' + loop + b' { ' + jump + b' missing; } return; }\n'
        reject_at(root, compiler, target, name, source, 4002, jump)
    unreachable = b'function main(): void { while true { return; break missing; } return; }\n'
    reject_at(root, minimum, target, 'base_unreachable_label', unreachable, 4002, b'break')

    # 跳转边不能把在目标循环之外仍可见的所有者排除在合流之外。
    for name, compiler, loop in (('base_outer_owner', minimum, b'while true'),
                                 ('full_outer_owner', full, b'loop')):
        source = (b'function probe(flag: bool): void { var keep: u8[] = []; outer: ' + loop +
                  b' { if flag { @drop(keep); break outer; } break outer; } '
                  b'@drop(keep); return; } function main(): void { probe(false); return; }\n')
        reject_at(root, compiler, target, name, source, 6003, b'@drop(keep); return;', 5)

    # 括号隔开点号成员和调用时，候选必须保留基座对普通字段调用的诊断。
    field = b'function main(): void { var x: u8[] = []; (x.drop)(); return; }\n'
    base = compile_source(root, minimum, target, 'grouped_field', field)
    candidate = compile_source(root, full, target, 'grouped_field', field)
    reject(base, '基座括号字段调用')
    reject(candidate, '候选括号字段调用')
    require(base.stdout == candidate.stdout, '候选不能把括号字段调用改写为所有权动作')
    print('通过：括号字段调用保留基座诊断', flush=True)


def link_case(root, target, suffix, bash, env, relative, *dependencies):
    name = Path(relative).stem
    built = run(root, [bash, 'tools/link.sh', *dependencies, relative, '--no-run', '--target', target,
                       '--native-compiler', f'tmp/build/yakc_full.{suffix}', '--out-dir', 'tmp/runs'], env=env)
    success(built, f'链接 {name}')
    return str(root / f'tmp/runs/{name}/{name}.{suffix}')


def runtime_range(root, target, suffix, bash, env):
    exe = link_case(root, target, suffix, bash, env, DYNAMIC_RANGE.as_posix())
    proc = run(root, [exe], b'\x02')
    success(proc, '运行时 u8 闭区间')
    require(proc.stdout == b'before\nthree\nafter\n' and not proc.stderr, '正常上界输出不符')
    # 只抑制宿主的崩溃对话框或转储，不改写子进程的退出状态。
    if target == 'win-x64':
        import ctypes
        kernel = ctypes.windll.kernel32
        old = kernel.GetErrorMode()
        kernel.SetErrorMode(old | 0x0002)
        try:
            proc = run(root, [exe], b'\xff')
        finally:
            kernel.SetErrorMode(old)
        trap = proc.returncode & 0xffffffff == 0x80000003
    else:
        import resource
        old = resource.getrlimit(resource.RLIMIT_CORE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, old[1]))
        try:
            proc = run(root, [exe], b'\xff')
        finally:
            resource.setrlimit(resource.RLIMIT_CORE, old)
        trap = proc.returncode == -signal.SIGTRAP
    require(trap and proc.stdout == b'before\n' and not proc.stderr,
            f'预期上界加一触发原生算术陷阱，实际 {proc.returncode} {proc.stdout!r} {proc.stderr!r}')
    print('通过：同一运行产物按 u8 原宽度捕获上界加一溢出', flush=True)


def successful_frames(proc, label, keys):
    success(proc, label)
    result = frames(proc.stdout)
    require(not proc.stderr and set(result) == keys and all(result.values()),
            f'{label}：预期帧 {keys!r}，实际 {list(result)!r}，stderr={proc.stderr!r}')
    return result


def section(raw, directory, kind):
    at = directory + (kind - 1) * 16
    actual, flags, off, length, count = struct.unpack_from('<HHIII', raw, at)
    require(actual == kind and flags == 0 and off + length <= len(raw), f'无效节目录 {kind}')
    return off, length, count


def signed(raw, start):
    data = bytearray(raw)
    data[start:start + 32] = bytes(32)
    data[start:start + 32] = hashlib.sha256(data).digest()
    return bytes(data)


def iface_export(raw, name):
    names, size, _ = section(raw, 56, 1)
    exports, _, count = section(raw, 56, 4)
    for index in range(count):
        pos = exports + index * 32
        offset, length = struct.unpack_from('<IH', raw, pos)
        require(offset + length <= size, '导出名越过名字节')
        if raw[names + offset:names + offset + length] == name:
            return struct.unpack_from('<III', raw, pos + 16)
    raise RuntimeError(f'接口缺少导出 {name!r}')


def builtin_type(slot):
    return struct.pack('<BHH', 1, 0x1000 + slot, 0)


def tuple_type(*elements):
    return struct.pack('<BI', 16, len(elements)) + b''.join(elements)


def tuple_modules(root, target, suffix, bash, env, minimum, full, full_scan):
    left, right, bridge, cross = TUPLE_UNITS
    sources = {name: (root / f'test/full/ok/{name}.yak').read_bytes() for name in TUPLE_UNITS}
    products = {}
    for name, imports in ((left, ()), (right, ()), (bridge, (left,)), (cross, (left, right, bridge))):
        scan = tool(root, full_scan, ['scan'], sources[name])
        success(scan, f'扫描 {name}')
        actual = tuple(row.split()[0].decode('ascii') for row in scan.stdout.splitlines())
        require(not scan.stderr and actual == imports, f'{name}：预期导入 {imports!r}，实际 {actual!r}')
        deps = [products[dep][b'iface'] for dep in imports]
        role = 'root' if name == cross else 'dep'
        proc = compile_source(root, full, target, name, sources[name], role=role, interfaces=deps)
        products[name] = successful_frames(proc, name, {b'obj', b'iface'})
        interface = products[name][b'iface']
        flags = 1 if name == cross else 3
        require(interface[:8] == b'YKIF' + struct.pack('<HH', 2, flags) and signed(interface, 24) == interface,
                f'{name}：接口能力标记或 SHA-256 不符')

    # 直接读取签名和摘要，不从测试源重建一个可能同样错误的布局。
    padded = tuple_type(builtin_type(1), builtin_type(4), builtin_type(1))
    starts = {}
    for name in (left, right):
        interface = products[name][b'iface']
        sigs, sig_size, _ = section(interface, 56, 5)
        _, off, length = iface_export(interface, b'padded')
        expected = struct.pack('<HH', 0, 1) + padded + padded
        require(off + length <= sig_size and interface[sigs + off:sigs + off + length] == expected,
                f'{name}：必须保留三项声明序和重复的 u8 位置')
        starts[name] = sigs + off + 4
        audited = compile_source(root, full, target, name, sources[name], role='dep', audit=True)
        audited = successful_frames(audited, f'{name} 审计发射', {b'obj', b'iface', b'ysm'})
        require(all(audited[key] == products[name][key] for key in (b'obj', b'iface')),
                f'{name}：审计不能改变对象或接口')
        ysm = audited[b'ysm']
        require(ysm[:8] == b'YKMI' + struct.pack('<HH', 7, 3) and signed(ysm, 28) == ysm,
                f'{name}：元组审计版本、标记或 SHA-256 不符')
        ysm_sigs, ysm_size, _ = section(ysm, 64, 1)
        functions, fn_size, fn_count = section(ysm, 64, 3)
        require(fn_size == fn_count * 32, '审计函数节尺寸不符')
        offsets = [struct.unpack_from('<I', ysm, functions + i * 32 + 4)[0] for i in range(fn_count)]
        require(any(off + len(expected) <= ysm_size and ysm[ysm_sigs + off:ysm_sigs + off + len(expected)] == expected
                    for off in offsets), f'{name}：审计函数签名须保留有序元组元素')
    interface = products[left][b'iface']
    wrapped, _, _ = iface_export(interface, b'Wrapped')
    layout, _, count = section(interface, 56, 6)
    rows = [struct.unpack_from('<IQBBH', interface, layout + i * 16) for i in range(count)]
    require((wrapped, 24, 8, 0, 0) in rows, 'Wrapped 的布局须为 24 字节、8 字节对齐')

    deps = tuple(products[name][b'iface'] for name in (left, right, bridge))
    swapped = compile_source(root, full, target, cross, sources[cross], interfaces=tuple(reversed(deps)))
    require(successful_frames(swapped, '反序装载接口', {b'obj', b'iface'}) == products[cross],
            '改变接口输入顺序不得改变对象或接口字节')
    into = sources[cross].replace(b'tuple_left::token()))', b'tuple_right::token()))')
    reject(compile_source(root, full, target, cross, into, interfaces=deps), '等布局非同一名义成员', [5001])
    arity = sources[cross].replace(b'(1u8, 4294967296u64, 4u8)', b'(1u8, 4294967296u64)')
    reject(compile_source(root, full, target, cross, arity, interfaces=deps), '结构维度不一致', [5001])
    order = sources[cross].replace(b'(1u8, 4294967296u64, 4u8)', b'(4294967296u64, 1u8, 4u8)')
    reject(compile_source(root, full, target, cross, order, interfaces=deps), '结构位置不一致', [5001, 5001])

    consumer = b'import tuple_left; function main(): void { @assert(tuple_left::plain() == 7u8); return; }\n'
    consumer_name = 'tuple_plain_consumer'
    compiled = compile_source(root, full, target, consumer_name, consumer, interfaces=(interface,))
    successful_frames(compiled, consumer_name, {b'obj', b'iface'})
    reject(compile_source(root, minimum, target, consumer_name, consumer, interfaces=(interface,)),
           'min 接口元组能力边界', [7012])
    plain_source = b'export function plain(): u8 { return 7u8; }\n'
    ordinary = successful_frames(compile_source(root, full, target, left, plain_source, role='dep'),
                                 '普通接口', {b'obj', b'iface'})[b'iface']
    require(struct.unpack_from('<H', ordinary, 6)[0] == 1, '普通公开签名必须沿用旧接口标记')
    successful_frames(compile_source(root, minimum, target, consumer_name, consumer, interfaces=(ordinary,)),
                      'min 普通接口', {b'obj', b'iface'})

    def change(raw, offset, value, *, redigest=True):
        updated = raw[:offset] + value + raw[offset + len(value):]
        return signed(updated, 24) if redigest else updated

    begin = starts[left]
    for label, corrupt in (
        ('接口摘要失配', change(interface, begin + 1, struct.pack('<I', 2), redigest=False)),
        ('元组维度过小', change(interface, begin + 1, struct.pack('<I', 1))),
        ('元组维度越界', change(interface, begin + 1, struct.pack('<I', 65537))),
        ('元组元素不是可存储类型', change(interface, begin + 6, struct.pack('<H', 0x100b))),
        ('无候选标记的元组签名', change(interface, 6, struct.pack('<H', 1))),
        ('无元组签名的候选标记', change(ordinary, 6, struct.pack('<H', 3))),
    ):
        invalid = compile_source(root, full, target, consumer_name, consumer, interfaces=(corrupt,))
        reject(invalid, label, [7012])
    print('通过：元组结构签名和布局、接口输入重排、名义身份及 6 种坏接口拒绝', flush=True)

    rel = f'test/full/ok/{cross}.yak'
    exe = link_case(root, target, suffix, bash, env, rel, *(f'test/full/ok/{name}.yak' for name in (left, right, bridge)))
    proc = run(root, [exe])
    success(proc, '运行多模块元组')
    require(proc.stdout == b'tuple-cross\n' and not proc.stderr, f'跨模块运行输出不符：{proc.stdout!r} {proc.stderr!r}')
    print('通过：跨模块元组值传递、名义投影和 24 字节聚合布局', flush=True)


def tuple_signature_positions(root, target, full):
    for name, signature, code, marker in (
        ('tuple_error_value', b'(AllocError, u8)', 5825, b'AllocError'),
        ('tuple_error_array', b'([AllocError; 1], u8)', 5825, b'AllocError'),
        ('tuple_error_slice', b'(&function(&[u8!AllocError]): u8, u8)', 5811, b'u8!AllocError'),
        ('tuple_write_slice', b'(&function(&[u8]:Write): u8, u8)', 6101, b'&[u8]:Write'),
        ('tuple_error_fn_result', b'(&function(): (&function(): u8)!AllocError, u8)', 5811, b'&function(): u8'),
    ):
        source = b'function main(): void { return; }\nexport function pick(x: ' + signature
        source += b'): u8 { return x.1; }\n'
        reject_at(root, full, target, name, source, code, marker)

    name = 'tuple_fn_sig'
    shape = b'(&function(&[u8]:ReadWrite, &u8!AllocError): (u8, u8)!AllocError, u8)'
    source = (b'export function pass(x: ' + shape + b'): ' + shape + b' { return x; }\n'
              b'export function plain(): u8 { return 7u8; }\n')
    producer = compile_source(root, full, target, name, source, role='dep')
    interface = successful_frames(producer, name, {b'obj', b'iface'})[b'iface']
    consumer = b'import tuple_fn_sig; function main(): void { @assert(tuple_fn_sig::plain() == 7u8); return; }\n'
    consumer_name = 'tuple_fn_use'
    ok = compile_source(root, full, target, consumer_name, consumer, interfaces=(interface,))
    successful_frames(ok, '合法函数引用签名往返', {b'obj', b'iface'})
    sigs, _, _ = section(interface, 56, 5)
    _, offset, _ = iface_export(interface, b'pass')
    # 函数签名头、元组头、函数引用头之后是首个切片参数。
    capability = sigs + offset + 4 + 5 + 3 + 1
    require(interface[capability - 1:capability + 1] == bytes((8, 1)), '首参须为 ReadWrite 切片')
    require(signed(interface, 24) == interface, '候选接口原始摘要须有效')

    def with_capability(cap):
        changed = signed(interface[:capability] + bytes((cap,)) + interface[capability + 1:], 24)
        require(signed(changed, 24) == changed and changed[:24] == interface[:24] and
                changed[56:capability] == interface[56:capability] and changed[capability] == cap and
                changed[capability + 1:] == interface[capability + 1:], '变体只可重签和修改首参能力')
        return changed

    read = compile_source(root, full, target, consumer_name, consumer, interfaces=(with_capability(0),))
    successful_frames(read, '接口合法 Read 切片', {b'obj', b'iface'})
    reject(compile_source(root, full, target, consumer_name, consumer, interfaces=(with_capability(2),)),
           '接口非法 Write 切片', [7012])
    print('通过：合法元组函数引用签名往返与非法 Write 切片拒绝', flush=True)


def tuple_audit(root, target, minimum, full):
    root_source = b'function main(): void { return; }\n'
    plain = (b'struct Envelope { field: u8, }\n'
             b'function first(box: &Envelope:Read): u8 { return box.field; }\n' + root_source)
    audited = [successful_frames(compile_source(root, exe, target, 'plain_audit', plain, audit=True),
                                 '基座私有审计', {b'obj', b'iface', b'ysm'}) for exe in (minimum, full)]
    require(audited[0] == audited[1] and audited[0][b'ysm'][:8] == b'YKMI' + struct.pack('<HH', 6, 1),
            '基座私有审计须沿用格式 6 且所有帧字节相同')
    tuple_decl = b'struct Envelope { pair: (u8, u64), }\n'
    for used in (False, True):
        source = tuple_decl + root_source
        if used:
            source = tuple_decl + b'function first(box: &Envelope:Read): u8 { return box.pair.0; }\n' + root_source
        name = 'tuple_audit_use' if used else 'tuple_audit_unused'
        result = compile_source(root, full, target, name, source, audit=True)
        image = successful_frames(result, name, {b'obj', b'iface', b'ysm'})[b'ysm']
        head = b'YKMI' + struct.pack('<HH', *((7, 3) if used else (4, 0)))
        require(image[:8] == head and signed(image, 28) == image, f'{name}：审计格式、标记或摘要错误')
        if used:
            expected = bytes((7, 0)) + tuple_type(builtin_type(1), builtin_type(4))
            sigs, sig_size, _ = section(image, 64, 1)
            locals_off, local_size, count = section(image, 64, 4)
            require(local_size == count * 16, 'YSM 局部节尺寸不符')
            offsets = [struct.unpack_from('<I', image, locals_off + 16 * i)[0] for i in range(count)]
            require(any(off + len(expected) <= sig_size and image[sigs + off:sigs + off + len(expected)] == expected
                        for off in offsets), f'{name}：私有位置投影的局部 TypeSig 应含完整有序元组')
    print('通过：仅实际写入元组 TypeSig 才升 YSM 格式；基座私有审计字节不变', flush=True)


def tuple_cleanup(root, target, suffix, bash, env, full):
    work = Path('tmp/tuple-observe')
    (root / work).mkdir()
    name = OBS_SOURCE.stem
    source = (root / OBS_SOURCE).read_bytes()
    result = compile_source(root, full, target, name, source)
    code = successful_frames(result, name, {b'obj', b'iface'})[b'obj']
    obj = (work / ('tuple.obj' if suffix == 'exe' else 'tuple.o')).as_posix()
    (root / obj).write_bytes(code)
    exe = (work / f'observe.{suffix}').as_posix()
    common = ['-std=c11', '-m64', '-O2', '-Wall', '-Wextra', '-Werror']
    wrap = ['--wrap=yak_rt_clone_value']

    def checked(args, label):
        success(run(root, args, env=env), label)

    if suffix == 'elf':
        compiler = env.get('YAK_ELF_CC') or 'cc'
        assembler = env.get('YAK_ELF_AS') or 'as'
        linker = env.get('YAK_ELF_LD') or 'ld'
        flags = common + ['-ffreestanding', '-fno-pie', '-fno-stack-protector', '-fno-ident',
                          '-fno-unwind-tables', '-fno-asynchronous-unwind-tables']
        runtime, values, observer = ((work / part).as_posix() for part in ('runtime.o', 'values.o', 'observe.o'))
        checked([assembler, '--64', '-o', runtime, 'runtime/src/linux/runtime.S'], '汇编清理观测运行时')
        for src, output in (('runtime/src/linux/values.c', values), (OBS_HARNESS.as_posix(), observer)):
            checked([compiler, *flags, '-c', src, '-o', output], f'构建清理观测对象 {src}')
        checked([linker, '-m', 'elf_x86_64', '-static', '--build-id=none', '-z', 'noexecstack',
                 '-e', 'observe_start', *wrap, '--wrap=yak_rt_alloc', '--wrap=yak_rt_free',
                 '-o', exe, obj, observer, runtime, values], '链接 ELF 清理观测器')
        checked([sys.executable, '-X', 'utf8', '-B', 'tools/elf_headers.py', 'executable', '--', exe],
                '校验静态 ELF 观测产物')
    else:
        # 与正常链接入口共用目标 GCC 选择；从当前原生 Bash 解析 MSYS 路径。
        select = 'source tools/target.sh; cc=$(yak_target_cc) || exit 2; exec "$cc" "$@"'
        flags = ['--no-insert-timestamp', *wrap, '--wrap=__imp_HeapAlloc', '--wrap=__imp_HeapFree']
        checked([bash, '-c', select, '观察链接', *common, '-Wl,' + ','.join(flags), '-o', exe,
                 OBS_HARNESS.as_posix(), obj, env['YAK_RUNTIME_OBJ'], '-lkernel32'], '链接 PE 清理观测器')

    proc = run(root, [str(root / exe)], env=env)
    (root / work / 'trace.txt').write_bytes(proc.stdout)
    success(proc, '运行元组清理观测器')
    expected = (b'0/0: 1 2 3 -3 -2 -1 4 -4\n'
                b'1/0: 1 2 3 -3 -2 -1 4 -4\n'
                b'2/0: 1 2 3 4 5 6 -3 -2 -1 7 -7 -6 -5 -4\n'
                b'3/0: 1 2 3 4 5 6 -6 -5 -4 -3 -2 -1\n'
                b'3/1: 1 2 3 4 5 0 -5 -4 -3 -2 -1\n'
                b'4/0: 1 2 3 -3 -2 4 5 -5 -4 -1\n')
    require(proc.stdout == expected and not proc.stderr,
            f'元组清理轨迹不符：{proc.stdout!r} {proc.stderr!r}')
    print('通过：元组五条正常清理轨迹和一次克隆中途失败回滚', flush=True)
    print(proc.stdout.decode('ascii'), end='', flush=True)


def probe(root, target, suffix, bash, env):
    minimum = root / f'tmp/bootstrap/main.{suffix}'
    min_scan = root / f'tmp/bootstrap/imports.{suffix}'
    full = root / f'tmp/build/yakc_full.{suffix}'
    full_scan = root / f'tmp/build/full_imports.{suffix}'
    for name, code in BAD.items():
        fixture = root / f'test/full/variants_bad/E{code}/{name}.yak'
        source = fixture.read_bytes()
        if name == 'closed_range_u8_max':
            reject_at(root, full, target, name, source, code, b'255u8];', 5)
        else:
            reject(compile_source(root, full, target, name, source), name, [code])
            print(f'通过：{name} E{code}', flush=True)
    regressions(root, target, minimum, full)
    for name, (code, marker, length) in TUPLE_BAD.items():
        source = (root / f'test/full/variants_bad/E{code}/{name}.yak').read_bytes()
        reject_at(root, full, target, name, source, code, marker, length)
    for name, stdout in OK.items():
        rel = f'test/full/ok/{name}.yak'
        source = (root / rel).read_bytes()
        scan = tool(root, full_scan, ['scan'], source)
        success(scan, f'full 扫描 {name}')
        require(scan.stdout == b'', f'{name} 应独立且不导入其他模块')
        reject(compile_source(root, minimum, target, name, source), f'min 边界 {name}')
        if name.startswith('tuple_'):
            min_result = tool(root, min_scan, ['scan'], source)
            require(min_result.returncode == 1 and (min_result.stdout or min_result.stderr),
                    f'min 扫描必须结构化拒绝 {name}')
        exe = link_case(root, target, suffix, bash, env, rel)
        executed = run(root, [exe])
        success(executed, f'运行 {name}')
        require(executed.stdout.replace(b'\r\n', b'\n') == stdout and not executed.stderr,
                f'{name}：预期 stdout={stdout!r}，实际 {executed.stdout!r}')
        print(f'通过：{name} 编译、链接、运行和 min 拒绝', flush=True)

    runtime_range(root, target, suffix, bash, env)

    tuple_modules(root, target, suffix, bash, env, minimum, full, full_scan)
    tuple_signature_positions(root, target, full)
    tuple_audit(root, target, minimum, full)
    tuple_cleanup(root, target, suffix, bash, env, full)

    source = (root / BASE).read_bytes()
    scans = [tool(root, exe, ['scan'], source) for exe in (min_scan, full_scan)]
    compiled = [compile_source(root, exe, target, BASE.stem, source, audit=True) for exe in (minimum, full)]
    for proc in scans + compiled:
        success(proc, '基座差分')
    require(scans[0].stdout == scans[1].stdout, '基座扫描输出不同')
    left, right = (successful_frames(proc, '基座审计', {b'obj', b'iface', b'ysm'}) for proc in compiled)
    for key in (b'obj', b'iface', b'ysm'):
        require(left[key] == right[key], f'基座 {key!r} 字节不同')
    print('通过：基座样本扫描输出、obj、iface 和 YSM 逐字节一致', flush=True)

    source = (root / 'test/full/ok/batch_drop.yak').read_bytes()
    batch = b'@drop(a, b, c);'
    require(source.count(batch) == 1, '批量顺序样本缺失或不唯一')
    outputs = []
    for form in (batch, b'@drop(c); @drop(b); @drop(a);', b'@drop(a); @drop(b); @drop(c);'):
        proc = compile_source(root, full, target, 'batch_drop', source.replace(batch, form))
        success(proc, f'析构顺序 {form!r}')
        outputs.append(frames(proc.stdout).get(b'obj'))
    require(all(outputs) and outputs[0] == outputs[1] and outputs[0] != outputs[2],
            '批量产物必须等于逆序单参产物，且不同于正序')
    print('通过：批量 @drop 逆序产物对照', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bash-executable', required=True, type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--target', required=True, choices=('win-x64', 'linux-x64'))
    parser.add_argument('--native-compiler', required=True, type=Path)
    parser.add_argument('--native-scanner', required=True, type=Path)
    args = parser.parse_args()
    require(args.bash_executable.is_absolute() and args.bash_executable.is_file(),
            '候选入口须提供当前 Bash 的绝对可执行文件路径')
    bash = str(args.bash_executable)
    target = args.target
    suffix = 'elf' if target == 'linux-x64' else 'exe'
    require((os.name == 'nt') == (suffix == 'exe'), '候选仅支持在原生目标宿主运行')
    require(not os.environ.get('YAK_PE_RUNNER'), '候选不接受 YAK_PE_RUNNER')
    tmp = Path.cwd() / 'tmp'
    require(not tmp.is_symlink() and tmp.resolve() == tmp, 'tmp 必须是仓库内实际目录')
    tmp.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='full-stage-', dir=tmp))
    print(f'首批候选独占目录：{root}', flush=True)
    exports = tuple(Path(f'test/full/ok/{name}.yak') for name in (*OK, *TUPLE_UNITS))
    exports += tuple(Path(f'test/full/variants_bad/E{code}/{name}.yak') for name, code in BAD.items())
    exports += tuple(Path(f'test/full/variants_bad/E{rule[0]}/{name}.yak') for name, rule in TUPLE_BAD.items())
    exports += (DYNAMIC_RANGE, OBS_SOURCE, OBS_HARNESS)
    inputs = tuple(p for p in OWNED if p != Path('tools/elf_headers.py') or suffix == 'elf')
    for path in inputs + exports:
        copy_source(path, root / path)
    bootstrap = root / 'tmp/bootstrap'
    bootstrap.mkdir(parents=True)
    for name, source in (('main', args.native_compiler), ('imports', args.native_scanner)):
        copy_source(source, bootstrap / f'{name}.{suffix}')
    env = dict(os.environ, LC_ALL='C', TZ='UTC')
    if suffix == 'elf':
        require(not env.get('YAK_RUNTIME_OBJ'), 'ELF 候选只使用源码构建运行时')
        copy_source(Path('runtime/src/linux'), root / 'runtime/src/linux')
        copy_source(Path('runtime/src/value_ops.inc'), root / 'runtime/src/value_ops.inc')
    else:
        runtime = Path(env.get('YAK_RUNTIME_OBJ') or 'runtime/out/win_x64/runtime.obj')
        copy_source(runtime, bootstrap / 'runtime.obj')
        env['YAK_RUNTIME_OBJ'] = 'tmp/bootstrap/runtime.obj'
    subprocess.run([bash, 'compiler/full/selfhost.sh', '--target', target,
                    '--out-dir', 'tmp/build', '--audit-dir', 'tmp/audit',
                    '--native-compiler', f'tmp/bootstrap/main.{suffix}',
                    '--native-scanner', f'tmp/bootstrap/imports.{suffix}'],
                   cwd=root, env=env, check=True)
    probe(root, target, suffix, bash, env)
    print('通过：首批 full 待确认候选定向验证', flush=True)


if __name__ == '__main__':
    main()
