# Pixel 6a & Pixel 4a: battery throttling after a battery replacement

Google added a "Battery Performance Program" throttle to the **Pixel 6a** and **Pixel 4a** that lowers the maximum charge voltage. Many people find their phone still throttled after replacing the battery. This repository explains **why**, using the kernel driver source and readings from real phones. It also shows how each phone was fixed, and includes the tools used.

> ## ⚠️ DISCLAIMER: USE AT YOUR OWN RISK
>
> Everything here is shared **for educational and research purposes only**. **You use it entirely at your own risk.**
> **The author is not responsible for any damage** to your phone, battery, data, warranty or property, or for any injury, fire or other loss caused by following this process or using these tools.
>
> - Google added these limits because aging Pixel 6a/4a batteries can **overheat or swell**. Removing a limit makes the phone charge to full voltage again. **Only do it with a new or healthy battery** whose label says it is rated for **4.45 V**. Never do it with an old, swollen or unknown cell.
> - Lithium-ion batteries can catch fire. Watch the temperature during the first charges, and stop if the phone gets hot or the battery swells.
> - Unlocking the bootloader **erases all data**. Rooting can break banking and payment apps until you return to stock and relock.
> - Writing the wrong bytes to a battery EEPROM or the fuel gauge can confuse battery management. **Always keep the backups** the tools make.
> - The tools and documentation are provided **"AS IS", without warranty of any kind**.
> - Changing your battery's settings bypasses safety limits that Google added. Check your local rules and warranty terms before you do it.

---

## TL;DR

| | **Pixel 6a** (`bluejay`) | **Pixel 4a** (`sunfish`) |
| --- | --- | --- |
| **The throttle** | Once `cycle_count` ≥ **400**: charge voltage cut by **400 mV** (4.45 → 4.05 V), reported capacity cut to 80% | If the battery's ID chip says **"LSN" cell**: max **3.95 V**, about 770 mA charge current, health shown as "Dead" |
| **What triggers it** | The cycle count | The battery's identity (EEPROM part number + vendor byte). **Not** the cycle count. |
| **Where the cycle count is stored** | In an EEPROM **inside the battery pack** | In PMIC memory (SDAM) **on the phone's main board** |
| **Does a fresh battery reset the cycle count to 0?** | ✅ **YES, automatically.** A genuinely new pack has a blank EEPROM. If the count did *not* drop to ~0 after a swap, the "new" battery is a **used or recycled pack**. | ❌ **NO.** The count stays on the board (952 in our case). That's harmless: it doesn't cause the 4a throttle. |
| **Fix we used (verified)** | Installed a **brand-new genuine battery**. No root, no edits. | **Patched 36 bytes in the battery's EEPROM**, then returned the phone to stock and relocked. Works on a clean phone. |
| Details | [docs/pixel-6a.md](docs/pixel-6a.md) | [docs/pixel-4a.md](docs/pixel-4a.md) |

---

## Pixel 6a: if the cycle count didn't reset after a battery swap

**Key fact:** the Pixel 6a keeps the cycle counter (`CNHS`), the battery history and the manufacturing date in a small EEPROM chip **inside the battery pack**. The phone copies the counter into its fuel gauge at every boot.

- **New genuine battery:** the EEPROM is blank, so the count **starts at 0 automatically** and the throttle switches off. *Verified:* the count went from 1149 to **0**, and the charge voltage went from 4.05 V back to **4.45 V**.
- **Used or "refurbished" battery:** it carries its previous phone's count with it. In our case two "genuine replacements" both reported 1149 cycles. The EEPROM pairing hash proved the pack had been **paired to a different phone**, and it was made in 2022.

### Check your battery (no root needed)

```bash
adb shell cat /sys/class/power_supply/battery/cycle_count            # ~0 on a genuinely new pack
adb shell cat /sys/class/power_supply/battery/pairing_state          # 1 = paired to THIS phone, -2 = came from another phone
adb shell cat /sys/class/power_supply/battery/manufacturing_date     # Unix time; old date = old pack
adb shell cat /sys/class/power_supply/battery/aafv_offset            # 400000 = 400 mV voltage cut is active
```

`pairing_state = -2` right after a swap means you were sold a **used** pack. Ask for a new one.

### Fix options

1. **Recommended: install a brand-new genuine battery.** Nothing else to do. ✔ Tested.
2. **Advanced (root needed, NOT tested on a phone):** `tools/pixel6a_cycle_tool.py reset` sets the pack's counter to 0. It was built from the driver source and only dry-run checked. The real fix in this project was option 1. If the cell is actually old, this removes the overheating protection. See [docs/pixel-6a.md §5](docs/pixel-6a.md#5-reset-tool-dry-run-only).
3. **Do NOT wipe `/mnt/vendor/persist`.** It holds no cycle data (only two 1-byte "defender" timers), and it contains camera, sensor and modem calibration data that can't be recreated.

