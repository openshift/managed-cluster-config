#!/usr/bin/env python3
"""Unit tests for the PrometheusRule alerting convention checker.

The tests pin the behaviour that ``scripts/check-prometheusrules.py`` has
today. They are deliberately written against the current semantics so that an
accidental change to a check is caught, and so that a deliberate change has to
update an explicit expectation.

The checker lives in a file whose name is not a valid Python identifier, so it
is loaded by path rather than imported by name.
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


_CHECKER_PATH = Path(__file__).resolve().parent / "check-prometheusrules.py"

# An alert name that must never appear in a PrometheusRule or in one of the
# checker's exception sets. Using it keeps the rejection tests honest: a test
# subject that is silently excused would make a rejection test pass for the
# wrong reason (see ExceptionSetTests).
SUBJECT = "UnitTestOnlyNeverDeployedSRE"

# Every http(s) URL in this repository is fetched by scripts/checklinks.sh, which
# fails the build on a 404, so the runbook_url fixtures below use a localhost host
# that it skips. _check_runbook_url only looks at the scheme and at whether the
# host is empty, so the host text itself carries no coverage: do not "improve"
# these into real-looking runbook links.


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_prometheusrules", _CHECKER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = _load_checker()


def make_rule(severity="warning", annotations=None):
    """Build a minimal alerting rule that conforms unless overridden."""
    rule_labels = {"namespace": "openshift-monitoring"}
    if severity is not None:
        rule_labels["severity"] = severity
    rule_annotations = {
        "description": "Something went wrong on {{ $labels.instance }}.",
        "summary": "Something went wrong.",
    }
    if annotations is not None:
        rule_annotations = annotations
    return {
        "alert": SUBJECT,
        "expr": "up == 0",
        "for": "10m",
        "labels": rule_labels,
        "annotations": rule_annotations,
    }


def make_runbook_rule(runbook_url=None, severity="warning"):
    """Build a rule whose description and summary are already conformant.

    Only the runbook_url check is left to vary, so the runbook tests state the
    URL (or its absence) and nothing else.
    """
    rule = make_rule(severity=severity)
    if runbook_url is not None:
        rule["annotations"]["runbook_url"] = runbook_url
    return rule


class ConformingAlertTests(unittest.TestCase):
    """TC-UNIT-001: a fully conforming alert passes every check."""

    def test_conforming_alert_has_no_violations(self):
        rule = make_rule(
            severity="critical",
            annotations={
                "description": "Disk is filling up.",
                "summary": "Disk filling up.",
                "runbook_url": "https://localhost/runbooks/x.md",
            },
        )
        for check in checker._CHECKS:
            with self.subTest(check=check.__name__):
                self.assertEqual(check(SUBJECT, rule), [])


class SeverityCheckTests(unittest.TestCase):
    """TC-UNIT-002/003/004: the severity label must be critical|warning|info."""

    def test_accepts_the_three_valid_values(self):
        for severity in ("critical", "warning", "info"):
            with self.subTest(severity=severity):
                rule = make_rule(severity=severity)
                self.assertEqual(checker._check_severity(SUBJECT, rule), [])

    def test_rejects_capitalised_values(self):
        """TC-UNIT-002: the regex is case sensitive, so Info/Warning fail."""
        for severity in ("Info", "Warning", "Critical"):
            with self.subTest(severity=severity):
                rule = make_rule(severity=severity)
                violations = checker._check_severity(SUBJECT, rule)
                self.assertEqual(len(violations), 1)
                self.assertIn(f"'{severity}'", violations[0])
                self.assertIn("^(critical|warning|info)$", violations[0])

    def test_rejects_missing_severity_label(self):
        """TC-UNIT-003: an absent label is reported distinctly from a bad one."""
        rule = make_rule(severity=None)
        self.assertEqual(
            checker._check_severity(SUBJECT, rule), ["has no 'severity' label"]
        )

    def test_rejects_error_severity(self):
        """TC-UNIT-004: guards the value the logging collector rules carry."""
        rule = make_rule(severity="error")
        violations = checker._check_severity(SUBJECT, rule)
        self.assertEqual(len(violations), 1)
        self.assertIn("'error'", violations[0])

    def test_matches_whole_value_only(self):
        """A valid value embedded in a longer string is still a violation.

        'info\\nwarning' is included on purpose: Python's '$' also matches
        immediately before a *trailing* newline, so an embedded newline is the
        case where the anchors could plausibly be too loose. They are not --
        the newline here is not trailing, so the value is rejected.
        """
        for severity in ("warning2", "xcritical", " info", "info\nwarning"):
            with self.subTest(severity=severity):
                self.assertEqual(
                    len(checker._check_severity(SUBJECT, make_rule(severity=severity))),
                    1,
                )


class AnnotationCheckTests(unittest.TestCase):
    """TC-UNIT-005/006: description and summary are required, independently."""

    def test_message_without_description_gets_the_rename_hint(self):
        rule = make_rule(
            annotations={"message": "Queue length is increasing.", "summary": "Queue."}
        )
        violations = checker._check_annotations(SUBJECT, rule)
        self.assertEqual(len(violations), 1)
        self.assertIn("has no 'description' annotation", violations[0])
        self.assertIn("has a 'message' annotation", violations[0])
        self.assertIn("consider renaming the annotation", violations[0])

    def test_missing_description_without_message_has_no_rename_hint(self):
        rule = make_rule(annotations={"summary": "Queue."})
        self.assertEqual(
            checker._check_annotations(SUBJECT, rule),
            ["has no 'description' annotation"],
        )

    def test_missing_summary_alone(self):
        """TC-UNIT-006: summary is checked independently of description."""
        rule = make_rule(annotations={"description": "Queue length is increasing."})
        self.assertEqual(
            checker._check_annotations(SUBJECT, rule),
            ["has no 'summary' annotation"],
        )

    def test_both_annotations_missing_reports_both(self):
        rule = make_rule(annotations={})
        self.assertEqual(len(checker._check_annotations(SUBJECT, rule)), 2)

    def test_keeping_message_alongside_description_is_accepted(self):
        """Renaming is satisfied by adding description; message may remain."""
        rule = make_rule(
            annotations={
                "message": "Queue length is increasing.",
                "description": "Queue length is increasing.",
                "summary": "Queue.",
            }
        )
        self.assertEqual(checker._check_annotations(SUBJECT, rule), [])


class RunbookURLCheckTests(unittest.TestCase):
    """TC-UNIT-007/008: runbook_url is required for critical and must be http(s)."""

    def test_critical_without_runbook_url_is_rejected(self):
        rule = make_runbook_rule(severity="critical")
        self.assertEqual(
            checker._check_runbook_url(SUBJECT, rule),
            ["is a critical alert with no 'runbook_url' annotation"],
        )

    def test_non_critical_without_runbook_url_is_accepted(self):
        for severity in ("warning", "info"):
            with self.subTest(severity=severity):
                rule = make_runbook_rule(severity=severity)
                self.assertEqual(checker._check_runbook_url(SUBJECT, rule), [])

    def test_rejects_non_http_scheme(self):
        rule = make_runbook_rule(runbook_url="ftp://example.com/x")
        violations = checker._check_runbook_url(SUBJECT, rule)
        self.assertEqual(len(violations), 1)
        self.assertIn("invalid scheme 'ftp'", violations[0])

    def test_rejects_empty_host(self):
        rule = make_runbook_rule(runbook_url="https:///path")
        self.assertEqual(
            checker._check_runbook_url(SUBJECT, rule),
            ["has a 'runbook_url' with an empty host"],
        )

    def test_accepts_http_and_https_urls(self):
        for url in (
            "https://localhost/runbooks/alerts/x.md",
            "http://localhost/runbook",
        ):
            with self.subTest(url=url):
                rule = make_runbook_rule(runbook_url=url)
                self.assertEqual(checker._check_runbook_url(SUBJECT, rule), [])


class NamespaceCheckTests(unittest.TestCase):
    """The repository adds a namespace-label check on top of origin's three."""

    def test_missing_namespace_label_is_rejected(self):
        rule = make_rule()
        del rule["labels"]["namespace"]
        self.assertEqual(
            checker._check_namespace(SUBJECT, rule), ["has no 'namespace' label"]
        )

    def test_namespace_label_present_is_accepted(self):
        self.assertEqual(checker._check_namespace(SUBJECT, make_rule()), [])

    def test_missing_labels_block_is_rejected(self):
        self.assertEqual(
            checker._check_namespace(SUBJECT, {"alert": SUBJECT}),
            ["has no 'namespace' label"],
        )


