#!/usr/bin/env python3
"""Make a signed release. Run on your own computer, never on a camera.

  new-key NAME   make a signing key and add its public half to release_signers
  1.2.0          sign the current commit as release v1.2.0 (--key FILE for another key)

Cameras install only signed releases. This publishes nothing: it shows the command that does.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec import releases  # noqa: E402

KEY_FOLDER = os.path.join(os.path.expanduser("~"), ".ssh")
KEY_PREFIX = "stereorec_release_"


def git(*args: str) -> bytes:
    result = subprocess.run(["git", "-C", REPO_DIR, *args], capture_output=True)
    if result.returncode != 0:
        sys.exit(f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def new_key(name: str) -> None:
    if not re.fullmatch(r"[a-z0-9-]+", name):
        sys.exit("Use only small letters, digits and hyphens in the name.")
    path = os.path.join(KEY_FOLDER, KEY_PREFIX + name)
    if os.path.exists(path):
        sys.exit(f"{path} already exists.")
    os.makedirs(KEY_FOLDER, mode=0o700, exist_ok=True)
    print("Choose a long passphrase. Whoever has this key and its passphrase controls every camera.\n")
    command = ["ssh-keygen", "-t", "ed25519", "-C", KEY_PREFIX + name, "-f", path]
    if subprocess.run(command).returncode != 0:
        sys.exit("No key was made.")
    if subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", path], capture_output=True).returncode == 0:
        sys.exit(f"This key has no passphrase, so it wasn't added. Delete {path} and {path}.pub, then try again.")
    with open(path + ".pub", encoding="utf-8") as fh:
        public = fh.read().strip()
    with open(os.path.join(REPO_DIR, releases.SIGNERS_NAME), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f'{releases.SIGNER} namespaces="{releases.NAMESPACE}" {public}\n')
    print(f"\nAdded to {releases.SIGNERS_NAME}. Commit that file. Keep a copy of {path} offline, and never in a repo.")


def last_release() -> str:
    """The newest release so far, or "" before the first one."""
    tags = [tag for tag in git("tag", "--list", "v*").decode().split() if releases.version_number(tag)]
    return max(tags, key=releases.version_number, default="")


def check_signature(tag: str, signers: bytes) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, releases.SIGNERS_NAME)
        with open(path, "wb") as fh:
            fh.write(signers)
        releases.signed_commit(tag, git("cat-file", "tag", tag), path)


def release(version: str, key: str) -> None:
    tag = "v" + version.removeprefix("v")
    number, last = releases.version_number(tag), last_release()
    if number is None:
        sys.exit("A version looks like 1.2.0.")
    if last and number <= releases.version_number(last):
        sys.exit(f"The version has to be higher than the last release, {last}.")
    if git("status", "--porcelain", "--untracked-files=no"):
        sys.exit("There are changes that aren't committed. Commit them first.")
    if last and git("merge-base", last, "HEAD") != git("rev-parse", last + "^{commit}"):
        sys.exit(f"This commit doesn't build on {last}, so cameras would refuse it.")
    if not os.path.isfile(key):
        sys.exit(f"There's no key at {key}. Make one with: make_release.py new-key main")

    # Its own terminal, because ssh-keygen asks for the passphrase there.
    command = ["git", "-C", REPO_DIR, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}"]
    if subprocess.run([*command, "tag", "-s", "-m", f"StereoRec {version}", tag]).returncode != 0:
        sys.exit("No release was made.")
    try:
        check_signature(tag, git("show", f"HEAD:{releases.SIGNERS_NAME}"))
        # Cameras judge by the keys they have now, not by those that this release brings.
        if last and git("ls-tree", last, releases.SIGNERS_NAME):
            check_signature(tag, git("show", f"{last}:{releases.SIGNERS_NAME}"))
    except (releases.Untrusted, SystemExit) as exc:
        git("tag", "-d", tag)
        sys.exit(f"Cameras would refuse this release: {exc}. It was deleted again.")
    branch = git("rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    print(f"\n{tag} is signed. To publish it to the cameras:\n\n  git push --atomic origin {branch} {tag}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", metavar="new-key | VERSION")
    parser.add_argument("name", nargs="?", help="for new-key")
    parser.add_argument("--key", default=os.path.join(KEY_FOLDER, KEY_PREFIX + "main"))
    args = parser.parse_args()
    if (args.what == "new-key") != (args.name is not None):
        parser.error("use either: new-key NAME, or a version such as 1.2.0")
    if args.name is not None:
        new_key(args.name)
    else:
        release(args.what, args.key)


if __name__ == "__main__":
    main()
