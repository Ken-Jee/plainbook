import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import tempfile

from playwright.sync_api import sync_playwright, expect
import native_identity as identity


def worker_renewal(playwright, binary, out):
    from tests.test_push import Rfc8291AndVapid as Keys
    with tempfile.TemporaryDirectory(prefix='session-worker-') as temporary:
        app = identity.Installation(Path(temporary), binary=binary)
        data = app.root/'data'
        data.mkdir()
        (data/'vapid-public.txt').write_text(Keys.AS_PUBLIC)
        browser = None
        try:
            app.start()
            bank_before = hashlib.sha256((app.root/'bank.sqlite').read_bytes()).hexdigest()
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            page.goto(app.base)
            page.locator('#pin').fill(identity.PASSWORD)
            page.locator('#login button[type=submit]').click()
            expect(page.locator('#login')).to_have_count(0)
            page.evaluate('async () => { await navigator.serviceWorker.ready; }')
            cookie = '; '.join(item['name']+'='+item['value'] for item in context.cookies())
            old_endpoint = 'https://web.push.apple.com/synthetic-session-old'
            subscription = {'endpoint': 'https://web.push.apple.com/synthetic-session-new',
                            'keys': {'p256dh': Keys.UA_PUBLIC, 'auth': Keys.AUTH}}
            app.api('POST', '/api/push/subscribe', {'subscription': {**subscription, 'endpoint': old_endpoint},
                                                  'device': 'Synthetic old'}, cookie=cookie)
            worker = context.service_workers[0]
            proof = worker.evaluate('''async ({oldEndpoint, subscription}) => {
                const requests = [], pending = [];
                const originalFetch = self.fetch.bind(self);
                self.fetch = async (path, options = {}) => {
                    const url = new URL(path, self.location.href);
                    if (url.origin !== self.location.origin) throw Error('external request refused by fixture');
                    const response = await originalFetch(path, options);
                    requests.push({path: url.pathname, method: options.method || 'GET',
                        has_request_token: new Headers(options.headers || {}).has('X-CSRF-Token'), status: response.status,
                        cache_control: response.headers.get('Cache-Control'), allow_origin: response.headers.get('Access-Control-Allow-Origin')});
                    return response;
                };
                Object.defineProperty(Object.getPrototypeOf(self.registration), 'pushManager', {
                    configurable: true, get() { return {subscribe: async () => ({toJSON: () => subscription})}; }
                });
                const event = new Event('pushsubscriptionchange');
                Object.defineProperty(event, 'oldSubscription', {value: {endpoint: oldEndpoint}});
                Object.defineProperty(event, 'waitUntil', {value: promise => pending.push(promise)});
                self.dispatchEvent(event); await Promise.all(pending);
                const keys = await caches.keys(), cached = [];
                for (const key of keys) for (const request of await (await caches.open(key)).keys()) cached.push(new URL(request.url).pathname);
                return {requests, api_cached: cached.some(path => path.startsWith('/api/'))};
            }''', {'oldEndpoint': old_endpoint, 'subscription': subscription})
            writes = [row for row in proof['requests'] if row['method'] == 'POST']
            assert [(row['path'], row['status']) for row in writes] == [('/api/push/unsubscribe', 200), ('/api/push/subscribe', 200)]
            assert all(row['has_request_token'] for row in writes)
            bootstraps = [row for row in proof['requests'] if row['path'] == '/api/session']
            assert len(bootstraps) == 2
            assert all(row['cache_control'] == 'no-store' and row['allow_origin'] is None for row in bootstraps)
            assert not proof['api_cached']
            assert app.sql('SELECT endpoint,device FROM push_subscriptions') == [(subscription['endpoint'], 'renewed')]
            assert hashlib.sha256((app.root/'bank.sqlite').read_bytes()).hexdigest() == bank_before
            proof.update(synthetic_event=True, synthetic_push_manager=True, external_push_delivery_tested=False,
                         bank_unchanged=True, old_endpoint_removed=True, new_endpoint_saved=True)
            (out/'worker-proof.json').write_text(json.dumps(proof, indent=2))
            context.close()
        finally:
            if browser:
                browser.close()
            app.stop()


