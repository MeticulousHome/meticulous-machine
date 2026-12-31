import importlib.util
import json
import math
import re
import struct
from pathlib import Path
import unittest
from unittest import mock

SCRIPT_PATH = Path(__file__).parents[1] / "misc" / "hawkbit-upload.py"
SPEC = importlib.util.spec_from_file_location("hawkbit_upload", SCRIPT_PATH)
HAWKBIT_UPLOAD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HAWKBIT_UPLOAD)


def fake_response(status_code, json_body=None):
    response = mock.Mock()
    response.status_code = status_code
    response.json.return_value = json_body if json_body is not None else {}
    response.content = b"{}"
    return response


class DistributionSortingTests(unittest.TestCase):
    def setUp(self):
        self.client = HAWKBIT_UPLOAD.HawkbitMgmtClient("hawkbit", 443)

    def test_sorts_mixed_version_formats_by_creation_time(self):
        self.client.get_distributionsets_by_name = lambda _name: [
            {
                "version": "2026M1340-stable",
                "createdAt": 300,
            },
            {
                "version": "2026-07-27T19_46_37+0000",
                "createdAt": 100,
            },
            {
                "version": "2026M1339-stable",
                "createdAt": 200,
            },
        ]

        distributions = self.client.sort_distributions_by_creation_time("stable EMMC")

        self.assertEqual(
            [distribution["version"] for distribution in distributions],
            [
                "2026M1340-stable",
                "2026M1339-stable",
                "2026-07-27T19_46_37+0000",
            ],
        )

    def test_falls_back_to_last_modified_time(self):
        self.client.get_distributionsets_by_name = lambda _name: [
            {"version": "older", "lastModifiedAt": "100"},
            {"version": "newer", "lastModifiedAt": "200"},
        ]

        distributions = self.client.sort_distributions_by_creation_time("stable EMMC")

        self.assertEqual(
            [distribution["version"] for distribution in distributions],
            ["newer", "older"],
        )

    def test_returns_none_when_no_distributions_exist(self):
        self.client.get_distributionsets_by_name = lambda _name: None

        self.assertIsNone(
            self.client.sort_distributions_by_creation_time("stable EMMC")
        )


