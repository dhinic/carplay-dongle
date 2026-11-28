#!/usr/bin/env python3
"""
Hardware-in-the-loop MIPS32r2 emulator & Kia Sportage NQ5 CarPlay stream simulator.

Unpacks dist/kia_splash_ax1800m.tar into a virtual dongle filesystem and executes the
ACTUAL MIPS32 machine code of:
  1. libSdCommon.so :: check_md5 & ScreenRecordPrivate::run_encode_parttime()
  2. libSdUtils.so  :: get_sps_pps_size() (including its embedded h264bitstream parser)
  3. sdDongle       :: h264_convert_AnnexBHeader2AVCC() (CarPlay AirPlay port 6030 header)

Then wraps the exact `avcC` + IDR packets emitted by the MIPS binaries into an MP4/AVCC
stream, decodes them through ffmpeg's H.264 decoder, and renders a cabin preview on the
Kia Sportage NQ5 1920x720 panoramic display.
"""

import ctypes
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
TAR_PATH = ROOT / "dist" / "kia_splash_ax1800m.tar"

DT_NULL = 0
DT_PLTGOT = 3
DT_STRTAB = 5
DT_SYMTAB = 6
DT_REL = 17
DT_RELSZ = 18
DT_JMPREL = 23
DT_PLTRELSZ = 2
DT_MIPS_LOCAL_GOTNO = 0x7000000A
DT_MIPS_SYMTABNO = 0x70000011
DT_MIPS_GOTSYM = 0x70000013


def s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if (v & 0x80000000) else v


def s16(v: int) -> int:
    v &= 0xFFFF
    return v - 0x10000 if (v & 0x8000) else v


def s8(v: int) -> int:
    v &= 0xFF
    return v - 0x100 if (v & 0x80) else v


