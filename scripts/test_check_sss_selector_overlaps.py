#!/usr/bin/env python3
"""Unit tests for SelectorSyncSet selector overlap validation."""

import unittest

from check_sss_selector_overlaps import (
    BOOT_IMAGE_PATCH_TARGET,
    CLUSTER_PLATFORM_LABEL,
    CLUSTER_TYPE_LABEL,
    DEFAULT_TEMPLATE,
    FEDRAMP_LABEL,
    MANAGED_LABEL,
    PRODUCT_LABEL,
    VERSION_LABEL,
    find_overlaps,
    load_patch_targets,
    selector_matches,
)


class SelectorMatchesTests(unittest.TestCase):
    """Test the supported Kubernetes label selector operators."""

    def test_match_labels_require_exact_value(self):
        """Require matchLabels keys to exist with the configured value."""
        selector = {"matchLabels": {"example.com/tier": "prod"}}
        self.assertTrue(selector_matches(selector, {"example.com/tier": "prod"}))
        self.assertFalse(selector_matches(selector, {}))
        self.assertFalse(selector_matches(selector, {"example.com/tier": "stage"}))

    def test_in_requires_present_key_and_matching_value(self):
        """Match In only when the key exists and its value is allowed."""
        selector = {
            "matchExpressions": [
                {"key": "example.com/tier", "operator": "In", "values": ["prod"]}
            ]
        }
        self.assertTrue(selector_matches(selector, {"example.com/tier": "prod"}))
        self.assertFalse(selector_matches(selector, {}))
        self.assertFalse(selector_matches(selector, {"example.com/tier": "stage"}))

    def test_not_in_matches_absent_key(self):
        """Match NotIn for absent keys and values outside the excluded set."""
        selector = {
            "matchExpressions": [
                {"key": "example.com/tier", "operator": "NotIn", "values": ["rosa"]}
            ]
        }
        self.assertTrue(selector_matches(selector, {}))
        self.assertTrue(selector_matches(selector, {"example.com/tier": "osd"}))
        self.assertFalse(selector_matches(selector, {"example.com/tier": "rosa"}))

    def test_exists_and_does_not_exist(self):
        """Check presence and absence handling for Exists operators."""
        exists = {
            "matchExpressions": [
                {"key": "example.com/tier", "operator": "Exists"}
            ]
        }
        missing = {
            "matchExpressions": [
                {"key": "example.com/tier", "operator": "DoesNotExist"}
            ]
        }
        self.assertTrue(selector_matches(exists, {"example.com/tier": "osd"}))
        self.assertFalse(selector_matches(exists, {}))
        self.assertTrue(selector_matches(missing, {}))
        self.assertFalse(selector_matches(missing, {"example.com/tier": "osd"}))

    def test_unknown_operator_fails(self):
        """Reject selector operators the checker does not implement."""
        selector = {
            "matchExpressions": [
                {"key": "example.com/tier", "operator": "Equals", "values": ["osd"]}
            ]
        }
        with self.assertRaises(ValueError):
            selector_matches(selector, {"example.com/tier": "osd"})


class PatchTargetOverlapTests(unittest.TestCase):
    """Test overlap reporting for selectors sharing a patch target."""

    def test_overlapping_selectors_are_reported(self):
        """Report a deployment matching multiple selectors for one target."""
        target = ("MachineConfiguration", "openshift-machine-config-operator", "cluster")
        targets = {
            target: {
                "first": {"matchLabels": {MANAGED_LABEL: "true"}},
                "second": {
                    "matchExpressions": [
                        {"key": VERSION_LABEL, "operator": "NotIn", "values": ["4.0"]}
                    ]
                },
            }
        }
        fleet = [{MANAGED_LABEL: "true", VERSION_LABEL: "4.22"}]

        overlaps = find_overlaps(targets, fleet)

        self.assertEqual(1, len(overlaps))
        self.assertEqual(target, overlaps[0][0])
        self.assertEqual(["first", "second"], overlaps[0][2])


