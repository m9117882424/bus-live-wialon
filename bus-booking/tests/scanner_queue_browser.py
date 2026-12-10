"""Offline boarding acceptance with real Chromium, a fresh profile and loopback SQLite.

Run: python tests/scanner_queue_browser.py (requires Playwright and Chromium).
Set CHROMIUM_PATH to use an existing Chromium executable.
"""
from io import BytesIO
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import requests
from cryptography.fernet import Fernet
from PIL import Image
from playwright.sync_api import expect, sync_playwright
import zxingcpp

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = 'SyntheticQueueTest123'
OWNER, OTHER = 'original_driver', 'other_driver'
MANUAL, ROUND_TRIP, CONTROL = '950001', '950002', '950003'
KNOWN_ACK, UNCACHED_ACK, MISSING, UNBOOKED = '950004', '950005', '950006', '950007'
RECORD_PATH = '/bus/api/scanner/boardings'


def seed(origin):
    auth = ('admin', PASSWORD)
    requests.put(origin + '/bus/api/admin/settings', auth=auth,
                 json={'hours': 48, 'offline_boarding': True}, timeout=5).raise_for_status()

    def post(path, payload, admin=False):
        response = requests.post(origin + '/bus/api/' + path, json=payload,
                                 auth=auth if admin else None, timeout=5)
        response.raise_for_status()
        return response.json()

    driver = post('admin/drivers', {'login': OWNER, 'display_name': OWNER,
                                    'password': PASSWORD}, admin=True)
    post('admin/drivers', {'login': OTHER, 'display_name': OTHER, 'password': PASSWORD}, admin=True)
    departure = datetime.now(ZoneInfo('Europe/Istanbul')) + timedelta(minutes=5)
    returning = departure + timedelta(minutes=5)
    post('admin/routes', {'name': 'Browser fixture', 'origin': 'Камп', 'destination': 'Магазин',
                          'direction': 'both', 'forward_time': departure.strftime('%H:%M'),
                          'reverse_time': returning.strftime('%H:%M'), 'capacity': 20}, admin=True)
    routes = requests.get(origin + '/bus/api/admin/routes', auth=auth, timeout=5).json()
    rid = next(route['id'] for route in routes if route['name'] == 'Browser fixture')
    round_trip_url = None
    for card in (MANUAL, CONTROL, KNOWN_ACK, ROUND_TRIP):
        payload = {'card': card, 'date': departure.date().isoformat(), 'forward': rid}
        if card == ROUND_TRIP:
            payload.update(reverse=rid, reverse_date=returning.date().isoformat())
        booked = post('book', payload)
        if card == ROUND_TRIP:
            round_trip_url = booked['url']
    generic = post('find-booking', {'card': ROUND_TRIP})['items'][0]
    return driver['id'], origin + round_trip_url, origin + generic['url'], rid, departure.date().isoformat()


def log_in(page, login):
    if page.locator('#loginPanel').is_hidden():
        page.locator('#pinBtn').click()
    page.locator('#loginInput').fill(login)
    page.locator('#loginPassword').fill(PASSWORD)
    page.locator('#loginBtn').click()
    expect(page.locator('#loginPanel')).to_be_hidden()
    expect(page.locator('#driverStatus')).to_contain_text(login)


def manual_scan(page, card):
    page.locator('#manualInput').fill(card)
    page.locator('#manualBtn').click()


def scanner_positions(page):
    return {button: page.locator('#' + button).bounding_box() for button in ('scanBtn', 'passBtn')}


def assert_scanner_positions(page, expected):
    for button, position in scanner_positions(page).items():
        assert position is not None
        for axis in ('x', 'y'):
            assert abs(position[axis] - expected[button][axis]) < 1, (button, position, expected[button])


def assert_single_screen(page):
    dimensions = page.evaluate('''() => ({
        height: document.documentElement.scrollHeight,
        width: document.documentElement.scrollWidth,
        viewportHeight: window.innerHeight,
        viewportWidth: window.innerWidth
    })''')
    assert dimensions['height'] <= dimensions['viewportHeight'] + 1, dimensions
    assert dimensions['width'] <= dimensions['viewportWidth'] + 1, dimensions


