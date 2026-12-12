"""
Unit tests for HedNWBValidator class.
"""

import os
import tempfile
import unittest
from unittest.mock import PropertyMock, patch

import numpy as np
import pandas as pd
from hdmf.common import MeaningsTable
from hed.errors import ErrorContext, ErrorHandler, ErrorSeverity, get_printable_issue_string
from pynwb.core import DynamicTable, VectorData
from pynwb.event import EventsTable, TimestampVectorData

from ndx_hed import HedDurationVector, HedLabMetaData, HedTags, HedValueVector
from ndx_hed.utils import hed_nwb_validator
from ndx_hed.utils.bids2nwb import get_events_table
from ndx_hed.utils.hed_nwb_validator import ASSEMBLE_ALL, ASSEMBLE_EVENTS, NO_ASSEMBLY, HedNWBValidator


class TestHedNWBValidatorInit(unittest.TestCase):
    """Test class for HedNWBValidator initialization and basic properties."""

    def setUp(self):
        """Set up test data."""
        # Create HED lab metadata with a basic schema
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")

    def test_hed_validator_init(self):
        """Test HedNWBValidator initialization."""
        # Test valid initialization
        validator = HedNWBValidator(self.hed_metadata)
        self.assertIsInstance(validator, HedNWBValidator)
        self.assertEqual(validator.def_dict, self.hed_metadata.get_definition_dict())
        self.assertIsNotNone(validator.hed_schema)
        # Note: definitions can be None if no definitions were provided

        # Test invalid initialization - not HedLabMetaData instance
        with self.assertRaises(ValueError) as cm:
            HedNWBValidator("invalid_metadata")
        self.assertIn("must be an instance of HedLabMetaData", str(cm.exception))

        # Test with None
        with self.assertRaises(ValueError) as cm:
            HedNWBValidator(None)
        self.assertIn("must be an instance of HedLabMetaData", str(cm.exception))

    def test_hed_validator_init_invalid_schema_version(self):
        """Test that HedLabMetaData raises ValueError for invalid schema version."""
        # This tests that HedLabMetaData itself validates the schema during construction
        with self.assertRaises(ValueError) as cm:
            HedLabMetaData(hed_schema_version="99.99.99")
        self.assertIn("Failed to load HED schema version", str(cm.exception))

    def test_hed_schema_property(self):
        """Test hed_schema property."""
        validator = HedNWBValidator(self.hed_metadata)
        # Should create schema on first access
        schema = validator.hed_schema
        self.assertIsNotNone(schema)

        # Should return same schema on subsequent calls
        schema2 = validator.hed_schema
        self.assertIs(schema, schema2)


class TestValidateHedTagsVector(unittest.TestCase):
    """Test class for validating HedTags vectors."""

    def setUp(self):
        """Set up test data."""
        # Create HED lab metadata with a basic schema
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")

        # Create HedNWBValidator instance
        self.validator = HedNWBValidator(self.hed_metadata)

        # Create test HedTags with valid and invalid tags
        self.valid_tags = HedTags(data=["Sensory-event", "Visual-presentation", "Item", "Agent-action", "Red"])

        self.invalid_tags = HedTags(
            data=[
                "InvalidTag123",
                "NonExistentEvent",
                "BadTag/WithSlash",
                "Sensory-event",  # This one is valid
                "",  # Empty string should be skipped
            ]
        )

        self.mixed_tags = HedTags(
            data=["Sensory-event", "InvalidTag456", "Visual-presentation", "n/a", "AnotherBadTag"]  # Should be skipped
        )

    def test_validate_vector_valid_tags(self):
        """Test validate_vector with valid HED tags."""
        issues = self.validator.validate_vector(self.valid_tags)

        # Should have no issues for valid tags
        self.assertIsInstance(issues, list)
        # Note: We expect this might fail initially until HED tags are corrected
        # If there are issues, they should be validation errors, not exceptions

    def test_validate_vector_invalid_tags(self):
        """Test validate_vector with invalid HED tags."""
        issues = self.validator.validate_vector(self.invalid_tags)

        # Should have issues for invalid tags
        self.assertIsInstance(issues, list)
        # We expect some issues since we have invalid tags
        # Note: Exact count may vary based on actual HED schema validation

    def test_validate_vector_mixed_tags(self):
        """Test validate_vector with mixed valid/invalid HED tags."""
        issues = self.validator.validate_vector(self.mixed_tags)

        # Should have some issues for the invalid tags
        self.assertIsInstance(issues, list)
        # Should have fewer issues than all invalid tags

    def test_validate_vector_with_custom_error_handler(self):
        """Test validate_vector with custom error handler."""
        error_handler = ErrorHandler(check_for_warnings=True)
        issues = self.validator.validate_vector(self.invalid_tags, error_handler)

        self.assertIsInstance(issues, list)

    def test_validate_vector_none_input(self):
        """Test validate_vector with None input."""
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_vector(None)
        self.assertIn("not a valid HedTags instance", str(cm.exception))

    def test_validate_vector_invalid_type(self):
        """Test validate_vector with invalid type input."""
        invalid_input = VectorData(name="test", description="test", data=["test"])
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_vector(invalid_input)
        self.assertIn("not a valid HedTags instance", str(cm.exception))

    def test_validate_vector_empty_tags(self):
        """Test validate_vector with empty HED tags."""
        empty_tags = HedTags(data=[])
        issues = self.validator.validate_vector(empty_tags)

        # Should return empty list for empty tags
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)

    def test_validate_vector_only_skippable_values(self):
        """Test validate_vector with only skippable values (None, empty, n/a)."""
        skippable_tags = HedTags(data=[None, "", "n/a", ""])
        issues = self.validator.validate_vector(skippable_tags)

        # Should return empty list since all values are skipped
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)


class TestValidateTable(unittest.TestCase):
    """Test class for validate_table: the assembled pipeline on a DynamicTable."""

    def setUp(self):
        """Set up a validator with two definitions, one of them a value definition."""
        self.hed_metadata = HedLabMetaData(
            hed_schema_version="8.5.0", definitions="(Definition/Blink, (Blink)), (Definition/Acc/#, (Age/# s, Red))"
        )
        self.validator = HedNWBValidator(self.hed_metadata)

    @staticmethod
    def _table(name, hed, extra_columns=()):
        """A DynamicTable with a data column, a HED column holding hed, and any extra columns."""
        columns = [VectorData(name="data", description="Test data", data=list(range(len(hed)))), HedTags(data=hed)]
        columns.extend(extra_columns)
        return DynamicTable(name=name, description=f"Table {name}", columns=columns)

    @staticmethod
    def _categorical_table(name, values, levels, level_hed):
        """A DynamicTable with a categorical column annotated by a MeaningsTable holding level_hed."""
        table = DynamicTable(
            name=name, description=f"Table {name}", columns=[VectorData(name="condition", description="c", data=values)]
        )
        meanings = MeaningsTable(target=table["condition"], description="Condition meanings")
        for level in levels:
            meanings.add_row(value=level, meaning=f"Condition {level}")
        meanings.add_column(name="HED", description="HED for the levels", col_cls=HedTags, data=level_hed)
        table.add_meanings_table(meanings)
        return table

    @staticmethod
    def _summary(issues):
        return sorted((issue["code"], issue.get("ec_column") or "", issue.get("ec_row", -1)) for issue in issues)

    def test_validate_table_valid_table(self):
        """Test that a table whose HED column holds only valid annotations has no issues."""
        table = self._table("valid", ["Sensory-event", "Visual-presentation", "Item", "Agent-action", "Red"])
        self.assertEqual(self.validator.validate_table(table), [])

    def test_validate_table_reports_table_row_index(self):
        """Test that each bad cell is reported once, at its table row index, with the table and column context."""
        table = self._table("invalid", ["InvalidTag123", "Sensory-event", "", "n/a", "NonExistentEvent"])
        issues = self.validator.validate_table(table)

        self.assertEqual(self._summary(issues), [("TAG_INVALID", "HED", 0), ("TAG_INVALID", "HED", 4)])
        for issue in issues:
            self.assertEqual(issue["ec_table_name"], "invalid")
            self.assertNotIn("ec_filename", issue)
        self.assertIn("Errors in table 'invalid'", get_printable_issue_string(issues))

    def test_validate_table_no_hed_table_is_not_read(self):
        """Test that a table without any HED returns no issues and is never converted to a dataframe."""
        table = DynamicTable(
            name="units",
            description="Table without HED",
            columns=[VectorData(name="data", description="Test data", data=[1, 2, 3])],
        )
        with patch.object(DynamicTable, "to_dataframe", side_effect=AssertionError("the table was read")):
            self.assertEqual(self.validator.validate_table(table), [])

    def test_validate_table_none_input(self):
        """Test validate_table with None input."""
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_table(None)
        self.assertIn("not a valid DynamicTable instance", str(cm.exception))

    def test_validate_table_invalid_type(self):
        """Test validate_table with invalid type input."""
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_table("not a table")
        self.assertIn("not a valid DynamicTable instance", str(cm.exception))

    def test_validate_table_refuses_meanings_table(self):
        """Test that a MeaningsTable is refused: its HED is validated with the table it annotates."""
        table = self._categorical_table("trials", ["a", "b"], ["a", "b"], ["Sensory-event", "Red"])
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_table(table.get_meanings_for_column("condition"))
        self.assertIn("MeaningsTable", str(cm.exception))
        self.assertIn("annotates", str(cm.exception))

    def test_validate_table_categorical_hed_is_a_sidecar_issue(self):
        """Test that bad categorical HED is reported once, on the level, and stops the table before the rows."""
        table = self._categorical_table("trials", ["a", "b", "a", "b"], ["a", "b"], ["Sensory-event", "InvalidTagXYZ"])
        issues = self.validator.validate_table(table)

        self.assertEqual([issue["code"] for issue in issues], ["TAG_INVALID"])
        self.assertEqual(issues[0]["ec_table_name"], "trials")
        self.assertEqual(issues[0]["ec_sidecarColumnName"], "condition")
        self.assertEqual(issues[0]["ec_sidecarKeyName"], "b")
        self.assertNotIn("ec_row", issues[0])

    def test_validate_table_sidecar_error_stops_the_table(self):
        """Test that a bad value template stops validation before the HED column's own errors are reported."""
        template = HedValueVector(name="rt", description="Reaction time", data=[0.5, 0.6], hed="InvalidValueTag/#")
        table = self._table("trials", ["InvalidTag123", "Sensory-event"], [template])
        issues = self.validator.validate_table(table)

        self.assertGreater(len(issues), 0)
        self.assertTrue(all(issue.get("ec_sidecarColumnName") == "rt" for issue in issues), issues)
        self.assertTrue(all("ec_row" not in issue for issue in issues), issues)

    def test_validate_table_definitions_reach_hedtools(self):
        """Test that Def/ references resolve against the HedLabMetaData definitions, and fail without them."""
        table = self._table("defs", ["Def/Blink", "Def/Acc/1.5"])
        self.assertEqual(self.validator.validate_table(table), [])

        no_defs = HedNWBValidator(HedLabMetaData(hed_schema_version="8.5.0"))
        codes = [issue["code"] for issue in no_defs.validate_table(table)]
        self.assertEqual(codes, ["DEF_INVALID", "DEF_INVALID"])

    def test_validate_table_temporal_checks_need_the_rows(self):
        """Test that an Offset without its Onset is reported only when the rows are assembled."""
        events_df = pd.DataFrame({"onset": [1.0, 2.0], "HED": ["(Def/Blink, Offset)", "Sensory-event"]})
        events = get_events_table("events", "Events", events_df, {"categorical": {}, "value": {}})

        for assemble in (ASSEMBLE_EVENTS, ASSEMBLE_ALL):
            assembled = self.validator.validate_table(events, assemble=assemble)
            self.assertEqual([issue["code"] for issue in assembled], ["TEMPORAL_TAG_ERROR"], assemble)
            self.assertEqual(assembled[0]["ec_row"], 0)
        self.assertEqual(self.validator.validate_table(events), [])  # NO_ASSEMBLY is the default

    def test_validate_table_within_row_checks_need_assembly(self):
        """Test that a tag repeated between the HED column and the categorical HED of the same row needs assembly."""
        table = self._categorical_table("trials", ["a", "b"], ["a", "b"], ["Sensory-event", "Green"])
        table.add_column(name="HED", description="HED", col_cls=HedTags, data=["Sensory-event", "Red"])

        assembled = self.validator.validate_table(table, assemble=ASSEMBLE_ALL)
        self.assertEqual([(issue["code"], issue["ec_row"]) for issue in assembled], [("TAG_EXPRESSION_REPEATED", 0)])
        self.assertEqual(self.validator.validate_table(table), [])  # NO_ASSEMBLY is the default
        # The table has no onset column, so ASSEMBLE_EVENTS leaves it column by column.
        self.assertEqual(self.validator.validate_table(table, assemble=ASSEMBLE_EVENTS), [])

    def test_validate_table_sidecar_warnings_reported_once(self):
        """Test that a categorical-level warning is reported once per level, used or unused, in both modes."""
        table = self._categorical_table(
            "trials", ["a", "a", "b"], ["a", "b", "c"], ["Item/Extended-a", "Sensory-event", "Item/Extended-c"]
        )

        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            issues = self.validator.validate_table(table, ErrorHandler(check_for_warnings=True), assemble=assemble)
            self.assertEqual(
                sorted((i["code"], i["ec_sidecarKeyName"]) for i in issues),
                [("TAG_EXTENDED", "a"), ("TAG_EXTENDED", "c")],
                f"assemble={assemble}: {issues}",
            )
            self.assertTrue(all("ec_row" not in i for i in issues), f"assemble={assemble}")

    def test_validate_table_warnings_only_with_a_warning_handler(self):
        """Test that a warning is dropped by the default handler and kept by one that checks for warnings."""
        table = self._table("extended", ["Item/MyThing"])
        self.assertEqual(self.validator.validate_table(table), [])
        issues = self.validator.validate_table(table, ErrorHandler(check_for_warnings=True))
        self.assertEqual([issue["code"] for issue in issues], ["TAG_EXTENDED"])

    def test_validate_table_matches_validate_file(self):
        """Test that validate_file reports, table by table, exactly what validate_table reports for each."""
        from datetime import datetime, timezone

        from pynwb import NWBFile

        nwbfile = NWBFile(
            session_description="d", identifier="file_001", session_start_time=datetime(2024, 1, 1, tzinfo=timezone.utc)
        )
        nwbfile.add_lab_meta_data(self.hed_metadata)
        first = self._table("first", ["InvalidTag123", "Sensory-event"])
        second = self._categorical_table("second", ["a", "b"], ["a", "b"], ["Sensory-event", "InvalidTagXYZ"])
        nwbfile.add_acquisition(first)
        nwbfile.add_acquisition(second)

        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            from_file = self.validator.validate_file(nwbfile, assemble=assemble)
            per_table = self.validator.validate_table(first, assemble=assemble) + self.validator.validate_table(
                second, assemble=assemble
            )
            self.assertEqual(self._summary(from_file), self._summary(per_table))
            self.assertTrue(all(issue["ec_filename"] == "file_001" for issue in from_file))
            self.assertEqual({issue["ec_table_name"] for issue in from_file}, {"first", "second"})

    def test_validate_table_restores_context_after_exception(self):
        """Test that a failure while converting the table leaves a caller-provided ErrorHandler's context as it was."""
        error_handler = ErrorHandler(check_for_warnings=False)
        error_handler.push_error_context(ErrorContext.FILE_NAME, "caller_context")
        table = self._table("invalid", ["InvalidTag123"])

        with patch.object(hed_nwb_validator, "get_json_hed_dict", side_effect=TypeError("conversion failed")):
            with self.assertRaises(TypeError):
                self.validator.validate_table(table, error_handler)

        self.assertEqual(error_handler.error_context, [(ErrorContext.FILE_NAME, "caller_context")])


