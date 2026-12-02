"""Run one verified draft or click test on the main thread of the pinned client build."""

import json
import struct
import time

import gdb

# poll, select, epoll_wait, pselect6, ppoll, epoll_pwait, epoll_pwait2: the event loop's wait.
IDLE_SYSCALLS = {7, 23, 232, 270, 271, 281, 441}


def main_thread_idle():
    """Thread 1 is parked in its event loop's wait, not halfway through its own work.

    Calling into Qt from any other stop point re-enters code the main thread is
    still inside (a model update, a paint, a slot for the message that just
    arrived); when it resumes it walks freed or rebuilt objects and WeChat
    segfaults a moment later.
    """
    gdb.execute('thread 1', to_string=True)
    pc = int(gdb.parse_and_eval('$pc'))
    number = int(gdb.parse_and_eval('$orig_rax'))
    try:
        before = gdb.selected_inferior().read_memory(pc - 2, 2).tobytes()
    except gdb.MemoryError:
        return False
    return before == b'\x0f\x05' and number in IDLE_SYSCALLS      # stopped right after `syscall`


def wait_for_idle(attempts=50, pause=0.1):
    """Re-attach until the main thread is idle; nothing has been called before this returns."""
    pid = gdb.selected_inferior().pid
    for _ in range(attempts):
        if main_thread_idle():
            return
        gdb.execute('detach', to_string=True)
        time.sleep(pause)
        gdb.execute(f'attach {pid}', to_string=True)
    gdb.execute('thread 1', to_string=True)
    raise RuntimeError('WeChat main thread stayed busy; nothing was called')


def search_field(config):
    inferior = gdb.selected_inferior()
    base, master, field = (config[name] for name in ('base', 'master', 'field'))
    text = config['query'].encode('utf-16-le')
    units = len(text) // 2

    def read(address, size):
        return inferior.read_memory(address, size).tobytes()

    def pointer(address):
        return struct.unpack('<Q', read(address, 8))[0]

    def call(offset, result, params, args):
        values = ', '.join(f'({kind}){value:#x}' for kind, value in zip(params, args))
        return gdb.parse_and_eval(f'(({result} (*)({", ".join(params)})){base + offset:#x})({values})')

    def release(value):
        refs = struct.unpack('<i', read(value, 4))[0]
        if refs == 1:
            call(0xA3BB4D0, 'void', ('void *', 'long', 'long'), (value, 2, 8))
        elif refs > 1:
            inferior.write_memory(value, struct.pack('<i', refs - 1))
        elif refs != -1:
            raise RuntimeError('Invalid search string reference count')

    if (pointer(master) != base + 0xA6A7548 or pointer(master + 0x1B8) != field or
            pointer(field) != base + 0xA7E1E30):
        raise RuntimeError('The main search field changed before writing the query')
    if not 1 <= units <= 128:
        raise RuntimeError('Enter a search query of 1 to 128 UTF-16 code units')
    scratch = int(call(0xA66E210, 'void *', ('long',), (16,)))
    source = 0
    try:
        source = int(call(0xA3BB290, 'void *', ('long', 'long', 'long', 'int'), (2, 8, units + 1, 0)))
        if not scratch or not source:
            raise RuntimeError('Failed to allocate a native search string')
        refs, size, capacity, _, offset = struct.unpack('<iIIIq', read(source, 24))
        if refs != 1 or size or capacity < units + 1 or not 24 <= offset <= 32:
            raise RuntimeError('Unexpected search string allocation')
        inferior.write_memory(source + 4, struct.pack('<I', units))
        inferior.write_memory(source + offset, text + b'\0\0')
        inferior.write_memory(scratch, struct.pack('<Q', source))
        call(0x5FCA100, 'void', ('void *', 'void *'), (field, scratch))
        call(0x5FCA170, 'void', ('void *', 'void *'), (scratch + 8, field))
        actual = pointer(scratch + 8)
        try:
            _, length, _, _, data_offset = struct.unpack('<iIIIq', read(actual, 24))
            if length != units or read(actual + data_offset, length * 2) != text:
                raise RuntimeError('The search field did not contain the requested query')
        finally:
            release(actual)
        print('NATIVE_SEARCH_TEXT_VERIFIED', flush=True)
        call(0x4899320, 'void', ('void *', 'void *', 'int'), (master, scratch, 1))
        print('NATIVE_SEARCH_DISPATCHED', flush=True)
    finally:
        if source:
            release(source)
        if scratch:
            call(0xA66E220, 'void', ('void *',), (scratch,))


