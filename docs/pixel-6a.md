# Pixel 6a (bluejay): cycle count, throttle and battery replacement

> ⚠️ **At your own risk.** See the disclaimer in the [README](../README.md). The author is not responsible for any damage.

**Test phone:** Pixel 6a, Android 17 `CP3A.261005.002.A1`, kernel `6.1.162-android14-11`. Bootloader **locked** (verified boot `green`), with temporary KernelSU root. Serial numbers are redacted throughout.

## 1. Symptom

After two "genuine" battery replacements, the phone still reported **1149 cycles**, and the battery drained fast.

| Node (`/sys/class/power_supply/...`) | Value | Meaning |
| --- | --- | --- |
| `battery/cycle_count` | **1149** | — |
| `battery/constant_charge_voltage` | **4050000** | Charging stops at 4.05 V instead of 4.45 V |
| `battery/aafv_offset` | **400000** | A 400 mV cut is active |
| `maxfg/full_cap_rep` | 1876000 | Only about **1.9 Ah usable** out of 4.4 Ah |

The phone's kernel log confirms it:

```
AAFV: cc:1149, st:0, oo:0, of:0->400000                <- 400 mV charge-voltage cut
AACR: cc:1149 ... capacity:4306->3444                  <- reported capacity cut to 80 %
max1720x_aafv_update with cycle_count:1149 fullsoc:50% voffset:400mV
```

## 2. How the throttle works

Google's **Battery Performance Program** (internally "pulsar" / AACP) is pushed by a Google system app through `vendor.google.google_battery-service` into sysfs. The kernel then applies it according to `cycle_count`.

| Setting | Value on the phone | Effect |
| --- | --- | --- |
| `aafv_profile` | `3 <200>:<0>,<399>:<20>,<400>:<400>` | 0 mV cut below 200 cycles, 20 mV at 200–399, **400 mV from 400 cycles** |
| `aacr_cycle_grace`, `aacp_opt_out_cutoff_cycles` | 400, 400 | Reported capacity is cut from 400 cycles, and the opt-out is ignored from then on |
| `persist.vendor.pulsar.opt_out` | 0 | Opt-out property, written to `aacp_opt_out` by `init.gs101.rc` |

Nothing on the phone side (settings, `/data/vendor`, `/mnt/vendor/persist`) stores a cycle count. **The input is the battery's cycle count.**

## 3. Where the cycle count lives

Sources: `kernel/google-modules/bms`, branch `android-gs-bluejay-6.1-android16`. This branch contains the same `aacp_*` code that runs on the phone.

The battery-pack EEPROM is an ST `m24c08` at `i2c-8/0x50`, exposed as `/sys/bus/nvmem/devices/8-00500/nvmem`. Its layout comes from `google_eeprom.c`:

| Offset | Tag | Content |
| --- | --- | --- |
| `0x00` | MINF | Pack serial; the manufacturing date is encoded in it |
| `0x17` | BRID | Cell vendor (1 = ATL, 3 = LSN) |
| `0x2E` | BCNT | 10 × u16 `cycle_counts` buckets |
| `0x42` | GMSR | Saved fuel-gauge model, 22 bytes plus a **CRC-8** (poly 0x07, init 0xFF) at `0x58` |
| **`0x5A`** | **CNHS** | **Persistent cycle counter**: register value / 2. **Bit 15 = "+655 cycles"** |
| `0x5E` | HIST | 75 × 12-byte history slots, one per 10 cycles |
| `0x3E2` | FCRU | Cycle count at the last forced full charge |
| `0x3EE` | DINF | Pairing: **MD5(phone serial + MINF[30])** |

How the driver uses it (`max1720x_battery.c`):

- **At boot**, `max1720x_restore_battery_cycle()` reads CNHS.
  - If bit 15 is set, it adds **655**. The fuel-gauge counter is 16-bit with a resolution of 0.01 cycle, so it rolls over at 655.36 cycles.
  - It writes `CNHS << 1` into the MAX77759 fuel-gauge register **`0x17` (Cycles)**.
  - Example: `0xE078` → `0xC0F0` = 493.9 cycles → + 655 = **1149**.
