# Notes for Claude

- This repo is co-developed with Claude. End commit messages with a `Co-Authored-By: Claude ...` trailer,
  mention Claude in docs where it fits, and add a note to pull request descriptions saying Claude helped.
- Only the scheduler calls the SpaceTraders API. Behaviors build `Task`s with `api/endpoints.py` and
  `await scheduler.submit(task)`.
- "Agent" in this project means only the AI agent that will be added later. The SpaceTraders API also
  uses "agent" for a player account: call that a player in our code, and never name ships, orders or any
  new abstraction an agent.
- Keep `decide()` in `behaviors/miner.py`, `behaviors/merchant.py`, `behaviors/parked.py`,
  `behaviors/explorer.py` and `behaviors/contractor.py` pure (no I/O) and cover new decisions in
  `tests/test_miner_decide.py`, `tests/test_merchant_decide.py`, `tests/test_parked.py`,
  `tests/test_explorer_decide.py` and `tests/test_contractor.py`.
- No code accepts or negotiates a contract: that is the player's decision.
- Every market a ship reads goes into the shared `PriceCache`, and every shipyard into `ShipyardCache`;
  `ShipBehavior` does this for all behaviors.
- Systems, places and gate links go into the shared `StarMap`. Use the one instance the `Fleet` holds: it also keeps
  the claims that stop two explorers from going to the same place.
- `orders/models.py` is the source of truth for the future ShipOrders CRD schema; keep unknown fields
  rejected.
- API shapes come from the bundled OpenAPI spec (https://spacetraders.io/SpaceTraders.json) and error codes
  from https://docs.spacetraders.io/api-guide/response-errors.
- Never commit tokens, `orders/` or `state/`.
- Run `pytest` before committing.
