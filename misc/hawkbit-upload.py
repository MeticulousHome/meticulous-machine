#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
# SPDX-FileCopyrightText: 2021 Enrico Jörns <e.joerns@pengutronix.de>, Pengutronix
# SPDX-FileCopyrightText: 2021 Bastian Krause <bst@pengutronix.de>, Pengutronix
# SPDX-FileCopyrightText: 2024 Mimoja <mimoja@meticuloushome.com>, MeticulousHome Inc.

import math
import time
import os
import random
import attr
import requests as r
import json
from urllib.parse import quote

from requests_toolbelt import MultipartEncoder, MultipartEncoderMonitor

MAX_PRODUCTION_IMAGES_ON_SERVER = 3
MAX_TESTING_IMAGES_ON_SERVER = 2

ROLLOUT_MANAGER_PATH = "rollout-manager"
BOOT_SMOKE_THRESHOLD_NAME = "boot_smoke"
POST_UPDATE_SHOT_THRESHOLD_NAME = "post_update_shot"
BOOT_SMOKE_VERSION_ATTRIBUTE = "boot_smoke_version"
POST_UPDATE_SHOT_VERSION_ATTRIBUTE = "post_update_shot_version"

# Mirrors aux/rollout_manager/config/default_thresholds.json in
# MeticulousHome/hawkbit-docker-deployment. Only used to fill in what the Rollout
# Manager did not hand us: a missing threshold, or a threshold missing the matcher we
# are about to pin. The live GET is what normally keeps this script in step with the
# deployed defaults.
FALLBACK_THRESHOLDS = [
    {
        "name": BOOT_SMOKE_THRESHOLD_NAME,
        "percentage": 80,
        "attributes": [
            {
                "name": "boot_smoke_at",
                "type": "regex",
                "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+\d{2}:\d{2}$",
            },
            {"name": "boot_smoke_backend", "type": "exact", "pattern": "true"},
            {
                "name": "boot_smoke_firmware_version",
                "type": "regex",
                "pattern": r"^\d+\.\d+\.\d+-\d+-g[0-9a-f]+$",
            },
            {"name": "boot_smoke_status", "type": "exact", "pattern": "pass"},
            {
                "name": BOOT_SMOKE_VERSION_ATTRIBUTE,
                "type": "regex",
                "pattern": r"^\d{4}M\d+-.*$",
            },
            {"name": "boot_smoke_machine_status", "type": "regex", "pattern": "^.+$"},
            {"name": "boot_smoke_failed_checks", "type": "regex", "pattern": "^$"},
            {"name": "boot_smoke_dial_home", "type": "exact", "pattern": "true"},
            {"name": "boot_smoke_esp32", "type": "exact", "pattern": "true"},
            {"name": "boot_smoke_dial", "type": "exact", "pattern": "true"},
        ],
    },
    {
        "name": POST_UPDATE_SHOT_THRESHOLD_NAME,
        "percentage": 50,
        "attributes": [
            {"name": "post_update_shot_completed", "type": "exact", "pattern": "true"},
            {
                "name": "post_update_shot_completed_at",
                "type": "regex",
                "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+\d{2}:\d{2}$",
            },
            {
                "name": POST_UPDATE_SHOT_VERSION_ATTRIBUTE,
                "type": "regex",
                "pattern": r"^\d{4}M\d+-.*$",
            },
        ],
    },
]

# Retries for requests that are safe to replay. hawkBit occasionally answers a perfectly
# valid request with a 5xx while it is under load, so retrying recovers the run instead of
# failing the whole upload.
RETRY_MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 1.0
RETRY_JITTER_SECONDS = 0.2
ROLLOUT_GROUP_CONDITIONS = {
    "successCondition": {"condition": "THRESHOLD", "expression": "90"},
    "successAction": {"action": "PAUSE", "expression": ""},
    "errorCondition": {"condition": "THRESHOLD", "expression": "10"},
    "errorAction": {"action": "PAUSE", "expression": ""},
}

# Targets per rollout group. Stable/beta ramp up through the sizes and then keep using
# the last one; nightly uses a flat size.
ROLLOUT_GROUP_SIZES = (10, 50, 100, 200)
NIGHTLY_ROLLOUT_GROUP_SIZE = 100
# hawkBit rejects a group whose targetPercentage is below 1%.
MIN_ROLLOUT_GROUP_PERCENTAGE = 1.0

INTERNAL_TESTING_TARGETS = [
    "meticulousFamousLungo-332233",
    "meticulousLayeredHoney-000000",
    "meticulousReverencedCoffeeCanister-99900776",
]

# hawkBit answers a list request with 50 entries unless told otherwise, and never with
# more than 500.
LIST_PAGE_SIZE = 500


def channel_query(channel: str, bootmode: str) -> str:
    return f'attribute.update_channel == "{channel}" and attribute.boot_mode == "{bootmode}"'


def on_platform(platform: str) -> str:
    """Machines whose running image is this platform release."""
    return f'attribute.installed_version == "{platform}"'


def off_platform(platform: str) -> str:
    """
    The machines that report another version. hawkBit joins the attribute of a != with an
    inner join, so a machine that does not report it at all, as a few with old software do
    not, is left out of the whole query, even where an "or" names it otherwise. Those are
    found by unreported_version() instead, in a filter of their own.
    """
    return f'attribute.installed_version != "{platform}"'


def unreported_version() -> str:
    """The machines that do not report their version at all."""
    return "attribute.installed_version =is= null"


def app_distribution_name(channel: str) -> str:
    """The name every app release of a channel has in hawkBit."""
    return f"{channel} App"


CATCH_UP = " Catch-up"


def catch_up_distribution_name(distribution: str) -> str:
    """
    The name of the sets that give the full image `distribution` to the machines that do
    not get it from its rollout, while an app release is out. Each app release has its own,
    with its version and the module of the image. hawkBit's own auto-assignment gives a set
    once per machine and the reconciler skips a machine that has the set, so only a new set
    can bring the image back.
    """
    return f"{distribution}{CATCH_UP}"


def module_ids(dist: dict) -> set:
    return {module["id"] for module in dist.get("modules", [])}


# The four filters that hand out a channel's releases. They are found by name and then
# updated, so a name must not depend on the release.
def platform_filter_name(channel: str, bootmode: str) -> str:
    return (
        f"Downloads from {channel} channel, boots from {bootmode}, "
        "needs the latest version assigned"
    )


def unreported_filter_name(channel: str, bootmode: str) -> str:
    return (
        f"Downloads from {channel} channel, boots from {bootmode}, "
        "does not report its version"
    )


def app_filter_name(channel: str, bootmode: str) -> str:
    return (
        f"Downloads from {channel} channel, boots from {bootmode}, "
        "app release for its system"
    )


def went_back_filter_name(channel: str, bootmode: str) -> str:
    return (
        f"Downloads from {channel} channel, boots from {bootmode}, "
        "went back from the latest version"
    )


def platform_filter_query(
    channel: str,
    bootmode: str,
    distribution: str,
    platform: str,
    waiting_release: str = None,
) -> str:
    """
    Machines that need the channel's platform release and are not waiting for it.

    A machine the channel gave any release before, be it a full image or an app release,
    is left out: it gets the next image from the rollout, in its turn. What remains are the
    machines that are new to the channel. An update that ends in an error clears what a
    machine was given, so one whose update failed matches again. hawkBit does not give it the
    image again, but the reconciler does: a day later if the image itself failed, at once if
    something else did.

    While an app release is out the filter hands out its catch-up set, once every group of
    the image's rollout has started, and the image itself before (see
    hand_out_full_image()). A machine that installed that set and went back afterwards
    matches again only if a later update ended in an error, and then it has that set
    already. While groups wait, app release `waiting_release` is out and the image itself
    is handed out, so such a machine is left out (see not_given_yet()).
    """
    return (
        f"{channel_query(channel, bootmode)} and {off_platform(platform)}"
        f"{not_given_yet(channel, distribution, platform, waiting_release)}"
    )


def not_given_yet(
    channel: str, distribution: str, platform: str, waiting_release: str = None
) -> str:
    """
    The conditions that leave out the machines the channel gave a release before.

    With `waiting_release`, also a machine that installed that app release or its catch-up
    set, both of which only a machine that had the platform release can have. One that went
    back afterwards waits for the next app release, as when it was given it last. Without
    this, a later update that ends in an error would bring it the image itself at once.
    Sets with the name of an app release or catch-up set do not do: earlier platform
    releases had them too.
    """
    conditions = (
        f' and assignedDS.name != "{distribution}"'
        f' and assignedDS.name != "{app_distribution_name(channel)}"'
        f' and assignedDS.name != "{catch_up_distribution_name(distribution)}"'
        f' and assignedDS.version != "{platform}"'
        f' and installedDS.version != "{platform}"'
    )
    if waiting_release:
        conditions += f' and installedDS.version != "{waiting_release}"'
    return conditions


def unreported_filter_query(
    channel: str,
    bootmode: str,
    distribution: str,
    platform: str,
    waiting_release: str = None,
) -> str:
    """
    The machines of platform_filter_query() that do not report their version, as a few
    with old software do not. One query cannot find them together with the others (see
    off_platform()), so a filter of their own hands them the same set. Once they run the
    platform release they report it, and the app filter takes them.
    """
    return (
        f"{channel_query(channel, bootmode)} and {unreported_version()}"
        f"{not_given_yet(channel, distribution, platform, waiting_release)}"
    )


def app_filter_query(channel: str, bootmode: str, platform: str) -> str:
    return f"{channel_query(channel, bootmode)} and {on_platform(platform)}"


def went_back_filter_query(
    channel: str,
    bootmode: str,
    distribution: str,
    platform: str,
    release: str,
    rollout_waits: bool = False,
) -> str:
    """
    Machines that have the platform release in their other slot but run another image,
    while app release `release` is out.

    Some could not start the image, but mostly somebody went back on purpose, as support
    advises when an update leaves the machine stuck. So the image does not return by
    itself, only with the next app release, which may have the fix. The machine gets the
    catch-up set of that release, and then the set it was given last has the release's
    version, which leaves it out until the next. If the app release then ends in an error,
    hawkBit forgets it was given, and a machine that goes back gets the image once more,
    unless it installed that catch-up set already.

    The platform filter hands out the same set, so a machine that has just installed it from
    there does not get it twice: until it restarts it still reports the image before, with
    this one in its other slot. A machine that installs the image itself, from the rollout
    with the image in its other slot already, looks the same and does get this set as well.

    While groups of the image's rollout have not started (`rollout_waits`) the platform
    filter hands out the image itself (see hand_out_full_image()). A machine that was given
    the image last could have it from there, not restarted yet, so it is not taken, unless
    an update failed after it installed the image. One that went back with it waits for an
    app release after the groups started.

    The group asks for a set the platform filter leaves out, so no machine is in both, apart
    from the reconciler's forced form of the platform filter, which keeps only the
    attributes. It takes a machine whose update ended in an error first, and hands out the
    same set, or while groups wait the image itself, at once after each failure, and
    nothing to a machine that has installed it.
    The group leaves out a machine that was given another full image of the channel in
    hawkBit, but not one that was put on another image by USB.
    """
    given = [
        f'assignedDS.name == "{app_distribution_name(channel)}"',
        f'assignedDS.name == "{catch_up_distribution_name(distribution)}"',
    ]
    if rollout_waits:
        given.append(f'(installedDS.version == "{platform}" and updatestatus == "error")')
    else:
        given += [
            f'assignedDS.version == "{platform}"',
            f'installedDS.version == "{platform}"',
        ]
    return (
        f"{channel_query(channel, bootmode)}"
        f' and attribute.installed_version != "{platform}"'
        f' and attribute.backup_version == "{platform}"'
        f' and assignedDS.version != "{release}"'
        f" and ({' or '.join(given)})"
        # It may be about to get the image already.
        ' and updatestatus != "pending"'
    )