class TestValidateTableNoAssembly(unittest.TestCase):
    """Test class for validate_table(assemble=NO_ASSEMBLY): each distinct annotation once, no row assembly."""

    def setUp(self):
        self.validator = HedNWBValidator(HedLabMetaData(hed_schema_version="8.5.0"))

    def test_hed_column_distinct_strings_reported_once_with_row_count(self):
        """Test that a repeated bad annotation is one issue at its first row carrying the number of rows."""
        hed = ["InvalidTagXYZ", "Sensory-event", "InvalidTagXYZ", "n/a", "InvalidTagXYZ", ""]
        table = DynamicTable(name="events", description="d", columns=[HedTags(data=hed)])

        collapsed = self.validator.validate_table(table, assemble=NO_ASSEMBLY)
        self.assertEqual(len(collapsed), 1)
        self.assertEqual(collapsed[0]["code"], "TAG_INVALID")
        self.assertEqual(collapsed[0]["ec_column"], "HED")
        self.assertEqual(collapsed[0]["ec_row"], 0)
        self.assertEqual(collapsed[0]["row_count"], 3)
        self.assertEqual(collapsed[0]["ec_table_name"], "events")

        # The assembled path reports the same: hedtools validates the HED column by distinct string too.
        assembled = self.validator.validate_table(table)
        self.assertEqual([(issue["ec_row"], issue["row_count"]) for issue in assembled], [(0, 3)])

    def test_categorical_value_without_a_level_in_both_modes(self):
        """Test that a value the MeaningsTable does not annotate is the same warning in both modes."""
        table = DynamicTable(
            name="trials",
            description="d",
            columns=[VectorData(name="condition", description="c", data=["a", "b", "c"])],
        )
        meanings = MeaningsTable(target=table["condition"], description="m")
        meanings.add_row(value="a", meaning="A")
        meanings.add_row(value="b", meaning="B")
        meanings.add_column(name="HED", description="h", col_cls=HedTags, data=["Sensory-event", "Green"])
        table.add_meanings_table(meanings)

        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            issues = self.validator.validate_table(table, ErrorHandler(check_for_warnings=True), assemble=assemble)
            self.assertEqual([issue["code"] for issue in issues], ["SIDECAR_KEY_MISSING"], f"assemble={assemble}")
            self.assertEqual(issues[0]["ec_column"], "condition")
            self.assertIn("'c'", issues[0]["message"])
            self.assertEqual(self.validator.validate_table(table, assemble=assemble), [])  # a warning only

    def test_printable_issue_string_accepts_row_count(self):
        """Test that the extra row_count key does not break hedtools' issue printing."""
        table = DynamicTable(name="events", description="d", columns=[HedTags(data=["InvalidTagXYZ"] * 3)])
        issues = self.validator.validate_table(table, assemble=NO_ASSEMBLY)
        self.assertIn("Errors in table 'events'", get_printable_issue_string(issues))


