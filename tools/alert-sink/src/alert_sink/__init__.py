"""Records when each alert was delivered.

Prometheus knows when an alert started firing, but not when somebody could
first have known. This is the receiver at the end of the alert path: every
notification Alertmanager sends is stored with the time it arrived.
"""
