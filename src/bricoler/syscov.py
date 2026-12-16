#
# Copyright (c) 2026 Hayzam Sherif <hayzam@FreeBSD.org>
#
# SPDX-License-Identifier: BSD-2-Clause
#

"""
Map kernel coverage bitmaps (sysctl -b kern.syscov.bitmap, from a kernel built
with options SYSCOV) to source lines.

  python3 -m bricoler.syscov --out DIR --dump syscov.out [--dump ...] ELF...

Each ELF is a kernel file with code and debug info from the build
directory, such as kernel.full or vmm.ko.full (the .debug files have no
code).  It is matched to the dump records by name, so kernel.full covers
/boot/kernel/kernel.  Records without an ELF are only counted.  Dumps from
several runs of the same build can be given together.

Coverage is per instrumented basic block (call site of the coverage hook);
a source line counts as covered if any block attributed to it ran.

DIR gets coverage.txt (a per-file summary), coverage.json and coverage.info,
an lcov tracefile that genhtml can turn into HTML.
"""

import argparse
import collections
import json
import os
import re
import struct
import subprocess
import sys
import tempfile

HOOK = '__sanitizer_cov_trace_pc'
SYSCOV_VERSION = 1
HDR = struct.Struct('<IIQQ1024s')
PAGE_SIZE = 4096

ET_REL, ET_EXEC, ET_DYN = 1, 2, 3
EM_X86_64, EM_AARCH64 = 62, 183
# The length of a call to the hook, whose return address is what gets recorded.
CALL_LEN = {EM_X86_64: 5, EM_AARCH64: 4}
PT_LOAD = 1
SHT_SYMTAB, SHT_RELA = 2, 4
SHF_ALLOC, SHF_EXECINSTR = 0x2, 0x4
# Section types that link_elf_obj.c places in a module's memory.
OBJ_LOADED = {1, 8, 14, 15, 0x70000001}
R_X86_64_PC32, R_X86_64_PLT32 = 2, 4


class Section:
    def __init__(self, name, sh):
        self.name = name
        (_, self.type, self.flags, self.addr, self.offset, self.size,
         self.link, self.info, self.addralign, self.entsize) = sh


class Elf:
    def __init__(self, path):
        self.path = path
        with open(path, 'rb') as f:
            d = self.data = f.read()
        if d[:4] != b'\x7fELF' or d[4] != 2 or d[5] != 1:
            raise ValueError(f'{path}: not a little-endian ELF64 file')
        (self.type, self.machine, _, _, phoff, shoff, _, _, _, phnum, _,
         shnum, shstrndx) = struct.unpack_from('<HHIQQQIHHHHHH', d, 16)
        shdrs = [struct.unpack_from('<IIQQQQIIQQ', d, shoff + 64 * i)
                 for i in range(shnum)]
        strtab = shdrs[shstrndx][4]
        self.sections = [Section(self.cstr(strtab + sh[0]), sh)
                         for sh in shdrs]
        self.loads = [struct.unpack_from('<IIQQQQQQ', d, phoff + 56 * i)
                      for i in range(phnum)]
        self.loads = [p for p in self.loads if p[0] == PT_LOAD]

    def cstr(self, off):
        return self.data[off:self.data.index(b'\0', off)].decode()

    def symbol_names(self):
        sym = next(s for s in self.sections if s.type == SHT_SYMTAB)
        strs = self.sections[sym.link].offset
        return [self.cstr(strs + struct.unpack_from('<I', self.data, o)[0])
                for o in range(sym.offset, sym.offset + sym.size, 24)]


def obj_layout(elf, start):
    """Section addresses of an amd64 module loaded at start, and the size of
    its code and data.  link_elf_obj.c and stand/common/load_elf_obj.c place
    them the same way."""
    addr = {}
    p = start
    for i, s in enumerate(elf.sections):
        if s.size == 0 or s.type not in OBJ_LOADED or \
                not s.flags & SHF_ALLOC:
            continue
        a = max(s.addralign, 1)
        p = (p + a - 1) // a * a
        addr[i] = p
        p += s.size
    return addr, p - start


def obj_sites(elf):
    """Call sites of the hook in an amd64 module, as (section, offset)."""
    names = elf.symbol_names()
    sites = []
    for r in elf.sections:
        if r.type != SHT_RELA or \
                not elf.sections[r.info].flags & SHF_EXECINSTR:
            continue
        text = elf.sections[r.info]
        for o in range(r.offset, r.offset + r.size, 24):
            off, info, _ = struct.unpack_from('<QQq', elf.data, o)
            if (info & 0xffffffff) not in (R_X86_64_PC32, R_X86_64_PLT32) \
                    or names[info >> 32] != HOOK:
                continue
            if elf.data[text.offset + off - 1] != 0xe8:
                raise ValueError(f'{elf.path}: no call at '
                                 f'{text.name}+{off - 1:#x}')
            sites.append((r.info, off - 1))
    return sites


