#!/usr/bin/env python3
"""Bench check 2: hawkBit serves app bundles and full images from two filters.

The app bundle design gives every channel two target filters keyed on the
installed_version attribute: machines NOT on the current platform get the full
image, machines ON it get the app release. This script plays one simulated
machine through that against a real hawkBit server and reports, step by step,
what the server did against what the design expects:

  - a machine that starts reporting the new platform gets the app release;
  - a pending full image whose distribution set is a "required migration step"
    is not cancelled by a later app release, and one without the flag is;
  - the flag does not protect against the explicit cancel that
    misc/hawkbit-upload.py sends to every target of a channel on each upload.

What it exercises is hawkBit's filter auto-assignment and a manual assignment.
It creates no rollout, and the reconciler is only observed (step 12), so how a
rollout start or the reconciler treat a flagged pending action stays open
after a PASS.

It is written to be run against the production server, so it is fenced in:

  - the channel has to be a bench-* name; nightly, beta and stable are refused;
  - without --execute it only reads and prints its plan;
  - everything it creates is named bench-appbundle-*, and every write goes
    through check_write(), which refuses anything else;
  - its filters name the simulated target by controllerId, and before each
    filter write the server is asked which targets the query matches;
  - the simulated target only ever answers actions for distribution sets this
    run created; any other open action stops the run without feedback;
  - it talks https and follows no redirect, so the credentials go to the host
    given and nowhere else;
  - it deletes what it created when it ends. If a delete fails it says so and
    --cleanup, which does only that, finishes the job.

Python standard library only, so it runs on a Mac as it is. The password is
read from HAWKBIT_PASSWORD and never from the command line.

usage: HAWKBIT_PASSWORD=... bench/hawkbit-filter-check.py --host <host> [--port 443]
           [--user admin] [--channel bench-appbundle] [--execute | --cleanup]
"""

import argparse
import base64
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Every object of this check is named with this prefix; it is not configurable.
PREFIX = "bench-appbundle-"
SIM_TARGET = PREFIX + "sim-01"
DEFAULT_CHANNEL = "bench-appbundle"
# Not emmc or sdcard: no production query can match the simulated target even
# if its channel term somehow did.
BOOT_MODE = "bench-sim"
PRODUCTION_CHANNELS = ("nightly", "beta", "stable")

OLD_PLATFORM = "BENCH-P1"
NEW_PLATFORM = "BENCH-P2"

# The four distribution sets: key -> (name, version, requiredMigrationStep).
# "platform-noflag" is the control that shows the flag is what protects.
SETS = {
    "platform": (PREFIX + "platform", NEW_PLATFORM, True),
    "platform-noflag": (PREFIX + "platform-noflag", NEW_PLATFORM, False),
    "app-1": (PREFIX + "app", "A1", False),
    "app-2": (PREFIX + "app", "A2", False),
}
PLATFORM_FILTER = PREFIX + "platform (not on " + NEW_PLATFORM + ")"
APP_FILTER = PREFIX + "app (on " + NEW_PLATFORM + ")"

TENANT_CONFIGS = (
    "authentication.targettoken.enabled",
    "authentication.gatewaytoken.enabled",
    "repository.actions.autoclose.enabled",
    "rollout.approval.enabled",
    "user.confirmation.flow.enabled",
    "implicit.lock.enabled",
)

# hawkBit's own auto-assignment runs every few seconds.
AUTO_ASSIGN_WAIT = 60
KINDS = ("targetfilters", "rollouts", "distributionsets", "softwaremodules")


# One term of a filter query this check may store.
FILTER_TERM = re.compile(r'[A-Za-z._]+ (==|!=) "[A-Za-z0-9-]+"')
LOCAL_HOSTS = ("localhost", "127.0.0.1")


class Refused(Exception):
    """A guard stopped the script before it did something out of bounds."""


class Aborted(Exception):
    """The server is not in a state the check can run in."""


# --- Guards ---------------------------------------------------------------------


def check_channel(channel: str) -> str:
    """The channel if this check may use it."""
    lowered = channel.lower()
    for word in PRODUCTION_CHANNELS:
        if word in lowered:
            raise Refused(f"channel '{channel}' contains '{word}': this check never runs on a production channel")
    # A plain name cannot break out of the quotes of a filter query or turn
    # "==" into a wildcard match.
    if not re.fullmatch(r"bench-[a-z0-9-]+", channel):
        raise Refused(f"channel '{channel}' is not a bench channel: it must match bench-[a-z0-9-]+")
    return channel


def require_owned(name) -> str:
    if not isinstance(name, str) or not name.startswith(PREFIX):
        raise Refused(f"'{name}' is not an object of this check: its name does not start with {PREFIX}")
    return name


def guard_query(channel: str) -> str:
    """What every filter of this check starts with: the simulated target only."""
    return (
        f'attribute.update_channel == "{check_channel(channel)}" and attribute.boot_mode == "{BOOT_MODE}"'
        f' and controllerId == "{SIM_TARGET}"'
    )


