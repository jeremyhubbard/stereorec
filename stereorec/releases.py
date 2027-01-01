"""Is this release really ours? Checks the signature on a release's git tag.

A release is a tag such as v1.2.0, signed with an SSH key whose public half is in
release_signers. The tag names a commit by its hash, so the signature covers every file.
Used by the camera's updater and by tools/make_release.py, so both judge the same way.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from typing import Optional, Tuple

SIGNERS_NAME = "release_signers"
SIGNER = "release"  # the name that the keys in release_signers have
NAMESPACE = "git"  # what git itself uses for signatures

_VERSION = re.compile(r"v(\d{1,6})\.(\d{1,6})\.(\d{1,6})", re.ASCII)
_HEADER = re.compile(rb"object ([0-9a-f]{40})\ntype commit\ntag ([^\n]+)\n")
_SIGNATURE = b"-----BEGIN SSH SIGNATURE-----\n"


class Untrusted(Exception):
    """Why this release must not be installed."""


def version_number(tag: str) -> Optional[Tuple[int, ...]]:
    """(1, 2, 0) for v1.2.0, to sort by. None if it isn't the name of a release."""
    match = _VERSION.fullmatch(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def signed_commit(name: str, tag: bytes, signers: str) -> str:
    """The commit that release ``name`` consists of. Untrusted if its signature isn't good.

    ``tag`` is the tag as git stores it, ``signers`` the path of release_signers.
    """
    start = tag.find(_SIGNATURE)
    if start < 0:
        raise Untrusted("it isn't signed")
    # Only what's in here is signed, so nothing else may be believed.
    signed, signature = tag[:start], tag[start:]
    header = _HEADER.match(signed)
    # The name too: otherwise an old release could be offered again as a newer one.
    if not header or header[2] != name.encode():
        raise Untrusted("its signature is for something else")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "signature")
        with open(path, "wb") as fh:
            fh.write(signature)
        command = ["ssh-keygen", "-Y", "verify", "-f", signers, "-I", SIGNER, "-n", NAMESPACE, "-s", path]
        try:
            result = subprocess.run(command, input=signed, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Untrusted(f"its signature can't be checked: {exc}") from None
    if result.returncode != 0:
        raise Untrusted(f"it isn't signed with a key from {SIGNERS_NAME}")
    return header[1].decode()
