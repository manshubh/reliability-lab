"""What an SLO promises, in words for somebody who has never seen its file."""

from lab_slos.files import Freshness, Latency, Slo


def promise(slo: Slo) -> str:
    """The promise in its own words, with the number that they leave out."""
    match slo.indicator:
        case Latency(threshold_ms=limit):
            return f"{slo.promise.removesuffix('.')} (within {limit} ms)."
        case Freshness(threshold_seconds=limit):
            return f"{slo.promise.removesuffix('.')} (within {limit} s)."
    return slo.promise
