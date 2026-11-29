#!/usr/bin/python3
# <xbar.title>Clean and Eject</xbar.title>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>
# <swiftbar.runInBash>false</swiftbar.runInBash>

import errno
import fcntl
import hashlib
import os
import plistlib
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile


DISKUTIL = "/usr/sbin/diskutil"
MDUTIL = "/usr/bin/mdutil"
EXTENDED_DIRECTORIES = frozenset({".spotlight-v100", ".fseventsd", ".documentrevisions-v100"})
APPLEDOUBLE_MAGIC = bytes.fromhex("00051607")
PACKAGE_SUFFIXES = (".app", ".bundle", ".framework", ".kext", ".pkg", ".plugin", ".photoslibrary", ".rtfd")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class DiskError(Exception):
    pass


OPERATION_ERRORS = (DiskError, OSError, subprocess.SubprocessError, ValueError, KeyError)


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


@dataclass
class CleanupReport:
    skipped: int = 0
    examples: list[str] = field(default_factory=list)

    def add(self, path, reason):
        self.skipped += 1
        if len(self.examples) < 4:
            self.examples.append(f"{path}: {reason}")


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
        if not re.fullmatch(r"disk[0-9]+", identifier):
            continue
        if identifier not in physical or identifier not in registrations:
            disks[identifier] = Disk(identifier, "", (), "macOS ще не надала повні дані про пристрій.")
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

        if not unavailable and any(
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
        identity = (registrations[identifier], volumes)
        token = hashlib.sha256(repr(identity).encode()).hexdigest()
        disks[identifier] = Disk(identifier, token, volumes, unavailable)
    return disks


def menu_title(value):
    return " ".join(value.replace("|", "｜").splitlines())


def supported_mount(volume):
    return (os.path.dirname(volume.mount) == "/Volumes"
            and re.fullmatch(r"disk[0-9]+(?:s[0-9]+)*", volume.identifier) is not None)


def cleanup_block_reason(disk):
    if not disk.volumes:
        return "Немає змонтованих томів. Диск може бути заблокований або незмонтований."
    for volume in disk.volumes:
        if not supported_mount(volume):
            return f"Непідтримувана точка монтування: {volume.mount}."
        try:
            if os.statvfs(volume.mount).f_flag & os.ST_RDONLY:
                return f"Том {volume.name} доступний лише для читання."
            if not os.access(volume.mount, os.W_OK):
                return f"Том {volume.name} недоступний для запису."
        except OSError as error:
            return f"Не вдалося перевірити доступ до тому {volume.name}: {error.strerror or error}"
    return ""


def action_error_path():
    cache = os.environ.get("SWIFTBAR_PLUGIN_CACHE_PATH")
    return Path(cache) / "last-action-error.txt" if cache else None


def read_action_error():
    path = action_error_path()
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as error:
        print(error, file=sys.stderr)
        return ""


def save_action_error(message):
    path = action_error_path()
    if path is None:
        return
    temporary = None
    try:
        if message is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as output:
            temporary = Path(output.name)
            output.write(message)
        temporary.replace(path)
    except OSError as error:
        print(error, file=sys.stderr)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                print(error, file=sys.stderr)


def show_menu():
    action_error = read_action_error()
    discovery_error = ""
    try:
        disks = discover()
    except OPERATION_ERRORS as error:
        discovery_error = str(error) or type(error).__name__
        print(discovery_error, file=sys.stderr)
        disks = {}
    if not disks and not discovery_error and not action_error:
        return
    print("⚠ ⏏" if discovery_error or action_error else "⏏")
    print("---")
    executable = os.path.abspath(__file__)
    if discovery_error:
        print(f"Не вдалося виявити зовнішні диски. {menu_title(discovery_error)}")
    if action_error:
        summary, *details = action_error.splitlines()
        print(f"Останній збій · {menu_title(summary)}")
        for detail in details:
            if detail.strip():
                print(f"• {menu_title(detail)}")
        print(f'Приховати повідомлення | bash="{executable}" param1=dismiss terminal=false refresh=true')
    for disk in disks.values():
        names = ", ".join(menu_title(volume.name) for volume in disk.volumes)
        label = f"{disk.identifier} · {names}" if names else disk.identifier
        if disk.unavailable:
            print(f"{label} · {disk.unavailable}")
            continue
        print(f'Просто витягти · {label} | bash="{executable}" '
              f"param1=eject param2={disk.identifier} param3={disk.token} terminal=false refresh=true")
        blocked = cleanup_block_reason(disk)
        if blocked:
            print(f"Очищення недоступне · {label} · {menu_title(blocked)}")
        else:
            print(f'Очистити й витягти · {label} | bash="{executable}" '
                  f"param1=clean param2={disk.identifier} param3={disk.token} terminal=false refresh=true")
            show_spotlight_item(disk, label, executable)


def show_spotlight_item(disk, label, executable):
    try:
        enabled_count = sum(spotlight_indexing_enabled(volume.mount) for volume in disk.volumes)
    except OPERATION_ERRORS as error:
        print(f"Стан індексації Spotlight невідомий · {label} · {menu_title(str(error))}")
        return

    if enabled_count == 0:
        title, action = "Увімкнути індексацію Spotlight", "spotlight-on"
    elif enabled_count == len(disk.volumes):
        title, action = "Вимкнути індексацію Spotlight", "spotlight-off"
    else:
        title, action = "Вимкнути індексацію Spotlight на всіх томах", "spotlight-off"
        label += f" · увімкнено на {enabled_count} з {len(disk.volumes)} томів"
    print(f'{title} · {label} | bash="{executable}" '
          f"param1={action} param2={disk.identifier} param3={disk.token} terminal=false refresh=true")


def confirm_cleanup(disk):
    listing = "\n".join(f"• {menu_title(volume.name)} ({volume.identifier})" for volume in disk.volumes)
    prompt = (
        f"Диск {disk.identifier}\n{listing}\n\n"
        "Стандартне очищення видалить .DS_Store та остаточно спорожнить кошик.\n\n"
        "Розширене також видалить індекс Spotlight, історію змін файлів "
        "і попередні версії документів.\n\n"
        "Максимальне також видалить AppleDouble і .TemporaryItems. "
        "Можна втратити метадані Mac-файлів і незбережені дані. "
        "Перед вибором закрий програми, які працюють із цими томами."
    )
    script = """
on run argv
    set choices to {"Стандартне", "Розширене", "Максимальне"}
    set chosen to choose from list choices with title "Очистити й витягти" with prompt (item 1 of argv) OK button name "Очистити й витягти" cancel button name "Скасувати"
    if chosen is false then return "cancel"
    if item 1 of chosen is "Стандартне" then return "standard"
    if item 1 of chosen is "Розширене" then return "extended"
    if item 1 of chosen is "Максимальне" then return "maximum"
end run
"""
    result = subprocess.run(
        ["/usr/bin/osascript", "-", prompt],
        input=script, text=True, capture_output=True, check=True,
    )
    response = result.stdout.strip()
    if response not in {"standard", "extended", "maximum", "cancel"}:
        raise DiskError("Не вдалося прочитати підтвердження очищення.")
    return response


def show_message(message, *, warning=False):
    script = """
on run argv
    set dialogIcon to note
    if item 2 of argv is "warning" then set dialogIcon to caution
    display dialog (item 1 of argv) with title "Clean and Eject" buttons {"OK"} default button "OK" with icon dialogIcon
end run
"""
    subprocess.run(
        ["/usr/bin/osascript", "-", message, "warning" if warning else "notice"],
        input=script, text=True, capture_output=True, check=True,
    )


def selected_disk(identifier, token):
    disk = discover().get(identifier)
    if disk is None or disk.token != token:
        raise DiskError("Диск або набір його томів змінився. Відкрий меню знову.")
    if disk.unavailable:
        raise DiskError(disk.unavailable)
    return disk


def open_volume(volume, stack):
    mount = volume.mount
    if not supported_mount(volume):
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


def remove_metadata(entry, directory_fd, device, *, include_appledouble):
    appledouble = entry.name.startswith("._")
    if entry.name != ".DS_Store" and not (include_appledouble and appledouble):
        return
    info = entry.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_dev != device:
        return
    if appledouble:
        fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            if not os.path.samestat(info, os.fstat(fd)) or os.read(fd, 4) != APPLEDOUBLE_MAGIC:
                return
        finally:
            os.close(fd)
    current = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
    if os.path.samestat(info, current):
        os.unlink(entry.name, dir_fd=directory_fd)


def clean_directory(directory_fd, device, path, report, *, root_targets=(), remove_contents=False, include_appledouble=False):
    with os.scandir(directory_fd) as entries:
        children = list(entries)

    for entry in children:
        child_path = os.path.join(path, entry.name)
        try:
            if not entry.is_dir(follow_symlinks=False):
                if remove_contents:
                    os.unlink(entry.name, dir_fd=directory_fd)
                else:
                    remove_metadata(entry, directory_fd, device, include_appledouble=include_appledouble)
                continue

            name = entry.name.lower()
            remove_directory = remove_contents or name in root_targets
            if not remove_directory and (name.startswith(".") or name.endswith(PACKAGE_SUFFIXES)):
                continue
            child_fd = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=directory_fd)
            previous_skips = report.skipped
            try:
                if os.fstat(child_fd).st_dev != device:
                    if remove_directory:
                        raise DiskError(f"Інша файлова система в службовій папці {entry.name}.")
                    continue
                if name == ".fseventsd" and name in root_targets:
                    with os.scandir(child_fd) as entries:
                        if any(item.name == "no_log" for item in entries):
                            continue
                clean_directory(child_fd, device, child_path, report, remove_contents=remove_directory,
                                include_appledouble=include_appledouble)
            finally:
                os.close(child_fd)
            if remove_directory and report.skipped == previous_skips:
                os.rmdir(entry.name, dir_fd=directory_fd)
        except FileNotFoundError:
            continue
        except OSError as error:
            if not isinstance(error, PermissionError) and error.errno not in {errno.EBUSY, errno.ENOTEMPTY}:
                raise
            reason = error.strerror or str(error)
            name = entry.name.lower()
            if error.errno == errno.EPERM and name in root_targets and name in {".spotlight-v100", ".trashes"}:
                reason = ("macOS заблокувала доступ SwiftBar до цієї папки. "
                          "Перевір «Повний доступ до диска» для SwiftBar.")
            report.add(child_path, reason)


