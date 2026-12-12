"""Cube LLM uses the same Relay.fast model for every subject."""
from .school import REGISTRY

SOL = "gpt-6.2-sol"
ROUTES = dict.fromkeys(REGISTRY, (SOL,))


def models_for(subject, text, difficulty=1, visual=False, kind="general"):
    return (SOL,)