def platform_query(channel: str) -> str:
    return f'{guard_query(channel)} and attribute.installed_version != "{NEW_PLATFORM}"'


def app_query(channel: str) -> str:
    return f'{guard_query(channel)} and attribute.installed_version == "{NEW_PLATFORM}"'


def check_filter_query(query) -> None:
    """A query this check may store on the server as a target filter."""
    if not isinstance(query, str):
        raise Refused(f"filter query is not text: {query}")
    # Only plain comparisons joined by " and ": then the controllerId term
    # bounds the whole query. No "or" in any spelling, no group, no wildcard.
    terms = query.split(" and ")
    if not all(FILTER_TERM.fullmatch(term) for term in terms):
        raise Refused(f"filter query may only join plain '==' and '!=' terms with ' and ': {query}")
    if f'controllerId == "{SIM_TARGET}"' not in terms:
        raise Refused(f"filter query does not name {SIM_TARGET}: {query}")


def check_write(method: str, path: str, body, owned: dict) -> None:
    """Raises Refused unless this write only touches objects of this check.

    `path` is relative to /rest/v1/; `owned` maps a kind to the ids this run
    created or, for the cleanup, found under the prefix.
    """
    parts = path.split("?")[0].strip("/").split("/")
    kind, rest = parts[0], parts[1:]

    if kind == "targets":
        if not rest and method == "POST":
            if not isinstance(body, list) or not body:
                raise Refused("refusing to create targets without saying which")
            for target in body:
                if target.get("controllerId") != SIM_TARGET or target.get("name") != SIM_TARGET:
                    raise Refused(f"refusing to create a target other than {SIM_TARGET}")
            return
        if rest and rest[0] == SIM_TARGET and method == "DELETE":
            if len(rest) == 1 or (len(rest) == 3 and rest[1] == "actions"):
                return
        raise Refused(f"refusing {method} {path}: not the simulated target")

    if kind not in KINDS:
        raise Refused(f"refusing {method} {path}: this check never writes there")

    if not rest:
        if method != "POST" or kind == "rollouts":
            raise Refused(f"refusing {method} {path}")
        entries = body if isinstance(body, list) else [body]
        if not entries or not all(isinstance(entry, dict) for entry in entries):
            raise Refused(f"refusing {method} {path} without a body")
        for entry in entries:
            require_owned(entry.get("name"))
            if kind == "targetfilters":
                check_filter_query(entry.get("query"))
        return

    if rest[0] not in {str(identifier) for identifier in owned.get(kind, ())}:
        raise Refused(f"refusing {method} {path}: {kind} {rest[0]} was not created by this check")
    if len(rest) > 2:
        raise Refused(f"refusing {method} {path}: this check never writes that deep")
    action = rest[1] if len(rest) == 2 else None
    if method == "DELETE" and (action is None or (kind, action) == ("targetfilters", "autoAssignDS")):
        return
    if method == "POST" and (kind, action) == ("softwaremodules", "artifacts"):
        return
    if method == "POST" and (kind, action) == ("targetfilters", "autoAssignDS"):
        if isinstance(body, dict) and str(body.get("id")) in {str(identifier) for identifier in owned.get("distributionsets", ())}:
            return
        raise Refused("refusing to auto-assign a distribution set this check did not create")
    if method == "POST" and (kind, action) == ("distributionsets", "assignedTargets"):
        if isinstance(body, list) and body and all(target.get("id") == SIM_TARGET for target in body):
            return
        raise Refused(f"refusing to assign to a target other than {SIM_TARGET}")
    raise Refused(f"refusing {method} {path}")


# --- HTTP -----------------------------------------------------------------------


