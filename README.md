# SpectraCalc: assignment build and demo guide

SpectraCalc provides QGIS spectral index calculations with a PostgreSQL/PostGIS index library and run history. It supports role-based bands, mixed-grid alignment, scale/offset correction, optional SCL masking, and Float32 GeoTIFF output.

## 1. Make the project repository

From a terminal, go to your assignment folder and run:

```bash
git init
git add SpectraCalc
git commit -m "Add SpectraCalc QGIS plugin starter"
```

Publish this folder as a public GitHub repository using GitHub's web interface, then copy the HTTPS repository URL for submission. Do not put passwords, private imagery, or personal data in Git.

## 2. Prepare raster inputs

Use single-band rasters from one scene. The plugin aligns inputs to the finest role grid and lets you choose bilinear or nearest-neighbour resampling. It records the method and input metadata in PostGIS.

Use the **Auto-detect Sentinel-2 SAFE folder** button to map B03/B04/B08/B11 and SCL files and read quantification and BOA offset metadata when present. For manually loaded rasters, verify the displayed scale and offset. The engine calculates `(DN + offset) / scale`; use scale 1 and offset 0 for already scaled reflectance to avoid scaling twice.

## 3. Install the plugin in QGIS

Copy the `SpectraCalc` directory into the active QGIS profile's `python/plugins/` folder. In QGIS open **Plugins → Manage and Install Plugins → Installed**, enable **SpectraCalc**, then use **Plugins → SpectraCalc → SpectraCalc**. On Linux the profile is usually under `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/`. Restart QGIS if it does not appear.

## 4. Create the PostgreSQL/PostGIS database

Create a database in pgAdmin or with `createdb spectracalc`, enable PostGIS, then run both migrations from the plugin folder:

```bash
psql -d spectracalc -f 001_init.sql
psql -d spectracalc -f 002_processing_features.sql
```

Migration 2 adds zonal result storage, role requirements, Landsat role mappings, a parameterized SAVI version, and protection for built-in formula versions. Its Landsat defaults follow [USGS Landsat Collection 2 Level-2 surface reflectance scaling](https://www.usgs.gov/faqs/how-do-i-use-a-scale-factor-landsat-level-2-science-products); verify the product collection and level before using them. Confirm with:

```sql
SELECT abbreviation, name FROM spectracalc.indices ORDER BY abbreviation;
SELECT band_code, role, native_resolution_m FROM spectracalc.sensor_bands;
```

## 5. Connect the plugin to PostGIS

Open SpectraCalc and choose the **Database** tab. Enter your PostgreSQL host, port, database, username and password, then click **Connect and load library**. The default database name is `spectracalc`. The password is held in memory for the current QGIS session only. If QGIS reports that `psycopg2` is missing, install it into the Python environment used by QGIS, restart QGIS, and reconnect.

## 6. Run and review calculations

Load single-band rasters, connect to PostGIS, select the sensor and index, map required roles, check calibration and resampling, optionally select an SCL layer, and choose an output `.tif`. Click **Calculate** or **Calculate multiple indices…**. The engine processes in 256-row blocks, handles NoData and divide-by-zero, adds an index colour ramp, and writes the output and run provenance.

Each calculation writes a run and per-role inputs in one transaction. The **History** tab filters by index, date, status, and a selected polygon; double-click an output path to load it. **Load history extents as map layer** adds spatial footprints. **Re-run selected** restores the formula version, input paths, calibration, parameters, SCL mask, and resampling method. Shared databases store local file paths, which may not be available on another computer.

## 7. Manage formulas and indices

Use **Manage Indices → New** to enter index details, build a role-based formula, and add optional named parameters with bounds, such as `L=0.5[0,1]`. The formula editor shows required roles and validates the expression before saving. Formula versions remain immutable for reproducibility. JSON import/export is supported. Use **Calculate multiple indices…** for batch calculation. The sensor selector includes Sentinel-2 and Landsat 8/9 Collection 2 Level-2 mappings; confirm the product calibration before using.

## 8. Formula safety

`formula.py` parses expressions with Python's AST and only accepts arithmetic, numeric constants, names, and `sqrt`, `abs`, `log`, `exp`, `min`, `max`. It never calls `eval`. It catches divide-by-zero and non-finite results and converts them to NaN/NoData. `^` is intentionally unsupported; use `**` for powers.

## 9. One-slide content (1 minute)

**Problem:** teams repeatedly type spectral-index formulas and band numbers, causing mistakes; outputs lack provenance; Sentinel-2 bands use different native resolutions.

**Methods:** map semantic roles (red, NIR, green, SWIR1) to Sentinel-2 bands; calculate normalized difference `(A-B)/(A+B)` with a safe AST/NumPy evaluator; align grids before processing; store index versions, band metadata, runs, inputs, and extents in PostGIS.

**Visual:** simple flow: Sentinel-2 bands → role mapping / grid check → index formula → GeoTIFF + provenance database.

## 10. Timed live demo (3 minutes)

1. (30 sec) Show the problem and layers; identify B04 red and B08 NIR.
2. (60 sec) Map roles, run NDVI, and show the GeoTIFF added to QGIS.
3. (45 sec) Show mixed-resolution resampling, SAFE auto-detection, scaling, or SCL masking.
4. (45 sec) Show filtered History, run extents, formula versions and the PostGIS zonal statistics table.

## 11. Assignment talk and checklist

The live presentation is 6 minutes: one slide / 1 minute, demo / 3 minutes, questions / 2 minutes. Each member should take a part: spatial problem/methods; plugin demonstration; database/code design. Rehearse with the exact laptop and sample data. Bring the QGIS plugin folder, rasters, and a local database backup or migration SQL. Submit the slide and public Git repository link as requested in the update.

## Current scope and known limitations

- Implemented in source: block calculation, multi-index batch, bilinear/nearest grid alignment, per-role scale/offset, SAFE band and offset detection, optional SCL masking, output styling, parameterized formulas, history filters/map/re-run, and zonal statistics persisted to PostGIS.
- Remaining limits: SAFE parsing targets Sentinel-2 L2A naming; shared local output paths still need manual remapping; history study-area filtering uses the first selected feature or the first feature when none is selected; credentials use a session-only password field instead of QGIS authentication profiles; zonal result polygons are added as a temporary QGIS layer.
- Install/runtime compatibility depends on the QGIS Python environment and GDAL version installed on the presentation laptop.
