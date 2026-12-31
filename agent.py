"""Report what is training on this machine. Read-only.

Usage: python agent.py config.json   (serve)    python agent.py --check   (self-test)
"""
import fnmatch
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
# "epoch 3/100", "Iteration: 12 / 500" and the like, for projects with no pattern of their own
AUTO_PROGRESS = r"(?i)\b(?:epoch|iter(?:ation)?|step|seed)s?\s*[:#]?\s*(\d+)\s*/\s*(\d+)"


def powershell(command):
    out = subprocess.run(["powershell", "-NoProfile", "-Command", command + " | ConvertTo-Json -Compress"],
                         capture_output=True, text=True, timeout=30).stdout.strip()
    data = json.loads(out) if out else []
    return [data] if isinstance(data, dict) else data


def windows_gpu():
    """Intel and AMD GPUs have no nvidia-smi; Windows' own counters cover them (names as on English Windows)."""
    try:
        r = powershell("$u = (Get-Counter '\\GPU Engine(*)\\Utilization Percentage' -EA SilentlyContinue).CounterSamples | "
                       "Group-Object { $_.InstanceName -replace '.*engtype_','' } | ForEach-Object "
                       "{ ($_.Group | Measure-Object CookedValue -Sum).Sum } | Measure-Object -Maximum; "
                       "$m = (Get-Counter '\\GPU Adapter Memory(*)\\Dedicated Usage' -EA SilentlyContinue).CounterSamples | "
                       "Measure-Object CookedValue -Sum; "
                       "$t = (Get-ItemProperty 'HKLM:\\SYSTEM\\ControlSet001\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}\\0*' "
                       "-EA SilentlyContinue).'HardwareInformation.qwMemorySize' | Measure-Object -Maximum; "
                       "[pscustomobject]@{use=$u.Maximum; mem=$m.Sum; total=$t.Maximum}")[0]
        size = f"/{round(r['total'] / 1048576)}" if r.get("total") else ""
        return f"{min(100, round(r['use']))}%, {round(r['mem'] / 1048576)}{size} MiB"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        return None


def processes():
    """(pid, seconds running, command line, working directory) of every Python process."""
    if WINDOWS:
        rows = powershell("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | ForEach-Object "
                          "{ [pscustomobject]@{pid=$_.ProcessId; secs=$(if ($_.CreationDate) { [int]((Get-Date)-$_.CreationDate).TotalSeconds }); "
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
            parts = rest.split("/") if "/" in rest else (rest.split() or [""])[:1]
            if parts[0]:
                # a folder of repositories (group/repo): the repository is the project
                nested = len(parts) > 1 and os.path.isdir(f"{root}{parts[0]}/{parts[1]}/.git")
                return "/".join(parts[:2]) if nested else parts[0]
    return None


def read_log(folder, spec, seconds=None):
    """Newest log of a project: last lines, age and progress."""
    patterns = [spec["log"]] if spec.get("log") else LOG_GLOBS
    files = [f for p in patterns for f in glob.glob(os.path.join(glob.escape(str(folder)), p))]
    if not spec.get("log"):  # LaTeX writes .log too
        files = [f for f in files if not os.path.exists(f[:-4] + ".tex")]
    try:
        if seconds is not None:  # an older run's log would pass for this one's
            files = [f for f in files if os.path.getmtime(f) > time.time() - seconds - 60]
        if not files:
            return dict(log="", tail=[], log_age=None, progress="", error="no log found")
        path = max(files, key=os.path.getmtime)
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 200_000))
            text = f.read().decode(errors="replace")
        age = int(time.time() - os.path.getmtime(path))
    except OSError as e:
        return dict(log="", tail=[], log_age=None, progress="", error=str(e))
    lines = [ln for ln in text.replace("\r", "\n").split("\n") if ln.strip()]
    name = os.path.relpath(path, folder)
    if not fnmatch.fnmatch(name.replace("\\", "/"), spec.get("total_for", "*")):  # a short trial run has its own length
        spec = {k: v for k, v in spec.items() if k != "total"}
    return dict(log=name, tail=[ln[:200] for ln in lines[-10:]], log_age=age, progress=progress(text, spec), error="")