class TestAssemblyModes(unittest.TestCase):
    """Test the three values of assemble: NO_ASSEMBLY, ASSEMBLE_EVENTS (tables with an onset column), ASSEMBLE_ALL."""

    def setUp(self):
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0", definitions="(Definition/Blink, (Blink))")
        self.validator = HedNWBValidator(self.hed_metadata)

    @staticmethod
    def _events():
        """An EventsTable whose first row has an Offset without its Onset: an error only when the rows are joined."""
        events_df = pd.DataFrame({"onset": [1.0, 2.0], "HED": ["(Def/Blink, Offset)", "Sensory-event"]})
        return get_events_table("events", "Events", events_df, {"categorical": {}, "value": {}})

    @staticmethod
    def _trials():
        """The trials table of issue #211: two value columns whose templates share tags. A row is not one event,
        so the shared tags are an error (TAG_EXPRESSION_REPEATED) only when the row is joined."""
        return DynamicTable(
            name="trials",
            description="Trials",
            columns=[
                HedValueVector(
                    name="target_time",
                    description="Target onset",
                    data=[1.5, 3.5],
                    hed="Sensory-event, Visual-presentation, Cue, Time-value/# s",
                ),
                HedValueVector(
                    name="reward_time",
                    description="Reward onset",
                    data=[2.0, 4.0],
                    hed="Sensory-event, Gustatory-presentation, Reward, Time-value/# s",
                ),
            ],
        )

    def _nwbfile(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from pynwb import NWBFile

        nwbfile = NWBFile(
            session_description="Assembly modes",
            identifier="assembly_modes",
            session_start_time=datetime(2024, 1, 1, tzinfo=ZoneInfo("US/Pacific")),
        )
        nwbfile.add_lab_meta_data(self.hed_metadata)
        nwbfile.add_acquisition(self._events())
        nwbfile.add_acquisition(self._trials())
        return nwbfile

    @staticmethod
    def _by_table(issues):
        return sorted({(issue["ec_table_name"], issue["code"]) for issue in issues})

    def test_constants_are_the_strings(self):
        """Test that the exported constants are the strings the argument takes."""
        self.assertEqual(
            (NO_ASSEMBLY, ASSEMBLE_EVENTS, ASSEMBLE_ALL), ("no_assembly", "assemble_events", "assemble_all")
        )
        self.assertTrue({"NO_ASSEMBLY", "ASSEMBLE_EVENTS", "ASSEMBLE_ALL"} <= set(hed_nwb_validator.__all__))

    def test_validate_file_each_mode(self):
        """Test a file with an EventsTable and a trials table under each mode."""
        nwbfile = self._nwbfile()
        expected = {
            NO_ASSEMBLY: [],
            ASSEMBLE_EVENTS: [("events", "TEMPORAL_TAG_ERROR")],
            ASSEMBLE_ALL: [("events", "TEMPORAL_TAG_ERROR"), ("trials", "TAG_EXPRESSION_REPEATED")],
        }
        for assemble, tables in expected.items():
            with self.subTest(assemble=assemble):
                self.assertEqual(self._by_table(self.validator.validate_file(nwbfile, assemble=assemble)), tables)
        self.assertEqual(self.validator.validate_file(nwbfile), [])  # NO_ASSEMBLY is the default

    def test_validate_table_trials_of_issue_211(self):
        """Test that the trials table of issue #211 passes unless every table is assembled."""
        trials = self._trials()
        self.assertEqual(self.validator.validate_table(trials), [])
        self.assertEqual(self.validator.validate_table(trials, assemble=ASSEMBLE_EVENTS), [])
        codes = {issue["code"] for issue in self.validator.validate_table(trials, assemble=ASSEMBLE_ALL)}
        self.assertEqual(codes, {"TAG_EXPRESSION_REPEATED"})

    def test_assemble_events_uses_the_bids_onset_name(self):
        """Test that ASSEMBLE_EVENTS joins a plain DynamicTable with a column named onset, as an EventsTable."""
        table = DynamicTable(
            name="timeline",
            description="A plain table with an onset column",
            columns=[
                VectorData(name="onset", description="Onsets", data=[1.0, 2.0]),
                HedTags(data=["(Def/Blink, Offset)", "Sensory-event"]),
            ],
        )
        codes = [issue["code"] for issue in self.validator.validate_table(table, assemble=ASSEMBLE_EVENTS)]
        self.assertEqual(codes, ["TEMPORAL_TAG_ERROR"])
        self.assertEqual(self.validator.validate_table(table), [])

    def test_invalid_modes_raise(self):
        """Test that True, False, and any value other than the three strings raise ValueError."""
        nwbfile = self._nwbfile()
        trials = nwbfile.acquisition["trials"]
        for assemble in (True, False, None, 1, "assemble", "ASSEMBLE_ALL", ""):
            with self.subTest(assemble=assemble):
                with self.assertRaisesRegex(ValueError, "assemble must be one of 'no_assembly'"):
                    self.validator.validate_table(trials, assemble=assemble)
                with self.assertRaisesRegex(ValueError, "assemble must be one of 'no_assembly'"):
                    self.validator.validate_file(nwbfile, assemble=assemble)


class TestStructuralRules(unittest.TestCase):
    """Test class for the structural rules validate_table reports before converting a table."""

    def setUp(self):
        self.validator = HedNWBValidator(HedLabMetaData(hed_schema_version="8.5.0"))

    @staticmethod
    def _table_with_meanings(extra_meanings_column):
        table = DynamicTable(
            name="trials", description="d", columns=[VectorData(name="condition", description="c", data=["a", "b"])]
        )
        meanings = MeaningsTable(target=table["condition"], description="m")
        meanings.add_row(value="a", meaning="A")
        meanings.add_row(value="b", meaning="B")
        meanings.add_column(**extra_meanings_column)
        table.add_meanings_table(meanings)
        return table

    def test_vector_data_named_hed_in_table(self):
        """Test that a VectorData named HED is HED_COLUMN_TYPE_INVALID and stops the table."""
        table = DynamicTable(
            name="events",
            description="d",
            columns=[
                VectorData(name="HED", description="not a HedTags", data=["Sensory-event", "InvalidTag123"]),
                HedValueVector(name="rt", description="r", data=[0.5, 0.6], hed="InvalidValueTag/#"),
            ],
        )
        issues = self.validator.validate_table(table)
        self.assertEqual([issue["code"] for issue in issues], ["HED_COLUMN_TYPE_INVALID"])
        self.assertEqual(issues[0]["ec_table_name"], "events")
        self.assertEqual(issues[0]["severity"], ErrorSeverity.ERROR)
        self.assertIn("VectorData", issues[0]["message"])
        self.assertIn("HED_COLUMN_TYPE_INVALID", get_printable_issue_string(issues))

    def test_hed_value_vector_named_hed_in_table(self):
        """Test that a HedValueVector named HED is HED_COLUMN_TYPE_INVALID."""
        table = DynamicTable(
            name="events",
            description="d",
            columns=[HedValueVector(name="HED", description="template", data=[1, 2], hed="Label/#")],
        )
        issues = self.validator.validate_table(table)
        self.assertEqual([issue["code"] for issue in issues], ["HED_COLUMN_TYPE_INVALID"])
        self.assertIn("HedValueVector", issues[0]["message"])

    def test_vector_data_named_hed_in_meanings_table(self):
        """Test that a VectorData named HED inside a MeaningsTable is reported against the MeaningsTable."""
        table = self._table_with_meanings({
            "name": "HED",
            "description": "not a HedTags",
            "data": ["Sensory-event", "Red"],
        })
        issues = self.validator.validate_table(table)
        self.assertEqual([issue["code"] for issue in issues], ["HED_COLUMN_TYPE_INVALID"])
        self.assertIn("condition_meanings", issues[0]["message"])
        self.assertEqual(issues[0]["ec_table_name"], "trials")

    def test_hed_value_vector_in_meanings_table(self):
        """Test that a HedValueVector in a MeaningsTable is MEANINGS_VALUE_VECTOR_INVALID, an issue, not an exception."""
        table = self._table_with_meanings({
            "name": "bad_template",
            "description": "not allowed",
            "col_cls": HedValueVector,
            "data": [1, 2],
            "hed": "Parameter-value/#",
        })
        issues = self.validator.validate_table(table)
        self.assertEqual([issue["code"] for issue in issues], ["MEANINGS_VALUE_VECTOR_INVALID"])
        self.assertIn("bad_template", issues[0]["message"])
        self.assertIn("condition_meanings", issues[0]["message"])

    @staticmethod
    def _table_with_onset_clash(timestamp_cls, hed=True):
        columns = [
            timestamp_cls(name="timestamp", description="t", data=[0.0, 1.0]),
            VectorData(name="onset", description="o", data=["a", "b"]),
        ]
        if hed:
            columns.append(HedTags(data=["Sensory-event", "InvalidTag123"]))
        return DynamicTable(name="events", description="d", columns=columns)

    def test_onset_next_to_timestamp_is_tabular_invalid(self):
        """Test that a column named onset next to the TimestampVectorData timestamp is TABULAR_INVALID and stops.

        hedtools reports the repeat through the column source, which gives the BIDS names (timestamp as onset).
        """
        table = self._table_with_onset_clash(TimestampVectorData)
        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            issues = self.validator.validate_table(table, assemble=assemble)
            self.assertEqual([issue["code"] for issue in issues], ["TABULAR_INVALID"])
            self.assertEqual(issues[0]["ec_table_name"], "events")
            self.assertEqual(issues[0]["ec_column"], "onset")
            self.assertEqual(issues[0]["severity"], ErrorSeverity.ERROR)
            self.assertIn("'onset'", issues[0]["message"])
        self.assertIn("TABULAR_INVALID", get_printable_issue_string(issues))

    def test_onset_clash_in_table_without_hed_is_not_reported(self):
        """Test that a table without HED is not reported for the onset clash, since it is never converted."""
        table = self._table_with_onset_clash(TimestampVectorData, hed=False)
        self.assertEqual(self.validator.validate_table(table), [])

    def test_onset_next_to_plain_timestamp_column_is_valid(self):
        """Test that a column named timestamp that is not a TimestampVectorData keeps its name, so onset is no repeat."""
        issues = self.validator.validate_table(self._table_with_onset_clash(VectorData))
        self.assertEqual([issue["code"] for issue in issues], ["TAG_INVALID"])

    def test_validate_file_continues_with_the_other_tables(self):
        """Test that a structural issue in one table does not stop validate_file from validating the others."""
        from datetime import datetime, timezone

        from pynwb import NWBFile

        nwbfile = NWBFile(
            session_description="d", identifier="file_002", session_start_time=datetime(2024, 1, 1, tzinfo=timezone.utc)
        )
        nwbfile.add_lab_meta_data(self.validator.hed_metadata)
        nwbfile.add_acquisition(
            DynamicTable(
                name="bad_shape",
                description="d",
                columns=[VectorData(name="HED", description="not a HedTags", data=["Sensory-event"])],
            )
        )
        nwbfile.add_acquisition(
            DynamicTable(name="bad_tag", description="d", columns=[HedTags(data=["InvalidTag123"])])
        )

        issues = self.validator.validate_file(nwbfile)
        self.assertEqual(
            sorted((issue["code"], issue["ec_table_name"]) for issue in issues),
            [("HED_COLUMN_TYPE_INVALID", "bad_shape"), ("TAG_INVALID", "bad_tag")],
        )


class TestColumnNameAndValueRules(unittest.TestCase):
    """Test the specification 4.0.0 rules that hedtools applies to NWB tables through the column source:
    padded and blank column names (TABULAR_INVALID), padded values in annotated columns (TABULAR_INVALID),
    and padded keys under HED in a categorical annotation (SIDECAR_INVALID)."""

    def setUp(self):
        self.validator = HedNWBValidator(HedLabMetaData(hed_schema_version="8.5.0"))

    def _codes(self, table, assemble=ASSEMBLE_ALL):
        return [issue["code"] for issue in self.validator.validate_table(table, assemble=assemble)]

    @staticmethod
    def _table(*columns):
        return DynamicTable(name="events", description="d", columns=list(columns))

    @staticmethod
    def _categorical_table(data, keys=("go", "stop")):
        table = DynamicTable(
            name="trials", description="d", columns=[VectorData(name="condition", description="c", data=list(data))]
        )
        meanings = MeaningsTable(target=table["condition"], description="m")
        for key in keys:
            meanings.add_row(value=key, meaning=f"The {key} trials")
        meanings.add_column(
            name="HED", description="h", col_cls=HedTags, data=["Experimental-trial", "Agent-action"][: len(keys)]
        )
        table.add_meanings_table(meanings)
        return table

    def test_padded_and_blank_column_names(self):
        """Test that a padded or a blank column name is TABULAR_INVALID in both modes."""
        for name in ("trial ", " trial", ""):
            table = self._table(VectorData(name=name, description="c", data=["a"]), HedTags(data=["Red"]))
            for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
                with self.subTest(name=name, assemble=assemble):
                    self.assertEqual(self._codes(table, assemble), ["TABULAR_INVALID"])

    def test_padded_hed_column_name_is_reported(self):
        """Test that a plain column named HED apart from padding makes the table checked, and its name reported."""
        table = self._table(VectorData(name="HED ", description="meant as HED", data=["Red"]))
        self.assertEqual(self._codes(table), ["TABULAR_INVALID"])

    def test_no_break_space_is_not_padding(self):
        """Test that a column name ending with a no-break space is not a padded name."""
        no_break_space = chr(0xA0)
        table = self._table(
            VectorData(name="trial" + no_break_space, description="c", data=["a"]), HedTags(data=["Red"])
        )
        self.assertEqual(self._codes(table), [])

    def test_padded_categorical_value(self):
        """Test that a padded value in a categorical column is TABULAR_INVALID, once per distinct value."""
        issues = self.validator.validate_table(self._categorical_table(["go ", "stop", "go "]))
        self.assertEqual([issue["code"] for issue in issues], ["TABULAR_INVALID"])
        self.assertEqual(issues[0]["ec_column"], "condition")
        self.assertEqual(issues[0]["ec_row"], 0)
        self.assertEqual(issues[0]["row_count"], 2)
        self.assertIn("'go '", issues[0]["message"])

    def test_padded_value_vector_value(self):
        """Test that a padded string in a HedValueVector is TABULAR_INVALID, not a value-class error."""
        table = self._table(HedValueVector(name="age", description="a", data=["30", " 30"], hed="Age/#"))
        issues = self.validator.validate_table(table)
        self.assertEqual([issue["code"] for issue in issues], ["TABULAR_INVALID"])
        self.assertEqual(issues[0]["ec_row"], 1)

    def test_padded_meanings_value_is_sidecar_invalid(self):
        """Test that a padded value in a MeaningsTable (a key under HED in the sidecar view) is SIDECAR_INVALID."""
        table = self._categorical_table(["go", "stop"], keys=("go ", "stop"))
        self.assertEqual(self._codes(table), ["SIDECAR_INVALID"])


class TestDynamicTableSource(unittest.TestCase):
    """Test class for the column source validate_table hands to hedtools: names, distinct values, assembly."""

    def setUp(self):
        self.validator = HedNWBValidator(
            HedLabMetaData(hed_schema_version="8.5.0", definitions="(Definition/Acc/#, (Age/# s, Red))")
        )

    def _source(self, table, assemble=False):
        from ndx_hed.utils.hed_nwb_validator import _DynamicTableSource

        return _DynamicTableSource(table, self.validator.hed_schema, self.validator.def_dict, assemble, None)

    def test_column_names_use_the_bids_onset_name(self):
        """Test that a TimestampVectorData named timestamp is reported as onset, and its values found under it."""
        events = get_events_table(
            "events", "d", pd.DataFrame({"onset": [1.0, 2.0], "HED": ["Red", "Blue"]}), {"categorical": {}, "value": {}}
        )
        source = self._source(events)
        self.assertEqual(source.column_names(), ["onset", "HED"])
        self.assertEqual(source.distinct_values("onset"), {"1.0": [0], "2.0": [1]})
        self.assertEqual(source.distinct_values("timestamp"), {})

        plain = DynamicTable(
            name="t", description="d", columns=[VectorData(name="timestamp", description="not a timestamp", data=[1])]
        )
        self.assertEqual(self._source(plain).column_names(), ["timestamp"])

    def test_distinct_values_skip_missing_and_keep_first_rows(self):
        """Test that None, NaN of any width, the empty string, and n/a are missing and rows are 0-based."""
        hed = HedTags(data=["Red", None, "Red", "", "n/a", "Blue"])
        age = HedValueVector(
            name="age", description="d", data=np.array([1.5, np.nan, 1.5], dtype=np.float32), hed="Label/#"
        )
        table = DynamicTable(name="t", description="d", columns=[hed])
        self.assertEqual(self._source(table).distinct_values("HED"), {"Red": [0, 2], "Blue": [5]})
        table = DynamicTable(name="t", description="d", columns=[age])
        self.assertEqual(self._source(table).distinct_values("age"), {"1.5": [0, 2]})

    def test_missing_test_converts_nothing(self):
        """Test that a real value too large for a float, or a Fraction, is a value and not an error: the NaN
        test is self-inequality, as in hedtools, so nothing is converted to float."""
        from fractions import Fraction

        from ndx_hed.utils.bids2nwb import _is_missing

        huge = 10**1000
        self.assertFalse(_is_missing(huge))
        self.assertFalse(_is_missing(Fraction(1, 3)))
        self.assertTrue(_is_missing(np.float16("nan")))
        self.assertFalse(_is_missing(b"bytes"))
        column = HedValueVector(name="n", description="d", data=[huge, None, huge], hed="Parameter-value/#")
        table = DynamicTable(name="t", description="d", columns=[column])
        self.assertEqual(self._source(table).distinct_values("n"), {str(huge): [0, 2]})

    def test_value_column_dtype_shortcuts(self):
        """Test that a value column is not read when its dtype settles the class, and scanned for infinities."""
        cases = [
            (np.array([1, 2, 3]), "Age/# s", {}),  # integer under numericClass
            (np.array([1.5, 2.5]), "Parameter-value/#", {}),  # float under textClass (no value class declared)
            (np.array([1.5, np.inf, 1.5, -np.inf]), "Age/# s", {"inf": [1], "-inf": [3]}),
            (["1.5", "x", "x"], "Age/# s", {"1.5": [0], "x": [1, 2]}),  # text is read
            (["a", "b"], "Def/Unknown/#", {}),  # unknown definition: no checkable placeholder, not read
        ]
        for data, hed, expected in cases:
            column = HedValueVector(name="v", description="d", data=data, hed=hed)
            table = DynamicTable(name="t", description="d", columns=[column])
            self.assertEqual(self._source(table).distinct_values("v"), expected, hed)

    def test_distinct_values_are_read_once_per_column(self):
        """Test that a second request for a column, which hedtools makes for HED without assembly, is answered
        from the first read."""
        table = DynamicTable(name="t", description="d", columns=[HedTags(data=["Red", "Blue", "Red"])])
        source = self._source(table)
        first = source.distinct_values("HED")
        with patch.object(HedTags, "data", PropertyMock(return_value=_UnreadableData("O", 3))):
            self.assertIs(source.distinct_values("HED"), first)
        self.assertEqual(first, {"Red": [0, 2], "Blue": [1]})

    def test_validate_table_without_assembly_reads_the_hed_column_once(self):
        """Test that a HED column that passes the basic checks is read once, although hedtools asks for its
        distinct values twice without assembly: for the basic checks, then for the group-level checks."""
        table = DynamicTable(
            name="t",
            description="d",
            columns=[
                HedTags(data=["Red", "(Onset)", "Red"]),
                HedValueVector(name="age", description="d", data=np.array([1, 2, 3]), hed="Age/# s"),  # settled
            ],
        )
        with patch.object(
            hed_nwb_validator, "_distinct_values", side_effect=hed_nwb_validator._distinct_values
        ) as reads:
            issues = self.validator.validate_table(table, assemble=NO_ASSEMBLY)

        self.assertEqual(reads.call_count, 1)
        # The group-level pass did run on the same strings: Onset without its Def
        self.assertEqual([(i["code"], i["ec_row"], i["row_count"]) for i in issues], [("TEMPORAL_TAG_ERROR", 1, 1)])

    def test_as_base_input_only_when_assembling(self):
        """Test that the dataframe is built only for assembly, with the sidecar the table was validated with."""
        from hed.models import TabularInput

        table = DynamicTable(name="t", description="d", columns=[HedTags(data=["Red"])])
        self.assertIsNone(self._source(table, assemble=False).as_base_input())
        base_input = self._source(table, assemble=True).as_base_input()
        self.assertIsInstance(base_input, TabularInput)
        self.assertEqual(list(base_input.dataframe.columns), ["HED"])

    def test_row_count_key_is_hedtools_key(self):
        """Test that the module re-exports hedtools' row-count key under its old name."""
        from hed.errors.error_reporter import ROW_COUNT_KEY

        self.assertEqual(hed_nwb_validator.ROW_COUNT_KEY, ROW_COUNT_KEY)
        self.assertEqual(ROW_COUNT_KEY, "row_count")


class _UnreadableData:
    """Stand-in for a column's data that exposes a dtype and fails on any read, like an unread HDF5 dataset."""

    def __init__(self, dtype, length):
        self.dtype = np.dtype(dtype)
        self._length = length

    def __len__(self):
        return self._length

    def __getitem__(self, item):
        raise AssertionError("the column data was read")

    def __iter__(self):
        raise AssertionError("the column data was read")


class TestValueVectorCheck(unittest.TestCase):
    """Test class for the HedValueVector value check: dtype shortcut, distinct substituted strings, definitions."""

    def setUp(self):
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0", definitions="(Definition/Acc/#, (Age/# s, Red))")
        self.validator = HedNWBValidator(self.hed_metadata)

    @staticmethod
    def _table(column, hed=("InvalidTag123",)):
        """A table holding the value column and a HED column whose cells are all invalid, to show a stop."""
        hed_data = list(hed) * len(column.data) if len(hed) == 1 else list(hed)
        return DynamicTable(name="trials", description="d", columns=[HedTags(data=hed_data), column])

    @staticmethod
    def _summary(issues):
        return [
            (issue["code"], issue.get("ec_column"), issue.get("ec_row"), issue.get("row_count")) for issue in issues
        ]

    def _assert_not_read(self, dtype, hed):
        """Validate, without assembly, a table whose value column has this dtype and template and must not be read.

        The assembled path reads the whole table into a dataframe by design, so only the no-assembly path
        can leave a column unread. The column's data property is replaced on the class for the duration.
        """
        column = HedValueVector(name="values", description="d", data=[0.0] * 3, hed=hed)
        table = self._table(column, hed=("Sensory-event",))
        unreadable = PropertyMock(return_value=_UnreadableData(dtype, 3))
        with patch.object(HedValueVector, "data", unreadable):
            issues = self.validator.validate_table(table, assemble=NO_ASSEMBLY)
        self.assertEqual(issues, [], f"{dtype} under {hed}")
        self.assertGreater(unreadable.call_count, 0)  # the dtype was looked at

    def test_integer_dtype_under_numeric_class_is_not_read(self):
        """Test that an integer column under a numericClass placeholder passes without its data being read."""
        for dtype in ("int64", "uint8", "int32"):
            self._assert_not_read(dtype, "Age/# s")

    def test_float_dtype_under_numeric_class_is_scanned_for_infinity(self):
        """Test that a float column under a numericClass placeholder passes when finite and reports an infinity."""
        finite = HedValueVector(name="age", description="d", data=np.array([1.5, 2.0, float("nan")]), hed="Age/# s")
        self.assertEqual(self.validator.validate_table(self._table(finite, hed=("Sensory-event",))), [])

        column = HedValueVector(
            name="age", description="d", data=np.array([1.0, float("inf"), float("nan")]), hed="Age/# s"
        )
        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            issues = self.validator.validate_table(self._table(column, hed=("Sensory-event",)), assemble=assemble)
            self.assertEqual([(i["code"], i["ec_column"], i["ec_row"]) for i in issues], [("VALUE_INVALID", "age", 1)])

    def test_numeric_dtype_under_text_class_is_not_read(self):
        """Test that a numeric column under a textClass placeholder, or one with no value class, is not read."""
        for hed in ("Description/#", "Pathname/#"):  # Pathname declares no value class
            self._assert_not_read("float64", hed)

    def test_integer_dtype_under_name_class_is_not_read(self):
        """Test that an integer column under a nameClass placeholder is not read, while a float column is checked."""
        self._assert_not_read("int64", "Label/#")

        floats = HedValueVector(name="values", description="d", data=np.array([1.5, 2.5]), hed="Label/#")
        issues = self.validator.validate_table(self._table(floats, hed=("Sensory-event",)))
        self.assertEqual([issue["code"] for issue in issues], ["CHARACTER_INVALID", "CHARACTER_INVALID"])

    def test_string_values_under_numeric_class(self):
        """Test that text values under a numericClass placeholder are checked one distinct value at a time."""
        column = HedValueVector(name="age", description="d", data=["1.5", "x", "2", "x"], hed="Age/# s")
        issues = self.validator.validate_table(self._table(column))
        self.assertEqual(self._summary(issues), [("VALUE_INVALID", "age", 1, 2)])
        self.assertEqual(issues[0]["ec_table_name"], "trials")

    def test_value_error_stops_the_table(self):
        """Test that a value error is reported and the HED column's own errors are not, in both modes."""
        column = HedValueVector(name="age", description="d", data=["1.5", "x"], hed="Age/# s")
        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            issues = self.validator.validate_table(self._table(column), assemble=assemble)
            self.assertEqual([issue["code"] for issue in issues], ["VALUE_INVALID"], f"assemble={assemble}")

    def test_name_class_values(self):
        """Test that a bare integer is a valid name and a value with a blank is not."""
        column = HedValueVector(name="label", description="d", data=["3", "a b", "fine_name"], hed="Label/#")
        issues = self.validator.validate_table(self._table(column))
        self.assertEqual(self._summary(issues), [("CHARACTER_INVALID", "label", 1, 1)])

    def test_text_class_forbids_a_comma(self):
        """Test that a text value with a comma is an error, since it would split the annotation."""
        column = HedValueVector(name="desc", description="d", data=["fine text", "bad, text"], hed="Description/#")
        issues = self.validator.validate_table(self._table(column))
        self.assertEqual(len(issues), 1)
        self.assertEqual((issues[0]["ec_column"], issues[0]["ec_row"], issues[0]["row_count"]), ("desc", 1, 1))

    def test_date_time_class_values(self):
        """Test that a dateTimeClass placeholder accepts an ISO timestamp and rejects other text."""
        column = HedValueVector(
            name="when", description="d", data=["2009-04-09T12:04:14", "yesterday"], hed="Creation-date/#"
        )
        issues = self.validator.validate_table(self._table(column))
        self.assertEqual(self._summary(issues), [("VALUE_INVALID", "when", 1, 1)])

    def test_def_template_resolves_through_the_definition(self):
        """Test that Def/Acc/# takes its classes from Age/# inside the definition: integers pass unread, text is checked."""
        self._assert_not_read("int64", "Def/Acc/#")

        column = HedValueVector(name="acc", description="d", data=["1.5", "x"], hed="Def/Acc/#")
        issues = self.validator.validate_table(self._table(column))
        self.assertEqual(self._summary(issues), [("VALUE_INVALID", "acc", 1, 1)])
        self.assertIn("Age/x s", issues[0]["message"])  # the placeholder tag inside the definition

    def test_template_with_column_reference_checks_only_the_value(self):
        """Test that a {column} reference in the template is the sidecar's business and the value check ignores it."""
        table = DynamicTable(
            name="trials",
            description="d",
            columns=[
                VectorData(name="event_type", description="e", data=["go", "stop"]),
                HedValueVector(name="rt", description="r", data=["0.5", "x"], hed="(Age/# s, {event_type})"),
            ],
        )
        meanings = MeaningsTable(target=table["event_type"], description="m")
        meanings.add_row(value="go", meaning="G")
        meanings.add_row(value="stop", meaning="S")
        meanings.add_column(name="HED", description="h", col_cls=HedTags, data=["Sensory-event", "Agent-action"])
        table.add_meanings_table(meanings)

        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            issues = self.validator.validate_table(table, assemble=assemble)
            self.assertEqual(self._summary(issues), [("VALUE_INVALID", "rt", 1, 1)], f"assemble={assemble}")
            self.assertIn("Age/x s", issues[0]["message"])

        table["rt"].data[1] = "0.7"
        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            self.assertEqual(self.validator.validate_table(table, assemble=assemble), [], f"assemble={assemble}")

    def test_validate_value_vector_helper_matches_the_table_check(self):
        """Test that validate_value_vector strips references from the template and checks the values the same way."""
        column = HedValueVector(name="rt", description="r", data=["0.5", "x", "x"], hed="(Age/# s, {event_type})")
        issues = self.validator.validate_value_vector(column)
        self.assertEqual(self._summary(issues), [("VALUE_INVALID", "rt", 1, 2)])

        good = HedValueVector(name="rt", description="r", data=[0.5, 0.7], hed="(Age/# s, {event_type})")
        self.assertEqual(self.validator.validate_value_vector(good), [])

        bad_template = HedValueVector(name="rt", description="r", data=["0.5"], hed="(InvalidTag123/# s, {event_type})")
        codes = [issue["code"] for issue in self.validator.validate_value_vector(bad_template)]
        self.assertIn("TAG_INVALID", codes)

    def test_validate_value_vector_reports_a_malformed_template(self):
        """Test that a template whose parentheses do not balance is reported, with or without a reference."""
        for hed in ("(Parameter-value/#, {event_type}", "(Parameter-value/#"):
            column = HedValueVector(name="pv", description="p", data=["ok"], hed=hed)
            issues = self.validator.validate_value_vector(column)
            self.assertEqual([issue["code"] for issue in issues], ["PARENTHESES_MISMATCH"], hed)
            self.assertEqual(issues[0]["ec_column"], "pv", hed)  # a template issue names the column too

    def test_value_that_breaks_hed_syntax_is_rejected_in_every_mode(self):
        """Test that a value its class allows but that breaks the HED string it lands in is rejected without assembly.

        HED 8.4.0's textClass allows any text, so "a)" and "a#b" pass the value-class check and are caught by the
        syntax checks on the substituted tag. HED 8.5.0's textClass (value-text) excludes parentheses and "#", so
        there the same values stop at the value-class check as CHARACTER_INVALID.
        """
        validator_840 = HedNWBValidator(HedLabMetaData(hed_schema_version="8.4.0"))
        for validator, cases in (
            (validator_840, (("a)", "PARENTHESES_MISMATCH"), ("a#b", "PLACEHOLDER_INVALID"))),
            (self.validator, (("a)", "CHARACTER_INVALID"), ("a#b", "CHARACTER_INVALID"))),
        ):
            for value, code in cases:
                column = HedValueVector(name="pv", description="p", data=["ok", value, value], hed="Parameter-value/#")
                table = DynamicTable(name="trials", description="d", columns=[column])
                for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
                    issues = validator.validate_table(table, assemble=assemble)
                    self.assertEqual(self._summary(issues), [(code, "pv", 1, 2)], f"{value!r} assemble={assemble}")
                self.assertEqual(self._summary(validator.validate_value_vector(column)), [(code, "pv", 1, 2)], value)

    def test_missing_values_are_skipped(self):
        """Test that None, NaN, an empty string, and n/a in a value column are not substituted."""
        column = HedValueVector(name="age", description="d", data=["1.5", None, float("nan"), "", "n/a"], hed="Age/# s")
        self.assertEqual(self.validator.validate_table(self._table(column, hed=("Sensory-event",))), [])

    def test_same_issues_in_both_modes(self):
        """Test that the value check reports the same issues with and without assembly."""
        column = HedValueVector(name="age", description="d", data=["1.5", "x", "y", "x"], hed="Age/# s")
        table = self._table(column, hed=("Sensory-event",))
        self.assertEqual(
            self._summary(self.validator.validate_table(table)),
            self._summary(self.validator.validate_table(table, assemble=NO_ASSEMBLY)),
        )


class TestValidateEventsTable(unittest.TestCase):
    """Test class for validate_table on an EventsTable (validated as a timeline)."""

    def setUp(self):
        """Set up test data."""
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")
        self.validator = HedNWBValidator(self.hed_metadata)

        valid_df = pd.DataFrame({
            "onset": [1.0, 2.0, 3.0, 4.0, 5.0],
            "duration": [0.5, 0.5, 0.5, 0.5, 0.5],
            "HED": [
                "Sensory-event",
                "Visual-presentation",
                "Auditory-presentation",
                "Sensory-event",
                "Auditory-presentation",
            ],
        })
        invalid_df = pd.DataFrame({
            "onset": [1.0, 2.0, 3.0],
            "duration": [0.5, 0.5, 0.5],
            "HED": ["InvalidTag123", "NonExistentEvent", "BadTag/WithSlash"],
        })
        self.valid_events_table = get_events_table(
            name="valid_events",
            description="Valid events table with HED tags",
            df=valid_df,
            meanings={"categorical": {}, "value": {}},
        )
        self.invalid_events_table = get_events_table(
            name="invalid_events",
            description="Invalid events table with HED tags",
            df=invalid_df,
            meanings={"categorical": {}, "value": {}},
        )

    def test_validate_events_valid_table(self):
        """Test validate_table with a valid EventsTable."""
        self.assertEqual(self.validator.validate_table(self.valid_events_table), [])

    def test_validate_events_invalid_table(self):
        """Test validate_table with an invalid EventsTable reports every row at its table index."""
        issues = self.validator.validate_table(self.invalid_events_table)
        self.assertEqual(sorted(issue["ec_row"] for issue in issues), [0, 1, 2])
        self.assertTrue(all(issue["code"] == "TAG_INVALID" for issue in issues))
        self.assertTrue(all(issue["ec_table_name"] == "invalid_events" for issue in issues))

    def test_validate_events_with_custom_error_handler(self):
        """Test validate_table on an EventsTable with a custom error handler."""
        error_handler = ErrorHandler(check_for_warnings=True)
        issues = self.validator.validate_table(self.invalid_events_table, error_handler)
        self.assertEqual(len(issues), 3)
        self.assertEqual(error_handler.error_context, [])

    def test_validate_events_no_assembly(self):
        """Test validate_table(assemble=NO_ASSEMBLY) on an EventsTable reports the three distinct bad cells."""
        issues = self.validator.validate_table(self.invalid_events_table, assemble=NO_ASSEMBLY)
        self.assertEqual(sorted(issue["ec_row"] for issue in issues), [0, 1, 2])
        self.assertTrue(all(issue["row_count"] == 1 for issue in issues))


class TestValidateHedValueVector(unittest.TestCase):
    """Test class for validating HedValueVector objects."""

    def setUp(self):
        """Set up test data."""
        # Create HED lab metadata with a basic schema
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")

        # Create HedNWBValidator instance
        self.validator = HedNWBValidator(self.hed_metadata)

    def test_validate_value_vector_valid_template(self):
        """Test validate_value_vector with valid HED template."""
        valid_template_duration = HedValueVector(
            name="duration",
            description="Duration values with HED template",
            data=[0.5, 1.0, 1.5, 2.0, 2.5],
            hed="(Duration/# s, (Sensory-event))",
        )

        issues = self.validator.validate_value_vector(valid_template_duration)

        # Should have no issues for valid template and values
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)

    def test_validate_value_vector_valid_template_bad_data(self):
        """Test validate_value_vector with valid delay template."""
        valid_template_delay = HedValueVector(
            name="delay",
            description="Delay values with HED template",
            data=[100, 200, 300, 400, "abc"],
            hed="(Delay/# ms, (Sensory-event))",
        )

        issues = self.validator.validate_value_vector(valid_template_delay)

        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0)  # Expect issues due to 'abc' value

    def test_validate_value_vector_invalid_template(self):
        """Test validate_value_vector with invalid HED template."""
        invalid_template_bad_syntax = HedValueVector(
            name="bad_syntax",
            description="Template with bad HED syntax",
            data=[1.0, 2.0, 3.0],
            hed="InvalidTag123, (BadSyntax, # units)",
        )

        issues = self.validator.validate_value_vector(invalid_template_bad_syntax)

        # Should have issues for invalid template
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0)

    def test_validate_value_vector_template_no_placeholder(self):
        """Test validate_value_vector with template missing # placeholder."""
        # Should raise ValueError during construction since no # placeholder
        with self.assertRaises(ValueError) as cm:
            HedValueVector(
                name="no_placeholder", description="Template without placeholder", data=[1.0, 2.0, 3.0], hed="Red, Blue"
            )

        # Verify the error message mentions the placeholder requirement
        self.assertIn("must contain exactly one '#' placeholder", str(cm.exception))
        self.assertIn("found 0", str(cm.exception))
        self.assertIn("no_placeholder", str(cm.exception))

    def test_validate_value_vector_valid_values(self):
        """Test validate_value_vector with valid values."""
        valid_template_duration = HedValueVector(
            name="duration",
            description="Duration values with HED template",
            data=[0.5, 1.0, 1.5, 2.0, 2.5],
            hed="(Duration/# s, (Sensory-event))",
        )

        # All values should create valid HED strings when substituted
        issues = self.validator.validate_value_vector(valid_template_duration)

        self.assertIsInstance(issues, list)

    def test_validate_value_vector_invalid_units(self):
        """Test validate_value_vector with invalid units."""
        valid_template_invalid_units = HedValueVector(
            name="invalid_units",
            description="Valid template but invalid unit values",
            data=[1.0, 2.0, 3.0],
            hed="(Duration/# invalidUnit, (Green))",  # invalidUnit is not a valid unit
        )

        # Template is valid but substituted values create invalid HED
        issues = self.validator.validate_value_vector(valid_template_invalid_units)

        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0)

    def test_validate_value_vector_mixed_values(self):
        """Test validate_value_vector with mixed valid/invalid values."""
        mixed_values = HedValueVector(
            name="mixed",
            description="Mixed valid and skippable values",
            data=[1.0, None, 2.0, "", 3.0],
            hed="(Duration/# s, (Green))",
        )

        issues = self.validator.validate_value_vector(mixed_values)

        # Should only validate non-skippable values
        self.assertIsInstance(issues, list)

    def test_validate_value_vector_with_custom_error_handler(self):
        """Test validate_value_vector with custom error handler."""
        valid_template_duration = HedValueVector(
            name="duration",
            description="Duration values with HED template",
            data=[0.5, 1.0, 1.5, 2.0, 2.5],
            hed="(Duration/# s, (Sensory-event, Item/Extension))",
        )

        error_handler = ErrorHandler(check_for_warnings=True)
        issues = self.validator.validate_value_vector(valid_template_duration, error_handler)

        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0)

    def test_validate_value_vector_none_input(self):
        """Test validate_value_vector with None input."""
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_value_vector(None)
        self.assertIn("not a valid HedValueVector or HedDurationVector instance", str(cm.exception))

    def test_validate_value_vector_invalid_type(self):
        """Test validate_value_vector with invalid type input."""
        invalid_input = VectorData(name="test", description="test", data=[1, 2, 3])
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_value_vector(invalid_input)
        self.assertIn("not a valid HedValueVector or HedDurationVector instance", str(cm.exception))

    def test_validate_value_vector_none_hed_template(self):
        """Test validate_value_vector with None HED template."""
        # Should raise TypeError during construction when hed=None
        with self.assertRaises(TypeError) as cm:
            HedValueVector(name="no_hed", description="Vector without HED template", data=[1.0, 2.0, 3.0], hed=None)

        # Verify the error message mentions that None is not allowed
        self.assertIn("None is not allowed", cm.exception.args[0])

    def test_validate_value_vector_empty_data(self):
        """Test validate_value_vector with empty data."""
        empty_data = HedValueVector(
            name="empty", description="Empty data array", data=[], hed="(Duration/# s, (Sensory-event))"
        )

        issues = self.validator.validate_value_vector(empty_data)

        # Should validate template but no data to substitute
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)

    def test_validate_value_vector_skippable_values(self):
        """Test validate_value_vector with only skippable values (None, empty, n/a, NaN)."""
        skippable_values = HedValueVector(
            name="skippable",
            description="Only skippable values",
            data=[None, "", "n/a", float("nan")],
            hed="(Duration/# s, (Green))",
        )

        issues = self.validator.validate_value_vector(skippable_values)

        # Should skip all values and only validate template
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)

    def test_validate_value_vector_placeholder_substitution(self):
        """Test that # placeholder is correctly substituted with actual values."""
        # Create a simple template where we can verify substitution
        test_vector = HedValueVector(
            name="test_sub", description="Test substitution", data=[1.5, 2.5], hed="(Duration/# s, (Green))"
        )

        issues = self.validator.validate_value_vector(test_vector)
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)  # Expect no issues if substitution works correctly

    def test_validate_value_vector_negative_values(self):
        """Test validate_value_vector with negative values."""
        negative_vector = HedValueVector(
            name="negative",
            description="Negative values",
            data=[-1.0, -2.0, -3.0],
            hed="(Duration/# s, (Sensory-event))",
        )

        issues = self.validator.validate_value_vector(negative_vector)

        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)  # HED doesn't check value ranges

    def test_validate_value_vector_zero_values(self):
        """Test validate_value_vector with zero values."""
        zero_vector = HedValueVector(
            name="zero", description="Zero values", data=[0.0, 0.0, 0.0], hed="(Duration/# s, (Sensory-event))"
        )

        issues = self.validator.validate_value_vector(zero_vector)

        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)  # Zero is a valid numeric value

    def test_validate_value_vector_large_values(self):
        """Test validate_value_vector with very large values."""
        large_vector = HedValueVector(
            name="large",
            description="Large values",
            data=[1000000.0, 2000000.0, 3000000.0],
            hed="(Duration/# s, (Sensory-event))",
        )

        issues = self.validator.validate_value_vector(large_vector)

        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0)  # Large values should be valid

    def test_validate_value_vector_in_table(self):
        """Test validate_value_vector within a DynamicTable context."""
        valid_template_duration = HedValueVector(
            name="duration",
            description="Duration values with HED template",
            data=[0.5, 1.0, 1.5, 2.0, 2.5],
            hed="(Duration/# s, (Sensory-event))",
        )

        # Create a table with HedValueVector column
        table = DynamicTable(
            name="test_table",
            description="Table with HedValueVector",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3, 4, 5]),
                valid_template_duration,
            ],
        )

        # Validate the table (which should call validate_value_vector internally)
        issues = self.validator.validate_table(table)

        self.assertIsInstance(issues, list)

    def test_validate_table_with_multiple_value_vectors(self):
        """Test validate_table with multiple HedValueVector columns."""
        # Create two different HedValueVector columns
        duration_vector = HedValueVector(
            name="duration",
            description="Duration values with HED template",
            data=[0.5, "abc", 1.5, 2.0],
            hed="(Duration/# s, (Sensory-event))",
        )

        delay_vector = HedValueVector(
            name="delay",
            description="Delay values with HED template",
            data=[100, 200, 300, "gef"],
            hed="(Delay/# ms, (Sensory-event))",
        )

        # Create a table with both HedValueVector columns
        table = DynamicTable(
            name="multi_value_vector_table",
            description="Table with multiple HedValueVector columns",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3, 4]),
                duration_vector,
                delay_vector,
                VectorData(name="response", description="Response data", data=["A", "B", "C", "D"]),
            ],
        )

        # Validate the table - should validate both HedValueVector columns
        issues = self.validator.validate_table(table)

        # Should return a list (both columns should be validated)
        self.assertIsInstance(issues, list)
        self.assertGreaterEqual(len(issues), 2)
        self.assertTrue(any("Duration/abc" in i.get("message", "") for i in issues))
        self.assertTrue(any("Delay/gef" in i.get("message", "") for i in issues))

    def test_validate_value_vector_multiple_placeholders(self):
        """Test validate_value_vector with multiple # placeholders in template."""
        # Should raise ValueError during construction since there are multiple # placeholders
        with self.assertRaises(ValueError) as cm:
            HedValueVector(
                name="multi",
                description="Multiple placeholders",
                data=[1.0, 2.0, 3.0],
                hed="(Delay/# ms, Duration/# s)",
            )

        # Verify the error message mentions the placeholder requirement
        self.assertIn("must contain exactly one '#' placeholder", str(cm.exception))
        self.assertIn("found 2", str(cm.exception))
        self.assertIn("multi", str(cm.exception))


