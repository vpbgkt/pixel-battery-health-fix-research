#!/usr/bin/env python3
"""
Pixel 4a (sunfish) battery EEPROM patch: removes the TQ3A.230805.001.S2 (Jan 2025) "LSN" limit.

  status                 read-only overview (EEPROM part needs root)
  decode FILE            decode an EEPROM dump offline (no phone needed)
  patch                  backup + write + verify (reboot afterwards)                      [ROOT]
  restore FILE           write a backup's MINF back + recompute pairing (reboot afterwards)  [ROOT]

What `patch` changes in the battery's m24c08 EEPROM (/sys/bus/nvmem/devices/2-00500/nvmem):
  0x03..0x0C  BGPN part number  8230020501 (LSN QG profile, 3.95 V) -> 8230015901 (ATL QG profile, 4.45 V)
  0x17        cell-vendor code  03 (LSN: 3.95 V/770 mA profile switch + health "Dead") -> 02 (neutral)
  0x20..0x3F  DINF pairing      recomputed = SHA256(phone serial + new 32-byte MINF)

Root is needed only while patching. The change lives in the battery, so it survives unrooting,
relocking and factory resets. Tested on a Pixel 4a running TQ3A.230805.001.S2.
With several phones connected, set ANDROID_SERIAL=<serial>.
"""
import datetime
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKUPS = os.path.join(ROOT, "private", "backups", "pixel-4a")
NV = "/sys/bus/nvmem/devices/2-00500/nvmem"
TMP = "/data/local/tmp"
PSY = "/sys/class/power_supply"

OFF_BGPN, LEN_BGPN = 0x03, 10
OFF_VENDOR = 0x17
OFF_MINF, LEN_MINF = 0x00, 32
OFF_DINF, LEN_DINF = 0x20, 32
LSN_GPN, ATL_GPN = b"8230020501", b"8230015901"
VENDOR_ATL, VENDOR_LSN, VENDOR_NEUTRAL = 1, 3, 2


# ============================================================ pure functions (unit-tested)
def pairing_hash(phone_serial, ee):
    """google_battery batt_check_device_sn(): DINF = SHA256(serial + MINF[32])."""
    return hashlib.sha256(phone_serial + bytes(ee[OFF_MINF:OFF_MINF + LEN_MINF])).digest()


def decode(ee, phone_serial=None):
    vendor = ee[OFF_VENDOR]
    return {
        "pack_serial": bytes(ee[0:23]).decode("ascii", "replace"),
        "part_number": bytes(ee[OFF_BGPN:OFF_BGPN + LEN_BGPN]).decode("ascii", "replace"),
        "vendor_code": vendor,
        "throttled": vendor == VENDOR_LSN,
        "qg_profile": {LSN_GPN: "LSN (3.95 V)", ATL_GPN: "ATL (4.45 V)"}.get(
            bytes(ee[OFF_BGPN:OFF_BGPN + LEN_BGPN]), "Unknown (4.45 V)"),
        "paired": None if phone_serial is None else
        pairing_hash(phone_serial, ee) == bytes(ee[OFF_DINF:OFF_DINF + LEN_DINF]),
    }


def plan_patch(ee, phone_serial):
    new = bytearray(ee)
    new[OFF_BGPN:OFF_BGPN + LEN_BGPN] = ATL_GPN
    new[OFF_VENDOR] = VENDOR_NEUTRAL
    new[OFF_DINF:OFF_DINF + LEN_DINF] = pairing_hash(phone_serial, new)
    return new


def plan_restore(ee, backup, phone_serial):
    new = bytearray(ee)
    new[OFF_MINF:OFF_MINF + LEN_MINF] = backup[OFF_MINF:OFF_MINF + LEN_MINF]
    new[OFF_DINF:OFF_DINF + LEN_DINF] = pairing_hash(phone_serial, new)
    return new


def diff(old, new):
    return {i: new[i] for i in range(len(new)) if new[i] != old[i]}


# ============================================================ adb helpers
def find_adb():
    for c in (os.environ.get("ADB"),
              os.path.join(ROOT, "platform-tools", "adb.exe" if os.name == "nt" else "adb"),
              shutil.which("adb")):
        if c and os.path.exists(c):
            return c
    sys.exit("adb not found: install Android platform-tools (./platform-tools, PATH, or ADB=)")