def select_session(config):
    inferior = gdb.selected_inferior()
    base = config['base']
    recipient = config['recipient'].encode()

    def read(address, length):
        return inferior.read_memory(address, length).tobytes()

    def pointer(address):
        return struct.unpack('<Q', read(address, 8))[0]

    def account(address):
        content = read(address, 24)
        if content[0] & 1:
            _, count, data = struct.unpack('<QQQ', content)
            return read(data, count) if 0 < count <= 128 else b''
        count = content[0] >> 1
        return content[1:1 + count] if count <= 22 else b''

    matches = []
    for table in config['tables']:
        try:
            if pointer(table) != base + 0xA6A7D20 or pointer(pointer(table + 8) + 8) != table:
                continue
            model = pointer(table + 0x1A8)
            if not model:
                continue
            vector = int(gdb.parse_and_eval(
                f'((void * (*)(void *, void *)){base + 0x48DF470:#x})'
                f'((void *){model:#x}, (void *){table + 0x178:#x})'
            ))
            start, end = struct.unpack('<QQ', read(vector, 16))
            if end < start or (end - start) % 16 or (end - start) > 16 * 20000:
                raise RuntimeError('Unexpected layout for the native session list')
            count = (end - start) // 16
            print(f'NATIVE_SESSION_LIST_ROWS {count}', flush=True)
            matches.extend((table, i) for i in range(count)
                           if (entry := pointer(start + i * 16)) and account(entry + 0x148) == recipient)
        except gdb.MemoryError:
            continue
    if len(matches) != 1:
        raise RuntimeError(f'Recipient matched {len(matches)} rows in the native session lists')
    table, index = matches[0]
    print(f'NATIVE_SESSION_ROW_MATCH {index}', flush=True)
    gdb.parse_and_eval(
        f'((void (*)(void *, int)){base + 0x48AE300:#x})((void *){table:#x}, {index})'
    )
    print('NATIVE_SESSION_SELECTION_RETURNED', flush=True)


