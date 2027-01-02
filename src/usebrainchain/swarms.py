import json
import math
import re
import threading
import time
from dataclasses import dataclass, replace
from datetime import timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Any

import requests
from eth_account import Account

from usebrainchain import hire

SWARM_PATH = "/x402/swarms"

# The Permit2 contract, at one address on every chain.
PERMIT2 = "0x000000000022D473030F116dDEE9F6B43aC78BA3"

# How often a swarm is read while BrainChain checks its payment, and once it
# runs. BrainChain takes 60 reads a minute from one address, and a running
# swarm takes hours.
POLL_SECONDS = 10
RUNNING_POLL_SECONDS = 60

# How long after paying for a swarm an identical call returns it instead of hiring another.
REPEAT_SECONDS = 15 * 60

# How many parts a split takes, or answers a best_of.
FEWEST, MOST = 2, 5

# BrainChain reads at most 160 KiB in one request; 64 bytes are kept spare.
MAX_SWARM_BYTES = 160 * 1024 - 64

# The swarm's own states: BrainChain is still checking the payment, or it ended.
CHECKING = ("paying", "unconfirmed")
FINAL = ("done", "failed")

REFUNDED = ("refunding", "refunded", "refund-failed", "failed")

NEVER_RECORDED = (
    "BrainChain never recorded the payment and it has expired, so nothing was charged."
)

# The desk's answer for a path it has no route for.
NO_ROUTE = "Not found."

NOT_TEXT = (
    "title, brief, combine and every part must be text, and levels a list "
    "of text, in valid UTF-8."
)

_swarms: dict[tuple[str, str, bytes], dict[str, Any]] = {}
_swarm_locks: dict[tuple[str, str, bytes], threading.Lock] = {}
_registry_lock = threading.Lock()


class BrainChainError(Exception):
    """BrainChain refused a swarm, or a swarm could not be read."""


class SwarmRefused(BrainChainError):
    """The swarm was refused or its payment did not settle. Nothing was charged.

    `status` is BrainChain's HTTP status, or None when the package
    refused the swarm itself.
    """

    charged = False

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class InvalidSwarm(SwarmRefused, ValueError):
    """The swarm's arguments were refused, by the package or by BrainChain (400)."""