- **While running**, `max1720x_save_battery_cycle()` copies the register back into CNHS every ~0.02 cycle. It **only ever increases** the value, and `cycle_count` is kept monotonic in RAM.
- With a **blank** CNHS (`0xFFFF`), the driver stores the gauge's own count, which is 0 after a battery swap because the gauge loses power.

### Why the battery swaps didn't reset it

The pairing hash in DINF **did not match** this phone, and the driver reported `pairing_state = -2`. The driver source labels this case `/* recycled battery */`.

- The pack was made **2022-05-26** and had **75/75** history slots filled.
- So both "genuine replacements" were **used packs** that brought their own cycle history with them.

### Why the earlier manual attempts failed

| Attempt | Result | Reason |
| --- | --- | --- |
| Write `cycle_count` or `bd_clear` as shell | Permission denied | The nodes are root-only or read-only |
| `dumpsys batterystats --reset`, `dumpsys battery reset` | No effect | They only reset Android's statistics and test overrides |
| Zero EEPROM `0x48–0x49` | No effect, **and broke the GMSR CRC** | That is only the `cycles` field of the model block, not the counter. A broken CRC means the saved model is rejected after a power loss. |
| Zero EEPROM `0x3E2–0x3E3` | No effect | That is FCRU, not the counter |
| `i2cset ... 0x17 0x0000` | Reverted at boot | The driver restored the register from CNHS |
| `fix_cycle_count` | No effect | It only repairs "misplaced" history slots |
| Wipe `/mnt/vendor/persist` | **Not done, don't do it** | It holds no cycle data, only two 1-byte defender timers, and it contains irreplaceable calibration data |

## 4. ✅ Fix used: a brand-new genuine battery

| | Old (used) pack | **New pack** |
| --- | --- | --- |
| `cycle_count` | 1149 | **0** |
| `pairing_state` | -2 (another phone) | **1** (paired to this phone on first boot) |
| Manufactured | 2022-05-26 | 2022-02-06 (unused old stock) |
| EEPROM history | 75/75 slots | **0/75** (blank) |
| Max charge voltage (`charge_details` aafv) | 4050 mV | **4450 mV** |
| `aafv_offset` | 400000 | **0** |
| `aafv_profile` pushed by Google | `3 …<400>:<400>` | `1 <200>:<0>,<400>:<20>,<600>:<40>,<800>:<60>,<1000>:<80>,<1001>:<130>` (gentle) |

`constant_charge_voltage` reads 4.20 V at mid charge. That is only the **first charging step**: the device tree's `google,chg-cv-limits` sets steps of 4.20 → 4.30 → 4.45 V, so this is not a limit.

**Fresh battery = automatic reset to 0.** No root and no tools needed. Check it with:

```bash
adb shell cat /sys/class/power_supply/battery/cycle_count     # ~0
adb shell cat /sys/class/power_supply/battery/pairing_state   # 1
```

The throttle is designed to **come back** as the new pack ages: a small cut from 200 cycles, larger cuts at 400+.

## 5. Reset tool (dry-run only)

`tools/pixel6a_cycle_tool.py reset [--cycles N] --reboot` needs root. Its steps:

1. Back up the EEPROM and the fuel-gauge registers.
2. Set fuel-gauge register `0x17 := N*100` **first**, so the running driver stops saving the old count.
3. Set CNHS `:= (N*100) >> 1` with bit 15 clear, set the GMSR `cycles` field to N*100, and **recompute the GMSR CRC**.
4. Verify by reading back, then reboot.

For N = 0 on the test pack, the patch was exactly `0x58: 42→47`, `0x5A: 78→00`, `0x5B: e0→00`, plus the register write. The logic is covered by unit tests, **but it was never run on a phone**: the owner installed a new battery instead. Undo with `restore <backup.bin>`.

⚠️ Resetting the count on a genuinely **old** cell removes the overheating protection Google added for exactly that case. Don't do it unless the cell itself is new.

## 6. Re-check after a few cycles

After 3–4 full charges, run `python tools/pixel6a_cycle_tool.py status`. Expect:
- `cycle_count` about equal to the number of full cycles done,
- `charge_full` showing the learned capacity, which moves away from the 4398000 default,
- `aafv_offset 0`,
- `pairing_state 1`,
- a temperature below about 42 °C while fast-charging.