def is_retryable_status(status_code: int) -> bool:
    """A 5xx means hawkBit itself (or a proxy in front of it) failed, not the request."""
    return 500 <= status_code < 600


def retry_delay() -> float:
    """Fixed delay with jitter, so parallel uploads do not retry in lockstep."""
    jitter = random.uniform(-RETRY_JITTER_SECONDS, RETRY_JITTER_SECONDS)
    return max(0.0, RETRY_DELAY_SECONDS + jitter)


class HawkbitError(Exception):
    pass


def pin_attribute(threshold: dict, attribute_name: str, value: str):
    """
    Rewrites one attribute matcher of `threshold` into an exact match on `value`.

    Every other matcher is left untouched, so matchers the deployed defaults grew, or
    that somebody set by hand through the console, survive the update. A matcher the
    threshold does not carry is appended from FALLBACK_THRESHOLDS rather than skipped.
    """
    matchers = threshold.setdefault("attributes", [])
    for matcher in matchers:
        if matcher.get("name") == attribute_name:
            matcher["type"] = "exact"
            matcher["pattern"] = value
            return False

    matchers.append({"name": attribute_name, "type": "exact", "pattern": value})
    return True


def fallback_threshold(threshold_name: str):
    for threshold in FALLBACK_THRESHOLDS:
        if threshold["name"] == threshold_name:
            return json.loads(json.dumps(threshold))
    raise HawkbitError(f"No fallback threshold named {threshold_name}")


def pin_thresholds(thresholds, image_version: str):
    """Returns a copy of `thresholds` with the image version matchers pinned."""
    pinned = json.loads(json.dumps(list(thresholds)))
    synthesized = []

    pins = [
        (
            BOOT_SMOKE_THRESHOLD_NAME,
            BOOT_SMOKE_VERSION_ATTRIBUTE,
            image_version,
        ),
        (
            POST_UPDATE_SHOT_THRESHOLD_NAME,
            POST_UPDATE_SHOT_VERSION_ATTRIBUTE,
            image_version,
        ),
    ]

    for threshold_name, attribute_name, value in pins:
        threshold = next(
            (item for item in pinned if item.get("name") == threshold_name), None
        )
        if threshold is None:
            threshold = fallback_threshold(threshold_name)
            pinned.append(threshold)
            synthesized.append(f"threshold '{threshold_name}'")

        if pin_attribute(threshold, attribute_name, value):
            synthesized.append(f"matcher '{attribute_name}' on '{threshold_name}'")

    return pinned, synthesized


class HawkbitIdStore(dict):
    """dict raising a HawkbitMgmtTestClient related error on KeyError."""

    def __getitem__(self, key):
        try:
            return super().__getitem__(key)
        except KeyError:
            raise HawkbitError(f"{key} not yet created via HawkbitMgmtClient")


