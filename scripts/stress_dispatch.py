"""Assessment workload entry point; see simulator.py for all options."""
import asyncio
from pathlib import Path

from simulator import main

if __name__ == '__main__':
    asyncio.run(main({'orders': 300, 'riders': 100, 'customers': 300,
                      'duration_seconds': 120, 'drain_seconds': 60,
                      'output': Path('work/stress-dispatch-report.json')}))
