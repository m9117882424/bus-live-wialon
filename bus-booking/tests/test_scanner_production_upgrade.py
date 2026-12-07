"""Exercise the deployed v1 driver's offline ticket and the current scanner on the same DB."""
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / 'legacy.sqlite'
    key = Fernet.generate_key()
    os.environ.update(BUS_DB=str(path), BUS_ADMIN_PASSWORD='test-only', BUS_FERNET_KEY=key.decode(),
                      BUS_PUBLIC_URL='https://bus.example.test')
    import app

    # Tables and settings from the deployed application, before v2 scanner migration.
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE app_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            INSERT INTO app_settings VALUES ('boarding_lead_minutes','30'),('offline_boarding','1'),('whitelist_enabled','1');
            CREATE TABLE offline_boarding_conflicts(code TEXT,leg_id INTEGER,card TEXT,day TEXT,departure TEXT,
                                                   boarded_at TEXT,driver TEXT,PRIMARY KEY(code,leg_id));
            INSERT INTO offline_boarding_conflicts VALUES ('pre-migration',-1,'1234','2099-01-01','09:00','test','old-driver');
            CREATE TABLE bookings(id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,card TEXT NOT NULL,fortune TEXT NOT NULL,
                                  token TEXT UNIQUE,expires TEXT NOT NULL,created TEXT NOT NULL,lang TEXT NOT NULL,cancelled_at TEXT);
            CREATE TABLE legs(id INTEGER PRIMARY KEY,booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
                              route_id INTEGER NOT NULL,direction TEXT NOT NULL,date TEXT NOT NULL,departure TEXT NOT NULL,
                              origin TEXT NOT NULL,destination TEXT NOT NULL,sequence INTEGER NOT NULL,capacity INTEGER NOT NULL,
                              route_name TEXT NOT NULL,card TEXT NOT NULL,comment TEXT NOT NULL DEFAULT '',
                              UNIQUE(route_id,direction,date,card),UNIQUE(route_id,direction,date,sequence));
            CREATE TABLE boardings(leg_id INTEGER PRIMARY KEY REFERENCES legs(id) ON DELETE CASCADE,
                                   booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
                                   card TEXT NOT NULL,boarded_at TEXT NOT NULL,source TEXT NOT NULL,driver_id INTEGER,driver_login TEXT);
        """)
        stamp = app.now().replace(microsecond=0)
        departure = stamp + timedelta(minutes=25)
        day, clock = departure.date().isoformat(), departure.strftime('%H:%M:%S')
        for i in range(1,5):
            db.execute("INSERT INTO bookings VALUES(?,?,?,?,?,?,?,?,NULL)",
                       (i,f'BUS-{i:010X}',str(10000+i),'test',f'private-{i}',
                        (departure+timedelta(minutes=30)).isoformat(),(stamp-timedelta(hours=1)).isoformat(),'ru'))
            db.execute("INSERT INTO legs VALUES(?,?,?,'forward',?,?,'Камп','Магазин',1,40,'Рейс',?,'')",
                       (i,i,i,day,clock,str(10000+i)))
        db.execute("INSERT INTO boardings VALUES(4,4,'10004',?,'qr',1,'bus-old')",(stamp.isoformat(),))

    def old_ticket(leg_id):
        # This is exactly the payload produced by the old server, before app.init().
        payload=['boarding-v1',1,f'BUS-{leg_id:010X}',leg_id,str(10000+leg_id),day,clock,leg_id,
                 (stamp-timedelta(minutes=1)).timestamp(),(departure+timedelta(minutes=20)).timestamp()]
        return Fernet(key).encrypt(json.dumps(payload).encode()).decode()

    pending = old_ticket(1)
    missing = old_ticket(3)
    app.init()
    app.init()
    driver = app.create_driver(app.DriverCreate(login='bus-old',display_name='Test',password='test-only-123'))
    assert driver['id'] == 1

    def sign_in():
        cookie=secrets.token_urlsafe(32)
        with app.db() as db:
            db.execute('INSERT INTO driver_sessions VALUES(?,?,?,?)',
                       (hashlib.sha256(cookie.encode()).hexdigest(),driver['id'],int(stamp.timestamp()),int((stamp+timedelta(days=1)).timestamp())))
            db.commit()
        return SimpleNamespace(cookies={app.DRIVER_COOKIE:cookie},base_url='https://bus.example.test/')

    req=sign_in()
    archive=app.scanner_archive(req)
    assert archive['enabled'] and archive['driver_id']==driver['id']
    rows={item['id']:item for item in archive['items']}
    assert rows[4]['boarded_at'] == stamp.isoformat()
    old=app.offline_snapshot(req)
    old_rows={item['id']:item for item in old['items']}
    leg=rows[2]
    legacy=old_rows[2]
    assert leg['legacy_key']=='/'.join((legacy['qr'][0],str(leg['id']),day,clock))
    assert leg['window_start']==(departure-timedelta(minutes=30)).isoformat()
    with app.db() as db:
        assert db.execute("SELECT value FROM app_settings WHERE key='whitelist_enabled'").fetchone()[0]=='1'
        assert app.boarding_lead_minutes(db)==30

    # The toggle stops issuance only: existing offline admissions must still reach the server.
    app.set_admin_settings(app.BookingSettingsUpdate(hours=48,offline_boarding=False,boarding_lead_minutes=10))
    assert app.offline_snapshot(req)=={'enabled':False}
    assert app.scanner_archive(req)['items']==[]
    app.update_driver(driver['id'],app.DriverUpdate(login='bus-new'))
    req=sign_in()
    attested=app.QueuedBoarding(ticket=pending,at=stamp)
    assert app.offline_sync(attested,req)=={'status':'saved'}
    assert app.offline_sync(attested,req)=={'status':'saved'}
    event=app.ScannerEvent(event_id=uuid4(),driver_id=driver['id'],scanned_at=stamp,
                           token=app.qr_leg_url(req,{'code':leg['booking_code']},leg['id']),leg_id=leg['id'],
                           booking_code=leg['booking_code'],offline_grant=leg['offline_grant'])
    assert app.scanner_boarding(event,req)['allowed']
    assert app.scanner_boarding(event,req)['allowed']
    with app.db() as db:
        assert [tuple(r) for r in db.execute('SELECT leg_id,card,driver_id,driver_login FROM boardings ORDER BY leg_id')]==[
            (1,'10001',1,'bus-old'),(2,'10002',1,'bus-old'),(4,'10004',1,'bus-old')]
        db.execute('UPDATE bookings SET cancelled_at=? WHERE id=3',(stamp.isoformat(),))
        db.commit()
    assert app.offline_sync(app.QueuedBoarding(ticket=missing,at=stamp),req)=={'status':'conflict'}
    with app.db() as db:
        conflicts=[tuple(r) for r in db.execute('SELECT leg_id,driver FROM offline_boarding_conflicts ORDER BY leg_id')]
        assert conflicts==[(-1,'old-driver'),(3,'bus-old')]
    print('PASS: deployed schema, original v1 signed queue, migration, v2 archive, configured lead, offline switch and driver rename')