@attr.s(eq=False)
class HawkbitMgmtClient:
    """
    Test oriented client for hawkBit's Management API.
    Does not cover the whole Management API, only the parts required for the rauc-hawkbit-updater
    test suite.

    https://eclipse.dev/hawkbit/apis/management_api/
    """

    host = attr.ib(validator=attr.validators.instance_of(str))
    port = attr.ib(validator=attr.validators.instance_of(int))
    username = attr.ib(default="admin", validator=attr.validators.instance_of(str))
    password = attr.ib(default="admin", validator=attr.validators.instance_of(str))
    version = attr.ib(default="1.0", validator=attr.validators.instance_of(str))
    rollout_manager_base = attr.ib(default=None)

    def __attrs_post_init__(self):
        scheme = "https" if self.port == 443 else "http"
        self.url = f"{scheme}://{self.host}:{self.port}/rest/v1/{{endpoint}}"
        # The Rollout Manager admin API is served by the same nginx on the same host and
        # port, but outside /rest/v1/. nginx authenticates it against hawkBit's
        # /rest/v1/userinfo, so the credentials of this client apply unchanged.
        base = self.rollout_manager_base or (
            f"{scheme}://{self.host}:{self.port}/{ROLLOUT_MANAGER_PATH}"
        )
        self.rollout_manager_url = base.rstrip("/") + "/{endpoint}"
        self.id = HawkbitIdStore()

    def _request_with_retry(
        self,
        description: str,
        send_request,
        retry: bool = True,
        recovered_statuses: tuple = (),
    ):
        """
        Calls `send_request` and replays it while hawkBit answers with a 5xx status.

        Only for requests that are safe to replay: GET, PUT, DELETE and the endpoints that opt in
        via `post(retry_on_server_error=True)`.

        Returns `(response, recovered)`. `recovered` is True when a replay answered with one of
        `recovered_statuses` *after* an earlier attempt had already failed with a 5xx, which means
        that lost attempt did reach hawkBit after all. Outside of that window the status is
        reported normally, so the caller still has to check the response itself.
        """
        attempts = RETRY_MAX_RETRIES + 1 if retry else 1
        retried_after_server_error = False

        for attempt in range(1, attempts + 1):
            response = send_request()

            if (
                retried_after_server_error
                and response.status_code in recovered_statuses
            ):
                return response, True

            if not is_retryable_status(response.status_code) or attempt == attempts:
                return response, False

            delay = retry_delay()
            print(
                f"{description} failed with HTTP {response.status_code}, retrying in "
                f"{delay:.2f}s (retry {attempt} of {RETRY_MAX_RETRIES})",
                flush=True,
            )
            time.sleep(delay)
            retried_after_server_error = True

    def get(self, endpoint: str):
        """
        Performs an authenticated HTTP GET request on `endpoint`.
        Endpoint can either be a full URL or a path relative to /rest/v1/. Expects and returns the
        JSON response.
        """
        url = (
            endpoint
            if endpoint.startswith("http")
            else self.url.format(endpoint=endpoint)
        )
        req, _ = self._request_with_retry(
            f"GET {url}",
            lambda: r.get(
                url,
                headers={"Content-Type": "application/json;charset=UTF-8"},
                auth=(self.username, self.password),
            ),
        )
        if req.status_code != 200:
            try:
                raise HawkbitError(f"HTTP error {req.status_code}: {req.json()}")
            except:
                raise HawkbitError(
                    f"HTTP error {req.status_code}: {req.content.decode()}"
                )

        return req.json()

    def get_list(self, endpoint: str) -> list:
        """
        Returns every entry of a list endpoint, page by page. Without a limit hawkBit only
        answers with the 50 oldest entries, and app releases are never purged.
        """
        entries = []
        while True:
            page = self.get(f"{endpoint}?offset={len(entries)}&limit={LIST_PAGE_SIZE}")
            content = page.get("content") or []
            entries.extend(content)
            total = page.get("total")
            if not content or len(entries) >= (total if total is not None else 0):
                return entries

    def post(
        self,
        endpoint: str,
        json_data: dict = None,
        file_name: str = None,
        retry_on_server_error: bool = False,
    ):
        """
        Performs an authenticated HTTP POST request on `endpoint`.
        If `json_data` is given, it is sent along with the request and JSON data is expected in the
        response, which is in that case returned.
        If `file_name` is given, the file's content is sent along with the request and JSON data is
        expected in the response, which is in that case returned.
        json_data and file_name must not be specified in the same call.
        Endpoint can either be a full URL or a path relative to /rest/v1/.

        POST is not idempotent in general, so 5xx responses are not retried by default. Pass
        `retry_on_server_error=True` only for endpoints where replaying the identical request
        cannot create a second resource or duplicate a side effect. In particular the creating
        endpoints (softwaremodules, distributionsets, rollouts, targets, targetfilters) must not
        opt in: if hawkBit created the entity and only then failed to answer, the replay hits the
        uniqueness constraint and reports a 409 instead of the original result.
        """
        assert not (json_data and file_name)
        # The multipart encoder wraps an already opened file handle and is consumed by the first
        # attempt, so an upload cannot be replayed as-is.
        assert not (file_name and retry_on_server_error)

        url = (
            endpoint
            if endpoint.startswith("http")
            else self.url.format(endpoint=endpoint)
        )

        file_size = os.path.getsize(file_name) if file_name else 0

        def upload_logging(monitor):
            percent = monitor.bytes_read / file_size * 100
            if percent - monitor.last_upload_size > 1:
                monitor.last_upload_size = percent
                print(
                    f"{monitor.bytes_read} bytes out of {file_size} sent. ({percent:.0f}%)",
                    flush=True,
                )

        encoder = (
            MultipartEncoder(
                fields={"file": (os.path.basename(file_name), open(file_name, "rb"))}
            )
            if file_name
            else None
        )
        monitor = (
            MultipartEncoderMonitor(encoder, upload_logging) if file_name else None
        )
        if monitor:
            monitor.last_upload_size = 0

        headers = (
            {"Content-Type": "application/json;charset=UTF-8"} if json_data else None
        )
        headers = {"Content-Type": monitor.content_type} if monitor else headers

        req, _ = self._request_with_retry(
            f"POST {url}",
            lambda: r.post(
                url,
                headers=headers,
                auth=(self.username, self.password),
                json=json_data,
                data=monitor,
            ),
            retry=retry_on_server_error,
        )

        if not 200 <= req.status_code < 300:
            try:
                raise HawkbitError(f"HTTP error {req.status_code}: {req.json()}")
            except Exception:
                raise HawkbitError(
                    f"HTTP error {req.status_code}: {req.content.decode()}"
                )

        if json_data or file_name:
            return req.json()

        return None

    def put(self, endpoint: str, json_data: dict):
        """
        Performs an authenticated HTTP PUT request on `endpoint`. `json_data` is sent along with
        the request.
        `endpoint` can either be a full URL or a path relative to /rest/v1/.

        Every PUT of this client replaces the state of an existing resource, so replaying it after
        a 5xx converges on the same result.
        """
        url = (
            endpoint
            if endpoint.startswith("http")
            else self.url.format(endpoint=endpoint)
        )

        req, _ = self._request_with_retry(
            f"PUT {url}",
            lambda: r.put(url, auth=(self.username, self.password), json=json_data),
        )
        if not 200 <= req.status_code < 300:
            try:
                raise HawkbitError(f"HTTP error {req.status_code}: {req.json()}")
            except Exception:
                raise HawkbitError(
                    f"HTTP error {req.status_code}: {req.content.decode()}"
                )
        return req

    def delete(self, endpoint: str):
        """
        Performs an authenticated HTTP DELETE request on endpoint.
        Endpoint can either be a full URL or a path relative to /rest/v1/.

        Retried on 5xx like the other replayable requests. If hawkBit removed the resource and
        only then failed to answer, the replay reports a 404. That 404 counts as success only
        once an earlier attempt has failed with a 5xx, because in that window our own lost
        attempt is what removed the resource. A 404 on the first attempt still raises, so a
        genuinely missing resource is not silently swallowed.
        """
        url = (
            endpoint
            if endpoint.startswith("http")
            else self.url.format(endpoint=endpoint)
        )

        req, recovered = self._request_with_retry(
            f"DELETE {url}",
            lambda: r.delete(url, auth=(self.username, self.password)),
            recovered_statuses=(404,),
        )
        if recovered:
            print(
                f"DELETE {url} answered 404 after a server error, "
                "treating the resource as already deleted",
                flush=True,
            )
            return

        if not 200 <= req.status_code < 300:
            try:
                raise HawkbitError(f"HTTP error {req.status_code}: {req.json()}")
            except:
                raise HawkbitError(
                    f"HTTP error {req.status_code}: {req.content.decode()}"
                )

    def set_config(self, key: str, value: str):
        """
        Changes a configuration `value` of a specific configuration `key`.

        https://eclipse.dev/hawkbit/rest-api/tenant-api-guide.html#_put_restv1systemconfigskeyname
        """
        self.put(f"system/configs/{key}", {"value": value})

    def get_config(self, key: str):
        """
        Returns the configuration value of a specific configuration `key`.

        https://eclipse.dev/hawkbit/rest-api/tenant-api-guide.html#_get_restv1systemconfigskeyname
        """
        return self.get(f"system/configs/{key}")["value"]

    def add_target(self, target_id: str = None, token: str = None):
        """
        Adds a new target with id and name `target_id`.
        If `target_id` is not given, a generic id is made up.
        If `token` is given, set it as target's token, otherwise hawkBit sets a random token
        itself.
        Stores the id of the created target for future use by other methods.
        Returns the target's id.

        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_post_restv1targets
        """
        target_id = target_id or f"test-{time.monotonic()}"
        testdata = {
            "controllerId": target_id,
            "name": target_id,
        }

        if token:
            testdata["securityToken"] = token

        self.post("targets", [testdata])

        self.id["target"] = target_id
        return self.id["target"]

    def get_target(self, target_id: str = None):
        """
        Returns the target matching `target_id`.
        If `target_id` is not given, returns the target created by the most recent `add_target()`
        call.

        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_get_restv1targetstargetid
        """
        target_id = target_id or self.id["target"]

        return self.get(f"targets/{target_id}")

    def delete_target(self, target_id: str = None):
        """
        Deletes the target matching `target_id`.
        If target_id is not given, deletes the target created by the most recent add_target() call.

        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_delete_restv1targetstargetid
        """
        target_id = target_id or self.id["target"]
        self.delete(f"targets/{target_id}")

        if "target" in self.id and target_id == self.id["target"]:
            del self.id["target"]

    def get_attributes(self, target_id: str = None):
        """
        Returns the attributes of the target matching `target_id`.
        If `target_id` is not given, uses the target created by the most recent `add_target()`
        call.
        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_get_restv1targetstargetidattributes
        """
        target_id = target_id or self.id["target"]

        return self.get(f"targets/{target_id}/attributes")

    def add_softwaremodule(self, name: str = None, module_type: str = "os"):
        """
        Adds a new software module with `name`.
        If `name` is not given, a generic name is made up.
        Stores the id of the created software module for future use by other methods.
        Returns the id of the created software module.

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_post_restv1softwaremodules
        """
        name = name or f"software module {time.monotonic()}"
        data = [
            {
                "name": name,
                "version": str(self.version),
                "type": module_type,
            }
        ]

        self.id["softwaremodule"] = self.post("softwaremodules", data)[0]["id"]
        return self.id["softwaremodule"]

    def get_softwaremodule(self, module_id: str = None):
        """
        Returns the sotware module matching `module_id`.
        If `module_id` is not given, returns the software module created by the most recent
        `add_softwaremodule()` call.

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_get_restv1softwaremodulessoftwaremoduleid
        """
        module_id = module_id or self.id["softwaremodule"]

        return self.get(f"softwaremodules/{module_id}")

    def add_targetfilter(self, query: str, name: str = None, auto_assign: bool = False):
        """
        Adds a new target filter with `name`.
        If `name` is not given, a generic name is made up.
        Stores the id of the created target filter for future use by other methods.
        Returns the id of the created target filter

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_post_restv1softwaremodules
        """
        name = name or f"filter {time.monotonic()}"
        data = {"name": name, "query": query, "autoAssignDistributionSet": auto_assign}

        # self.id["targetfilter"] = self.post("targetfilters", data)["id"]
        # return self.id["targetfilter"]
        response = self.post("targetfilters", data)
        self.id["targetfilter"] = response["id"]
        return response

    def get_targetfilter(self, filter_id: str = None):
        """
        Returns the target filter matching `filter_id`.
        If `filter_id` is not given, returns the software module created by the most recent
        `add_targetfilter()` call.

        """
        filter_id = filter_id or self.id["targetfilter"]
        return self.get(f"targetfilters/{filter_id}")

    def update_targetfilter(self, filter_id: str, name: str, query: str):
        """
        Updates an existing target filter with new name and query.
        """
        return self.put(
            f"targetfilters/{filter_id}",
            {"name": name, "query": query},
        ).json()

    def get_all_targetfilters(self):
        """
        Returns all target filters.

        """
        return {"content": self.get_list("targetfilters")}

    def assignDS_to_targetfilter(
        self, filter_id: str, dist_id: str, action_type: str = "forced"
    ):
        """
        Updates an existing target filter to enable automatic assignment.
        """
        json_data = {
            "id": dist_id,
            "type": action_type.lower(),
            "weight": 0,
            "confirmationRequired": False,
        }

        endpoint = f"targetfilters/{filter_id}/autoAssignDS"

        try:
            # Sets the auto assignment of the filter to a single value, so replaying it after a
            # 5xx leaves the filter in the exact same state.
            response = self.post(
                endpoint, json_data=json_data, retry_on_server_error=True
            )

            if response is not None:
                return response
            else:
                print(
                    f"No response was received when configuring auto-assignment for the filter {filter_id}"
                )
        except HawkbitError as e:
            print(
                f"Error configuring auto-assignment for the filter {filter_id}: {str(e)}"
            )

        return None

    def deleteAutoAssignDS(self, filter_id: str):
        try:
            self.delete(f"targetfilters/{filter_id}/autoAssignDS")
        except HawkbitError as e:
            print(f"Error deleting auto assignment for {filter_id}: {e}")

    def delete_softwaremodule(self, module_id: str = None):
        """
        Deletes the software module matching `module_id`.

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_delete_restv1softwaremodulessoftwaremoduleid
        """
        module_id = module_id or self.id["softwaremodule"]
        self.delete(f"softwaremodules/{module_id}")

        if "softwaremodule" in self.id and module_id == self.id["softwaremodule"]:
            del self.id["softwaremodule"]

    def add_or_update_distributionset(
        self,
        name: str,
        description: str = "",
        module_ids: list = [],
        dist_type: str = "os",
    ):
        named_distributions = self.get_distributionsets_by_name(name)
        if named_distributions:
            existing_dist = named_distributions[0]
            print(
                f"Distribution set '{name}' already exists as ID={existing_dist['id']}. Using existing distribution. Updating version!"
            )
            data = {
                "version": self.version,
            }
            response = self.put(f"distributionsets/{existing_dist['id']}", data).json()
            self.id["distributionset"] = response["id"]
            return response["id"]

        assert isinstance(module_ids, list)
        module_ids = module_ids or [self.id["softwaremodule"]]
        data = [
            {
                "name": name,
                "description": description,
                "version": self.version,
                "modules": [{"id": module_id} for module_id in module_ids],
                "type": dist_type,
            }
        ]
        response = self.post("distributionsets", data)
        self.id["distributionset"] = response[0]["id"]
        return self.id["distributionset"]

    def get_distributionset(self, dist_id: str = None):
        """
        Returns the distribution set matching `dist_id`.
        If `dist_id` is not given, returns the distribution set created by the most recent
        `add_distributionset()` call.

        https://eclipse.dev/hawkbit/rest-api/distributionsets-api-guide.html#_get_restv1distributionsetsdistributionsetid
        """
        dist_id = dist_id or self.id["distributionset"]

        return self.get(f"distributionsets/{dist_id}")

    def delete_distributionset(self, dist_id: str = None):
        """
        Deletes the distrubition set matching `dist_id`.
        If `dist_id` is not given, deletes the distribution set created by the most recent
        `add_distributionset()` call.

        https://eclipse.dev/hawkbit/rest-api/distributionsets-api-guide.html#_delete_restv1distributionsetsdistributionsetid
        """
        dist_id = dist_id or self.id["distributionset"]

        self.delete(f"distributionsets/{dist_id}")

        if "distributionset" in self.id and dist_id == self.id["distributionset"]:
            del self.id["distributionset"]

    def add_artifact(self, file_name: str, module_id: str = None):
        """
        Adds a new artifact specified by `file_name` to the software module matching `module_id`.
        If `module_id` is not given, adds the artifact to the software module created by the most
        recent `add_softwaremodule()` call.
        Stores the id of the created artifact for future use by other methods.
        Returns the id of the created artifact.

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_post_restv1softwaremodulessoftwaremoduleidartifacts
        """
        module_id = module_id or self.id["softwaremodule"]

        self.id["artifact"] = self.post(
            f"softwaremodules/{module_id}/artifacts", file_name=file_name
        )["id"]
        return self.id["artifact"]

    def get_artifact(self, artifact_id: str = None, module_id: str = None):
        """
        Returns the artifact matching `artifact_id` from the software module matching `module_id`.
        If `artifact_id` is not given, returns the artifact created by the most recent
        `add_artifact()` call.
        If `module_id` is not given, uses the software module created by the most recent
        `add_softwaremodule()` call.

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_get_restv1softwaremodulessoftwaremoduleidartifactsartifactid
        """
        module_id = module_id or self.id["softwaremodule"]
        artifact_id = artifact_id or self.id["artifact"]

        return self.get(f"softwaremodules/{module_id}/artifacts/{artifact_id}")["id"]

    def delete_artifact(self, artifact_id: str = None, module_id: str = None):
        """
        Deletes the artifact matching `artifact_id` from the software module matching `module_id`.
        If `artifact_id` is not given, deletes the artifact created by the most recent
        `add_artifact()` call.
        If `module_id` is not given, uses the software module created by the most recent
        `add_softwaremodule()` call.

        https://eclipse.dev/hawkbit/rest-api/softwaremodules-api-guide.html#_delete_restv1softwaremodulessoftwaremoduleidartifactsartifactid
        """
        module_id = module_id or self.id["softwaremodule"]
        artifact_id = artifact_id or self.id["artifact"]

        self.delete(f"softwaremodules/{module_id}/artifacts/{artifact_id}")

        if "artifact" in self.id and artifact_id == self.id["artifact"]:
            del self.id["artifact"]

    def assign_target(
        self, dist_id: str = None, target_id: str = None, params: dict = None
    ):
        """
        Assigns the distribution set matching `dist_id` to a target matching `target_id`.
        If `dist_id` is not given, uses the distribution set created by the most recent
        `add_distributionset()` call.
        If `target_id` is not given, uses the target created by the most recent `add_target()`
        call.
        Stores the id of the assignment action for future use by other methods.

        https://eclipse.dev/hawkbit/rest-api/distributionsets-api-guide.html#_post_restv1distributionsetsdistributionsetidassignedtargets
        """
        dist_id = dist_id or self.id["distributionset"]
        target_id = target_id or self.id["target"]
        testdata = [{"id": target_id}]

        if params:
            testdata[0].update(params)

        response = self.post(f"distributionsets/{dist_id}/assignedTargets", testdata)

        # Increment version to be able to flash over an already deployed distribution
        self.version += 0.1

        self.id["action"] = response.get("assignedActions")[-1].get("id")
        return self.id["action"]

    def get_action(self, action_id: str = None, target_id: str = None):
        """
        Returns the action matching `action_id` on the target matching `target_id`.
        If `action_id` is not given, returns the action created by the most recent
        `assign_target()` call.
        If `target_id` is not given, uses the target created by the most recent `add_target()`
        call.

        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_get_restv1targetstargetidactionsactionid
        """
        action_id = action_id or self.id["action"]
        target_id = target_id or self.id["target"]

        return self.get(f"targets/{target_id}/actions/{action_id}")

    def get_action_status(self, action_id: str = None, target_id: str = None):
        """
        Returns the first (max.) 50 action states of the action matching `action_id` of the target
        matching `target_id` sorted by id.
        If `action_id` is not given, uses the action created by the most recent `assign_target()`
        call.
        If `target_id` is not given, uses the target created by the most recent `add_target()`
        call.

        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_get_restv1targetstargetidactionsactionidstatus
        """
        action_id = action_id or self.id["action"]
        target_id = target_id or self.id["target"]

        req = self.get(
            f"targets/{target_id}/actions/{action_id}/status?offset=0&limit=50&sort=id:DESC"
        )
        return req["content"]

    def cancel_action(
        self, action_id: str = None, target_id: str = None, *, force: bool = False
    ):
        """
        Cancels the action matching `action_id` of the target matching `target_id`.
        If `force=True` is given, cancels the action without telling the target.
        If `action_id` is not given, uses the action created by the most recent `assign_target()`
        call.
        If `target_id` is not given, uses the target created by the most recent `add_target()`
        call.

        https://eclipse.dev/hawkbit/rest-api/targets-api-guide.html#_delete_restv1targetstargetidactionsactionid
        """
        action_id = action_id or self.id["action"]
        target_id = target_id or self.id["target"]

        self.delete(f"targets/{target_id}/actions/{action_id}")

        if force:
            self.delete(f"targets/{target_id}/actions/{action_id}?force=true")

    def get_active_actions(self, target_id):
        actions = self.get(f"targets/{target_id}/actions?status=active,pending")
        return [
            action
            for action in actions.get("content", [])
            if action["status"] in ["active", "pending"]
        ]

    def createRollout(
        self,
        name: str,
        dist_id: str,
        target_filter_query: str,
        autostart: bool = True,
    ):

        rollout_data = {
            "name": name,
            "distributionSetId": dist_id,
            "targetFilterQuery": target_filter_query,
            "type": "forced",
            "weight": 0,
            "confirmationRequired": False,
            "amountGroups": 1,
        }
        if autostart:
            rollout_data["startAt"] = str(int(time.time()))

        return self.post("rollouts", rollout_data)

    def getRolloutByName(self, name):
        # Search for a rollout by name
        for rollout in self.get_list("rollouts"):
            if rollout["name"] == name:
                return rollout
        return None

    def deleteRollout(self, rollout_id):
        try:
            self.delete(f"rollouts/{rollout_id}")
            print(f"Rollout {rollout_id} deleted successfully")
        except HawkbitError as e:
            print(f"Error deleting rollout {rollout_id}: {e}")

    def getAllRollouts(self):
        return self.get_list("rollouts")

    def has_waiting_rollout_groups(self, dist_id, leaving_out=()) -> "str | None":
        """
        The name of a rollout of the set `dist_id` that has groups that have not started,
        as after the first group, which pauses until somebody resumes it, or None. Once the
        rollout is ready each of their machines holds a scheduled action for the set.
        hawkBit skips that machine for this very set in the meantime, but when the group
        starts it downloads the set again, unless it was given this set last. The reconciler
        does not wait for the group: it skips only a machine with an action that has
        started.

        Any rollout of the set counts, also one made by hand for a few machines, and one
        that has no groups yet, as it is still being made.

        `leaving_out`: ids of rollouts to disregard, as those about to be deleted.
        """
        for rollout in self.getAllRollouts():
            if (
                rollout.get("distributionSetId") != dist_id
                or rollout.get("status") in ("finished", "deleting", "deleted")
                or rollout.get("id") in leaving_out
            ):
                continue
            groups = self.get_list(f"rollouts/{rollout['id']}/deploygroups")
            if not groups or any(
                group.get("status") in ("creating", "ready", "scheduled")
                for group in groups
            ):
                return rollout.get("name") or str(rollout["id"])
        return None

    def get_rollout_thresholds(self, rollout_id):
        """
        Returns the thresholds the Rollout Manager currently resolves for `rollout_id`.

        The response carries a `source` of "override", "default" or "none", reflecting
        the resolution order the Rollout Manager applies.
        """
        url = self.rollout_manager_url.format(
            endpoint=f"rollouts/{rollout_id}/thresholds"
        )
        return self.get(url)

    def put_rollout_thresholds(self, rollout_id, thresholds):
        """
        Replaces the rollout specific threshold override for `rollout_id`.

        A whole-list replace, so replaying it after a 5xx converges on the same state
        and the inherited retry policy of `put()` applies safely.
        """
        url = self.rollout_manager_url.format(
            endpoint=f"rollouts/{rollout_id}/thresholds"
        )
        return self.put(url, thresholds).json()

    def get_targets_by_filter(self, filter_query, offset=None, limit=None):
        query_params = [f"q={quote(filter_query, safe='')}"]
        if offset is not None:
            query_params.append(f"offset={offset}")
        if limit is not None:
            query_params.append(f"limit={limit}")
        return self.get(f"targets?{'&'.join(query_params)}")

    def get_all_targets_by_filter(self, filter_query, page_size=500):
        targets = []
        offset = 0

        while True:
            response = self.get_targets_by_filter(
                filter_query, offset=offset, limit=page_size
            )
            page_targets = response.get("content", [])
            targets.extend(page_targets)

            total = response.get("total")
            if total is not None and len(targets) >= total:
                break
            if len(page_targets) < page_size:
                break

            offset += page_size

        return targets

    @staticmethod
    def _target_controller_id(target):
        return target.get("controllerId") or target.get("id")

    @staticmethod
    def _normalize_controller_ids(controller_ids):
        normalized_ids = []
        seen_ids = set()

        for controller_id in controller_ids:
            controller_id = str(controller_id).strip()
            if not controller_id or controller_id in seen_ids:
                continue
            normalized_ids.append(controller_id)
            seen_ids.add(controller_id)

        return normalized_ids

    @staticmethod
    def _controller_id_query(controller_ids):
        normalized_ids = HawkbitMgmtClient._normalize_controller_ids(controller_ids)
        for controller_id in normalized_ids:
            if any(char in controller_id for char in [",", "(", ")", ";"]):
                raise HawkbitError(
                    f"Cannot build rollout group query for unsafe target id: {controller_id}"
                )

        if not normalized_ids:
            return None

        return f"CONTROLLERID=in=({','.join(normalized_ids)})"

    @staticmethod
    def _rollout_group(order, target_filter_query, target_percentage=100.0):
        group_name = str(order)
        group = {
            "name": group_name,
            "description": group_name,
            "targetFilterQuery": target_filter_query,
            "targetPercentage": target_percentage,
        }
        group.update(ROLLOUT_GROUP_CONDITIONS)
        return group

    def generate_rollout_groups(
        self, channel, target_filter_query, manual_target_ids=None
    ):
        channel = (channel or "").lower()
        manual_target_ids = self._normalize_controller_ids(manual_target_ids or [])
        manual_target_set = set(manual_target_ids)

        matching_targets = self.get_all_targets_by_filter(target_filter_query)
        matching_target_ids = [
            self._target_controller_id(target) for target in matching_targets
        ]
        matching_target_ids = self._normalize_controller_ids(
            target_id for target_id in matching_target_ids if target_id is not None
        )

        remaining_target_ids = [
            target_id
            for target_id in matching_target_ids
            if target_id not in manual_target_set
        ]

        groups = []
        if not matching_target_ids:
            return groups

        # The first group always lists every internal testing target, even the ones
        # not on this channel. hawkBit ANDs a group's filter with the rollout's, so it
        # may come out empty, and that is on purpose: the rollout starts on our own
        # machines (or on nobody) and pauses there until someone resumes it after
        # testing by hand, instead of going straight to customers.
        manual_group_query = self._controller_id_query(manual_target_ids)
        if manual_group_query is not None:
            groups.append(self._rollout_group(len(groups) + 1, manual_group_query))

        # hawkBit (>= 0.5) reads targetPercentage as a share of every target matching the
        # group's filter, and subtracts what earlier groups with the same filter already
        # took. So each group asks for its size out of the total, and the last group asks
        # for 100%, which hawkBit turns into "everything that is left".
        remaining_target_count = len(remaining_target_ids)
        group_sizes = self._rollout_group_sizes(channel, remaining_target_count)
        for index, group_size in enumerate(group_sizes):
            if index == len(group_sizes) - 1:
                target_percentage = 100.0
            else:
                target_percentage = group_size * 100 / remaining_target_count
            groups.append(
                self._rollout_group(
                    len(groups) + 1, target_filter_query, target_percentage
                )
            )

        return groups

    @staticmethod
    def _rollout_group_sizes(channel, target_count):
        if target_count <= 0:
            return []

        # Grow groups that would fall under hawkBit's minimum percentage, and fold a
        # too-small remainder into the previous group, so every group stays expressible.
        min_group_size = math.ceil(target_count * MIN_ROLLOUT_GROUP_PERCENTAGE / 100)

        sizes = []
        remaining = target_count
        while remaining > 0:
            if channel == "nightly":
                group_size = NIGHTLY_ROLLOUT_GROUP_SIZE
            else:
                group_size = ROLLOUT_GROUP_SIZES[
                    min(len(sizes), len(ROLLOUT_GROUP_SIZES) - 1)
                ]
            group_size = min(max(group_size, min_group_size), remaining)
            sizes.append(group_size)
            remaining -= group_size

        if len(sizes) > 1 and sizes[-1] < min_group_size:
            remainder = sizes.pop()
            sizes[-1] += remainder

        return sizes

    def update_target(self, target_id: str, target_name: str, controller_id: str):
        self.put(
            f"targets/{target_id}",
            {
                "name": target_name,
                "controllerId": controller_id,
                "requestAttributes": True,
            },
        )

    def deleteAllActionsForChannel(
        self, target_filter_query, channel=None, dry_run=False
    ):
        channel = channel or args.channel
        targets = self.get_all_targets_by_filter(target_filter_query)
        print(f"Targets on channel {target_filter_query}: {len(targets)}")
        for target in targets:
            print(f"{target.get('controllerId')} - {target.get('updateStatus')}")

        if not isinstance(targets, list):
            print(f"Unexpected targets type: {type(targets)}")
            targets = []

        for target in targets:
            if isinstance(target, dict):
                target_id = target.get("controllerId") or target.get("id")
                target_name = target.get("name", "Unknown")
            else:
                print(f"Unexpected target type: {type(target)}")
                continue

            if target_id:
                print(f"Processing target: {target_name} (ID: {target_id})")

                # Retrieve the target's attributes to verify their channel
                target_attributes = self.get_attributes(target_id)
                target_channel = target_attributes.get("update_channel")

                # Only cancel actions if the target belongs to the correct channel
                if target_channel == channel:
                    active_actions = self.get_active_actions(target_id)
                    for action in active_actions:
                        try:
                            if dry_run:
                                print(
                                    f"[DRY RUN] Would cancel active action {action['id']} for target {target_name} (channel: {target_channel})"
                                )
                            else:
                                print(
                                    f"Cancelling active action {action['id']} for target {target_name} (channel: {target_channel})"
                                )
                                self.cancel_action(
                                    action["id"], target_id, force=True
                                )
                        except HawkbitError as e:
                            print(f"Error cancelling action {action['id']}: {str(e)}")
                else:
                    print(
                        f"Skipping action cancellation for target {target_name} as it belongs to different channel: {target_channel}"
                    )
            else:
                print(f"Could not determine target ID for: {target}")

        if not targets:
            print(f"No targets found matching the filter: {target_filter_query}")

    def createOrUpdateRollout(
        self,
        name,
        dist_id,
        target_filter_query,
        autostart=True,
        groups=None,
        dry_run=False,
    ):

        has_static_groups = bool(groups)
        existing_rollouts = self.getAllRollouts()
        existing_rollout_id = None
        for rollout in existing_rollouts:
            if (
                rollout.get("targetFilterQuery") == target_filter_query
                and rollout.get("name") != name
            ):
                if dry_run:
                    print(
                        f"[DRY RUN] Would delete existing rollout with identical query but different name: {rollout['name']} (id={rollout['id']})"
                    )
                else:
                    print(
                        f"Deleting existing rollout with identical query but different name: {rollout['name']}"
                    )
                    self.deleteRollout(rollout["id"])
            if rollout.get("name") == name:
                if has_static_groups:
                    print(
                        f"Rollout with name '{name}' already exists. It will be recreated with static groups."
                    )
                else:
                    print(
                        f"Rollout with name '{name}' already exists. Using existing rollout."
                    )
                existing_rollout_id = rollout["id"]

        rollout_data = {
            "name": name,
            "distributionSetId": dist_id,
            "targetFilterQuery": target_filter_query,
            "type": "forced",
            "weight": 0,
            "confirmationRequired": False,
        }
        if has_static_groups:
            if not isinstance(groups, list) or not all(
                isinstance(group, dict) for group in groups
            ):
                raise HawkbitError("groups must be a list of hawkBit group dictionaries")
            rollout_data["groups"] = groups
        else:
            rollout_data["amountGroups"] = 1
            rollout_data["dynamic"] = True

        if autostart:
            rollout_data["startAt"] = str(int(time.time()))

        if dry_run:
            if existing_rollout_id is not None:
                if has_static_groups:
                    print(
                        f"[DRY RUN] Would delete existing rollout before recreating with static groups: {existing_rollout_id} - {name}"
                    )
                    action = "delete-and-create"
                else:
                    print(
                        f"[DRY RUN] Would update existing rollout: {existing_rollout_id} - {name}"
                    )
                    action = "update"
            else:
                print(f"[DRY RUN] Would create new rollout: {name}")
                action = "create"

            print("[DRY RUN] Rollout payload:")
            print(json.dumps(rollout_data, indent=2))
            return {"dryRun": True, "action": action, "payload": rollout_data}

        try:
            if existing_rollout_id is not None:
                if has_static_groups:
                    print(
                        f"Deleting existing rollout before recreating with static groups: {existing_rollout_id} - {name}"
                    )
                    self.deleteRollout(existing_rollout_id)
                else:
                    print(f"Updating existing rollout: {existing_rollout_id} - {name}")
                    return self.put(
                        f"rollouts/{existing_rollout_id}", rollout_data
                    ).json()
            print(f"Creating new rollout: {name}")
            return self.post("rollouts", rollout_data)
        except HawkbitError as e:
            print(f"Error creating rollout: {str(e)}")
            return None

    def get_distributionsets_by_name(self, name: str):
        named_distributions = [
            dist
            for dist in self.get_list("distributionsets")
            if dist.get("name", "Unknown") == name
        ]
        if len(named_distributions) == 0:
            return None
        return named_distributions

    def get_softwaremodule_by_name(self, name, module_type="os", version: str = None):
        # Search for a software module by name and version
        mods = []
        for module in self.get_list("softwaremodules"):
            if module["name"] == name:
                mods.append(module)
        if version is not None:
            mods = [module for module in mods if module["version"] == version]
        if (len(mods)) >= 1:
            print(f"Warning: Found multiple distributions with the name '{name}'")
            return mods[0]
        return None

    def add_or_update_softwaremodule(self, name, module_type="os"):
        existing_module = self.get_softwaremodule_by_name(name, module_type)

        if existing_module:
            print(f"Software module '{name}' already exists. Using existing module.")
            self.id["softwaremodule"] = existing_module["id"]
            return existing_module["id"]

        data = [
            {
                "name": name,
                "version": str(self.version),
                "type": module_type,
            }
        ]

        response = self.post("softwaremodules", data)
        self.id["softwaremodule"] = response[0]["id"]
        return self.id["softwaremodule"]

    def get_all_artifacts(self, module_id):
        artifacts = self.get(f"softwaremodules/{module_id}/artifacts")
        # print("Artifact structure:")
        # print(json.dumps(artifacts, indent=2))
        return artifacts

    def add_or_update_artifact(self, file_name: str, module_id: str = None):
        module_id = module_id or self.id["softwaremodule"]

        existing_artifacts = self.get_all_artifacts(module_id)

        for artifact in existing_artifacts:
            artifact_id = artifact.get("id")
            artifact_name = artifact.get("filename", "Unknown filename")
            if artifact_id:
                print(f"Deleting existing artifact: {artifact_name}")
                self.delete_artifact(artifact_id, module_id)
            else:
                print(f"Warning: Found artifact without ID: {artifact_name}")

        print(f"Uploading new artifact: {file_name}")
        response = self.post(
            f"softwaremodules/{module_id}/artifacts", file_name=file_name
        )
        self.id["artifact"] = response["id"]
        return self.id["artifact"]

    def push_new_os_softwaremodule(
        self,
        name,
    ):
        print(f"Creating new OS software module: {name}")
        # validate that both name and version does not exist
        existing_module = self.get_softwaremodule_by_name(name, version=self.version)
        if existing_module:
            print(
                f"module {name} with version {self.version} already exists, using that"
            )
            return existing_module["id"]

        data = [{"name": name, "version": str(self.version), "type": "os"}]

        response = self.post("softwaremodules", data)
        self.id["newSoftwaremodule"] = response[0]["id"]
        return self.id["newSoftwaremodule"]

    def push_new_distribution_set_with_os(
        self,
        distribution_name: str,
        softwaremodule_name: str,
        description: str = "",
        module_ids: list = [],
        dist_type: str = "os",
        os_bundle_name: str = None,
        required_migration_step: bool = False,
    ):
        # This exact version may already be in hawkBit, e.g. published earlier with
        # --distribution-only. Use it as it is: uploading it again would replace its
        # artifact and then fail to create a distribution set that already exists.
        existing_dist = next(
            (
                dist
                for dist in self.get_distributionsets_by_name(distribution_name) or []
                if str(dist.get("version")) == str(self.version)
            ),
            None,
        )
        if existing_dist and os_bundle_name is not None:
            module = next(
                (
                    mod
                    for mod in existing_dist.get("modules", [])
                    if mod.get("name") == softwaremodule_name
                ),
                None,
            )
            artifacts = (
                self.get(f"softwaremodules/{module['id']}/artifacts")
                if module and not module.get("deleted")
                else []
            )
            if not artifacts:
                print(
                    f"Distribution set '{distribution_name}' version {self.version} "
                    f"(id={existing_dist['id']}) already exists but its software module "
                    "has no artifact. Delete that distribution set in hawkBit and run "
                    "this again."
                )
                return None, None, None
            print(
                f"Distribution set '{distribution_name}' version {self.version} already "
                f"exists as id={existing_dist['id']} with its artifact. Using it as it is."
            )
            if required_migration_step and not existing_dist.get("requiredMigrationStep"):
                print(
                    "It was published without the required migration step flag, so a newer "
                    "assignment cancels it on a machine that has not installed it yet."
                )
            self.id["newDistributionset"] = existing_dist["id"]
            self.id["newSoftwaremodule"] = module["id"]
            self.id["artifact"] = artifacts[0]["id"]
            return existing_dist["id"], module["id"], str(artifacts[0]["id"])

        # Create the corresponding software "OS" Module
        new_module_id = self.push_new_os_softwaremodule(softwaremodule_name)
        module_created_here = self.id.get("newSoftwaremodule") == new_module_id

        # define the corresponding data for the distribution set
        modules_list = [new_module_id]
        if isinstance(module_ids, list):
            modules_list.extend(module_ids)

        data = [
            {
                "name": distribution_name,
                "description": description,
                "version": str(self.version),
                "modules": [{"id": module_id} for module_id in modules_list],
                "type": dist_type,
                "requiredMigrationStep": required_migration_step,
            }
        ]

        if os_bundle_name is None:
            print("No bundle file provided to upload")
            return self.id["newDistributionset"], self.id["newSoftwaremodule"], None

        # Upload the artifact to the os software module
        print(f"Uploading artifact {os.path.basename(os_bundle_name)}")
        try:
            new_artifact_id = self.add_or_update_artifact(
                os_bundle_name, str(new_module_id)
            )
            response = self.post("distributionsets", data)
            self.id["newDistributionset"] = response[0]["id"]
            return (
                self.id["newDistributionset"],
                new_module_id,
                str(new_artifact_id),
            )
        except Exception as e:
            print(
                f"Error publishing {os.path.basename(os_bundle_name)} for module {softwaremodule_name}: {e}"
            )
            # Only clean up a module this call created. One that was already there may
            # belong to a distribution set, and deleting it would break that set.
            if module_created_here:
                print(f"Deleting software module {new_module_id}")
                self.delete_softwaremodule(new_module_id)
            return None, None, None

    def purge_distributionsets(self, distributionset_ids: list):
        # validate the distribution_id
        for dist_id in distributionset_ids:
            distributionset_response = self.get_distributionset(dist_id)
            isError = distributionset_response.get("errorCode", None)

            if isError:
                error = distributionset_response.get("message", isError)
                print(f"Error getting distributionset with id {dist_id}: {error}")
                continue

            # delete the artifacts of all of its modules
            assert (
                distributionset_response.get("modules") is not None
            ), 'attribute "modules" not found in distributionset GET response'

            try:
                modules = distributionset_response.get("modules", [])
                # These sets use the same module. While one is left, hawkBit either
                # refuses to delete the module or deletes the bundle that set still needs.
                for catch_up in self.get_catch_up_sets(distributionset_response):
                    self.delete_distributionset(catch_up["id"])
                    print(
                        f"Deleted distribution set: {catch_up['name']}:{catch_up['version']}"
                    )
                self.delete_distributionset(dist_id)
                print(
                    f"Deleted distribution set: {distributionset_response['name']}:{distributionset_response['version']}"
                )
                for module in modules:
                    print(
                        f"Deleting existing software module {module['name']} version {module['version']}"
                    )
                    self.delete_softwaremodule(module["id"])
            except HawkbitError as e:
                print(
                    f"Error deleting distribution set '{distributionset_response['name']}:{distributionset_response['version']}', delete manually"
                )
                print(f"Cause: {e}")
        return True

    def get_catch_up_sets(self, platform_dist: dict) -> list:
        """The catch-up sets of the full image `platform_dist`."""
        name = catch_up_distribution_name(platform_dist["name"])
        return [
            dist
            for dist in self.get_distributionsets_by_name(name) or []
            if module_ids(dist) == module_ids(platform_dist)
        ]

    def get_image_set(self, dist_id) -> dict:
        """The set of the full image that `dist_id` hands out, itself or a catch-up set."""
        dist = self.get_distributionset(dist_id)
        if not dist["name"].endswith(CATCH_UP):
            return dist
        images = self.get_distributionsets_by_name(dist["name"][: -len(CATCH_UP)]) or []
        return next(
            (image for image in images if module_ids(image) == module_ids(dist)), dist
        )

    def ensure_catch_up_set(self, platform_id, release: str):
        """
        Returns the id of the catch-up set of the full image `platform_id` for the app
        release `release`. It uses the module of the image, so nothing is uploaded.
        """
        platform_dist = self.get_distributionset(platform_id)
        name = catch_up_distribution_name(platform_dist["name"])
        for dist in self.get_catch_up_sets(platform_dist):
            if dist["version"] == release:
                if dist.get("valid") is False:
                    raise HawkbitError(f"{name}:{release} is invalidated")
                return dist["id"]
        try:
            response = self.post(
                "distributionsets",
                [
                    {
                        "name": name,
                        "description": (
                            f"Full image {platform_dist['version']}, for machines that do "
                            f"not get it from its rollout while app release {release} is out"
                        ),
                        "version": release,
                        "modules": [
                            {"id": module["id"]} for module in platform_dist["modules"]
                        ],
                        "type": platform_dist["type"],
                        "requiredMigrationStep": True,
                    }
                ],
            )
        except HawkbitError as error:
            if "HTTP error 409" not in str(error):
                raise
            if any(
                dist["version"] == release
                for dist in self.get_distributionsets_by_name(name) or []
            ):
                why = "exists with the bundle of an earlier upload of the image"
            else:
                why = (
                    "was deleted after it was handed out, and hawkBit keeps the name of "
                    "such a set"
                )
            raise HawkbitError(f"{name}:{release} {why}") from None
        return response[0]["id"]

    def sort_distributions_by_creation_time(self, dist_name: str):
        distributions = self.get_distributionsets_by_name(dist_name)
        if distributions is None:
            return None

        def creation_time(distribution):
            value = distribution.get(
                "createdAt", distribution.get("lastModifiedAt", 0)
            )
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        return sorted(
            distributions,
            key=creation_time,
            reverse=True,
        )


