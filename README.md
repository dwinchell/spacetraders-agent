# spacetraders-agent

An automated player for [SpaceTraders](https://spacetraders.io/), the API-driven space trading game.
Deterministic code flies the ships; an AI agent will later set strategy and review income by writing the
orders that this code carries out.

This first version has:

- **ShipOrders:** one Kubernetes-style YAML object per ship, one file per ship, loaded from a directory
  and hot-reloaded. The same objects will become a custom resource watched by an operator.
- **Miner behavior:** mines an asteroid, drops unwanted goods, delivers contract goods to the contract's
  destination, sells everything else at the orders' sell market whatever the price, refuels, and repeats.
- **Scheduler:** the only code that calls the API. A delay heap holds tasks until their cooldown or arrival
  time, a priority queue picks the next ready task, and a rate limiter keeps the account at 2 requests per
  second with the 30-request burst held back for urgent work.

## How it fits together

```text
orders/*.yaml --> FileOrdersSource --> Fleet supervisor --> one Miner coroutine per ship
                                                                  | submit(Task), await result
                                                                  v
                       SpaceTraders API <-- rate limiter <-- ready queue <-- delay queue
                                                                  |
                                                         SQLite: status, events
```

- Each ship has at most one task queued or in flight; a miner awaits the result before deciding again.
- The miner keeps the ship's state from API responses (nav, cargo, fuel, cooldown), so it rarely spends a
  request just to look.
- `decide()` in `behaviors/miner.py` is a pure function of the ship's facts and its orders. A restart, a
  crash or an orders change is just a resync followed by `decide()`.
- Waits use durations the server reports, measured on a monotonic clock, because the WSL clock can drift
  after Windows sleeps.

## ShipOrders

```yaml
apiVersion: fleet.spacetraders-agent.local/v1alpha1
kind: ShipOrders
metadata:
  name: agent-1                # ship symbol, lowercased
spec:
  shipSymbol: AGENT-1
  paused: false
  priorityClass: revenue       # contracts | revenue | scouting
  behavior: miner
  miner:
    extractWaypoint: X1-AB12-B7
    sellMarket: X1-AB12-B6     # always used; goods are sold whatever the price
    keep: [IRON_ORE, COPPER_ORE]   # empty list = keep everything
    jettisonOthers: true
    unloadAtCargoFraction: 0.9
    flightMode: CRUISE
    refuelBelowFraction: 0.5
    survey:
      mode: auto               # auto = survey if the ship has a surveyor, off = never
      minWantedFraction: 0.5
    contract:                  # optional
      contractId: <contract id>
      fulfillWhenComplete: true
```

With a `contract` block, the miner keeps the contract's goods (they are never jettisoned or sold while the
contract still needs them), delivers them to each good's destination when the hold is full, sells the rest
at `sellMarket`, and fulfills the contract once every delivery is done. Accepting a contract stays your
decision: the miner reads the contract and sells everything until it is accepted.

The `apiVersion` group is a placeholder; change `API_GROUP` in `src/spacetraders_agent/orders/models.py`
before creating the CRD. Unknown fields are rejected, as a CRD schema would. A file that stops validating is
logged and the ship keeps its last valid orders.

See [`examples/orders/`](examples/orders/) for a ready-to-edit file.

## Running on Fedora in WSL

```bash
git clone git@github.com:dwinchell/spacetraders-agent.git ~/spacetraders-agent
cd ~/spacetraders-agent
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

# Agent token: never in the repo or a manifest
mkdir -p ~/.config/spacetraders-agent
install -m 600 /dev/null ~/.config/spacetraders-agent/token
$EDITOR ~/.config/spacetraders-agent/token

# Orders: one file per ship
mkdir -p orders
cp examples/orders/agent-1.yaml orders/
$EDITOR orders/agent-1.yaml
.venv/bin/spacetraders-agent validate --orders orders

.venv/bin/spacetraders-agent --plain-logs run --orders orders
.venv/bin/spacetraders-agent status          # last recorded phase per ship
```

### As a systemd user service

WSL runs systemd when `/etc/wsl.conf` contains:

```ini
[boot]
systemd=true
```

Then:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/spacetraders-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now spacetraders-agent
journalctl --user -u spacetraders-agent -f
```

Check that WSL keeps the distro running with no terminal open, and that Windows power settings do not put
the machine to sleep while the bot should be playing. If it does sleep, ships simply idle and resync on the
next start.

## Tests

```bash
.venv/bin/pytest
```

The scheduler, limiter, queue, orders loader and the miner's decisions are tested without network access.

## Layout

```text
src/spacetraders_agent/
  api/client.py        thin httpx transport
  api/endpoints.py     game actions as scheduler tasks
  api/errors.py        game error codes as typed exceptions
  api/models.py        pydantic models for the responses we read
  sched/limiter.py     steady bucket + burst pool, 429/502 feedback
  sched/queue.py       delay heap + priority ready list with aging
  sched/scheduler.py   dispatch loop
  orders/models.py     ShipOrders schema (source of truth for the CRD)
  orders/source.py     FileOrdersSource; K8sOrdersSource later
  behaviors/miner.py   miner decisions and runtime
  surveys.py           shared survey cache
  state/store.py       SQLite: status, events, metadata
  fleet.py             one behavior per ShipOrders
  main.py              CLI
```

## Co-developed with Claude

This project is co-developed with Claude, Anthropic's AI model. Commits Claude helped write carry a
`Co-Authored-By: Claude` trailer, and pull requests note Claude's involvement.
