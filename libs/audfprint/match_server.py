# coding=utf-8
"""
match_server.py - LOCAL ADDITION to audfprint (not upstream).

`audfprint.py match`, kept running. Each worker thread of scripts/audfprint.js
starts this once and hands it one database file at a time, so Python's
start-up and the imports (numpy above all) happen once per process
instead of once for each of the tens of thousands of database files of a
search.

Every file goes through the command line's own code: options are parsed with
audfprint.py's USAGE, the analyzer, matcher and reporter come from its setup_*
functions, the table is loaded with hash_table.HashTable() and the queries are
matched by audfprint.do_cmd('match', ...). So the lines written for a file are
the ones `audfprint.py match --dbase <file> <same options>` prints. The only
difference: each query fingerprint (.afpt) is read once per process instead of
once per database file, because the queries do not change during a search.
That holds for the first QUERY_CACHE_MAX_BYTES of them: a search of thousands
of fingerprints reads the others again for each database file, so that a
matcher stays within the memory werzatsong.js counts per thread
(matcherPeakBytes). Each one is read with numpy in one go (_read_hashes_fast),
which gives the same values as hashes_load() far sooner.

Usage:
    python match_server.py <audfprint.py match options, without --dbase>
    e.g. python match_server.py --min-count 5 --max-matches 75 \
             --search-depth 10000 --list temp/_afpts.txt

Protocol, one JSON object per line:
    stdin   {"dbase": "<.pklz path>", "out": "<file for a long output>"}
            {"done": true}      nothing more will be asked
    stdout  {"dbase": "<same>", "ok": true, "output": "<its matches>",
             "took": <seconds>}
            {"dbase": "<same>", "ok": false, "error": "<one line>",
             "output": "<the matches found before the error>"}
"output" has the lines of the matches, one JSON object each. A long output, or
one that takes a while, goes into the file "out" names instead, a piece at a
time, and "output" is then null: see _Output.
After "done" the process finishes the quick copies it is writing and ends. When
stdin ends without it, scripts/audfprint.js is gone, and the process ends at
once, in the middle of a file too.

LOCAL MODIFICATION (quick copies): a request may add
"copy": "<path>", a quick copy of the file to match against instead of
unpacking the file (see table_copy.py), or
"make": {"path": "<path>", "room": <bytes>, "wait": <true or false>}, where to
put a new one and whether to wait for the disk while writing it. The copy
is made after the reply and written beside the next request, and reported on a
line of its own: {"copied": "<.pklz path>", "size": <bytes>}, with size 0 when
none is made. A search never waits for the disk because of a copy, only the
thread that writes it does. A later search makes those that are missing, so
none is made
  - while the one before is still being written, and one that is not written
    within COPY_SECONDS_LEFT after the search is given up;
  - when the file came from the disk at less than "make"'s "pace", in bytes per
    second, if there is one: then the disk is what the search waits for, and
    writing to it would slow the reading down.
A copy that turns out not to be usable is deleted and the file unpacked as
usual, so what is found never depends on the copies.

LOCAL MODIFICATION (load speed): a request may add
"trusted": [size, "mtime_ns"], what this file was when its checksum was last
verified; if it still is that, it is read without the CRC32. A reply to a file
that loaded says what was read: "size", "mtime_ns" (a string) and "verified"
(true when the checksum was checked this time and held). Every table is
inflated into the same memory, as this process holds one at a time. Both are
explained in hash_table.py (_read_pklz).

LOCAL MODIFICATION (read ahead): a request may also add
"next": "<the .pklz this matcher is asked for after this one>". A thread reads
that file, or its quick copy when "next" names that, into memory while this
one is inflated and matched, so the next
load does not have to wait for the disk: reading and computing overlap
instead of taking turns. That matters most where a read is slow to be served
(a busy or slow drive, or a search reading at low I/O priority on Windows:
such requests are served one after the other). The bytes are the file's own,
so nothing about a table changes. Files over PREFETCH_MAX_BYTES are left to
the normal reader, which never holds a whole file: with one read ahead a
matcher holds the table, the file it is inflating and the next file, and
that has to stay within the memory werzatsong.js counts per thread
(matcherPeakBytes).

LOCAL MODIFICATION (disk priority): DISK_PRIORITY=normal in .env
makes this process read at normal I/O priority. It only matters on Windows,
when the search was started at low I/O priority (a process inherits its I/O
priority from the program that starts it). At low I/O priority requests are
served one after the other, so all matchers together get about what a single
reader gets from the drive. The CPU priority is left as it is. Without the
setting nothing changes.

Re-apply this if audfprint is ever updated from upstream.
"""
from __future__ import division, print_function