def run_test(config):
    inferior = gdb.selected_inferior()
    base = config['base']
    view, editor, button = (config[name] for name in ('view', 'editor', 'button'))
    marker = config['message']
    shared_null = base + 0xACAD7A0
    scratch = 0
    input_data = 0

    def read(address, length):
        return inferior.read_memory(address, length).tobytes()

    def pointer(address):
        return struct.unpack('<Q', read(address, 8))[0]

    def write_pointer(address, value):
        inferior.write_memory(address, struct.pack('<Q', value))

    def call(offset, result, types, args):
        params = ', '.join(f'({kind}){value:#x}' for kind, value in zip(types, args))
        signature = ', '.join(types) or 'void'
        return gdb.parse_and_eval(f'(({result} (*)({signature})){base + offset:#x})({params})')

    def release_qstring(data):
        if not data:
            return
        count = struct.unpack('<i', read(data, 4))[0]
        if count == -1:
            return
        if count == 1:
            call(0xA3BB4D0, 'void', ('void *', 'long', 'long'), (data, 2, 8))
            return
        if count > 1:
            # GDB has stopped every thread while the debugger inspects this reference.
            inferior.write_memory(data, struct.pack('<i', count - 1))
            return
        raise RuntimeError('Invalid Qt string reference count')

    def recipient():
        data = read(view + 0x250, 24)
        if data[0] & 1:
            _, size, address = struct.unpack('<QQQ', data)
            if not 0 < size <= 128:
                raise RuntimeError('Unexpected recipient length')
            return read(address, size).decode()
        size = data[0] >> 1
        if not 0 < size <= 22:
            raise RuntimeError('Unexpected short recipient length')
        return data[1:1 + size].decode()

    def belongs_to_view(widget):
        for _ in range(10):
            private = pointer(widget + 8)
            if pointer(private + 8) != widget:
                return False
            widget = pointer(private + 16)
            if widget == view:
                return True
            if not widget:
                return False
        return False

    def validate_route():
        for address, offset in ((view, 0xA6A2CE8), (editor, 0xA6A2810), (button, 0xA8750F0)):
            if pointer(address) != base + offset:
                raise RuntimeError('A validated Qt object changed before operation')
        if not belongs_to_view(editor) or not belongs_to_view(button):
            raise RuntimeError('Editor and button do not belong to the same chat view')
        if recipient() != config['recipient']:
            raise RuntimeError('Recipient changed before operation')
        if qstring_data(pointer(button + 0x120)) not in ('Send', '发送'):
            raise RuntimeError('The matched button is no longer the Send button')

    def qstring_data(data):
        ref, size, _, _, offset = struct.unpack('<iIIIq', read(data, 24))
        if ref < -1 or size > 8192 or not 0 < offset < 2**31:
            raise RuntimeError('Unexpected Qt string layout')
        return read(data + offset, size * 2).decode('utf-16-le') if size else ''

    def editor_text():
        write_pointer(scratch, shared_null)
        write_pointer(scratch + 8, scratch)
        call(0x9FB9F80, 'void', ('void *', 'int', 'int', 'void **'), (editor, 1, 9, scratch + 8))
        value = pointer(scratch)
        try:
            return qstring_data(value)
        finally:
            release_qstring(value)

    def set_editor_text(data):
        write_pointer(scratch, data)
        write_pointer(scratch + 8, 0)
        write_pointer(scratch + 16, scratch)
        call(0x9FB9F80, 'void', ('void *', 'int', 'int', 'void **'), (editor, 0, 16, scratch + 8))

    def make_array(text, unit):
        encoded = text.encode('utf-16-le') if unit == 2 else text.encode()
        count = len(encoded) // unit
        data = int(call(0xA3BB290, 'void *', ('long', 'long', 'long', 'int'), (unit, 8, count + 1, 0)))
        if not data:
            raise RuntimeError('Qt array allocation failed')
        ref, size, capacity, _, offset = struct.unpack('<iIIIq', read(data, 24))
        if ref != 1 or size or capacity < count + 1 or not 24 <= offset <= 32:
            call(0xA3BB4D0, 'void', ('void *', 'long', 'long'), (data, unit, 8))
            raise RuntimeError('Qt allocation did not return the verified layout')
        inferior.write_memory(data + 4, struct.pack('<I', count))
        inferior.write_memory(data + offset, encoded + b'\0' * unit)
        return data

    def release_array(data, unit):
        count = struct.unpack('<i', read(data, 4))[0]
        if count == 1:
            call(0xA3BB4D0, 'void', ('void *', 'long', 'long'), (data, unit, 8))
        elif count > 1:
            inferior.write_memory(data, struct.pack('<i', count - 1))

    def stage_uri(uri):
        mime = int(call(0xA66E210, 'void *', ('long',), (16,)))     # operator new(sizeof(QMimeData))
        call(0xA4F5630, 'void', ('void *',), (mime,))               # QMimeData::QMimeData()
        if pointer(mime) != base + 0xAAE8650:
            raise RuntimeError('QMimeData construction did not produce the verified vtable')
        vtable = pointer(mime)
        fmt = make_array('text/uri-list', 2)
        data = make_array(uri + '\r\n', 1)
        try:
            write_pointer(scratch, fmt)
            write_pointer(scratch + 8, data)
            call(0xA4F63E0, 'void', ('void *', 'void *', 'void *'), (mime, scratch, scratch + 8))  # setData
            has = int(gdb.parse_and_eval(
                f'((char (*)(void *, void *)){pointer(vtable + 12 * 8):#x})((void *){mime:#x}, (void *){scratch:#x})'))
            if not has & 0xFF:
                raise RuntimeError('QMimeData did not keep the uri list')
            if pointer(pointer(editor) + 61 * 8) != base + 0x4971CF0:
                raise RuntimeError('The input field is not the verified insertFromMimeData override')
            print('NATIVE_MIME_STAGED', flush=True)
            gdb.parse_and_eval(f'((void (*)(void *, void *)){base + 0x4971CF0:#x})((void *){editor:#x}, (void *){mime:#x})')
        finally:
            release_array(fmt, 2)
            release_array(data, 1)
            write_pointer(scratch, 0)
            # deleteLater (QObject method 3) through the virtual qt_metacall: freed by the event loop
            gdb.parse_and_eval(f'((int (*)(void *, int, int, void **)){pointer(vtable + 2 * 8):#x})'
                               f'((void *){mime:#x}, 0, 3, (void **){scratch:#x})')

    def button_enabled():
        return not bool(struct.unpack('<I', read(button + 0x128, 4))[0] & 4)

    owned = []                     # heap blocks this call allocated (libc++ string bodies)

    def std_string(address, text):
        """Write a libc++ std::string holding ``text`` (UTF-8) at ``address``."""
        data = text.encode()
        if len(data) <= 22:                                   # short form: size << 1, bytes inline
            inferior.write_memory(address, bytes([len(data) << 1]) + data + b'\0' * (23 - len(data)))
            return
        capacity = (len(data) + 16) & ~15
        body = int(call(0xA66E210, 'void *', ('long',), (capacity,)))
        if not body:
            raise RuntimeError('String allocation failed')
        owned.append(body)
        inferior.write_memory(body, data + b'\0')
        inferior.write_memory(address, struct.pack('<QQQ', capacity | 1, len(data), body))

    def insert_mention(username, name):
        """ChatInputView::InsertMention(kernel::AtUsersMemberInfo): what picking someone in the
        @ list (or "@" on an avatar) does. The struct is {username, name, display name} (0x48)."""
        info = int(call(0xA66E210, 'void *', ('long',), (0x60,)))
        argv = int(call(0xA66E210, 'void *', ('long',), (16,)))
        if not info or not argv:
            raise RuntimeError('Mention allocation failed')
        try:
            inferior.write_memory(info, b'\0' * 0x60)
            std_string(info, username)
            std_string(info + 0x18, name)
            std_string(info + 0x30, name)
            write_pointer(argv, 0)
            write_pointer(argv + 8, info)
            # ChatInputView::qt_static_metacall(view, InvokeMetaMethod, 12 = InsertMention, argv)
            call(0x45F4180, 'void', ('void *', 'int', 'int', 'void **'), (view, 0, 12, argv))
        finally:
            call(0xA66E220, 'void', ('void *',), (info,))
            call(0xA66E220, 'void', ('void *',), (argv,))

    def insert_plain_text(data):
        # QTextEdit::qt_static_metacall(editor, InvokeMetaMethod, 27 = insertPlainText(QString), argv)
        write_pointer(scratch, data)
        write_pointer(scratch + 8, 0)
        write_pointer(scratch + 16, scratch)
        call(0x9FB9F80, 'void', ('void *', 'int', 'int', 'void **'), (editor, 0, 27, scratch + 8))

    validate_route()
    scratch = int(call(0xA66E210, 'void *', ('long',), (32,)))
    if not scratch:
        raise RuntimeError('Failed to allocate debugger argument storage')
    try:
        mode = config['mode']
        if mode == 'read':
            print('NATIVE_EDITOR_TEXT ' + json.dumps(editor_text()), flush=True)
            return
        if mode in ('inspect', 'clear', 'click'):
            matched = editor_text() == marker
            enabled = button_enabled()
            print(f'NATIVE_STAGE_STATE text_matches={matched} send_enabled={enabled}', flush=True)
            if mode == 'inspect':
                return
            if not matched:
                raise RuntimeError('The selected chat does not contain the exact test draft')
            if mode == 'clear':
                set_editor_text(shared_null)
                if editor_text():
                    raise RuntimeError('The test draft could not be cleared')
                print('NATIVE_DRAFT_CLEARED', flush=True)
                return
            if not enabled:
                raise RuntimeError('WeChat has not enabled the validated Send button')
            print('NATIVE_CLICK_STARTED', flush=True)
            call(0x5E81670, 'void', ('void *',), (button,))
            print('NATIVE_CLICK_RETURNED', flush=True)
            return
        if editor_text() or button_enabled():
            raise RuntimeError('A draft or other sendable content is already present')
        print('NATIVE_PREFLIGHT_OK', flush=True)
        if config['mode'] == 'preflight':
            return
        if config.get('uri'):
            # A picture goes in the way a paste or drop does: a QMimeData holding a
            # uri list, handed to the field's own insertFromMimeData. WeChat turns
            # it into its image object on the next event-loop pass, so the caller
            # confirms the staged draft (one object character) with "inspect".
            stage_uri(config['uri'])
            validate_route()
            print('NATIVE_DRAFT_VERIFIED', flush=True)
            return
        encoded = marker.encode('utf-16-le')
        count = len(encoded) // 2
        input_data = int(call(0xA3BB290, 'void *', ('long', 'long', 'long', 'int'), (2, 8, count + 1, 0)))
        if not input_data:
            raise RuntimeError('Qt string allocation failed')
        ref, size, capacity, _, offset = struct.unpack('<iIIIq', read(input_data, 24))
        if ref != 1 or size or capacity < count + 1 or not 24 <= offset <= 32:
            raise RuntimeError('Qt allocation did not return the verified layout')
        inferior.write_memory(input_data + 4, struct.pack('<I', count))
        inferior.write_memory(input_data + offset, encoded + b'\0\0')
        mentions = config.get('mentions') or []
        if mentions:
            for username, name in mentions:
                insert_mention(username, name)
            insert_plain_text(input_data)
        else:
            set_editor_text(input_data)
        verified = False
        try:
            validate_route()
            staged = editor_text()
            if mentions:
                # Each mention is an embedded object (U+FFFC, like a picture), then the text. Report the
                # exact draft so the caller's inspect / click / clear check against it.
                print('NATIVE_DRAFT_TEXT ' + json.dumps(staged), flush=True)
                text_matches = staged.endswith(marker) and staged.count('\ufffc') == len(mentions)
                marker = staged
            else:
                text_matches = staged == marker
            send_enabled = button_enabled()
            print(f'NATIVE_STAGE_STATE text_matches={text_matches} send_enabled={send_enabled}', flush=True)
            if not text_matches:
                raise RuntimeError('The native draft or Send state did not match')
            print('NATIVE_DRAFT_VERIFIED', flush=True)
            verified = True
        finally:
            if not verified and config['mode'] == 'stage':
                # The preflight saw an empty field, so whatever is there now is this attempt's own
                # draft: leave nothing behind that would block every later send.
                try:
                    set_editor_text(shared_null)
                    print('NATIVE_FAILED_DRAFT_CLEARED' if not editor_text() else 'NATIVE_FAILED_DRAFT_LEFT', flush=True)
                except Exception as error:      # never mask the original failure
                    print('NATIVE_FAILED_DRAFT_LEFT ' + str(error), flush=True)
            if config['mode'] == 'stage-check':
                validate_route()
                if editor_text() == marker:
                    set_editor_text(shared_null)
                if editor_text() or button_enabled():
                    raise RuntimeError('The temporary test draft was not cleared')
                print('NATIVE_DRAFT_CLEARED', flush=True)
    finally:
        if input_data:
            release_qstring(input_data)
        for body in owned:
            call(0xA66E220, 'void', ('void *',), (body,))
        call(0xA66E220, 'void', ('void *',), (scratch,))