class TestValidateWithDefinitions(unittest.TestCase):
    """Test class for validating HED tags that reference definitions.

    validate_table and validate_file resolve Def/ references against the HedLabMetaData
    definitions, which travel to hedtools in the exported sidecar; validate_vector and
    validate_value_vector pass the DefinitionDict to HedString directly.
    """

    def setUp(self):
        """Set up test data with definitions."""
        # Define custom HED definitions
        self.test_definitions = (
            "(Definition/Go-stimulus, (Sensory-event, Visual-presentation)), "
            "(Definition/Stop-stimulus, (Sensory-event, Auditory-presentation)), "
            "(Definition/Correct-response, (Agent-action, Correct-action)), "
            "(Definition/Incorrect-response, (Agent-action, Incorrect-action)), "
            "(Definition/Response-time/#, (Time-interval/# s))"
        )

        # Create HED lab metadata with definitions
        self.hed_metadata_with_defs = HedLabMetaData(hed_schema_version="8.5.0", definitions=self.test_definitions)

        # Create validator with definitions
        self.validator_with_defs = HedNWBValidator(self.hed_metadata_with_defs)

        # Create validator without definitions for comparison
        self.hed_metadata_no_defs = HedLabMetaData(hed_schema_version="8.5.0")
        self.validator_no_defs = HedNWBValidator(self.hed_metadata_no_defs)

    def test_validator_has_definitions(self):
        """Test that validator properly stores definitions from HedLabMetaData."""
        # Validator with definitions should have non-None definitions (DefinitionDict)
        self.assertIsNotNone(self.validator_with_defs.def_dict)

        # Validator without definitions should have empty DefinitionDict
        # (HedLabMetaData always creates a DefinitionDict, even if empty)
        self.assertIsNotNone(self.validator_no_defs.def_dict)
        self.assertEqual(len(self.validator_no_defs.def_dict.defs), 0)

        # Check that definitions contains the expected definition names
        def_dict = self.validator_with_defs.def_dict
        self.assertEqual(len(def_dict.defs), 5)
        # Note: Definition names are stored in lowercase
        self.assertIn("go-stimulus", def_dict.defs)
        self.assertIn("stop-stimulus", def_dict.defs)
        self.assertIn("correct-response", def_dict.defs)
        self.assertIn("incorrect-response", def_dict.defs)
        self.assertIn("response-time", def_dict.defs)

    def test_validate_vector_with_valid_definition_references(self):
        """Test that validate_vector now supports external definitions.

        Note: validate_vector now uses HedString with def_dict parameter,
        which allows it to validate definition references against the
        external definition dictionary.
        """
        # Create HedTags that reference definitions
        def_tags = HedTags(
            data=[
                "Def/Go-stimulus",
                "Def/Correct-response",
            ]
        )

        # Validate with validator that has definitions - should pass
        issues = self.validator_with_defs.validate_vector(def_tags)

        # Should have NO issues because validate_vector now uses external definitions
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues with valid definitions, but got: {issues}")

    def test_validate_vector_without_definitions_fails(self):
        """Test that validate_vector fails when definitions are not provided."""
        # Create HedTags that reference definitions
        def_tags = HedTags(
            data=[
                "Def/Go-stimulus",
                "Def/Correct-response",
            ]
        )

        # Validate with validator that has NO definitions - should fail
        issues = self.validator_no_defs.validate_vector(def_tags)

        # Should have issues because definitions are not available
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues when definitions are not provided")

        # Error should be DEF_INVALID
        self.assertTrue(any(issue.get("code") == "DEF_INVALID" for issue in issues))

    def test_validate_vector_with_invalid_definition_references(self):
        """Test validate_vector with references to non-existent definitions."""
        # Create HedTags that reference definitions that don't exist
        invalid_def_tags = HedTags(
            data=[
                "Def/NonExistent-definition",
                "Def/Another-missing-def",
            ]
        )

        issues = self.validator_with_defs.validate_vector(invalid_def_tags)

        # Should have issues for non-existent definition references
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for non-existent definitions")

        # Check that the error messages mention the definitions
        self.assertTrue(any(issue.get("code") == "DEF_INVALID" for issue in issues))

    def test_definitions_property_access(self):
        """Test that definitions property correctly returns definition string or None."""
        # Validator with definitions should have non-None definitions property
        self.assertIsNotNone(self.hed_metadata_with_defs.definitions)

        # Validator without definitions should have None
        self.assertIsNone(self.hed_metadata_no_defs.definitions)

        # The definitions string should contain our definition names (lowercase)
        defs_string = self.hed_metadata_with_defs.definitions
        self.assertIn("go-stimulus", defs_string.lower())
        self.assertIn("response-time", defs_string.lower())

    def test_validate_events_with_definition_references(self):
        """Test validate_table with EventsTable containing definition references."""
        # Create EventsTable with definition references
        events_df = pd.DataFrame({
            "onset": [1.0, 2.0, 3.0, 4.0],
            "duration": [0.5, 0.5, 0.5, 0.5],
            "HED": [
                "Def/Go-stimulus",
                "Def/Stop-stimulus",
                "Def/Go-stimulus, Def/Correct-response",
                "Def/Go-stimulus, Def/Response-time/0.45",
            ],
        })

        events_table = get_events_table(
            name="events_with_defs",
            description="Events using HED definitions",
            df=events_df,
            meanings={"categorical": {}, "value": {}},
        )

        issues = self.validator_with_defs.validate_table(events_table)

        # Should have no issues since all definitions exist
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_events_with_invalid_definition_references(self):
        """Test validate_table with invalid definition references."""
        # Create EventsTable with invalid definition references
        events_df = pd.DataFrame({
            "onset": [1.0, 2.0],
            "duration": [0.5, 0.5],
            "HED": [
                "Def/NonExistent-def",
                "Def/Another-missing-def",
            ],
        })

        events_table = get_events_table(
            name="events_invalid_defs",
            description="Events with invalid definitions",
            df=events_df,
            meanings={"categorical": {}, "value": {}},
        )

        issues = self.validator_with_defs.validate_table(events_table)

        # Should have issues for non-existent definitions
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for non-existent definitions")

    def test_validate_vector_mixed_definitions_and_regular_tags(self):
        """Test validate_vector with a mix of definition references and regular HED tags.

        NOTE: validate_vector now DOES support external definitions.
        """
        mixed_tags = HedTags(
            data=[
                "Def/Go-stimulus, Red, Visual-presentation",
                "Sensory-event, Def/Correct-response",
                "Def/Response-time/0.5, Agent-action",
                "Blue, Green, Def/Stop-stimulus",
            ]
        )

        issues = self.validator_with_defs.validate_vector(mixed_tags)

        # Should have no issues - all definitions exist and regular tags are valid
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_events_mixed_definitions_and_regular_tags(self):
        """Test validate_table with an EventsTable mixing definition references and regular HED tags."""
        events_df = pd.DataFrame({
            "onset": [1.0, 2.0, 3.0, 4.0],
            "duration": [0.5, 0.5, 0.5, 0.5],
            "HED": [
                "Def/Go-stimulus, Red, Visual-presentation",
                "Sensory-event, Def/Correct-response",
                "Def/Response-time/0.5, Agent-action",
                "Blue, Green, Def/Stop-stimulus",
            ],
        })

        events_table = get_events_table(
            name="events_mixed",
            description="Events with mixed tags",
            df=events_df,
            meanings={"categorical": {}, "value": {}},
        )

        issues = self.validator_with_defs.validate_table(events_table)

        # Should have no issues - all definitions exist and regular tags are valid
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_vector_definition_with_invalid_regular_tags(self):
        """Test that invalid regular HED tags are caught even when definitions are valid.

        Uses validate_vector which now supports definitions.
        """
        mixed_tags = HedTags(
            data=[
                "Def/Go-stimulus, InvalidTag123",
                "NonExistentTag, Def/Correct-response",
            ]
        )

        issues = self.validator_with_defs.validate_vector(mixed_tags)

        # Should have issues for invalid regular tags
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for invalid regular tags")

    def test_validate_events_definition_with_invalid_regular_tags(self):
        """Test that invalid regular HED tags in an EventsTable are caught even when definitions are valid."""
        events_df = pd.DataFrame({
            "onset": [1.0, 2.0],
            "duration": [0.5, 0.5],
            "HED": [
                "Def/Go-stimulus, InvalidTag123",
                "NonExistentTag, Def/Correct-response",
            ],
        })

        events_table = get_events_table(
            name="events_mixed_invalid",
            description="Events with invalid regular tags",
            df=events_df,
            meanings={"categorical": {}, "value": {}},
        )

        issues = self.validator_with_defs.validate_table(events_table)

        # Should have issues for invalid regular tags
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for invalid regular tags")

    def test_validate_events_uses_definitions(self):
        """Test that validate_table on an EventsTable uses the definitions when validating."""
        # This test verifies that definitions are passed to the underlying validation
        # Create an EventsTable that would fail without definitions but passes with them
        events_df = pd.DataFrame({
            "onset": [1.0, 2.0],
            "duration": [0.5, 0.5],
            "HED": [
                "Def/Go-stimulus",
                "Def/Response-time/0.5",
            ],
        })

        events_table = get_events_table(
            name="events_def_test",
            description="Events to test definition usage",
            df=events_df,
            meanings={"categorical": {}, "value": {}},
        )

        # Validate with definitions - should pass
        issues_with_defs = self.validator_with_defs.validate_table(events_table)
        self.assertEqual(
            len(issues_with_defs), 0, f"Should have no issues with definitions, but got: {issues_with_defs}"
        )

        # Validate without definitions - should fail
        issues_no_defs = self.validator_no_defs.validate_table(events_table)
        self.assertGreater(len(issues_no_defs), 0, "Should have issues without definitions")

    def test_validate_table_with_definition_references(self):
        """Test validate_table with DynamicTable containing definition references."""
        # Create HedTags with definition references
        def_tags = HedTags(
            data=[
                "Def/Go-stimulus",
                "Def/Stop-stimulus",
                "Def/Correct-response",
                "Def/Go-stimulus, Def/Response-time/0.45",
            ]
        )

        # Create table with definition-based HedTags
        table_with_defs = DynamicTable(
            name="table_with_defs",
            description="Table using HED definitions",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3, 4]),
                def_tags,
            ],
        )

        issues = self.validator_with_defs.validate_table(table_with_defs)

        # Should have no issues since all definitions exist
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_table_with_invalid_definition_references(self):
        """Test validate_table with invalid definition references."""
        # Create HedTags with invalid definition references
        invalid_def_tags = HedTags(
            data=[
                "Def/NonExistent-def",
                "Def/Another-missing-def",
            ]
        )

        table_invalid_defs = DynamicTable(
            name="table_invalid_defs",
            description="Table with invalid definitions",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2]),
                invalid_def_tags,
            ],
        )

        issues = self.validator_with_defs.validate_table(table_invalid_defs)

        # Should have issues for non-existent definitions
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for non-existent definitions")

    def test_validate_table_mixed_definitions_and_regular_tags(self):
        """Test validate_table with mix of definition references and regular HED tags."""
        mixed_tags = HedTags(
            data=[
                "Def/Go-stimulus, Red, Visual-presentation",
                "Sensory-event, Def/Correct-response",
                "Blue, Def/Stop-stimulus",
            ]
        )

        table_mixed = DynamicTable(
            name="table_mixed",
            description="Table with mixed tags",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3]),
                mixed_tags,
            ],
        )

        issues = self.validator_with_defs.validate_table(table_mixed)

        # Should have no issues
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_table_without_definitions_fails(self):
        """Test that validate_table fails when definitions are not provided."""
        def_tags = HedTags(
            data=[
                "Def/Go-stimulus",
                "Def/Correct-response",
            ]
        )

        table_with_defs = DynamicTable(
            name="table_needs_defs",
            description="Table needing definitions",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2]),
                def_tags,
            ],
        )

        # Validate without definitions - should fail
        issues = self.validator_no_defs.validate_table(table_with_defs)

        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues when definitions are not provided")

    def test_validate_value_vector_with_definitions(self):
        """Test validate_value_vector with HED template containing definition references.

        Note: Uses a simple (non-placeholder) definition since HedValueVector
        already has its own placeholder mechanism.
        """
        # Create HedValueVector with simple definition in template
        value_vector_with_def = HedValueVector(
            name="stimulus_size",
            description="Stimulus sizes with definition template",
            data=[0.5, 0.6, 0.7, 0.8],
            hed="Def/Go-stimulus, (Area/# cm^2)",
        )

        issues = self.validator_with_defs.validate_value_vector(value_vector_with_def)

        # Should have no issues - definition exists
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_value_vector_with_invalid_definition(self):
        """Test validate_value_vector with invalid definition in template."""
        # Create HedValueVector with non-existent definition
        value_vector_invalid_def = HedValueVector(
            name="invalid_def",
            description="Template with invalid definition",
            data=[1.0, 2.0],
            hed="Def/NonExistent-definition/#",
        )

        issues = self.validator_with_defs.validate_value_vector(value_vector_invalid_def)

        # Should have issues for non-existent definition
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for non-existent definition")

    def test_validate_value_vector_mixed_definitions_and_regular_tags(self):
        """Test validate_value_vector with both definitions and regular tags in template."""
        # Create HedValueVector mixing definition and regular tags
        value_vector_mixed = HedValueVector(
            name="mixed_template",
            description="Template with definition and regular tags",
            data=[100, 200, 300],
            hed="Def/Response-time/#, Red",
        )

        issues = self.validator_with_defs.validate_value_vector(value_vector_mixed)

        # Should have no issues
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_value_vector_without_definitions_fails(self):
        """Test that validate_value_vector fails when definitions are not provided."""
        value_vector_needs_def = HedValueVector(
            name="needs_def",
            description="Template needing definition",
            data=[0.5, 0.6],
            hed="Def/Go-stimulus, (Time-value/# s)",
        )

        # Validate without definitions - should fail
        issues = self.validator_no_defs.validate_value_vector(value_vector_needs_def)

        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues when definitions are not provided")

    def test_validate_table_with_value_vector_and_definitions(self):
        """Test validate_table with both HedTags and HedValueVector using definitions."""
        # Create HedTags with definitions
        hed_tags = HedTags(
            data=[
                "Def/Stop-stimulus",
                "Def/Correct-response",
                "Def/Stop-stimulus",
            ]
        )

        # Create HedValueVector with definitions. Its template must not repeat a tag of the HED column,
        # since the two are assembled into one annotation per row.
        hed_values = HedValueVector(
            name="stimulus_sizes",
            description="Stimulus sizes",
            data=[0.5, 0.6, 0.7],
            hed="Def/Go-stimulus, Area/# cm^2",
        )

        # Create table with both
        table_combined = DynamicTable(
            name="table_combined",
            description="Table with HedTags and HedValueVector using definitions",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3]),
                hed_tags,
                hed_values,
            ],
        )

        issues = self.validator_with_defs.validate_table(table_combined)

        # Should have no issues
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")


