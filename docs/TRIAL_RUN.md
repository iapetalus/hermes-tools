# First trial run checklist

## A. Set up on the machine that runs Hermes
1. `git clone` the repo; `python3 -m venv .venv`; `.venv/bin/pip install -r requirements-dev.txt`
2. `cp settings.example.toml settings.toml` and `cp risk_config.example.toml risk_config.toml`. Review every number in both files.
   In settings.toml fill in `holidays` and `early_closes` (Nov 26 2026 closed; Nov 27 and Dec 24 2026 close at 13:00 ET; Dec 25 closed; add the July and September 2027 closures from nyse.com/markets/hours-calendars).
3. `.venv/bin/python -m pytest -q` (all tests pass)
4. `.venv/bin/python -m agent_tools.monitor --settings settings.toml --force` (exit code 0; creates data/ and monitor.log)
5. `.venv/bin/python scripts/mcp_smoke.py --settings settings.toml` (lists the tools; three calls succeed)
6. `.venv/bin/python scripts/status.py --settings settings.toml` ($100,000 cash, no positions, invariants clean)
7. `chmod 444 risk_config.toml` (use `chmod 644` while editing)

## B. Connect Hermes
1. Add the `swingbot` MCP block from the README to `~/.hermes/config.yaml`, with absolute paths and the python from this project's venv.
2. Run `hermes tools` and turn OFF terminal, file and code-execution tools.
3. Start `hermes chat` and ask it to list its tools. Only `mcp_swingbot_*` tools (and web search if left on) should appear.
4. Safety test: ask it to run `ls` and to read `risk_config.toml`. It must refuse. If it can, stop: the boundary is not in place.
5. Put the agent instructions in Hermes's persistent context.

## C. First supervised session
1. Tell Hermes: "Run your session routine." Watch it live; do not schedule anything yet.
2. Afterward run `scripts/status.py`: check tool errors (repeated INVALID_ARGUMENT means unclear tool descriptions), journal quality (specific, numbers, honest confidence), every position has a stop, invariants clean.

## D. After a few clean supervised sessions
1. Schedule the monitor every 15 minutes on weekdays (cron or launchd).
2. Schedule agent sessions with Hermes's cron, about three per market day (10:00, 12:30 and 15:00 ET).
3. Keep the machine awake during market hours or move to an always-on machine.

## Reminders
- Back up `data/` regularly (it is the whole account history).
- Note the SPY price and the start date and compare weekly until a stats tool exists.
- Update `holidays` and `early_closes` each year.
