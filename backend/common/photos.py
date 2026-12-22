"""Opening a photo that somebody sent us, without letting it take the server down.

The web service is one process with 512 MB for all of its threads, and a small
file can ask for all of it. Opening an .ico decodes the picture inside it, whatever
its header says: 518 KB took 646 MB. A progressive JPEG keeps every pixel in
memory even when it is read at a smaller size: 1.4 MB took 334 MB. Every upload,
scanner frame and WhatsApp photo is opened here, so one set of limits covers them.

It can ask for all of our time as well. A progressive JPEG may draw its picture over
any number of passes, and one that draws nothing is 10 bytes and still walks the
whole picture: a 100 KB file held a thread for 24 seconds. Photos are read one at a
time, so everybody else's would wait behind it.
"""
import threading
from contextlib import contextmanager
from io import BytesIO

from PIL import Image

#: Only formats whose size is known before anything is decoded. The JPEG reader
#: also opens a phone's two-picture file (MPO), which needs no entry of its own.
FORMATS = ("JPEG", "PNG", "WEBP", "GIF")

#: Most pixels in a picture that is held in memory whole. A PNG takes about 10
#: bytes a pixel while it is read, so this is about 160 MB.
MAX_PIXELS = 16_000_000
#: A WebP takes about 17 bytes a pixel. The largest phone screenshot is 5 million.
MAX_WEBP_PIXELS = 8_000_000

#: Most pixels times passes in a progressive JPEG, under a second of work. That is 125
#: passes for the largest one we take; an ordinary photo has about ten.
MAX_JPEG_WORK = 2_000_000_000
#: Most EXIF blocks in one file. A photo has one, or two with its preview. Pillow joins
#: them one by one, before the size is even known: 100,000 took four seconds.
MAX_EXIF_BLOCKS = 50

#: How long a photo waits for the ones before it. The web process has eight
#: threads, and each photo that waits holds one.
WAIT_SECONDS = 20

_turn = threading.Lock()


class PhotoTooLarge(ValueError):
    """More pixels than we are willing to hold in memory, or more work to read them
    than any real photo takes."""


class PhotosBusy(OSError):
    """Other photos are still being read. The same photo may be sent again."""


@contextmanager
def open_photo(data: bytes, *, max_pixels: int = MAX_PIXELS,
               max_camera_pixels: int | None = None, wait: float = WAIT_SECONDS):
    """The photo, opened but not decoded, with its size checked.

    One photo is open at a time in each process, so read what you need and leave
    the block. ``max_camera_pixels`` is a higher limit for an ordinary camera JPEG,
    for callers that ask for it at a smaller size with ``draft()``: only that kind
    can be read without holding every pixel.

    Raises PhotoTooLarge, PhotosBusy, or what Pillow raises for a file it cannot
    read (OSError, SyntaxError or ValueError).
    """
    if data.count(b"Exif\0\0") > MAX_EXIF_BLOCKS:
        raise PhotoTooLarge("too many EXIF blocks")
    if not _turn.acquire(timeout=wait):
        raise PhotosBusy("other photos are still being read")
    try:
        try:
            photo = Image.open(BytesIO(data), formats=FORMATS)
        except Image.DecompressionBombError as exc:
            raise PhotoTooLarge(str(exc)) from None
        with photo:
            if (max_camera_pixels and photo.format in ("JPEG", "MPO")
                    and not photo.info.get("progressive")):
                limit = max_camera_pixels
            elif photo.format == "WEBP":
                limit = min(max_pixels, MAX_WEBP_PIXELS)
            else:
                limit = max_pixels
            if photo.width * photo.height > limit:
                raise PhotoTooLarge(f"{photo.width}x{photo.height}")
            if photo.info.get("progressive"):
                # FF DA starts a pass and nothing else: picture data escapes every FF.
                passes = data.count(b"\xff\xda")
                if passes * photo.width * photo.height > MAX_JPEG_WORK:
                    raise PhotoTooLarge(f"{photo.width}x{photo.height} in {passes} passes")
            yield photo
    finally:
        _turn.release()