import contextlib
import gc
import io
import json
import os
import queue
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import docopt
import numpy as np

# Importing audfprint also switches stdout/stderr to UTF-8 on Windows, as the
# command line does; requests arrive as UTF-8 too.
import audfprint
import audfprint_analyze
import hash_table
import table_copy
import wzs_i18n

if sys.platform == "win32":
    sys.stdin.reconfigure(encoding="utf-8")

_read_hashes = audfprint_analyze.hashes_load
_hashes_by_file = {}
# The memory the kept query fingerprints may take in one matcher, enough for
# hundreds of songs of a few minutes.
QUERY_CACHE_MAX_BYTES = 64 << 20
_cached_bytes = 0
_HASH_RECORD_BYTES = 8  # audfprint_analyze.HASH_FMT, '<2i': time and hash


def _read_hashes_fast(hashfilename):
    """The array np.asarray() makes of hashes_load()'s list, read in one go
    instead of one (time, hash) pair at a time: the same values, of the same
    type. A file that is not a fingerprint goes to hashes_load(), which
    raises its own error for it."""
    with open(hashfilename, 'rb') as f:
        data = f.read()
    magic = audfprint_analyze.HASH_MAGIC
    if data[:len(magic)] != magic:
        return np.asarray(_read_hashes(hashfilename))
    count = (len(data) - len(magic)) // _HASH_RECORD_BYTES
    if count == 0:
        return np.asarray([])
    pairs = np.frombuffer(data, dtype='<i4', count=2 * count, offset=len(magic))
    return pairs.reshape(count, 2).astype(np.int_)


def _hashes_load_once(hashfilename):
    """hashes_load() for a query fingerprint, read from disk only the first
    time while the kept ones take less than QUERY_CACHE_MAX_BYTES. Kept as the
    array numpy makes of hashes_load()'s list anyway, so the matcher sees the
    same values without converting the list on every file."""
    global _cached_bytes
    hashes = _hashes_by_file.get(hashfilename)
    if hashes is None:
        hashes = _read_hashes_fast(hashfilename)
        if _cached_bytes + hashes.nbytes <= QUERY_CACHE_MAX_BYTES:
            _hashes_by_file[hashfilename] = hashes
            _cached_bytes += hashes.nbytes + table_copy.remember_order(hashes)
    return hashes


audfprint_analyze.hashes_load = _hashes_load_once


PREFETCH_MAX_BYTES = 96 << 20
# How much is read at a time. Several matchers read side by side, and a hard
# disk that is asked for more at once goes back and forth less between them.
READ_SIZE = 8 << 20
COPY_SECONDS_LEFT = 1.0


def _read_into(f, view):
    got = 0
    while got < len(view):
        more = f.readinto(view[got:got + READ_SIZE])
        if not more:
            raise EOFError(f.name)
        got += more


def _pace_of(path):
    """ Bytes per second <path> comes from the disk at, by its first
        READ_SIZE. They are not read twice: the system keeps them. """
    try:
        with open(path, 'rb', buffering=0) as f:
            piece = bytearray(min(os.fstat(f.fileno()).st_size, READ_SIZE))
            started = time.perf_counter()
            _read_into(f, memoryview(piece))
            return len(piece) / max(time.perf_counter() - started, 1e-6)
    except Exception:
        # The matcher reads the file itself and reports what is wrong.
        return 0


class _CopyMemory(object):
    """ The memory quick copies are read into: one in use and one being read
        ahead, kept from file to file, as new memory for each would take as
        long to get as the copy takes to read. """

    def __init__(self):
        self._free = []

    def read(self, path):
        """ The bytes of the copy at <path>, a memoryview; hand it back with
            give_back() once nothing uses it. """
        with open(path, 'rb', buffering=0) as f:
            size = os.fstat(f.fileno()).st_size
            try:
                memory = self._free.pop()
            except IndexError:
                memory = bytearray()
            if len(memory) < size:
                memory = bytearray(size + (size >> 3))
            view = memoryview(memory)[:size]
            _read_into(f, view)
        return view

    def give_back(self, view):
        if len(self._free) < 2:
            self._free.append(view.obj)


