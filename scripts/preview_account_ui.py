"""Loopback-only design preview with sample data and disabled account mutations.

Run: python3 scripts/preview_account_ui.py
Open: http://127.0.0.1:57402/review
The installed app, cloud account and saved preferences are not accessed.
"""
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit
import json,time
ROOT = Path(__file__).resolve().parents[1] / 'voiceflow' / 'web' / 'ui'
class Preview(BaseHTTPRequestHandler):
 def reply(self,code,payload,kind='application/json'):
  body=(payload if isinstance(payload,str) else json.dumps(payload)).encode()
  self.send_response(code);self.send_header('Content-Type',kind);self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
 def do_GET(self):
  path=urlsplit(self.path).path
  if path=='/review':
   return self.reply(200,'''<!doctype html><html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Hush account preview</title><body style="font:16px/1.6 system-ui;background:#f8f8fb;color:#20202a;max-width:720px;margin:8vh auto;padding:24px"><h1>Hush account screens</h1><p>Design preview with sample data. Your installed app, account and cloud service are unchanged.</p><p><a href="/account">Sign in</a> · <a href="/account?mode=connect#port=57403&state='''+'s'*43+'&challenge='+'c'*43+'''">Connect your Mac</a> · <a href="/connection">Return to Hush</a> · <a href="/">Dashboard</a></p><p>Use your browser’s back button to return here.</p></body></html>''','text/html; charset=utf-8')
  names={'/':'index.html','/account':'account.html','/connection':'connection.html','/ui/account.js':'account.js'}
  if path in names:return self.reply(200,(ROOT/names[path]).read_text(),'text/javascript' if path.endswith('.js') else 'text/html; charset=utf-8')
  if path=='/account/session':return self.reply(200,{'connected':'mode=connect' in self.headers.get('Referer',''),'dashboard':True})
  if path=='/status':return self.reply(200,{'status':'idle','hotkey':'ctrl_l','cleanup_level':'light','asr_engine':'whisper','web_model':'base.en','ollama_model':'llama3.2:3b','desktop_account':{'connected':True,'connecting':False,'expires_at':time.time()+86400},'live_sessions':[]})
  if path=='/stats':return self.reply(200,{'total_words':128,'avg_wpm':126,'active_days':2})
  if path=='/history':return self.reply(200,[{'id':i,'ts':__import__('datetime').datetime.fromtimestamp(time.time()-i*300,__import__('datetime').timezone.utc).isoformat(),'clean':'Sample dictation for the design preview.','raw':'sample dictation for the design preview','level':'light','words':7,'app':'TextEdit','status':'final'} for i in range(1,16)])
  if path in ('/snippets','/recordings'):return self.reply(200,[])
  if path=='/events':
   self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers()
   try:
    while True:self.wfile.write(b': preview\n\n');self.wfile.flush();time.sleep(10)
   except (BrokenPipeError,ConnectionResetError):pass
   return
  self.reply(404,{'error':'Not found'})
 def do_POST(self):return self.reply(409,{'error':'Design preview only. No account changes were made.'})
 def do_DELETE(self):return self.do_POST()
 def log_message(self,*args):pass
print('Hush account design preview: http://127.0.0.1:57402/review',flush=True)
ThreadingHTTPServer(('127.0.0.1',57402),Preview).serve_forever()