class ServerErrorRetryTests(unittest.TestCase):
    def setUp(self):
        self.client = HAWKBIT_UPLOAD.HawkbitMgmtClient("hawkbit", 443)

        sleep_patcher = mock.patch.object(HAWKBIT_UPLOAD.time, "sleep")
        self.sleep = sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def test_get_retries_until_it_succeeds(self):
        responses = [
            fake_response(500),
            fake_response(503),
            fake_response(200, {"value": "ok"}),
        ]
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "get", side_effect=responses
        ) as get_mock:
            self.assertEqual(self.client.get("system/configs/x"), {"value": "ok"})

        self.assertEqual(get_mock.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_get_gives_up_after_the_configured_retries(self):
        responses = [fake_response(500)] * (HAWKBIT_UPLOAD.RETRY_MAX_RETRIES + 1)
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "get", side_effect=responses
        ) as get_mock:
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
                self.client.get("system/configs/x")

        self.assertEqual(get_mock.call_count, HAWKBIT_UPLOAD.RETRY_MAX_RETRIES + 1)

    def test_client_errors_are_not_retried(self):
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "get", return_value=fake_response(404)
        ) as get_mock:
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
                self.client.get("targets/does-not-exist")

        self.assertEqual(get_mock.call_count, 1)

    def test_put_retries(self):
        responses = [fake_response(500), fake_response(200, {"id": 1})]
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "put", side_effect=responses
        ) as put_mock:
            self.client.put("distributionsets/1", {"version": "2"})

        self.assertEqual(put_mock.call_count, 2)

    def test_post_does_not_retry_by_default(self):
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "post", return_value=fake_response(500)
        ) as post_mock:
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
                self.client.post("distributionsets", [{"name": "stable EMMC"}])

        self.assertEqual(post_mock.call_count, 1)

    def test_post_retries_when_the_endpoint_opts_in(self):
        responses = [fake_response(500), fake_response(200, {"id": 1})]
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "post", side_effect=responses
        ) as post_mock:
            self.client.post(
                "targetfilters/1/autoAssignDS",
                json_data={"id": 1},
                retry_on_server_error=True,
            )

        self.assertEqual(post_mock.call_count, 2)

    def test_assign_ds_to_targetfilter_opts_into_retrying(self):
        responses = [fake_response(500), fake_response(200, {"id": 1})]
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "post", side_effect=responses
        ) as post_mock:
            self.client.assignDS_to_targetfilter("1", "2")

        self.assertEqual(post_mock.call_count, 2)

    def test_delete_retries_until_it_succeeds(self):
        responses = [fake_response(500), fake_response(200)]
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "delete", side_effect=responses
        ) as delete_mock:
            self.client.delete("distributionsets/1")

        self.assertEqual(delete_mock.call_count, 2)

    def test_delete_gives_up_after_the_configured_retries(self):
        responses = [fake_response(500)] * (HAWKBIT_UPLOAD.RETRY_MAX_RETRIES + 1)
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "delete", side_effect=responses
        ) as delete_mock:
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
                self.client.delete("distributionsets/1")

        self.assertEqual(delete_mock.call_count, HAWKBIT_UPLOAD.RETRY_MAX_RETRIES + 1)

    def test_delete_accepts_404_once_a_retry_is_under_way(self):
        # The lost attempt did reach hawkBit, so the resource really is gone.
        responses = [fake_response(502), fake_response(404)]
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "delete", side_effect=responses
        ) as delete_mock:
            self.client.delete("distributionsets/1")

        self.assertEqual(delete_mock.call_count, 2)

    def test_delete_still_raises_on_a_404_from_the_first_attempt(self):
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "delete", return_value=fake_response(404)
        ) as delete_mock:
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
                self.client.delete("distributionsets/does-not-exist")

        self.assertEqual(delete_mock.call_count, 1)

    def test_a_404_is_not_recovered_for_other_methods(self):
        responses = [fake_response(500), fake_response(404)]
        with mock.patch.object(HAWKBIT_UPLOAD.r, "get", side_effect=responses):
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
                self.client.get("distributionsets/1")

    def test_artifact_upload_cannot_opt_into_retrying(self):
        with self.assertRaises(AssertionError):
            self.client.post(
                "softwaremodules/1/artifacts",
                file_name=str(SCRIPT_PATH),
                retry_on_server_error=True,
            )

    def test_retry_delay_stays_within_the_configured_jitter(self):
        delays = [HAWKBIT_UPLOAD.retry_delay() for _ in range(1000)]

        self.assertGreaterEqual(
            min(delays),
            HAWKBIT_UPLOAD.RETRY_DELAY_SECONDS - HAWKBIT_UPLOAD.RETRY_JITTER_SECONDS,
        )
        self.assertLessEqual(
            max(delays),
            HAWKBIT_UPLOAD.RETRY_DELAY_SECONDS + HAWKBIT_UPLOAD.RETRY_JITTER_SECONDS,
        )


def matcher_for(thresholds, threshold_name, attribute_name):
    threshold = next(
        item for item in thresholds if item["name"] == threshold_name
    )
    return next(
        matcher
        for matcher in threshold["attributes"]
        if matcher["name"] == attribute_name
    )


