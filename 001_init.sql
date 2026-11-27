CREATE EXTENSION IF NOT EXISTS postgis;
CREATE SCHEMA IF NOT EXISTS spectracalc;
CREATE TABLE IF NOT EXISTS spectracalc.schema_version (
  version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS spectracalc.sensors (
  sensor_id bigserial PRIMARY KEY, name text UNIQUE NOT NULL, satellite text NOT NULL
);
CREATE TABLE IF NOT EXISTS spectracalc.sensor_bands (
  sensor_id bigint REFERENCES spectracalc.sensors ON DELETE CASCADE,
  band_code text NOT NULL, role text NOT NULL, wavelength_nm numeric,
  native_resolution_m numeric NOT NULL, scale_factor numeric NOT NULL DEFAULT 10000,
  offset_value numeric NOT NULL DEFAULT 0, PRIMARY KEY(sensor_id, band_code)
);
CREATE TABLE IF NOT EXISTS spectracalc.indices (
  index_id bigserial PRIMARY KEY, name text NOT NULL, abbreviation text UNIQUE NOT NULL,
  category text NOT NULL, description text NOT NULL DEFAULT '', citation text NOT NULL DEFAULT '',
  is_custom boolean NOT NULL DEFAULT false, owner_name text
);
CREATE TABLE IF NOT EXISTS spectracalc.index_versions (
  version_id bigserial PRIMARY KEY, index_id bigint NOT NULL REFERENCES spectracalc.indices,
  version integer NOT NULL, formula text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(index_id, version)
);
CREATE TABLE IF NOT EXISTS spectracalc.index_parameters (
  version_id bigint REFERENCES spectracalc.index_versions ON DELETE CASCADE,
  name text NOT NULL, default_value double precision NOT NULL,
  minimum double precision, maximum double precision, PRIMARY KEY(version_id, name)
);
CREATE TABLE IF NOT EXISTS spectracalc.scenes (
  scene_id bigserial PRIMARY KEY, product_id text UNIQUE NOT NULL, sensor_id bigint REFERENCES spectracalc.sensors,
  acquired_on date, footprint geometry(Polygon, 4326)
);
CREATE TABLE IF NOT EXISTS spectracalc.processing_runs (
  run_id bigserial PRIMARY KEY, version_id bigint REFERENCES spectracalc.index_versions,
  scene_id bigint REFERENCES spectracalc.scenes, parameters jsonb NOT NULL DEFAULT '{}',
  resampling text, output_path text NOT NULL, output_extent geometry(Polygon),
  started_at timestamptz NOT NULL DEFAULT now(), status text NOT NULL CHECK(status IN ('success','failed')),
  error_message text, username text, hostname text, plugin_version text, qgis_version text
);
CREATE TABLE IF NOT EXISTS spectracalc.processing_inputs (
  run_id bigint REFERENCES spectracalc.processing_runs ON DELETE CASCADE, role text NOT NULL,
  file_path text NOT NULL, band_index integer NOT NULL DEFAULT 1, crs text, pixel_size_x double precision,
  pixel_size_y double precision, scale_factor double precision, offset_value double precision,
  PRIMARY KEY(run_id, role)
);
CREATE OR REPLACE FUNCTION spectracalc.protect_builtin_index() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.is_custom = false THEN RAISE EXCEPTION 'Built-in indices are immutable; copy the index first'; END IF;
  RETURN OLD;
END $$;
DROP TRIGGER IF EXISTS protect_builtin_index ON spectracalc.indices;
CREATE TRIGGER protect_builtin_index BEFORE UPDATE OR DELETE ON spectracalc.indices
FOR EACH ROW EXECUTE FUNCTION spectracalc.protect_builtin_index();
INSERT INTO spectracalc.sensors(name, satellite) VALUES ('Sentinel-2 MSI','Sentinel-2') ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.sensor_bands(sensor_id, band_code, role, wavelength_nm, native_resolution_m, scale_factor, offset_value)
SELECT sensor_id, b.band, b.role, b.wave, b.res, 10000, 0 FROM spectracalc.sensors s
CROSS JOIN (VALUES ('B03','green',560,10),('B04','red',665,10),('B08','nir',842,10),('B11','swir1',1610,20)) AS b(band,role,wave,res)
WHERE s.name='Sentinel-2 MSI' ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.indices(name, abbreviation, category, description, is_custom) VALUES
 ('Normalized Difference Vegetation Index','NDVI','vegetation','Greenness and vegetation vigor.',false),
 ('Soil Adjusted Vegetation Index','SAVI','vegetation','Vegetation index with soil adjustment L=0.5.',false),
 ('Modified Normalized Difference Water Index','MNDWI','water','Highlights open water.',false),
 ('Normalized Difference Built-up Index','NDBI','built-up','Highlights built-up surfaces.',false)
ON CONFLICT (abbreviation) DO NOTHING;
INSERT INTO spectracalc.index_versions(index_id, version, formula)
SELECT index_id,1, CASE abbreviation WHEN 'NDVI' THEN '(nir-red)/(nir+red)'
 WHEN 'SAVI' THEN '1.5*(nir-red)/(nir+red+0.5)' WHEN 'MNDWI' THEN '(green-swir1)/(green+swir1)'
 WHEN 'NDBI' THEN '(swir1-nir)/(swir1+nir)' END FROM spectracalc.indices
WHERE abbreviation IN ('NDVI','SAVI','MNDWI','NDBI') ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.schema_version(version) VALUES (1) ON CONFLICT DO NOTHING;
