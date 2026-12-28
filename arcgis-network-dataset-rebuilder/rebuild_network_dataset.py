"""
Script Name: rebuild_network_dataset.py
Version: 2.0.0
License: Apache-2.0

Description:
    End-to-end scheduled maintenance for an enterprise geodatabase
    network dataset used for routing (ArcGIS Network Analyst). Each run:

        1. Optionally refreshes the network source feature classes from
           a production database. Source and target are compared with
           search cursors and only the rows that changed are deleted or
           inserted, inside one edit session. No truncate, no Append.
        2. Adds required network attribute fields if missing
           (functional class, speed, restrictions, hierarchy, travel
           time, time zone)
        3. Fills every calculated centerline field in ONE pass:
           defaults, functional class from your road CLASS field,
           ROAD_CLASS, HIERARCHY, mode restrictions and directional
           travel times (FT_Minutes/TF_Minutes) from geometry length
           and speed, honoring ONE_WAY values and optionally applying
           hierarchy time penalties so routes avoid cutting through
           residential streets. A row is only written when a value
           actually changes.
        4. Creates the TimeZones table required to publish routing
           services to ArcGIS Enterprise Portal
        5. Rebuilds the network dataset (arcpy.na.BuildNetwork)
        6. Optionally compresses the geodatabase to manage version
           state lineage

    Everything is driven by the CONFIGURATION section below. Optional
    inputs (driveways, override junctions, source refresh, compress)
    are skipped cleanly when not configured.

Hard-won notes baked into this script:
    - Versioned tables do not support TruncateTable, and Append inside
      an edit session can fail with ERROR 160250 ("cannot be updated
      outside an edit session"). We hit it from the ArcGIS Pro Python
      window. The refresh uses data access cursors inside an explicit
      edit session instead.
    - Deleting and reloading every row is slow on a network source
      (minutes for about 15,000 lines). Comparing first and touching
      only the changed rows takes seconds and leaves unchanged rows,
      and their calculated fields, alone.
    - An enterprise geodatabase keeps a double to 8 decimal places. A
      freshly calculated travel time never matches the stored value
      exactly, so an exact comparison rewrites most rows on every run.
      Values are compared to 7 decimal places.
    - Network dataset feature classes require edit sessions for updates
      regardless of versioning
    - Only fields found in both source and target are compared, so the
      target's extra routing fields survive the refresh
    - The refresh is refused when the source has 0 rows or fewer than
      half the rows in the target. The target is left untouched.
    - A TimeZones table with an MSTIMEZONE field is required to
      register the network dataset with Portal routing services
    - Compress after the build keeps the version state lineage from
      growing unbounded on scheduled runs

Prerequisites:
    - ArcGIS Pro Python environment (arcpy) with the Network Analyst
      extension licensed
    - The feature dataset registered as versioned (run once):
        arcpy.RegisterAsVersioned_management(dataset_path,
                                             "NO_EDITS_TO_BASE")
    - A network dataset already created over the source feature classes
    - For the optional source refresh: a read-only connection to the
      production database

Usage:
    1. Fill in the CONFIGURATION section
    2. Run manually once and review the calculated values in Pro
    3. Manually adjust SPEED_LIMIT for known roads and HEIGHT_LIMIT_FT
       for bridges with clearance restrictions
    4. Schedule it (monthly works well) with the ArcGIS Pro python.exe;
       exit code is nonzero on failure, and optional email notification
       includes the log path

Changelog:
    - v1.0.0: Initial public version.
    - v2.0.0: Faster and safer. The refresh compares source and target
      and changes only the rows that differ (was DeleteRows + Append).
      All centerline fields are filled in one cursor pass and rows are
      written only when a value changes (was a separate full pass for
      each step). Edit
      sessions use an explicit start, commit and rollback pattern and
      log each one. The refresh refuses an empty or half-empty source.
      The log says which fields changed and why rows were replaced.
"""

import arcpy
import contextlib
import os
import sys
import logging
import traceback
from datetime import datetime
import time

import smtplib
from email.mime.text import MIMEText

# =============================================================================
# LOGGING CONFIGURATION
# =============================================================================
# Log file path with script name and datetime stamp
LOG_DIR = "Log"
LOG_FILE = None  # Will be set in setup_logging()


