# Bluetooth Dual-Boot Key Sync

Sync Bluetooth pairing keys from Windows to Fedora so your devices work on both OSes without re-pairing.

Supports BLE (Bluetooth Low Energy) and Classic Bluetooth devices. Auto-detects your Windows partition, scans the registry for paired devices, and cross-references them with Fedora's BlueZ database.

## Prerequisites

```bash
sudo dnf install python3-hivex
```

Your Windows partition must be mounted (Fedora auto-mounts it under `/run/media/` when you open it in Files).

## Usage

### Scan — see what's available

```
$ python3 sync-bt-keys.py --scan

Windows hive: /run/media/user/0000000000000000/Windows/System32/config/SYSTEM

Adapter: 14:75:5B:D2:D1:55

   1. [    BLE]  D2:24:25:75:0E:82  Logi M650 L                     ready
   2. [    BLE]  F2:D4:12:9F:22:9A  Designer Compact Keyboard       MAC differs (Fedora: F2:D4:12:9E:23:9A)
   3. [Classic]  70:26:05:3B:F0:86  (unknown)                       no Fedora match
   4. [Classic]  AC:BF:71:0D:46:32  (unknown)                       no Fedora match
```

- **ready** — exact MAC match, can sync immediately
- **MAC differs** — same device with a different BLE random address; the script will rename the Fedora entry to match
- **no Fedora match** — device exists in Windows but was never paired in Fedora; pair it in Fedora first, then sync

### Sync — apply the keys

```
$ sudo python3 sync-bt-keys.py

Windows hive: /run/media/user/0000000000000000/Windows/System32/config/SYSTEM

Adapter: 14:75:5B:D2:D1:55

   1. [    BLE]  D2:24:25:75:0E:82  Logi M650 L                     ready
   2. [    BLE]  F2:D4:12:9F:22:9A  Designer Compact Keyboard       MAC differs (Fedora: F2:D4:12:9E:23:9A)

Select devices to sync (1,2 or 'all'): all

The following devices have different MACs and will be renamed:
  Designer Compact Keyboard: F2:D4:12:9E:23:9A -> F2:D4:12:9F:22:9A
Proceed? [y/N]: y

Stopping bluetooth...

Syncing Logi M650 L (D2:24:25:75:0E:82)...
  Updated /var/lib/bluetooth/14:75:5B:D2:D1:55/D2:24:25:75:0E:82/info

Syncing Designer Compact Keyboard (F2:D4:12:9F:22:9A)...
  Renamed F2:D4:12:9E:23:9A/ -> F2:D4:12:9F:22:9A/
  Updated /var/lib/bluetooth/14:75:5B:D2:D1:55/F2:D4:12:9F:22:9A/info

Starting bluetooth...
Done. Move/click your devices to wake them.
```

You can also select individual devices: `1`, `2`, or `1,2`.

### Dry run — preview without changes

```
$ sudo python3 sync-bt-keys.py --dry-run
```

Shows exactly what would be written without modifying any files.

## Typical workflow

1. Re-pair the device in Windows (e.g. after using it with another system)
2. Boot into Fedora
3. Mount the Windows partition (open it in Files)
4. Run `sudo python3 ~/bluetooth-debugging/sync-bt-keys.py`
5. Select the device(s) and confirm

## How it works

Windows stores BLE pairing keys (LTK, IRK, EDIV, ERand) in the SYSTEM registry hive. The script reads these directly from the mounted NTFS partition using `python3-hivex`, then writes them into BlueZ's config files under `/var/lib/bluetooth/`.

For BLE devices, it updates `[LongTermKey]`, `[PeripheralLongTermKey]`, `[SlaveLongTermKey]`, and `[IdentityResolvingKey]`. For Classic devices, it updates `[LinkKey]`.

The original info files are backed up as `info.bak` before any changes.

## Troubleshooting

**Device doesn't connect after sync** — move/click the device to wake it. If it still doesn't connect:
```bash
echo -e "connect <MAC>\nquit" | bluetoothctl
```

**"No mounted Windows partition found"** — open the Windows drive in Nautilus/Files first, or mount manually:
```bash
sudo mount /dev/nvme0n1p3 /mnt
# then pass the hive path or symlink it
```

**Device shows "no Fedora match"** — pair the device in Fedora first (via GNOME Settings > Bluetooth), then re-run the script.
