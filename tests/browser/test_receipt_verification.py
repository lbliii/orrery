"""Synthetic receipt UI states; no external receipt services."""

from __future__ import annotations

import json
import secrets

import pytest

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host


@pytest.mark.browser
@pytest.mark.issue(589)
@pytest.mark.parametrize('motion', ['reduce', 'no-preference'])
def test_receipt_verification(motion, monkeypatch):
    # Public synthetic signing fixture, shared only by this local test host.
    monkeypatch.setenv('ORRERY_WORLD_TIME_PRIVATE_KEY', secrets.token_hex(32))
    if not _browser_enabled():
        pytest.skip('set ORRERY_BROWSER_ACCEPTANCE=1')
    playwright = pytest.importorskip('playwright.sync_api')
    with _local_host() as origin, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={'width': 390, 'height': 844}, reduced_motion=motion)
            # The browser exercises only the local host, including font fallbacks.
            page.route('https://**/*', lambda route: route.abort())
            page.goto(origin + '/receipts')
            field = page.get_by_label('Envelope JSON')
            submit = page.get_by_role('button', name='Check signature')
            status = page.locator('[data-receipt-status]')
            clear = page.get_by_role('button', name='Clear', exact=True)
            playwright.expect(submit).to_be_enabled()
            playwright.expect(submit).to_be_in_viewport(ratio=1)
            assert submit.evaluate("el => getComputedStyle(el).backgroundColor") != (
                clear.evaluate("el => getComputedStyle(el).backgroundColor")
            )
            called = page.request.post(origin + '/stars/world-time/mcp',
                headers={'mcp-protocol-version': '2025-06-18'}, data={
                    'jsonrpc': '2.0', 'id': 589, 'method': 'tools/call',
                    'params': {'name': 'answer', 'arguments': {}},
                })
            assert called.status == 200
            envelope = json.dumps(
                json.loads(called.json()['result']['content'][0]['text'])['envelope_wire']
            )
            field.fill(envelope)
            submit.click()
            playwright.expect(status).to_have_attribute('data-state', 'verified')
            field.fill(envelope.replace('orrery-world-time-1', 'unsupported-synthetic-key'))
            playwright.expect(status).to_have_attribute('data-state', 'unchecked')
            page.get_by_role('button', name='Clear', exact=True).click()
            calls = []
            reply = {'verified': True}

            def check(route):
                if route.request.method == 'GET':
                    route.fulfill(json={'csrf_token': 'synthetic-token'})
                    return
                calls.append(route.request.post_data)
                route.fulfill(json=reply)

            page.route('**/receipts/check', check)
            playwright.expect(status).to_have_attribute('data-state', 'unchecked')
            field.fill('{"synthetic":9007199254740993}')
            assert calls == []
            field.press('Tab')
            playwright.expect(submit).to_be_focused()
            submit.press('Enter')
            playwright.expect(status).to_have_attribute('data-state', 'verified')
            verified_color = status.evaluate("el => getComputedStyle(el).color")
            assert calls == ['{"synthetic":9007199254740993}']
            assert status.evaluate('el => el.classList.contains("is-sealed")')
            if motion == 'reduce':
                assert status.evaluate('el => getComputedStyle(el).animationName') == 'none'
            field.fill('{"synthetic":"edited"}')
            playwright.expect(status).to_have_attribute('data-state', 'unchecked')
            assert not status.evaluate('el => el.classList.contains("is-sealed")')
            for result, expected in [({'verified': False}, 'invalid'),
                                     ({'verified': 'true'}, 'unavailable'),
                                     ({}, 'unavailable')]:
                reply = result
                submit.click()
                playwright.expect(status).to_have_attribute('data-state', expected)
            field.fill('malformed')
            count = len(calls)
            submit.click()
            playwright.expect(status).to_have_attribute('data-state', 'malformed')
            assert status.evaluate("el => getComputedStyle(el).color") != verified_color
            assert len(calls) == count
            page.unroute('**/receipts/check')
            page.route('**/receipts/check', lambda route: route.fulfill(status=503))
            field.fill('{}')
            submit.click()
            playwright.expect(status).to_have_attribute('data-state', 'unavailable')
            page.unroute('**/receipts/check')
            delayed = []
            page.route('**/receipts/check', lambda route: (
                route.fulfill(json={'csrf_token': 'synthetic-token'})
                if route.request.method == 'GET' else delayed.append(route)
            ))
            with page.expect_request(
                lambda r: r.method == 'POST' and r.url.endswith('/receipts/check')
            ):
                submit.click()
            field.fill('{"new":true}')
            playwright.expect(status).to_have_attribute('data-state', 'unchecked')
            for route in delayed:
                route.fulfill(json={'verified': True})
            page.wait_for_timeout(100)
            playwright.expect(status).to_have_attribute('data-state', 'unchecked')
            with page.expect_request(
                lambda r: r.method == 'POST' and r.url.endswith('/receipts/check')
            ):
                submit.click()
            page.get_by_role('button', name='Clear', exact=True).click()
            playwright.expect(field).to_have_value('')
            delayed[-1].fulfill(json={'verified': True})
            page.wait_for_timeout(100)
            playwright.expect(status).to_have_attribute('data-state', 'unchecked')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert page.evaluate('localStorage.length + sessionStorage.length') == 0
            page.goto(origin + '/connect')
            page.go_back()
            playwright.expect(page.get_by_label('Envelope JSON')).to_have_value('')

            no_script = browser.new_context(java_script_enabled=False)
            plain = no_script.new_page()
            plain.route('https://**/*', lambda route: route.abort())
            plain.goto(origin + '/receipts')
            playwright.expect(plain.get_by_text('Keep private receipts local.')).to_be_visible()
            for name in ('Check signature', 'Clear'):
                disabled = plain.get_by_role('button', name=name, exact=True)
                playwright.expect(disabled).to_be_disabled()
                playwright.expect(disabled).to_have_css('cursor', 'not-allowed')
            no_script.close()
        finally:
            browser.close()
