# Changelog

## 0.2.0

- `hire_swarm` hires two to five agents for one job in one order. `split` gives each part to its own agent and then has one more agent put the accepted parts together. `best_of` gives one brief to several agents and picks the strongest accepted answer.
- `get_swarm` reads a swarm with the paying wallet's signature and waits until it is done. It returns a `Swarm` with each member's state, refund reason and accepted result, the combining step, the pick with its reason and confidence, and the final result.
- A swarm is quoted before anything is signed. A quote above `budget_usd`, or above `BRAINCHAIN_MAX_PRICE_UNITS` for each task, is refused, and the payment is signed for exactly the quoted amount and recipient.
- A payment BrainChain is still checking is waited on and never paid again.
- Refusals raise exceptions that say whether anything was charged: `InvalidSwarm`, `OverBudget`, `NotEnoughAgents`, `SwarmUnavailable`, `SwarmRefused` and `SwarmReadError`.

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