def assert_camera_frame_geometry(page):
    original_viewport = page.viewport_size
    camera = page.locator('#camera')
    original_pass_mode = camera.evaluate("node => node.classList.contains('pass')")
    try:
        for width, height in [(320, 568), (360, 640), (393, 790), (390, 844), (1440, 900)]:
            page.set_viewport_size({'width': width, 'height': height})
            for pass_mode in (False, True):
                camera.evaluate("(node, enabled) => node.classList.toggle('pass', enabled)", pass_mode)
                view = camera.bounding_box()
                frame = page.locator('#scanFrame').bounding_box()
                details = {'viewport': (width, height), 'pass_mode': pass_mode, 'camera': view, 'frame': frame}
                assert view and frame and frame['width'] > 0 and frame['height'] > 0, details
                if pass_mode:
                    assert frame['width'] > 2 * frame['height'], details
                else:
                    assert abs(frame['width'] - frame['height']) < 1, details
                    hint = page.locator('#hint').bounding_box()
                    assert hint and frame['y'] + frame['height'] <= hint['y'] + 1, details
                for axis, size in [('x', 'width'), ('y', 'height')]:
                    assert frame[axis] >= view[axis] - 1, details
                    assert frame[axis] + frame[size] <= view[axis] + view[size] + 1, details
                    if axis == 'x' or pass_mode:
                        assert abs(frame[axis] + frame[size] / 2 - view[axis] - view[size] / 2) < 1, details
    finally:
        camera.evaluate("(node, enabled) => node.classList.toggle('pass', enabled)", original_pass_mode)
        page.set_viewport_size(original_viewport)


def awaited_rows(page, owner):
    return page.evaluate('id => readQueue(id)', owner)


def wait_for_stored_state(page, predicate, arg):
    # evaluate awaits the IndexedDB read. Playwright 1.62's wait_for_function
    # treats the Promise itself as truthy, even when it resolves to False.
    deadline = time.monotonic() + 15
    while not page.evaluate(predicate, arg):
        if time.monotonic() >= deadline:
            raise AssertionError(f'Scanner state did not settle: {predicate}')
        time.sleep(.05)


