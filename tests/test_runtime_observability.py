import asyncio
import json
import logging
import os
from typing import get_args

import pytest

from app import runtime_observability as runtime
from app.logging_config import AppLogFormatter


def test_linux_memory_reading_is_optional_and_converts_to_bytes(monkeypatch, tmp_path):
    status = tmp_path / 'status'
    monkeypatch.setattr(runtime, '_PROC_STATUS', status)
    assert runtime._process_memory() == {}

    status.write_bytes(b'Name:\tuvicorn\nVmRSS:\t123 kB\nVmHWM:\t456 kB\nVmSize:\t999 kB\n')
    assert runtime._process_memory() == {'rss_bytes': 123 * 1024, 'peak_rss_bytes': 456 * 1024}

    status.write_bytes(b'VmRSS:\tunknown\nVmHWM:\t456 bytes\n')
    assert runtime._process_memory() == {}


def test_monitor_emits_structured_memory_and_resets_counts_each_window(monkeypatch, tmp_path):
    actions = get_args(runtime.RealtimeCallAction)
    status = tmp_path / 'status'
    status.write_bytes(b'VmRSS:\t123 kB\nVmHWM:\t456 kB\n')
    monkeypatch.setattr(runtime, '_PROC_STATUS', status)
    monkeypatch.setattr(runtime, '_action_counts', dict.fromkeys(actions, 0))
    samples = []

    async def scenario():
        sampled = asyncio.Event()

        class Capture(logging.Handler):
            def emit(self, record):
                samples.append(json.loads(self.format(record)))
                if len(samples) == 1:
                    for action in actions:
                        runtime.count_realtime_call_action(action)
                    runtime.count_realtime_call_action('status')
                    runtime.count_realtime_call_action('untrusted-action')
                elif len(samples) == 3:
                    sampled.set()

        capture = Capture()
        capture.setFormatter(AppLogFormatter(as_json=True))
        logger = logging.Logger('app.runtime', level=logging.INFO)
        logger.addHandler(capture)
        monkeypatch.setattr(runtime, 'logger', logger)

        task = asyncio.create_task(runtime.monitor_runtime(interval_seconds=0.01))
        try:
            await asyncio.wait_for(sampled.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    fields = {
        'rtc_accept_count', 'rtc_decline_count', 'rtc_end_count', 'rtc_join_count', 'rtc_media_ready_count',
        'rtc_payment_applied_count', 'rtc_status_count', 'rtc_warmup_count',
    }
    for i, sample in enumerate(samples):
        assert sample['event'] == 'app.runtime_sample'
        assert sample['pid'] == os.getpid()
        assert sample['rss_bytes'] == 123 * 1024
        assert sample['peak_rss_bytes'] == 456 * 1024
        assert sample['window_seconds'] >= 0
        assert set(sample) == fields | {'event', 'pid', 'rss_bytes', 'peak_rss_bytes', 'window_seconds',
                                        'timestamp', 'level', 'logger'}
        for field in fields:
            assert sample[field] == (2 if field == 'rtc_status_count' else 1) * (i == 1)