def count_files(spec, seconds=None):
    """Progress of a job that leaves one file per step: files in the folder of the newest match."""
    files = glob.glob(os.path.expanduser(spec["count"]))
    try:
        newest = max(files, key=os.path.getmtime, default=None)
        if not newest:
            return {}
        age = int(time.time() - os.path.getmtime(newest))
    except OSError:  # a file removed between listing and reading
        return {}
    if seconds is not None and age > seconds + 60:  # left by an earlier run
        return {}
    try:
        steps = sorted(([Path(f).stem, int(os.path.getmtime(f))] for f in files
                        if os.path.dirname(f) == os.path.dirname(newest)), key=lambda s: s[1])
    except OSError:
        return {}
    return dict(log=os.path.basename(newest), tail=[], log_age=age, progress=f"{len(steps)}/{spec['total']}",
                steps=steps[-500:], error="")


def series(folder, spec):
    """Up to 100 points of one value (reward, loss) from the newest JSON-lines training log."""
    files = glob.glob(os.path.join(glob.escape(str(folder)), spec["series"]))
    if not files:
        return []
    values = []
    with open(max(files, key=os.path.getmtime), "rb") as f:
        for line in f:
            try:
                value = float(json.loads(line)[spec["key"]])
            except (ValueError, KeyError, TypeError):
                continue
            if value == value and abs(value) != float("inf"):
                values.append(round(value, 4))
    if len(values) <= 100:
        return values
    return [values[round(i * (len(values) - 1) / 99)] for i in range(100)]  # the chart labels round the same way


def last_record(path):
    """Numbers in the last complete line of a JSON-lines log."""
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 100_000))
        lines = f.read().decode(errors="replace").splitlines()
    for line in reversed(lines):
        try:
            record = json.loads(line)
            return {k: float(f"{v:.6g}") if isinstance(v, float) else v for k, v in record.items() if isinstance(v, (int, float)) and abs(v) < 1e12}
        except (ValueError, AttributeError):
            continue
    return {}


def history_of(folder, spec):
    """Past runs, newest first, each with the first line of its verdict; and the newest verdict in full."""
    out, result = [], None
    dirs = [d for d in glob.glob(os.path.join(glob.escape(str(folder)), spec["runs"])) if os.path.isdir(d)]
    for d in sorted(dirs, key=os.path.getmtime, reverse=True)[:40]:
        note, verdict, log = "", os.path.join(d, "verdict.txt"), os.path.join(d, "train.jsonl")
        last, cause = None, ""
        try:
            output = next((p for p in (d + ".out", os.path.join(d, "run.log")) if os.path.isfile(p)), None)
            cause = error_in(output) if output else ""
            if os.path.isfile(verdict):
                text = Path(verdict).read_text(encoding="utf-8", errors="replace")[:6000]
                note = text.strip().split("\n")[0][:200]
                result = result or dict(run=os.path.basename(d), text=text)
            elif os.path.isfile(log):
                record = last_record(log)
                last = record.get("it")
                note = ", ".join(([f"it {record['it']:.0f}"] if "it" in record else [])
                                 + ([f"reward {record[spec['key']]:.3g}"] if spec.get("key") in record else []))
            # a folder's own time does not move while a file in it is appended to
            newest = max([os.path.getmtime(d), *(f.stat().st_mtime for f in os.scandir(d))])
            note = f"crashed: {cause}" if cause and not note.startswith(("PASS", "FAIL")) else note
            out.append(dict(name=os.path.basename(d), time=int(newest), note=note, it=last, crash=cause))
        except OSError:
            continue
    return out, result


def iterations(folder, spec):
    """First and last training iteration of the newest log: the ends of a chart's x axis."""
    files = glob.glob(os.path.join(glob.escape(str(folder)), spec["series"]))
    if not files:
        return []
    path = max(files, key=os.path.getmtime)
    with open(path, "rb") as f:
        try:
            first = json.loads(f.readline()).get("it")
        except (ValueError, AttributeError):
            first = None
    last = last_record(path).get("it")
    return [] if first is None or last is None else [first, last]


CRASH = r"Traceback \(most recent call last\)|CUDA out of memory|OutOfMemoryError|Segmentation fault|core dumped"
CAUSE = r"^[\w.]*(Error|Exception|Interrupt)\b|out of memory|Segmentation fault|core dumped"


def error_in(path):
    """The error that ended the run writing this file, or ""."""
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 30_000))
        lines = [ln for ln in f.read().decode(errors="replace").splitlines() if ln.strip()][-200:]
    # a wrapper script's "exit=N" near the end settles it: an error the run survived does not count
    code = next((int(m[1]) for ln in reversed(lines[-5:]) if (m := re.search(r"\bexit=(\d+)", ln))), None)
    if code in (0, 130, 143):  # finished, or stopped by hand
        return ""
    if code is None and not re.search(CRASH, "\n".join(lines[-60:])):
        return ""
    cause = next((ln.strip() for ln in reversed(lines) if re.search(CAUSE, ln)), f"exit={code}" if code else "Traceback")
    return "" if cause.startswith("KeyboardInterrupt") else cause[:200]


