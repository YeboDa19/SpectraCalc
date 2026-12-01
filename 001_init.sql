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
  is_custom boolean NOT NULL DEFAULT false, owner_name text,
  is_active boolean NOT NULL DEFAULT true
);
-- Existing custom indices may be referenced by historical formula versions and runs.
-- Keep those records, but allow the index to be removed from the active library.
ALTER TABLE spectracalc.indices ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT true;
ALTER TABLE spectracalc.indices DROP CONSTRAINT IF EXISTS indices_abbreviation_key;
CREATE UNIQUE INDEX IF NOT EXISTS indices_active_abbreviation_key
  ON spectracalc.indices(abbreviation) WHERE is_active;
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
CROSS JOIN (VALUES ('B02','blue',490,10),('B03','green',560,10),('B04','red',665,10),('B05','rededge',705,20),('B08','nir',842,10),('B11','swir1',1610,20),('B12','swir2',2190,20)) AS b(band,role,wave,res)
WHERE s.name='Sentinel-2 MSI' ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.indices(name, abbreviation, category, description, is_custom) VALUES
 ('Normalized Difference Vegetation Index','NDVI','vegetation','Greenness and vegetation vigor.',false),
 ('Soil Adjusted Vegetation Index','SAVI','vegetation','Soil-adjusted vegetation index. L is user-set from 0 to 1 (suggested 0.5).',false),
 ('Modified Normalized Difference Water Index','MNDWI','water','Highlights open water.',false),
 ('Normalized Difference Built-up Index','NDBI','built-up','Built-up index: (SWIR1 - NIR) / (SWIR1 + NIR), Sentinel-2 B11 and B08.',false),
 ('Normalized Difference Water Index (McFeeters)','NDWI','water','McFeeters open-water definition: (green - NIR) / (green + NIR), Sentinel-2 B03 and B08.',false),
 ('Normalized Difference Moisture Index','NDMI','moisture','(NIR - SWIR1) / (NIR + SWIR1), Sentinel-2 B08 and B11.',false),
 ('Enhanced Vegetation Index','EVI','vegetation','2.5*(NIR-red)/(NIR+6*red-7.5*blue+1), Sentinel-2 B08, B04, B02.',false),
 ('Normalized Burn Ratio','NBR','burn severity','(NIR - SWIR2) / (NIR + SWIR2), Sentinel-2 B08 and B12.',false),
 ('Normalized Difference Red Edge Index (B05 default)','NDRE','vegetation','(NIR - rededge) / (NIR + rededge), using Sentinel-2 B08 and B05.',false)
ON CONFLICT (abbreviation) WHERE is_active DO NOTHING;
INSERT INTO spectracalc.index_versions(index_id, version, formula)
SELECT index_id,1, CASE abbreviation WHEN 'NDVI' THEN '(nir-red)/(nir+red)'
 WHEN 'SAVI' THEN '(1+L)*(nir-red)/(nir+red+L)' WHEN 'MNDWI' THEN '(green-swir1)/(green+swir1)'
 WHEN 'NDBI' THEN '(swir1-nir)/(swir1+nir)' WHEN 'NDWI' THEN '(green-nir)/(green+nir)'
 WHEN 'NDMI' THEN '(nir-swir1)/(nir+swir1)' WHEN 'EVI' THEN '2.5*(nir-red)/(nir+6*red-7.5*blue+1)'
 WHEN 'NBR' THEN '(nir-swir2)/(nir+swir2)' WHEN 'NDRE' THEN '(nir-rededge)/(nir+rededge)' END FROM spectracalc.indices
WHERE abbreviation IN ('NDVI','SAVI','MNDWI','NDBI','NDWI','NDMI','EVI','NBR','NDRE')
AND NOT EXISTS (SELECT 1 FROM spectracalc.index_versions v WHERE v.index_id=spectracalc.indices.index_id) ON CONFLICT DO NOTHING;
-- Upgrade existing databases without changing any prior formula version or run.
INSERT INTO spectracalc.index_versions(index_id, version, formula)
SELECT i.index_id,COALESCE(MAX(v.version),0)+1,'(1+L)*(nir-red)/(nir+red+L)'
FROM spectracalc.indices i LEFT JOIN spectracalc.index_versions v ON v.index_id=i.index_id
WHERE i.abbreviation='SAVI' AND NOT EXISTS (SELECT 1 FROM spectracalc.index_versions x WHERE x.index_id=i.index_id AND x.formula='(1+L)*(nir-red)/(nir+red+L)')
GROUP BY i.index_id;
INSERT INTO spectracalc.index_parameters(version_id,name,default_value,minimum,maximum)
SELECT version_id,'L',0.5,0,1 FROM spectracalc.index_versions WHERE formula='(1+L)*(nir-red)/(nir+red+L)'
ON CONFLICT(version_id,name) DO UPDATE SET default_value=EXCLUDED.default_value,minimum=EXCLUDED.minimum,maximum=EXCLUDED.maximum;
INSERT INTO spectracalc.schema_version(version) VALUES (1),(2),(3) ON CONFLICT DO NOTHING;
