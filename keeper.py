#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""keeper.py — auto-revival for the Celestial production Colab, runs on GitHub Actions.
Replaces the dead Railway VPS control plane. Logic:
  1. refresh access token (ADC creds from secret COLAB_CREDS)
  2. list assignments:
     - alive + healthy -> exit OK (cheap check)
     - alive + services dead -> run infra/boot_all.sh + restart loops
     - dead -> FULL REVIVE: assign VM, upload worker, launch, wait for DONE
  3. notify Discord webhook on any action
Secrets (env): COLAB_CREDS, GH_PAT, APP_ENV_B64, WD_ENV_B64, LAVALINK_PW, WEBHOOK_URL
"""
import base64, json, os, sys, time, uuid, secrets, string
from datetime import datetime, timezone
from urllib.parse import quote, urlencode
import requests
import websocket

COLAB = "https://colab.research.google.com"
OAUTH = "https://oauth2.googleapis.com/token"
TUN = "/tun/m"
XSSI = ")]}'\n"
REPO = "VRoDx/celestial-bot1"

CREDS = json.loads(os.environ["COLAB_CREDS"])
PAT = os.environ["GH_PAT"]
APP_ENV = base64.b64decode(os.environ["APP_ENV_B64"]).decode()
WD_ENV_TPL = base64.b64decode(os.environ["WD_ENV_B64"]).decode()
LAVALINK_PW = os.environ["LAVALINK_PW"]
WEBHOOK = os.environ.get("WEBHOOK_URL", "")
STATE = {}

def log(msg):
    print("[%s] %s" % (datetime.now(timezone.utc).strftime("%FT%TZ"), msg), flush=True)

def notify(text):
    if not WEBHOOK:
        return
    try:
        requests.post(WEBHOOK, json={"content": text[:1900]}, timeout=15)
    except Exception as e:
        log("notify failed: %s" % e)

# ---------- tun/m session backend ----------
def access_token(force=False):
    if (not force and STATE.get("at")
            and time.time() < STATE.get("at_exp", 0) - 600):
        return STATE["at"]
    r = requests.post(OAUTH, data={
        "client_id": CREDS["client_id"],
        "client_secret": CREDS.get("client_secret") or "d-FL95Q19q7MQmFpd7hHD0Ty",
        "refresh_token": CREDS["refresh_token"],
        "grant_type": "refresh_token"}, timeout=40)
    r.raise_for_status()
    tok = r.json()
    STATE["at"] = tok["access_token"]
    STATE["at_exp"] = time.time() + int(tok.get("expires_in", 3600))
    return STATE["at"]

def tun(method, path, params=None, headers=None, body=None, _retry=True):
    h = {"Accept": "application/json", "X-Colab-Client-Agent": "colab-cli",
         "Authorization": "Bearer " + access_token()}
    if headers:
        h.update(headers)
    p = {"authuser": "0"}
    if params:
        p.update(params)
    r = requests.request(method, COLAB + path, params=p, headers=h,
                          json=body, timeout=60)
    if r.status_code in (401, 403) and _retry:
        access_token(force=True)
        return tun(method, path, params, headers, body, _retry=False)
    return r

def parse_body(r):
    text = r.text or ""
    if text.startswith(XSSI):
        text = text[len(XSSI):]
    text = text.strip()
    return json.loads(text) if text else {}

def assignments():
    r = tun("GET", TUN + "/assignments")
    if r.status_code != 200:
        raise RuntimeError("assignments HTTP %s: %s" % (r.status_code, r.text[:200]))
    data = parse_body(r)
    assigns = data.get("assignments", [])
    for a in assigns:
        rpi = a.get("runtimeProxyInfo") or {}
        if rpi.get("token") and rpi.get("url"):
            STATE.setdefault("proxy", {})[a["endpoint"]] = {
                "token": rpi["token"], "url": rpi["url"],
                "exp": time.time() + int(rpi.get("tokenExpiresInSeconds", 3600))}
    return assigns

def ws_safe_uuid():
    s = str(uuid.uuid4())
    return s.replace("-", "_") + "." * (44 - len(s))

def assign():
    nbh = ws_safe_uuid()
    params = {"nbh": nbh, "variant": "DEFAULT", "accelerator": "NONE"}
    r = tun("GET", TUN + "/assign", params=params)
    if r.status_code == 412:
        raise RuntimeError("412 TooManyAssignments")
    body = parse_body(r) if r.status_code == 200 else {}
    if r.status_code != 200:
        raise RuntimeError("assign GET HTTP %s: %s" % (r.status_code, r.text[:200]))
    if "runtimeProxyInfo" in body:
        res = body
    else:
        time.sleep(1)
        r2 = tun("POST", TUN + "/assign", params=params,
                 headers={"X-Goog-Colab-Token": body["token"]})
        if r2.status_code != 200:
            raise RuntimeError("assign POST HTTP %s" % r2.status_code)
        res = parse_body(r2)
    rpi = res.get("runtimeProxyInfo") or {}
    STATE.setdefault("proxy", {})[res["endpoint"]] = {
        "token": rpi.get("token", ""), "url": rpi.get("url", ""),
        "exp": time.time() + int(rpi.get("tokenExpiresInSeconds", 3600))}
    return res

def pick():
    assigns = assignments()
    if not assigns:
        raise RuntimeError("no assignments")
    ep = assigns[0]["endpoint"]
    proxy = STATE.get("proxy", {}).get(ep) or {}
    if not proxy.get("token") or time.time() > proxy.get("exp", 0) - 300:
        assignments()
        proxy = STATE.get("proxy", {}).get(ep) or {}
    return {"endpoint": ep, "url": proxy["url"].rstrip("/"), "token": proxy["token"]}

def kheaders(ptok):
    return {"Accept": "application/json", "Content-Type": "application/json",
            "User-Agent": "Jupyter Kernel Client",
            "Authorization": "Bearer " + ptok,
            "X-Colab-Client-Agent": "colab-cli",
            "X-Colab-Runtime-Proxy-Token": ptok}

def upload(a, content_bytes, rel_path):
    b64 = base64.b64encode(content_bytes).decode()
    payload = {"name": rel_path.split("/")[-1], "path": rel_path, "type": "file",
               "format": "base64", "content": b64, "chunk": 1}
    r = requests.put(a["url"] + "/api/contents/" + quote(rel_path.strip("/"), safe="/"),
                     params={"authuser": "0", "colab-runtime-proxy-token": a["token"]},
                     headers=kheaders(a["token"]), json=payload, timeout=300)
    if r.status_code not in (200, 201):
        raise RuntimeError("upload HTTP %s: %s" % (r.status_code, r.text[:200]))

def kernel_id(a):
    r = requests.get(a["url"] + "/api/kernels",
                     params={"colab-runtime-proxy-token": a["token"]},
                     headers=kheaders(a["token"]), timeout=60)
    if r.status_code != 200:
        raise RuntimeError("kernels HTTP %s" % r.status_code)
    ks = r.json()
    if ks:
        return ks[0]["id"]
    r = requests.post(a["url"] + "/api/kernels",
                      params={"colab-runtime-proxy-token": a["token"]},
                      headers=kheaders(a["token"]),
                      json={"name": "python3", "path": "."}, timeout=60)
    return r.json()["id"]

def exec_code(a, code, timeout=240):
    kid = kernel_id(a)
    session_id = uuid.uuid4().hex
    msg_id = str(uuid.uuid4())
    ws_url = a["url"].replace("https://", "wss://") + "/api/kernels/%s/channels" % kid
    full = ws_url + "?" + urlencode({"session_id": session_id, "token": a["token"],
                                     "colab-runtime-proxy-token": a["token"]})
    headers = ["Authorization: Bearer " + a["token"],
               "X-Colab-Client-Agent: " + "colab-cli",
               "X-Colab-Runtime-Proxy-Token: " + a["token"],
               "User-Agent: Jupyter Kernel Client"]
    msg = {"channel": "shell",
           "header": {"msg_id": msg_id, "username": "keeper", "session": session_id,
                      "date": datetime.now(timezone.utc).isoformat(),
                      "msg_type": "execute_request", "version": "5.3"},
           "msg_id": msg_id, "msg_type": "execute_request", "parent_header": {},
           "content": {"code": code, "silent": False, "store_history": False,
                       "user_expressions": {}, "allow_stdin": False,
                       "stop_on_error": True},
           "metadata": {}, "buffers": []}
    ws = websocket.create_connection(full, header=headers, timeout=45)
    streams, err = [], None
    try:
        ws.settimeout(25)
        ws.send(json.dumps(msg))
        deadline = time.time() + timeout
        reply, idle = None, False
        while time.time() < deadline:
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as e:
                if reply is None:
                    err = str(e)
                break
            if not raw:
                continue
            try:
                if isinstance(raw, bytes):
                    n = int.from_bytes(raw[0:4], "big")
                    if n < 2:
                        continue
                    offs = [int.from_bytes(raw[4*(i+1):4*(i+2)], "big") for i in range(n)]
                    m = json.loads(raw[offs[0]:offs[1]].decode("utf-8", "replace"))
                else:
                    m = json.loads(raw)
            except Exception:
                continue
            mt = m.get("msg_type") or (m.get("header") or {}).get("msg_type")
            content = m.get("content") or {}
            parent = (m.get("parent_header") or {}).get("msg_id")
            if mt == "stream":
                streams.append(content.get("text") or "")
            elif mt == "error":
                err = (content.get("ename") or "?") + ": " + (content.get("evalue") or "")
            elif mt == "execute_reply" and parent == msg_id:
                reply = content.get("status")
            elif mt == "status" and parent == msg_id and content.get("execution_state") == "idle":
                idle = True
            if reply is not None and idle:
                break
    finally:
        try:
            ws.close()
        except Exception:
            pass
    return "".join(streams), err

# ---------- health / revive ----------
HEALTH_CODE = '''
import subprocess
r = subprocess.run(["bash","-c",
 "curl -s -m 5 -o /dev/null http://127.0.0.1:3000/ >/dev/null 2>&1 && echo API_UP || echo API_DOWN; "
 "curl -s -m 5 -o /dev/null http://127.0.0.1:9000/ >/dev/null 2>&1 && echo GW_UP || echo GW_DOWN; "
 "pgrep -f 'discord-bot/src/index.js' >/dev/null && echo BOT_UP || echo BOT_DOWN; "
 "pgrep -f 'whatsdis/index.js' >/dev/null && echo WD_UP || echo WD_DOWN; "
 "pgrep -f 'db_dumper.sh' >/dev/null && echo DUMPER_UP || echo DUMPER_DOWN"],
 capture_output=True, text=True, timeout=40)
print(r.stdout)
'''

def check_health():
    a = pick()
    out, err = exec_code(a, HEALTH_CODE, 90)
    log("health probe: %s" % out.replace("\n", " | "))
    return out

def soft_repair():
    a = pick()
    out, err = exec_code(a, '''
import subprocess
r = subprocess.run(["bash","-c",
 "bash /content/infra/boot_all.sh; "
 "pkill -f supervisor_loop.sh 2>/dev/null; sleep 1; "
 "nohup bash /content/infra/supervisor_loop.sh >> /content/logs/supervisor.log 2>&1 </dev/null & disown; "
 "sleep 3; echo SOFT_REPAIR_DONE"], capture_output=True, text=True, timeout=120)
print(r.stdout, r.stderr[:200])
''', 180)
    log("soft repair: %s" % out[-300:])
    return out

WORKER_SRC = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker_r13.py")).read()

def build_worker():
    pgpw = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(28))
    app_env = APP_ENV.replace("@@PGPW@@", pgpw)
    wd_env = WD_ENV_TPL.replace("@@PGPW@@", pgpw)
    pgpass = "127.0.0.1:5432:*:celestial:%s" % pgpw
    secrets_json = json.dumps({
        "PAT": PAT, "PGPW": pgpw, "APP_ENV": app_env,
        "WD_ENV": wd_env, "PGPASS": pgpass, "LAVALINK_PW": LAVALINK_PW,
    })
    worker = WORKER_SRC
    return worker.encode(), secrets_json.encode()

def full_revive():
    log("assigning a fresh VM ...")
    res = assign()
    log("assigned endpoint: %s" % res.get("endpoint"))
    a = pick()
    time.sleep(20)
    worker_bytes, secrets_bytes = build_worker()
    upload(a, secrets_bytes, "/root/revive_secrets.json")
    upload(a, worker_bytes, "/root/worker_revive.py")
    out, err = exec_code(a, '''
import subprocess, os
os.makedirs("/content/logs", exist_ok=True)
r = subprocess.run(["bash","-c",
 "nohup python3 /root/worker_revive.py > /content/logs/revive.log 2>&1 </dev/null & echo LAUNCHED"],
 capture_output=True, text=True, timeout=30)
print(r.stdout)
''', 90)
    log("worker launched: %s" % out.strip())
    t0 = time.time()
    while time.time() - t0 < 2400:
        time.sleep(120)
        try:
            out, err = exec_code(a, '''
import subprocess
r = subprocess.run(["bash","-c","cat /content/logs/restore_r13_status.json 2>/dev/null | head -c 300"], capture_output=True, text=True, timeout=30)
print(r.stdout)
''', 90)
            log("status: %s" % out.replace("\n", " ")[:220])
            if '"phase": "DONE"' in out or '"DONE"' in out:
                notify("Celestial keeper: production revived on %s (took %d min)" %
                       (res.get("endpoint", "?"), int((time.time()-t0)//60)))
                return True
            if "FAILED" in out:
                notify("Celestial keeper: revive FAILED - check Actions logs")
                return False
        except Exception as e:
            log("poll error (will retry): %s" % e)
    notify("Celestial keeper: revive timed out after 40 min")
    return False

def main():
    log("=== keeper run start ===")
    try:
        assigns = assignments()
    except Exception as e:
        log("assignments check failed: %s" % e)
        notify("Celestial keeper: cannot list assignments: %s" % str(e)[:200])
        sys.exit(1)
    log("live assignments: %d" % len(assigns))
    if not assigns:
        notify("Celestial keeper: VM dead - starting full revival")
        ok = full_revive()
        sys.exit(0 if ok else 2)
    try:
        out = check_health()
    except Exception as e:
        log("health probe failed: %s" % e)
        notify("Celestial keeper: health probe error: %s" % str(e)[:200])
        sys.exit(1)
    if "BOT_UP" in out and "DUMPER_UP" in out:
        log("all healthy - no action needed")
        sys.exit(0)
    log("services down - running soft repair")
    notify("Celestial keeper: services down on live VM - soft repair")
    soft_repair()
    time.sleep(60)
    out2 = check_health()
    if "BOT_UP" in out2:
        notify("Celestial keeper: soft repair fixed the services")
        sys.exit(0)
    notify("Celestial keeper: soft repair did not fix - will full-revive next run")
    sys.exit(2)

if __name__ == "__main__":
    main()