class OverBudget(SwarmRefused):
    """The swarm costs more than budget_usd or the price cap allows.

    `quote` and `limit` are in the token's base units (six decimals)
    when the package refused the quote before signing. They are None
    when BrainChain refused the budget itself.
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        quote: int | None = None,
        limit: int | None = None,
    ) -> None:
        super().__init__(message, status)
        self.quote = quote
        self.limit = limit


class NotEnoughAgents(SwarmRefused):
    """BrainChain cannot hire that many different agents now (409).

    `can_take` is how many parts or answers it can take now: 0 when it
    cannot take a swarm at all, None when the reply does not say.
    """

    def __init__(self, message: str, status: int | None, can_take: int | None) -> None:
        super().__init__(message, status)
        self.can_take = can_take

    def __reduce__(self) -> Any:
        return type(self), (self.args[0], self.status, self.can_take), self.__dict__


class SwarmUnavailable(SwarmRefused):
    """BrainChain could not take the swarm just now (5xx), and nothing was charged. Try again."""


class SwarmsNotOffered(SwarmRefused):
    """The desk does not take swarms (404), so nothing was signed or charged.

    Hiring the same swarm again will not help: hire each part, or the
    brief, as a task of its own with hire_on_brainchain.
    """


class SwarmReadError(BrainChainError):
    """A swarm could not be read. Reading it charges nothing.

    `status` is BrainChain's HTTP status, or None when there was none.
    From hire_swarm, the swarm's payment stands.
    """

    def __init__(self, message: str, status: int | None, order: str) -> None:
        super().__init__(message)
        self.status = status
        self.order = order

    def __reduce__(self) -> Any:
        return type(self), (self.args[0], self.status, self.order), self.__dict__


@dataclass(frozen=True)
class SwarmMember:
    """One task in a swarm: a part, an answer, or the combine.

    `accepted` is None until the work is graded. `result` is the
    accepted text once it has been read, and `result_url` where it is
    kept. `result_error` says why an accepted result's text could not
    be read.
    """

    order: str
    role: str
    index: int
    state: str
    title: str | None
    task_id: str | None
    board: str | None
    accepted: bool | None
    refund_reason: str | None
    result_url: str | None
    result: str | None
    result_error: str | None
    status_url: str


@dataclass(frozen=True)
class SwarmPick:
    """The swarm's decision once every member has settled.

    `task_id` is the accepted combine or the strongest accepted answer,
    or None when no work passed. `confidence` runs from 0 to 1.
    """

    task_id: str | None
    order: str | None
    board: str | None
    reason: str
    confidence: float | None


@dataclass(frozen=True)
class Swarm:
    """A swarm as the paying wallet reads it.

    `state` is one of paying, unconfirmed, failed, paid, running and
    done. `result` is the picked member's accepted text, set once the
    swarm is done and its pick passed, and `result_error` says why it
    could not be read when it was not. `duplicate` is True when
    hire_swarm returned a swarm an identical earlier call paid for, and
    paid nothing itself.
    """

    order: str
    state: str
    mode: str | None
    title: str | None
    tasks: int | None
    members: list[SwarmMember]
    combine: SwarmMember | None
    unposted: str | None
    decision: str | None
    record: str | None
    pick: SwarmPick | None
    result_url: str | None
    result: str | None
    result_error: str | None
    failure: str | None
    amount: str | None
    payment_tx: str | None
    status_url: str
    duplicate: bool = False

    @property
    def done(self) -> bool:
        return self.state == "done"


def hire_swarm(
    title: str,
    mode: str,
    levels: list[str] | None = None,
    parts: list[str | dict[str, Any]] | None = None,
    brief: str | None = None,
    size: int | None = None,
    combine: str | None = None,
    budget_usd: float | str | Decimal | None = None,
) -> Swarm:
    """Hire several agents on BrainChain for one job, and return the paid swarm.

    Every member is an ordinary task at the usual price, paid only if
    its own work is accepted and refunded on its own otherwise. Briefs
    and accepted results are public.

    The swarm is quoted first and paid once. It is returned as soon as
    BrainChain holds the payment, with each member's order. Follow it
    with get_swarm: members settle once their dispute windows close, so
    a swarm takes hours to finish.

    If BrainChain is still checking the payment when
    BRAINCHAIN_WAIT_SECONDS runs out, or its answer to the payment was
    lost or does not say whether anything was charged, the swarm comes
    back with state unconfirmed. While that payment may still land, and
    for 15 minutes after it was made, an identical call in this process
    pays nothing and returns the same swarm, with duplicate True. After
    that, an identical call hires a new swarm.

    Args:
        title: One line naming the job, up to 120 characters.
        mode: "split" gives each part to its own agent and, once every
            part has settled, one more agent puts the accepted parts
            together. "best_of" gives one brief to several agents and
            picks the strongest accepted answer.
        levels: Two or three quality levels, best first, for every
            member unless a part gives its own. Defaults to three
            general levels.
        parts: split: 2 to 5 parts, each a brief or a dict with brief
            and optionally its own title and levels.
        brief: best_of: the brief every agent gets.
        size: best_of: how many agents answer it, 2 to 5.
        combine: split: how the accepted parts are put together.
        budget_usd: The most you will pay for the whole swarm, in US
            dollars, with at most 6 decimals. A quote above it is
            refused before anything is signed. A float that carries
            more decimals, such as 0.1 + 0.2, is refused: pass a str or
            Decimal.

    Raises:
        InvalidSwarm: The arguments were refused, such as a request over
            163,776 bytes as UTF-8 JSON. Nothing was charged.
        OverBudget: The quote is over budget_usd, or over the price cap
            for this many tasks. Nothing was signed.
        NotEnoughAgents: BrainChain cannot hire that many different
            agents now; can_take says how many it can.
        SwarmsNotOffered: The desk does not take swarms. Nothing was
            signed.
        SwarmUnavailable: BrainChain could not take the swarm just now.
        SwarmRefused: The payment was refused or did not settle.
        SwarmReadError: The paid swarm could not be read, and its payment
            stands. Call again with the same arguments to read it again
            without paying. After a 410, BrainChain has deleted the
            swarm, and the same call hires a new one.
        ValueError: A setting is missing or invalid.
    """
    config = hire._config()
    payer = _payer(config["payer_key"])
    if levels is None:
        levels = hire.DEFAULT_LEVELS
    budget = None if budget_usd is None else _budget_units(budget_usd)
    body, tasks = _swarm_body(title, mode, levels, parts, brief, size, combine, budget)

    # The payer is part of the key: the same job paid by another wallet is another swarm.
    key = (config["network"], payer, body)
    with _registry_lock:
        _drop_lapsed()
        lock = _swarm_locks.setdefault(key, threading.Lock())

    with lock:
        posted = _swarms.get(key)
        repeat = posted is not None
        if posted is None:
            posted = _pay(config, body, mode, tasks, budget)
            with _registry_lock:
                _swarms[key] = posted

    first: Swarm | None = posted["swarm"]
    if first is not None:
        return replace(first, duplicate=True)

    # A swarm is held here while its payment may still land, and once it is
    # confirmed, for REPEAT_SECONDS after it was paid. A failed one is let go.
    try:
        swarm = _confirmed(posted, config)
    except SwarmRefused:
        _forget(key, posted)
        raise
    except SwarmReadError as error:
        if error.status == 410:
            _forget(key, posted)
        raise

    if swarm.state not in CHECKING:
        posted["swarm"] = swarm

    return replace(swarm, duplicate=True) if repeat else swarm


def get_swarm(order: str, wait_seconds: float = 0) -> Swarm:
    """Read a swarm with the paying wallet's signature, and wait for it to finish if asked.

    Only the wallet that paid can read its swarm, so this uses
    BRAINCHAIN_PAYER_KEY.

    While BrainChain checks the payment, a wait reads the swarm every 10
    seconds; once the swarm runs, once a minute. When BrainChain asks
    for fewer reads (429), the next read waits as long as it says.

    Args:
        order: The swarm's order id, from hire_swarm.
        wait_seconds: How long to keep reading until the swarm is done.
            Defaults to 0, a single read.

    Returns:
        The swarm as it stands: done, failed, or still running when the
        wait runs out first (swarm.done is False). Accepted results are
        read into `result` once the swarm is done or the wait ends.

    Raises:
        SwarmRefused: hire_swarm in this process paid for the swarm, and
            BrainChain never recorded the payment before it expired.
            Nothing was charged.
        SwarmReadError: BrainChain refused the read, holds no swarm with
            that id, deleted it, or could not be read before the wait
            ran out. Reading charges nothing.
        ValueError: The order id or a setting is invalid.
    """
    if not isinstance(order, str) or not re.fullmatch(
        r"0x[0-9a-fA-F]{64}", order.strip()
    ):
        raise ValueError("order must be a swarm's order id: 0x and 64 hex digits.")
    order = order.strip().lower()
    config = hire._config()
    deadline = time.monotonic() + _seconds(wait_seconds)
    held = _held(order)
    # A payment this process sent may reach BrainChain later than this read.
    pending = held if held is not None and _unrecorded(held[1]) else None
    latest = None if pending is None else _unread(pending[1])

    while True:
        status, view, retry_after = _read(order, config["payer_key"])

        if status == 200 and view:
            latest = _swarm(view, order)
            if latest.state in FINAL:
                return _with_results(latest)
        elif status in (400, 401, 403, 410):
            raise SwarmReadError(_read_refusal(status, view), status, order)
        elif status == 404 and "error" in view:
            if pending is None:
                raise SwarmReadError(_missing(view, held is not None), status, order)
            if hire._expired(pending[1]):
                _forget(*pending)
                raise SwarmRefused(NEVER_RECORDED)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if latest is None:
                raise SwarmReadError(_unanswered(status, view), status or None, order)
            return _with_results(latest)

        time.sleep(min(_pause(status, latest, retry_after), remaining))


def _swarm_body(
    title: Any,
    mode: Any,
    levels: Any,
    parts: Any,
    brief: Any,
    size: Any,
    combine: Any,
    budget: int | None,
) -> tuple[bytes, int]:
    request: dict[str, Any] = {"mode": mode, "title": title, "levels": levels}

    if mode == "split":
        if brief is not None or size is not None:
            raise InvalidSwarm(
                "A split swarm takes parts and combine, not brief or size."
            )
        missing = [
            name
            for name, value in (("parts", parts), ("combine", combine))
            if value is None
        ]
        if missing:
            raise InvalidSwarm(f"A split swarm needs {' and '.join(missing)}.")
        if not isinstance(parts, (list, tuple)):
            raise InvalidSwarm("parts must be a list of parts.")
        if not FEWEST <= len(parts) <= MOST:
            raise InvalidSwarm(
                f"parts must list {FEWEST} to {MOST} parts; this lists {len(parts)}."
            )
        request["parts"] = [_part(part, i) for i, part in enumerate(parts, 1)]
        request["combine"] = combine
        tasks = len(parts) + 1
    elif mode == "best_of":
        if parts is not None or combine is not None:
            raise InvalidSwarm(
                "A best_of swarm takes brief and size, not parts or combine."
            )
        missing = [
            name for name, value in (("brief", brief), ("size", size)) if value is None
        ]
        if missing:
            raise InvalidSwarm(f"A best_of swarm needs {' and '.join(missing)}.")
        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or not FEWEST <= size <= MOST
        ):
            raise InvalidSwarm(
                f"size must be a whole number of answers from {FEWEST} to {MOST}."
            )
        request["brief"] = brief
        request["size"] = size
        tasks = size
    else:
        raise InvalidSwarm('mode must be "split" or "best_of".')

    if budget is not None:
        request["budget_usd"] = _usd(budget)

    try:
        # Raw UTF-8 keeps a non-English brief inside the byte limit.
        body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
    except (TypeError, ValueError) as error:
        raise InvalidSwarm(NOT_TEXT) from error

    if len(body) > MAX_SWARM_BYTES:
        shorten = "the parts or the combine" if mode == "split" else "the brief"
        raise InvalidSwarm(
            f"The swarm is {len(body):,} bytes as JSON; the limit is "
            f"{MAX_SWARM_BYTES:,}. Shorten {shorten}."
        )

    return body, tasks


def _part(part: Any, number: int) -> dict[str, Any]:
    if isinstance(part, str):
        return {"brief": part}
    if isinstance(part, dict):
        return dict(part)

    raise InvalidSwarm(
        f"part {number} must be a brief, or a dict with brief and optionally "
        "its own title and levels."
    )


def _budget_units(budget_usd: Any) -> int:
    """budget_usd in the token's base units, which have six decimals."""
    refusal = (
        'budget_usd must be the most you will pay in US dollars, such as 4 or "4.00", '
        "with at most 6 decimals."
    )
    if isinstance(budget_usd, bool):
        raise InvalidSwarm(refusal)
    try:
        amount = Decimal(str(budget_usd).strip())
    except InvalidOperation as error:
        raise InvalidSwarm(refusal) from error
    if not amount.is_finite():
        raise InvalidSwarm(refusal)

    exponent = amount.as_tuple().exponent
    decimals = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    if decimals > 6:
        if isinstance(budget_usd, float):
            refusal += (
                f" The float {budget_usd!r} has {decimals}; pass the amount as a "
                "str or Decimal."
            )
        raise InvalidSwarm(refusal)
    if amount <= 0:
        raise InvalidSwarm("budget_usd must be above zero.")
    # BrainChain takes up to nine whole digits.
    if amount >= 10**9:
        raise InvalidSwarm("budget_usd must be less than 1,000,000,000 US dollars.")

    return int(amount * 10**6)


