"""SpectraCalc: QGIS spectral index calculator with PostGIS library and history."""
import os
import json
import socket
import getpass
import re
import tempfile
import shutil
import xml.etree.ElementTree as ET
import numpy as np
from qgis.PyQt.QtCore import QSettings, QVariant
from qgis.PyQt.QtWidgets import (QAction, QDockWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QFormLayout, QComboBox, QLineEdit, QPushButton, QLabel, QFileDialog, QMessageBox,
    QTabWidget, QTableWidget, QTableWidgetItem, QListWidget, QAbstractItemView, QCheckBox,
    QDialog, QDialogButtonBox, QListWidgetItem, QInputDialog)
from qgis.PyQt.QtGui import QColor
from qgis.core import (QgsRasterLayer, QgsProject, QgsTask, QgsApplication,
    QgsMessageLog, Qgis, QgsVectorLayer, QgsFeature, QgsGeometry, QgsField,
    QgsRasterShader, QgsColorRampShader, QgsSingleBandPseudoColorRenderer)
from osgeo import gdal, osr
from .formula import required_names, evaluate, FormulaError

NODATA = -9999.0
ROLES = {"green", "red", "nir", "swir1"}
ROLE_LABELS = {
    "green": "Green reflectance — Sentinel-2 B03",
    "red": "Red reflectance — Sentinel-2 B04",
    "nir": "Near infrared — Sentinel-2 B08",
    "swir1": "Short-wave infrared 1 — Sentinel-2 B11",
}
PRESETS = [
    ("NDVI", "(nir-red)/(nir+red)", "vegetation"),
    ("SAVI", "(1+L)*(nir-red)/(nir+red+L)", "vegetation"),
    ("MNDWI", "(green-swir1)/(green+swir1)", "water"),
    ("NDBI", "(swir1-nir)/(swir1+nir)", "built-up"),
]


def _db_connect(settings):
    try:
        import psycopg2
    except ImportError:
        raise RuntimeError("psycopg2 is not available in this QGIS Python environment. Install it for QGIS, restart QGIS, and try again.")
    return psycopg2.connect(host=settings["host"], port=settings["port"], dbname=settings["database"],
                            user=settings["user"], password=settings["password"], connect_timeout=5)