class HttpError(Exception):
    def __init__(self, method, url, status, text):
        super().__init__(f"{method} {url}: HTTP {status} {text[:300]}")
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the Authorization header to another address."""

    def redirect_request(self, *arguments, **options):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http(method: str, url: str, headers: dict, body=None, content_type="application/json"):
    """One request; the decoded JSON answer, or None when there is none."""
    data = None
    headers = dict(headers, Accept="application/json")
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with OPENER.open(request, timeout=30) as response:
            text = response.read().decode()
        return json.loads(text) if text.strip() else None
    except urllib.error.HTTPError as error:
        raise HttpError(method, url, error.code, error.read().decode(errors="replace")) from None
    except (ValueError, http.client.HTTPException) as error:
        # A cut-off answer, or a proxy's error page instead of JSON.
        raise HttpError(method, url, "?", f"unreadable answer: {error}") from None


class Mgmt:
    """The Management API, as the user the upload script also uses."""

    def __init__(self, root: str, user: str, password: str, may_write: bool):
        self.base = root + "/rest/v1/"
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.headers = {"Authorization": "Basic " + token}
        self.may_write = may_write
        self.owned = {kind: set() for kind in KINDS}

    def get(self, path: str, **parameters):
        query = "?" + urllib.parse.urlencode(parameters) if parameters else ""
        return http("GET", self.base + path + query, self.headers)

    def get_or_none(self, path: str):
        try:
            return self.get(path)
        except HttpError as error:
            if error.status == 404:
                return None
            raise

    def list_all(self, path: str, **parameters) -> list:
        entries = []
        while True:
            page = self.get(path, limit=100, offset=len(entries), **parameters)
            entries.extend(page.get("content", []))
            if not page.get("content") or len(entries) >= page.get("total", 0):
                return entries

    def write(self, method: str, path: str, body=None, raw=None):
        if not self.may_write:
            raise Refused(f"dry run: not sending {method} {path}")
        check_write(method, path, body, self.owned)
        if raw is not None:
            return http(method, self.base + path, self.headers, raw[0], raw[1])
        return http(method, self.base + path, self.headers, body)

    def create(self, kind: str, entry: dict) -> dict:
        answer = self.write("POST", kind, entry if kind == "targetfilters" else [entry])
        created = answer if kind == "targetfilters" else answer[0]
        self.owned[kind].add(created["id"])
        return created

    def adopt(self, kind: str, entry: dict) -> None:
        """Lets the cleanup delete an object an earlier run left behind."""
        require_owned(entry.get("name"))
        self.owned[kind].add(entry["id"])

    def matching_targets(self, query: str) -> list:
        page = self.get("targets", q=query, limit=50)
        found = [target["controllerId"] for target in page.get("content", [])]
        if page.get("total", len(found)) != len(found):
            found.append(f"... {page['total']} targets in total")
        return found


class Ddi:
    """The device side of hawkBit, only ever as the simulated target."""

    def __init__(self, root: str, tenant: str, authorization: str):
        self.base = f"{root}/{tenant}/controller/v1/{SIM_TARGET}"
        self.headers = {"Authorization": authorization}

    def call(self, method: str, path: str = "", body=None):
        url = self.base + path
        # A typo here would register a stray target or act as a real machine.
        if path and not path.startswith("/"):
            raise Refused(f"not a path of the simulated target: {url}")
        return http(method, url, self.headers, body)

    def links(self) -> dict:
        """What the target is told on a poll: the kind of link -> action id."""
        answer = self.call("GET") or {}
        found = {}
        for name, link in answer.get("_links", {}).items():
            last = urllib.parse.urlparse(link["href"]).path.rstrip("/").rsplit("/", 1)[-1]
            found[name] = int(last) if last.isdigit() else last
        return found

    def report_attributes(self, **attributes):
        self.call("PUT", "/configData", {"mode": "merge", "data": attributes})

    def finish(self, kind: str, action: int):
        """Answers a deployment (or a cancellation) the way a machine that did it would."""
        self.call("GET", f"/{kind}/{action}")
        status = {"execution": "closed", "result": {"finished": "success"}, "details": ["bench check"]}
        self.call("POST", f"/{kind}/{action}/feedback", {"status": status})


# --- Server state ---------------------------------------------------------------


def find_owned(mgmt: Mgmt) -> dict:
    """Everything on the server that carries the prefix, by kind."""
    found = {}
    for kind in KINDS:
        entries = mgmt.list_all(kind, q=f"name=={PREFIX}*")
        found[kind] = [entry for entry in entries if str(entry.get("name", "")).startswith(PREFIX)]
    found["targets"] = [
        target for target in mgmt.list_all("targets", q=f"controllerId=={PREFIX}*")
        if target["controllerId"].startswith(PREFIX)
    ]
    return found


def describe(found: dict) -> list:
    return [
        f"{kind}: {entry.get('name') or entry.get('controllerId')}" + (f":{entry['version']}" if "version" in entry else "")
        for kind, entries in found.items() for entry in entries
    ]


def cleanup(mgmt: Mgmt) -> bool:
    """Deletes every object of this check. True if nothing is left.

    One failing request does not stop the rest: every delete is tried."""
    print("\nCleanup")
    found = find_owned(mgmt)

    def attempt(text: str, method: str, path: str) -> None:
        try:
            mgmt.write(method, path)
            print(f"  {text}")
        except Exception as error:  # pylint: disable=broad-except
            print(f"  FAILED: {text}: {error}")

    for kind in KINDS:
        for entry in found[kind]:
            mgmt.adopt(kind, entry)

    # Filters first, so that nothing assigns anything while the rest goes.
    for entry in found["targetfilters"]:
        if entry.get("autoAssignDistributionSet") is not None:
            attempt(f"auto-assignment of filter '{entry['name']}' removed", "DELETE", f"targetfilters/{entry['id']}/autoAssignDS")
        attempt(f"filter '{entry['name']}' deleted", "DELETE", f"targetfilters/{entry['id']}")
    for entry in found["rollouts"]:
        attempt(f"rollout '{entry['name']}' deleted", "DELETE", f"rollouts/{entry['id']}")

    for target in found["targets"]:
        if target["controllerId"] != SIM_TARGET:
            print(f"  NOT deleted: target {target['controllerId']} carries the prefix but is not {SIM_TARGET}")
            continue
        try:
            actions = mgmt.list_all(f"targets/{SIM_TARGET}/actions")
        except Exception as error:  # pylint: disable=broad-except
            print(f"  FAILED: listing the actions of {SIM_TARGET}: {error}")
            actions = []
        for action in actions:
            if action.get("active"):
                attempt(f"action {action['id']} cancelled", "DELETE", f"targets/{SIM_TARGET}/actions/{action['id']}")
                attempt(f"action {action['id']} force-quit", "DELETE", f"targets/{SIM_TARGET}/actions/{action['id']}?force=true")
        attempt(f"target {SIM_TARGET} deleted", "DELETE", f"targets/{SIM_TARGET}")

    for kind in ("distributionsets", "softwaremodules"):
        for entry in found[kind]:
            attempt(f"{kind[:-1]} '{entry['name']}:{entry.get('version')}' deleted", "DELETE", f"{kind}/{entry['id']}")

    left = describe(find_owned(mgmt))
    if left:
        print("  STILL ON THE SERVER:\n    " + "\n    ".join(left))
    else:
        print(f"  nothing named {PREFIX}* is left on the server")
    return not left


# --- The check ------------------------------------------------------------------


class Check:
    def __init__(self, mgmt: Mgmt, root: str, tenant: str, channel: str, arguments):
        self.mgmt = mgmt
        self.root = root
        self.tenant = tenant
        self.channel = channel
        self.arguments = arguments
        self.ddi = None
        self.configs = {}
        self.sets = {}
        self.filters = {}
        self.failed = False
        self.cancel_removes_flagged = False

    # Reporting

    def step(self, title: str) -> None:
        print(f"\n{title}")

    def observe(self, expectation: str, observed, passed) -> None:
        """One comparison. `passed` None marks an observation that is not judged."""
        verdict = "INFO" if passed is None else "PASS" if passed else "FAIL"
        self.failed = self.failed or passed is False
        print(f"  {verdict}  expected: {expectation}\n        observed: {observed}")

    # Server state of the simulated target

    def active_actions(self) -> list:
        """The open actions: id, set key, whether hawkBit is cancelling it, and
        who created it.

        Every open action must be for a distribution set of this run. Anything
        else was assigned by a production filter, rollout or person: the run
        stops, sends no feedback for it, and the cleanup cancels it."""
        keys = {identifier: key for key, identifier in self.sets.items()}
        actions = []
        for entry in self.mgmt.list_all(f"targets/{SIM_TARGET}/actions"):
            if not entry.get("active"):
                continue
            detail = self.mgmt.get(f"targets/{SIM_TARGET}/actions/{entry['id']}")
            set_id = int(detail["_links"]["distributionset"]["href"].rstrip("/").rsplit("/", 1)[-1])
            if set_id not in keys:
                raise Aborted(
                    f"action #{entry['id']} on the simulated target is for distribution set {set_id}, which this "
                    "check did not create. Something on the server reaches the simulated target; no feedback was sent for it"
                )
            origin = f"created by {detail.get('createdBy', '?')}"
            if detail.get("rollout") is not None:
                origin += f", rollout {detail.get('rolloutName', detail['rollout'])}"
            actions.append({
                "id": entry["id"], "set": keys[set_id], "cancelling": entry.get("type") == "cancel", "origin": origin,
            })
        return sorted(actions, key=lambda action: action["id"])

    def show(self, actions: list) -> str:
        return ", ".join(
            f"#{action['id']} {action['set']}{' (cancelling)' if action['cancelling'] else ''}" for action in actions
        ) or "no open action"

    def action_for(self, key: str):
        return next((action for action in self.active_actions() if action["set"] == key), None)

    def wait_for_action(self, key: str, seconds: int):
        deadline = time.monotonic() + seconds
        while True:
            action = self.action_for(key)
            if action or time.monotonic() >= deadline:
                return action
            time.sleep(2)

    def target_state(self) -> dict:
        def name(distribution):
            return f"{distribution['name']}:{distribution['version']}" if distribution else "none"

        return {
            "updateStatus": self.mgmt.get(f"targets/{SIM_TARGET}").get("updateStatus"),
            "installed": name(self.mgmt.get(f"targets/{SIM_TARGET}/installedDS")),
            "assigned": name(self.mgmt.get(f"targets/{SIM_TARGET}/assignedDS")),
        }

    def in_sync_on(self, state: dict, key: str) -> bool:
        return state["updateStatus"] == "in_sync" and state["installed"] == f"{SETS[key][0]}:{SETS[key][1]}"

    def finish(self, kind: str, action_id: int) -> None:
        """Reports success for an action, after looking once more that it is
        one of this check's own (active_actions stops the run otherwise)."""
        if action_id not in [action["id"] for action in self.active_actions()]:
            raise Aborted(f"action #{action_id} is no longer open on the simulated target; not answering it")
        self.ddi.finish(kind, action_id)

    def settle(self) -> None:
        """Answers every open action, so that the next step starts from a quiet target."""
        for action in self.active_actions():
            self.finish("cancelAction" if action["cancelling"] else "deploymentBase", action["id"])

    # Guarded writes

    def require_matches(self, query: str, expected: list) -> None:
        """Asks the server which targets a query matches before it is relied on."""
        found = self.mgmt.matching_targets(query)
        if found != expected:
            raise Aborted(f"query matches {found or 'nothing'} instead of {expected or 'nothing'}: {query}")

    def require_filters_contained(self) -> None:
        """Neither filter may match anything but the simulated target, with or
        without the controllerId term (which is the second fence, not the first)."""
        for query in (platform_query(self.channel), app_query(self.channel)):
            for candidate in (query, query.replace(f' and controllerId == "{SIM_TARGET}"', "")):
                found = self.mgmt.matching_targets(candidate)
                if found not in ([], [SIM_TARGET]):
                    raise Aborted(f"a filter of this check would match other targets {found}: {candidate}")

    def auto_assign(self, filter_key: str, set_key: str) -> None:
        self.require_filters_contained()
        self.mgmt.write(
            "POST", f"targetfilters/{self.filters[filter_key]}/autoAssignDS",
            {"id": self.sets[set_key], "type": "forced", "weight": 0, "confirmationRequired": False},
        )

    def assign(self, set_key: str) -> None:
        self.mgmt.write(
            "POST", f"distributionsets/{self.sets[set_key]}/assignedTargets", [{"id": SIM_TARGET, "type": "forced"}]
        )

    # Steps

    def preflight(self) -> None:
        self.step("Step 0: tenant configuration and leftovers (read only)")
        for key in TENANT_CONFIGS:
            entry = self.mgmt.get_or_none(f"system/configs/{key}")
            self.configs[key] = entry.get("value") if entry else "unknown"
            print(f"  {key} = {self.configs[key]}")
        if self.configs["user.confirmation.flow.enabled"] is True:
            raise Aborted("the confirmation flow is enabled; actions would wait for a confirmation this check does not give")

        left = describe(find_owned(self.mgmt))
        if left:
            raise Aborted("objects of an earlier run are still on the server; run --cleanup first:\n    " + "\n    ".join(left))
        others = self.mgmt.matching_targets(f'attribute.update_channel == "{self.channel}"')
        if others:
            raise Aborted(f"targets already report the channel {self.channel}: {others}")
        print(f"  nothing named {PREFIX}* on the server, and no target reports channel {self.channel}")

    def device_authorization(self, security_token: str) -> str:
        if self.configs["authentication.targettoken.enabled"] is True:
            # Preferred: this token can only ever act as the simulated target.
            return "TargetToken " + security_token
        gateway_token = os.environ.get("HAWKBIT_GATEWAY_TOKEN")
        if gateway_token:
            return "GatewayToken " + gateway_token
        raise Aborted(
            "target token authentication is disabled on this tenant. Set HAWKBIT_GATEWAY_TOKEN to let the "
            "simulated target use the fleet's gateway token (the script will not change the tenant setting)"
        )

    def plan(self) -> None:
        print("\nPlan (nothing below was done; pass --execute to do it)")
        print(f"  create target {SIM_TARGET} and report update_channel={self.channel}, boot_mode={BOOT_MODE}")
        for key, (name, version, flag) in SETS.items():
            print(f"  create distribution set {name}:{version} requiredMigrationStep={flag} with a dummy artifact")
        print(f"  create filter '{PLATFORM_FILTER}':\n      {platform_query(self.channel)}")
        print(f"  create filter '{APP_FILTER}':\n      {app_query(self.channel)}")
        print("  drive the target: full image pending, app release assigned on top, platform switch, control without the flag")
        print(f"  delete everything named {PREFIX}*")
        if self.configs["authentication.targettoken.enabled"] is not True and not os.environ.get("HAWKBIT_GATEWAY_TOKEN"):
            print("  NOTE: target token authentication is off; --execute will need HAWKBIT_GATEWAY_TOKEN")

    def run(self) -> None:
        mgmt, channel = self.mgmt, self.channel
        if self.configs["authentication.targettoken.enabled"] is not True and not os.environ.get("HAWKBIT_GATEWAY_TOKEN"):
            self.device_authorization("")  # aborts with the explanation, before anything is created

        self.step("Step 1: create the simulated target")
        created = mgmt.write("POST", "targets", [
            {"controllerId": SIM_TARGET, "name": SIM_TARGET, "description": "app bundle bench check, safe to delete"}
        ])[0]
        self.ddi = Ddi(self.root, self.tenant, self.device_authorization(created.get("securityToken", "")))
        self.observe("a new target, never seen", f"updateStatus={created.get('updateStatus')}", created.get("updateStatus") == "unknown")

        self.step("Step 2: first poll")
        links = self.ddi.links()
        self.observe("asked for attributes, no deployment", sorted(links), "configData" in links and "deploymentBase" not in links)

        self.step("Step 3: report channel and boot mode, no installed_version yet")
        self.ddi.report_attributes(update_channel=channel, boot_mode=BOOT_MODE)
        found = mgmt.matching_targets(platform_query(channel))
        # Seen on the production server: "!=" does not match a missing attribute,
        # so the "off the platform" side needs its own term for such machines
        # (attribute.installed_version =is= null matches them).
        self.observe(
            "a machine that reports no installed_version is NOT matched by the != term of the platform filter",
            f"platform filter query matches {found}", found == [],
        )

        self.step(f"Step 4: report installed_version={OLD_PLATFORM}")
        # push-v1 keeps the server's attribute refresher away from the target.
        self.ddi.report_attributes(installed_version=OLD_PLATFORM, attribute_reporter="push-v1")
        attributes = mgmt.get(f"targets/{SIM_TARGET}/attributes")
        self.observe(
            "the four attributes are stored", attributes,
            attributes.get("update_channel") == channel and attributes.get("boot_mode") == BOOT_MODE
            and attributes.get("installed_version") == OLD_PLATFORM and attributes.get("attribute_reporter") == "push-v1",
        )

        self.step("Step 5: no existing filter or rollout reaches the simulated target")
        for kind, field in (("targetfilters", "query"), ("rollouts", "targetFilterQuery")):
            for entry in mgmt.list_all(kind):
                # Only these assign: a filter with auto-assignment (hawkBit's own
                # and the reconciler's input) and a rollout that still runs.
                if kind == "targetfilters" and entry.get("autoAssignDistributionSet") is None:
                    continue
                if kind == "rollouts" and entry.get("status") == "finished":
                    continue
                query = f'({entry[field]}) and controllerId == "{SIM_TARGET}"'
                try:
                    reached = mgmt.matching_targets(query)
                except HttpError as error:
                    reached = [f"could not be evaluated: {error}"]
                if reached:
                    raise Aborted(f"{kind[:-1]} '{entry['name']}' reaches the simulated target: {reached}")
        # Stops the run if anything is open: no set of this check exists yet.
        self.active_actions()
        self.observe("no production filter or rollout matches it, and nothing was assigned to it", "none does", True)

        self.step("Step 6: distribution sets")
        for key, (name, version, flag) in SETS.items():
            module = mgmt.create("softwaremodules", {"name": name, "version": version, "type": "os"})
            boundary = uuid.uuid4().hex
            payload = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{PREFIX}dummy-{key}.txt"\r\n'
                f"Content-Type: text/plain\r\n\r\nbench check {name}:{version}\r\n--{boundary}--\r\n"
            ).encode()
            mgmt.write("POST", f"softwaremodules/{module['id']}/artifacts", raw=(payload, f"multipart/form-data; boundary={boundary}"))
            created = mgmt.create("distributionsets", {
                "name": name, "version": version, "type": "os", "modules": [{"id": module["id"]}],
                "description": "app bundle bench check, safe to delete", "requiredMigrationStep": flag,
            })
            self.sets[key] = created["id"]
            stored = mgmt.get(f"distributionsets/{created['id']}")
            self.observe(
                f"{name}:{version} stored with requiredMigrationStep={flag}",
                f"requiredMigrationStep={stored.get('requiredMigrationStep')} complete={stored.get('complete')}",
                stored.get("requiredMigrationStep") is flag and stored.get("complete") is True,
            )

        self.step("Step 7: the two filters, without auto-assignment yet")
        self.require_matches(platform_query(channel), [SIM_TARGET])
        self.require_matches(app_query(channel), [])
        self.require_filters_contained()
        self.filters["platform"] = mgmt.create("targetfilters", {"name": PLATFORM_FILTER, "query": platform_query(channel)})["id"]
        self.filters["app"] = mgmt.create("targetfilters", {"name": APP_FILTER, "query": app_query(channel)})["id"]
        in_platform, in_app = mgmt.matching_targets(platform_query(channel)), mgmt.matching_targets(app_query(channel))
        self.observe(
            f"on {OLD_PLATFORM} the target is in the platform filter only",
            f"platform filter: {in_platform}, app filter: {in_app}", in_platform == [SIM_TARGET] and in_app == [],
        )

        self.step("Step 8: switch on auto-assignment (platform filter -> full image, app filter -> app A1)")
        self.auto_assign("platform", "platform")
        self.auto_assign("app", "app-1")
        full_image = self.wait_for_action("platform", AUTO_ASSIGN_WAIT)
        actions = self.active_actions()
        self.observe(
            "the full image is assigned, the app release is not",
            self.show(actions), full_image is not None and len(actions) == 1,
        )
        if full_image is None:
            raise Aborted("no full image action to go on with")
        links = self.ddi.links()
        self.observe("the machine is offered the full image", links, links.get("deploymentBase") == full_image["id"])

        self.step("Step 9: an app release is assigned while the full image is pending (required migration step)")
        self.assign("app-2")
        actions = self.active_actions()
        kept = next((action for action in actions if action["id"] == full_image["id"]), None)
        queued = next((action for action in actions if action["set"] == "app-2"), None)
        self.observe(
            "the full image stays open and is not being cancelled; the app release waits behind it",
            self.show(actions), kept is not None and not kept["cancelling"] and queued is not None,
        )
        links = self.ddi.links()
        # Seen on the production server: the flag keeps the full image open, but
        # the newest assignment is the one offered. The installer's platform
        # check is what stops an app release on the wrong platform.
        self.observe(
            "the machine is offered the newest assignment, the app release, and no cancellation",
            links, queued is not None and links.get("deploymentBase") == queued["id"] and "cancelAction" not in links,
        )

        self.step("Step 10: the full image, still open, can be finished; the app release stays offered")
        self.finish("deploymentBase", full_image["id"])
        links = self.ddi.links()
        self.observe(
            "after the full image the app release is still offered",
            f"{links}; {self.target_state()}", queued is not None and links.get("deploymentBase") == queued["id"],
        )
        if queued is not None:
            self.finish("deploymentBase", queued["id"])
        state = self.target_state()
        self.observe("the target is in sync on the app release", state, self.in_sync_on(state, "app-2"))

        self.step(f"Step 11: the machine now reports installed_version={NEW_PLATFORM}")
        self.ddi.report_attributes(installed_version=NEW_PLATFORM)
        in_platform, in_app = mgmt.matching_targets(platform_query(channel)), mgmt.matching_targets(app_query(channel))
        self.observe(
            "it left the platform filter and entered the app filter",
            f"platform filter: {in_platform}, app filter: {in_app}", in_platform == [] and in_app == [SIM_TARGET],
        )
        release = self.wait_for_action("app-1", AUTO_ASSIGN_WAIT)
        self.observe(
            "hawkBit assigns the app filter's release (A1) on its own",
            self.show(self.active_actions()), release is not None,
        )
        if release is not None:
            self.finish("deploymentBase", release["id"])
            state = self.target_state()
            self.observe("the target is in sync on app A1", state, self.in_sync_on(state, "app-1"))

        self.step("Step 12: a newer app release (A2) is put on the app filter; the target had A2 before")
        self.auto_assign("app", "app-2")
        print(f"  waiting up to {self.arguments.reconciler_wait} s for the reconciler (hawkBit itself skips a set the target already had)")
        again = self.wait_for_action("app-2", self.arguments.reconciler_wait)
        self.observe(
            "only the reconciler can assign it; if nothing came, it is in dry-run or does not manage this filter",
            self.show(self.active_actions()) + (f" ({again['origin']})" if again else ""), None,
        )
        if again is not None:
            self.finish("deploymentBase", again["id"])

        self.step(f"Step 13: control. Back on {OLD_PLATFORM}, the full image WITHOUT the flag, then an app release")
        # The app filter is done; without auto-assignment the reconciler leaves
        # the target alone for the rest of the check.
        mgmt.write("DELETE", f"targetfilters/{self.filters['app']}/autoAssignDS")
        self.settle()
        self.auto_assign("platform", "platform-noflag")
        self.ddi.report_attributes(installed_version=OLD_PLATFORM)
        unprotected = self.wait_for_action("platform-noflag", AUTO_ASSIGN_WAIT)
        if unprotected is None:
            self.observe("the unflagged full image is assigned", self.show(self.active_actions()), False)
        else:
            self.assign("app-1")
            actions = self.active_actions()
            cancelled = next((action for action in actions if action["id"] == unprotected["id"]), None)
            closed_by_server = cancelled is None and self.configs["repository.actions.autoclose.enabled"] is True
            links = self.ddi.links()
            self.observe(
                "without the flag the pending full image IS cancelled by the app release",
                f"{self.show(actions)}; links {links}",
                # Seen on the production server: the action goes to cancelling and
                # the app release is offered; the device gets no cancel link.
                closed_by_server or (cancelled is not None and cancelled["cancelling"]),
            )
            if cancelled is not None and cancelled["cancelling"]:
                self.finish("cancelAction", unprotected["id"])

        self.step("Step 14: the upload script's cancel of a flagged full image (DELETE, then DELETE ?force=true)")
        # misc/hawkbit-upload.py does this to every open action of every target
        # of a channel before each rollout (deleteAllActionsForChannel).
        self.settle()
        self.assign("platform")
        flagged = self.action_for("platform")
        if flagged is None:
            self.observe("the flagged full image is assigned by hand", self.show(self.active_actions()), False)
        else:
            mgmt.write("DELETE", f"targets/{SIM_TARGET}/actions/{flagged['id']}")
            mgmt.write("DELETE", f"targets/{SIM_TARGET}/actions/{flagged['id']}?force=true")
            after = self.action_for("platform")
            self.cancel_removes_flagged = after is None
            self.observe(
                "the flag does not stop that cancel: the pending full image is gone",
                self.show(self.active_actions()), after is None,
            )

    def design_notes(self) -> None:
        """What a PASS does and does not say, next to the verdict."""
        print("\nFor the design")
        if self.cancel_removes_flagged:
            print(
                "  - A flagged full image does NOT survive hawkbit-upload.py: its deleteAllActionsForChannel cancels and\n"
                "    force-quits every open action of the channel. The app release upload has to skip or scope that call."
            )
        print(
            "  - Exercised: filter auto-assignment and a manual assignment. NOT exercised: an action created by a\n"
            "    rollout start (static groups, as production uses, or dynamic) and the reconciler, which step 12 only observes."
        )


