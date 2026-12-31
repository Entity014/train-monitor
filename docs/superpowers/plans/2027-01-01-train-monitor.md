# train-monitor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** หน้าเว็บเดียวบน `pc` แสดงว่างานเทรนของทุก project รันอยู่ที่เครื่องไหนและถึงไหนแล้ว

**Architecture:** `agent.py` บนแต่ละเครื่องเก็บสถานะทุก 20 วินาทีและตอบ `GET /status`. `dashboard.py` บน `pc` ดึงทุก 30 วินาที จำค่าล่าสุดใน `state.json` และเสิร์ฟ HTML.

**Tech Stack:** Python 3.12, standard library เท่านั้น, systemd user service, Windows Task Scheduler

**Spec:** [../../spec.md](../../spec.md)

## Global Constraints

- Python 3.12, ไม่มี dependency ภายนอก
- agent อ่านอย่างเดียว อ่านเฉพาะ log ใต้ `root` ไม่รับคำสั่งหรือ path จาก request
- หน้าเว็บ bind ที่ `PC_TAILSCALE_IP:8080` เท่านั้น
- agent ใช้ port `8765`
- ไม่แก้ code ของ project ที่ถูกดู
- commit เมื่อผู้ใช้สั่งเท่านั้น (ไม่ commit ระหว่าง task)

## Files

| ไฟล์ | หน้าที่ |
|---|---|
| `agent.py` | หา process, อ่าน log, ส่ง JSON |
| `dashboard.py` | poll, จำสถานะ, render HTML |
| `config/{laptop,pc,ally}.json` | ค่าของ agent แต่ละเครื่อง |
| `config/dashboard.json` | รายชื่อเครื่อง |
| `deploy/train-agent.service`, `deploy/train-dashboard.service` | systemd |

---

### Task 1: agent

**Files:** Create `agent.py`, `config/laptop.json`

**Interfaces — Produces:** `GET /status` →
`{"cpu": "12%", "ram": "8.1/31 GB", "gpu": "93%, 6264/8192 MiB" | null, "jobs": {name: {"running": bool, "seconds": int|null, "cmd": str, "log": str, "tail": [str], "log_age": int|null, "progress": str, "error": str}}}`

- [ ] **Step 1: เขียน `agent.py`**

