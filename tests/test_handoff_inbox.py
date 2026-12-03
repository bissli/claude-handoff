"""Tests for the background Stop hook that wakes a session at a new
inbox file.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

from handoff import threads
from scripts import handoff_inbox

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO / 'scripts' / 'handoff_inbox.py'
_SLUG = 'auth-refresh'
_REQUEST = 'billing-export-auth-refresh-20260101T000000000000000Z.md'


def _thread(tmp_path):
    """A root holding one thread and a state dir putting session S1 on it.
    """
    folder = tmp_path / 'proj' / '.handoff' / _SLUG
    (folder / '.inbox').mkdir(parents=True)
    (folder / 'HANDOFF.md').write_text('# Handoff\n')
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'S1.thread').write_text(f'{_SLUG}\n')
    return folder, state


def _env(state, **extra):
    env = {k: v for k, v in os.environ.items() if k not in {'HQ_LOOP', 'HQ_ROOT'}}
    env.update(HQ_STATE_DIR=str(state), CLAUDE_PID='4242', **extra)
    return env


def _start(tmp_path, state, event='Stop', env_extra=None, **payload):
    body = {
        'hook_event_name': event, 'session_id': 'S1',
        'cwd': str(tmp_path / 'proj'), **payload,
        }
    proc = subprocess.Popen(
        [sys.executable, str(_SCRIPT)],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_env(state, **(env_extra or {})),
        text=True)
    proc.stdin.write(json.dumps(body))
    proc.stdin.close()
    return proc


def _exit(proc, limit=8):
    """The exit code within limit seconds, else None after a kill."""
    try:
        return proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return None


def _claimed(state, limit=8):
    """Wait until a watcher holds the claim file."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if (state / '4242.inbox-watch').exists():
            return True
        time.sleep(0.05)
    return False


def _in_process(monkeypatch, state):
    """Point watch() at state with a one-second deadline."""
    monkeypatch.setenv('HQ_STATE_DIR', str(state))
    monkeypatch.delenv('HQ_LOOP', raising=False)
    monkeypatch.delenv('HQ_ROOT', raising=False)
    monkeypatch.setattr(handoff_inbox, 'WATCH_SECONDS', 1)
    monkeypatch.setattr(handoff_inbox, 'POLL_SECONDS', 0.1)


def test_unseen_files_wake_once_by_name_and_a_retired_watcher_exits(tmp_path):
    """Verify a request and a reply the session was not shown wake it with
    each named by kind, a listed file and a dot name stay unnamed, a ctime
    change on an announced file wakes nothing, and a newer claim retires
    the next watcher.

    Mutation: newness by ctime or mtime in place of name, the seen record
    left unwritten or unread, request and reply swapped, dot names let
    through, or the claim check dropped.
    Oracle: a seen record naming one file, as hq open writes it; a chmod
    standing in for Dropbox's xattr write; a claim overwritten by hand.
    """
    folder, state = _thread(tmp_path)
    inbox = folder / '.inbox'
    (inbox / 'old-request.md').write_text('ask\n')
    (state / 'S1.inbox-seen').write_text('old-request.md\n')
    (inbox / _REQUEST).write_text('ask\n')
    (inbox / f're-{_REQUEST}').write_text('answer\n')
    (inbox / f'.{_REQUEST}.tmp').write_text('half\n')

    proc = _start(tmp_path, state)
    assert _exit(proc) == 2
    line = proc.stderr.read()
    assert f'.inbox/{_REQUEST} (a request)' in line
    assert f'.inbox/re-{_REQUEST} (a reply)' in line
    assert 'old-request' not in line
    assert '.tmp' not in line
    assert f'thread {_SLUG}' in line

    os.chmod(inbox / _REQUEST, 0o600)
    (state / '4242.inbox-watch').unlink()
    second = _start(tmp_path, state)
    assert _claimed(state)
    time.sleep(handoff_inbox.POLL_SECONDS * 2)
    assert second.poll() is None
    (state / '4242.inbox-watch').write_text('1 S9\n')
    assert _exit(second, limit=handoff_inbox.POLL_SECONDS * 2) == 0
    assert second.stderr.read() == ''


