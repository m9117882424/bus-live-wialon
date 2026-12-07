"""Queued boarding protocol against real HTTP and a temporary SQLite database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
import requests
from PIL import Image
import zxingcpp

from isolated_server import ASGIServer, start_server, unused_port

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo('Europe/Istanbul')
AUTH = ('admin', 'temporary-admin')
PASSWORD = 'temporary-driver'


class BoardingOutboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.database = Path(temp.name) / 'test.sqlite'
        cls.port = unused_port()
        cls.origin = f'http://127.0.0.1:{cls.port}'
        cls.scanner = cls.origin + '/bus/api/scanner/'
        key = Fernet.generate_key().decode()
        env = dict(os.environ, BUS_ADMIN_PASSWORD=AUTH[1], BUS_FERNET_KEY=key,
                   BUS_PUBLIC_URL=cls.origin, BUS_DB=str(cls.database), BUS_INITIAL_CARDS='')
        cls.test_environment = env
        cls.server = start_server([sys.executable, '-m', 'uvicorn', 'app:app', '--port', str(cls.port),
                                   '--host', '127.0.0.1', '--no-access-log'], cwd=ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(cls.server.wait, timeout=5)
        cls.addClassCleanup(cls.server.terminate)
        for _ in range(100):
            try:
                if requests.get(cls.origin + '/bus/scanner/', timeout=1).ok:
                    break
            except requests.ConnectionError:
                pass
            time.sleep(.1)
        else:
            raise RuntimeError('Test server did not start')

        settings = cls.origin + '/bus/api/admin/settings'
        baseline = requests.get(settings, auth=AUTH, timeout=5).json()
        assert baseline['offline_boarding'] is False and baseline['boarding_lead_minutes'] == 30
        requests.put(settings, auth=AUTH, json={'hours': 48, 'offline_boarding': True}, timeout=5).raise_for_status()
        cls.drivers = []
        for login in ('outbound', 'replacement'):
            account = requests.post(cls.origin + '/bus/api/admin/drivers', auth=AUTH, timeout=5,
                                    json={'login': login, 'password': PASSWORD, 'display_name': login})
            account.raise_for_status()
            session = requests.post(cls.scanner + 'login', timeout=5, json={'login': login, 'password': PASSWORD})
            session.raise_for_status()
            cls.drivers.append((account.json()['id'], session.cookies.get_dict()))

    def setUp(self):
        self.scan = datetime.now(TZ)
        self.card = str(uuid4().int)[:10]
        self.exact_qr = {}

    def book(self, *departures, created=None):
        """Get the genuine signed QR URL before changing the fixture's clock and expiring its token."""
        code = 'BUS-' + uuid4().hex[:10].upper()
        current = datetime.now(TZ)
        future = current + timedelta(hours=4)
        ticket_token = uuid4().hex
        with sqlite3.connect(self.database) as db:
            booking = db.execute(
                'INSERT INTO bookings(code,card,fortune,token,expires,created,lang) VALUES(?,?,?,?,?,?,?)',
                (code, self.card, 'test', ticket_token, future.isoformat(),
                 (created or self.scan - timedelta(days=1)).isoformat(), 'ru')).lastrowid
            legs = []
            for index, _ in enumerate(departures):
                direction, origin, destination = (
                    ('forward', 'Камп', 'Магазин') if index == 0 else ('reverse', 'Магазин', 'Камп'))
                leg = db.execute(
                    '''INSERT INTO legs(booking_id,route_id,direction,date,departure,origin,destination,
                       sequence,capacity,route_name,card) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                    (booking, booking, direction, future.date().isoformat(), future.strftime('%H:%M'),
                     origin, destination, 1, 40, 'test', self.card)).lastrowid
                legs.append(leg)
        lookup = requests.post(self.origin + '/bus/api/find-booking', json={'card': self.card}, timeout=5)
        lookup.raise_for_status()
        token = self.origin + next(item['url'] for item in lookup.json()['items'] if item['code'] == code)
        for leg in legs:
            image = requests.get(f'{self.origin}/bus/ticket/{ticket_token}/qr', params={'leg_id': leg}, timeout=5)
            image.raise_for_status()
            payload = zxingcpp.read_barcode(Image.open(BytesIO(image.content))).text
            self.assertTrue(payload.startswith(f'{self.origin}/bus/check/{code}/{leg}/'), payload)
            self.exact_qr[leg] = payload
        with sqlite3.connect(self.database) as db:
            for leg, departure in zip(legs, departures):
                db.execute('UPDATE legs SET date=?,departure=? WHERE id=?',
                           (departure.date().isoformat(), departure.strftime('%H:%M'), leg))
            expires = max(departures) + timedelta(minutes=30)
            db.execute('UPDATE bookings SET expires=?,token=CASE WHEN ? THEN NULL ELSE token END WHERE id=?',
                       (expires.isoformat(), expires < current, booking))
        return token, legs

    def event(self, token='', **changes):
        data = dict(event_id=str(uuid4()), driver_id=self.drivers[0][0], source='qr',
                    scanned_at=self.scan.astimezone(timezone.utc).isoformat(), token=token)
        return {**data, **changes}

    def post(self, data, driver=0):
        return requests.post(self.scanner + 'boardings', json=data, timeout=10,
                             cookies=self.drivers[driver][1] if driver is not None else {})

    def result(self, event, driver=0):
        response = self.post(event, driver)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result['event_id'], event['event_id'])
        return result

    def rows(self):
        with sqlite3.connect(self.database) as db:
            return db.execute('SELECT leg_id,driver_id,driver_login,boarded_at,source FROM boardings WHERE card=?',
                              (self.card,)).fetchall()

    def archive(self):
        response = requests.get(self.scanner + 'archive', cookies=self.drivers[0][1], timeout=5)
        response.raise_for_status()
        self.assertIn('no-store', response.headers['Cache-Control'])
        data = response.json()
        self.assertEqual(data['driver_id'], self.drivers[0][0])
        self.assertGreater(datetime.fromisoformat(data['valid_until']), datetime.fromisoformat(data['issued_at']))
        return {item['id']: item for item in data['items'] if item['card'] == self.card}

    def granted(self, item, **changes):
        return self.event(**{'token': self.exact_qr[item['id']], 'offline_grant': item['offline_grant'],
                          'leg_id': item['id'], 'booking_code': item['booking_code'], **changes})

    def test_archive_owner_exact_qr_and_duplicate(self):
        self.assertEqual(requests.get(self.scanner + 'archive', timeout=5).status_code, 401)
        _, legs = self.book(self.scan, self.scan + timedelta(minutes=5))
        archive = self.archive()
        self.assertEqual(set(archive), set(legs))
        target = archive[legs[1]]
        self.assertEqual(target['direction'], 'reverse')
        qr = self.exact_qr[legs[1]]
        self.assertIn(hashlib.sha256(urlsplit(qr).path.encode()).hexdigest(), target['qr_hashes'])
        event = self.granted(target)
        for changes in ({'token': self.exact_qr[legs[0]]}, {'leg_id': legs[0]},
                        {'booking_code': 'BUS-0000000000'}, {'offline_grant': 'invalid'},
                        {'source': 'manual', 'token': '', 'card': '99999999'}):
            with self.subTest(changes=changes):
                rejected = self.result({**event, **changes, 'event_id': str(uuid4())})
                self.assertFalse(rejected['allowed'])
        blocked = self.granted(target, source='manual', token='', card=self.card)
        self.assertEqual(self.result(blocked)['reason'], 'trip_qr_required')
        wrong_driver = {**event, 'driver_id': self.drivers[1][0], 'event_id': str(uuid4())}
        self.assertFalse(self.result(wrong_driver, 1)['allowed'])
        self.assertEqual(self.rows(), [])
        confirmed = self.result(event)
        self.assertTrue(confirmed['allowed'])
        self.assertEqual(confirmed, self.result(event))
        self.assertEqual(self.result(self.granted(target))['reason'], 'already_boarded')
        self.assertEqual([row[0] for row in self.rows()], [legs[1]])
        self.assertIsNotNone(self.archive()[legs[1]]['boarded_at'])

    def test_cached_grant_checks_current_cancellation(self):
        _, [leg] = self.book(self.scan)
        target = self.archive()[leg]
        with sqlite3.connect(self.database) as db:
            db.execute('UPDATE bookings SET cancelled_at=? WHERE code=?',
                       (datetime.now(TZ).isoformat(), target['booking_code']))
        self.assertEqual(self.result(self.granted(target))['reason'], 'cancelled')
        self.assertEqual(self.rows(), [])

    def clock_module(self):
        if isinstance(self.server, ASGIServer):
            return self.server.module
        server = ASGIServer(ROOT, self.test_environment)
        self.addCleanup(server.terminate)
        return server.module

    def test_archive_bound_to_issuing_session_expiry(self):
        _, [leg] = self.book(self.scan)
        credentials = {'login': 'short_session_driver', 'password': PASSWORD}
        account = requests.post(self.origin + '/bus/api/admin/drivers', auth=AUTH, timeout=5,
                                json={**credentials, 'display_name': 'Fixture'})
        account.raise_for_status()
        driver_id = account.json()['id']
        signed_in = requests.post(self.scanner + 'login', json=credentials, timeout=5)
        signed_in.raise_for_status()
        cookies = signed_in.cookies.get_dict()
        self.drivers = [(driver_id, cookies), self.drivers[1]]
        token_hash = hashlib.sha256(cookies['bus_driver_session'].encode()).hexdigest()
        expires = int((self.scan + timedelta(minutes=2)).timestamp())
        with sqlite3.connect(self.database) as db:
            db.execute('UPDATE driver_sessions SET expires_at=? WHERE token_hash=?', (expires, token_hash))
        archived = requests.get(self.scanner + 'archive', cookies=cookies, timeout=5).json()
        item = next(entry for entry in archived['items'] if entry['id'] == leg)
        end = datetime.fromtimestamp(expires, TZ)
        self.assertLess(datetime.fromisoformat(archived['valid_until']), end)
        self.assertLess(datetime.fromisoformat(item['window_end']), end)
        module = self.clock_module()
        with patch.object(module, 'now', return_value=end + timedelta(minutes=1)):
            login = requests.post(self.scanner + 'login', json=credentials, timeout=5)
            login.raise_for_status()
            self.drivers = [(driver_id, login.cookies.get_dict()), self.drivers[1]]
            after = self.result(self.granted(item, scanned_at=end.isoformat()))
            self.assertFalse(after['allowed'])
            self.assertEqual(self.rows(), [])
            before = self.result(self.granted(item, scanned_at=(end - timedelta(seconds=5)).isoformat()))
            self.assertTrue(before['allowed'])

    def test_offline_scan_time_and_late_delivery(self):
        _, [leg] = self.book(self.scan)
        item = self.archive()[leg]
        stamped = datetime.now(TZ)
        event = self.granted(item, scanned_at=stamped.isoformat(), token='', source='manual', card=self.card)
        # Freeze only the isolated server's receipt time; the snapshot, real grant,
        # browser capture timestamp and account cookie keep their original values.
        module = self.clock_module()
        with patch.object(module, 'now', return_value=stamped + timedelta(days=2)):
            for bad in (stamped - timedelta(minutes=10), stamped + timedelta(hours=25)):
                denied = self.result({**event, 'event_id': str(uuid4()), 'scanned_at': bad.isoformat()})
                self.assertEqual(denied['reason'], 'invalid_scan_time')
            outside = self.result({**event, 'event_id': str(uuid4()),
                                   'scanned_at': (stamped + timedelta(minutes=30)).isoformat()})
            self.assertEqual(outside['reason'], 'outside_window')
            allowed = self.result(event)
            self.assertTrue(allowed['allowed'])
            self.assertEqual(self.result(event), allowed)
        with patch.object(module, 'now', return_value=stamped + timedelta(days=8)):
            expired = self.result({**event, 'event_id': str(uuid4())})
            self.assertEqual(expired['reason'], 'invalid_scan_time')
        [(actual_leg, owner, _, boarded, source)] = self.rows()
        self.assertEqual((actual_leg, owner, datetime.fromisoformat(boarded), source),
                         (leg, self.drivers[0][0], stamped, 'manual'))

    def test_original_window_and_lost_response(self):
        # The live scan and its acknowledgement are separated by a change of departure window.
        _, legs = self.book(self.scan, self.scan + timedelta(hours=2))
        event = self.event(self.exact_qr[legs[0]])
        first = self.result(event)
        self.assertTrue(first['allowed'])
        with sqlite3.connect(self.database) as db:
            for leg_id, stamp in zip(legs, [self.scan - timedelta(hours=2), self.scan]):
                db.execute('UPDATE legs SET date=?,departure=? WHERE id=?',
                           (stamp.date().isoformat(), stamp.strftime('%H:%M'), leg_id))
        self.assertEqual(self.result({**event, 'reconcile_only': True}), first)
        self.assertEqual(first['legs'][0]['id'], legs[0])
        [(leg, driver, login, boarded, source)] = self.rows()
        self.assertEqual((leg, driver, login, source), (legs[0], self.drivers[0][0], 'outbound', 'qr'))
        self.assertEqual(datetime.fromisoformat(boarded), self.scan)
        late = self.result(self.event(self.exact_qr[legs[0]], scanned_at=datetime.now(TZ).isoformat()))
        self.assertFalse(late['allowed'])
        self.assertEqual([r[0] for r in self.rows()], [legs[0]])
        conflict = self.post({**event, 'leg_id': legs[1]})
        self.assertEqual((conflict.status_code, conflict.json()['detail']['code']), (409, 'EVENT_CONFLICT'))

    def test_expired_ticket_and_simultaneous_requests(self):
        token, _ = self.book(self.scan)
        same = self.event(token)
        self.assertTrue(self.result(same)['allowed'])
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE bookings SET expires=?,token=NULL WHERE card=?",
                       ((self.scan - timedelta(seconds=1)).isoformat(), self.card))
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.result({**same, 'reconcile_only': True}), range(6)))
        self.assertTrue(all(r['allowed'] for r in results))
        other = self.event(token, driver_id=self.drivers[1][0])
        self.assertEqual(self.result(other, 1)['reason'], 'expired')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][2], 'outbound')

    def test_reconciliation_before_late_initial_request(self):
        token, _ = self.book(self.scan)
        event = self.event(token)
        denied = self.result({**event, 'reconcile_only': True})
        self.assertEqual(denied['reason'], 'rescan_required')
        self.assertEqual(self.result(event), denied)
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.result(self.event(token))['allowed'])  # new live scan by the driver
        self.assertEqual(len(self.rows()), 1)

    def test_racing_reconciliation_cannot_create_or_replace_outcome(self):
        token, _ = self.book(self.scan)
        event = self.event(token)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, replay = pool.map(self.result, (event, {**event, 'reconcile_only': True}))
        self.assertEqual(first, replay)
        self.assertEqual(len(self.rows()), int(first['allowed']))
        self.assertEqual(self.result(event), first)

    def test_two_drivers_racing_for_one_leg(self):
        token, _ = self.book(self.scan)

        def deliver(index):
            event = self.event(token, driver_id=self.drivers[index][0])
            return self.result(event, index)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(deliver, (0, 1)))
        winner, = (index for index, result in enumerate(results) if result['allowed'])
        self.assertEqual(results[1 - winner]['reason'], 'already_boarded')
        self.assertEqual([row[1] for row in self.rows()], [self.drivers[winner][0]])

    def test_receipt_and_boarding_commit_together(self):
        token, _ = self.book(self.scan)
        event = self.event(token)
        with sqlite3.connect(self.database) as db:
            db.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON scanner_receipts
                          BEGIN SELECT RAISE(ABORT, 'synthetic receipt failure'); END""")
        try:
            if os.environ.get('BUS_TEST_TRANSPORT') == 'asgi':
                # The in-process test transport propagates application errors.
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'synthetic receipt failure'):
                    self.post(event)
            else:
                self.assertEqual(self.post(event).status_code, 500)
            self.assertEqual(self.rows(), [])
        finally:
            with sqlite3.connect(self.database) as db:
                db.execute('DROP TRIGGER simulate_failure')
        self.assertTrue(self.result(event)['allowed'])
        self.assertEqual(len(self.rows()), 1)

    def test_cancelled_signed_leg_does_not_move_to_remaining_leg(self):
        _, legs = self.book(self.scan, self.scan + timedelta(minutes=4))
        with sqlite3.connect(self.database) as db:
            db.execute("""INSERT INTO cancelled_legs(original_leg_id,booking_id,route_id,direction,date,
                       departure,origin,destination,sequence,capacity,route_name,card)
                       SELECT id,booking_id,route_id,direction,date,departure,origin,destination,sequence,
                       capacity,route_name,card FROM legs WHERE id=?""", (legs[0],))
            db.execute('DELETE FROM legs WHERE id=?', (legs[0],))
        denied = self.result(self.event(self.exact_qr[legs[0]]))
        self.assertFalse(denied['allowed'])
        self.assertEqual(denied['reason'], 'cancelled')
        self.assertEqual(self.rows(), [])

    def test_signed_qr_binds_both_leg_and_booking(self):
        generic, legs = self.book(self.scan, self.scan + timedelta(minutes=4))
        other, [other_leg] = self.book(self.scan)
        qr = self.exact_qr[legs[1]]
        code, leg, signature = qr.rsplit('/', 3)[-3:]
        other_code = other.split('/')[-2]
        self.assertNotEqual(code, other_code)
        for changed in (qr.replace(f'/{leg}/', f'/{legs[0]}/'),
                        qr.replace(f'/{code}/{leg}/', f'/{other_code}/{other_leg}/'),
                        qr.replace(signature, generic.split('/')[-1])):
            with self.subTest(changed=changed):
                self.assertFalse(self.result(self.event(changed))['allowed'])
        self.assertFalse(self.result(self.event(qr, leg_id=legs[0]))['allowed'])
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.result(self.event(qr))['allowed'])
        self.assertEqual([r[0] for r in self.rows()], [legs[1]])

    def test_old_booking_qr_is_safe_only_for_one_leg(self):
        # This booking covers two directions, only the outbound leg is currently eligible.
        generic, legs = self.book(self.scan, self.scan + timedelta(hours=2))
        for hints in ({}, {'leg_id': legs[0]}):
            denied = self.result(self.event(generic, **hints))
            self.assertEqual(denied['reason'], 'trip_qr_required')
            self.assertNotIn('choices', denied)
        self.assertEqual(self.rows(), [])
        single, [leg] = self.book(self.scan)
        self.assertTrue(self.result(self.event(single))['allowed'])
        self.assertEqual([r[0] for r in self.rows()], [leg])

    def test_session_owner_and_anonymous(self):
        token, _ = self.book(self.scan)
        event = self.event(token)
        self.assertEqual(self.post(event, None).status_code, 401)
        mismatch = self.post(event, 1)
        self.assertEqual((mismatch.status_code, mismatch.json()['detail']['code']), (403, 'DRIVER_MISMATCH'))
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.result(event)['allowed'])

    def test_delayed_scan_keeps_login_used_by_vehicle_analytics(self):
        # Vehicle analytics derives the plate from the historical driver_login.
        admin_url = self.origin + '/bus/api/admin/drivers'
        created = requests.post(admin_url, json={'login': '33bus101', 'display_name': 'Fixture',
                                                 'password': PASSWORD}, auth=AUTH, timeout=5)
        created.raise_for_status()
        account = created.json()['id']
        self.scan = datetime.now(TZ)
        token, _ = self.book(self.scan)
        event = self.event(token, driver_id=account)
        for login in ('33bus102', '33bus103'):
            changed = requests.put(f'{admin_url}/{account}', json={'login': login}, auth=AUTH, timeout=5)
            changed.raise_for_status()
        signed_in = requests.post(self.scanner + 'login', timeout=5,
                                  json={'login': '33bus103', 'password': PASSWORD})
        signed_in.raise_for_status()
        response = requests.post(self.scanner + 'boardings', json=event, timeout=5, cookies=signed_in.cookies)
        self.assertTrue(response.json()['allowed'])
        self.assertEqual([(r[1], r[2]) for r in self.rows()], [(account, '33bus101')])

    def test_manual_ambiguous_across_bookings(self):
        self.book(self.scan)
        generic, [leg] = self.book(self.scan + timedelta(minutes=3))
        code = generic.split('/')[-2]
        for hints in ({}, {'leg_id': leg, 'booking_code': code}):
            denied = self.result(self.event(source='manual', card=self.card, **hints))
            self.assertEqual(denied['reason'], 'trip_qr_required')
            self.assertNotIn('choices', denied)
        self.assertEqual(self.rows(), [])

    def test_invalid_clock_and_trip(self):
        token, _ = self.book(self.scan)
        for stamp in (self.scan - timedelta(minutes=3), self.scan + timedelta(minutes=5)):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.result(self.event(token, scanned_at=stamp.isoformat()))['reason'],
                                 'invalid_scan_time')
        # An initial request must also arrive while the scheduled window is still open.
        border = (self.scan - timedelta(minutes=20)).replace(second=0, microsecond=0)
        near_end, _ = self.book(border)
        in_window = border + timedelta(minutes=19, seconds=59)
        self.assertEqual(self.result(self.event(near_end, scanned_at=in_window.isoformat()))['reason'], 'outside_window')
        self.assertFalse(self.result(self.event(token, leg_id=999999))['allowed'])
        self.assertEqual(self.rows(), [])

    def test_booking_created_after_scan_or_cancelled(self):
        future_booking, _ = self.book(self.scan, created=self.scan + timedelta(minutes=5))
        self.assertFalse(self.result(self.event(future_booking))['allowed'])
        self.assertFalse(self.result(self.event(source='manual', card=self.card))['allowed'])
        token, [leg] = self.book(self.scan)
        with sqlite3.connect(self.database) as db:
            db.execute('UPDATE bookings SET cancelled_at=? WHERE id=(SELECT booking_id FROM legs WHERE id=?)',
                       (datetime.now(TZ).isoformat(), leg))
        self.assertFalse(self.result(self.event(token))['allowed'])
        self.assertEqual(self.rows(), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
