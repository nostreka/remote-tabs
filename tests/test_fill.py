# SPDX-License-Identifier: MPL-2.0
"""A login from the broker goes only into the form it was asked for, and nothing of it stays behind."""

import json
import ssl
import subprocess
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs

import test_home
from remote_tabs import browser, gecko, protocol, service, tab
from remote_tabs.home import select

NAME, PASSWORD, CODE = "ala@example.test", "zażółć 🔑 made up", "481516"
LOGIN = {"username": NAME, "password": PASSWORD}
STYLE = "<!doctype html><meta charset=utf-8><style>input,button{display:block;margin:5px;height:30px}</style>"
USER = "<input name=user autocomplete=username>"
SECRET = "<input name=pw type=password>"
FORM = f"<form method=post action=/check>{USER}{SECRET}<button>Sign in</button></form>"
CODES = "<input class=code maxlength=1 autocomplete=one-time-code style='width:30px'>" * 6
# Sends what the fields hold without leaving the page, as an application does.
SEND = """const send = () => fetch('/api', { method: 'POST', body: new URLSearchParams(
  [...document.querySelectorAll('input')].map(i => [i.name || i.className, i.value])) })
  const one = selector => document.querySelector(selector)
  const listen = (el, name, act) => el.addEventListener(name, e => { e.preventDefault(); act(e) })"""
SCRIPT = f"<script>{SEND}\n"
PING = """<iframe name=quiet hidden></iframe><form id=ping action=/pinged target=quiet><input name=session value=1 type=hidden></form>
  <script>const ping = () => document.querySelector('#ping').submit()\n"""