def run(binary, out):
    out.mkdir(parents=True, exist_ok=True)
    records = []
    with sync_playwright() as playwright:
        for engine, width, theme in itertools.product(('chromium', 'webkit'), (390, 440, 1280), ('light', 'dark')):
            cell = f'{engine}-{width}-{theme}'
            with tempfile.TemporaryDirectory(prefix='session-browser-') as temporary:
                app = identity.Installation(Path(temporary), binary=binary)
                browser = None
                try:
                    app.start()
                    launch = {'headless': True}
                    if engine == 'webkit' and os.environ.get('WEBKIT_TEST_EXECUTABLE'):
                        launch['executable_path'] = os.environ['WEBKIT_TEST_EXECUTABLE']
                    browser = getattr(playwright, engine).launch(**launch)
                    context = browser.new_context(viewport={'width': width, 'height': 844},
                                                  color_scheme=theme, service_workers='block')
                    page = context.new_page()
                    errors, writes, captures = [], [], []
                    page.on('pageerror', lambda error: errors.append(str(error)))

                    def observe(req):
                        if req.method in ('POST', 'PATCH', 'DELETE', 'PUT') and '/api/' in req.url:
                            writes.append({'path': req.url.split(app.base, 1)[-1],
                                           'method': req.method,
                                           'has_request_token': bool(req.headers.get('x-csrf-token'))})

                    page.on('request', observe)
                    page.goto(app.base+'/#/recurring')
                    page.locator('#pin').fill(identity.PASSWORD)
                    page.locator('#login button[type=submit]').click()
                    page.get_by_role('button', name='Add a bill', exact=True).first.click()
                    form = page.locator('#bill-form')
                    form.locator('[name=label]').fill('Synthetic browser obligation')
                    form.locator('[name=amount]').fill('12.37')
                    form.locator('[name=cadence]').select_option(label='Every month')
                    form.locator('[name=next_date]').fill('2030-06-21')
                    form.locator('[type=submit]').click()
                    expect(form).to_have_count(0)
                    cookie = '; '.join(item['name']+'='+item['value'] for item in context.cookies())
                    bills = app.api('GET', '/api/recurring', cookie=cookie)['bills']
                    saved = next(row for row in bills if row['label'] == 'Synthetic browser obligation')
                    assert saved['amount_cents'] == 1237 and saved['next_date'] == '2030-06-21'
                    page.reload()
                    page.get_by_role('button', name='Add a bill', exact=True).first.click()
                    form = page.locator('#bill-form')
                    form.locator('[name=label]').fill('Synthetic retry obligation')
                    form.locator('[name=amount]').fill('4.29')
                    form.locator('[name=cadence]').select_option(label='Every month')
                    form.locator('[name=next_date]').fill('2030-06-22')
                    page.route('**/api/session', lambda route: route.fulfill(status=404, json={'error': 'Synthetic older bootstrap'}))
                    with page.expect_response(lambda response: response.url == app.base+'/api/bills' and response.request.method == 'POST') as refused:
                        form.locator('[type=submit]').click()
                    assert refused.value.status == 403
                    expect(form.locator('[data-form-error]')).to_have_text("Bill not saved. Your entries are kept. Select Save to try again.")
                    expect(form.locator('[name=label]')).to_have_value('Synthetic retry obligation')
                    expect(form.locator('[name=amount]')).to_have_value('4.29')
                    expect(form.locator('[name=next_date]')).to_have_value('2030-06-22')
                    expect(form.locator('[data-form-error]')).to_be_in_viewport(ratio=1)
                    expect(form.locator('[type=submit]')).to_be_in_viewport(ratio=1)
                    expect(form).to_be_visible()
                    assert app.api('GET', '/api/recurring', cookie=cookie)['bills'] == bills
                    image = out/(cell+'-refused-save.png')
                    page.screenshot(path=str(image))
                    captures.append({'file': image.name, 'sha256': hashlib.sha256(image.read_bytes()).hexdigest()})
                    page.unroute('**/api/session')
                    form.locator('[type=submit]').click()
                    expect(form).to_have_count(0)
                    after = app.api('GET', '/api/recurring', cookie=cookie)['bills']
                    assert len(after) == len(bills)+1
                    assert next(row for row in after if row['label'] == 'Synthetic retry obligation')['amount_cents'] == 429
                    page.locator('#settings-btn').click()
                    page.route('**/api/session', lambda route: route.fulfill(status=200, json={'csrf_required': True, 'csrf_token': ''}))
                    logout_writes_before = sum(row['path'] == '/api/logout' for row in writes)
                    page.locator('[data-act=logout]').click()
                    expect(page.locator('#sheet-root [data-form-error]')).to_have_text("Sign out didn't finish. You're still signed in. Select Sign out to try again.")
                    assert sum(row['path'] == '/api/logout' for row in writes) == logout_writes_before
                    expect(page.locator('#sheet-root [data-form-error]')).to_be_in_viewport(ratio=1)
                    expect(page.locator('[data-act=logout]')).to_be_in_viewport(ratio=1)
                    expect(page.locator('[data-act=logout]')).to_be_visible()
                    assert app.request('GET', '/api/me', cookie=cookie)[0] == 200
                    image = out/(cell+'-refused-logout.png')
                    page.screenshot(path=str(image))
                    captures.append({'file': image.name, 'sha256': hashlib.sha256(image.read_bytes()).hexdigest()})
                    page.unroute('**/api/session')
                    page.locator('[data-act=logout]').click()
                    expect(page.locator('#login')).to_be_visible()
                    assert app.request('GET', '/api/me', cookie=cookie)[0] == 401
                    page.locator('#pin').fill(identity.PASSWORD)
                    page.locator('#login button[type=submit]').click()
                    expect(page.locator('#login')).to_have_count(0)
                    page.locator('#settings-btn').click()
                    expired_cookie = '; '.join(item['name']+'='+item['value'] for item in context.cookies())
                    app.api('POST', '/api/logout', {}, cookie=expired_cookie)
                    page.locator('[data-act=logout]').click()
                    expect(page.locator('#login')).to_be_visible()
                    expect(page.locator('#sheet-root .sheet')).to_have_count(0)
                    page.evaluate('''async () => {
                        await Promise.all(document.getAnimations().filter(animation =>
                            Number.isFinite(animation.effect.getComputedTiming().endTime))
                            .map(animation => animation.finished.catch(() => {})));
                    }''')
                    image = out/(cell+'-expired-session.png')
                    page.screenshot(path=str(image))
                    captures.append({'file': image.name, 'sha256': hashlib.sha256(image.read_bytes()).hexdigest()})
                    assert any(item['path'] == '/api/bills' and item['has_request_token'] for item in writes)
                    assert any(item['path'] == '/api/bills' and not item['has_request_token'] for item in writes)
                    assert not errors, errors
                    context.close()
                    records.append({'engine': engine, 'width': width, 'theme': theme,
                                    'service_workers': 'blocked for deterministic network fault injection',
                                    'writes': writes, 'errors': errors, 'captures': captures,
                                    'saved_cents': [1237, 429], 'refused_save_no_change': True,
                                    'refused_save_retained_inputs': {'label': 'Synthetic retry obligation', 'amount': '4.29', 'next_date': '2030-06-22'},
                                    'refused_logout_boundary': 'malformed session bootstrap rejected before logout dispatch',
                                    'refused_logout_keeps_session': True, 'logout_revoked': True,
                                    'expired_session_closes_settings': True})
                finally:
                    if browser:
                        browser.close()
                    app.stop()
        worker_renewal(playwright, binary, out)
    (out/'manifest.json').write_text(json.dumps(records, indent=2))
    print(json.dumps({'cells': len(records), 'captures': sum(len(row['captures']) for row in records), 'exit': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    parser.add_argument('out', type=Path)
    args = parser.parse_args()
    run(str(Path(args.binary).resolve()), args.out)