def parse_arguments(argv):
    parser = argparse.ArgumentParser(description="hawkBit check of the two-filter app bundle design, on a bench channel only.")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=443, help="https on every port (default 443)")
    parser.add_argument("--insecure-http", action="store_true", help="plain http; only accepted for a server on localhost")
    parser.add_argument("--user", default="admin")
    parser.add_argument("--tenant", default="DEFAULT")
    parser.add_argument("--channel", default=DEFAULT_CHANNEL, help=f"bench channel to use (default {DEFAULT_CHANNEL})")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only read and print the plan (the default)")
    mode.add_argument("--execute", action="store_true", help="create the objects, run the check, delete them")
    mode.add_argument("--cleanup", action="store_true", help=f"only delete everything named {PREFIX}*")
    parser.add_argument("--reconciler-wait", type=int, default=300, metavar="SECONDS", help="how long step 12 waits (default 300, 0 to skip)")
    return parser.parse_args(argv)


def server_root(host: str, port: int, insecure_http: bool) -> str:
    """Where the credentials go. Plain http would send them in the clear."""
    if not insecure_http:
        return f"https://{host}:{port}"
    if host not in LOCAL_HOSTS:
        raise Refused(f"--insecure-http is only for a server on {' or '.join(LOCAL_HOSTS)}, not {host}")
    return f"http://{host}:{port}"


