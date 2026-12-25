# coding=utf-8
"""
table_copy.py - LOCAL ADDITION to audfprint (not upstream).

Quick copies of database files, so a search does not unpack them every time.

A .pklz is a gzipped pickle of a table with 100 slots for each of 2^20 hashes,
about 400 MB of mostly empty slots. Unpacking it is nearly all the time a
search spends on a file, although a song only needs the slots of its own
hashes. A quick copy (cache/tables/<name>.wzt) holds the used slots alone, one
hash after the other, and how many each hash has. It is about as large as the
.pklz, is read as it is, and gives the same matches in about a tenth of the
time.

A copy is made from a table that was loaded and checked as always, and it is
only ever used for the very file it was made from: the .pklz's size and
modification time are part of its name (see utils/tableCopies.js, which decides
which files get one and how much room they may take). It holds plain numbers and
names, never a pickle, so reading one cannot run anything. Deleting copies is
always safe: the .pklz is then unpacked again.

What a copy holds, after MAGIC and the length of the header (8 bytes):
    header      JSON: "source", "size" and "mtime_ns" of the .pklz, the
                table's settings, and "parts": {name: [offset, count]}
    counts      uint8, 2^hashbits: how many entries each hash has
    entries     uint32: a hash's entries in ascending order, each once, as
                HashTable.get_hits() gives them
    hashesperid uint32, one per track
    name_ends   uint32, one per track: where its name ends in "names"
    nameless    uint8, one per track: 1 for a track that was removed
    names       UTF-8, one name after the other

Usage:
    size, write = write_copy(table, path, source, identity, room)
    write(lambda: False)
    table = TableCopy(path, identity)      # stands in for a HashTable in match
"""
from __future__ import division, print_function

import json
import os
import sys
import zlib

import numpy as np

MAGIC = b'WZSTABLE0001'
SUFFIX = '.wzt'
_ALIGN = 64
_ROWS_AT_ONCE = 2048
_PAGE = 4096
_WRITE_SIZE = 4 << 20
# How much of a copy that waits for the disk is written before it does.
_UNWRITTEN_SIZE = 16 << 20
# Counted little-endian, as the machines WerZatSong runs on do.
_PARTS = {'counts': np.uint8, 'entries': np.uint32, 'hashesperid': np.uint32,
          'name_ends': np.uint32, 'nameless': np.uint8, 'names': np.uint8}


def _used_slots(table):
    """ (counts, entries) of <table>, or None when it is not laid out the way
        a copy can hold. """
    rows = 1 << table.hashbits
    depth = int(table.depth)
    slots = table.table
    if (sys.byteorder != 'little' or slots.dtype != np.uint32
            or slots.shape != (rows, depth) or not slots.flags.c_contiguous
            or len(table.counts) != rows or rows % _ROWS_AT_ONCE
            or depth > 255):
        return None
    used = np.clip(table.counts, 0, depth).astype(np.int64)
    ends = np.cumsum(used)
    total = int(ends[-1])
    if total >= 1 << 32:
        return None
    starts = np.zeros(rows + 1, np.int64)
    starts[1:] = ends
    entries = np.empty(total, np.uint32)
    flat = slots.reshape(-1)
    counter = np.arange(_ROWS_AT_ONCE * depth, dtype=np.int64)
    untidy = False
    for row in range(0, rows, _ROWS_AT_ONCE):
        begin, end = int(starts[row]), int(starts[row + _ROWS_AT_ONCE])
        if begin == end:
            continue
        lengths = used[row:row + _ROWS_AT_ONCE]
        first = starts[row:row + _ROWS_AT_ONCE] - begin
        slot = np.repeat(np.arange(row, row + _ROWS_AT_ONCE) * depth - first,
                         lengths)
        slot += counter[:end - begin]
        block = entries[begin:end]
        np.take(flat, slot, out=block, mode='clip')
        # Tracks are added one after the other, so a hash's entries are in
        # ascending order already unless it had more than fit. Only those
        # that are not are sorted.
        ascending = block[1:] > block[:-1]
        borders = first[1:] - 1
        ascending[borders[(borders >= 0) & (borders < len(ascending))]] = True
        wrong = np.flatnonzero(~ascending)
        if len(wrong):
            number = np.repeat(np.arange(_ROWS_AT_ONCE, dtype=np.int64),
                               lengths)
            sort = np.zeros(_ROWS_AT_ONCE, bool)
            sort[number[wrong]] = True
            chosen = sort[number]
            keys = number[chosen] << 32
            keys |= block[chosen]
            keys.sort()
            block[chosen] = keys.astype(np.uint32)
            untidy = untidy or bool((keys[1:] == keys[:-1]).any())
    if untidy or (total and not entries.all()):
        # The same entry twice, or an empty slot among the used ones: get_hits()
        # gives the first once and leaves out the second.
        number = np.repeat(np.arange(rows, dtype=np.int64), used)
        keep = entries != 0
        keep[1:] &= (entries[1:] != entries[:-1]) | (number[1:] != number[:-1])
        entries = entries[keep]
        used = np.bincount(number[keep], minlength=rows)
    return used.astype(np.uint8), entries