def ensure_filter(
    client,
    query: str,
    name: str,
    dist_id: str = "",
    action_type: str = "forced",
    dry_run: bool = False,
):
    # Creating a target filter
    filters = client.get_all_targetfilters().get("content") or []

    requested_filter = [f for f in filters if f["query"] == query]
    update_filters = [f for f in filters if f["name"] == name]
    if dry_run:
        if len(update_filters) > 0 and len(requested_filter) == 0:
            filter_to_update = update_filters[0]
            filter_id = filter_to_update["id"]
            print(
                f"[DRY RUN] Would update target filter '{name}' (id={filter_id})"
            )
            print(f"[DRY RUN]   Old query: {filter_to_update.get('query')}")
            print(f"[DRY RUN]   New query: {query}")
            filter = {**filter_to_update, "query": query}
        elif len(requested_filter) > 0:
            filter = requested_filter[0]
            print(
                f"[DRY RUN] Target filter already exists: {name} (id={filter['id']})"
            )
            if filter.get("name") != name:
                print(
                    f"[DRY RUN]   Existing filter name differs: {filter.get('name')}"
                )
        else:
            filter = {"id": "<dry-run-target-filter-id>", "name": name, "query": query}
            print(f"[DRY RUN] Would create target filter: {name}")
            print(f"[DRY RUN]   Query: {query}")

        if dist_id != "":
            print(
                f"[DRY RUN] Would enable auto-assignment on filter '{name}' to distribution {dist_id} with action type {action_type.lower()}"
            )
        else:
            print(f"[DRY RUN] Would remove auto-assignment from filter '{name}'")
        return filter

    if len(update_filters) > 0 and len(requested_filter) == 0:
        print(f"Filter name '{name}' already exists, updating the query")
        filter_to_update = update_filters[0]
        filter_id = filter_to_update["id"]
        if filter_to_update.get("autoAssignDistributionSet"):
            # Otherwise the previous release would go to the machines of the new query
            # until the new one is set below.
            client.deleteAutoAssignDS(filter_id)
        filter = client.update_targetfilter(filter_id, name, query)
    elif len(requested_filter) > 0:
        print(f"Target filter already exists: {name}")
        filter = requested_filter[0]
    else:
        print(f"Creating target filter: {name}")
        filter = client.add_targetfilter(query, name)
        print(f"Created new target filter: {name}")

    filter_id = filter["id"]
    if dist_id != "":
        print(
            f"Distribution ID provided, setting up auto-assignment for distribution {dist_id}"
        )
        result = client.assignDS_to_targetfilter(filter_id, dist_id, action_type)
        if not result:
            print(f"Error updating auto-assignment for the filter: {name}")
    else:
        print("Deleting potential auto-assignment before updating")
        client.deleteAutoAssignDS(filter_id)

    filters = client.get_all_targetfilters().get("content") or []

    requested_filter = [f for f in filters if f["query"] == query]
    return requested_filter[0]