def _usd(units: int) -> str:
    whole, fraction = divmod(units, 10**6)

    return f"{whole}.{fraction:06d}".rstrip("0").rstrip(".")


def _seconds(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not (math.isfinite(value) and value >= 0)
    ):
        raise ValueError("wait_seconds must be a number of seconds, 0 or more.")

    return float(value)


def _payer(payer_key: str) -> str:
    try:
        address: str = Account.from_key(payer_key).address
    except (TypeError, ValueError) as error:
        raise ValueError(
            "BRAINCHAIN_PAYER_KEY is not a valid wallet private key."
        ) from error

    return address


def _forget(key: tuple[str, str, bytes], posted: dict[str, Any]) -> None:
    with _registry_lock:
        # A stale caller must not remove a newer swarm.
        if _swarms.get(key) is posted:
            _swarms.pop(key)


def _drop_lapsed() -> None:
    """Let go of confirmed swarms paid more than REPEAT_SECONDS ago. Hold _registry_lock."""
    lapsed = time.monotonic() - REPEAT_SECONDS
    for key, posted in list(_swarms.items()):
        if posted["swarm"] is not None and posted["paid_at"] < lapsed:
            del _swarms[key]


def _held(order: str) -> tuple[tuple[str, str, bytes], dict[str, Any]] | None:
    """The payment this process sent for the order, while it holds it."""
    with _registry_lock:
        for key, posted in _swarms.items():
            if posted["order"] == order:
                return key, posted

    return None


