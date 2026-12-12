#!/usr/bin/env python3
"""
HED Validation Example
======================

This example demonstrates how to validate HED annotations in NWB files using
the HedNWBValidator class.

"""

from datetime import datetime, timezone

from hdmf.common import MeaningsTable
from hed.errors import ErrorHandler, ErrorSeverity, get_printable_issue_string
from pynwb import NWBFile
from pynwb.core import DynamicTable, VectorData
from pynwb.event import EventsTable

from ndx_hed import HedLabMetaData, HedTags, HedValueVector
from ndx_hed.utils.hed_nwb_validator import ASSEMBLE_ALL, ASSEMBLE_EVENTS, HedNWBValidator


def create_test_data():
    """Create NWB file with both valid and invalid HED annotations for testing"""
    print("Creating test data with valid and invalid HED annotations...")

    nwbfile = NWBFile(
        session_description="HED validation test data",
        identifier="hed_validation_example",
        session_start_time=datetime.now(timezone.utc),
    )

    # Add HED schema metadata
    hed_metadata = HedLabMetaData(hed_schema_version="8.5.0")
    nwbfile.add_lab_meta_data(hed_metadata)

    # Table 1: Valid HED annotations from DynamicTable
    valid_table = DynamicTable(
        name="valid_events",
        description="Events with valid HED annotations",
        columns=[
            VectorData(name="event_time", description="Event times", data=[1.0, 2.0, 3.0]),
            HedTags(
                data=["Sensory-event, Visual-presentation", "Agent-action, Participant-response", "Experimental-trial"]
            ),
        ],
    )

    # Table 2: Invalid HED annotations
    invalid_table = DynamicTable(
        name="invalid_events",
        description="Events with invalid HED annotations",
        columns=[
            VectorData(name="event_time", description="Event times", data=[1.0, 2.0, 3.0]),
            HedTags(
                data=[
                    "InvalidTag123",  # Not a valid HED tag
                    "NonExistentEvent",  # Not in HED schema
                    "BadTag/WithSlash",  # Unknown base tag (BadTag)
                ]
            ),
        ],
    )

    # Table 3: Mixed valid/invalid
    mixed_table = DynamicTable(
        name="mixed_events",
        description="Events with mixed HED annotations",
        columns=[
            VectorData(name="event_time", description="Event times", data=[1.0, 2.0, 3.0, 4.0]),
            HedTags(
                data=[
                    "Sensory-event",  # Valid
                    "InvalidMixedTag",  # Invalid
                    "Agent-action, (Press, Push-button)",  # Valid
                    "AnotherBadTag",  # Invalid
                ]
            ),
        ],
    )

    # Table 4: HedValueVector with issues
    value_vector_table = DynamicTable(
        name="value_vector_events",
        description="Events with HedValueVector",
        columns=[
            VectorData(name="trial_id", description="Trial IDs", data=[1, 2, 3]),
            HedValueVector(
                name="reaction_time",
                description="Response times",
                data=[0.5, 0.7, 0.3],
                hed="Behavioral-evidence, InvalidValueTag/#",  # Contains invalid tag
            ),
        ],
    )

    # Add tables to NWB file
    nwbfile.add_acquisition(valid_table)
    nwbfile.add_acquisition(invalid_table)
    nwbfile.add_acquisition(mixed_table)
    nwbfile.add_acquisition(value_vector_table)

    return nwbfile, hed_metadata


def validate_individual_components(validator, nwbfile):
    """Demonstrate validation of individual components"""
    print("\n1. Validating individual table components...")

    # Get tables from NWB file
    valid_table = nwbfile.acquisition["valid_events"]
    invalid_table = nwbfile.acquisition["invalid_events"]
    mixed_table = nwbfile.acquisition["mixed_events"]

    # Validate individual HedTags columns
    print("\n   Validating HedTags columns:")

    # Valid column
    valid_column = valid_table["HED"]
    valid_issues = validator.validate_vector(valid_column)
    print(f"   - Valid column: {len(valid_issues)} issues found")

    # Invalid column
    invalid_column = invalid_table["HED"]
    invalid_issues = validator.validate_vector(invalid_column)
    print(f"   - Invalid column: {len(invalid_issues)} issues found")
    if invalid_issues:
        # get_printable_issue_string (hedtools) formats issues with their column and row
        print(get_printable_issue_string(invalid_issues[:2], title="     First two issues:"))

    # Mixed column
    mixed_column = mixed_table["HED"]
    mixed_issues = validator.validate_vector(mixed_column)
    print(f"   - Mixed column: {len(mixed_issues)} issues found")

    # A HedValueVector column: the template is validated first, and the values only if it is valid
    print("\n   Validating a HedValueVector column:")
    value_column = nwbfile.acquisition["value_vector_events"]["reaction_time"]
    value_issues = validator.validate_value_vector(value_column)
    print(f"   - Template '{value_column.hed}': {len(value_issues)} issues found")
    for issue in value_issues:
        print(f"     {issue['code']}: {issue['message']}")


