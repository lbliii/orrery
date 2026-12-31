"""Tests for enhanced sky vitals 24h traffic sparkline and honest homepage display."""

from __future__ import annotations

import json

from chirp.testing import TestClient

from sky.vitals import SkyVitalsStore


def test_hourly_24h_buckets_rolling_invocations() -> None:
    now = 1_750_000_000.0
    store = SkyVitalsStore(clock=lambda: now)
    # Current hour (bucket 23): 2 calls
    store.record_invocation('resolve_name', timestamp=now - 60)
    store.record_invocation('gaze_match', timestamp=now - 120)
    # 3 hours ago (bucket 20): 1 call
    store.record_invocation('gaze_match', timestamp=now - 3 * 3600 - 10)
    # 23 hours ago (bucket 0): 1 call
    store.record_invocation('gaze_match', timestamp=now - 23 * 3600 - 10)
    # 25 hours ago (pruned)
    store.record_invocation('gaze_match', timestamp=now - 25 * 3600)

    snap = store.snapshot()
    buckets = snap['activity']['hourly_24h']
    assert len(buckets) == 24
    assert sum(buckets) == 4
    assert buckets[23] == 2
    assert buckets[20] == 1
    assert buckets[0] == 1


async def test_homepage_shows_hourly_traffic_and_honest_copy(example_app) -> None:
    async with TestClient(example_app) as client:
        vitals_resp = await client.get('/api/sky/vitals')
        assert vitals_resp.status == 200
        payload = json.loads(vitals_resp.text)
        assert len(payload['activity']['hourly_24h']) == 24

        home = await client.get('/')
        assert home.status == 200
        assert 'data-metric="invocations_1h"' in home.text
        assert 'data-metric="hourly_24h"' in home.text
        assert home.text.count('class="vitals-bar"') == 24
        # No fabricated top_resolved_7d when recording is off
        assert 'data-metric="top_resolved_7d"' not in home.text
        # Must never imply outside users or paid calls
        low = home.text.lower()
        assert 'active users' not in low
        assert 'paying customers' not in low
        assert 'paid calls' not in low
