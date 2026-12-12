"""Capture FlowAgent demo scenes from the live site with headless Edge (Chrome DevTools Protocol).
Viewport 1600x900 CSS at 1.2x = 1920x1080 frames. Output: video/shots/*.png + meta.json (highlight boxes)."""
import base64, json, os, socket, struct, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "shots"); os.makedirs(OUT, exist_ok=True)
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PORT, BASE, SCALE = 9341, "https://ps13-flowagent.vercel.app", 1.2
META = {}


class WS:
    def __init__(self, url):
        hostport, path = url[5:].split("/", 1)
        host, port = hostport.split(":")
        self.s = socket.create_connection((host, int(port)))
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        self.extra = buf.split(b"\r\n\r\n", 1)[1]
        self.id = 0

    def _rx(self, n):
        out = b""
        if self.extra:
            out, self.extra = self.extra[:n], self.extra[n:]
        while len(out) < n:
            c = self.s.recv(n - len(out))
            if not c:
                raise ConnectionError
            out += c
        return out

    def send(self, text):
        d = text.encode(); h = bytearray([0x81]); n = len(d)
        if n < 126: h.append(0x80 | n)
        elif n < 65536: h.append(0xFE); h += struct.pack(">H", n)
        else: h.append(0xFF); h += struct.pack(">Q", n)
        m = os.urandom(4); h += m
        self.s.sendall(bytes(h) + bytes(b ^ m[i % 4] for i, b in enumerate(d)))

    def recv(self):
        parts = []
        while True:
            b1, b2 = self._rx(2); n = b2 & 0x7F
            if n == 126: n = struct.unpack(">H", self._rx(2))[0]
            elif n == 127: n = struct.unpack(">Q", self._rx(8))[0]
            parts.append(self._rx(n))
            if b1 & 0x80:
                return b"".join(parts).decode("utf-8", "replace")

    def call(self, method, **params):
        self.id += 1; my = self.id
        self.send(json.dumps({"id": my, "method": method, "params": params}))
        while True:
            msg = json.loads(self.recv())
            if msg.get("id") == my:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})


def js(ws, expr):
    r = ws.call("Runtime.evaluate", expression=f"(async () => {{ {expr} }})()", awaitPromise=True, returnByValue=True)
    return r.get("result", {}).get("value")


def shot(ws, name, boxes_js=None):
    boxes = js(ws, boxes_js) if boxes_js else []
    img = ws.call("Page.captureScreenshot", format="png")["data"]
    open(os.path.join(OUT, name + ".png"), "wb").write(base64.b64decode(img))
    META[name] = [[v * SCALE for v in b] for b in (boxes or [])]
    print("shot", name, len(META[name]), "boxes")


# JS helpers: scroll an element (found by selector + text) to the middle and return its box
FIND = """const find = (sel, txt) => [...document.querySelectorAll(sel)].find(e => !txt || e.innerText.includes(txt));
const box = e => { if (!e) return null; const r = e.getBoundingClientRect(); return [r.x - 6, r.y - 6, r.width + 12, r.height + 12]; };
const focus = (sel, txt) => { const e = find(sel, txt); if (e) e.scrollIntoView({block: 'center'}); return e; };"""


def detail(ws, name, doc, items, scroll_to=None):
    """Open a document, centre one element, highlight the listed (selector, text) elements."""
    js(ws, f"select({doc}); await new Promise(r => setTimeout(r, 2500)); return 1")
    tgt = scroll_to or items[0]
    js(ws, FIND + f"focus({json.dumps(tgt[0])}, {json.dumps(tgt[1])}); await new Promise(r => setTimeout(r, 600)); return 1")
    shot(ws, name, FIND + f"return {json.dumps(items)}.map(([s, t]) => box(find(s, t))).filter(Boolean)")


