"""Prevent Decky's plugin socket reader from spinning on EOF during shutdown.

Decky Loader 3.2.9/3.2.10-pre1 may repeatedly schedule empty method calls after
the loader closes the plugin socket. Parking the reader at EOF lets the SIGTERM
shutdown task run, so plugin updates and uninstall can complete.
"""

import asyncio
import sys


def park_reader_at_eof() -> bool:
    """Patch the in-process Decky socket implementation when available."""
    modules = (
        "decky_loader.localplatform.localsocket",
        "localplatform.localsocket",
    )
    for name in modules:
        module = sys.modules.get(name)
        socket_type = getattr(module, "UnixSocket", None)
        original = getattr(socket_type, "_read_single_line", None)
        if original is not None:
            break
    else:
        return False

    if getattr(original, "parks_at_eof", False):
        return True

    async def read_single_line(self, reader, *args, **kwargs):
        if getattr(reader, "at_eof", None) and reader.at_eof():
            await asyncio.Event().wait()
        return await original(self, reader, *args, **kwargs)

    read_single_line.parks_at_eof = True
    socket_type._read_single_line = read_single_line
    return True