class Image:
    """One ELF: its hook call sites, as addresses llvm-symbolizer accepts in
    self.symfile, and where they are when the file is loaded."""

    def __init__(self, path, tmpdir):
        self.elf = Elf(path)
        if self.elf.machine not in CALL_LEN:
            raise ValueError(f'{path}: unsupported machine '
                             f'{self.elf.machine}')
        self.call_len = CALL_LEN[self.elf.machine]
        if self.elf.type == ET_REL:
            self.init_obj(tmpdir)
        else:
            self.symfile = path
            self.sites = disasm_sites(path, self.call_len)

    def init_obj(self, tmpdir):
        # llvm-symbolizer can't use a relocatable object, so link a copy and
        # find each code section in it.
        elf = self.elf
        self.symfile = os.path.join(tmpdir,
                                    os.path.basename(elf.path) + '.elf')
        subprocess.run(['ld.lld', '-e', '0', '--unresolved-symbols=ignore-all',
                        '-o', self.symfile, elf.path], check=True)
        linked = collections.defaultdict(list)
        for s in Elf(self.symfile).sections:
            linked[s.name].append(s)
        self.obj_sites = []
        for i, off in obj_sites(elf):
            s = elf.sections[i]
            out = linked.get(s.name, [])
            if len(out) != 1 or out[0].size != s.size:
                raise ValueError(f'{elf.path}: {s.name} moved when relinked')
            self.obj_sites.append((i, off, out[0].addr + off))
        self.sites = [a for _, _, a in self.obj_sites]

    def sites_at(self, start, size):
        """Map each site's runtime return address to its symbolizer address,
        for the file loaded at start with the given size."""
        elf = self.elf
        if elf.type == ET_REL:
            # A module from the loader also keeps its symbols after the code
            # and data, and those differ between the .full and installed
            # files.
            addr, mapped = obj_layout(elf, start)
            ok = size >= mapped
            m = {addr[i] + off + self.call_len: a
                 for i, off, a in self.obj_sites}
        elif elf.type == ET_DYN:
            v = min(p[3] for p in elf.loads) & ~(PAGE_SIZE - 1)
            end = max(p[3] + p[6] for p in elf.loads)
            ok = size == ((end + PAGE_SIZE - 1) & ~(PAGE_SIZE - 1)) - v
            m = {start + a - v + self.call_len: a for a in self.sites}
        else:
            # The kernel runs where it was linked.
            ok = True
            m = {a + self.call_len: a for a in self.sites}
        if not ok:
            raise ValueError(f'{elf.path} is not the file loaded with size '
                     f'{size:#x}')
        return m


def disasm_sites(path, call_len):
    call_re = re.compile(r'^\s*([0-9a-f]+):\s+(?:callq?|bl)\s+0x[0-9a-f]+ <'
                         + HOOK + r'(?:@plt)?>$')
    with subprocess.Popen(['llvm-objdump', '-d', '--no-show-raw-insn', path],
                          stdout=subprocess.PIPE, text=True) as p:
        sites = [int(m.group(1), 16) for m in map(call_re.match, p.stdout)
                 if m]
    if p.returncode != 0:
        raise ValueError(f'llvm-objdump failed on {path}')
    return sites


def read_dump(path):
    """Yield (file path, start, end, set of runtime return addresses)."""
    with open(path, 'rb') as f:
        d = f.read()
    p = 0
    while p < len(d):
        version, bpb, start, end, name = HDR.unpack_from(d, p)
        if version != SYSCOV_VERSION:
            raise ValueError(f'{path}: record at {p:#x} has version {version}')
        p += HDR.size
        nbits = (end - start + bpb - 1) // bpb
        nbytes = (nbits + 63) // 64 * 8
        pcs = set()
        for w, (word,) in enumerate(struct.iter_unpack('<Q',
                                                       d[p:p + nbytes])):
            while word:
                b = (word & -word).bit_length() - 1
                pcs.add(start + (w * 64 + b) * bpb)
                word &= word - 1
        p += nbytes
        yield name.split(b'\0', 1)[0].decode(), start, end, pcs


def elf_key(path):
    base = os.path.basename(path)
    return base[:-len('.full')] if base.endswith('.full') else base


def symbolize(symfile, addrs):
    """(source path, function, line) for each address, innermost frame."""
    if not addrs:
        return []
    proc = subprocess.run(['llvm-symbolizer', '--obj=' + symfile],
                          input=''.join(f'{a:#x}\n' for a in addrs),
                          capture_output=True, text=True, check=True)
    blocks = proc.stdout.strip('\n').split('\n\n')
    assert len(blocks) == len(addrs), (len(blocks), len(addrs))
    where = []
    for b in blocks:
        lines = b.split('\n')
        f = lines[1].rsplit(':', 2) if len(lines) > 1 else ['??', '0', '0']
        src = os.path.normpath(f[0]) if f[0] != '??' else f[0]
        where.append((src, lines[0], int(f[1]) if f[1].isdigit() else 0))
    return where


