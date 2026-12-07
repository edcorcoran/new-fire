#!/usr/bin/env python3
"""Replace the password in SMTP_LOGIN, reading the new one from stdin.

Why a script rather than an editor: a mailbox password is a line in
`~/.bash_history` for as long as that file lives if it is typed at a shell
prompt, and it is world-readable in `/proc/<pid>/cmdline` for the lifetime of
the process if it is passed as an argument. Here it arrives on stdin, so it
reaches neither -- nor the environment, which root can read. Nothing echoes it:
the only output is the username and a character count, which is enough to catch
a truncated paste and is not the secret.

    read -rsp 'password: ' PW && echo
    printf '%s' "$PW" | python3 scripts/set_smtp_password.py
    unset PW

The username is taken from the existing SMTP_LOGIN rather than written in here,
so this keeps working if the mailbox is ever renamed. Only the password changes.

Rotating the password is not enough on its own: the app reads settings once at
import, so restart the server afterwards. See DEPLOY.md.
"""

import ast
import os
import re
import sys
import tempfile

DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "apps",
    "newfire",
    "settings_private.py",
)
PATTERN = r"(?m)^SMTP_LOGIN\s*=\s*(.+)$"


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PATH

    # A trailing newline is what a pasted line carries. Nothing else is
    # stripped: a password may legitimately begin or end with a space.
    password = sys.stdin.read().rstrip("\r\n")
    if not password:
        return "Nothing on stdin, so nothing was written."

    try:
        with open(path) as handle:
            source = handle.read()
    except OSError as error:
        return "Could not read %s: %s" % (path, error)

    match = re.search(PATTERN, source)
    if match is None:
        return "No SMTP_LOGIN line in %s. Nothing written." % path

    try:
        username = ast.literal_eval(match.group(1)).partition(":")[0]
    except (ValueError, SyntaxError) as error:
        return "SMTP_LOGIN in %s is not a plain string literal (%s). Nothing written." % (
            path,
            error,
        )
    if not username:
        return "SMTP_LOGIN in %s has no username before its colon. Nothing written." % path

    # A lambda, not a replacement string: re reads \1 or \g in the password as a
    # backreference and would silently mangle it. repr() escapes quotes and
    # backslashes for the Python literal by the same token.
    literal = repr(username + ":" + password)
    new_source, count = re.subn(PATTERN, lambda m: "SMTP_LOGIN = " + literal, source, count=1)
    if count != 1:
        return "Expected one SMTP_LOGIN line, replaced %d. Nothing written." % count

    # Atomic, so an interrupted write cannot leave the app's only secret store
    # half-written -- which would stop it from starting at all rather than just
    # stop its mail.
    descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(new_source)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise

    print("SMTP_LOGIN rewritten: %s plus a %d-character password." % (username, len(password)))
    print("Now restart the server, or it keeps using the old one until it next starts.")
    return None


if __name__ == "__main__":
    sys.exit(main())
