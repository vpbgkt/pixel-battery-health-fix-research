# Pixel 4a (sunfish): the "LSN" battery limit and the EEPROM fix

> ⚠️ **At your own risk.** See the disclaimer in the [README](../README.md). The author is not responsible for any damage.
> Only do this if your battery's label says **4.45 V** (the same as the original Pixel 4a cell). Unlocking the bootloader **erases all data**.

**Test phone:** Pixel 4a, Android 13 `TQ3A.230805.001.S2` (the final build, which includes the Jan-2025 Battery Performance Program change), kernel `4.14.302-g92e0d94b6cba`. It had a **non-original replacement battery** whose label is rated 4.45 V. Serial numbers are redacted throughout.

## 1. Symptom

| Node (`/sys/class/power_supply/...`) | Value | Meaning |
| --- | --- | --- |
| `bms/voltage_max`, `battery/constant_charge_voltage` | **3950000** | Charging stops at 3.95 V instead of 4.45 V |
| `battery/constant_charge_current` | **770000** | Charge current capped at 770 mA |
| `battery/chg_profile_switch` | **1** | The limited profile is active |
| `battery/health` | **Dead** | Set by the driver; the fuel gauge itself reports Good |
| `bms/battery_type` | `8230020501` | The LSN profile was loaded |
| `battery/cycle_count` | 952 | Carried over from before the battery swap |
| Battery % | **89% at 3.91 V** | Only about 1.45 Ah counted as "full" |

## 2. Root cause: two layers, both keyed on the battery's identity

Source: `kernel/msm`, branch `android-msm-sunfish-4.14-android13-qpr3`. These Oct–Nov 2024 commits are the throttle:

```
656b9f05d057  google_battery: create chg_profile_switch
bee81379ae5e  arm64/dts: sunfish: add secondary charging profile          (3.70/3.80/3.95 V, 1540 mAh)
fcc44abef860  google_battery: set the corresponding health status          (LSN -> "Dead")
8b185fdefab2  google_battery: set float_volt_uv to allow fg report 100% with limit charging table
5cc110dae46b  google_battery: set LSN default limit charge
c6d66c401d23  arm64/dts: sunfish: set LSN battery max voltage to 3.95V
```

**Layer 1: `google_battery` (charging profile).**

```c
if ((int)batt_drv->batt_pack_info[23] != 3) // LSN
        return;
ret = batt_set_chg_profile(batt_drv, true);   // switch to google_debug_chg_profile
```

`batt_pack_info` is the battery EEPROM's 32-byte MINF block, so byte 23 is EEPROM offset **`0x17`**. The same byte makes the driver report health **Dead** (and for ATL packs, byte 23 = 1 with more than 800 cycles shows "Unspecified failure"). Kernel log:

```
[2.133] QG-K: qg_psy_set_property: set float_volt_uv 3950000
[2.133] google_battery: update debug_chg_profile:0 -> 1
[4.065] MSC_LOGIC ... fv=3950000, cc_max=770000
```

**Layer 2: the QG fuel-gauge profile (battery percentage).** `qpnp-qg.c` picks its profile with `of_batterydata_get_best_profile(..., batt_gpn)`. `batt_gpn` is the **part number** stored in the EEPROM at `0x03`. All three profiles use the same 10 kΩ ID resistor, so the part number alone decides:

| Profile | Part number | `qcom,max-voltage-uv` |
| --- | --- | --- |
| `4197910_Google_S5_SWD_ATL_3080mAH` | `8230015901` | 4450000 |
| `4197910_Google_S5_Unknown_3080mAH` | anything else | 4450000 |
| `4255777_Google_S5_SWD_LSN_3080mAH` | `8230020501` | **3950000** |

The fuel gauge does **not** set the charger's voltage (`"Don't set charger in qg, it should set by google_charger"`). But it treats `float_volt_uv` as "100%", so with the LSN profile the percentage is wrong even when charging isn't limited.

**Why the replacement battery was hit:** its EEPROM carries a copied LSN identity: part number `8230020501`, vendor byte `0x03`.

## 3. Where the cycle count lives (and why it didn't reset)

On the 4a, the cycle count is stored in the **PMIC SDAM on the phone's main board** (`qpnp-qg.c`, `qg_store_cycle_count()` → `QG_SDAM_CYCLE_COUNT_OFFSET`), **not in the battery**. So:

- **Replacing the battery does NOT reset the cycle count on a Pixel 4a.** This is unlike the 6a.
- It doesn't matter for this throttle, because the 4a limit is triggered by the battery's identity, not by cycles. With vendor code `02`, the "over 800 cycles" health rule doesn't apply either.

## 4. The fix: patch the battery EEPROM identity

