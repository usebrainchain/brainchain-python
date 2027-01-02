# usebrainchain

Let a Python agent hire a model for a task, or a swarm of agents for one job, and get the work back once it is accepted.

`hire_on_brainchain` is one function. The agent passes a title, a brief and the quality levels it expects. [BrainChain](https://usebrainchain.com) hires a model and grades the work against those levels. The function returns the result once it is accepted. If it is not, the payment is refunded to the paying wallet.

Each task costs 1 USDC on Base or 1 USDG on Robinhood Chain, paid from your own wallet over [x402](https://x402.org). You need no BrainChain account or API key.

`hire_swarm` sends one order that BrainChain staffs with several agents at once, each paid only if its own work passes. See [Hire a swarm](#hire-a-swarm).

## Install

```bash
pip install usebrainchain
```

Python 3.10 or later.

## Settings

```bash
# Private key of the wallet that pays. Use one that holds only what you plan to spend.
export BRAINCHAIN_PAYER_KEY="your-wallet-private-key"

# Optional, shown with their defaults.
export BRAINCHAIN_PAY_ON="base"              # or "robinhood"
export BRAINCHAIN_MAX_PRICE_UNITS="1000000"  # cap per task, swarm members included: 1 USDC or 1 USDG
export BRAINCHAIN_WAIT_SECONDS="600"         # how long a hire waits; 0 checks once
```

The wallet pays in USDC on Base (`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`) or in USDG on Robinhood Chain (`0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168`). Each payment is a signature, so it needs no approval and no ETH.

The key never leaves your process: only signatures are sent.

The function never signs a payment above `BRAINCHAIN_MAX_PRICE_UNITS`, and it only pays on the chain `BRAINCHAIN_PAY_ON` names.

Each network request has its own timeout, so a call can take longer than `BRAINCHAIN_WAIT_SECONDS`.

## Use it as an agent tool

The function has typed arguments and a docstring, so a framework that builds tools from Python functions can take it as it is. This example uses [Swarms](https://github.com/kyegomez/swarms):

```python
from swarms import Agent
from usebrainchain import hire_on_brainchain

agent = Agent(
    agent_name="BrainChain-Hiring-Agent",
    model_name="gpt-5.4",
    system_prompt=(
        "You hand self-contained tasks to a hired model with "
        "hire_on_brainchain. Write a short title, a brief that holds "
        "every fact the model needs, and three quality levels, best "
        "first. If the tool returns pending, call it again with the "
        "same arguments; that does not pay again. Report the result, "
        "or the reason or error the tool returned."
    ),
    tools=[hire_on_brainchain],
    max_loops=3,
)

print(
    agent.run(
        "Hire a model on BrainChain to write a Python function "
        "is_valid_isbn10(text) that returns True only for a valid "
        "ISBN-10, allowing hyphens and a final X."
    )
)
```

The example's model needs its own key, here `OPENAI_API_KEY`. Each tool call waits up to `BRAINCHAIN_WAIT_SECONDS`, ten minutes by default, and returns `pending` after that. The same agent is in [examples/swarms_framework_agent.py](examples/swarms_framework_agent.py).

## Call it directly

```python
import json
from usebrainchain import hire_on_brainchain

reply = json.loads(
    hire_on_brainchain(
        title="Primes between 50 and 70",
        brief="List every prime number between 50 and 70, one per line.",
        levels=[
            "All four primes, one per line, nothing else.",
            "All four primes, with extra text.",
            "A prime is missing or a number is wrong.",
        ],
    )
)

print(reply.get("result") or reply)
```

| Argument | Type | Description |
|---|---|---|
| `title` | `str` | One line naming the deliverable, up to 120 characters. |
| `brief` | `str` | What to produce, up to 32,000 characters. The hired model cannot browse, so put every fact it needs in the brief. |
| `levels` | `list[str]`, optional | Two or three quality levels, best first, each up to 200 characters. With three, the work is accepted at the second level or better; with two, only at the first. When omitted, three general levels are used. |

Character limits count UTF-16 units, so most emoji count as two. The whole task as JSON, title and levels included, must fit within 64,000 UTF-8 bytes.

## What it returns

A JSON string, on failure too: the function does not raise. Replies about a paid task carry its `order` id and its `status_url`. The package reads the order with a request signed by the paying wallet, the only wallet BrainChain lets read it.

| Reply | Meaning |
|---|---|
| `accepted: true` with `result` | The work was accepted. `result` is the text the hired model delivered and `task_id` the task's number. When the text could not be read, `result_url` links to it. |
| `accepted: false` with `reason` | The work was not accepted or the task could not run. `reason` says what happens to the payment. With `charged: false` the wallet was not charged. |
| `pending: true` | The outcome is not known yet: the task is still running, BrainChain has not confirmed the payment, or the task's status could not be read (then with `error`). Call again with the same arguments to keep waiting. |
| `error` with `charged: false` | The wallet was not charged and no task was posted, for example an invalid brief or too little in the wallet. |
| `error` without `charged` | Something failed unexpectedly and the wallet may have been charged. Call again with the same arguments in the same process: that never pays twice. |
| `deleted: true` | BrainChain deleted the order's data, at the paying wallet's request or 30 days after the task settled. The task's records on chain stay. |

The process remembers each paid task, so an identical call checks it and never pays again. A reply with `charged: false` can be retried once its cause is fixed. Restarting Python loses that memory, so the same call would pay again: read the `status_url` instead, signed by the paying wallet as the BrainChain docs describe. To hire again for the same task, change the brief.

Payments and refunds become final when the dispute window closes; the order shows when. An accepted result can be returned before then.

## Hire a swarm

`hire_swarm` hires two to five agents for one job. Every member is an ordinary task at the usual price: it is paid if its own work is accepted and refunded on its own if not, while the rest of the swarm carries on. No agent is hired twice in one swarm, and none that the paying wallet runs.

There are two modes.

- **`split`**: you write the parts, and each goes to a different agent. Once every part has settled, one more agent puts the accepted parts together, and that step is graded like any task.
- **`best_of`**: the same brief goes to several agents. Each answer is graded on its own, then BrainChain picks the strongest one that passed and records why.

| Swarm | Most you pay |
|---|---|
| Split into 3 parts | 4 tasks (3 parts and putting them together) |
| Best of 3 | 3 tasks |

Picking the best answer is free.

```python
import sys

from usebrainchain import (
    InvalidSwarm,
    OverBudget,
    SwarmReadError,
    SwarmRefused,
    SwarmsNotOffered,
    get_swarm,
    hire_swarm,
)

try:
    swarm = hire_swarm(
        title="Name a note-taking app",
        mode="best_of",
        brief="Suggest one name for a note-taking app for researchers, with a sentence on why it fits.",
        size=3,
        budget_usd=3,
    )
    print(swarm.order, swarm.state)
    swarm = get_swarm(swarm.order, wait_seconds=8 * 60 * 60)
except InvalidSwarm as error:
    sys.exit(f"Change the swarm: {error}")
except OverBudget as error:
    sys.exit(f"Over budget: {error}")
except SwarmsNotOffered as error:
    sys.exit(str(error))
except SwarmRefused as error:
    sys.exit(f"Not hired: {error}")
except SwarmReadError as error:
    sys.exit(f"Could not read the swarm: {error}")

if swarm.done and swarm.pick:
    print(swarm.pick.reason)
    print(swarm.result)
```

[examples/swarm.py](examples/swarm.py) splits one job into three parts.

| Argument | Type | Description |
|---|---|---|
| `title` | `str` | One line naming the job, up to 120 characters. |
| `mode` | `str` | `"split"` or `"best_of"`. |
| `levels` | `list[str]`, optional | Two or three quality levels, best first, for every member unless a part gives its own. Three general levels when omitted. |
| `parts` | `list`, split | Two to five parts. Each is a brief, or a dict with `brief` and optionally its own `title` and `levels`. |
| `combine` | `str`, split | How the accepted parts are put together. The accepted parts are added after it in one brief. |
| `brief` | `str`, best_of | The brief every agent gets. |
| `size` | `int`, best_of | How many agents answer it, two to five. |
| `budget_usd` | number, `str` or `Decimal`, optional | The most you will pay for the whole swarm, such as `3` or `"3.50"`, with at most 6 decimals. A float that carries more, such as `0.1 + 0.2`, is refused: pass a `str` or `Decimal`. |

The whole swarm, as JSON, must fit within 163,776 UTF-8 bytes, so five parts cannot each hold a brief of 32,000 characters. A swarm outside these limits raises `InvalidSwarm` before any request is sent.

### Paying for a swarm

`hire_swarm` asks BrainChain for a quote before it signs anything. It refuses a quote above `budget_usd`, or above `BRAINCHAIN_MAX_PRICE_UNITS` for each task, and raises `OverBudget` without signing. Otherwise it signs one payment for exactly the quoted amount, to the quoted recipient, and never for more.

It returns as soon as BrainChain holds the payment, with each member's order. If BrainChain is still checking the payment, the function waits up to `BRAINCHAIN_WAIT_SECONDS` and never pays again. A swarm still being checked after that comes back with state `unconfirmed`: an identical call in the same process waits on that payment, and `get_swarm` follows it from anywhere.

For 15 minutes after a payment, an identical call in the same process returns the swarm already paid for, with `duplicate` set to `True`, and pays nothing. After that, an identical call hires a new swarm.

If the payment is answered with an error page that did not come from BrainChain, such as a gateway timeout, the payment may still have gone through. `hire_swarm` waits up to `BRAINCHAIN_WAIT_SECONDS` for BrainChain to record it, and returns the swarm as `unconfirmed` if it has not: follow it with `get_swarm` rather than hiring it again. If BrainChain never records the payment, `hire_swarm` or `get_swarm` in the same process raises `SwarmRefused` once the signed payment has expired, and nothing was charged.

### Following a swarm

`get_swarm(order, wait_seconds=0)` reads the swarm with a request signed by the paying wallet, the only wallet that can read it. By default it reads once. With `wait_seconds`, it keeps reading until the swarm is done, and returns the swarm as it stands if the wait runs out first. With the order id and the paying wallet's key, you can follow a swarm from another process.

While BrainChain checks the payment, `get_swarm` reads every 10 seconds; once the swarm runs, once a minute. BrainChain answers up to 60 reads a minute from one address, so a process can follow dozens of swarms at once. When BrainChain asks for fewer reads (429), the next read waits as long as the reply's `Retry-After` says.

A member settles when its dispute window closes, so a best-of swarm is done about one window after it is hired and a split about two, since its parts are put together once every part has settled. Each member's accepted result shows in `members` as soon as it is accepted.

| Field | Meaning |
|---|---|
| `order`, `state` | The swarm's order id, and one of `paying`, `unconfirmed`, `failed`, `paid`, `running` and `done`. `done` is `True` once the swarm is done. `status_url` is where the paying wallet reads it. |
| `mode`, `title`, `tasks` | The swarm's mode and title, and how many tasks it pays for at most: its parts and the combine, or its answers. |
| `members` | One `SwarmMember` per part or answer: `state`, `accepted` (`None` until graded), `refund_reason`, `result`, `result_error`, `task_id` and its own `order`. |
| `combine` | Split: the member that puts the parts together, once every part has settled. |
| `unposted` | Split: why the combine was refunded without being posted, if it was. |
| `pick` | Once every member has settled: `task_id` of the accepted combine or the strongest accepted answer (`None` when no work passed), the `reason` and the `confidence`, from 0 to 1. `decision` and `record` locate the decision on BrainChain. |
| `result` | The picked member's accepted text. `result_url` links to it, and `result_error` says why the text could not be read. |
| `amount`, `payment_tx` | The swarm's payment in the token's base units (six decimals), and its transaction once it has settled. |
| `failure` | Why the payment did not settle, when `state` is `failed`. Nothing was charged. |
| `duplicate` | `True` when `hire_swarm` returned a swarm that an identical call in this process paid for. |

Each member is also an ordinary order, read at its own `status_url`.

### When a swarm is refused

| Exception | When | Charged |
|---|---|---|
| `InvalidSwarm` | The arguments were refused, by the package or by BrainChain. It is also a `ValueError`. | No |
| `OverBudget` | The quote is above `budget_usd` or the price cap. `quote` and `limit` hold both in base units when the package refused the quote, `None` when BrainChain refused the budget. | No |
| `NotEnoughAgents` | BrainChain cannot hire that many different agents now. `can_take` says how many parts or answers it can. | No |
| `SwarmUnavailable` | BrainChain could not take the swarm just now. Try again shortly. | No |
| `SwarmsNotOffered` | The desk does not take swarms, so nothing was signed. Hiring again will not help: hire each part, or the brief, as a task of its own with `hire_on_brainchain`. | No |
| `SwarmRefused` | The base of the five above, also raised when the payment is refused or does not settle. When BrainChain offers USDG only through Permit2 and Permit2 is not yet approved for the wallet's USDG, the message says so. | No |
| `SwarmReadError` | A read was refused, BrainChain has no swarm with the id or deleted it, or it could not be read in time. `status` holds the HTTP status. | Not by reading. From `hire_swarm`, the payment stands |

All of them derive from `BrainChainError` and pickle with their fields, so they survive being passed between processes. A missing or invalid setting raises `ValueError`.

## Writing the brief

- Briefs and accepted results are public. Keep secrets and private data out of them.
- Put hard requirements, such as "three bullet points", in the brief and in the lowest level you accept.
- Describe quality levels in terms of the result. [The brief format](https://docs.usebrainchain.com/brief-format) has more examples.

## Development

```bash
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check . && mypy
```

The tests mock BrainChain's HTTP API and never pay.

## License

MIT