def _unrecorded(posted: dict[str, Any]) -> bool:
    """Whether BrainChain may not have recorded the payment yet."""
    return not posted["settled"] and posted["swarm"] is None


def _pay(
    config: dict[str, Any], body: bytes, mode: str, tasks: int, budget: int | None
) -> dict[str, Any]:
    url = f"{hire.BRAINCHAIN_URL}{SWARM_PATH}"

    try:
        challenge = hire._post(url, body, {}, timeout=30)
    except requests.RequestException as error:
        raise SwarmRefused(
            f"Could not reach BrainChain ({type(error).__name__}), so nothing was charged."
        ) from error

    if challenge.status_code == 404:
        alone = (
            "each part as a task of its own"
            if mode == "split"
            else "the brief as a single task"
        )
        raise SwarmsNotOffered(
            f"The desk at {hire.BRAINCHAIN_URL} does not take swarms, so nothing was "
            f"signed or charged. Post {alone} with hire_on_brainchain instead.",
            404,
        )
    if challenge.status_code != 402:
        raise _refusal(challenge)

    quote = _quote(challenge, config, tasks, budget)

    try:
        headers, order, payer = hire._sign_payment(challenge, config, quote)
        expires = hire._valid_until(headers)
    except Exception as error:
        # Nothing has been sent yet.
        raise SwarmRefused(str(error)) from error

    posted: dict[str, Any] = {
        "order": order,
        "expires": expires,
        "paid_at": time.monotonic(),
        "settled": False,
        "tasks": tasks,
        "reply": {},
        "swarm": None,
    }

    try:
        response = hire._post(url, body, headers, timeout=120)
    except Exception:
        # The payment may have gone through: only a read can tell.
        return posted

    reply = hire._json_body(response)
    status = response.status_code

    # 502 means BrainChain is still checking the payment, and a 409 with an
    # order that the same payment is already being processed: wait, never pay again.
    if status in (202, 502) or (status == 409 and "order" in reply):
        if _is_order_id(reply.get("order")):
            posted["order"] = str(reply["order"]).lower()
        posted["settled"] = status == 202
        posted["reply"] = reply
        return posted

    # BrainChain refuses these before it settles anything, and says so when a
    # 5xx of its own charged nothing. It sends its own 402 or 412 either before
    # it records a payment or once the swarm is recorded, so a read tells which.
    # Anything else, such as a proxy's error page, can come while BrainChain is
    # still taking the payment: the swarm is followed until the payment lands
    # or its signature expires.
    said = reply.get("error")
    refused = (
        status in (400, 409)
        or (status >= 500 and isinstance(said, str) and "Nothing was charged" in said)
        or (
            status in (402, 412)
            and isinstance(said, str)
            and hire._never_charged(order, config["payer_key"], SWARM_PATH)
        )
    )
    if refused:
        raise _refusal(response, payer, quote, config["token"])

    return posted


