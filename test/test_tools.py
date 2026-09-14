#!/usr/bin/env python3
"""
Tests for both tools. Standard library only.

    python3 test/test_tools.py          # or: python3 -m unittest discover test

The example flow doubles as the fixture, so a change that breaks the published
example breaks the build.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import connect_flow_to_drawio as viz          # noqa: E402
import fix_and_validate_flow as fixer          # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "card_management_ivr.json"
CONFIG = ROOT / "arns.json"


def minimal_flow(**overrides):
    flow = {
        "Version": "2019-10-30",
        "StartAction": "a",
        "Metadata": {"ActionMetadata": {
            "a": {"position": {"x": -100, "y": -50}},
            "b": {"position": {"x": 100, "y": 50}},
        }},
        "Actions": [
            {"Identifier": "a", "Type": "MessageParticipant",
             "Parameters": {"Text": "hello"},
             "Transitions": {"NextAction": "b", "Errors": [
                 {"NextAction": "b", "ErrorType": "NoMatchingError"}]}},
            {"Identifier": "b", "Type": "DisconnectParticipant",
             "Parameters": {}, "Transitions": {}},
        ],
    }
    flow.update(overrides)
    return flow


class TestVisualiser(unittest.TestCase):
    def test_example_loads(self):
        flow = viz.load_flow(EXAMPLE)
        self.assertEqual(flow["StartAction"], "set-logging")
        self.assertEqual(len(flow["Actions"]), 31)

    def test_rejects_non_flow_json(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"not": "a flow"}, fh)
        with self.assertRaises(viz.FlowParseError):
            viz.load_flow(fh.name)

    def test_rejects_broken_json(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{oops")
        with self.assertRaises(viz.FlowParseError):
            viz.load_flow(fh.name)

    def test_output_is_well_formed_xml(self):
        xml = viz.build_xml(viz.load_flow(EXAMPLE))
        root = ET.fromstring(xml)
        self.assertEqual(root.tag, "mxfile")

    def test_every_action_becomes_a_node(self):
        flow = viz.load_flow(EXAMPLE)
        root = ET.fromstring(viz.build_xml(flow))
        vertices = [c for c in root.iter("mxCell") if c.get("vertex") == "1"]
        self.assertEqual(len(vertices), len(flow["Actions"]))

    def test_positions_are_normalised_into_view(self):
        # The example uses negative designer coordinates on purpose.
        raw = viz.positions_from_metadata(viz.load_flow(EXAMPLE))
        self.assertLess(min(x for x, _ in raw.values()), 0, "fixture should have negatives")

        root = ET.fromstring(viz.build_xml(viz.load_flow(EXAMPLE)))
        geoms = [g for g in root.iter("mxGeometry") if g.get("x") is not None]
        self.assertTrue(geoms)
        self.assertGreaterEqual(min(int(g.get("x")) for g in geoms), viz.MARGIN)
        self.assertGreaterEqual(min(int(g.get("y")) for g in geoms), viz.MARGIN)

    def test_duplicate_error_edge_is_suppressed(self):
        # Action "a" has NextAction b and an error also pointing at b.
        edges = viz.extract_edges(minimal_flow())
        self.assertEqual(len(edges), 1, "the redundant error edge should be dropped")
        self.assertEqual(edges[0][2], viz.EDGE_SUCCESS)

    def test_distinct_error_edge_is_kept(self):
        flow = minimal_flow()
        flow["Actions"].append({"Identifier": "c", "Type": "DisconnectParticipant",
                                "Parameters": {}, "Transitions": {}})
        flow["Actions"][0]["Transitions"]["Errors"] = [
            {"NextAction": "c", "ErrorType": "NoMatchingError"}]
        edges = viz.extract_edges(flow)
        self.assertEqual(len(edges), 2)
        self.assertIn(viz.EDGE_ERROR, [e[2] for e in edges])

    def test_condition_labels_carry_the_digit(self):
        flow = viz.load_flow(EXAMPLE)
        labels = [label for _, _, style, label in viz.extract_edges(flow)
                  if style == viz.EDGE_CONDITION]
        self.assertIn("1", labels)
        self.assertIn("2", labels)
        self.assertIn("0", labels)

    def test_fallback_grid_when_no_metadata(self):
        flow = minimal_flow(Metadata={})
        root = ET.fromstring(viz.build_xml(flow))
        geoms = [g for g in root.iter("mxGeometry") if g.get("x") is not None]
        self.assertEqual(len(geoms), 2)
        self.assertGreaterEqual(min(int(g.get("x")) for g in geoms), viz.MARGIN)

    def test_dangling_edge_is_not_drawn(self):
        flow = minimal_flow()
        flow["Actions"][0]["Transitions"]["NextAction"] = "does-not-exist"
        flow["Actions"][0]["Transitions"].pop("Errors")
        root = ET.fromstring(viz.build_xml(flow))
        self.assertEqual(len([c for c in root.iter("mxCell") if c.get("edge") == "1"]), 0)

    def test_lambda_label_shows_the_function_name(self):
        label = viz.action_label({
            "Type": "InvokeLambdaFunction",
            "Parameters": {"LambdaFunctionARN":
                           "arn:aws:lambda:eu-west-2:1234:function:ani-lookup"},
        })
        self.assertIn("ani-lookup", label)

    def test_cli_writes_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "flow.drawio"
            rc = viz.main(["-i", str(EXAMPLE), "-o", str(out), "--quiet"])
            self.assertEqual(rc, 0)
            self.assertTrue(out.exists() and out.stat().st_size > 1000)


class TestRepair(unittest.TestCase):
    def test_unquotes_boolean_strings(self):
        text, changes = fixer.repair_text('{"Enabled": "true", "StoreInput": "false"}')
        self.assertIn('"Enabled": true', text)
        self.assertIn('"StoreInput": false', text)
        self.assertEqual(len(changes), 2)

    def test_leaves_real_booleans_alone(self):
        text, changes = fixer.repair_text('{"Enabled": true}')
        self.assertEqual(text, '{"Enabled": true}')
        self.assertEqual(changes, [])

    def test_normalises_analytics_language(self):
        text, changes = fixer.repair_text('{"AnalyticsLanguage": "EN_US"}')
        self.assertIn('"AnalyticsLanguage": "en-US"', text)
        self.assertEqual(len(changes), 1)

    def test_does_not_touch_unrelated_strings(self):
        original = '{"Text": "Press 1 for true service"}'
        text, _ = fixer.repair_text(original)
        self.assertEqual(text, original)


class TestSubstitution(unittest.TestCase):
    def test_longest_placeholder_replaced_first(self):
        subs = fixer.build_substitutions({"ID": "short", "ID_LONG": "long"})
        self.assertEqual(subs[0][0], "ID_LONG")

    def test_underscore_keys_are_notes_not_placeholders(self):
        subs = fixer.build_substitutions({"_comment": "hi", "REGION": "eu-west-2"})
        self.assertEqual([k for k, _ in subs], ["REGION"])

    def test_lambdas_are_included(self):
        subs = fixer.build_substitutions({"LAMBDAS": {"PH_X": "real-x"}})
        self.assertIn(("PH_X", "real-x"), subs)

    def test_substitution_counts_occurrences(self):
        text, applied, unused = fixer.substitute(
            "a REGION b REGION c", [("REGION", "eu-west-2"), ("NOPE", "x")])
        self.assertEqual(text, "a eu-west-2 b eu-west-2 c")
        self.assertEqual(applied, [("REGION", "eu-west-2", 2)])
        self.assertEqual(unused, ["NOPE"])

    def test_connect_vocabulary_is_not_flagged_as_a_placeholder(self):
        leftovers = fixer.find_remaining_placeholders(
            '{"ErrorType": "NO_MATCHING_CONDITION", "s": "ALREADY_BLOCKED"}')
        self.assertEqual(leftovers, [])

    def test_real_placeholder_is_flagged(self):
        self.assertIn("PLACEHOLDER_ANI_LOOKUP",
                      fixer.find_remaining_placeholders('{"x": "PLACEHOLDER_ANI_LOOKUP"}'))


class TestValidation(unittest.TestCase):
    def test_example_is_valid(self):
        errors, warnings, stats = fixer.validate(json.loads(EXAMPLE.read_text()))
        self.assertEqual(errors, [], f"example flow should validate cleanly: {errors}")
        self.assertEqual(stats["actions"], 31)
        self.assertEqual(stats["reachable"], 31, "every action should be reachable")

    def test_dangling_reference_is_an_error(self):
        flow = minimal_flow()
        flow["Actions"][0]["Transitions"]["NextAction"] = "ghost"
        errors, _, _ = fixer.validate(flow)
        self.assertTrue(any("ghost" in e for e in errors))

    def test_missing_start_action_is_an_error(self):
        flow = minimal_flow()
        del flow["StartAction"]
        errors, _, _ = fixer.validate(flow)
        self.assertTrue(any("StartAction" in e for e in errors))

    def test_start_action_not_in_actions_is_an_error(self):
        errors, _, _ = fixer.validate(minimal_flow(StartAction="nope"))
        self.assertTrue(any("nope" in e for e in errors))

    def test_duplicate_identifier_is_an_error(self):
        flow = minimal_flow()
        flow["Actions"].append(dict(flow["Actions"][0]))
        errors, _, _ = fixer.validate(flow)
        self.assertTrue(any("duplicate" in e for e in errors))

    def test_unreachable_action_is_a_warning_not_an_error(self):
        flow = minimal_flow()
        flow["Actions"].append({"Identifier": "orphan", "Type": "MessageParticipant",
                                "Parameters": {}, "Transitions": {"NextAction": "b"}})
        errors, warnings, _ = fixer.validate(flow)
        self.assertEqual(errors, [])
        self.assertTrue(any("orphan" in w for w in warnings))

    def test_terminal_block_without_transitions_is_fine(self):
        _, warnings, _ = fixer.validate(minimal_flow())
        self.assertFalse(any("Disconnect" in w for w in warnings))

    def test_missing_actions_key(self):
        errors, _, _ = fixer.validate({"StartAction": "a"})
        self.assertTrue(errors)


class TestPipeline(unittest.TestCase):
    def test_full_pipeline_on_the_example(self):
        raw = EXAMPLE.read_text()
        cfg = json.loads(CONFIG.read_text())
        result = fixer.process(raw, cfg)

        self.assertEqual(result["errors"], [])
        self.assertEqual(result["leftovers"], [], "config should clear every placeholder")
        self.assertEqual(result["unused"], [], "every config key should be used")
        self.assertNotIn("PLACEHOLDER_", result["text"])
        self.assertIn("ani-lookup", result["text"])
        self.assertIn("eu-west-2", result["text"])

    def test_output_is_still_a_valid_flow(self):
        result = fixer.process(EXAMPLE.read_text(), json.loads(CONFIG.read_text()))
        reparsed = json.loads(result["text"])
        self.assertEqual(len(reparsed["Actions"]), 31)

    def test_refuses_to_write_an_invalid_flow(self):
        broken = minimal_flow()
        broken["Actions"][0]["Transitions"]["NextAction"] = "ghost"
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "broken.json"
            out = Path(tmp) / "out.json"
            src.write_text(json.dumps(broken))
            rc = fixer.main(["-i", str(src), "-o", str(out), "--quiet"])
            self.assertEqual(rc, 1)
            self.assertFalse(out.exists(), "an invalid flow must not be written")

    def test_cli_exit_zero_on_valid_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ready.json"
            rc = fixer.main(["-i", str(EXAMPLE), "-c", str(CONFIG), "-o", str(out), "--quiet"])
            self.assertEqual(rc, 0)
            self.assertTrue(out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