---

## Pixel 4a: if capacity dropped after a battery replacement

The Jan-2025 build `TQ3A.230805.001.S2` checks **byte `0x17` of the battery's EEPROM**. If it is `3` ("LSN"), the phone switches to a limited 3.95 V charging profile. The fuel gauge also chooses its profile by the EEPROM **part number**, and the LSN profile (`8230020501`) was changed to 3.95 V as well. Replacement packs often carry a copied LSN identity, so they get throttled to roughly **half their capacity**.

**Fix (tested):** change the identity in the battery EEPROM:

| Offset | Before | After | Effect |
| --- | --- | --- | --- |
| `0x08–0x0A` (part number) | `8230020501` (LSN) | `8230015901` (ATL) | The fuel gauge loads its 4.45 V profile |
| `0x17` (vendor code) | `03` | `02` (neutral) | No 3.95 V switch; health "Good" instead of "Dead" |
| `0x20–0x3F` (pairing hash) | old | SHA256(phone serial + new info) | Still paired to the phone |

Result on the phone: max voltage 3.95 → **4.45 V**, charge current 770 → **3080 mA**, health Dead → **Good**, and the battery percentage became correct. Because the change lives **in the battery**, it keeps working after unrooting, relocking and factory resets. The phone can then be returned to a **clean, locked, stock** state for banking apps.

The full step-by-step procedure (unlock → root → patch → flash stock boot → relock) is in [docs/pixel-4a.md](docs/pixel-4a.md#5-step-by-step-procedure).

---

## Repository layout

```
README.md                  this overview
docs/pixel-6a.md           6a: driver analysis, EEPROM map, why earlier attempts failed, results
docs/pixel-4a.md           4a: root procedure, throttle analysis, EEPROM patch, results, return to stock
tools/pixel6a_cycle_tool.py    status | backup | decode | reset | restore   (6a)
tools/pixel4a_eeprom_patch.py  status | decode | patch | restore            (4a)
tests/test_tools.py        offline unit tests for all byte-patch logic (no phone needed)
```

**Not included (git-ignored):** factory images, boot images, the Magisk APK, `platform-tools`, and every EEPROM dump or log. Dumps contain phone and battery serial numbers. Get firmware from <https://developers.google.com/android/images> and platform-tools from <https://developer.android.com/tools/releases/platform-tools>.

## Requirements and usage

- Python 3.8+ (standard library only).
- Android platform-tools. Put them in `./platform-tools/`, add them to `PATH`, or set `ADB=/path/to/adb`. With several phones connected, set `ANDROID_SERIAL`.
- Root (Magisk or KernelSU) for anything that reads or writes the EEPROM. `status` works partly without root.

```bash
python -m unittest discover -s tests -v                 # offline tests

python tools/pixel6a_cycle_tool.py status               # Pixel 6a overview
python tools/pixel6a_cycle_tool.py decode dump.bin      # decode an EEPROM dump offline

python tools/pixel4a_eeprom_patch.py status             # Pixel 4a overview
python tools/pixel4a_eeprom_patch.py patch              # [root] backup + patch + verify, then reboot
python tools/pixel4a_eeprom_patch.py restore backup.bin # [root] undo
```

Backups are written to `private/backups/<device>/`, which git ignores.

## Tested on

| Phone | Build | Kernel | Root used |
| --- | --- | --- | --- |
| Pixel 6a | Android 17 `CP3A.261005.002.A1` | 6.1.162-android14-11 | KernelSU (temporary, bootloader stayed locked) |
| Pixel 4a | Android 13 `TQ3A.230805.001.S2` | 4.14.302 | Magisk v31.0 (removed afterwards, bootloader relocked) |

## Source references

- Pixel 6a driver: `kernel/google-modules/bms`, branch `android-gs-bluejay-6.1-android16`, files `google_battery.c`, `max1720x_battery.c`, `max_m5.c` and `google_eeprom.c`. <https://android.googlesource.com/kernel/google-modules/bms>
- Pixel 4a kernel: `kernel/msm`, branch `android-msm-sunfish-4.14-android13-qpr3`, commits `656b9f05d057`, `5cc110dae46b`, `8b185fdefab2`, `fcc44abef860`, `bee81379ae5e` and `c6d66c401d23`. <https://android.googlesource.com/kernel/msm>