def short(path):
    i = path.find('/sys/')
    return path[i + 1:] if i >= 0 else os.path.basename(path)


def report(dumps, elfs, out):
    """
    Write coverage.txt, coverage.json and an lcov tracefile, coverage.info,
    for the given dumps and ELF files to the directory out.  Return the text
    report.
    """
    with tempfile.TemporaryDirectory(prefix='syscov.') as tmpdir:
        return _report(dumps, elfs, out, tmpdir)


def _report(dumps, elfs, out, tmpdir):
    images = {}
    for path in elfs:
        images[elf_key(path)] = Image(path, tmpdir)

    covered = collections.defaultdict(set)
    records = []
    for dump in dumps:
        for path, start, end, pcs in read_dump(dump):
            img = images.get(os.path.basename(path))
            rec = {'dump': dump, 'file': path, 'start': start,
                   'size': end - start, 'recorded': len(pcs)}
            if img is not None:
                m = img.sites_at(start, end - start)
                hit = {m[pc] for pc in pcs if pc in m}
                rec['elf'] = img.elf.path
                rec['matched'] = len(hit)
                rec['unmatched'] = len(pcs) - len(hit)
                covered[img.elf.path] |= hit
            records.append(rec)

    files = collections.defaultdict(
        lambda: {'sites': 0, 'hit': 0, 'lines': set(), 'lines_hit': set(),
                 'funcs': set(), 'funcs_hit': set()})
    nsites = nhit = 0
    for img in images.values():
        where = symbolize(img.symfile, img.sites)
        for c, (src, func, line) in zip(img.sites, where):
            e = files[src]
            e['sites'] += 1
            e['lines'].add(line)
            e['funcs'].add(func)
            if c in covered[img.elf.path]:
                e['hit'] += 1
                e['lines_hit'].add(line)
                e['funcs_hit'].add(func)
        nsites += len(img.sites)
        nhit += len(covered[img.elf.path])

    os.makedirs(out, exist_ok=True)
    summary = {'records': records, 'sites': nsites, 'sites_hit': nhit,
               'files': {}}
    for src in sorted(files):
        e = files[src]
        summary['files'][src] = {
            'sites': e['sites'], 'sites_hit': e['hit'],
            'lines': len(e['lines']), 'lines_hit': len(e['lines_hit']),
            'functions': len(e['funcs']),
            'functions_hit': len(e['funcs_hit']),
            'functions_never_run': sorted(e['funcs'] - e['funcs_hit']),
        }
    with open(os.path.join(out, 'coverage.json'), 'w') as o:
        json.dump(summary, o, indent=1, sort_keys=True)

    with open(os.path.join(out, 'coverage.info'), 'w') as o:
        for src in sorted(files):
            e = files[src]
            lines = sorted(e['lines'] - {0})
            if src == '??' or not lines:
                continue
            print(f'TN:\nSF:{src}', file=o)
            for n in lines:
                print(f"DA:{n},{int(n in e['lines_hit'])}", file=o)
            print(f"LF:{len(lines)}\n"
                  f"LH:{len(e['lines_hit'] - {0})}\nend_of_record", file=o)

    def pct(a, b):
        return f'{100 * a / b:5.1f}%' if b else '    -'

    with open(os.path.join(out, 'coverage.txt'), 'w') as o:
        for r in records:
            if 'elf' in r:
                print(f"{r['dump']}: {r['file']}: {r['recorded']} recorded, "
                      f"{r['matched']} matched, {r['unmatched']} unmatched",
                      file=o)
            else:
                print(f"{r['dump']}: {r['file']}: {r['recorded']} recorded, "
                      f"no ELF given", file=o)
        print(f'total: {nhit}/{nsites} blocks '
              f'({pct(nhit, nsites).strip()})\n', file=o)
        print(f"{'file':52} {'blocks':>15} {'lines':>15} {'functions':>13}",
              file=o)
        for src in sorted(files, key=short):
            e = files[src]
            h, s = e['hit'], e['sites']
            lh, ln = len(e['lines_hit']), len(e['lines'])
            fh, fn = len(e['funcs_hit']), len(e['funcs'])
            print(f'{short(src):52} {h:5}/{s:<5} {pct(h, s)} {lh:5}/{ln:<5} '
                  f'{pct(lh, ln)} {fh:4}/{fn:<4}', file=o)
    with open(os.path.join(out, 'coverage.txt')) as o:
        return o.read()


def main(argv=None):
    ap = argparse.ArgumentParser(prog='python3 -m bricoler.syscov')
    ap.add_argument('--out', required=True)
    ap.add_argument('--dump', required=True, action='append')
    ap.add_argument('elfs', nargs='+')
    args = ap.parse_args(argv)
    try:
        sys.stdout.write(report(args.dump, args.elfs, args.out))
    except ValueError as e:
        sys.exit(f"syscov: {e}")


if __name__ == '__main__':
    main()
