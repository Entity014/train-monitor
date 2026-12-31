# train-monitor

One web page showing the training jobs on several machines. Python standard library only.

- `agent.py config.json` runs on every machine that trains and serves its status.
- `dashboard.py config/dashboard.json` polls the agents and serves the page.

Copy a file from `config/` without the `.example` part and fill in your addresses and folders.
Both servers have no login: bind them to a private network only (Tailscale or a LAN).
Self-check: `python3 agent.py --check` and `python3 dashboard.py --check`.

Font: JetBrains Mono, SIL Open Font License (`fonts/OFL.txt`).
