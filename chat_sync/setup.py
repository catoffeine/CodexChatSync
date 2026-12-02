"""Interactive setup and encrypted transfer of rclone crypt settings."""

import configparser
import getpass
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import warnings
from urllib.parse import urlsplit

from .sync import DEVICE, REMOTE, Rclone, SyncError, split_target


BUCKET_REMOTE = "s3"
PAIRING_FILE = Path.home() / "chat-sync-pairing.rclone"
PROFILE_LIMIT = 64 * 1024


def config_with_defaults(executable: str, data_dir: Path) -> Rclone:
    transport = Rclone(executable)
    app_config = data_dir / "rclone.conf"
    if app_config.is_file():
        transport.env["RCLONE_CONFIG"] = str(app_config)
        # Dedicated Chat Sync profiles use their saved S3 settings.
        for key in list(transport.env):
            if key.upper().startswith(("RCLONE_CONFIG_R2_", "RCLONE_CONFIG_S3_", "RCLONE_S3_")):
                del transport.env[key]
    return transport


def read_device(data_dir: Path, default: str) -> str:
    try:
        with (data_dir / "settings.json").open(encoding="utf-8") as stream:
            settings = json.load(stream)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as error:
        raise SyncError("Не удалось прочитать настройки Chat Sync.") from error
    device = settings.get("device") if isinstance(settings, dict) else None
    if not isinstance(device, str) or not DEVICE.fullmatch(device):
        raise SyncError("Не удалось прочитать идентификатор устройства из настроек Chat Sync.")
    return device


def password(prompt: str, *, required: bool = True) -> str:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass(prompt)
    except getpass.GetPassWarning as error:
        raise SyncError("Откройте обычный терминал, чтобы ввести секреты скрыто.") from error
    if (required and not value) or any(char in value for char in "\r\n\x00"):
        raise SyncError("Для этого поля требуется непустое значение в одной строке.")
    return value


def quiet_rclone(executable: str, env: dict[str, str], *args: str, payload: bytes | None = None) -> bytes:
    try:
        options = {"input": payload} if payload is not None else {"stdin": subprocess.DEVNULL}
        result = subprocess.run([executable, *args], env=env, capture_output=True, timeout=30,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                                **options)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SyncError("Не удалось выполнить локальную настройку через rclone.") from error
    if result.returncode:
        raise SyncError("rclone не обработал файл переноса. Проверьте файл и пароль.")
    return result.stdout


def obscure(transport: Rclone, value: str) -> str:
    return quiet_rclone(transport.executable, transport.env, "obscure", "-",
                        payload=value.encode() + b"\n").decode("ascii").strip()


def normalize_endpoint(value: str) -> str:
    value = value.strip().rstrip("/")
    if not value:
        return ""
    if re.fullmatch(r"[a-f0-9]{32}", value, re.I):
        value = f"https://{value}.r2.cloudflarestorage.com"
    elif "://" not in value:
        value = f"https://{value}"
    try:
        parsed = urlsplit(value)
        port = parsed.port
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or parsed.netloc.endswith(":") or port == 0 or any(char.isspace() for char in value)):
            raise ValueError
    except ValueError as error:
        raise SyncError("Укажите URL S3 endpoint без учётных данных и параметров запроса.") from error
    return value


def s3_options(fields, *, public: bool = False) -> dict[str, str]:
    if not isinstance(fields, dict) or fields.get("type") != "s3":
        raise SyncError("Профиль должен ссылаться на remote типа S3.")
    allowed = {"type", "provider", "endpoint", "region", "force_path_style", "location_constraint", "v2_auth"}
    options = {}
    for key, value in fields.items():
        if public and key not in allowed:
            continue
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z0-9_]+", key)
                or not isinstance(value, str) or any(char in value for char in "\r\n\x00")):
            raise SyncError("Некорректное поле в конфигурации S3.")
        options[key] = value
    options["provider"] = options.get("provider") or "Other"
    options["endpoint"] = normalize_endpoint(options.get("endpoint", ""))
    if options["provider"] == "Other" and not options["endpoint"]:
        raise SyncError("Для провайдера Other требуется S3 endpoint.")
    options["no_check_bucket"] = "true"
    return options


