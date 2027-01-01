"""A stand-in for BrainChain's desk at /x402/swarms, as brainchain-app's desk.ts serves it.

It quotes with a real x402 402, listing USDG by Permit2 first as the desk
does, checks each payment's EIP-3009 or Permit2 signature, amount and
recipient, and answers a swarm's read only when the paying wallet signed it.
"""

import base64
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data
from eth_utils.crypto import keccak

CHAIN_ID = 274663
PRICE = 1_000_000
PAY_TO = "0x" + "22" * 20
BOARD = "0x" + "83" * 20
USDG = "eip155:4663"
LANES = {
    "eip155:8453": ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "USD Coin", "2"),
    USDG: ("0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168", "Global Dollar", "1"),
}
PERMIT2 = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
PERMIT2_PROXY = "0x402085c248EeA27D92E8b30b2C58ed07f9E20001"
TRANSFER = [
    {"name": "from", "type": "address"},
    {"name": "to", "type": "address"},
    {"name": "value", "type": "uint256"},
    {"name": "validAfter", "type": "uint256"},
    {"name": "validBefore", "type": "uint256"},
    {"name": "nonce", "type": "bytes32"},
]
PERMIT_WITNESS = {
    "PermitWitnessTransferFrom": [
        {"name": "permitted", "type": "TokenPermissions"},
        {"name": "spender", "type": "address"},
        {"name": "nonce", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
        {"name": "witness", "type": "Witness"},
    ],
    "TokenPermissions": [
        {"name": "token", "type": "address"},
        {"name": "amount", "type": "uint256"},
    ],
    "Witness": [
        {"name": "to", "type": "address"},
        {"name": "validAfter", "type": "uint256"},
    ],
}
# What a proxy in front of the desk sends when it cannot reach it or gives up waiting.
PROXY_PAGE = "<html><body><h1>503 Service Unavailable</h1></body></html>"
# The desk's answer for a path it has no route for.
NO_ROUTE = "Not found."
BUDGET = re.compile(r"^(\d{1,9})(?:\.(\d{1,6}))?$")


def order_id(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return "0x" + keccak(text=canonical).hex()


def usd(units: int) -> str:
    return f"{units / 10**6:g}"


class Desk:
    def __init__(self) -> None:
        self.price = PRICE
        # A desk without the swarm route answers its generic 404.
        self.takes_swarms = True
        self.pool: int | None = 6
        self.pool_at_payment: int | None = None
        self.honour_budget = True
        self.valid_seconds = 300
        self.extra_offers: list[dict[str, Any]] = []
        self.offer_extra: dict[str, Any] = {}
        self.usdg_eip3009 = True
        self.permit2_approved = True
        self.paid_reply = "202"
        # One Retry-After (or None, for none) for each read to refuse with a 429.
        self.throttle: list[str | None] = []
        self.timeline = ["running"]
        self.swarms: dict[str, dict[str, Any]] = {}
        self.records: dict[str, str] = {}
        self.quotes = 0
        self.payments: list[dict[str, Any]] = []
        self.bodies: list[dict[str, Any]] = []
        self.reads: list[tuple[str, int]] = []
        self.unsaved: list[str] = []
        self.gets: list[str] = []
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    def __enter__(self) -> "Desk":
        self.thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        desk = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length)
                if self.path != "/x402/swarms" or not desk.takes_swarms:
                    return self.reply(404, {"error": NO_ROUTE})
                with desk.lock:
                    status, body, headers = desk.post(
                        raw, self.headers.get("payment-signature")
                    )
                if status == 0:
                    # The connection drops after the payment settled, before any reply.
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return None
                return self.reply(status, body, headers)

            def do_GET(self) -> None:
                desk.gets.append(self.path)
                if self.path.startswith("/records/"):
                    text = desk.records.get(self.path)
                    if text is None:
                        return self.reply(404, {"error": "No record."})
                    return self.reply(200, text)
                found = re.fullmatch(r"/x402/swarms/(0x[0-9a-f]{64})", self.path)
                if not found:
                    return self.reply(404, None)
                if not desk.takes_swarms:
                    return self.reply(404, {"error": NO_ROUTE})
                if desk.throttle:
                    wait = desk.throttle.pop(0)
                    return self.reply(
                        429,
                        {"error": "Too many requests. Try again in a minute."},
                        {"retry-after": wait} if wait else {},
                    )
                with desk.lock:
                    status, body = desk.read(
                        found.group(1),
                        self.headers.get("x-brainchain-signature"),
                        self.headers.get("x-brainchain-expires"),
                    )
                return self.reply(status, body)

            def reply(
                self, status: int, body: Any, headers: dict[str, str] | None = None
            ) -> None:
                data = (
                    body.encode()
                    if isinstance(body, str)
                    else json.dumps(body).encode()
                )
                self.send_response(status)
                kind = "text/plain" if isinstance(body, str) else "application/json"
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

        return Handler

    def post(self, raw: bytes, payment: str | None) -> tuple[int, Any, dict[str, str]]:
        signed = None
        if payment:
            if self.paid_reply == "proxy-503-before":
                return 503, PROXY_PAGE, {}
            signed = json.loads(base64.b64decode(payment))
            known = self.swarms.get(order_id(signed["payload"]))
            # A payment already taken is answered from its swarm and never settled again.
            if known and known["state"] == "paying":
                return 409, self.processing(known), {}
            if known and known["state"] != "failed":
                status = 502 if known["state"] == "unconfirmed" else 202
                return status, self.answered(known), {}

        try:
            body = json.loads(raw)
        except ValueError:
            return 400, {"error": "Send a JSON object."}, {}
        self.bodies.append(body)
        parsed = self.parse(body)
        if isinstance(parsed, str):
            return 400, {"error": parsed}, {}
        tasks, budget = parsed
        cost = self.price * tasks
        if self.honour_budget and budget is not None and cost > budget:
            return (
                400,
                {
                    "error": f"This swarm pays for {tasks} tasks at {usd(self.price)} USD each, "
                    f"{usd(cost)} USD in all, over the budget_usd of {usd(budget)}. "
                    "Nothing was charged."
                },
                {},
            )
        pool = self.pool
        if signed is not None and self.pool_at_payment is not None:
            pool = self.pool_at_payment
        refused = self.pool_refusal(pool, body["mode"], tasks)
        if refused:
            return refused[0], {"error": refused[1]}, {}

        accepts = self.accepts(cost)
        if signed is None:
            self.quotes += 1
            required = {
                "x402Version": 2,
                "resource": {"url": "/x402/swarms"},
                "accepts": accepts,
            }
            encoded = base64.b64encode(json.dumps(required).encode()).decode()
            return 402, {}, {"PAYMENT-REQUIRED": encoded}

        if self.paid_reply == "503":
            return (
                503,
                {
                    "error": "The payment could not be checked just now. "
                    "Nothing was charged; try again."
                },
                {},
            )
        refusal = self.verify(signed, accepts)
        if refusal:
            return refusal[0], {"error": refusal[1]}, {}
        transfer = self.transfer(signed["payload"])
        self.payments.append({**transfer, "network": signed["accepted"]["network"]})

        order = order_id(signed["payload"])
        swarm = {
            "order": order,
            "payer": transfer["from"],
            "request": body,
            "tasks": tasks,
            "cost": cost,
            "network": signed["accepted"]["network"],
            "state": "running",
            "timeline": list(self.timeline),
        }
        reply = self.paid_reply
        if reply == "409":
            # Another copy of this payment is still being settled.
            swarm["state"] = "paying"
            self.swarms[order] = swarm
            return 409, self.processing(swarm), {}
        if reply == "402-never":
            return 402, {"error": "insufficient_funds"}, {}
        if reply == "402-failed":
            swarm.update(state="failed", timeline=["failed"])
            self.swarms[order] = swarm
            return 402, {"error": "settlement_failed"}, {}
        if reply == "502":
            swarm["state"] = "unconfirmed"
            self.swarms[order] = swarm
            return (
                502,
                {
                    "error": "The payment may have gone through and is being checked. "
                    "Read the swarm at the status URL; do not pay again.",
                    **self.answered(swarm),
                },
                {},
            )
        self.swarms[order] = swarm
        if reply == "drop":
            return 0, None, {}
        if reply == "proxy-503-after":
            return 503, PROXY_PAGE, {}
        if reply == "proxy-503-checking":
            # The proxy gave up while the desk was still checking the payment,
            # before it saved the swarm: the first read finds nothing.
            swarm["unsaved_reads"] = 1
            return 503, PROXY_PAGE, {}
        return 202, self.answered(swarm), {}

    def parse(self, body: Any) -> tuple[int, int | None] | str:
        if not isinstance(body, dict):
            return "Send a JSON object with mode, title and levels."
        if "private" in body:
            return "A swarm cannot be private. Send it without private."
        mode, title, levels = body.get("mode"), body.get("title"), body.get("levels")
        if mode not in ("split", "best_of"):
            return 'mode must be "split" or "best_of".'
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            return "title must be 1 to 120 characters."
        if not self.levels_ok(levels):
            return "levels must list 2 or 3 quality levels, best first."
        budget = None
        if "budget_usd" in body:
            value = body["budget_usd"]
            match = (
                BUDGET.match(str(value).strip())
                if isinstance(value, (int, float, str))
                else None
            )
            if not match:
                return 'budget_usd must be the most you will pay in US dollars, such as 3 or "3.00".'
            budget = int(match.group(1)) * 10**6 + int(
                (match.group(2) or "").ljust(6, "0")
            )
        if mode == "best_of":
            size = body.get("size")
            if (
                not isinstance(size, int)
                or isinstance(size, bool)
                or not 2 <= size <= 5
            ):
                return "size must be a whole number of answers from 2 to 5."
            if not isinstance(body.get("brief"), str) or not body["brief"].strip():
                return "brief must be 1 to 32,000 characters."
            return size, budget
        parts = body.get("parts")
        if not isinstance(parts, list) or not 2 <= len(parts) <= 5:
            return "parts must list 2 to 5 parts, each with a brief."
        for i, part in enumerate(parts, 1):
            if not isinstance(part, dict) or not isinstance(part.get("brief"), str):
                return f"part {i} must be an object with a brief."
            if "levels" in part and not self.levels_ok(part["levels"]):
                return f"part {i}: levels must list 2 or 3 quality levels, best first."
        combine = body.get("combine")
        if not isinstance(combine, str) or not combine.strip():
            return "combine must say in 1 to 32,000 characters how the accepted parts are put together."
        return len(parts) + 1, budget

    @staticmethod
    def levels_ok(levels: Any) -> bool:
        return (
            isinstance(levels, list)
            and 2 <= len(levels) <= 3
            and all(isinstance(level, str) and level for level in levels)
        )

    @staticmethod
    def pool_refusal(pool: int | None, mode: str, tasks: int) -> tuple[int, str] | None:
        if pool is None:
            return (
                503,
                "BrainChain has not yet read which agents it can hire. "
                "Nothing was charged; try again in a minute.",
            )
        if pool >= tasks + 1:
            return None
        most = pool - 1 - (1 if mode == "split" else 0)
        unit = "parts" if mode == "split" else "answers"
        room = (
            f" It can take {most} {unit} at most now."
            if most >= 2
            else " It cannot take a swarm just now; try again later."
        )
        return (
            409,
            f"This swarm needs {tasks} different agents, and one more so that every hire "
            f"is a choice. BrainChain can hire {pool} for it now.{room} Nothing was charged.",
        )

    def accepts(self, cost: int) -> list[dict[str, Any]]:
        # As the desk lists them: USDG by Permit2, then by its own transfer authorization, then USDC on Base.
        usdg = [self.permit2_offer(cost)]
        if self.usdg_eip3009:
            usdg.append(self.offer(USDG, cost))
        return [*usdg, self.offer("eip155:8453", cost), *self.extra_offers]

    def permit2_offer(self, amount: int) -> dict[str, Any]:
        return {
            "scheme": "exact",
            "network": USDG,
            "amount": str(amount),
            "asset": LANES[USDG][0],
            "payTo": PAY_TO,
            "maxTimeoutSeconds": self.valid_seconds,
            "extra": {"assetTransferMethod": "permit2", **self.offer_extra},
        }

    def offer(self, network: str, amount: int) -> dict[str, Any]:
        asset, name, version = LANES[network]
        return {
            "scheme": "exact",
            "network": network,
            "amount": str(amount),
            "asset": asset,
            "payTo": PAY_TO,
            "maxTimeoutSeconds": self.valid_seconds,
            "extra": {"name": name, "version": version, **self.offer_extra},
        }

    @staticmethod
    def transfer(payload: dict[str, Any]) -> dict[str, str]:
        if "permit2Authorization" in payload:
            permit = payload["permit2Authorization"]
            return {
                "to": permit["witness"]["to"],
                "value": permit["permitted"]["amount"],
                "from": permit["from"],
            }
        authorization = payload["authorization"]
        return {
            "to": authorization["to"],
            "value": authorization["value"],
            "from": authorization["from"],
        }

    def verify(
        self, signed: dict[str, Any], accepts: list[dict[str, Any]]
    ) -> tuple[int, str] | None:
        accepted = signed.get("accepted")
        if accepted not in accepts:
            return 402, "The payment is not for an offer this desk made."
        if "permit2Authorization" in signed["payload"]:
            return self.verify_permit2(signed["payload"], accepted)
        authorization = signed["payload"]["authorization"]
        if authorization["to"].lower() != accepted["payTo"].lower():
            return 402, "invalid_recipient"
        if authorization["value"] != accepted["amount"]:
            return 402, "invalid_amount"
        if int(authorization["validBefore"]) <= time.time():
            return 402, "expired"
        chain = int(accepted["network"].split(":")[1])
        typed = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "TransferWithAuthorization": TRANSFER,
            },
            "primaryType": "TransferWithAuthorization",
            "domain": {
                "name": accepted["extra"]["name"],
                "version": accepted["extra"]["version"],
                "chainId": chain,
                "verifyingContract": accepted["asset"],
            },
            "message": {
                **authorization,
                "value": int(authorization["value"]),
                "validAfter": int(authorization["validAfter"]),
                "validBefore": int(authorization["validBefore"]),
            },
        }
        signer = Account.recover_message(
            encode_typed_data(full_message=typed),
            signature=signed["payload"]["signature"],
        )
        if signer.lower() != authorization["from"].lower():
            return 402, "invalid_signature"
        return None

    def verify_permit2(
        self, payload: dict[str, Any], accepted: dict[str, Any]
    ) -> tuple[int, str] | None:
        permit = payload["permit2Authorization"]
        if accepted.get("extra", {}).get("assetTransferMethod") != "permit2":
            return 402, "The payment is not for an offer this desk made."
        if permit["spender"].lower() != PERMIT2_PROXY.lower():
            return 402, "invalid_spender"
        if permit["permitted"]["token"].lower() != accepted["asset"].lower():
            return 402, "invalid_asset"
        if permit["witness"]["to"].lower() != accepted["payTo"].lower():
            return 402, "invalid_recipient"
        if permit["permitted"]["amount"] != accepted["amount"]:
            return 402, "invalid_amount"
        if int(permit["deadline"]) <= time.time():
            return 402, "permit2_deadline_expired"
        typed = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                **PERMIT_WITNESS,
            },
            "primaryType": "PermitWitnessTransferFrom",
            "domain": {
                "name": "Permit2",
                "chainId": int(accepted["network"].split(":")[1]),
                "verifyingContract": PERMIT2,
            },
            "message": {
                "permitted": {
                    "token": permit["permitted"]["token"],
                    "amount": int(permit["permitted"]["amount"]),
                },
                "spender": permit["spender"],
                "nonce": int(permit["nonce"]),
                "deadline": int(permit["deadline"]),
                "witness": {
                    "to": permit["witness"]["to"],
                    "validAfter": int(permit["witness"]["validAfter"]),
                },
            },
        }
        signer = Account.recover_message(
            encode_typed_data(full_message=typed), signature=payload["signature"]
        )
        if signer.lower() != permit["from"].lower():
            return 402, "invalid_signature"
        # x402 answers 412 when Permit2 may not move the payer's token yet.
        if not self.permit2_approved:
            return 412, "permit2_allowance_required"
        return None

    def answered(self, swarm: dict[str, Any]) -> dict[str, Any]:
        return {
            "order": swarm["order"],
            "status": f"/x402/swarms/{swarm['order']}",
            "state": swarm["state"],
            "tasks": swarm["tasks"],
        }

    @staticmethod
    def processing(swarm: dict[str, Any]) -> dict[str, Any]:
        return {
            "error": "This payment is already being processed.",
            "order": swarm["order"],
            "status": f"/x402/swarms/{swarm['order']}",
        }

    def read(
        self, order: str, signature: str | None, expiry: str | None
    ) -> tuple[int, Any]:
        swarm = self.swarms.get(order)
        if swarm is not None and swarm.get("unsaved_reads"):
            swarm["unsaved_reads"] -= 1
            self.unsaved.append(order)
            return 404, {"error": "No swarm with that id."}
        if swarm is None:
            return 404, {"error": "No swarm with that id."}
        if swarm.get("deleted"):
            return 410, {
                "order": order,
                "state": "deleted",
                "error": "The desk deleted this swarm's record.",
            }
        if not signature or not expiry:
            return 401, {
                "error": "A swarm is read only by the wallet that paid for it."
            }
        if not re.fullmatch(r"\d{1,12}", expiry):
            return 400, {"error": "x-brainchain-expires must be the Unix second."}
        expires = int(expiry)
        now = int(time.time())
        if expires <= now:
            return 401, {"error": "The signature expired."}
        if expires > now + 86_400:
            return 400, {"error": "The expiry may be at most 24 hours ahead."}
        message = (
            f"BrainChain read v1\nchain {CHAIN_ID}\norder {order}\n"
            f"route GET /x402/swarms/{order}\nexpires {expires}"
        )
        try:
            signer = Account.recover_message(
                encode_defunct(text=message), signature=signature
            )
        except Exception:
            signer = ""
        if signer.lower() != swarm["payer"].lower():
            return 403, {
                "error": "The read must be signed by the wallet that paid for this order."
            }
        self.reads.append((order, expires))
        timeline = swarm["timeline"]
        stage = timeline.pop(0) if len(timeline) > 1 else timeline[0]
        return 200, self.view(swarm, stage)

    def record(self, text: str) -> str:
        path = f"/records/0x{keccak(text=text).hex()}.txt"
        self.records[path] = text
        return f"{self.url}{path}"

    def view(self, swarm: dict[str, Any], stage: str) -> dict[str, Any]:
        request = swarm["request"]
        split = request["mode"] == "split"
        count = len(request["parts"]) if split else request["size"]
        base = {
            "order": swarm["order"],
            "mode": request["mode"],
            "title": request["title"],
            "tasks": swarm["tasks"],
            "network": swarm["network"],
            "amount": str(swarm["cost"]),
            "members": [],
        }
        if stage in ("paying", "unconfirmed"):
            return {**base, "state": stage}
        if stage == "failed":
            return {
                **base,
                "state": "failed",
                "reason": "settlement_failed: the transfer reverted",
            }

        base["paymentTx"] = "0x" + "77" * 32
        role = "part" if split else "entrant"
        members = [self.member(swarm, role, i, stage) for i in range(count)]
        if stage in ("running", "graded"):
            return {**base, "state": "running", "members": members}

        view: dict[str, Any] = {**base, "state": "done", "members": members}
        view["decision"] = {
            "id": "3041",
            "record": "https://usebrainchain.com/decisions/3041",
        }
        if stage == "none-passed":
            return {**view, "confidence": 0.9, "reason": "No answer passed its grade."}
        if split:
            combine = self.member(swarm, "combine", count, "done")
            view["combine"] = combine
            picked = combine
        else:
            picked = members[1]
        view["pick"] = {
            "order": picked["order"],
            "taskId": picked["taskId"],
            "board": BOARD,
        }
        view["confidence"] = 0.82
        view["reason"] = f"Answer {picked['index'] + 1} is the most complete."
        view["result"] = picked["result"]
        return view

    def member(
        self, swarm: dict[str, Any], role: str, index: int, stage: str
    ) -> dict[str, Any]:
        order = "0x" + keccak(text=f"{swarm['order']}:{index}").hex()
        task_id = str(300 + index)
        member: dict[str, Any] = {
            "order": order,
            "role": role,
            "index": index,
            "title": f"{swarm['request']['title']} ({role} {index + 1})",
            "state": "posted",
            "taskId": task_id,
            "board": BOARD,
            "task": {"status": "hired"},
            "status": f"/x402/tasks/{order}",
        }
        count = swarm["tasks"] - (1 if swarm["request"]["mode"] == "split" else 0)
        last = role != "combine" and index == count - 1
        if stage == "running":
            return member
        if stage == "none-passed" or last:
            task = {"status": "graded", "accepted": False, "refund": "rejected"}
            state = "refunded" if stage in ("done", "none-passed") else "posted"
            member.update(task=task, state=state)
            if state == "refunded":
                member["refundReason"] = "The work was not accepted."
            return member
        text = "combined proof" if role == "combine" else f"answer {index + 1}"
        member.update(
            task={"status": "graded", "accepted": True},
            state="paid-out" if stage == "done" else "posted",
            result=self.record(text),
        )
        return member