class ExceptionSetTests(unittest.TestCase):
    """TC-UNIT-009/010: what the exception sets do, and what they do not do."""

    def test_test_subject_is_not_excused_by_any_exception_set(self):
        """TC-UNIT-009: a silently excused subject would hide a real failure."""
        for name in (
            "_SEVERITY_EXCEPTIONS",
            "_ANNOTATION_EXCEPTIONS",
            "_RUNBOOK_URL_EXCEPTIONS",
        ):
            with self.subTest(exception_set=name):
                self.assertNotIn(SUBJECT, getattr(checker, name))

    def test_severity_exception_suppresses_the_severity_violation(self):
        rule = make_rule(severity="Warning")
        with mock.patch.object(checker, "_SEVERITY_EXCEPTIONS", {SUBJECT}):
            self.assertEqual(checker._check_severity(SUBJECT, rule), [])

    def test_annotation_exception_suppresses_the_annotation_violations(self):
        rule = make_rule(annotations={})
        with mock.patch.object(checker, "_ANNOTATION_EXCEPTIONS", {SUBJECT}):
            self.assertEqual(checker._check_annotations(SUBJECT, rule), [])

    def test_runbook_exception_suppresses_only_the_missing_url_violation(self):
        """TC-UNIT-010: exceptions excuse an absent URL, never a malformed one."""
        missing = make_rule(
            severity="critical", annotations={"description": "d", "summary": "s"}
        )
        malformed = make_rule(
            severity="critical",
            annotations={"description": "d", "summary": "s",
                         "runbook_url": "ftp://example.com/x"},
        )
        with mock.patch.object(checker, "_RUNBOOK_URL_EXCEPTIONS", {SUBJECT}):
            self.assertEqual(checker._check_runbook_url(SUBJECT, missing), [])
            violations = checker._check_runbook_url(SUBJECT, malformed)
            self.assertEqual(len(violations), 1)
            self.assertIn("invalid scheme 'ftp'", violations[0])