def target_path(bucket: str, prefix: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", bucket):
        raise SyncError("Укажите имя бакета без пути и префикса.")
    target = f"{BUCKET_REMOTE}:{bucket}" + (f"/{prefix}" if prefix else "")
    split_target(target)
    return target


def read_crypt(fields) -> dict[str, str]:
    if not isinstance(fields, dict):
        raise SyncError("В профиле отсутствуют параметры codex-crypt.")
    parser = configparser.ConfigParser(interpolation=None)
    filtered = {key: value for key, value in fields.items() if isinstance(value, str)}
    parser[REMOTE] = filtered
    section = parser[REMOTE]
    target = section.get("remote", "")
    split_target(target)
    try:
        valid = (
            section.get("type") == "crypt"
            and section.get("filename_encryption", "standard") == "standard"
            and section.getboolean("directory_name_encryption", fallback=True)
            and not section.getboolean("no_data_encryption", fallback=False)
            and all(re.fullmatch(r"[A-Za-z0-9_-]{23,}", section.get(key, ""))
                    for key in ("password", "password2"))
            and section.get("filename_encoding", "base32") in ("base32", "base64", "base32768")
        )
    except ValueError:
        valid = False
    if not valid:
        raise SyncError("Требуется codex-crypt с двумя паролями и стандартным шифрованием имён.")
    result = {"type": "crypt", "remote": target, "filename_encryption": "standard",
              "directory_name_encryption": "true", "password": section["password"], "password2": section["password2"]}
    if "filename_encoding" in section:
        result["filename_encoding"] = section["filename_encoding"]
    return result


def pairing_transform(transport: Rclone, passphrase: str, data: bytes, *, decrypt: bool) -> bytes:
    with tempfile.TemporaryDirectory(prefix="chat-sync-setup-") as directory:
        root = Path(directory)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("RCLONE_")}
        env.update(RCLONE_CONFIG=str(root / "empty.conf"), RCLONE_CRYPT_REMOTE=str(root),
                   RCLONE_CRYPT_FILENAME_ENCRYPTION="off", RCLONE_CRYPT_SUFFIX="none",
                   RCLONE_CRYPT_PASSWORD=obscure(transport, passphrase))
        filename = root / "pairing"
        if decrypt:
            filename.write_bytes(data)
            return quiet_rclone(transport.executable, env, "cat", ":crypt:pairing")
        quiet_rclone(transport.executable, env, "rcat", ":crypt:pairing", payload=data)
        return filename.read_bytes()


def import_pairing(transport: Rclone, path: Path, passphrase: str):
    with path.open("rb") as stream:
        encoded = stream.read(PROFILE_LIMIT + 1)
    if len(encoded) > PROFILE_LIMIT:
        raise SyncError("Файл переноса слишком большой.")
    try:
        decoded = json.loads(pairing_transform(transport, passphrase, encoded, decrypt=True))
        if not isinstance(decoded, dict) or decoded.get("version") not in (1, 2):
            raise ValueError
        if decoded["version"] == 1:
            storage = {"type": "s3", "provider": "Cloudflare", "endpoint": decoded["endpoint"], "region": "auto"}
        else:
            storage = decoded["storage"]
        crypt = read_crypt(decoded["crypt"])
    except (KeyError, UnicodeError, ValueError) as error:
        raise SyncError("Не удалось прочитать профиль Chat Sync.") from error
    return s3_options(storage, public=True), crypt


