#!/usr/bin/python3
# <xbar.title>Clean and Eject</xbar.title>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>
# <swiftbar.runInBash>false</swiftbar.runInBash>

import fcntl
import hashlib
import os
import plistlib
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass


DISKUTIL = "/usr/sbin/diskutil"
SYSTEM_DIRECTORIES = {
    ".trashes", ".spotlight-v100", ".fseventsd",
    ".documentrevisions-v100", ".temporaryitems",
}
APPLEDOUBLE_MAGIC = bytes.fromhex("00051607")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class DiskError(Exception):
    pass


@dataclass(frozen=True)
class Volume:
    identifier: str
    mount: str
    name: str
    uuid: str


@dataclass(frozen=True)
class Disk:
    identifier: str
    token: str
    volumes: tuple[Volume, ...]
    unavailable: str


def diskutil(*arguments, plist=True):
    result = subprocess.run(
        [DISKUTIL, *arguments], capture_output=True, timeout=90,
    )
    if result.returncode:
        output = result.stderr or result.stdout
        raise DiskError(output.decode(errors="replace").strip() or "Помилка diskutil.")
    return plistlib.loads(result.stdout) if plist else None


def partitions(entry):
    return [entry, *entry.get("Partitions", [])]


def media_registrations():
    result = subprocess.run(
        ["/usr/sbin/ioreg", "-p", "IOService", "-r", "-c", "IOMedia", "-d", "1", "-a"],
        capture_output=True, check=True, timeout=10,
    )
    return {node["BSD Name"]: node["IORegistryEntryID"]
            for node in plistlib.loads(result.stdout)
            if "BSD Name" in node and "IORegistryEntryID" in node}


def discover():
    external = diskutil("list", "-plist", "external", "physical")["AllDisksAndPartitions"]
    if not external:
        return {}
    topology = diskutil("list", "-plist")["AllDisksAndPartitions"]
    registrations = media_registrations()
    physical = {entry["DeviceIdentifier"]: entry for entry in topology}
    containers = [entry for entry in topology if "APFSPhysicalStores" in entry]
    disks = {}
    for candidate in external:
        identifier = candidate["DeviceIdentifier"]
        if (not re.fullmatch(r"disk[0-9]+", identifier)
                or identifier not in physical or identifier not in registrations):
            continue
        members = partitions(physical[identifier])
        member_ids = {member["DeviceIdentifier"] for member in members}
        entries = list(members)
        mapped_stores = set()
        unavailable = ""
        for container in containers:
            stores = {store["DeviceIdentifier"] for store in container["APFSPhysicalStores"]}
            if not stores & member_ids:
                continue
            if not stores <= member_ids:
                unavailable = "Контейнер APFS охоплює кілька фізичних дисків."
                continue
            mapped_stores.update(stores)
            entries.extend(container["APFSVolumes"])

        if any(
            entry.get("Content", "").startswith(("Apple_CoreStorage", "Apple_RAID"))
            or (entry.get("Content", "").startswith("Apple_APFS")
                and entry["DeviceIdentifier"] not in mapped_stores)
            for entry in members
        ):
            unavailable = "Складена або нерозпізнана конфігурація диска."

        volumes = tuple(sorted(
            (Volume(entry["DeviceIdentifier"], entry["MountPoint"],
                    entry.get("VolumeName") or os.path.basename(entry["MountPoint"]),
                    entry.get("VolumeUUID") or entry.get("DiskUUID") or "")
             for entry in entries if entry.get("MountPoint")),
            key=lambda volume: volume.identifier,
        ))
        if not volumes and not unavailable:
            continue
        identity = (registrations[identifier], volumes)
        token = hashlib.sha256(repr(identity).encode()).hexdigest()
        disks[identifier] = Disk(identifier, token, volumes, unavailable)
    return disks


def menu_title(value):
    return " ".join(value.replace("|", "｜").splitlines())


def show_menu():
    disks = discover()
    if not disks:
        return
    print("⏏")
    print("---")
    executable = os.path.abspath(__file__)
    for disk in disks.values():
        names = ", ".join(menu_title(volume.name) for volume in disk.volumes)
        label = f"{disk.identifier} · {names}" if names else disk.identifier
        if disk.unavailable:
            print(f"{label} · {disk.unavailable}")
        else:
            print(f'Очистити й витягти · {label} | bash="{executable}" '
                  f"param1={disk.identifier} param2={disk.token} terminal=false refresh=true")


def dialog(message, confirm=False):
    script = """
on run argv
    try
        if item 2 of argv is "confirm" then
            display dialog (item 1 of argv) with title "Очистити й витягти" buttons {"Скасувати", "Очистити й витягти"} default button "Скасувати" cancel button "Скасувати"
        else
            display dialog (item 1 of argv) with title "Очистити й витягти" buttons {"OK"} default button "OK" with icon caution
        end if
        return "ok"
    on error number -128
        return "cancel"
    end try
end run
"""
    result = subprocess.run(
        ["/usr/bin/osascript", "-", message, "confirm" if confirm else "error"],
        input=script, text=True, capture_output=True, check=True,
    )
    return result.stdout.strip() == "ok"


