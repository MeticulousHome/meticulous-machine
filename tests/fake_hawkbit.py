"""A hawkBit server in memory, as much of it as misc/hawkbit-upload.py uses.

It keeps what it is sent, answers lists in pages like the real one (50 entries
unless asked for more) and finds machines with the same target queries. What a
query matches follows hawkBit 1.0.3 (SpecificationBuilder): != on a
distribution set also matches a machine without one, != on an attribute leaves
a machine that does not report it out of the whole query (an inner join, also
where an "or" names it otherwise), and =is= null matches it.
A set that is handed out is locked: its software module cannot be deleted. A set
that a machine or a rollout was given keeps its name and version taken after it
is deleted. A set that is invalidated is taken off the filters.
A rollout starts all its groups at once, unless `waiting_groups` is set: then
only the first starts, and each machine of the others holds a scheduled action
until start_groups(). A deleted rollout that had actions keeps its name taken.

`Fleet` adds what happens between uploads: hawkBit and the reconciler that hand
out the release of a filter, and machines that install it or go back.
"""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

TOKEN = re.compile(
    r"""\s*(?:(?P<open>\()|(?P<close>\))|(?P<joint>and|or)\b"""
    r"""|(?P<field>[A-Za-z_][\w.]*)\s*(?P<operator>==|!=|=is=|=in=)\s*"""
    r"""(?:"(?P<text>[^"]*)"|\((?P<list>[^)]*)\)|(?P<word>[^\s()]+)))"""
)


def parse_query(query: str):
    """The query as a function of (field -> value or None)."""
    tokens, position = [], 0
    while query[position:].strip():
        match = TOKEN.match(query, position)
        if not match:
            raise ValueError(f"cannot read the query at: {query[position:]}")
        tokens.append(match)
        position = match.end()

    def joined(word, part):
        terms = [part()]
        while tokens and tokens[0]["joint"] == word:
            tokens.pop(0)
            terms.append(part())
        return (lambda get: any(t(get) for t in terms)) if word == "or" else (lambda get: all(t(get) for t in terms))

    def either():
        return joined("or", both)

    def both():
        return joined("and", single)

    def single():
        token = tokens.pop(0)
        if token["open"]:
            inner = either()
            if not tokens or not tokens.pop(0)["close"]:
                raise ValueError(f"a group is not closed: {query}")
            return inner
        if not token["field"]:
            raise ValueError(f"unexpected {token[0]!r}: {query}")
        return comparison(token)

    # hawkBit joins the attribute of a != with an inner join: a machine that does not
    # report it is left out of the whole query.
    joined_inner = {
        token["field"] for token in tokens
        if token["field"] and token["operator"] == "!=" and token["field"].lower().startswith("attribute.")
    }
    parsed = either()
    if tokens:
        raise ValueError(f"unexpected {tokens[0][0]!r}: {query}")
    return lambda get: all(get(field) is not None for field in joined_inner) and parsed(get)


def comparison(token):
    field, operator = token["field"], token["operator"]
    value = token["text"] if token["text"] is not None else token["word"]
    if operator == "=is=":
        if value != "null":
            raise ValueError("=is= is only known with null here")
        return lambda get: get(field) is None
    if operator == "=in=":
        values = {entry.strip() for entry in token["list"].split(",")}
        return lambda get: get(field) in values
    if operator == "==":
        return lambda get: get(field) == value
    if field.lower().startswith("attribute."):
        return lambda get: get(field) is not None and get(field) != value
    return lambda get: get(field) != value


class Conflict(ValueError):
    """hawkBit answers 409."""


