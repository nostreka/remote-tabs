# SPDX-License-Identifier: MPL-2.0
"""Exercise the actual clipboard shortcuts in two disposable Linux browsers."""

import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

from remote_tabs import browser
from remote_tabs.viewer import LocalServer, child


class Viewer(unittest.TestCase):
    def test_copy_from_find_and_paste(self):
        """A copied search result must survive two immediate pastes before the first field gets focus."""
        binary = os.environ.get("FIREFOX", "firefox")
        cmd = [sys.executable, "-m", "remote_tabs.host", "--firefox", binary]
        server = self.enterContext(LocalServer(0, lambda: child(cmd), 60))
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)

        # Only the test viewer can fetch the loopback page. The second Firefox
        # runs in the unmodified host subprocess, including its network policy.
        defaults = browser.preferences

        def local(base, port):
            return defaults(base, port) | {"network.proxy.no_proxies_on": "127.0.0.1"}

        with patch.object(browser, "preferences", local):
            viewer = self.enterContext(browser.firefox(binary))
        self.assertTrue(
            viewer.chrome("""
            return Services.appinfo.OS === 'Linux' &&
              Cc['@mozilla.org/gfx/info;1'].getService(Ci.nsIGfxInfo).isHeadless
        """)
        )
        viewer.navigate("go", f"http://127.0.0.1:{server.server_port}/#sample")

        def wait(expr):
            start = time.monotonic()
            while not viewer.content("return " + expr):
                if time.monotonic() - start > 10:
                    self.fail(f"Timed out waiting for {expr}")
                time.sleep(0.03)

        def shortcut(letter):
            keys = [
                ("keyDown", "\ue009"),
                ("keyDown", letter),
                ("keyUp", letter),
                ("keyUp", "\ue009"),
            ]
            viewer.driver(
                "WebDriver:PerformActions",
                actions=[
                    dict(type="key", id="kb", actions=[dict(type=k, value=v) for k, v in keys])
                ],
            )

        viewer.content("""
            this.el = id => document.getElementById(id)
            this.mouse = (type,x,y,buttons) => window.synthesizeMouseEvent(type,x,y,{
                button:0,buttons,clickCount:1,identifier:window.windowUtils.DEFAULT_MOUSE_POINTER_ID,
                inputSource:window.MouseEvent.MOZ_SOURCE_MOUSE
            },{toWindow:true})
            this.clickAt = (fraction, row = .045) => {
                const r=this.el('stage').getBoundingClientRect()
                const x=r.left+r.width*fraction, y=r.top+r.height*row
                this.mouse('mousemove',x,y,0)
                this.mouse('mousedown',x,y,1)
                this.mouse('mouseup',x,y,0)
            }
        """)
        wait("document.body.dataset.ready")
        viewer.content("""
            this.el('delay').click()
            this.el('lookup').click()
            document.execCommand('insertText',false,'Błatnia')
        """)
        wait("this.el('count').textContent === '1/20'")
        viewer.content("""
            const r=this.el('found').getBoundingClientRect()
            this.el('dismiss').click()
            const y=r.top+r.height/2
            this.mouse('mousemove',r.left+1,y,0)
            this.mouse('mousedown',r.left+1,y,1)
            this.mouse('mousemove',r.right,y,1)
            this.mouse('mouseup',r.right,y,0)
        """)
        wait("this.el('status').textContent.includes('Zaznaczono')")
        shortcut("c")
        viewer.content("this.clickAt(.21)")
        shortcut("v")
        # Transfer focus while the first paste is still waiting for acknowledgement.
        viewer.content("this.clickAt(.067,.914)")
        shortcut("v")
        wait(
            "this.el('edit')?.tagName === 'TEXTAREA' && this.el('edit').value === 'Błatnia' && this.el('edit').classList.contains('confirmed')"
        )
        # Discard the local field and read both values back from the host.
        viewer.content("this.clickAt(.38)")
        wait("!this.el('edit')")
        viewer.content("this.clickAt(.21)")
        wait("this.el('edit')?.classList.contains('confirmed')")
        self.assertEqual(viewer.content("return this.el('edit').value"), "Błatnia")
        viewer.content("this.clickAt(.067,.914)")
        wait(
            "this.el('edit')?.tagName === 'TEXTAREA' && this.el('edit').classList.contains('confirmed')"
        )
        self.assertEqual(viewer.content("return this.el('edit').value"), "Błatnia")