class ThresholdPinningTests(unittest.TestCase):
    def resolved_defaults(self):
        return json.loads(json.dumps(HAWKBIT_UPLOAD.FALLBACK_THRESHOLDS))

    def test_pins_both_image_version_matchers_to_exact(self):
        pinned, synthesized = HAWKBIT_UPLOAD.pin_thresholds(
            self.resolved_defaults(), "2026M1340-stable"
        )

        self.assertEqual(synthesized, [])
        self.assertEqual(
            matcher_for(
                pinned,
                HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
                HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE,
            ),
            {
                "name": HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE,
                "type": "exact",
                "pattern": "2026M1340-stable",
            },
        )
        self.assertEqual(
            matcher_for(
                pinned,
                HAWKBIT_UPLOAD.POST_UPDATE_SHOT_THRESHOLD_NAME,
                HAWKBIT_UPLOAD.POST_UPDATE_SHOT_VERSION_ATTRIBUTE,
            ),
            {
                "name": HAWKBIT_UPLOAD.POST_UPDATE_SHOT_VERSION_ATTRIBUTE,
                "type": "exact",
                "pattern": "2026M1340-stable",
            },
        )

    def test_leaves_every_other_matcher_untouched(self):
        resolved = self.resolved_defaults()

        pinned, _synthesized = HAWKBIT_UPLOAD.pin_thresholds(
            resolved, "2026M1340-stable"
        )

        pinned_names = {
            HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE,
            HAWKBIT_UPLOAD.POST_UPDATE_SHOT_VERSION_ATTRIBUTE,
        }
        for threshold in resolved:
            for matcher in threshold["attributes"]:
                if matcher["name"] in pinned_names:
                    continue
                self.assertEqual(
                    matcher_for(pinned, threshold["name"], matcher["name"]), matcher
                )

    def test_does_not_mutate_the_resolved_thresholds(self):
        resolved = self.resolved_defaults()
        before = json.dumps(resolved)

        HAWKBIT_UPLOAD.pin_thresholds(resolved, "2026M1340-stable")

        self.assertEqual(json.dumps(resolved), before)

    def test_preserves_a_hand_set_override_of_an_unrelated_matcher(self):
        resolved = self.resolved_defaults()
        matcher_for(
            resolved,
            HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
            "boot_smoke_machine_status",
        )["pattern"] = "^idle$"
        matcher_for(
            resolved, HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME, "boot_smoke_dial"
        )["pattern"] = "false"

        pinned, _synthesized = HAWKBIT_UPLOAD.pin_thresholds(
            resolved, "2026M1340-stable"
        )

        self.assertEqual(
            matcher_for(
                pinned,
                HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
                "boot_smoke_machine_status",
            )["pattern"],
            "^idle$",
        )
        self.assertEqual(
            matcher_for(
                pinned, HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME, "boot_smoke_dial"
            )["pattern"],
            "false",
        )

    def test_synthesizes_thresholds_when_the_manager_resolved_none(self):
        pinned, synthesized = HAWKBIT_UPLOAD.pin_thresholds([], "2026M1340-stable")

        self.assertEqual(
            {threshold["name"] for threshold in pinned},
            {
                HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
                HAWKBIT_UPLOAD.POST_UPDATE_SHOT_THRESHOLD_NAME,
            },
        )
        self.assertIn(
            f"threshold '{HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME}'", synthesized
        )
        self.assertEqual(
            matcher_for(
                pinned,
                HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
                HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE,
            )["pattern"],
            "2026M1340-stable",
        )

    def test_synthesizes_only_the_threshold_that_is_missing(self):
        resolved = [
            threshold
            for threshold in self.resolved_defaults()
            if threshold["name"] == HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME
        ]

        pinned, synthesized = HAWKBIT_UPLOAD.pin_thresholds(
            resolved, "2026M1340-stable"
        )

        self.assertEqual(
            synthesized,
            [f"threshold '{HAWKBIT_UPLOAD.POST_UPDATE_SHOT_THRESHOLD_NAME}'"],
        )
        self.assertEqual(len(pinned), 2)

    def test_appends_a_matcher_the_resolved_threshold_does_not_carry(self):
        resolved = self.resolved_defaults()
        boot_smoke = next(
            threshold
            for threshold in resolved
            if threshold["name"] == HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME
        )
        boot_smoke["attributes"] = [
            matcher
            for matcher in boot_smoke["attributes"]
            if matcher["name"] != HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE
        ]

        pinned, synthesized = HAWKBIT_UPLOAD.pin_thresholds(
            resolved, "2026M1340-stable"
        )

        self.assertEqual(
            synthesized,
            [
                f"matcher '{HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE}' "
                f"on '{HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME}'"
            ],
        )
        self.assertEqual(
            matcher_for(
                pinned,
                HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
                HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE,
            )["pattern"],
            "2026M1340-stable",
        )

    def test_the_synthesized_thresholds_mirror_the_deployed_defaults(self):
        """
        Guards the copy in FALLBACK_THRESHOLDS against drifting in shape from
        default_thresholds.json in MeticulousHome/hawkbit-docker-deployment.
        """
        for threshold in HAWKBIT_UPLOAD.FALLBACK_THRESHOLDS:
            self.assertEqual(
                set(threshold), {"name", "percentage", "attributes"}
            )
            self.assertTrue(0 <= threshold["percentage"] <= 100)
            self.assertTrue(threshold["attributes"])
            for matcher in threshold["attributes"]:
                self.assertEqual(set(matcher), {"name", "type", "pattern"})
                self.assertIn(matcher["type"], {"exact", "regex"})
                self.assertTrue(matcher["pattern"])
                if matcher["type"] == "regex":
                    re.compile(matcher["pattern"])


