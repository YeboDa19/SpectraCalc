# SpectraCalc

SpectraCalc is a QGIS plugin for calculating Sentinel-2 spectral indices from raster bands. It connects band layers to named spectral roles, applies a validated formula, creates a GeoTIFF result, and can save the run details and statistics in PostgreSQL/PostGIS.

## What you can do

- **Calculate built-in indices:** NDVI, SAVI, MNDWI, and NDBI. The plugin asks for only the bands each formula needs.
- **Create and manage custom indices:** enter the index name, abbreviation, category, description, citation, and formula. The role and operator controls help build valid expressions; the plugin checks the formula and shows which bands it requires.
- **Review calculation statistics:** after a calculation, view valid pixel count, minimum, maximum, mean, and standard deviation. The output raster is added to the QGIS project.
- **Save and revisit runs:** choose **Save to database** to store the run, its formula version, input paths, and statistics. History can restore a saved run to the Calculate tab for editing or re-running.
- **Compare runs:** choose saved runs to compare their histograms and summary statistics. Comparisons require the same index and formula version, and rasters on matching grids.
- **Manage history:** select saved run records to clear from the database. This removes run records and linked input records; it does not delete output raster files.

## Setup requirements

Set up these six things before using the plugin:

1. **QGIS 3.22 or later.** Install or copy the `SpectraCalc` folder into the active QGIS profile’s `python/plugins/` directory, enable SpectraCalc in Plugin Manager, and restart QGIS if needed.
2. **QGIS Python dependencies.** QGIS supplies Python, NumPy, and GDAL for raster processing. The QGIS Python environment must also have `psycopg2` installed for PostgreSQL connections; installing it into a separate system Python will not make it available to QGIS.
3. **A running PostgreSQL server with PostGIS installed.** The account that runs the schema setup needs permission to create the SpectraCalc tables. Creating the PostGIS extension may require a database administrator; they can create the extension before you run the SQL file.
4. **A SpectraCalc database schema.** Create or select a database, then run `001_init.sql` once against it. For example, from a terminal with PostgreSQL client tools installed:

   ```bash
   createdb spectracalc
   psql -d spectracalc -f /path/to/SpectraCalc/001_init.sql
   ```

   The SQL creates the schema and tables, stores the Sentinel-2 band roles, and seeds NDVI, SAVI, MNDWI, and NDBI. If the database already exists, omit `createdb` and run only `psql`. The account used by the plugin needs permission to read the index library, create and edit custom indices, save run and input records, and delete selected run records.
5. **Suitable raster inputs.** Load single-band raster layers for the Sentinel-2 roles needed by the selected formula: Green (B03), Red (B04), Near infrared / NIR (B08), and Short-wave infrared 1 / SWIR1 (B11). Inputs used in one calculation must have the same CRS, dimensions, extent, and geotransform. B11 is natively 20 m while B03, B04, and B08 are 10 m; align/resample B11 before using it with 10 m layers. The plugin uses input pixel values as stored and does not apply reflectance scale or offset, so prepare the values appropriately before calculation.
6. **Database connection details.** In the plugin’s **Database** tab, enter the PostgreSQL host, port, database name, username, and password, then click **Connect and load library**. The password is held in memory for the current QGIS session and is not saved in QGIS settings.

## Typical workflow

1. Load and prepare the input rasters in QGIS, ensuring their grids match.
2. Connect to the SpectraCalc database in the **Database** tab. This loads the index library and enables database-backed features.
3. In **Calculate**, select an index, map each requested role to the corresponding raster, choose an output `.tif` path, and click **Calculate**.
4. Review the statistics in the results dialog. The output is added to the QGIS map. Click **Save to database** if the run should appear in History and be available for replay or comparison.
5. Use **Manage Indices** to create or revise custom formulas. Built-in indices are protected; custom edits create new formula versions.
6. Use **History** to open saved outputs, re-run a selected run, compare compatible runs, or clear selected database records.

## Formula and comparison notes

Formulas use arithmetic operators, numeric constants, spectral role names, and the supported functions in `formula.py`. Use `**` for powers; `^` is not supported. Calculation inputs must share a grid; the plugin does not resample rasters automatically.

Histogram comparisons use shared value bins and show numeric value labels. The supported summary statistics are valid pixel count, minimum, maximum, mean, and standard deviation. Comparisons are restricted to the same index and formula version on matching grids so their value distributions can be interpreted consistently.
