"""A26 notebook adapter. Positional selectors never serve as executable IDs."""

from desk_model import Chat, Desk, Message, Project, Reading, Scope
from notebook import Invalid, Store


class Local:
    def __init__(self, store: Store):
        self.store = store

    def read(self) -> Desk:
        items = []
        for i, project in enumerate(self.store.book["projects"]):
            chats = tuple(Chat(Scope(str(i), str(j)), dialog["name"])
                          for j, dialog in enumerate(project["dialogs"]))
            items.append(Project(str(i), project["name"], chats[project["active"]].scope, chats))
        if not items:
            raise Invalid("Создайте локальный проект.")
        dialog = self.store.dialog
        current = items[self.store.book["active"]].chats[self.store.project["active"]]
        messages = tuple(Message("Вы", row["text"], row["at"]) for row in dialog["entries"])
        readings = tuple(Reading(name, None, "A31 не подключён", None, 0)
                         for name in ("Очередь", "Лимит", "Контекст", "Расход"))
        return Desk(tuple(items), current, messages, dialog["draft"], readings)

    def _check(self, scope):
        if scope != self.read().current.scope:
            raise Invalid("Диалог изменился.")

    def edit(self, scope: Scope, text: str):
        self._check(scope)
        self.store.change("edit", draft=text)

    def save(self, scope: Scope, text: str):
        self._check(scope)
        self.store.change("save", draft=text)

    def select(self, scope: Scope, draft: str):
        state = self.read()
        if any(chat.scope == scope for project in state.projects for chat in project.chats):
            return self.store.change("pick_chat", (int(scope.project), int(scope.chat)), draft=draft)
        raise Invalid("Диалог недоступен.")

    def rename(self, scope: Scope, name: str, draft: str):
        self._check(scope)
        if name != self.store.dialog["name"]:
            self.store.change("rename_dialog", name, draft=draft)

    def new_chat(self, name: str, draft: str):
        self.store.change("dialog", name, draft=draft)

    def new_project(self, name: str, draft: str):
        self.store.change("project", name, draft=draft)
