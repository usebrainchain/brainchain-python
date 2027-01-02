import base64
import json
import os
import re
import threading
import time
from typing import Any

import requests
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils.crypto import keccak
from x402 import x402ClientSync
from x402.http import x402HTTPClientSync
from x402.mechanisms.evm.exact.register import register_exact_evm_client

BRAINCHAIN_URL = "https://brain.usebrainchain.com"

TASK_PATH = "/x402/tasks"

# BrainChain's own chain, which a signed read of an order names.
BRAINCHAIN_CHAIN_ID = 274663

BRAINCHAIN_PAYMENTS = {
    "base": (
        "eip155:8453",
        "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "USDC on Base",
    ),
    "robinhood": (
        "eip155:4663",
        "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168",
        "USDG on Robinhood Chain",
    ),
}

UNFUNDED = ("insufficient_funds", "insufficient_balance")

DEFAULT_LEVELS = [
    "Does everything the brief asks, correctly and completely",
    "Does what the brief asks, correctly, with at most minor gaps",
    "Misses part of what the brief asks, or gets something wrong",
]

POLL_SECONDS = 10

# Room for this machine's clock to run ahead of the chain's when a signed payment expires.
CLOCK_SKEW_SECONDS = 60

# How long one signed read of an order lasts; BrainChain takes at most a day.
READ_VALID_SECONDS = 600

NOT_TEXT = "title and brief must be text and levels a list of text, in valid UTF-8."

REFUND_NOTES = {
    "refunding": "The payment is being refunded to the paying wallet.",
    "refunded": "The payment was refunded to the paying wallet.",
    "refund-failed": "The refund failed: write to "
    "hello@usebrainchain.com with the order id.",
}

_orders: dict[tuple[str, bytes], dict[str, Any]] = {}
_task_locks: dict[tuple[str, bytes], threading.Lock] = {}
_registry_lock = threading.Lock()


def hire_on_brainchain(
    title: str,
    brief: str,
    levels: list[str] | None = None,
) -> str:
    """Hire a model on BrainChain for a task and return the accepted result.

    If the work is not accepted, the payment is refunded. Each
    task costs 1 USDC on Base or 1 USDG on Robinhood Chain. Briefs
    and accepted results are public, so never put secrets or private
    data in a brief.

    Args:
        title: One line naming the deliverable, up to 120 characters.
        brief: What to produce, with every fact the model needs, up to
            32,000 characters. The whole task must fit in 64,000 bytes
            as JSON. The hired model cannot browse.
        levels: Two or three quality levels, best first, each up to 200
            characters. With three, the work is accepted at the second
            level or better; with two, only at the first. Defaults to
            three general levels.

    Returns:
        A JSON string. When the work is accepted it holds accepted true
        and the result, or result_url when the text could not be read.
        When it is not, accepted false and the reason. When the outcome
        is not known yet, pending true: call again with the same
        arguments to keep waiting. A paid order is kept in this process,
        so an identical call never pays again. A refusal before payment
        holds error and charged false; an error without charged means the
        wallet may have been charged, so call again with the same
        arguments.
    """
    try:
        config = _config()
    except ValueError as error:
        return json.dumps({"error": str(error), "charged": False})

    if levels is None:
        levels = DEFAULT_LEVELS

    try:
        return json.dumps(_hire(config, title, brief, levels))
    except Exception as error:
        # The agent can act on a returned error; a raise may end its run.
        return json.dumps(
            {
                "error": str(error),
                "message": "The wallet may have been charged. Call again "
                "with the same arguments in this process: that never pays twice.",
            }
        )