def crash_of(folder, spec, log, seconds=None):
    """(error, seconds since it was written) for the newest run, or ("", None)."""
    pattern = spec.get("errors") or (glob.escape(log) if log else "")
    if not pattern:
        return "", None
    try:
        files = glob.glob(os.path.join(glob.escape(str(folder)), pattern))
        if not files:
            return "", None
        newest = max(files, key=os.path.getmtime)
        # runs/NAME/train.jsonl has its output in runs/NAME.out; a chain script writes newer files after a crash
        paired = os.path.join(str(folder), os.path.dirname(log) + ".out")
        logged = os.path.join(str(folder), log)
        since = os.path.getmtime(logged) - 120 if log and os.path.isfile(logged) else 0
        if seconds is not None:
            since = max(since, time.time() - seconds - 60)  # an earlier run's error is not this one's
        for path in dict.fromkeys([paired if paired in files else newest, newest]):
            written = os.path.getmtime(path)
            cause = error_in(path) if written >= since else ""
            if cause:
                return cause, int(time.time() - written)
    except OSError:
        pass
    return "", None


def progress(text, spec):
    """No group: count the matches. One group: last value. Two groups: last current and total."""
    if not spec.get("progress"):
        spec = dict(progress=AUTO_PROGRESS)
    found = re.findall(spec["progress"], text)  # shortcut: only the last 200 kB, raise if counts look low
    if not found:
        return ""
    groups = re.compile(spec["progress"]).groups
    if groups == 2:
        return "/".join(found[-1])
    value = str(len(found)) if groups == 0 else found[-1]
    if spec.get("add"):  # a counter that starts at 0 is one behind the steps done
        value = str(int(value) + spec["add"])
    return f"{value}/{spec['total']}" if spec.get("total") else value


