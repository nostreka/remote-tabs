# SPDX-License-Identifier: MPL-2.0
"""Files on their way to a page. Firefox sees them only after every byte has arrived."""

import base64
import os
import re
import shutil
import threading
import uuid

CHUNK = 64 * 1024
MAX_FILES = 500
MAX_BYTES = 2 * 1024**3
RESERVE = 1024**3


def discard(path):
    # Removing gigabytes can take a while. Never do that under the catalog guard.
    threading.Thread(target=shutil.rmtree, args=(path, True), daemon=True).start()


def file_name(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError()
    name = re.sub(r"[/\x00-\x1f\x7f]", "_", value.encode("utf-8", "replace").decode())
    stem, extension = os.path.splitext(name)
    while len((stem + extension).encode()) > 255:
        stem, extension = (stem[:-1], extension) if stem else ("", extension[:-1])
    return "_" if name in (".", "..") else stem + extension


class Transfer:
    def __init__(self, folder, who, generation, target, files):
        self.id = str(uuid.uuid4())
        self.folder = folder / self.id
        self.who = who
        self.generation = generation
        self.target = target
        self.files = files
        self.file = self.offset = self.received = 0
        self.skip_empty()

    def path(self, n):
        # A directory per file keeps two files with the same name apart.
        return self.folder / str(n) / self.files[n]["name"]

    def skip_empty(self):
        while self.file < len(self.files) and self.offset == self.files[self.file]["size"]:
            self.file, self.offset = self.file + 1, 0

    def position(self):
        return dict(upload=self.id, file=self.file, offset=self.offset, received=self.received)

    def write(self, q):
        data = base64.b64decode(q["data"], validate=True)
        if self.file == len(self.files) or (q["file"], q["offset"]) != (self.file, self.offset):
            return {"refused": "offset"}
        if not 0 < len(data) <= min(CHUNK, self.files[self.file]["size"] - self.offset):
            raise ValueError()
        path = self.path(self.file)
        if not self.offset:
            path.parent.mkdir(mode=0o700, parents=True)
        with path.open("ab") as f:
            f.write(data)
        self.offset += len(data)
        self.received += len(data)
        self.skip_empty()
        return self.position()

    def finish(self):
        """The paths to attach, or None while bytes are missing."""
        if self.file < len(self.files):
            return None
        paths = []
        for n, file in enumerate(self.files):
            path = self.path(n)
            if not file["size"]:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.touch(0o600)
            os.utime(path, ns=(file["modified"] * 10**6,) * 2)
            paths.append(str(path))
        return paths


class Uploads:
    """One unfinished transfer per tab. Called with the catalog guard held."""

    def __init__(self, state):
        self.root = state / "uploads"
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(mode=0o700)
        self.open = {}

    def start(self, tab, who, generation, target, files):
        if type(files) is not list or not files:
            raise ValueError()
        if len(files) > MAX_FILES:
            return {"refused": "files"}
        entries = []
        for file in files:
            size, modified = file["size"], file.get("modified", 0)
            if type(size) is not int or size < 0 or type(modified) is not int or not 0 <= modified < 2**43:
                raise ValueError()
            entries.append(dict(name=file_name(file["name"]), size=size, modified=modified))
        total = sum(file["size"] for file in entries)
        if total > MAX_BYTES:
            return {"refused": "size"}
        transfer = self.open.get(tab)
        if transfer and (transfer.who, transfer.target, transfer.files) == (who, target, entries):
            return transfer.position()  # The same files again: go on where it stopped.
        self.drop(tab)
        if shutil.disk_usage(self.root).free < total + RESERVE:
            return {"refused": "space"}
        transfer = self.open[tab] = Transfer(
            self.root / tab, who, generation, target, entries
        )
        return transfer.position()

    def get(self, tab, who, upload):
        transfer = self.open.get(tab)
        return transfer if transfer and transfer.id == upload and transfer.who == who else None

    def write(self, tab, who, q):
        transfer = self.get(tab, who, q["upload"])
        if not transfer:
            return {"refused": "upload"}
        try:
            return transfer.write(q)
        except OSError:
            self.drop(tab)
            return {"refused": "space"}

    def take(self, tab, transfer):
        # The page can read its files for as long as the tab lives, even
        # after it moved on to another address.
        if self.open.get(tab) is not transfer:
            return False
        del self.open[tab]
        return True

    def give_back(self, tab, transfer, keep):
        """The page refused the files. Keep them for another attempt, or not."""
        if keep and tab not in self.open:
            self.open[tab] = transfer
        else:
            discard(transfer.folder)

    def drop(self, tab):
        if transfer := self.open.pop(tab, None):
            discard(transfer.folder)

    def clear(self, peer=None):
        for tab, transfer in list(self.open.items()):
            if peer in (None, transfer.who["peer"]):
                self.drop(tab)

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def forget(self, tab):
        self.open.pop(tab, None)
        discard(self.root / tab)