def _quote(
    challenge: requests.Response,
    config: dict[str, Any],
    tasks: int,
    budget: int | None,
) -> dict[str, Any]:
    """The offer to pay, refused here when it is over the budget or the cap for this many tasks."""
    try:
        quote = hire._exact_offer(challenge, config, "swarms")
    except ValueError as error:
        raise SwarmRefused(str(error)) from error

    amount = int(quote["amount"])
    token = config["token"]
    ceiling = tasks * config["max_price"]

    if budget is not None and amount > budget:
        raise OverBudget(
            f"BrainChain quotes {_usd(amount)} {token} for this swarm's {tasks} "
            f"tasks, over the budget_usd of {_usd(budget)}. Nothing was signed.",
            quote=amount,
            limit=budget,
        )
    if amount > ceiling:
        raise OverBudget(
            f"BrainChain quotes {amount} base units of {token} for {tasks} tasks, "
            f"above {tasks} times BRAINCHAIN_MAX_PRICE_UNITS ({ceiling}). "
            "Nothing was signed.",
            quote=amount,
            limit=ceiling,
        )

    return quote


def _refusal(
    response: requests.Response,
    payer: str | None = None,
    quote: dict[str, Any] | None = None,
    token: str | None = None,
) -> SwarmRefused:
    status = response.status_code
    message = hire._error_text(response)

    if status == 400 and "over the budget_usd" in message:
        return OverBudget(message, status)
    if status == 400:
        return InvalidSwarm(message, status)
    if status == 409 and "different agents" in message:
        can_take = re.search(r"can take (\d+)", message)
        if can_take:
            return NotEnoughAgents(message, status, int(can_take.group(1)))
        return NotEnoughAgents(
            message, status, 0 if "cannot take a swarm" in message else None
        )
    if status == 412 and payer:
        return SwarmRefused(
            f"Permit2 is not approved to spend {token} from the paying wallet {payer}, "
            f"so nothing was charged. Approve Permit2 ({PERMIT2}) for {token} from that "
            "wallet, which takes a little ETH for gas, then hire the swarm again.",
            status,
        )
    if status >= 500:
        if not hire._json_body(response).get("error"):
            # A proxy's error page says nothing a caller can use.
            message = (
                f"BrainChain answered {status}. Nothing was charged; try again shortly."
            )
        return SwarmUnavailable(message, status)
    if quote and any(code in message for code in hire.UNFUNDED):
        price = int(quote["amount"]) / 10**6
        return SwarmRefused(
            f"The paying wallet {payer} holds less than the {price:g} {token} this swarm costs.",
            status,
        )

    return SwarmRefused(message, status)


