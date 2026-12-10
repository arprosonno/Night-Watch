# Usage: python app.py   (one terminal),  python test.py Night_Watch_Night_0.json  (another)
import json, sys, time, threading, urllib.request, urllib.error
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000"
night = json.load(open(sys.argv[1], encoding="utf-8"))
bad = 0
def send(d):
    global bad
    req = urllib.request.Request(URL + "/decide", json.dumps(d["event"]).encode(), {"Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=9); st, body = r.status, json.load(r)
    except urllib.error.HTTPError as e:
        st, body = e.code, json.load(e)
    want = d["body"]
    diff = {k: (body.get(k), v) for k, v in want.items() if k != "explanation" and body.get(k) != v}
    if st != d["status"] or diff:
        bad += 1
        print("seq", d["event"].get("seq"), "status", st, "want", d["status"], "(got, want):", diff)
threads, prev = [], None
for d in night["deliveries"]:
    w = d.get("wave")
    if w == "seq" or w != prev:
        for t in threads: t.join()
        threads = []
    t = threading.Thread(target=send, args=(d,)); t.start(); threads.append(t); prev = w
    time.sleep(0.05)
    if w == "seq": t.join()
for t in threads: t.join()
print("mismatches:", bad, "/", len(night["deliveries"]))