class FakeHawkbit:
    longest_page = 500
    waiting_groups = False

    def __init__(self):
        self.sets, self.modules, self.filters, self.rollouts = {}, {}, {}, {}
        self.targets, self.actions, self.thresholds = {}, {}, {}
        self.deleted_sets, self.locked, self.referenced = {}, set(), set()
        self.retired_rollout_names = set()
        self.writes = []
        self.last_id = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urlsplit(self.path)
                if self.command != "GET":
                    fake.writes.append(f"{self.command} {url.path}")
                try:
                    status, content = fake.handle(
                        self.command, unquote(url.path).strip("/").split("/"),
                        {key: values[0] for key, values in parse_qs(url.query).items()}, body,
                    )
                except KeyError as error:
                    status, content = 404, {"message": f"no {error}"}
                except Conflict as error:
                    status, content = 409, {"message": str(error)}
                except ValueError as error:
                    status, content = 400, {"message": str(error)}
                payload = json.dumps(content).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_DELETE = answer

            def log_message(self, *_arguments):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def new_id(self) -> int:
        self.last_id += 1
        return self.last_id

    # What the script asks for

    def handle(self, method, path, parameters, body):
        if path[0] == "rollout-manager":
            rollout = int(path[2])
            if method == "PUT":
                self.thresholds[rollout] = json.loads(body)
            found = self.thresholds.get(rollout)
            return 200, {"source": "override" if found else "default", "thresholds": found or []}

        kind, rest = path[2], path[3:]
        if kind == "targets":
            return self.handle_targets(method, rest, parameters)
        store = {
            "distributionsets": self.sets, "softwaremodules": self.modules,
            "targetfilters": self.filters, "rollouts": self.rollouts,
        }[kind]
        if not rest:
            if method == "GET":
                return 200, self.page(list(store.values()), parameters)
            created = [self.create(kind, store, entry) for entry in self.listed(body)]
            return 201, created if isinstance(json.loads(body), list) else created[0]

        entry = store[int(rest[0])]
        if rest[1:] == ["deploygroups"]:
            return 200, self.page(entry["deploygroups"], parameters)
        if rest[1:] == ["autoAssignDS"]:
            if method == "POST":
                wanted = json.loads(body)
                if self.sets[wanted["id"]].get("valid") is False:
                    raise ValueError(f"set {wanted['id']} is invalidated")
                self.locked.add(self.sets[wanted["id"]]["id"])
                entry.update(
                    autoAssignDistributionSet=self.sets[wanted["id"]]["id"],
                    autoAssignActionType=wanted["type"], autoAssignWeight=wanted["weight"],
                )
            else:
                entry.pop("autoAssignDistributionSet", None)
        elif rest[1:2] == ["artifacts"]:
            if method == "POST":
                name = re.search(rb'filename="([^"]+)"', body)[1].decode()
                entry["artifacts"].append({"id": self.new_id(), "filename": name})
                return 201, entry["artifacts"][-1]
            if method == "DELETE":
                entry["artifacts"] = [a for a in entry["artifacts"] if a["id"] != int(rest[2])]
            return 200, entry["artifacts"]
        elif method == "DELETE":
            if kind == "softwaremodules":
                if any(entry in other["modules"] and other["id"] in self.locked for other in self.sets.values()):
                    raise ValueError(f"{entry['name']}:{entry['version']} is locked")
                # Gone for every set that still uses it.
                entry["artifacts"] = []
            elif kind == "distributionsets":
                self.deleted_sets[entry["id"]] = entry
                for other in self.filters.values():
                    if other.get("autoAssignDistributionSet") == entry["id"]:
                        del other["autoAssignDistributionSet"]
            elif kind == "rollouts":
                # hawkBit deletes the actions of the groups that have not started, and keeps
                # the name of a rollout that had actions.
                for identifier, action in list(self.actions.items()):
                    if action.get("rollout") == entry["id"]:
                        self.retired_rollout_names.add(entry["name"])
                        if action.get("scheduled"):
                            del self.actions[identifier]
            del store[int(rest[0])]
        elif method == "PUT":
            entry.update(json.loads(body))
        return 200, entry

    @staticmethod
    def listed(body) -> list:
        content = json.loads(body)
        return content if isinstance(content, list) else [content]

    def create(self, kind, store, entry) -> dict:
        taken = list(store.values())
        if kind == "distributionsets":
            taken += [other for other in self.deleted_sets.values() if other["id"] in self.referenced]
        if kind in ("distributionsets", "softwaremodules") and any(
            (other["name"], other["version"]) == (entry["name"], entry["version"]) for other in taken
        ):
            raise Conflict(f"{entry['name']}:{entry['version']} exists")
        if kind == "rollouts" and entry["name"] in self.retired_rollout_names:
            raise Conflict(f"rollout {entry['name']} exists")
        if "query" in entry or "targetFilterQuery" in entry:
            parse_query(entry.get("query") or entry["targetFilterQuery"])
        entry = {**entry, "id": self.new_id()}
        entry["createdAt"] = entry["id"]
        if kind == "softwaremodules":
            entry["artifacts"] = []
        elif kind == "distributionsets":
            entry["modules"] = [self.modules[int(module["id"])] for module in entry["modules"]]
        elif kind == "rollouts":
            self.locked.add(int(entry["distributionSetId"]))
            self.referenced.add(int(entry["distributionSetId"]))
            waits = self.waiting_groups and len(entry.get("groups") or [1]) > 1
            entry["status"] = "paused" if waits else "running"
            entry["deploygroups"] = [
                {"id": self.new_id(), "name": str(order), "status": "scheduled" if waits and order > 1 else "running"}
                for order in range(1, len(entry.get("groups") or [1]) + 1)
            ]
            for name in self.matching(entry["targetFilterQuery"]) if waits else []:
                identifier = self.new_id()
                self.actions[identifier] = {
                    "id": identifier, "target": name, "set": int(entry["distributionSetId"]), "weight": 0,
                    "active": False, "scheduled": True, "rollout": entry["id"],
                }
        store[entry["id"]] = entry
        return entry

    def page(self, entries, parameters) -> dict:
        offset, limit = int(parameters.get("offset", 0)), min(int(parameters.get("limit", 50)), self.longest_page)
        content = entries[offset:offset + limit]
        return {"content": content, "total": len(entries), "size": len(content)}

    def handle_targets(self, method, rest, parameters):
        if not rest:
            found = [self.targets[name] for name in self.matching(parameters["q"])]
            return 200, self.page(found, parameters)
        target = self.targets[rest[0]]
        if rest[1:] == ["attributes"]:
            return 200, target["attributes"]
        actions = [action for action in self.actions.values() if action["target"] == rest[0]]
        if method == "DELETE":
            self.actions[int(rest[2])]["active"] = False
            left = [action for action in actions if action["active"]]
            if left:
                target["assigned"] = left[0]["set"]
            else:
                target.update(assigned=target["installed"], status="in_sync")
            return 200, {}
        return 200, self.page([{**a, "status": "pending"} for a in actions if a["active"]], parameters)

    def invalidate(self, set_id: int):
        self.sets[set_id]["valid"] = False
        for entry in self.filters.values():
            if entry.get("autoAssignDistributionSet") == set_id:
                del entry["autoAssignDistributionSet"]

    # Machines

    def machine(self, name: str, **attributes):
        self.targets[name] = {"controllerId": name, "attributes": attributes, "assigned": None, "installed": None,
                              "status": "registered"}

    def matching(self, query: str) -> list[str]:
        matches = parse_query(query)
        return sorted(name for name, target in self.targets.items() if matches(lambda field: self.value(target, field)))

    def value(self, target, field):
        kind, _, key = field.partition(".")
        if kind.lower() == "controllerid":
            return target["controllerId"]
        if kind == "attribute":
            return target["attributes"].get(key)
        if kind == "updatestatus":
            return target["status"]
        release = target[{"assignedDS": "assigned", "installedDS": "installed"}[kind]]
        return (self.sets.get(release) or self.deleted_sets.get(release) or {}).get(key)


