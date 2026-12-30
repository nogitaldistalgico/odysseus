"""The copy of a source video that a provider fetches for editing, extending or
upscaling it.

Every order puts its own copy into the storage under a random name. It is
deleted when the order is over, failed or was refused. While the provider may
still work on it, it stays. What is left after that (an answer that never came,
a restart, a storage that was down), sweep() deletes once the link to it is
dead anyway.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid

import routes.studio.studio_routes as studio
import src.s3_utils as s3
from core.database import StudioMedia
from routes.studio.studio_requests import StudioError, error_info

logger = logging.getLogger(__name__)

PREFIX = "studio_exports/"
LINK_SECONDS = 1800
# The storage dates a large file from when its upload began, not from when the
# link was made: an hour on top of the link's life covers that.
_SWEEP_AFTER = LINK_SECONDS + 3600
_SWEEP_EVERY = 600.0

_may_be_left = True  # copies in the storage; unknown after a start
_next_sweep = 0.0
_late: set = set()  # deletions that wait for an upload to end


class Copy:
    """The copy of one order. Call close() when the request is done: it deletes
    the copy unless ``keep`` says the provider may still need it."""

    def __init__(self, extension: str):
        self.name = f"{PREFIX}{uuid.uuid4().hex}{extension.lower()}"
        self.keep = False
        self._stored = False
        self._upload = None

    async def upload(self, path: str) -> str:
        global _may_be_left
        # Before the upload: it may get there and still raise.
        self._stored = _may_be_left = True
        self._upload = asyncio.ensure_future(
            studio.upload_video_and_get_presigned_url(path, self.name, LINK_SECONDS))
        return await asyncio.shield(self._upload)

    async def send(self, order):
        """Await the paid *order*. Unless the answer says that nothing was made,
        the provider may be fetching the file."""
        self.keep = True
        try:
            return await order
        except StudioError as e:
            self.keep = error_info(e.error_code)["outcome"] == "unknown"
            raise

    async def close(self) -> None:
        if not self._stored or self.keep:
            return
        if self._upload is not None and not self._upload.done():
            # The request was cut off, the thread uploads on: deleting now
            # would come too early.
            task = asyncio.create_task(self._delete_after_upload())
            _late.add(task)
            task.add_done_callback(_late.discard)
            return
        await _delete(self.name)

    async def _delete_after_upload(self) -> None:
        await asyncio.wait({self._upload})
        if not self._upload.cancelled():
            self._upload.exception()  # read, or asyncio reports it as lost
        await _delete(self.name)


async def _delete(name: str) -> bool:
    try:
        await s3.delete_objects([name])
        return True
    except Exception as e:
        logger.warning("A video copy could not be deleted yet: %s", type(e).__name__)
        return False


async def forget(media_id: str) -> None:
    """Delete the copy of a finished order. If that fails, sweep() does it."""
    db = studio.SessionLocal()
    try:
        m = db.get(StudioMedia, media_id)
        if m is not None and m.export_upload and await _delete(m.export_upload):
            m.export_upload = None
            db.commit()
    except Exception:
        logger.exception("The video copy of %s is left", media_id)
    finally:
        db.close()


async def sweep() -> None:
    """Delete copies whose link has expired, whatever became of their order."""
    global _may_be_left, _next_sweep
    if not _may_be_left or time.monotonic() < _next_sweep or not os.environ.get("S3_BUCKET_NAME"):
        return
    _next_sweep = time.monotonic() + _SWEEP_EVERY
    try:
        # An upload during the listing sets the flag again.
        _may_be_left = False
        _may_be_left = bool(await s3.delete_older(PREFIX, _SWEEP_AFTER)) or _may_be_left
    except Exception as e:
        _may_be_left = True
        logger.warning("Old video copies could not be checked: %s", type(e).__name__)
