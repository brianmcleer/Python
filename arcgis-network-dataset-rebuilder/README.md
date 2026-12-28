# ArcGIS Network Dataset Rebuilder

End-to-end scheduled maintenance for an enterprise geodatabase network dataset used for routing with ArcGIS Network Analyst: refresh source data, fill all network attributes, calculate travel times, rebuild the network, and compress the geodatabase, in one configurable script.

Built and battle-tested by the City of Grand Junction GIS Division.

## What it does

Each run:

1. **Optionally refreshes source feature classes from production.** Source and target are read with search cursors and compared. Only the rows that changed are deleted or inserted, inside one edit session. No truncate and no Append, so it is safe for versioned data.
2. **Adds required network attribute fields if missing.** Functional class, speed limit, mode restrictions, hierarchy, travel time, time zone.
3. **Fills every calculated centerline field in one pass.** Defaults, FUNC_CLASS (from your road classification field through a mapping you set), ROAD_CLASS, HIERARCHY, pedestrian/auto/bus restrictions, and directional travel times (FT_Minutes/TF_Minutes) from geometry length and speed. ONE_WAY values are honored. Optional hierarchy time penalties (local roads 1.5x, minor arterials 1.1x) make routes prefer arterials over cutting through neighborhoods. A row is only written when a value changes.
4. **Creates the TimeZones table** required to publish routing services to ArcGIS Enterprise Portal.
5. **Rebuilds the network dataset** with `arcpy.na.BuildNetwork` (full build) and puts the BuildErrors.txt contents in the log.
6. **Optionally compresses the geodatabase** and analyzes system tables to keep version state lineage under control on scheduled runs.

Driveway and override junction feature classes are optional and skipped cleanly when not configured.

## What changed in 2.0.0

Same results, much less work.

| Step | 1.0.0 | 2.0.0 |
| --- | --- | --- |
| Refresh | DeleteRows, then Append every row | Compare, then delete and insert only changed rows |
| Field calculations | A separate full update pass for each step | One pass, writes only rows whose values change |
| Edit sessions | `with arcpy.da.Editor(...)` | Explicit start, commit and rollback, each one logged |
| Safety | None on the refresh | Refuses a source with 0 rows or under half the target's rows |
| Log | Row counts | Also says which fields changed and why rows were replaced |

On about 15,000 street centerlines, the refresh went from over four minutes to under one, and the field step from about thirty minutes to a few. Your numbers will differ.

## Hard-won notes baked in

These each cost real debugging time and are already handled:

1. `TruncateTable` is not supported on versioned tables.
2. `Append` inside an edit session can fail with `ERROR 160250: Objects in this class cannot be updated outside an edit session`. We hit it running from the ArcGIS Pro Python window. The refresh uses data access cursors inside an explicit edit session instead.
3. Deleting and reloading every row of a network source is slow. Comparing first and touching only what changed is fast, and unchanged rows keep their calculated routing fields.
4. An enterprise geodatabase keeps a double to 8 decimal places. A freshly calculated travel time never matches the stored value exactly, so an exact comparison rewrites most rows on every run. Values are compared to 7 decimal places.
5. Network dataset feature classes require edit sessions for attribute updates regardless of versioning state.
6. Only fields found in both source and target are compared, so the target's extra routing fields survive the refresh.
7. A `TimeZones` table with an `MSTIMEZONE` field is required to register the network dataset with Portal routing services. It is easy to miss until publish fails.
8. Compressing after the build prevents unbounded version state growth when this runs on a schedule.

## Requirements

- ArcGIS Pro Python environment (`arcpy`, Python 3.8+)
- ArcGIS Network Analyst extension license
- A network dataset already created over your source feature classes
- The feature dataset registered as versioned (one time):

  ```python
  arcpy.RegisterAsVersioned_management(dataset_path, "NO_EDITS_TO_BASE")
  ```

- For the optional source refresh: a read-only connection to the production database
- For the optional compress: a connection as the sde or DBO user

No credentials are stored by this script. Authentication rides on your `.sde` connection files.

## Setup

1. Clone the repo.
2. Edit the CONFIGURATION section at the top of `rebuild_network_dataset.py`:
   - Paths to your centerline feature class, network dataset, and SDE connection (driveways and junctions are optional)
   - `CLASS_FIELD` and `FUNC_CLASS_MAP`: map **your** road classification values to functional classes 1 (highway) through 5 (local). Unmapped values default to 5.
   - Behavior toggles: `REFRESH_FROM_SOURCE`, `APPLY_HIERARCHY_PENALTY`, `CREATE_TIMEZONES_TABLE`, `RUN_COMPRESS`
   - `TIME_ZONE_NAME` for your region (Windows time zone name)
3. Run it once by hand and review the results in ArcGIS Pro.
4. Refine `SPEED_LIMIT` on known roads and set `HEIGHT_LIMIT_FT` on bridges with clearance restrictions. The script only fills defaults where a value is NULL. It does not overwrite values you set.
5. Test routing, then schedule it (monthly works well). The exit code is nonzero on failure, and the optional email notification includes the log path.

## Running it

Use the ArcGIS Pro Python executable, the same way a scheduled task would (Command Prompt, regular):

```
"C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" rebuild_network_dataset.py
```

A standalone run like this is what we test and schedule.

## Behavior notes

- **First run after upgrading from 1.0.0:** expect more rows to be written than on later runs, while stored values settle.
- **Refresh matching:** rows are matched on shape (to the millimeter) and on every field the source and target share. A row that differs in any of them is deleted and inserted again. Text longer than the target field is shortened to fit and counted in the log.
- **One-way handling:** `FT`/`F` and `TF`/`T` values restrict the opposing direction (`-1`). `N` restricts both. Anything else is bidirectional.
- Records with NULL or zero speed use `DEFAULT_SPEED` and are counted in the log statistics.
- Driveways use their own speed field and default (`DRIVEWAY_SPEED_FIELD`, `DRIVEWAY_DEFAULT_SPEED`).
- If an edit session fails, it is rolled back and nothing is saved.
- Every step logs record counts, distributions, and timing. The log is kept in `./Log` (deleted on success if `DELETE_LOG_ON_SUCCESS = True`).

## License

Apache License 2.0
