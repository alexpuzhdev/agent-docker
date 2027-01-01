"""Public IPC between the notebook and the independent consent window."""

import json
import re
import secrets
import unicodedata

from notebook import unique

ERRORS = {
    "offline": "Нет связи с Bot. Проверьте процесс и порт панели.",
    "incompatible": "Несовместимая панель. Подключение закрыто.",
    "stale": "Изменились экземпляр или сеанс. Выберите цель заново.",
    "denied": "Доступ отклонён. Проверьте код и право сохранять заметки.",
    "unknown": "Нет квитанции. Проверьте заметки в Bot до новой передачи.",
    "expired": "Срок окна истёк. Подключитесь заново.",
    "closed": "Bot не подключён.",
}


def decode(line):
    obj = json.loads(line.decode(), object_pairs_hook=unique)
    if type(obj) is not dict:
        raise ValueError()
    return obj


def target(data):
    if (type(data) is not dict or set(data) != {"port", "instance", "epoch", "revision", "build"}
            or type(data["port"]) is not int or not 0 < data["port"] < 65536
            or type(data["epoch"]) is not int or not 0 < data["epoch"] < 2**53
            or not re.fullmatch("bot_[0-9a-f]{32}", data["instance"])
            or not re.fullmatch("rev_[0-9a-f]{32}", data["revision"])
            or not re.fullmatch(r"[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}", data["build"])):
        raise ValueError()
    return data


def describe(data):
    return ("127.0.0.1:{port}  ·  v{build}\n{instance}\n"
            "Поколение {epoch}\n{revision}").format(**data)


def suitable(name):
    def alnum(c):
        return unicodedata.category(c)[0] in "LN"
    return (0 < len(name) <= 60 and alnum(name[0]) and name == name.strip()
            and all(alnum(c) or c in " ._()+-" for c in name))


class Consent:
    """No persistent grant. One preview authorizes at most one specific write."""

    def __init__(self):
        self.phase = "login"
        self.peer = None
        self.pending = None
        self.status = "Выберите цель в отдельном окне."

    def stop(self, reason):
        if self.phase == "saving" and reason in {"closed", "offline", "expired"}:
            reason = "unknown"
        self.phase = "stopped"
        self.peer = self.pending = None
        self.status = ERRORS[reason]

    def project_changed(self):
        if self.phase == "saving":
            raise ValueError()
        if self.phase == "preview":
            self.stop("closed")

    def request(self, project=None):
        if self.phase != "ready":
            raise ValueError()
        if project is None:
            self.phase = "checking"
            self.status = "Проверка подключения…"
            return {"op": "check"}
        self.pending = (secrets.token_hex(16), project)
        self.phase = "preview"
        self.status = "Проверьте текст и цель в окне согласия."
        return {"op": "preview", "nonce": self.pending[0], "alias": project}

    def receive(self, message, project):
        state = message.get("status")
        if set(message) == {"status"} and state in ERRORS:
            self.stop(state)
        elif self.phase == "login" and state == "ready" and set(message) == {"status", "target"}:
            self.peer = target(message["target"])
            self.phase = "ready"
            self.status = "Цель проверена."
        elif self.phase == "preview" and set(message) == {"status", "nonce"}:
            if (message["nonce"], project) != self.pending:
                self.stop("stale")
                return
            self.pending = None
            if state == "confirm":
                self.phase = "saving"
                self.status = "Проверка цели и сохранение…"
                return {"op": "permit", "nonce": message["nonce"]}
            if state != "cancel":
                raise ValueError()
            self.phase = "ready"
            self.status = "Передача отменена."
        elif self.phase == "saving" and message == {"status": "saved"}:
            self.phase = "ready"
            self.status = "Заметка сохранена в Bot."
        elif self.phase == "checking" and message == {"status": "ready"}:
            self.phase = "ready"
            self.status = "Цель проверена."
        else:
            raise ValueError()