PAGES = {
    "/plain": FORM,
    "/home": "<title>Home</title><h1>Welcome</h1>",
    "/prefilled": FORM.replace("name=user", "name=user value=somebody@else.test"),
    # The name first, then the password on another page.
    "/first": f"<form method=post action=/second>{USER}<button>Next</button></form>",
    "/second": f"<form method=post action=/check><input name=known type=hidden value='{NAME}'>{SECRET}<button>Sign in</button></form>",
    # The same in one document, which sends both together.
    "/steps": f"""<form>{USER}<button>Next</button></form>{SCRIPT}
      listen(one('form'), 'submit', () => {{
        if (one('[name=pw]')) return send().then(() => {{ document.body.innerHTML = '<h1>Welcome</h1>' }})
        setTimeout(() => one('button').insertAdjacentHTML('beforebegin', "{SECRET}"), 700)
      }})</script>""",
    "/late": f"""<form method=post action=/check>{USER}{SECRET}<button disabled>Sign in</button></form><script>
      document.querySelector('[type=password]').oninput = () =>
        setTimeout(() => {{ document.querySelector('button').disabled = false }}, 600)</script>""",
    "/never": f"<form method=post action=/check>{USER}{SECRET}<button disabled>Sign in</button></form>",
    "/formless": f"""<div>{USER}{SECRET}<button>Sign in</button></div>{SCRIPT}
      listen(one('[name=pw]'), 'change', () => {{}})
      one('[name=pw]').onkeydown = e => {{ if (e.key === 'Enter') send().then(() => {{ location = '/home' }}) }}</script>""",
    "/shadow": f"""<main></main>{SCRIPT}
      const root = one('main').attachShadow({{ mode: 'open' }})
      root.innerHTML = '{FORM}'</script>""",
    "/code": f"""<form method=post action=/check>{CODES}</form>{SCRIPT}
      const boxes = [...document.querySelectorAll('.code')]
      boxes.forEach((box, i) => box.oninput = () => {{
        if (box.value) boxes[i + 1]?.focus()
        if (boxes.every(b => b.value) && !window.done) window.done = send().then(() => {{ location = '/home' }})
      }})</script>""",
    # Refuses the password and keeps the page, as many applications do.
    "/wrong": f"""<form>{USER}{SECRET}<button>Sign in</button></form><p></p>{SCRIPT}
      listen(one('form'), 'submit', () => send().then(() => {{ one('p').textContent = 'Wrong password' }}))</script>""",
    # The answer of the server is an application, which knows the person a moment later.
    "/slow-welcome": FORM.replace("/check", "/entered"),
    "/entering": f"""{FORM}<script>setTimeout(() => {{ document.body.innerHTML = '<h1>Welcome</h1>' }}, 1200)</script>""",
    "/locks-name": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => {{
      one('[name=user]').disabled = true
      send().then(() => setTimeout(() => {{ document.body.innerHTML = '<h1>Welcome</h1>' }}, 1200)) }})</script>""",
    "/asks-code": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => send().then(() => {{
      one('form').innerHTML = '<input name=code autocomplete=one-time-code><button>Go</button>' }}))</script>""",
    # Listens for a click on its only button, which Enter in a field does not press.
    "/click": f"""<form>{USER}{SECRET}<button type=button>Sign in</button></form>{SCRIPT}
      listen(one('button'), 'click', e => e.isTrusted && send().then(() => {{ location = '/home' }}))</script>""",
    "/two-buttons": f"<form>{USER}{SECRET}<button type=button>Show</button><button type=button>Sign in</button></form>",
    "/required": FORM.replace("<button>", "<input name=company required><button>"),
    "/leaves": f"""{FORM.replace("<button", "<button disabled")}<script>
      document.querySelector('[name=pw]').oninput = () => {{ location = '/plain' }}</script>""",
    "/dies": FORM.replace("/check", "/die"),
    "/stuck": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => {{
      for (const i of document.querySelectorAll('input')) i.disabled = true }})</script>""",
    "/never-answers": FORM.replace("/check", "/hold"),
    "/new-tab": FORM.replace("<form", "<form target=_blank"),
    "/new-tab-address": f"<form target=_blank action=/home>{USER}{SECRET}<button>Sign in</button></form>",
    "/frame-address": f"<form target=inner action=/home>{USER}{SECRET}<button>Sign in</button></form><iframe name=inner></iframe>",
    # A window of the page searches while the login is on its way.
    "/helper": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => {{
      window.open('/search')
      send().then(() => setTimeout(() => {{ document.body.innerHTML = '<h1>Welcome</h1>' }}, 1500)) }})</script>""",
    "/search": "<form action=/found><input name=q value=shoes></form><script>document.querySelector('form').submit()</script>",
    # A hidden frame keeps the session alive, after a form or a script sent the login.
    "/ping": f"""{FORM.replace("/check", "/slowly")}{PING}
      document.querySelector('form').onsubmit = () => setTimeout(ping, 100)</script>""",
    "/ping-app": f"""{FORM}{PING}{SEND}
      listen(one('form'), 'submit', () => {{
        send().then(() => setTimeout(() => {{ document.body.innerHTML = '<h1>Welcome</h1>' }}, 500))
        setTimeout(ping, 100) }})</script>""",
    # Tells another site about the device while the password is typed.
    "/device": f"""{FORM}<iframe name=quiet hidden></iframe><form id=d method=post action="https://www.two.test/" target=quiet></form>
      <script>document.querySelector('[name=pw]').oninput = () => document.querySelector('#d').submit()</script>""",
    "/to-http": FORM.replace("/check", "/repeat-http"),
    "/to-https": FORM.replace("/check", "/repeat-https"),
    # Sends the login without any form.
    "/returns-false": f"""{FORM}{SCRIPT}one('button').onclick = () => {{ send(); return false }}</script>""",
    # The person's own data on the page after the sign-in.
    "/profile": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => send().then(() => {{
      document.body.innerHTML = '<h1>Welcome</h1><input name=email value={NAME}>'
      one('input').oninput = send }}))</script>""",
    "/script-address": f"""<form action=/home>{USER}{SECRET}<button>Sign in</button></form>{SCRIPT}
      listen(one('form'), 'submit', () => one('form').submit())</script>""",
    "/script-swap": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => {{
      one('form').action = 'https://www.two.test/'; one('form').submit() }})</script>""",
    "/script-typing": f"""<form action=/home>{USER}{SECRET}<button>Sign in</button></form><script>
      document.querySelector('[name=pw]').oninput = e => e.target.form.submit()</script>""",
    "/hidden-copy": f"""{FORM}<form id=other action=/home><input type=hidden name=copy></form>{SCRIPT}
      listen(one('form'), 'submit', () => {{ one('[name=copy]').value = one('[name=pw]').value; one('#other').submit() }})</script>""",
    "/base": f"<base href='https://www.two.test/'>{FORM.replace('action=/check', 'action=" "')}",
    "/base-empty": f"<base href='https://www.two.test/'>{FORM.replace('action=/check', 'action')}",
    "/elsewhere": FORM.replace("/check", "/away"),
    "/again": FORM.replace("/check", "/second-try"),
    "/question": f"""{FORM}<script>document.querySelector('form').onsubmit = e => {{
      e.preventDefault(); alert('Really?') }}</script>""",
    "/interrupts": f"""{FORM}<script>document.querySelector('[name=pw]').oninput = () => alert('Caps lock?')</script>""",
    "/busy": f"""{FORM}{SCRIPT}listen(one('form'), 'submit', () => {{
      let n = 0
      setInterval(() => {{ one('button').textContent = n++ }}, 20)
    }})</script>""",
    # Everything a page may do with a value it was given.
    "/copies": f"""{FORM}<input name=copy><textarea></textarea>{SCRIPT}
      one('[name=pw]').oninput = e => {{ one('[name=copy]').value = one('textarea').value = e.target.value }}
      listen(one('form'), 'submit', () => {{
        one('[name=pw]').type = 'text'
        const other = one('[name=user]').cloneNode()
        other.value = one('[name=user]').value
        one('[name=user]').replaceWith(other)
        send()
      }})</script>""",
    # Its script remembers the value and draws the field from that.
    "/remembers": f"""{FORM}<a>Show</a>{SCRIPT}
      const state = {{}}
      const draw = () => {{ for (const i of document.querySelectorAll('input')) if (i.value !== (state[i.name] ?? '')) i.value = state[i.name] ?? '' }}
      for (const i of document.querySelectorAll('input')) i.oninput = () => {{ state[i.name] = i.value; setTimeout(draw) }}
      show = () => {{ one('[name=pw]').type = 'text'; draw() }}
      listen(one('form'), 'submit', send)</script>""",
    "/address": f"<form action=/home>{USER}{SECRET}<button>Sign in</button></form>",
    "/swaps": f"""{FORM}<script>document.querySelector('[name=pw]').oninput = e => {{
      e.target.form.action = 'https://www.two.test/' }}</script>""",
    "/typed-swap": f"""{FORM}<script>document.querySelector('form').onsubmit = e => {{
      e.target.action = 'https://www.two.test/' }}</script>""",
    # Never a sign-in.
    "/new": f"<form method=post>{USER}<input type=password autocomplete=new-password><button>Join</button></form>",
    "/change": f"<form method=post>{SECRET}<input type=password><button>Change</button></form>",
    "/card": f"<form method=post>{USER}<input autocomplete=cc-number>{SECRET}<button>Pay</button></form>",
    "/insecure": f"<form method=post action=http://app.one.test/>{USER}{SECRET}<button>Go</button></form>",
    "/letter": "<form method=post><input type=email name=email><button>Subscribe</button></form>",
    "/frame": "<iframe src=/plain style='width:600px;height:400px'></iframe>",
    "/key": """<button>Continue</button><script>
      document.querySelector('button').onclick = () => navigator.credentials.get({ publicKey: {
        challenge: new Uint8Array([1, 2, 255]), rpId: 'two.test',
        allowCredentials: [{type: 'public-key', id: new Uint8Array([7, 8])}]
      }}).then(c => parent.postMessage(c.id, '*'), e => parent.postMessage(e.name, '*'))</script>""",
    "/button": f"""<form method=post action=/check>{USER}{SECRET}
      <button formaction="https://www.two.test/in">Sign in</button></form>""",
    # Two ways to sign in, far apart. Only one of them is in view.
    "/apart": f"""<form method=post action=/second>{USER}<button>Next</button></form><div style="height:3000px"></div>
      <form method=post action=/check>{SECRET}<button>Sign in</button></form>""",
    "/apart-formless": f"""{USER}<div style="height:3000px"></div>{SECRET}""",
    "/below": f'<input name=q><div style="height:3000px"></div>{FORM}',
    # A trap for robots, and a second form further down.
    "/trap": f"""<form method=post action=/check>{USER}
      <input name=website style="position:absolute;left:-9999px"><input name=off type=password hidden>{SECRET}
      <button>Sign in</button></form><div style="height:3000px"></div><form>{SECRET}</form>""",
}