def main():
    prof = os.path.join(HERE, "edge-profile")
    edge = subprocess.Popen([EDGE, "--headless=new", f"--remote-debugging-port={PORT}", f"--user-data-dir={prof}",
                             "--no-first-run", "--hide-scrollbars", "--window-size=1600,900", "about:blank"])
    try:
        page = None
        for _ in range(100):
            time.sleep(0.3)
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json"))
            except Exception:
                continue
            page = next((t for t in tabs if t["type"] == "page"), None)
            if not page:
                req = urllib.request.Request(f"http://127.0.0.1:{PORT}/json/new?about:blank", method="PUT")
                page = json.load(urllib.request.urlopen(req))
            break
        ws = WS(page["webSocketDebuggerUrl"])
        ws.call("Page.enable"); ws.call("Runtime.enable")
        ws.call("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=SCALE, mobile=False)
        ws.call("Page.navigate", url=BASE); time.sleep(4)
        js(ws, "await fetch('/api/reset', {method: 'POST'}); location.reload(); return 1"); time.sleep(4)
        shot(ws, "A_empty", FIND + "return [box(find('button', 'Run sample batch'))]")

        # run the batch: the page itself drives /api/process-next; grab frames while it works
        js(ws, "document.querySelector('button.primary').click(); return 1")
        i = 0
        t0 = time.time()
        while time.time() - t0 < 90:
            time.sleep(0.9)
            shot(ws, f"B_run_{i:02d}")
            i += 1
            s = json.loads(urllib.request.urlopen(BASE + "/api/stats").read())
            if s["total"] and not s["in_flight"]:
                break
        time.sleep(2.5)
        shot(ws, "C_kpis", FIND + "return [box(document.querySelector('#kpis'))]")
        js(ws, FIND + "focus('#docs', ''); return 1"); time.sleep(0.6)
        shot(ws, "C_docs", FIND + "return [box(document.querySelector('#docs').closest('.card'))]")

        detail(ws, "D_noise", 4, [(".reasons", "archived"), (".timeline li", "Classify")])
        detail(ws, "D_split", 8, [(".timeline li", "entity track"), (".recs", "")], scroll_to=(".timeline li", "Extract"))
        detail(ws, "D_selfcorr", 12, [(".timeline li.retry", ""), (".timeline li", "self-correction")])
        detail(ws, "D_convert", 2, [(".timeline li", "converted AUD")])
        detail(ws, "D_dup", 10, [(".timeline li", "duplicate(s)"), (".recs", "")], scroll_to=(".timeline li", "Dedupe"))
        detail(ws, "D_escalate", 11, [(".reasons", "implausible"), (".recs", "")], scroll_to=(".recs", ""))

        # analyst fixes the typo (121 kt -> 12.1 kt = 12,100 t) and approves
        js(ws, FIND + """const inp = [...document.querySelectorAll('.recs tr[data-id] input[data-k=value]')].find(i => +i.value > 100000);
            inp.value = '12100'; inp.style.outline = '3px solid #f2a93b'; focus('.recs', ''); return 1""")
        time.sleep(0.6)
        shot(ws, "E_review", FIND + "return [box(document.querySelector('.recs')), box(find('button', 'Approve'))]")
        js(ws, "[...document.querySelectorAll('button')].find(b => b.innerText.includes('Approve')).click(); return 1")
        time.sleep(3)
        js(ws, FIND + "focus('.timeline li', 'analyst approved'); return 1"); time.sleep(0.6)
        shot(ws, "E_approved", FIND + "return [box(find('.timeline li', 'analyst approved'))]")
        js(ws, "window.scrollTo(0, 0); return 1"); time.sleep(2)
        shot(ws, "F_final", FIND + "return [box(document.querySelector('#kpis'))]")
        META["_stats"] = json.loads(urllib.request.urlopen(BASE + "/api/stats").read())
        META["_csv"] = urllib.request.urlopen(BASE + "/api/records?format=csv").read().decode()
        json.dump(META, open(os.path.join(OUT, "meta.json"), "w"), indent=1)
        print("done", META["_stats"]["decisions"])
    finally:
        edge.kill()


if __name__ == "__main__":
    main()