def test_a_watcher_stays_silent_where_another_owns_the_wake(tmp_path):
    """Verify no wake under any hq loop, for a subagent, on a done thread,
    after the session moves to another thread, or after SessionStart on
    /clear; compaction leaves the watcher armed.

    Mutation: the HQ_LOOP, agent_id, .hq.done or record-change exit
    dropped, the loop exit narrowed to the session's own thread, or
    SessionStart retiring on every source or on none.
    Oracle: an unseen request present in each silent case, so any wake
    exits 2; a loop directory naming another thread.
    """
    folder, state = _thread(tmp_path)
    (folder / '.inbox' / _REQUEST).write_text('ask\n')

    loop_dir = tmp_path / 'loop'
    loop_dir.mkdir()
    (loop_dir / 'slug').write_text('billing-export\n')
    loop = {'HQ_LOOP': str(loop_dir)}
    assert _exit(_start(tmp_path, state, env_extra=loop)) == 0
    assert _exit(_start(tmp_path, state, agent_id='A1')) == 0
    (folder / '.hq.done').write_text('reason=finished\n')
    assert _exit(_start(tmp_path, state)) == 0
    (folder / '.hq.done').unlink()

    (state / 'S1.inbox-seen').write_text(f'{_REQUEST}\n')
    (state / '4242.inbox-watch').unlink(missing_ok=True)
    watcher = _start(tmp_path, state)
    assert _claimed(state)
    (state / 'S1.thread').write_text('billing-export\n')
    (folder / '.inbox' / f'{_REQUEST}.2').write_text('ask\n')
    assert _exit(watcher, limit=handoff_inbox.POLL_SECONDS * 2) == 0

    (state / 'S1.thread').write_text(f'{_SLUG}\n')
    (state / 'S1.inbox-seen').write_text(f'{_REQUEST}\n{_REQUEST}.2\n')
    (state / '4242.inbox-watch').unlink()
    watcher = _start(tmp_path, state)
    assert _claimed(state)
    compact = _start(tmp_path, state, event='SessionStart', source='compact')
    assert _exit(compact) == 0
    clear = _start(tmp_path, state, event='SessionStart', source='clear')
    assert _exit(clear) == 0
    (folder / '.inbox' / f'{_REQUEST}.3').write_text('ask\n')
    assert _exit(watcher, limit=handoff_inbox.POLL_SECONDS * 2) == 0

    (state / 'S1.inbox-seen').write_text(
        f'{_REQUEST}\n{_REQUEST}.2\n{_REQUEST}.3\n')
    (state / '4242.inbox-watch').unlink(missing_ok=True)
    watcher = _start(tmp_path, state)
    assert _claimed(state)
    compact = _start(tmp_path, state, event='SessionStart', source='compact')
    assert _exit(compact) == 0
    (folder / '.inbox' / f'{_REQUEST}.4').write_text('ask\n')
    assert _exit(watcher, limit=handoff_inbox.POLL_SECONDS * 2) == 2


def test_open_records_what_it_lists_and_no_record_announces_all(
        tmp_path, monkeypatch):
    """Verify inbox_lines records the names it lists for the session, a
    session with no record is woken for every file, and HQ_ROOT locates
    a thread outside the cwd's ancestors.

    Mutation: inbox_lines not writing the seen record, dot names
    recorded, a missing record read as all seen, or HQ_ROOT ignored.
    Oracle: the record's lines against the files written; a cwd with no
    .handoff/ above it.
    """
    folder, state = _thread(tmp_path)
    _in_process(monkeypatch, state)
    inbox = folder / '.inbox'
    (inbox / _REQUEST).write_text('ask\n')
    (inbox / f'.{_REQUEST}.tmp').write_text('half\n')
    assert len(threads.inbox_lines(folder, 'S1')) == 1
    assert (state / 'S1.inbox-seen').read_text() == f'{_REQUEST}\n'

    (state / 'S1.inbox-seen').unlink()
    monkeypatch.setenv('HQ_ROOT', str(tmp_path / 'proj'))
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    payload = {'session_id': 'S1', 'cwd': str(elsewhere)}
    assert handoff_inbox.watch(payload, '4242') == 2
    assert threads.read_seen('S1') == {_REQUEST}


def test_a_refiled_reply_wakes_and_an_unrecordable_name_never_loops(
        tmp_path, monkeypatch):
    """Verify a reply deleted then filed again under the same name wakes
    the session, and a name holding a line break or a byte that is not
    UTF-8 is neither recorded nor announced, so it wakes nothing.

    Mutation: the record kept unpruned on a quiet check, or seen_name
    dropping its printable test in inbox_lines or the hook.
    Oracle: a record naming a reply no longer in the inbox; names built
    from raw bytes; a normal request filed beside them.
    """
    folder, state = _thread(tmp_path)
    _in_process(monkeypatch, state)
    inbox = folder / '.inbox'
    payload = {'session_id': 'S1', 'cwd': str(tmp_path / 'proj')}
    reply = f're-{_REQUEST}'
    (state / 'S1.inbox-seen').write_text(f'{reply}\n')
    assert handoff_inbox.watch(payload, '4242') == 0
    (inbox / reply).write_text('second answer\n')
    assert handoff_inbox.watch(payload, '4242') == 2
    (inbox / reply).unlink()

    raw = os.fsencode(inbox)
    for bad in (b'x\ny.md', b'bad\xff.md'):
        with open(os.path.join(raw, bad), 'w') as handle:  # noqa: FURB103, PTH123
            handle.write('odd\n')
    assert len(threads.inbox_lines(folder, 'S1')) == 2
    assert threads.read_seen('S1') == set()
    assert handoff_inbox.watch(payload, '4242') == 0
    (inbox / _REQUEST).write_text('ask\n')
    assert handoff_inbox.watch(payload, '4242') == 2
    assert threads.read_seen('S1') == {_REQUEST}
    assert handoff_inbox.watch(payload, '4242') == 0