def jobs(config, procs):
    root, specs, running = config["root"], config.get("projects", {}), {}
    for pid, secs, cmd, cwd in procs:
        if pid == os.getpid():
            continue
        name = next((n for n, s in specs.items() if s.get("process") and s["process"] in cmd), None) \
            or project_of(cmd, cwd, root, config.get("ignore", []))
        if not name and not cmd:  # started with more rights than the agent (e.g. over SSH): show it anyway
            name = config.get("unnamed_as", "python (name unreadable)")
        secs = secs or 0
        if name and (name not in running or secs > running[name][0]):
            running[name] = (secs, cmd)
    out = {}
    for name in sorted(set(running) | set(specs)):
        secs, _ = running.get(name, (None, ""))  # command lines can carry secrets: not sent
        spec = specs.get(name, {})
        asked = spec.get("total_arg") and re.search(spec["total_arg"], running.get(name, (0, ""))[1])
        if asked:
            spec = {**spec, "total": int(asked[1]), "total_for": "*"}
        found = read_log(Path(root) / name, spec, secs)
        if spec.get("count"):
            found.update(count_files(spec, secs))
        if spec.get("series") and found["log"]:
            try:
                found.update(series=series(Path(root) / name, spec), series_name=spec["key"],
                             labels=spec.get("labels", {}), x=iterations(Path(root) / name, spec))
            except OSError as e:
                found.update(series=[], series_name=str(e))
        try:
            if spec.get("keys") and found["log"].endswith(".jsonl"):
                path = Path(root) / name / found["log"]
                found.update(metrics=last_record(path),
                             curves={k: series(Path(root) / name, {**spec, "key": k}) for k in spec["keys"]})
            if spec.get("runs"):
                found["runs"], found["result"] = history_of(Path(root) / name, spec)
        except OSError as e:
            found["error"] = str(e)
        found["crash"], found["crash_age"] = crash_of(Path(root) / name, spec, found["log"], secs)
        out[name] = dict(running=name in running, seconds=secs, **found)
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
        gpu = windows_gpu() if WINDOWS else None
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
        for p in ("mono/.git", "mono/sub/.git", "tex"):
            (Path(d) / p).mkdir(parents=True)
        assert project_of("python x.py", f"{d}/mono/sub/src", d, []) == "mono/sub"
        (Path(d) / "tex" / "main.tex").write_text("")
        (Path(d) / "tex" / "main.log").write_text("latex")
        assert read_log(Path(d) / "tex", {})["log"] == ""
        os.utime(Path(d) / "a" / "run.log", (0, 0))
        assert read_log(Path(d) / "a", {}, 7)["log"] == ""
        assert read_log(Path(d) / "a", dict(log="run.log"), 7)["log"] == ""
        assert got["running"] and got["seconds"] == 7 and got["tail"] == ["one", "two"], got
        hidden = jobs(dict(root=d), [(1, None, "", "")])
        assert hidden["python (name unreadable)"]["running"]
        for f in ("s1", "s2"):
            (Path(d) / "tex" / f).write_text("")
        assert count_files(dict(count=f"{d}/tex/s*", total=30))["progress"] == "2/30"
        assert [s[0] for s in count_files(dict(count=f"{d}/tex/s*", total=30))["steps"]] in (["s1", "s2"], ["s2", "s1"])
        for f in ("s1", "s2"):
            os.utime(Path(d) / "tex" / f, (0, 0))
        assert count_files(dict(count=f"{d}/tex/s*", total=30), 7) == {}
        assert progress('"it": 4999', dict(progress='"it": (\\d+)', total=5000, add=1)) == "5000/5000"
        assert progress("Epoch 3/10\nepoch: 4 / 10", {}) == "4/10"
        (Path(d) / "tex" / "t.jsonl").write_text("".join(f'{{"r": {i}}}\n' for i in range(500)) + "broken\n")
        pts = series(Path(d) / "tex", dict(series="*.jsonl", key="r"))
        assert len(pts) == 100 and pts[0] == 0 and pts[-1] == 499
    with tempfile.TemporaryDirectory() as d:
        run = Path(d) / "runs" / "r1"
        run.mkdir(parents=True)
        (run / "train.jsonl").write_text('{"it": 4, "x": "a"}\n{"it": 5}\nbroken')
        assert last_record(run / "train.jsonl") == {"it": 5}
        assert history_of(d, dict(runs="runs/*"))[0][0]["note"] == "it 5"
        assert iterations(d, dict(series="runs/*/train.jsonl")) == [4, 5]
        (run / "verdict.txt").write_text("FAIL: why\nmore")
        past, result = history_of(d, dict(runs="runs/*"))
        assert past[0]["note"] == "FAIL: why" and result["run"] == "r1"
        (run / "run.log").write_text("Traceback (most recent call last):\nKeyError: 'r'\n")
        assert history_of(d, dict(runs="runs/*"))[0][0]["crash"] == "KeyError: 'r'"
        (run / "run.log").unlink()
        (run / "a.out").write_text("Traceback (most recent call last):\n  x\nValueError: bad\ntrain exit=1\n")
        assert crash_of(d, dict(errors="runs/*/*.out"), "")[0] == "ValueError: bad"
        (run / "a.out").write_text("Traceback (most recent call last):\nKeyboardInterrupt\n")
        assert crash_of(d, dict(errors="runs/*/*.out"), "")[0] == ""
        assert crash_of(d, {}, "runs/r1/train.jsonl")[0] == ""
        out = Path(d) / "runs" / "r1.out"
        for text, want in (("IndexError: x\nTraceback (most recent call last):\ntrain exit=0\n", ""),
                           ("RuntimeError: copy\n" + "noise\n" * 80 + "train exit=1\n", "RuntimeError: copy"),
                           ("Killed\ntrain exit=137\n", "exit=137"), ("Terminated\ntrain exit=143\n", "")):
            out.write_text(text)
            assert error_in(out) == want, (text[-30:], error_in(out))
        out.write_text("ValueError: chain\ntrain exit=1\n")
        (Path(d) / "runs" / "chain.out").write_text("next run\n")  # written after the crash
        os.utime(Path(d) / "runs" / "chain.out", (time.time() + 1,) * 2)
        assert crash_of(d, dict(errors="runs/*.out"), "runs/r1/train.jsonl")[0] == "ValueError: chain"
        short = read_log(Path(d), dict(log="runs/r1/train.jsonl", progress='"it": (\\d+)', total=9, total_for="runs/c*"))
        assert short["progress"] == "5", short
    print("ok")


def main():
    if sys.argv[1] == "--check":
        return check()
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    threading.Thread(target=collect, args=(config,), daemon=True).start()
    ThreadingHTTPServer((config["host"], config.get("port", 8765)), Handler).serve_forever()


if __name__ == "__main__":
    main()
