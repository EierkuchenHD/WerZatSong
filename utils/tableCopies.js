/*
 * Quick copies of the database files (libs/audfprint/table_copy.py): what a
 * search needs of a .pklz, ready to be read, so that the file does not have to
 * be unpacked every time. They are kept in cache/tables from one search to the
 * next, and deleting them is always safe.
 *
 * A copy is only good for the very file it was made from, so its name says
 * which: a hash of the path, then the size and the time of the last change. A
 * file that changes gets another name, and its old copy is deleted.
 *
 * It is also only used while the check of the .pklz itself still stands. The
 * times of those checks are in cache/pklz-verified.json (see
 * scripts/audfprint.js): about once a month a file is due, is then unpacked and
 * checked again, and gets a new copy. VERIFY_CHECKSUMS=always asks for that on
 * every search, so it leaves no use for copies.
 *
 * QUICK_COPIES_GB in .env is the most room they may take; more is deleted. None
 * is made that would leave the drive with less than KEPT_FREE_BYTES.
 * QUICK_COPIES_FOLDER puts them somewhere else, on a faster drive than the
 * database's.
 *
 * On the drive the database is on, a copy is only made while that drive has time
 * for it: when it is slow, and the files are not in memory yet, a search spends
 * its time reading, and a copy written meanwhile would make it take longer. The
 * next search, which finds the files in memory, makes them.
 *
 * What is written stays in memory for a while before it is on the disk. Once too
 * much of it waits there (1 GB on a computer with 32 GB of memory), Windows makes
 * everything that is written to the drive wait for seconds, the search's own
 * files too. So the first copies of a search, up to WAITING_BYTES, are left to
 * the system, and the others wait for the disk while they are written.
 */

const crypto = require('node:crypto')
const { closeSync, existsSync, mkdirSync, openSync, readFileSync, readSync, readdirSync, statSync, statfsSync, unlinkSync } = require('node:fs')
const { totalmem } = require('node:os')
const { dirname, join, resolve } = require('node:path')
const consts = require('./consts')

// The folder of QUICK_COPIES_FOLDER gets a "tables" folder too, so nothing else
// that is in it is ever taken for a copy.
const COPIES_SETTING = consts.envSetting('QUICK_COPIES_FOLDER')
const COPIES_FOLDER = join(COPIES_SETTING ? consts.folderPath(COPIES_SETTING) : consts.CACHE_FOLDER, 'tables')
const COPY_SUFFIX = '.wzt'
const COPY_MAGIC = 'WZSTABLE0001'
const GIGABYTE = 2 ** 30
const QUICK_COPIES_GB = { fallback: 10, min: 0, max: 100000 }
const KEPT_FREE_BYTES = 20 * GIGABYTE
// What a drive reads per second at least, all matchers together, for copies to
// be written to it at the same time: hard disks are well below, SSDs above.
const BUSY_DRIVE_BYTES = 200 * 2 ** 20
const WAITING_BYTES = totalmem() / 64

const VERIFIED_FILE = join(consts.CACHE_FOLDER, 'pklz-verified.json')
const VERIFIED_VERSION = 1
const CHECKSUM_REVERIFY_DAYS = 30

const verifyAlways = () => String(process.env.VERIFY_CHECKSUMS || '').trim().toLowerCase() === 'always'

// { path: [size, mtime_ns, verified at (ms)] }. Unreadable or from another
// version: start empty, every file is verified again.
function readVerified(){
    if(verifyAlways())
        return {}
    try {
        const stored = JSON.parse(readFileSync(VERIFIED_FILE, 'utf-8'))
        if(stored.version === VERIFIED_VERSION && stored.files && typeof stored.files === 'object')
            return stored.files
    }
    catch { /* none yet */ }
    return {}
}

// How long a verification of this file stands: CHECKSUM_REVERIFY_DAYS, give or
// take half, the same for a file every time (from its path).
function reverifyAfterMs(path){
    let hash = 0
    for(let i = 0; i < path.length; i++)
        hash = (hash * 31 + path.charCodeAt(i)) >>> 0
    return CHECKSUM_REVERIFY_DAYS * (0.5 + (hash % 1000) / 1000) * 24 * 60 * 60 * 1000
}

