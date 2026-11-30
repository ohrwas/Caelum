"""Caelum: a read-only scanner for Kalshi daily temperature markets.

It reads public weather and market data, estimates a probability for every
temperature range, and ranks the contracts whose price looks wrong. It never
logs in to Kalshi and never places orders.
"""

__version__ = "0.2.0"
