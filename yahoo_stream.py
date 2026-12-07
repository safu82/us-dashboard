"""Yahoo's live price stream, used for the overnight session.

Yahoo's REST endpoints (v8 chart, v7 quote) stop at 20:00 ET: as of the first
23/5 session (Sun 6 Dec 2026) neither carries overnight trades. The websocket
that yahoo.com itself uses does: at 22:05 ET that night it pushed NVDA at
137.54 with marketHours=4 while the chart endpoint still ended at Friday
19:59. So overnight prices come from here, and everything else stays on the
chart endpoint.

The stream is unofficial, like the chart endpoint. If it stops working the
worker just has no overnight prints and writes nothing, as before.

Messages are base64 protobuf (Yahoo's PricingData), either bare or wrapped as
JSON {"type": "pricing", "message": "<base64>"}. Only the fields used here
are decoded: 1 id, 2 price (float), 3 time (sint64 ms), 7 marketHours.
"""

import base64
import json
import struct
import threading
import time

import websocket

STREAM_URL = 'wss://streamer.finance.yahoo.com/'


def _varint(b, i):
    shift = result = 0
    while True:
        c = b[i]
        i += 1
        result |= (c & 0x7f) << shift
        shift += 7
        if not c & 0x80:
            return result, i


def decode_pricing(raw):
    """Decode one stream message into {'id', 'price', 'time', 'market_hours'}
    (time in epoch seconds), or None if it isn't a usable price tick."""
    if isinstance(raw, bytes):
        raw = raw.decode('ascii', 'ignore')
    raw = raw.strip()
    if raw.startswith('{'):
        try:
            raw = json.loads(raw).get('message') or ''
        except ValueError:
            return None
    try:
        b = base64.b64decode(raw)
    except Exception:
        return None
    fields, i = {}, 0
    try:
        while i < len(b):
            key, i = _varint(b, i)
            num, wire = key >> 3, key & 7
            if wire == 0:
                v, i = _varint(b, i)
            elif wire == 5:
                v = struct.unpack('<f', b[i:i + 4])[0]
                i += 4
            elif wire == 1:
                v = struct.unpack('<d', b[i:i + 8])[0]
                i += 8
            elif wire == 2:
                ln, i = _varint(b, i)
                v = b[i:i + ln]
                i += ln
            else:
                break
            fields[num] = v
    except (IndexError, struct.error):
        return None
    sym = fields.get(1)
    price = fields.get(2)
    t = fields.get(3)
    if not isinstance(sym, bytes) or not isinstance(price, float) or not isinstance(t, int):
        return None
    t = (t >> 1) ^ -(t & 1)          # zigzag sint64
    if price <= 0:
        return None
    return {'id': sym.decode('utf-8', 'ignore'), 'price': float(price),
            'time': t / 1000.0, 'market_hours': fields.get(7)}


class PriceStream:
    """Background websocket subscriber holding the latest tick per symbol.
    Reconnects on its own; start() once, set_symbols() as the book changes."""

    def __init__(self, log=print):
        self._log = log
        self._lock = threading.Lock()
        self._latest = {}
        self._symbols = set()
        self._ws = None
        self._stop = threading.Event()
        self._thread = None

    def start(self, symbols):
        self.set_symbols(symbols)
        if self._thread and self._thread.is_alive():
            if not self._stop.is_set():
                return
            self._thread.join(timeout=35)   # a stop() still winding down
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='yahoo-stream', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        with self._lock:
            self._latest.clear()

    def set_symbols(self, symbols):
        # Index symbols (^GSPC...) don't trade, so there is nothing to stream.
        new = {s for s in symbols if s and not s.startswith('^')}
        with self._lock:
            added = new - self._symbols
            self._symbols = new
        ws = self._ws
        if added and ws is not None:
            try:
                ws.send(json.dumps({'subscribe': sorted(added)}))
            except Exception:
                pass

    def latest(self, since):
        """{symbol: tick} for ticks stamped at or after `since` (epoch seconds)."""
        with self._lock:
            return {s: t for s, t in self._latest.items() if t['time'] >= since}

    def _run(self):
        backoff = 5
        while not self._stop.is_set():
            try:
                ws = websocket.create_connection(STREAM_URL, timeout=30,
                                                 header=['User-Agent: Mozilla/5.0'])
                self._ws = ws
                with self._lock:
                    syms = sorted(self._symbols)
                ws.send(json.dumps({'subscribe': syms}))
                self._log(f'stream: connected, {len(syms)} symbols')
                backoff = 5
                while not self._stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue          # quiet spell, keep listening
                    if not raw:
                        raise ConnectionError('stream closed')
                    tick = decode_pricing(raw)
                    if tick:
                        with self._lock:
                            prev = self._latest.get(tick['id'])
                            if prev is None or tick['time'] >= prev['time']:
                                self._latest[tick['id']] = tick
            except Exception as e:
                if self._stop.is_set():
                    break
                self._log(f'stream: {type(e).__name__}: {e} - reconnecting in {backoff}s')
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 120)
            finally:
                ws, self._ws = self._ws, None
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
