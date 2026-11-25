#!/usr/bin/env python3
"""
Light node plugin, without hardware: a fake node on a pseudo-terminal.

  venv/bin/python test_light_node.py      -> ALL GOOD
"""
import json, os, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from sensors.light_plugin import LightSensor

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


class FakeNode:
    def __init__(self, ident='ID node-6 light_tsl2591 test'):
        self.master, slave = os.openpty(); self.path = os.ttyname(slave)
        self.ident, self.asked, self.stop, self.lines = ident, 0, False, []
        self.answered = False
        threading.Thread(target=self._rx, daemon=True).start()

    def send(self, line):
        os.write(self.master, (line + '\n').encode())

    def send_raw(self, text):
        os.write(self.master, text.encode())

    def _rx(self):
        buf = b''
        while not self.stop:
            try: buf += os.read(self.master, 256)
            except OSError: return
            while b'\n' in buf:
                l, buf = buf.split(b'\n', 1)
                self.lines.append(l.strip())
                if l.strip() == b'ID?':
                    self.asked += 1
                    if self.ident: self.send(self.ident); self.answered = True


def run(node, feed, seconds=5.0, hello=None, **cfg):
    s = LightSensor(dict({'enabled': True, 'device': node.path, 'id_timeout_s': 4}, **cfg))
    s.STALL_S = 3.0
    s.EN_WAIT_S = 2.4
    s.HELLO = hello
    out, err, stop = [], [], threading.Event()
    def target():
        try: s.stream(lambda r, started: out.append((r, started, time.time())), stop.is_set)
        except Exception as e: err.append(e)
    t = threading.Thread(target=target, daemon=True); t.start()
    feed(node)
    t.join(seconds)
    stop.set(); t.join(3)
    return s, out, err