def selected_disk(identifier, token):
    disk = discover().get(identifier)
    if disk is None or disk.token != token:
        raise DiskError("Диск або набір його томів змінився. Відкрий меню знову.")
    if disk.unavailable:
        raise DiskError(disk.unavailable)
    return disk


def open_volume(volume, stack):
    mount = volume.mount
    if os.path.dirname(mount) != "/Volumes" or not re.fullmatch(r"disk[0-9]+(?:s[0-9]+)*", volume.identifier):
        raise DiskError(f"Непідтримувана точка монтування: {mount}")
    info = diskutil("info", "-plist", volume.identifier)
    if info.get("MountPoint") != mount:
        raise DiskError(f"Том {volume.name} більше не змонтовано за шляхом {mount}.")
    if info.get("WritableVolume") is not True:
        raise DiskError(f"Том {volume.name} недоступний для запису.")

    fd = os.open(mount, DIRECTORY_FLAGS)
    stack.callback(os.close, fd)
    device = os.fstat(fd).st_dev
    if device != os.stat(f"/dev/{volume.identifier}").st_rdev:
        raise DiskError(f"Точка монтування тому {volume.name} змінилася.")
    if os.fstatvfs(fd).f_flag & os.ST_RDONLY or not os.access(mount, os.W_OK):
        raise DiskError(f"Том {volume.name} недоступний для запису.")
    return fd


def remove_metadata(entry, directory_fd, device):
    if entry.name != ".DS_Store" and not entry.name.startswith("._"):
        return
    info = entry.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_dev != device:
        return
    if entry.name.startswith("._"):
        fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            opened = os.fstat(fd)
            if not os.path.samestat(info, opened) or os.read(fd, 4) != APPLEDOUBLE_MAGIC:
                return
        finally:
            os.close(fd)
    current = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
    if os.path.samestat(info, current):
        os.unlink(entry.name, dir_fd=directory_fd)


def clean_directory(directory_fd, device, *, root=False, remove_contents=False):
    with os.scandir(directory_fd) as entries:
        children = list(entries)

    for entry in children:
        try:
            if not entry.is_dir(follow_symlinks=False):
                if remove_contents:
                    os.unlink(entry.name, dir_fd=directory_fd)
                else:
                    remove_metadata(entry, directory_fd, device)
                continue

            remove_directory = remove_contents or (root and entry.name.lower() in SYSTEM_DIRECTORIES)
            child_fd = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=directory_fd)
            try:
                if os.fstat(child_fd).st_dev != device:
                    if remove_directory:
                        raise DiskError(f"Інша файлова система в службовій папці {entry.name}.")
                    continue
                clean_directory(child_fd, device, remove_contents=remove_directory)
            finally:
                os.close(child_fd)
            if remove_directory:
                os.rmdir(entry.name, dir_fd=directory_fd)
        except FileNotFoundError:
            continue


def clean_volume(root_fd):
    clean_directory(root_fd, os.fstat(root_fd).st_dev, root=True)


def clean_and_eject(identifier, token):
    disk = selected_disk(identifier, token)
    if len(disk.volumes) > 1:
        listing = "\n".join(f"• {menu_title(volume.name)} ({volume.identifier})" for volume in disk.volumes)
        if not dialog(f"Видалити службові файли macOS і вміст кошика на цих томах та витягти пристрій?\n\n{listing}",
                      confirm=True):
            return

    with ExitStack() as stack:
        roots = [open_volume(volume, stack) for volume in disk.volumes]
        selected_disk(identifier, token)
        for volume, root in zip(disk.volumes, roots):
            try:
                clean_volume(root)
            except (DiskError, OSError, RecursionError) as error:
                raise DiskError(f"Очищення тому {volume.name}: {error}") from error

    selected_disk(identifier, token)
    diskutil("eject", disk.identifier, plist=False)


def main():
    try:
        if len(sys.argv) == 1:
            show_menu()
        elif len(sys.argv) == 3:
            with open(__file__, "rb") as plugin:
                try:
                    fcntl.flock(plugin, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise DiskError("Дочекайся завершення поточного очищення.") from error
                clean_and_eject(*sys.argv[1:])
        else:
            raise DiskError("Запусти дію з меню SwiftBar.")
    except (DiskError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        message = str(error)
        print(message, file=sys.stderr)
        if len(sys.argv) == 1:
            return 0
        try:
            dialog(message)
        except (OSError, subprocess.SubprocessError) as dialog_error:
            print(dialog_error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
