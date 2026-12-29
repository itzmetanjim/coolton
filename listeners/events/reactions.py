"""reaction_added: a reaction can fire a trigger set on that message (agent.triggers), and
a :pushpin: can pin a message in its thread (agent.thread_pins). Needs the app's
`reaction_added` bot event (manifest.json)."""

from slack_sdk import WebClient


def handle_reaction_added(client: WebClient, event: dict):
    from agent import thread_pins, triggers

    triggers.on_reaction(client, event)
    thread_pins.on_reaction(client, event)