def main(argv=None) -> int:
    arguments = parse_arguments(argv)
    try:
        # Before the password is read or anything is sent.
        channel = check_channel(arguments.channel)
        root = server_root(arguments.host, arguments.port, arguments.insecure_http)
    except Refused as refusal:
        print(f"REFUSED: {refusal}", file=sys.stderr)
        return 2

    password = os.environ.get("HAWKBIT_PASSWORD")
    if not password:
        print("Set HAWKBIT_PASSWORD (it is not taken from the command line).", file=sys.stderr)
        return 2

    mgmt = Mgmt(root, arguments.user, password, may_write=arguments.execute or arguments.cleanup)
    print(f"Server {root}, tenant {arguments.tenant}, channel {channel}, target {SIM_TARGET}")

    try:
        if arguments.cleanup:
            return 0 if cleanup(mgmt) else 1

        check = Check(mgmt, root, arguments.tenant, channel, arguments)
        check.preflight()
        if not arguments.execute:
            check.plan()
            return 0

        clean = False
        try:
            check.run()
        finally:
            # Whatever happened, and whatever goes wrong in here: say what is
            # left on the server.
            try:
                clean = cleanup(mgmt)
            except Exception as error:  # pylint: disable=broad-except
                print(f"CLEANUP FAILED: {error}", file=sys.stderr)
            if not clean:
                print(f"Objects named {PREFIX}* may be left on the server. Run this script again with --cleanup.", file=sys.stderr)
        check.design_notes()
        scope = "filter auto-assignment and manual assignment only; rollouts and the reconciler were not exercised"
        print(f"\nCHECK 2: {'FAIL' if check.failed else 'PASS'} ({scope})" + ("" if clean else " (cleanup incomplete, run --cleanup)"))
        return 1 if check.failed or not clean else 0
    except Refused as refusal:
        print(f"REFUSED: {refusal}", file=sys.stderr)
        return 2
    except Aborted as abort:
        print(f"ABORTED: {abort}", file=sys.stderr)
        return 1
    except (HttpError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # pylint: disable=broad-except
        # An answer of a shape this script does not know. The cleanup above has
        # run and has said what is left.
        print(f"ERROR: unexpected {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
