"""Offline tests for the patch logic. No phone needed:  python -m unittest discover -s tests -v"""
import hashlib
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import pixel6a_cycle_tool as p6  # noqa: E402
import pixel4a_eeprom_patch as p4  # noqa: E402

PHONE_SN = b"TESTSERIAL0001"

# Real fuel-gauge model state (GMSR) read from a Pixel 6a; CRC 0x42 was accepted by the driver.
GMSR_REAL = bytes.fromhex("6a0d0212aa03c0c0b10700250010800580044b01ab05" "42")


def ee_6a(cnhs=0xE078, gmsr=GMSR_REAL, hist_slots=75):
    ee = bytearray(b"\xff" * 1024)
    ee[0:30] = b"13G8230031401XX0000000000\x03\xb0XXX"[:30]
    struct.pack_into("<10H", ee, p6.OFF_BCNT, *([0] * 10))
    ee[p6.OFF_GMSR:p6.OFF_GMSR + 23] = gmsr
    struct.pack_into("<H", ee, p6.OFF_CNHS, cnhs)
    for i in range(hist_slots):
        ee[p6.OFF_HIST + i * 12:p6.OFF_HIST + i * 12 + 12] = bytes([i]) * 12
    ee[p6.OFF_DINF:p6.OFF_DINF + 16] = hashlib.md5(PHONE_SN + bytes(ee[0:30])).digest()
    return ee


def ee_4a():
    ee = bytearray(b"\xff" * 1024)
    ee[0:32] = b"13G8230020501XX0000000T" + bytes([0x03, 0xB0]) + b"XXXXXXX"
    ee[0x20:0x40] = hashlib.sha256(PHONE_SN + bytes(ee[0:32])).digest()
    return ee


class Pixel6a(unittest.TestCase):
    def test_crc8_matches_real_driver_vector(self):
        self.assertEqual(p6.crc8(GMSR_REAL[:22]), 0x42)

    def test_zeroed_cycles_without_crc_fix_is_detected(self):
        bad = bytearray(GMSR_REAL)
        bad[6:8] = b"\x00\x00"                      # what the first manual attempt did
        self.assertFalse(p6.gmsr_crc_ok(ee_6a(gmsr=bytes(bad))))
        self.assertEqual(p6.crc8(bad[:22]), 0x47)  # the value the driver would have needed

    def test_cnhs_decoding_matches_observed_phones(self):
        self.assertEqual(p6.cnhs_to_cycle_count(0xE078), 1149)  # old pack: bit15 -> +655
        self.assertEqual(p6.cnhs_to_cycle_count(0xE074), 1149)  # pristine backup
        self.assertEqual(p6.cnhs_to_cycle_count(0x0006), 0)     # brand-new pack after install
        self.assertEqual(p6.cnhs_to_cycle_count(0xFFFF), 0)     # blank EEPROM

    def test_reset_to_zero_changes_only_cnhs_gmsr(self):
        ee = ee_6a()
        new, reg = p6.plan_reset(ee, 0)
        self.assertEqual(reg, 0)
        changed = set(p6.diff(ee, new))
        self.assertTrue(changed <= {0x48, 0x49, 0x58, 0x5A, 0x5B})
        d = p6.decode(new)
        self.assertEqual(d["cycle_count_after_boot"], 0)
        self.assertFalse(d["cnhs_overflow"])
        self.assertTrue(d["gmsr_crc_ok"])

    def test_reset_to_n(self):
        new, reg = p6.plan_reset(ee_6a(), 123)
        self.assertEqual(reg, 12300)
        self.assertEqual(p6.decode(new)["cycle_count_after_boot"], 123)
        self.assertTrue(p6.gmsr_crc_ok(new))

    def test_reset_rejects_out_of_range(self):
        for n in (-1, 655, 1000):
            with self.assertRaises(ValueError):
                p6.plan_reset(ee_6a(), n)

    def test_blank_gmsr_left_alone(self):
        ee = ee_6a(gmsr=b"\xff" * 23)
        new, _ = p6.plan_reset(ee, 0)
        self.assertEqual(new[p6.OFF_GMSR:p6.OFF_GMSR + 23], b"\xff" * 23)

    def test_restore_round_trip(self):
        orig = ee_6a()
        reset, _ = p6.plan_reset(orig, 0)
        back, reg = p6.plan_restore(reset, orig)
        self.assertEqual(bytes(back), bytes(orig))
        self.assertEqual(reg, (0xE078 << 1) & 0xFFFF)

    def test_pairing(self):
        ee = ee_6a()
        self.assertTrue(p6.paired_to(ee, PHONE_SN))
        self.assertFalse(p6.paired_to(ee, b"OTHERPHONE0001"))  # "recycled battery" case

    def test_history_count(self):
        self.assertEqual(p6.decode(ee_6a(hist_slots=75))["history_slots_used"], 75)
        self.assertEqual(p6.decode(ee_6a(hist_slots=0))["history_slots_used"], 0)


class Pixel4a(unittest.TestCase):
    def test_original_is_throttled(self):
        d = p4.decode(ee_4a(), PHONE_SN)
        self.assertTrue(d["throttled"])
        self.assertEqual(d["qg_profile"], "LSN (3.95 V)")
        self.assertTrue(d["paired"])

    def test_patch(self):
        ee = ee_4a()
        new = p4.plan_patch(ee, PHONE_SN)
        d = p4.decode(new, PHONE_SN)
        self.assertFalse(d["throttled"])
        self.assertEqual(d["vendor_code"], 2)
        self.assertEqual(d["part_number"], "8230015901")
        self.assertEqual(d["qg_profile"], "ATL (4.45 V)")
        self.assertTrue(d["paired"])
        changed = set(p4.diff(ee, new))
        allowed = {0x08, 0x09, 0x0A, 0x17} | set(range(0x20, 0x40))
        self.assertTrue(changed <= allowed, sorted(changed - allowed))
        self.assertTrue({0x08, 0x09, 0x0A, 0x17} <= changed)
        self.assertEqual(new[0x40:], ee[0x40:])  # nothing past the pairing block

    def test_patch_is_idempotent(self):
        once = p4.plan_patch(ee_4a(), PHONE_SN)
        self.assertEqual(p4.diff(once, p4.plan_patch(once, PHONE_SN)), {})

    def test_restore_round_trip(self):
        orig = ee_4a()
        back = p4.plan_restore(p4.plan_patch(orig, PHONE_SN), orig, PHONE_SN)
        self.assertEqual(bytes(back), bytes(orig))


if __name__ == "__main__":
    unittest.main()