def validate_tables(validator, nwbfile):
    """Demonstrate table-level validation: column by column by default, rows joined with assemble=ASSEMBLE_ALL"""
    print("\n2. Validating complete tables...")

    tables = [
        ("valid_events", "Valid table"),
        ("invalid_events", "Invalid table"),
        ("mixed_events", "Mixed table"),
        ("value_vector_events", "HedValueVector table"),
    ]

    for table_name, description in tables:
        table = nwbfile.acquisition[table_name]
        # validate_table checks the structure, the column metadata (templates, categorical HED, definitions),
        # the values of each HedValueVector, and the HED column, each column on its own (the default,
        # NO_ASSEMBLY).
        issues = validator.validate_table(table)
        print(f"   - {description}: {len(issues)} issues found")

        if issues:
            # Show error breakdown
            error_count = sum(1 for issue in issues if issue["severity"] == ErrorSeverity.ERROR)
            warning_count = len(issues) - error_count
            print(f"     (Errors: {error_count}, Warnings: {warning_count})")

    # Each distinct annotation is validated once and reported at its first row with the number of rows that
    # hold it, so a misspelled tag repeated down a column is one issue, not one per row.
    invalid_table = nwbfile.acquisition["invalid_events"]
    issues = validator.validate_table(invalid_table)
    print(f"   - Invalid table, column by column: {len(issues)} distinct issues")
    for issue in issues[:2]:
        print(f"     Row {issue.get('ec_row')} ({issue.get('row_count')} rows): {issue.get('message')}")

    # assemble=ASSEMBLE_ALL also joins each row's HED (the HED column, categorical HED, and value templates)
    # into one annotation and validates it as a whole. An error in a column stops validation before the rows
    # are joined, so this table reports the same issues; a tag repeated between two columns of a row would be
    # found only here. ASSEMBLE_EVENTS joins the rows only of a table with an onset column (section 3).
    issues = validator.validate_table(invalid_table, assemble=ASSEMBLE_ALL)
    print(f"   - Invalid table, rows joined: {len(issues)} issues")


def validate_events_table(validator):
    """Demonstrate EventsTable validation"""
    print("\n3. Validating EventsTable...")

    # Create EventsTable with HED issues
    events_table = EventsTable(name="test_events", description="EventsTable with validation issues")

    events_table.add_column(name="HED", description="Event HED annotations", data=[], col_cls=HedTags)  # Start empty

    # Add rows of data
    events = [
        {"timestamp": 1.0, "HED": "Sensory-event"},  # Valid
        {"timestamp": 2.0, "HED": "InvalidEventTag"},  # Invalid
        {"timestamp": 3.0, "HED": "Agent-action, Press"},  # Valid
    ]

    for event in events:
        events_table.add_row(event)

    # An EventsTable is validated with validate_table like any other table. Its timestamp column is the BIDS
    # onset column, so with assemble=ASSEMBLE_EVENTS its rows are joined and HED's temporal constructs are
    # checked across rows as well.
    issues = validator.validate_table(events_table, assemble=ASSEMBLE_EVENTS)
    print(f"   - EventsTable: {len(issues)} issues found")

    if issues:
        print("     Sample issues:")
        for _i, issue in enumerate(issues[:2]):
            row = issue.get("ec_row", "unknown")
            message = issue.get("message", "Unknown error")
            print(f"       Row {row}: {message}")


