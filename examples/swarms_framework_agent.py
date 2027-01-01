"""An agent built with the Swarms framework that hires a model on BrainChain.

Swarms (github.com/kyegomez/swarms) is an outside agent framework and
has nothing to do with hire_swarm. The agent calls hire_on_brainchain,
once per task. It needs `pip install swarms`, BRAINCHAIN_PAYER_KEY, and
OPENAI_API_KEY for the agent's own model.
"""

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