BUTTON_CLASSES = {0xA8750F0: 'mmui::XOutlineButton', 0xA8746B0: 'mmui::XButton'}


def click_button(config):
    """Click one visible, enabled client button after checking its class, label and state.

    ``XOutlineButton`` (Send, Log In) goes through its own click function; an
    ``XButton`` (text links such as Switch Account) has no such function, so
    its parameterless ``clicked()`` signal is emitted through ``qt_metacall``,
    exactly what the widget does on a mouse release.
    """
    inferior = gdb.selected_inferior()
    base, button = config['base'], config['button']

    def read(address, size):
        return inferior.read_memory(address, size).tobytes()

    def pointer(address):
        return struct.unpack('<Q', read(address, 8))[0]

    def word(address):
        return struct.unpack('<I', read(address, 4))[0]

    def call(offset, result, types, args):
        params = ', '.join(f'({kind}){value:#x}' for kind, value in zip(types, args))
        return gdb.parse_and_eval(f'(({result} (*)({", ".join(types)})){base + offset:#x})({params})')

    def meta_string(meta, index):            # Qt 5 QByteArrayData table
        entry = pointer(meta + 8) + 24 * index
        size, offset = word(entry + 4), struct.unpack('<q', read(entry + 16, 8))[0]
        return read(entry + offset, size).decode(errors='replace') if 0 < size < 256 else ''

    vtable = pointer(button) - base
    if vtable not in BUTTON_CLASSES:
        raise RuntimeError('The object is no longer a client button')
    data = pointer(button + 0x120)
    _, size, _, _, offset = struct.unpack('<iIIIq', read(data, 24))
    if not 0 <= size < 64 or not 0 < offset < 2**31:
        raise RuntimeError('Unreadable button label')
    label = read(data + offset, size * 2).decode('utf-16-le') if size else ''     # icon buttons: ''
    if label not in config['labels']:
        raise RuntimeError(f'The button label changed to {label!r}')
    attributes = word(pointer(button + 0x28) + 8)
    if not attributes >> 15 & 1 or attributes & 1:       # WA_WState_Visible, WA_Disabled
        raise RuntimeError(f'The {label!r} button is hidden or disabled')
    meta = int(gdb.parse_and_eval(f'((void *(*)(void *)){pointer(pointer(button)):#x})((void *){button:#x})'))
    own = pointer(meta + 16)
    if meta_string(meta, word(own + 4)) != BUTTON_CLASSES[vtable]:
        raise RuntimeError('Unexpected button class')
    if vtable == 0xA8750F0:
        print('NATIVE_BUTTON_CLICK_STARTED ' + label, flush=True)
        call(0x5E81670, 'void', ('void *',), (button,))
        print('NATIVE_BUTTON_CLICK_RETURNED', flush=True)
        return
    # Absolute index of the own parameterless clicked() signal.
    inherited, parent = 0, pointer(meta)
    while parent:
        inherited += word(pointer(parent + 16) + 16)
        parent = pointer(parent)
    count, first, signals = word(own + 16), word(own + 20), word(own + 52)
    index = next((k for k in range(min(count, signals))
                  if meta_string(meta, word(own + 4 * first + 20 * k)) == 'clicked'
                  and word(own + 4 * first + 20 * k + 4) == 0), None)
    if index is None:
        raise RuntimeError('The button has no clicked() signal')
    argv = int(call(0xA66E210, 'void *', ('long',), (16,)))
    if not argv:
        raise RuntimeError('Failed to allocate debugger argument storage')
    try:
        inferior.write_memory(argv, b'\0' * 16)
        print('NATIVE_BUTTON_CLICK_STARTED ' + label, flush=True)
        gdb.parse_and_eval(f'((int (*)(void *, int, int, void **)){pointer(pointer(button) + 16):#x})'
                           f'((void *){button:#x}, 0, {inherited + index}, (void **){argv:#x})')
        print('NATIVE_BUTTON_CLICK_RETURNED', flush=True)
    finally:
        call(0xA66E220, 'void', ('void *',), (argv,))


