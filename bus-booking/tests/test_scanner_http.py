"""Exercise the PWA and public QR verification with an isolated running server."""
from datetime import datetime,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import io,os,socket,sqlite3,subprocess,sys,tempfile,time
import requests,zxingcpp
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader
from cryptography.fernet import Fernet

ROOT=Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='bus-scanner-http-') as temp:
 with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
 dbpath=str(Path(temp)/'data.sqlite');env=os.environ.copy()
 env.pop('BUS_PUBLIC_URL',None);env.update(BUS_DB=dbpath,BUS_ADMIN_PASSWORD='test-only-password',BUS_FERNET_KEY=Fernet.generate_key().decode(),BUS_INITIAL_CARDS='123456')
 proc=subprocess.Popen([sys.executable,'-m','uvicorn','app:app','--host','127.0.0.1','--port',str(port),'--no-access-log'],cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
 host=f'http://127.0.0.1:{port}';base=host+'/bus';auth=('admin','test-only-password')
 try:
  for _ in range(100):
   try:
    if requests.get(base+'/',timeout=1).status_code==200:break
   except requests.RequestException:pass
   time.sleep(.1)
  else:raise RuntimeError('Test server did not start')
  page=requests.get(base+'/scanner/',timeout=5);page.raise_for_status();assert 'id="video"' in page.text and 'jsQR.js' in page.text
  manifest=requests.get(base+'/scanner/manifest.webmanifest',timeout=5).json();assert manifest['start_url']=='/bus/scanner/' and manifest['display']=='standalone'
  for size in (192,512):
   r=requests.get(base+f'/scanner/icon-{size}.png',timeout=5);r.raise_for_status();assert Image.open(io.BytesIO(r.content)).size==(size,size)
  assert requests.get(base+'/scanner/jsQR.js',timeout=5).status_code==200
  worker=requests.get(base+'/scanner/sw.js',timeout=5);worker.raise_for_status();assert 'fetch(e.request)' in worker.text
  # The deployed pass-camera workflow extracts the six red printed digits.
  # Recognition requires an active driver and does not itself record a boarding.
  assert 'id="passBtn"' in page.text and 'id="stopBtn"' in page.text
  frame=Image.new('RGB',(400,110),'white')
  font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',54)
  ImageDraw.Draw(frame).text((20,20),'123456',fill='#e31d25',font=font)
  out=io.BytesIO();frame.save(out,format='PNG')
  camera=base+'/api/scanner/read-pass';headers={'Content-Type':'image/png'}
  assert requests.post(camera,data=out.getvalue(),headers=headers,timeout=5).status_code==401
  credentials={'login':'test_ocr','password':'synthetic-password'}
  requests.post(base+'/api/admin/drivers',auth=auth,json={**credentials,'display_name':'OCR fixture'},timeout=5).raise_for_status()
  with requests.Session() as driver:
   driver.post(base+'/api/scanner/login',json=credentials,timeout=5).raise_for_status()
   response=driver.post(camera,data=out.getvalue(),headers=headers,timeout=10)
   response.raise_for_status();assert response.json()=={'card':'123456'}
  with sqlite3.connect(dbpath) as db:
   assert db.execute('SELECT count(*) FROM boardings').fetchone()[0]==0
  current=datetime.now(ZoneInfo('Europe/Istanbul'));departure=current+timedelta(minutes=10);day=departure.date().isoformat();clock=departure.strftime('%H:%M')
  route=requests.post(base+'/api/admin/routes',auth=auth,json={'name':'Synthetic','origin':'Камп','destination':'Магазин','direction':'forward','forward_time':clock,'reverse_time':clock,'capacity':50,'service_date':day},timeout=5);route.raise_for_status()
  rid=requests.get(base+'/api/admin/routes',auth=auth,timeout=5).json()[0]['id']
  booking=requests.post(base+'/api/book',json={'card':'123456','date':day,'forward':rid,'direction':'forward'},timeout=5);booking.raise_for_status();token=booking.json()['url'].rsplit('/',1)[1]
  png=requests.get(host+booking.json()['url']+'/qr',timeout=10);png.raise_for_status();qr=zxingcpp.read_barcode(Image.open(io.BytesIO(png.content))).text
  def scan(value):
   r=requests.post(base+'/api/scanner/verify',json={'token':value,'record':False},timeout=10);r.raise_for_status();return r.json()
  result=scan(qr);assert result['allowed'] and result['card']=='123456' and result['legs'][0]['origin']=='Камп'
  assert 'fortune' not in result and 'token' not in result
  assert requests.post(base+'/api/scanner/verify',headers={'Origin':'https://untrusted.example'},json={'token':qr},timeout=5).status_code==403
  assert not scan('not-valid')['allowed']
  def set_departure(offset):
   target=datetime.now(ZoneInfo('Europe/Istanbul'))+timedelta(minutes=offset)
   with sqlite3.connect(dbpath) as db:
    db.execute('UPDATE legs SET date=?,departure=? WHERE booking_id=(SELECT id FROM bookings WHERE token=?)',(target.date().isoformat(),target.strftime('%H:%M'),token))
    db.execute('UPDATE bookings SET expires=? WHERE token=?',((target+timedelta(minutes=30)).isoformat(),token));db.commit()
  set_departure(33);assert scan(qr)['reason']=='outside_window'
  set_departure(-23);assert scan(qr)['reason']=='outside_window'
  set_departure(10);r=requests.post(base+'/api/ticket/'+token+'/cancel',json={'confirm':True},timeout=5);r.raise_for_status()
  assert scan(qr)['reason']=='cancelled'
  # Both time windows overlap. Every boarding QR must still identify one exact booked leg.
  out_time=datetime.now(ZoneInfo('Europe/Istanbul'))+timedelta(minutes=5)
  back_time=out_time+timedelta(minutes=5)
  both=requests.post(base+'/api/admin/routes',auth=auth,json={
   'name':'QR round trip','origin':'Камп','destination':'Магазин','direction':'both',
   'forward_time':out_time.strftime('%H:%M'),'reverse_time':back_time.strftime('%H:%M'),'capacity':40},timeout=5)
  both.raise_for_status()
  route_id=next(r['id'] for r in requests.get(base+'/api/admin/routes',auth=auth,timeout=5).json() if r['name']=='QR round trip')
  booked=requests.post(base+'/api/book',json={'card':'123456','date':out_time.date().isoformat(),'forward':route_id,
   'reverse_date':back_time.date().isoformat(),'reverse':route_id},timeout=5)
  booked.raise_for_status()
  private_url=host+booked.json()['url']
  item=requests.post(base+'/api/find-booking',json={'card':'123456'},timeout=5).json()['items'][0]
  public_url=host+item['url']
  with sqlite3.connect(dbpath) as db:
   legs=dict(db.execute('SELECT l.id,l.direction FROM legs l JOIN bookings b ON b.id=l.booking_id WHERE b.code=?',(item['code'],)))
  def qr_payloads(image):
   return {result.text for result in zxingcpp.read_barcodes(image)}
  signed=set()
  leg_codes={}
  for leg_id,direction in legs.items():
   png=requests.get(private_url+'/qr',params={'leg_id':leg_id},timeout=5)
   png.raise_for_status()
   [payload]=qr_payloads(Image.open(io.BytesIO(png.content)))
   verified=scan(payload)
   assert verified['allowed'] and [leg['id'] for leg in verified['legs']]==[leg_id],(direction,verified)
   assert requests.get(payload,timeout=5).ok
   signed.add(payload)
   leg_codes[leg_id]=payload
  assert len(signed)==2
  for ticket_url in (private_url,public_url):
   for fmt in ('jpg','pdf'):
    file=requests.get(ticket_url+'/download/'+fmt,timeout=10)
    file.raise_for_status()
    stream=io.BytesIO(file.content)
    images=([Image.open(stream)] if fmt=='jpg' else
            [image.image for page in PdfReader(stream).pages for image in page.images])
    assert set().union(*(qr_payloads(im) for im in images))==signed,(fmt,ticket_url)
   # Each per-trip download button produces one code even on a round-trip ticket.
   for leg_id,payload in leg_codes.items():
    file=requests.get(ticket_url+'/download/jpg',params={'leg_id':leg_id},timeout=10)
    file.raise_for_status()
    assert qr_payloads(Image.open(io.BytesIO(file.content)))=={payload}
  admin_png=requests.get(base+'/api/admin/qrcodes/'+item['code']+'/image',auth=auth,timeout=5)
  admin_png.raise_for_status()
  assert qr_payloads(Image.open(io.BytesIO(admin_png.content)))==signed
  assert scan(public_url)['reason']=='trip_qr_required'
  print('PASS: public scanner HTTP, real QR, timing, cancellation, install manifest and assets')
 finally:proc.terminate();proc.wait(timeout=10)
