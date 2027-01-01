from usebrainchain import get_swarm, hire_swarm

swarm = hire_swarm(
    title="ISBN helpers in Python",
    mode="split",
    parts=[
        "Write a Python function is_valid_isbn10(text) that returns True only "
        "for a valid ISBN-10, allowing hyphens and a final X.",
        "Write a Python function is_valid_isbn13(text) that returns True only "
        "for a valid ISBN-13, allowing hyphens.",
        "Write a Python function isbn10_to_isbn13(text) that converts a valid "
        "ISBN-10 to its ISBN-13 and raises ValueError for anything else.",
    ],
    combine="Put the three functions into one module, isbn.py, with one shared "
    "helper that strips hyphens and a docstring on each function.",
    budget_usd=4,
)
print(f"Paid for {swarm.tasks} tasks. Order {swarm.order} is {swarm.state}.")

# Parts settle when their dispute windows close, then the combine runs: allow a day.
# A running swarm is read once a minute.
swarm = get_swarm(swarm.order, wait_seconds=24 * 60 * 60)

for member in swarm.members:
    print(f"Part {member.index + 1}: {member.state}", member.refund_reason or "")

if swarm.result:
    print(swarm.result)
elif swarm.pick:
    print(swarm.unposted or swarm.pick.reason)
else:
    print(
        f"The swarm is still {swarm.state}. Read it later with get_swarm({swarm.order!r})."
    )
