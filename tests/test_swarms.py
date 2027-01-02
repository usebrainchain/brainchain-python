import json
import pickle
import threading
import time
from decimal import Decimal

import pytest
import requests
from eth_account import Account
from eth_account.messages import encode_defunct
from mock_desk import BOARD, PAY_TO, PROXY_PAGE, Desk
from x402 import x402ClientSync

from usebrainchain import (
    InvalidSwarm,
    NotEnoughAgents,
    OverBudget,
    SwarmReadError,
    SwarmRefused,
    SwarmsNotOffered,
    SwarmUnavailable,
    get_swarm,
    hire_swarm,
    swarms,
)
from usebrainchain import hire as tasks

KEY = "0x" + "11" * 32
PAYER = Account.from_key(KEY).address
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDG = "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168"
BRIEF = (
    "Suggest one name for a note-taking app for researchers, with a sentence on why."
)
LIMIT = 160 * 1024 - 64
DECIMALS = (
    'budget_usd must be the most you will pay in US dollars, such as 4 or "4.00", '
    "with at most 6 decimals."
)


@pytest.fixture
def desk(monkeypatch):
    with Desk() as desk:
        monkeypatch.setattr(tasks, "BRAINCHAIN_URL", desk.url)
        monkeypatch.setattr(swarms, "POLL_SECONDS", 0.01)
        monkeypatch.setattr(swarms, "RUNNING_POLL_SECONDS", 0.01)
        monkeypatch.setattr(tasks, "CLOCK_SKEW_SECONDS", 0)
        monkeypatch.setattr(swarms, "_swarms", {})
        monkeypatch.setattr(swarms, "_swarm_locks", {})
        monkeypatch.setenv("BRAINCHAIN_PAYER_KEY", KEY)
        monkeypatch.setenv("BRAINCHAIN_PAY_ON", "base")
        monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "5")
        monkeypatch.delenv("BRAINCHAIN_MAX_PRICE_UNITS", raising=False)
        yield desk


@pytest.fixture
def signings(monkeypatch):
    calls = []
    sign = tasks._sign_payment

    def spy(challenge, config, quote=None):
        calls.append(quote)
        return sign(challenge, config, quote)

    monkeypatch.setattr(tasks, "_sign_payment", spy)
    return calls


def best_of(**overrides):
    arguments = {
        "title": "Name a note-taking app",
        "mode": "best_of",
        "brief": BRIEF,
        "size": 3,
    }
    return hire_swarm(**{**arguments, **overrides})


def split(**overrides):
    arguments = {
        "title": "Prove the three lemmas for theorem 4",
        "mode": "split",
        "parts": [
            "Prove lemma 4.1.",
            {"title": "Lemma 4.2", "brief": "Prove lemma 4.2."},
            {"brief": "Prove lemma 4.3.", "levels": ["Complete", "Wrong"]},
        ],
        "combine": "Assemble the lemmas into a proof of theorem 4.",
    }
    return hire_swarm(**{**arguments, **overrides})


def test_a_best_of_swarm_is_paid_once_and_read_until_done(desk):
    desk.timeline = ["running", "running", "graded", "done"]

    hired = best_of(budget_usd=3)

    assert hired.state == "running"
    assert len(hired.members) == 3
    assert hired.status_url == f"{desk.url}/x402/swarms/{hired.order}"
    assert desk.payments == [
        {"to": PAY_TO, "value": "3000000", "network": "eip155:8453", "from": PAYER}
    ]

    swarm = get_swarm(hired.order, wait_seconds=5)

    assert swarm.done
    assert swarm.order == hired.order
    assert swarm.mode == "best_of"
    assert swarm.tasks == 3
    assert swarm.decision == "3041"
    assert swarm.pick.task_id == "301"
    assert swarm.pick.board == BOARD
    assert swarm.pick.reason == "Answer 2 is the most complete."
    assert swarm.pick.confidence == 0.82
    assert swarm.result == "answer 2"
    assert [m.accepted for m in swarm.members] == [True, True, False]
    assert [m.result for m in swarm.members] == ["answer 1", "answer 2", None]
    assert swarm.members[2].state == "refunded"
    assert swarm.members[2].refund_reason == "The work was not accepted."
    assert (
        swarm.members[0].status_url == f"{desk.url}/x402/tasks/{swarm.members[0].order}"
    )
    assert swarm.combine is None
    assert swarm.payment_tx == "0x" + "77" * 32
    assert len(desk.payments) == 1


