#!/usr/bin/env python3
"""
Pixel 6a (bluejay) battery cycle-count tool. Runs on a PC and drives the phone over adb.

  status                         read-only overview (works without root; more with root)
  backup                         save battery EEPROM + fuel-gauge registers to private/backups/pixel-6a/
  decode FILE                    decode an EEPROM dump offline (no phone needed)
  reset [--cycles N] [--reboot]  set the battery-pack cycle counter to N (default 0, N < 655)   [ROOT]
  restore FILE [--reboot]        put CNHS/GMSR/BCNT/FCRU back from a backup                     [ROOT]

How the reset works (verified against kernel/google-modules/bms, android-gs-bluejay-6.1-android16):
  1. FG max77759 register 0x17 (Cycles) := N*100. Done FIRST so the driver stops re-saving the old count.
  2. EEPROM CNHS @0x5A := (N*100)>>1 with bit 15 clear (bit 15 = "+655 cycles" overflow flag).
  3. EEPROM GMSR.cycles @0x48 := N*100 and the GMSR CRC8 @0x58 recomputed.
  4. Reboot: the driver restores cycle_count from CNHS at probe and caches it while running.

NOTE: `reset` was only dry-run tested (patch computed and checked, never written on a phone).
The fix actually used and verified on a Pixel 6a was installing a brand-new battery, whose
blank EEPROM makes the count start at 0 automatically.

EEPROM layout (google_eeprom.c):
  0x00 MINF(30)  0x17 BRID(cell vendor)  0x2E BCNT(10x u16)  0x42 GMSR(23, CRC8 poly 0x07 init 0xFF)
  0x5A CNHS(2)  0x5E HIST(75 x 12)  0x3E2 FCRU(2)  0x3E5 AYMD(3)  0x3EE DINF(16, MD5 pairing)
"""
import argparse
import datetime
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKUPS = os.path.join(ROOT, "private", "backups", "pixel-6a")

NV = "/sys/bus/nvmem/devices/8-00500/nvmem"
FG_BUS, FG_ADDR, FG_CYCLES = 12, 0x36, 0x17
BAT = "/sys/class/power_supply/battery"
TMP = "/data/local/tmp"

OFF_MINF, LEN_MINF = 0x00, 30
OFF_BRID = 0x17
OFF_BCNT, LEN_BCNT = 0x2E, 20
OFF_GMSR, LEN_GMSR = 0x42, 23
OFF_CNHS = 0x5A
OFF_HIST, HIST_LEN, HIST_CNT = 0x5E, 12, 75
OFF_FCRU = 0x3E2
OFF_DINF, LEN_DINF = 0x3EE, 16
CC_OVERFLOW = 0x8000
CC_RESET = 655
GMSR_NAMES = ("rcomp0", "tempco", "fullcaprep", "cycles", "fullcapnom",
              "qr00", "qr10", "qr20", "qr30", "cv_mixcap", "halftime")


# ============================================================ pure functions (unit-tested)
def crc8(data, poly=0x07, init=0xFF):
    """CRC-8 MSB-first, as linux crc8_populate_msb(poly 0x07) + CRC8_INIT_VALUE 0xFF (max_m5.c)."""
    c = init
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c


def cnhs_to_cycle_count(cnhs):
    """Cycle count the driver will report after boot for a given CNHS value (max1720x_restore_battery_cycle)."""
    if cnhs == 0xFFFF:                       # empty EEPROM: driver saves the gauge register instead
        return 0
    reg = (cnhs << 1) & 0xFFFF
    return (reg + 50) // 100 + (CC_RESET if cnhs & CC_OVERFLOW else 0)


def gmsr_crc_ok(ee):
    g = bytes(ee[OFF_GMSR:OFF_GMSR + LEN_GMSR])
    return g == b"\xff" * LEN_GMSR or crc8(g[:22]) == g[22]


def decode(ee):
    cnhs = struct.unpack_from("<H", ee, OFF_CNHS)[0]
    gmsr = struct.unpack_from("<11H", ee, OFF_GMSR)
    hist_used = sum(1 for i in range(HIST_CNT)
                    if ee[OFF_HIST + i * HIST_LEN:OFF_HIST + i * HIST_LEN + 4] != b"\xff" * 4)
    return {
        "pack_serial": bytes(ee[0:23]).decode("ascii", "replace"),
        "vendor_code": ee[OFF_BRID],
        "cnhs": cnhs,
        "cnhs_overflow": cnhs != 0xFFFF and bool(cnhs & CC_OVERFLOW),
        "cycle_count_after_boot": cnhs_to_cycle_count(cnhs),
        "bcnt": struct.unpack_from("<10H", ee, OFF_BCNT),
        "gmsr": dict(zip(GMSR_NAMES, gmsr)),
        "gmsr_crc_ok": gmsr_crc_ok(ee),
        "history_slots_used": hist_used,
        "fcru": struct.unpack_from("<H", ee, OFF_FCRU)[0],
        "dinf": bytes(ee[OFF_DINF:OFF_DINF + LEN_DINF]),
    }