class RolloutManagerRequestTests(unittest.TestCase):
    def setUp(self):
        self.client = HAWKBIT_UPLOAD.HawkbitMgmtClient(
            "hawkbit.example.com", 443, username="user", password="secret"
        )

    def test_targets_the_admin_api_outside_rest_v1(self):
        response = fake_response(200, {"source": "default", "thresholds": []})

        with mock.patch.object(HAWKBIT_UPLOAD.r, "get", return_value=response) as get:
            self.client.get_rollout_thresholds(42)

        self.assertEqual(
            get.call_args.args[0],
            "https://hawkbit.example.com:443/rollout-manager/rollouts/42/thresholds",
        )

    def test_uses_http_for_a_non_443_port(self):
        client = HAWKBIT_UPLOAD.HawkbitMgmtClient("localhost", 8092)

        self.assertEqual(
            client.rollout_manager_url.format(endpoint="rollouts/1/thresholds"),
            "http://localhost:8092/rollout-manager/rollouts/1/thresholds",
        )

    def test_an_explicit_base_url_overrides_the_derived_one(self):
        client = HAWKBIT_UPLOAD.HawkbitMgmtClient(
            "hawkbit.example.com",
            443,
            rollout_manager_base="http://127.0.0.1:8092/rollout-manager/",
        )

        self.assertEqual(
            client.rollout_manager_url.format(endpoint="rollouts/1/thresholds"),
            "http://127.0.0.1:8092/rollout-manager/rollouts/1/thresholds",
        )

    def test_sends_the_hawkbit_credentials(self):
        response = fake_response(200, {"source": "default", "thresholds": []})

        with mock.patch.object(HAWKBIT_UPLOAD.r, "get", return_value=response) as get:
            self.client.get_rollout_thresholds(42)

        self.assertEqual(get.call_args.kwargs["auth"], ("user", "secret"))

    def test_put_sends_the_pinned_list_as_the_body(self):
        pinned = [{"name": "boot_smoke", "percentage": 80, "attributes": []}]
        response = fake_response(200, {"source": "override", "thresholds": pinned})

        with mock.patch.object(HAWKBIT_UPLOAD.r, "put", return_value=response) as put:
            self.client.put_rollout_thresholds(42, pinned)

        self.assertEqual(put.call_args.kwargs["json"], pinned)
        self.assertEqual(
            put.call_args.args[0],
            "https://hawkbit.example.com:443/rollout-manager/rollouts/42/thresholds",
        )

    def test_the_threshold_put_inherits_the_retry_policy(self):
        pinned = [{"name": "boot_smoke", "percentage": 80, "attributes": []}]
        responses = [
            fake_response(502),
            fake_response(200, {"source": "override", "thresholds": pinned}),
        ]

        with mock.patch.object(HAWKBIT_UPLOAD.r, "put", side_effect=responses) as put:
            with mock.patch.object(HAWKBIT_UPLOAD.time, "sleep"):
                self.client.put_rollout_thresholds(42, pinned)

        self.assertEqual(put.call_count, 2)


class ApplyRolloutThresholdsTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.client.get_rollout_thresholds.return_value = {
            "source": "default",
            "thresholds": json.loads(json.dumps(HAWKBIT_UPLOAD.FALLBACK_THRESHOLDS)),
        }
        self.client.put_rollout_thresholds.return_value = {"source": "override"}

    def test_puts_the_pinned_thresholds_and_reports_success(self):
        result = HAWKBIT_UPLOAD.apply_rollout_thresholds(
            self.client, 42, "2026M1340-stable"
        )

        self.assertTrue(result)
        rollout_id, pinned = self.client.put_rollout_thresholds.call_args.args
        self.assertEqual(rollout_id, 42)
        self.assertEqual(
            matcher_for(
                pinned,
                HAWKBIT_UPLOAD.BOOT_SMOKE_THRESHOLD_NAME,
                HAWKBIT_UPLOAD.BOOT_SMOKE_VERSION_ATTRIBUTE,
            )["pattern"],
            "2026M1340-stable",
        )

    def test_reports_failure_when_the_get_fails(self):
        self.client.get_rollout_thresholds.side_effect = HAWKBIT_UPLOAD.HawkbitError(
            "HTTP error 502"
        )

        result = HAWKBIT_UPLOAD.apply_rollout_thresholds(
            self.client, 42, "2026M1340-stable"
        )

        self.assertFalse(result)
        self.client.put_rollout_thresholds.assert_not_called()

    def test_reports_failure_when_the_put_fails(self):
        self.client.put_rollout_thresholds.side_effect = HAWKBIT_UPLOAD.HawkbitError(
            "HTTP error 400"
        )

        result = HAWKBIT_UPLOAD.apply_rollout_thresholds(
            self.client, 42, "2026M1340-stable"
        )

        self.assertFalse(result)



def float32(value):
    return struct.unpack("f", struct.pack("f", value))[0]


def simulate_hawkbit_group_fill(groups, matching_target_ids, rollout_filter):
    """Port of hawkBit 1.0.x JpaRolloutExecutor.fillRolloutGroupWithTargets for new-style rollouts.

    Groups are filled in order, each out of the targets that match the rollout filter AND the
    group filter and that no earlier group took. targetPercentage is stored as a Java float.
    """
    stored_percentages = [float32(group["targetPercentage"]) for group in groups]
    taken = set()
    sizes = []
    for index, group in enumerate(groups):
        group_filter = group["targetFilterQuery"]
        if group_filter == rollout_filter:
            candidates = list(matching_target_ids)
        else:
            listed = re.fullmatch(r"CONTROLLERID=in=\((.*)\)", group_filter).group(1)
            listed = set(listed.split(","))
            candidates = [t for t in matching_target_ids if t in listed]
        candidates = [t for t in candidates if t not in taken]

        to_serve = 100.0
        for previous_index in range(index):
            if groups[previous_index]["targetFilterQuery"] == group_filter:
                to_serve -= stored_percentages[previous_index]
        percent = stored_percentages[index]
        percent_from_rest = 100 if to_serve <= 1 else min(100, percent * 100 / to_serve)

        expected = math.floor(percent_from_rest * len(candidates) / 100 + 0.5)
        chosen = candidates[:expected]
        taken.update(chosen)
        sizes.append(len(chosen))
    return sizes