def test_a_split_swarm_sends_its_parts_and_returns_the_combined_result(desk):
    desk.timeline = ["running", "done"]

    hired = split(budget_usd="4.00")
    swarm = get_swarm(hired.order)

    body = desk.bodies[0]
    assert body["parts"] == [
        {"brief": "Prove lemma 4.1."},
        {"title": "Lemma 4.2", "brief": "Prove lemma 4.2."},
        {"brief": "Prove lemma 4.3.", "levels": ["Complete", "Wrong"]},
    ]
    assert body["combine"] == "Assemble the lemmas into a proof of theorem 4."
    assert body["levels"] == tasks.DEFAULT_LEVELS
    assert body["budget_usd"] == "4"
    assert desk.payments[0]["value"] == "4000000"
    assert [m.role for m in swarm.members] == ["part"] * 3
    assert swarm.combine.role == "combine"
    assert swarm.combine.result == "combined proof"
    assert swarm.pick.task_id == swarm.combine.task_id
    assert swarm.result == "combined proof"


def test_a_decision_that_picks_nothing_says_why(desk):
    desk.timeline = ["none-passed"]

    swarm = get_swarm(best_of().order)

    assert swarm.done
    assert swarm.pick.task_id is None
    assert swarm.pick.reason == "No answer passed its grade."
    assert swarm.result is None
    assert [m.accepted for m in swarm.members] == [False] * 3


def test_a_quote_over_the_budget_is_refused_before_signing(desk, signings):
    desk.honour_budget = False

    with pytest.raises(OverBudget) as refused:
        best_of(budget_usd=2.5)

    assert refused.value.quote == 3_000_000
    assert refused.value.limit == 2_500_000
    assert refused.value.charged is False
    assert "over the budget_usd of 2.5" in str(refused.value)
    assert desk.quotes == 1
    assert signings == []
    assert desk.payments == []


def test_brainchain_refusing_the_budget_is_over_budget_too(desk, signings):
    with pytest.raises(OverBudget) as refused:
        best_of(budget_usd="2.999999")

    assert refused.value.status == 400
    assert desk.bodies[0]["budget_usd"] == "2.999999"
    assert signings == []
    assert desk.payments == []


def test_without_a_budget_the_quote_is_capped_per_task(desk, monkeypatch, signings):
    desk.price = 1_500_000

    with pytest.raises(OverBudget) as refused:
        best_of()

    assert refused.value.limit == 3_000_000
    assert "BRAINCHAIN_MAX_PRICE_UNITS" in str(refused.value)
    assert signings == []

    monkeypatch.setenv("BRAINCHAIN_MAX_PRICE_UNITS", "1500000")
    best_of()

    assert desk.payments[0]["value"] == "4500000"


def test_the_payment_cap_is_raised_to_the_quote_and_no_further(desk, monkeypatch):
    controls = []
    set_spend_controls = x402ClientSync.set_spend_controls

    def spy(self, spend):
        controls.append(spend)
        return set_spend_controls(self, spend)

    monkeypatch.setattr(x402ClientSync, "set_spend_controls", spy)

    best_of(budget_usd=10)

    assert controls == [
        {
            "allowed_assets": [
                {
                    "network": "eip155:8453",
                    "asset": USDC,
                    "max_amount_per_payment": "3000000",
                }
            ]
        }
    ]
    assert desk.payments[0]["value"] == "3000000"


def test_the_payment_goes_to_the_quoted_recipient(desk):
    # The x402 client would rather pay an authorization-flow offer than the
    # quoted one; the quote pins the payment to its own recipient and amount.
    desk.offer_extra = {"paymentFlow": "upfront"}
    decoy = {**desk.offer("eip155:8453", 3_000_000), "payTo": "0x" + "99" * 20}
    decoy["extra"] = {
        "name": "USD Coin",
        "version": "2",
        "paymentFlow": "authorization",
    }
    desk.extra_offers = [decoy]

    best_of()

    assert [(p["to"], p["value"]) for p in desk.payments] == [(PAY_TO, "3000000")]


def test_robinhood_pays_usdg_on_robinhood_chain(desk, monkeypatch):
    monkeypatch.setenv("BRAINCHAIN_PAY_ON", "robinhood")

    best_of()

    assert desk.payments[0]["network"] == "eip155:4663"
    assert desk.payments[0]["value"] == "3000000"


def test_robinhood_keeps_usdgs_own_authorization_over_permit2(desk, monkeypatch):
    monkeypatch.setenv("BRAINCHAIN_PAY_ON", "robinhood")

    best_of()

    assert desk.accepts(3_000_000)[0]["extra"] == {"assetTransferMethod": "permit2"}
    assert desk.payments[0]["network"] == "eip155:4663"


def test_robinhood_pays_by_permit2_when_that_is_all_brainchain_offers(
    desk, monkeypatch
):
    monkeypatch.setenv("BRAINCHAIN_PAY_ON", "robinhood")
    desk.usdg_eip3009 = False

    swarm = best_of()

    assert swarm.state == "running"
    assert desk.payments == [
        {"to": PAY_TO, "value": "3000000", "network": "eip155:4663", "from": PAYER}
    ]


def test_a_502_is_polled_and_never_paid_again(desk):
    desk.paid_reply = "502"
    desk.timeline = ["unconfirmed", "unconfirmed", "running"]

    swarm = best_of()

    assert swarm.state == "running"
    assert len(desk.payments) == 1
    assert len(desk.reads) == 3