def adb(*a, check=True):
    r = subprocess.run([find_adb(), *a], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError("adb %s: %s%s" % (a, r.stdout, r.stderr))
    return r.stdout.strip()


def su(script):
    fd, p = tempfile.mkstemp(suffix=".sh")
    with os.fdopen(fd, "w", newline="\n") as f:
        f.write(script)
    try:
        adb("push", p, TMP + "/p4a.sh")
    finally:
        os.unlink(p)
    out = adb("shell", "su -c 'sh %s/p4a.sh'" % TMP, check=False)
    adb("shell", "rm -f %s/p4a.sh" % TMP, check=False)
    return out


def have_root():
    return "uid=0" in adb("shell", "su -c id 2>/dev/null", check=False)


def pull():
    su("cat %s > %s/p4a.bin; chmod 644 %s/p4a.bin" % (NV, TMP, TMP))
    fd, p = tempfile.mkstemp(suffix=".bin")
    os.close(fd)
    try:
        adb("pull", TMP + "/p4a.bin", p)
        d = open(p, "rb").read()
    finally:
        os.unlink(p)
        adb("shell", "rm -f %s/p4a.bin" % TMP, check=False)
    if len(d) != 1024:
        raise RuntimeError("EEPROM read %d bytes (root?)" % len(d))
    return bytearray(d)


def write(changes):
    lines = ["NV=%s" % NV]
    for off, val in sorted(changes.items()):
        lines.append("printf '\\%03o' | dd of=$NV bs=1 seek=%d conv=notrunc 2>/dev/null || echo FAIL" % (val, off))
    out = su("\n".join(lines) + "\n")
    if "FAIL" in out:
        raise RuntimeError(out)


def backup(d, tag):
    os.makedirs(BACKUPS, exist_ok=True)
    p = os.path.join(BACKUPS, "eeprom_4a_%s_%s.bin" % (tag, datetime.datetime.now().strftime("%Y%m%d_%H%M%S")))
    open(p, "wb").write(d)
    print("backup:", p)


def show(d):
    print("  part number   %s -> fuel-gauge profile %s" % (d["part_number"], d["qg_profile"]))
    print("  vendor code   %02x %s" % (d["vendor_code"], "(LSN -> 3.95 V limit, health Dead)" if d["throttled"] else ""))
    if d["paired"] is not None:
        print("  pairing       %s" % ("OK (this phone)" if d["paired"] else "mismatch (harmless on 4a)"))


# ============================================================ main
def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "decode":
        show(decode(open(sys.argv[2], "rb").read()))
        return
    if adb("shell", "getprop ro.product.device") != "sunfish":
        sys.exit("not a Pixel 4a (sunfish)")
    for n in ("battery/chg_profile_switch", "battery/constant_charge_current", "bms/voltage_max",
              "bms/battery_type", "battery/health", "battery/cycle_count", "battery/capacity"):
        print("  %-32s %s" % (n, adb("shell", "cat %s/%s" % (PSY, n), check=False)))
    if not have_root():
        if cmd != "status":
            sys.exit("root (su) is required for %s" % cmd)
        print("(no root: EEPROM details skipped)")
        return
    sn = adb("shell", "getprop ro.serialno").encode()
    d = pull()
    if cmd == "status":
        show(decode(d, sn))
        return
    if cmd == "patch":
        backup(d, "before_patch")
        new = plan_patch(d, sn)
    elif cmd == "restore":
        src = open(sys.argv[2], "rb").read()
        backup(d, "before_restore")
        new = plan_restore(d, src, sn)
    else:
        sys.exit(__doc__)
    changes = diff(d, new)
    print("writing %d bytes" % len(changes))
    write(changes)
    after = pull()
    bad = [hex(i) for i, v in changes.items() if after[i] != v]
    if bad:
        sys.exit("VERIFY FAILED at %s" % bad)
    print("verified:")
    show(decode(after, sn))
    print("Reboot the phone to apply.")


if __name__ == "__main__":
    main()
