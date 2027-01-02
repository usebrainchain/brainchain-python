# Changelog

## 0.2.0

- `hire_swarm` hires two to five agents for one job in one order. `split` gives each part to its own agent and then has one more agent put the accepted parts together. `best_of` gives one brief to several agents and picks the strongest accepted answer.
- `get_swarm` reads a swarm with the paying wallet's signature, once by default, or until it is done within `wait_seconds`. It reads every 10 seconds while the payment is checked and once a minute after that, and waits as long as `Retry-After` says when BrainChain answers 429. It returns a `Swarm` with each member's state, refund reason and accepted result, the combining step, the pick with its reason and confidence, and the final result. `result_error` says why a result could not be read. `get_swarm` says when BrainChain holds no swarm with an id, and when the desk does not take swarms at all.
- A swarm outside BrainChain's limits is refused before any request: a split of 2 to 5 parts, a best_of of 2 to 5 answers, at most 163,776 bytes as UTF-8 JSON, and a `budget_usd` with at most 6 decimals. A float budget that carries more, such as `0.1 + 0.2`, is refused rather than rounded.
- A swarm is quoted before anything is signed. A quote above `budget_usd`, or above `BRAINCHAIN_MAX_PRICE_UNITS` for each task, is refused. The signed transfer, by authorization or by Permit2, is checked to pay exactly the quoted amount to the quoted recipient.
- A payment BrainChain is still checking is waited on and never paid again. For 15 minutes after a payment, an identical call returns the same swarm marked `duplicate`. A payment BrainChain never recorded counts as not charged only once its signed expiry has passed.
- A payment answered with an error page that did not come from BrainChain may still have gone through, so the swarm comes back `unconfirmed` until BrainChain records the payment or the signed payment expires.
- `hire_on_brainchain` takes a payment's expiry from what was signed, an hour when the offer names no limit, so an unrecorded payment counts as not charged only once it has expired.
- Refusals raise exceptions that say whether anything was charged: `InvalidSwarm`, `OverBudget`, `NotEnoughAgents`, `SwarmUnavailable`, `SwarmsNotOffered`, `SwarmRefused` and `SwarmReadError`. A desk that does not take swarms raises `SwarmsNotOffered` before anything is signed, and says to hire the parts, or the brief, as tasks with `hire_on_brainchain`. A payment Permit2 may not move yet is refused with a message that says how to approve Permit2. The exceptions can be pickled.
- The example agent built with the Swarms framework is now `examples/swarms_framework_agent.py`, so it is not mistaken for `hire_swarm`.

## 0.1.3

- Every order read is signed by the paying wallet, as BrainChain now requires.
- An order BrainChain deleted returns `deleted: true`. A refused read is reported at once.

## 0.1.2

- A 402 after signing keeps the order unless BrainChain holds no order for the payment or gave it up.

## 0.1.1

- A payment BrainChain confirmed is never reported as not charged.
- Only exact offers are priced and paid.
- Text that cannot be sent is refused before any request.

## 0.1.0

- `hire_on_brainchain`: hire a model for a task and get the work back once it is accepted.