def read_rclone_profile(transport: Rclone, path: Path | None = None, *, public: bool = False):
    if path is not None:
        with path.open("rb") as stream:
            encrypted = b"RCLONE_ENCRYPT_V0:" in stream.read(256)
        original = transport
        transport = Rclone(original.executable)
        transport.env = {**original.env, "RCLONE_CONFIG": str(path)}
        if encrypted:
            transport.env["RCLONE_CONFIG_PASS"] = password("Пароль импортируемого конфига rclone: ")
            transport.env.pop("RCLONE_PASSWORD_COMMAND", None)
    try:
        remotes = json.loads(transport.run("config", "dump"))
        crypt = read_crypt(remotes[REMOTE])
        remote, _, _ = split_target(crypt["remote"])
        storage = s3_options(remotes[remote], public=public)
    except (KeyError, TypeError, ValueError) as error:
        raise SyncError("Не удалось найти S3 и codex-crypt в конфигурации rclone.") from error
    return storage, crypt


def export_pairing(transport: Rclone, path: Path, passphrase: str):
    storage, crypt = read_rclone_profile(transport, public=True)
    payload = json.dumps({"version": 2, "storage": storage, "crypt": crypt}).encode()
    encoded = pairing_transform(transport, passphrase, payload, decrypt=False)
    with open(path, "xb", opener=lambda filename, flags: os.open(filename, flags, 0o600)) as stream:
        stream.write(encoded)


def credentials_from_json(path: Path) -> dict[str, str]:
    try:
        with path.open("rb") as stream:
            payload = stream.read(PROFILE_LIMIT + 1)
        if len(payload) > PROFILE_LIMIT:
            raise ValueError
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError
        data = data.get("Credentials", data)
        if not isinstance(data, dict):
            raise ValueError
        fields = {
            "access_key_id": ("AccessKeyId", "accessKeyId"),
            "secret_access_key": ("SecretAccessKey", "secretAccessKey"),
            "session_token": ("SessionToken", "sessionToken"),
        }
        result = {}
        for key, aliases in fields.items():
            value = next((data[name] for name in (key, *aliases) if name in data), "")
            if not isinstance(value, str) or any(char in value for char in "\r\n\x00"):
                raise ValueError
            if value.strip():
                result[key] = value.strip()
        if "access_key_id" not in result or "secret_access_key" not in result:
            raise ValueError
    except (UnicodeError, ValueError) as error:
        raise SyncError("JSON должен содержать AccessKeyId и SecretAccessKey. SessionToken можно добавить при необходимости.") from error
    return {**result, "env_auth": "false"}


