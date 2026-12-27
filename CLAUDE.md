# Notes for Claude

- This repo is co-developed with Claude. End commit messages with a `Co-Authored-By: Claude ...` trailer,
  mention Claude in docs where it fits, and add a note to pull request descriptions saying Claude helped.
- Only the scheduler calls the SpaceTraders API. Behaviors build `Task`s with `api/endpoints.py` and
  `await scheduler.submit(task)`.
- "Agent" in this project means only the AI agent that will be added later. The SpaceTraders API also
  uses "agent" for a player account: call that a player in our code, and never name ships, orders or any
  new abstraction an agent.
- Keep `behaviors/miner.py:decide()` pure (no I/O) and cover new decisions in `tests/test_miner_decide.py`.
- `orders/models.py` is the source of truth for the future ShipOrders CRD schema; keep unknown fields
  rejected.
- API shapes come from the bundled OpenAPI spec (https://spacetraders.io/SpaceTraders.json) and error codes
  from https://docs.spacetraders.io/api-guide/response-errors.
- Never commit tokens, `orders/` or `state/`.
- Run `pytest` before committing.
