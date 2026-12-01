# SpectraCalc

SpectraCalc is a QGIS plugin for calculating Sentinel‑2 spectral indices from raster bands. It validates formulas with a restricted evaluator, creates a GeoTIFF, and can save run configuration and statistics in PostgreSQL/PostGIS.

## Built-in indices

| Index | Formula | Sentinel‑2 roles and default bands |
|---|---|---|
| NDVI | `(nir - red) / (nir + red)` | NIR B08, red B04 |
| SAVI | `(1 + L) * (nir - red) / (nir + red + L)` | NIR B08, red B04; user enters L from 0 through 1 (suggested 0.5) |
| MNDWI | `(green - swir1) / (green + swir1)` | green B03, SWIR1 B11 |
| NDWI (McFeeters open-water definition) | `(green - nir) / (green + nir)` | green B03, NIR B08 |
| NDMI | `(nir - swir1) / (nir + swir1)` | NIR B08, SWIR1 B11 |
| EVI | `2.5 * (nir - red) / (nir + 6 * red - 7.5 * blue + 1)` | NIR B08, red B04, blue B02 |
| NDBI | `(swir1 - nir) / (swir1 + nir)` | SWIR1 B11, NIR B08 |
| NBR | `(nir - swir2) / (nir + swir2)` | NIR B08, SWIR2 B12 |
| NDRE (B05 default) | `(nir - rededge) / (nir + rededge)` | NIR B08, red-edge 1 B05 |

Names state which NDWI definition and NDRE red-edge band are used. B05 is the documented NDRE default; users can map `rededge` to another band manually if their workflow requires it. Sentinel‑2 band wavelengths and native pixel sizes differ. In particular, B05/B11/B12 are 20 m, while B02/B03/B04/B08 are 10 m. Inputs must already share a grid; the plugin does not resample.

## Raster selection and formulas

Select a QGIS raster layer for each required role. Multiband layers show their available band numbers and GDAL band descriptions. Sentinel‑2 band descriptions/metadata are used to preselect a band only when a band code such as B08 is present. Layer names are not used to guess band identity. If no reliable match is found, choose the correct band from the displayed list. Separate single-band rasters are supported (choose band 1).

The calculation checks raster dimensions, CRS, and geotransform across selected bands, and masks the selected band’s NoData pixels. Choose an output GeoTIFF. The plugin prevents overwriting any selected input path and asks before replacing an existing output.

Allowed raster variables are `blue`, `green`, `red`, `rededge`, `nir`, `swir1`, and `swir2`. Their default Sentinel‑2 bands are B02, B03, B04, B05, B08, B11, and B12 respectively. `L` is a formula parameter for SAVI, not a raster role.

Formulas may also use wavelength constants in nanometres: `lambda_blue`, `lambda_green`, `lambda_red`, `lambda_rededge`, `lambda_nir`, `lambda_swir1`, and `lambda_swir2`. The Calculate panel shows editable center-wavelength values when a formula uses them; defaults are 490, 560, 665, 705, 842, 1610, and 2190 nm. Adjust these for the selected sensor/band when the defaults do not apply. These are scalar constants, while role names represent per-pixel raster arrays. A mapped result still needs at least one raster role; a formula made only from wavelengths would produce a scalar, not a spatial index raster.

Additional custom formula parameters can be declared in the index editor as JSON, for example `{"L":{"default":0.5,"minimum":0,"maximum":1}}`. Names in formulas must be a supported raster role, wavelength constant, or declared parameter. Parameters are requested during calculation and saved with run history. Replaying a run restores its source paths, band numbers, parameter values, and wavelength values as defaults. The formula evaluator accepts arithmetic, numeric constants, and `sqrt`, `abs`, `log`, `exp`, `min`, and `max`; it does not use Python `eval`.

## Setup and upgrade

1. Install in the QGIS profile `python/plugins/` folder, enable SpectraCalc in Plugin Manager, and restart QGIS if needed (QGIS 3.22+).
2. QGIS supplies Python, NumPy and GDAL. Install `psycopg2` into QGIS’s Python environment for database use.
3. Create/use a PostgreSQL database with PostGIS. If needed, a database administrator can create the PostGIS extension first.
4. Run `001_init.sql` using a database account allowed to create/alter the schema tables and indexes and create the PostGIS extension (or have an administrator create the extension). This script is safe to rerun: it creates missing tables, seeds missing library entries, adds the parameterized SAVI formula as a new version when required, and adds support for archiving custom indices while retaining their formula versions and run records. For an existing database, run the same script again to apply these upgrades. `schema_version` records version 3.

   ```bash
   createdb spectracalc
   psql -d spectracalc -f /path/to/SpectraCalc/001_init.sql
   ```

   Omit `createdb` for an existing database. The plugin account needs read access to the library, rights to manage its custom indices and parameters, and rights to add/delete run and input history. **Remove custom** hides the index from the active library; it keeps formula versions referenced by saved runs so history and reruns continue to work. Its abbreviation can be reused after removal.
5. In the plugin **Database** tab, enter connection details and choose **Connect and load library**. Password is held in memory for the QGIS session only.

## Typical workflow

1. Load raster data into QGIS and prepare matching grids.
2. Connect to the database, select an index, map each requested role to a layer and band, and enter requested formula parameters.
3. Choose the output path and calculate. Review result statistics; optionally save the run to the database.
4. Use **Manage Indices** for custom formulas, and **History** to reopen outputs, replay runs, compare compatible runs, or clear history records. Existing history records without saved run configuration cannot be replayed.

The plugin uses pixel values as stored; it does not automatically apply reflectance scale factors or offsets. Prepare values as appropriate for your formula. Histogram comparison requires the same index/version and matching output grids.

## Verification limits

The included local checks can exercise formula math and Python syntax without QGIS/PostgreSQL. Actual QGIS UI, GDAL raster metadata behavior, PostgreSQL migrations, and PostGIS permissions should be checked in their respective environments.
