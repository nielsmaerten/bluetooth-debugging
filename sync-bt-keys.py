#!/usr/bin/env python3
"""
sync-bt-keys.py — Sync Bluetooth pairing keys from Windows to Fedora.

Scans a mounted Windows drive for paired BLE and Classic Bluetooth devices,
cross-references them with Fedora's BlueZ database, and lets you pick which
ones to sync so they work on both OSes without re-pairing.

Usage:
    sudo python3 sync-bt-keys.py              # interactive sync
    sudo python3 sync-bt-keys.py --dry-run     # preview without changes
    python3 sync-bt-keys.py --scan             # just list devices (no sudo)
"""

import argparse
import configparser
import os
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

BLUEZ_BASE = Path("/var/lib/bluetooth")

# Registry type constants
REG_BINARY = 3
REG_DWORD = 4
REG_QWORD = 11


# ── Data types ──────────────────────────────────────────────────────────────

@dataclass
class WinDevice:
    mac: str               # uppercase colon-separated
    device_type: str       # "ble" or "classic"
    keys: dict             # raw extracted key/value pairs


@dataclass
class FedoraDevice:
    mac: str               # uppercase colon-separated
    name: str
    adapter_mac: str
    device_type: str       # "ble" or "classic"
    info_path: Path


@dataclass
class SyncCandidate:
    win: WinDevice
    fedora: FedoraDevice | None = None
    needs_rename: bool = False


# ── Helpers ─────────────────────────────────────────────────────────────────

def reg_to_mac(reg_name: str) -> str:
    """'aabbccddeeff' -> 'AA:BB:CC:DD:EE:FF'"""
    h = reg_name.upper()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))



def find_windows_hive() -> Path:
    """Auto-detect the SYSTEM hive from mounted Windows partitions."""
    media_base = Path("/run/media")
    if not media_base.exists():
        sys.exit("Error: /run/media does not exist")

    candidates = []
    for user_dir in media_base.iterdir():
        for mount in user_dir.iterdir():
            hive = mount / "Windows" / "System32" / "config" / "SYSTEM"
            if hive.exists():
                candidates.append(hive)

    if not candidates:
        sys.exit("Error: No mounted Windows partition found.\n"
                 "Mount your Windows drive first, then retry.")
    if len(candidates) > 1:
        print("Multiple Windows partitions found:")
        for i, c in enumerate(candidates, 1):
            print(f"  {i}. {c}")
        choice = input("Select [1]: ").strip() or "1"
        return candidates[int(choice) - 1]
    return candidates[0]


def bluetoothctl_query(command: str) -> str:
    """Run a bluetoothctl command via stdin pipe (needed for D-Bus connect)."""
    try:
        proc = subprocess.run(
            ["bluetoothctl"],
            input=f"{command}\nquit\n",
            capture_output=True, text=True, timeout=5,
        )
        return proc.stdout
    except Exception:
        return ""


def find_fedora_adapters() -> list[str]:
    """List adapter MACs from BlueZ directory."""
    try:
        return [d.name for d in BLUEZ_BASE.iterdir()
                if d.is_dir() and ":" in d.name]
    except (PermissionError, FileNotFoundError):
        macs = []
        for line in bluetoothctl_query("list").splitlines():
            # "Controller AA:BB:CC:DD:EE:FF hostname"
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "Controller" and ":" in parts[1]:
                macs.append(parts[1])
        return macs


# ── Windows scanning ───────────────────────────────────────────────────────