_copy_memory = _CopyMemory()


def _is_copy(path):
    return path.endswith(table_copy.SUFFIX)


class _ReadAhead(object):
    """ The next database file, read into memory by a thread. """

    def __init__(self):
        self._box = None
        self._thread = None
        # Bytes per second of the file take() gave last, None when it gave none.
        self.pace = None

    @staticmethod
    def _read(box):
        started = time.perf_counter()
        try:
            if _is_copy(box['path']):
                box['loaded'] = _copy_memory.read(box['path'])
                return
            with open(box['path'], 'rb', buffering=0) as f:
                status = os.fstat(f.fileno())
                if status.st_size > PREFETCH_MAX_BYTES:
                    return
                data = bytearray(status.st_size)
                _read_into(f, memoryview(data))
            box['loaded'] = (data, (status.st_size, status.st_mtime_ns))
            box['pace'] = status.st_size / max(
                time.perf_counter() - started, 1e-6)
        except Exception:
            # The matcher reads the file itself and reports what is wrong.
            pass

    def start(self, path):
        """ Begin reading <path>; what an earlier call began is given up. """
        self._box = {'path': path, 'loaded': None}
        self._thread = threading.Thread(target=self._read, args=(self._box,))
        self._thread.daemon = True
        self._thread.start()

    def take(self, path):
        """ (bytes, (size, mtime_ns)) of <path>, or the bytes alone of a quick
            copy, if it is the file being read ahead and it could be read;
            None otherwise. Waits for the read. """
        box, thread = self._box, self._thread
        self._box = self._thread = None
        self.pace = None
        if box is None or box['path'] != path:
            return None
        thread.join()
        self.pace = box.get('pace')
        return box['loaded']


def _open_copy(path, dbasename, data):
    """ (the quick copy at <path> as a table, its memory), or (None, None)
        when it cannot be used. data: its bytes, when they were read ahead. """
    try:
        status = os.stat(dbasename)
        if data is None:
            data = _copy_memory.read(path)
        return (table_copy.TableCopy(data, (status.st_size, status.st_mtime_ns)),
                data)
    except Exception:
        # Not whole, or of another file: gone, so the next search makes a new
        # one. Windows does not delete a file that another matcher is reading
        # ahead; it is emptied then, and the next search deletes it.
        try:
            os.remove(path)
        except OSError:
            try:
                with open(path, 'r+b') as f:
                    f.truncate(0)
            except OSError:
                pass
        return None, None


class _Output(io.TextIOBase):
    """ What matching one database file prints. Kept in memory and sent with
        the reply, as opening a file for every database file takes longer than
        matching some of them. Once it is long, or the file has been matched for
        a while, it goes into <path> piece by piece, so little of it is lost if
        this process is stopped. """
    MAX_KEPT = 256 << 10
    MAX_SECONDS = 2.0

    def __init__(self, path):
        super(_Output, self).__init__()
        self._path = path
        self._file = None
        self._parts = []
        self._size = 0
        self._since = time.monotonic()

    def writable(self):
        return True

    def write(self, text):
        self._parts.append(text)
        self._size += len(text)
        if text.endswith('\n') and (
                self._size > self.MAX_KEPT
                or time.monotonic() - self._since > self.MAX_SECONDS):
            self._spill()
        return len(text)

    def _spill(self):
        if self._file is None:
            self._file = open(self._path, 'w', encoding='utf-8')
        self._file.write(''.join(self._parts))
        self._file.flush()
        self._parts = []
        self._size = 0
        self._since = time.monotonic()

    def finish(self):
        """ The lines of the matches, or None when they are in the file. """
        if self._file is not None:
            self._spill()
            self._file.close()
            return None
        return ''.join(line + '\n' for line in ''.join(self._parts).split('\n')
                       if line.startswith('{'))