def _hire(
    config: dict[str, Any], title: str, brief: str, levels: list[str]
) -> dict[str, Any]:
    task = {"title": title, "brief": brief, "levels": levels}
    try:
        # Raw UTF-8 keeps a non-English brief inside the byte limit.
        body = json.dumps(task, ensure_ascii=False).encode()
    except (TypeError, ValueError):
        return {"error": NOT_TEXT, "charged": False}

    key = (config["network"], body)

    with _registry_lock:
        task_lock = _task_locks.setdefault(key, threading.Lock())

    with task_lock:
        posted = _orders.get(key)
        if posted is None:
            posted = _post_task(config, body)
            if "order" not in posted:
                return posted
            _orders[key] = posted

    try:
        outcome = _wait_for_outcome(posted, config["payer_key"], config["wait_seconds"])
    except Exception as error:
        return {
            "pending": True,
            "error": str(error),
            "order": posted["order"],
            "status_url": f"{BRAINCHAIN_URL}{TASK_PATH}/{posted['order']}",
            "message": "The outcome could not be read. Call again "
            "with the same arguments in this process to keep waiting.",
        }

    if outcome.get("charged") is False:
        with task_lock:
            # A stale reader must not remove a replacement order.
            if _orders.get(key) is posted:
                _orders.pop(key)

    return outcome


def _config() -> dict[str, Any]:
    pay_on = _setting("BRAINCHAIN_PAY_ON", "base").lower()
    payer_key = _setting("BRAINCHAIN_PAYER_KEY", "")
    max_price = _setting("BRAINCHAIN_MAX_PRICE_UNITS", "1000000")
    wait_seconds = _setting("BRAINCHAIN_WAIT_SECONDS", "600")

    if pay_on not in BRAINCHAIN_PAYMENTS:
        raise ValueError("BRAINCHAIN_PAY_ON must be base or robinhood.")
    if not payer_key:
        raise ValueError("Set BRAINCHAIN_PAYER_KEY to the paying wallet's private key.")
    if not re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", payer_key):
        raise ValueError(
            "BRAINCHAIN_PAYER_KEY must be a 32-byte hex private key, with or without 0x."
        )
    if not max_price.isdigit() or int(max_price) <= 0:
        raise ValueError(
            "BRAINCHAIN_MAX_PRICE_UNITS must be a positive whole "
            "number of base units, such as 1000000 for 1 USDC."
        )
    if not wait_seconds.isdigit():
        raise ValueError(
            "BRAINCHAIN_WAIT_SECONDS must be a whole number of seconds, 0 or more."
        )

    network, asset, token = BRAINCHAIN_PAYMENTS[pay_on]

    return {
        "network": network,
        "asset": asset,
        "token": token,
        "payer_key": payer_key,
        "max_price": int(max_price),
        "wait_seconds": int(wait_seconds),
    }


def _setting(name: str, default: str) -> str:
    """Blank values count as unset."""
    return (os.getenv(name) or "").strip() or default


def _post_task(config: dict[str, Any], body: bytes) -> dict[str, Any]:
    url = f"{BRAINCHAIN_URL}{TASK_PATH}"

    try:
        challenge = _post(url, body, {}, timeout=30)
    except requests.RequestException as error:
        return {
            "error": "Could not reach BrainChain "
            f"({type(error).__name__}), so nothing was charged.",
            "charged": False,
        }

    if challenge.status_code != 402:
        return {"error": _error_text(challenge), "charged": False}

    try:
        offer = _offer(challenge, config)
        headers, order, payer = _sign_payment(challenge, config)
        expires = _valid_until(headers)
    except Exception as error:
        # Nothing has been sent yet.
        return {"error": str(error), "charged": False}

    posted: dict[str, Any] = {"order": order, "expires": expires, "settled": False}

    try:
        response = _post(url, body, headers, timeout=120)
    except Exception:
        return posted

    # A 400 comes before the payment is settled. A 402 can also answer a
    # settlement BrainChain could not confirm and still holds as an order.
    refused = response.status_code == 400 or (
        response.status_code == 402 and _never_charged(order, config["payer_key"])
    )
    if refused:
        refusal = _error_text(response)
        if any(code in refusal for code in UNFUNDED):
            price = int(offer["amount"]) / 10**6
            refusal = (
                f"The paying wallet {payer} holds less than the "
                f"{price:g} {config['token']} this task costs."
            )
        return {"error": refusal, "charged": False}

    # BrainChain answers 202 only once the payment has settled.
    posted["settled"] = response.status_code == 202

    return posted