def find_filter(client, name: str):
    filters = client.get_all_targetfilters().get("content") or []
    return next((entry for entry in filters if entry["name"] == name), None)


def withdraw_releases(
    client, channel: str, bootmode: str, platform: str, dry_run: bool = False
):
    """
    Takes the channel's releases off its filters before the rollout of the full image
    `platform` replaces the one before. Returns the version of the app release that stays,
    the one for `platform`, if there is one: the image is only being uploaded again.

    Goes before the rollout is replaced and the channel's open actions are cancelled:
    - the went-back filter would take machines on the new image back to the earlier one
      once they have an app release, and the reconciler would give a machine the old
      release back as soon as its action is gone;
    - the platform filters may hand out a catch-up set, and hawkBit gives that to a machine
      whose rollout action for the image was just cancelled, or that waits in a group of
      the new rollout, as it is another set.
    hand_out_full_image() sets the image filters again afterwards.
    """
    app_filter = find_filter(client, app_filter_name(channel, bootmode))
    app_id = (app_filter or {}).get("autoAssignDistributionSet")
    kept = None
    if app_filter and app_filter["query"] == app_filter_query(channel, bootmode, platform):
        if app_id:
            kept = client.get_distributionset(app_id)["version"]
            print(f"Keeping app release {kept} of '{app_filter['name']}', it is for {platform}")
        else:
            print(
                f"'{app_filter['name']}' hands out no app release for {platform}. Publish "
                "one again to deliver it"
            )
    names = (
        went_back_filter_name(channel, bootmode),
        platform_filter_name(channel, bootmode),
        unreported_filter_name(channel, bootmode),
    )
    withdrawn = False
    for entry in [find_filter(client, name) for name in names] + [None if kept else app_filter]:
        if not entry or not entry.get("autoAssignDistributionSet"):
            continue
        name = entry["name"]
        if dry_run:
            print(f"[DRY RUN] Would remove auto-assignment from filter '{name}'")
            continue
        why = "it is for an earlier image" if entry is app_filter else "while the rollout is replaced"
        print(f"Removing auto-assignment from filter '{name}', {why}")
        client.deleteAutoAssignDS(entry["id"])
        if client.get_targetfilter(entry["id"]).get("autoAssignDistributionSet"):
            raise HawkbitError(f"Filter '{name}' still hands out a release")
        withdrawn = withdrawn or entry is not app_filter
    if withdrawn:
        print(
            "The channel's image filters hand out nothing until they are set again below. "
            "If this stops before, run it again"
        )
    return kept


