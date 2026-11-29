import gdb, time, json, os
LOG = open(os.environ.get('TRAP_LOG', 'trap.log'), 'a', buffering=1)
def log(*a): print(*a, file=LOG, flush=True)
inf = gdb.selected_inferior()
def reg(name): return int(gdb.parse_and_eval(f'(long)${name}')) & 0xFFFFFFFFFFFFFFFF
def sreg(name): return int(gdb.parse_and_eval(f'(long)${name}'))
def cstr(addr, n=512):
    b = inf.read_memory(addr, n).tobytes(); return b.split(b'\0')[0].decode('utf-8', 'replace')
base = None
for line in open(f'/proc/{inf.pid}/maps'):
    if line.rstrip().endswith('/opt/wechat-universal/wechat'):
        base = int(line.split('-')[0], 16); break
log('START', time.ctime(), 'base', hex(base))
gdb.execute('catch syscall openat')
gdb.execute('catch syscall read pread64')
gdb.execute('disable 2')
pending = {}      # thread -> path (openat in flight)
fds = {}          # (fd) -> path
reads = {}        # thread -> (fd, buf, count)
watch = None
hits = 0
last = {}
def on_stop(ev):
    last['ev'] = ev
gdb.events.stop.connect(on_stop)
deadline = time.time() + float(os.environ.get('TRAP_SECONDS', '600'))
while time.time() < deadline:
    try:
        gdb.execute('continue', to_string=True)
    except (gdb.error, KeyboardInterrupt) as e:
        log('interrupted', e); break
    th = gdb.selected_thread().num
    ev = last.pop('ev', None)
    nums = [b.number for b in getattr(ev, 'breakpoints', [])] if ev else []
    if isinstance(ev, gdb.SignalEvent):
        log('SIGNAL', ev.stop_signal); 
        if ev.stop_signal in ('SIGINT',): break
        continue
    is_watch = watch is not None and any(n >= 3 for n in nums)
    try:
        nr = reg('orig_rax'); rax = sreg('rax')
    except gdb.error:
        continue
    entry = rax == -38
    if watch is not None and not (nr in (0, 17, 257) and entry) and not str(gdb.selected_frame().pc()) == '':
        pass
    # watchpoint hit?
    try:
        stop_pc = reg('pc')
    except gdb.error:
        continue
    out = None
    if is_watch:
        nr = -1
    if nr == 257:
        if entry:
            p = cstr(reg('rsi'))
            if 'Emoticon' in p or 'emoticon' in p:
                pending[th] = p
        elif th in pending:
            p = pending.pop(th)
            log('OPEN', p, 'fd', rax)
            if rax >= 0 and watch is None:
                fds[rax] = p; gdb.execute('enable 2')
        continue
    if nr in (0, 17):
        if entry:
            fd = reg('rdi')
            if fd in fds: reads[th] = (fd, reg('rsi'), reg('rdx'))
        elif th in reads:
            fd, buf, count = reads.pop(th)
            log('READ', fds.get(fd), 'buf', hex(buf), 'count', count, 'got', rax)
            if rax >= 48 and watch is None:
                log('  head', inf.read_memory(buf, 32).tobytes().hex())
                gdb.execute('disable 1'); gdb.execute('disable 2')
                gdb.execute(f'rwatch *(long *){buf + 16:#x}')
                watch = buf
        continue
    # anything else = watchpoint (or signal)
    hits += 1
    log(f'HIT {hits} thread {th} pc {stop_pc:#x} off {stop_pc - base:#x}')
    for r in ('rdi', 'rsi', 'rdx', 'rcx', 'r8', 'r9', 'rsp'):
        log(' ', r, hex(reg(r)))
    log(gdb.execute('bt 25', to_string=True))
    log(gdb.execute('x/12i $pc-24', to_string=True))
    if hits >= 6: break
log('END', time.ctime())