def browse(playwright, profile, origin, database):
    driver_id, ticket, generic_qr, route_id, day = seed(origin)
    with sqlite3.connect(database) as conn:
        reverse_leg = conn.execute("SELECT id FROM legs WHERE card=? AND direction='reverse'",
                                   (ROUND_TRIP,)).fetchone()[0]
    requests_after_close = []
    errors = []

    def open_scanner(offline=False):
        browser = playwright.chromium.launch_persistent_context(
            profile, executable_path=os.environ.get('CHROMIUM_PATH'),
            offline=offline, headless=True, viewport={'width': 360, 'height': 640})
        page = browser.pages[0]
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('request', lambda request: requests_after_close.append(request.post_data_json)
                if request.url == origin + RECORD_PATH else None)
        page.goto(origin + '/bus/scanner/')
        return browser, page

    def boardings():
        with sqlite3.connect(database) as conn:
            return conn.execute('SELECT b.card,b.driver_login,b.source,l.direction FROM boardings b '
                                'JOIN legs l ON l.id=b.leg_id ORDER BY b.card').fetchall()

    browser, page = open_scanner()
    try:
        passenger = browser.new_page()
        passenger.goto(ticket)
        qr_image = passenger.locator(f'#legs img[data-leg-id="{reverse_leg}"]')
        expect(passenger.locator('#legs img[data-leg-id]')).to_have_count(2)
        png = passenger.request.get(qr_image.evaluate('img => img.src'))
        assert png.ok
        qr = zxingcpp.read_barcode(Image.open(BytesIO(png.body()))).text
        assert qr.rsplit('/', 2)[-2] == str(reverse_leg)
        passenger.close()
        log_in(page, OWNER)
        page.wait_for_function('() => Boolean(navigator.serviceWorker.controller)')
        wait_for_stored_state(page, """async ([owner, leg]) =>
            (await readArchive(owner))?.items?.some(item => item.id === leg)""", [driver_id, reverse_leg])
        # Issue two new bookings after the archive was stored. These are genuine
        # bookings, unknown on the device until its next successful refresh.
        page.route('**/api/scanner/archive', lambda route: route.abort('connectionreset'))
        for card in (UNCACHED_ACK, MISSING):
            booked = requests.post(origin + '/bus/api/book', json={'date': day, 'forward': route_id,
                                   'card': card}, timeout=5)
            booked.raise_for_status()
            if card == MISSING:
                missing_png = requests.get(origin + booked.json()['url'] + '/qr', timeout=5)
                missing_png.raise_for_status()
                missing_qr = zxingcpp.read_barcode(Image.open(BytesIO(missing_png.content))).text

        # Drop responses after the real server commits. A known card can use
        # its original grant. An unknown card must reconcile its live receipt.
        submitted = {}
        def disconnect(route):
            body = route.request.post_data_json
            card = body.get('card')
            if card in (KNOWN_ACK, UNCACHED_ACK) and card not in submitted:
                response = route.fetch()
                assert response.ok and response.json()['allowed'], response.text()
                submitted[card] = body
            route.abort('connectionreset')

        page.route('**' + RECORD_PATH, disconnect)
        controls_before_result = scanner_positions(page)
        manual_scan(page, KNOWN_ACK)
        expect(page.locator('#result.good')).to_be_visible()
        assert_scanner_positions(page, controls_before_result)
        assert_single_screen(page)
        page.locator('#langBtn').click()
        expect(page.locator('#resultTitle')).to_have_text('✓ Binişe izin verildi!')
        assert_single_screen(page)
        page.locator('#langBtn').click()
        manual_scan(page, UNCACHED_ACK)
        expect(page.locator('#result.wait')).to_have_text('Нет интернета')
        assert set(submitted) == {KNOWN_ACK, UNCACHED_ACK}
        already_committed = [(card, OWNER, 'manual', 'forward') for card in (KNOWN_ACK, UNCACHED_ACK)]
        assert boardings() == already_committed
        browser.set_offline(True)
        capture_start = page.evaluate('new Date().toISOString()')
        for unarchived_card in (MISSING, UNBOOKED):
            manual_scan(page, unarchived_card)
            expect(page.locator('#result.wait')).to_have_text('Нет интернета')
        page.evaluate('qr => verifyCode(qr)', missing_qr)
        expect(page.locator('#result.wait')).to_have_text('Нет интернета')
        assert len(awaited_rows(page, driver_id)) == 2
        writes_before = len(requests_after_close)
        page.evaluate('qr => verifyCode(qr)', generic_qr)
        assert page.evaluate('last.reason') == 'trip_qr_required'
        assert len(awaited_rows(page, driver_id)) == 2 and len(requests_after_close) == writes_before
        manual_scan(page, ROUND_TRIP)
        expect(page.locator('#resultTitle')).to_have_text('Покажите QR-код забронированного рейса.')
        manual_scan(page, MANUAL)
        expect(page.locator('#result.good')).to_be_visible()
        expect(page.locator('#resultCard')).to_contain_text(MANUAL)
        assert 'Нет интернета' not in page.locator('body').inner_text()
        # Keep a real video element running with blank synthetic frames. The scan
        # itself still uses the actual archived ticket and durable IndexedDB grant.
        page.evaluate('''async () => {
            const fixture = document.createElement('canvas');
            fixture.width = 640;
            fixture.height = 480;
            const feed = fixture.captureStream(4);
            fixture.getContext('2d').fillRect(0, 0, 640, 480);
            navigator.mediaDevices.getUserMedia = async () => feed;
            await startCamera('qr');
        }''')
        assert_camera_frame_geometry(page)
        controls_before_camera_result = scanner_positions(page)
        page.evaluate('qr => verifyCode(qr)', qr)
        expect(page.locator('#result.good')).to_be_visible()
        expect(page.locator('#resultDetail')).to_contain_text('Магазин → Камп')
        assert page.evaluate('scanning') is False
        assert_scanner_positions(page, controls_before_camera_result)
        assert_single_screen(page)
        page.wait_for_timeout(1000)
        assert page.evaluate('scanning') is False
        page.wait_for_function('() => scanning', timeout=4000)
        expect(page.locator('#result.good')).to_be_visible()
        expect(page.locator('#resultCard')).to_contain_text(ROUND_TRIP)
        assert_scanner_positions(page, controls_before_camera_result)
        page.locator('#langBtn').click()
        assert_single_screen(page)
        page.locator('#langBtn').click()
        page.locator('#stopBtn').click()
        expect(page.locator('#resultCard')).to_contain_text(ROUND_TRIP)
        assert 'Нет интернета' not in page.locator('body').inner_text()
        capture_end = page.evaluate('new Date().toISOString()')
        rows = awaited_rows(page, driver_id)
        assert len(rows) == 4 and len(requests_after_close) == writes_before
        offline = {row['event_id']: row for row in rows if row.get('card') == MANUAL or row.get('token') == qr}
        assert len(offline) == 2 and all(row['state'] == 'granted' for row in offline.values())
        for event_id, row in offline.items():
            assert str(UUID(event_id)) == event_id and row['driver_id'] == driver_id
            assert row['offline_grant'] and row['leg_id'] and row['booking_code']
            assert capture_start <= row['scanned_at'] <= capture_end
        assert boardings() == already_committed

        # A second scanner tab must see the committed device-wide admission.
        second = browser.new_page()
        second.goto(origin + '/bus/scanner/')
        expect(second.locator('#driverStatus')).to_contain_text(OWNER)
        second.evaluate('qr => verifyCode(qr)', qr)
        assert second.evaluate('last.reason') == 'already_boarded'
        assert len(awaited_rows(second, driver_id)) == 4
        second.close()
    finally:
        browser.close()

    with sqlite3.connect(database) as conn:
        conn.execute('DELETE FROM driver_sessions')
    requests_after_close.clear()
    browser, page = open_scanner(offline=True)
    try:
        expect(page.locator('#driverStatus')).to_contain_text(OWNER)
        manual_scan(page, MANUAL)
        expect(page.locator('#resultTitle')).to_have_text('Посадка уже отмечена')
        assert len(awaited_rows(page, driver_id)) == 4
        browser.set_offline(False)
        expect(page.locator('#loginPanel')).to_be_visible()
        requests_after_close.clear()
        log_in(page, OTHER)
        manual_scan(page, CONTROL)
        expect(page.locator('#result.good')).to_be_visible()
        assert requests_after_close and all(body.get('card') == CONTROL for body in requests_after_close)
        requests_after_close.clear()
        log_in(page, OWNER)
        drained = """async owner => sessionVerified && currentDriver?.id === owner && !authPending && !syncInProgress
                     && (await readQueue(owner)).length === 0"""
        wait_for_stored_state(page, drained, driver_id)
        expected_ids = set(offline) | {body['event_id'] for body in submitted.values()}
        assert len(expected_ids) == 4
        replay_ids = [body['event_id'] for body in requests_after_close]
        assert sorted(replay_ids) == sorted(expected_ids), (replay_ids, expected_ids)
        for body in requests_after_close:
            if body['event_id'] in offline:
                saved = offline[body['event_id']]
                expected_body = {'record': True, **{key: saved[key] for key in
                    ('event_id', 'driver_id', 'scanned_at', 'source', 'token', 'card',
                     'leg_id', 'booking_code', 'offline_grant') if key in saved}}
                assert body == expected_body
            else:
                original = submitted[body['card']]
                expected = original if original.get('offline_grant') else {**original, 'reconcile_only': True}
                assert body == expected
        expected = [(MANUAL, OWNER, 'manual', 'forward'), (ROUND_TRIP, OWNER, 'qr', 'reverse'),
                    (CONTROL, OTHER, 'manual', 'forward'), *already_committed]
        assert boardings() == expected  # neither missing scan produced a boarding
        with sqlite3.connect(database) as conn:
            receipts = {key: json.loads(result) for key, result in conn.execute(
                'SELECT event_id,result FROM scanner_receipts WHERE driver_id=?', (driver_id,))}
        assert set(receipts) == expected_ids
        assert all(result['allowed'] and result['event_id'] == key for key, result in receipts.items())
        page.reload()
        expect(page.locator('#driverStatus')).to_contain_text(OWNER)
        wait_for_stored_state(page, drained, driver_id)
        assert [body['event_id'] for body in requests_after_close] == replay_ids
        page.evaluate('qr => verifyCode(qr)', generic_qr)
        assert page.evaluate('last.reason') == 'trip_qr_required'
        assert page.get_by_role('button', name='Подтвердить посадку', exact=False).count() == 0
        assert boardings() == expected
        assert not errors, errors
    finally:
        browser.close()