# -- message context menu (quote …) and the pending-quote bar -------------------------------------
XMENU, XMENU_VIEW, COMPOSE_REFER = 0xA875B10, 0xA875FD8, 0xA6957F0
XMENU_CTOR = 0x5FDC4B0              # mmui::XMenu::XMenu
SHOW_BUBBLE_MENU = 0x4B18180        # ChatItemView: the bubble's context menu at a point (what a right-click calls)


def _qt(config):
    inferior = gdb.selected_inferior()
    base = config['base']

    def read(address, size):
        return inferior.read_memory(address, size).tobytes()

    def pointer(address):
        return struct.unpack('<Q', read(address, 8))[0]

    def word(address):
        return struct.unpack('<I', read(address, 4))[0]

    def call(offset, result, types, args):
        params = ', '.join(f'({kind}){value:#x}' for kind, value in zip(types, args))
        return gdb.parse_and_eval(f'(({result} (*)({", ".join(types)})){base + offset:#x})({params})')

    def children(widget):
        data = pointer(pointer(widget + 8) + 24)
        _, capacity, start, end = struct.unpack('<4i', read(data, 16))
        if not 0 <= start <= end <= capacity < 4096:
            raise RuntimeError('Unexpected Qt child list')
        if start == end:
            return []
        return [x for (x,) in struct.iter_unpack('<Q', read(data + 16 + start * 8, (end - start) * 8)) if x]

    def visible(widget):
        return bool(word(pointer(widget + 0x28) + 8) >> 15 & 1)

    def qstring(data):
        _, size, _, _, offset = struct.unpack('<iIIIq', read(data, 24))
        if not 0 <= size < 256 or not 16 <= offset < 64:
            raise RuntimeError('Unexpected Qt string layout')
        return read(data + offset, size * 2).decode('utf-16-le')

    def metacall(obj, index):
        """Invoke meta method ``index`` (absolute) with no arguments, e.g. a parameterless signal."""
        argv = int(call(0xA66E210, 'void *', ('long',), (16,)))
        if not argv:
            raise RuntimeError('Failed to allocate debugger argument storage')
        try:
            inferior.write_memory(argv, b'\0' * 16)
            gdb.parse_and_eval(f'((int (*)(void *, int, int, void **)){pointer(pointer(obj) + 16):#x})'
                               f'((void *){obj:#x}, 0, {index}, (void **){argv:#x})')
        finally:
            call(0xA66E220, 'void', ('void *',), (argv,))

    return inferior, base, read, pointer, word, call, children, visible, qstring, metacall


