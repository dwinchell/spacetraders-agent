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
- **Haul behavior:** miners and siphoners can stay on station and transfer their cargo to a hauler, which sells it
  or delivers it for a contract and comes back for more.
- **Merchant behavior:** a ship can buy goods at one market and sell them at the next, around a looping route,
  within limits on margin, buy price and sell price.
- **Park behavior:** a ship can fly to a waypoint and stay there, to keep a market's or shipyard's prices in view
  or to wait for its next orders.
- **Shared price cache:** every ship at a market records its prices, and merchants use them to decide what to
  buy. Ship prices at shipyards are kept the same way.
- **Scheduler:** the only code that calls the API. A delay heap holds tasks until their cooldown or arrival
  time, a priority queue picks the next ready task, and a rate limiter keeps the account at 2 requests per
  second with the 30-request burst held back for urgent work.

## How it fits together

```text
orders/*.yaml --> FileOrdersSource --> Fleet supervisor --> one behavior per ship
                                                                  | submit(Task), await result
                                                                  v
                       SpaceTraders API <-- rate limiter <-- ready queue <-- delay queue
                                                                  |
                                                         SQLite: status, events, surveys, prices
```

- Each ship has at most one task queued or in flight; a behavior awaits the result before deciding again.
- A behavior keeps the ship's state from API responses (nav, cargo, fuel, cooldown), so it rarely spends a
  request just to look.
- `decide()` in each of `behaviors/miner.py`, `hauler.py`, `merchant.py` and `parked.py` is a pure function of the
  ship's facts and its orders. A restart, a crash or an orders change is just a resync followed by `decide()`.
- Waits use durations the server reports, measured on a monotonic clock, because the WSL clock can drift
  after Windows sleeps.

## ShipOrders

