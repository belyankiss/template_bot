import asyncio
import signal
import subprocess
import shutil
import os
from pathlib import Path

import aiohttp


class NgrokManager:
    """
    Менеджер ngrok с установкой через APT:
    - install() — добавляет key+repo и ставит пакет ngrok
    - start(port) — запуск в фоне
    - wait_for_https_tunnel() — ждёт https URL из :4040
    - stop() — корректное завершение процесса
    """
    APT_KEY_URL = "https://ngrok-agent.s3.amazonaws.com/ngrok.asc"
    APT_LIST_PATH = "/etc/apt/sources.list.d/ngrok.list"
    APT_KEY_DST = "/etc/apt/trusted.gpg.d/ngrok.asc"

    def __init__(self, api_url: str = "http://127.0.0.1:4040/api/tunnels"):
        self.api_url = api_url
        self.proc: subprocess.Popen | None = None

    @staticmethod
    def _exists_in_path() -> bool:
        return shutil.which("ngrok") is not None

    @staticmethod
    def _detect_codename(default: str = "bookworm") -> str:
        """
        Пробуем вытащить VERSION_CODENAME из /etc/os-release.
        Возвращаем default, если не нашли.
        """
        try:
            with open("/etc/os-release", "r", encoding="utf-8") as f:
                data = f.read()
            for line in data.splitlines():
                if line.startswith("VERSION_CODENAME="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'") or default
        except Exception:
            pass
        return default

    @staticmethod
    def _run_shell(cmd: str, *, sudo_password: str | None = None):
        """
        Запуск shell-команды (для пайпов/redirect'ов). Если передан sudo_password,
        команда может содержать 'sudo -S ...' и пароль будет подан в stdin.
        """
        kwargs = dict(shell=True, check=True, text=True)
        if sudo_password is not None:
            return subprocess.run(cmd, input=sudo_password + "\n", **kwargs)
        return subprocess.run(cmd, **kwargs)

    def install(
        self,
        *,
        codename: str | None = None,
        assume_yes: bool = True,
        use_sudo: bool = True,
        sudo_password: str | None = None,
    ):
        """
        Установка через APT по новой инструкции.
        - codename: override для дистрибутива (например, 'bookworm', 'jammy').
        - assume_yes: добавляет -y к apt install.
        - use_sudo: если False — команды выполнятся без sudo (скрипт должен быть root).
        - sudo_password: опционально — будет подан в stdin для 'sudo -S ...'.
        """
        if self._exists_in_path():
            return

        cd = codename or self._detect_codename()

        # 1) импорт ключа
        # curl -sSL <key_url> | sudo tee /etc/apt/trusted.gpg.d/ngrok.asc >/dev/null
        cmd_key = (
            f"curl -sSL {self.APT_KEY_URL} | "
            f"{'sudo -S ' if use_sudo else ''}tee {self.APT_KEY_DST} >/dev/null"
        )
        self._run_shell(cmd_key, sudo_password=sudo_password if use_sudo else None)

        # 2) репозиторий
        # echo 'deb https://ngrok-agent.s3.amazonaws.com <codename> main' |
        #   sudo tee /etc/apt/sources.list.d/ngrok.list
        repo_line = f"deb https://ngrok-agent.s3.amazonaws.com {cd} main"
        cmd_repo = (
            f"echo '{repo_line}' | "
            f"{'sudo -S ' if use_sudo else ''}tee {self.APT_LIST_PATH}"
        )
        self._run_shell(cmd_repo, sudo_password=sudo_password if use_sudo else None)

        # 3) apt update && apt install ngrok
        # важно делать update перед install
        install_flag = "-y" if assume_yes else ""
        cmd_install = (
            f"{'sudo -S ' if use_sudo else ''}apt update && "
            f"{'sudo -S ' if use_sudo else ''}apt install {install_flag} ngrok"
        ).strip()
        self._run_shell(cmd_install, sudo_password=sudo_password if use_sudo else None)

        # после установки бинарь должен оказаться в PATH (/usr/bin/ngrok)
        if not self._exists_in_path():
            # на всякий: попробуем /usr/bin/ngrok
            if not Path("/usr/bin/ngrok").exists():
                raise RuntimeError("ngrok установлен, но не найден в PATH")

    @staticmethod
    def ensure_token(token: str):
        """Проставляет authtoken, если его ещё нет в конфиге."""
        cfg = Path.home() / ".config" / "ngrok" / "ngrok.yml"
        if not cfg.exists():
            subprocess.run(["ngrok", "config", "add-authtoken", token], check=True)

    def start(self, port: int = 8000, region: str | None = None, extra_args: list[str] | None = None):
        """Запускает ngrok http <port> в фоне (не блокирует)."""
        cmd = ["ngrok", "http", str(port)]
        if region:
            cmd += ["--region", region]
        if extra_args:
            cmd += extra_args
        self.proc = subprocess.Popen(cmd)

    async def wait_for_https_tunnel(self, timeout: float = 30.0) -> str:
        """Ожидает появления https-туннеля в API ngrok и возвращает public_url."""
        deadline = asyncio.get_event_loop().time() + timeout
        async with aiohttp.ClientSession() as s:
            while True:
                try:
                    async with s.get(self.api_url, timeout=3) as resp:
                        data = await resp.json()
                    for t in data.get("tunnels", []):
                        pub = t.get("public_url", "")
                        if pub.startswith("https://"):
                            return pub.rstrip("/")
                except Exception:
                    pass
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Не дождался https-туннеля от ngrok")
                await asyncio.sleep(0.5)

    def stop(self):
        """Корректно останавливает ngrok, если запущен нами."""
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGINT)
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
        self.proc = None
