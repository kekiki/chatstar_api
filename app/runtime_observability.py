"""Low-overhead, per-worker diagnostics for memory and call action volume."""
import asyncio
import logging
import os
from pathlib import Path
from typing import Literal

from app.logging_config import log_event

RealtimeCallAction = Literal['status', 'accept', 'decline', 'end', 'join', 'warmup', 'mediaReady', 'paymentApplied']

logger = logging.getLogger('app.runtime')
_PROC_STATUS = Path('/proc/self/status')
_MEMORY_FIELDS = {b'VmRSS': 'rss_bytes', b'VmHWM': 'peak_rss_bytes'}
_ACTION_FIELDS = {
    'status': 'rtc_status_count',
    'accept': 'rtc_accept_count',
    'decline': 'rtc_decline_count',
    'end': 'rtc_end_count',
    'join': 'rtc_join_count',
    'warmup': 'rtc_warmup_count',
    'mediaReady': 'rtc_media_ready_count',
    'paymentApplied': 'rtc_payment_applied_count',
}
_action_counts = dict.fromkeys(_ACTION_FIELDS, 0)


def count_realtime_call_action(action: RealtimeCallAction) -> None:
    if action in _action_counts:
        _action_counts[action] += 1


def _process_memory() -> dict[str, int]:
    try:
        lines = _PROC_STATUS.read_bytes().splitlines()
    except OSError:
        # Still report action counts when procfs is unavailable (e.g. on macOS).
        return {}
    memory = {}
    for line in lines:
        name, _, raw = line.partition(b':')
        field = _MEMORY_FIELDS.get(name)
        if field:
            parts = raw.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1] == b'kB':
                memory[field] = int(parts[0]) * 1024
    return memory


async def monitor_runtime(interval_seconds: float = 30) -> None:
    loop = asyncio.get_running_loop()
    previous = loop.time()
    while True:
        now = loop.time()
        # The router and this task share the event loop; there is no await while draining.
        counts = {_ACTION_FIELDS[action]: count for action, count in _action_counts.items()}
        for action in _action_counts:
            _action_counts[action] = 0
        log_event(logger, logging.INFO, 'app.runtime_sample', pid=os.getpid(),
                  window_seconds=round(now - previous, 2), **_process_memory(), **counts)
        previous = now
        await asyncio.sleep(interval_seconds)
