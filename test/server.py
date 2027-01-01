"""Mock Home Assistant that needs localStorage and a login. Usage: python3 test/server.py 8773

Open http://127.0.0.1:8773/local/crestron/panel.html?teststorage&v=1&path=/dashboard
"""
import http.server, os, sys, urllib.parse

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "www")
HA = """<!doctype html><title>HA</title><body><home-assistant></home-assistant><p id=o></p><script>
const q = new URLSearchParams(location.search), out = (t) => { document.getElementById('o').textContent = t; };
if (q.get('code')) { localStorage.setItem('hassTokens', q.get('code')); history.replaceState(null, '', location.pathname); }
if (!localStorage.hassTokens) location.assign('/auth/authorize?redirect_uri=' + encodeURIComponent(location.pathname + '?auth_callback=1'));
else {
  const calls = window.parent.testCalls ??= [], p = 'crestron_panel_', states = {};
  for (const e of ['input_boolean.' + p + 'proximity', 'input_number.' + p + 'light_level',
    ...['power', 'home', 'lights', 'up', 'down', 'microphone'].map((x) => 'input_button.' + p + x)]) states[e] = {};
  document.querySelector('home-assistant').hass = { connected: true, states, callService: async (...a) => { calls.push(a); } };
  out('logged in');
}
</script>"""
AUTH = """<!doctype html><title>login</title><button onclick="location.href=new URLSearchParams(location.search).get('redirect_uri')+'&code=abc'">Log in</button>"""


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/local/"):
            self.path = self.path[len("/local"):]
            return super().do_GET()
        body = (AUTH if path.startswith("/auth/") else HA).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
