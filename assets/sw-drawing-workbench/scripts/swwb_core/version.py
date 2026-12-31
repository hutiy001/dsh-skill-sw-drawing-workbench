"""Version constants for the V2 core runtime.

The package version remains the DSH bundle version. The API and schema versions
are independent so a compatible plugin patch does not force a data migration.
"""

WORKBENCH_VERSION = "2.0.1"
API_VERSION = "1"
SCHEMA_VERSION = "1"
MIN_PYTHON = (3, 8)
TARGET_SOLIDWORKS = "2024"
