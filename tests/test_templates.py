import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")


def load_template(path):
    import yaml  # PyYAML ships with cfn-lint, which make validate also needs.

    class TemplateLoader(yaml.SafeLoader):
        pass

    # Keep the scalar argument of short-form intrinsics such as !Sub.
    TemplateLoader.add_multi_constructor(
        "!",
        lambda loader, suffix, node: loader.construct_scalar(node)
        if isinstance(node, yaml.ScalarNode)
        else None,
    )
    with open(os.path.join(ROOT, path)) as template:
        # The same steps as yaml.load, on a SafeLoader subclass.
        loader = TemplateLoader(template.read())
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


class ReportingParametersOutputTest(unittest.TestCase):
    def test_names_only_reporting_parameters_and_all_required_ones(self):
        try:
            import yaml  # noqa: F401
        except ModuleNotFoundError:
            self.skipTest("PyYAML is not installed")
        storage = load_template("examples/storage.yaml")
        reporting = load_template("reporting.yaml")
        value = storage["Outputs"]["ReportingParameters"]["Value"]
        keys = re.findall(r"(\w+)=", value)
        parameters = reporting["Parameters"]
        required = {name for name, spec in parameters.items() if "Default" not in spec}
        self.assertEqual(len(keys), len(set(keys)))
        self.assertLessEqual(set(keys), set(parameters))
        self.assertLessEqual(required, set(keys))
        self.assertIn("SecretKmsKeyArn", keys)


class ReportingScopeTemplateTest(unittest.TestCase):
    def setUp(self):
        try:
            import yaml  # noqa: F401
        except ModuleNotFoundError:
            self.skipTest("PyYAML is not installed")
        self.reporting = load_template("reporting.yaml")

    def test_empty_svm_and_volume_mean_the_whole_scope(self):
        parameters = self.reporting["Parameters"]
        for name in ("SvmName", "VolumeName"):
            self.assertEqual("", parameters[name]["Default"])
            pattern = parameters[name]["AllowedPattern"]
            self.assertRegex("", pattern)
            self.assertRegex("files", pattern)
            self.assertNotRegex("x" * 65, pattern)

    def test_rule_rejects_a_volume_without_its_svm(self):
        # The rule as parsed: RuleCondition !Equals [!Ref SvmName, ''],
        # Assertion !Equals [!Ref VolumeName, ''].
        text = open(os.path.join(ROOT, "reporting.yaml")).read()
        rule = re.search(
            r"\n  VolumeNameNeedsSvmName:\n    RuleCondition: (.*)\n    Assertions:\n"
            r"      - Assert: (.*)\n        AssertDescription: (.*)\n",
            text,
        )
        self.assertIsNotNone(rule)
        self.assertEqual("!Equals [!Ref SvmName, '']", rule.group(1))
        self.assertEqual("!Equals [!Ref VolumeName, '']", rule.group(2))
        self.assertIn("Set SvmName", rule.group(3))

    def test_reporter_timeout_leaves_room_for_the_deadline_margin(self):
        function = self.reporting["Resources"]["ReporterFunction"]["Properties"]
        self.assertLessEqual(function["Timeout"], 900)
        self.assertGreaterEqual(function["Timeout"], 300)
        variables = function["Environment"]["Variables"]
        self.assertEqual("SvmName", variables["SVM_NAME"])
        self.assertEqual("VolumeName", variables["VOLUME_NAME"])


if __name__ == "__main__":
    unittest.main()