EEPROM: `m24c08` at `i2c-2/0x50`, `/sys/bus/nvmem/devices/2-00500/nvmem`. Layout (from `drivers/misc/eeprom/at24.c`): MINF `0x00`(32), DINF `0x20`(32), CNTB `0x40`, RSOC `0x5C`, HIST `0x60`.

| Offset | Before | After | Why |
| --- | --- | --- | --- |
| `0x08–0x0A` (in the part number at `0x03`) | `8230020501` | `8230015901` | The fuel gauge loads the 4.45 V ATL profile |
| `0x17` | `03` (LSN) | `02` (neutral) | No profile switch and no "Dead". (`01` would show "Unspecified failure" because the board cycle count is over 800.) |
| `0x20–0x3F` (DINF) | SHA256(serial + old MINF) | SHA256(serial + new MINF) | Pairing still passes. On the 4a a mismatch does nothing anyway. |

Only `google_battery` and the EEPROM driver read the pack info; nothing else uses byte `0x17`. That's 36 bytes in total, verified by reading back. The tool is `tools/pixel4a_eeprom_patch.py`, and the original is restored with `restore <backup.bin>`.

### Result

| | Before | After patch (rooted boot) | **After: stock boot, no root** |
| --- | --- | --- | --- |
| `bms/battery_type` | 8230020501 | 8230015901 | 8230015901 |
| `bms/voltage_max` | 3950000 | 4450000 | **4450000** |
| `battery/chg_profile_switch` | 1 | 0 | **0** |
| `battery/constant_charge_current` | 770000 | 3080000 | **3080000** |
| `battery/health` | Dead | Good | **Good** |
| Battery % at the same charge | 89% @ 3.91 V (wrong) | 52% @ 3.78 V | 52% (correct) |

`constant_charge_voltage = 4200000` is only the first charging step. The normal profile steps through 4.20, 4.30, 4.42, 4.43, 4.44 and 4.45 V.

### Alternative for phones that stay rooted (not used here)

Writing `0` to `battery/chg_profile_switch` after each boot (for example from a Magisk `service.sh`) also restores the normal profile and the fuel gauge's 4.45 V. The driver's own `batt_set_chg_profile(false)` does this. It only lasts while the phone is rooted, though, so it doesn't work on a clean, relocked phone.

## 5. Step-by-step procedure

> Every unlock and relock **erases all data**. Back up your phone first.

1. **Prepare.** Enable *Developer options → OEM unlocking* and *USB debugging*. Download the factory image that **exactly matches** your build (`adb shell getprop ro.build.fingerprint`) from <https://developers.google.com/android/images>, plus the Magisk APK.
2. **Make a Magisk-patched boot image.**
   - Extract `boot.img` from the factory image (`image-sunfish-*.zip`).
   - Patch it with the Magisk app.
   - *Check* that the patched image's kernel is identical to the stock one and that its security patch level matches the phone. The tested image had byte-identical kernel sha256, the same 2023-08 patch level, and only the ramdisk differed.
3. **Unlock:** `adb reboot bootloader`, then `fastboot flashing unlock`, then confirm on the phone. The phone wipes and reboots. Set it up again and re-enable USB debugging.
4. **Root:** `adb reboot bootloader`, then `fastboot flash boot_a magisk_patched.img` (use your *active* slot, from `fastboot getvar current-slot`), then `fastboot reboot`.
   - Install the Magisk APK, open it, accept *"Requires additional setup"* (the phone reboots), then grant Shell root.
   - The `fetch:super … FAILED` message from newer fastboot versions is harmless.
5. **Patch the battery:** `python tools/pixel4a_eeprom_patch.py patch`, then reboot. Check with `status`: `chg_profile_switch 0`, `bms/voltage_max 4450000`, health `Good`.
6. **Remove root:** `fastboot flash boot_a <stock boot.img>`. Boot once while still unlocked, and confirm there's no `su` and the battery values still look right.
7. **Relock:** `fastboot flashing lock`, then confirm on the phone. The phone wipes again and boots with verified boot `green`.
   - ⚠️ Only lock after confirming that **stock** firmware boots. Locking with a modified partition can leave a phone that won't boot.
8. **Banking apps:** after setup, turn **USB debugging and Developer options off**. Some banking and UPI apps refuse to run while they're on.
   - The Pixel 4a is end-of-life (last security update in 2023), so apps that require the *strongest* Play Integrity level may still refuse it regardless.
   - The patch stays in the battery and keeps working on the clean phone.

**Status of the test phone:** steps 1–6 were completed and verified. For step 7, `fastboot flashing lock` was sent and accepted. The post-lock check (`ro.boot.flash.locked=1`, `green`, battery values) was **still pending** when this was written.