def _never_charged(order: str, payer_key: str, path: str = TASK_PATH) -> bool:
    """Whether BrainChain holds no order for the payment, or gave it up."""
    status, view = _read_order(order, payer_key, path)

    return (status == 404 and "error" in view) or (
        status == 200 and view.get("state") == "failed"
    )


def _post(
    url: str, body: bytes, headers: dict[str, str], timeout: int
) -> requests.Response:
    return requests.post(
        url,
        data=body,
        headers={"content-type": "application/json", **headers},
        timeout=timeout,
        allow_redirects=False,
    )


def _sign_payment(
    challenge: requests.Response,
    config: dict[str, Any],
    quote: dict[str, Any] | None = None,
) -> tuple[dict[str, str], str, str]:
    """Sign a payment for the challenge, capped at BRAINCHAIN_MAX_PRICE_UNITS.

    Given a quote, the signature pays exactly that offer: the cap is its
    amount, and no other recipient, asset or amount can be chosen.
    """
    try:
        account = Account.from_key(config["payer_key"])
    except (TypeError, ValueError) as error:
        raise ValueError(
            "BRAINCHAIN_PAYER_KEY is not a valid wallet private key."
        ) from error
    cap = str(config["max_price"]) if quote is None else quote["amount"]
    client = x402ClientSync(lambda version, offers: _pick(offers))
    register_exact_evm_client(client, account, networks=config["network"])
    client.set_spend_controls(
        {
            "allowed_assets": [
                {
                    "network": config["network"],
                    "asset": config["asset"],
                    "max_amount_per_payment": cap,
                }
            ]
        }
    )
    if quote is not None:
        client.register_policy(
            lambda version, offers: [o for o in offers if _is_quote(o, quote)]
        )

    http_client = x402HTTPClientSync(client)
    required = http_client.get_payment_required_response(challenge.headers.get)
    headers = http_client.encode_payment_signature_header(
        client.create_payment_payload(required)
    )

    signed = _signed(headers)
    if quote is not None and not _pays_quote(signed, quote):
        raise ValueError("The signed payment does not match BrainChain's quote.")

    return headers, _order_id(signed["payload"]), account.address


def _signed(headers: dict[str, str]) -> dict[str, Any]:
    """The payment a signed payment header carries."""
    signed: dict[str, Any] = json.loads(base64.b64decode(next(iter(headers.values()))))

    return signed


def _valid_until(headers: dict[str, str]) -> int:
    """When the signed payment expires, in Unix seconds, as the payment itself says."""
    payload = _signed(headers).get("payload") or {}
    authorization = payload.get("authorization") or {}
    permit = payload.get("permit2Authorization") or {}
    until = str(authorization.get("validBefore", permit.get("deadline", "")))
    if not until.isdigit():
        raise ValueError(
            "The signed payment does not say when it expires, so it was not sent."
        )

    return int(until)


def _expired(posted: dict[str, Any]) -> bool:
    """Whether the signed payment has expired, so BrainChain can no longer take it."""
    expires: int = posted["expires"]

    return time.time() > expires + CLOCK_SKEW_SECONDS


def _is_quote(offer: Any, quote: dict[str, Any]) -> bool:
    return bool(
        offer.scheme == quote["scheme"]
        and offer.network == quote["network"]
        and offer.asset.lower() == quote["asset"].lower()
        and offer.pay_to.lower() == quote["payTo"].lower()
        and offer.get_amount() == quote["amount"]
        and (offer.extra or {}) == (quote.get("extra") or {})
    )