def paired_to(ee, phone_serial):
    """google_battery: DINF = MD5(phone serial + MINF[30])."""
    return hashlib.md5(phone_serial + bytes(ee[OFF_MINF:OFF_MINF + LEN_MINF])).digest() == bytes(ee[OFF_DINF:OFF_DINF + LEN_DINF])


def plan_reset(ee, cycles):
    """Return (new_eeprom, fg_register_value) for a reset to `cycles`."""
    if not 0 <= cycles < CC_RESET:
        raise ValueError("cycles must be 0..654")
    reg = cycles * 100
    new = bytearray(ee)
    struct.pack_into("<H", new, OFF_CNHS, reg >> 1)
    if bytes(ee[OFF_GMSR:OFF_GMSR + LEN_GMSR]) != b"\xff" * LEN_GMSR:
        struct.pack_into("<H", new, OFF_GMSR + 6, reg)
        new[OFF_GMSR + 22] = crc8(new[OFF_GMSR:OFF_GMSR + 22])
    return new, reg


def plan_restore(current, backup):
    """Copy BCNT, GMSR, CNHS, FCRU from a backup. Returns (new_eeprom, fg_register_value)."""
    new = bytearray(current)
    for off, ln in ((OFF_BCNT, LEN_BCNT), (OFF_GMSR, LEN_GMSR), (OFF_CNHS, 2), (OFF_FCRU, 2)):
        new[off:off + ln] = backup[off:off + ln]
    cnhs = struct.unpack_from("<H", backup, OFF_CNHS)[0]
    return new, (0 if cnhs == 0xFFFF else (cnhs << 1) & 0xFFFF)


def diff(old, new):
    return {i: new[i] for i in range(len(new)) if new[i] != old[i]}


# ============================================================ adb helpers
def find_adb():
    for c in (os.environ.get("ADB"),
              os.path.join(ROOT, "platform-tools", "adb.exe" if os.name == "nt" else "adb"),
              shutil.which("adb")):
        if c and os.path.exists(c):
            return c
    sys.exit("adb not found: install Android platform-tools (put it in ./platform-tools or PATH, or set ADB=)")


