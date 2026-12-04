"""Run tools/tracker_app.py inside Docker.

The tracker binds to 127.0.0.1, which is unreachable through Docker's port mapping. This launcher
swaps only the listen address to 0.0.0.0 inside the container; compose publishes it on the host's
127.0.0.1 only, and the app's own Host-header check (localhost:<port>) still applies unchanged.
"""
import sys
from http.server import ThreadingHTTPServer

sys.path.insert(0, "/workspace/tools")
import tracker_app  # noqa: E402


class AllInterfaces(ThreadingHTTPServer):
    def __init__(self, address, handler, *a, **kw):
        super().__init__(("0.0.0.0", address[1]), handler, *a, **kw)


tracker_app.ThreadingHTTPServer = AllInterfaces
sys.exit(tracker_app.main(["--no-browser", *sys.argv[1:]]))