class RolloutGroupTests(unittest.TestCase):
    QUERY = 'attribute.update_channel == "stable" and attribute.boot_mode == "emmc"'

    def groups_for(self, channel, target_count, manual_ids=(), on_channel_manual_ids=()):
        client = HAWKBIT_UPLOAD.HawkbitMgmtClient("hawkbit", 443)
        target_ids = [f"machine-{i}" for i in range(target_count)] + list(on_channel_manual_ids)
        client.get_all_targets_by_filter = lambda _query: [
            {"controllerId": target_id} for target_id in target_ids
        ]
        groups = client.generate_rollout_groups(
            channel, self.QUERY, manual_target_ids=list(manual_ids)
        )
        return groups, simulate_hawkbit_group_fill(groups, target_ids, self.QUERY)

    def test_stable_ramp_has_no_empty_groups(self):
        # The fleet from rollout #237, which ended with four empty groups.
        groups, sizes = self.groups_for("stable", 1965)
        self.assertEqual(sizes, [20, 50, 100] + [200] * 8 + [195])
        self.assertEqual(len(groups), len(sizes))

    def test_beta_ramp_has_no_empty_groups(self):
        # The fleet from rollout #236: one internal target on the channel.
        groups, sizes = self.groups_for(
            "beta",
            424,
            manual_ids=["internal-a", "internal-b"],
            on_channel_manual_ids=["internal-a"],
        )
        self.assertEqual(sizes, [1, 10, 50, 100, 200, 64])
        self.assertEqual(
            groups[0]["targetFilterQuery"], "CONTROLLERID=in=(internal-a,internal-b)"
        )

    def test_internal_group_stays_first_when_none_are_on_the_channel(self):
        # The empty first group is the gate: the rollout pauses on it before any
        # customer machine gets the update.
        groups, sizes = self.groups_for("stable", 30, manual_ids=["internal-a"])
        self.assertEqual(sizes, [0, 10, 20])
        self.assertEqual(groups[0]["targetFilterQuery"], "CONTROLLERID=in=(internal-a)")
        self.assertEqual(groups[0]["successAction"]["action"], "PAUSE")
        self.assertTrue(all(g["targetFilterQuery"] == self.QUERY for g in groups[1:]))

    def test_upload_gates_every_channel_on_the_internal_targets(self):
        for channel in ("stable", "beta", "nightly"):
            with self.subTest(channel=channel):
                groups, _sizes = self.groups_for(
                    channel, 30, manual_ids=HAWKBIT_UPLOAD.INTERNAL_TESTING_TARGETS
                )
                self.assertEqual(
                    groups[0]["targetFilterQuery"],
                    "CONTROLLERID=in=("
                    + ",".join(HAWKBIT_UPLOAD.INTERNAL_TESTING_TARGETS)
                    + ")",
                )

    def test_nightly_uses_flat_groups(self):
        _groups, sizes = self.groups_for("nightly", 250)
        self.assertEqual(sizes, [100, 100, 50])

    def test_a_remainder_under_one_percent_joins_the_previous_group(self):
        # 1% of 1961 is 20 targets, so the trailing single target is folded in.
        _groups, sizes = self.groups_for("stable", 1961)
        self.assertEqual(sizes, [20, 50, 100] + [200] * 8 + [191])

    def test_every_group_is_filled_and_within_hawkbits_percentage_range(self):
        for channel in ("stable", "beta", "nightly"):
            for target_count in list(range(1, 400)) + [999, 1000, 1001, 5000, 12345]:
                with self.subTest(channel=channel, target_count=target_count):
                    groups, sizes = self.groups_for(channel, target_count)
                    self.assertEqual(sum(sizes), target_count)
                    self.assertNotIn(0, sizes)
                    for group in groups:
                        self.assertGreaterEqual(group["targetPercentage"], 1.0)
                        self.assertLessEqual(group["targetPercentage"], 100.0)

    def test_no_groups_without_targets(self):
        groups, _sizes = self.groups_for("stable", 0, manual_ids=["internal-a"])
        self.assertEqual(groups, [])


if __name__ == "__main__":
    unittest.main()


