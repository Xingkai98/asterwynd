"""Bounded recursive self-improvement (RSI) playbook evolution.

This package intentionally does not eagerly import ``engine``/``evaluation``/``cli``
so ``agent.loop`` can import ``agent.rsi.context`` without a circular dependency.
"""