def test_a_call_made_while_the_payment_is_checked_does_not_pay_again(desk, monkeypatch):
    desk.paid_reply = "502"
    desk.timeline = ["unconfirmed", "unconfirmed", "running"]
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "0")

    first = best_of()
    second = best_of()
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "5")
    third = best_of()

    assert [first.state, second.state, third.state] == [
        "unconfirmed",
        "unconfirmed",
        "running",
    ]
    assert [first.duplicate, second.duplicate, third.duplicate] == [False, True, True]
    assert first.order == second.order == third.order
    assert len(desk.payments) == 1


def test_a_payment_still_being_taken_is_polled_and_never_paid_again(desk):
    desk.paid_reply = "409"
    desk.timeline = ["paying", "paying", "running"]

    swarm = best_of()

    assert swarm.state == "running"
    assert swarm.order in desk.swarms
    assert len(desk.payments) == 1
    assert len(desk.reads) == 3


def test_a_lost_reply_is_polled_and_never_paid_again(desk):
    desk.paid_reply = "drop"

    swarm = best_of()

    assert swarm.state == "running"
    assert swarm.order in desk.swarms
    assert len(desk.payments) == 1


def test_a_proxys_5xx_after_the_payment_was_taken_is_followed_not_refused(desk):
    desk.paid_reply = "proxy-503-after"

    swarm = best_of()

    assert swarm.state == "running"
    assert swarm.order in desk.swarms
    assert len(desk.payments) == 1


def test_a_proxys_5xx_while_brainchain_checks_the_payment_is_followed(desk):
    desk.paid_reply = "proxy-503-checking"

    swarm = best_of()

    assert swarm.state == "running"
    assert desk.unsaved == [swarm.order]
    assert len(desk.payments) == 1


def test_a_proxys_5xx_before_any_payment_charges_nothing(desk, monkeypatch, signings):
    def proxy(url, body, headers, timeout):
        response = requests.Response()
        response.status_code = 503
        response._content = PROXY_PAGE.encode()
        return response

    monkeypatch.setattr(tasks, "_post", proxy)

    with pytest.raises(SwarmUnavailable) as refused:
        best_of()

    assert str(refused.value) == (
        "BrainChain answered 503. Nothing was charged; try again shortly."
    )
    assert signings == []


def test_brainchains_own_words_reach_the_caller_when_it_cannot_take_or_read_a_swarm(
    desk, monkeypatch, signings
):
    closed = "BrainChain is paused for maintenance. Nothing was charged."

    def answer(*args, **kwargs):
        response = requests.Response()
        response.status_code = 503
        response._content = json.dumps({"error": closed}).encode()
        return response

    monkeypatch.setattr(tasks, "_post", answer)
    with pytest.raises(SwarmUnavailable) as refused:
        best_of()
    assert str(refused.value) == f"BrainChain answered 503: {closed}"
    assert signings == []

    monkeypatch.setattr(tasks, "_signed_get", answer)
    with pytest.raises(SwarmReadError) as unread:
        get_swarm("0x" + "ab" * 32)
    assert str(unread.value) == (
        f"BrainChain could not be read before the wait ran out. Its last answer was 503: {closed}"
    )
    assert unread.value.status == 503


def test_a_proxys_5xx_is_possibly_charged_until_the_payment_expires(
    desk, monkeypatch, signings
):
    desk.paid_reply = "proxy-503-before"
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "0")

    swarm = best_of()

    assert swarm.state == "unconfirmed"
    assert swarm.order not in desk.swarms
    assert best_of().order == swarm.order
    assert len(signings) == 1

    # Past the 300 seconds the payment was signed for.
    clock = time.time
    monkeypatch.setattr(swarms.time, "time", lambda: clock() + 301)
    with pytest.raises(SwarmRefused, match="never recorded the payment") as refused:
        get_swarm(swarm.order)

    assert refused.value.charged is False
    desk.paid_reply = "202"
    assert best_of().state == "running"
    assert len(desk.payments) == 1


def test_brainchains_own_503_on_the_payment_is_refused_without_a_read(desk):
    desk.paid_reply = "503"

    with pytest.raises(SwarmUnavailable) as refused:
        best_of()

    assert refused.value.status == 503
    assert "Nothing was charged" in str(refused.value)
    assert desk.reads == []
    assert not any(path.startswith("/x402/swarms/") for path in desk.gets)
    assert desk.payments == []


def test_permit2_without_approval_is_refused_at_once_with_what_to_do(desk, monkeypatch):
    monkeypatch.setenv("BRAINCHAIN_PAY_ON", "robinhood")
    desk.usdg_eip3009 = False
    desk.permit2_approved = False
    started = time.monotonic()

    with pytest.raises(SwarmRefused) as refused:
        best_of()

    assert time.monotonic() - started < 2
    assert refused.value.status == 412
    assert refused.value.charged is False
    assert str(refused.value) == (
        f"Permit2 is not approved to spend USDG on Robinhood Chain from the paying "
        f"wallet {PAYER}, so nothing was charged. Approve Permit2 "
        "(0x000000000022D473030F116dDEE9F6B43aC78BA3) for USDG on Robinhood Chain "
        "from that wallet, which takes a little ETH for gas, then hire the swarm again."
    )

    desk.permit2_approved = True
    assert best_of().state == "running"
    assert len(desk.payments) == 1


