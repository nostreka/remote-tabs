# SPDX-License-Identifier: MPL-2.0
"""Offline integration tests against an isolated, unmodified Firefox."""

import io
import os
import time
import unittest
from unittest.mock import patch

from PIL import Image

from remote_tabs.browser import BrowserError, firefox
from remote_tabs.protocol import command
from remote_tabs.tab import Tab, sample


class Interaction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = cls.enterClassContext(firefox(os.environ.get("FIREFOX", "firefox")))
        cls.tab = Tab(cls.browser)

    def setUp(self):
        self.rev = 0
        self.frame = 0
        self.first = self.send("sample")

    def send(self, op, **params):
        q = dict(op=op, rev=self.rev, frame=self.frame, y=0)
        q.update(params)
        reply, self.data = self.tab.request(command(q))
        if "rev" in reply:
            self.rev = reply["rev"]
        if "frame" in reply:
            self.frame = reply["frame"]
        return reply

    def coords(self, selector):
        x, v = self.browser.content(
            """let r=document.querySelector(arguments[0]).getBoundingClientRect();
            return [Math.floor(r.x+r.width/2),Math.floor(r.y+r.height/2)]""",
            selector,
        )
        return x, v

    def target(self, x, v, scene=None):
        boxes = (scene or self.first)["boxes"]
        return next(b[0] for b in boxes if b[1] <= x < b[1] + b[3] and b[2] <= v < b[2] + b[4])

    def click(self, selector):
        x, v = self.coords(selector)
        return self.send("point", x=x, v=v, id=self.target(x, v))

    def test_native_select(self):
        """Only live enabled options can change the list, with one event pair and no submit."""
        self.browser.content("""
            document.body.innerHTML = '<form><label>Choice<select>' +
              '<option value="1">One</option><option value="2" label="Two">Other</option>' +
              '<option style="display:none">Hidden</option>' +
              '<optgroup disabled><option value="3">Three</option></optgroup></select></label></form>'
            this.events = []
            for (const type of ['input', 'change', 'submit']) {
              document.body.addEventListener(type, event => {
                this.events.push(event.type)
                event.preventDefault()
              })
            }
        """)
        scene = self.tab.inspect("map", thread=True)
        target = next(item for item in scene["controls"] if "options" in item)
        first, second, disabled = target["options"]
        self.assertTrue(first["selected"])
        self.assertEqual((second["label"], second["value"]), ("Two", "2"))
        self.assertTrue(disabled["disabled"])
        point = {k: target[k] for k in ("id", "x", "v")}

        def choose(option):
            q = command(dict(op="select", rev=self.rev, y=0, option=option["id"], **point))
            return self.tab.request(dict(q, metadataOnly=True))[0]

        self.assertEqual(choose(disabled)["refused"], "option")
        self.assertEqual(choose(second)["selected"], ["2"])
        self.assertEqual(choose(second)["selected"], ["2"])
        self.assertEqual(choose(first)["selected"], ["1"])
        self.browser.content("document.querySelector('select').options[1].hidden = true")
        self.assertEqual(choose(second)["refused"], "option")
        self.browser.content("document.querySelector('select').options[1].hidden = false")
        self.browser.content("document.querySelector('select').disabled = true")
        self.assertEqual(choose(second)["refused"], "protected")
        self.browser.content("document.querySelector('select').disabled = false")
        self.browser.content("document.querySelector('select').options[1].value = 'changed'")
        self.assertEqual(choose(second)["refused"], "option")
        self.browser.content("""
            const el = document.querySelector('select')
            el.replaceWith(el.cloneNode(true))
        """)
        self.assertEqual(choose(second)["refused"], "moved")
        self.assertEqual(self.browser.content("return this.events"), ["input", "change"] * 2)

    def test_desktop_tab(self):
        """An agent must be able to work in a tab without keyboard focus, and nothing may take it from the person."""
        self.browser.content("""
            document.body.innerHTML = '<div id="note" contenteditable style="height:40px">Note</div>' +
              '<label>Count <input type="number" id="count"></label>' +
              '<label>Colors <select multiple id="colors"><option>Red</option><option>Green</option>' +
              '<option>Blue</option></select></label><input autocomplete="cc-number" value="4111 1111 1111 1111">' +
              '<div contenteditable autocomplete="cc-number">4111 1111</div>' +
              '<div hidden><div id="host"></div></div>' +
              '<p style="margin-top:3000px">Far <b>below</b></p><p>Card 4111111111111111</p>'
            document.querySelector('#host').attachShadow({mode: 'open'}).textContent = 'Tucked away'
        """)
        self.browser.chrome("w.gURLBar.focus()")
        self.assertFalse(self.browser.content("return document.hasFocus()"))
        scene = self.tab.inspect("map", thread=True, desktop=True, wanted="Far below")
        self.assertTrue(scene["found"])
        self.assertNotIn("Far below", scene["text"])
        # Waiting for a text must not turn into guessing what a snapshot hides.
        for hidden in ("Missing", "Note", "4111", "1111 1111", "Tucked away"):
            self.assertFalse(self.tab.inspect("map", thread=True, wanted=hidden)["found"], hidden)
        self.assertEqual(len(scene["covered"]), 2)

        def run(op, name, **q):
            target = next(c for c in scene["controls"] if c["name"] == name)
            place = {k: target[k] for k in ("id", "x", "v")}
            return self.tab.gecko.run(op, rev=scene["rev"], y=0, **place, **{"desktop": True, **q})

        self.assertNotIn("rich", run("point", "Rich text", desktop=False))
        self.assertIn("rich", run("point", "Rich text"))
        note = next(c for c in scene["controls"] if c.get("rich"))
        self.tab.gecko.run("insert", rev=scene["rev"], id=note["id"], text="!", desktop=True)
        self.assertIn("!", self.browser.content("return document.querySelector('#note').textContent"))

        # A person's viewer has no editor for numbers, so only an agent gets one.
        self.assertIsNone(run("point", "Count", desktop=False)["focus"])
        focus = run("point", "Count", desktop=False, metadataOnly=True)["focus"]
        edit = dict(rev=scene["rev"], id=focus["id"], value="42", start=2, end=2)
        self.assertTrue(self.tab.gecko.run("edit", **edit, metadataOnly=True)["edited"])

        # Nobody arrives later in a person's own tab, and its page must not scroll.
        self.assertEqual(run("keep", "Count", kept="k", live=["k"])["refused"], "request")

        colors = next(c for c in scene["controls"] if c.get("multiple"))
        ids = [option["id"] for option in colors["options"]]
        self.assertEqual(run("select", "Colors", options=[ids[0], ids[2]])["selected"], ["Red", "Blue"])
        self.assertEqual(run("select", "Colors", options=[])["selected"], [])
        self.assertEqual(run("select", "Colors", option=ids[0])["refused"], "moved")
        self.assertEqual(self.browser.chrome("return w.document.activeElement.id"), "urlbar-input")

        # A crowded page has more controls and frames than an agent gets. Its picture still hides the card.
        self.browser.content("""
            document.body.innerHTML = '<style>a,iframe{float:left;width:9px;height:9px;border:0}</style>' +
              '<a href="#">.</a>'.repeat(1600) + '<iframe></iframe>'.repeat(14) +
              '<input autocomplete="cc-number" value="4111 1111 1111 1111">'
        """)
        scene = self.tab.inspect("map", thread=True, desktop=True)
        self.assertEqual(len(scene["covered"]), 3)

    def test_slider_in_hidden_tab(self):
        """An agent must be able to drag a native slider while the person looks at another tab."""
        self.browser.content("""
            document.body.innerHTML = '<input type="range" id="across" value="10">' +
              '<input type="range" id="up" value="10" style="writing-mode:vertical-lr;direction:rtl">'
            for (const el of document.querySelectorAll('input'))
              el.style.cssText += ';position:fixed;margin:0;top:20px;' +
                (el.id === 'up' ? 'left:300px;width:20px;height:200px' : 'left:20px;width:200px;height:20px')
            this.changes = 0
            document.body.addEventListener('change', () => this.changes++)
        """)
        self.browser.chrome("tab.browsingContext.isActive = false")
        self.addCleanup(self.browser.chrome, "tab.browsingContext.isActive = true")
        self.assertTrue(self.browser.content("return document.hidden"))
        rev = self.tab.inspect("map", thread=True, desktop=True)["rev"]
        values = "return ['across', 'up'].map(id => +document.getElementById(id).value)"
        for start, end, expected in (
            ((42, 30), (180, 30), [83, 10]),
            # The end of the gesture may lie outside the slider.
            ((180, 30), (400, 45), [100, 10]),
            ((310, 200), (310, 60), [100, 83]),
        ):
            place = dict(rev=rev, y=0, x=start[0], v=start[1], desktop=True)
            place["id"] = self.tab.gecko.run("hover", **place)["hit"]["id"]
            self.assertNotIn("refused", self.tab.gecko.run("mouseDrag", endX=end[0], endY=end[1], **place))
            for value, wanted in zip(self.browser.content(values), expected):
                self.assertAlmostEqual(value, wanted, delta=3)
        self.assertEqual(self.browser.content("return this.changes"), 3)

    def test_color_scheme(self):
        """An agent checks both looks of a page, and the page notices the change without a reload."""
        dark = "return matchMedia('(prefers-color-scheme: dark)').matches"
        for scheme, expected in (("dark", True), ("light", False), ("none", False)):
            self.assertNotIn("refused", self.send("scheme", scheme=scheme, metadataOnly=True))
            self.assertEqual(self.browser.content(dark), expected)
        with self.assertRaises(ValueError):
            self.send("scheme", scheme="sepia")

    def test_unnamed_controls(self):
        """Usable controls without a label must appear for agents without leaking typed values or adding container noise."""
        self.browser.content("""
            document.body.innerHTML = `
              <form id="up">
                <input id="file" type="file" name="file">
                <input id="submit" type="submit" value="Upload">
                <input type="submit">
                <input type="reset">
                <input type="button" value="Run">
                <input type="button">
              </form>
              <form id="wf">
                <label>Textarea <textarea name="my-textarea">Initial</textarea></label>
                <input type="text" value="typed-secret">
                <input type="checkbox">
                <input type="password" value="pw-secret">
                <input autocomplete="cc-number" value="4111222233334444">
                <div onclick="this.dataset.hit=1" style="width:40px;height:20px"></div>
                <a href="#empty" style="display:inline-block;width:40px;height:20px"></a>
              </form>`
        """)
        self.tab.thread = True
        without_uploads = self.tab.inspect("map", thread=True)
        names_no_upload = [c["name"] for c in without_uploads["controls"]]
        self.assertNotIn("Browse\u2026", names_no_upload)
        self.assertNotIn("File upload", names_no_upload)

        scene = self.tab.inspect("map", thread=True, uploads=True)
        names = [c["name"] for c in scene["controls"]]
        self.assertCountEqual(
            names,
            ["Browse\u2026", "Upload", "Submit Query", "Reset", "Run", "Button", "Textarea", "Text field", "Check box"],
        )
        self.assertNotIn("Initial", str(scene["controls"]) + scene["text"])
        self.assertNotIn("typed-secret", str(scene["controls"]) + scene["text"])
        self.assertNotIn("pw-secret", str(scene["controls"]) + scene["text"])
        self.assertNotIn("4111222233334444", str(scene["controls"]) + scene["text"])

        area = next(c for c in scene["controls"] if c["name"] == "Textarea")
        self.assertTrue(area["field"])
        focus = self.send("point", x=area["x"], v=area["v"], id=area["id"])["focus"]
        self.assertTrue(self.send("edit", id=focus["id"], value="Typed secret", start=12, end=12)["edited"])
        after = self.tab.inspect("map", thread=True, uploads=True)
        self.assertIn("Textarea", [c["name"] for c in after["controls"]])
        self.assertNotIn("Typed secret", str(after["controls"]) + after["text"])

        box = next(c for c in scene["controls"] if c["name"] == "Check box")
        self.assertNotIn("refused", self.send("point", x=box["x"], v=box["v"], id=box["id"]))
        self.assertTrue(self.browser.content("return document.querySelector('[type=checkbox]').checked"))

    def test_click_modifiers_and_unnamed_grid_items(self):
        """Modified clicks must deliver trusted flags, and unnamed grid items must not crowd out buttons."""
        self.browser.content("""
            document.body.innerHTML = '<div role="option" aria-selected="true" style="width:40px;height:20px"></div>' +
              '<div id="grid" style="display:grid;grid-template-columns:repeat(15,40px);gap:4px"></div>' +
              '<button id="dl">Download</button><input aria-label="Search">'
            const grid = document.getElementById('grid')
            this.events = []
            for (let i = 0; i < 150; i++) {
              const cell = document.createElement('div')
              cell.setAttribute('role', 'gridcell')
              cell.setAttribute('aria-selected', i === 1 ? 'true' : 'false')
              cell.style.cssText = 'width:40px;height:24px;background:#ccc'
              cell.onclick = e => this.events.push([i, e.isTrusted, e.ctrlKey, e.shiftKey])
              grid.append(cell)
            }
        """)
        self.tab.thread = True
        scene = self.tab.inspect("map", thread=True)
        self.assertTrue(scene["clickModifiers"])
        self.assertLessEqual(len(scene["controls"]), 130)
        names = [c["name"] for c in scene["controls"]]
        self.assertIn("Download", names)
        self.assertIn("Search", names)
        self.assertTrue(any(c["name"].startswith("Option (") and c.get("selected") for c in scene["controls"]))
        items = [c for c in scene["controls"] if c["name"].startswith("Grid item (")]
        self.assertGreater(len(items), 100)
        self.assertEqual(items, sorted(items, key=lambda c: (c["v"], c["x"])))
        self.assertTrue(items[1].get("selected"))
        self.assertFalse(items[0].get("selected"))
        self.assertEqual(items[0]["name"], f'Grid item ({items[0]["x"]}, {items[0]["v"]})')
        for idx, mods in ((0, {}), (2, {"ctrl": True}), (3, {"shift": True}), (4, {"ctrl": True, "shift": True})):
            t = items[idx]
            self.assertNotIn("refused", self.send("point", x=t["x"], v=t["v"], id=t["id"], **mods))
        self.assertEqual(
            self.browser.content("return this.events"),
            [
                [0, True, False, False],
                [2, True, True, False],
                [3, True, False, True],
                [4, True, True, True],
            ],
        )

    def test_edits(self):
        """An unsaved field, choice or rich text must be reported until the page sends it, or an idle page would close over a draft."""
        self.browser.content("""
            document.body.innerHTML = '<form><input><button>Send</button></form>' +
              '<input type="checkbox"><div contenteditable="true" style="height:40px"></div>'
            document.querySelector('form').addEventListener('submit', event => event.preventDefault())
        """)

        def press(selector):
            x, v = self.coords(selector)
            target = self.send("hover", x=x, v=v)["hit"]["id"]
            return self.send("point", x=x, v=v, id=target)

        field = press("form input")
        self.assertFalse(field["draft"])
        edit = dict(id=field["focus"]["id"], value="Jan", start=3, end=3)
        self.assertTrue(self.send("edit", **edit)["draft"])
        self.assertFalse(press("form button")["draft"])
        target = press("[contenteditable]")["rich"]["id"]
        self.assertTrue(self.send("insert", id=target, text="Draft")["draft"])
        self.browser.content("document.querySelector('[contenteditable]').textContent = ''")
        self.assertFalse(self.tab.gecko.content({"op": "edits"})["draft"])
        self.assertTrue(press("[type=checkbox]")["draft"])

    def test_hover_replaces_target(self):
        """A pointer move revealing B must never turn a click intended for A into a click on B."""
        self.assertEqual(self.click("#initial")["refused"], "moved")
        self.assertFalse(self.browser.content("return document.querySelector('#wrong').hidden"))
        self.assertEqual(self.browser.content("return window.wrappedJSObject.test.wrong"), 0)

    def test_stationary_click(self):
        """Clicking after a hover must neither synthesize another move nor skip the live hit check."""
        self.browser.content("""
            const button = document.getElementById('toggle')
            button.addEventListener('mousemove', () => button.dataset.moves = (+button.dataset.moves || 0) + 1)
        """)
        x, v = self.coords("#toggle")
        target = self.send("hover", x=x, v=v)["hit"]["id"]
        self.assertNotIn("refused", self.send("point", x=x, v=v, id=target))
        moves = self.browser.content("""
            const button = document.getElementById('toggle')
            button.replaceWith(button.cloneNode(true))
            return button.dataset.moves
        """)
        self.assertEqual(moves, "1")
        self.assertEqual(self.send("point", x=x, v=v, id=target)["refused"], "moved")

    def test_card_occlusion_and_destination_change(self):
        """A stretched link should work on its image but never through an overlay or after retargeting."""
        x, v = self.coords(".art")
        card = self.target(x, v)
        mask_x, mask_v = self.coords("#mask")
        self.assertEqual(self.send("point", x=mask_x, v=mask_v, id=card)["refused"], "moved")
        self.assertNotIn("refused", self.send("point", x=x, v=v, id=card))
        self.assertEqual(self.browser.content("return window.wrappedJSObject.test.selected"), 1)
        self.assertTrue(self.browser.content("return window.wrappedJSObject.test.trusted"))
        self.browser.content("document.querySelector('article a').href='#hill-99'")
        self.assertEqual(self.send("point", x=x, v=v, id=card)["refused"], "moved")

    def test_fractional_link(self):
        """A narrow fractional edge must predict the same link as Firefox at both integer neighbors."""
        self.browser.content("""
            const link = document.createElement('a')
            link.href = '#fractional'
            link.style = 'position:fixed;left:540.125px;top:270px;width:40px;height:24px;z-index:99'
            document.body.append(link)
        """)
        boxes = self.send("sync", force=True)["boxes"]
        target = self.send("hover", x=580, v=280)["hit"]["id"]
        left, width = next((b[1], b[3]) for b in boxes if b[0] == target)
        self.assertTrue(540 < left <= 541)
        self.assertTrue(580 < left + width <= 581)

    def test_link_moves_during_capture(self):
        """A reflow around the measurement or the capture must move the hit box with the image."""
        self.browser.content("""
            const link = document.createElement('a')
            link.id = 'moving'
            link.href = '#moving'
            link.style = 'position:absolute;top:340px;width:160px;height:60px;z-index:99;background:#010203'
            document.body.append(link)
        """)
        start, collect = self.tab.gecko.capture, self.tab.gecko.captured
        left = 540

        def move():
            self.browser.content(f"document.getElementById('moving').style.left = '{left}px'")

        def started(*args, **kwargs):
            start(*args, **kwargs)
            move()

        def collected(*args):
            move()
            return collect(*args)

        for name, seam in (("capture", started), ("captured", collected)):
            move()
            left += 100
            with self.subTest(name), patch.object(self.tab.gecko, name, side_effect=seam) as calls:
                scene = self.send("sync", force=True)
                if name == "capture":
                    # The picture is older than the map. The next look repairs it.
                    self.assertEqual(calls.call_count, 1)
                    scene = self.send("sync")
                self.assertEqual(calls.call_count, 2)
                link = self.send("hover", x=left + 20, v=360)["hit"]["id"]
                self.assertEqual(self.target(left + 20, 360, scene), link)
                self.assertTrue(all(b[1] == left for b in scene["boxes"] if b[0] == link))
                pixel = (360 * self.tab.row + (left + 20) * 4) * 2
                self.assertEqual(bytes(self.tab.raw[pixel : pixel + 3]), b"\x03\x02\x01")

    def test_text_focus(self):
        """Unicode editing and selection must reach the intended control and stop when it loses focus."""
        field = self.click("#query")["focus"]
        text = "Zażółć 🔭"
        n = len(text.encode("utf-16-le")) // 2

        def enter():
            return self.send("edit", id=field["id"], value=text, start=n, end=n)

        self.assertTrue(enter()["edited"])
        self.assertEqual(
            self.browser.content("return document.querySelector('#result').textContent"), text
        )
        self.assertEqual(self.browser.content("return document.activeElement.selectionStart"), n)
        self.send("key", id=field["id"], key="Tab")
        self.assertNotEqual(self.browser.content("return document.activeElement.id"), "query")
        self.assertEqual(enter()["refused"], "focus")

    def test_thread_search_hydration(self):
        """A search widget can replace its input on focus, but an unrelated form must not receive the draft."""
        self.browser.content("""
            const input = document.querySelector('#query')
            const form = document.createElement('form')
            form.action = 'https://example.test/search'
            input.name = 'search'
            input.before(form)
            form.append(input)
            this.hydrate = (action) => {
              const old = document.activeElement
              const next = old.cloneNode()
              next.removeAttribute('id')
              next.value = old.value
              old.replaceWith(next)
              next.form.action = action
              next.focus()
            }
        """)
        self.tab.thread = True
        self.first = self.send("sync", force=True)
        target = self.click("#query")["focus"]["id"]
        self.browser.content("this.hydrate('https://example.test/search')")
        updated = self.send("sync", force=True)
        self.assertIn(target, [t["id"] for t in updated["controls"] if t["field"]])
        self.assertTrue(self.send("edit", id=target, value="Ślęża", start=5, end=5)["edited"])
        self.browser.content("this.hydrate('https://example.test/other')")
        self.assertEqual(
            self.send("edit", id=target, value="Test", start=4, end=4)["refused"], "focus"
        )

    def test_keyboard_navigation(self):
        """Tab must follow Firefox's focus order and never activate a replaced or retargeted control."""

        def step(shift=False, **params):
            return self.send("key", key="Tab", shift=shift, **params)

        query = step()["focus"]
        toggle = step(id=query["id"])["tabstop"]["id"]
        self.assertIn(toggle, [box[0] for box in self.first["boxes"]])
        self.assertEqual(step(True)["focus"]["id"], query["id"])
        self.assertTrue(step(True, id=query["id"])["exited"])
        self.assertEqual(step()["focus"]["id"], query["id"])
        self.assertEqual(step()["tabstop"]["id"], toggle)
        for key in ["Enter", " "]:
            reply = self.send("key", id=toggle, key=key)
            self.assertNotIn("refused", reply)
            self.assertTrue(self.browser.content("return window.wrappedJSObject.test.trusted"))
        self.assertEqual(self.browser.content("return window.wrappedJSObject.test.clicks"), 2)
        step()
        self.assertEqual(self.send("key", id=toggle, key="Enter")["refused"], "focus")
        link = step()["tabstop"]
        self.assertFalse(link["space"])
        self.browser.content("document.activeElement.href='#other'")
        self.assertEqual(self.send("key", id=link["id"], key="Enter")["refused"], "focus")

    def test_nested_and_root_scroll(self):
        """Scrolling an inner list must leave the page in place, and the root must retain half pixels."""
        ident, x, v, *_ = self.first["scrolls"][0]
        self.assertEqual(
            self.send("wheel", id=ident, x=int(x) + 40, v=int(v) + 20, top=125)["inner"], 125
        )
        self.assertEqual(self.browser.content("return scrollY"), 0)
        r = self.send("sync", y=760.5, scroll=True)
        self.assertEqual(r["y"], 760.5)
        self.assertTrue(any(p[3] == 48 for p in r["panels"]))

    def test_shadow(self):
        """Open shadow-root links need both a local hint and a matching native hit."""
        x, v = self.coords("#shadow")
        hint = self.target(x, v)
        hit = self.send("hover", x=x, v=v)["hit"]
        self.assertTrue(hit["active"])
        self.assertEqual(hit["id"], hint)

    def test_shadow_controls(self):
        """Open, closed and nested shadow roots must expose text and controls while keeping checks and masking."""
        self.browser.content("""
            document.body.innerHTML = '<div id="open"></div><div id="closed"></div><div id="outer"></div><div id="hidden" aria-hidden="true"></div>'
            this.roots = {}
            const fill = (root, tag, card) => {
              root.innerHTML = `
                <p style="width:90px;margin:2px 0">Wrapped ${tag} banner ${card || ''}</p>
                <input aria-label="${tag} field">
                <button>${tag} go</button>
                <select aria-label="${tag} list"><option value="a">Alpha</option><option value="b">Beta</option></select>
                <input type="password" aria-label="${tag} secret" value="pw">
                ${card ? `<input autocomplete="cc-number" aria-label="${tag} card" value="${card}">` : ''}`
              root.querySelector('button').onclick = e => {
                if (e.isTrusted) e.target.textContent = tag + ' clicked'
              }
              return root
            }
            this.roots.open = fill(document.getElementById('open').attachShadow({mode: 'open'}), 'Open', '5555 2222 3333')
            this.roots.closed = fill(document.getElementById('closed').attachShadow({mode: 'closed'}), 'Closed', '4444 1111 2222')
            const outer = document.getElementById('outer').attachShadow({mode: 'closed'})
            outer.innerHTML = '<div id="inner"></div>'
            this.roots.nested = fill(outer.getElementById('inner').attachShadow({mode: 'closed'}), 'Nested', '')
            const hidden = document.getElementById('hidden').attachShadow({mode: 'closed'})
            hidden.innerHTML = '<p>Invisible shadow</p><button>Hidden btn</button>'
        """)
        self.tab.thread = True
        scene = self.tab.inspect("map", thread=True)
        self.assertIn("Wrapped Open banner", scene["text"])
        self.assertIn("Wrapped Closed banner", scene["text"])
        self.assertIn("Wrapped Nested banner", scene["text"])
        self.assertNotIn("Invisible shadow", scene["text"])
        self.assertNotIn("5555 2222 3333", scene["text"])
        self.assertNotIn("4444 1111 2222", scene["text"])
        self.assertIn("•••• •••• ••••", scene["text"])

        names = [c["name"] for c in scene["controls"]]
        for tag in ("Open", "Closed", "Nested"):
            self.assertIn(f"{tag} field", names)
            self.assertIn(f"{tag} go", names)
            self.assertIn(f"{tag} list", names)
            self.assertNotIn(f"{tag} secret", names)
            self.assertNotIn(f"{tag} card", names)
        self.assertNotIn("Hidden btn", names)

        for key, tag in (("open", "Open"), ("closed", "Closed"), ("nested", "Nested")):
            scene = self.tab.inspect("map", thread=True)
            by_name = {c["name"]: c for c in scene["controls"]}
            btn = by_name[f"{tag} go"]
            self.assertNotIn("refused", self.send("point", x=btn["x"], v=btn["v"], id=btn["id"]))
            self.assertEqual(
                self.browser.content("return this.roots[arguments[0]].querySelector('button').textContent", key),
                f"{tag} clicked",
            )
            inp = by_name[f"{tag} field"]
            focus = self.send("point", x=inp["x"], v=inp["v"], id=inp["id"])["focus"]
            self.assertEqual(focus["id"], inp["id"])
            self.assertTrue(self.send("edit", id=focus["id"], value=tag, start=len(tag), end=len(tag))["edited"])
            self.assertEqual(
                self.browser.content("return this.roots[arguments[0]].querySelector('input').value", key),
                tag,
            )
            lst = by_name[f"{tag} list"]
            opt = lst["options"][1]
            q = command(dict(op="select", rev=self.rev, y=0, id=lst["id"], x=lst["x"], v=lst["v"], option=opt["id"]))
            self.assertEqual(self.tab.request(dict(q, metadataOnly=True))[0]["selected"], ["b"])

        # Replaced or moved controls inside a closed shadow root must be refused.
        scene = self.tab.inspect("map", thread=True)
        btn = next(c for c in scene["controls"] if c["name"] == "Closed clicked")
        self.browser.content("""
            const b = this.roots.closed.querySelector('button')
            b.replaceWith(b.cloneNode(true))
        """)
        self.assertEqual(self.send("point", x=btn["x"], v=btn["v"], id=btn["id"])["refused"], "moved")

    def test_static(self):
        """An idle tab must skip all snapshot and encoding work after its last paint."""
        self.browser.content("document.getElementById('nested').style.scrollbarWidth='none'")
        self.send("sync", force=True)
        until = time.monotonic() + 2
        while True:
            time.sleep(0.04)
            r = self.send("sync")
            if r.get("unchanged") or time.monotonic() >= until:
                break
        self.assertTrue(r.get("unchanged"))
        self.assertEqual(self.data, b"")
        shared = self.browser.shared
        self.assertGreater(shared.path.stat().st_blocks, 0)
        self.tab.release_scratch()
        self.assertTrue(self.send("sync").get("unchanged"))
        # The capture memory stays mapped on both sides but costs nothing.
        self.assertFalse(shared.used)
        self.assertEqual(shared.path.stat().st_blocks, 0)
        self.assertEqual(self.send("sync", force=True)["base"], "frame")

    def test_navigation(self):
        """An event from an earlier document cannot control the next document."""
        x, v = self.coords("#toggle")
        q = dict(rev=self.rev, x=x, v=v, id=self.target(x, v))
        self.send("sample")
        self.assertEqual(self.send("point", **q)["refused"], "stale")
        self.assertEqual(self.browser.content("return window.wrappedJSObject.test.clicks"), 0)
        recovered = self.send("sync", rev=q["rev"], y=500, scroll=True)
        self.assertTrue(recovered["reset"])
        self.assertIsNone(recovered["base"])
        self.assertEqual(recovered["y"], 0)

    def test_prefetch_after_reflow(self):
        """A banner inserted above a prefetched region must invalidate that strip before scrolling."""
        self.send("strip", y=800)
        self.browser.content("document.querySelector('#shift').click()")
        self.assertIn(800, self.send("sync", force=True)["stale"])
        self.send("strip", y=800)
        self.assertNotIn(800, self.send("sync", force=True)["stale"])

    def test_lazy_photo(self):
        """Replacing a complete placeholder must invalidate a prefetched strip without a reflow."""
        self.browser.content("""
            const img = document.createElement('img')
            const host = document.createElement('div')
            document.body.appendChild(host)
            img.style = 'position:absolute;top:950px;left:40px;width:180px;height:90px'
            host.attachShadow({mode:'open'}).appendChild(img)
            this.loadPhoto = (colour, done) => {
              const c = document.createElement('canvas')
              c.width = c.height = 2
              const ctx = c.getContext('2d')
              ctx.fillStyle = colour
              ctx.fillRect(0, 0, 2, 2)
              img.addEventListener('load', () => done(true), { once: true })
              img.src = c.toDataURL()
            }
        """)
        for colour in ("blue", "orange"):
            self.send("strip", y=800)
            self.assertNotIn(800, self.send("sync", force=True)["stale"])
            self.browser.content("this.loadPhoto(...arguments)", colour, async_=True)
            self.assertIn(800, self.send("sync").get("stale", []))

    def test_paste(self):
        """Pasting must fire one trusted paste and insertFromPaste in the bound field, including emoji."""
        field = self.click("#query")["focus"]
        self.browser.content("""
          const el=document.activeElement
          this.pastes=[]
          for (const name of ['paste','beforeinput','input']) {
            el.addEventListener(name,e=>this.pastes.push([e.type,e.inputType||'',e.isTrusted]))
          }
        """)
        text = "Zielona przełęcz 🚠"
        reply = self.send("paste", id=field["id"], value="", text=text, start=0, end=0)
        self.assertEqual(reply["value"], text)
        self.assertEqual(
            self.send("paste", id=field["id"], value="", text=text, start=0, end=0)["refused"],
            "focus",
        )
        self.assertEqual(
            self.browser.content("return this.pastes"),
            [
                ["paste", "", True],
                ["beforeinput", "insertFromPaste", True],
                ["input", "insertFromPaste", True],
            ],
        )

        notes = self.click("#notes")["focus"]
        self.assertTrue(notes["multi"])
        lines = "Tarnica\n" + text
        reply = self.send("paste", id=notes["id"], value="", text=lines, start=0, end=0)
        self.assertEqual(reply["value"], lines)

    def test_single_row_search(self):
        """A search textarea must receive Enter instead of a locally inserted newline."""
        self.browser.content("""
            const el = document.getElementById('notes')
            el.rows = 1
            el.enterKeyHint = 'search'
            el.addEventListener('keydown', e => {
                if (e.key === 'Enter' && e.isTrusted) {
                    e.preventDefault()
                    el.value = 'submitted'
                }
            })
        """)
        scene = self.send("sync", force=True)
        x, v = self.coords("#notes")
        target = self.target(x, v, scene)
        self.assertIn(1, [b[5] for b in scene["boxes"] if b[0] == target])
        self.assertFalse(self.send("hover", x=x, v=v)["hit"]["multi"])
        field = self.send("point", x=x, v=v, id=target)["focus"]
        self.assertFalse(field["multi"])
        self.send("key", key="Enter", id=target)
        self.assertEqual(self.browser.content("return document.activeElement.value"), "submitted")

    def test_tick_does_not_hide_an_unrelated_paint(self):
        """A narrow animation must not leave the rest of the viewport stale after it stops."""
        self.browser.content("document.getElementById('nested').style.scrollbarWidth='none'")
        self.send("sync", force=True)
        self.browser.content("document.querySelector('#tick').textContent='9'")
        self.send("sync", force=True)
        self.assertIsNotNone(self.tab.band)
        self.browser.content(
            """
          document.querySelector('#tick').textContent='8'
          document.querySelector('#feed').style.background='coral'
          const done=arguments[arguments.length-1]
          requestAnimationFrame(()=>requestAnimationFrame(()=>done(true)))
          """,
            async_=True,
        )
        self.send("sync")
        self.assertTrue(self.tab.partial)
        self.tab.full_at -= 1
        self.send("sync")
        self.assertFalse(self.tab.partial)
        self.assertTrue(self.tab.raw == self.tab.gecko.image(self.rev))

    def test_passthrough_overlay(self):
        """A floating search widget must not turn its transparent fullscreen wrapper into a pinned screenshot."""
        self.browser.content("""
          const wrap = document.createElement('div')
          wrap.style = 'position:fixed;inset:0;pointer-events:none;z-index:10'
          const search = wrap.attachShadow({mode:'open'})
          search.innerHTML = '<label style="pointer-events:auto;position:absolute;left:460px;top:460px;padding:12px;background:white"><textarea></textarea></label>'
          document.body.appendChild(wrap)
        """)
        scene = self.send("sync", force=True)
        self.assertFalse(any(p[:4] == [0, 0, 1280, 800] for p in scene["panels"]))
        box = next(b for b in scene["boxes"] if b[5] and b[2] == 460)
        self.assertEqual(box[5], 2)
        self.assertGreaterEqual(box[6], 0)
        reply = self.send("point", x=465, v=465, id=box[0])
        self.assertEqual(reply["focus"]["id"], box[0])
        self.assertTrue(reply["focus"]["multi"])

    def test_floating_button(self):
        """A floating button must expose its real backdrop for scroll, without mutating the page."""
        self.browser.content("""
          const style = 'top:620px;left:1030px;width:80px;height:60px;z-index:50;'
          const behind = document.createElement('div')
          behind.style = style + 'position:absolute;background:blue'
          const button = document.createElement('button')
          button.style = style + 'position:fixed;background:red;z-index:51'
          document.body.append(behind,button)
          this.mutations = 0
          this.observe = new MutationObserver(list=>this.mutations+=list.length)
          this.observe.observe(document.body, {subtree:true,attributes:true,childList:true})
        """)
        scene = self.send("sync", rev=self.rev + 1)
        self.assertTrue(scene["reset"])
        ((x, y, size),) = scene["under"]
        self.assertEqual((x, y), (2060, 1240))
        image = Image.open(io.BytesIO(self.data[-size:])).convert("RGB")
        self.assertEqual(image.getpixel((40, 40)), (0, 0, 255))
        self.assertEqual(
            self.browser.content(
                "return [this.mutations,document.elementFromPoint(1050,640).localName]"
            ),
            [0, "button"],
        )

    def test_find_and_select(self):
        """Find should return document coordinates after scrolling and a reverse drag must copy just the matched word."""
        matches = self.send("find", text="błatnia")["matches"]
        self.assertEqual(len(matches), 20)
        x, y, w, h = matches[7][0]
        top = int(y - 310)
        self.send("sync", y=top, scroll=True)
        self.assertEqual(matches, self.send("find", text="Błatnia")["matches"])
        v = int(y - top + h / 2)
        drag = dict(x=int(x + w), v=v, y=top, endX=round(x), endY=v)
        preview = self.send("range", **drag)
        self.assertTrue(preview["rects"])
        self.assertNotIn("selection", preview)
        self.assertEqual(self.send("drag", **drag)["selection"], "Błatnia")
        self.assertEqual(self.browser.content("return window.wrappedJSObject.test.selected"), 0)
        self.send("escape")
        self.assertEqual(self.browser.content("return window.getSelection().toString()"), "")

    def test_first_scroll(self):
        """The first frame must be exactly one screen and join the next strip on the first scroll."""
        row = 0
        for x, y, _, w, h in self.first["patches"]:
            self.assertEqual((x, y, w), (0, row, 2560))
            row += h
        self.assertEqual(row, 1600)
        ids = [self.first["strip"], self.send("strip", y=800)["strip"]]
        reply = self.send("sync", y=345.5, scroll=True, strips=ids)
        self.assertEqual(reply["base"], ids)
        self.assertEqual(reply["y"], 345.5)

    def test_strip_reference(self):
        """A half-pixel scroll must reconstruct the same rows the viewer joins across two cached strips."""
        second = self.send("strip", y=800)
        ids = [self.first["strip"], second["strip"]]
        base, used = self.tab.reference({"strips": ids}, 799.5)
        self.assertEqual(used, ids)
        self.assertTrue(base[:self.tab.row] == self.tab.raw[-self.tab.row:])
        self.assertEqual(len(base), len(self.tab.raw))
        self.browser.content("""
            const dot=document.createElement('div')
            dot.style='position:absolute;top:950px;left:540px;width:50px;height:40px;background:orange;z-index:5'
            document.body.appendChild(dot)
        """)
        patch = self.send("strip", y=800, strip=second["strip"])
        self.assertEqual(patch["base"], second["strip"])
        self.assertGreater(len(self.data), 0)
        self.assertLess(len(self.data), 4000)
        self.assertIsNone(self.tab.reference({"strips": ids}, 799.5)[0])
        replacement = self.send("strip", y=800, strip=second["strip"])
        self.assertIsNone(replacement["base"])
        self.assertEqual(sum(p[3] * p[4] for p in replacement["patches"]), 2560 * 1600)
        short = self.tab.remember(0, self.tab.raw[: self.tab.row * 1400], 700)
        self.assertIsNone(self.tab.reference({"strips": [short, replacement["strip"]]}, 250)[0])

    def test_strip_uses_current_view(self):
        """A repair can copy a new photo from an acknowledged viewport but never from a later frame."""
        ids = [self.send("strip", y=y)["strip"] for y in (800, 1600)]
        self.browser.content("""
            const photo=document.createElement("div")
            photo.style="position:absolute;left:0;top:1280px;width:1200px;height:650px;background:teal;z-index:5"
            document.body.append(photo)
        """)
        visible = self.send("sync", y=1200.5, scroll=True, force=True, strips=ids)
        self.assertEqual(visible["base"], ids)
        # Both full and partial viewport reads must see the scrolled photo.
        # A later capture reuses the shared memory and must not change the retained frame.
        band = self.tab.gecko.image(self.rev, 180, 16)
        self.assertEqual(len(band), 32 * self.tab.row)
        self.assertEqual(self.tab.raw[360 * self.tab.row + 400 : 360 * self.tab.row + 404], b"\x80\x80\x00\xff")
        self.assertEqual(band[400:404], self.tab.raw[360 * self.tab.row + 400 : 360 * self.tab.row + 404])
        frame = visible["frame"]
        repaired = self.send("strip", y=800, strip=ids[0], copyFrame=frame)
        self.assertEqual(repaired["copyFrame"], frame)
        self.send("sync", y=1200.5, force=True)
        stale = self.send("strip", y=1600, strip=ids[1], copyFrame=frame)
        self.assertNotIn("copyFrame", stale)
        self.assertTrue(stale["patches"])

    def test_banner_moves_pixels(self):
        """A banner must reuse the displaced strip in both directions and patch its newly exposed edge."""
        strip = self.send("strip", y=800)
        for delta in (240, -240):
            self.browser.content("document.querySelector('#shift').click()")
            strip = self.send("strip", y=800, strip=strip["strip"])
            self.assertEqual(strip["shift"], delta)
            self.assertTrue(strip["patches"])
            self.assertLess(len(self.data), 80000)

    def test_follow(self):
        """Offscreen requests may advance a live scroll but cannot undo a later acknowledged position."""
        frame = self.frame
        self.send("strip", y=1600, frame=frame, follow=840)
        self.assertEqual(self.browser.content("return scrollY"), 840)
        settled = self.send("sync", y=1500, scroll=True)
        self.assertEqual(settled["y"], 1500)
        self.send("strip", y=2400, frame=frame, follow=920)
        self.assertEqual(self.browser.content("return scrollY"), 1500)

    def test_document_between_navigations(self):
        """One early inspection before the parser creates the root must not poison later syncs."""
        self.browser.navigate("go", sample())
        self.browser.content("this.tag=document.documentElement; this.tag.remove()")
        try:
            with self.assertRaisesRegex(BrowserError, "changed"):
                self.send("sync")
        finally:
            self.browser.content("document.appendChild(this.tag)")
        self.assertTrue(self.send("sync")["reset"])