class MipsSimulator:
    def __init__(self, vfs_root: Path) -> None:
        self.vfs_root = vfs_root
        self.pages: dict[int, bytearray] = {}
        self.regs = [0] * 32
        self.hi = 0
        self.lo = 0
        self.pc = 0
        self.heap_ptr = 0x50000000
        self.next_stub = 0x7FFF0000
        self.stubs: dict[int, str] = {}
        self.sym_stubs: dict[str, int] = {}
        self.exports: dict[str, int] = {}
        self.open_files: dict[int, object] = {}
        self.next_fd = 10
        self.props: dict[str, int] = {
            "persist.sys.save.encoder.h264": 1,
            "persist.suding.carplay.h264.send.framecount": 4,
            "sys.suding.lvgl.show_end": 1,
            "sys.suding.carplay.keyframe": 0,
        }
        self.stdout_log: list[str] = []
        self.system_cmds: list[str] = []
        self.emitted_packets: list[tuple[int, bytes]] = []
        self.select_calls = 0
        self.keyframe_tested = False

        # Allocate stdout/stderr FILE* placeholders
        self.stderr_ptr_addr = self.malloc(8)
        self.stderr_file_addr = self.malloc(16)
        self.w32(self.stderr_ptr_addr, self.stderr_file_addr)
        self.exports["stderr"] = self.stderr_ptr_addr

        # Callback vtable for IScreenRecordCallbacks::onH264Data(this, buf, len, is_sps_pps)
        self.cb_stub = self.register_stub("__on_h264_data_cb")
        self.cb_vtable = self.malloc(16)
        self.w32(self.cb_vtable, self.cb_stub)
        self.cb_obj = self.malloc(16)
        self.w32(self.cb_obj, self.cb_vtable)

    def _page(self, addr: int) -> tuple[bytearray, int]:
        vpn = addr & ~0xFFF
        pg = self.pages.get(vpn)
        if pg is None:
            pg = bytearray(4096)
            self.pages[vpn] = pg
        return pg, addr & 0xFFF

    def r8(self, addr: int) -> int:
        pg, off = self._page(addr & 0xFFFFFFFF)
        return pg[off]

    def w8(self, addr: int, val: int) -> None:
        pg, off = self._page(addr & 0xFFFFFFFF)
        pg[off] = val & 0xFF

    def r16(self, addr: int) -> int:
        return self.r8(addr) | (self.r8(addr + 1) << 8)

    def w16(self, addr: int, val: int) -> None:
        self.w8(addr, val)
        self.w8(addr + 1, val >> 8)

    def r32(self, addr: int) -> int:
        a = addr & 0xFFFFFFFF
        if (a & 0xFFF) <= 0xFFC:
            pg, off = self._page(a)
            return int.from_bytes(pg[off : off + 4], "little")
        return self.r8(a) | (self.r8(a + 1) << 8) | (self.r8(a + 2) << 16) | (self.r8(a + 3) << 24)

    def w32(self, addr: int, val: int) -> None:
        a = addr & 0xFFFFFFFF
        v = val & 0xFFFFFFFF
        if (a & 0xFFF) <= 0xFFC:
            pg, off = self._page(a)
            pg[off : off + 4] = v.to_bytes(4, "little")
        else:
            for k in range(4):
                self.w8(a + k, v >> (8 * k))

    def read_bytes(self, addr: int, n: int) -> bytes:
        return bytes(self.r8(addr + i) for i in range(n))

    def write_bytes(self, addr: int, data: bytes) -> None:
        for i, b in enumerate(data):
            self.w8(addr + i, b)

    def read_cstr(self, addr: int) -> str:
        out = bytearray()
        while True:
            c = self.r8(addr)
            if c == 0:
                return out.decode("latin1")
            out.append(c)
            addr += 1

    def malloc(self, size: int) -> int:
        sz = max(16, (size + 15) & ~15)
        ptr = self.heap_ptr
        # Store allocation size 8 bytes before ptr for realloc
        self.w32(ptr, sz)
        res = ptr + 8
        self.heap_ptr += sz + 16
        return res

    def register_stub(self, name: str) -> int:
        if name in self.sym_stubs:
            return self.sym_stubs[name]
        addr = self.next_stub
        self.next_stub += 4
        self.stubs[addr] = name
        self.sym_stubs[name] = addr
        return addr

    def load_elf(self, elf_path: Path, base: int) -> dict[str, int]:
        raw = elf_path.read_bytes()
        e_type = struct.unpack_from("<H", raw, 16)[0]
        if e_type == 2:  # ET_EXEC already has absolute p_vaddr (0x00400000)
            base = 0
        e_phoff, e_shoff = struct.unpack_from("<II", raw, 28)
        e_phentsize, e_phnum = struct.unpack_from("<HH", raw, 42)

        dyn_off = dyn_sz = 0
        for i in range(e_phnum):
            p_type, p_offset, p_vaddr, _, p_filesz, p_memsz, _, _ = struct.unpack_from(
                "<IIIIIIII", raw, e_phoff + i * e_phentsize
            )
            if p_type == 1:  # PT_LOAD
                self.write_bytes(base + p_vaddr, raw[p_offset : p_offset + p_filesz])
            elif p_type == 2:  # PT_DYNAMIC
                dyn_off, dyn_sz = p_offset, p_filesz

        dyn: dict[int, int] = {}
        for off in range(dyn_off, dyn_off + dyn_sz, 8):
            d_tag, d_val = struct.unpack_from("<II", raw, off)
            if d_tag == DT_NULL:
                break
            dyn[d_tag] = d_val

        symtab_va = base + dyn[DT_SYMTAB] if dyn[DT_SYMTAB] < 0x400000 else dyn[DT_SYMTAB]
        strtab_va = base + dyn[DT_STRTAB] if dyn[DT_STRTAB] < 0x400000 else dyn[DT_STRTAB]
        got_va = base + dyn[DT_PLTGOT] if dyn[DT_PLTGOT] < 0x400000 else dyn[DT_PLTGOT]
        effective_base = base if dyn[DT_SYMTAB] < 0x400000 else 0

        def get_sym(idx: int) -> tuple[str, int, int]:
            st_name, st_value, _, st_info, _, st_shndx = struct.unpack(
                "<IIIBBH", self.read_bytes(symtab_va + idx * 16, 16)
            )
            return self.read_cstr(strtab_va + st_name), st_value, st_shndx

        mod_syms: dict[str, int] = {}
        sym_count = dyn[DT_MIPS_SYMTABNO]
        for idx in range(sym_count):
            sname, sval, shndx = get_sym(idx)
            if sname and shndx != 0 and sval != 0:
                addr = effective_base + sval
                mod_syms[sname] = addr
                self.exports[sname] = addr

        # Relocate local GOT entries
        local_gotno = dyn[DT_MIPS_LOCAL_GOTNO]
        for i in range(2, local_gotno):
            entry_va = got_va + i * 4
            self.w32(entry_va, (self.r32(entry_va) + effective_base) & 0xFFFFFFFF)

        # Relocate global GOT entries
        force_stubs = {"prop_get_int", "prop_set_int", "process_is_launcher"}
        gotsym = dyn[DT_MIPS_GOTSYM]
        for idx in range(gotsym, sym_count):
            entry_va = got_va + (local_gotno + (idx - gotsym)) * 4
            sname, sval, shndx = get_sym(idx)
            clean = sname.split("@")[0]
            if clean in force_stubs:
                self.w32(entry_va, self.register_stub(clean))
            elif shndx != 0 and sval != 0:
                self.w32(entry_va, (effective_base + sval) & 0xFFFFFFFF)
            elif clean in self.exports:
                self.w32(entry_va, self.exports[clean])
            else:
                self.w32(entry_va, self.register_stub(clean))

        # Relocate .rel.dyn (R_MIPS_REL32 = 3) and .rel.plt (R_MIPS_JUMP_SLOT = 127)
        for tag_rel, tag_sz in ((DT_REL, DT_RELSZ), (DT_JMPREL, DT_PLTRELSZ)):
            if tag_rel not in dyn or tag_sz not in dyn:
                continue
            rel_va = effective_base + dyn[tag_rel]
            for off in range(0, dyn[tag_sz], 8):
                r_offset, r_info = struct.unpack("<II", self.read_bytes(rel_va + off, 8))
                r_type = r_info & 0xFF
                r_sym = r_info >> 8
                target_va = effective_base + r_offset
                if r_type == 3:
                    if r_sym == 0:
                        self.w32(target_va, (self.r32(target_va) + effective_base) & 0xFFFFFFFF)
                    else:
                        sname, sval, shndx = get_sym(r_sym)
                        clean = sname.split("@")[0]
                        resolved = (effective_base + sval) if (shndx != 0 and sval != 0) else self.exports.get(clean, self.register_stub(clean))
                        self.w32(target_va, (self.r32(target_va) + resolved) & 0xFFFFFFFF)
                elif r_type == 127:
                    sname, _, _ = get_sym(r_sym)
                    clean = sname.split("@")[0]
                    self.w32(target_va, self.exports.get(clean, self.register_stub(clean)))

        # Also index .symtab (SHT_SYMTAB = 2) when unstripped (e.g. sdDongle)
        e_shentsize, e_shnum = struct.unpack_from("<HH", raw, 46)
        if e_shoff and e_shnum:
            shdrs = [
                struct.unpack_from("<IIIIIIIIII", raw, e_shoff + i * e_shentsize)
                for i in range(e_shnum)
            ]
            for sh in shdrs:
                sh_type, sh_off, sh_sz, sh_link = sh[1], sh[4], sh[5], sh[6]
                if sh_type == 2 and sh_link < len(shdrs):
                    str_off, str_sz = shdrs[sh_link][4], shdrs[sh_link][5]
                    strtab = raw[str_off : str_off + str_sz]
                    for off in range(sh_off, sh_off + sh_sz, 16):
                        st_name, st_val, _, _, _, st_shndx = struct.unpack_from("<IIIBBH", raw, off)
                        if st_name < len(strtab) and st_shndx != 0 and st_val != 0:
                            end = strtab.find(b"\x00", st_name)
                            nm = strtab[st_name:end].decode("latin1")
                            if nm:
                                mod_syms.setdefault(nm, effective_base + st_val)

        return mod_syms

    def map_path(self, guest_path: str) -> Path:
        norm = re.sub(r"/+", "/", guest_path)
        return self.vfs_root / norm.lstrip("/")

    def _c_format(self, fmt: str, arg_Start: int) -> str:
        """Format MIPS O32 varargs starting at arg index `arg_Start` ($a0=0..$a3=3, stack 0x10($sp)+)."""
        idx = arg_Start

        def next_arg() -> int:
            nonlocal idx
            if idx < 4:
                val = self.regs[4 + idx]
            else:
                val = self.r32(self.regs[29] + 16 + (idx - 4) * 4)
            idx += 1
            return val & 0xFFFFFFFF

        out = []
        i = 0
        while i < len(fmt):
            if fmt[i] != "%":
                out.append(fmt[i])
                i += 1
                continue
            if i + 1 < len(fmt) and fmt[i + 1] == "%":
                out.append("%")
                i += 2
                continue
            m = re.match(r"%([0-9]*)([dxsuX])", fmt[i:])
            assert m, f"Unsupported printf token in {fmt!r} at {fmt[i:]!r}"
            width, spec = m.group(1), m.group(2)
            raw_val = next_arg()
            if spec == "s":
                s = self.read_cstr(raw_val) if raw_val else "(null)"
                out.append(s)
            elif spec == "d":
                sv = s32(raw_val)
                out.append(f"{sv:{width}d}" if width else str(sv))
            elif spec == "u":
                out.append(f"{raw_val:{width}d}" if width else str(raw_val))
            elif spec in ("x", "X"):
                hx = f"{raw_val:{width}{'x' if spec == 'x' else 'X'}}"
                out.append(hx)
            i += len(m.group(0))
        return "".join(out)

    def handle_stub(self, name: str) -> int:
        a0, a1, a2, a3 = self.regs[4], self.regs[5], self.regs[6], self.regs[7]

        if name == "__on_h264_data_cb":
            payload = self.read_bytes(a1, a2)
            self.emitted_packets.append((a3, payload))
            return 0
        if name in ("memset",):
            for i in range(a2):
                self.w8(a0 + i, a1 & 0xFF)
            return a0
        if name in ("memcpy", "memmove"):
            data = self.read_bytes(a1, a2)
            self.write_bytes(a0, data)
            return a0
        if name == "memcmp":
            b0 = self.read_bytes(a0, a2)
            b1 = self.read_bytes(a1, a2)
            return 0 if b0 == b1 else (1 if b0 > b1 else -1) & 0xFFFFFFFF
        if name == "strlen":
            return len(self.read_cstr(a0))
        if name in ("malloc", "_Znwj"):
            return self.malloc(a0)
        if name == "calloc":
            total = a0 * a1
            p = self.malloc(total)
            for i in range(total):
                self.w8(p + i, 0)
            return p
        if name == "realloc":
            if a0 == 0:
                return self.malloc(a1)
            old_sz = self.r32(a0 - 8)
            p = self.malloc(a1)
            self.write_bytes(p, self.read_bytes(a0, min(old_sz, a1)))
            return p
        if name in ("free", "_ZdlPv"):
            return 0
        if name == "sprintf":
            s = self._c_format(self.read_cstr(a1), 2)
            b = s.encode("latin1") + b"\x00"
            self.write_bytes(a0, b)
            return len(s)
        if name == "snprintf":
            s = self._c_format(self.read_cstr(a2), 3)[: max(0, a1 - 1)]
            self.write_bytes(a0, s.encode("latin1") + b"\x00")
            return len(s)
        if name == "printf":
            s = self._c_format(self.read_cstr(a0), 1)
            self.stdout_log.append(s.rstrip("\n"))
            return len(s)
        if name == "fprintf":
            s = self._c_format(self.read_cstr(a1), 2)
            self.stdout_log.append(s.rstrip("\n"))
            return len(s)
        if name in ("puts", "fputs"):
            s = self.read_cstr(a0)
            if s.strip():
                self.stdout_log.append(s.rstrip("\n"))
            return 1
        if name in ("putchar", "fputc"):
            return a0
        if name == "access":
            p = self.map_path(self.read_cstr(a0))
            return 0 if p.exists() else 0xFFFFFFFF
        if name == "fopen":
            p = self.map_path(self.read_cstr(a0))
            mode = self.read_cstr(a1)
            py_mode = "rb" if "r" in mode and "+" not in mode else ("w+b" if "w" in mode else "rb")
            if "r" in py_mode and not p.exists():
                return 0
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = self.next_fd
            self.next_fd += 1
            self.open_files[fd] = open(p, py_mode)
            return fd
        if name == "fread":
            f = self.open_files[a3]
            total = a1 * a2
            chunk = f.read(total)
            self.write_bytes(a0, chunk)
            return len(chunk) // max(1, a1)
        if name == "fwrite":
            f = self.open_files[a3]
            data = self.read_bytes(a0, a1 * a2)
            f.write(data)
            f.flush()
            return len(data) // max(1, a1)
        if name == "fseek":
            f = self.open_files[a0]
            f.seek(s32(a1), a2)
            return 0
        if name == "ftell":
            return self.open_files[a0].tell() & 0xFFFFFFFF
        if name in ("fileno", "fsync"):
            return 0
        if name == "fclose":
            f = self.open_files.pop(a0, None)
            if f:
                f.close()
            return 0
        if name == "open":
            p = self.read_cstr(a0)
            if p == "/dev/fb0":
                return 99
            mp = self.map_path(p)
            return 98 if mp.exists() else 0xFFFFFFFF
        if name == "close":
            return 0
        if name == "usleep":
            return 0
        if name == "system":
            cmd = self.read_cstr(a0)
            self.system_cmds.append(cmd)
            if cmd.startswith("mkdir -p "):
                self.map_path(cmd.split("mkdir -p ", 1)[1].strip()).mkdir(parents=True, exist_ok=True)
            elif cmd.startswith("rm -rf "):
                target = cmd.split("rm -rf ", 1)[1].strip()
                if target.endswith("/*"):
                    d = self.map_path(target[:-2])
                    if d.is_dir():
                        for child in d.iterdir():
                            if child.is_dir():
                                shutil.rmtree(child)
                            else:
                                child.unlink()
            return 0
        if name == "prop_get_int":
            key = self.read_cstr(a0)
            return self.props.get(key, s32(a1)) & 0xFFFFFFFF
        if name == "prop_set_int":
            key = self.read_cstr(a0)
            self.props[key] = s32(a1)
            return 0
        if name == "process_is_launcher":
            return 1
        if name == "select":
            self.select_calls += 1
            # After initial 4 frames pause, simulate Kia HU requesting 1 CarPlay keyframe, then phone connects!
            if self.select_calls == 6 and not self.keyframe_tested:
                self.keyframe_tested = True
                self.props["sys.suding.carplay.keyframe"] = 1
                return 0
            if self.select_calls >= 11:
                # Simulate FakeCarplay stopping waiting UI once iPhone connects
                self.w8(self.screen_record_priv + 0x10, 0)
                return 0
            return 0
        raise RuntimeError(f"Unhandled external call: {name}")

    def exec_one(self, ins: int, pc_cur: int) -> int | None:
        """Execute a single non-branch (or delay-slot) instruction, or return jump target."""
        op = (ins >> 26) & 0x3F
        rs = (ins >> 21) & 0x1F
        rt = (ins >> 16) & 0x1F
        rd = (ins >> 11) & 0x1F
        shamt = (ins >> 6) & 0x1F
        funct = ins & 0x3F
        imm = ins & 0xFFFF
        simm = s16(imm)
        r = self.regs

        if ins == 0:
            return None
        if op == 0:
            if funct == 0x00:  # sll
                r[rd] = (r[rt] << shamt) & 0xFFFFFFFF
            elif funct == 0x02:  # srl / rotr
                if (ins >> 21) & 1:
                    v = r[rt] & 0xFFFFFFFF
                    r[rd] = ((v >> shamt) | (v << (32 - shamt))) & 0xFFFFFFFF
                else:
                    r[rd] = (r[rt] & 0xFFFFFFFF) >> shamt
            elif funct == 0x03:  # sra
                r[rd] = (s32(r[rt]) >> shamt) & 0xFFFFFFFF
            elif funct == 0x04:  # sllv
                r[rd] = (r[rt] << (r[rs] & 0x1F)) & 0xFFFFFFFF
            elif funct == 0x06:  # srlv
                r[rd] = (r[rt] & 0xFFFFFFFF) >> (r[rs] & 0x1F)
            elif funct == 0x07:  # srav
                r[rd] = (s32(r[rt]) >> (r[rs] & 0x1F)) & 0xFFFFFFFF
            elif funct == 0x08:  # jr
                return r[rs] & 0xFFFFFFFF
            elif funct == 0x09:  # jalr
                target = r[rs] & 0xFFFFFFFF
                if rd != 0:
                    r[rd] = (pc_cur + 8) & 0xFFFFFFFF
                return target
            elif funct == 0x0A:  # movz
                if r[rt] == 0:
                    r[rd] = r[rs]
            elif funct == 0x0B:  # movn
                if r[rt] != 0:
                    r[rd] = r[rs]
            elif funct == 0x10:  # mfhi
                r[rd] = self.hi
            elif funct == 0x12:  # mflo
                r[rd] = self.lo
            elif funct == 0x18:  # mult
                prod = s32(r[rs]) * s32(r[rt])
                self.lo = prod & 0xFFFFFFFF
                self.hi = (prod >> 32) & 0xFFFFFFFF
            elif funct == 0x19:  # multu
                prod = (r[rs] & 0xFFFFFFFF) * (r[rt] & 0xFFFFFFFF)
                self.lo = prod & 0xFFFFFFFF
                self.hi = (prod >> 32) & 0xFFFFFFFF
            elif funct == 0x1A:  # div
                a, b = s32(r[rs]), s32(r[rt])
                q = int(a / b)
                rem = a - q * b
                self.lo = q & 0xFFFFFFFF
                self.hi = rem & 0xFFFFFFFF
            elif funct == 0x1B:  # divu
                a, b = r[rs] & 0xFFFFFFFF, r[rt] & 0xFFFFFFFF
                self.lo = (a // b) & 0xFFFFFFFF
                self.hi = (a % b) & 0xFFFFFFFF
            elif funct in (0x20, 0x21):  # add / addu
                r[rd] = (r[rs] + r[rt]) & 0xFFFFFFFF
            elif funct in (0x22, 0x23):  # sub / subu
                r[rd] = (r[rs] - r[rt]) & 0xFFFFFFFF
            elif funct == 0x24:  # and
                r[rd] = r[rs] & r[rt]
            elif funct == 0x25:  # or
                r[rd] = r[rs] | r[rt]
            elif funct == 0x26:  # xor
                r[rd] = r[rs] ^ r[rt]
            elif funct == 0x27:  # nor
                r[rd] = (~(r[rs] | r[rt])) & 0xFFFFFFFF
            elif funct == 0x2A:  # slt
                r[rd] = 1 if s32(r[rs]) < s32(r[rt]) else 0
            elif funct == 0x2B:  # sltu
                r[rd] = 1 if (r[rs] & 0xFFFFFFFF) < (r[rt] & 0xFFFFFFFF) else 0
            elif funct == 0x34:  # teq
                if r[rs] == r[rt]:
                    raise ZeroDivisionError("MIPS teq trap")
            else:
                raise RuntimeError(f"Unsupported SPECIAL funct=0x{funct:02x} at 0x{pc_cur:08x}")
        elif op == 0x01:  # REGIMM
            taken = False
            if rt in (0x00, 0x10):  # bltz / bltzal
                if rt == 0x10:
                    r[31] = (pc_cur + 8) & 0xFFFFFFFF
                taken = s32(r[rs]) < 0
            elif rt in (0x01, 0x11):  # bgez / bgezal (bal)
                if rt == 0x11:
                    r[31] = (pc_cur + 8) & 0xFFFFFFFF
                taken = s32(r[rs]) >= 0
            else:
                raise RuntimeError(f"Unsupported REGIMM rt=0x{rt:02x} at 0x{pc_cur:08x}")
            return ((pc_cur + 4 + (simm << 2)) & 0xFFFFFFFF) if taken else (pc_cur + 8)
        elif op == 0x02:  # j
            return ((pc_cur + 4) & 0xF0000000) | ((ins & 0x03FFFFFF) << 2)
        elif op == 0x03:  # jal
            r[31] = (pc_cur + 8) & 0xFFFFFFFF
            return ((pc_cur + 4) & 0xF0000000) | ((ins & 0x03FFFFFF) << 2)
        elif op == 0x04:  # beq
            return ((pc_cur + 4 + (simm << 2)) & 0xFFFFFFFF) if r[rs] == r[rt] else (pc_cur + 8)
        elif op == 0x05:  # bne
            return ((pc_cur + 4 + (simm << 2)) & 0xFFFFFFFF) if r[rs] != r[rt] else (pc_cur + 8)
        elif op == 0x06:  # blez
            return ((pc_cur + 4 + (simm << 2)) & 0xFFFFFFFF) if s32(r[rs]) <= 0 else (pc_cur + 8)
        elif op == 0x07:  # bgtz
            return ((pc_cur + 4 + (simm << 2)) & 0xFFFFFFFF) if s32(r[rs]) > 0 else (pc_cur + 8)
        elif op in (0x08, 0x09):  # addi / addiu
            r[rt] = (r[rs] + simm) & 0xFFFFFFFF
        elif op == 0x0A:  # slti
            r[rt] = 1 if s32(r[rs]) < simm else 0
        elif op == 0x0B:  # sltiu
            r[rt] = 1 if (r[rs] & 0xFFFFFFFF) < (simm & 0xFFFFFFFF) else 0
        elif op == 0x0C:  # andi
            r[rt] = r[rs] & imm
        elif op == 0x0D:  # ori
            r[rt] = r[rs] | imm
        elif op == 0x0E:  # xori
            r[rt] = r[rs] ^ imm
        elif op == 0x0F:  # lui
            r[rt] = (imm << 16) & 0xFFFFFFFF
        elif op == 0x1C and funct == 0x02:  # mul (SPECIAL2)
            r[rd] = (s32(r[rs]) * s32(r[rt])) & 0xFFFFFFFF
        elif op == 0x1F:  # SPECIAL3 (ext / ins / seb / seh / wsbh)
            if funct == 0x00:  # ext
                lsb = shamt
                size = rd + 1
                r[rt] = (r[rs] >> lsb) & ((1 << size) - 1)
            elif funct == 0x04:  # ins
                lsb = shamt
                msb = rd
                size = msb - lsb + 1
                mask = ((1 << size) - 1) << lsb
                r[rt] = ((r[rt] & ~mask) | ((r[rs] << lsb) & mask)) & 0xFFFFFFFF
            elif funct == 0x20:  # bshfl
                if shamt == 0x10:  # seb
                    r[rd] = s8(r[rt]) & 0xFFFFFFFF
                elif shamt == 0x18:  # seh
                    r[rd] = s16(r[rt]) & 0xFFFFFFFF
                elif shamt == 0x02:  # wsbh
                    v = r[rt]
                    r[rd] = (((v & 0xFF00FF00) >> 8) | ((v & 0x00FF00FF) << 8)) & 0xFFFFFFFF
                else:
                    raise RuntimeError(f"Unsupported bshfl shamt=0x{shamt:x}")
            else:
                raise RuntimeError(f"Unsupported SPECIAL3 funct=0x{funct:x}")
        elif op == 0x20:  # lb (SIGNED!)
            r[rt] = s8(self.r8(r[rs] + simm)) & 0xFFFFFFFF
        elif op == 0x21:  # lh
            r[rt] = s16(self.r16(r[rs] + simm)) & 0xFFFFFFFF
        elif op == 0x22:  # lwl
            addr = (r[rs] + simm) & 0xFFFFFFFF
            aligned = self.r32(addr & ~3)
            byte = addr & 3
            shift = (3 - byte) * 8
            mask = (0xFFFFFFFF << shift) & 0xFFFFFFFF
            r[rt] = ((r[rt] & ~mask) | ((aligned << shift) & mask)) & 0xFFFFFFFF
        elif op == 0x23:  # lw
            r[rt] = self.r32(r[rs] + simm)
        elif op == 0x24:  # lbu (UNSIGNED!)
            r[rt] = self.r8(r[rs] + simm)
        elif op == 0x25:  # lhu
            r[rt] = self.r16(r[rs] + simm)
        elif op == 0x26:  # lwr
            addr = (r[rs] + simm) & 0xFFFFFFFF
            aligned = self.r32(addr & ~3)
            byte = addr & 3
            shift = byte * 8
            mask = 0xFFFFFFFF >> shift
            r[rt] = ((r[rt] & ~mask) | ((aligned >> shift) & mask)) & 0xFFFFFFFF
        elif op == 0x28:  # sb
            self.w8(r[rs] + simm, r[rt])
        elif op == 0x29:  # sh
            self.w16(r[rs] + simm, r[rt])
        elif op == 0x2A:  # swl
            addr = (r[rs] + simm) & 0xFFFFFFFF
            aligned_addr = addr & ~3
            cur = self.r32(aligned_addr)
            byte = addr & 3
            shift = (3 - byte) * 8
            mask = 0xFFFFFFFF >> shift
            self.w32(aligned_addr, (cur & ~mask) | ((r[rt] >> shift) & mask))
        elif op == 0x2B:  # sw
            self.w32(r[rs] + simm, r[rt])
        elif op == 0x2E:  # swr
            addr = (r[rs] + simm) & 0xFFFFFFFF
            aligned_addr = addr & ~3
            cur = self.r32(aligned_addr)
            byte = addr & 3
            shift = byte * 8
            mask = (0xFFFFFFFF << shift) & 0xFFFFFFFF
            self.w32(aligned_addr, (cur & ~mask) | ((r[rt] << shift) & mask))
        else:
            raise RuntimeError(f"Unsupported MIPS op=0x{op:02x} ins=0x{ins:08x} at 0x{pc_cur:08x}")

        r[0] = 0
        return None

    def call_func(self, func_addr: int, *args: int, max_steps: int = 5_000_000) -> int:
        return_sentinel = 0x7FFEFFF0
        sp = 0x7F000000
        self.regs[29] = sp - 64
        self.regs[31] = return_sentinel
        self.regs[25] = func_addr  # MIPS PIC ABI requires $t9 ($25) == target entry address!
        for i, val in enumerate(args):
            if i < 4:
                self.regs[4 + i] = val & 0xFFFFFFFF
            else:
                self.w32(self.regs[29] + 16 + (i - 4) * 4, val & 0xFFFFFFFF)

        self.pc = func_addr
        steps = 0
        while self.pc != return_sentinel:
            if self.pc in self.stubs:
                ret = self.handle_stub(self.stubs[self.pc])
                self.regs[2] = ret & 0xFFFFFFFF
                self.pc = self.regs[31]
                continue

            ins = self.r32(self.pc)
            pc_cur = self.pc
            target = self.exec_one(ins, pc_cur)
            self.regs[0] = 0
            if target is not None:
                # Execute branch delay slot at pc_cur + 4!
                delay_ins = self.r32(pc_cur + 4)
                self.exec_one(delay_ins, pc_cur + 4)
                self.regs[0] = 0
                self.pc = target
            else:
                self.pc = (pc_cur + 4) & 0xFFFFFFFF

            steps += 1
            if steps > max_steps:
                raise RuntimeError(f"Exceeded {max_steps} instructions at PC=0x{self.pc:08x}")

        return self.regs[2]


def build_mp4_from_carplay_packets(avcc_bytes: bytes, idr_nal_without_sc: bytes, width: int, height: int) -> bytes:
    """Wrap the exact `avcC` + length-prefixed AVCC IDR payload sent to the Kia NQ5 into an MP4."""
    def box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), btype) + payload

    def fullbox(btype: bytes, ver_flags: int, payload: bytes) -> bytes:
        return box(btype, struct.pack(">I", ver_flags) + payload)

    sample = struct.pack(">I", len(idr_nal_without_sc)) + idr_nal_without_sc
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp41")
    mdat = box(b"mdat", sample)

    avc1_body = (
        b"\x00" * 6
        + struct.pack(">H", 1)
        + b"\x00" * 16
        + struct.pack(">HHIII", width, height, 0x00480000, 0x00480000, 0)
        + struct.pack(">H", 1)
        + b"\x00" * 32
        + struct.pack(">Hh", 0x0018, -1)
        + box(b"avcC", avcc_bytes)
    )
    stsd = fullbox(b"stsd", 0, struct.pack(">I", 1) + box(b"avc1", avc1_body))
    stts = fullbox(b"stts", 0, struct.pack(">III", 1, 1, 1000))
    stsc = fullbox(b"stsc", 0, struct.pack(">IIII", 1, 1, 1, 1))
    stsz = fullbox(b"stsz", 0, struct.pack(">III", 0, 1, len(sample)))
    # Placeholder stco computed after moov size is known
    stco_dummy = fullbox(b"stco", 0, struct.pack(">II", 1, 0))
    stbl_dummy = box(b"stbl", stsd + stts + stsc + stsz + stco_dummy)

    vmhd = fullbox(b"vmhd", 1, b"\x00" * 8)
    dref = fullbox(b"dref", 0, struct.pack(">I", 1) + fullbox(b"url ", 1, b""))
    dinf = box(b"dinf", dref)
    minf_dummy = box(b"minf", vmhd + dinf + stbl_dummy)
    mdhd = fullbox(b"mdhd", 0, struct.pack(">IIIIHH", 0, 0, 30000, 1000, 0x55C4, 0))
    hdlr = fullbox(b"hdlr", 0, b"\x00" * 4 + b"vide" + b"\x00" * 12 + b"CarPlayVideo\x00")
    mdia_dummy = box(b"mdia", mdhd + hdlr + minf_dummy)
    tkhd = fullbox(
        b"tkhd",
        3,
        struct.pack(">III", 0, 0, 1)
        + b"\x00" * 4
        + struct.pack(">I", 1000)
        + b"\x00" * 8
        + struct.pack(">HHHH", 0, 0, 0, 0)
        + struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        + struct.pack(">II", width << 16, height << 16),
    )
    trak_dummy = box(b"trak", tkhd + mdia_dummy)
    mvhd = fullbox(
        b"mvhd",
        0,
        struct.pack(">IIIIIIH", 0, 0, 30000, 1000, 0x00010000, 0x01000000, 0)
        + b"\x00" * 8
        + struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        + b"\x00" * 24
        + struct.pack(">I", 2),
    )
    moov_dummy = box(b"moov", mvhd + trak_dummy)

    chunk_offset = len(ftyp) + len(moov_dummy) + 8
    stco = fullbox(b"stco", 0, struct.pack(">II", 1, chunk_offset))
    stbl = box(b"stbl", stsd + stts + stsc + stsz + stco)
    minf = box(b"minf", vmhd + dinf + stbl)
    mdia = box(b"mdia", mdhd + hdlr + minf)
    trak = box(b"trak", tkhd + mdia)
    moov = box(b"moov", mvhd + trak)
    return ftyp + moov + mdat