def hand_out_full_image(
    client,
    channel: str,
    bootmode: str,
    distribution: str,
    platform: str,
    platform_id,
    release: str = None,
    rollout_waits=None,
    dry_run: bool = False,
):
    """
    Sets the filters that give the full image `platform` to the machines of the channel
    that do not get it from its rollout: those new to the channel, in two filters (see
    unreported_filter_query()), and, while app release `release` is out, those that went
    back from the image. All of them hand out the release's catch-up set.

    Not the two for new machines while groups of the image's rollout have not started
    (`rollout_waits`: true or the name of a rollout that waits; asked of hawkBit if None,
    and taken as so if hawkBit cannot tell). Some of their machines are new to the channel
    too, and hawkBit would give them the catch-up set, as it is another set, and then start
    their rollout action anyway. The image itself it holds back from them. So those two
    hand out the image until an app release after the groups started, and also without a
    usable catch-up set. The went-back filter then leaves out the machines they may have
    given it to (see went_back_filter_query()), and keeps doing so for the rest of that app
    release: it is published again, or the image uploaded again, before those machines
    restart, maybe.

    Returns (filter, set id) for each filter: what it should hand out, None for nothing.
    """
    catch_up_id = None
    if release:
        name = catch_up_distribution_name(distribution)
        if dry_run:
            print(
                f"[DRY RUN] Would create distribution set '{name}' version '{release}' "
                f"with the bundle of {platform}, unless it exists"
            )
            catch_up_id = "<dry-run-catch-up-set-id>"
        else:
            try:
                catch_up_id = client.ensure_catch_up_set(platform_id, release)
            except HawkbitError as error:
                print(
                    f"Warning: there is no usable catch-up set for app release {release}: "
                    f"{error}. Machines that went back from {platform} do not get it again "
                    "with this app release"
                )

    if catch_up_id and rollout_waits is None:
        try:
            rollout_waits = client.has_waiting_rollout_groups(platform_id)
        except HawkbitError as error:
            # Withdrawn before a new rollout, the filters must be set again all the same.
            print(
                f"Warning: cannot tell whether groups of the rollout of {platform} have "
                f"started: {error}. Handing out the image as if they had not"
            )
            rollout_waits = True
    if catch_up_id and rollout_waits:
        which = f"rollout '{rollout_waits}'" if isinstance(rollout_waits, str) else "the rollout"
        print(
            f"\nGroups of {which} of {platform} have not started, so machines new to the "
            "channel get the image itself until an app release after they started"
        )
    forms_wait = bool(catch_up_id and rollout_waits)
    if catch_up_id and not forms_wait:
        went_back = find_filter(client, went_back_filter_name(channel, bootmode))
        forms_wait = bool(went_back) and went_back["query"] == went_back_filter_query(
            channel, bootmode, distribution, platform, release, rollout_waits=True
        )
        if forms_wait:
            print(
                f"\nMachines given {platform} itself while groups waited may not have "
                f"restarted yet, so they stay out of the went-back filter until the next app "
                "release"
            )
    waiting_release = release if forms_wait else None
    handed_out = platform_id if rollout_waits else catch_up_id or platform_id
    wanted = []
    for title, query, name in (
        (
            "machines on another system",
            platform_filter_query(channel, bootmode, distribution, platform, waiting_release),
            platform_filter_name(channel, bootmode),
        ),
        (
            "machines that do not report their system",
            unreported_filter_query(
                channel, bootmode, distribution, platform, waiting_release
            ),
            unreported_filter_name(channel, bootmode),
        ),
    ):
        print(f"\nSetting up distribution auto-assignment for {title}")
        entry = ensure_filter(client, query, name, dist_id=handed_out, dry_run=dry_run)
        wanted.append((entry, handed_out))
    if release:
        print(
            "\nSetting up distribution auto-assignment for machines that went back from "
            f"{platform}"
        )
        went_back_filter = ensure_filter(
            client,
            went_back_filter_query(
                channel, bootmode, distribution, platform, release, forms_wait
            ),
            went_back_filter_name(channel, bootmode),
            dist_id=catch_up_id or "",
            dry_run=dry_run,
        )
        wanted.append((went_back_filter, catch_up_id))
    return wanted