def main():
    # 1. normal stream: identity first, then records; comments and pre-identity lines ignored
    n = FakeNode()
    def feed(n):
        time.sleep(0.3)                                        # the port is open (pyserial flushes input on open)
        n.send('# node-6 light_tsl2591 test')
        n.send('{"seq":0,"ms":100,"full":1,"ir":1,"gain":25,"it_ms":100,"lux":1.0}')        # before ID: must be ignored
        while n.asked == 0: time.sleep(0.05)
        time.sleep(0.2)
        n.send('{"seq":5,"ms":5000,"full":1300,"ir":500,"gain":25,"it_ms":100,"lux":80.5}')
        n.send('# as7341 NOT found (0x39 bus0)'); n.send('# as7341 NOT found (0x39 bus0)')      # repeated: recorded once
        n.send('{"seq":6,"ms":6000,"full":37888,"ir":37888,"gain":428,"it_ms":100,"lux":0.0,"sat":1}')
        n.send('{"seq":9,"ms":9000,"full":7106,"ir":859,"gain":1,"it_ms":300,"lux":22406.7,"settle":1}')
        n.send('{"seq":10,"ms":10000,"full":71')                                             # cut line
        n.send('{"seq":0,"ms":140,"full":900,"ir":300,"gain":25,"it_ms":100,"lux":57.0}')     # node rebooted
        n.send('{"seq":1,"ms":5001,"error":"no tsl2591"}')
        n.send_raw('{"seq":2,"ms":6001')                       # the node prints the head, then integrates for 600 ms
        time.sleep(0.8)                                        # (longer than the port's 0.5 s read timeout)
        n.send(',"full":1200,"ir":300,"gain":9876,"it_ms":600,"lux":0.07}')
        time.sleep(0.5)
    s, out, err = run(n, feed, seconds=6, hello=b'BUS?\n')
    notes = [r['data']['node_note'] for r, _, _ in out if 'node_note' in r['data']]
    out = [o for o in out if 'node_note' not in o[0]['data']]
    d = [r['data'] for r, _, _ in out]
    check("the node's '#' line from before the ID answer is recorded as a node_note once the node is known",
          notes[:1] == ['node-6 light_tsl2591 test'], notes)
    check('asks ID? and accepts the right node', s.identity == 'node-6 light_tsl2591 test' and n.asked >= 1, s.identity)
    check('readings before the identity are not recorded', d and d[0]['seq'] == 5, d[:1])
    check('raw counts, gain, exposure and lux pass through', d[0]['full'] == 1300 and d[0]['ir'] == 500 and d[0]['gain'] == 25
          and d[0]['it_ms'] == 100 and d[0]['lux'] == 80.5 and 'missed' not in d[0])
    check('saturated reading: flagged, lux is null', d[1].get('saturated') is True and d[1]['lux'] is None)
    check('missed lines counted from seq (6 -> 9 = 2 missed), settling flagged', d[2].get('missed') == 2 and d[2].get('settling') is True)
    check('a cut line is skipped; a seq going back = node_restart', d[3]['seq'] == 0 and d[3].get('node_restart') is True, d[3])
    check('a line printed in two pieces 0.8 s apart is joined and recorded', len(d) >= 5 and d[-1]['seq'] == 2 and d[-1]['it_ms'] == 600, d[-1:])
    check('node error line -> invalid record with the error', out[4][0]['valid'] is False and out[4][0]['errors'] == ['no tsl2591'])
    check('a repeated note is recorded once within NOTE_REPEAT_S', notes.count('as7341 NOT found (0x39 bus0)') == 1, notes)
    check('HELLO (BUS?) is sent once the node is known', n.lines.count(b'BUS?') == 1, n.lines)
    check('metadata carries the node identity', out[0][0]['metadata'].get('node') == 'node-6 light_tsl2591 test')
    r3 = [o for o in out if o[0]['data']['seq'] == 9][0]
    check('started = arrival minus the integration time', abs((r3[2] - r3[1]) - 0.3) < 0.15, r3[2] - r3[1])
    check('then silence -> TimeoutError (the collector restarts the stream)', err and isinstance(err[0], TimeoutError), err)
    n.stop = True

    # 2. a different board on that port is refused, nothing recorded
    n2 = FakeNode(ident='ID node-7 something 1')
    def feed2(n):
        while n.asked == 0: time.sleep(0.05)
        time.sleep(0.2); n.send('{"seq":1,"ms":1,"full":5,"ir":5,"gain":1,"it_ms":100,"lux":9}'); time.sleep(0.3)
    s2, out2, err2 = run(n2, feed2, seconds=4)
    check('wrong ID -> IOError, no records', err2 and isinstance(err2[0], IOError) and 'wrong device' in str(err2[0]) and not out2, (err2, out2))
    n2.stop = True

    # 3. a node that never answers ID? is refused after the timeout
    n3 = FakeNode(ident=None)
    def feed3(n):
        for i in range(8):
            n.send(json.dumps({'seq': i, 'ms': i, 'full': 5, 'ir': 5, 'gain': 1, 'it_ms': 100, 'lux': 9})); time.sleep(0.6)
    s3, out3, err3 = run(n3, feed3, seconds=3)
    check('no ID answer -> IOError after the timeout, no records', err3 and 'no "ID' in str(err3[0]) and not out3, (err3, len(out3)))
    n3.stop = True

    v = LightSensor({'enabled': True, 'device': '/dev/serial/by-id/does-not-exist'})
    check('validate(): missing device -> not loaded', v.validate()[0] is False)

    # 4. boards that share one USB ID (the ESP32 devkits): the node is found by its ID answer among the ports
    a, b = FakeNode(ident='ID node-21 optical_box test'), FakeNode()
    def feed4(_):
        while b.asked == 0: time.sleep(0.05)
        time.sleep(0.2)
        for i in range(3):
            b.send(json.dumps({'seq': i, 'ms': i, 'full': 50, 'ir': 5, 'gain': 1, 'it_ms': 100, 'lux': 9})); time.sleep(0.2)
    s4 = LightSensor({'enabled': True, 'device': '/nonexistent', 'id_timeout_s': 4, 'usb_id': '10c4:ea60'})
    s4._candidates = lambda: [a.path, b.path]
    out4, err4, stop4 = [], [], threading.Event()
    def target4():
        try: s4.stream(lambda r, started: out4.append(r), stop4.is_set)
        except Exception as e: err4.append(e)
    th = threading.Thread(target=target4, daemon=True); th.start()
    feed4(None); time.sleep(0.5); stop4.set(); th.join(4)
    check('two ports with one USB ID: the other board is released and ours is found by its ID',
          s4.identity == 'node-6 light_tsl2591 test' and a.asked >= 1 and len([r for r in out4 if r['valid']]) == 3,
          (s4.identity, a.asked, len(out4), err4))
    a.stop = b.stop = True

    # 4b. a node that does not answer at first (the ESP32 start-up fault): with en_resets the reader spends
    # EN pulses and keeps waiting instead of giving the port up at the first timeout
    late = FakeNode(ident=None)
    def feed_late(n):
        time.sleep(3.2); n.ident = 'ID node-6 light_tsl2591 test'
        t_end = time.time() + 8
        while not n.answered and time.time() < t_end: time.sleep(0.05)   # the ID? after the pulse is the first answered
        time.sleep(0.3)
        n.send(json.dumps({'seq': 0, 'ms': 1, 'full': 50, 'ir': 5, 'gain': 1, 'it_ms': 100, 'lux': 9})); time.sleep(0.3)
    s_l, out_l, err_l = run(late, feed_late, seconds=0.5, id_timeout_s=2, en_resets=2)
    check('en_resets: a node silent past the first ID timeout is reset and then found',
          s_l.identity == 'node-6 light_tsl2591 test' and not err_l and any(r['valid'] for r, _, _ in out_l),
          (s_l.identity, err_l, len(out_l)))
    late.stop = True
    never = FakeNode(ident=None)
    s_n, out_n, err_n = run(never, lambda n: time.sleep(0.1), seconds=12.0, id_timeout_s=2, en_resets=1)
    check('en_resets: a node that never answers is given up after the pulses, saying how many',
          len(err_n) == 1 and 'after 1 EN reset' in str(err_n[0]), err_n)
    never.stop = True

    c5 = FakeNode(ident='ID node-21 optical_box test')
    s5 = LightSensor({'enabled': True, 'device': '/nonexistent', 'id_timeout_s': 3, 'usb_id': '10c4:ea60'})
    s5._candidates = lambda: [c5.path]
    err5 = []
    try: s5.stream(lambda r, started: None, lambda: False)
    except Exception as e: err5.append(e)
    check('no port answers with our ID -> IOError naming the USB ID', err5 and 'on any of 1 port' in str(err5[0]), err5)
    c5.stop = True

    import serial as _serial
    d6 = FakeNode()
    held = _serial.Serial(d6.path, 115200, exclusive=True)
    s6 = LightSensor({'enabled': True, 'device': '/nonexistent', 'id_timeout_s': 3, 'usb_id': '10c4:ea60'})
    s6._candidates = lambda: [d6.path]
    err6 = []
    try: s6.stream(lambda r, started: None, lambda: False)
    except Exception as e: err6.append(e)
    check('a port another plugin holds is skipped, not shared', err6 and d6.asked == 0, (err6, d6.asked))
    held.close(); d6.stop = True

    try:
        LightSensor({'enabled': True, 'usb_id': '067b:2303'})._candidates(); refused = False
    except ValueError:
        refused = True
    check('the PL2303 USB ID is refused outright', refused)
    check('without usb_id the configured device is the only candidate',
          LightSensor({'enabled': True, 'device': '/dev/x'})._candidates() == ['/dev/x'])

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
