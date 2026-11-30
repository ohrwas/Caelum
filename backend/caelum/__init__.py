"""Caelum: a read-only scanner for Kalshi and Polymarket daily temperature markets.

It reads public weather and market data, estimates a probability for every
temperature range, backtests that against real historical prices, and ranks the
contracts whose price looks wrong. It never logs in to a venue or places orders.
"""

__version__ = "0.3.0"