class _CalcTask(QgsTask):
    def __init__(self, formula, roles, paths, output, version_id, db_settings,
                 calibration=None, resampling="bilinear", scl_path=None, formula_parameters=None, scene_info=None, index_abbr="INDEX", band_indices=None, sensor_name="Sentinel-2 MSI"):
        super().__init__("SpectraCalc calculation", QgsTask.CanCancel)
        self.formula, self.roles, self.paths, self.output = formula, roles, paths, output
        self.band_indices=band_indices or {role:1 for role in paths}
        self.version_id, self.db_settings, self.error = version_id, db_settings, None
        self.calibration = calibration or {}
        self.resampling, self.scl_path = resampling, scl_path
        self.formula_parameters = formula_parameters or {}
        self.scene_info = scene_info
        self.index_abbr = index_abbr
        self.sensor_name = sensor_name
        self.output_complete = False

    def _record(self, status, error=None, datasets=None):
        """Write a run and its role inputs in one database transaction."""
        if not self.db_settings: return
        conn = _db_connect(self.db_settings)
        try:
            cur = conn.cursor()
            extent_wkt = None; extent_srid = 0
            if datasets:
                ds = next(iter(datasets.values())); gt = ds.GetGeoTransform()
                x0, y0 = gt[0], gt[3]
                x1 = x0 + ds.RasterXSize * gt[1] + ds.RasterYSize * gt[2]
                y1 = y0 + ds.RasterXSize * gt[4] + ds.RasterYSize * gt[5]
                extent_wkt = "POLYGON((%s %s,%s %s,%s %s,%s %s,%s %s))" % (x0,y0,x1,y0,x1,y1,x0,y1,x0,y0)
                spatial_ref = osr.SpatialReference(); spatial_ref.ImportFromWkt(ds.GetProjection()); spatial_ref.AutoIdentifyEPSG()
                extent_srid = int(spatial_ref.GetAuthorityCode(None) or 0)
            run_parameters = {"sensor":self.sensor_name,"calibration": self.calibration, "formula_parameters": self.formula_parameters, "resampling": self.resampling,
                              "scl_mask": bool(self.scl_path)}
            scene_id=None
            if self.scene_info and extent_wkt:
                cur.execute("SELECT sensor_id FROM spectracalc.sensors WHERE name='Sentinel-2 MSI'")
                sensor=cur.fetchone(); sensor_id=sensor[0] if sensor else None
                cur.execute("""INSERT INTO spectracalc.scenes(product_id,sensor_id,acquired_on,footprint)
                    VALUES(%s,%s,%s,ST_Transform(ST_GeomFromText(%s,%s),4326))
                    ON CONFLICT(product_id) DO UPDATE SET product_id=EXCLUDED.product_id RETURNING scene_id""",
                    (self.scene_info.get("product_id"),sensor_id,self.scene_info.get("acquired_on"),extent_wkt,extent_srid))
                scene_id=cur.fetchone()[0]
            cur.execute("""INSERT INTO spectracalc.processing_runs
                (version_id, scene_id, parameters, resampling, output_path, output_extent, status, error_message, username, hostname, plugin_version, qgis_version)
                VALUES (%s,%s,%s::jsonb,%s,%s,ST_GeomFromText(%s,%s),%s,%s,%s,%s,'0.3.0',%s) RETURNING run_id""",
                (self.version_id, scene_id, json.dumps(run_parameters), self.resampling, self.output, extent_wkt, extent_srid, status, error, getpass.getuser(), socket.gethostname(), Qgis.QGIS_VERSION))
            run_id = cur.fetchone()[0]
            input_paths = dict(self.paths)
            if self.scl_path: input_paths["scl"] = self.scl_path
            for role, path in input_paths.items():
                ds = datasets.get(role) or gdal.Open(path)
                if ds is None: continue
                gt = ds.GetGeoTransform()
                cur.execute("""INSERT INTO spectracalc.processing_inputs
                    (run_id, role, file_path, band_index, crs, pixel_size_x, pixel_size_y)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (run_id, role, path, self.band_indices.get(role,1), ds.GetProjection(), abs(gt[1]), abs(gt[5])))
                if role in self.calibration:
                    cur.execute("UPDATE spectracalc.processing_inputs SET scale_factor=%s,offset_value=%s WHERE run_id=%s AND role=%s",
                        (self.calibration[role]["scale"], self.calibration[role]["offset"], run_id, role))
            conn.commit()
        except Exception:
            conn.rollback(); raise
        finally:
            conn.close()

    def run(self):
        datasets, aligned, arrays = {}, {}, {}
        temp_dir = tempfile.mkdtemp(prefix="spectracalc-")
        out = None; output_started = False; output_complete = False
        try:
            for role, path in self.paths.items():
                ds = gdal.Open(path)
                if ds is None: raise RuntimeError("Could not open raster for " + role + ": " + path)
                datasets[role] = ds
            # Use the finest input grid as target; resample all other roles to it.
            reference_role = min(datasets, key=lambda r: abs(datasets[r].GetGeoTransform()[1] * datasets[r].GetGeoTransform()[5]))
            first = datasets[reference_role]; gt = first.GetGeoTransform()
            x0, y0 = gt[0], gt[3]
            x1 = x0 + first.RasterXSize * gt[1] + first.RasterYSize * gt[2]
            y1 = y0 + first.RasterXSize * gt[4] + first.RasterYSize * gt[5]
            bounds = [min(x0,x1), min(y0,y1), max(x0,x1), max(y0,y1)]
            for role, source in datasets.items():
                if source.RasterXSize == first.RasterXSize and source.RasterYSize == first.RasterYSize and source.GetGeoTransform() == gt and source.GetProjection() == first.GetProjection():
                    aligned[role] = source
                else:
                    target = os.path.join(temp_dir, role + ".tif")
                    warp_source=source
                    if self.band_indices.get(role,1)!=1 or source.RasterCount>1:
                        warp_source=gdal.Translate(os.path.join(temp_dir,role+"_band.tif"),source,bandList=[self.band_indices.get(role,1)])
                        if warp_source is None: raise RuntimeError("Could not select band %s for %s."%(self.band_indices.get(role,1),role))
                    warped = gdal.Warp(target, warp_source, dstSRS=first.GetProjection(), outputBounds=bounds,
                                       width=first.RasterXSize, height=first.RasterYSize,
                                       resampleAlg=self.resampling)
                    if warped is None: raise RuntimeError("Could not align " + role + " to the reference grid.")
                    aligned[role] = warped
            scl = None
            if self.scl_path:
                scl_src = gdal.Open(self.scl_path)
                if scl_src is None: raise RuntimeError("Could not open the SCL cloud mask raster.")
                scl = gdal.Warp(os.path.join(temp_dir,"scl.tif"), scl_src, dstSRS=first.GetProjection(), outputBounds=bounds,
                                width=first.RasterXSize, height=first.RasterYSize, resampleAlg="near")
                if scl is None: raise RuntimeError("Could not align SCL mask to the output grid.")
            driver = gdal.GetDriverByName("GTiff")
            if driver is None: raise RuntimeError("GDAL GeoTIFF driver is unavailable.")
            if not os.path.isdir(os.path.dirname(os.path.abspath(self.output))): raise RuntimeError("Output folder does not exist.")
            output_started = True
            out = driver.Create(self.output, first.RasterXSize, first.RasterYSize, 1, gdal.GDT_Float32, options=["COMPRESS=LZW"])
            if out is None: raise RuntimeError("GDAL could not create the file. Check folder permissions or close an existing output file.")
            out.SetGeoTransform(first.GetGeoTransform()); out.SetProjection(first.GetProjection())
            band = out.GetRasterBand(1); band.SetNoDataValue(NODATA)
            # Process in bounded row blocks instead of loading a complete scene into RAM.
            block_rows = 256
            mask_classes = np.array([0, 1, 3, 8, 9, 10, 11], dtype=np.uint8)
            for y in range(0, first.RasterYSize, block_rows):
                if self.isCanceled(): raise RuntimeError("Calculation cancelled.")
                rows = min(block_rows, first.RasterYSize - y)
                values = {}
                for role, ds in aligned.items():
                    band_index=1 if ds.RasterCount==1 else self.band_indices.get(role,1)
                    source_band = ds.GetRasterBand(band_index)
                    array = source_band.ReadAsArray(0, y, first.RasterXSize, rows).astype(np.float32)
                    nd = source_band.GetNoDataValue()
                    nodata_mask = ((np.isnan(array) if np.isnan(nd) else array == nd) if nd is not None else np.zeros(array.shape,dtype=bool))
                    calibration = self.calibration.get(role, {"scale": 1.0, "offset": 0.0})
                    array = (array + float(calibration["offset"])) / float(calibration["scale"] or 1.0)
                    values[role] = np.where(nodata_mask, np.nan, array)
                values.update(self.formula_parameters)
                result = evaluate(self.formula, values)
                if scl is not None:
                    classes = scl.GetRasterBand(1).ReadAsArray(0, y, first.RasterXSize, rows)
                    result = np.where(np.isin(classes, mask_classes), np.nan, result)
                band.WriteArray(np.where(np.isfinite(result), result, NODATA), 0, y)
                self.setProgress(100.0 * (y + rows) / first.RasterYSize)
            band.SetDescription("SpectraCalc result")
            out.SetMetadata({"SPECTRACALC_FORMULA": self.formula, "SPECTRACALC_INDEX": self.index_abbr,
                             "SPECTRACALC_SENSOR": self.sensor_name,
                             "SPECTRACALC_ROLES": ",".join(sorted(self.paths)),
                             "SPECTRACALC_PARAMETERS": json.dumps(self.formula_parameters),
                             "SPECTRACALC_CALIBRATION": json.dumps(self.calibration), "SPECTRACALC_RESAMPLING": self.resampling,
                             "SPECTRACALC_SCL_MASK": str(bool(scl))})
            out.FlushCache(); out = None
            output_complete = True
            self.output_complete = True
            for ds in aligned.values():
                if ds not in datasets.values(): ds = None
            self._record("success", datasets=datasets)
            return True
        except Exception as exc:
            out = None
            if output_started and not output_complete and os.path.isfile(self.output):
                try: os.remove(self.output)
                except OSError: pass
            self.error = str(exc)
            try: self._record("failed", error=self.error, datasets=datasets)
            except Exception as db_exc: self.error += "\nHistory write also failed: " + str(db_exc)
            return False
        finally:
            aligned.clear(); datasets.clear(); arrays.clear()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def finished(self, ok):
        if ok:
            layer = QgsRasterLayer(self.output, os.path.basename(self.output))
            if layer.isValid():
                SpectraCalcPlugin._style_raster(layer,self.index_abbr)
                QgsProject.instance().addMapLayer(layer)
            QMessageBox.information(None, "SpectraCalc", "Output and history record created:\n" + self.output)
        else:
            QgsMessageLog.logMessage(self.error or "Calculation failed", "SpectraCalc", Qgis.Critical)
            if self.output_complete and os.path.isfile(self.output):
                layer=QgsRasterLayer(self.output,os.path.basename(self.output))
                if layer.isValid(): SpectraCalcPlugin._style_raster(layer,self.index_abbr); QgsProject.instance().addMapLayer(layer)
                QMessageBox.warning(None,"Output created; history failed",self.error or "The raster was created, but the history record failed.")
            else: QMessageBox.critical(None, "SpectraCalc", self.error or "Calculation cancelled")


class SpectraCalcPlugin:
    def __init__(self, iface):
        self.iface, self.dock, self.action = iface, None, None
        self.db_settings = None
        self.indices = []

    def initGui(self):
        self.action = QAction("SpectraCalc", self.iface.mainWindow())
        self.action.triggered.connect(self.show)
        self.iface.addPluginToMenu("&SpectraCalc", self.action); self.iface.addToolBarIcon(self.action)

    def unload(self):
        self.iface.removePluginMenu("&SpectraCalc", self.action); self.iface.removeToolBarIcon(self.action)
        if self.dock: self.iface.removeDockWidget(self.dock)

    def show(self):
        if self.dock: self.dock.show(); return
        self.dock = QDockWidget("SpectraCalc", self.iface.mainWindow())
        tabs = QTabWidget(); self.dock.setWidget(tabs)
        self._build_calculate_tab(tabs); self._build_manage_tab(tabs); self._build_history_tab(tabs); self._build_connection_tab(tabs)
        self.iface.addDockWidget(2, self.dock)

    def _build_calculate_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w); form = QFormLayout()
        self.sensor_combo=QComboBox(); self.sensor_combo.currentIndexChanged.connect(self._refresh_roles)
        form.addRow("Sensor",self.sensor_combo)
        self.index_combo = QComboBox(); form.addRow("Index", self.index_combo); layout.addLayout(form)
        self.roles_box = QVBoxLayout(); layout.addLayout(self.roles_box)
        self.run_parameters = QLineEdit(); self.run_parameters.setPlaceholderText("Example: L=0.5; G=2.5")
        param_form=QFormLayout(); param_form.addRow("Index parameters",self.run_parameters); layout.addLayout(param_form)
        options = QFormLayout(); self.resampling_combo = QComboBox()
        self.resampling_combo.addItem("Bilinear", "bilinear"); self.resampling_combo.addItem("Nearest neighbour", "near")
        options.addRow("Resampling mixed resolutions", self.resampling_combo)
        self.scl_check = QCheckBox("Apply Sentinel-2 SCL cloud/shadow/snow mask"); self.scl_check.stateChanged.connect(self._refresh_roles)
        options.addRow("Cloud mask", self.scl_check); layout.addLayout(options)
        self.output = QLineEdit(); self.output.setPlaceholderText("Choose output GeoTIFF path")
        browse = QPushButton("Choose output…"); browse.clicked.connect(self._choose_output)
        layout.addWidget(self.output); layout.addWidget(browse)
        self.status = QLabel("Connect to PostGIS to load indices and write spatial history."); layout.addWidget(self.status)
        run = QPushButton("Calculate"); run.clicked.connect(self._calculate); layout.addWidget(run)
        batch = QPushButton("Calculate multiple indices…"); batch.clicked.connect(self._calculate_multiple); layout.addWidget(batch)
        detect = QPushButton("Auto-detect bands from Sentinel-2 SAFE folder…"); detect.clicked.connect(self._auto_detect_safe); layout.addWidget(detect)
        self.index_combo.currentIndexChanged.connect(self._refresh_roles)
        tabs.addTab(w, "Calculate")

    def _build_manage_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w); self.index_list = QListWidget(); layout.addWidget(self.index_list)
        self.index_list.currentRowChanged.connect(self._select_index)
        form = QFormLayout(); self.name_edit = QLineEdit(); self.abbr_edit = QLineEdit(); self.category_edit = QLineEdit("other")
        self.formula_edit = QLineEdit(); self.description_edit = QLineEdit(); self.parameters_edit=QLineEdit(); self.citation_edit=QLineEdit()
        self.parameters_edit.setPlaceholderText("Defaults and optional bounds, e.g. L=0.5[0,1]")
        form.addRow("Name", self.name_edit); form.addRow("Abbreviation", self.abbr_edit)
        form.addRow("Category", self.category_edit); form.addRow("Formula", self.formula_edit); form.addRow("Description", self.description_edit)
        form.addRow("Citation",self.citation_edit)
        form.addRow("Parameters",self.parameters_edit)
        layout.addLayout(form)
        self.formula_edit.textChanged.connect(self._preview_formula)
        self.parameters_edit.textChanged.connect(self._preview_formula)
        guide = QLabel("Build with the controls below. Formula names are restricted to these spectral roles; the formula determines which raster layers Calculate will ask you to map.")
        guide.setWordWrap(True); layout.addWidget(guide)
        role_row = QHBoxLayout(); self.role_token = QComboBox()
        for role in ("green", "red", "nir", "swir1"): self.role_token.addItem(ROLE_LABELS[role], role)
        insert_role = QPushButton("Insert role"); insert_role.clicked.connect(self._insert_role)
        role_row.addWidget(self.role_token); role_row.addWidget(insert_role); layout.addLayout(role_row)
        op_row = QHBoxLayout(); self.operator_token = QComboBox()
        for label, token in [("+ add", " + "), ("− subtract", " - "), ("× multiply", " * "), ("÷ divide", " / "), ("Power **", " ** "), ("(", "("), (")", ")"), ("Number 0.5", "0.5")]: self.operator_token.addItem(label, token)
        insert_operator = QPushButton("Insert") ; insert_operator.clicked.connect(self._insert_operator)
        op_row.addWidget(self.operator_token); op_row.addWidget(insert_operator); layout.addLayout(op_row)
        template_row = QHBoxLayout(); self.template_combo = QComboBox()
        for name, formula, _category in PRESETS: self.template_combo.addItem(name + " example", formula)
        template_button = QPushButton("Use example"); template_button.clicked.connect(self._apply_template)
        template_row.addWidget(QLabel("Start from an example:")); template_row.addWidget(self.template_combo); template_row.addWidget(template_button); layout.addLayout(template_row)
        self.formula_feedback = QLabel("Roles needed: none yet")
        self.formula_feedback.setWordWrap(True); layout.addWidget(self.formula_feedback)
        row = QHBoxLayout()
        for label, callback in [("New", self._new_index), ("Save / new version", self._save_index), ("Delete custom", self._delete_index), ("Import JSON", self._import_json), ("Export JSON", self._export_json)]:
            b = QPushButton(label); b.clicked.connect(callback); row.addWidget(b)
        layout.addLayout(row); tabs.addTab(w, "Manage Indices")

    def _insert_role(self):
        token = self.role_token.currentData()
        if token: self.formula_edit.insert(token)

    def _insert_operator(self):
        token = self.operator_token.currentData()
        if token is not None: self.formula_edit.insert(token)

    def _apply_template(self):
        if self.formula_edit.isReadOnly(): self._new_index()
        template_name=self.template_combo.currentText().replace(" example","")
        if not self.name_edit.text().strip(): self.name_edit.setText("Custom "+template_name)
        if not self.abbr_edit.text().strip(): self.abbr_edit.setText(template_name.replace(" ","_").upper()+"_CUSTOM")
        self.formula_edit.setText(self.template_combo.currentData() or "")
        self.parameters_edit.setText("L=0.5[0,1]" if "L" in required_names(self.formula_edit.text()) else "")

    @staticmethod
    def _parse_parameter_specs(text):
        specs={}
        for entry in text.split(";"):
            if not entry.strip(): continue
            if "=" not in entry: raise FormulaError("Enter each parameter as name=value, separated by semicolons.")
            name,value=entry.split("=",1); name=name.strip()
            if not name.isidentifier() or name in ROLES: raise FormulaError("Parameter names must be identifiers and cannot replace spectral roles.")
            bounds=None
            if "[" in value:
                raw=value.strip()
                if not raw.endswith("]"): raise FormulaError("Parameter bounds must use value[min,max].")
                default_text,bounds_text=raw[:-1].split("[",1); parts=bounds_text.split(",")
                if len(parts)!=2: raise FormulaError("Parameter bounds need minimum and maximum values.")
                try: bounds=(float(parts[0]),float(parts[1]))
                except ValueError: raise FormulaError("Parameter bounds must be numbers.")
                if bounds[0]>bounds[1]: raise FormulaError("Parameter minimum cannot exceed maximum.")
                value=default_text
            try: default=float(value.strip())
            except ValueError: raise FormulaError("Parameter values must be numbers.")
            minimum,maximum=bounds if bounds else (None,None)
            if minimum is not None and not minimum<=default<=maximum: raise FormulaError("Parameter default must fall within its bounds.")
            specs[name]={"default":default,"minimum":minimum,"maximum":maximum}
        return specs

    @staticmethod
    def _parse_parameter_text(text):
        return {name:spec["default"] for name,spec in SpectraCalcPlugin._parse_parameter_specs(text).items()}

    def _get_parameters(self, version_id):
        conn=_db_connect(self.db_settings); cur=conn.cursor()
        cur.execute("SELECT name,default_value FROM spectracalc.index_parameters WHERE version_id=%s ORDER BY name",(version_id,))
        values=dict(cur.fetchall()); conn.close(); return values

    def _get_parameter_text(self,version_id):
        conn=_db_connect(self.db_settings); cur=conn.cursor()
        cur.execute("SELECT name,default_value,minimum,maximum FROM spectracalc.index_parameters WHERE version_id=%s ORDER BY name",(version_id,))
        rows=cur.fetchall(); conn.close()
        return "; ".join("%s=%s%s"%(name,value,("[%s,%s]"%(minimum,maximum) if minimum is not None and maximum is not None else "")) for name,value,minimum,maximum in rows)

    def _validate_parameter_bounds(self,version_id,values):
        conn=_db_connect(self.db_settings); cur=conn.cursor()
        cur.execute("SELECT name,minimum,maximum FROM spectracalc.index_parameters WHERE version_id=%s",(version_id,)); bounds=cur.fetchall(); conn.close()
        for name,minimum,maximum in bounds:
            value=values[name]
            if minimum is not None and value<minimum: raise FormulaError("%s must be at least %s."%(name,minimum))
            if maximum is not None and value>maximum: raise FormulaError("%s must be no greater than %s."%(name,maximum))

    def _preview_formula(self, *args):
        formula = self.formula_edit.text().strip()
        if not formula:
            self.formula_feedback.setText("Roles needed: none yet. Insert roles or start from an example.")
            return
        try:
            roles = required_names(formula)
            try: parameter_names=set(self._parse_parameter_specs(self.parameters_edit.text()))
            except FormulaError: parameter_names=set()
            invalid = roles - ROLES - parameter_names
            if invalid:
                self.formula_feedback.setText("Unsupported name(s): %s. Insert a role from the list above." % ", ".join(sorted(invalid)))
            elif roles & ROLES:
                self.formula_feedback.setText("Roles needed: " + " · ".join(ROLE_LABELS[r] for r in sorted(roles & ROLES)))
            else:
                self.formula_feedback.setText("No spectral roles found. Add at least one role to the formula.")
        except FormulaError:
            self.formula_feedback.setText("Formula is incomplete. Continue editing; the expression will be checked when you save.")

    def _build_history_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w)
        filters = QHBoxLayout(); self.history_index = QComboBox(); self.history_index.addItem("All indices", None)
        self.history_status = QComboBox(); self.history_status.addItems(["All statuses", "success", "failed"])
        self.history_from = QLineEdit(); self.history_from.setPlaceholderText("From YYYY-MM-DD")
        self.history_to = QLineEdit(); self.history_to.setPlaceholderText("To YYYY-MM-DD")
        self.study_area_combo = QComboBox(); self.study_area_combo.addItem("No study area filter", None)
        self.history_index.currentIndexChanged.connect(self._refresh_history)
        self.history_status.currentIndexChanged.connect(self._refresh_history)
        self.history_from.editingFinished.connect(self._refresh_history); self.history_to.editingFinished.connect(self._refresh_history)
        self.study_area_combo.currentIndexChanged.connect(self._refresh_history)
        filters.addWidget(self.history_index); filters.addWidget(self.history_status); filters.addWidget(self.history_from); filters.addWidget(self.history_to); filters.addWidget(self.study_area_combo)
        layout.addLayout(filters)
        buttons = QHBoxLayout()
        refresh = QPushButton("Refresh history"); refresh.clicked.connect(self._refresh_history); buttons.addWidget(refresh)
        rerun = QPushButton("Re-run selected"); rerun.clicked.connect(self._rerun_history); buttons.addWidget(rerun)
        footprints = QPushButton("Load history extents as map layer"); footprints.clicked.connect(self._load_history_extents); buttons.addWidget(footprints)
        self.zonal_layer_combo=QComboBox(); self.zonal_layer_combo.addItem("Choose polygon zones…",None)
        buttons.addWidget(self.zonal_layer_combo)
        zonal=QPushButton("Calculate zonal stats"); zonal.clicked.connect(self._calculate_zonal_stats); buttons.addWidget(zonal)
        layout.addLayout(buttons)
        self.history = QTableWidget(0, 6); self.history.setHorizontalHeaderLabels(["Run", "Index version", "Status", "Date", "Output", "Error"])
        self.history.setEditTriggers(QAbstractItemView.NoEditTriggers); self.history.cellDoubleClicked.connect(self._open_history_output)
        layout.addWidget(self.history); tabs.addTab(w, "History")

    def _build_connection_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w); form = QFormLayout(); q = QSettings();
        self.host_edit = QLineEdit(q.value("SpectraCalc/host", "localhost")); self.port_edit = QLineEdit(q.value("SpectraCalc/port", "5432"))
        self.database_edit = QLineEdit(q.value("SpectraCalc/database", "spectracalc")); self.user_edit = QLineEdit(q.value("SpectraCalc/user", ""))
        self.password_edit = QLineEdit(); self.password_edit.setEchoMode(QLineEdit.Password); self.password_edit.setPlaceholderText("Asked each QGIS session; never saved")
        form.addRow("Host", self.host_edit); form.addRow("Port", self.port_edit); form.addRow("Database", self.database_edit)
        form.addRow("User", self.user_edit); form.addRow("Password", self.password_edit); layout.addLayout(form)
        connect = QPushButton("Connect and load library"); connect.clicked.connect(self._connect_db); layout.addWidget(connect)
        layout.addWidget(QLabel("The password is used in memory for this QGIS session and is not saved in settings."))
        tabs.addTab(w, "Database")

    def _connect_db(self):
        settings = {"host": self.host_edit.text().strip(), "port": self.port_edit.text().strip(),
                    "database": self.database_edit.text().strip(), "user": self.user_edit.text().strip(), "password": self.password_edit.text()}
        if not settings["user"] or not settings["password"]:
            QMessageBox.warning(self.dock, "Database connection", "Enter your PostgreSQL username and password."); return
        try:
            conn = _db_connect(settings); cur=conn.cursor()
            cur.execute("SELECT COALESCE(MAX(version),0) FROM spectracalc.schema_version"); schema_version=cur.fetchone()[0]; conn.close()
            if schema_version<2: raise RuntimeError("Apply 002_processing_features.sql in this database before connecting this plugin version.")
            self.db_settings = settings
            q = QSettings(); q.setValue("SpectraCalc/host", settings["host"]); q.setValue("SpectraCalc/port", settings["port"])
            q.setValue("SpectraCalc/database", settings["database"]); q.setValue("SpectraCalc/user", settings["user"])
            self._load_sensors(); self._load_indices(); self._refresh_history()
            self.history_index.clear(); self.history_index.addItem("All indices", None)
            for row in self.indices: self.history_index.addItem("%s (%s)" % (row[1],row[2]), row[0])
            self.study_area_combo.clear(); self.study_area_combo.addItem("No study area filter", None)
            for layer in QgsProject.instance().mapLayers().values():
                if isinstance(layer,QgsVectorLayer) and layer.isValid() and layer.geometryType()==2:
                    self.study_area_combo.addItem(layer.name(),layer)
                    self.zonal_layer_combo.addItem(layer.name(),layer)
            self.status.setText("Connected to PostGIS. Indexes and history are database-backed.")
            QMessageBox.information(self.dock, "SpectraCalc", "Connected. Built-in and custom indices are loaded.")
        except Exception as exc: QMessageBox.critical(self.dock, "Database connection failed", str(exc))

    def _load_indices(self):
        conn = _db_connect(self.db_settings)
        try:
            cur = conn.cursor(); cur.execute("""SELECT i.index_id,i.name,i.abbreviation,i.category,i.description,i.is_custom,
                v.version_id,v.version,v.formula,i.citation FROM spectracalc.indices i JOIN LATERAL
                (SELECT * FROM spectracalc.index_versions WHERE index_id=i.index_id ORDER BY version DESC LIMIT 1) v ON true
                ORDER BY i.category,i.name""")
            self.indices = cur.fetchall()
        finally: conn.close()
        self.index_combo.clear(); self.index_list.clear()
        for row in self.indices:
            self.index_combo.addItem("%s (%s)" % (row[1], row[2]), row)
            self.index_list.addItem("%s (%s) — %s" % (row[1], row[2], "custom" if row[5] else "built-in"))
        self._refresh_roles()

    def _load_sensors(self):
        conn=_db_connect(self.db_settings); cur=conn.cursor()
        cur.execute("SELECT name FROM spectracalc.sensors ORDER BY name"); sensors=[row[0] for row in cur.fetchall()]; conn.close()
        self.sensor_combo.clear()
        for sensor in sensors: self.sensor_combo.addItem(sensor,sensor)
        preferred=self.sensor_combo.findText("Sentinel-2 MSI")
        if preferred>=0:self.sensor_combo.setCurrentIndex(preferred)

    def _role_label(self,role):
        sensor=self.sensor_combo.currentData() if hasattr(self,"sensor_combo") else "Sentinel-2 MSI"
        if self.db_settings and sensor:
            try:
                conn=_db_connect(self.db_settings); cur=conn.cursor()
                cur.execute("SELECT band_code FROM spectracalc.sensor_bands b JOIN spectracalc.sensors s USING(sensor_id) WHERE s.name=%s AND b.role=%s ORDER BY band_code LIMIT 1",(sensor,role))
                row=cur.fetchone(); conn.close()
                if row:return "%s role — %s %s"%(role.upper(),sensor,row[0])
            except Exception:pass
        return ROLE_LABELS[role]

    def _refresh_roles(self, *args):
        while self.roles_box.count():
            item = self.roles_box.takeAt(0); widget = item.widget()
            if widget: widget.deleteLater()
        row = self.index_combo.currentData()
        self.role_boxes = {}
        self.calibration_boxes = {}
        self._rerun_band_indices={}
        if not row: return
        try: roles = required_names(row[8]) & ROLES
        except FormulaError as exc: self.status.setText(str(exc)); return
        try:
            defaults=self._get_parameters(row[6])
            self.run_parameters.setText("; ".join("%s=%s"%(k,v) for k,v in defaults.items()))
        except Exception:
            defaults={}; self.run_parameters.clear()
        for role in sorted(roles):
            combo = QComboBox(); combo.addItem("Select raster layer…", None)
            for layer in QgsProject.instance().mapLayers().values():
                if isinstance(layer, QgsRasterLayer) and layer.isValid(): combo.addItem(layer.name(), layer)
            self.roles_box.addWidget(QLabel(self._role_label(role))); self.roles_box.addWidget(combo); self.role_boxes[role] = combo
            scale, offset = self._default_calibration(role)
            calibration_row = QHBoxLayout(); scale_edit = QLineEdit(str(scale)); offset_edit = QLineEdit(str(offset))
            scale_edit.setMaximumWidth(90); offset_edit.setMaximumWidth(90)
            calibration_row.addWidget(QLabel("Scale")); calibration_row.addWidget(scale_edit)
            calibration_row.addWidget(QLabel("Offset")); calibration_row.addWidget(offset_edit)
            self.roles_box.addLayout(calibration_row); self.calibration_boxes[role] = (scale_edit, offset_edit)
        self.scl_combo = None
        if self.scl_check.isChecked():
            self.scl_combo = QComboBox(); self.scl_combo.addItem("Select SCL layer…", None)
            for layer in QgsProject.instance().mapLayers().values():
                if isinstance(layer, QgsRasterLayer) and layer.isValid(): self.scl_combo.addItem(layer.name(), layer)
            self.roles_box.addWidget(QLabel("Scene Classification Layer (SCL)")); self.roles_box.addWidget(self.scl_combo)

    def _default_calibration(self, role):
        """Read role calibration from the selected Sentinel-2 sensor in PostGIS."""
        if getattr(self,"safe_calibration",{}).get(role) and self.sensor_combo.currentData()=="Sentinel-2 MSI": return self.safe_calibration[role]
        if self.db_settings:
            try:
                conn = _db_connect(self.db_settings); cur = conn.cursor()
                sensor=self.sensor_combo.currentData() if hasattr(self,"sensor_combo") else "Sentinel-2 MSI"
                cur.execute("""SELECT b.scale_factor,b.offset_value FROM spectracalc.sensor_bands b
                    JOIN spectracalc.sensors s USING(sensor_id) WHERE s.name=%s AND b.role=%s ORDER BY b.native_resolution_m LIMIT 1""",(sensor,role))
                row = cur.fetchone(); conn.close()
                if row: return float(row[0] or 1), float(row[1] or 0)
            except Exception: pass
        return 1.0, 0.0

    def _auto_detect_safe(self):
        folder=QFileDialog.getExistingDirectory(self.dock,"Choose Sentinel-2 SAFE product folder")
        if not folder:return
        sentinel=self.sensor_combo.findText("Sentinel-2 MSI")
        if sentinel>=0:self.sensor_combo.setCurrentIndex(sentinel)
        band_patterns={"green":r"_B03_10m\.jp2$","red":r"_B04_10m\.jp2$","nir":r"_B08_10m\.jp2$","swir1":r"_B11_20m\.jp2$"}
        found={}; scl_path=None; metadata=None
        for root,dirs,files in os.walk(folder):
            for filename in files:
                for role,pattern in band_patterns.items():
                    if re.search(pattern,filename,re.IGNORECASE) and role not in found: found[role]=os.path.join(root,filename)
                if re.search(r"_SCL_20m\.jp2$",filename,re.IGNORECASE) and scl_path is None: scl_path=os.path.join(root,filename)
                if filename.upper()=="MTD_MSIL2A.XML": metadata=os.path.join(root,filename)
        missing=ROLES-set(found)
        if missing:
            QMessageBox.warning(self.dock,"SAFE bands not found","Could not locate: "+", ".join(sorted(missing))+". Choose a complete Sentinel-2 L2A SAFE product."); return
        for role,path in found.items():
            layer=next((lyr for lyr in QgsProject.instance().mapLayers().values() if isinstance(lyr,QgsRasterLayer) and lyr.source().split("|",1)[0]==path),None)
            if layer is None:
                layer=QgsRasterLayer(path,os.path.basename(path));
                if layer.isValid(): QgsProject.instance().addMapLayer(layer)
        if metadata:
            try:
                root=ET.parse(metadata).getroot(); quant=10000.0; offsets={}
                for elem in root.iter():
                    tag=elem.tag.split("}")[-1]
                    if tag=="QUANTIFICATION_VALUE" and elem.text: quant=float(elem.text)
                    elif tag=="BOA_ADD_OFFSET" and elem.text is not None: offsets[int(elem.attrib.get("band_id","-1"))]=float(elem.text)
                role_band={"green":2,"red":3,"nir":7,"swir1":11}
                self.safe_calibration={r:{"scale":quant,"offset":offsets.get(role_band[r],0.0)} for r in ROLES}
            except Exception as exc:
                self.safe_calibration={}; QgsMessageLog.logMessage("Could not read SAFE scale/offset metadata: "+str(exc),"SpectraCalc",Qgis.Warning)
        else: self.safe_calibration={}
        product=os.path.basename(folder.rstrip(os.sep))
        match=re.search(r"_(\d{8})T\d{6}",product)
        self.scene_info={"product_id":product,"acquired_on":("%s-%s-%s"%(match.group(1)[:4],match.group(1)[4:6],match.group(1)[6:8]) if match else None)}
        if scl_path: self.scl_check.setChecked(True)
        self._refresh_roles()
        for role,path in found.items():
            combo=self.role_boxes.get(role)
            if combo:
                for i in range(combo.count()):
                    layer=combo.itemData(i)
                    if layer and layer.source().split("|",1)[0]==path: combo.setCurrentIndex(i); break
        if scl_path and self.scl_combo:
            for i in range(self.scl_combo.count()):
                layer=self.scl_combo.itemData(i)
                if layer and layer.source().split("|",1)[0]==scl_path: self.scl_combo.setCurrentIndex(i); break
        QMessageBox.information(self.dock,"SAFE product detected","Loaded role bands and applied product scale/offset metadata when available. Check the mappings and calibration values before calculating.")

    def _calculate(self):
        if not self.db_settings:
            QMessageBox.warning(self.dock, "Connect database first", "Open the Database tab and connect to PostgreSQL/PostGIS. Runs are recorded in that database."); return
        row = self.index_combo.currentData()
        if not row: QMessageBox.warning(self.dock, "No index", "Connect and load an index first."); return
        version_id, formula = row[6], row[8]
        try: roles = required_names(formula)
        except FormulaError as exc: QMessageBox.warning(self.dock, "Invalid formula", str(exc)); return
        unknown = roles - ROLES
        try:
            formula_parameters=self._parse_parameter_text(self.run_parameters.text())
            expected=set(self._get_parameters(version_id))
        except Exception as exc: QMessageBox.warning(self.dock,"Invalid parameters",str(exc)); return
        if unknown != expected:
            QMessageBox.warning(self.dock,"Formula variables do not match","Allowed spectral roles: green, red, nir, swir1. Define additional variables in Manage Indices → Parameters. Expected parameters: %s" % (", ".join(sorted(unknown)) or "none")); return
        if set(formula_parameters) != expected:
            QMessageBox.warning(self.dock,"Missing parameters","Enter values for: "+", ".join(sorted(expected))); return
        try:self._validate_parameter_bounds(version_id,formula_parameters)
        except FormulaError as exc: QMessageBox.warning(self.dock,"Parameter outside allowed range",str(exc)); return
        paths = {}
        band_indices={}
        calibration = {}
        spectral_roles=roles & ROLES
        for role in spectral_roles:
            combo = self.role_boxes.get(role); layer = combo.currentData() if combo else None
            if layer is None: QMessageBox.warning(self.dock, "Missing input", "Choose a raster for " + role); return
            paths[role] = layer.source().split("|", 1)[0]
            renderer=layer.renderer(); selected_band=renderer.band() if hasattr(renderer,"band") else 1
            band_indices[role]=getattr(self,"_rerun_band_indices",{}).get(role,selected_band or 1)
            try:
                scale_edit, offset_edit = self.calibration_boxes[role]
                scale, offset = float(scale_edit.text()), float(offset_edit.text())
                if scale == 0: raise ValueError("Scale factor must not be zero.")
                calibration[role] = {"scale": scale, "offset": offset}
            except ValueError as exc: QMessageBox.warning(self.dock, "Invalid calibration", str(exc)); return
        scl_path = None
        if self.scl_check.isChecked():
            layer = self.scl_combo.currentData() if self.scl_combo else None
            if layer is None: QMessageBox.warning(self.dock,"Missing SCL","Choose a Sentinel-2 SCL raster layer."); return
            scl_path = layer.source().split("|",1)[0]
        if not self.output.text(): self._choose_output()
        if not self.output.text(): return
        task = _CalcTask(formula, spectral_roles, paths, self.output.text(), version_id, self.db_settings,
                         calibration, self.resampling_combo.currentData(), scl_path, formula_parameters,
                         getattr(self,"scene_info",None), row[2], band_indices, self.sensor_combo.currentData())
        self.status.setText("Calculation queued. Mixed grids will be aligned to the finest grid; calibration and settings are recorded.")
        if not QgsApplication.taskManager().addTask(task): QMessageBox.critical(self.dock, "SpectraCalc", "QGIS did not accept the calculation task.")
        else: self._task = task

    @staticmethod
    def _style_raster(layer, abbreviation):
        if abbreviation in ("NDVI","SAVI"):
            stops=[(-1,"#8c2d04","Low"),(0,"#f7f7b9","Middle"),(1,"#006837","High")]
        elif abbreviation=="MNDWI":
            stops=[(-1,"#8c510a","Low"),(0,"#f6e8c3","Middle"),(1,"#01665e","High")]
        else:
            stops=[(-1,"#1b7837","Low"),(0,"#f7f7f7","Middle"),(1,"#762a83","High")]
        shader=QgsColorRampShader(); shader.setColorRampType(QgsColorRampShader.Interpolated)
        shader.setMinimumValue(-1); shader.setMaximumValue(1)
        shader.setColorRampItemList([QgsColorRampShader.ColorRampItem(value,QColor(color),label) for value,color,label in stops])
        raster_shader=QgsRasterShader(); raster_shader.setRasterShaderFunction(shader)
        layer.setRenderer(QgsSingleBandPseudoColorRenderer(layer.dataProvider(),1,raster_shader))

    def _calculate_multiple(self):
        if not self.db_settings: QMessageBox.warning(self.dock,"Database","Connect to PostGIS first."); return
        dialog=QDialog(self.dock); dialog.setWindowTitle("Choose indices to calculate"); layout=QVBoxLayout(dialog)
        listing=QListWidget(); listing.setSelectionMode(QAbstractItemView.NoSelection)
        for row in self.indices:
            item=QListWidgetItem("%s (%s)"%(row[1],row[2])); item.setData(32,row); item.setCheckState(0); listing.addItem(item)
        layout.addWidget(listing); buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel); buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec_()!=QDialog.Accepted:return
        choices=[listing.item(i).data(32) for i in range(listing.count()) if listing.item(i).checkState()]
        if not choices: return
        if not self.output.text(): self._choose_output()
        if not self.output.text(): return
        base=os.path.splitext(self.output.text())[0]; queued=[]
        layers=[lyr for lyr in QgsProject.instance().mapLayers().values() if isinstance(lyr,QgsRasterLayer) and lyr.isValid()]
        code_guess={"green":["B03","B3"],"red":["B04","B4"],"nir":["B08","B8","B5"],"swir1":["B11","B6"]}
        for row in choices:
            formula=row[8]; names=required_names(formula); roles=names&ROLES; params=self._get_parameters(row[6])
            try: params={k:float(v) for k,v in params.items()}
            except Exception as exc: QMessageBox.warning(self.dock,"Parameters",str(exc)); return
            paths={}; calibration={}; band_indices={}
            for role in roles:
                current=self.role_boxes.get(role); layer=current.currentData() if current else None
                if layer is None:
                    candidates=[lyr for lyr in layers if any(code.lower() in lyr.name().lower() for code in code_guess[role])]
                    choices_labels=[lyr.name() for lyr in (candidates or layers)]
                    if not choices_labels:
                        QMessageBox.warning(self.dock,"Missing layer","Load raster layers before running multiple indices."); return
                    label,ok=QInputDialog.getItem(self.dock,"Map "+role,"Choose raster for "+ROLE_LABELS[role],choices_labels,0,False)
                    if not ok:return
                    layer=next(lyr for lyr in (candidates or layers) if lyr.name()==label)
                paths[role]=layer.source().split("|",1)[0]
                renderer=layer.renderer(); band_indices[role]=renderer.band() if hasattr(renderer,"band") and renderer.band() else 1
                scale,offset=self._default_calibration(role); calibration[role]={"scale":scale,"offset":offset}
            scl_path=None
            if self.scl_check.isChecked() and self.scl_combo and self.scl_combo.currentData(): scl_path=self.scl_combo.currentData().source().split("|",1)[0]
            if names-ROLES != set(params):
                QMessageBox.warning(self.dock,"Formula parameters","Index %s has formula variables without defaults."%row[2]); return
            output=base+"_"+row[2]+".tif"
            task=_CalcTask(formula,roles,paths,output,row[6],self.db_settings,calibration,self.resampling_combo.currentData(),scl_path,params,getattr(self,"scene_info",None),row[2],band_indices,self.sensor_combo.currentData())
            if not QgsApplication.taskManager().addTask(task):
                QMessageBox.critical(self.dock,"SpectraCalc","QGIS rejected batch task for "+row[2]); return
            queued.append(row[2])
        self.status.setText("Queued: "+", ".join(queued))
        QMessageBox.information(self.dock,"SpectraCalc","Queued index calculations: "+", ".join(queued))

    def _choose_output(self):
        path, _ = QFileDialog.getSaveFileName(self.dock, "Output raster", "", "GeoTIFF (*.tif)")
        if path: self.output.setText(path if path.lower().endswith(".tif") else path + ".tif")

    def _select_index(self, row_idx):
        if row_idx < 0 or row_idx >= len(self.indices): return
        row = self.indices[row_idx]
        for widget, value in [(self.name_edit,row[1]),(self.abbr_edit,row[2]),(self.category_edit,row[3]),(self.description_edit,row[4]),(self.formula_edit,row[8]),(self.citation_edit,row[9] or "")]: widget.setText(str(value or ""))
        self._selected_index = row
        self.parameters_edit.setText(self._get_parameter_text(row[6]))
        readonly = not row[5]
        self.name_edit.setReadOnly(readonly); self.abbr_edit.setReadOnly(readonly)
        self.category_edit.setReadOnly(readonly); self.description_edit.setReadOnly(readonly); self.formula_edit.setReadOnly(readonly)
        self.parameters_edit.setReadOnly(readonly); self.citation_edit.setReadOnly(readonly)
        self._preview_formula()

    def _new_index(self):
        self._selected_index = None
        for widget in [self.name_edit,self.abbr_edit,self.category_edit,self.formula_edit,self.description_edit,self.parameters_edit,self.citation_edit]: widget.clear()
        self.category_edit.setText("other")
        for widget in [self.name_edit,self.abbr_edit,self.category_edit,self.description_edit,self.formula_edit,self.parameters_edit,self.citation_edit]: widget.setReadOnly(False)
        self._preview_formula()

    def _save_index(self):
        if not self.db_settings: QMessageBox.warning(self.dock,"Database","Connect to the database first."); return
        name, abbr, category, formula, description, citation = (x.text().strip() for x in [self.name_edit,self.abbr_edit,self.category_edit,self.formula_edit,self.description_edit,self.citation_edit])
        try:
            roles = required_names(formula)
            if not name or not abbr: raise FormulaError("Name and abbreviation are required.")
            specs=self._parse_parameter_specs(self.parameters_edit.text())
            defaults={key:value["default"] for key,value in specs.items()}
            spectral_roles=roles & ROLES; parameter_names=roles - ROLES
            if not spectral_roles: raise FormulaError("Formula must use at least one spectral role.")
            if parameter_names != set(defaults): raise FormulaError("Formula parameters and defaults must match. Define: %s" % (", ".join(sorted(parameter_names)) or "none"))
            sample={role: np.ones((2,2), dtype=np.float32) for role in spectral_roles}; sample.update(defaults)
            checked=evaluate(formula,sample)
            if not np.all(np.isfinite(checked)): raise FormulaError("Formula returned non-finite values on the validation sample.")
            conn = _db_connect(self.db_settings); cur = conn.cursor()
            selected = getattr(self, "_selected_index", None)
            if selected and selected[5]:
                cur.execute("SELECT COALESCE(MAX(version),0)+1 FROM spectracalc.index_versions WHERE index_id=%s",(selected[0],)); version=cur.fetchone()[0]
                cur.execute("UPDATE spectracalc.indices SET name=%s,category=%s,description=%s,citation=%s WHERE index_id=%s",(name,category,description,citation,selected[0]))
                cur.execute("INSERT INTO spectracalc.index_versions(index_id,version,formula) VALUES(%s,%s,%s) RETURNING version_id",(selected[0],version,formula)); version_id=cur.fetchone()[0]
            else:
                cur.execute("INSERT INTO spectracalc.indices(name,abbreviation,category,description,citation,is_custom,owner_name) VALUES(%s,%s,%s,%s,%s,true,%s) RETURNING index_id",(name,abbr,category,description,citation,getpass.getuser()))
                index_id=cur.fetchone()[0]; cur.execute("INSERT INTO spectracalc.index_versions(index_id,version,formula) VALUES(%s,1,%s) RETURNING version_id",(index_id,formula)); version_id=cur.fetchone()[0]
            for param_name,param_value in defaults.items():
                spec=specs[param_name]
                cur.execute("INSERT INTO spectracalc.index_parameters(version_id,name,default_value,minimum,maximum) VALUES(%s,%s,%s,%s,%s)",(version_id,param_name,param_value,spec["minimum"],spec["maximum"]))
            for spectral_role in spectral_roles:
                cur.execute("INSERT INTO spectracalc.index_roles(version_id,role) VALUES(%s,%s) ON CONFLICT DO NOTHING",(version_id,spectral_role))
            conn.commit(); conn.close(); self._load_indices(); QMessageBox.information(self.dock,"SpectraCalc","Index saved. Formula versions are retained for prior runs.")
        except Exception as exc:
            try: conn.rollback(); conn.close()
            except Exception: pass
            QMessageBox.critical(self.dock,"Could not save index",str(exc))

    def _delete_index(self):
        row=getattr(self,"_selected_index",None)
        if not self.db_settings or not row: QMessageBox.warning(self.dock,"SpectraCalc","Select a custom index and connect first."); return
        if not row[5]: QMessageBox.warning(self.dock,"Built-in index","Built-in indices are protected. Copy one by creating a new custom index."); return
        try:
            conn=_db_connect(self.db_settings); cur=conn.cursor(); cur.execute("DELETE FROM spectracalc.indices WHERE index_id=%s",(row[0],)); conn.commit(); conn.close(); self._load_indices()
        except Exception as exc: QMessageBox.critical(self.dock,"Could not delete index",str(exc))

    def _import_json(self):
        path,_=QFileDialog.getOpenFileName(self.dock,"Import index JSON","","JSON (*.json)")
        if not path:return
        try:
            data=json.load(open(path,encoding="utf-8")); self._new_index()
            for widget,key in [(self.name_edit,"name"),(self.abbr_edit,"abbreviation"),(self.category_edit,"category"),(self.formula_edit,"formula"),(self.description_edit,"description"),(self.citation_edit,"citation")]: widget.setText(data.get(key,""))
            param_text=[]
            for key,value in data.get("parameters",{}).items():
                if isinstance(value,dict):
                    default=value.get("default",0); minimum=value.get("minimum"); maximum=value.get("maximum")
                    bound=("[%s,%s]"%(minimum,maximum) if minimum is not None and maximum is not None else "")
                    param_text.append("%s=%s%s"%(key,default,bound))
                else:param_text.append("%s=%s"%(key,value))
            self.parameters_edit.setText("; ".join(param_text))
        except Exception as exc: QMessageBox.critical(self.dock,"Import failed",str(exc))

    def _export_json(self):
        row=getattr(self,"_selected_index",None)
        if not row: QMessageBox.warning(self.dock,"SpectraCalc","Select an index first."); return
        path,_=QFileDialog.getSaveFileName(self.dock,"Export index JSON",row[2]+".json","JSON (*.json)")
        if path:
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("SELECT name,default_value,minimum,maximum FROM spectracalc.index_parameters WHERE version_id=%s",(row[6],))
            params={name:{"default":value,"minimum":minimum,"maximum":maximum} for name,value,minimum,maximum in cur.fetchall()}; conn.close()
            with open(path,"w",encoding="utf-8") as f: json.dump({"name":row[1],"abbreviation":row[2],"category":row[3],"description":row[4],"formula":row[8],"citation":row[9],"parameters":params},f,indent=2)

    def _refresh_history(self):
        if not self.db_settings:return
        try:
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            sql = """SELECT r.run_id,COALESCE(i.abbreviation,'?')||' v'||COALESCE(v.version,0),r.status,r.started_at,r.output_path,COALESCE(r.error_message,'')
                FROM spectracalc.processing_runs r LEFT JOIN spectracalc.index_versions v ON r.version_id=v.version_id
                LEFT JOIN spectracalc.indices i ON v.index_id=i.index_id WHERE 1=1"""
            params=[]
            index_id=self.history_index.currentData()
            if index_id: sql += " AND i.index_id=%s"; params.append(index_id)
            status=self.history_status.currentText()
            if status!="All statuses": sql += " AND r.status=%s"; params.append(status)
            for widget,operator in [(self.history_from,">="),(self.history_to,"<=")]:
                value=widget.text().strip()
                if value:
                    sql += " AND r.started_at::date "+operator+" %s"; params.append(value)
            study=self.study_area_combo.currentData()
            if study:
                features=study.selectedFeatures() or list(study.getFeatures())[:1]
                if features:
                    geom=features[0].geometry(); srid=study.crs().postgisSrid()
                    if not srid: raise RuntimeError("The selected study area layer must have an EPSG authority code.")
                    sql += " AND ST_Intersects(r.output_extent,ST_Transform(ST_SetSRID(ST_GeomFromText(%s),%s),ST_SRID(r.output_extent)))"
                    params.extend([geom.asWkt(),srid])
            sql += " ORDER BY r.started_at DESC LIMIT 500"
            cur.execute(sql,params); rows=cur.fetchall(); conn.close(); self.history.setRowCount(len(rows))
            for ri,row in enumerate(rows):
                for ci,value in enumerate(row): self.history.setItem(ri,ci,QTableWidgetItem(str(value)))
        except Exception as exc: QgsMessageLog.logMessage("History refresh failed: "+str(exc),"SpectraCalc",Qgis.Warning)

    def _load_history_extents(self):
        if not self.db_settings:return
        try:
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("SELECT run_id,status,output_path,ST_AsText(ST_Transform(output_extent,4326)) FROM spectracalc.processing_runs WHERE output_extent IS NOT NULL AND ST_SRID(output_extent)>0 ORDER BY started_at DESC LIMIT 1000")
            rows=cur.fetchall(); conn.close()
            layer=QgsVectorLayer("Polygon?crs=EPSG:4326","SpectraCalc run extents","memory")
            provider=layer.dataProvider(); provider.addAttributes([QgsField("run_id",QVariant.Int),QgsField("status",QVariant.String),QgsField("output",QVariant.String)]); layer.updateFields()
            features=[]
            for run_id,status,path,wkt in rows:
                if not wkt:continue
                feature=QgsFeature(layer.fields()); feature.setGeometry(QgsGeometry.fromWkt(wkt)); feature.setAttributes([run_id,status,path]); features.append(feature)
            provider.addFeatures(features); layer.updateExtents(); QgsProject.instance().addMapLayer(layer)
        except Exception as exc: QMessageBox.critical(self.dock,"History map layer failed",str(exc))

    def _calculate_zonal_stats(self):
        selected=self.history.currentRow(); zone=self.zonal_layer_combo.currentData()
        if selected<0 or not zone: QMessageBox.warning(self.dock,"Zonal statistics","Select a history run and a polygon zone layer first."); return
        try:
            run_id=int(self.history.item(selected,0).text()); path=self.history.item(selected,4).text()
            if not os.path.isfile(path): raise RuntimeError("The output raster path is not available on this computer.")
            import processing
            result=processing.run("native:zonalstatisticsfb",{"INPUT":zone,"INPUT_RASTER":path,"RASTER_BAND":1,
                "COLUMN_PREFIX":"sc_","STATISTICS":[0,2,4,5,6],"OUTPUT":"TEMPORARY_OUTPUT"})
            output_layer=result.get("OUTPUT")
            if isinstance(output_layer,str): output_layer=QgsVectorLayer(output_layer,"SpectraCalc zonal stats","ogr")
            if not output_layer or not output_layer.isValid(): raise RuntimeError("QGIS did not return a valid zonal statistics layer.")
            QgsProject.instance().addMapLayer(output_layer)
            fields=[f.name() for f in output_layer.fields()]
            def value(feature,suffix):
                field=next((name for name in fields if name.lower()=="sc_"+suffix),None)
                return feature[field] if field else None
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            for feature in output_layer.getFeatures():
                cur.execute("""INSERT INTO spectracalc.zonal_stats(run_id,polygon_id,mean,minimum,maximum,standard_deviation,valid_pixel_count)
                    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(run_id,polygon_id) DO UPDATE SET mean=EXCLUDED.mean,minimum=EXCLUDED.minimum,
                    maximum=EXCLUDED.maximum,standard_deviation=EXCLUDED.standard_deviation,valid_pixel_count=EXCLUDED.valid_pixel_count""",
                    (run_id,zone.name()+":"+str(feature.id()),value(feature,"mean"),value(feature,"min"),value(feature,"max"),value(feature,"stdev"),value(feature,"count")))
            conn.commit(); conn.close()
            QMessageBox.information(self.dock,"Zonal statistics","Statistics are stored in spectracalc.zonal_stats and the result polygon layer was added to the project.")
        except Exception as exc: QMessageBox.critical(self.dock,"Zonal statistics failed",str(exc))

    def _rerun_history(self):
        selected=self.history.currentRow()
        if selected<0 or not self.db_settings:return
        try:
            run_id=int(self.history.item(selected,0).text()); conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("""SELECT r.version_id,v.version,i.index_id,i.name,i.abbreviation,i.category,i.description,i.is_custom,v.formula,r.parameters,r.output_path,s.product_id,s.acquired_on
                FROM spectracalc.processing_runs r JOIN spectracalc.index_versions v USING(version_id) JOIN spectracalc.indices i USING(index_id)
                LEFT JOIN spectracalc.scenes s USING(scene_id) WHERE r.run_id=%s""",(run_id,))
            row=cur.fetchone()
            cur.execute("SELECT role,file_path,band_index FROM spectracalc.processing_inputs WHERE run_id=%s",(run_id,)); inputs={role:(path,band) for role,path,band in cur.fetchall()}; conn.close()
            if not row: return
            # Keep the historic formula version available as a one-off Calculate choice.
            choice=(row[2],row[3],row[4],row[5],row[6],row[7],row[0],row[1],row[8])
            self.index_combo.addItem("Re-run %s v%s"%(row[4],row[1]),choice); self.index_combo.setCurrentIndex(self.index_combo.count()-1)
            params=row[9] or {}; calib=params.get("calibration",{})
            sensor_index=self.sensor_combo.findData(params.get("sensor"))
            if sensor_index>=0:self.sensor_combo.setCurrentIndex(sensor_index)
            self.scl_check.setChecked("scl" in inputs)
            self._rerun_band_indices={}
            for role,(path,band_index) in inputs.items():
                if role!="scl":self._rerun_band_indices[role]=band_index
                combo=self.role_boxes.get(role)
                if combo:
                    for idx in range(combo.count()):
                        layer=combo.itemData(idx)
                        if layer and layer.source().split("|",1)[0]==path: combo.setCurrentIndex(idx); break
            if "scl" in inputs and self.scl_combo:
                scl_path=inputs["scl"][0]
                for idx in range(self.scl_combo.count()):
                    layer=self.scl_combo.itemData(idx)
                    if layer and layer.source().split("|",1)[0]==scl_path: self.scl_combo.setCurrentIndex(idx); break
            params=row[9] or {}; calib=params.get("calibration",{})
            self.scene_info={"product_id":row[11],"acquired_on":row[12]} if row[11] else None
            self.run_parameters.setText("; ".join("%s=%s"%(k,v) for k,v in params.get("formula_parameters",{}).items()))
            for idx in range(self.resampling_combo.count()):
                if self.resampling_combo.itemData(idx)==params.get("resampling"): self.resampling_combo.setCurrentIndex(idx)
            for role,values in calib.items():
                if role in self.calibration_boxes:
                    self.calibration_boxes[role][0].setText(str(values.get("scale",1)))
                    self.calibration_boxes[role][1].setText(str(values.get("offset",0)))
            old=os.path.splitext(row[10])[0]; self.output.setText(old+"_rerun.tif")
            self.dock.widget().setCurrentIndex(0)
            QMessageBox.information(self.dock,"Re-run prepared","Historic formula and available inputs are loaded. Check role layers and output path, then click Calculate.")
        except Exception as exc: QMessageBox.critical(self.dock,"Could not prepare re-run",str(exc))

    def _open_history_output(self,row,column):
        item=self.history.item(row,4)
        if not item:return
        path=item.text()
        if os.path.isfile(path):
            layer=QgsRasterLayer(path,os.path.basename(path))
            if layer.isValid(): QgsProject.instance().addMapLayer(layer)
            else: QMessageBox.warning(self.dock,"History","Output exists but QGIS cannot open it.")
        else: QMessageBox.information(self.dock,"History","This output path is not available on this computer:\n"+path)
