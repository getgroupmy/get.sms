"""Who may do what in the console.

Each console user has one role: a set of permissions plus a scope. "all" sees
every app and its messages; "own" only the apps the user created (and their
messages). Signing in with the admin token is the owner role. Checks run on the
server; the console only hides what you cannot use.
"""
from __future__ import annotations

from dataclasses import dataclass

PERMISSIONS = {
    "overview.view": "See the dashboard",
    "devices.view": "See gateway phones",
    "devices.manage": "Pair, rename, pause and remove gateway phones",
    "clients.view": "See linked apps",
    "clients.manage": "Create apps, rotate and revoke their API keys",
    "messages.view": "See the message log (numbers and status)",
    "messages.body": "Read the text of sent and received SMS",
    "messages.send": "Send an SMS from the console",
    "messages.manage": "Cancel and retry messages",
    "inbox.view": "See SMS the phones received",
    "audit.view": "Check the audit trail",
    "admins.manage": "Create console users and set their roles",
    "system.update": "Update get.sms, and the Gateway app phones download",
    "bulk360.manage": "Add, change and remove Bulk360 accounts (API keys)",
}

_ALL = set(PERMISSIONS)
ROLES: dict[str, dict] = {
    "owner": {"perms": _ALL, "scope": "all", "label": "Owner: everything, including console users and updates"},
    "admin": {"perms": _ALL - {"admins.manage", "system.update"}, "scope": "all",
              "label": "Admin: everything except console users and updates"},
    "operator": {"perms": {"overview.view", "devices.view", "devices.manage", "clients.view", "messages.view",
                           "messages.send", "messages.manage", "inbox.view"},
                 "scope": "all", "label": "Operator: phones and the queue; no API keys, no message text"},
    "developer": {"perms": {"overview.view", "devices.view", "clients.view", "clients.manage", "messages.view",
                            "messages.body", "messages.send"},
                  "scope": "own", "label": "Developer: own apps, their keys and messages"},
    "auditor": {"perms": {"overview.view", "devices.view", "clients.view", "messages.view", "inbox.view",
                          "audit.view"},
                "scope": "all", "label": "Auditor: read only, no message text"},
}


@dataclass(frozen=True)
class Ctx:
    actor: str  # what the audit trail records: "admin" (token) or "admin:<username>"
    username: str | None
    role: str

    @property
    def perms(self) -> set[str]:
        return ROLES[self.role]["perms"]

    @property
    def sees_all(self) -> bool:
        return ROLES[self.role]["scope"] == "all"

    def can(self, perm: str) -> bool:
        return perm in self.perms

    @property
    def owner_tag(self) -> str:
        """What an app this user creates is recorded under."""
        return self.username or "token"