def main():
    with tempfile.TemporaryDirectory(prefix='bus-queue-browser-') as temp, sync_playwright() as playwright:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        origin = f'http://127.0.0.1:{port}'
        database = Path(temp) / 'test.sqlite'
        env = dict(os.environ, BUS_DB=str(database), BUS_ADMIN_PASSWORD=PASSWORD, BUS_PUBLIC_URL=origin,
                   BUS_FERNET_KEY=Fernet.generate_key().decode(), BUS_INITIAL_CARDS=','.join((MANUAL, ROUND_TRIP, CONTROL, KNOWN_ACK, UNCACHED_ACK, MISSING, UNBOOKED)))
        server = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app:app', '--host', '127.0.0.1',
                                   '--port', str(port), '--no-access-log'], env=env, cwd=ROOT)
        try:
            for _ in range(100):
                try:
                    if requests.get(origin + '/bus/scanner/', timeout=1).ok:
                        break
                except requests.ConnectionError:
                    pass
                if server.poll() is not None:
                    raise RuntimeError('Test server exited during startup')
                time.sleep(.1)
            else:
                raise RuntimeError('Test server startup timed out')
            browse(playwright, Path(temp) / 'profile', origin, database)
        finally:
            server.terminate()
            server.wait(timeout=10)
    print('PASS: archived offline QR/manual, unknown warning, multi-tab/restart deduplication, account isolation, lost responses')


if __name__ == '__main__':
    main()