```python
"""Report what is training on this machine. Read-only.

Usage: python agent.py config.json   (serve)    python agent.py --check   (self-test)
"""
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WINDOWS = os.name == "nt"
LOG_GLOBS = ("*.log", "*/*.log", "*/*/*.log", "*/*/*/*.log")  # glob skips hidden folders such as .venv
SNAPSHOT = {}


def powershell(command):
    out = subprocess.run(["powershell", "-NoProfile", "-Command", command + " | ConvertTo-Json -Compress"],
                         capture_output=True, text=True, timeout=30).stdout.strip()
    data = json.loads(out) if out else []
    return [data] if isinstance(data, dict) else data


def processes():
    """(pid, seconds running, command line, working directory) of every Python process."""
    if WINDOWS:
        rows = powershell("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | ForEach-Object "
                          "{ [pscustomobject]@{pid=$_.ProcessId; secs=[int]((Get-Date)-$_.CreationDate).TotalSeconds; "
                          "cmd=$_.CommandLine} }")
        return [(r["pid"], r["secs"], r["cmd"] or "", "") for r in rows]
    uptime, tick, found = float(Path("/proc/uptime").read_text().split()[0]), os.sysconf("SC_CLK_TCK"), []
    for d in Path("/proc").glob("[0-9]*"):
        try:
            args = [a.decode(errors="replace") for a in (d / "cmdline").read_bytes().split(b"\0") if a]
            if not args or not Path(args[0]).name.startswith("python"):
                continue
            start = int((d / "stat").read_text().rsplit(")", 1)[1].split()[19]) / tick
        except (OSError, IndexError):
            continue
        try:
            cwd = os.readlink(d / "cwd")
        except OSError:
            cwd = ""
        found.append((int(d.name), int(uptime - start), " ".join(args), cwd))
    return found


def project_of(cmd, cwd, root, ignore):
    """Name of the folder under root that this process belongs to, or None."""
    if any(word in cmd for word in ignore):
        return None
    root = root.replace("\\", "/").rstrip("/") + "/"
    for text in (cwd.replace("\\", "/") + "/", cmd.replace("\\", "/")):
        at = (text.lower() if WINDOWS else text).find(root.lower() if WINDOWS else root)
        if at >= 0:
            rest = text[at + len(root):]
            name = rest.split("/")[0] if "/" in rest else (rest.split() or [""])[0]
            if name:
                return name
    return None


def read_log(folder, spec):
    """Newest log of a project: last lines, age and progress."""
    patterns = [spec["log"]] if spec.get("log") else LOG_GLOBS
    files = [f for p in patterns for f in glob.glob(os.path.join(glob.escape(str(folder)), p))]
    if not files:
        return dict(log="", tail=[], log_age=None, progress="", error="ไม่พบ log")
    try:
        path = max(files, key=os.path.getmtime)
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 200_000))
            text = f.read().decode(errors="replace")
        age = int(time.time() - os.path.getmtime(path))
    except OSError as e:
        return dict(log="", tail=[], log_age=None, progress="", error=str(e))
    lines = [ln for ln in text.replace("\r", "\n").split("\n") if ln.strip()]
    return dict(log=os.path.relpath(path, folder), tail=[ln[:200] for ln in lines[-10:]], log_age=age,
                progress=progress(text, spec), error="")


def progress(text, spec):
    """No group: count the matches. One group: last value. Two groups: last current and total."""
    if not spec.get("progress"):
        return ""
    found = re.findall(spec["progress"], text)  # shortcut: only the last 200 kB, raise if counts look low
    if not found:
        return ""
    groups = re.compile(spec["progress"]).groups
    if groups == 2:
        return "/".join(found[-1])
    value = str(len(found)) if groups == 0 else found[-1]
    return f"{value}/{spec['total']}" if spec.get("total") else value


def jobs(config, procs):
    root, specs, running = config["root"], config.get("projects", {}), {}
    for pid, secs, cmd, cwd in procs:
        if pid == os.getpid():
            continue
        name = next((n for n, s in specs.items() if s.get("process") and s["process"] in cmd), None) \
            or project_of(cmd, cwd, root, config.get("ignore", []))
        if name and (name not in running or secs > running[name][0]):
            running[name] = (secs, cmd)
    out = {}
    for name in sorted(set(running) | set(specs)):
        secs, cmd = running.get(name, (None, ""))
        out[name] = dict(running=name in running, seconds=secs, cmd=cmd[:200],
                         **read_log(Path(root) / name, specs.get(name, {})))
    return out


def machine():
    if WINDOWS:
        cpu = powershell("Get-CimInstance Win32_Processor | Select-Object LoadPercentage")[0]["LoadPercentage"]
        m = powershell("Get-CimInstance Win32_OperatingSystem | Select-Object TotalVisibleMemorySize,FreePhysicalMemory")[0]
        total, free, cpu = m["TotalVisibleMemorySize"], m["FreePhysicalMemory"], f"{cpu}%"
    else:
        m = dict(ln.split(":", 1) for ln in Path("/proc/meminfo").read_text().splitlines())
        total, free = int(m["MemTotal"].split()[0]), int(m["MemAvailable"].split()[0])
        cpu = f"{min(100, round(100 * os.getloadavg()[0] / os.cpu_count()))}%"
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10, check=True)
        use, used, size = (v.strip() for v in r.stdout.splitlines()[0].split(","))
        gpu = f"{use}%, {used}/{size} MiB"
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        gpu = None
    return dict(cpu=cpu, ram=f"{(total - free) / 1048576:.1f}/{total / 1048576:.0f} GB", gpu=gpu)


def collect(config):
    while True:
        try:
            SNAPSHOT["body"] = json.dumps({**machine(), "jobs": jobs(config, processes())}).encode()
        except Exception as e:  # one bad round must not stop the agent
            print("collect failed:", e, flush=True)
            SNAPSHOT.pop("body", None)  # report failure instead of stale data
        time.sleep(20)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = SNAPSHOT.get("body")
        if self.path != "/status" or body is None:
            self.send_error(404 if self.path != "/status" else 503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def check():
    assert project_of("python x.py", "/r/a/sub", "/r", []) == "a"
    assert project_of("/r/b/.venv/bin/python t.py", "/tmp", "/r", []) == "b"
    assert project_of("/r/b/.venv/bin/python -m ruff", "/tmp", "/r", ["ruff"]) is None
    assert project_of("python x.py", "/elsewhere", "/r", []) is None
    assert progress("seed 0 done\nseed 1 done", dict(progress=r"seed \d+ done", total=5)) == "2/5"
    assert progress("it 3/9\nit 4/9", dict(progress=r"it (\d+)/(\d+)")) == "4/9"
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "a").mkdir()
        (Path(d) / "a" / "run.log").write_text("one\ntwo\n")
        got = jobs(dict(root=d), [(1, 7, "python t.py", f"{d}/a")])["a"]
        assert got["running"] and got["seconds"] == 7 and got["tail"] == ["one", "two"], got
    print("ok")


def main():
    if sys.argv[1] == "--check":
        return check()
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    threading.Thread(target=collect, args=(config,), daemon=True).start()
    ThreadingHTTPServer((config["host"], config.get("port", 8765)), Handler).serve_forever()


if __name__ == "__main__":
    main()
```