class GeneratedTemplateTests(unittest.TestCase):
    """Check the boot image selectors in the generated production template."""

    @classmethod
    def setUpClass(cls):
        """Load the generated template's selectors once for the test class."""
        targets = load_patch_targets(DEFAULT_TEMPLATE)
        if BOOT_IMAGE_PATCH_TARGET not in targets:
            raise AssertionError(
                "generated production template is missing the boot-image patch target"
            )
        cls.syncsets = targets[BOOT_IMAGE_PATCH_TARGET]

    def matching_names(self, labels):
        """Return selector names matching a synthetic deployment's labels."""
        return sorted(
            name
            for name, selector in self.syncsets.items()
            if selector_matches(selector, labels)
        )

    def test_supported_versions_match_exactly_one_expected_sss(self):
        """Ensure each supported AWS version maps to exactly one selector."""
        cases = [
            ("4.18", "osd-machine-configuration-osd-aws"),
            ("4.19", "osd-machine-configuration-osd-aws-419"),
            ("4.20", "osd-machine-configuration-osd-aws-419"),
            ("4.21", "osd-machine-configuration-osd-aws-419"),
            ("4.22", "osd-machine-configuration-osd-aws-422"),
            ("4.23", "osd-machine-configuration-osd-aws-422"),
            ("4.40", "osd-machine-configuration-osd-aws-422"),
            ("5.0", "osd-machine-configuration-osd-aws-422"),
        ]
        for version, expected in cases:
            labels = {
                MANAGED_LABEL: "true",
                VERSION_LABEL: version,
                CLUSTER_PLATFORM_LABEL: "aws",
                PRODUCT_LABEL: "osd",
            }
            with self.subTest(version=version):
                self.assertEqual([expected], self.matching_names(labels))

    def test_fedramp_422_and_later_matches_only_managed_cpms_sss(self):
        """Include FedRAMP AWS clusters in the new CPMS selector."""
        expected = ["osd-machine-configuration-osd-aws-422"]
        for version in ("4.22", "4.23", "4.40", "5.0"):
            for product in (None, "osd"):
                labels = {
                    MANAGED_LABEL: "true",
                    VERSION_LABEL: version,
                    CLUSTER_PLATFORM_LABEL: "aws",
                    FEDRAMP_LABEL: "true",
                }
                if product is not None:
                    labels[PRODUCT_LABEL] = product
                with self.subTest(version=version, product=product):
                    self.assertEqual(expected, self.matching_names(labels))

    def test_fedramp_419_through_421_matches_only_legacy_sss(self):
        """Keep 4.19 through 4.21 FedRAMP clusters on the legacy selector."""
        expected = ["osd-machine-configuration-osd-aws-419"]
        for version in ("4.19", "4.20", "4.21"):
            for product in (None, "osd"):
                labels = {
                    MANAGED_LABEL: "true",
                    VERSION_LABEL: version,
                    CLUSTER_PLATFORM_LABEL: "aws",
                    FEDRAMP_LABEL: "true",
                }
                if product is not None:
                    labels[PRODUCT_LABEL] = product
                with self.subTest(version=version, product=product):
                    self.assertEqual(expected, self.matching_names(labels))

    def test_new_sss_excludes_out_of_scope_clusters(self):
        """Exclude ROSA, non-AWS, and deployments without required labels."""
        name = "osd-machine-configuration-osd-aws-422"
        self.assertIn(name, self.syncsets)
        selector = self.syncsets[name]
        base = {
            MANAGED_LABEL: "true",
            VERSION_LABEL: "4.22",
            CLUSTER_PLATFORM_LABEL: "aws",
            PRODUCT_LABEL: "osd",
        }
        cases = [
            ("ROSA", {**base, PRODUCT_LABEL: "rosa"}),
            (
                "FedRAMP ROSA",
                {**base, PRODUCT_LABEL: "rosa", FEDRAMP_LABEL: "true"},
            ),
            ("GCP", {**base, CLUSTER_PLATFORM_LABEL: "gcp"}),
            ("Azure", {**base, CLUSTER_PLATFORM_LABEL: "azure"}),
            (
                "missing version",
                {key: value for key, value in base.items() if key != VERSION_LABEL},
            ),
            (
                "unmanaged",
                {key: value for key, value in base.items() if key != MANAGED_LABEL},
            ),
        ]
        for description, labels in cases:
            with self.subTest(description=description):
                self.assertFalse(selector_matches(selector, labels))

    def test_new_sss_includes_management_and_service_clusters(self):
        """Include HCP cluster types with and without an OSD product label."""
        name = "osd-machine-configuration-osd-aws-422"
        cluster_types = (
            "management-cluster",
            "management-cluster-v2",
            "service-cluster",
        )
        for cluster_type in cluster_types:
            for product in (None, "osd"):
                labels = {
                    MANAGED_LABEL: "true",
                    VERSION_LABEL: "4.22",
                    CLUSTER_PLATFORM_LABEL: "aws",
                    CLUSTER_TYPE_LABEL: cluster_type,
                }
                if product is not None:
                    labels[PRODUCT_LABEL] = product
                with self.subTest(cluster_type=cluster_type, product=product):
                    self.assertEqual([name], self.matching_names(labels))


if __name__ == "__main__":
    unittest.main()