`survey` and `mine` are independent fields: set either one, or both. A ship that siphons gas has a `siphon`
field instead (see [Siphoning gas](#siphoning-gas)), a hauler has a `haul` field (see
[Hauling](#hauling)), a merchant has a `trade` field (see
[Trading between markets](#trading-between-markets)), and a ship that should go somewhere and stay there has a
`park` field (see [Parking a ship](#parking-a-ship)).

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

### Hauling

A miner or siphoner can stay where it is and hand its cargo to another ship. Set `transferToHauler: true` in its
`mine` or `siphon` part, in place of `sellMarket`:

```yaml
spec:
  shipSymbol: CALLSIGN-3
  mine:
    waypoint: X1-AB12-B7
    transferToHauler: true     # stay here and load any hauler that comes
    keep: [IRON_ORE, COPPER_ORE]
```

and give the hauler, which can be any ship with a cargo hold, the same waypoint:

```yaml
spec:
  shipSymbol: CALLSIGN-5
  haul:
    waypoint: X1-AB12-B7       # the asteroid or gas giant to load at
    sellMarket: X1-AB12-B6     # sold here whatever the price; required
    goods: []                  # what to take; empty = everything offered
    unloadAtCargoFraction: 0.9 # leave once the hold is this full
    maxWaitMinutes: 30         # or leave with less after this long; default: wait until full
    refuelBelowFraction: 0.5
    contract:                  # optional; works as it does for mine
      contractId: <contract id>
      fulfillWhenComplete: true
```

- **Who loads whom:** ships find each other by waypoint, not by name. Any number of miners and haulers can share
  one, and adding a ship changes no other ship's orders. When two haulers are there, the one with less room left is
  filled first. `spacetraders-agent validate` prints a note when nobody would meet.
- **The miner or siphoner:** it transfers what it has as soon as a hauler is there, and gathers between transfers.
  With no hauler there it goes on until its hold reaches `unloadAtCargoFraction`, then rests without using requests.
  A miner that also has `survey` orders keeps surveying meanwhile. It never flies to a market, so
  `refuelBelowFraction` has no effect.
- **When the hauler leaves:** at `unloadAtCargoFraction`, or as soon as it holds everything its contract still
  needs, or after `maxWaitMinutes` with whatever is aboard. An empty hauler always waits. A restart starts the wait
  again. It never leaves in the middle of a transfer.
- **At the other end:** it delivers contract goods first, sells the rest at `sellMarket`, refuels there, and goes
  back. A contract belongs in the hauler's orders; `transferToHauler` with `contract` is rejected.
- **Goods the market does not buy** are dropped there, as with `mine`. To avoid carrying them, set `keep` on the
  miners. To sell them somewhere else, send a second hauler with its own `goods` and `sellMarket`. If no hauler takes
  a good that a miner keeps, it fills the miner's hold and the miner stops.
- **Restart with cargo aboard:** a hauler at the pickup waypoint tops up its hold; anywhere else it sells or
  delivers what it has first.
- **If the game refuses a transfer**, both ships read their real state again, and the miner goes on mining and
  retries after 1 s, 2 s, 4 s and so on, up to a minute.
- **Not covered:** one hauler collecting from several waypoints, and haulers that jump to another system.

The game allows a transfer when both ships are at the same waypoint and both in orbit or both docked. These ships
always transfer in orbit, because mining needs it. Each transfer moves one good and is one request.

### Trading between markets

```yaml
spec:
  shipSymbol: CALLSIGN-5
  trade:                       # needs a cargo hold
    route: [X1-AB12-D41, X1-AB12-F50, X1-AB12-A1]   # two or more markets, then back to the first
    goods: [IRON, CLOTHING]    # empty = everything a stop exports and the next one imports
    maxSpend: 20000            # required; most credits this ship may have tied up in unsold goods
    minMargin: "15%"           # of the buy price; or whole credits per unit, such as 25. Default 1
    maxBuyPrice: 2000          # per unit; default no limit
    minSellPrice: 40           # per unit; default no limit
    goodLimits:                # optional; different limits for one good
      IRON: {maxBuyPrice: 90, minMargin: 10}
    maxPriceAgeMinutes: 30     # older prices count as unknown
    maxLotsPerGood: 2          # carry at most this many of the next stop's trade volumes of one good
    sellAtLoss: false
    refuelBelowFraction: 0.5
```

At every stop the ship reads the market, sells, refuels, buys for the next stop, and flies on.

- **Buying:** a good is bought only if its price is at most `maxBuyPrice`, the next stop is known to pay at
  least `minSellPrice`, and the difference is at least `minMargin`. The best margin per unit goes first. The
  market is read again before each further purchase of the same good, because a purchase raises its price.
- **Spending cap:** `maxSpend` limits what the ship has paid for the goods now in its hold. At the cap it stops
  buying but keeps flying and selling, and each sale frees what those goods cost. It holds across restarts.
  - It is per ship: two merchants with 20000 each can have 40000 tied up together.
  - Fuel does not count, nor does cargo the bot did not buy for trading.
  - It limits money tied up, not money lost. With `sellAtLoss: true`, repeated losses can add up to more.
  - The game takes no maximum price with a purchase, so if a price rises in the moment before one goes
    through, the ship can end slightly over the cap. It then buys nothing until it is back under.
- **Margin:** the next stop's last known sell price minus the price here, per unit. Fuel is not included; the
  lap line in the log shows it. The margin decides what is bought, not what is sold: the price can drop while
  the ship is on its way.
- **Selling:** goods sell at the first stop that pays at least `minSellPrice` and at least what they cost.
  Anything else stays in the hold and is offered again at later stops. If no stop is known to pay enough and
  there is nothing to buy, the ship waits and looks again every minute. To get rid of such cargo, set
  `sellAtLoss: true` or lower `minSellPrice`; the running bot picks the change up.
- **Checking prices first:** if the next stop's prices are unknown or older than `maxPriceAgeMinutes`, the ship
  asks for them, which works when another of your ships is there. If none is, it flies on without buying and
  reads them on arrival. So the first lap may only collect prices. Keep `maxPriceAgeMinutes` above the time a
  lap takes, or the ship never buys; the log warns about this.
- **`maxLotsPerGood`:** a market's trade volume is the most it takes in one sale, and each sale lowers its
  price. Raise this to fill a large hold with one good.
- **Goods:** the default leaves out exchange goods, fuel and antimatter. Name them in `goods` to trade them.
  Other cargo already in the hold is sold too, whether or not it is in `goods`.
- **Not covered:** there is no cap on what all merchants spend together, and two merchants on one route do not
  know about each other's cargo. The route stays in one system and visits each stop once per lap, and goods
  are bought for the next stop only, not for one further on.

### Parking a ship

```yaml
spec:
  shipSymbol: CALLSIGN-7
  park:                        # any ship can do this, including a probe
    waypoint: X1-AB12-A1
    checkPricesMinutes: 5      # default 5; 0 = only once, on arrival
```

The ship flies to `waypoint` and stays until its orders change. On arrival it looks up what the place has:

- **A market:** it reads the prices into the [shared price cache](#shared-prices), again every
  `checkPricesMinutes`. Merchants use them too, so a probe at a stop lets a merchant buy for that stop without
  flying there first. Keep it below the merchants' `maxPriceAgeMinutes`, which is 30 by default.
- **A shipyard:** it reads the price of each ship for sale, on the same schedule. Buying is up to you; see
  [Buying a ship](#buying-a-ship).
- **Neither:** it waits, using no requests. To give a staged ship its job, replace `park` with the new work in its
  orders file; the running bot picks the change up.
- **Not charted yet:** the game hides what the place has until a ship charts it, which this order does not do. The
  ship looks again every `checkPricesMinutes`.

Good to know:

- **Cost:** each check is one request for a market and one for a shipyard, out of 2 per second for the whole
  account. Ten probes at markets, each checking every 5 minutes, use under 2% of that. Set
  `priorityClass: scouting` so that ships that earn go first.
- **Credits:** a parked ship never buys or sells anything. It buys fuel only when its tank is too low for the trip
  and the place it leaves from sells fuel; otherwise it drifts, which is slow. It does not refuel on arrival.
- **Docked or in orbit:** it stays in orbit after a flight, and stays docked if it was already docked there.
- **One system:** the order cannot jump. For a waypoint in another system the ship stays put and `status` says why.
- **One job per ship:** `park` cannot be combined with other work. `paused: true` is different: a paused ship stops
  where it is and reads no prices.

### Buying a ship

The game sells a ship only while one of yours is at the shipyard, so park one there first. Then list the prices it
found, and buy with a request of your own. This spends credits at once:

```bash
.venv/bin/spacetraders-agent shipyards                   # every shipyard seen so far
.venv/bin/spacetraders-agent shipyards --type SHIP_PROBE

TOKEN=$(cat ~/.config/spacetraders-agent/token)
curl -s -X POST https://api.spacetraders.io/v2/my/ships \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"shipType": "SHIP_PROBE", "waypointSymbol": "X1-AB12-A2"}' |
  jq '.error // {ship: .data.ship.symbol, price: .data.transaction.price, credits: .data.agent.credits}'
```

The new ship does nothing until it has an orders file.

### Shared prices

The game shows a market's prices only while one of your ships is there. Every ship that reads a market,
whatever its orders, stores the prices in the state database, so a miner selling at a market keeps a merchant's
prices fresh. Only the latest prices are kept, with their age. A server reset clears them.

```bash
.venv/bin/spacetraders-agent prices                      # everything known
.venv/bin/spacetraders-agent prices --good IRON          # one good at every market
.venv/bin/spacetraders-agent prices --waypoint X1-AB12-A1
```

To see a market's prices without trading there, [park a ship](#parking-a-ship) at it.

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

With a hauler, the miner logs each transfer and the hauler logs the load, the sales and the trip:

```text
CALLSIGN-3 transfer IRON_ORE 14 to CALLSIGN-5, hold 0/15; CALLSIGN-5 58/80 (timeout 120s)
CALLSIGN-5 loaded 74/80 in 612s from CALLSIGN-3, CALLSIGN-4: IRON_ORE 52, COPPER_ORE 22
CALLSIGN-5 sell IRON_ORE 20 @ 45 = 900 cr, profit 861 (fuel cost 39); credits 177300 (timeout 120s)
CALLSIGN-5 cycle 4: sold 54 units for 2560 cr, delivered 20 units, fuel 144 cr, profit 2416 cr
```

Mined goods cost nothing to buy, so the hauler's profit is counted like a miner's: the sale price minus the fuel of
its previous trip, spread over the units it sold and delivered. Contract payments are not included, and nothing is
charged for the time of the ships that stay behind. Those ships show no profit of their own.

A merchant's profit on a sale is the sale price minus what it paid, before fuel:

```text
CALLSIGN-5 check_market X1-AB12-F50 from here: no prices, none of our ships is there (timeout 120s)
CALLSIGN-5 buy IRON 20 @ 40 = 800 cr, expect 80 at X1-AB12-F50 (margin 40); spent 800 of 20000, credits 175600 (timeout 120s)
CALLSIGN-5 sell IRON 20 @ 78 = 1560 cr, profit 760 (paid 800); credits 177160 (timeout 120s)
CALLSIGN-5 lap 2: sold 60 units for 4800 cr, goods 2500 cr, fuel 144 cr, profit 2156 cr
```

A parked ship logs one line for each reading:

```text
CALLSIGN-7 get_market at X1-AB12-A1: 9 goods priced, 3 new or changed (timeout 120s)
CALLSIGN-8 get_shipyard at X1-AB12-A2: SHIP_PROBE 25000, SHIP_MINING_DRONE 41000 (timeout 120s)
```

The `apiVersion` group is a placeholder; change `API_GROUP` in `src/spacetraders_agent/orders/models.py`
before creating the CRD. Unknown fields are rejected, as a CRD schema would. A file that stops validating is
logged and the ship keeps its last valid orders.

See [`examples/orders/`](examples/orders/) for ready-to-edit files: survey and mine, survey only, mine
only, siphon, trade, and three for `park`: at a market, at a shipyard, and staged for later. Two folders hold teams
that work together: [`examples/ore-hauling/`](examples/ore-hauling/) (two miners and a hauler) and
[`examples/gas-hauling/`](examples/gas-hauling/) (a siphoner and a hauler).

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
.venv/bin/spacetraders-agent prices          # last known market prices
.venv/bin/spacetraders-agent shipyards       # last known ship prices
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

The scheduler, limiter, queue, orders loader, survey store, price cache and every behavior's decisions are
tested without network access. Merchants and parked ships also fly in a small simulated game, and
miners, siphoners and haulers fly together in another (`tests/fleet_game.py`), with lost answers and restarts.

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
  behaviors/base.py    ship state and the step loop every behavior shares
  behaviors/miner.py   survey, mine and siphon decisions and runtime
  behaviors/hauler.py  haul decisions and runtime
  behaviors/unload.py  selling, delivering and trip profit, shared by miners and haulers
  behaviors/merchant.py trade decisions and runtime
  behaviors/parked.py  park decisions and runtime
  loading.py           where haulers and the ships that load them meet (in memory)
  surveys.py           shared survey store (SQLite)
  prices.py            shared market price cache (SQLite)
  shipyards.py         shared shipyard price cache (SQLite)
  costs.py             what each ship paid for its cargo (SQLite)
  state/store.py       SQLite: status, events, metadata
  fleet.py             one behavior per ShipOrders
  main.py              CLI
```

## Co-developed with Claude

This project is co-developed with Claude, Anthropic's AI model. Commits Claude helped write carry a
`Co-Authored-By: Claude` trailer, and pull requests note Claude's involvement.