def clean_volume(root_fd, mode, path, report):
    root_targets = {".trashes"}
    if mode in {"extended", "maximum"}:
        root_targets.update(EXTENDED_DIRECTORIES)
    if mode == "maximum":
        root_targets.add(".temporaryitems")
    clean_directory(root_fd, os.fstat(root_fd).st_dev, path, report,
                    root_targets=root_targets, include_appledouble=(mode == "maximum"))


def eject_disk(identifier, token):
    selected_disk(identifier, token)
    diskutil("eject", identifier, plist=False)


def mdutil(mount, *arguments, timeout=30):
    result = subprocess.run(
        [MDUTIL, *arguments, mount], capture_output=True, text=True, errors="replace",
        env={**os.environ, "LC_ALL": "C"}, timeout=timeout,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise DiskError(detail or f"mdutil завершився з кодом {result.returncode}.")
    return result.stdout.strip()


def spotlight_indexing_enabled(mount):
    status = mdutil(mount, "-s", timeout=3)
    for line in status.splitlines():
        match = re.fullmatch(r"Indexing (?:and searching )?(enabled|disabled)\..*", line.strip())
        if match:
            return match.group(1) == "enabled"
    raise DiskError(status or "macOS не повідомила стан індексації.")


def set_spotlight_indexing(identifier, token, *, enabled):
    disk = selected_disk(identifier, token)
    if not disk.volumes:
        raise DiskError("Немає змонтованих томів для зміни індексації Spotlight.")
    completed = []
    failures = []
    with ExitStack() as stack:
        for volume in disk.volumes:
            open_volume(volume, stack)
        for volume in disk.volumes:
            selected_disk(identifier, token)
            try:
                if spotlight_indexing_enabled(volume.mount) != enabled:
                    output = mdutil(volume.mount, "-i", "on" if enabled else "off")
                    if spotlight_indexing_enabled(volume.mount) != enabled:
                        raise DiskError(output or "macOS не підтвердила зміну стану індексації.")
            except OPERATION_ERRORS as error:
                failures.append(f"{volume.name}: {error}")
            else:
                completed.append(volume.name)
    message = ""
    if completed:
        state = "увімкнено" if enabled else "вимкнено"
        message = f"Індексацію Spotlight {state} на томах\n" + "\n".join(completed)
    if failures:
        operation = "увімкнути" if enabled else "вимкнути"
        failure_message = f"Не вдалося {operation} індексацію Spotlight\n" + "\n".join(failures)
        raise DiskError(f"{message}\n\n{failure_message}" if message else failure_message)
    if not enabled:
        message += "\n\nУже створена папка індексу може залишитися на диску."
    return message


def clean_and_eject(identifier, token):
    disk = selected_disk(identifier, token)
    if not disk.volumes:
        raise DiskError("Очищення недоступне: немає змонтованих томів.")
    mode = confirm_cleanup(disk)
    if mode == "cancel":
        return False

    disk = selected_disk(identifier, token)
    report = CleanupReport()
    with ExitStack() as stack:
        roots = [open_volume(volume, stack) for volume in disk.volumes]
        selected_disk(identifier, token)
        for volume, root in zip(disk.volumes, roots):
            try:
                clean_volume(root, mode, volume.mount, report)
            except PermissionError as error:
                report.add(volume.mount, error.strerror or str(error))
            except (DiskError, OSError, RecursionError) as error:
                raise DiskError(f"Очищення тому {volume.name}: {error}") from error

    if report.skipped:
        details = "\n".join(report.examples)
        raise DiskError(
            f"Очищення {identifier} неповне. Пропущено об’єктів: {report.skipped}. "
            f"Щоб витягти диск, вибери «Просто витягти».\n{details}"
        )

    try:
        eject_disk(identifier, token)
    except OPERATION_ERRORS as error:
        raise DiskError(f"Очищення {identifier} завершено. Витягти диск не вдалося. {error}") from error
    return True


def run_action(arguments):
    message = ""
    with open(__file__, "rb") as plugin:
        try:
            fcntl.flock(plugin, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DiskError("Дочекайся завершення поточної дії.") from error
        if arguments == ["dismiss"]:
            save_action_error(None)
            return
        if len(arguments) != 3 or arguments[0] not in {"clean", "eject", "spotlight-on", "spotlight-off"}:
            raise DiskError("Запусти дію з меню SwiftBar.")
        action, identifier, token = arguments
        try:
            if action == "clean":
                if not clean_and_eject(identifier, token):
                    return
            elif action == "eject":
                eject_disk(identifier, token)
            else:
                message = set_spotlight_indexing(identifier, token, enabled=(action == "spotlight-on"))
        except OPERATION_ERRORS as error:
            save_action_error(str(error) or type(error).__name__)
            raise
        else:
            save_action_error(None)
    if message:
        try:
            show_message(message)
        except (OSError, subprocess.SubprocessError) as error:
            print(error, file=sys.stderr)


def main():
    if len(sys.argv) == 1:
        show_menu()
        return 0
    try:
        run_action(sys.argv[1:])
    except OPERATION_ERRORS as error:
        message = str(error) or type(error).__name__
        print(message, file=sys.stderr)
        try:
            show_message(message, warning=True)
        except (OSError, subprocess.SubprocessError) as dialog_error:
            print(dialog_error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