def setup_logging():
    """Configure logging for console and file output (PyCharm compatible)."""
    global LOG_FILE

    # Create log filename with datetime stamp
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    LOG_FILE = os.path.join(LOG_DIR, f"rebuild_network_dataset_{timestamp}.log")

    # Create logger
    logger = logging.getLogger('NetworkFieldCalculator')
    logger.setLevel(logging.DEBUG)

    # Clear any existing handlers
    logger.handlers = []

    # Create console handler with INFO level
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)

    # Create file handler with INFO level
    try:
        file_handler = logging.FileHandler(LOG_FILE)
        file_handler.setLevel(logging.INFO)
    except Exception as e:
        print(f"Warning: Could not create log file: {e}")
        file_handler = None

    # Create formatter
    formatter = logging.Formatter(
        fmt='%(asctime)s | %(levelname)-8s | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    console_handler.setFormatter(formatter)
    if file_handler:
        file_handler.setFormatter(formatter)

    # Add handlers to logger
    logger.addHandler(console_handler)
    if file_handler:
        logger.addHandler(file_handler)

    # Prevent propagation to root logger
    logger.propagate = False

    return logger


def delete_log_file():
    """Delete the log file after successful script completion."""
    global LOG_FILE
    try:
        # Close all logging handlers to release file lock
        for handler in log.handlers[:]:
            handler.close()
            log.removeHandler(handler)

        # Delete the log file if it exists
        if LOG_FILE and os.path.exists(LOG_FILE):
            os.remove(LOG_FILE)
            print(f"Log file deleted: {LOG_FILE}")
    except Exception as e:
        print(f"Warning: Could not delete log file: {e}")


# Initialize logger
log = setup_logging()


# =============================================================================
# WORKSPACE HELPER
# =============================================================================
def get_workspace(fc):
    """
    Get the SDE workspace (connection file) path from a feature class path.

    For feature classes in a feature dataset within an SDE geodatabase,
    we need to traverse up to find the .sde connection file, not stop
    at the feature dataset level.

    Example:
        Input: \\\\server\\path\\connection.sde\\Dataset\\FeatureClass
        Output: \\\\server\\path\\connection.sde
    """
    desc = arcpy.Describe(fc)

    # Get the immediate parent path
    current_path = desc.path

    # Keep going up until we find the .sde file or geodatabase
    while current_path:
        current_desc = arcpy.Describe(current_path)

        # Check if this is a workspace (geodatabase)
        if current_desc.dataType in ('Workspace', 'RemoteDatabase'):
            return current_path

        # Check if path ends with .sde (SDE connection file)
        if current_path.lower().endswith('.sde'):
            return current_path

        # Check if path ends with .gdb (file geodatabase)
        if current_path.lower().endswith('.gdb'):
            return current_path

        # Move up one level
        parent_path = os.path.dirname(current_path)

        # Prevent infinite loop
        if parent_path == current_path:
            break

        current_path = parent_path

    # Fallback: return the immediate parent
    return desc.path


@contextlib.contextmanager
def edit_session(fc):
    """
    Standard edit session for one feature class. Commits when the block ends
    cleanly. On any error the operation is aborted, nothing is saved, and the
    error is raised again.
    """
    workspace = get_workspace(fc)
    versioned = bool(getattr(arcpy.Describe(fc), "isVersioned", False))
    log.info(f"    Workspace: {workspace}")
    log.info(f"    Versioned: {versioned}")
    editor = arcpy.da.Editor(workspace)
    edit_started = False
    operation_started = False
    try:
        editor.startEditing(with_undo=False, multiuser_mode=versioned)
        edit_started = True
        editor.startOperation()
        operation_started = True
        log.info("    Edit session started")
        yield
        editor.stopOperation()
        operation_started = False
        editor.stopEditing(save_changes=True)
        edit_started = False
        log.info("    Edit session committed")
    except Exception:
        try:
            if operation_started:
                editor.abortOperation()
            if edit_started:
                editor.stopEditing(save_changes=False)
            log.error("    Edit session rolled back, nothing was saved")
        except Exception as rollback_error:
            log.error(f"    Rollback did not finish cleanly: {rollback_error}")
        raise


def values_differ(old, new):
    """True when a stored value needs to be rewritten."""
    if old is None or new is None:
        return old is not new
    if isinstance(old, float) or isinstance(new, float):
        # An enterprise geodatabase keeps a double to 8 decimal places
        return abs(old - new) > 1e-7 * max(1.0, abs(old), abs(new))
    return old != new


def log_changed_fields(changed):
    """Logs how many rows changed in each field, biggest first."""
    for name, count in sorted(changed.items(), key=lambda item: -item[1]):
        log.info(f"      {name}: {count:,}")


# =============================================================================
# CONFIGURATION - Update everything in this section
# =============================================================================

# --- Target feature classes (the network dataset's sources) ------------------
# Paths through an SDE connection file (or a file geodatabase).
fc_path = r"C:\path\to\NetworkDataset.sde\DBO.NetworkDataset\DBO.StreetCenterlines"

# Optional - set to None if not using
driveway_path = None            # e.g. r"...\DBO.NetworkDataset\DBO.Driveways"
override_junction_path = None   # e.g. r"...\DBO.NetworkDataset\DBO.Override_Junction"

# Network dataset to rebuild after updates
network_dataset_path = r"C:\path\to\NetworkDataset.sde\DBO.NetworkDataset\DBO.MyNetworkND"

# SDE connection file for the optional compress step (connect as sde/DBO)
sde_connection = r"C:\path\to\NetworkDataset.sde"

# --- Optional source refresh from production ---------------------------------
# Set REFRESH_FROM_SOURCE = False to skip and process existing data as-is.
REFRESH_FROM_SOURCE = False
source_connection = r"C:\path\to\production_readonly.sde"
source_centerline_path = r"C:\path\to\production_readonly.sde\DBO.StreetCenterlines"
source_driveway_path = None
source_override_junction_path = None

# --- Behavior toggles ----------------------------------------------------------
CREATE_TIMEZONES_TABLE = True    # required for Portal routing services
APPLY_HIERARCHY_PENALTY = True   # discourage routing through local streets
RUN_COMPRESS = True              # compress version state lineage after build
DELETE_LOG_ON_SUCCESS = False

# --- Attribute configuration ----------------------------------------------------
# Field on your centerlines containing the road classification values
CLASS_FIELD = "CLASS"

# Map YOUR road classification values (uppercased) to functional class 1-5:
# 1 = Interstate/US Highway (most preferred), 5 = Local (least preferred).
# Unmapped values default to 5.
FUNC_CLASS_MAP = {
    "INTERSTATE": 1,
    "US HIGHWAY": 1,
    "STATE HIGHWAY": 2,
    "PR ARTERIAL": 3,
    "MIN ARTERIAL": 4,
    "MAJ COLLECTOR": 4,
    "MIN COLLECTOR": 5,
    "LOCAL": 5,
    "PRIVATE": 5,
    "UNIMPROVED": 5,
    "ON RAMP": 2,
    "OFF RAMP": 2,
}

# Default speed limit for roads without a value (mph)
DEFAULT_SPEED = 25

# Driveways often use a different speed field and slower default
DRIVEWAY_SPEED_FIELD = "SPEED"
DRIVEWAY_DEFAULT_SPEED = 10

# Time zone written to every record and to the TimeZones table
# (must be a Windows time zone name)
TIME_ZONE_NAME = "Mountain Standard Time"

# --- Email notification on failure (optional) -----------------------------------
ENABLE_EMAIL = False
SMTP_HOST    = "smtp.example.com"
FROM_EMAIL   = "noreply@example.com"
TO_EMAIL     = "you@example.com"

# =============================================================================
# FIELD DEFINITIONS
# =============================================================================
NEW_FIELDS = [
    # (field_name, field_type, field_length, field_alias, default_value)
    ("FUNC_CLASS", "SHORT", None, "Functional Classification", 5),
    ("SPEED_LIMIT", "SHORT", None, "Speed Limit (mph)", DEFAULT_SPEED),
    ("PAVED", "TEXT", 1, "Paved Surface", "Y"),
    ("AR_PEDEST", "TEXT", 1, "Allow Pedestrians", "Y"),
    ("AR_AUTO", "TEXT", 1, "Allow Automobiles", "Y"),
    ("AR_BUS", "TEXT", 1, "Allow Buses", "Y"),
    ("AR_EMERGENCY", "TEXT", 1, "Emergency Only", "N"),
    ("HEIGHT_LIMIT_FT", "DOUBLE", None, "Height Limit (Feet)", None),
    ("ROAD_CLASS", "TEXT", 30, "Road Classification", "Local"),
    ("HIERARCHY", "SHORT", None, "Network Hierarchy", 5),
    ("TimeZoneID", "TEXT", 50, "Time Zone ID", TIME_ZONE_NAME),
]

# Fields for travel time (may already exist in your data)
TIME_FIELDS = [
    ("FT_Minutes", "DOUBLE", None, "From-To Travel Time (Minutes)"),
    ("TF_Minutes", "DOUBLE", None, "To-From Travel Time (Minutes)"),
]


def check_for_locks(fc):
    """Check if the feature class has any locks and log the information."""
    log.info(f"Checking for locks on: {os.path.basename(fc)}")

    try:
        # Try to get schema lock info
        desc = arcpy.Describe(fc)
        log.info(f"  Is Versioned: {desc.isVersioned}")

        # Check if we can get an exclusive lock (test by trying to add/remove a dummy index)
        # This is a non-destructive way to test write access
        test_successful = False
        try:
            # Simple test - try to get record count (read access)
            count = int(arcpy.GetCount_management(fc)[0])
            log.info(f"  Read access confirmed ({count:,} records)")
            test_successful = True
        except Exception as e:
            log.warning(f"  Read access issue: {str(e)}")

        return test_successful

    except Exception as e:
        log.error(f"  Error checking locks: {str(e)}")
        return False


def create_timezones_table(workspace):
    """
    Create the TimeZones table required for network dataset time zone configuration.
    This table is needed to register the network dataset with Portal routing services.

    Creates a table with MSTIMEZONE field containing 'Mountain Standard Time'.
    """
    table_name = "TimeZones"
    table_path = os.path.join(workspace, table_name)

    log.info(f"Checking for TimeZones table in: {workspace}")

    # Check if table already exists
    if arcpy.Exists(table_path):
        log.info(f"  TimeZones table already exists")
        # Verify it has the required field and record
        fields = [f.name for f in arcpy.ListFields(table_path)]
        if "MSTIMEZONE" in fields:
            count = int(arcpy.GetCount_management(table_path)[0])
            log.info(f"  Table has MSTIMEZONE field with {count} record(s)")
            return True
        else:
            log.warning(f"  TimeZones table exists but missing MSTIMEZONE field")

    log.info(f"Creating TimeZones table...")

    try:
        # Create the table
        arcpy.CreateTable_management(workspace, table_name)
        log.info(f"  Table created: {table_path}")

        # Add MSTIMEZONE field
        arcpy.AddField_management(table_path, "MSTIMEZONE", "TEXT", field_length=50)
        log.info(f"  Added MSTIMEZONE field (TEXT, 50)")

        # Insert the Mountain Standard Time record
        with arcpy.da.InsertCursor(table_path, ["MSTIMEZONE"]) as cursor:
            cursor.insertRow([TIME_ZONE_NAME])
        log.info(f"  Inserted record: '{TIME_ZONE_NAME}'")

        log.info(f"TimeZones table created successfully")
        return True

    except Exception as e:
        log.error(f"  Error creating TimeZones table: {str(e)}")
        raise


def get_feature_class_info(fc):
    """Get and log feature class information."""
    log.info(f"Gathering feature class information for: {os.path.basename(fc)}")

    try:
        desc = arcpy.Describe(fc)
        log.info(f"  Feature Class Name: {desc.name}")
        log.info(f"  Feature Type: {desc.shapeType}")
        log.info(f"  Spatial Reference: {desc.spatialReference.name}")
        log.info(f"  WKID: {desc.spatialReference.factoryCode}")

        count = int(arcpy.GetCount_management(fc)[0])
        log.info(f"  Total Record Count: {count:,}")

        return count
    except Exception as e:
        log.error(f"  Error getting feature class info: {str(e)}")
        raise


def get_existing_fields(fc):
    """Get list of existing field names."""
    log.info(f"Retrieving existing fields from: {os.path.basename(fc)}")

    fields = arcpy.ListFields(fc)
    field_names = [f.name.upper() for f in fields]

    log.info(f"  Found {len(field_names)} existing fields")
    log.debug(f"  Fields: {', '.join(field_names)}")

    return field_names


def add_fields_if_not_exist(fc, fields):
    """Add fields to feature class if they don't already exist."""
    log.info(f"Checking and adding fields to: {os.path.basename(fc)}")

    existing_fields = get_existing_fields(fc)

    fields_added = 0
    fields_skipped = 0

    for field_def in fields:
        field_name = field_def[0]
        field_type = field_def[1]
        field_length = field_def[2]
        field_alias = field_def[3] if len(field_def) > 3 else field_name

        if field_name.upper() not in existing_fields:
            log.info(f"  Adding field: {field_name} ({field_type})")
            try:
                if field_length:
                    arcpy.AddField_management(fc, field_name, field_type,
                                             field_length=field_length,
                                             field_alias=field_alias)
                else:
                    arcpy.AddField_management(fc, field_name, field_type,
                                             field_alias=field_alias)
                log.info(f"    Successfully added field: {field_name}")
                fields_added += 1
            except Exception as e:
                log.error(f"    Error adding field {field_name}: {str(e)}")
                raise
        else:
            log.info(f"  Field already exists, skipping: {field_name}")
            fields_skipped += 1

    log.info(f"  Field addition complete - Added: {fields_added}, Skipped: {fields_skipped}")
    return fields_added, fields_skipped


ROAD_CLASS_MAP = {
    1: "Interstate/US Highway",
    2: "State Highway",
    3: "Major Arterial",
    4: "Minor Arterial",
    5: "Local Road"
}

# Travel time multipliers by FUNC_CLASS. Local roads cost more so routes stay
# on arterials when they can.
HIERARCHY_MULTIPLIERS = {1: 1.0, 2: 1.0, 3: 1.0, 4: 1.1, 5: 1.5}


def one_way_times(travel_time, one_way):
    """Returns (FT_Minutes, TF_Minutes, kind) for a ONE_WAY value."""
    one_way = one_way.upper() if one_way else ""
    if one_way in ("FT", "F"):
        return travel_time, -1, 'ft_only'
    if one_way in ("TF", "T"):
        return -1, travel_time, 'tf_only'
    if one_way == "N":
        return -1, -1, 'no_travel'
    return travel_time, travel_time, 'bidirectional'


def log_time_stats(stats):
    log.info(f"    Total records processed: {stats['total']:,}")
    log.info(f"    Records written (a value changed): {stats['written']:,}")
    log.info(f"    Bidirectional roads: {stats['bidirectional']:,}")
    log.info(f"    FT-only (one-way): {stats['ft_only']:,}")
    log.info(f"    TF-only (one-way): {stats['tf_only']:,}")
    log.info(f"    No travel allowed: {stats['no_travel']:,}")
    log.info(f"    Records with NULL/zero speed (used default): {stats['null_speed']:,}")
    if stats['total'] > 0:
        log.info(f"    Min travel time: {stats['min_time']:.4f} minutes")
        log.info(f"    Max travel time: {stats['max_time']:.4f} minutes")
        log.info(f"    Avg travel time: {stats['total_time'] / stats['total']:.4f} minutes")


def new_time_stats():
    return {'total': 0, 'written': 0, 'bidirectional': 0, 'ft_only': 0,
            'tf_only': 0, 'no_travel': 0, 'null_speed': 0,
            'min_time': float('inf'), 'max_time': 0, 'total_time': 0}


def calculate_travel_time(fc, speed_field="SPEED_LIMIT", default_speed=25):
    """
    Calculate FT_Minutes and TF_Minutes from shape length and speed (driveways).

    Formula: Minutes = (Length in meters / 1609.34) / Speed(mph) * 60
    One-way lines get -1 in the closed direction. A row is only written when a
    value changes.
    """
    log.info(f"Calculating travel time fields for: {os.path.basename(fc)}")
    log.info(f"  Speed field: {speed_field}")
    log.info(f"  Default speed: {default_speed} mph")

    has_oneway = "ONE_WAY" in [f.name.upper() for f in arcpy.ListFields(fc)]
    log.info(f"  ONE_WAY field present: {has_oneway}")
    fields = ["SHAPE@LENGTH", speed_field, "FT_Minutes", "TF_Minutes"]
    if has_oneway:
        fields.append("ONE_WAY")

    stats = new_time_stats()
    changed = {}
    with arcpy.da.UpdateCursor(fc, fields) as cursor:
        for row in cursor:
            speed = row[1] if row[1] and row[1] > 0 else default_speed
            if row[1] is None or row[1] <= 0:
                stats['null_speed'] += 1
            travel_time = ((row[0] / 1609.34) / speed) * 60
            stats['min_time'] = min(stats['min_time'], travel_time)
            stats['max_time'] = max(stats['max_time'], travel_time)
            stats['total_time'] += travel_time
            ft, tf, kind = one_way_times(travel_time, row[4] if has_oneway else None)
            stats[kind] += 1
            stats['total'] += 1
            ft_changed = values_differ(row[2], ft)
            tf_changed = values_differ(row[3], tf)
            if ft_changed or tf_changed:
                if ft_changed:
                    changed["FT_Minutes"] = changed.get("FT_Minutes", 0) + 1
                if tf_changed:
                    changed["TF_Minutes"] = changed.get("TF_Minutes", 0) + 1
                row[2], row[3] = ft, tf
                cursor.updateRow(row)
                stats['written'] += 1

    log.info("  Travel time calculation complete")
    log_time_stats(stats)
    log_changed_fields(changed)
    return stats


def calculate_centerline_fields(fc):
    """
    Fills every calculated centerline field in one pass. The result is the same
    as the old step by step order:
      1. Defaults for NULL values (NEW_FIELDS)
      2. FUNC_CLASS from your road class field (CLASS_FIELD, FUNC_CLASS_MAP)
      3. ROAD_CLASS and HIERARCHY from FUNC_CLASS
      4. Restriction fields from FUNC_CLASS
      5. FT_Minutes and TF_Minutes from length, SPEED_LIMIT and the optional
         FUNC_CLASS penalty, with -1 in the closed direction of one-way streets
    A row is only written when a value changes.
    """
    log.info(f"Calculating centerline fields for: {os.path.basename(fc)}")
    existing = [f.name.upper() for f in arcpy.ListFields(fc)]
    has_class = CLASS_FIELD.upper() in existing
    has_oneway = "ONE_WAY" in existing
    log.info(f"  {CLASS_FIELD} field present: {has_class}")
    log.info(f"  Hierarchy penalty: {'Enabled' if APPLY_HIERARCHY_PENALTY else 'Disabled'}")
    log.info(f"  ONE_WAY field present: {has_oneway}")
    log.info(f"  Default speed: {DEFAULT_SPEED} mph")
    log.info(f"  Hierarchy multipliers: {HIERARCHY_MULTIPLIERS}")
    if not has_class:
        log.warning(f"  {CLASS_FIELD} field not found - FUNC_CLASS is left as it is")

    defaults = {d[0]: d[4] for d in NEW_FIELDS if len(d) > 4 and d[4] is not None}
    out = ["FUNC_CLASS", "SPEED_LIMIT", "PAVED", "AR_PEDEST", "AR_AUTO", "AR_BUS",
           "AR_EMERGENCY", "ROAD_CLASS", "HIERARCHY", "TimeZoneID",
           "FT_Minutes", "TF_Minutes"]
    fields = ["SHAPE@LENGTH"] + out
    if has_class:
        fields.append(CLASS_FIELD)
    if has_oneway:
        fields.append("ONE_WAY")
    at = {name: i for i, name in enumerate(fields)}

    stats = new_time_stats()
    changed = {}
    class_counts = {}
    func_counts = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    no_pedestrian = 0

    with arcpy.da.UpdateCursor(fc, fields) as cursor:
        for row in cursor:
            new = {name: row[at[name]] for name in out}

            # 1. Defaults
            for name, default in defaults.items():
                if name in new and new[name] is None:
                    new[name] = default

            # 2. FUNC_CLASS
            if has_class:
                road_class = row[at[CLASS_FIELD]]
                road_class = road_class.upper().strip() if road_class else ""
                class_counts[road_class] = class_counts.get(road_class, 0) + 1
                new["FUNC_CLASS"] = FUNC_CLASS_MAP.get(road_class, 5)
            func_class = new["FUNC_CLASS"] if new["FUNC_CLASS"] else 5
            func_counts[func_class] = func_counts.get(func_class, 0) + 1

            # 3. ROAD_CLASS and HIERARCHY
            new["ROAD_CLASS"] = ROAD_CLASS_MAP.get(func_class, "Local Road")
            new["HIERARCHY"] = func_class

            # 4. Restrictions
            if func_class in (1, 2):
                new["AR_PEDEST"] = "N"
                no_pedestrian += 1
            else:
                new["AR_PEDEST"] = "Y"
            new["AR_AUTO"] = "Y"
            new["AR_BUS"] = "Y"
            new["AR_EMERGENCY"] = "N"

            # 5. Travel time
            speed = new["SPEED_LIMIT"]
            if speed is None or speed <= 0:
                stats['null_speed'] += 1
                speed = DEFAULT_SPEED
            travel_time = ((row[0] / 1609.34) / speed) * 60
            if APPLY_HIERARCHY_PENALTY:
                travel_time *= HIERARCHY_MULTIPLIERS.get(func_class, 1.5)
            stats['min_time'] = min(stats['min_time'], travel_time)
            stats['max_time'] = max(stats['max_time'], travel_time)
            stats['total_time'] += travel_time
            new["FT_Minutes"], new["TF_Minutes"], kind = one_way_times(
                travel_time, row[at["ONE_WAY"]] if has_oneway else None)
            stats[kind] += 1
            stats['total'] += 1

            differs = [name for name in out if values_differ(row[at[name]], new[name])]
            if differs:
                for name in differs:
                    changed[name] = changed.get(name, 0) + 1
                for name in out:
                    row[at[name]] = new[name]
                cursor.updateRow(row)
                stats['written'] += 1

    log.info("  Centerline field calculation complete")
    log_time_stats(stats)
    log_changed_fields(changed)
    log.info("  Road class distribution:")
    for road_class, cnt in sorted(class_counts.items(), key=lambda x: -x[1])[:15]:
        log.info(f"    {road_class or '(empty)'}: {cnt:,} records -> "
                 f"FUNC_CLASS {FUNC_CLASS_MAP.get(road_class, 5)}")
    log.info("  Hierarchy distribution:")
    for value, cnt in sorted(func_counts.items()):
        if cnt > 0:
            pct = cnt / stats['total'] * 100 if stats['total'] else 0
            log.info(f"    FUNC_CLASS {value} ({ROAD_CLASS_MAP.get(value, 'Unknown')}): "
                     f"{cnt:,} records ({pct:.1f}%)")
    log.info(f"  No pedestrian access (FUNC_CLASS 1-2): {no_pedestrian:,}")
    return stats


def process_feature_class(fc, is_driveway=False):
    """Process a single feature class with all field calculations."""
    fc_name = os.path.basename(fc)
    step_start = time.time()

    log.info("=" * 70)
    log.info(f"PROCESSING: {fc_name}")
    log.info("=" * 70)

    # Log feature class info
    get_feature_class_info(fc)

    # Check for locks
    check_for_locks(fc)

    if is_driveway:
        log.info("Step 1/2: Adding time fields")
        add_fields_if_not_exist(fc, TIME_FIELDS)

        log.info(f"Step 2/2: Calculating travel time ({DRIVEWAY_DEFAULT_SPEED} mph default for driveways)")
        with edit_session(fc):
            calculate_travel_time(fc, DRIVEWAY_SPEED_FIELD, DRIVEWAY_DEFAULT_SPEED)
    else:
        log.info("Step 1/2: Adding new fields")
        add_fields_if_not_exist(fc, NEW_FIELDS)
        add_fields_if_not_exist(fc, TIME_FIELDS)

        log.info("Step 2/2: Calculating all centerline fields in one pass")
        with edit_session(fc):
            calculate_centerline_fields(fc)

    log.info(f"Completed processing: {fc_name} in {time.time() - step_start:.0f} seconds")


def process_junction_feature_class(fc):
    """Process a junction feature class (Override_Junction)."""
    fc_name = os.path.basename(fc)

    log.info("=" * 70)
    log.info(f"PROCESSING JUNCTION: {fc_name}")
    log.info("=" * 70)

    # Get feature class info
    record_count = get_feature_class_info(fc)

    # Get existing fields
    existing_fields = get_existing_fields(fc)

    # Check for elevation field (used for connectivity)
    elevation_fields = ["ZELEV", "ELEVATION", "ELEV", "Z"]
    found_elev = None
    for ef in elevation_fields:
        if ef.upper() in existing_fields:
            found_elev = ef
            break

    if found_elev:
        log.info(f"  Elevation field found: {found_elev}")

        # Count records with elevation values
        with arcpy.da.SearchCursor(fc, [found_elev]) as cursor:
            total = 0
            with_elev = 0
            for row in cursor:
                total += 1
                if row[0] is not None:
                    with_elev += 1

        log.info(f"  Records with elevation value: {with_elev:,} of {total:,}")
    else:
        log.warning(f"  No elevation field found. Consider adding one for multi-level connectivity.")
        log.info(f"  Looked for: {', '.join(elevation_fields)}")

    log.info(f"Completed processing junction: {fc_name}")


def build_network_dataset(nd_path, force_full_build=True):
    """
    Build/rebuild the network dataset after source feature classes have been updated.

    Args:
        nd_path: Path to the network dataset
        force_full_build: If True, forces a full rebuild. If False, only rebuilds dirty areas.

    Returns:
        True if successful, False otherwise
    """
    nd_name = os.path.basename(nd_path)

    log.info("=" * 70)
    log.info(f"BUILDING NETWORK DATASET: {nd_name}")
    log.info("=" * 70)

    # Check out Network Analyst extension
    log.info("Checking out Network Analyst extension...")
    if arcpy.CheckExtension("network") == "Available":
        arcpy.CheckOutExtension("network")
        log.info("  Network Analyst extension checked out successfully")
    else:
        log.error("  Network Analyst extension is not available!")
        return False

    try:
        # Verify network dataset exists
        if not arcpy.Exists(nd_path):
            log.error(f"  Network dataset not found: {nd_path}")
            return False

        log.info(f"  Network dataset found: {nd_path}")

        # Get network dataset properties
        desc = arcpy.Describe(nd_path)
        log.info(f"  Network dataset name: {desc.name}")
        log.info(f"  Network dataset type: {desc.networkType}")

        # Determine build type
        build_type = "FORCE_FULL_BUILD" if force_full_build else "NO_FORCE_FULL_BUILD"
        log.info(f"  Build type: {build_type}")

        # Build the network dataset
        log.info("  Starting network build...")
        build_start = time.time()

        arcpy.na.BuildNetwork(nd_path, build_type)

        build_end = time.time()
        build_duration = build_end - build_start

        log.info(f"  Network build completed successfully")
        log.info(f"  Build duration: {build_duration:.2f} seconds")

        # Check for build errors in temp directory
        temp_dir = os.environ.get("TEMP")
        if temp_dir:
            build_errors_file = os.path.join(temp_dir, "BuildErrors.txt")
            if os.path.exists(build_errors_file):
                log.warning(f"  Build errors file found: {build_errors_file}")
                try:
                    with open(build_errors_file, 'r') as f:
                        errors = f.read()
                    if errors.strip():
                        log.warning(f"  Build errors:\n{errors}")
                except Exception as e:
                    log.warning(f"  Could not read build errors file: {str(e)}")

        return True

    except arcpy.ExecuteError as e:
        log.error(f"  ArcPy error building network: {str(e)}")
        log.error(f"  {arcpy.GetMessages(2)}")
        return False

    except Exception as e:
        log.error(f"  Error building network: {str(e)}")
        return False

    finally:
        # Check in the Network Analyst extension
        try:
            arcpy.CheckInExtension("network")
            log.info("  Network Analyst extension checked in")
        except Exception as e:
            log.warning(f"  Could not check in Network Analyst extension: {str(e)}")


def compress_geodatabase(sde_conn):
    """
    Compress the enterprise geodatabase to remove unused version states.

    This should be run after editing versioned data to clean up the state lineage
    and improve performance.

    Args:
        sde_conn: Path to the SDE connection file (must connect as DBO or sde user)

    Returns:
        True if successful, False otherwise
    """
    log.info("=" * 70)
    log.info("COMPRESSING GEODATABASE")
    log.info("=" * 70)

    try:
        # Verify connection exists
        if not arcpy.Exists(sde_conn):
            log.error(f"  SDE connection not found: {sde_conn}")
            return False

        log.info(f"  Connection: {sde_conn}")

        # Get connection properties for logging
        try:
            desc = arcpy.Describe(sde_conn)
            log.info(f"  Workspace type: {desc.workspaceType}")

            # Get connection properties if available
            cp = desc.connectionProperties
            if cp:
                log.info(f"  Database: {cp.database if hasattr(cp, 'database') else 'N/A'}")
                log.info(f"  Server: {cp.server if hasattr(cp, 'server') else 'N/A'}")
        except Exception as e:
            log.warning(f"  Could not get connection details: {str(e)}")

        # Disconnect all users before compress (optional but recommended)
        log.info("  Disconnecting users...")
        try:
            arcpy.AcceptConnections(sde_conn, False)
            arcpy.DisconnectUser(sde_conn, "ALL")
            log.info("    Users disconnected")
        except Exception as e:
            log.warning(f"    Could not disconnect users (may require admin privileges): {str(e)}")

        # Run compress
        log.info("  Starting compress operation...")
        compress_start = time.time()

        arcpy.Compress_management(sde_conn)

        compress_end = time.time()
        compress_duration = compress_end - compress_start

        log.info(f"  Compress completed successfully")
        log.info(f"  Compress duration: {compress_duration:.2f} seconds")

        # Re-enable connections
        try:
            arcpy.AcceptConnections(sde_conn, True)
            log.info("  Connections re-enabled")
        except Exception as e:
            log.warning(f"  Could not re-enable connections: {str(e)}")

        # Analyze datasets for optimal performance (optional)
        log.info("  Analyzing system tables...")
        try:
            arcpy.AnalyzeDatasets_management(
                sde_conn,
                "SYSTEM",
                "",
                "ANALYZE_BASE",
                "ANALYZE_DELTA",
                "ANALYZE_ARCHIVE"
            )
            log.info("    System tables analyzed")
        except Exception as e:
            log.warning(f"    Could not analyze system tables: {str(e)}")

        return True

    except arcpy.ExecuteError as e:
        log.error(f"  ArcPy error during compress: {str(e)}")
        log.error(f"  {arcpy.GetMessages(2)}")
        return False

    except Exception as e:
        log.error(f"  Error compressing geodatabase: {str(e)}")
        return False

    finally:
        # Ensure connections are re-enabled even on failure
        try:
            arcpy.AcceptConnections(sde_conn, True)
        except:
            pass


SYSTEM_FIELDS = ['OBJECTID', 'SHAPE', 'SHAPE.STLENGTH()', 'SHAPE.STAREA()',
                 'SHAPE_LENGTH', 'SHAPE_AREA', 'GLOBALID', 'GDB_GEOMATTR_DATA']

# A refresh is refused when the source has fewer than this share of the rows
# now in the target. A drop that big is a source problem, not a real change.
MIN_SOURCE_SHARE = 0.5


def common_fields(source_fc, target_fc):
    """
    Fields in BOTH source and target, as (source names, target names, target
    text lengths). The target has extra routing fields the source does not;
    those are left alone here and filled later.
    """
    def usable(fc):
        return {f.name.upper(): f for f in arcpy.ListFields(fc)
                if f.name.upper() not in SYSTEM_FIELDS
                and f.type not in ['OID', 'Geometry', 'GlobalID']}

    source, target = usable(source_fc), usable(target_fc)
    shared = sorted(k for k in set(source) & set(target)
                    if getattr(target[k], "editable", True))
    log.info(f"    Source fields: {len(source)}")
    log.info(f"    Target fields: {len(target)}")
    log.info(f"    Common fields compared: {len(shared)}")
    log.info(f"    Target-only fields (kept as they are, filled later): "
             f"{len(set(target) - set(source))}")
    lengths = [target[k].length if target[k].type == 'String' else None for k in shared]
    return [source[k].name for k in shared], [target[k].name for k in shared], lengths


def shape_key(shape):
    """A hashable stand-in for a geometry, to the nearest millimeter."""
    if shape is None:
        return None
    if shape.type == "point":
        point = shape.firstPoint
        return (round(point.X, 3), round(point.Y, 3))
    return tuple(
        tuple((round(p.X, 3), round(p.Y, 3)) if p else None for p in part)
        for part in shape)


def value_key(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, datetime):
        return value.replace(microsecond=0)
    return value


def log_refresh_differences(leftover_target, to_insert, target_names):
    """
    Says why rows are being replaced. Each row to insert is paired with a row
    to delete that has the same shape, and the fields that differ are counted.
    Read-only: it changes nothing and never stops the refresh.
    """
    try:
        by_shape = {}
        for (shape, values), oids in leftover_target.items():
            for _ in oids:
                by_shape.setdefault(shape, []).append(values)
        counts = {}
        examples = {}
        no_match = 0
        for record in to_insert:
            new_values = tuple(value_key(v) for v in record[1:])
            old_rows = by_shape.get(shape_key(record[0]))
            if not old_rows:
                no_match += 1
                continue
            old_values = old_rows.pop()
            for name, old, new in zip(target_names, old_values, new_values):
                if old != new:
                    counts[name] = counts.get(name, 0) + 1
                    examples.setdefault(name, (old, new))
        if no_match:
            log.info(f"    Rows to insert with a new or moved shape: {no_match:,}")
        for name, count in sorted(counts.items(), key=lambda item: -item[1])[:10]:
            old, new = examples[name]
            log.info(f"    {name} differs on {count:,} rows "
                     f"(for example target {old!r}, source {new!r})")
    except Exception as e:
        log.warning(f"    Could not summarize the differences: {str(e)}")


def refresh_single_feature_class(source_fc, target_fc, fc_label):
    """
    Make the target match the source, changing as few rows as possible.

    Source and target are read with search cursors and compared on shape and
    every common field. Target rows that are no longer in the source are
    deleted and source rows that are not in the target are inserted, both in
    one edit session. Rows that did not change are not touched, so they keep
    their calculated routing fields. If anything fails, the edit session is
    rolled back and the target is left as it was.

    Args:
        source_fc: Path to source feature class (read-only connection)
        target_fc: Path to target feature class (writable connection)
        fc_label: Label for logging (e.g., "Centerline", "Driveway")

    Returns:
        True if successful, False otherwise
    """
    log.info(f"  Refreshing {fc_label}...")
    log.info(f"    Source: {source_fc}")
    log.info(f"    Target: {target_fc}")
    step_start = time.time()

    try:
        # Verify source exists
        if not arcpy.Exists(source_fc):
            log.error(f"    Source feature class not found: {source_fc}")
            return False

        # Verify target exists
        if not arcpy.Exists(target_fc):
            log.error(f"    Target feature class not found: {target_fc}")
            return False

        source_names, target_names, lengths = common_fields(source_fc, target_fc)
        target_sr = arcpy.Describe(target_fc).spatialReference

        # Read the source. Text longer than the target field is cut to fit, the
        # same as before, and counted so it is not silent.
        cut_counts = {}
        source_rows = []
        with arcpy.da.SearchCursor(source_fc, ["SHAPE@"] + source_names,
                                   spatial_reference=target_sr) as cursor:
            for row in cursor:
                values = list(row[1:])
                for i, limit in enumerate(lengths):
                    if limit and isinstance(values[i], str) and len(values[i]) > limit:
                        values[i] = values[i][:limit]
                        cut_counts[target_names[i]] = cut_counts.get(target_names[i], 0) + 1
                key = (shape_key(row[0]), tuple(value_key(v) for v in values))
                source_rows.append((key, row[0], values))
        source_count = len(source_rows)
        log.info(f"    Source record count: {source_count:,}")
        for name, count in sorted(cut_counts.items()):
            log.warning(f"    {count:,} {name} values are longer than the target "
                        "field and were shortened to fit")

        # Read the target
        target_oids = {}
        target_count_before = 0
        with arcpy.da.SearchCursor(target_fc, ["OID@", "SHAPE@"] + target_names) as cursor:
            for row in cursor:
                key = (shape_key(row[1]), tuple(value_key(v) for v in row[2:]))
                target_oids.setdefault(key, []).append(row[0])
                target_count_before += 1
        log.info(f"    Target record count (before): {target_count_before:,}")

        # Validate before changing production
        if source_count == 0:
            log.error("    Source has 0 rows - target left untouched")
            return False
        if source_count < MIN_SOURCE_SHARE * target_count_before:
            log.error(f"    Source has {source_count:,} rows and target has "
                      f"{target_count_before:,}. That drop is too big - target left untouched")
            return False

        # Work out the difference
        to_insert = []
        for key, shape, values in source_rows:
            matches = target_oids.get(key)
            if matches:
                matches.pop()
            else:
                to_insert.append([shape] + values)
        to_delete = sorted(oid for oids in target_oids.values() for oid in oids)
        unchanged = target_count_before - len(to_delete)
        log.info(f"    Unchanged: {unchanged:,}. To delete: {len(to_delete):,}. "
                 f"To insert: {len(to_insert):,}")
        log_refresh_differences(target_oids, to_insert, target_names)

        if not to_delete and not to_insert:
            log.info("    Target already matches the source - nothing to write")
        else:
            oid_field = arcpy.Describe(target_fc).OIDFieldName
            with edit_session(target_fc):
                deleted = 0
                for start in range(0, len(to_delete), 500):
                    chunk = to_delete[start:start + 500]
                    where = f"{oid_field} IN ({', '.join(map(str, chunk))})"
                    with arcpy.da.UpdateCursor(target_fc, ["OID@"], where) as cursor:
                        for _ in cursor:
                            cursor.deleteRow()
                            deleted += 1
                log.info(f"    Rows deleted: {deleted:,}")
                if deleted != len(to_delete):
                    raise RuntimeError(f"Expected to delete {len(to_delete):,} rows, "
                                       f"deleted {deleted:,}")
                with arcpy.da.InsertCursor(target_fc, ["SHAPE@"] + target_names) as cursor:
                    for record in to_insert:
                        cursor.insertRow(record)
                log.info(f"    Rows inserted: {len(to_insert):,}")

        # Verify record count
        target_count_after = int(arcpy.GetCount_management(target_fc)[0])
        log.info(f"    Target record count (after): {target_count_after:,}")

        if target_count_after != source_count:
            log.warning(f"    Record count mismatch! Source: {source_count:,}, Target: {target_count_after:,}")
        else:
            log.info("    Record counts match - refresh successful")
        log.info(f"    {fc_label} refresh took {time.time() - step_start:.0f} seconds")

        return True

    except arcpy.ExecuteError as e:
        log.error(f"    ArcPy error refreshing {fc_label}: {str(e)}")
        log.error(f"    {arcpy.GetMessages(2)}")
        return False

    except Exception as e:
        log.error(f"    Error refreshing {fc_label}: {str(e)}")
        log.exception("    Full traceback:")
        return False


def refresh_source_data():
    """
    Refresh all network dataset source feature classes from production data.

    Each feature class is compared with production and only the rows that
    changed are deleted or inserted, inside an edit session. Only fields found
    in both are compared (the target has additional routing fields).

    Returns:
        True if all refreshes successful, False if any failed
    """
    log.info("=" * 70)
    log.info("REFRESHING SOURCE DATA FROM PRODUCTION")
    log.info("=" * 70)
    log.info(f"Source connection: {source_connection}")
    log.info("")

    # Verify source connection exists
    if not arcpy.Exists(source_connection):
        log.error(f"Source connection not found: {source_connection}")
        return False

    all_success = True

    # Refresh centerlines
    log.info("-" * 50)
    log.info("Refreshing Street Centerlines")
    log.info("-" * 50)
    if arcpy.Exists(source_centerline_path) and arcpy.Exists(fc_path):
        success = refresh_single_feature_class(
            source_centerline_path,
            fc_path,
            "Street Centerlines"
        )
        if not success:
            all_success = False
            log.error("Failed to refresh centerlines - this is critical, aborting")
            return False
    else:
        if not arcpy.Exists(source_centerline_path):
            log.error(f"Source centerline not found: {source_centerline_path}")
        if not arcpy.Exists(fc_path):
            log.error(f"Target centerline not found: {fc_path}")
        return False

    # Refresh driveways (optional)
    if source_driveway_path and driveway_path:
        log.info("")
        log.info("-" * 50)
        log.info("Refreshing Driveways")
        log.info("-" * 50)
        if arcpy.Exists(source_driveway_path) and arcpy.Exists(driveway_path):
            success = refresh_single_feature_class(
                source_driveway_path,
                driveway_path,
                "Driveways"
            )
            if not success:
                all_success = False
                log.warning("Failed to refresh driveways - continuing with existing data")
        else:
            if not arcpy.Exists(source_driveway_path):
                log.warning(f"Source driveway not found: {source_driveway_path}")
            if not arcpy.Exists(driveway_path):
                log.warning(f"Target driveway not found: {driveway_path}")

    # Refresh override junctions (optional)
    if source_override_junction_path and override_junction_path:
        log.info("")
        log.info("-" * 50)
        log.info("Refreshing Override Junctions")
        log.info("-" * 50)
        if arcpy.Exists(source_override_junction_path) and arcpy.Exists(override_junction_path):
            success = refresh_single_feature_class(
                source_override_junction_path,
                override_junction_path,
                "Override Junctions"
            )
            if not success:
                all_success = False
                log.warning("Failed to refresh override junctions - continuing with existing data")
        else:
            if not arcpy.Exists(source_override_junction_path):
                log.warning(f"Source override junction not found: {source_override_junction_path}")
            if not arcpy.Exists(override_junction_path):
                log.warning(f"Target override junction not found: {override_junction_path}")

    log.info("")
    if all_success:
        log.info("Source data refresh completed successfully")
    else:
        log.warning("Source data refresh completed with warnings")

    return all_success


def main():
    """Main execution function."""
    start_time = datetime.now()

    log.info("#" * 70)
    log.info("#" + " " * 68 + "#")
    log.info("#" + "  NETWORK DATASET FIELD CALCULATOR".center(68) + "#")
    log.info("#" + "  NETWORK DATASET REBUILD".center(68) + "#")
    log.info("#" + " " * 68 + "#")
    log.info("#" * 70)
    log.info("")
    log.info(f"Script started at: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    log.info(f"Log file: {LOG_FILE}")
    log.info(f"Python version: {sys.version}")
    log.info(f"ArcPy version: {arcpy.GetInstallInfo()['Version']}")
    log.info("")

    # Log configuration
    log.info("CONFIGURATION:")
    log.info(f"  Source Connection: {source_connection}")
    log.info(f"  Source Centerline: {source_centerline_path}")
    log.info(f"  Source Driveway: {source_driveway_path}")
    log.info(f"  Source Override Junction: {source_override_junction_path}")
    log.info(f"  Target Centerline FC: {fc_path}")
    log.info(f"  Target Driveway FC: {driveway_path}")
    log.info(f"  Target Override Junction FC: {override_junction_path}")
    log.info(f"  Network Dataset: {network_dataset_path}")
    log.info(f"  SDE Connection: {sde_connection}")
    log.info(f"  Default Speed: {DEFAULT_SPEED} mph")
    log.info("")

    # Verify feature class exists
    log.info("Verifying data sources...")

    if not arcpy.Exists(fc_path):
        log.error(f"ERROR: Feature class not found: {fc_path}")
        log.error("Please update the fc_path variable at the top of this script.")
        return False
    log.info(f"  Centerline FC: FOUND")

    driveway_exists = driveway_path and arcpy.Exists(driveway_path)
    if driveway_path:
        if driveway_exists:
            log.info(f"  Driveway FC: FOUND")
        else:
            log.warning(f"  Driveway FC: NOT FOUND (will be skipped)")
    else:
        log.info(f"  Driveway FC: Not configured")

    override_junction_exists = override_junction_path and arcpy.Exists(override_junction_path)
    if override_junction_path:
        if override_junction_exists:
            log.info(f"  Override Junction FC: FOUND")
        else:
            log.warning(f"  Override Junction FC: NOT FOUND (will be skipped)")
    else:
        log.info(f"  Override Junction FC: Not configured")

    network_dataset_exists = network_dataset_path and arcpy.Exists(network_dataset_path)
    if network_dataset_path:
        if network_dataset_exists:
            log.info(f"  Network Dataset: FOUND")
        else:
            log.warning(f"  Network Dataset: NOT FOUND (build will be skipped)")
    else:
        log.info(f"  Network Dataset: Not configured")

    sde_exists = sde_connection and arcpy.Exists(sde_connection)
    if sde_connection:
        if sde_exists:
            log.info(f"  SDE Connection: FOUND")
        else:
            log.warning(f"  SDE Connection: NOT FOUND (compress will be skipped)")
    else:
        log.info(f"  SDE Connection: Not configured")

    log.info("")

    # Refresh source data from production BEFORE processing
    if not REFRESH_FROM_SOURCE:
        log.info("REFRESH_FROM_SOURCE = False - skipping source data refresh")
        refresh_success = True
    try:
        refresh_success = refresh_source_data() if REFRESH_FROM_SOURCE else True
        if not refresh_success:
            log.error("Source data refresh failed - aborting script")
            return False
    except Exception as e:
        log.error(f"Error refreshing source data: {str(e)}")
        log.exception("Full traceback:")
        return False

    # Create TimeZones table for network dataset time zone support
    log.info("")
    log.info("=" * 70)
    log.info("CREATING TIMEZONES TABLE")
    log.info("=" * 70)
    try:
        if CREATE_TIMEZONES_TABLE:
            create_timezones_table(sde_connection)
        else:
            log.info("CREATE_TIMEZONES_TABLE = False - skipping")
    except Exception as e:
        log.error(f"Error creating TimeZones table: {str(e)}")
        log.exception("Full traceback:")
        # Continue even if this fails - it may already exist

    # Process centerlines
    try:
        process_feature_class(fc_path, is_driveway=False)
    except Exception as e:
        log.error(f"Error processing centerlines: {str(e)}")
        log.exception("Full traceback:")
        return False

    # Process driveways if available
    if driveway_exists:
        log.info("")
        try:
            process_feature_class(driveway_path, is_driveway=True)
        except Exception as e:
            log.error(f"Error processing driveways: {str(e)}")
            log.exception("Full traceback:")
            # Don't return False - driveways are optional

    # Process override junctions if available
    if override_junction_exists:
        log.info("")
        try:
            process_junction_feature_class(override_junction_path)
        except Exception as e:
            log.error(f"Error processing override junctions: {str(e)}")
            log.exception("Full traceback:")
            # Don't return False - junctions are optional

    # Build network dataset if available
    if network_dataset_exists:
        log.info("")
        try:
            build_success = build_network_dataset(network_dataset_path, force_full_build=True)
            if not build_success:
                log.error("Network dataset build failed!")
                return False
        except Exception as e:
            log.error(f"Error building network dataset: {str(e)}")
            log.exception("Full traceback:")
            return False

    # Compress geodatabase if SDE connection available
    if sde_exists and RUN_COMPRESS:
        log.info("")
        try:
            compress_success = compress_geodatabase(sde_connection)
            if not compress_success:
                log.warning("Geodatabase compress failed - continuing anyway")
                # Don't return False - compress is maintenance, not critical
        except Exception as e:
            log.warning(f"Error compressing geodatabase: {str(e)}")
            # Don't return False - compress is maintenance, not critical

    # Summary
    end_time = datetime.now()
    duration = end_time - start_time

    log.info("")
    log.info("#" * 70)
    log.info("#" + " " * 68 + "#")
    log.info("#" + "  PROCESSING COMPLETE".center(68) + "#")
    log.info("#" + " " * 68 + "#")
    log.info("#" * 70)
    log.info("")
    log.info(f"Script completed at: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    log.info(f"Total duration: {duration}")
    log.info("")
    log.info("NEXT STEPS:")
    log.info("  1. Review the calculated values in ArcGIS Pro")
    log.info("  2. Manually adjust SPEED_LIMIT for known roads (highways, etc.)")
    log.info("  3. Set HEIGHT_LIMIT_FT for bridges/tunnels with clearance restrictions")
    log.info("  4. Network dataset has been automatically rebuilt")
    log.info("  5. Test routing to verify network connectivity")
    log.info("")

    return True


def send_failure_email(subject, body):
    if not ENABLE_EMAIL:
        return
    try:
        msg = MIMEText(body)
        msg['Subject'] = subject
        msg['From'] = FROM_EMAIL
        msg['To'] = TO_EMAIL
        with smtplib.SMTP(SMTP_HOST) as server:
            server.sendmail(FROM_EMAIL, TO_EMAIL, msg.as_string())
        log.info(f"Failure email sent to {TO_EMAIL}")
    except Exception as e:
        log.error(f"Failed to send notification email: {e}")


if __name__ == "__main__":
    exit_code = 0
    try:
        success = main()
        if success:
            log.info("Script finished successfully.")
        else:
            log.error("Script finished with errors.")
            exit_code = 1
            send_failure_email(
                "rebuild_network_dataset.py FAILED",
                f"The network dataset rebuild completed with errors.\n\n"
                f"Log file: {LOG_FILE}"
            )
    except Exception as e:
        exit_code = 1
        error_msg = traceback.format_exc()
        log.error(f"Script failed with exception: {str(e)}")
        log.error(f"Traceback:\n{error_msg}")
        send_failure_email(
            "rebuild_network_dataset.py FAILED",
            f"The network dataset rebuild failed with an exception.\n\n"
            f"Error: {str(e)}\n\nLog file: {LOG_FILE}\n\n{error_msg}"
        )
    finally:
        if exit_code == 0 and DELETE_LOG_ON_SUCCESS:
            delete_log_file()
    sys.exit(exit_code)