class Fleet(FakeHawkbit):
    """The server together with the reconciler and the machines."""

    def assign(self, name: str, set_id: int, weight: int = 0):
        """Ignored when it is what the machine was given last."""
        if self.targets[name]["assigned"] == set_id:
            return
        self.locked.add(set_id)
        self.referenced.add(set_id)
        for action in self.actions.values():
            if action["active"] and action["target"] == name and not self.sets[action["set"]].get("requiredMigrationStep"):
                action["active"] = False
        identifier = self.new_id()
        self.actions[identifier] = {
            "id": identifier, "target": name, "set": set_id, "weight": weight, "active": True,
        }
        self.targets[name].update(assigned=set_id, status="pending")

    def open_actions(self, name: str) -> list[dict]:
        """In the order hawkBit offers them: by weight, then the oldest first."""
        found = [action for action in self.actions.values() if action["active"] and action["target"] == name]
        return sorted(found, key=lambda action: (-action["weight"], action["id"]))

    def reconcile(self) -> list[tuple[str, str]]:
        """One cycle of the reconciler: (machine, release) of what it assigned. The real one
        waits 24 hours before it gives a set again that failed on the machine."""
        claimed, given = set(), []
        for entry in sorted(self.filters.values(), key=lambda entry: entry["id"]):
            wanted = entry.get("autoAssignDistributionSet")
            for name in self.matching(entry["query"]) if wanted else []:
                if name in claimed:
                    raise AssertionError(f"{name} is in two filters")
                claimed.add(name)
                if wanted in (self.targets[name]["assigned"], self.targets[name]["installed"]) or self.open_actions(name):
                    continue
                self.assign(name, wanted, entry["autoAssignWeight"])
                given.append((name, self.sets[wanted]["version"]))
        return given

    def auto_assign(self) -> list[tuple[str, str]]:
        """What hawkBit does by itself: a release goes to each machine of its filter, whatever
        else is open there, unless the machine was given that release at any time before."""
        given = []
        for entry in self.filters.values():
            wanted = entry.get("autoAssignDistributionSet")
            for name in self.matching(entry["query"]) if wanted else []:
                if not any((action["target"], action["set"]) == (name, wanted) for action in self.actions.values()):
                    self.assign(name, wanted, entry["autoAssignWeight"])
                    given.append((name, self.sets[wanted]["version"]))
        return given

    def start_groups(self):
        """The rollouts start their waiting groups. hawkBit closes the scheduled action of a
        machine that was given the rollout's set last, and starts every other."""
        for rollout in self.rollouts.values():
            for group in rollout["deploygroups"]:
                group["status"] = "running"
        for action in self.actions.values():
            if not action.get("scheduled") or action["rollout"] not in self.rollouts:
                continue
            action["scheduled"] = False
            target = self.targets[action["target"]]
            if target["assigned"] != action["set"]:
                action["active"] = True
                target.update(assigned=action["set"], status="pending")

    def go_back(self, name: str):
        """The machine starts from its other slot, by itself or because somebody wants it."""
        attributes = self.targets[name]["attributes"]
        attributes["installed_version"], attributes["backup_version"] = (
            attributes["backup_version"], attributes["installed_version"],
        )

    def fail(self, name: str):
        """The machine cannot install what it is offered. hawkBit forgets the assignment."""
        self.open_actions(name)[0]["active"] = False
        self.targets[name].update(assigned=None, status="error")

    def install(self, name: str, platform_of=None, restart: bool = True):
        """The machine does what it is offered. `platform_of` says which image an app
        release is for; on any other the installer refuses it, as the real one does.
        Without `restart` a full image waits in the other slot, and the machine goes on
        reporting the image it runs until restart()."""
        action = self.open_actions(name)[0]
        action["active"] = False
        target, release = self.targets[name], self.sets[action["set"]]
        if release["name"].endswith(" App"):
            if platform_of[release["version"]] != target["attributes"].get("installed_version"):
                raise AssertionError(f"{name} was offered {release['version']}, which is for another system")
            installed = release["version"]
        else:
            # The version of the image itself: a catch-up set of it has another.
            installed = next(
                other["version"] for other in self.sets.values()
                if other["modules"] == release["modules"] and not other["name"].endswith(" Catch-up")
            )
            target["next_image"] = installed
            if restart:
                self.restart(name)
        target.update(installed=action["set"], status="in_sync" if target["assigned"] == action["set"] else "pending")
        return installed

    def restart(self, name: str):
        """The machine starts the image it installed last, and reports both slots anew: it
        reads them only when its updater starts."""
        target = self.targets[name]
        attributes = target["attributes"]
        attributes["backup_version"] = attributes.get("installed_version")
        attributes["installed_version"] = target.pop("next_image")
