"""What an SLO promises, in words for somebody who has never seen its file.

A burn rate of 100 tells a stranger nothing. That every order was late does.
"""

from lab_slos.alerts import allowed
from lab_slos.files import Availability, Freshness, Latency, Slo

# What the users of each journey ask for. A new one goes by its name until it is in here.
_REQUESTS = {
    "browse": "requests to browse",
    "place-order": "requests to place an order",
    "view-order": "requests to look up an order",
}


def promise(slo: Slo) -> str:
    """The promise in its own words, with the number that they leave out."""
    match slo.indicator:
        case Latency(threshold_ms=limit):
            return f"{slo.promise.removesuffix('.')} (within {limit} ms)."
        case Freshness(threshold_seconds=limit):
            return f"{slo.promise.removesuffix('.')} (within {limit} s)."
    return slo.promise


def asked(slo: Slo) -> str:
    """What is counted: orders, or the requests of a journey."""
    if isinstance(slo.indicator, Freshness):
        return "orders"
    return _REQUESTS.get(slo.journey, f"requests for {slo.journey}")


def kept(slo: Slo) -> str:
    """What becomes of the good ones."""
    match slo.indicator:
        case Availability():
            return "are answered without an error"
        case Latency(threshold_ms=limit):
            return f"are answered within {limit} ms"
        case Freshness(threshold_seconds=limit):
            return f"are completed within {limit} s"


def broken(slo: Slo) -> str:
    """What became of the bad ones."""
    match slo.indicator:
        case Availability():
            return "failed"
        case Latency(threshold_ms=limit):
            return f"took over {limit} ms"
        case Freshness(threshold_seconds=limit):
            return f"weren't completed within {limit} s"


def share(slo: Slo, burn: float) -> float:
    """How much of it goes wrong at this burn rate. If 1% may, then 100 is all of it."""
    return burn * float(allowed(slo))