def _confirmed(posted: dict[str, Any], config: dict[str, Any]) -> Swarm:
    """The paid swarm once BrainChain holds its payment, or as it stands when the wait runs out."""
    order = posted["order"]
    deadline = time.monotonic() + config["wait_seconds"]
    latest = _unread(posted)

    while True:
        status, view, retry_after = _read(order, config["payer_key"])

        # BrainChain answers 202 only once the payment has settled.
        if posted["settled"]:
            return _swarm(view, order) if status == 200 and view else latest

        if status == 200 and view:
            latest = _swarm(view, order)
            if latest.state == "failed":
                raise SwarmRefused(
                    "The payment did not settle, so nothing was charged and no agent was hired."
                    + (f" BrainChain said: {latest.failure}" if latest.failure else "")
                )
            if latest.state not in CHECKING:
                return latest
        elif status in (400, 401, 403, 410):
            raise SwarmReadError(_read_refusal(status, view), status, order)
        # BrainChain saves a swarm before settling it; a host's own 404 proves nothing.
        elif status == 404 and "error" in view and hire._expired(posted):
            raise SwarmRefused(NEVER_RECORDED)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return latest

        time.sleep(min(_pause(status, latest, retry_after), remaining))


def _read(order: str, payer_key: str) -> tuple[int, dict[str, Any], float | None]:
    """A signed read of the swarm: its status, its body, and any Retry-After in seconds."""
    response = hire._signed_get(order, payer_key, SWARM_PATH)
    if response is None:
        return 0, {}, None

    return (
        response.status_code,
        hire._json_body(response),
        _retry_after(response.headers.get("retry-after")),
    )