class TestValidateFile(unittest.TestCase):
    """Test class for validating entire NWB files with validate_file method."""

    def setUp(self):
        """Set up test data."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from pynwb import NWBFile

        # Create HED lab metadata with definitions
        self.test_definitions = (
            "(Definition/Go-stimulus, (Sensory-event, Visual-presentation)), "
            "(Definition/Stop-stimulus, (Sensory-event, Auditory-presentation))"
        )
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0", definitions=self.test_definitions)

        # Create validator
        self.validator = HedNWBValidator(self.hed_metadata)

        # Create a test NWB file
        self.nwbfile = NWBFile(
            session_description="Test session for HED validation",
            identifier="test_file_001",
            session_start_time=datetime(2024, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("US/Pacific")),
        )

        # Add HED metadata to the file
        self.nwbfile.add_lab_meta_data(self.hed_metadata)

    def test_validate_file_with_valid_tables(self):
        """Test validate_file with NWB file containing valid HED tags."""
        # Add a table with valid HED tags
        valid_tags = HedTags(data=["Sensory-event", "Visual-presentation", "Def/Go-stimulus"])
        trials_table = DynamicTable(
            name="trials",
            description="Trial data with HED tags",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3]),
                valid_tags,
            ],
        )
        # Add as acquisition instead of time_intervals
        self.nwbfile.add_acquisition(trials_table)

        issues = self.validator.validate_file(self.nwbfile)

        # Should have no issues for valid file
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_file_with_invalid_tags(self):
        """Test validate_file with NWB file containing invalid HED tags."""
        # Add a table with invalid HED tags
        invalid_tags = HedTags(data=["InvalidTag123", "NonExistentEvent", "BadTag"])
        trials_table = DynamicTable(
            name="trials",
            description="Trial data with invalid HED tags",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3]),
                invalid_tags,
            ],
        )
        self.nwbfile.add_acquisition(trials_table)

        issues = self.validator.validate_file(self.nwbfile)

        # Should have issues for invalid tags
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues for invalid tags")

    def test_validate_file_with_multiple_tables(self):
        """Test validate_file with multiple DynamicTable objects."""
        # Add first table with valid tags
        valid_tags1 = HedTags(data=["Sensory-event", "Def/Go-stimulus"])
        table1 = DynamicTable(
            name="trials",
            description="Trial data",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2]),
                valid_tags1,
            ],
        )
        self.nwbfile.add_acquisition(table1)

        # Add second table with valid tags
        valid_tags2 = HedTags(data=["Agent-action", "Def/Stop-stimulus"])
        table2 = DynamicTable(
            name="responses",
            description="Response data",
            columns=[
                VectorData(name="response_id", description="Response IDs", data=[1, 2]),
                valid_tags2,
            ],
        )
        # Add as acquisition
        self.nwbfile.add_acquisition(table2)

        issues = self.validator.validate_file(self.nwbfile)

        # Should validate both tables with no issues
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_file_with_events_table(self):
        """Test validate_file with EventsTable object."""
        # Create EventsTable
        events_df = pd.DataFrame({
            "onset": [1.0, 2.0, 3.0],
            "duration": [0.5, 0.5, 0.5],
            "HED": ["Def/Go-stimulus", "Sensory-event", "Def/Stop-stimulus"],
        })

        events_table = get_events_table(
            name="events",
            description="Event data with HED tags",
            df=events_df,
            meanings={"categorical": {}, "value": {}},
        )
        self.nwbfile.add_acquisition(events_table)

        issues = self.validator.validate_file(self.nwbfile)

        # Should validate EventsTable with no issues
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    def test_validate_file_validates_eventstable_categorical(self):
        """Categorical HED in an EventsTable is validated via the table's sidecar.

        validate_file with ASSEMBLE_EVENTS does assembled (BIDS-style) validation of the EventsTable: the categorical
        column's per-level HED (from its MeaningsTable) is folded into the sidecar and validated, so
        an invalid categorical tag is attributed to the parent table and its categorical column. The
        MeaningsTable is not validated on its own.
        """
        events_df = pd.DataFrame({"onset": [1.0, 2.0], "event_type": ["go", "stop"]})
        meanings = {
            "categorical": {
                "event_type": {
                    "Levels": {"go": "go trial", "stop": "stop trial"},
                    "HED": {"go": "Sensory-event", "stop": "InvalidTagXYZ"},  # 'stop' is invalid
                }
            },
            "value": {},
        }
        events_table = get_events_table(
            name="events", description="Events with categorical HED", df=events_df, meanings=meanings
        )
        self.nwbfile.add_acquisition(events_table)

        issues = self.validator.validate_file(self.nwbfile, assemble=ASSEMBLE_EVENTS)
        # The bad categorical HED is a sidecar-level error, so validation of the table stops after the
        # sidecar step and the issue names the table, the categorical column, and the value; it is not
        # repeated for the rows that use the value.
        bad = [i for i in issues if i.get("code") == "TAG_INVALID"]
        self.assertEqual(len(bad), 1, f"expected one TAG_INVALID issue, got {len(bad)}: {issues}")
        self.assertEqual(bad[0].get("ec_table_name"), "events")
        self.assertEqual(bad[0].get("ec_filename"), self.nwbfile.identifier)
        self.assertEqual(bad[0].get("ec_sidecarColumnName"), "event_type")
        self.assertEqual(bad[0].get("ec_sidecarKeyName"), "stop")
        self.assertNotIn("ec_row", bad[0])

    def test_validate_file_validates_plain_table_categorical(self):
        """Categorical HED on a non-EventsTable DynamicTable is validated the same (assembled) way.

        With ASSEMBLE_ALL a plain DynamicTable is also assembled and validated via TabularInput
        (non-timeline, since it has no onset column), so its categorical HED is checked and attributed to
        the table and its categorical column.
        """
        from hdmf.common import MeaningsTable

        table = DynamicTable(
            name="trials",
            description="Trials with a categorical column",
            columns=[VectorData(name="condition", description="Condition", data=["a", "b"])],
        )
        meanings = MeaningsTable(target=table["condition"], description="Condition meanings")
        meanings.add_row(value="a", meaning="Condition A")
        meanings.add_row(value="b", meaning="Condition B")
        meanings.add_column(
            name="HED", description="HED tags", col_cls=HedTags, data=["Sensory-event", "InvalidTagXYZ"]
        )
        table.add_meanings_table(meanings)
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile, assemble=ASSEMBLE_ALL)
        bad = [i for i in issues if i.get("code") == "TAG_INVALID"]
        self.assertEqual(len(bad), 1, f"expected one TAG_INVALID issue, got {len(bad)}: {issues}")
        self.assertEqual(bad[0].get("ec_table_name"), "trials")
        self.assertEqual(bad[0].get("ec_filename"), self.nwbfile.identifier)
        self.assertEqual(bad[0].get("ec_sidecarColumnName"), "condition")
        self.assertEqual(bad[0].get("ec_sidecarKeyName"), "b")
        self.assertNotIn("ec_row", bad[0])

    def test_validate_file_unused_categorical_level(self):
        """A bad HED on a categorical level not present in the data is still caught.

        TabularInput only validates values that occur in the data, so this error is recovered from
        the explicit sidecar-metadata validation. It carries the table name and the sidecar
        column/key context (column/row context is not available for a metadata-level error).
        """
        # Data uses only 'go'; the unused level 'stop' has an invalid HED tag.
        events_df = pd.DataFrame({"onset": [1.0, 2.0], "event_type": ["go", "go"]})
        meanings = {
            "categorical": {
                "event_type": {
                    "Levels": {"go": "go trial", "stop": "stop trial"},
                    "HED": {"go": "Sensory-event", "stop": "InvalidTagXYZ"},
                }
            },
            "value": {},
        }
        events_table = get_events_table(
            name="events", description="Events with an unused categorical level", df=events_df, meanings=meanings
        )
        self.nwbfile.add_acquisition(events_table)

        issues = self.validator.validate_file(self.nwbfile)
        bad = [i for i in issues if i.get("code") == "TAG_INVALID"]
        self.assertEqual(len(bad), 1, f"expected the unused level's invalid tag to be caught: {issues}")
        self.assertEqual(bad[0].get("ec_filename"), self.nwbfile.identifier)
        self.assertEqual(bad[0].get("ec_sidecarColumnName"), "event_type")
        self.assertEqual(bad[0].get("ec_sidecarKeyName"), "stop")

    def test_validate_file_structural_sidecar_error(self):
        """A malformed brace in categorical HED is caught as a structural sidecar error.

        These reference/brace errors are only detected by Sidecar.validate(); the assembled-table
        step would otherwise miss them and surface misleading downstream errors.
        """
        from hdmf.common import MeaningsTable

        table = DynamicTable(
            name="trials",
            description="Trials with a malformed categorical HED",
            columns=[VectorData(name="condition", description="Condition", data=["a", "b"])],
        )
        meanings = MeaningsTable(target=table["condition"], description="Condition meanings")
        meanings.add_row(value="a", meaning="Condition A")
        meanings.add_row(value="b", meaning="Condition B")
        meanings.add_column(
            name="HED", description="HED tags", col_cls=HedTags, data=["Sensory-event", "Sensory-event {"]
        )
        table.add_meanings_table(meanings)
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile)
        codes = {i.get("code") for i in issues}
        self.assertIn("SIDECAR_BRACES_INVALID", codes, f"expected a structural sidecar error, got: {issues}")

    def test_validate_file_rejects_hedvaluevector_in_meanings(self):
        """R5: a HedValueVector column in a MeaningsTable is reported as MEANINGS_VALUE_VECTOR_INVALID."""
        from hdmf.common import MeaningsTable

        table = DynamicTable(
            name="trials",
            description="Trials with a categorical column",
            columns=[VectorData(name="condition", description="Condition", data=["a", "b"])],
        )
        meanings = MeaningsTable(target=table["condition"], description="Condition meanings")
        meanings.add_row(value="a", meaning="Condition A")
        meanings.add_row(value="b", meaning="Condition B")
        # Disallowed: a value template inside a MeaningsTable
        meanings.add_column(
            name="bad_template",
            description="not allowed",
            col_cls=HedValueVector,
            data=[1, 2],
            hed="Parameter-value/#",
        )
        table.add_meanings_table(meanings)
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile)
        self.assertEqual([issue["code"] for issue in issues], ["MEANINGS_VALUE_VECTOR_INVALID"])
        self.assertIn("HedValueVector", issues[0]["message"])
        self.assertIn("bad_template", issues[0]["message"])
        self.assertEqual(issues[0]["ec_table_name"], "trials")
        self.assertEqual(issues[0]["ec_filename"], self.nwbfile.identifier)

    def test_validate_file_value_column_error_in_plain_table(self):
        """A HedValueVector value column in a non-EventsTable table is validated (ASSEMBLE_ALL)."""
        table = DynamicTable(
            name="trials",
            description="Trials with a value column",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2]),
                HedValueVector(
                    name="reaction_time",
                    description="Reaction times",
                    data=[0.5, 0.6],
                    hed="InvalidValueTag/#",  # invalid template
                ),
            ],
        )
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile, assemble=ASSEMBLE_ALL)
        bad = [i for i in issues if i.get("code") == "TAG_INVALID"]
        self.assertGreaterEqual(len(bad), 1, f"expected the invalid value template to be caught: {issues}")
        self.assertEqual(bad[0].get("ec_filename"), self.nwbfile.identifier)

    def test_validate_file_valid_eventstable_timeline(self):
        """An EventsTable (time-anchored) with valid HED validates with no errors (ASSEMBLE_EVENTS)."""
        events_df = pd.DataFrame({"onset": [1.0, 2.0], "HED": ["Sensory-event", "Agent-action"]})
        events_table = get_events_table(
            name="events", description="Valid events", df=events_df, meanings={"categorical": {}, "value": {}}
        )
        # The assembled dataframe has an 'onset' column, so this is timeline (temporal) validation.
        self.assertIn("timestamp", events_table.colnames)
        self.nwbfile.add_acquisition(events_table)

        issues = self.validator.validate_file(self.nwbfile, assemble=ASSEMBLE_EVENTS)
        errors = [i for i in issues if i.get("severity", 0) == 1]
        self.assertEqual(len(errors), 0, f"unexpected errors for valid EventsTable: {errors}")

    def test_validate_file_with_value_vectors(self):
        """Test validate_file with HedValueVector columns."""
        # Create table with HedValueVector
        hed_values = HedValueVector(
            name="intensity",
            description="Stimulus intensities",
            data=[0.5, 0.6, 0.7],
            hed="Def/Go-stimulus, Luminance-contrast/#",
        )

        table = DynamicTable(
            name="trials",
            description="Trial data with HedValueVector",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3]),
                hed_values,
            ],
        )
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile)

        # Should validate HedValueVector with no issues
        self.assertIsInstance(issues, list)
        self.assertEqual(len(issues), 0, f"Expected no issues but got: {issues}")

    @staticmethod
    def _categorical_table(name, n_rows, level_hed, row_hed=None):
        """A table of n_rows with a categorical column annotated by a MeaningsTable and, optionally, a HED column.

        level_hed maps each categorical value to its HED string; the values cycle through the rows.
        """
        from hdmf.common import MeaningsTable

        values = list(level_hed)
        columns = [
            VectorData(name="condition", description="Condition", data=[values[i % len(values)] for i in range(n_rows)])
        ]
        if row_hed is not None:
            columns.append(HedTags(data=row_hed))
        table = DynamicTable(name=name, description="Categorical table", columns=columns)
        meanings = MeaningsTable(target=table["condition"], description="Condition meanings")
        for value in values:
            meanings.add_row(value=value, meaning=f"Condition {value}")
        meanings.add_column(name="HED", description="HED tags", col_cls=HedTags, data=[level_hed[v] for v in values])
        table.add_meanings_table(meanings)
        return table

    def test_validate_file_stops_after_sidecar_error(self):
        """A sidecar-level error stops validation of the table: it is reported once and no row issues follow."""
        n_rows = 200
        row_hed = ["Sensory-event"] * n_rows
        row_hed[7] = "InvalidRowTag"  # would be a row-level TAG_INVALID if validation continued
        table = self._categorical_table(
            "trials", n_rows, level_hed={"a": "Sensory-event", "b": "InvalidTagXYZ"}, row_hed=row_hed
        )
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile)

        self.assertEqual(len(issues), 1, f"expected only the sidecar issue, got: {issues}")
        self.assertEqual(issues[0].get("code"), "TAG_INVALID")
        self.assertEqual(issues[0].get("ec_sidecarKeyName"), "b")
        self.assertTrue(all("ec_row" not in issue for issue in issues))

    def test_validate_file_sidecar_warning_does_not_stop(self):
        """A sidecar warning alone does not stop validation; row-level errors are still reported."""
        row_hed = ["Sensory-event", "InvalidRowTag", "Sensory-event", "Sensory-event"]
        # 'Item/Extended-thing' is valid but produces a TAG_EXTENDED warning when warnings are checked
        table = self._categorical_table(
            "trials", 4, level_hed={"a": "Item/Extended-thing", "b": "Agent-action"}, row_hed=row_hed
        )
        self.nwbfile.add_acquisition(table)

        issues = self.validator.validate_file(self.nwbfile, ErrorHandler(check_for_warnings=True))

        codes = {issue.get("code") for issue in issues}
        self.assertIn("TAG_EXTENDED", codes, f"expected the sidecar warning to be reported: {issues}")
        row_errors = [issue for issue in issues if issue.get("code") == "TAG_INVALID"]
        self.assertEqual(len(row_errors), 1, f"expected the row-level error to be reported: {issues}")
        self.assertIn("ec_row", row_errors[0])

    def test_validate_file_issues_carry_table_name(self):
        """Every issue from validate_file carries its table in ec_table_name, on both the sidecar and the row path."""
        sidecar_bad = self._categorical_table("sidecar_bad", 3, level_hed={"a": "Sensory-event", "b": "InvalidTagXYZ"})
        rows_bad = DynamicTable(
            name="rows_bad",
            description="Only a row-level error",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2]),
                HedTags(data=["Sensory-event", "InvalidRowTag"]),
            ],
        )
        self.nwbfile.add_acquisition(sidecar_bad)
        self.nwbfile.add_acquisition(rows_bad)

        issues = self.validator.validate_file(self.nwbfile)

        by_table = {}
        for issue in issues:
            by_table.setdefault(issue.get("ec_table_name"), []).append(issue)
        self.assertEqual(set(by_table), {"sidecar_bad", "rows_bad"}, f"unexpected table names: {by_table.keys()}")
        self.assertTrue(all("ec_sidecarKeyName" in issue for issue in by_table["sidecar_bad"]))
        self.assertTrue(all("ec_row" in issue for issue in by_table["rows_bad"]))

    def test_validate_file_no_hed_metadata(self):
        """Test validate_file raises error when HedLabMetaData is missing."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from hed.errors import HedFileError
        from pynwb import NWBFile

        # Create NWB file without HED metadata
        nwbfile_no_hed = NWBFile(
            session_description="Test session without HED",
            identifier="test_file_002",
            session_start_time=datetime(2024, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("US/Pacific")),
        )

        with self.assertRaises(HedFileError) as cm:
            self.validator.validate_file(nwbfile_no_hed)
        self.assertIn("does not have a valid HED schema", str(cm.exception))

    def test_validate_file_schema_version_mismatch(self):
        """Test validate_file raises error when schema versions don't match."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from hed.errors import HedFileError
        from pynwb import NWBFile

        # Create NWB file with different schema version
        nwbfile_different = NWBFile(
            session_description="Test session with different schema",
            identifier="test_file_003",
            session_start_time=datetime(2024, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("US/Pacific")),
        )

        # Add HED metadata with different schema version
        different_metadata = HedLabMetaData(hed_schema_version="8.3.0")
        nwbfile_different.add_lab_meta_data(different_metadata)

        with self.assertRaises(HedFileError) as cm:
            self.validator.validate_file(nwbfile_different)
        self.assertIn("does not match validator schema version", str(cm.exception))

    @staticmethod
    def _file_with_schema(version, identifier):
        """An NWB file carrying a HedLabMetaData for version and one table with a per-row HED column."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from pynwb import NWBFile

        nwbfile = NWBFile(
            session_description="Schema version comparison",
            identifier=identifier,
            session_start_time=datetime(2024, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("US/Pacific")),
        )
        nwbfile.add_lab_meta_data(HedLabMetaData(hed_schema_version=version))
        table = DynamicTable(name="events", description="d", columns=[HedTags(data=["Red", "Blech"])])
        nwbfile.add_acquisition(table)
        return nwbfile

    def test_validate_file_schema_group(self):
        """A file whose metadata is a schema group validates; the comparison does not read .version."""
        metadata = HedLabMetaData(hed_schema_version=["8.5.0", "sc:score_2.2.0"])
        nwbfile = self._file_with_schema(["8.5.0", "sc:score_2.2.0"], "group_file")
        issues = HedNWBValidator(metadata).validate_file(nwbfile)
        self.assertEqual([issue["code"] for issue in issues], ["TAG_INVALID"])

    def test_validate_file_schema_versions_compared_as_loaded(self):
        """Two spellings that load the same merged schema agree; a comma string is not a false mismatch."""
        from hed.errors import HedFileError

        comma = HedLabMetaData(hed_schema_version="8.5.0,score_2.2.0")
        # The merged schema's own version is "score_2.2.0", which is not the stored string
        self.assertNotEqual(comma.get_hed_schema().version, comma.get_hed_schema_version())
        issues = HedNWBValidator(comma).validate_file(self._file_with_schema("8.5.0,score_2.2.0", "comma_file"))
        self.assertEqual([issue["code"] for issue in issues], ["TAG_INVALID"])
        json_list = HedLabMetaData(hed_schema_version='["8.5.0","score_2.2.0"]')
        issues = HedNWBValidator(json_list).validate_file(self._file_with_schema("8.5.0,score_2.2.0", "mixed_file"))
        self.assertEqual([issue["code"] for issue in issues], ["TAG_INVALID"])
        # A different group is still a mismatch, and the message names both stored strings
        with self.assertRaises(HedFileError) as cm:
            HedNWBValidator(json_list).validate_file(self._file_with_schema(["8.5.0", "sc:score_2.2.0"], "other"))
        self.assertIn('["8.5.0", "sc:score_2.2.0"]', str(cm.exception))
        self.assertIn('["8.5.0","score_2.2.0"]', str(cm.exception))

    def test_validate_file_none_input(self):
        """Test validate_file with None input."""
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_file(None)
        self.assertIn("not a valid NWBFile instance", str(cm.exception))

    def test_validate_file_invalid_type(self):
        """Test validate_file with invalid type input."""
        with self.assertRaises(ValueError) as cm:
            self.validator.validate_file("not an nwb file")
        self.assertIn("not a valid NWBFile instance", str(cm.exception))

    def test_validate_file_mixed_valid_invalid_tables(self):
        """Test validate_file with mix of valid and invalid tables."""
        # Add valid table
        valid_tags = HedTags(data=["Sensory-event", "Def/Go-stimulus"])
        valid_table = DynamicTable(
            name="valid_trials",
            description="Valid trial data",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1, 2]),
                valid_tags,
            ],
        )
        self.nwbfile.add_acquisition(valid_table)

        # Add invalid table
        invalid_tags = HedTags(data=["InvalidTag123", "BadTag456"])
        invalid_table = DynamicTable(
            name="invalid_responses",
            description="Invalid response data",
            columns=[
                VectorData(name="response_id", description="Response IDs", data=[1, 2]),
                invalid_tags,
            ],
        )
        self.nwbfile.add_acquisition(invalid_table)

        issues = self.validator.validate_file(self.nwbfile)

        # Should have issues only from the invalid table
        self.assertIsInstance(issues, list)
        self.assertGreater(len(issues), 0, "Expected validation issues from invalid table")

        # Check that issues are from the invalid table
        self.assertTrue(any("invalid_responses" in str(issue) for issue in issues))

    def test_validate_file_with_custom_error_handler(self):
        """Test validate_file with custom error handler."""
        # Add table with some issues
        tags = HedTags(data=["Sensory-event"])  # Simple valid tag
        table = DynamicTable(
            name="trials",
            description="Trial data",
            columns=[
                VectorData(name="trial_id", description="Trial IDs", data=[1]),
                tags,
            ],
        )
        self.nwbfile.add_acquisition(table)

        # Use error handler that checks for warnings
        error_handler = ErrorHandler(check_for_warnings=True)
        issues = self.validator.validate_file(self.nwbfile, error_handler)

        self.assertIsInstance(issues, list)


