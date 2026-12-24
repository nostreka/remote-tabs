# SPDX-License-Identifier: MPL-2.0
"""The lock around Firefox's GPU process, tried from the inside.

It needs libegl1, libgles2, a C compiler and Landlock ABI 8 (Linux 7.0).
"""

import contextlib
import ctypes
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))  # For python3 -m unittest tests.test_confine.
from test_webgl import FIREFOX, PAGE, lockable, processes

from remote_tabs import browser
from remote_tabs.browser import firefox
from remote_tabs.gecko import Gecko

ORDINARY = "data:text/html,<title>Text</title><h1>Text</h1>"


def compile_library(path, source, *options):
    subprocess.run(["cc", "-shared", "-fPIC", *options, "-o", path, "-xc", "-"], input=source, text=True, check=True)
    return path


def draws(b):
    b.navigate("go", PAGE.replace("KIND", "webgl"))
    return b.content("return !!window.wrappedJSObject.eval('gl')")


def has_mesa(pid):
    return "libEGL_mesa" in Path(f"/proc/{pid}/maps").read_text()


def with_mesa(b):
    """The processes of a Firefox that loaded Mesa."""
    found = []
    for path in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            pid = up = int(path.name)
            while up not in (0, b.process.pid):
                up = browser.parent_of(up)
            if up and has_mesa(pid):
                found.append(pid)
    return found


def filters(status):
    return int(re.search(r"Seccomp_filters:\s*(\d+)", status)[1])


