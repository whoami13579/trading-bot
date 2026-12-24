# Run untrusted code in isolation

Read this before executing any code that the trust table in
[SKILL.md](../SKILL.md#decide-which-code-may-run) limits to isolation. The boundary
must come from the operating system. The code under test can change its own offline
runner, `--read-only` handling, tests, and import hooks, so none of those count. A
worktree also does not count: code in it runs as the user and can read other
checkouts, `.env`, SSH and GitHub credentials, and use the network.

The environment must provide all of the following:

- No network, including the host's loopback interface.
- No view of the home directory, other checkouts, `.env` files, the management store,
  integration state, agent or keyring sockets, or the Docker socket.
- A cleared environment, without inherited tokens.
- Write access only to a disposable copy of the code.
- Dependencies from a trusted checkout's lockfile, mounted read-only. Do not install
  the untrusted code or its dependencies outside isolation, since a build runs code.

## Example on Linux with bubblewrap

`TRUSTED` is an unmodified checkout of `TRUSTED_SHA` that no bot uses, with its `.venv`
already synced. `CODE_SHA` is the full SHA of the code to run, as resolved in the skill. `EXPORT` is a new, empty, private temporary directory.
`git archive` leaves out the repository's Git data and configuration.

```bash
TRUSTED=/path/to/trusted-checkout
EXPORT=$(mktemp -d)
PYTHONS=$(uv python dir)
git archive "$CODE_SHA" | tar -x -C "$EXPORT"

isolated() {
  bwrap --unshare-all --die-with-parent --new-session --clearenv \
    --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib \
    --symlink usr/lib64 /lib64 --proc /proc --dev /dev --tmpfs /tmp \
    --ro-bind "$PYTHONS" "$PYTHONS" \
    --bind "$EXPORT" "$TRUSTED" --ro-bind "$TRUSTED/.venv" "$TRUSTED/.venv" \
    --chdir "$TRUSTED" --setenv HOME /tmp --setenv PATH /usr/bin \
    "$TRUSTED/.venv/bin/python" "$@"
}
```

Inside, the export replaces the trusted checkout at the same path, so the installed
package resolves to the untrusted source. Check the boundary with a probe of your own
before running that source. `-I -S` keeps the export from being imported:

```bash
isolated -I -S -c '
import os, socket
print("home:", os.listdir(os.path.dirname(os.getcwd())), "env file:", os.path.exists(".env"))
try:
    socket.create_connection(("1.1.1.1", 443), 3)
    print("network: OPEN, stop")
except OSError as error:
    print("network blocked:", error)
'
```

Continue only if the network is blocked, no `.env` exists, and only the mounted
checkout is listed. Then run the smallest test that answers the question, with a time
limit, for example `isolated -m unittest discover -s tests -p "test_network_failures.py"`.

Treat the output as a claim made by the code under test. Confirm an important result
by reading the source or with a test you wrote.

## When isolation is unavailable

Do not run the code with weaker protection. Inspect it with `git show` and `git diff`,
and state in the report what was not executed and which question that leaves open. The
same applies when the code needs dependencies that the trusted lockfile does not have.