class ExistingVersionTests(unittest.TestCase):
    def setUp(self):
        self.client = HAWKBIT_UPLOAD.HawkbitMgmtClient(
            "hawkbit", 443, version="2026M1-test"
        )
        self.client.post = mock.Mock()
        self.client.delete = mock.Mock()

    def push(self):
        return self.client.push_new_distribution_set_with_os(
            "test EMMC", "test Rootfs EMMC", os_bundle_name="bundle.raucb"
        )

    def test_uses_a_version_that_is_already_published(self):
        module = {"id": 7, "name": "test Rootfs EMMC", "deleted": False}
        self.client.get_distributionsets_by_name = lambda _name: [
            {"id": 3, "version": "2026M1-test", "modules": [module]}
        ]
        self.client.get = mock.Mock(return_value=[{"id": 11}])

        self.assertEqual(self.push(), (3, 7, "11"))
        self.client.post.assert_not_called()
        self.client.delete.assert_not_called()

    def test_stops_when_the_published_version_lost_its_module(self):
        module = {"id": 7, "name": "test Rootfs EMMC", "deleted": True}
        self.client.get_distributionsets_by_name = lambda _name: [
            {"id": 3, "version": "2026M1-test", "modules": [module]}
        ]
        self.client.get = mock.Mock()

        self.assertEqual(self.push(), (None, None, None))
        self.client.post.assert_not_called()
        self.client.delete.assert_not_called()

    def test_failed_upload_keeps_a_module_that_was_already_there(self):
        self.client.get_distributionsets_by_name = lambda _name: None
        self.client.get_softwaremodule_by_name = lambda _name, version=None: {"id": 7}
        self.client.add_or_update_artifact = mock.Mock(side_effect=RuntimeError("409"))

        self.assertEqual(self.push(), (None, None, None))
        self.client.delete.assert_not_called()

    def test_failed_upload_deletes_the_module_it_created(self):
        self.client.get_distributionsets_by_name = lambda _name: None
        self.client.get_softwaremodule_by_name = lambda _name, version=None: None
        self.client.post = mock.Mock(return_value=[{"id": 8}])
        self.client.add_or_update_artifact = mock.Mock(side_effect=RuntimeError("500"))

        self.assertEqual(self.push(), (None, None, None))
        self.client.delete.assert_called_once_with("softwaremodules/8")


class DeleteAllActionsForChannelTests(unittest.TestCase):
    def setUp(self):
        self.client = HAWKBIT_UPLOAD.HawkbitMgmtClient("hawkbit", 443)
        self.client.get_all_targets_by_filter = lambda _query: [
            {"controllerId": "machine-a", "name": "machine-a"},
            {"controllerId": "machine-deleted", "name": "machine-deleted"},
            {"controllerId": "machine-b", "name": "machine-b"},
        ]
        self.client.get_active_actions = mock.Mock(return_value=[{"id": 7}])
        self.client.cancel_action = mock.Mock()

    def test_get_reports_the_status_code_of_a_failed_request(self):
        with mock.patch.object(
            HAWKBIT_UPLOAD.r, "get", return_value=fake_response(404)
        ):
            with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError) as raised:
                self.client.get("targets/does-not-exist/attributes")

        self.assertEqual(raised.exception.status_code, 404)

    def test_skips_a_target_deleted_after_the_list_was_fetched(self):
        def attributes(target_id):
            if target_id == "machine-deleted":
                raise HAWKBIT_UPLOAD.HawkbitError("HTTP error 404", 404)
            return {"update_channel": "stable"}

        self.client.get_attributes = attributes

        self.client.deleteAllActionsForChannel("query", channel="stable")

        self.assertEqual(
            [call.args[1] for call in self.client.cancel_action.call_args_list],
            ["machine-a", "machine-b"],
        )

    def test_skips_a_target_deleted_before_its_actions_are_read(self):
        self.client.get_attributes = lambda _target_id: {"update_channel": "stable"}

        def active_actions(target_id):
            if target_id == "machine-deleted":
                raise HAWKBIT_UPLOAD.HawkbitError("HTTP error 404", 404)
            return [{"id": 7}]

        self.client.get_active_actions = active_actions

        self.client.deleteAllActionsForChannel("query", channel="stable")

        self.assertEqual(
            [call.args[1] for call in self.client.cancel_action.call_args_list],
            ["machine-a", "machine-b"],
        )

    def test_other_errors_still_stop_the_run(self):
        def attributes(target_id):
            if target_id == "machine-deleted":
                raise HAWKBIT_UPLOAD.HawkbitError("HTTP error 401", 401)
            return {"update_channel": "stable"}

        self.client.get_attributes = attributes

        with self.assertRaises(HAWKBIT_UPLOAD.HawkbitError):
            self.client.deleteAllActionsForChannel("query", channel="stable")


if __name__ == "__main__":
    unittest.main()