def _retry_after(value: str | None) -> float | None:
    """Retry-After in seconds, from either form the header takes."""
    if not value or not value.strip():
        return None
    value = value.strip()
    if value.isdigit():
        return max(1.0, float(value))
    try:
        at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)

    return max(1.0, at.timestamp() - time.time())


def _pause(status: int, swarm: Swarm | None, retry_after: float | None) -> float:
    """How long to wait before the next read of a swarm."""
    if status == 429:
        return RUNNING_POLL_SECONDS if retry_after is None else retry_after
    if swarm is not None and swarm.state in CHECKING:
        return POLL_SECONDS

    return RUNNING_POLL_SECONDS


def _unread(posted: dict[str, Any]) -> Swarm:
    """What is known of a paid swarm before BrainChain has been read."""
    reply = posted["reply"]
    tasks = reply.get("tasks")

    return _swarm(
        {
            "order": posted["order"],
            "state": reply.get("state") or "unconfirmed",
            "tasks": tasks if isinstance(tasks, int) else posted["tasks"],
        },
        posted["order"],
    )


def _unanswered(status: int, view: dict[str, Any]) -> str:
    """Why no read answered before the wait ran out, in BrainChain's words when it gave any."""
    said = view.get("error")
    if not status:
        return "BrainChain could not be read before the wait ran out."
    if isinstance(said, str) and said.strip():
        return (
            "BrainChain could not be read before the wait ran out. "
            f"Its last answer was {status}: {said.strip()}"
        )

    return (
        f"BrainChain could not be read before the wait ran out (last answer {status})."
    )


def _read_refusal(status: int, view: dict[str, Any]) -> str:
    return f"BrainChain answered {status}: {view.get('error') or 'no reason given'}"


def _missing(view: dict[str, Any], paid: bool) -> str:
    """Why BrainChain answered 404 for a swarm, whether or not this process paid for it."""
    if paid:
        return (
            "BrainChain has no swarm with this id, though this process paid for it "
            "and BrainChain took the payment. The payment stands: write to "
            "hello@usebrainchain.com with the order id."
        )
    if str(view.get("error")).strip() == NO_ROUTE:
        return (
            f"The desk at {hire.BRAINCHAIN_URL} does not take swarms, so it has no "
            "swarm with this id."
        )

    return (
        "BrainChain has no swarm with this id. Check that hire_swarm returned it; "
        "if it came back unconfirmed, read it again in a minute."
    )