def _pays_quote(signed: dict[str, Any], quote: dict[str, Any]) -> bool:
    """Whether the signed transfer itself, not only the offer it names, pays the quote."""
    accepted = signed.get("accepted") or {}
    payload = signed.get("payload") or {}
    asset = quote["asset"].lower()
    pay_to = quote["payTo"].lower()
    amount = quote["amount"]

    if not (
        accepted.get("network") == quote["network"]
        and str(accepted.get("asset", "")).lower() == asset
        and str(accepted.get("payTo", "")).lower() == pay_to
        and accepted.get("amount") == amount
    ):
        return False

    # BrainChain settles a payload by Permit2 whenever it carries a Permit2 authorization.
    if "authorization" in payload and "permit2Authorization" not in payload:
        authorization = payload["authorization"] or {}
        return bool(
            str(authorization.get("to", "")).lower() == pay_to
            and str(authorization.get("value", "")) == amount
        )
    if "permit2Authorization" in payload and "authorization" not in payload:
        permit = payload["permit2Authorization"] or {}
        permitted = permit.get("permitted") or {}
        witness = permit.get("witness") or {}
        return bool(
            str(permitted.get("token", "")).lower() == asset
            and str(permitted.get("amount", "")) == amount
            and str(witness.get("to", "")).lower() == pay_to
        )

    return False