def test_an_unrecorded_payment_is_dropped_once_expired(desk, monkeypatch):
    post = tasks._post
    monkeypatch.setattr(tasks, "_post", lost_after_quote(post))
    desk.valid_seconds = 1

    with pytest.raises(SwarmRefused, match="never recorded the payment") as refused:
        best_of()

    assert refused.value.charged is False
    monkeypatch.setattr(tasks, "_post", post)
    assert best_of().state == "running"
    assert len(desk.payments) == 1


def test_an_unrecorded_payment_is_held_until_the_signed_expiry(desk, monkeypatch):
    # x402 signs an offer with no time limit (0) for an hour.
    monkeypatch.setattr(tasks, "_post", lost_after_quote(tasks._post))
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "0")
    desk.valid_seconds = 0

    swarm = best_of()

    assert swarm.state == "unconfirmed"
    assert best_of().order == swarm.order
    assert desk.quotes == 1


def test_get_swarm_follows_an_unrecorded_payment_until_it_expires(desk, monkeypatch):
    post = tasks._post
    monkeypatch.setattr(tasks, "_post", lost_after_quote(post))
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "0")
    hired = best_of()

    assert hired.state == "unconfirmed"
    assert get_swarm(hired.order, wait_seconds=0.05).state == "unconfirmed"

    # Past the 300 seconds the payment was signed for.
    clock = time.time
    monkeypatch.setattr(swarms.time, "time", lambda: clock() + 301)
    with pytest.raises(SwarmRefused, match="never recorded the payment") as refused:
        get_swarm(hired.order)

    assert refused.value.charged is False
    monkeypatch.setattr(tasks, "_post", post)
    assert best_of().order != hired.order
    assert len(desk.payments) == 1


def lost_after_quote(post):
    def lossy(url, body, headers, timeout):
        if headers:
            raise requests.ConnectionError("reset")
        return post(url, body, headers, timeout)

    return lossy


@pytest.mark.parametrize(
    "setup, refusal, status",
    [
        (lambda desk: None, InvalidSwarm, 400),
        (lambda desk: setattr(desk, "pool", 3), NotEnoughAgents, 409),
        (lambda desk: setattr(desk, "pool", None), SwarmUnavailable, 503),
    ],
)
def test_refusals_before_payment_raise_and_charge_nothing(
    desk, signings, setup, refusal, status
):
    setup(desk)
    # BrainChain, not the package, refuses a title over 120 characters.
    arguments = {"title": "t" * 121} if refusal is InvalidSwarm else {}

    with pytest.raises(refusal) as refused:
        best_of(**arguments)

    assert refused.value.status == status
    assert refused.value.charged is False
    assert str(refused.value).startswith(f"BrainChain answered {status}: ")
    assert signings == []
    assert desk.payments == []


@pytest.mark.parametrize(
    "mode, alone",
    [
        ("best_of", "the brief as a single task"),
        ("split", "each part as a task of its own"),
    ],
)
def test_a_desk_that_takes_no_swarms_is_refused_before_signing(
    desk, signings, mode, alone
):
    desk.takes_swarms = False

    with pytest.raises(SwarmsNotOffered) as refused:
        best_of() if mode == "best_of" else split()

    assert str(refused.value) == (
        f"The desk at {desk.url} does not take swarms, so nothing was signed or "
        f"charged. Post {alone} with hire_on_brainchain instead."
    )
    # A caller that retries SwarmUnavailable must not retry this.
    assert not isinstance(refused.value, SwarmUnavailable)
    assert isinstance(refused.value, SwarmRefused)
    assert refused.value.status == 404
    assert refused.value.charged is False
    assert signings == []
    assert desk.payments == []
    assert swarms._swarms == {}


@pytest.mark.parametrize(
    "pool, mode, can_take",
    [(3, "best_of", 2), (4, "split", 2), (2, "best_of", 0), (3, "split", 0)],
)
def test_too_few_agents_says_how_many_it_can_take(desk, pool, mode, can_take):
    desk.pool = pool

    with pytest.raises(NotEnoughAgents) as refused:
        best_of() if mode == "best_of" else split()

    assert refused.value.can_take == can_take


def test_a_pool_that_shrinks_before_payment_is_refused_uncharged(desk):
    desk.pool_at_payment = 3

    with pytest.raises(NotEnoughAgents) as refused:
        best_of()

    assert refused.value.can_take == 2
    assert desk.swarms == {}