def write_copy(table, path, source, identity, room):
    """ Write the quick copy of HashTable <table>, loaded from <source> when
        that had <identity> (size, mtime_ns), to <path>.
        room: the most bytes it may take.
        Returns (its size, a function that writes it), so that a caller can do
        that beside other work: everything it needs has been taken out of the
        table by then. The function is given one that says whether to give up,
        and asks it every few MB, and whether to wait for the disk (see
        utils/tableCopies.js). None when the table cannot have a copy.
    """
    names = table.names
    if not isinstance(names, list) or len(names) != len(table.hashesperid) \
            or not all(name is None or isinstance(name, str) for name in names):
        return None
    slots = _used_slots(table)
    if slots is None:
        return None
    encoded = [b'' if name is None else name.encode('utf-8', 'surrogatepass')
               for name in names]
    ends = np.cumsum([len(name) for name in encoded], dtype=np.int64)
    if len(ends) and ends[-1] >= 1 << 32:
        return None
    data = {
        'counts': slots[0], 'entries': slots[1],
        'hashesperid': np.array(table.hashesperid, np.uint32),
        'name_ends': ends.astype(np.uint32),
        'nameless': np.array([name is None for name in names], np.uint8),
        'names': np.frombuffer(b''.join(encoded), np.uint8)
    }
    rate = table.params.get('samplerate')
    header = {
        'source': source, 'size': int(identity[0]),
        'mtime_ns': str(identity[1]), 'hashbits': int(table.hashbits),
        'depth': int(table.depth), 'maxtimebits': int(table.maxtimebits),
        'samplerate': None if rate is None else float(rate),
        'crc32': '%10d' % _checksum(data), 'parts': {}
    }
    # The offsets are part of the header, so its length has to be settled
    # first: they are written with leading spaces, always as long.
    blank = {name: ['%16d' % 0, '%16d' % len(part)]
             for name, part in data.items()}
    header['parts'] = blank
    at = len(MAGIC) + 8 + len(json.dumps(header).encode('utf-8'))
    for name, part in data.items():
        at += -at % _ALIGN
        blank[name][0] = '%16d' % at
        at += part.nbytes
    if at > room:
        return None
    head = json.dumps(header).encode('utf-8')

    def write(give_up, wait=False):
        partial = '%s.%d.partial' % (path, os.getpid())
        try:
            with open(partial, 'wb', buffering=0) as out:
                _write_all(out, MAGIC + len(head).to_bytes(8, 'little') + head,
                           give_up, wait)
                for name, part in data.items():
                    offset = int(blank[name][0])
                    _write_all(out, bytes(offset - out.tell()), give_up,
                               wait)
                    _write_all(out, part, give_up, wait)
                if wait:
                    os.fsync(out.fileno())
            os.replace(partial, path)
        except Exception:
            try:
                os.remove(partial)
            except OSError:
                pass
            raise

    return at, write


def _checksum(parts):
    """ Over the small parts; see TableCopy._check_whole() for the others. """
    crc = 0
    for name in ('hashesperid', 'name_ends', 'nameless', 'names'):
        crc = zlib.crc32(parts[name], crc)
    return crc


def _write_all(out, data, give_up, wait):
    view = memoryview(data).cast('B') if len(data) else b''
    while len(view):
        if give_up():
            raise InterruptedError(out.name)
        before = out.tell()
        view = view[out.write(view[:_WRITE_SIZE]):]
        if wait and before // _UNWRITTEN_SIZE != out.tell() // _UNWRITTEN_SIZE:
            os.fsync(out.fileno())


class _Names(object):
    """ The names of a copy's tracks, each read when it is asked for. """

    def __init__(self, ends, nameless, text):
        self._ends, self._nameless, self._text = ends, nameless, text

    def __len__(self):
        return len(self._ends)

    def __getitem__(self, id_):
        if self._nameless[id_]:
            return None
        id_ = range(len(self._ends))[id_]
        begin = int(self._ends[id_ - 1]) if id_ else 0
        return bytes(self._text[begin:int(self._ends[id_])]).decode(
            'utf-8', 'surrogatepass')