- [ ] **Step 2:** `python3 agent.py --check` → Expected: `ok`

- [ ] **Step 3: สร้าง `config/laptop.json`**

```json
{
  "host": "LAPTOP_TAILSCALE_IP",
  "root": "/home/USER/projects",
  "ignore": ["language_server", "lsp", "ruff", ".vscode", "train-monitor"],
  "projects": {
    "project_a": {"log": "perception/runs/*/run.log", "progress": "seed \\d+ done", "total": 5}
  }
}
```

- [ ] **Step 4:** `python3 agent.py config/laptop.json &` รอ 25 วินาที แล้ว `curl -s http://LAPTOP_TAILSCALE_IP:8765/status | python3 -m json.tool` → Expected: มี `jobs.project_a` และไม่มี process ของ editor. ถ้ามี process ที่ไม่ใช่งานเทรน ให้เพิ่มคำใน `ignore`. หยุด process ที่เปิดไว้.

---

### Task 2: dashboard

**Files:** Create `dashboard.py`, `config/dashboard.json`

**Interfaces — Consumes:** JSON จาก Task 1. **Produces:** `merge(old: dict, new: dict | None, now: float) -> dict`, `render(state: dict, now: float) -> str`

- [ ] **Step 1: เขียน `dashboard.py`**

```python
"""One page showing every machine's training jobs.

Usage: python dashboard.py config/dashboard.json   (serve)    python dashboard.py --check   (self-test)
"""
import html
import json
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = {}


def fetch(url):
    try:
        with urllib.request.urlopen(url + "/status", timeout=5) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def merge(old, new, now):
    """Keep the last values of a silent machine, and remember jobs that have stopped."""
    if new is None:
        return {**old, "online": False}
    jobs = {name: {**job, "running": False, "seconds": None} for name, job in old.get("jobs", {}).items()}
    jobs.update(new["jobs"])
    return {**new, "jobs": jobs, "online": True, "seen": now}


def span(seconds):
    if seconds is None:
        return "?"
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h} ชม. {m} นาที" if h else f"{m} นาที"


def render(state, now):
    e, parts = html.escape, []
    for name, m in state.items():
        if "seen" not in m:
            parts.append(f"<h2>{e(name)} — offline (ยังไม่เคยเห็น)</h2>")
            continue
        status = "online" if m["online"] else f"offline, เห็นครั้งสุดท้าย {span(now - m['seen'])} ที่แล้ว"
        gpu = f" · GPU {e(m['gpu'])}" if m.get("gpu") else ""
        parts.append(f"<h2>{e(name)} — {status}</h2><p>CPU {e(m['cpu'])} · RAM {e(m['ram'])}{gpu}</p>")
        for job, j in sorted(m["jobs"].items(), key=lambda kv: not kv[1]["running"]):
            head = f"รันอยู่ {span(j['seconds'])}" if j["running"] and m["online"] else "ไม่ได้รัน"
            if not m["online"] and j["running"]:
                head = "ตอนเห็นล่าสุดรันอยู่"
            if j["progress"]:
                head += f" · {j['progress']}"
            log = f"log เขียนเมื่อ {span(j['log_age'])} ที่แล้ว: {j['log']}" if j["log"] else j["error"]
            parts.append(f"<div class='{'run' if j['running'] and m['online'] else 'idle'}'><b>{e(job)}</b> — {e(head)}"
                         f"<br><small>{e(log)}</small><pre>{e(chr(10).join(j['tail']))}</pre></div>")
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<meta http-equiv=refresh content=30><title>train-monitor</title><style>body{font-family:sans-serif;margin:1rem}"
            "div{border-left:6px solid #999;padding:.5rem;margin:.5rem 0;background:#f4f4f4}.run{border-color:#2a2}"
            "pre{overflow-x:auto;font-size:.75rem}</style>" + "".join(parts))


def poll(config, path):
    while True:
        for name, url in config["machines"].items():
            STATE[name] = merge(STATE.get(name, {}), fetch(url), time.time())
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE), encoding="utf-8")
        tmp.replace(path)
        time.sleep(30)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(render(dict(STATE), time.time()).encode())

    def log_message(self, *args):
        pass


def check():
    job = dict(running=True, seconds=60, progress="", log="", log_age=None, error="ไม่พบ log", tail=["<x>"])
    a = merge({}, dict(cpu="1%", ram="1/2 GB", gpu=None, jobs={"p": job}), 100)
    b = merge(a, dict(cpu="1%", ram="1/2 GB", gpu=None, jobs={}), 130)
    assert b["jobs"]["p"]["running"] is False and b["seen"] == 130
    c = merge(a, None, 200)
    assert c["online"] is False and c["seen"] == 100 and c["jobs"]["p"]["running"]
    page = render({"m": c, "n": merge({}, None, 1)}, 700)
    assert "offline" in page and "&lt;x&gt;" in page and "<x>" not in page and "10 นาที" in page
    print("ok")


def main():
    if sys.argv[1] == "--check":
        return check()
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    path = Path(config.get("state", "state.json"))
    if path.exists():
        STATE.update(json.loads(path.read_text(encoding="utf-8")))
    threading.Thread(target=poll, args=(config, path), daemon=True).start()
    ThreadingHTTPServer((config["host"], config.get("port", 8080)), Handler).serve_forever()


if __name__ == "__main__":
    main()
```