def _order_id(payload: dict[str, Any]) -> str:
    """Name an order as BrainChain does: the hash of the signed payment."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )

    return "0x" + keccak(text=canonical).hex()


def _offer(challenge: requests.Response, config: dict[str, Any]) -> dict[str, Any]:
    """Pick the offer to pay and check its price against the cap."""
    offer = _exact_offer(challenge, config)

    if int(offer["amount"]) > config["max_price"]:
        raise ValueError(
            f"BrainChain asks {offer['amount']} base units of "
            f"{config['token']}, above BRAINCHAIN_MAX_PRICE_UNITS "
            f"({config['max_price']})."
        )

    return offer


def _exact_offer(
    challenge: requests.Response, config: dict[str, Any], paid_for: str = "tasks"
) -> dict[str, Any]:
    """The exact offer on the configured chain and token that the payment would take."""
    try:
        required = json.loads(base64.b64decode(challenge.headers["PAYMENT-REQUIRED"]))
        offers = [
            offer
            for offer in required["accepts"]
            if offer["scheme"] == "exact"
            and offer["network"] == config["network"]
            and offer["asset"].lower() == config["asset"].lower()
            and int(offer["amount"]) > 0
        ]
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("BrainChain's payment request could not be read.") from error

    if not offers:
        raise ValueError(f"BrainChain does not take {config['token']} for {paid_for}.")

    offer: dict[str, Any] = _pick(offers)

    return offer


def _pick(offers: list[Any]) -> Any:
    """Prefer an offer that needs no on-chain approval."""
    for offer in offers:
        extra = (
            offer.get("extra")
            if isinstance(offer, dict)
            else getattr(offer, "extra", None)
        )
        if (extra or {}).get("assetTransferMethod") != "permit2":
            return offer

    return offers[0]


def _wait_for_outcome(
    posted: dict[str, Any], payer_key: str, wait_seconds: int
) -> dict[str, Any]:
    status_url = f"{BRAINCHAIN_URL}{TASK_PATH}/{posted['order']}"
    reference = {"order": posted["order"], "status_url": status_url}
    deadline = time.monotonic() + wait_seconds

    while True:
        status, view = _read_order(posted["order"], payer_key)
        outcome = _outcome(view) if status == 200 and view else None

        if outcome:
            return {**outcome, **reference}

        if status == 410:
            return {
                "deleted": True,
                "message": "BrainChain deleted this order's data, at the "
                "paying wallet's request or once its retention ran out. "
                "The task's records on chain stay.",
                **reference,
            }

        # The read is signed with the paying key, so a refusal will not pass by waiting.
        if status in (401, 403):
            raise RuntimeError(f"BrainChain answered {status}: {view.get('error')}")

        # BrainChain saves an order before settling it; a host's own 404 proves nothing.
        unrecorded = status == 404 and "error" in view and not posted["settled"]
        if unrecorded and _expired(posted):
            return {
                "accepted": False,
                "charged": False,
                "reason": "BrainChain never recorded the payment and "
                "it has expired, so nothing was charged.",
                **reference,
            }

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            waiting_on = (
                "BrainChain is still working on the task."
                if status == 200 and view and view.get("state") != "unconfirmed"
                else "BrainChain has not confirmed the payment yet."
            )
            return {
                "pending": True,
                "message": f"{waiting_on} Call again with the same "
                "arguments to keep waiting.",
                **reference,
            }

        time.sleep(min(POLL_SECONDS, remaining))


def _outcome(view: dict[str, Any]) -> dict[str, Any] | None:
    state = view.get("state")
    task = view.get("task")
    if not isinstance(task, dict):
        task = {}

    if state == "failed":
        return {
            "accepted": False,
            "charged": False,
            "reason": "The payment did not settle, so nothing was "
            "charged and no task was posted.",
        }

    if view.get("result"):
        return _accepted(str(view["result"]), view.get("taskId"))

    if state in REFUND_NOTES or task.get("status") == "refunded":
        reason = view.get("refundReason") or "The work was not accepted."
        note = REFUND_NOTES.get(str(state), REFUND_NOTES["refunding"])
        return {"accepted": False, "reason": f"{reason} {note}"}

    if task.get("accepted") is False:
        return {
            "accepted": False,
            "reason": "The work was not accepted. The payment is "
            "refunded when the dispute window closes, unless a ruling "
            "overturns the grade.",
        }

    return None


def _accepted(result_url: str, task_id: Any) -> dict[str, Any]:
    reply = {"accepted": True, "task_id": task_id}

    # A result can link a worker's own URL; only BrainChain's is read.
    if result_url.startswith(f"{BRAINCHAIN_URL}/records/"):
        try:
            response = requests.get(result_url, timeout=30, allow_redirects=False)
            if response.status_code == 200:
                return {**reply, "result": response.text}
        except requests.RequestException:
            return {**reply, "result_url": result_url}

    return {**reply, "result_url": result_url}


def _read_order(
    order: str, payer_key: str, path: str = TASK_PATH
) -> tuple[int, dict[str, Any]]:
    response = _signed_get(order, payer_key, path)
    if response is None:
        return 0, {}

    return response.status_code, _json_body(response)


def _signed_get(
    order: str, payer_key: str, path: str = TASK_PATH
) -> requests.Response | None:
    """Read an order as the wallet that paid: BrainChain answers it to that wallet alone."""
    try:
        return requests.get(
            f"{BRAINCHAIN_URL}{path}/{order}",
            headers=_signed_read(order, payer_key, path),
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException:
        return None


def _signed_read(order: str, payer_key: str, path: str = TASK_PATH) -> dict[str, str]:
    """Sign a read of the order with the paying wallet (EIP-191), valid for READ_VALID_SECONDS."""
    order = order.lower()
    expires = int(time.time()) + READ_VALID_SECONDS
    message = (
        f"BrainChain read v1\nchain {BRAINCHAIN_CHAIN_ID}\norder {order}\n"
        f"route GET {path}/{order}\nexpires {expires}"
    )
    signed = Account.from_key(payer_key).sign_message(encode_defunct(text=message))

    return {
        "x-brainchain-signature": "0x" + bytes(signed.signature).hex(),
        "x-brainchain-expires": str(expires),
    }


def _error_text(response: requests.Response) -> str:
    error = _json_body(response).get("error") or response.text[:200]

    return f"BrainChain answered {response.status_code}: {error}"


def _json_body(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}

    return body if isinstance(body, dict) else {}