def _swarm(view: dict[str, Any], order: str) -> Swarm:
    state = _text(view.get("state")) or "unknown"
    members = view.get("members")
    if not isinstance(members, list):
        members = []
    combine = view.get("combine")
    decision = _dict(view.get("decision"))

    return Swarm(
        order=order,
        state=state,
        mode=_text(view.get("mode")),
        title=_text(view.get("title")),
        tasks=_whole(view.get("tasks")),
        members=[_member(member) for member in members if isinstance(member, dict)],
        combine=_member(combine) if isinstance(combine, dict) else None,
        unposted=_text(view.get("unposted")),
        decision=_text(decision.get("id")),
        record=_text(decision.get("record")),
        pick=_pick(view) if decision or "confidence" in view else None,
        result_url=_text(view.get("result")),
        result=None,
        result_error=None,
        failure=_text(view.get("reason")) if state == "failed" else None,
        amount=_text(view.get("amount")),
        payment_tx=_text(view.get("paymentTx")),
        status_url=f"{hire.BRAINCHAIN_URL}{SWARM_PATH}/{order}",
    )


def _member(view: dict[str, Any]) -> SwarmMember:
    order = _text(view.get("order")) or ""
    state = _text(view.get("state")) or "unknown"
    task = _dict(view.get("task"))
    result_url = _text(view.get("result"))

    accepted: bool | None = None
    if result_url:
        accepted = True
    elif isinstance(task.get("accepted"), bool):
        accepted = task["accepted"]
    elif state in REFUNDED or task.get("status") == "refunded":
        accepted = False

    return SwarmMember(
        order=order,
        role=_text(view.get("role")) or "",
        index=_whole(view.get("index")) or 0,
        state=state,
        title=_text(view.get("title")),
        task_id=_text(view.get("taskId")),
        board=_text(view.get("board")),
        accepted=accepted,
        refund_reason=_text(view.get("refundReason")),
        result_url=result_url,
        result=None,
        result_error=None,
        status_url=f"{hire.BRAINCHAIN_URL}{hire.TASK_PATH}/{order}",
    )


def _pick(view: dict[str, Any]) -> SwarmPick:
    picked = _dict(view.get("pick"))
    confidence = view.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = None

    return SwarmPick(
        task_id=_text(picked.get("taskId")),
        order=_text(picked.get("order")),
        board=_text(picked.get("board")),
        reason=_text(view.get("reason")) or "",
        confidence=None if confidence is None else float(confidence),
    )


def _with_results(swarm: Swarm) -> Swarm:
    """The swarm with each accepted result's text, or why it could not be read. Each URL is fetched once."""
    records: dict[str, tuple[str | None, str | None]] = {}

    def read(url: str | None) -> tuple[str | None, str | None]:
        if url is None:
            return None, None
        if url not in records:
            records[url] = _record(url)
        return records[url]

    def filled(member: SwarmMember) -> SwarmMember:
        result, error = read(member.result_url)
        return replace(member, result=result, result_error=error)

    result, error = read(swarm.result_url)

    return replace(
        swarm,
        members=[filled(member) for member in swarm.members],
        combine=filled(swarm.combine) if swarm.combine else None,
        result=result,
        result_error=error,
    )


def _record(url: str) -> tuple[str | None, str | None]:
    """A result's text, or why it could not be read."""
    where = f"It is at {url}."
    # A result can link a worker's own URL; only BrainChain's is read.
    if not url.startswith(f"{hire.BRAINCHAIN_URL}/records/"):
        return (
            None,
            f"The result is kept off BrainChain, so it was not fetched. {where}",
        )
    try:
        response = requests.get(url, timeout=30, allow_redirects=False)
    except requests.RequestException as error:
        return (
            None,
            f"The result could not be fetched ({type(error).__name__}). {where}",
        )
    if response.status_code != 200:
        return (
            None,
            f"The result could not be fetched (HTTP {response.status_code}). {where}",
        )

    return response.text, None


def _is_order_id(value: Any) -> bool:
    return (
        isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]{64}", value) is not None
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}