- [ ] **Step 2:** `python3 dashboard.py --check` → Expected: `ok`

- [ ] **Step 3: สร้าง `config/dashboard.json`**

```json
{
  "host": "PC_TAILSCALE_IP",
  "machines": {
    "pc": "http://127.0.0.1:8765",
    "laptop": "http://LAPTOP_TAILSCALE_IP:8765",
    "ally": "http://ALLY_LAN_IP:8765"
  }
}
```

---

### Task 3: ติดตั้งและทดสอบจริง

**Files:** Create `config/pc.json`, `config/ally.json`, `deploy/train-agent.service`, `deploy/train-dashboard.service`

- [ ] **Step 1: สร้างไฟล์ config**

`config/pc.json`:

```json
{
  "host": "127.0.0.1",
  "root": "/home/USER/projects",
  "ignore": ["language_server", "lsp", "ruff", ".vscode", "train-monitor"]
}
```

`config/ally.json`:

```json
{
  "host": "0.0.0.0",
  "root": "C:/Users/USER",
  "ignore": ["train-monitor"],
  "projects": {
    "project_a": {"log": "../e40_*/*.log", "process": "e40_worker.py", "progress": "\\w+ seed (\\d+)"}
  }
}
```

หลังติดตั้ง ให้ปรับ `log` ให้ตรงกับของจริง: ตอนนี้ worker พิมพ์กลับไปที่ laptop ไม่มี log บน Ally.

- [ ] **Step 2: สร้าง systemd unit**

`deploy/train-agent.service` (บน `pc` ใช้ `config/pc.json`, บน laptop ใช้ `config/laptop.json`):

```ini
[Unit]
Description=train-monitor agent

[Service]
WorkingDirectory=%h/train-monitor
ExecStart=/usr/bin/python3 agent.py config.json
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
```

`deploy/train-dashboard.service`:

```ini
[Unit]
Description=train-monitor dashboard

[Service]
WorkingDirectory=%h/train-monitor
ExecStart=/usr/bin/python3 dashboard.py config/dashboard.json
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
```

ติดตั้งที่ `~/train-monitor` (path ไม่มีช่องว่าง) แยกจาก source.

- [ ] **Step 3: ติดตั้งบน laptop**

```bash
cd "$HOME/projects/train-monitor"
mkdir -p ~/train-monitor ~/.config/systemd/user
cp agent.py ~/train-monitor/ && cp config/laptop.json ~/train-monitor/config.json
cp deploy/train-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now train-agent
sleep 25 && curl -s http://LAPTOP_TAILSCALE_IP:8765/status | head -c 300
```

Expected: JSON ขึ้นต้นด้วย `{"cpu":`

- [ ] **Step 4: ติดตั้งบน `pc`**

```bash
ssh pc 'mkdir -p ~/train-monitor/config ~/.config/systemd/user'
scp agent.py dashboard.py pc:train-monitor/
scp config/pc.json pc:train-monitor/config.json
scp config/dashboard.json pc:train-monitor/config/
scp deploy/*.service pc:.config/systemd/user/
ssh pc 'systemctl --user daemon-reload && systemctl --user enable --now train-agent train-dashboard && loginctl enable-linger && sleep 40 && curl -s http://PC_TAILSCALE_IP:8080 | head -c 300'
```

Expected: HTML ขึ้นต้นด้วย `<!doctype html>`. ถ้า `enable-linger` ถูกปฏิเสธ ให้ผู้ใช้รัน `sudo loginctl enable-linger USER` บน `pc`. ถ้า `ufw` เปิดบน laptop หรือ `pc` ต้องเปิด port ให้ Tailscale.

- [ ] **Step 5: ติดตั้งบน Ally** (ต้องได้รับอนุญาตจากผู้ใช้ เพราะเพิ่ม firewall rule และงานที่รันอัตโนมัติ)

`deploy-ally.ps1`:

```powershell
$d = "$HOME\train-monitor"
New-NetFirewallRule -DisplayName "train-monitor" -Direction Inbound -Protocol TCP -LocalPort 8765 -RemoteAddress PC_LAN_IP -Action Allow -Profile Any
$py = "$env:LOCALAPPDATA\Programs\Python\Python312\pythonw.exe"
$a = New-ScheduledTaskAction -Execute $py -Argument "agent.py config.json" -WorkingDirectory $d
$t = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "train-monitor" -Action $a -Trigger $t -Force
Start-ScheduledTask -TaskName "train-monitor"
```

```bash
ssh ally-lan 'mkdir train-monitor'
scp agent.py ally-lan:train-monitor/ && scp config/ally.json ally-lan:train-monitor/config.json
scp deploy-ally.ps1 ally-lan:train-monitor/
ssh ally-lan 'powershell -NoProfile -ExecutionPolicy Bypass -File train-monitor\deploy-ally.ps1'
ssh pc 'sleep 30; curl -s -m 5 http://ALLY_LAN_IP:8765/status'
```

Expected: JSON. `-AtLogOn` แปลว่า agent เริ่มเมื่อ login ไม่ใช่ตอนเปิดเครื่อง (เลี่ยงการรัน server ด้วยสิทธิ์ SYSTEM) ต่างจาก spec ให้แก้ spec ด้วย.

- [ ] **Step 6: ทดสอบตามเกณฑ์ใน spec**

1. บน laptop: `mkdir -p "$HOME/projects/zz-test" && cd "$_" && timeout 120 python3 -c 'import time; time.sleep(120)' &` → ภายใน 60 วินาที หน้าเว็บมี `zz-test` ขึ้น "รันอยู่"
2. รอให้จบ → ภายใน 60 วินาที ขึ้น "ไม่ได้รัน"
3. `systemctl --user stop train-agent` บน laptop → ขึ้น offline พร้อมเวลา แล้ว `start` กลับ
4. ผู้ใช้เปิด `http://PC_TAILSCALE_IP:8080` บนมือถือ: เปิด Tailscale เข้าได้ ปิดแล้วเข้าไม่ได้
5. ลบ folder `zz-test`