def _set_disk_priority():
    """ DISK_PRIORITY=normal: read at normal I/O priority (see the top). """
    if os.name != 'nt':
        return
    if os.environ.get('DISK_PRIORITY', '').strip().lower() != 'normal':
        return
    try:
        import ctypes
        kernel32 = ctypes.WinDLL('kernel32')
        ntdll = ctypes.WinDLL('ntdll')
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        normal = ctypes.c_ulong(2)      # IoPriorityNormal
        # 33: ProcessIoPriority
        ntdll.NtSetInformationProcess(
            ctypes.c_void_p(kernel32.GetCurrentProcess()), 33,
            ctypes.byref(normal), ctypes.sizeof(normal))
    except Exception:
        # Not worth failing a search over.
        pass


_stdout = sys.stdout    # while a file is matched, sys.stdout is an _Output
_reply_lock = threading.Lock()


def _reply(message):
    line = json.dumps(message) + "\n"
    with _reply_lock:
        _stdout.write(line)
        _stdout.flush()


class _CopyWriter(object):
    """ Writes quick copies, one at a time, beside the matching. """

    def __init__(self):
        self._thread = None
        self._deadline = None

    def finish(self):
        """ Wait for the copy being written, but not for long. """
        self._deadline = time.monotonic() + COPY_SECONDS_LEFT
        if self._thread is not None:
            self._thread.join()

    def _give_up(self):
        return self._deadline is not None and time.monotonic() > self._deadline

    def make(self, table, dbasename, identity, where):
        """ Begin the quick copy of <table>, whose memory can be used again
            as soon as this returns. """
        made = None
        if where['room'] and (self._thread is None
                              or not self._thread.is_alive()):
            try:
                made = table_copy.write_copy(table, where['path'], dbasename,
                                             identity, int(where['room']))
            except Exception:
                # Unpacking the file each time still works.
                pass
        size, write = made or (0, None)
        _reply({"copied": dbasename, "size": size})
        if write is not None:
            self._thread = threading.Thread(
                target=self._write, args=(write, bool(where.get('wait'))))
            self._thread.start()

    def _write(self, write, wait):
        try:
            write(self._give_up, wait)
        except Exception:
            # A full disk, say. There is no copy then, and the next search
            # tries again.
            pass


def _read_requests(requests):
    """ Every line of stdin, and None after {"done": true}. """
    while True:
        line = sys.stdin.readline()
        if not line:
            # See the top: nobody is left to read the answer, and a search
            # started since may be using temp/.
            os._exit(1)
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError(line[:80])
        except Exception as error:
            request = error
        else:
            if request.get('done'):
                requests.put(None)
                return
        requests.put(request)


def match_one(args, analyzer, matcher, report, dbasename, trusted=None,
              preloaded=None, copy=None, keep=None):
    """What audfprint.main() does for `match` with one database file.
       copy: its quick copy, a table to use instead of loading it.
       keep: called with the table and hash_table.last_load once the file is
       matched, before its memory is used again.
       Returns hash_table.last_load for the file."""
    # Per-file totals, as each command-line run started from zero.
    analyzer.soundfiletotaldur = 0.0
    analyzer.soundfilecount = 0
    initticks = audfprint.time_clock()
    if args['--verbose']:
        report([time.ctime() + " " + wzs_i18n.t('py_reading_table', 'Reading hash table {file}',
                                                file=dbasename)])
    # preloaded: a list holding the file's bytes if they were read ahead.
    # Taken out of it here, so that nothing keeps them once the table is
    # loaded.
    if copy is not None:
        hash_tab, loaded = copy, {}
    else:
        hash_tab = hash_table.HashTable(
            dbasename, trusted=trusted,
            preloaded=preloaded.pop() if preloaded else None)
        loaded = dict(hash_table.last_load)
    try:
        if analyzer and 'samplerate' in hash_tab.params \
                and hash_tab.params['samplerate'] != analyzer.target_sr:
            print(wzs_i18n.t('py_samplerate_overridden', 'db samplerate overridden to  {rate}',
                             rate=analyzer.target_sr))
        filename_iter = audfprint.filename_list_iterator(
                args['<file>'], args['--wavdir'], args['--wavext'], args['--list'])
        audfprint.do_cmd('match', analyzer, hash_tab, filename_iter,
                         matcher, args['--precompdir'], 'hashes', report,
                         skip_existing=args['--skip-existing'],
                         strip_prefix=args['--wavdir'])
        elapsedtime = audfprint.time_clock() - initticks
        if analyzer and analyzer.soundfiletotaldur > 0.:
            print(wzs_i18n.t('py_processed',
                             'Processed {files} files ({duration} s total dur) in {elapsed} s sec = {ratio} x RT',
                             files='%d' % analyzer.soundfilecount,
                             duration='%.1f' % analyzer.soundfiletotaldur,
                             elapsed='%.1f' % elapsedtime,
                             ratio='%.3f' % (elapsedtime / analyzer.soundfiletotaldur)))
        if keep is not None:
            keep(hash_tab, loaded)
    finally:
        # Let go of the table before the next one is loaded into its memory.
        del hash_tab
    return loaded


