"""Backward-compatible exports for peer_comm cases (data lives in rsi.bank)."""

from ..bank.peer_comm_p1 import PEER_COMM_CASES as PEER_COMM_CASES
from ..bank.peer_comm_p1 import PEER_COMM_P1_CASES as PEER_COMM_P1_CASES

__all__ = ["PEER_COMM_CASES", "PEER_COMM_P1_CASES"]