// What the file was when its checksum was last verified, as [size, mtime_ns],
// while that verification stands; otherwise null.
function trustedAs(verified, path, now = Date.now()){
    const entry = verified[path]
    return Array.isArray(entry) && entry.length === 3 && now - entry[2] >= 0 && now - entry[2] < reverifyAfterMs(path)
        ? [entry[0], entry[1]]
        : null
}

// Windows and macOS find a file whatever the case of its path.
function copyPrefix(path){
    const full = resolve(path)
    return crypto.createHash('sha1').update(process.platform === 'linux' ? full : full.toLowerCase()).digest('hex').slice(0, 20)
}

// The name of the copy a file would have now, or null when it cannot be read.
function copyName(path){
    try {
        const { size, mtimeNs } = statSync(path, { bigint: true })
        return `${copyPrefix(path)}-${size}-${mtimeNs}${COPY_SUFFIX}`
    }
    catch { return null }
}

function remove(name){
    try {
        unlinkSync(join(COPIES_FOLDER, name))
        return true
    }
    catch { return false }
}

// name -> bytes of every copy there is. What an earlier search was still
// writing when it was stopped is deleted, and so is an empty copy, which a
// matcher could not use (see _open_copy in libs/audfprint/match_server.py).
function listCopies({ clean = false } = {}){
    const copies = new Map()
    let names
    try { names = readdirSync(COPIES_FOLDER) }
    catch { return copies }
    for(const name of names){
        if(name.endsWith('.partial')){
            if(clean)
                remove(name)
            continue
        }
        if(!name.endsWith(COPY_SUFFIX))
            continue
        try {
            const { size } = statSync(join(COPIES_FOLDER, name))
            if(size > 0)
                copies.set(name, size)
            else if(clean)
                remove(name)
        }
        catch { /* deleted just now */ }
    }
    return copies
}

// The most bytes the copies may take (see the top), 0 for none.
function copiesLimit(setting = process.env.QUICK_COPIES_GB){
    const text = String(setting ?? '').trim()
    const number = Number(text.replace(',', '.'))
    const { fallback, min, max } = QUICK_COPIES_GB
    return (text !== '' && number >= min && number <= max ? number : fallback) * GIGABYTE
}

// Whether the .pklz a copy was made from is gone or has changed. When its
// folder is not there either, the drive may just not be connected: 'away'.
function isOrphan(name){
    let fd
    try {
        fd = openSync(join(COPIES_FOLDER, name), 'r')
        const start = Buffer.alloc(COPY_MAGIC.length + 8)
        if(readSync(fd, start, 0, start.length, 0) < start.length || start.toString('latin1', 0, COPY_MAGIC.length) !== COPY_MAGIC)
            return true
        const header = Buffer.alloc(Math.min(Number(start.readBigUInt64LE(COPY_MAGIC.length)), 1 << 20))
        readSync(fd, header, 0, header.length, start.length)
        const { source } = JSON.parse(header.toString('utf-8'))
        return existsSync(dirname(source)) ? copyName(source) !== name : 'away'
    }
    catch { return true }
    finally {
        if(fd !== undefined)
            closeSync(fd)
    }
}

// A copy takes about as much as its file; a small file more, as every copy
// has the 1 MB that say how many entries each hash has. Twice that is set aside
// until its size is known.
const sizeSetAside = name => 2 * Number(name.split('-')[1]) + 8 * 2 ** 20

function driveOf(path){
    try { return statSync(path).dev }
    catch { return null }
}

/*
 * The copies for one search. paths: its database files. verified: see
 * readVerified(). readers: how many are read at the same time. Returns
 *   ready: Map(path -> its copy) of the files that are matched with one;
 *   place(path): where to put a new copy, or null for none: { path, room, wait }
 *     (wait: whether to wait for the disk while it is written, see the top) and,
 *     when it is on the file's own drive, the least pace, in bytes per second,
 *     the file has to have been read at (see the top);
 *   made(path, bytes): how large it gets (0: none is made);
 *   finished(): { count, bytes } of the new copies that are there, once the
 *     matchers have ended. One that was given up is not.
 */