def validate_entire_file(validator, nwbfile):
    """Demonstrate file-level validation"""
    print("\n4. Validating entire NWB file...")

    # Validate the entire file. ASSEMBLE_EVENTS joins the rows of the tables with an onset column, whose rows
    # are events, and checks every other table column by column.
    all_issues = validator.validate_file(nwbfile, assemble=ASSEMBLE_EVENTS)

    print(f"   - Total issues found: {len(all_issues)}")

    if all_issues:
        # Categorize issues
        error_count = sum(1 for issue in all_issues if issue["severity"] == ErrorSeverity.ERROR)
        warning_count = len(all_issues) - error_count

        print(f"     Errors: {error_count}")
        print(f"     Warnings: {warning_count}")

        # Show issues by table (ec_filename is the file identifier; the table is in ec_table_name)
        table_issues = {}
        for issue in all_issues:
            table_name = issue.get("ec_table_name", "unknown")
            if table_name not in table_issues:
                table_issues[table_name] = []
            table_issues[table_name].append(issue)

        print("     Issues by table:")
        for table_name, issues in table_issues.items():
            print(f"       {table_name}: {len(issues)} issues")


def demonstrate_custom_error_handler(validator, nwbfile):
    """Demonstrate using custom ErrorHandler"""
    print("\n5. Using custom ErrorHandler...")

    # A table whose HED is valid but draws a warning: Building/House extends the schema tag Building
    style_table = DynamicTable(
        name="style_events",
        description="Events whose HED draws a warning",
        columns=[
            VectorData(name="event_time", description="Event times", data=[1.0, 2.0]),
            HedTags(data=["Sensory-event, Visual-presentation, (Image, Building/House)", "Sensory-event"]),
        ],
    )

    # Create custom error handler that includes warnings
    error_handler = ErrorHandler(check_for_warnings=True)
    issues = validator.validate_table(style_table, error_handler)
    print(f"   - Issues with warnings enabled: {len(issues)}")
    for issue in issues:
        print(f"     {issue['code']}: {issue['message']}")

    # Compare with the default handler, which drops warnings
    issues_no_warnings = validator.validate_table(style_table)
    print(f"   - Issues with warnings disabled: {len(issues_no_warnings)}")


def demonstrate_structural_rules(validator):
    """Demonstrate the two ndx-hed error codes for HED columns of the wrong type"""
    print("\n6. Structural rules for HED columns...")

    # A column named HED must be a HedTags: a plain VectorData named HED is HED_COLUMN_TYPE_INVALID,
    # and the table's HED is not validated further
    table = DynamicTable(
        name="wrong_hed_column",
        description="A plain VectorData named HED",
        columns=[VectorData(name="HED", description="Not a HedTags", data=["Sensory-event", "Agent-action"])],
    )
    for issue in validator.validate_table(table):
        print(f"   - {issue['code']}: {issue['message']}")

    # A HedValueVector must not appear in a MeaningsTable: MEANINGS_VALUE_VECTOR_INVALID
    table = DynamicTable(
        name="condition_events",
        description="A categorical column whose MeaningsTable holds a HedValueVector",
        columns=[VectorData(name="condition", description="Condition", data=["easy", "hard"])],
    )
    meanings = MeaningsTable(target=table["condition"], description="Meanings of the condition values")
    meanings.add_row(value="easy", meaning="Easy condition")
    meanings.add_row(value="hard", meaning="Hard condition")
    meanings.add_column(
        name="difficulty", description="Not allowed here", col_cls=HedValueVector, data=[1, 2], hed="Parameter-value/#"
    )
    table.add_meanings_table(meanings)
    for issue in validator.validate_table(table):
        print(f"   - {issue['code']}: {issue['message']}")


def main():
    # Create test data
    nwbfile, hed_metadata = create_test_data()

    # Create validator
    print("Creating HED validator...")
    validator = HedNWBValidator(hed_metadata)
    print(f"Validator schema version: {hed_metadata.hed_schema_version}")

    # Demonstrate different validation approaches
    validate_individual_components(validator, nwbfile)
    validate_tables(validator, nwbfile)
    validate_events_table(validator)
    validate_entire_file(validator, nwbfile)
    demonstrate_custom_error_handler(validator, nwbfile)
    demonstrate_structural_rules(validator)

    print("\n[OK] HED validation demonstration complete!")
    print("Use the validation results to identify and fix HED annotation issues.")

    return nwbfile, validator


if __name__ == "__main__":
    nwbfile, validator = main()
