"""One page showing every machine's training jobs.

Usage: python dashboard.py config/dashboard.json   (serve)    python dashboard.py --check   (self-test)
"""
import hashlib
import html
import http.client
import json
import math
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE, HISTORY = {}, []


def fetch(url):
    try:
        with urllib.request.urlopen(url + "/status", timeout=5) as r:
            return json.load(r)
    except (OSError, ValueError, http.client.HTTPException):
        return None


def merge(old, new, now):
    """Keep the last values of a silent machine, and remember jobs that have stopped."""
    if new is None:
        return {**old, "online": False}
    jobs = {name: {**job, "running": False, "seconds": None} for name, job in old.get("jobs", {}).items()}
    jobs.update(new["jobs"])
    for name, job in new["jobs"].items():  # a finished run's length was on its command line, which is gone now
        last = old.get("jobs", {}).get(name, {})
        before = steps_of(last.get("progress")) if last.get("log") == job.get("log") else None  # same run only
        if before and not job["running"] and job.get("progress", "").isdigit() and int(job["progress"]) <= before[1]:
            jobs[name] = {**job, "progress": f"{job['progress']}/{before[1]}"}
    sample = [percent(new[k]) if new.get(k) else None for k in ("cpu", "ram", "gpu")]
    history = old.get("history", [])[-119:] + [sample]  # 30 minutes at one poll per 15 s
    return {**new, "jobs": jobs, "online": True, "seen": now, "history": history}


def steps_of(progress_text):
    m = re.fullmatch(r"(\d+)/(\d+)", progress_text or "")
    return (int(m[1]), int(m[2])) if m and int(m[2]) else None


def durations(steps):
    """Seconds each file took, grouped by step name (scores_linear_s2 is step linear)."""
    spent, before = {}, None
    for stem, done_at in steps or []:
        if before is not None:  # the first file has no start time
            spent.setdefault(re.sub(r"^scores_|_s\d+$", "", stem), []).append(done_at - before)
        before = done_at
    return spent