function planCopies(paths, verified, readers = 1){
    const plan = { ready: new Map(), place: () => null, made: () => {}, finished: () => ({ count: 0, bytes: 0 }) }
    if(verifyAlways())
        return plan
    const limit = copiesLimit()
    const copies = listCopies({ clean: true })
    let used = 0
    for(const bytes of copies.values())
        used += bytes
    const drop = name => {
        if(remove(name))
            used -= copies.get(name)
        copies.delete(name)
    }
    const names = new Map()
    const current = new Set()
    const now = Date.now()
    for(const path of limit > 0 ? paths : []){
        const name = copyName(path)
        if(name === null)
            continue
        names.set(path, name)
        current.add(name)
        if(copies.has(name) && trustedAs(verified, path, now))
            plan.ready.set(path, join(COPIES_FOLDER, name))
    }
    // Older copies of the same files.
    const prefixes = new Set([...current].map(name => name.split('-')[0]))
    for(const name of [...copies.keys()])
        if(!current.has(name) && prefixes.has(name.split('-')[0]))
            drop(name)
    const missing = paths.length - plan.ready.size
    // Room is only looked for when some is needed. The copies of files that are
    // away stay while there is enough of it.
    if(missing > 0 || used > limit){
        const away = []
        for(const name of [...copies.keys()].filter(name => !current.has(name))){
            const orphan = isOrphan(name)
            if(orphan === 'away')
                away.push(name)
            else if(orphan)
                drop(name)
        }
        const wanted = [...names].filter(([path]) => !plan.ready.has(path)).reduce((sum, [, name]) => sum + sizeSetAside(name), 0)
        for(const name of away)
            if(limit - used < wanted)
                drop(name)
    }
    if(used > limit){
        // Those of other files first.
        for(const name of [...copies.keys()].sort((a, b) => current.has(a) - current.has(b))){
            if(used <= limit)
                break
            drop(name)
        }
        for(const [path, copy] of [...plan.ready])
            if(!copies.has(names.get(path)))
                plan.ready.delete(path)
    }
    if(missing === 0 || limit === 0)
        return plan
    let room = 0
    try {
        mkdirSync(COPIES_FOLDER, { recursive: true })
        const { bavail, bsize } = statfsSync(COPIES_FOLDER)
        room = Math.min(limit - used, Number(bavail) * Number(bsize) - KEPT_FREE_BYTES)
    }
    catch { return plan }
    const reserved = new Map()
    const made = new Map()
    const drive = driveOf(COPIES_FOLDER)
    let waiting = 0
    plan.place = path => {
        const name = names.get(path)
        if(!name || reserved.has(path))
            return null
        const set = sizeSetAside(name)
        const replaced = copies.get(name) || 0
        if(set > room + replaced)
            return null
        room -= set - replaced
        reserved.set(path, set)
        // About what the copy takes: as much as its file.
        const size = Number(name.split('-')[1])
        const wait = waiting + size > WAITING_BYTES
        if(!wait)
            waiting += size
        return { path: join(COPIES_FOLDER, name), room: set, wait, ...(driveOf(path) === drive ? { pace: BUSY_DRIVE_BYTES / readers } : {}) }
    }
    plan.made = (path, bytes) => {
        if(!reserved.has(path))
            return
        room += reserved.get(path) - bytes
        reserved.delete(path)
        if(bytes > 0)
            made.set(names.get(path), bytes)
    }
    plan.finished = () => {
        const there = listCopies()
        const sizes = [...made].filter(([name, bytes]) => there.get(name) === bytes).map(([, bytes]) => bytes)
        return { count: sizes.length, bytes: sizes.reduce((sum, bytes) => sum + bytes, 0) }
    }
    return plan
}

// Whether every one of these database files is matched with a quick copy,
// which takes a small part of the memory of a whole table.
function allReady(paths){
    if(verifyAlways() || copiesLimit() === 0)
        return false
    const verified = readVerified()
    const copies = listCopies()
    const now = Date.now()
    return copies.size > 0 && paths.every(path => trustedAs(verified, path, now) && copies.has(copyName(path)))
}

module.exports = { COPIES_FOLDER, QUICK_COPIES_GB, VERIFIED_FILE, VERIFIED_VERSION, allReady, copiesLimit, planCopies, readVerified, trustedAs, verifyAlways }
