#!/usr/bin/env python3
"""Background Stop hook that wakes an idle session when a peer files a
message in its thread's inbox.

Registered with ``async`` and ``asyncRewake``: an exit of 2 starts a
turn even in an idle session, with the stderr line as a system
reminder, and an exit of 0 says nothing and spends no turn. Each Stop
starts one watcher. It polls ``.inbox/`` of the session's thread and
exits 2 at the first file the session was not shown, or 0 at its
deadline. The same script on SessionStart retires the Claude process's
watcher.

Notes
-----
- A session under ``hq loop`` is skipped. A woken turn raises
  UserPromptSubmit, which the loop records as the user's ruling, so the
  driver's typed wake keeps a loop's thread.
- A file is new by name, against the names ``hq open`` and ``hq begin``
  listed and the hook announced. A file's ctime cannot serve: a sync
  tool such as Dropbox moves it after the file lands.
- ``/clear`` leaves a running hook alive under the old session id. The
  claim file is keyed by ``CLAUDE_PID`` so SessionStart can retire it.
"""

import json
import os
import pathlib
import sys
import time
from typing import Any

try:
    # pytest and mutmut put src/ on sys.path (pytest.ini).
    from handoff import storage, threads
except ImportError:
    # Notes:
    # - Script mode puts scripts/ on sys.path rather than bin/, so reach
    #   the package by its own path.
    # - ../src comes first, since mutmut writes its mutated copy there.
    plugin_root = pathlib.Path(__file__).resolve().parent.parent
    sys.path[:0] = [str(plugin_root / 'src'), str(plugin_root / 'bin')]
    from handoff import storage, threads

POLL_SECONDS = 2
# Under the 3600 s timeout in hooks.json, so the watcher ends itself
# before Claude Code kills it.
WATCH_SECONDS = 3500


def inbox_names(inbox: pathlib.Path) -> set[str]:
    """Names of the regular files in inbox that ``threads.seen_name`` passes.

    A missing directory gives an empty set.
    """
    try:
        return {
            path.name for path in inbox.iterdir()
            if threads.seen_name(path.name) and path.is_file()
            }
    except OSError:
        return set()


def notice(slug: str, names: list[str]) -> str:
    """One line for the model naming each new file as a request or reply.
    """
    listed = ', '.join(
        f'.inbox/{name} ({"a reply" if name.startswith("re-") else "a request"})'
        for name in names)
    return (
        f'handoff: a peer filed {listed} in thread {slug}. Answer each'
        ' request and read each reply by the Inbox rules of the handoff'
        ' skill.')


def thread_folder(cwd: str, slug: str) -> pathlib.Path | None:
    """The thread's folder under HQ_ROOT, else under cwd or an ancestor.

    Parameters
    ----------
    cwd : str
        The payload's working directory. Empty means the process's own.
    slug : str
        The thread's folder name.

    Returns
    -------
    pathlib.Path or None
        A folder holding HANDOFF.md, or None when none is found.
    """
    start = pathlib.Path(cwd or os.getcwd())
    roots = [start, *start.parents]
    if os.environ.get('HQ_ROOT'):
        roots = [pathlib.Path(os.environ['HQ_ROOT']).expanduser()]
    for root in roots:
        folder = root / storage.HANDOFF_DIRNAME / slug
        if (folder / 'HANDOFF.md').is_file():
            return folder
    return None


def watch(payload: dict[str, Any], claude_pid: str) -> int:
    """Poll the session's thread inbox until a new file, a retire, or the
    deadline.

    Parameters
    ----------
    payload : dict[str, Any]
        The Stop payload, carrying cwd, session_id, and agent_id when a
        subagent raised the event.
    claude_pid : str
        ``CLAUDE_PID``, the key of the claim file.

    Returns
    -------
    int
        2 after printing the notice to stderr, else 0.
    """
    if payload.get('agent_id') or os.environ.get('HQ_LOOP'):
        return 0
    session = str(payload.get('session_id') or 'unknown')
    if session == 'unknown':
        return 0
    record = threads.thread_record(session)
    try:
        slug = record.read_text(encoding='utf-8').strip()
    except OSError:
        return 0
    if not slug:
        return 0
    folder = thread_folder(str(payload.get('cwd') or ''), slug)
    if folder is None:
        return 0

    claim = threads.state_dir() / f'{claude_pid}.inbox-watch'
    mine = f'{os.getpid()} {session}\n'
    staged = claim.with_name(f'{claim.name}.{os.getpid()}')
    # A watcher with no claim could never be retired.
    try:
        claim.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(mine, encoding='utf-8')
        os.replace(staged, claim)
    except OSError:
        staged.unlink(missing_ok=True)
        return 0

    deadline = time.monotonic() + WATCH_SECONDS
    while time.monotonic() < deadline:
        try:
            if claim.read_text(encoding='utf-8') != mine:
                return 0
            if record.read_text(encoding='utf-8').strip() != slug:
                return 0
        except OSError:
            return 0
        if (folder / storage.DONE_NAME).exists():
            return 0
        present = inbox_names(folder / '.inbox')
        # No record means the session was never shown this inbox, as
        # after hq adopt or open --not-carried, so every file is new.
        seen = threads.read_seen(session) or set()
        new = present - seen
        if not new and seen - present:
            # A deleted name leaves, so a reply filed again under it
            # is new.
            threads.write_seen(session, seen & present)
        if new:
            # A record that cannot be written would announce the same
            # files at every Stop.
            if not threads.write_seen(session, (seen & present) | new):
                return 0
            print(notice(slug, sorted(new)), file=sys.stderr)
            return 2
        time.sleep(POLL_SECONDS)
    return 0


def main() -> int:
    """Start a watcher on Stop, or retire the process's watcher on
    SessionStart.

    Returns
    -------
    int
        2 when a new inbox file wakes the session, else 0.
    """
    claude_pid = os.environ.get('CLAUDE_PID')
    if not claude_pid:
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    if payload.get('hook_event_name') == 'SessionStart':
        # Compaction keeps the session id, so its watcher stays valid.
        if payload.get('source') != 'compact':
            (threads.state_dir() / f'{claude_pid}.inbox-watch').unlink(missing_ok=True)
        return 0
    return watch(payload, claude_pid)


if __name__ == '__main__':
    sys.exit(main())