class TestValidateRepeatedAnnotations(unittest.TestCase):
    """Test class for the single-column helpers on columns that repeat an annotation: distinct reporting."""

    def setUp(self):
        """Set up test data."""
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")
        self.validator = HedNWBValidator(self.hed_metadata)

    def test_validate_vector_reports_a_repeated_annotation_once_with_row_count(self):
        """Test that an invalid annotation is one issue at its first row with the number of rows holding it."""
        repeated_tags = HedTags(data=["NonExistentEvent", "Sensory-event", "NonExistentEvent", "n/a", ""])

        issues = self.validator.validate_vector(repeated_tags)

        self.assertEqual([issue["code"] for issue in issues], ["TAG_INVALID"])
        self.assertEqual((issues[0]["ec_column"], issues[0]["ec_row"], issues[0]["row_count"]), ("HED", 0, 2))

    def test_validate_vector_result_does_not_depend_on_repetition(self):
        """Test that repeating the rows of a column changes only the row count of the issues reported."""
        distinct_issues = self.validator.validate_vector(HedTags(data=["Sensory-event", "NonExistentEvent"]))
        repeated_issues = self.validator.validate_vector(
            HedTags(data=["Sensory-event", "NonExistentEvent", "Sensory-event", "NonExistentEvent"])
        )

        self.assertEqual([issue["code"] for issue in distinct_issues], ["TAG_INVALID"])
        self.assertEqual([issue["code"] for issue in repeated_issues], ["TAG_INVALID"])
        self.assertEqual((distinct_issues[0]["row_count"], repeated_issues[0]["row_count"]), (1, 2))

    def test_validate_vector_runs_the_group_level_checks(self):
        """Test that a cell-level group error is found without a table: the helper never assembles rows."""
        issues = self.validator.validate_vector(HedTags(data=["Red", "(Onset)", "(Onset)"]))
        self.assertEqual([issue["code"] for issue in issues], ["TEMPORAL_TAG_ERROR"])
        self.assertEqual((issues[0]["ec_row"], issues[0]["row_count"]), (1, 2))

    def test_validate_value_vector_reports_a_repeated_value_once_with_row_count(self):
        """Test that the values of a HedValueVector are reported by distinct value."""
        repeated_values = HedValueVector(
            name="duration",
            description="Duration values with HED template",
            data=["0.5", "1.0", "0.5", "1.0"] * 25,
            hed="(Duration/# s, (Sensory-event))",
        )
        self.assertEqual(self.validator.validate_value_vector(repeated_values), [])

        bad_values = HedValueVector(name="duration", description="d", data=["0.5", "x", "x"], hed="Age/# s")
        issues = self.validator.validate_value_vector(bad_values)
        self.assertEqual(
            [(i["code"], i["ec_column"], i["ec_row"], i["row_count"]) for i in issues],
            [("VALUE_INVALID", "duration", 1, 2)],
        )


