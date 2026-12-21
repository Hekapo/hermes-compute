"""Browse only opt-in Hermes service names using the system Avahi daemon, never resolve targets."""

import json
import re
import socket
import sys
import time

SERVICE = '_hermes-cmp._tcp'
INSTANCE = re.compile(r'HC1-(windows|linux)-([A-Za-z0-9][A-Za-z0-9_.-]{0,49})')
BUS = 'org.freedesktop.Avahi'


def browse(interfaces):
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib  # ty: ignore[missing-module-member]  # runtime introspection

    if not 1 <= len(interfaces) <= 4 or 'lo' in interfaces:
        raise ValueError('explicit non-loopback interfaces required')
    indices = {socket.if_nametoindex(name) for name in interfaces}
    if len(indices) != len(interfaces) or 0 in indices:
        raise ValueError('invalid interfaces')
    bus = dbus.SystemBus(private=True, mainloop=DBusGMainLoop())
    loop = GLib.MainLoop()
    records, browsers, errors = set(), [], []

    def event(add, index, protocol, name, kind, domain, flags):
        if index not in indices or protocol != 0 or kind != SERVICE or domain != 'local':
            return
        match = INSTANCE.fullmatch(name)
        if not match:
            return
        record = (int(index), str(match[2]).lower(), str(match[1]))
        if not add:
            records.discard(record)
        elif len(records) < 128:
            records.add(record)

    def failed(*_):
        errors.append(True)
        loop.quit()

    try:
        server = dbus.Interface(bus.get_object(BUS, '/'), BUS + '.Server2')
        for index in indices:
            path = server.ServiceBrowserPrepare(index, 0, SERVICE, 'local', 0)
            browser = dbus.Interface(bus.get_object(BUS, path), BUS + '.ServiceBrowser')
            browsers.append(browser)
            browser.connect_to_signal('ItemNew', lambda *args: event(True, *args))
            browser.connect_to_signal('ItemRemove', lambda *args: event(False, *args))
            browser.connect_to_signal('Failure', failed)
            browser.Start()
        GLib.timeout_add(850, loop.quit)
        loop.run()
        if errors:
            raise RuntimeError('LAN lookup unavailable')
        return sorted({(name, system) for _, name, system in records})
    finally:
        bus.close()  # Avahi releases all browsers belonging to this private client.


def publish(group, interface):
    instance = 'HC1-linux-' + socket.gethostname()
    if (interface == 'lo' or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}', interface)
            or not INSTANCE.fullmatch(instance)):
        raise ValueError('invalid announcement scope')
    index = socket.if_nametoindex(interface)
    if index <= 0:
        raise ValueError('missing interface')
    try:
        group.AddService(index, 0, 0, instance, SERVICE, 'local', '', 22, [])
        group.Commit()
        for _ in range(25):
            if group.GetState() == 2:  # AVAHI_ENTRY_GROUP_ESTABLISHED
                break
            time.sleep(0.1)
        else:
            raise RuntimeError('announcement not confirmed')
        time.sleep(60)
    finally:
        group.Free()


def announce(interface):
    import dbus

    bus = dbus.SystemBus(private=True)
    try:
        server = dbus.Interface(bus.get_object(BUS, '/'), BUS + '.Server2')
        path = server.EntryGroupNew()
        publish(dbus.Interface(bus.get_object(BUS, path), BUS + '.EntryGroup'), interface)
    finally:
        bus.close()


if __name__ == '__main__':
    try:
        if sys.argv[1:2] == ['--announce'] and len(sys.argv) == 3:
            announce(sys.argv[2])
        else:
            print(json.dumps(browse(sys.argv[1:])))
    except Exception:
        sys.exit(2)
