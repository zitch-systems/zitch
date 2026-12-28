"""Keep the memory of large, short-lived buffers from staying with the process."""
import ctypes

#: From glibc's malloc.h: allocations at least this large are mapped on their own.
_M_MMAP_THRESHOLD = -3
_LARGE = 256 * 1024


def return_large_buffers() -> bool:
    """Have every large buffer handed back to the system the moment it is freed.

    By default glibc raises its own limit for that (up to 32 MB) as soon as one
    large buffer is freed. From then on the 16 MB blocks a receipt is drawn in come
    out of a pool each thread keeps for itself, and stay there: the bot worker grew
    by about 130 MB a receipt until it was killed at 512 MB (28 December 2026).
    Setting the limit also stops glibc from moving it. False where there is no glibc.
    """
    try:
        return ctypes.CDLL("libc.so.6").mallopt(_M_MMAP_THRESHOLD, _LARGE) == 1
    except (OSError, AttributeError):
        return False