def adb(*args, check=True):
    r = subprocess.run([find_adb(), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("adb %s failed: %s %s" % (" ".join(args), r.stdout, r.stderr))
    return r.stdout


def sh(cmd):
    return adb("shell", cmd, check=False).strip()


def su(script):
    """Run a shell script as root on the phone (pushed as a file to avoid quoting problems)."""
    fd, local = tempfile.mkstemp(suffix=".sh")
    with os.fdopen(fd, "w", newline="\n") as f:
        f.write(script)
    try:
        adb("push", local, TMP + "/p6a_tool.sh")
    finally:
        os.unlink(local)
    out = adb("shell", "su -c 'sh %s/p6a_tool.sh'" % TMP, check=False)
    sh("rm -f %s/p6a_tool.sh" % TMP)
    return out.strip()


def have_root():
    return "uid=0" in sh("su -c id 2>/dev/null")


def pull_eeprom():
    if "OK" not in su("cat %s > %s/p6a_ee.bin && chmod 644 %s/p6a_ee.bin && echo OK" % (NV, TMP, TMP)):
        raise RuntimeError("cannot read EEPROM (root?)")
    fd, local = tempfile.mkstemp(suffix=".bin")
    os.close(fd)
    try:
        adb("pull", TMP + "/p6a_ee.bin", local)
        data = open(local, "rb").read()
    finally:
        os.unlink(local)
        sh("rm -f %s/p6a_ee.bin" % TMP)
    if len(data) != 1024:
        raise RuntimeError("EEPROM read returned %d bytes" % len(data))
    return data


def fg_reg_cycles():
    out = su("grep '^17:' /sys/class/power_supply/maxfg/registers_dump")
    try:
        return int(out.split(":")[1], 16)
    except (IndexError, ValueError):
        return None


def set_fg_reg_cycles(val):
    su("i2cset -f -y %d 0x%02x 0x%02x 0x%04x w" % (FG_BUS, FG_ADDR, FG_CYCLES, val))
    got = fg_reg_cycles()
    if got is None or abs(got - val) > 2:  # the gauge may tick 1 LSB (0.01 cycle) meanwhile
        raise RuntimeError("FG Cycles register write failed: wanted 0x%04x got %s" % (val, got))
    return got


def write_bytes(changes):
    """Write {offset: byte} to the EEPROM, byte-granular (dd seek, conv=notrunc)."""
    if not changes:
        return
    lines = ["NV=%s" % NV]
    for off, val in sorted(changes.items()):
        lines.append("printf '\\%03o' | dd of=$NV bs=1 seek=%d conv=notrunc 2>/dev/null || echo FAIL" % (val, off))
    out = su("\n".join(lines) + "\n")
    if "FAIL" in out:
        raise RuntimeError("EEPROM write failed: %s" % out)


def verify(changes):
    after = pull_eeprom()
    bad = [hex(o) for o, v in changes.items() if after[o] != v]
    if bad:
        raise RuntimeError("VERIFY FAILED at %s" % bad)
    return after


def ts():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


# ============================================================ commands
def print_decoded(d):
    print("  pack serial (prefix)     %s..." % d["pack_serial"][:13])
    print("  vendor code @0x17        %d (%s)" % (d["vendor_code"], {1: "ATL", 3: "LSN"}.get(d["vendor_code"], "?")))
    print("  CNHS @0x5A               0x%04x  overflow(+655)=%s  -> cycle_count %d after boot"
          % (d["cnhs"], d["cnhs_overflow"], d["cycle_count_after_boot"]))
    print("  GMSR cycles / CRC ok     0x%04x / %s" % (d["gmsr"]["cycles"], d["gmsr_crc_ok"]))
    print("  BCNT (cycle_counts)      %s" % (d["bcnt"],))
    print("  history slots used       %d / %d" % (d["history_slots_used"], HIST_CNT))
    print("  FCRU @0x3E2              %d" % d["fcru"])


def cmd_decode(a):
    ee = open(a.file, "rb").read()
    print(a.file)
    print_decoded(decode(ee))


def cmd_status(_):
    for node in ("cycle_count", "constant_charge_voltage", "charge_full", "charge_full_design",
                 "health_index", "aafv_offset", "pairing_state", "manufacturing_date", "temp"):
        print("  %-26s %s" % (node, sh("cat %s/%s 2>&1" % (BAT, node))))
    if not have_root():
        print("(no root: EEPROM / fuel-gauge details skipped)")
        return
    ee = pull_eeprom()
    d = decode(ee)
    print("battery EEPROM:")
    print_decoded(d)
    print("  paired to this phone     %s" % paired_to(ee, sh("getprop ro.serialno").encode()))
    reg = fg_reg_cycles()
    print("FG register 0x17           %s" % ("0x%04x (%.2f cycles)" % (reg, reg / 100) if reg is not None else "?"))
    log = su("cat /dev/logbuffer_bd 2>/dev/null | grep -E 'AAFV|AACR' | tail -2")
    if log:
        print("driver log:\n  " + log.replace("\n", "\n  "))


def cmd_backup(_):
    os.makedirs(BACKUPS, exist_ok=True)
    t = ts()
    ee = pull_eeprom()
    p = os.path.join(BACKUPS, "%s_eeprom.bin" % t)
    open(p, "wb").write(ee)
    with open(os.path.join(BACKUPS, "%s_fg_registers.txt" % t), "w") as f:
        f.write(su("cat /sys/class/power_supply/maxfg/registers_dump") + "\n")
    print("saved", p)
    return p, ee


def preflight():
    if sh("getprop ro.product.device") != "bluejay":
        sys.exit("not a Pixel 6a (bluejay)")
    if not have_root():
        sys.exit("root (su) is required")


def finish(do_reboot):
    if do_reboot:
        print("Rebooting...")
        sh("su -c 'sync; svc power reboot || reboot'")
    else:
        print("Reboot the phone to apply (the running driver caches the old count).")


def cmd_reset(a):
    preflight()
    bk, before = cmd_backup(a)
    print("before: cycle_count after boot would be %d, FG 0x17=0x%04x"
          % (decode(before)["cycle_count_after_boot"], fg_reg_cycles()))
    _, reg = plan_reset(before, a.cycles)
    print("FG Cycles register 0x17 := 0x%04x (read back 0x%04x)" % (reg, set_fg_reg_cycles(reg)))
    ee = pull_eeprom()                      # re-read: the driver may have written since the backup
    new, _ = plan_reset(ee, a.cycles)
    changes = diff(ee, new)
    print("EEPROM changes:", ", ".join("0x%03x:%02x->%02x" % (o, ee[o], v) for o, v in sorted(changes.items())) or "none")
    write_bytes(changes)
    after = verify(changes)
    d = decode(after)
    print("after: cycle_count after boot %d, GMSR CRC ok %s. Undo: restore %s"
          % (d["cycle_count_after_boot"], d["gmsr_crc_ok"], bk))
    finish(a.reboot)


def cmd_restore(a):
    src = open(a.file, "rb").read()
    if len(src) != 1024:
        sys.exit("backup must be 1024 bytes")
    preflight()
    cmd_backup(a)
    ee = pull_eeprom()
    new, reg = plan_restore(ee, src)
    print("FG Cycles register 0x17 := 0x%04x (read back 0x%04x)" % (reg, set_fg_reg_cycles(reg)))
    changes = diff(ee, new)
    write_bytes(changes)
    verify(changes)
    print("restored %d bytes -> cycle_count %d after boot" % (len(changes), cnhs_to_cycle_count(struct.unpack_from("<H", new, OFF_CNHS)[0])))
    finish(a.reboot)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("status")
    s.add_parser("backup")
    s.add_parser("decode").add_argument("file")
    r = s.add_parser("reset")
    r.add_argument("--cycles", type=int, default=0)
    r.add_argument("--reboot", action="store_true")
    r = s.add_parser("restore")
    r.add_argument("file")
    r.add_argument("--reboot", action="store_true")
    a = p.parse_args()
    {"status": cmd_status, "backup": cmd_backup, "decode": cmd_decode,
     "reset": cmd_reset, "restore": cmd_restore}[a.cmd](a)


if __name__ == "__main__":
    main()
