import re
from pathlib import PurePath

# Letters and digits (any script, e.g. 照片), spaces, "-" and "_". No dots or slashes.
FILE_STEM_PATTERN = re.compile(r"[\w\- ]{1,255}")

# Extensions made of several parts. Checked first, longest first, so
# "backup.tar.gz" keeps ".tar.gz" instead of only ".gz".
MULTI_PART_EXTENSIONS = (".tar.gz",)


def extension_of(file_name: str) -> str:
    """The extension to keep, lower-cased: a known multi-part one, else the last suffix ("" if none)."""
    lowered = file_name.lower()
    for ext in sorted(MULTI_PART_EXTENSIONS, key=len, reverse=True):
        if lowered.endswith(ext) and len(lowered) > len(ext):
            return ext
    return PurePath(lowered).suffix


def renamed(old_name: str, new_stem: str) -> str:
    """New name = validated stem + the old name's extension."""
    return new_stem + extension_of(old_name)


def is_valid_stem(stem: str) -> bool:
    """True if stem is 1-255 letters, digits, spaces, '-' or '_' (no dots, no slashes)."""
    return FILE_STEM_PATTERN.fullmatch(stem) is not None