def message_menu(config):
    """Open one message's bubble menu (as a right-click does) and click the item labelled one of
    ``labels``. The cell is checked against the message's local id first."""
    inferior, base, read, pointer, word, call, children, visible, qstring, metacall = _qt(config)
    cell, local_id = config['cell'], config['local_id']
    row = pointer(cell + 0x230)
    if not row or word(row + 0x194) != local_id:
        raise RuntimeError('The message cell no longer shows that message')
    bubble = pointer(cell + 0x358)
    if not bubble:
        raise RuntimeError('The message has no bubble to open a menu on')
    x1, y1, x2, y2 = struct.unpack('<4i', read(pointer(bubble + 0x28) + 0x14, 16))
    created = []

    class MenuCreated(gdb.Breakpoint):           # the menu becomes its own window: catch it being made
        def stop(self):
            created.append(int(gdb.parse_and_eval('$rdi')))
            return False

    hook = MenuCreated(f'*{base + XMENU_CTOR:#x}', internal=True)
    point = int(call(0xA66E210, 'void *', ('long',), (16,)))
    try:
        inferior.write_memory(point, struct.pack('<ii', max(1, (x2 - x1) // 2), max(1, (y2 - y1) // 2)))
        call(SHOW_BUBBLE_MENU, 'void', ('void *', 'void *'), (cell, point))
    finally:
        hook.delete()
        call(0xA66E220, 'void', ('void *',), (point,))
    menus = [m for m in created if pointer(m) - base == XMENU]
    if len(menus) != 1:
        raise RuntimeError(f'Expected one new menu on the message, found {len(menus)}')
    menu = menus[0]
    items = {}
    for view in children(menu):
        if pointer(view) - base == XMENU_VIEW:
            items.setdefault(qstring(pointer(pointer(view + 0x1D8) + 0x110)), view)
    print('NATIVE_MENU_ITEMS ' + json.dumps(list(items)), flush=True)
    try:
        label = next((l for l in config['labels'] if l in items), None)
        if label is None:
            raise RuntimeError('The menu has no item ' + '/'.join(config['labels']))
        metacall(items[label], 32)                   # XView::clicked(): what releasing the mouse on it emits
        print('NATIVE_MENU_CLICKED ' + label, flush=True)
    finally:
        if visible(menu):
            metacall(menu, 25)                       # QWidget::close()


def clear_refer(config):
    """Cancel a pending quote: the ✕ on the bar above the input field (ComposeReferView)."""
    inferior, base, read, pointer, word, call, children, visible, qstring, metacall = _qt(config)
    view = config['view']

    def find(widget, depth=0):
        for child in children(widget):
            if pointer(child) - base == COMPOSE_REFER:
                return child
            if depth < 3:
                try:
                    found = find(child, depth + 1)
                except RuntimeError:
                    continue
                if found:
                    return found
        return 0

    bar = find(view)
    if not bar or not visible(bar):
        print('NATIVE_REFER_NONE', flush=True)
        return
    button = next((c for c in children(bar) if pointer(c) - base == 0xA8746B0), 0)    # mmui::XButton
    if not button:
        raise RuntimeError('The quote bar has no close button')
    click_button({**config, 'button': button, 'labels': [_button_label(read, pointer, button)]})
    print('NATIVE_REFER_CLEARED', flush=True)


def _button_label(read, pointer, button):
    data = pointer(button + 0x120)
    _, size, _, _, offset = struct.unpack('<iIIIq', read(data, 24))
    return read(data + offset, size * 2).decode('utf-16-le') if 0 < size < 64 and 0 < offset < 2**31 else ''