class TableCopy(object):
    """ A quick copy, with what matching reads of a HashTable. """

    def __init__(self, data, identity):
        """ data: the copy's bytes (anything with the buffer protocol).
            identity: (size, mtime_ns) of the .pklz it has to be of.
            Raises ValueError when it is not one of that file. """
        view = memoryview(data)
        begin = len(MAGIC) + 8
        if bytes(view[:len(MAGIC)]) != MAGIC:
            raise ValueError('not a quick copy')
        length = int.from_bytes(view[len(MAGIC):begin], 'little')
        if length > len(view) - begin:
            raise ValueError('quick copy cut short')
        header = json.loads(bytes(view[begin:begin + length]).decode('utf-8'))
        if (header['size'], int(header['mtime_ns'])) != tuple(identity):
            raise ValueError('quick copy of another file')
        self.hashbits = int(header['hashbits'])
        self.depth = int(header['depth'])
        self.maxtimebits = int(header['maxtimebits'])
        self.params = {}
        if header['samplerate'] is not None:
            self.params['samplerate'] = header['samplerate']
        parts = {}
        for name, kind in _PARTS.items():
            offset, count = (int(number) for number in header['parts'][name])
            if offset < 0 or count < 0 \
                    or offset + count * kind().nbytes > len(view):
                raise ValueError('quick copy cut short')
            parts[name] = np.frombuffer(view, kind, count, offset)
        self._entries = parts['entries']
        # Where each hash's entries begin, and at the end how many there are.
        self._starts = np.zeros(len(parts['counts']) + 1, np.uint32)
        np.cumsum(parts['counts'], dtype=np.uint32, out=self._starts[1:])
        self.hashesperid = parts['hashesperid']
        self.names = _Names(parts['name_ends'], parts['nameless'],
                            parts['names'])
        if (len(self._starts) != (1 << self.hashbits) + 1
                or self._starts[-1] != len(self._entries)
                or not len(self.names) == len(self.hashesperid)
                == len(parts['nameless'])):
            raise ValueError('quick copy does not add up')
        self._check_whole(parts, int(header['crc32']))

    @staticmethod
    def _check_whole(parts, crc32):
        """ Raises ValueError when a part of the copy never reached the disk.
            Windows keeps what is written in memory for a while, and after a
            power cut a file can have its name and its length but zeros where
            the rest should be. Not every copy waits for the disk, so that is
            looked for here: no entry is ever 0, so one from each 4 KB the disk
            is written in is enough to see it. Counts that are missing no
            longer add up to the number of entries, and the rest has a
            checksum. """
        entries = parts['entries']
        if not (entries[::_PAGE // 4].all() and entries[-1:].all()
                and _checksum(parts) == crc32):
            raise ValueError('quick copy incomplete')

    def _entries_of(self, hashes):
        """ (how many entries each query hash has, the entries, one hash after
            the other). """
        begin = self._starts[hashes].astype(np.int64)
        counts = self._starts[hashes + 1].astype(np.int64)
        counts -= begin
        ends = np.cumsum(counts)
        begin -= ends - counts
        at = np.repeat(begin, counts)
        at += np.arange(len(at), dtype=np.int64)
        return counts, self._entries[at]

    def _query(self, hashes):
        """ The times and hashes of a query as get_hits() reads them. """
        hashes = np.asarray(hashes)
        if hashes.ndim != 2 or hashes.shape[0] == 0:
            return None, None
        return (hashes[:, 0].astype(np.int64),
                hashes[:, 1].astype(np.int64) & ((1 << self.hashbits) - 1))

    def get_hits(self, hashes):
        """ HashTable.get_hits(): the same rows in the same order. """
        q_times, q_hashes = self._query(hashes)
        if q_times is None:
            return np.zeros((0, 4), np.int32)
        counts, entries = self._entries_of(q_hashes)
        entries = entries.astype(np.int64)
        hits = np.empty((len(entries), 4), np.int32)
        q_times = np.repeat(q_times, counts)
        hits[:, 0] = (entries >> self.maxtimebits) - 1
        hits[:, 1] = (entries & ((1 << self.maxtimebits) - 1)) - q_times
        hits[:, 2] = np.repeat(q_hashes, counts)
        hits[:, 3] = q_times
        return hits

    def get_id_skews(self, hashes):
        """ HashTable.get_id_skews(), in the order of the hashes instead of
            the query's: the counting takes them in any order, and looked up
            in this one they lie one after the other in memory. """
        q_times, q_hashes = self._query(hashes)
        if q_times is None:
            return np.zeros(0, np.int64), np.zeros(0, np.int64)
        order = _orders.get(id(hashes))
        if order is None:
            order = np.argsort(q_hashes, kind='stable')
        q_times, q_hashes = q_times[order], q_hashes[order]
        counts, entries = self._entries_of(q_hashes)
        skews = (entries & np.uint32((1 << self.maxtimebits) - 1)).astype(np.int64)
        skews -= np.repeat(q_times, counts)
        entries >>= np.uint32(self.maxtimebits)
        ids = entries.astype(np.int64)
        ids -= 1
        return ids, skews


_orders = {}


def remember_order(hashes, hashbits=20):
    """ Work out the order get_id_skews() looks a query up in once, for an
        array the caller keeps for as long as this process runs. Returns the
        bytes it takes. """
    if hashes.ndim != 2 or not len(hashes):
        return 0
    order = np.argsort(hashes[:, 1].astype(np.int64) & ((1 << hashbits) - 1),
                       kind='stable')
    _orders[id(hashes)] = order
    return order.nbytes
