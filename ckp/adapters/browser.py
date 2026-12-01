"""The opener of the default browser (PC-161): the one place that knows the host's command (macOS `open`).
The address it receives may carry a secret, so neither it nor an error of the opener ever reaches a log or a message."""
import logging
import sys

from ckp.adapters import run as _run

log = logging.getLogger("ckp.adapters.browser")


class OpenerError(Exception):
    """The browser could not be opened; the text never holds the address."""


def open_url(url, *, run=_run, platform=sys.platform):
    """Hand `url` to the host's opener; raises OpenerError with a text free of the address."""
    if platform != "darwin":
        raise OpenerError(f"opening a browser is implemented for macOS only (`open`), not for {platform}; xdg-open is not implemented yet")
    try:
        run(["open", url])
    except Exception as e:  # noqa: BLE001 - the exception's text would quote the command line, the address with it
        raise OpenerError(f"`open` failed ({type(e).__name__})") from None