class TestValidateFromDisk(unittest.TestCase):
    """Test that per-column validation of a table read back from an HDF5 file matches the in-memory result."""

    def setUp(self):
        """Write a table with a HedTags column and a HedValueVector column to a temporary NWB file."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from pynwb import NWBHDF5IO, NWBFile

        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")
        self.validator = HedNWBValidator(self.hed_metadata)

        # 200 rows drawn from three valid annotations and one invalid one, plus the skippable values
        hed_data = ["Sensory-event", "Agent-action", "InvalidTagXYZ", "(Sensory-event, Visual-presentation)"] * 50
        hed_data[0] = "n/a"
        hed_data[1] = ""
        age_data = [float(i) for i in range(200)]
        age_data[5] = float("nan")  # skipped by validate_value_vector

        self.table = DynamicTable(
            name="events",
            description="Events with HED annotations",
            columns=[
                VectorData(name="onset", description="Onsets", data=[float(i) for i in range(200)]),
                HedTags(data=hed_data),
                HedValueVector(name="age", description="Ages", data=age_data, hed="Age/#"),
            ],
        )
        nwbfile = NWBFile(
            session_description="Test session for validation from disk",
            identifier="test_from_disk",
            session_start_time=datetime(2024, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("US/Pacific")),
        )
        nwbfile.add_lab_meta_data(self.hed_metadata)
        nwbfile.add_acquisition(self.table)

        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp_dir.name, "from_disk.nwb")
        with NWBHDF5IO(self.path, "w") as io:
            io.write(nwbfile)
        self.io = NWBHDF5IO(self.path, "r")
        self.read_table = self.io.read().acquisition["events"]

    def tearDown(self):
        self.io.close()
        self.temp_dir.cleanup()

    @staticmethod
    def _summary(issues):
        return [(issue["code"], issue.get("ec_column"), issue.get("ec_row")) for issue in issues]

    def test_validate_table_from_disk_matches_in_memory(self):
        """Test that the issues from a file-backed table equal those from the same table in memory."""
        in_memory = self.validator.validate_table(self.table)
        from_disk = self.validator.validate_table(self.read_table)

        self.assertGreater(len(in_memory), 0)
        self.assertEqual(self._summary(from_disk), self._summary(in_memory))
        # The invalid annotation is reported once with the 50 rows holding it; the values column is clean
        self.assertEqual([(issue["code"], issue["row_count"]) for issue in from_disk], [("TAG_INVALID", 50)])
        self.assertTrue(all(issue.get("ec_column") == "HED" for issue in from_disk))
        self.assertTrue(all(issue.get("ec_table_name") == "events" for issue in from_disk))

    def test_validate_vector_from_disk_reads_the_column_once(self):
        """Test that a file-backed HedTags column is read in one slice, not one element at a time.

        Only the text column is guarded: hdmf wraps a text dataset in its pure-Python StrDataset, whose
        __getitem__ can be spied on. A numeric column is a bare h5py Dataset (Cython), which cannot be patched.
        """
        hed_column = self.read_table["HED"]
        data_cls = type(hed_column.data)

        with patch.object(data_cls, "__getitem__", autospec=True, side_effect=data_cls.__getitem__) as reads:
            issues = self.validator.validate_vector(hed_column)

        self.assertEqual(reads.call_count, 1)
        self.assertEqual([(issue["code"], issue["row_count"]) for issue in issues], [("TAG_INVALID", 50)])

    def test_dynamic_table_source_from_disk(self):
        """Test the column source on a file-backed table: distinct values read once, assembly on request."""
        from hed.models import ColumnSource, TabularInput

        from ndx_hed.utils.hed_nwb_validator import _DynamicTableSource

        source = _DynamicTableSource(
            self.read_table, self.validator.hed_schema, self.validator.def_dict, assemble=False, sidecar=None
        )
        self.assertIsInstance(source, ColumnSource)
        self.assertEqual(source.column_names(), ["onset", "HED", "age"])
        hed_distinct = source.distinct_values("HED")
        self.assertEqual(sorted(hed_distinct), sorted(set(self.table["HED"].data[2:])))
        self.assertEqual(hed_distinct["InvalidTagXYZ"][:2], [2, 6])
        self.assertEqual(len(hed_distinct["InvalidTagXYZ"]), 50)
        self.assertEqual(source.distinct_values("age"), {})  # float dtype under textClass: not read
        self.assertEqual(source.distinct_values("no_such_column"), {})
        self.assertIsNone(source.as_base_input())

        assembling = _DynamicTableSource(
            self.read_table, self.validator.hed_schema, self.validator.def_dict, assemble=True, sidecar=None
        )
        self.assertIsInstance(assembling.as_base_input(), TabularInput)


class TestValidateNonStringCategorical(unittest.TestCase):
    """Test categorical HED on boolean and integer columns, in memory and read back from an HDF5 file.

    A column read from a file holds numpy scalars (numpy.bool, numpy.int64), which json.dumps refuses as
    sidecar keys, and json.dumps writes the Python key True as "true" where the column value is "True".
    """

    def setUp(self):
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")
        self.validator = HedNWBValidator(self.hed_metadata)
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _nwbfile(self, values, level_hed):
        """A file whose table has a categorical column, its MeaningsTable HED, and "Sensory-event" in every row."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from pynwb import NWBFile

        table = DynamicTable(
            name="trials_hed",
            description="Trials",
            columns=[
                VectorData(name="condition", description="Condition", data=values),
                HedTags(data=["Sensory-event"] * len(values)),
            ],
        )
        meanings = MeaningsTable(target=table["condition"], description="Condition meanings")
        meanings.add_column(name="HED", description="HED of each condition", col_cls=HedTags)
        for value, hed in level_hed.items():
            meanings.add_row(value=value, meaning=f"Condition {value}", HED=hed)
        table.add_meanings_table(meanings)
        nwbfile = NWBFile(
            session_description="Test session for non-string categorical HED",
            identifier="test_non_string_categorical",
            session_start_time=datetime(2024, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("US/Pacific")),
        )
        nwbfile.add_lab_meta_data(self.hed_metadata)
        nwbfile.add_acquisition(table)
        return nwbfile

    def _summaries_in_memory_and_from_disk(self, values, level_hed):
        """Validate the table in memory and read back from a file, with warnings and the rows assembled (the
        table has no onset column), and summarize both."""
        from pynwb import NWBHDF5IO

        def summary(table):
            issues = self.validator.validate_table(table, ErrorHandler(check_for_warnings=True), ASSEMBLE_ALL)
            return [(issue["code"], issue.get("ec_row")) for issue in issues]

        nwbfile = self._nwbfile(values, level_hed)
        in_memory = summary(nwbfile.acquisition["trials_hed"])
        path = os.path.join(self.temp_dir.name, "categorical.nwb")
        with NWBHDF5IO(path, "w") as io:
            io.write(nwbfile)
        with NWBHDF5IO(path, "r") as io:
            from_disk = summary(io.read().acquisition["trials_hed"])
        return in_memory, from_disk

    def test_boolean_categorical(self):
        """Test that the HED of a boolean value applies to its rows: the repeated tag is found only there."""
        in_memory, from_disk = self._summaries_in_memory_and_from_disk(
            [True, False, True], {True: "Sensory-event", False: "Agent-action"}
        )

        self.assertEqual(in_memory, [("TAG_EXPRESSION_REPEATED", 0), ("TAG_EXPRESSION_REPEATED", 2)])
        self.assertEqual(from_disk, in_memory)

    def test_integer_categorical(self):
        """Test that the HED of an integer value applies to its rows: the repeated tag is found only there."""
        in_memory, from_disk = self._summaries_in_memory_and_from_disk(
            [1, 2, 2], {1: "Agent-action", 2: "Sensory-event"}
        )

        self.assertEqual(in_memory, [("TAG_EXPRESSION_REPEATED", 1), ("TAG_EXPRESSION_REPEATED", 2)])
        self.assertEqual(from_disk, in_memory)

    def test_valid_boolean_categorical(self):
        """Test that a valid boolean categorical annotation reports nothing, not even SIDECAR_KEY_MISSING."""
        in_memory, from_disk = self._summaries_in_memory_and_from_disk(
            [True, False], {True: "Agent-action", False: "Red"}
        )

        self.assertEqual(in_memory, [])
        self.assertEqual(from_disk, [])


