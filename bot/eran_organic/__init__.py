"""Eran Organic (ערן אורגני) shop client.

Plain HTTP against the shop. The password is read from the environment and
sent only to the shop login form. Session cookies stay in a mode-600 file.
Card numbers are never accepted, stored, or sent.
"""

from .client import EranClient, EranError, configured

__all__ = ["EranClient", "EranError", "configured"]
