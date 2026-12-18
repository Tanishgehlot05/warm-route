"""Request states, shared by the DynamoDB store (AWS) and the in-memory store (local)."""
from datetime import datetime, timezone

SEARCHING = "SEARCHING"                  # looking for the next shelter to hold
AWAITING = "AWAITING_OPERATOR"           # space held, operator asked to confirm
CONFIRMED = "CONFIRMED"                  # operator said yes; volunteer has a destination
ARRIVED = "ARRIVED"                      # handoff complete
NEEDS_COORDINATOR = "NEEDS_COORDINATOR"  # every candidate failed; a human takes over


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