def main(argv):
    args = docopt.docopt(audfprint.USAGE, version=audfprint.__version__,
                         argv=['match', '--dbase', 'given-per-request'] + argv[1:])
    if args["--maxtimebits"]:
        args["--maxtimebits"] = int(args["--maxtimebits"])
    else:
        args["--maxtimebits"] = hash_table._bitsfor(int(args["--maxtime"]))
    if int(args['--ncores']) > 1:
        raise ValueError(wzs_i18n.t('py_one_core',
                                    'match_server.py runs one database file at a time; leave --ncores at 1'))
    analyzer = audfprint.setup_analyzer(args)
    matcher = audfprint.setup_matcher(args)
    report = audfprint.setup_reporter(args)
    # One table at a time here, so they can all use the same memory.
    hash_table.reuse_table_memory()
    read_ahead = _ReadAhead()
    writer = _CopyWriter()
    _set_disk_priority()
    requests = queue.Queue()
    threading.Thread(target=_read_requests, args=(requests,), daemon=True).start()

    while True:
        request = requests.get()
        if request is None:
            break
        try:
            if isinstance(request, Exception):
                raise request
            dbasename, out = request["dbase"], request["out"]
            trusted = request.get("trusted")
            following = request.get("next")
            copy_path = request.get("copy")
            make = request.get("make")
        except Exception as error:
            _reply({"dbase": None, "ok": False,
                    "error": wzs_i18n.t('py_bad_request', 'bad request: {error}', error=error)})
            continue
        started = time.perf_counter()
        # This file, if it was read ahead; then the read of the next one
        # starts, to run while this one is inflated and matched.
        copy = copy_data = None
        if copy_path:
            copy, copy_data = _open_copy(copy_path, dbasename,
                                         read_ahead.take(copy_path))
        preloaded = [read_ahead.take(dbasename)]
        if make and make.get("pace"):
            if (read_ahead.pace or _pace_of(dbasename)) < make["pace"]:
                make = dict(make, room=0)
        if following:
            read_ahead.start(following)
        output = _Output(out)

        def answer(table, loaded):
            matches = output.finish()
            _reply({"dbase": dbasename, "ok": True, "output": matches,
                    "took": round(time.perf_counter() - started, 3),
                    "verified": bool(loaded.get("verified")),
                    "size": loaded.get("size"),
                    "mtime_ns": str(loaded.get("mtime_ns"))})
            if make and table is not copy:
                identity = (loaded.get("size"), loaded.get("mtime_ns"))
                # Only of a file whose checksum held, now or when it was last
                # verified.
                held = loaded.get("verified") or (
                    trusted and (int(trusted[0]), int(trusted[1])) == identity)
                if held:
                    writer.make(table, dbasename, identity, make)
                else:
                    _reply({"copied": dbasename, "size": 0})

        try:
            with contextlib.redirect_stdout(output):
                match_one(args, analyzer, matcher, report, dbasename, trusted,
                          preloaded, copy, answer)
        except Exception as error:
            # One unreadable or oversized file costs that file, not the process.
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            del preloaded[:]
            gc.collect()
            last = traceback.format_exception_only(type(error), error)[-1].strip()
            try:
                matches = output.finish()
            except Exception:
                matches = ''
            _reply({"dbase": dbasename, "ok": False, "error": last,
                    "output": matches})
        finally:
            if copy_data is not None:
                copy = None
                _copy_memory.give_back(copy_data)
    writer.finish()


if __name__ == "__main__":
    main(sys.argv)
