# spacetraders-agent

An automated player for [SpaceTraders](https://spacetraders.io/), the API-driven space trading game.
Deterministic code flies the ships; an AI agent will later set strategy and review income by writing the
orders that this code carries out.

This first version has:

- **ShipOrders:** one Kubernetes-style YAML object per ship, one file per ship, loaded from a directory
  and hot-reloaded. The same objects will become a custom resource watched by an operator.
- **Survey and mine behavior:** a ship can survey an asteroid, mine it, or both. Surveys go into a shared
  store, so one ship can survey while others mine with the results. A mining ship drops unwanted goods,
  delivers contract goods to the contract's destination, sells everything else at the orders' sell market
  whatever the price, refuels, and repeats.
- **Siphon behavior:** a ship can siphon a gas giant and sell the gas to a refinery, in the same loop.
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

`survey` and `mine` are independent fields: set either one, or both. A ship that siphons gas has a `siphon`
field instead (see [Siphoning gas](#siphoning-gas)).

```yaml
apiVersion: fleet.spacetraders-agent.local/v1alpha1
kind: ShipOrders
metadata:
  name: callsign-1             # ship symbol, lowercased
spec:
  shipSymbol: CALLSIGN-1
  paused: false
  priorityClass: revenue       # contracts | revenue | scouting
  flightMode: CRUISE
  survey:                      # optional; needs a surveyor mount
    waypoint: X1-AB12-B7       # defaults to mine.waypoint; must match it when both are set
    maxActiveSurveys: 10       # rest while this many usable surveys exist for the waypoint
  mine:                        # optional; needs a mining laser
    waypoint: X1-AB12-B7
    sellMarket: X1-AB12-B6     # always used; goods are sold whatever the price
    keep: [IRON_ORE, COPPER_ORE]   # empty list = keep everything
    jettisonOthers: true
    unloadAtCargoFraction: 0.9
    refuelBelowFraction: 0.5
    useSurveys: true           # mine with the best stored survey, whichever ship made it
    minSurveyMatch: 0.5        # share of a survey's deposits that must be wanted goods
    contract:                  # optional
      contractId: <contract id>
      fulfillWhenComplete: true
```

- **Survey only:** the ship goes to `survey.waypoint` and surveys after each cooldown until the store holds
  `maxActiveSurveys` usable surveys there, then rests and checks again every minute.
- **Mine only:** the ship mines with stored surveys for its waypoint when one matches `keep`, and does a
  plain extract otherwise. It never surveys, even with a surveyor mount.
- **Both:** the ship surveys whenever the store is below `maxActiveSurveys`, and mines in between.

Surveys live in the `surveys` table of the state database, not in any one ship. Every row records which
ship made it, how many extractions used it and how many units they yielded, and whether it is still active
or was retired as expired, exhausted or rejected. `spacetraders-agent surveys` lists them (`--all` includes
retired ones, `--waypoint` filters).

With a `contract` block, the miner keeps the contract's goods (they are never jettisoned or sold while the
contract still needs them), delivers them to each good's destination when the hold is full, sells the rest
at `sellMarket`, and fulfills the contract once every delivery is done. Accepting a contract stays your
decision: the miner reads the contract and sells everything until it is accepted.

### Siphoning gas

```yaml
spec:
  shipSymbol: CALLSIGN-4
  siphon:                      # needs a gas siphon mount and a gas processor module
    waypoint: X1-AB12-C40      # a gas giant
    sellMarket: X1-AB12-F50    # the refinery: a market that imports HYDROCARBON
    keep: [HYDROCARBON]        # drop the gases the refinery does not buy
```

The ship flies to the gas giant, siphons after each cooldown until the hold is full, sells at `sellMarket`
whatever the price, refuels, and goes back. `siphon` also takes `jettisonOthers`, `unloadAtCargoFraction`,
`refuelBelowFraction` and `contract`, which work as they do for `mine`.

- **What a refinery is:** the game has no refinery waypoint type. Its docs use the word for a place that turns
  hydrocarbon into fuel, which in the API is a market with `HYDROCARBON` in its imports and usually `FUEL` in
  its exports. An exchange market that lists `HYDROCARBON` works too, though imports usually pay more.
- **Set `keep`:** a gas giant can also give `LIQUID_HYDROGEN` and `LIQUID_NITROGEN`. With an empty `keep` they
  take up room in the hold, and whatever `sellMarket` does not buy is dropped there.
- **One job per ship:** `siphon` cannot be combined with `survey` or `mine`. Surveys only apply to mining.
- **Not covered:** refining on board with a refinery module (the API's `refine` action).

To find a gas giant and the refineries in a system (`SYS`, for example `X1-AB12`):

```bash
TOKEN=$(cat ~/.config/spacetraders-agent/token); API=https://api.spacetraders.io/v2; SYS=X1-AB12
get() { sleep 0.6; curl -s "$API/systems/$SYS/waypoints$1" -H "Authorization: Bearer $TOKEN"; }

get '?type=GAS_GIANT' | jq -r '.data[].symbol'

for PAGE in 1 2 3; do get "?traits=MARKETPLACE&limit=20&page=$PAGE" | jq -r '.data[].symbol'; done |
while read -r WP; do
  get "/$WP/market" | jq -r '.data | select(any(.imports[], .exchange[]; .symbol == "HYDROCARBON"))
    | "\(.symbol) buys HYDROCARBON, exports \([.exports[].symbol] | join(", "))"'
done
```

A `SHIP_SIPHON_DRONE` from a shipyard should come with both parts; check `mounts` and `modules` on the ship.

## Logs

Each API call gets one info line when it finishes, ending with the timeout it was given. A call that has not
started 120 seconds after it was allowed to run is dropped and the ship decides again from fresh facts.

```text
CALLSIGN-2 survey at X1-AB12-B7: 2 found [MODERATE IRON_ORE 3, QUARTZ_SAND 1 | SMALL COPPER_ORE 2], 6 on hand; cooldown 70s (timeout 120s)
CALLSIGN-3 extract_survey at X1-AB12-B7: IRON_ORE 9 with survey 4f2a91c0, hold 18/30; cooldown 70s (timeout 190s)
CALLSIGN-4 siphon at X1-AB12-C40: HYDROCARBON 8, hold 24/40; cooldown 70s (timeout 190s)
CALLSIGN-3 navigate to X1-AB12-B6 CRUISE: arrives in 41s, fuel 352/400 (timeout 120s)
CALLSIGN-3 sell IRON_ORE 27 @ 45 = 1215 cr, profit 1053 (fuel cost 162); credits 176400 (timeout 120s)
CALLSIGN-3 refuel 2 fuel @ 72 = 144 cr, tank 400/400 (timeout 120s)
CALLSIGN-3 cycle 4: sold 27 units for 1215 cr, fuel 144 cr, profit 1071 cr
```

Profit on a sale is the sale price minus a fuel cost: the fuel bought on the ship's previous trip, divided
by the units it sold on that trip. The first trip after a start shows `profit ?` because there is no
earlier trip to go by. The cycle line shows the real fuel cost of the trip that just ended.

The `apiVersion` group is a placeholder; change `API_GROUP` in `src/spacetraders_agent/orders/models.py`
before creating the CRD. Unknown fields are rejected, as a CRD schema would. A file that stops validating is
logged and the ship keeps its last valid orders.

See [`examples/orders/`](examples/orders/) for ready-to-edit files: survey and mine, survey only, mine
only, and siphon.

## Running on Fedora in WSL

```bash
git clone git@github.com:dwinchell/spacetraders-agent.git ~/spacetraders-agent
cd ~/spacetraders-agent
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

# SpaceTraders token: never in the repo or a manifest
mkdir -p ~/.config/spacetraders-agent
install -m 600 /dev/null ~/.config/spacetraders-agent/token
$EDITOR ~/.config/spacetraders-agent/token

# Orders: one file per ship
mkdir -p orders
cp examples/orders/ship-1.yaml orders/
$EDITOR orders/ship-1.yaml
.venv/bin/spacetraders-agent validate --orders orders

.venv/bin/spacetraders-agent --plain-logs run --orders orders
.venv/bin/spacetraders-agent status          # last recorded phase per ship
.venv/bin/spacetraders-agent surveys         # stored surveys and what they yielded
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

The scheduler, limiter, queue, orders loader, survey store and the survey, mine and siphon decisions are
tested without network access.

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
  behaviors/miner.py   survey, mine and siphon decisions and runtime
  surveys.py           shared survey store (SQLite)
  state/store.py       SQLite: status, events, metadata
  fleet.py             one behavior per ShipOrders
  main.py              CLI
```

## Co-developed with Claude

This project is co-developed with Claude, Anthropic's AI model. Commits Claude helped write carry a
`Co-Authored-By: Claude` trailer, and pull requests note Claude's involvement.