def test_a_payment_that_did_not_settle_can_be_retried(desk):
    desk.paid_reply = "402-failed"

    with pytest.raises(SwarmRefused) as refused:
        best_of()

    assert refused.value.status == 402
    assert "settlement_failed" in str(refused.value)

    desk.paid_reply = "202"
    swarm = best_of()

    assert swarm.state == "running"
    assert len(desk.payments) == 2


def test_a_wallet_without_funds_is_told_so(desk):
    desk.paid_reply = "402-never"

    with pytest.raises(SwarmRefused) as refused:
        best_of()

    assert str(refused.value) == (
        f"The paying wallet {PAYER} holds less than the 3 USDC on Base this swarm costs."
    )
    assert refused.value.charged is False


def test_identical_calls_at_once_pay_once(desk, monkeypatch):
    post = tasks._post

    def slow_quote(url, body, headers, timeout):
        if not headers:
            time.sleep(0.2)
        return post(url, body, headers, timeout)

    monkeypatch.setattr(tasks, "_post", slow_quote)
    desk.paid_reply = "502"
    desk.timeline = ["unconfirmed", "running"]
    hired = []

    calls = [threading.Thread(target=lambda: hired.append(best_of())) for _ in range(2)]
    for thread in calls:
        thread.start()
    for thread in calls:
        thread.join(timeout=10)

    assert len(hired) == 2
    assert hired[0].order == hired[1].order
    assert len(desk.payments) == 1


@pytest.mark.parametrize(
    "other",
    [
        {"size": 4},
        {"brief": BRIEF + " Keep it short."},
        {"levels": ["Memorable and fitting", "Fitting", "Unfitting"]},
        {"budget_usd": 5},
        {"payer": "0x" + "12" * 32},
        {"pay_on": "robinhood"},
    ],
)
def test_different_swarms_are_never_merged(desk, monkeypatch, other):
    desk.paid_reply = "502"
    desk.timeline = ["unconfirmed"]
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "0")

    first = best_of()
    if "payer" in other:
        monkeypatch.setenv("BRAINCHAIN_PAYER_KEY", other.pop("payer"))
    if "pay_on" in other:
        monkeypatch.setenv("BRAINCHAIN_PAY_ON", other.pop("pay_on"))
    second = best_of(**other)

    assert first.order != second.order
    assert len(desk.payments) == 2


def test_an_identical_call_within_fifteen_minutes_returns_the_first_swarm(
    desk, monkeypatch
):
    first = best_of()
    reads = len(desk.reads)
    second = best_of()

    assert not first.duplicate
    assert second.duplicate
    assert second.order == first.order
    assert second.members == first.members
    assert len(desk.reads) == reads
    assert len(desk.payments) == 1

    monkeypatch.setattr(swarms, "REPEAT_SECONDS", 0)
    third = best_of()

    assert not third.duplicate
    assert third.order != first.order
    assert len(desk.payments) == 2


def test_each_read_is_signed_by_the_paying_wallet(desk, monkeypatch):
    order = best_of().order

    unsigned = requests.get(f"{desk.url}/x402/swarms/{order}", timeout=5)
    assert unsigned.status_code == 401

    monkeypatch.setenv("BRAINCHAIN_PAYER_KEY", "0x" + "12" * 32)
    with pytest.raises(SwarmReadError) as refused:
        get_swarm(order)

    assert refused.value.status == 403
    assert refused.value.order == order


def test_a_read_signature_lasts_ten_minutes(desk, monkeypatch):
    monkeypatch.setattr(swarms.time, "time", lambda: 1_800_000_000)
    headers = tasks._signed_read("0x" + "AB" * 32, KEY, swarms.SWARM_PATH)

    assert headers["x-brainchain-expires"] == "1800000600"
    message = (
        f"BrainChain read v1\nchain 274663\norder 0x{'ab' * 32}\n"
        f"route GET /x402/swarms/0x{'ab' * 32}\nexpires 1800000600"
    )
    signer = Account.recover_message(
        encode_defunct(text=message), signature=headers["x-brainchain-signature"]
    )
    assert signer == PAYER


def test_get_swarm_returns_a_running_swarm_when_the_wait_runs_out(desk):
    order = best_of().order
    desk.swarms[order]["timeline"] = ["graded"]

    swarm = get_swarm(order, wait_seconds=0.05)

    assert not swarm.done
    assert swarm.state == "running"
    assert [m.accepted for m in swarm.members] == [True, True, False]
    assert swarm.members[0].result == "answer 1"
    assert swarm.pick is None
    assert swarm.result is None


def test_get_swarm_reads_once_unless_told_to_wait(desk):
    desk.timeline = ["running", "running", "done"]
    order = best_of().order
    reads = len(desk.reads)

    assert get_swarm(order).state == "running"
    assert len(desk.reads) == reads + 1