class Site(test_home.Site):
    got = []

    def do_GET(self):
        if self.path not in PAGES:
            return super().do_GET()
        self.page(PAGES[self.path])

    def page(self, body):
        body = (STYLE + body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if "=" in body:
            form = {k: "".join(v) for k, v in parse_qs(body).items()}
            self.got.append((self.path, form))
        if self.path == "/second":
            return self.page(PAGES["/second"])
        if self.path == "/die":
            self.close_connection = True
            return self.connection.close()
        if self.path == "/hold":
            self.server.release.wait(20)
        if self.path == "/api":
            time.sleep(0.2)
            return self.page("")
        if self.path == "/slowly":
            time.sleep(0.7)
        if self.path.startswith("/repeat-"):
            # The browser has to send the same again.
            self.send_response(308)
            self.send_header("Location", self.server.repeat[self.path] + "check")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        away = {"/away": self.server.away, "/entered": "/entering", "/second-try": "/again"}.get(self.path, "/home")
        self.send_response(303)
        self.send_header("Location", away)
        self.end_headers()


class Fill(unittest.TestCase):
    only_fixture, broker = (getattr(test_home.HomeTest, name) for name in ("only_fixture", "broker"))
    owner = {"role": "owner", "peer": "phone"}

    def site(self, host):
        return self.url.replace("app.one.test", host)

    def setUp(self):
        with patch.object(test_home, "Site", Site):
            test_home.HomeTest.setUp(self)
        self.enterContext(patch.object(gecko, "address", self.only_fixture))
        self.enterContext(patch.object(Site, "got", []))
        self.http = self.url
        # Firefox only reports a sign-in on a page that came over HTTPS.
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        cert, key = self.state / "cert.pem", self.state / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-days", "2", "-subj", "/CN=fixture", "-keyout", key, "-out", cert],
            check=True, capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"https://app.one.test:{server.server_port}/"
        insecure = self.http.replace("127.0.0.1", "app.one.test")
        server.repeat = {"/repeat-http": insecure, "/repeat-https": self.site("www.two.test")}
        server.release = threading.Event()
        self.addCleanup(server.release.set)
        server.away = self.site("www.two.test") + "home"

    def only_fixture(self, url):
        insecure = self.http.replace("127.0.0.1", "app.one.test")
        if not url.startswith((insecure, *map(self.site, ("app.one.test", "www.two.test", "github.io")))):
            raise ValueError()
        return url

    @contextmanager
    def session(self, scope="shared"):
        with self.broker() as (home, call, agent, command):
            with home.lock:
                home.browser.window("""Cc["@mozilla.org/security/certoverride;1"].getService(Ci.nsICertOverrideService)
                    .setDisableAllSecurityChecksAndLetAttackersInterceptMyData(true)""")
            settings = home.settings()
            call("settings", revision=settings["revision"], scope=scope, **{"as": self.owner})
            self.home, self.call, self.command = home, call, command
            self.start = lambda: agent("host", "a")
            self.agent = self.start()
            yield

    def open(self, path, host="app.one.test"):
        reply = self.call("open", url=self.site(host) + path[1:], **{"as": self.agent})
        self.assertEqual(reply["outcome"], "done", reply)
        self.tab = reply["tab"]
        return self.look()

    def look(self, op="inspect"):
        return self.command(self.agent, self.tab, op=op).get("signIn")

    def ask(self, form, values, **params):
        asked = {k: form[k] for k in ("origin", "target")}
        q = dict(tab=self.tab, generation=1, values=values, **{"as": self.agent}) | asked | params
        return self.send("fill", **q)

    def fill(self, form, values=LOGIN, **params):
        return self.receive(self.ask(form, values, **params))

    def page(self, script, *args):
        with self.home.lock:
            page = self.home.pages[self.tab]
            select(self.home.browser, page.handle, page.id)
            return self.home.browser.content(script, *args)

    def left(self):
        """What any field of the page still holds, seen by the page itself."""
        return self.page("""const all = tree => [...tree.querySelectorAll('*')].flatMap(el =>
              [...(el.localName === 'input' || el.localName === 'textarea' ? [el.value] : []),
               ...(el.openOrClosedShadowRoot && !el.matches('input,textarea') ? all(el.openOrClosedShadowRoot) : [])])
            return all(document).filter(Boolean)""")

    def clean(self, reply, *values):
        for value in values or (NAME, PASSWORD, CODE):
            self.assertNotIn(value, json.dumps(reply, ensure_ascii=False))
            self.assertNotIn(value, "".join(self.left()))

    def test_passkey_in_frame(self):
        """Only a frame with permission to use a security key may ask the holder's device."""
        def act(op, **q):
            return self.command(self.owner, self.tab, 2, op=op, **q)

        def reported(key):
            # Both the request to the browser and the frame's postMessage are asynchronous.
            deadline = time.monotonic() + 5
            while not (value := act("inspect").get(key)) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(value, key)
            return value

        with self.session():
            site = self.site("www.two.test").rstrip("/")
            for allowed in (False, True):
                permission = f'allow="publickey-credentials-get {site}"' if allowed else ""
                page = f'''<script>onmessage = e => document.title = e.data</script>
                    <iframe {permission} src="{site}/key"></iframe>'''
                with self.subTest(allowed=allowed), patch.dict(PAGES, {"/login": page}):
                    self.open("/login")
                    self.call("control", tab=self.tab, controller="owner", private=True, **{"as": self.owner})
                    scene = act("inspect")
                    button = next(c for c in scene["controls"] if c["name"] == "Continue")
                    point = {k: button[k] for k in ("x", "v", "id")}
                    clicked = act("point", rev=scene["rev"], y=0, frame=0, metadataOnly=True, **point)
                    self.assertNotIn("refused", clicked)
                    if not allowed:
                        self.assertEqual(reported("title"), "NotAllowedError")
                        self.assertNotIn("passkey", act("inspect"))
                        continue
                    asked = reported("passkey")
                    self.assertEqual(asked["url"], site + "/key")
                    self.assertTrue(asked["clicked"])
                    self.assertEqual(asked["options"]["rpId"], "two.test")
                    self.assertEqual(asked["options"]["allowCredentials"][0]["id"], "Bwg")
                    response = dict(clientDataJSON="e30", authenticatorData="AAE", signature="CQ")
                    answer = dict(id="Bwg", rawId="Bwg", type="public-key", response=response)
                    self.assertNotIn("refused", act("passkey", id=asked["id"], credential=answer))
                    self.assertEqual(reported("title"), "Bwg")

    def test_kinds_of_sites(self):
        """A login must arrive once and as typed on every kind of page that is supported, and the reply must name what the page wants next."""
        with self.session():
            for path, asked, host in (
                ("/slow-welcome", ["username", "password"], "app.one.test"),
                ("/locks-name", ["username", "password"], "app.one.test"),
                ("/click", ["username", "password"], "app.one.test"),
                ("/plain", ["username", "password"], "app.one.test"),
                ("/prefilled", ["username", "password"], "github.io"),
                ("/late", ["username", "password"], "app.one.test"),
                ("/formless", ["username", "password"], "app.one.test"),
                ("/shadow", ["username", "password"], "app.one.test"),
                ("/trap", ["username", "password"], "app.one.test"),
                ("/elsewhere", ["username", "password"], "app.one.test"),
            ):
                with self.subTest(path):
                    Site.got.clear()
                    form = self.open(path, host)
                    origin = self.site(host).rstrip("/")
                    site = None if host == "github.io" else "one.test"
                    self.assertEqual(form, dict(origin=origin, site=site, target=origin, targetSite=site, fields=asked))
                    reply = self.fill(form)
                    self.assertEqual((reply.get("filled"), reply["outcome"], reply.get("signIn")), (True, "done", None), reply)
                    ((_, got),) = Site.got
                    self.assertEqual((got["user"], got["pw"]), (NAME, PASSWORD))
                    self.assertFalse(got.get("website"))
                    self.clean(reply)
            self.assertEqual(self.command(self.agent, self.tab, op="inspect")["url"], self.site("www.two.test") + "home")

    def test_steps(self):
        """The password after the name, on another page or in the same document, must get both to the site, and a split code must be sent once."""
        with self.session():
            first = self.open("/first")
            self.assertEqual(first["fields"], ["username"])
            second = self.fill(first)["signIn"]
            self.assertEqual(second["fields"], ["password"])
            self.assertNotIn("signIn", self.fill(second, {"password": PASSWORD}))
            self.assertEqual(Site.got, [("/second", {"user": NAME}), ("/check", {"known": NAME, "pw": PASSWORD})])

            for values in ({"password": PASSWORD}, LOGIN):
                Site.got.clear()
                reply = self.fill(self.open("/steps"), {"username": NAME})
                self.assertEqual(reply["signIn"]["fields"], ["username", "password"])
                # The site sends the name with the password.
                self.assertEqual(self.left(), [NAME])
                self.assertNotIn("signIn", self.fill(reply["signIn"], values))
                self.assertEqual(Site.got, [("/api", {"user": NAME, "pw": PASSWORD})])
            # Without a second fill nobody finds the name there.
            self.fill(self.open("/steps"), {"username": NAME})
            self.assertEqual(self.look()["fields"], ["username", "password"])
            self.assertEqual(self.left(), [])

            Site.got.clear()
            code = self.open("/code")
            self.assertEqual(code["fields"], ["otp"])
            self.assertTrue(self.fill(code, {"otp": CODE})["filled"])
            self.assertEqual(Site.got, [("/api", {"code": CODE})])

    def test_unclear_ends(self):
        """A login that was never sent, or a page that never answered, must not look like a sign-in or like a refused password."""
        self.enterContext(patch.object(service, "FILL_SECONDS", 5))
        with self.session():
            for path, reason, outcome in (
                ("/required", "unsent", "unknown"),
                ("/two-buttons", "unsent", "unknown"),
                ("/returns-false", "unsent", "unknown"),
                ("/leaves", "unsent", "unknown"),
                ("/dies", "unfinished", "done"),
                ("/stuck", "unfinished", "done"),
                ("/never-answers", "unfinished", "done"),
            ):
                with self.subTest(path):
                    reply = self.fill(self.open(path))
                    self.assertEqual((reply.get("refused"), reply["outcome"]), (reason, outcome))
                    if path != "/dies":
                        self.clean(reply)

            opener = self.open("/new-tab")
            before = set(self.home.records)
            reply = self.fill(opener)
            self.assertEqual((reply.get("refused"), reply["outcome"]), ("unfinished", "done"))
            (new,) = set(self.home.records) - before
            seen = self.command(self.agent, new, op="inspect")
            self.assertEqual(seen["title"], "Home")
            self.clean([seen, self.home.catalog()])
            self.assertNotIn(NAME, (self.state / "tabs").read_text())

    def test_other_forms(self):
        """Only forms of the page itself may be stopped, and once the login is out none of them may decide how it ended."""
        with self.session():
            with self.subTest("/helper"):
                before = set(self.home.records)
                self.assertNotIn("signIn", reply := self.fill(self.open("/helper")))
                self.assertTrue(reply.get("filled"), reply)
                (new,) = set(self.home.records) - before - {self.tab}
                self.assertTrue(self.command(self.agent, new, op="inspect")["url"].endswith("/found?q=shoes"))
            for path in ("/ping", "/ping-app", "/device"):
                with self.subTest(path):
                    self.enterContext(patch.object(Site, "accept_languages", {}))
                    self.assertNotIn("signIn", reply := self.fill(self.open(path)))
                    self.assertTrue(reply.get("filled"), reply)
                    self.assertFalse([p for p in Site.accept_languages if p.startswith("/pinged")])

    def test_repeated_by_a_redirect(self):
        """A server may pass the login on to another HTTPS site, but nothing may repeat it over plain HTTP."""
        with self.session():
            reply = self.fill(self.open("/to-http"))
            self.assertEqual((reply.get("refused"), reply["outcome"]), ("unfinished", "done"))
            self.assertEqual([path for path, _ in Site.got], ["/repeat-http"])
            Site.got.clear()
            self.assertTrue(self.fill(self.open("/to-https"))["filled"])
            self.assertEqual([path for path, _ in Site.got], ["/repeat-https", "/check"])

    def test_what_follows_a_password(self):
        """A form for a code must come at once, a wrong password only when its form has stayed, and the person's own data must survive."""
        with self.session():
            for path, fields, soon in (("/asks-code", ["otp"], True), ("/again", ["username", "password"], False)):
                with self.subTest(path):
                    form = self.open(path)
                    began = time.monotonic()
                    self.assertEqual(self.fill(form)["signIn"]["fields"], fields)
                    self.assertEqual(time.monotonic() - began < 3, soon)
            with self.subTest("/profile"):
                Site.got.clear()
                self.assertNotIn("signIn", self.fill(self.open("/profile")))
                self.assertEqual(self.left(), [NAME])
                # The application would have saved an emptied field.
                self.assertEqual(len(Site.got), 1)

    def test_never_a_sign_in(self):
        """Anything that is not surely a sign-in must neither be reported nor filled, nor may anybody but the agent in control hear of one."""
        with self.session():
            for path in ("/new", "/change", "/card", "/insecure", "/letter", "/frame", "/home"):
                with self.subTest(path):
                    self.assertIsNone(self.open(path))
                    origin = self.site("app.one.test").rstrip("/")
                    reply = self.fill(dict(origin=origin, target=origin))
                    self.assertEqual((reply["refused"], reply["outcome"]), ("changed", "refused"))
            for path, site in (("/button", "two.test"), ("/base", "two.test"), ("/base-empty", "one.test")):
                self.assertEqual(self.open(path)["targetSite"], site)
            plain = self.call("open", url=self.http.replace("127.0.0.1", "app.one.test") + "plain", **{"as": self.agent})
            self.assertNotIn("signIn", self.command(self.agent, plain["tab"], op="inspect"))
            form = self.open("/plain")
            self.assertEqual(self.look("snapshot"), form)
            # The same scripts serve tabs on a person's own computer.
            with self.home.lock:
                look = dict(op="fill", step="look", privateInput=True)
                gecko = self.home.pages[self.tab].tab.gecko
                self.assertTrue(gecko.content(look)["form"])
                self.assertIsNone(gecko.content(look | {"desktop": True})["form"])
            self.assertNotIn("signIn", self.command(self.owner, self.tab, op="inspect"))
            for asked in (dict(origin=self.site("www.two.test").rstrip("/")), dict(target="https://www.two.test")):
                self.assertEqual(self.fill(form, **asked)["refused"], "changed")
            # Another page of the same site came in between.
            with self.home.lock:
                self.home.browser.content("location = '/home'")
            self.assertEqual(self.fill(form)["refused"], "changed")
            # The person took over, and later in private. An invited agent never signs in either.
            form = self.open("/plain")
            self.call("control", tab=self.tab, controller="owner", **{"as": self.owner})
            self.assertIsNone(self.look())
            self.assertEqual(self.fill(form, generation=2)["refused"], "controller")
            self.call("control", tab=self.tab, controller="owner", private=True, **{"as": self.owner})
            self.assertEqual(self.command(self.agent, self.tab, op="inspect")["refused"], "private")
            self.assertEqual(self.fill(form, generation=3)["refused"], "private")
            self.tab = self.call("personal", url=self.url + "plain", **{"as": self.owner})["tab"]
            thread = {k: self.agent[k] for k in ("peer", "environment", "thread")}
            self.call("invite", tab=self.tab, generation=1, target=thread, **{"as": self.owner})
            self.call("control", tab=self.tab, controller="executor", **{"as": self.owner})
            self.assertIn("Sign in", json.dumps(self.command(self.agent, self.tab, op="inspect")["controls"]))
            self.assertIsNone(self.look())
            self.assertEqual(self.fill(form, generation=3)["refused"], "protected")
            self.assertEqual(Site.got, [])

    def test_only_in_view(self):
        """Only a form in view may be reported, another one further away must not hide it, and scripts that nobody asked must say nothing."""
        with self.session():
            for path, above, below in (
                ("/apart", ["username"], ["password"]),
                ("/apart-formless", ["username"], ["password"]),
                ("/below", None, ["username", "password"]),
            ):
                with self.subTest(path):
                    form = self.open(path)
                    self.assertEqual(form and form["fields"], above)
                    self.page("scrollTo(0, 1500)")
                    self.assertIsNone(self.look())
                    self.page("scrollTo(0, 9999)")
                    self.assertEqual(self.look()["fields"], below)
            # The desktop browser packs the same scripts for tabs on a person's own computer.
            self.assertTrue(self.open("/plain"))
            with self.home.lock:
                gecko = self.home.pages[self.tab].tab.gecko
                for params in ({}, {"desktop": True}, {"privateInput": True}, {"signIn": True}):
                    for op in ("map", "state"):
                        reply = gecko.content(dict(params, op=op, thread=True))
                        self.assertFalse({"signIn", "form", "target"} & reply.keys(), (op, params))

    def test_storage_of_a_thread(self):
        """A tab with storage of its own must never be offered, because its login would stay with one thread."""
        with self.session("thread"):
            self.assertIsNone(self.open("/plain"))
            origin = self.url.rstrip("/")
            self.assertEqual(self.fill(dict(origin=origin, target=origin))["refused"], "protected")

    def test_stopped_before_sending(self):
        """A login must stay on this computer if the page would send it elsewhere or into an address."""
        with self.session():
            for path, reason in (("/address", "address"), ("/swaps", "changed"), ("/typed-swap", "changed"),
                                 ("/interrupts", "dialog"), ("/script-address", "address"),
                                 ("/script-swap", "changed"), ("/script-typing", "address"),
                                 ("/new-tab-address", "address"), ("/frame-address", "address"), ("/hidden-copy", "address")):
                with self.subTest(path):
                    reply = self.fill(self.open(path))
                    self.assertEqual((reply["refused"], reply["outcome"]), (reason, "refused"))
                    # A page that sends its form on every input can do so once more with the emptied fields.
                    emptied = "/home?user=&pw=" if path == "/script-typing" else path
                    self.assertIn(self.page("return location.pathname + location.search"), (path, emptied))
                    self.clean(reply)
            self.assertEqual(Site.got, [])
            for file in ("tabs", "kept"):
                if (self.state / file).exists():
                    self.assertNotIn(NAME, (self.state / file).read_text())

    def test_nothing_stays_behind(self):
        """Whatever a page did with the fields, no agent may find the login there afterwards, also not on the way back or by undoing."""
        self.enterContext(patch.object(service, "FILL_SECONDS", 3))
        with self.session():
            for path in ("/wrong", "/copies", "/remembers", "/never", "/question", "/busy"):
                with self.subTest(path):
                    reply = self.fill(self.open(path))
                    self.clean(reply, PASSWORD)
                    if path == "/never":
                        self.assertEqual((reply["refused"], reply["outcome"]), ("disabled", "refused"))
                    elif path == "/question":
                        self.assertEqual((reply["refused"], reply["outcome"]), ("dialog", "done"))
                    else:
                        # The same form asks for a password again. The broker takes that for a refusal.
                        self.assertEqual((reply["filled"], reply["signIn"]["fields"]), (True, ["username", "password"]))
                    self.assertEqual(reply.get("dialog", {}).get("message"), "Really?" if path == "/question" else None)
                    self.clean(self.command(self.agent, self.tab, op="snapshot"), PASSWORD)
                    # The page itself wrote the name into another field.
                    self.assertEqual(self.left(), [NAME] if path == "/copies" else [])
                    if path == "/remembers":
                        self.page("window.wrappedJSObject.show()")
                        self.assertEqual(self.left(), [])
                    if path == "/question":
                        question = dict(rev=1, id=reply["dialog"]["id"], accept=True, text=None, frame=0)
                        scene = self.command(self.agent, self.tab, op="inspect")
                        self.command(self.agent, self.tab, 1, op="dialog", **question | {"rev": scene["rev"]})
                        self.assertEqual(self.left(), [])

            scene = self.command(self.agent, self.tab, op="inspect")
            user = next(c for c in scene["controls"] if c["field"])
            point = dict(rev=scene["rev"], y=0, frame=0, metadataOnly=True)
            focus = self.command(self.agent, self.tab, 1, op="point", **{k: user[k] for k in ("id", "x", "v")}, **point)["focus"]
            self.command(self.agent, self.tab, 1, op="key", key="z", ctrl=True, id=focus["id"], **point)
            self.assertEqual(self.left(), [])

            self.assertTrue(self.fill(self.open("/plain"))["filled"])
            scene = self.command(self.agent, self.tab, op="inspect")
            self.command(self.agent, self.tab, 1, op="back", rev=scene["rev"], metadataOnly=True)
            self.assertEqual(self.page("return location.pathname"), "/plain")
            self.assertEqual(self.left(), [])

            for held in (self.home.ledger, [vars(page) for page in self.home.pages.values()], self.home.catalog()):
                self.clean(repr(held))
            for file in self.state.iterdir():
                if file.is_file() and file.name != "gecko.sock":
                    self.assertNotIn(PASSWORD, file.read_bytes().decode(errors="replace"))

    def test_a_page_at_work(self):
        """While a page works on a login, other tabs must stay usable, its own commands wait, and whoever takes over gets it at once and empty."""
        with self.session():
            self.open("/plain")
            other = self.tab
            for end in ("takeover", "run", "sign out", "broker"):
                with self.subTest(end):
                    form = self.open("/busy")
                    filling = self.ask(form, LOGIN)
                    deadline = time.monotonic() + 5
                    while not self.home.loading and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(self.home.loading)
                    waiting = self.send("command", tab=self.tab, command={"op": "inspect"}, **{"as": self.agent})
                    began = time.monotonic()
                    self.assertEqual(self.command(self.agent, other, op="snapshot")["title"], "")
                    self.assertLess(time.monotonic() - began, 3)
                    self.assertFalse(self.arrived(filling))
                    self.assertFalse(self.arrived(waiting))
                    began = time.monotonic()
                    if end == "takeover":
                        self.call("control", tab=self.tab, controller="owner", **{"as": self.owner})
                        reply = self.receive(filling)
                        self.assertEqual(reply["refused"], "controller")
                        self.assertNotIn("signIn", self.receive(waiting))
                    elif end == "run":
                        self.agent = self.start()
                        reply = self.receive(filling)
                        self.assertEqual((reply["refused"], self.receive(waiting)["refused"]), ("revoked", "revoked"))
                    elif end == "sign out":
                        signing_out = self.send("signout", site="one.test", **{"as": self.owner})
                        reply = self.receive(filling)
                        self.assertEqual((reply["refused"], reply["outcome"]), ("changed", "unknown"))
                    else:
                        with self.home.guard:
                            broker, self.home.broker = self.home.broker, None
                        while self.home.pages[self.tab].filled and time.monotonic() < began + 5:
                            time.sleep(0.01)
                        self.home.broker = broker
                        reply = {}
                    self.assertLess(time.monotonic() - began, 3)
                    if end == "sign out":
                        self.receive(signing_out)
                        self.receive(waiting)
                    self.assertNotIn("filled", reply)
                    self.clean(reply)