def scan_windows(hive_path: Path) -> dict[str, list[WinDevice]]:
    """Scan Windows registry for all BT devices, grouped by adapter MAC."""
    try:
        import hivex
    except ImportError:
        sys.exit("Error: python3-hivex not installed.\n"
                 "Run: sudo dnf install python3-hivex")

    h = hivex.Hivex(str(hive_path))
    root = h.root()

    select = h.node_get_child(root, "Select")
    cs_num = h.value_dword(h.node_get_value(select, "Current"))
    cs_name = f"ControlSet{cs_num:03d}"

    node = root
    for part in [cs_name, "Services", "BTHPORT", "Parameters", "Keys"]:
        node = h.node_get_child(node, part)
        if not node:
            sys.exit(f"Error: Registry path not found at ...\\{part}")

    result: dict[str, list[WinDevice]] = {}

    for adapter_node in h.node_children(node):
        adapter_mac = reg_to_mac(h.node_name(adapter_node))
        devices: list[WinDevice] = []

        # BLE devices are child nodes
        for dev_node in h.node_children(adapter_node):
            dev_mac = reg_to_mac(h.node_name(dev_node))
            keys = {}
            for v in h.node_values(dev_node):
                name = h.value_key(v)
                vtype, data = h.value_value(v)
                if vtype == REG_BINARY:
                    keys[name] = data.hex().upper()
                elif vtype == REG_DWORD:
                    keys[name] = struct.unpack("<I", data)[0]
                elif vtype == REG_QWORD:
                    keys[name] = struct.unpack("<Q", data)[0]
            devices.append(WinDevice(mac=dev_mac, device_type="ble", keys=keys))

        # Classic devices are 16-byte values on the adapter node
        for v in h.node_values(adapter_node):
            name = h.value_key(v)
            vtype, data = h.value_value(v)
            if vtype == REG_BINARY and len(data) == 16 and len(name) == 12:
                try:
                    dev_mac = reg_to_mac(name)
                    devices.append(WinDevice(
                        mac=dev_mac, device_type="classic",
                        keys={"LinkKey": data.hex().upper()}
                    ))
                except (ValueError, IndexError):
                    pass

        result[adapter_mac] = devices

    return result


# ── Fedora scanning ────────────────────────────────────────────────────────

def scan_fedora_bluetoothctl() -> list[FedoraDevice]:
    """Fall back to bluetoothctl when /var/lib/bluetooth is not readable."""
    output = bluetoothctl_query("devices")
    if not output:
        return []

    devices = []
    for line in output.splitlines():
        # "Device AA:BB:CC:DD:EE:FF Some Name"
        parts = line.split(maxsplit=2)
        if len(parts) < 3 or parts[0] != "Device":
            continue
        mac = parts[1]
        name = parts[2]
        # We don't know the type without reading the info file; guess BLE
        # for random MACs (first byte has bit 1 set)
        first_byte = int(mac.split(":")[0], 16)
        dtype = "ble" if first_byte & 0x02 else "classic"
        devices.append(FedoraDevice(
            mac=mac, name=name, adapter_mac="",
            device_type=dtype,
            info_path=BLUEZ_BASE / "unknown" / mac / "info",
        ))
    return devices


def scan_fedora(adapter_mac: str) -> list[FedoraDevice]:
    """Scan BlueZ directory for paired devices under a given adapter."""
    adapter_dir = BLUEZ_BASE / adapter_mac

    try:
        entries = list(adapter_dir.iterdir())
    except (PermissionError, FileNotFoundError):
        return scan_fedora_bluetoothctl()

    devices = []
    for dev_dir in entries:
        if not dev_dir.is_dir() or ":" not in dev_dir.name:
            continue
        info_path = dev_dir / "info"
        if not info_path.exists():
            continue

        config = configparser.ConfigParser()
        config.optionxform = str
        config.read(info_path)

        name = config.get("General", "Name", fallback=dev_dir.name)
        tech = config.get("General", "SupportedTechnologies", fallback="")

        if "LE" in tech:
            dtype = "ble"
        else:
            dtype = "classic"

        devices.append(FedoraDevice(
            mac=dev_dir.name,
            name=name,
            adapter_mac=adapter_mac,
            device_type=dtype,
            info_path=info_path,
        ))

    return devices


# ── Matching ────────────────────────────────────────────────────────────────

def mac_distance(a: str, b: str) -> int:
    """Count differing bytes between two MACs."""
    a_bytes = bytes.fromhex(a.replace(":", ""))
    b_bytes = bytes.fromhex(b.replace(":", ""))
    return sum(x != y for x, y in zip(a_bytes, b_bytes))


