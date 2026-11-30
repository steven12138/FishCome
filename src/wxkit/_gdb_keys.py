"""gdb side of wxkit.keys.KeyTrap (sourced after _gdb_ops.py)."""

import json
import os
import struct
import sys

import gdb


def key_trap(config_path):
    config = json.load(open(config_path))
    sys.path.insert(0, config['src'])
    from wxkit.keys import key_from_pass, load_keys, save_keys, save_passphrase

    inferior = gdb.selected_inferior()
    base, folder = config['base'], config['dir']
    pages = {}

    def read(address, size):
        return inferior.read_memory(address, size).tobytes()

    def pointer(address):
        return struct.unpack('<Q', read(address, 8))[0]

    def page_for(salt):
        if salt not in pages:
            for root, _, files in os.walk(config['storage']):
                if '/db_storage' not in root:
                    continue
                for name in files:
                    if name.endswith('.db'):
                        path = os.path.join(root, name)
                        try:
                            with open(path, 'rb') as stream:
                                page = stream.read(4096)
                        except OSError:
                            continue
                        if len(page) == 4096:
                            pages[page[:16]] = (path.split('/db_storage/')[1], page)
        return pages.get(salt, ('?', b''))

    class Derive(gdb.Breakpoint):
        def stop(self):
            try:
                ctx, cipher = int(gdb.parse_and_eval('$r14')), int(gdb.parse_and_eval('$rbx'))
                size = struct.unpack('<i', read(cipher + 4, 4))[0]
                if not 0 < size <= 512:
                    return False
                masked = read(pointer(cipher + 0x18), size)
                salt = read(pointer(ctx + 0x48), 16)
                name, page = page_for(salt)
                if not page:
                    pages.pop(salt, None)          # a database created just now: look again next time
                found = key_from_pass(masked, page) if page else None
                if found and len(found) > 2:
                    save_passphrase(config['out'], found[2])     # derives later databases too
                if found:
                    keys = load_keys(config['out'])
                    keys[salt.hex()] = found[1].hex() + salt.hex()
                    save_keys(config['out'], keys)
                print(f'NATIVE_DBKEY {name} {"OK " + found[0] if found else "unverified"}', flush=True)
            except Exception as error:      # never leave WeChat stopped on our account
                print('NATIVE_DBKEY_ERROR ' + repr(error), flush=True)
            return False

    Derive(f'*{base + 0x89C14D2:#x}', internal=True)
    if config.get('click'):
        wait_for_idle()          # the breakpoint is re-inserted on every re-attach
        click_button({'base': base, **config['click']})
    open(os.path.join(folder, 'armed.json'), 'w').write('{}')
    print('NATIVE_TRAP_ARMED', flush=True)

    last = {}
    gdb.events.stop.connect(lambda event: last.__setitem__('event', event))
    while True:
        last.clear()
        try:
            gdb.execute('continue')
        except gdb.error as error:
            print('NATIVE_TRAP_END ' + str(error), flush=True)
            return
        if not isinstance(last.get('event'), gdb.SignalEvent):
            continue
        idle = main_thread_idle()
        for request in sorted(f for f in os.listdir(folder) if f.startswith('req-')):
            path = os.path.join(folder, request)
            try:
                job = json.load(open(path))
            except (OSError, ValueError):
                continue
            if job.get('op') == 'click' and not idle:
                continue         # stopped mid-work: the requester's next SIGINT nudge retries it
            os.unlink(path)
            reply = {'ok': True}
            if job['op'] == 'stop':
                open(os.path.join(folder, f"reply-{job['token']}.json"), 'w').write(json.dumps(reply))
                print('NATIVE_TRAP_STOP', flush=True)
                return
            try:
                if job['op'] == 'click':
                    click_button({'base': base, 'button': job['button'], 'labels': job['labels']})
                else:
                    reply = {'ok': False, 'error': 'unknown op'}
            except Exception as error:
                reply = {'ok': False, 'error': str(error)}
            open(os.path.join(folder, f"reply-{job['token']}.json"), 'w').write(json.dumps(reply))
