#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""worker_r13.py (r13.1) — full production restore on a FRESH Colab VM.
Reads secrets from /root/revive_secrets.json (uploaded by keeper).
Resolves the newest snapshot release dynamically:
  prod-snapshot-auto (rolling, preferred) -> fallback prod-snapshot-r12.
Restores DB from db-dump-latest, then boots via infra/boot_all.sh (r13.1,
included in the snapshot) + supervisor + db_dumper + snapshot loop.
Status: /content/logs/restore_r13_status.json"""
import json, os, subprocess, sys, time, urllib.request

SEC = json.load(open("/root/revive_secrets.json"))
PAT = SEC["PAT"]
PGPW = SEC["PGPW"]
APP_ENV = SEC["APP_ENV"]
WD_ENV = SEC["WD_ENV"]
PGPASS = SEC["PGPASS"]
LAVALINK_PW = SEC["LAVALINK_PW"]

API = "https://api.github.com"
REPO = "VRoDx/celestial-bot1"
SNAP = "/content/snapshots/app-snapshot.tar.gz"
STATUS = "/content/logs/restore_r13_status.json"
SNAP_TAGS = ["prod-snapshot-auto", "prod-snapshot-r12", "prod-snapshot-r13"]

S = {"phase": "start", "ts": time.strftime("%FT%TZ", time.gmtime())}

def mark(**kw):
    S.update(kw)
    S["ts"] = time.strftime("%FT%TZ", time.gmtime())
    try:
        json.dump(S, open(STATUS, "w"), indent=1)
    except Exception:
        pass
    print("[%s] %s" % (S["ts"], kw), flush=True)

def sh(cmd, t=900):
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=t)
    return p.returncode, ((p.stdout or "") + (p.stderr or ""))

def die(msg):
    mark(phase="FAILED", fatal=msg)
    sys.exit(1)

def gh_api(path):
    req = urllib.request.Request(API + path, headers={
        "Authorization": "token " + PAT, "User-Agent": "celestial-keeper"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)

# ---------- phase 1: dirs ----------
for d in ("/content/logs", "/content/infra", "/content/snapshots", "/content/logs/watchdog"):
    os.makedirs(d, exist_ok=True)
mark(phase="dirs_ok")

# ---------- phase 2: resolve newest snapshot release ----------
asset_url = sha_expected = None
for tag in SNAP_TAGS:
    try:
        rel = gh_api("/repos/%s/releases/tags/%s" % (REPO, tag))
        snap_asset = next((a for a in rel.get("assets", [])
                           if a["name"] == "app-snapshot.tar.gz"), None)
        sha_asset = next((a for a in rel.get("assets", [])
                          if a["name"] == "app-snapshot.tar.gz.sha256"), None)
        if snap_asset and sha_asset and snap_asset.get("state") == "uploaded":
            req = urllib.request.Request(sha_asset["url"], headers={
                "Authorization": "token " + PAT,
                "Accept": "application/octet-stream",
                "User-Agent": "celestial-keeper"})
            with urllib.request.urlopen(req, timeout=60) as r:
                sha_expected = r.read().decode().strip().split()[0]
            asset_url = snap_asset["url"]
            mark(phase="release_resolved", tag=tag, size=snap_asset["size"])
            break
    except Exception as e:
        mark(phase="release_skip", tag=tag, err=str(e)[:120])
if not asset_url:
    die("no usable snapshot release found")

# ---------- phase 3: download (resumable) ----------
def snap_size():
    return os.path.getsize(SNAP) if os.path.exists(SNAP) else 0

if snap_size() < 1_500_000_000:
    for attempt in range(1, 13):
        mark(phase="download", attempt=attempt, size=snap_size())
        rc, out = sh(
            "curl -sL -C - --max-time 3200 -H 'Authorization: token %s' "
            "-H 'Accept: application/octet-stream' -o %s '%s'" % (PAT, SNAP, asset_url),
            t=3300)
        if snap_size() > 1_500_000_000:
            break
        time.sleep(10)
if snap_size() < 1_500_000_000:
    die("download incomplete: %d" % snap_size())
mark(phase="downloaded", size=snap_size())

# ---------- phase 4: sha verify ----------
rc, out = sh("sha256sum %s | awk '{print $1}'" % SNAP, t=1800)
if out.strip() != sha_expected:
    rc, _ = sh("rm -f %s" % SNAP)
    rc, out = sh("curl -sL --max-time 3200 -H 'Authorization: token %s' "
                 "-H 'Accept: application/octet-stream' -o %s '%s'" % (PAT, SNAP, asset_url), t=3300)
    rc, out = sh("sha256sum %s | awk '{print $1}'" % SNAP, t=1800)
    if out.strip() != sha_expected:
        die("sha mismatch: %s" % out.strip()[:32])
mark(phase="sha_ok")

# ---------- phase 5: extract ----------
rc, out = sh("cd /content && tar -xzf %s celestial-app infra whatsdis; echo TAR_RC=$?" % SNAP, t=2400)
mark(phase="extracted", rc=rc)

# ---------- phase 6: secrets ----------
open("/content/celestial-app/.env", "w").write(APP_ENV + "\n")
os.chmod("/content/celestial-app/.env", 0o600)
open("/content/whatsdis/.env", "w").write(WD_ENV)
os.chmod("/content/whatsdis/.env", 0o600)
open("/content/infra/.pgpass_celestial", "w").write(PGPASS + "\n")
os.chmod("/content/infra/.pgpass_celestial", 0o600)
open("/content/infra/dl_snapshot.sh", "w").write(
    "#!/bin/bash\nAUTH='Authorization: token %s'\n" % PAT)
os.chmod("/content/infra/dl_snapshot.sh", 0o600)
# lavalink config
open("/content/infra/application.yml", "w").write(
    'server:\n  port: 2333\nlavalink:\n  server:\n    password: "%s"\n'
    '    sources:\n      youtube: true\n      bandcamp: true\n      soundcloud: true\n'
    '      twitch: true\n      vimeo: true\n      http: true\n      local: false\n'
    '    bufferDurationMs: 400\nplugins:\n  dependencyReferences: []\n  plugins: []\n'
    'logging:\n  file:\n    max-history: 5\n    max-size: 200MB\n  path: ./logs/\n'
    '  level:\n    root: INFO\n    lavalink: INFO\n' % LAVALINK_PW)
os.chmod("/content/infra/application.yml", 0o600)
mark(phase="secrets_written")

# ---------- phase 7: PG 18 ----------
rc, out = sh("pg_restore --version 2>/dev/null | grep -q 18 && echo PG18_OK || echo NEED_INSTALL", 60)
if "NEED_INSTALL" in out:
    mark(phase="pg_install")
    rc, out = sh(
        "export DEBIAN_FRONTEND=noninteractive; "
        "apt-get update -qq >/dev/null 2>&1; "
        "apt-get install -y -qq curl ca-certificates gnupg >/dev/null 2>&1; "
        "install -d /usr/share/postgresql-common/pgdg; "
        "curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc "
        "https://www.postgresql.org/media/keys/ACCC4CF8.asc; "
        "echo 'deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] "
        "https://apt.postgresql.org/pub/repos/apt noble-pgdg main' > /etc/apt/sources.list.d/pgdg.list; "
        "apt-get update -qq >/dev/null 2>&1; "
        "apt-get install -y -qq postgresql-18 postgresql-client-18 ffmpeg openjdk-17-jre-headless "
        ">/dev/null 2>&1; echo APT_RC=$?", t=1500)
    mark(phase="pg_installed", rc=rc, tail=out[-150:])
rc, out = sh("pg_lsclusters | grep -q ' 18 .* online' && echo ONLINE || "
             "(pg_ctlcluster 18 main start 2>&1 && echo STARTED)", 180)
if "ONLINE" not in out and "STARTED" not in out:
    die("PG start failed: %s" % out[-200:])
mark(phase="pg_online")

rc, out = sh(
    "su postgres -c \"psql -tAc \\\"SELECT 1 FROM pg_roles WHERE rolname='celestial'\\\"\" | grep -q 1 || "
    "su postgres -c \"psql -c \\\"CREATE ROLE celestial LOGIN SUPERUSER PASSWORD '%s'\\\"\"" % PGPW, 60)
rc, out = sh(
    "su postgres -c \"psql -tAc \\\"SELECT 1 FROM pg_database WHERE datname='celestial'\\\"\" | grep -q 1 || "
    "su postgres -c \"createdb -O celestial celestial\"", 60)

# fresh DB restore from db-dump-latest (ALWAYS fresh)
cand_gh = "/content/snapshots/celestial-db-gh.dump"
rc, out = sh(
    "AURL=$(curl -s -H 'Authorization: token %s' "
    "https://api.github.com/repos/%s/releases/tags/db-dump-latest "
    "| python3 -c \"import json,sys; d=json.load(sys.stdin); print(next((a['url'] for a in d['assets'] if a['name']=='celestial-db.dump'), ''))\"); "
    "[ -n \"$AURL\" ] && curl -sL -H 'Authorization: token %s' -H 'Accept: application/octet-stream' -o %s \"$AURL\"; "
    "stat -c%%s %s 2>/dev/null || echo 0" % (PAT, REPO, PAT, cand_gh, cand_gh), t=600)
DUMP = None
for c in (cand_gh, "/content/celestial-app/db-backups/local-db-latest.dump"):
    if os.path.exists(c) and os.path.getsize(c) > 1_000_000:
        DUMP = c
        if c == cand_gh:
            break
if not DUMP:
    die("no db dump")
rc, out = sh("su postgres -c \"pg_restore --clean --if-exists --no-owner --role=celestial "
             "--exit-on-error -d celestial '%s'\"" % DUMP, t=1800)
rc2, out2 = sh("PGPASSWORD='%s' psql -h 127.0.0.1 -U celestial -d celestial -tAc "
               "\"SELECT count(*) FROM information_schema.tables WHERE table_schema='public'\"" % PGPW, 60)
mark(phase="db_restored", rc=rc, tables=out2.strip(), dump=DUMP, tail=out[-300:])

# ---------- phase 8: deps ----------
rc, out = sh("test -d /content/whatsdis/node_modules && echo WD_NM_OK || "
             "(cd /content/whatsdis && timeout 600 npm install --no-audit --no-fund "
             "--loglevel=error 2>&1 | tail -3)", t=700)
rc, out = sh("which yt-dlp >/dev/null 2>&1 && echo YTDLP_OK || "
             "(curl -fsSL -o /usr/local/bin/yt-dlp "
             "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp "
             "&& chmod +x /usr/local/bin/yt-dlp && echo YTDLP_OK)", t=300)
# lavalink jar
if not (os.path.exists("/content/infra/Lavalink.jar") or os.path.exists("/content/Lavalink.jar")):
    rc, out = sh("curl -fsSL -o /content/infra/Lavalink.jar "
                 "https://github.com/lavalink-devs/Lavalink/releases/download/4.0.8/Lavalink.jar", t=900)
mark(phase="deps_ok")

# ---------- phase 9: ensure fixed infra scripts (r13.2) ----------
# streaming uploader (curl --data-binary OOMs on 2GB assets)
open("/content/infra/upload_asset.py", "w").write(
    '#!/usr/bin/env python3\n'
    '"""upload_asset.py <file> <release_id> <asset_name> - stream upload."""\n'
    'import http.client, os, sys\n'
    'path, relid, name = sys.argv[1], sys.argv[2], sys.argv[3]\n'
    "PAT = open('/content/infra/.pat_tmp').read().strip()\n"
    'size = os.path.getsize(path)\n'
    "conn = http.client.HTTPSConnection('uploads.github.com', timeout=7200)\n"
    "conn.putrequest('POST', '/repos/VRoDx/celestial-bot1/releases/%s/assets?name=%s' % (relid, name))\n"
    "conn.putheader('Authorization', 'token ' + PAT)\n"
    "conn.putheader('Content-Type', 'application/octet-stream')\n"
    "conn.putheader('Content-Length', str(size))\n"
    "conn.putheader('User-Agent', 'celestial-snapshot-loop')\n"
    'conn.endheaders()\n'
    "with open(path, 'rb') as f:\n"
    '    while True:\n'
    '        chunk = f.read(8 * 1024 * 1024)\n'
    '        if not chunk: break\n'
    '        conn.send(chunk)\n'
    'resp = conn.getresponse()\n'
    "body = resp.read().decode('utf-8', 'replace')\n"
    "print('HTTP', resp.status, body[:200])\n"
    'sys.exit(0 if resp.status == 201 else 1)\n')
os.chmod("/content/infra/upload_asset.py", 0o755)
# only overwrite snapshot_loop.sh if the old (curl-based, buggy) one is present
try:
    loop_src = open("/content/infra/snapshot_loop.sh").read()
except Exception:
    loop_src = ""
if "upload_asset.py" not in loop_src:
    open("/content/infra/snapshot_loop.sh", "w").write(
        '#!/bin/bash\n'
        '# snapshot_loop.sh r13.2 - every 12h snapshot -> prod-snapshot-auto (python uploader)\n'
        'PAT=$(sed -n "s/^AUTH=\'Authorization: token \\(.*\\)\'/\\1/p" /content/infra/dl_snapshot.sh)\n'
        'REPO=VRoDx/celestial-bot1; TAG=prod-snapshot-auto\n'
        'LOG=/content/logs/snapshot_loop.log\n'
        'log(){ echo "[$(date -u +%FT%TZ)] $*" >> "$LOG"; }\n'
        'upload_snapshot(){\n'
        '  echo "$PAT" > /content/infra/.pat_tmp; chmod 600 /content/infra/.pat_tmp\n'
        '  REL=$(curl -s -H "Authorization: token $PAT" "https://api.github.com/repos/$REPO/releases/tags/$TAG")\n'
        '  REL_ID=$(echo "$REL" | python3 -c "import json,sys; print(json.load(sys.stdin).get(\'id\',\'\'))" 2>/dev/null)\n'
        '  if [ -z "$REL_ID" ]; then\n'
        '    REL_ID=$(curl -s -X POST -H "Authorization: token $PAT" "https://api.github.com/repos/$REPO/releases" -d \'{"tag_name":"\'$TAG\'","name":"prod-snapshot-auto","body":"rolling auto snapshot"}\' | python3 -c "import json,sys; print(json.load(sys.stdin).get(\'id\',\'\'))" 2>/dev/null)\n'
        '  fi\n'
        '  for AID in $(echo "$REL" | python3 -c "import json,sys\\nd=json.load(sys.stdin)\\nfor a in d.get(\'assets\',[]): print(a[\'id\'])" 2>/dev/null); do curl -s -X DELETE -H "Authorization: token $PAT" "https://api.github.com/repos/$REPO/releases/assets/$AID" >/dev/null; done\n'
        '  if python3 /content/infra/upload_asset.py "$1" "$REL_ID" app-snapshot.tar.gz >> "$LOG" 2>&1; then\n'
        '    sha256sum "$1" | awk \'{print $1"  app-snapshot.tar.gz"}\' > /content/snapshots/auto.sha256\n'
        '    curl -s -X POST -H "Authorization: token $PAT" -H "Content-Type: text/plain" --data-binary "@/content/snapshots/auto.sha256" "https://uploads.github.com/repos/$REPO/releases/$REL_ID/assets?name=app-snapshot.tar.gz.sha256" >/dev/null\n'
        '    rm -f "$1" /content/infra/.pat_tmp; log "upload OK"; return 0\n'
        '  else rm -f /content/infra/.pat_tmp; log "upload FAILED"; return 1; fi\n'
        '}\n'
        'while true; do\n'
        '  if pg_isready -h 127.0.0.1 -p 5432 -q 2>/dev/null && pgrep -f \'discord-bot/src/index.js\' >/dev/null; then\n'
        '    rm -f /content/snapshots/app-snapshot-auto.tar.gz\n'
        '    cd /content && tar -czf /content/snapshots/app-snapshot-auto.tar.gz --exclude=\'celestial-app/.env\' --exclude=\'celestial-app/.env.*\' --exclude=\'__pycache__\' --exclude=\'infra/restore_worker.py\' --exclude=\'infra/dl_snapshot.sh\' --exclude=\'infra/.pgpass_celestial\' --exclude=\'infra/application.yml\' --exclude=\'infra/db_dumper.pid\' --exclude=\'infra/.pat_tmp\' --exclude=\'*.bak*\' --exclude=\'*.tar.gz\' --exclude=\'whatsdis/node_modules\' --exclude=\'whatsdis/.env*\' --exclude=\'whatsdis/bot.lock\' --exclude=\'whatsdis/bot.pid\' --exclude=\'whatsdis/daemon.pid\' --exclude=\'whatsdis/whatsapp-qr.png\' --exclude=\'whatsdis/*.log\' --exclude=\'whatsdis/tmp\' celestial-app infra whatsdis 2>>"$LOG"\n'
        '    SZ=$(stat -c%s /content/snapshots/app-snapshot-auto.tar.gz 2>/dev/null || echo 0)\n'
        '    log "snapshot built: $SZ"; [ "$SZ" -gt 1500000000 ] && upload_snapshot /content/snapshots/app-snapshot-auto.tar.gz\n'
        '  fi\n'
        '  sleep 43200\n'
        'done\n')
    os.chmod("/content/infra/snapshot_loop.sh", 0o755)
    mark(phase="snaploop_upgraded")

# ---------- phase 9b: boot ----------
rc, out = sh("bash /content/infra/boot_all.sh > /content/logs/boot_first.log 2>&1; "
             "echo BOOT_RC=$?", t=300)
mark(phase="booted", rc=rc)
rc, out = sh(
    "nohup bash /content/infra/supervisor_loop.sh >> /content/logs/supervisor.log 2>&1 </dev/null & "
    "nohup bash /content/infra/snapshot_loop.sh >> /content/logs/snapshot_loop.log 2>&1 </dev/null & "
    "sleep 2; echo LOOPS", t=60)
mark(phase="loops_started")

# ---------- phase 10: verify ----------
time.sleep(60)
rc, out = sh(
    "curl -s -m 6 -o /dev/null -w 'api3000=%{http_code}\\n' http://127.0.0.1:3000/healthz; "
    "curl -s -m 6 -o /dev/null -w 'gateway9000=%{http_code}\\n' http://127.0.0.1:9000/; "
    "pgrep -f 'discord-bot/src/index.js' >/dev/null && echo BOT_UP || echo BOT_DOWN; "
    "pgrep -f '/content/whatsdis/index.js' >/dev/null && echo WD_UP || echo WD_DOWN; "
    "pgrep -f 'Lavalink.jar' >/dev/null && echo LAVA_UP || echo LAVA_DOWN; "
    "pgrep -f 'db_dumper.sh' >/dev/null && echo DUMPER_UP || echo DUMPER_DOWN", t=90)
mark(phase="verify", detail=out[:400])

rc, out = sh("tail -12 /content/logs/bot.log 2>/dev/null | grep -viE '^\\s+at ' | tail -8", t=30)
mark(phase="bot_log", tail=out[-500:])

mark(phase="DONE")
print("WORKER_R13_DONE", flush=True)