def match_devices(win_devices: list[WinDevice],
                  fed_devices: list[FedoraDevice]) -> list[SyncCandidate]:
    """Match Windows devices to Fedora devices."""
    candidates = []
    used_fedora = set()

    for wd in win_devices:
        # Try exact MAC match
        exact = [f for f in fed_devices if f.mac == wd.mac and f.device_type == wd.device_type]
        if exact:
            candidates.append(SyncCandidate(win=wd, fedora=exact[0]))
            used_fedora.add(exact[0].mac)
            continue

        # Try near match (1-2 bytes differ, same type, same first 4 MAC bytes)
        near = [f for f in fed_devices
                if f.mac not in used_fedora
                and f.device_type == wd.device_type
                and 0 < mac_distance(wd.mac, f.mac) <= 2
                and wd.mac[:8] == f.mac[:8]]
        if near:
            best = min(near, key=lambda f: mac_distance(wd.mac, f.mac))
            candidates.append(SyncCandidate(win=wd, fedora=best, needs_rename=True))
            used_fedora.add(best.mac)
            continue

        # No match
        candidates.append(SyncCandidate(win=wd))

    return candidates


# ── Display ─────────────────────────────────────────────────────────────────

def format_candidate(i: int, c: SyncCandidate) -> str:
    """Format one candidate for the selection menu."""
    dtype = "BLE" if c.win.device_type == "ble" else "Classic"
    mac = c.win.mac

    if c.fedora:
        name = c.fedora.name
        if c.needs_rename:
            status = f"MAC differs (Fedora: {c.fedora.mac})"
        else:
            status = "ready"
        return f"  {i:>2}. [{dtype:>7}]  {mac}  {name:<30}  {status}"
    else:
        return f"  {i:>2}. [{dtype:>7}]  {mac}  {'(unknown)':30}  no Fedora match"


# ── Sync logic ──────────────────────────────────────────────────────────────

def ble_authenticated(keys: dict) -> int:
    """Map Windows key properties to BlueZ Authenticated value."""
    if keys.get("EDIV", 0) == 0 and keys.get("ERand", 0) == 0:
        return 2  # LE Secure Connections
    if keys.get("AuthReq", 0) & 0x04:
        return 1  # MITM
    return 0


def sync_ble(candidate: SyncCandidate, dry_run: bool):
    """Sync a BLE device's keys."""
    fed = candidate.fedora
    win = candidate.win
    adapter_dir = BLUEZ_BASE / fed.adapter_mac

    # Handle MAC rename
    if candidate.needs_rename:
        old_dir = adapter_dir / fed.mac
        new_dir = adapter_dir / win.mac
        if dry_run:
            print(f"  Would rename {old_dir.name}/ -> {new_dir.name}/")
        else:
            if new_dir.exists():
                shutil.rmtree(new_dir)
            old_dir.rename(new_dir)
            print(f"  Renamed {old_dir.name}/ -> {new_dir.name}/")
        info_path = new_dir / "info"
    else:
        info_path = fed.info_path

    # Read existing info file
    config = configparser.ConfigParser()
    config.optionxform = str
    config.read(str(info_path))

    # Update keys
    ltk = win.keys["LTK"]
    irk = win.keys.get("IRK")
    ediv = win.keys.get("EDIV", 0)
    erand = win.keys.get("ERand", 0)
    enc_size = win.keys.get("KeyLength", 16)
    auth = ble_authenticated(win.keys)

    ltk_section = {
        "Key": ltk,
        "Authenticated": str(auth),
        "EncSize": str(enc_size),
        "EDiv": str(ediv),
        "Rand": str(erand),
    }

    config["LongTermKey"] = dict(ltk_section)
    config["PeripheralLongTermKey"] = dict(ltk_section)
    config["SlaveLongTermKey"] = dict(ltk_section)

    if irk:
        config["IdentityResolvingKey"] = {"Key": irk}

    if dry_run:
        print(f"  Would update {info_path}")
        print(f"    LTK={ltk}  IRK={irk or '(none)'}  Auth={auth}")
        return

    # Back up and write
    backup = Path(str(info_path) + ".bak")
    shutil.copy2(info_path, backup)

    with open(info_path, "w") as f:
        config.write(f, space_around_delimiters=False)

    # Clean up leading newline from configparser
    text = info_path.read_text()
    if text.startswith("\n"):
        info_path.write_text(text.lstrip("\n"))

    print(f"  Updated {info_path}")