def save_private(path: Path, data: str):
    staging = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            staging = Path(stream.name)
            stream.write(data)
        os.replace(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def settings_text(storage: dict[str, str], crypt: dict[str, str]) -> str:
    _, bucket, prefix = split_target(crypt["remote"])
    config = configparser.ConfigParser(interpolation=None)
    config[BUCKET_REMOTE] = s3_options(storage)
    config[REMOTE] = {**read_crypt(crypt), "remote": target_path(bucket, prefix)}
    with io.StringIO() as stream:
        config.write(stream)
        return stream.getvalue()


def read_credentials():
    print("1. Ввести S3-ключи вручную")
    print("2. Импортировать S3-ключи из JSON")
    print("3. Использовать окружение AWS или IAM")
    choice = input("Учётные данные [1]: ").strip() or "1"
    if choice == "1":
        access = password("S3 Access Key ID этого устройства: ")
        secret = password("S3 Secret Access Key этого устройства: ")
        token = password("S3 Session Token [Enter, если нет]: ", required=False)
        return {"env_auth": "false", "access_key_id": access, "secret_access_key": secret, "session_token": token}
    if choice == "2":
        return credentials_from_json(Path(input("Путь к JSON с S3-ключами: ").strip()).expanduser())
    if choice == "3":
        return {"env_auth": "true"}
    raise SyncError("Выберите 1, 2 или 3.")


def from_scratch(transport: Rclone):
    provider = input("Провайдер rclone [Other, например AWS, Cloudflare или Minio]: ").strip() or "Other"
    endpoint = normalize_endpoint(input("S3 endpoint [Enter для значения провайдера]: "))
    region = input("Регион [Enter для значения провайдера]: ").strip()
    bucket = input("Имя существующего S3-бакета: ").strip()
    prefix = input("Префикс внутри бакета [codex, введите / для корня]: ").strip() or "codex"
    target = target_path(bucket, prefix.strip("/"))
    addressing = input("Адресация [auto / path / virtual]: ").strip().lower() or "auto"
    storage = {"type": "s3", "provider": provider, "endpoint": endpoint, "region": region}
    if addressing in ("path", "virtual"):
        storage["force_path_style"] = "true" if addressing == "path" else "false"
    elif addressing != "auto":
        raise SyncError("Укажите auto, path или virtual.")
    storage = s3_options(storage, public=True)
    create = input("Создать два новых пароля шифрования? [Y/n]: ").strip().lower()
    if create in ("", "y", "yes", "д", "да"):
        key, salt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    elif create in ("n", "no", "н", "нет"):
        key = password("Общий пароль codex-crypt: ")
        salt = password("Общий второй пароль codex-crypt: ")
    else:
        raise SyncError("Введите y или n.")
    crypt = read_crypt({"type": "crypt", "remote": target,
                        "password": obscure(transport, key), "password2": obscure(transport, salt)})
    return storage, crypt


def configure(transport: Rclone, data_dir: Path, device: str):
    if not transport.run("version").startswith("rclone "):
        raise SyncError("Не удалось определить версию rclone.")
    print("1. Настроить это устройство")
    print("2. Создать зашифрованный файл переноса с этого устройства")
    action = input("Действие [1]: ").strip() or "1"
    if action == "2":
        path = Path(input(f"Файл переноса [{PAIRING_FILE}]: ").strip() or PAIRING_FILE).expanduser()
        if path.exists():
            raise SyncError("Файл переноса уже существует. Укажите другое имя.")
        passphrase = password("Пароль файла переноса: ")
        if password("Повторите пароль файла переноса: ") != passphrase:
            raise SyncError("Пароли файла переноса не совпадают.")
        export_pairing(transport, path, passphrase)
        print(f"Зашифрованный файл переноса создан: {path}")
        return
    if action != "1":
        raise SyncError("Выберите 1 или 2.")

    print("1. Настроить S3 с нуля")
    print("2. Импортировать зашифрованный файл переноса")
    print("3. Импортировать существующую конфигурацию rclone")
    source = input("Источник параметров [1]: ").strip() or "1"
    if source == "1":
        storage, crypt = from_scratch(transport)
        storage.update(read_credentials())
    elif source == "2":
        path = Path(input("Путь к зашифрованному файлу переноса: ").strip()).expanduser()
        storage, crypt = import_pairing(transport, path, password("Пароль файла переноса: "))
        storage.update(read_credentials())
    elif source == "3":
        path = Path(input("Путь к конфигу rclone: ").strip()).expanduser()
        storage, crypt = read_rclone_profile(transport, path)
    else:
        raise SyncError("Выберите 1, 2 или 3.")

    selected_device = input(f"Имя этого устройства [{device}]: ").strip() or device
    if not DEVICE.fullmatch(selected_device):
        raise SyncError("Имя устройства должно содержать до 32 строчных латинских букв, цифр и дефисов.")
    config_path = data_dir / "rclone.conf"
    if config_path.exists() and input("Заменить настройки Chat Sync на этом устройстве? [y/N]: ").strip().lower() not in ("y", "yes", "д", "да"):
        print("Сохранение отменено.")
        return

    save_private(config_path, settings_text(storage, crypt))
    save_private(data_dir / "settings.json", json.dumps({"device": selected_device}) + "\n")
    print("Настройки сохранены. Запустите chat-sync check и chat-sync ui. В интерфейсе нажмите «Получить из облака».")
