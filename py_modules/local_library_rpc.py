"""Decky RPC facade for local media discovery."""

from local_library import scan_local_library


class LocalLibraryRPC:
    async def scan_local_library(self, roots: list) -> dict:
        tracks = await scan_local_library(roots)
        return {"tracks": tracks, "count": len(tracks)}