@pytest.fixture
def pauses(monkeypatch):
    """The pauses between reads, asked for at full length and slept for a moment."""
    asked = []
    sleep = time.sleep

    def pause(seconds):
        asked.append(seconds)
        sleep(0.001)

    monkeypatch.setattr(swarms, "POLL_SECONDS", 10)
    monkeypatch.setattr(swarms, "RUNNING_POLL_SECONDS", 60)
    monkeypatch.setattr(swarms.time, "sleep", pause)
    return asked


def test_a_running_swarm_is_read_once_a_minute(desk, monkeypatch, pauses):
    monkeypatch.setenv("BRAINCHAIN_WAIT_SECONDS", "3600")
    desk.paid_reply = "502"
    desk.timeline = ["unconfirmed", "unconfirmed", "running", "running", "done"]

    hired = best_of()
    swarm = get_swarm(hired.order, wait_seconds=24 * 60 * 60)

    assert swarm.done
    assert pauses == [10, 10, 60]


def test_a_read_refused_for_too_many_waits_as_brainchain_asks(desk, pauses):
    desk.timeline = ["running", "done"]
    order = best_of().order
    desk.throttle = ["7", None]

    swarm = get_swarm(order, wait_seconds=3600)

    assert swarm.done
    assert pauses == [7, 60]


def test_reads_refused_for_too_many_until_the_wait_ends_raise(desk):
    order = best_of().order
    desk.throttle = ["1"]

    with pytest.raises(SwarmReadError) as refused:
        get_swarm(order)

    assert str(refused.value) == (
        "BrainChain could not be read before the wait ran out. "
        "Its last answer was 429: Too many requests. Try again in a minute."
    )
    assert refused.value.status == 429


@pytest.mark.parametrize(
    "header, seconds",
    [("7", 7), ("0", 1), (None, None), ("", None), ("soon", None)],
)
def test_retry_after_is_read_in_seconds(header, seconds):
    assert swarms._retry_after(header) == seconds


def test_retry_after_is_read_as_a_date():
    at = time.time() + 30
    header = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(at))

    assert 28 <= swarms._retry_after(header) <= 30


def test_get_swarm_reads_once_when_told_not_to_wait(desk):
    order = best_of().order
    reads = len(desk.reads)

    swarm = get_swarm(order.upper().replace("0X", "0x"), wait_seconds=0)

    assert swarm.state == "running"
    assert len(desk.reads) == reads + 1


def test_a_failed_swarm_is_read_to_its_end(desk):
    desk.paid_reply = "402-failed"
    with pytest.raises(SwarmRefused):
        best_of()
    order = next(iter(desk.swarms))

    swarm = get_swarm(order)

    assert swarm.state == "failed"
    assert swarm.failure == "settlement_failed: the transfer reverted"
    assert not swarm.done


def test_a_deleted_swarm_cannot_be_read(desk):
    order = best_of().order
    desk.swarms[order]["deleted"] = True

    with pytest.raises(SwarmReadError) as refused:
        get_swarm(order)

    assert refused.value.status == 410


def test_an_id_this_process_never_paid_is_unknown_at_once(desk):
    order = "0x" + "ee" * 32

    with pytest.raises(SwarmReadError) as refused:
        get_swarm(order, wait_seconds=5)

    assert str(refused.value) == (
        "BrainChain has no swarm with this id. Check that hire_swarm returned it; "
        "if it came back unconfirmed, read it again in a minute."
    )
    assert refused.value.status == 404
    assert refused.value.order == order
    assert desk.gets == [f"/x402/swarms/{order}"]


def test_a_desk_that_takes_no_swarms_has_none_to_read(desk):
    desk.takes_swarms = False

    with pytest.raises(SwarmReadError) as refused:
        get_swarm("0x" + "ee" * 32)

    assert str(refused.value) == (
        f"The desk at {desk.url} does not take swarms, so it has no swarm with this id."
    )
    assert refused.value.status == 404


def test_a_swarm_paid_here_that_brainchain_loses_says_the_payment_stands(desk):
    order = best_of().order
    del desk.swarms[order]

    with pytest.raises(SwarmReadError) as refused:
        get_swarm(order)

    assert "this process paid for it" in str(refused.value)
    assert "The payment stands" in str(refused.value)
    assert refused.value.status == 404


def test_a_result_off_brainchain_is_not_fetched(desk):
    desk.timeline = ["done"]
    order = best_of().order
    view = desk.view

    def elsewhere(swarm, stage):
        answer = view(swarm, stage)
        answer["result"] = f"{desk.url}/files/out.txt"
        return answer

    desk.view = elsewhere
    swarm = get_swarm(order)

    assert swarm.result_url == f"{desk.url}/files/out.txt"
    assert swarm.result is None
    assert swarm.result_error == (
        f"The result is kept off BrainChain, so it was not fetched. "
        f"It is at {desk.url}/files/out.txt."
    )
    assert swarm.members[0].result == "answer 1"
    assert swarm.members[0].result_error is None
    assert "/files/out.txt" not in desk.gets