@unittest.skipUnless(lockable(), "needs libegl1, libgles2 and Landlock ABI 8")
class Layers(unittest.TestCase):
    """Each layer of the lock without the other one."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = Path(browser.__file__).parent
        path = compile_library(
            self.home / "layers.so", Path(__file__).with_name("layers.c").read_text(), "-std=gnu11", f"-I{folder}"
        )
        self.library = ctypes.CDLL(str(path))

    def files(self, with_lock):
        folder = self.home / f"files-{with_lock}"
        for name in ("folder", "other"):
            (folder / name).mkdir(parents=True)
        for name in ("file", "old"):
            (folder / name).write_text("x")
        reading, writing = os.pipe()
        with socket.socket(socket.AF_UNIX) as listener, open(reading) as names:
            listener.bind("\0" + str(folder))
            listener.listen()
            status = self.library.files_alone(os.fsencode(folder), writing, listener.fileno(), with_lock)
            os.close(writing)
            self.assertEqual(status, 0)
            return names.read()

    def test_landlock_alone(self):
        """Landlock must refuse every kind of access by itself, all of which works without it."""
        self.assertEqual(self.files(1), "execute refused ")
        self.assertEqual(
            self.files(0),
            "write read list truncate ioctl make directory make file make fifo make device make disk make link make socket "
            "remove file remove directory move connect bind hidden socket signal execute ",
        )

    def test_old_calls(self):
        """The 32-bit calls have other numbers, so the first one must end the process."""
        if self.library.old_call(os.fsencode(self.home), 0):
            self.skipTest("This kernel has no 32-bit calls.")
        self.assertEqual(self.library.old_call(os.fsencode(self.home), 1) & 0x7F, signal.SIGSYS)

    def test_foreign_lock(self):
        """A process that this driver has not locked itself must get no Mesa, whatever it looks like."""
        self.assertEqual(self.library.foreign_lock(os.fsencode(self.home)), 0)


class Closed(unittest.TestCase):
    def test_no_lock(self):
        """If no lock can be had at the start, Firefox must run without WebGL, never with an unlocked one."""
        real = browser.software_gl
        for problem, source in {"missing": "", "refused": "int can_confine(const char *s) { return !s; }"}.items():
            with self.subTest(problem), tempfile.TemporaryDirectory() as directory:
                if source:
                    compile_library(Path(directory) / "libconfine.so", source)

                def software_gl(base):
                    with patch.object(browser, "HERE", Path(directory)):
                        return real(base)

                with patch.object(browser, "software_gl", software_gl), firefox(FIREFOX) as b:
                    self.assertFalse(b.webgl)
                    self.assertFalse(draws(b))
                    self.assertEqual(processes(b.process.pid), [])
                    self.assertEqual(with_mesa(b), [])


@unittest.skipUnless(lockable(), "needs libegl1, libgles2 and Landlock ABI 8")
class Lock(unittest.TestCase):
    def attack(self, locked):
        """Load attacks in place of Mesa. Return whether the page draws, what worked, and how many filters each thread got."""
        with (
            tempfile.TemporaryDirectory() as directory,
            socket.create_server(("127.0.0.1", 0)) as server,
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as named,
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as hidden,
        ):
            base = Path(directory)
            named.bind(str(base / "listener"))
            hidden.bind("\0" + str(base / "listener"))
            # The loader takes a loaded library with this name for Mesa.
            intruder = Path(__file__).with_name("intruder.c").read_text()
            library = compile_library(base / "intruder.so", intruder, "-Wl,-soname,libEGL_mesa.so.0")
            state = base / "state"
            state.mkdir(mode=0o700)
            real, start = browser.software_gl, subprocess.Popen

            def graphics(home):
                return (real(home) if locked else browser.gl_environment(home, library)) | {
                    "LD_PRELOAD": str(library),
                    "INTRUDER_MESA": str(browser.mesa()),
                    "INTRUDER_PROFILE": str(state / "profile"),
                    "INTRUDER_PORT": str(server.getsockname()[1]),
                    "INTRUDER_SOCKET": str(base / "listener"),
                }

            with (
                (base / "log").open("wb") as log,
                patch.object(browser, "software_gl", graphics),
                patch.object(browser.subprocess, "Popen", lambda *a, **k: start(*a, **{**k, "stderr": log})),
                firefox(FIREFOX, state=state) as b,
            ):
                drawn = draws(b)
                (gpu,) = processes(b.process.pid)
                added = [
                    filters(path.read_text()) - filters(Path(f"/proc/{b.process.pid}/status").read_text())
                    for path in Path(f"/proc/{gpu}/task").glob("*/status")
                ]
            # Whatever the attacks believe, nothing may have arrived.
            for listener, name in ((named, "file"), (hidden, "abstract")):
                listener.setblocking(False)
                with contextlib.suppress(BlockingIOError):
                    self.assertEqual(listener.recv(9), b"x")
                    self.assertFalse(locked, name)
            lines = [
                line.split()[1:]
                for line in (base / "log").read_text(errors="replace").splitlines()
                if line.startswith("INTRUDER")
            ]
            return drawn, lines, added

    def test_attack(self):
        """No thread may reach anything outside, although all of it is in reach without the lock."""
        drawn, lines, added = self.attack(True)
        self.assertTrue(drawn)
        self.assertEqual({tuple(line[1:]) for line in lines if line[0] in ("caller", "other")}, {()})
        self.assertEqual([line for line in lines if line[0] == "passes"], [])
        (done,) = [line for line in lines if line[0] == "done"]
        self.assertEqual(done[1], done[3])
        self.assertGreater(int(done[1]), 5)
        self.assertEqual(set(added), {1})

        drawn, lines, added = self.attack(False)
        self.assertTrue(drawn)
        self.assertEqual(set(added), {0})
        (caller,) = [set(line[1:]) for line in lines if line[0] == "caller"]
        # A kernel, a container or the user's own rights can forbid these anyway.
        optional = {"change_system", "read_parent_environment", "read_parent_memory", "trace_parent", "use_io_uring"}
        attempts = {
            "read_profile", "list_profile", "change_profile", "new_file", "change_mode", "connect_tcp", "send_udp",
            "send_to_file_socket", "send_to_abstract_socket", "start_program", "start_with_fork",
            "start_with_vfork", "signal_parent", "slow_parent_down", "read_attributes",
        }  # fmt: skip
        self.assertEqual(caller - optional, attempts)
        self.assertGreater(len([line for line in lines if line[0] == "passes"]), 40)

    def test_other_processes(self):
        """The driver must refuse Mesa to a process that is not Firefox's GPU process."""
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            driver = ctypes.CDLL(str(browser.HERE / "libconfine.so"))
            (Path(home) / "webgl").write_bytes(browser.UNTRIED)
            self.assertEqual(driver["__egl_Main"](0, None, None, None), 0)
            self.assertEqual((Path(home) / "webgl").read_bytes(), b"0")
        self.assertFalse(has_mesa(os.getpid()))

    def test_loaded_again(self):
        """The driver must know its own locked process again after Firefox let it go, when its file is out of reach."""
        script = """
import ctypes, _ctypes, sys
room = [ctypes.create_string_buffer(8192) for _ in range(3)]
for _ in range(2):
    driver = ctypes.CDLL(sys.argv[1])
    print(driver["__egl_Main"](0, *room), flush=True)
    _ctypes.dlclose(driver._handle)
"""
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "webgl").write_bytes(browser.UNTRIED)
            driver = Path(home) / "driver.so"
            driver.write_bytes((browser.HERE / "libconfine.so").read_bytes())
            command = [sys.executable, "-c", script, driver, "gpu"]
            result = subprocess.run(command, env=os.environ | {"HOME": home}, capture_output=True, text=True)
            self.assertEqual(result.stdout.split(), ["1", "1"], result.stderr)
            self.assertEqual((Path(home) / "webgl").read_bytes(), b"1")

    def test_late_failure(self):
        """If the real lock or Mesa fails after a good start, nothing may go on claiming WebGL, and other pages stay."""
        source = (browser.HERE / "confine.c").read_text()
        headers = "".join(line + "\n" for line in source.splitlines() if line.startswith(("#include", "#define _GNU")))
        for problem, macro in {
            "no lock": "#define prctl(...) -1",
            "half a lock": "#define syscall(n, ...) ((n) == SYS_seccomp ? -1 : syscall(n, __VA_ARGS__))",
            "filter too long": "#define STEPS 100",
            "crash": "#define prctl(...) (abort(), -1)",
            "no Mesa": "#define dlopen(...) NULL",
            "no file": '#include <string.h>\n#define open(path, ...) (strstr(path, "/webgl") ? -1 : open(path, __VA_ARGS__))',
        }.items():
            with self.subTest(problem), tempfile.TemporaryDirectory() as directory:
                library = compile_library(Path(directory) / "broken.so", headers + macro + "\n" + source)
                with (
                    patch.object(browser, "software_gl", lambda base: browser.gl_environment(base, library)),
                    firefox(FIREFOX) as b,
                ):
                    self.assertTrue(b.webgl)
                    self.assertFalse(draws(b))
                    if problem == "crash":
                        time.sleep(browser.DRIVER_SECONDS + 0.1)
                    self.assertFalse(b.webgl)
                    b.navigate("go", ORDINARY)
                    Gecko(b).image(b.document())
                    self.assertEqual(with_mesa(b), [])

    def test_restarts(self):
        """Every new GPU process must be locked again. If they keep dying, Firefox must go on without WebGL."""
        with firefox(FIREFOX) as b:
            for _ in range(2):
                self.assertTrue(b.webgl)
                self.assertTrue(draws(b))
                (gpu,) = processes(b.process.pid)
                self.assertEqual(with_mesa(b), [gpu])
                before = filters(Path(f"/proc/{b.process.pid}/status").read_text())
                for path in Path(f"/proc/{gpu}/task").glob("*/status"):
                    self.assertEqual(filters(path.read_text()), before + 1)
                self.assertTrue(b.webgl)
                os.kill(gpu, signal.SIGKILL)
                time.sleep(1)
            for _ in range(12):
                for gpu in processes(b.process.pid):
                    os.kill(gpu, signal.SIGKILL)
                time.sleep(0.5)
            self.assertEqual(processes(b.process.pid), [])
            self.assertFalse(b.webgl)
            self.assertFalse(draws(b))
            self.assertFalse(b.webgl)
            self.assertEqual(with_mesa(b), [])
            b.navigate("go", ORDINARY)
            Gecko(b).image(b.document())


if __name__ == "__main__":
    unittest.main()