def sync_classic(candidate: SyncCandidate, dry_run: bool):
    """Sync a Classic BT device's link key."""
    fed = candidate.fedora
    win = candidate.win
    info_path = fed.info_path
    link_key = win.keys["LinkKey"]

    config = configparser.ConfigParser()
    config.optionxform = str
    config.read(str(info_path))

    config["LinkKey"] = {
        "Key": link_key,
        "Type": config.get("LinkKey", "Type", fallback="4"),
        "PINLength": config.get("LinkKey", "PINLength", fallback="0"),
    }

    if dry_run:
        print(f"  Would update {info_path}")
        print(f"    LinkKey={link_key}")
        return

    backup = Path(str(info_path) + ".bak")
    shutil.copy2(info_path, backup)

    with open(info_path, "w") as f:
        config.write(f, space_around_delimiters=False)

    text = info_path.read_text()
    if text.startswith("\n"):
        info_path.write_text(text.lstrip("\n"))

    print(f"  Updated {info_path}")


# ── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Sync BT keys from Windows to Fedora")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without applying")
    parser.add_argument("--scan", action="store_true",
                        help="Just list devices, no sync (no sudo needed)")
    args = parser.parse_args()

    need_sudo = not args.scan and not args.dry_run
    if need_sudo and os.geteuid() != 0:
        sys.exit("Error: Must run as root (sudo). Use --scan or --dry-run to preview.")

    # Find Windows hive
    hive_path = find_windows_hive()
    print(f"Windows hive: {hive_path}")

    # Scan Windows
    all_win = scan_windows(hive_path)
    if not all_win:
        sys.exit("No Bluetooth adapters found in Windows registry.")

    # Find matching adapter(s)
    fedora_adapters = find_fedora_adapters()

    for adapter_mac, win_devices in all_win.items():
        print(f"\nAdapter: {adapter_mac}")

        if adapter_mac not in fedora_adapters:
            print("  (not found in Fedora — skipping)")
            continue

        fed_devices = scan_fedora(adapter_mac) if fedora_adapters else []
        candidates = match_devices(win_devices, fed_devices)

        if not candidates:
            print("  No devices found.")
            continue

        # Display
        syncable = []
        print()
        for i, c in enumerate(candidates, 1):
            print(format_candidate(i, c))
            if c.fedora:
                syncable.append((i, c))
        print()

        if args.scan:
            continue

        if not syncable:
            print("  No syncable devices (none matched to Fedora).")
            continue

        # Selection
        syncable_nums = [str(i) for i, _ in syncable]
        prompt = f"Select devices to sync ({','.join(syncable_nums)} or 'all'): "
        choice = input(prompt).strip().lower()

        if choice == "all":
            selected = [c for _, c in syncable]
        elif choice == "" or choice in ("q", "quit", "n", "no"):
            print("Nothing selected.")
            continue
        else:
            try:
                nums = [int(x.strip()) for x in choice.split(",")]
                selected = [c for i, c in syncable if i in nums]
            except ValueError:
                print("Invalid input.")
                continue

        if not selected:
            print("No valid devices selected.")
            continue

        # Confirm renames
        renames = [c for c in selected if c.needs_rename]
        if renames and not args.dry_run:
            print("\nThe following devices have different MACs and will be renamed:")
            for c in renames:
                print(f"  {c.fedora.name}: {c.fedora.mac} -> {c.win.mac}")
            confirm = input("Proceed? [y/N]: ").strip().lower()
            if confirm != "y":
                print("Aborted.")
                continue

        # Stop bluetooth before making changes
        if not args.dry_run:
            print("\nStopping bluetooth...")
            subprocess.run(["systemctl", "stop", "bluetooth"], check=True)

        # Sync
        print()
        for c in selected:
            print(f"Syncing {c.fedora.name} ({c.win.mac})...")
            if c.win.device_type == "ble":
                sync_ble(c, dry_run=args.dry_run)
            else:
                sync_classic(c, dry_run=args.dry_run)

        # Restart bluetooth
        if not args.dry_run:
            print("\nStarting bluetooth...")
            subprocess.run(["systemctl", "start", "bluetooth"], check=True)
            print("Done. Move/click your devices to wake them.")


if __name__ == "__main__":
    main()