def test_a_result_that_cannot_be_fetched_says_why(desk, monkeypatch):
    desk.timeline = ["done"]
    order = best_of().order
    view = desk.view

    def lost_record(swarm, stage):
        answer = view(swarm, stage)
        desk.records.pop(answer["members"][0]["result"].removeprefix(desk.url))
        return answer

    desk.view = lost_record
    swarm = get_swarm(order)
    url = swarm.members[0].result_url

    assert swarm.members[0].result is None
    assert swarm.members[0].result_error == (
        f"The result could not be fetched (HTTP 404). It is at {url}."
    )
    assert swarm.result == "answer 2"

    get = requests.get

    def unreachable(url, **kwargs):
        if "/records/" in url:
            raise requests.ConnectionError("reset")
        return get(url, **kwargs)

    monkeypatch.setattr(swarms.requests, "get", unreachable)
    swarm = get_swarm(order)

    assert swarm.result is None
    assert swarm.result_error == (
        f"The result could not be fetched (ConnectionError). It is at {swarm.result_url}."
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"mode": "many"},
        {"mode": "split", "brief": BRIEF, "size": 3},
        {"mode": "split", "brief": None, "size": None, "parts": ["a", "b"]},
        {"mode": "split", "brief": None, "size": None, "parts": "ab", "combine": "c"},
        {
            "mode": "split",
            "brief": None,
            "size": None,
            "parts": ["a", 2],
            "combine": "c",
        },
        {"mode": "best_of", "parts": ["a", "b"]},
        {"size": True},
        {"size": "3"},
        {"size": 1},
        {"size": 6},
        {"mode": "split", "brief": None, "size": None, "parts": ["a"], "combine": "c"},
        {"budget_usd": 0},
        {"budget_usd": -1},
        {"budget_usd": "three"},
        {"budget_usd": True},
        {"budget_usd": float("nan")},
        {"budget_usd": 10**9},
        {"budget_usd": 0.1 + 0.2},
        {"budget_usd": "1.2345678"},
        {"brief": "x\udcffy"},
        {"levels": [object()]},
    ],
)
def test_invalid_arguments_are_refused_before_any_request(desk, arguments):
    with pytest.raises(InvalidSwarm) as refused:
        best_of(**arguments)

    assert isinstance(refused.value, ValueError)
    assert refused.value.status is None
    assert desk.quotes == 0
    assert desk.bodies == []


@pytest.mark.parametrize(
    "budget, sent",
    [
        (3, "3"),
        (2.5, "2.5"),
        ("3.50", "3.5"),
        (" 1.234567 ", "1.234567"),
        (Decimal("0.30"), "0.3"),
        ("1E+1", "10"),
    ],
)
def test_the_budget_is_sent_in_dollars(desk, budget, sent):
    desk.honour_budget = False
    desk.pool = None

    with pytest.raises(SwarmUnavailable):
        best_of(budget_usd=budget)

    assert desk.bodies[0]["budget_usd"] == sent


@pytest.mark.parametrize("count", [1, 6])
def test_a_split_takes_two_to_five_parts(desk, count):
    with pytest.raises(InvalidSwarm) as refused:
        split(parts=["Prove a lemma."] * count)

    assert str(refused.value) == f"parts must list 2 to 5 parts; this lists {count}."
    assert desk.quotes == 0


@pytest.mark.parametrize("size", [0, 1, 6])
def test_a_best_of_takes_two_to_five_answers(desk, size):
    with pytest.raises(InvalidSwarm) as refused:
        best_of(size=size)

    assert str(refused.value) == "size must be a whole number of answers from 2 to 5."
    assert desk.quotes == 0


@pytest.mark.parametrize(
    "hire, missing, message",
    [
        (split, {"parts": None}, "A split swarm needs parts."),
        (split, {"combine": None}, "A split swarm needs combine."),
        (
            split,
            {"parts": None, "combine": None},
            "A split swarm needs parts and combine.",
        ),
        (best_of, {"brief": None}, "A best_of swarm needs brief."),
        (best_of, {"size": None}, "A best_of swarm needs size."),
        (
            best_of,
            {"brief": None, "size": None},
            "A best_of swarm needs brief and size.",
        ),
    ],
)
def test_a_swarm_names_the_arguments_its_mode_is_missing(desk, hire, missing, message):
    with pytest.raises(InvalidSwarm) as refused:
        hire(**missing)

    assert str(refused.value) == message
    assert desk.quotes == 0


@pytest.mark.parametrize(
    "budget, message",
    [
        (
            0.1 + 0.2,
            f"{DECIMALS} The float 0.30000000000000004 has 17; "
            "pass the amount as a str or Decimal.",
        ),
        ("1.2345678", DECIMALS),
        (Decimal("4.0000001"), DECIMALS),
        ("1e-7", DECIMALS),
        ("three", DECIMALS),
        (0, "budget_usd must be above zero."),
        ("0.000000", "budget_usd must be above zero."),
        (-3, "budget_usd must be above zero."),
        (10**9, "budget_usd must be less than 1,000,000,000 US dollars."),
    ],
)
def test_a_budget_is_refused_rather_than_rounded(desk, budget, message):
    with pytest.raises(InvalidSwarm) as refused:
        best_of(budget_usd=budget)

    assert str(refused.value) == message
    assert desk.quotes == 0


