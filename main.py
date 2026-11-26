"""Publish the One-Liner Laughs entry: one joke, one file, one line.

The joke is a midnight-snack standoff with a smart fridge. The
fridge does not malfunction; it remembers. It tells its owner he has
already eaten, and the owner is wounded less by the hunger than by
being snitched on by his own appliance. The program checks the line
against the sealed gate, then writes it to entry.txt in the output
directory with an atomic rename, so a bind-mounted directory and a
run that dies halfway can never corrupt the result.
"""

import os
import stat
import sys
import unicodedata
from contextlib import suppress

# The joke. A single line of 126 characters, all plain visible text.
JOKE = (
    "I asked my smart fridge for a midnight snack; it said "
    "'you already ate,' and honestly, the betrayal hurt more "
    "than the hunger."
)

CHAR_LIMIT = 200
ENTRY_FILE = "entry.txt"
STAGE_PREFIX = ".entry-"
STAGE_SUFFIX = ".tmp"
FORBIDDEN_BREAKS = "\n\r\u2028\u2029"

# Code points that are refused whatever their category claims.
REJECTED_CODEPOINTS = frozenset(range(0xFDD0, 0xFDF0)) | {0xFFFE, 0xFFFF}
C1_CONTROL_RANGE = range(0x0080, 0x00A0)
SURROGATE_RANGE = range(0xD800, 0xE000)


def _character_problem(ch):
    """Explain why a single character is forbidden, or None if it is fine.

    Nothing may hide, split the line, or smuggle bytes past the gate:
    line breaks, the byte order mark, Unicode noncharacters,
    surrogates, controls, invisible format marks, and Unicode spaces
    other than the ordinary ASCII space are all refused.
    """
    point = ord(ch)
    group = unicodedata.category(ch)
    if ch in FORBIDDEN_BREAKS:
        return "line break"
    if point == 0xFEFF:
        return "byte order mark (U+FEFF)"
    if point in REJECTED_CODEPOINTS:
        return "Unicode noncharacter U+%04X" % point
    if point in SURROGATE_RANGE:
        return "surrogate U+%04X" % point
    if point in C1_CONTROL_RANGE or group == "Cc":
        return "control character U+%04X" % point
    if group == "Cf":
        return "invisible format character U+%04X" % point
    if group == "Zs" and point != 0x20:
        return "Unicode space U+%04X" % point
    if group in ("Zl", "Zp"):
        return "line separator U+%04X" % point
    return None


def _reject_empty_or_blank(text):
    """Refuse an entry that is empty or only whitespace."""
    if not isinstance(text, str):
        raise ValueError("entry must be a string")
    if not text:
        raise ValueError("entry is empty")
    if not text.strip():
        raise ValueError("entry is only whitespace")


def _reject_too_long(text):
    """Refuse an entry longer than the gate allows."""
    if len(text) > CHAR_LIMIT:
        raise ValueError("entry is over the %d limit" % CHAR_LIMIT)


def _reject_bad_edges(text):
    """Refuse leading/trailing whitespace and embedded line breaks."""
    if text != text.strip():
        raise ValueError("entry has leading or trailing whitespace")
    if any(ch in FORBIDDEN_BREAKS for ch in text):
        raise ValueError("entry contains a line break")


def _reject_bad_shape(text):
    """Refuse text whose overall shape breaks the gate.

    Each shape rule lives in its own helper, so the first failure
    names the problem and nothing later runs.
    """
    _reject_empty_or_blank(text)
    _reject_too_long(text)
    _reject_bad_edges(text)


def _reject_bad_characters(text):
    """Refuse text holding even one forbidden character.

    The whole entry is rejected, never repaired: the first bad
    character found names the refusal.
    """
    for ch in text:
        problem = _character_problem(ch)
        if problem is not None:
            raise ValueError("entry contains a forbidden character: %s" % problem)


def validate_entry(text):
    """Run every gate check; hand the text back unchanged when it passes."""
    _reject_bad_shape(text)
    _reject_bad_characters(text)
    return text


def _prepare_output_dir():
    """Resolve MAKEFUN_OUTPUT_DIR (default /output) and make it usable.

    The directory is created when missing and must be a real,
    writable directory. Nothing inside it is touched here; clearing
    happens later, once the entry itself has validated.
    """
    raw = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    if not raw:
        raise ValueError("MAKEFUN_OUTPUT_DIR is empty")
    if "\x00" in raw:
        raise ValueError("MAKEFUN_OUTPUT_DIR contains a NUL byte")
    path = os.path.abspath(raw.strip())
    if os.path.lexists(path) and not os.path.isdir(path):
        raise ValueError("output path %r is not a directory" % path)
    os.makedirs(path, exist_ok=True)
    if not os.access(path, os.W_OK):
        raise ValueError("output directory %r is not writable" % path)
    return path


def _try_unlink(path):
    """Unlink one file or symlink; ignore it when already gone."""
    with suppress(FileNotFoundError, OSError):
        os.unlink(path)


def _clear_output_dir(path):
    """Empty the output directory's contents, never the directory.

    Plain files and symlinks go; subdirectories are left alone. This
    runs before publishing so a stale entry.txt or staging file from
    an earlier run can never be mistaken for this run's output.
    """
    for name in os.listdir(path):
        full = os.path.join(path, name)
        if os.path.islink(full) or os.path.isfile(full):
            _try_unlink(full)


def _sync_directory(directory):
    """Fsync the directory so a rename inside it is durable."""
    try:
        with os.fdopen(os.open(directory, os.O_RDONLY)) as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def _stage_payload(directory, payload):
    """Write payload bytes to a fresh staging file inside directory.

    The staging file lives in the output directory itself, so the
    later rename stays on one filesystem. The file is created
    exclusively at mode 0644, flushed to disk, and forced to 0644
    again so the umask cannot leave it unreadable to the grader.
    Returns the staging path.
    """
    stage_name = "%s%d%s" % (STAGE_PREFIX, os.getpid(), STAGE_SUFFIX)
    stage_path = os.path.join(directory, stage_name)
    _try_unlink(stage_path)
    fd = os.open(stage_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(stage_path, 0o644)
    return stage_path


def _publish_atomically(directory, payload):
    """Publish payload bytes as entry.txt inside directory, atomically.

    The payload is staged by _stage_payload in a temporary file that
    lives inside the output directory, so the rename never crosses a
    filesystem (a bind mount is safe). os.replace then moves it over
    entry.txt. A failed rename cleans up the staging file and the
    error propagates.
    """
    stage_path = _stage_payload(directory, payload)
    final_path = os.path.join(directory, ENTRY_FILE)
    try:
        os.replace(stage_path, final_path)
    except BaseException:
        _try_unlink(stage_path)
        raise
    _sync_directory(directory)
    return final_path


def _verify_published_file(path, payload):
    """Read the published file back and confirm bytes, text and mode."""
    with open(path, "rb") as handle:
        data = handle.read()
    if data != payload:
        raise ValueError("published file differs from the payload")
    text = data.decode("utf-8")
    validate_entry(text.rstrip("\n"))
    if stat.S_IMODE(os.stat(path).st_mode) != 0o644:
        raise ValueError("published file mode is not 0644")
    return text


def main(argv=None):
    """Validate the entry, publish it atomically, and verify the result."""
    try:
        payload = (validate_entry(JOKE) + "\n").encode("utf-8")
        directory = _prepare_output_dir()
        _clear_output_dir(directory)
        _verify_published_file(_publish_atomically(directory, payload), payload)
    except (ValueError, OSError, UnicodeError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
