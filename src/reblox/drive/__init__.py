"""Bounded keyboard input driver (sends ordinary key events to the target's window).

Memory access elsewhere in this package is read-only; this package only synthesises keyboard
input, never touches process memory, and has hard guardrails (see runner.py).
"""