def by_step(job, total):
    """Seconds left when steps differ in length: what remains of each kind, at that kind's usual time.
    None until a second round has shown every step name."""
    spent = durations(job.get("steps"))
    names = [re.sub(r"^scores_|_s\d+$", "", stem) for stem, _ in job.get("steps") or []]
    kinds = set(names)
    if len(names) <= len(kinds) or total % len(kinds) or kinds - set(spent):
        return None
    usual = {k: sorted(v)[len(v) // 2] for k, v in spent.items()}  # median: a pause must not stretch it
    return sum(usual[k] * max(0, total // len(kinds) - names.count(k)) for k in kinds) - (job.get("log_age") or 0)


def guess(before, job, done, total, now):
    """Finish time before two changes are seen, for jobs that leave one file per step: their times
    show how many steps this run did itself, so a resumed run is not credited with earlier work."""
    steps, seconds, age = job.get("steps"), job.get("seconds"), job.get("log_age")
    if not steps or not seconds or age is None or done >= total:
        return
    mine = sum(at >= steps[-1][1] + age - seconds for _, at in steps)  # by the agent's own clock
    kept = before.get("guess") if before.get("running") else None
    if not kept or kept[0] != done:  # fixed per step, or a hung job's finish time would keep moving
        kept = [done, now + seconds * (total - done) / mine] if mine else None
    if kept:
        job["guess"] = kept
        if kept[1] > now:
            job["eta"] = kept[1] - now


def estimate(old, new, now):
    """Seconds left, timed from one progress change to another so a half-done step does not skew it."""
    for name, job in new.get("jobs", {}).items():
        step = steps_of(job.get("progress"))
        if not (job["running"] and step):
            continue
        done, total = step
        left = by_step(job, total)
        if left is not None:
            if left > 0:  # overdue: better no number than a made-up one
                job["eta"] = left
            continue
        before = old.get("jobs", {}).get(name, {})
        pace = before.get("running") and before.get("pace")  # [done, first change time, done then, last change time]
        if not pace or done < pace[0]:
            pace = [done, None, None, None]
        elif done > pace[0]:
            pace = [done, *(pace[1:3] if pace[1] is not None else (now, done)), now]
        job["pace"] = pace
        _, start, first, last = pace
        if start is not None and done > first:
            left = (total - done) * (last - start) / (done - first) - (now - last)
            if left > 0:  # overdue: better no number than a made-up one
                job["eta"] = left
        if start is None or done <= first:
            guess(before, job, done, total, now)


def own_log(job):
    """(log, progress) this process wrote itself. While it starts up, the log still belongs to the run before."""
    if job.get("log") and (job.get("log_age") or 0) <= (job.get("seconds") or 0):
        return job["log"], job.get("progress")
    return job.get("ran")


def moved_on(machine, name, job, last, now):
    """History entry for a run that a chain script left behind while the project stayed busy."""
    # shortcut: with several Python processes, an older one ending reads as this run ending
    # the longest-running process is reported, so its time only drops when that process has ended
    if (last.get("seconds") or 0) >= (job.get("seconds") or 0):
        last["ran"] = own_log(last) or own_log(job)  # a run may be silent for a while before it ends
        return None
    log, progress = own_log(job) or ("", "")
    folder = log.rsplit("/", 2)[-2] if "/" in log else ""
    run = next((r for r in last.get("runs") or [] if r["name"] == folder), None)
    if not run:
        return None
    step = steps_of(progress)
    done = max(step[0], int(run.get("it") or 0)) if step else 0
    result = ("crashed" if run.get("crash") else "unknown" if not step else
              "complete" if done >= step[1] - 1 else f"stopped early ({done}/{step[1]})")
    return dict(project=name, machine=machine, end=now, seconds=job["seconds"], result=result)


def ended(machine, old, new, now):
    """One history entry for every job that was running at the last look and is not now."""
    out = []
    for name, job in old.get("jobs", {}).items():
        last = new["jobs"].get(name, {})
        if job["running"] and last.get("running"):
            entry = moved_on(machine, name, job, last, now)
            out += [entry] if entry else []
        if not job["running"] or last.get("running"):
            continue
        own_error = last.get("crash") and (last.get("crash_age") or 0) <= (job["seconds"] or 0) + 15
        if job.get("log") and not own_log(job) and not own_error:
            continue  # a helper script after training: the log and any error are the earlier run's
        age = last.get("log_age")
        fresh = age is not None and age <= (job["seconds"] or 0) + 60
        step = steps_of((fresh and last.get("progress")) or job.get("progress"))
        # an error older than the run belongs to an earlier one
        crashed = last.get("crash") and (last.get("crash_age") or 0) <= (job["seconds"] or 0) + 60
        result = "crashed" if crashed else "unknown" if not step else "complete" if step[0] >= step[1] else f"stopped early ({step[0]}/{step[1]})"
        out.append(dict(project=name, machine=machine, end=now, seconds=job["seconds"], result=result))
    return out


def span(seconds):
    if seconds is None:
        return "?"
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h}h {m}m" if h else f"{m}m"


CSS = """
:root{color-scheme:light;--page:#f4f6fa;--surface:#fff;--ink:#191919;--muted:#666;--line:#e6e9f0;--head:#eef4fd;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--good:#0aac23;--bad:#dc3c3d}
:root[data-theme=dark]{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--muted:#9c9c9c;--line:#2e2e2e;
--head:#20262f;--s1:#338ced;--s2:#e76624;--s3:#00a888}
*{box-sizing:border-box}
@font-face{font-family:"JetBrains Mono";font-weight:400;font-display:swap;src:url(/fonts/JetBrainsMono-Regular.woff2) format("woff2")}
@font-face{font-family:"JetBrains Mono";font-weight:600 700;font-display:swap;src:url(/fonts/JetBrainsMono-Bold.woff2) format("woff2")}
button,pre,svg text{font-family:inherit}
.tip{position:fixed;z-index:10;pointer-events:none;background:var(--ink);color:var(--surface);border-radius:6px;padding:.25rem .5rem;font-size:.75rem;white-space:nowrap}
rect[data-tip]:hover{fill:var(--s1);fill-opacity:.18}
.col[data-tip]:hover i{filter:brightness(1.2)}
.loader{position:fixed;inset:0;z-index:9;display:none;flex-direction:column;align-items:center;justify-content:center;gap:.75rem;background:var(--page);color:var(--muted)}
.loading .loader{display:flex}
.loader::before,.busy::after{content:"";border:4px solid var(--line);border-top-color:var(--s1);border-radius:50%;animation:spin .8s linear infinite}
.loader::before{width:44px;height:44px}
.busy::after{display:inline-block;width:12px;height:12px;border-width:2px;margin-left:.5rem;vertical-align:-1px}
@keyframes spin{to{transform:rotate(1turn)}}
@media(prefers-reduced-motion:reduce){.loader::before,.busy::after{animation:none}}
.theme{margin-left:auto;align-self:center;width:36px;height:36px;display:grid;place-items:center;border:1px solid var(--line);
border-radius:8px;background:var(--surface);color:var(--ink);cursor:pointer}
.theme:hover{border-color:var(--s1)}
.theme:focus-visible{outline:2px solid var(--s1);outline-offset:2px}
.theme svg{width:18px;height:18px}
.theme .sun,:root[data-theme=dark] .theme .moon{display:none}
:root[data-theme=dark] .theme .sun{display:block}
body{margin:0;background:var(--page);color:var(--ink);font:13px/1.5 "JetBrains Mono",ui-monospace,monospace;
font-variant-numeric:tabular-nums}
.shell{display:grid;grid-template-columns:200px minmax(0,1fr);height:100vh;height:100dvh;overflow:hidden}
nav{background:var(--surface);border-right:1px solid var(--line);padding:1.25rem 1rem}
nav a.logo{gap:.6rem;padding:0;margin-bottom:1.25rem;font-size:1rem;font-weight:700;color:var(--ink);white-space:nowrap}
nav a.logo:hover,nav a.logo:focus-visible{background:none;color:var(--s1)}
.logo svg{width:32px;height:32px;flex:none}
nav h4{margin:1.25rem 0 .5rem;font-size:.95rem}
nav a{display:flex;align-items:center;gap:.5rem;color:var(--muted);text-decoration:none;padding:.35rem .5rem;border-radius:6px}
nav a:hover,nav a:focus-visible,nav a.on{background:var(--head);color:var(--ink)}
[hidden]{display:none!important}
.dot{width:8px;height:8px;border-radius:50%;background:var(--good);flex:none}
.dot.off{background:var(--bad)}
main{display:flex;flex-direction:column;gap:.75rem;padding:1rem;min-width:0;min-height:0;overflow:auto}
h1{margin:0;font-size:1.3rem;line-height:1.3}
.top{display:flex;align-items:baseline;gap:1rem;flex-wrap:wrap}
.sub,small{color:var(--muted)}
.sub{margin:0}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:.75rem;flex:none}
.mid,.low{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,3fr);gap:.75rem}
.mid{flex:none;height:clamp(218px,32vh,260px)}
.low{grid-template-columns:minmax(0,1fr);flex:1;min-height:9rem}
.mid>.card,.low>.card{display:flex;flex-direction:column;min-height:0}
.panel{display:flex;flex-direction:column;min-height:0;flex:1}
.panel>header{display:flex;align-items:center;min-height:2.5rem;padding:.4rem .75rem;border-bottom:1px solid var(--line);font-weight:600}
.panel>.pad{flex:1;min-height:0;overflow:auto}
#jobs .scroll,#history .scroll{overflow:auto;min-height:0}
#history{flex:1;display:flex;flex-direction:column;min-height:9rem}
thead th{position:sticky;top:0}
.card{background:var(--surface);border:1px solid var(--line);border-radius:8px;box-shadow:0 1px 3px #0000000d;min-width:0}
.card>header{display:flex;justify-content:space-between;align-items:center;gap:.5rem;padding:.4rem .75rem;
border-bottom:1px solid var(--line);font-weight:600}
.pad{padding:.6rem .75rem}
.spark{display:block;width:100%;height:36px;margin-top:.4rem}
.big{font-size:1.5rem;font-weight:700;line-height:1.3}
.over{display:flex;align-items:center;gap:1.25rem;height:100%}
.over svg{width:120px;height:120px;flex:none}
.over svg text{font-size:24px;font-weight:700;fill:var(--ink)}
.info{flex:1;min-width:0;display:flex;flex-direction:column;gap:.5rem}
.who{display:flex;align-items:center;flex-wrap:wrap;gap:.4rem;overflow-wrap:anywhere}
.tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.5rem}
.tile{background:var(--head);border:1px solid var(--line);border-radius:8px;padding:.3rem .6rem;min-width:0}
.tile:first-child{border-color:var(--s1)}
.tile span{display:block;font-size:.7rem;color:var(--muted)}
.tile b{display:block;font-size:1.15rem;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.panel>header.split{justify-content:space-between}
.chart{display:flex;flex-direction:column;height:100%;min-height:150px;margin:0;gap:.2rem}
.detail .chart{flex:none;height:220px;margin-bottom:.75rem}
.plot{flex:1;min-height:0;display:flex;gap:.5rem;margin-top:.35rem}
.yticks{position:relative;width:3.2rem;flex:none}
.yticks span{position:absolute;right:0;transform:translateY(-50%)}
.yname{writing-mode:vertical-rl;transform:rotate(180deg);text-align:center;width:1.2rem;flex:none;overflow:hidden;white-space:nowrap}
.yname,.yticks,.xticks,.xname{font-size:.85rem;line-height:1;color:var(--ink)}
.yname,.xname{font-weight:700}
.area{position:relative;flex:1;min-width:0;margin-right:.75rem;border-left:2px solid var(--ink);border-bottom:2px solid var(--ink)}
.hline{position:absolute;left:0;right:0;border-top:1px solid var(--line)}
.xticks{position:relative;height:1rem;margin:.3rem .75rem .2rem 5.4rem}
.xticks span{position:absolute;transform:translateX(-50%);white-space:nowrap}
.xname{text-align:center}
.cap{display:flex;justify-content:space-between;font-size:.65rem;color:var(--muted)}
.cols{position:absolute;inset:0;display:flex}
.col{flex:1;min-width:0;display:flex;align-items:flex-end;justify-content:center}
.col i{position:relative;display:block;width:min(28px,70%);border-radius:4px 4px 0 0;background:var(--s1)}
.col b{position:absolute;bottom:100%;left:50%;transform:translateX(-50%);font-size:.7rem;font-style:normal}
.rings{display:flex;align-items:center;gap:1.25rem}
.rings svg{width:88px;height:88px;flex:none}
.rings ul{list-style:none;margin:0;padding:0}
.rings li{display:flex;align-items:center;gap:.4rem;font-size:.85rem}
.rings li i{width:10px;height:10px;border-radius:2px;flex:none}
.pill{display:inline-block;border-radius:4px;padding:0 .5rem;font-size:.8rem;font-weight:600;white-space:nowrap;
border:1px solid var(--line);color:var(--muted)}
.pill.run{border-color:var(--good);color:var(--ink)}
.pill.off{border-color:var(--bad);color:var(--ink)}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;min-width:620px}
th{background:var(--head);text-align:left;font-weight:600}
th,td{white-space:nowrap;height:2rem;padding:.3rem .75rem;border-bottom:1px solid var(--line);vertical-align:top}
.bar{display:inline-block;width:110px;height:6px;border-radius:3px;background:var(--line);overflow:hidden;vertical-align:middle;margin-right:.5rem}
.bar i{display:block;height:100%;background:var(--s1)}
summary{cursor:pointer;color:var(--muted)}
pre{margin:.4rem 0 0;padding:.6rem;background:var(--page);border-radius:6px;max-width:42rem;max-height:14rem;overflow:auto;font-size:.72rem}
.down .pad{opacity:.5}
a{color:inherit}
.btn{display:inline-flex;align-items:center;min-height:32px;padding:0 .75rem;border:1px solid var(--line);border-radius:6px;background:var(--head);font-weight:600;text-decoration:none;white-space:nowrap}
.btn:hover{border-color:var(--s1)}
.btn:active{background:var(--line)}
.btn:focus-visible,.name:focus-visible{outline:2px solid var(--s1);outline-offset:2px}
.name{font:inherit;font-weight:600;color:inherit;background:none;border:0;padding:0;cursor:pointer}
.go{cursor:pointer}
.go:hover,.go:focus-within,.go.on{background:var(--head)}
.focus{flex:1;min-height:0;display:flex;flex-direction:column;gap:.75rem}
.strip{display:flex;align-items:center;gap:1rem;flex-wrap:wrap;padding:.5rem .75rem;flex:none}
.strip .btn{margin-left:auto}
.strip.error{border-color:var(--bad);overflow-wrap:anywhere}
.strip.error b{color:var(--bad)}
.detail{flex:1;min-height:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:minmax(0,1fr);gap:.75rem}
.detail>.card{display:flex;flex-direction:column;min-height:0}
.detail>.card:last-child:nth-child(odd){grid-column:1/-1}
.detail p{margin:0 0 .35rem}
.trend{display:block;position:relative;width:100%;height:100%}
.detail pre{max-width:none;max-height:none;margin:0}
.runs td{white-space:normal}.runs{min-width:0}.runs td:first-child{overflow-wrap:anywhere;min-width:13rem}.runs td:last-child{min-width:9rem}.runs td:nth-child(-n+2){font-size:.75rem}.runs td:nth-child(2){white-space:nowrap}
.grid{width:100%;min-width:0}
.grid th,.grid td{padding:.4rem .5rem}
.grid td.done{background:var(--head)}
.grid td.run{outline:2px solid var(--s1);outline-offset:-2px;font-weight:600}
@media(max-width:900px){.shell{grid-template-columns:1fr;height:auto;min-height:100dvh;overflow:visible;grid-template-rows:auto 1fr}
nav{display:flex;gap:.25rem;overflow-x:auto;padding:.5rem;border-right:0;border-bottom:1px solid var(--line);white-space:nowrap}
nav h4,.logo span{display:none}nav a.logo{margin:0;flex:none}main{padding:.5rem;gap:.5rem;overflow:visible}
.detail{grid-template-columns:minmax(0,1fr);grid-auto-rows:auto;flex:none}.detail .pad{max-height:20rem}.stats{grid-template-columns:minmax(0,1fr);gap:.5rem}.mid,.low{grid-template-columns:minmax(0,1fr);height:auto;flex:none;gap:.5rem}
.over{gap:.75rem}.over svg{width:88px;height:88px}.tile b{font-size:1rem}.spark{display:none}.rings svg{width:64px;height:64px}.pad{padding:.4rem .6rem}}
"""

# Replace <main> in place so that opened logs stay open; say so when the dashboard itself stops answering.
SCRIPT = """
// The menu filters; pressing a job row chooses what the two middle panels show.
let picked="";
function view(){const h=location.hash.slice(1)||"top";let one=false;
document.querySelectorAll("nav a:not(.logo)").forEach(a=>{const on=a.hash==="#"+h;a.classList.toggle("on",on);
if(on&&a.querySelector(".dot"))one=true});
document.querySelectorAll("[data-m]").forEach(el=>el.hidden=one&&el.dataset.m!==h);
const f=h.startsWith("job-"),list=h==="jobs",past=h==="history";
document.querySelectorAll("[data-job]").forEach(el=>el.hidden=el.dataset.job!==h);
document.querySelectorAll(".stats,.mid").forEach(el=>el.hidden=f||list||past);
document.querySelector(".low").hidden=f||past;document.getElementById("history").hidden=!past;
const rows=[...document.querySelectorAll("tr.go")].filter(r=>!r.hidden);
const row=rows.find(r=>r.dataset.pick===picked)||rows[0];
rows.forEach(r=>r.classList.toggle("on",r===row));
document.querySelectorAll("[data-sel]").forEach(el=>el.hidden=!row||el.dataset.sel!==row.dataset.pick)}
addEventListener("click",e=>{if(!e.target.closest(".theme"))return;const root=document.documentElement;
root.dataset.theme=root.dataset.theme==="dark"?"light":"dark";localStorage.setItem("theme",root.dataset.theme)});
addEventListener("click",e=>{const row=e.target.closest("tr.go");if(!row)return;picked=row.dataset.pick;
if(location.hash==="#jobs")location.hash=picked;else view()});
addEventListener("hashchange",()=>{view();scrollTo(0,0)});view();
// the value under the pointer (or finger) on any chart
const tip=document.createElement("div");tip.className="tip";tip.hidden=true;document.body.append(tip);
function point(e){const at=e.target.closest&&e.target.closest("[data-tip]");tip.hidden=!at;if(!at)return;tip.textContent=at.dataset.tip;
tip.style.left=Math.max(8,Math.min(e.clientX+12,innerWidth-tip.offsetWidth-8))+"px";tip.style.top=Math.max(8,e.clientY-34)+"px"}
addEventListener("pointermove",point);addEventListener("pointerdown",point);
// shown over the old page while a reload is on its way, and until the new one is set up
const loading=on=>document.documentElement.classList.toggle("loading",on);
addEventListener("beforeunload",()=>loading(true));addEventListener("pageshow",()=>loading(false));loading(false);
setInterval(async()=>{const clock=document.querySelector(".sub");if(clock)clock.classList.add("busy");try{const r=await fetch("/");if(!r.ok)throw 0;
const open=[...document.querySelectorAll("details[open]")].map(d=>d.id);
const next=new DOMParser().parseFromString(await r.text(),"text/html");
const held=document.activeElement&&document.activeElement.closest("tr.go");
const scrollers=()=>[...document.querySelectorAll("main,.detail .pad,.scroll,.detail pre")];
const places=scrollers().map(el=>[el.scrollLeft,el.scrollTop]);
document.querySelector(".shell").replaceWith(next.querySelector(".shell"));
open.forEach(id=>{const d=document.getElementById(id);if(d)d.open=true});view();
scrollers().forEach((el,i)=>{if(places[i]){el.scrollLeft=places[i][0];el.scrollTop=places[i][1]}});
if(held){const b=document.querySelector(`tr[data-pick="${held.dataset.pick}"] button`);if(b)b.focus({preventScroll:true})}}
catch(e){const s=document.querySelector(".sub");if(s)s.classList.remove("busy");if(s)s.textContent="Cannot reach pc; data on screen may be old"}},15000)
"""

SERIES = ("CPU", "RAM", "GPU")
FONTS = {f"/fonts/JetBrainsMono-{weight}.woff2" for weight in ("Regular", "Bold")}
# a rising training curve in a rounded square; pressing it goes home
LOGO = ("<a class=logo href='#top' aria-label='train-monitor home'><svg viewBox='0 0 32 32' aria-hidden=true>"
        "<rect width=32 height=32 rx=8 fill='var(--s1)'/><path d='M7 23l6-7 5 3 7-10' fill=none stroke='#fff' stroke-width=3 "
        "stroke-linecap=round stroke-linejoin=round /></svg><span>train-monitor</span></a>")
THEME_BUTTON = ("<button class=theme aria-label='Toggle light or dark theme' title='Toggle light or dark theme'>"
                "<svg class=moon viewBox='0 0 24 24' fill=none stroke=currentColor stroke-width=2 stroke-linejoin=round>"
                "<path d='M21 13A9 9 0 1 1 11 3a7 7 0 0 0 10 10z'/></svg>"
                "<svg class=sun viewBox='0 0 24 24' fill=none stroke=currentColor stroke-width=2 stroke-linecap=round>"
                "<circle cx=12 cy=12 r=4 /><path d='M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5 19 19M19 5l-1.5 1.5M6.5 17.5 5 19'/></svg></button>")
# runs before the page is drawn, so a dark page does not flash white
THEME_SCRIPT = ("<script>document.documentElement.dataset.theme=localStorage.getItem('theme')"
                "||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');"
                "document.documentElement.classList.add('loading')</script>")


def percent(text):
    """Number out of 100 from '12%', '8.1/31 GB' or '93%, 6264/8192 MiB'."""
    p, r = re.match(r"(\d+)%", text), re.match(r"([\d.]+)/([\d.]+)", text)
    return min(100.0, float(p[1]) if p else 100 * float(r[1]) / float(r[2]) if r else 0.0)


def ticks(low, high, count=4):
    """Round numbers that enclose low..high, about count intervals apart."""
    raw = ((high - low) or abs(high) or 1) / count
    unit = 10 ** math.floor(math.log10(raw))
    step = next(m * unit for m in (1, 2, 2.5, 5, 10) if m * unit >= raw)
    first, last = math.floor(low / step), math.ceil(high / step)
    if first == last:
        last += 1
    return [round(i * step, 10) for i in range(first, last + 1)]


def frame(y_name, marks, body, x_labels):
    """A plot with both axis lines: values up the left, a grid line at each, labels along the bottom."""
    bottom, top = marks[0], marks[-1]
    ys = "".join(f"<span style='top:{100 * (top - v) / (top - bottom):.1f}%'>{v:g}</span>" for v in marks)
    lines = "".join(f"<i class=hline style='top:{100 * (top - v) / (top - bottom):.1f}%'></i>" for v in marks)
    xs = "".join(f"<span style='left:{at:.1f}%'>{html.escape(f'{text}')}</span>" for at, text in x_labels)
    return (f"<div class=plot><div class=yname>{html.escape(y_name)}</div><div class=yticks>{ys}</div><div class=area>{lines}{body}</div></div>"
            f"<div class=xticks>{xs}</div>")


def trend(values, label, x=()):
    """A training value over the run, x in training iterations."""
    if len(values) < 2:
        return ""
    first, last = x or (1, len(values))
    x_name = "iteration" if x else "record"
    marks = ticks(min(values), max(values))
    bottom, top = marks[0], marks[-1]
    pts = [(i * 600 / (len(values) - 1), 100 * (top - v) / (top - bottom)) for i, v in enumerate(values)]
    at = lambda i: round(first + (last - first) * i / (len(values) - 1))
    across = [v for v in ticks(first, last, 5) if first <= v <= last]
    x_labels = [(100 * (v - first) / ((last - first) or 1), f"{v:g}") for v in across]
    grid_x = "".join(f"M{6 * pos:.1f} 0V100" for pos, _ in x_labels)
    half = 300 / (len(values) - 1)
    hits = "".join(f"<rect x='{px - half:.1f}' width='{2 * half:.1f}' height=100 fill=transparent "
                   f"data-tip='{x_name} {at(i)}: {v:g}' />" for i, ((px, _), v) in enumerate(zip(pts, values)))
    dots = "".join(f"M{px:.1f} {py:.1f}h0" for px, py in pts) if len(values) <= 30 else ""
    label_text, label = label, html.escape(label)
    body = (f"<svg class=trend viewBox='0 0 600 100' preserveAspectRatio=none role=img aria-label='{label} by {x_name}'>"
            f"<path d='{grid_x}' stroke='var(--line)' fill=none vector-effect=non-scaling-stroke />"
            f"<polyline points='{' '.join(f'{px:.1f},{py:.1f}' for px, py in pts)}' fill=none stroke='var(--s1)' stroke-width=2.5 "
            "vector-effect=non-scaling-stroke />"
            f"<path d='{dots}' stroke='var(--s1)' stroke-width=8 stroke-linecap=round vector-effect=non-scaling-stroke />{hits}</svg>")
    return f"<figure class=chart>{frame(label_text, marks, body, x_labels)}<div class=xname>{x_name}</div></figure>"


def key_of(machine, name):
    return "job-" + hashlib.sha1(f"{machine}/{name}".encode()).hexdigest()[:10]


def finish(j):
    """Clock time the job should end, with the date when that is not today."""
    end = time.localtime(time.time() + j['eta'])
    return time.strftime("%H:%M" if end[:3] == time.localtime()[:3] else "%d/%m %H:%M", end)


def grid(j, online=True):
    """For a job that saves one file per step: what is done and how long each step took."""
    cells, rows, seeds, before = {}, [], set(), None
    for stem, done_at in j.get("steps") or []:
        m = re.fullmatch(r"(?:scores_)?(.+)_s(\d+)", stem)
        head, seed = (m[1], int(m[2])) if m else (stem, -1)
        rows += [] if head in rows else [head]
        seeds.add(seed)
        cells[head, seed] = "✓" if before is None else span(done_at - before)  # the first has no start time
        before = done_at
    if not cells:
        return ""
    total, seeded = steps_of(j["progress"]), min(seeds) >= 0
    # a second seed proves every step name is known; gaps in the numbers mean they cannot be predicted
    known = seeded and len(seeds) > 1 and max(seeds) - min(seeds) == len(seeds) - 1
    if known and total and total[1] % len(rows) == 0:
        seeds = range(min(seeds), min(seeds) + total[1] // len(rows))  # also show the seeds not started yet
    seeds = sorted(seeds)
    if j["running"] and online and known:  # steps run one seed after another, in the order the first seed finished
        following = next(((h, s) for s in seeds for h in rows if (h, s) not in cells), None)
        if following:
            cells[following] = "▶ running"
    head_row = "<thead><tr><th>step" + "".join(f"<th>seed {s}" for s in seeds) + "</tr></thead>" if seeded else ""
    def cell(value):
        return f"<td class={'run' if value.startswith('▶') else 'done'}>{value}" if value else "<td>·"
    body = "".join(f"<tr><th>{html.escape(h)}" + "".join(cell(cells.get((h, s))) for s in seeds) + "</tr>" for h in rows)
    return f"<div class=scroll><table class=grid>{head_row}<tbody>{body}</tbody></table></div>"


def summary(machine, name, j, online):
    """The progress ring, and one block for each fact about the job."""
    e = html.escape
    live = online and j["running"]
    left = j.get("eta") if live else None
    ends = finish(j) if left is not None else "unknown" if live else "—"
    facts = [("Finishes", ends), ("Time left", "unknown" if live and left is None else span(left) if live else "—"),
             ("Progress", e(j["progress"]) or "—"), ("Elapsed", span(j["seconds"]) if live else "—")]
    tiles = "".join(f"<div class=tile><span>{label}</span><b>{value}</b></div>" for label, value in facts)
    return (f"<div class=over>{donut(j['progress'])}<div class=info><div class=who><b>{e(name)}</b>"
            "</div>"
            f"<div class=tiles>{tiles}</div></div></div>")


def chart_of(j):
    """Title and body of the chart that suits this job."""
    body = bars(j)
    if body:
        return "Average time per step (minutes)", body
    if len(j.get("series") or []) > 1:
        label = j.get("labels", {}).get(j.get("series_name"), j.get("series_name", ""))
        return "Training curves", trend(j["series"], label, j.get("x") or ())
    return "Chart", "<p class=sub>Nothing to plot for this job yet</p>"


def card(title, body, extra=""):
    return f"<div class=card><div class=panel><header>{html.escape(title)}{extra}</header><div class=pad>{body}</div></div></div>"


def curves(j):
    """One small chart for each training value."""
    out = []
    for name, values in (j.get("curves") or {}).items():
        out.append(trend(values, j.get("labels", {}).get(name, name), j.get("x") or ()))
    return "".join(out)


def table(head, rows, kind="grid"):
    cells = "".join("<tr>" + "".join(f"<td>{c}" for c in r) + "</tr>" for r in rows)
    return f"<div class=scroll><table class='{kind}'><thead><tr>{''.join(f'<th>{h}' for h in head)}</tr></thead><tbody>{cells}</tbody></table></div>"


def focus(machine, name, j, online, shared=None):
    """One job in depth: results, past runs and its log. Shared holds what another machine knows of the project."""
    e, key, shared = html.escape, key_of(machine, name), shared or {}
    live = online and j["running"]
    state = status(j, online)[1]
    facts = [f"{e(machine)} · {state}", e(j["progress"])]
    if live:
        facts.append(f"running for {span(j['seconds'])}")
        if j.get("eta") is not None:
            facts.append(f"finishes {finish(j)}")
    head = (f"<div class='card strip'><b>{e(name)}</b><span class=sub>{' · '.join(f for f in facts if f)}</span>"
            "<a class=btn href='#top'>Back</a></div>")
    cards, steps = [], grid(j, online)
    if j.get("crash"):
        head += f"<div class='card strip error'><b>Error</b><span>{e(j['crash'])}</span></div>"
    if steps:
        cards.append(card("Progress by step", steps))
    if j.get("curves"):
        cards.append(card("Training curves", curves(j)))
    if j.get("metrics"):
        cards.append(card("Latest values", table(("name", "value"), [(e(k), f"{v:g}") for k, v in j["metrics"].items()])))
    result = j.get("result") or shared.get("result")
    if result:
        cards.append(card(f"Latest result: {result['run']}", f"<pre>{e(result['text'])}</pre>"))
    runs = j.get("runs") or shared.get("runs")
    if runs:
        cards.append(card("Past runs", table(("run", "updated", "result"), [
            (e(r["name"]), time.strftime("%d/%m %H:%M", time.localtime(r["time"])), e(r["note"]) or "—") for r in runs], "grid runs")))
    source = (f"<p class=sub>{e(j['log'])}, written {span(j['log_age'])} ago</p>" if j["log"]
              else f"<p class=sub>{e(j['error'])}</p>")
    cards.append(card("Latest log", source + (f"<pre>{e(chr(10).join(j['tail']))}</pre>" if j["tail"] else "")))
    return f"<div class=focus data-job={key} hidden>{head}<div class=detail>{''.join(cards)}</div></div>"


def past(entry):
    e = html.escape
    when = time.strftime("%d/%m %H:%M", time.localtime(entry["end"]))
    return (f"<tr data-m='{e(entry['machine'])}'><td><b>{e(entry['project'])}</b></td><td>{e(entry['machine'])}</td>"
            f"<td>{when}</td><td>{span(entry['seconds'])}</td><td>{e(entry['result'])}</td></tr>")


def spark(values, label):
    """Area line of the last 30 minutes; each point has a tooltip."""
    values = [v for v in values if v is not None]
    if len(values) < 2:
        return "<svg class=spark></svg>"
    step = 300 / (len(values) - 1)
    pts = [(i * step, 66 - v * .62) for i, v in enumerate(values)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    hits = "".join(f"<rect x='{x - step / 2:.1f}' width='{step:.1f}' height=70 fill=transparent data-tip='{label} {v:.0f}%' />"
                   for (x, _), v in zip(pts, values))
    return (f"<svg class=spark viewBox='0 0 300 70' preserveAspectRatio=none role=img aria-label='{label}, last 30 minutes'>"
            f"<polygon points='0,70 {line} 300,70' fill='var(--s1)' opacity=.12 />"
            f"<polyline points='{line}' fill=none stroke='var(--s1)' stroke-width=2 vector-effect=non-scaling-stroke />{hits}</svg>")


def rings(m):
    """Concentric arcs for CPU, RAM and GPU, with the numbers beside them."""
    arcs, items = [], []
    for i, (label, key) in enumerate(zip(SERIES, ("cpu", "ram", "gpu"))):
        text = m.get(key)
        if not text:
            continue
        radius, color = 56 - i * 14, f"var(--s{i + 1})"
        circle = f"<circle cx=65 cy=65 r={radius} fill=none stroke-width=8 "
        arcs.append(circle + "stroke='var(--line)' />" + circle + f"stroke='{color}' stroke-linecap=round pathLength=100 "
                    f"stroke-dasharray='{percent(text):.1f} 100' transform='rotate(-90 65 65)' data-tip='{label} {html.escape(text)}' />")
        items.append(f"<li><i style='background:{color}'></i><span>{label} <b>{html.escape(text)}</b></span></li>")
    return f"<div class=rings><svg viewBox='0 0 130 130' role=img aria-label='machine usage'>{''.join(arcs)}</svg><ul>{''.join(items)}</ul></div>"


def bar(progress):
    m = re.fullmatch(r"(\d+)/(\d+)", progress)
    if not m or not int(m[2]):
        return html.escape(progress) or "<small>—</small>"
    done = min(100, 100 * int(m[1]) / int(m[2]))
    return f"<span class=bar><i style='width:{done:.0f}%'></i></span>{html.escape(progress)}"


def donut(progress):
    step = steps_of(progress)
    done = min(100, 100 * step[0] / step[1]) if step else 0
    text = f"{done:.0f}%" if step else "—"
    circle = "<circle cx=65 cy=65 r=56 fill=none stroke-width=12 "
    return (f"<svg viewBox='0 0 130 130' role=img aria-label='progress {text}'>{circle}stroke='var(--line)' />"
            + (f"{circle}stroke='var(--s1)' pathLength=100 stroke-dasharray='{done:.1f} 100' transform='rotate(-90 65 65)' />" if done else "")
            + f"<text x=65 y=73 text-anchor=middle>{text}</text></svg>")


def bars(j):
    """Average time of each step of a one-file-per-step job."""
    means = [(name, sum(v) / len(v) / 60) for name, v in durations(j.get("steps")).items()][-12:]
    if not means:
        return ""
    marks = ticks(0, max(m for _, m in means))
    cols = "".join(f"<div class=col data-tip='{html.escape(n)}: {m:.1f} min'><i style='height:{100 * m / marks[-1]:.0f}%'>"
                   f"<b>{m:.1f}</b></i></div>" for n, m in means)
    names = [(100 * (i + .5) / len(means), n) for i, (n, _) in enumerate(means)]
    return f"<figure class=chart>{frame('average minutes', marks, f'<div class=cols>{cols}</div>', names)}</figure>"


def panels(machine, name, j, online):
    """The two middle cards for one job: where it stands, and its chart."""
    key = key_of(machine, name)
    title, body = chart_of(j)
    look, state = status(j, online)
    over = (f"<div class=panel data-sel={key} hidden><header class=split><span class=who>Job overview<span class='pill {look}'>{state}</span>"
            f"<span class=pill>{html.escape(machine)}</span></span><a class=btn href='#{key}'>Details</a></header>"
            f"<div class=pad>{summary(machine, name, j, online)}</div></div>")
    return over, f"<div class=panel data-sel={key} hidden><header>{html.escape(title)}</header><div class=pad>{body}</div></div>"


def status(j, online):
    """Pill style and word for a job."""
    if not online:
        return "off", "offline"
    if j.get("crash"):
        return "off", "⚠ error" if j["running"] else "✕ crashed"
    return ("run", "running") if j["running"] else ("", "not running")


def row(machine, name, j, online, waiting=False):
    e = html.escape
    if not online:
        pill, ran = "<span class='pill off'>✕ offline</span>", "<small>was running when last seen</small>" if j["running"] else "—"
    elif j["running"]:
        look, word = status(j, online)
        pill = f"<span class='pill {look}'>{'● ' if look == 'run' else ''}{word}</span>"
        ran = finish(j) if j.get("eta") is not None else "<small>not known yet</small>"
    else:
        look, word = status(j, online)
        pill, ran = f"<span class='pill {look}'>{word}</span>", "—"
    log = f"<small>{span(j['log_age'])} ago</small>" if j["log"] else f"<small>{e(j['error'])}</small>"
    if online and j["running"] and not waiting and j["log"] and j["log_age"] > 1800:
        log = f"<span class='pill off'>⚠ quiet {span(j['log_age'])}</span>"
    return f"<tr class=go data-m='{e(machine)}' data-pick={key_of(machine, name)}><td><button class=name>{e(name)}</button></td><td>{e(machine)}</td><td>{pill}</td><td>{bar(j['progress'])}</td><td>{ran}</td><td>{log}</td></tr>"


def render(state, now, history=()):
    e, links, cards, rows, details, live = html.escape, [], [], [], [], 0
    shared = {}  # results live on one machine; the same project on another shows them too
    for m in state.values():
        for job, j in m.get("jobs", {}).items():
            if j.get("runs"):
                shared[job] = j
    # a silent job is only waiting when the same project is busy writing on another machine
    busy = {job for m in state.values() if m.get("online") for job, j in m.get("jobs", {}).items()
            if j["running"] and j["log"] and j["log_age"] <= 1800}
    for name, m in state.items():
        online = m.get("online", False)
        links.append(f"<a href='#{e(name)}'><span class='dot{'' if online else ' off'}'></span>{e(name)}</a>")
        down = "" if online else " down"
        if "seen" not in m:
            cards.append(f"<div class='card down' data-m='{e(name)}'><header>{e(name)}<span class='pill off'>✕ offline</span></header>"
                         "<div class=pad>never seen</div></div>")
            continue
        status = "<span class='pill run'>● online</span>" if online else "<span class='pill off'>✕ offline</span>"
        index, label = (2, "GPU") if m.get("gpu") else (0, "CPU")
        note = "" if online else f"<small>last seen {span(now - m['seen'])} ago</small>"
        cards.append(f"<div class='card{down}' data-m='{e(name)}'><header>{e(name)}{status}</header><div class=pad>"
                     f"{rings(m)}{spark([h[index] for h in m.get('history', [])], label)}"
                     f"<div class=cap><span>30m ago</span><span>{label} 0–100%</span><span>now</span></div>{note}</div></div>")
        for job, j in m["jobs"].items():
            if not (j["running"] or j["log"] or j["progress"] or j.get("crash")):  # a stray script once ran there: nothing to show
                continue
            live += bool(j["running"] and online)
            rank = (not (j["running"] and online), not steps_of(j["progress"]), job, name)  # the first row is shown first
            rows.append((rank, row(name, job, j, online, job in busy), *panels(name, job, j, online)))
            details.append(focus(name, job, j, online, shared.get(job)))
    rows.sort()
    body = "".join(r[1] for r in rows) or "<tr><td colspan=6>No jobs seen yet; start training and it appears here</td></tr>"
    overs, charts = "".join(r[2] for r in rows), "".join(r[3] for r in rows)
    title = f"{live} job{'s' if live > 1 else ''} training" if live else "No jobs running"
    return ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>train-monitor</title>{THEME_SCRIPT}<style>{CSS}</style><div class=loader role=status>Loading</div><div class=shell>"
            f"<nav>{LOGO}<a href='#top'>Overview</a><a href='#jobs'>All jobs</a><a href='#history'>History</a><h4>Machines</h4>{''.join(links)}</nav>"
            f"<main id=top><div class=top><h1>{title}</h1><p class=sub>Updated {time.strftime('%H:%M:%S', time.localtime(now))}</p>{THEME_BUTTON}</div>"
            f"<div class=stats>{''.join(cards)}</div>"
            f"<div class=mid><div class=card>{overs}</div><div class=card>{charts}</div></div>"
            "<div class=low><div class=card id=jobs><header>All jobs</header><div class=scroll><table><thead><tr><th>Project<th>Machine<th>Status"
            f"<th>Progress<th>Finishes<th>Last log</tr></thead><tbody>{body}</tbody></table></div></div>"
            "</div>"
            "<div class=card id=history hidden><header>Job history</header><div class=scroll><table><thead><tr><th>Project<th>Machine"
            "<th>Ended<th>Took<th>Result</tr></thead><tbody>"
            f"{''.join(past(h) for h in reversed(history)) or '<tr><td colspan=5>No job has finished since history started</td></tr>'}"
            "</tbody></table></div></div>"
            f"{''.join(details)}</main></div><script>{SCRIPT}</script>")


def poll(config, path):
    while True:
        for name, url in config["machines"].items():
            try:
                old, new, now = STATE.get(name, {}), fetch(url), time.time()
                merged = merge(old, new, now)
                if new is not None:
                    estimate(old, merged, now)
                    HISTORY.extend(ended(name, old, merged, now))
                    del HISTORY[:-50]
                STATE[name] = merged
            except Exception as e:  # a malformed answer must not end polling and leave old data looking live
                print("poll failed:", name, e, flush=True)
                STATE[name] = merge(STATE.get(name, {}), None, time.time())
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(machines=STATE, history=HISTORY)), encoding="utf-8")
            tmp.replace(path)
        except OSError as e:
            print("state not saved:", e, flush=True)
        time.sleep(15)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in FONTS:
            body = (Path(__file__).parent / self.path.lstrip("/")).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "font/woff2")
            self.send_header("Cache-Control", "max-age=31536000")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(render(dict(STATE), time.time(), list(HISTORY)).encode())

    def log_message(self, *args):
        pass


def check():
    job = dict(running=True, seconds=60, progress="", log="run.log", log_age=5, error="", tail=["<x>"])
    a = merge({}, dict(cpu="1%", ram="1/2 GB", gpu=None, jobs={"p": job}), 100)
    b = merge(a, dict(cpu="1%", ram="1/2 GB", gpu=None, jobs={}), 130)
    assert b["jobs"]["p"]["running"] is False and b["seen"] == 130
    c = merge(a, None, 200)
    assert c["online"] is False and c["seen"] == 100 and c["jobs"]["p"]["running"]
    page = render({"m": c, "n": merge({}, None, 1)}, 700)
    assert "width:40%" in bar("2/5") and percent("8.1/31 GB") < 27 and len(a["history"]) == 1 and len(b["history"]) == 2
    run = lambda done, on=True: dict(jobs={"t": {**job, "running": on, "progress": f"{done}/10"}})
    first, later = run(2), run(4)
    third, stalled = run(6), run(6)
    estimate({}, first, 0)
    estimate(first, later, 60)
    estimate(later, third, 120)
    estimate(third, stalled, 150)
    assert "eta" not in later["jobs"]["t"] and third["jobs"]["t"]["eta"] == 120 and stalled["jobs"]["t"]["eta"] == 90
    assert ended("m", later, run(10, False), 70)[0]["result"] == "complete"
    assert ended("m", later, run(5, False), 70)[0]["result"].startswith("stopped early")
    assert ended("m", later, run(5), 70) == []
    over = merge(later, dict(cpu="1%", ram="1/2 GB", gpu=None, jobs={"t": {**job, "running": False, "progress": "10"}}), 70)
    assert over["jobs"]["t"]["progress"] == "10/10" and ended("m", later, over, 70)[0]["result"] == "complete"
    stale = run(10, False)
    stale["jobs"]["t"]["log_age"] = 86400
    assert ended("m", later, stale, 70)[0]["result"].startswith("stopped early")
    assert trend([], "") == ""
    assert key_of("m", "p") in row("m", "p", job, True) and key_of("m", "p") in focus("m", "p", job, True)
    assert "offline" in page and "&lt;x&gt;" in page and "<x>" not in page and "10m" in page
    def resumed(now):  # 2 of 4 files are older than this 10 s run, 1 is its own
        j = dict(job, progress="3/4", seconds=10, log_age=2, steps=[["a_s0", 0], ["b_s0", 1], ["a_s1", 95]])
        guess(seen[-1] if seen else {}, j, 3, 4, now)
        seen.append(j)
        return j.get("eta")
    seen = []
    assert resumed(0) == 10 and resumed(4) == 6 and resumed(11) is None
    one = dict(job, progress="2/30", steps=[["scores_a_s0", 0], ["scores_b_s0", 60]])
    assert "seed 1" not in grid(one) and "▶ running" not in grid(one)
    steps = dict(job, progress="3/4", steps=[["scores_a_s0", 0], ["scores_b_s0", 60], ["scores_a_s1", 180]])
    table = grid(steps)
    assert "<th>seed 1" in table and "2m" in table and "▶ running" in table and "▶ running" not in grid(steps, False) and grid(job) == ""
    assert ticks(12, 34) == [10, 20, 30, 40] and ticks(0, 10.8) == [0, 5, 10, 15] and ticks(3, 3)[0] <= 3 < ticks(3, 3)[-1]
    assert ">40%<" in donut("2/5") and ">—<" in donut("")
    assert "2.0 min" in bars(steps) and bars(job) == "" and "data-sel=" in page and "class=rings" in page and "⚠ quiet" in row("m", "p", dict(job, log_age=3600), True)
    uneven = dict(job, log_age=5, steps=[["scores_a_s0", 0], ["scores_b_s0", 60], ["scores_a_s1", 360]])
    assert by_step(uneven, 6) == 300 * 1 + 60 * 2 - 5 and by_step(dict(uneven, steps=uneven["steps"][:2]), 6) is None
    deep = focus("m", "p", dict(job, metrics={"r": 1.5}), True, dict(result=dict(run="e1", text="<PASS>"), runs=[dict(name="e1", time=0, note="ok")]))
    assert "Latest result: e1" in deep and "&lt;PASS&gt;" in deep and "Past runs" in deep and ">1.5<" in deep
    assert "data-tip='iteration 50: 2'" in trend([1, 2, 3], "r", [0, 100]) and all((Path(__file__).parent / f.lstrip("/")).is_file() for f in FONTS)
    bad = dict(job, running=False, seconds=None, crash="ValueError: <x>")
    assert "✕ crashed" in row("m", "p", bad, True) and "ValueError: &lt;x&gt;" in focus("m", "p", bad, True)
    assert ended("m", later, dict(jobs={"t": {**bad, "progress": "4/10"}}), 70)[0]["result"] == "crashed"
    machines = {n: dict(online=True, seen=0, cpu="1%", ram="1/2 GB", jobs={"p": dict(job, log_age=age)})
                for n, age in (("a", 3600), ("b", 60))}
    assert "⚠ quiet" not in render(machines, 0) and "⚠ quiet" in render({"a": machines["a"]}, 0)
    old = dict(jobs={"t": {**bad, "progress": "4/10", "crash_age": 3600}})
    assert ended("m", later, old, 70)[0]["result"] != "crashed"
    runs = [dict(name="a", it=40, crash="ValueError")]
    def seen_as(seconds, **kw):
        return dict(jobs={"t": {**job, "log": "runs/a/train.jsonl", "progress": "40/100", "seconds": seconds, "runs": runs, **kw}})
    old_run, starting = seen_as(14400), seen_as(10, log_age=30, progress="40/5000")  # still shows the old log
    assert [(e["result"], e["seconds"]) for e in ended("m", old_run, starting, 70)] == [("crashed", 14400)]
    runs[0].update(it=99, crash="")
    assert ended("m", old_run, starting, 70)[0]["result"] == "complete"
    assert ended("m", old_run, seen_as(14415, log="runs/b/train.jsonl"), 70) == []  # two runs side by side
    assert ended("m", starting, seen_as(5), 70) == []  # died before writing anything: not the old run again
    helper = seen_as(55, log_age=200)
    assert ended("m", helper, seen_as(None, running=False, crash="E", crash_age=200), 70) == []
    quiet = seen_as(14500, log="", log_age=None, progress="")
    assert ended("m", old_run, quiet, 70) == [] and ended("m", quiet, starting, 70)[0]["result"] == "complete"
    print("ok")


def main():
    if sys.argv[1] == "--check":
        return check()
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    path = Path(config.get("state", "state.json"))
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            machines = saved.get("machines", saved)  # the first version saved the machines alone
            STATE.update({k: v for k, v in machines.items() if k in config["machines"]})
            HISTORY.extend(saved.get("history", []))
        except (ValueError, AttributeError) as e:  # a damaged file must not stop the dashboard
            print("state not loaded:", e, flush=True)
    threading.Thread(target=poll, args=(config, path), daemon=True).start()
    ThreadingHTTPServer((config["host"], config.get("port", 8080)), Handler).serve_forever()


if __name__ == "__main__":
    main()
