"""Nyxus Control Board v2: mission-control cockpit and 32-inch wall dashboard.

It reads the live board through the `nyx-board --json` CLI. It never opens
board.db. The only writes it can make go through actions.py: the real
`nyx-board` Owner commands, each confirmed by the Owner with the board's
own one-time code.
"""

__version__ = "2.0.0"