def assignments_in_place(client, wanted) -> bool:
    """Whether each (filter, set id) of `wanted` holds. ensure_filter() only prints when an
    assignment fails."""
    return all(
        client.get_targetfilter(entry["id"]).get("autoAssignDistributionSet") == set_id
        for entry, set_id in wanted
    )


FILTERS_NOT_IN_PLACE = "finished with errors: the target filters do not assign these releases"


def publish_app_release(
    client,
    bundle: str,
    distribution_name: str,
    software_module_name: str,
    version: str,
    channel: str,
    bootmode: str,
    platform: str,
    distribution_only: bool = False,
    dry_run: bool = False,
) -> bool:
    """
    Publishes an app release: one distribution set with one module and one artifact,
    handed out by a target filter to the machines that run its platform. Machines that went
    back from that platform get the image again with it, as a catch-up set.

    Other than a full image it has no rollout, cancels no open action (it would cancel the
    full image a machine is still waiting for) and purges no earlier release. With
    `distribution_only` no machine gets it until this is run again without.

    Returns whether everything that was asked for is in place.
    """
    prefix = "[DRY RUN] " if dry_run else ""
    if distribution_name != app_distribution_name(channel):
        # The platform filter knows the machines with an app release by this name.
        print(
            f"The distribution set of an app release must be named "
            f"'{app_distribution_name(channel)}', not '{distribution_name}'"
        )
        return False

    # What the channel gives out is the image its filter assigns, as its own set or as the
    # catch-up set of an earlier app release. An app release for any other image would
    # reach nobody, or only machines that are about to leave that image.
    platform_filter = find_filter(client, platform_filter_name(channel, bootmode))
    given_id = (platform_filter or {}).get("autoAssignDistributionSet")
    if not given_id:
        print(
            f"Channel '{channel}' hands out no full image, so there is no system this app "
            "release could be for"
        )
        return False
    platform_dist = client.get_image_set(given_id)
    if platform_dist["version"] != platform:
        print(
            f"App release {version} is for {platform}, but channel '{channel}' hands out "
            f"{platform_dist['version']}. Build it again for that one"
        )
        return False

    if dry_run:
        print_dry_run_distribution_plan(
            distribution_name, software_module_name, version, bundle
        )
        dist_id = "<dry-run-distribution-set-id>"
    else:
        print(f"Pushing app release {version} for {platform}")
        dist_id, _, _ = client.push_new_distribution_set_with_os(
            distribution_name,
            software_module_name,
            description=f"App release for {platform}",
            os_bundle_name=bundle,
        )
        if dist_id is None:
            print(f"failed to push app release '{distribution_name}' {version}")
            return False

    if distribution_only:
        print(
            f"\n{prefix}App release {version} is held: no filter hands it out. Assign "
            f"'{distribution_name}' version '{version}' to a machine on {platform} by hand "
            "to test it, then run this again without --distribution-only."
        )
        return True

    # Before the app filter: a went-back filter left over from an earlier platform would
    # take machines back to that one as soon as they have this app release.
    wanted = hand_out_full_image(
        client,
        channel,
        bootmode,
        platform_dist["name"],
        platform,
        platform_dist["id"],
        release=version,
        dry_run=dry_run,
    )

    print(f"\nSetting up distribution auto-assignment for machines on {platform}")
    app_query = app_filter_query(channel, bootmode, platform)
    app_filter = ensure_filter(
        client,
        app_query,
        app_filter_name(channel, bootmode),
        dist_id=dist_id,
        dry_run=dry_run,
    )
    if dry_run:
        # The went-back filter is last, and hands out nothing without a catch-up set.
        went_back_filter, catch_up_id = wanted[-1]
        went_back = (
            f"Machines that went back and would get {platform} again",
            went_back_filter["query"],
        )
        for title, query in [("Machines that match it now", app_query)] + (
            [went_back] if catch_up_id else []
        ):
            targets = client.get_all_targets_by_filter(query)
            print(f"[DRY RUN] {title}: {len(targets)}")
            for target in targets:
                print(f"[DRY RUN]   - {target_display_name(target)}")
        return True

    # The filters are all that delivers the release. Without a catch-up set it still goes
    # out, and has to be recorded: only machines that went back miss it.
    in_place = assignments_in_place(client, wanted + [(app_filter, dist_id)])
    if not in_place:
        print(f"\n{FILTERS_NOT_IN_PLACE}")
    return in_place


def get_max_number_of_historic_distributions(distribution_name: str) -> int:
    production_image_names = ["nightly EMMC", "beta EMMC", "stable EMMC"]
    return (
        MAX_PRODUCTION_IMAGES_ON_SERVER
        if distribution_name in production_image_names
        else MAX_TESTING_IMAGES_ON_SERVER
    )


def target_display_name(target):
    controller_id = target.get("controllerId") or target.get("id") or "Unknown ID"
    name = target.get("name")
    if name and name != controller_id:
        return f"{name} ({controller_id})"
    return controller_id


def print_dry_run_rollout_group_summary(client, groups, rollout_filter_query=None):
    print("\n[DRY RUN] Rollout groups:")

    # hawkBit ANDs each group's filter with the rollout's, so a group only gets
    # targets that also match the rollout.
    rollout_target_ids = None
    if rollout_filter_query is not None:
        rollout_target_ids = {
            client._target_controller_id(target)
            for target in client.get_all_targets_by_filter(rollout_filter_query)
        }

    selected_target_ids = set()
    # Percent not yet handed out per group filter, mirroring hawkBit's
    # RolloutHelper.toPercentFromTheRest.
    percent_left_by_filter = {}
    for group in groups:
        group_filter = group["targetFilterQuery"]
        group_targets = client.get_all_targets_by_filter(group_filter)
        eligible_targets = []
        for target in group_targets:
            target_id = client._target_controller_id(target)
            if rollout_target_ids is not None and target_id not in rollout_target_ids:
                continue
            if target_id and target_id not in selected_target_ids:
                eligible_targets.append(target)

        target_percentage = group.get("targetPercentage", 100.0)
        percent_left = percent_left_by_filter.get(group_filter, 100.0)
        if percent_left <= 1:
            percent_of_eligible = 100.0
        else:
            percent_of_eligible = min(100.0, target_percentage * 100 / percent_left)
        percent_left_by_filter[group_filter] = percent_left - target_percentage

        # Java's Math.round rounds halves up.
        expected_count = math.floor(len(eligible_targets) * percent_of_eligible / 100 + 0.5)
        expected_count = min(expected_count, len(eligible_targets))
        expected_targets = eligible_targets[:expected_count]

        for target in expected_targets:
            target_id = client._target_controller_id(target)
            if target_id:
                selected_target_ids.add(target_id)

        print(
            f"[DRY RUN]   Group {group['name']}: {group['description']} - targetPercentage={target_percentage:.4f}%"
        )
        print(
            f"[DRY RUN]     Filter: {group['targetFilterQuery']}"
        )
        print(
            f"[DRY RUN]     Expected size: {expected_count} of {len(eligible_targets)} currently eligible targets"
        )
        print("[DRY RUN]     Expected targets:")
        if expected_targets:
            for target in expected_targets:
                print(f"[DRY RUN]       - {target_display_name(target)}")
        else:
            print("[DRY RUN]       - none")


def print_dry_run_distribution_plan(
    distribution_name,
    software_module_name,
    version,
    bundle,
    required_migration_step=False,
):
    print("\n[DRY RUN] Distribution upload plan:")
    print(
        f"[DRY RUN]   Would create or reuse OS software module '{software_module_name}' version '{version}'"
    )
    print(f"[DRY RUN]   Would upload artifact: {os.path.basename(bundle)}")
    print(
        f"[DRY RUN]   Would create distribution set '{distribution_name}' version '{version}'"
        + (", flagged as a required migration step" if required_migration_step else "")
    )


def describe_pins(image_version):
    return [
        (BOOT_SMOKE_VERSION_ATTRIBUTE, image_version),
        (POST_UPDATE_SHOT_VERSION_ATTRIBUTE, image_version),
    ]


def print_dry_run_threshold_plan(client, image_version):
    rollout_id = "<dry-run-rollout-id>"
    url = client.rollout_manager_url.format(
        endpoint=f"rollouts/{rollout_id}/thresholds"
    )

    print("\n[DRY RUN] Rollout threshold pinning:")
    print(f"[DRY RUN]   Would GET  {url}")
    for attribute_name, value in describe_pins(image_version):
        print(f"[DRY RUN]   Would pin  {attribute_name} -> exact '{value}'")
    print(f"[DRY RUN]   Would PUT  {url}")

    pinned, _synthesized = pin_thresholds(FALLBACK_THRESHOLDS, image_version)
    print(
        "[DRY RUN]   Payload, shown against the shipped defaults because no rollout "
        "exists to resolve the live thresholds from:"
    )
    print(json.dumps(pinned, indent=2))