class TestHedDurationVectorValidation(unittest.TestCase):
    """Test that a HedDurationVector is validated as a HedValueVector is (rules R5 and R7)."""

    def setUp(self):
        self.hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")
        self.validator = HedNWBValidator(self.hed_metadata)
        self.template = "(Duration/# s, (Sensory-event))"

    def _events(self, durations, template=None, columns=()):
        return EventsTable(
            name="events",
            description="e",
            columns=[
                TimestampVectorData(name="timestamp", description="t", data=[float(i) for i in range(len(durations))]),
                HedDurationVector(name="duration", description="d", data=durations, hed=template or self.template),
                *columns,
            ],
        )

    @staticmethod
    def _summary(issues):
        return [(issue["code"], issue.get("ec_row"), issue.get("row_count")) for issue in issues]

    def test_valid_durations(self):
        """Test that valid durations, NaN included, give no issues in either mode."""
        events = self._events([0.5, float("nan"), 1.0])
        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            with self.subTest(assemble=assemble):
                self.assertEqual(self.validator.validate_table(events, assemble=assemble), [])

    def test_infinite_duration_is_value_invalid(self):
        """Test rule R7: an infinite duration fails the numeric value class, at its row, in both modes."""
        events = self._events([0.5, float("inf"), float("inf")])
        for assemble in (ASSEMBLE_ALL, NO_ASSEMBLY):
            with self.subTest(assemble=assemble):
                issues = self.validator.validate_table(events, assemble=assemble)
                self.assertEqual(self._summary(issues), [("VALUE_INVALID", 1, 2)])
                self.assertEqual(issues[0]["ec_column"], "duration")

    def test_only_hed_is_the_duration_template(self):
        """Test that a table whose only HED is its duration template is validated, not skipped as HED-free."""
        events = self._events([0.5, 1.0], template="(Duration/# s, (NotATag))")
        self.assertEqual([issue["code"] for issue in self.validator.validate_table(events)], ["TAG_INVALID"])

    def test_reference_to_duration_resolves(self):
        """Test that a {duration} reference in categorical HED resolves to the duration template."""
        code = VectorData(name="code", description="c", data=["face", "face"])
        events = self._events([0.5, 1.0], template="Duration/# s", columns=[code])
        meanings = MeaningsTable(target=events["code"], description="m")
        meanings.add_row(value="face", meaning="A face")
        meanings.add_column(name="HED", description="h", col_cls=HedTags, data=["({duration}, (Sensory-event))"])
        events.add_meanings_table(meanings)
        self.assertEqual(self.validator.validate_table(events), [])

    def test_hed_duration_vector_in_meanings_table(self):
        """Test rule R5: a HedDurationVector in a MeaningsTable is MEANINGS_VALUE_VECTOR_INVALID."""
        table = DynamicTable(
            name="trials", description="d", columns=[VectorData(name="condition", description="c", data=["a", "b"])]
        )
        meanings = MeaningsTable(target=table["condition"], description="m")
        meanings.add_row(value="a", meaning="A")
        meanings.add_row(value="b", meaning="B")
        meanings.add_column(
            name="duration", description="no", col_cls=HedDurationVector, data=[1.0, 2.0], hed=self.template
        )
        table.add_meanings_table(meanings)
        issues = self.validator.validate_table(table)
        self.assertEqual([issue["code"] for issue in issues], ["MEANINGS_VALUE_VECTOR_INVALID"])
        self.assertIn("duration", issues[0]["message"])

    def test_validate_value_vector(self):
        """Test that the single-column helper takes a HedDurationVector."""
        events = self._events([0.5, float("inf")])
        self.assertEqual(
            [(issue["code"], issue["ec_row"]) for issue in self.validator.validate_value_vector(events["duration"])],
            [("VALUE_INVALID", 1)],
        )

    def test_validate_file_from_disk(self):
        """Test that a HedDurationVector read back from a file is validated the same as in memory."""
        from datetime import datetime, timezone

        from pynwb import NWBHDF5IO, NWBFile

        events = self._events([0.5, float("inf")])
        nwbfile = NWBFile(session_description="s", identifier="duration", session_start_time=datetime.now(timezone.utc))
        nwbfile.add_lab_meta_data(self.hed_metadata)
        nwbfile.add_events_table(events)
        in_memory = self._summary(self.validator.validate_file(nwbfile))
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "duration.nwb")
            with NWBHDF5IO(path, "w") as io:
                io.write(nwbfile)
            with NWBHDF5IO(path, "r") as io:
                from_disk = self._summary(self.validator.validate_file(io.read()))
        self.assertEqual(in_memory, [("VALUE_INVALID", 1, 1)])
        self.assertEqual(from_disk, in_memory)


if __name__ == "__main__":
    unittest.main()
