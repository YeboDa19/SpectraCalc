-- SpectraCalc schema migration 2: parameters, zonal statistics, immutable built-in versions.
CREATE TABLE IF NOT EXISTS spectracalc.zonal_stats (
  run_id bigint NOT NULL REFERENCES spectracalc.processing_runs ON DELETE CASCADE,
  polygon_id text NOT NULL, mean double precision, minimum double precision,
  maximum double precision, standard_deviation double precision, valid_pixel_count bigint,
  PRIMARY KEY(run_id, polygon_id)
);
CREATE INDEX IF NOT EXISTS processing_runs_started_at_idx ON spectracalc.processing_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS processing_runs_extent_gix ON spectracalc.processing_runs USING GIST(output_extent);
CREATE INDEX IF NOT EXISTS scenes_footprint_gix ON spectracalc.scenes USING GIST(footprint);
CREATE TABLE IF NOT EXISTS spectracalc.index_roles (
  version_id bigint NOT NULL REFERENCES spectracalc.index_versions ON DELETE CASCADE,
  role text NOT NULL CHECK(role IN ('green','red','nir','swir1')),
  PRIMARY KEY(version_id,role)
);
INSERT INTO spectracalc.index_roles(version_id,role)
SELECT v.version_id,r.role FROM spectracalc.index_versions v JOIN spectracalc.indices i USING(index_id)
CROSS JOIN LATERAL (VALUES ('red'),('nir')) AS r(role) WHERE i.abbreviation IN ('NDVI','SAVI')
ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.index_roles(version_id,role)
SELECT v.version_id,r.role FROM spectracalc.index_versions v JOIN spectracalc.indices i USING(index_id)
CROSS JOIN LATERAL (VALUES ('green'),('swir1')) AS r(role) WHERE i.abbreviation='MNDWI'
ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.index_roles(version_id,role)
SELECT v.version_id,r.role FROM spectracalc.index_versions v JOIN spectracalc.indices i USING(index_id)
CROSS JOIN LATERAL (VALUES ('nir'),('swir1')) AS r(role) WHERE i.abbreviation='NDBI'
ON CONFLICT DO NOTHING;

-- Role rows are a design check for a second sensor family; the calculation UI
-- still defaults to Sentinel-2 and users must set/check the correct calibration.
INSERT INTO spectracalc.sensors(name,satellite) VALUES ('Landsat 8/9 OLI','Landsat 8/9') ON CONFLICT DO NOTHING;
INSERT INTO spectracalc.sensor_bands(sensor_id,band_code,role,wavelength_nm,native_resolution_m,scale_factor,offset_value)
-- Convert Landsat Collection 2 Level-2 SR: (DN * 0.0000275) - 0.2,
-- represented by this plugin's convention (DN + offset) / scale.
SELECT sensor_id,b.band,b.role,b.wave,30,36363.6363636364,-7272.72727272727 FROM spectracalc.sensors s
CROSS JOIN (VALUES ('B3','green',560),('B4','red',655),('B5','nir',865),('B6','swir1',1610)) AS b(band,role,wave)
WHERE s.name='Landsat 8/9 OLI' ON CONFLICT DO NOTHING;

-- SAVI L is a real parameter so users can adjust it when rerunning a calculation.
INSERT INTO spectracalc.index_versions(index_id,version,formula)
SELECT index_id,2,'(1+L)*(nir-red)/(nir+red+L)'
FROM spectracalc.indices WHERE abbreviation='SAVI'
ON CONFLICT(index_id,version) DO NOTHING;
INSERT INTO spectracalc.index_parameters(version_id,name,default_value,minimum,maximum)
SELECT v.version_id,'L',0.5,0,1
FROM spectracalc.index_versions v JOIN spectracalc.indices i USING(index_id)
WHERE i.abbreviation='SAVI' AND v.version=2
ON CONFLICT(version_id,name) DO NOTHING;
INSERT INTO spectracalc.index_roles(version_id,role)
SELECT v.version_id,r.role FROM spectracalc.index_versions v JOIN spectracalc.indices i USING(index_id)
CROSS JOIN LATERAL (VALUES ('red'),('nir')) AS r(role)
WHERE i.abbreviation='SAVI' AND v.version=2 ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION spectracalc.protect_builtin_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM spectracalc.indices i WHERE i.index_id=OLD.index_id AND i.is_custom=false) THEN
    RAISE EXCEPTION 'Built-in formula versions are immutable';
  END IF;
  RETURN OLD;
END $$;
DROP TRIGGER IF EXISTS protect_builtin_version ON spectracalc.index_versions;
CREATE TRIGGER protect_builtin_version BEFORE UPDATE OR DELETE ON spectracalc.index_versions
FOR EACH ROW EXECUTE FUNCTION spectracalc.protect_builtin_version();
INSERT INTO spectracalc.schema_version(version) VALUES (2) ON CONFLICT DO NOTHING;