def apply_rollout_thresholds(client, rollout_id, image_version):
    """
    Pins this build's versions into the Rollout Manager thresholds for `rollout_id`.

    Returns True on success. On failure it reports what the rollout falls back to and
    returns False, leaving the caller to finish the remaining setup and exit non-zero.
    """
    print(f"\nPinning rollout thresholds for rollout {rollout_id}")

    try:
        resolved = client.get_rollout_thresholds(rollout_id)
    except HawkbitError as e:
        print(f"Error reading rollout thresholds for rollout {rollout_id}: {e}")
        print(
            "Rollout keeps the Rollout Manager default thresholds, which match any "
            "well-formed version rather than this build"
        )
        return False

    source = resolved.get("source", "unknown")
    thresholds = resolved.get("thresholds") or []
    print(f"Resolved {len(thresholds)} threshold(s) from source '{source}'")

    pinned, synthesized = pin_thresholds(thresholds, image_version)
    for attribute_name, value in describe_pins(image_version):
        print(f"Pinning {attribute_name} -> exact '{value}'")
    for entry in synthesized:
        print(f"Synthesized missing {entry} from the built-in defaults")

    try:
        response = client.put_rollout_thresholds(rollout_id, pinned)
    except HawkbitError as e:
        print(f"Error pinning rollout thresholds for rollout {rollout_id}: {e}")
        print(
            "Rollout keeps the Rollout Manager default thresholds, which match any "
            "well-formed version rather than this build"
        )
        return False

    print(
        f"Rollout thresholds pinned, now serving from source "
        f"'{response.get('source', 'unknown')}'"
    )
    return True


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("host", help="Hawkbit server")
    parser.add_argument("port", help="Hawbit port", type=int)

    parser.add_argument("bundle", help="RAUC bundle to add as artifact")
    parser.add_argument("username", help="Hawkbit user")
    parser.add_argument("password", help="Hawkbit password")
    parser.add_argument("distribution", help="Hawkbit distribution")
    parser.add_argument("softwareModule", help="Hawkbit moduleto add the artifact to")
    parser.add_argument("version", help="Distribution version")
    parser.add_argument("channel", help="Target channel")
    parser.add_argument("bootmode", help="Traget boot mode")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned Hawkbit changes without creating, updating, deleting, uploading, assigning, or cancelling anything.",
    )
    parser.add_argument(
        "--distribution-only",
        action="store_true",
        help=(
            "Only publish the bundle as a distribution set. No rollout, target filter or "
            "auto-assignment is created or changed and no action is cancelled, so no machine "
            "receives the image until someone assigns it by hand."
        ),
    )
    parser.add_argument(
        "--platform",
        help=(
            "The bundle is an app release for this platform release (the version of a full "
            "image), e.g. 2026M1631-nightly. Only machines that run it are assigned the "
            "bundle, by a target filter of its own and without a rollout. Without this the "
            "bundle is a full image."
        ),
    )
    parser.add_argument(
        "--rollout-manager-url",
        help=(
            "Base URL of the Rollout Manager admin API. Defaults to the /rollout-manager "
            "path on the same host and port as the Hawkbit Management API."
        ),
    )

    args = parser.parse_args()

    # Generate the full names fo the distribution ond softwaremodule
    distribution_name = f"{args.distribution}"
    software_module_name = f"{args.softwareModule}"
    client = HawkbitMgmtClient(
        args.host,
        args.port,
        password=args.password,
        username=args.username,
        version=args.version,
        rollout_manager_base=args.rollout_manager_url,
    )

    if args.dry_run:
        print("[DRY RUN] No changes will be sent to Hawkbit.")

    if args.platform:
        published = publish_app_release(
            client,
            bundle=args.bundle,
            distribution_name=distribution_name,
            software_module_name=software_module_name,
            version=args.version,
            channel=args.channel,
            bootmode=args.bootmode,
            platform=args.platform,
            distribution_only=args.distribution_only,
            dry_run=args.dry_run,
        )
        print("\nfinished!" if published else "\nfinished with errors")
        exit(0 if published else 1)

    if args.dry_run:
        print_dry_run_distribution_plan(
            distribution_name,
            software_module_name,
            args.version,
            args.bundle,
            required_migration_step=True,
        )
        dist_id = "<dry-run-distribution-set-id>"
        module_id = "<dry-run-software-module-id>"
        artifact_id = "<dry-run-artifact-id>"
    else:
        print("Pushing new distribution set")
        (dist_id, module_id, artifact_id) = client.push_new_distribution_set_with_os(
            distribution_name,
            software_module_name,
            os_bundle_name=args.bundle,
            # The target filters already keep an app release away from a machine that still
            # waits for this image. The flag is for the rest, such as an app release that
            # is assigned by hand: with it hawkBit does not cancel the image. Nor does it
            # when the machine changes its channel meanwhile.
            required_migration_step=True,
        )
        if dist_id is None:
            print(
                f"failed to push new OS distribution '{distribution_name}' cannot start rollout. Finished!"
            )
            exit(1)

    sorted_distributionsets = client.sort_distributions_by_creation_time(
        distribution_name
    )
    # If the deployments are production images (nightly, beta, stable), we keep 3 copies of them, else 2.
    historics_to_keep = get_max_number_of_historic_distributions(distribution_name)
    print(f"\nRemoving extra distributions, keeping last {historics_to_keep}")
    distribution_ids_to_purge = []
    if sorted_distributionsets is None:
        sorted_distributionsets = []

    for index, dist in enumerate(sorted_distributionsets):
        if index >= historics_to_keep:
            if args.dry_run:
                print(
                    f"[DRY RUN] Would purge distributionset {distribution_name}:{dist['version']} (id={dist['id']})"
                )
            else:
                print(
                    f"Marking distributionset {distribution_name}:{dist['version']} to be purged"
                )
            distribution_ids_to_purge.append(dist["id"])

    try:
        if args.dry_run:
            print(
                f"[DRY RUN] Distribution sets that would be purged: {distribution_ids_to_purge or 'none'}"
            )
        elif client.purge_distributionsets(distribution_ids_to_purge):
            print("Distribution sets successfuly purged")
    except Exception as e:
        print(f"error purging distribution sets: {e}")
        print("please remove the distributions manually")
    if args.distribution_only:
        prefix = "[DRY RUN] Would leave" if args.dry_run else "Leaving"
        print(
            f"\n{prefix} rollouts, target filters and auto-assignment of channel "
            f"'{args.channel}' untouched (--distribution-only). Assign "
            f"'{distribution_name}' version '{args.version}' to a target by hand."
        )
        exit(0)

    # Fetch all existing rollouts
    print("\nFetching existing rollouts...")
    existing_rollouts = client.getAllRollouts() or []

    # # Print all existing rollouts for inspection
    # print("Existing rollouts:")
    # for rollout in existing_rollouts:
    #     print(json.dumps(rollout, indent=2))

    # Build the targetFilterQuery for the current channel
    current_channel_query = channel_query(args.channel, args.bootmode)

    # Debug prints added here
    print(f"Current channel query: {current_channel_query}")
    print("Analyzing existing rollouts:")
    for rollout in existing_rollouts:
        print(f"\nChecking rollout: {rollout['name']}")
        print(f"Filter query in rollout: {rollout.get('targetFilterQuery')}")
        print(
            f"Does filter match {args.channel}: {rollout.get('targetFilterQuery') == current_channel_query}"
        )

    print("\nDeleting all existing actions for the channel before creating the rollout")
    raucb_filename = os.path.basename(args.bundle)
    rollout_name = raucb_filename

    # Filter rollouts by targetFilterQuery
    rollouts_to_delete = [
        rollout
        for rollout in existing_rollouts
        if rollout.get("targetFilterQuery") == current_channel_query
        and rollout.get("name") != rollout_name
    ]

    try:
        kept_release = withdraw_releases(
            client, args.channel, args.bootmode, args.version, dry_run=args.dry_run
        )
    except HawkbitError as error:
        print(
            f"\n{error}. The rollout and the open actions are left as they were: run "
            "this again."
        )
        exit(1)
    client.deleteAllActionsForChannel(
        current_channel_query, channel=args.channel, dry_run=args.dry_run
    )

    channel_filter = ensure_filter(
        client,
        current_channel_query,
        f"Downloads from {args.channel} channel, boots from {args.bootmode}",
        dry_run=args.dry_run,
    )

    # Create or replace the rollout
    target_filter_query = current_channel_query
    print(f"\nCreating or replacing rollout: {rollout_name} for {target_filter_query}")

    groups = client.generate_rollout_groups(
        args.channel,
        target_filter_query,
        manual_target_ids=INTERNAL_TESTING_TARGETS,
    )
    if args.dry_run:
        print_dry_run_rollout_group_summary(client, groups, target_filter_query)

    rollout = client.createOrUpdateRollout(
        name=rollout_name,
        dist_id=dist_id,
        target_filter_query=target_filter_query,
        autostart=True,
        groups=groups,
        dry_run=args.dry_run,
    )

    thresholds_pinned = True
    if rollout:
        print(f"Rollout created/replaced: {json.dumps(rollout, indent=2)}")
        if args.dry_run:
            print("[DRY RUN] Would wait 10 seconds for Hawkbit to process the rollout.")
            print_dry_run_threshold_plan(client, args.version)
        else:
            print("Waiting 10 seconds for Hawkbit to process the rollout...")
            time.sleep(10)

            # The admin API requires the rollout to exist at write time, hence only
            # after the settle above.
            rollout_id = rollout.get("id")
            if rollout_id is None:
                print(
                    "Rollout response carried no id, cannot pin its thresholds. "
                    "Rollout keeps the Rollout Manager default thresholds."
                )
                thresholds_pinned = False
            else:
                thresholds_pinned = apply_rollout_thresholds(
                    client, rollout_id, args.version
                )
    else:
        print("No rollout was created. Relying on filter query instead")

    print("\nSetting up distribution auto-assignment for new machines")
    # With the same image uploaded again its app release stays, and so does its catch-up
    # set, though not for new machines while groups of a rollout of the image wait.
    rollout_waits = None
    if args.dry_run and rollout and kept_release:
        # A dry run makes no rollout to ask about, and has no id for the set. With the same
        # image uploaded again the set is there, and so was a rollout of this name, which
        # hawkBit 1.0.3 does not let it make again: the rollout brings no new groups. That
        # holds while hawkBit keeps the deleted rollout, as it does once it had actions
        # that started. The rollouts it would delete do not count.
        image_set = next(
            (
                entry
                for entry in client.get_distributionsets_by_name(distribution_name) or []
                if str(entry.get("version")) == str(args.version)
            ),
            None,
        )
        replaced = {
            entry["id"]
            for entry in existing_rollouts
            if entry.get("name") == rollout_name
            and rollout["action"] == "delete-and-create"
            or entry.get("name") != rollout_name
            and entry.get("targetFilterQuery") == current_channel_query
        }
        if rollout["action"] == "create":
            # It does not list a rollout it deleted, nor one it refused to make.
            print(
                "[DRY RUN] hawkBit lists no rollout of this name. If it never had one, as "
                "when the image's first upload found no machines, it makes one now, and "
                "while its groups wait the filters hand out the image itself"
            )
        rollout_waits = (
            bool(image_set)
            and client.has_waiting_rollout_groups(image_set["id"], leaving_out=replaced)
            or False
        )
    wanted = hand_out_full_image(
        client,
        args.channel,
        args.bootmode,
        distribution_name,
        args.version,
        dist_id,
        release=kept_release,
        rollout_waits=rollout_waits,
        dry_run=args.dry_run,
    )
    filters_in_place = args.dry_run or assignments_in_place(client, wanted)

    print("\nSetting up debug query for machines which might have gone wrong")
    # By what the machine runs, not by what hawkBit installed last: that is an app release
    # on every machine that took one.
    distribution_channel_query = (
        f"{current_channel_query} and {off_platform(args.version)}"
    )
    channel_filter = ensure_filter(
        client,
        distribution_channel_query,
        f"Downloads from {args.channel} channel, but has not installed the latest version",
        dry_run=args.dry_run,
    )

    print("\nSetting up failures query for machines which might have gone wrong")
    distribution_channel_query = f'{current_channel_query} and updatestatus == "error"'
    channel_filter = ensure_filter(
        client,
        distribution_channel_query,
        f"Failures in {args.channel}",
        dry_run=args.dry_run,
    )

    print("\nSetting up success query")
    distribution_channel_query = (
        f'{current_channel_query} and updatestatus == "in_sync"'
    )
    channel_filter = ensure_filter(
        client,
        distribution_channel_query,
        f"In Sync Machines in {args.channel}",
        dry_run=args.dry_run,
    )

    print("\nSetting up in progress query")
    distribution_channel_query = (
        f'{current_channel_query} and updatestatus == "pending"'
    )
    channel_filter = ensure_filter(
        client,
        distribution_channel_query,
        f"In Progress Machines in {args.channel}",
        dry_run=args.dry_run,
    )

    if not filters_in_place:
        print(f"\n{FILTERS_NOT_IN_PLACE}")
        exit(1)

    if not thresholds_pinned:
        # The bundle, rollout and filters are all in place, so the remaining setup above
        # was worth finishing. Exit non-zero so the unpinned rollout is not missed.
        print(
            "\nfinished with errors: rollout thresholds were not pinned to this build"
        )
        exit(1)

    print("\nfinished!")
