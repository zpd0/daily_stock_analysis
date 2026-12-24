"""A time limit on the data requests the project makes without one.

Most of the project's data, and all of akshare's, is fetched with `requests` by calls that name no timeout.
A request whose server stops answering then never returns. In run 44 (2026-12-23) one page of akshare's HK
quote table hung that way: the stock ran into its 900-second limit, and the stock queued behind it was skipped
for the day. From here on such a request fails after a while, which is what the project expects of a data
source and knows how to handle.

Two things are done. In `requests` itself: the standard library's default socket timeout does not reach it,
since urllib3 2 sets the connection's timeout back to none when the caller gave none (checked on 2026-12-24
against a server that accepts and stays silent), so the timeout is written into the call where the session
sends it. And the socket default, for whatever else opens a socket without a timeout, urllib included.

The model calls are not touched: they go through httpx, which is given a timeout on every request, and the
review layer's own requests name theirs. Standard library only; `requests` is imported when it is there, and
nothing happens here when it is not. `REVIEW_MODE=off` leaves all of this out along with the hooks."""

import socket

CONNECT_TIMEOUT = 15.0   # seconds, to get a connection
READ_TIMEOUT = 60.0      # seconds without a byte on an open connection: not a limit on the whole download

_saved = {}   # what `install` replaced, so that `uninstall` can put it back


def _with_default(send, default):
    """Around Session.send: a call that names no timeout gets `default`, (connect, read) seconds."""
    def wrapper(self, request, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = default
        return send(self, request, **kwargs)
    return wrapper


def install(default=(CONNECT_TIMEOUT, READ_TIMEOUT), sessions=None):
    """Give requests calls that name no timeout a `default` of (connect, read) seconds, and make the read
    timeout the socket default. Installing again changes nothing. Returns the line to print."""
    if sessions is None:
        try:
            import requests.sessions as sessions   # the project's dependency, not this layer's: imported here
        except ImportError:
            sessions = False       # nothing to patch: say so, and go on with the socket default alone
    if sessions and "send" not in _saved:
        _saved.update(sessions=sessions, send=sessions.Session.send)
        sessions.Session.send = _with_default(sessions.Session.send, tuple(default))
    if "default" not in _saved:
        _saved["default"] = socket.getdefaulttimeout()
        socket.setdefaulttimeout(default[1])
    read = _number(default[1])
    if sessions is False:
        return ("[Review] network guard installed without requests (it is not importable): only the socket "
                "default, {} s".format(read))
    return ("[Review] network guard installed: requests calls that name no timeout get connect {} s / read {} s; "
            "the socket default is {} s".format(_number(default[0]), read, read))


def uninstall():
    """Put back what `install` changed: the tests need this, a run never does."""
    if "send" in _saved:
        _saved["sessions"].Session.send = _saved.pop("send")
        del _saved["sessions"]
    if "default" in _saved:
        socket.setdefaulttimeout(_saved.pop("default"))


def _number(value):
    """15.0 as 15, 0.5 as 0.5."""
    return "{:g}".format(value)