def padded_split(fill, each):
    """split() arguments whose five parts are each `each` copies of fill, and their request as sent."""
    arguments = {
        "title": "Five long parts",
        "mode": "split",
        "parts": [fill * each] * 5,
        "combine": "Join the parts.",
    }
    request = {
        "mode": "split",
        "title": arguments["title"],
        "levels": tasks.DEFAULT_LEVELS,
        "parts": [{"brief": part} for part in arguments["parts"]],
        "combine": arguments["combine"],
    }
    return arguments, json.dumps(request, ensure_ascii=False, separators=(",", ":"))


def too_big(size, mode="split"):
    shorten = "the parts or the combine" if mode == "split" else "the brief"
    return (
        f"The swarm is {size:,} bytes as JSON; the limit is 163,776. Shorten {shorten}."
    )


@pytest.mark.parametrize("over", [0, 1])
def test_a_swarm_is_held_to_163776_bytes_as_json(desk, over):
    desk.pool = None
    _, empty = padded_split("a", 0)
    arguments, text = padded_split("a", (LIMIT - len(empty)) // 5)
    arguments["combine"] += "a" * (LIMIT - len(text) + over)

    if over:
        with pytest.raises(InvalidSwarm) as refused:
            hire_swarm(**arguments)
        assert str(refused.value) == too_big(LIMIT + 1)
        assert desk.bodies == []
    else:
        with pytest.raises(SwarmUnavailable):
            hire_swarm(**arguments)
        assert len(desk.bodies) == 1


@pytest.mark.parametrize("fill", ["\u00e9", "\u65e5"])
def test_a_swarm_is_measured_in_utf8_bytes(desk, fill):
    _, empty = padded_split(fill, 0)
    arguments, text = padded_split(
        fill, (LIMIT - len(empty)) // (5 * len(fill.encode())) + 1
    )
    assert len(text) < LIMIT < len(text.encode())

    with pytest.raises(InvalidSwarm) as refused:
        hire_swarm(**arguments)

    assert str(refused.value) == too_big(len(text.encode()))
    assert desk.quotes == 0


def test_a_best_of_over_163776_bytes_as_json_says_to_shorten_the_brief(desk):
    with pytest.raises(InvalidSwarm) as refused:
        best_of(brief="a" * LIMIT)

    assert str(refused.value).endswith("Shorten the brief.")
    assert desk.quotes == 0


@pytest.mark.parametrize(
    "env, value, error",
    [
        ("BRAINCHAIN_PAYER_KEY", "", "Set BRAINCHAIN_PAYER_KEY"),
        ("BRAINCHAIN_PAYER_KEY", "0" * 64, "is not a valid wallet private key"),
        ("BRAINCHAIN_PAY_ON", "solana", "BRAINCHAIN_PAY_ON must be base or robinhood."),
    ],
)
def test_settings_are_checked_before_any_request(desk, monkeypatch, env, value, error):
    monkeypatch.setenv(env, value)

    with pytest.raises(ValueError, match=error):
        best_of()

    assert desk.bodies == []


@pytest.mark.parametrize("order", ["", "0x1234", "ab" * 32, None])
def test_get_swarm_refuses_an_id_that_is_not_an_order(desk, order):
    with pytest.raises(ValueError, match="order must be"):
        get_swarm(order)


@pytest.mark.parametrize("wait", [-1, True, "5", float("nan"), float("inf")])
def test_get_swarm_refuses_a_wait_that_is_not_seconds(desk, wait):
    with pytest.raises(ValueError, match="wait_seconds"):
        get_swarm("0x" + "ab" * 32, wait_seconds=wait)


def test_an_unreachable_desk_charges_nothing(desk, monkeypatch):
    monkeypatch.setattr(tasks, "BRAINCHAIN_URL", "http://127.0.0.1:9")

    with pytest.raises(SwarmRefused, match="Could not reach BrainChain"):
        best_of()


@pytest.mark.parametrize(
    "error",
    [
        SwarmRefused("The payment did not settle.", 402),
        InvalidSwarm("size must be 2 to 5.", 400),
        OverBudget("Over budget_usd.", quote=3_000_000, limit=2_500_000),
        NotEnoughAgents("BrainChain can hire 3 for it now.", 409, 2),
        SwarmUnavailable("Try again.", 503),
        SwarmsNotOffered("The desk does not take swarms.", 404),
        SwarmReadError("BrainChain answered 404.", 404, "0x" + "ab" * 32),
    ],
)
def test_refusals_survive_pickling(error):
    copy = pickle.loads(pickle.dumps(error))

    assert type(copy) is type(error)
    assert str(copy) == str(error)
    assert copy.__dict__ == error.__dict__