def render_nq5_cabin_mockup(decoded_frame_path: Path, out_mockup: Path) -> None:
    """Render a realistic Kia Sportage NQ5 curved panoramic screen preview."""
    frame = Image.open(decoded_frame_path).convert("RGB")
    w, h = 1600, 760
    canvas = Image.new("RGB", (w, h), (18, 19, 22))
    draw = ImageDraw.Draw(canvas)

    # Subtle dashboard trim + outer piano-black curved NQ5 display housing
    draw.rounded_rectangle((60, 90, w - 60, 620), radius=34, fill=(8, 8, 10), outline=(42, 44, 50), width=3)
    draw.rounded_rectangle((74, 104, w - 74, 606), radius=26, fill=(0, 0, 0))

    # Active 1920x720 LCD panel area (1320 x 495 = exact 8:3 aspect ratio)
    panel_w, panel_h = 1320, 495
    px = (w - panel_w) // 2
    py = 104 + (502 - panel_h) // 2
    resized = frame.resize((panel_w, panel_h), Image.Resampling.LANCZOS)
    canvas.paste(resized, (px, py))

    # Subtle NQ5 hazard button & climate touch bar hint below bezel for cabin context
    draw.line((120, 665, w - 120, 665), fill=(38, 40, 46), width=2)
    draw.polygon([(w // 2, 646), (w // 2 - 16, 676), (w // 2 + 16, 676)], outline=(210, 45, 45), width=3)

    canvas.save(out_mockup, format="PNG")


def main() -> None:
    assert TAR_PATH.exists(), f"Missing {TAR_PATH} — run ./build_splash.py first!"

    with tempfile.TemporaryDirectory() as tmp:
        vfs = Path(tmp)
        lib_dir = vfs / "usr" / "data" / "lib"
        lib_dir.mkdir(parents=True)

        # Simulate /etc/ota_bin/ota_update.sh: `tar -xvf /tmp/ax_splash_update.bin -C /usr/data/lib/`
        with tarfile.open(TAR_PATH, "r:") as tf:
            tf.extractall(lib_dir)

        print("======================================================================")
        print(" 1. VIRTUAL DONGLE BOOT (MIPS32r2 CPU + Real Extracted Firmware Tar)")
        print("======================================================================")
        sim = MipsSimulator(vfs)
        sim.load_elf(lib_dir / "libSdUtils.so", 0x20000000)
        common_syms = sim.load_elf(lib_dir / "libSdCommon.so", 0x10000000)
        dongle_syms = sim.load_elf(lib_dir / "sdDongle", 0x00400000)

        # Verify patched strings in loaded MIPS memory at 0x10014984 and 0x10014990
        loaded_base = sim.read_cstr(0x10014984)
        loaded_fmt = sim.read_cstr(0x10014990)
        print(f"  Loaded libSdCommon.so @ 0x10000000: base={loaded_base!r}, fmt={loaded_fmt!r}")
        assert loaded_base == "/usr/data/" and loaded_fmt == "%s/lib/u%dx%d/"

        # --- Regression Test: confirm v1 standard hex MD5 fails in real MIPS check_md5 (0x10006cb0) ---
        with tempfile.TemporaryDirectory() as reg_tmp:
            reg_dir = Path(reg_tmp) / "usr" / "data" / "lib" / "u1920x720"
            reg_dir.mkdir(parents=True)
            h264_orig = (lib_dir / "u1920x720" / "ui_000.h264").read_bytes()
            (reg_dir / "ui_000.h264").write_bytes(h264_orig)
            import hashlib
            (reg_dir / "ui_000.md5").write_bytes(hashlib.md5(h264_orig).hexdigest().encode())

            reg_sim = MipsSimulator(Path(reg_tmp))
            reg_sim.load_elf(lib_dir / "libSdUtils.so", 0x20000000)
            reg_sim.load_elf(lib_dir / "libSdCommon.so", 0x10000000)
            dir_ptr = reg_sim.malloc(64)
            reg_sim.write_bytes(dir_ptr, b"/usr/data//lib/u1920x720/\x00")
            reg_ret = reg_sim.call_func(0x10006CB0, dir_ptr, 1)
            assert reg_ret == 1 and not (reg_dir / "ui_000.h264").exists()
            print("  [Regression Check] v1 unsigned MD5 -> MIPS check_md5 returned 1 & deleted cache (reproduced car bug!)")

        print("\n======================================================================")
        print(" 2. SIMULATING KIA SPORTAGE NQ5 PLUG-IN (1920x720 @ 60fps)")
        print("======================================================================")
        # Construct ScreenRecordPrivate object identically to ScreenRecord::ScreenRecord (0x88b4):
        #   +0x0c: CaptureH264Screen* = 0
        #   +0x10: mRunning (uint8)   = 1
        #   +0x14: pipe_fd            = 5
        #   +0x18: width              = 1920
        #   +0x1c: height             = 720
        #   +0x20: fps                = 30 (set by ScreenRecordPrivate::run at 0x8840)
        #   +0x24: callback*          = sim.cb_obj
        #   +0x28: need_spspps        = 1
        priv = sim.malloc(0x40)
        sim.screen_record_priv = priv
        sim.w8(priv + 0x10, 1)
        sim.w32(priv + 0x14, 5)
        sim.w32(priv + 0x18, 1920)
        sim.w32(priv + 0x1C, 720)
        sim.w32(priv + 0x20, 30)
        sim.w32(priv + 0x24, sim.cb_obj)
        sim.w8(priv + 0x28, 1)

        run_parttime_addr = common_syms["_ZN19ScreenRecordPrivate19run_encode_parttimeEv"]
        sim.call_func(run_parttime_addr, priv)

        print("  MIPS32 stdout/stderr log:")
        for line in sim.stdout_log:
            print(f"    {line}")
        print(f"  Shell commands executed by dongle: {sim.system_cmds}")

        # Critical assertions on real MIPS execution:
        assert not any("rm -rf" in c for c in sim.system_cmds), "ERROR: check_md5 failed and ran rm -rf!"
        assert any("killall lvgl_app" in c for c in sim.system_cmds), "Expected killall lvgl_app!"
        assert sim.r32(priv + 0x0C) == 0, "ERROR: CaptureH264Screen (/dev/fb0 encoder) should NEVER be instantiated!"
        assert len(sim.emitted_packets) == 9, f"Expected 1 SPS+PPS + 8 IDR packets (initial 4 + keyframe 4), got {len(sim.emitted_packets)}"

        spspps_flag, spspps_pkt = sim.emitted_packets[0]
        idr_flag, idr_pkt = sim.emitted_packets[1]
        assert spspps_flag == 1 and len(spspps_pkt) == 37
        assert idr_flag == 0 and idr_pkt[:5] == b"\x00\x00\x00\x01\x65"
        print(f"  -> Emitted Packet #0 (is_sps_pps=1): {len(spspps_pkt)} bytes ({spspps_pkt.hex()[:48]}...)")
        print(f"  -> Emitted Packets #1..#4 (initial 30fps burst) + #5..#8 (after HU keyframe request): {len(idr_pkt):,} bytes each")

        print("\n======================================================================")
        print(" 3. CARPLAY AIRPLAY WIRE CONVERSION (sdDongle::h264_convert_AnnexBHeader2AVCC)")
        print("======================================================================")
        in_ptr = sim.malloc(len(spspps_pkt))
        sim.write_bytes(in_ptr, spspps_pkt)
        out_buf_ptr = sim.malloc(8)
        out_len_ptr = sim.malloc(8)
        avcc_fn = dongle_syms["h264_convert_AnnexBHeader2AVCC"]
        rc = sim.call_func(avcc_fn, in_ptr, len(spspps_pkt), out_buf_ptr, out_len_ptr)
        avcc_addr = sim.r32(out_buf_ptr)
        avcc_len = sim.r32(out_len_ptr)
        assert rc == 0 and avcc_addr != 0 and avcc_len > 0, f"AVCC conversion failed: rc={rc}"
        avcc_bytes = sim.read_bytes(avcc_addr, avcc_len)
        print(f"  sdDongle produced CarPlay port-6030 `avcC` config ({avcc_len} bytes): {avcc_bytes.hex()}")

        # Decode the exact CarPlay AVCC wire packets through ffmpeg H.264 decoder
        mp4_bytes = build_mp4_from_carplay_packets(avcc_bytes, idr_pkt[4:], 1920, 720)
        dist_dir = ROOT / "dist"
        sim_mp4 = dist_dir / "simulated_carplay_stream.mp4"
        sim_frame = dist_dir / "simulated_hu_output.png"
        sim_cabin = dist_dir / "car_simulation_nq5.png"
        sim_mp4.write_bytes(mp4_bytes)

        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(sim_mp4), "-frames:v", "1", str(sim_frame)],
            check=True,
        )
        with Image.open(sim_frame) as dec:
            assert dec.size == (1920, 720), f"Unexpected HU decode size: {dec.size}"
            assert dec.getpixel((10, 10)) == (0, 0, 0), f"Expected pure black background, got {dec.getpixel((10, 10))}"
            assert dec.getpixel((960, 318)) == (255, 255, 255), f"Expected white Kia logo, got {dec.getpixel((960, 318))}"

        render_nq5_cabin_mockup(sim_frame, sim_cabin)
        print(f"\n  [PASS] Kia NQ5 CarPlay AVCC stream decoded cleanly with 0 errors -> {sim_frame}")
        print(f"  [PASS] Rendered Kia Sportage NQ5 cabin simulation -> {sim_cabin}")


if __name__ == "__main__":
    main()
