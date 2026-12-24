"""Compatibility entry point. Prefer scripts/simulator.py for configurable runs."""
import asyncio

from simulator import main

if __name__ == "__main__":
    asyncio.run(main())
