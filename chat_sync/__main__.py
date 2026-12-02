import argparse
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import platform

from werkzeug.serving import make_server

from .app import create_app
from .runtime import DATA_DIR, find_rclone
from .sessions import local_rollout_paths, rollout_id
from .setup import config_with_defaults, configure, read_device
from .sync import DEVICE, Library, Rclone, SyncError, probe_cloud


@contextmanager
def lock_library(path: Path):
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except PermissionError as error:
                raise BlockingIOError from error
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def check_cloud(transport: Rclone, codex_home: Path) -> int:
    local_ids = {rollout_id(path.name) for path in local_rollout_paths(codex_home) if path.is_file()}
    print(f"Codex на этом устройстве: локальных сессий по именам файлов — {len(local_ids)}.", flush=True)
    health = probe_cloud(transport)
    print(f"S3: {health.bucket.text}")
    print(f"codex-crypt (опубликованные копии): {health.crypt.text}")
    return 0 if health.bucket.available and health.crypt.available else 1


def main():
    parser = argparse.ArgumentParser(description="Локальный интерфейс синхронизации чатов Codex")
    parser.add_argument("command", choices=("ui", "config", "check"), nargs="?",
                        help="ui: открыть сервер, config: настроить S3, check: проверить доступ")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--device")
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"))
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--rclone")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-cloud", action="store_true", help="проверить S3 и codex-crypt без передачи файлов")
    mode.add_argument("--configure", action="store_true", help="настроить rclone или создать зашифрованный файл переноса")
    args = parser.parse_args()
    if args.command and (args.configure or args.check_cloud):
        parser.error("Укажите команду или флаг режима.")
    action = args.command or ("config" if args.configure else "check" if args.check_cloud else "ui")
    if args.device is not None and not DEVICE.fullmatch(args.device):
        parser.error("--device: допустимы строчные латинские буквы, цифры и дефис (до 32 символов)")
    if not 1 <= args.port <= 65535:
        parser.error("--port: укажите порт от 1 до 65535")

    data_dir = args.data_dir.expanduser().resolve()
    default_device = {"Darwin": "mac", "Windows": "windows"}.get(platform.system(), "arch")
    try:
        device = args.device or read_device(data_dir, default_device)
        transport = config_with_defaults(args.rclone or find_rclone(data_dir) or "rclone", data_dir)
        if action == "config":
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with lock_library(data_dir / "library.lock"):
                configure(transport, data_dir, device)
            return
    except BlockingIOError:
        parser.exit(1, "Остановите Chat Sync перед изменением его настроек.\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(130, "Настройка прервана.\n")
    except SyncError as error:
        parser.exit(1, f"{error}\n")
    except OSError:
        parser.exit(1, "Не удалось прочитать или записать файл настройки.\n")

    codex_home = args.codex_home.expanduser().resolve()
    if action == "check":
        raise SystemExit(check_cloud(transport, codex_home))
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    library = Library(data_dir, device, transport)
    try:
        with lock_library(library.root / "library.lock"):
            app = create_app(codex_home, library)
            host = "127.0.0.1"
            try:
                with make_server(host, args.port, app, threaded=True) as server:
                    print(f"Codex Chat Sync: http://{host}:{server.server_port}", flush=True)
                    server.serve_forever()
            finally:
                app.extensions["coordinator"].join()
    except BlockingIOError:
        parser.exit(1, "Каталог данных уже открыт другой копией приложения.\n")


if __name__ == "__main__":
    main()
