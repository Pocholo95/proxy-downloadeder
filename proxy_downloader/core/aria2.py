"""Running and talking to the `aria2c` binary. Only torrents use it, see
torrent.py: every other download goes through downloader.py or yt-dlp."""
import re
import secrets
import socket

import requests

ARIA2_BIN = "aria2c"

# aria2's periodic progress line, like:
#   [#2089b0 298KiB/972KiB(30%) CN:1 DL:44KiB ETA:15s]
_PROGRESS_RE = re.compile(r"\[#\S+\s+[\d.]+(?:B|[KMGT]iB)[^\]]*?DL:[\d.]+(?:B|[KMGT]iB)")


class Rpc:
    """The JSON-RPC interface (loopback only, a random port and secret) of one
    aria2 process with a single download."""
    error = RuntimeError

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.secret = secrets.token_hex(16)
        self.gid = None
        self._share = None

    def args(self):
        return ["--enable-rpc=true", "--rpc-listen-all=false",
                f"--rpc-listen-port={self.port}", f"--rpc-secret={self.secret}"]

    def call(self, method, *params):
        # Not through requests' session defaults: an HTTP_PROXY variable must
        # not catch this.
        with requests.Session() as s:
            s.trust_env = False
            r = s.post(f"http://127.0.0.1:{self.port}/jsonrpc", timeout=5, json={
                "jsonrpc": "2.0", "id": "1", "method": f"aria2.{method}", "params": [f"token:{self.secret}", *params]})
        data = r.json()
        if "error" in data:
            raise self.error(data["error"].get("message") or "aria2 respondió con un error")
        return data["result"]

    def status(self):
        found = self.call("tellActive") or self.call("tellStopped", 0, 1) or self.call("tellWaiting", 0, 1)
        if found:
            self.gid = found[0]["gid"]
        return found[0] if found else None

    def set_share(self, rate):
        """Its share of the general speed limit (see speed.py), in bytes/s, 0
        for none. Small changes aren't worth a call."""
        rate = int(rate)
        if self._share is None or bool(rate) != bool(self._share) or abs(rate - self._share) > 0.03 * self._share:
            self.call("changeGlobalOption", {"max-overall-download-limit": str(rate)})
            self._share = rate
