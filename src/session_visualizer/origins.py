"""Which web pages may read the server from a browser.

A browser lets a page read a response from another origin only when the
response names the page's origin in ``Access-Control-Allow-Origin``. An origin
is scheme, host, and port, without a path.
"""

from __future__ import annotations

import re

SAME_COMPUTER_ORIGINS = r"http://(localhost|127\.0\.0\.1)(:[0-9]+)?"
"""Pages served from this computer, on any port."""

_ORIGIN = re.compile(
    r"(?P<scheme>https?)://(?P<host>[a-z0-9._-]+|\[[0-9a-f:.]+\])(:(?P<port>[0-9]+))?"
)
_DEFAULT_PORT = {"http": "80", "https": "443"}


def normalize_origin(origin: str) -> str:
    """Return ``origin`` as a browser writes it in the ``Origin`` header.

    Browsers send the host in lower case and leave out the default port of the
    scheme. A value that no browser would send for a web page (a path, a
    trailing slash, ``*``, ``null``) raises :class:`ValueError`.
    """
    match = _ORIGIN.fullmatch(origin.lower())
    if match is None:
        raise ValueError(
            f"{origin!r} is not an origin; expected scheme://host[:port] with http or https "
            "and no path, for example http://lab-pc:3000"
        )
    scheme, host, port = match["scheme"], match["host"], match["port"]
    if port is None or port == _DEFAULT_PORT[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"