class RuleExtractionTests(unittest.TestCase):
    """Only alerting rules are checked; recording rules are skipped."""

    def test_group_without_a_name_is_reported_as_unnamed(self):
        doc = {"spec": {"groups": [{"rules": [{"alert": "ExampleSRE"}]}]}}
        self.assertEqual(checker._extract_alerting_rules(doc)[0][0], "<unnamed>")

    def test_document_without_a_spec_yields_nothing(self):
        """main() would raise if the spec default were ever removed."""
        self.assertEqual(checker._extract_alerting_rules({}), [])

    def test_extracts_alerting_rules_and_skips_recording_rules(self):
        doc = {
            "spec": {
                "groups": [
                    {
                        "name": "example-alerts",
                        "rules": [
                            {"alert": "ExampleSRE", "expr": "up == 0"},
                            {"record": "job:up:sum", "expr": "sum(up)"},
                        ],
                    },
                    {"name": "empty-group", "rules": []},
                ]
            }
        }
        extracted = checker._extract_alerting_rules(doc)
        self.assertEqual(
            extracted, [("example-alerts", {"alert": "ExampleSRE", "expr": "up == 0"})]
        )


class FileCollectionTests(unittest.TestCase):
    """Both PrometheusRule API groups ship to clusters, so both are checked."""

    def _write(self, directory, name, api_version, kind="PrometheusRule"):
        path = Path(directory) / name
        path.write_text(
            f"apiVersion: {api_version}\n"
            f"kind: {kind}\n"
            "metadata:\n"
            "  name: example\n"
            "spec:\n"
            "  groups:\n"
            "    - name: example-alerts\n"
            "      rules:\n"
            "        - alert: ExampleSRE\n"
            "          expr: up == 0\n"
        )

    def test_collects_both_prometheusrule_api_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "coreos.yaml", "monitoring.coreos.com/v1")
            self._write(tmp, "rhobs.yaml", "monitoring.rhobs/v1")
            files, errors = checker._find_prometheusrule_files([Path(tmp)])
            self.assertEqual(errors, [])
            self.assertEqual(
                sorted(p.name for p, _ in files), ["coreos.yaml", "rhobs.yaml"]
            )

    def test_ignores_other_api_groups_and_other_kinds(self):
        """Membership is an exact match, not a prefix match."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "unrelated.yaml", "monitoring.example.com/v1")
            self._write(tmp, "rhobs-beta.yaml", "monitoring.rhobs/v1beta1")
            self._write(tmp, "coreos-alpha.yaml", "monitoring.coreos.com/v1alpha1")
            self._write(tmp, "other-kind.yaml", "monitoring.coreos.com/v1",
                        kind="ServiceMonitor")
            files, errors = checker._find_prometheusrule_files([Path(tmp)])
            self.assertEqual(errors, [])
            self.assertEqual(sorted(p.name for p, _ in files), [])


if __name__ == "__main__":
    unittest.main()
