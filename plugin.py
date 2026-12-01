"""SpectraCalc: QGIS spectral index calculator with PostGIS library and history."""
import os
import json
import socket
import getpass
import numpy as np
from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtWidgets import (QAction, QDockWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QFormLayout, QComboBox, QLineEdit, QPushButton, QLabel, QFileDialog, QMessageBox,
    QTabWidget, QTableWidget, QTableWidgetItem, QListWidget, QListWidgetItem, QAbstractItemView,
    QDialog, QDialogButtonBox, QScrollArea, QInputDialog, QDoubleSpinBox)
from qgis.PyQt.QtGui import QPainter, QPen, QColor
from qgis.PyQt.QtCore import Qt
from qgis.core import (QgsRasterLayer, QgsProject, QgsTask, QgsApplication,
    QgsMessageLog, Qgis)
from osgeo import gdal
from .formula import required_names, validate_names, evaluate, FormulaError

NODATA = -9999.0
ROLES = {"green", "red", "blue", "nir", "swir1", "swir2", "rededge"}
ROLE_LABELS = {
    "green": "Green reflectance — Sentinel-2 B03",
    "red": "Red reflectance — Sentinel-2 B04",
    "blue": "Blue reflectance — Sentinel-2 B02",
    "nir": "Near infrared — Sentinel-2 B08",
    "swir1": "Short-wave infrared 1 — Sentinel-2 B11",
    "swir2": "Short-wave infrared 2 — Sentinel-2 B12",
    "rededge": "Red edge 1 — Sentinel-2 B05 (NDRE default)",
}
ROLE_BANDS = {"blue":"B02", "green":"B03", "red":"B04", "rededge":"B05", "nir":"B08", "swir1":"B11", "swir2":"B12"}
WAVELENGTHS = {
    "lambda_blue": ("blue", 490.0), "lambda_green": ("green", 560.0),
    "lambda_red": ("red", 665.0), "lambda_rededge": ("rededge", 705.0),
    "lambda_nir": ("nir", 842.0), "lambda_swir1": ("swir1", 1610.0),
    "lambda_swir2": ("swir2", 2190.0),
}
WAVELENGTH_ROLES = {role: name for name, (role, _nm) in WAVELENGTHS.items()}
FORMULA_NAMES = ROLES | set(WAVELENGTHS)

def _band_number(ds, requested, role):
    number = requested.get(role, 1)
    if not isinstance(number, int) or number < 1 or number > ds.RasterCount:
        raise RuntimeError("Band %s is unavailable for %s (raster has %s bands)." % (number, ROLE_LABELS[role], ds.RasterCount))
    return number
def _db_connect(settings):
    try:
        import psycopg2
    except ImportError:
        raise RuntimeError("psycopg2 is not available in this QGIS Python environment. Install it for QGIS, restart QGIS, and try again.")
    return psycopg2.connect(host=settings["host"], port=settings["port"], dbname=settings["database"],
                            user=settings["user"], password=settings["password"], connect_timeout=5)


class _CalcTask(QgsTask):
    def __init__(self, formula, roles, paths, bands, values, output, version_id, run_config, callback):
        super().__init__("SpectraCalc calculation", QgsTask.CanCancel)
        self.formula, self.roles, self.paths, self.bands, self.values, self.output = formula, roles, paths, bands, values, output
        self.version_id, self.run_config, self.callback, self.error = version_id, run_config, callback, None
        self.stats = None

    def run(self):
        datasets, arrays = {}, {}
        try:
            for role, path in self.paths.items():
                ds = gdal.Open(path)
                if ds is None: raise RuntimeError("Could not open raster for " + role + ": " + path)
                datasets[role] = ds
                band = ds.GetRasterBand(_band_number(ds, self.bands, role))
                if band is None: raise RuntimeError("Raster has no readable first band for " + role + ": " + path)
                array = band.ReadAsArray()
                if array is None: raise RuntimeError("Could not read raster pixels for " + role + ": " + path)
                array = array.astype(np.float32)
                nd = band.GetNoDataValue()
                if nd is None:
                    arrays[role] = array
                elif np.isnan(nd):
                    arrays[role] = np.where(np.isnan(array), np.nan, array)
                else:
                    arrays[role] = np.where(array == nd, np.nan, array)
            first = next(iter(datasets.values()))
            for role, ds in datasets.items():
                if ds.RasterXSize != first.RasterXSize or ds.RasterYSize != first.RasterYSize or ds.GetGeoTransform() != first.GetGeoTransform() or ds.GetProjection() != first.GetProjection():
                    raise RuntimeError("Inputs must share the same grid for this version. Align the rasters, then retry.")
            result = evaluate(self.formula, dict(arrays, **self.values))
            driver = gdal.GetDriverByName("GTiff")
            if driver is None: raise RuntimeError("GDAL GeoTIFF driver is unavailable.")
            if not os.path.isdir(os.path.dirname(os.path.abspath(self.output))): raise RuntimeError("Output folder does not exist.")
            out = driver.Create(self.output, first.RasterXSize, first.RasterYSize, 1, gdal.GDT_Float32, options=["COMPRESS=LZW"])
            if out is None: raise RuntimeError("GDAL could not create the file. Check folder permissions or close an existing output file.")
            out.SetGeoTransform(first.GetGeoTransform()); out.SetProjection(first.GetProjection())
            band = out.GetRasterBand(1); band.SetNoDataValue(NODATA)
            band.WriteArray(np.where(np.isfinite(result), result, NODATA))
            band.SetDescription("SpectraCalc result")
            out.SetMetadata({"SPECTRACALC_FORMULA": self.formula, "SPECTRACALC_ROLES": ",".join(sorted(self.paths)),
                             "SPECTRACALC_WAVELENGTHS_NM": json.dumps(self.run_config.get("wavelength_values", {}), sort_keys=True)})
            out.FlushCache(); out = None
            valid = result[np.isfinite(result)]
            if valid.size:
                hist, edges = np.histogram(valid, bins=64)
                self.stats = {"valid_pixels": int(valid.size), "minimum": float(valid.min()), "maximum": float(valid.max()),
                    "mean": float(valid.mean()), "stddev": float(valid.std()), "histogram": hist.astype(int).tolist(),
                    "bin_edges": edges.astype(float).tolist()}
            else:
                self.stats = {"valid_pixels": 0, "minimum": None, "maximum": None, "mean": None, "stddev": None, "histogram": [], "bin_edges": []}
            return True
        except Exception as exc:
            self.error = str(exc)
            return False

    def finished(self, ok):
        if ok:
            layer = QgsRasterLayer(self.output, os.path.basename(self.output))
            if layer.isValid(): QgsProject.instance().addMapLayer(layer)
            self.callback(self, True)
        else:
            QgsMessageLog.logMessage(self.error or "Calculation failed", "SpectraCalc", Qgis.Critical)
            QMessageBox.critical(None, "SpectraCalc", self.error or "Calculation cancelled")


class _ResultsDialog(QDialog):
    def __init__(self, parent, task, can_save):
        super().__init__(parent); self.setWindowTitle("Calculation results"); self.task = task; self.setModal(True)
        layout=QVBoxLayout(self); layout.addWidget(QLabel("<b>Output</b><br>%s" % task.output))
        stats=task.stats or {}; lines=["Valid pixels: %s" % stats.get("valid_pixels",0)]
        for key,label in [("minimum","Minimum"),("maximum","Maximum"),("mean","Mean"),("stddev","Standard deviation")]:
            value=stats.get(key); lines.append("%s: %s" % (label, "—" if value is None else "%.6g" % value))
        summary=QLabel("<br>".join(lines)); summary.setTextFormat(Qt.RichText); layout.addWidget(summary)
        row=QHBoxLayout(); self.save=QPushButton("Save to database"); self.save.setEnabled(can_save)
        self.close_button=QPushButton("Close"); self.close_button.clicked.connect(self.accept)
        row.addWidget(self.save); row.addWidget(self.close_button); layout.addLayout(row)


class _HistogramWidget(QWidget):
    def __init__(self, series, edges, parent=None):
        super().__init__(parent); self.series=series; self.edges=edges; self.setMinimumHeight(260)
    def paintEvent(self, event):
        p=QPainter(self); p.setRenderHint(QPainter.Antialiasing); rect=self.rect().adjusted(48,16,-250,-36)
        p.setPen(QPen(QColor("#555"),1)); p.drawRect(rect)
        maximum=max((max(counts) if counts else 0 for _name,_color,counts in self.series),default=1) or 1
        colors=[QColor("#2574a9"),QColor("#d35400"),QColor("#27935b"),QColor("#8e44ad"),QColor("#c0392b"),QColor("#34495e")]
        for si,(name,color,counts) in enumerate(self.series):
            if len(counts)<2: continue
            p.setPen(QPen(QColor(color) if color else colors[si%len(colors)],2)); points=[]
            for i,value in enumerate(counts):
                center=(self.edges[i]+self.edges[i+1])/2 if len(self.edges)>i+1 else self.edges[-1]
                span=self.edges[-1]-self.edges[0]
                x=rect.left()+((center-self.edges[0])/span if span else 0.5)*rect.width(); y=rect.bottom()-value*rect.height()/maximum
                points.append((int(x),int(y)))
            for a,b in zip(points,points[1:]): p.drawLine(a[0],a[1],b[0],b[1])
            legend_x=rect.right()+16; legend_y=rect.top()+18+si*24
            p.drawLine(legend_x,legend_y,legend_x+20,legend_y); p.drawText(legend_x+28,legend_y+5,name)
        p.setPen(QPen(QColor("#555"),1))
        if len(self.edges)>1:
            for fraction in (0.0,0.25,0.5,0.75,1.0):
                x=rect.left()+fraction*rect.width(); edge_index=round(fraction*(len(self.edges)-1))
                p.drawLine(int(x),rect.bottom(),int(x),rect.bottom()+4)
                value="%.4g"%self.edges[edge_index]
                p.drawText(int(x-32),rect.bottom()+19,64,16,Qt.AlignHCenter|Qt.AlignTop,value)
        p.setPen(QColor("#222")); p.drawText(4,16,"Count"); p.drawText(rect.left(),self.height()-8,"Value (shared bins)")


class _ComparisonDialog(QDialog):
    def __init__(self,parent,title,rows,series,edges):
        super().__init__(parent); self.setWindowTitle(title); self.resize(900,520); layout=QVBoxLayout(self)
        self.chart=_HistogramWidget(series,edges); layout.addWidget(self.chart)
        self.table=QTableWidget(len(rows),6); self.table.setHorizontalHeaderLabels(["Run","Valid pixels","Minimum","Maximum","Mean","Std. dev."])
        for i,row in enumerate(rows):
            for j,value in enumerate(row): self.table.setItem(i,j,QTableWidgetItem(str(value)))
        layout.addWidget(self.table); close=QPushButton("Close"); close.clicked.connect(self.accept); layout.addWidget(close)


class _RunChoiceDialog(QDialog):
    def __init__(self,parent,runs):
        super().__init__(parent); self.setWindowTitle("Choose runs to compare"); self.resize(420,360)
        layout=QVBoxLayout(self); layout.addWidget(QLabel("Select two or more saved runs."))
        self.list=QListWidget(); layout.addWidget(self.list)
        for run in runs:
            item=QListWidgetItem("Run %s — %s — %s — %s"%(run["run_id"],run["started"],run["version"],run["output"]))
            item.setData(Qt.UserRole,run["run_id"]); item.setFlags(item.flags()|Qt.ItemIsUserCheckable); item.setCheckState(Qt.Unchecked); self.list.addItem(item)
        buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel); buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject); layout.addWidget(buttons)
    def selected_ids(self):
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count()) if self.list.item(i).checkState()==Qt.Checked]


class _ClearRunsDialog(QDialog):
    def __init__(self,parent,runs):
        super().__init__(parent); self.setWindowTitle("Clear history records"); self.resize(520,400)
        layout=QVBoxLayout(self); layout.addWidget(QLabel("Choose the saved run records to remove from the database."))
        self.list=QListWidget(); layout.addWidget(self.list)
        for run in runs:
            item=QListWidgetItem("Run %s — %s — %s — %s"%(run["run_id"],run["started"],run["version"],run["output"]))
            item.setData(Qt.UserRole,run["run_id"]); item.setFlags(item.flags()|Qt.ItemIsUserCheckable); item.setCheckState(Qt.Unchecked); self.list.addItem(item)
        row=QHBoxLayout(); select_all=QPushButton("Select all"); select_all.clicked.connect(self._select_all); row.addWidget(select_all)
        clear=QPushButton("Clear selected"); clear.clicked.connect(self.accept); row.addWidget(clear)
        cancel=QPushButton("Cancel"); cancel.clicked.connect(self.reject); row.addWidget(cancel); layout.addLayout(row)
    def _select_all(self):
        for i in range(self.list.count()): self.list.item(i).setCheckState(Qt.Checked)
    def selected_ids(self):
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count()) if self.list.item(i).checkState()==Qt.Checked]


class _IndexDialog(QDialog):
    """Modal editor for creating or revising a custom spectral index."""
    def __init__(self, parent, values=None):
        super().__init__(parent)
        self.setWindowTitle("Create new index" if not values else "Edit custom index")
        self.setModal(True); self.resize(520, 470)
        values=values or {}
        layout=QVBoxLayout(self); form=QFormLayout()
        self.name=QLineEdit(values.get("name","")); self.abbreviation=QLineEdit(values.get("abbreviation",""))
        self.category=QLineEdit(values.get("category","other")); self.description=QLineEdit(values.get("description",""))
        self.citation=QLineEdit(values.get("citation","")); self.formula=QLineEdit(values.get("formula",""))
        parameter_text=values.get("parameters", "{}")
        self.parameters=QLineEdit(json.dumps(parameter_text) if isinstance(parameter_text,dict) else parameter_text); self.parameters.setPlaceholderText('{"L":{"default":0.5,"minimum":0,"maximum":1}}')
        form.addRow("Name",self.name); form.addRow("Abbreviation",self.abbreviation)
        form.addRow("Category",self.category); form.addRow("Description",self.description)
        form.addRow("Citation",self.citation); form.addRow("Formula",self.formula); form.addRow("Parameters (JSON)",self.parameters); layout.addLayout(form)
        help_text=QLabel("Use raster roles: blue, green, red, rededge, nir, swir1, swir2. Wavelength constants are lambda_blue, lambda_green, lambda_red, lambda_rededge, lambda_nir, lambda_swir1 and lambda_swir2 (nanometres). Additional numeric parameters can be declared below.")
        help_text.setWordWrap(True); layout.addWidget(help_text)
        role_row=QHBoxLayout(); self.role=QComboBox()
        for token in sorted(ROLES): self.role.addItem(ROLE_LABELS[token],token)
        role_button=QPushButton("Insert role"); role_button.clicked.connect(lambda: self.formula.insert(self.role.currentData()))
        role_row.addWidget(self.role); role_row.addWidget(role_button); layout.addLayout(role_row)
        wavelength_row=QHBoxLayout(); self.wavelength=QComboBox()
        for token, (role, nm) in sorted(WAVELENGTHS.items()):
            self.wavelength.addItem("%s — %s nm default" % (token, int(nm)), token)
        wavelength_button=QPushButton("Insert wavelength"); wavelength_button.clicked.connect(lambda: self.formula.insert(self.wavelength.currentData()))
        wavelength_row.addWidget(self.wavelength); wavelength_row.addWidget(wavelength_button); layout.addLayout(wavelength_row)
        op_row=QHBoxLayout(); self.operator=QComboBox()
        for label,token in [("+ add"," + "),("− subtract"," - "),("× multiply"," * "),("÷ divide"," / "),("Power **"," ** "),("(","("),( ")",")"),("Number 0.5","0.5"),("Parameter L","L")]: self.operator.addItem(label,token)
        op_button=QPushButton("Insert operator"); op_button.clicked.connect(lambda: self.formula.insert(self.operator.currentData()))
        op_row.addWidget(self.operator); op_row.addWidget(op_button); layout.addLayout(op_row)
        self.roles_needed=QLabel("Roles needed: none yet"); self.roles_needed.setWordWrap(True); layout.addWidget(self.roles_needed)
        self.formula.textChanged.connect(self._update_roles)
        buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._validate_and_accept); buttons.rejected.connect(self.reject); layout.addWidget(buttons)
        self._update_roles()
        self.parameters.textChanged.connect(self._update_roles)

    def _update_roles(self, *args):
        try:
            roles=required_names(self.formula.text())
            try: parameters=set(json.loads(self.parameters.text() or "{}"))
            except ValueError: parameters=set()
            invalid=roles-FORMULA_NAMES-parameters
            if invalid: self.roles_needed.setText("Unsupported variable(s): "+", ".join(sorted(invalid)))
            elif roles:
                needed = "Roles needed: " + (" · ".join(ROLE_LABELS[r] for r in sorted(roles & ROLES)) or "none")
                wavelength_names = roles & set(WAVELENGTHS)
                if wavelength_names: needed += "; wavelengths (nm): " + ", ".join(sorted(wavelength_names))
                if roles & parameters: needed += "; parameters: " + ", ".join(sorted(roles & parameters))
                self.roles_needed.setText(needed)
            else: self.roles_needed.setText("Roles needed: none yet")
        except FormulaError:
            self.roles_needed.setText("Formula is incomplete; it will be checked when you save.")

    def _validate_and_accept(self):
        formula=self.formula.text().strip()
        try:
            if not self.name.text().strip() or not self.abbreviation.text().strip(): raise FormulaError("Name and abbreviation are required.")
            roles=required_names(formula)
            if not roles & ROLES: raise FormulaError("Formula must use at least one raster spectral role; wavelength values alone do not produce a spatial raster.")
            try: params=json.loads(self.parameters.text() or "{}")
            except ValueError: raise FormulaError('Parameters must be valid JSON, e.g. {"L":{"default":0.5,"minimum":0,"maximum":1}}.')
            if not isinstance(params,dict): raise FormulaError("Parameters must be a JSON object.")
            for key,spec in params.items():
                if not key.isidentifier() or key in FORMULA_NAMES or not isinstance(spec,dict) or set(spec)-{"default","minimum","maximum"} or "default" not in spec:
                    raise FormulaError("Each parameter needs an identifier and a default, with optional minimum and maximum.")
                for field in ("default","minimum","maximum"):
                    if field in spec and (isinstance(spec[field],bool) or not isinstance(spec[field],(int,float)) or not np.isfinite(spec[field])): raise FormulaError("Parameter %s values must be finite numbers."%key)
                if spec.get("minimum") is not None and spec.get("maximum") is not None and spec["minimum"]>spec["maximum"]: raise FormulaError("Parameter %s minimum cannot exceed its maximum."%key)
                if spec.get("minimum") is not None and spec.get("default")<spec["minimum"] or spec.get("maximum") is not None and spec.get("default")>spec["maximum"]: raise FormulaError("Parameter defaults must be inside their declared range.")
            validate_names(formula, FORMULA_NAMES, params)
            values={role:np.ones((2,2),dtype=np.float32) for role in roles if role in ROLES}
            values.update({name: nm for name, (_role, nm) in WAVELENGTHS.items() if name in roles})
            values.update({name:spec.get("default",0.5) for name,spec in params.items()})
            if not np.all(np.isfinite(evaluate(formula,values))): raise FormulaError("Formula returned non-finite values on a sample.")
        except FormulaError as exc:
            QMessageBox.warning(self,"Invalid index",str(exc)); return
        self.accept()


class SpectraCalcPlugin:
    def __init__(self, iface):
        self.iface, self.dock, self.action = iface, None, None
        self.db_settings = None
        self.indices = []
        self._pending_paths = {}
        self._pending_parameters = {}
        self._pending_wavelengths = {}
        self._pending_run = None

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

    def _add_scrollable_tab(self, tabs, content, title):
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(content); tabs.addTab(scroll, title)

    def _build_calculate_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w); form = QFormLayout()
        self.index_combo = QComboBox(); form.addRow("Index", self.index_combo); layout.addLayout(form)
        self.roles_box = QVBoxLayout(); layout.addLayout(self.roles_box)
        self.output = QLineEdit(); self.output.setPlaceholderText("Choose output GeoTIFF path")
        browse = QPushButton("Choose output…"); browse.clicked.connect(self._choose_output)
        layout.addWidget(self.output); layout.addWidget(browse)
        run = QPushButton("Calculate"); run.clicked.connect(self._calculate); layout.addWidget(run)
        self.status = QLabel("Connect to PostGIS to load indices and write spatial history."); self.status.setWordWrap(True); layout.addWidget(self.status)
        self.index_combo.currentIndexChanged.connect(self._refresh_roles)
        self._add_scrollable_tab(tabs, w, "Calculate")

    def _build_manage_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w); self.index_list = QListWidget(); layout.addWidget(self.index_list)
        self.index_list.currentRowChanged.connect(self._select_index)
        self.details = QLabel("Select an index to view its details."); self.details.setWordWrap(True); layout.addWidget(self.details)
        create = QPushButton("Create new index"); create.clicked.connect(self._new_index); layout.addWidget(create)
        row = QHBoxLayout()
        for label, callback in [("Edit custom", self._edit_index), ("Remove custom", self._delete_index), ("Import JSON", self._import_json), ("Export JSON", self._export_json)]:
            b = QPushButton(label); b.clicked.connect(callback); row.addWidget(b)
        layout.addLayout(row); self._add_scrollable_tab(tabs, w, "Manage Indices")

    def _build_history_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w)
        refresh = QPushButton("Refresh history"); refresh.clicked.connect(self._refresh_history); layout.addWidget(refresh)
        actions=QHBoxLayout()
        rerun=QPushButton("Re-run selected"); rerun.clicked.connect(self._rerun_selected); actions.addWidget(rerun)
        visualise=QPushButton("Visualize selected"); visualise.clicked.connect(self._visualize_selected); actions.addWidget(visualise)
        clear=QPushButton("Clear records"); clear.clicked.connect(self._clear_records); actions.addWidget(clear)
        layout.addLayout(actions)
        self.history = QTableWidget(0, 7); self.history.setHorizontalHeaderLabels(["Run", "Index version", "Status", "Date", "Output", "Saved statistics", "Error"])
        self.history.setSelectionBehavior(QAbstractItemView.SelectRows); self.history.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.history.setEditTriggers(QAbstractItemView.NoEditTriggers); self.history.cellDoubleClicked.connect(self._open_history_output)
        layout.addWidget(self.history); self._add_scrollable_tab(tabs, w, "History")

    def _build_connection_tab(self, tabs):
        w = QWidget(); layout = QVBoxLayout(w); form = QFormLayout(); q = QSettings();
        self.host_edit = QLineEdit(q.value("SpectraCalc/host", "localhost")); self.port_edit = QLineEdit(q.value("SpectraCalc/port", "5432"))
        self.database_edit = QLineEdit(q.value("SpectraCalc/database", "spectracalc")); self.user_edit = QLineEdit(q.value("SpectraCalc/user", ""))
        self.password_edit = QLineEdit(); self.password_edit.setEchoMode(QLineEdit.Password); self.password_edit.setPlaceholderText("Asked each QGIS session; never saved")
        form.addRow("Host", self.host_edit); form.addRow("Port", self.port_edit); form.addRow("Database", self.database_edit)
        form.addRow("User", self.user_edit); form.addRow("Password", self.password_edit); layout.addLayout(form)
        connect = QPushButton("Connect and load library"); connect.clicked.connect(self._connect_db); layout.addWidget(connect)
        layout.addWidget(QLabel("The password is used in memory for this QGIS session and is not saved in settings."))
        self._add_scrollable_tab(tabs, w, "Database")

    def _connect_db(self):
        settings = {"host": self.host_edit.text().strip(), "port": self.port_edit.text().strip(),
                    "database": self.database_edit.text().strip(), "user": self.user_edit.text().strip(), "password": self.password_edit.text()}
        if not settings["user"] or not settings["password"]:
            QMessageBox.warning(self.dock, "Database connection", "Enter your PostgreSQL username and password."); return
        try:
            conn = _db_connect(settings)
            try:
                cur = conn.cursor()
                cur.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='spectracalc' AND table_name='indices' AND column_name='is_active')")
                archive_supported = cur.fetchone()[0]
            finally: conn.close()
            if not archive_supported:
                QMessageBox.warning(self.dock, "Database upgrade required", "Run the updated SpectraCalc/001_init.sql against this database, then reconnect. The migration adds safe custom-index removal while preserving run history.")
                return
            self.db_settings = settings
            q = QSettings(); q.setValue("SpectraCalc/host", settings["host"]); q.setValue("SpectraCalc/port", settings["port"])
            q.setValue("SpectraCalc/database", settings["database"]); q.setValue("SpectraCalc/user", settings["user"])
            self._load_indices(); self._refresh_history()
            self.status.setText("Connected to PostGIS. Indexes and history are database-backed.")
            QMessageBox.information(self.dock, "SpectraCalc", "Connected. Built-in and custom indices are loaded.")
        except Exception as exc: QMessageBox.critical(self.dock, "Database connection failed", str(exc))

    def _load_indices(self):
        conn = _db_connect(self.db_settings)
        try:
            cur = conn.cursor(); cur.execute("""SELECT i.index_id,i.name,i.abbreviation,i.category,i.description,i.is_custom,
                v.version_id,v.version,v.formula,i.citation, COALESCE((SELECT jsonb_object_agg(name,jsonb_build_object('default',default_value,'minimum',minimum,'maximum',maximum)) FROM spectracalc.index_parameters WHERE version_id=v.version_id),'{}'::jsonb)
                FROM spectracalc.indices i JOIN LATERAL
                (SELECT iv.* FROM spectracalc.index_versions iv WHERE iv.index_id=i.index_id
                 ORDER BY iv.version DESC LIMIT 1) v ON true
                WHERE i.is_active
                ORDER BY i.category,i.name""")
            loaded = cur.fetchall()
            self.indices = []
            for row in loaded:
                parameters = row[10] or {}
                if isinstance(parameters, str): parameters = json.loads(parameters)
                # Keep parameterized SAVI usable if an installation has the new
                # formula version but has not yet received its index_parameters row.
                if row[2] == "SAVI" and "L" in required_names(row[8]) and "L" not in parameters:
                    parameters = dict(parameters, L={"default": 0.5, "minimum": 0.0, "maximum": 1.0})
                self.indices.append(tuple(row[:10]) + (parameters,))
        finally: conn.close()
        self.index_combo.clear(); self.index_list.clear()
        for row in self.indices:
            self.index_combo.addItem("%s (%s)" % (row[1], row[2]), row)
            self.index_list.addItem("%s (%s) — %s" % (row[1], row[2], "custom" if row[5] else "built-in"))
        self._refresh_roles()

    def _refresh_roles(self, *args):
        while self.roles_box.count():
            item = self.roles_box.takeAt(0); widget = item.widget()
            if widget: widget.deleteLater()
        row = self.index_combo.currentData()
        self.role_boxes = {}
        self.wavelength_boxes = {}
        if not row: return
        params=row[10] or {}
        try: names = required_names(row[8]); roles = names & ROLES
        except FormulaError as exc: self.status.setText(str(exc)); return
        wavelength_names = names & set(WAVELENGTHS)
        wavelength_text = "\nWavelength constants (nm): " + ", ".join(sorted(wavelength_names)) if wavelength_names else ""
        self.status.setText("Formula: %s\nRequired roles: %s%s%s"%(row[8],", ".join(sorted(roles)) or "none",wavelength_text,("\nParameters: "+", ".join("%s (default %s, range %s–%s)"%(n,s.get("default"),s.get("minimum"),s.get("maximum")) for n,s in params.items()) if params else "")))
        for role in sorted(roles):
            holder=QWidget(); row_layout=QHBoxLayout(holder); row_layout.setContentsMargins(0,0,0,0)
            combo = QComboBox(); combo.addItem("Select raster layer…", None); bands=QComboBox()
            for layer in QgsProject.instance().mapLayers().values():
                if isinstance(layer, QgsRasterLayer) and layer.isValid(): combo.addItem(layer.name(), layer.source().split("|",1)[0])
            def fill_bands(index, band_combo=bands, layer_combo=combo, target=ROLE_BANDS[role]):
                band_combo.clear(); source=layer_combo.currentData()
                if not source: band_combo.addItem("Choose layer first", 0); return
                ds=gdal.Open(source); preferred=None
                if ds is None: band_combo.addItem("Raster unavailable",0); return
                for n in range(1,ds.RasterCount+1):
                    rb=ds.GetRasterBand(n); desc=rb.GetDescription() or ""; meta=rb.GetMetadata() or {}
                    if not desc: desc=meta.get("BAND_NAME") or meta.get("BANDNAME") or meta.get("DESCRIPTION") or "no description"
                    text=(desc+" "+" ".join(str(v) for v in meta.values())).upper().replace("_","-")
                    band_combo.addItem("Band %s — %s"%(n,desc),n)
                    if target in text or (target[1:] in text and "B"+target[1:] in text): preferred=n
                if preferred: band_combo.setCurrentIndex(preferred-1)
            combo.currentIndexChanged.connect(fill_bands); fill_bands(0)
            pending=self._pending_paths.get(role)
            if pending:
                source=pending.get("path") if isinstance(pending,dict) else pending
                match=combo.findData(source)
                if match<0: combo.addItem(os.path.basename(source)+" (saved path)",source); match=combo.count()-1
                combo.setCurrentIndex(match); fill_bands(0)
                if isinstance(pending,dict): bands.setCurrentIndex(max(0,min(bands.count()-1,pending.get("band",1)-1)))
            row_layout.addWidget(combo); row_layout.addWidget(bands)
            self.roles_box.addWidget(QLabel(ROLE_LABELS[role])); self.roles_box.addWidget(holder); self.role_boxes[role] = (combo,bands)
        if wavelength_names:
            self.roles_box.addWidget(QLabel("Wavelength values (editable nanometres)"))
            for name in sorted(wavelength_names):
                role, default_nm = WAVELENGTHS[name]
                box = QDoubleSpinBox(); box.setRange(1.0, 100000.0); box.setDecimals(2)
                box.setSingleStep(1.0); box.setSuffix(" nm")
                box.setValue(float(self._pending_wavelengths.get(name, default_nm)))
                self.roles_box.addWidget(QLabel("%s (%s band center)" % (name, ROLE_BANDS[role])))
                self.roles_box.addWidget(box); self.wavelength_boxes[name] = box

    def _calculate(self):
        row = self.index_combo.currentData()
        if not row: QMessageBox.warning(self.dock, "No index", "Connect to the database to load the index library first."); return
        version_id, formula = row[6], row[8]
        try: roles = required_names(formula)
        except FormulaError as exc: QMessageBox.warning(self.dock, "Invalid formula", str(exc)); return
        params=row[10] or {}
        try: validate_names(formula, FORMULA_NAMES, params.keys())
        except FormulaError as exc: QMessageBox.warning(self.dock,"Unsupported formula names",str(exc)); return
        names = required_names(formula)
        spectral_roles = names & ROLES
        if not spectral_roles:
            QMessageBox.warning(self.dock, "Missing raster roles", "This formula needs at least one raster spectral role to produce a mapped output.")
            return
        paths = {}; bands = {}; values={}; wavelength_values={}
        for name,spec in params.items():
            default=spec.get("default",0.5) if isinstance(spec,dict) else spec
            default=self._pending_parameters.get(name,default)
            minimum=spec.get("minimum") if isinstance(spec,dict) else None; maximum=spec.get("maximum") if isinstance(spec,dict) else None
            if minimum is not None and maximum is not None and float(minimum)>float(maximum):
                QMessageBox.warning(self.dock,"Invalid parameter definition","The minimum for %s exceeds its maximum."%name); return
            raw,ok=QInputDialog.getDouble(self.dock,"Formula parameter %s"%name,"Enter %s (suggested %s):"%(name,default),float(default),float(minimum if minimum is not None else -1e9),float(maximum if maximum is not None else 1e9),6)
            if not ok:return
            if (minimum is not None and raw<float(minimum)) or (maximum is not None and raw>float(maximum)):
                QMessageBox.warning(self.dock,"Invalid parameter","%s must be between %s and %s."%(name,minimum,maximum)); return
            values[name]=raw
        values.update({name: WAVELENGTHS[name][1] for name in names & set(WAVELENGTHS)})
        for role in spectral_roles:
            combo,band_combo = self.role_boxes.get(role,(None,None)); path=combo.currentData() if combo else None
            if not path: QMessageBox.warning(self.dock, "Missing input", "Choose a raster for " + ROLE_LABELS[role]); return
            if not band_combo or not band_combo.currentData(): QMessageBox.warning(self.dock, "Missing band", "Choose a band for " + ROLE_LABELS[role]); return
            paths[role] = path; bands[role]=int(band_combo.currentData())
        for name in names & set(WAVELENGTHS):
            box = self.wavelength_boxes.get(name)
            if box:
                values[name] = box.value(); wavelength_values[name] = box.value()
        if not self.output.text(): self._choose_output()
        if not self.output.text(): return
        output_path = self.output.text().strip()
        output_identity = os.path.normcase(os.path.abspath(output_path))
        if any(output_identity == os.path.normcase(os.path.abspath(path)) for path in paths.values()):
            QMessageBox.warning(self.dock, "Invalid output path", "Choose an output file different from every input raster.")
            return
        if os.path.exists(output_path):
            answer = QMessageBox.question(self.dock, "Replace output raster?",
                "This file already exists and would be replaced:\n%s\n\nContinue?" % output_path,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes: return
        run_config={"index_id":row[0],"index_name":row[1],"abbreviation":row[2],"version_id":version_id,"version":row[7],"formula":formula,"roles":sorted(spectral_roles),"inputs":paths,"bands":bands,"parameter_values":{name: values[name] for name in params},"wavelength_values":wavelength_values,"output":output_path}
        task = _CalcTask(formula, spectral_roles, paths, bands, values, output_path, version_id, run_config, self._calculation_finished)
        self.status.setText("Calculation queued. You can choose whether to save the run to PostGIS after it finishes.")
        if not QgsApplication.taskManager().addTask(task): QMessageBox.critical(self.dock, "SpectraCalc", "QGIS did not accept the calculation task.")
        else: self._task = task

    def _choose_output(self):
        path, _ = QFileDialog.getSaveFileName(self.dock, "Output raster", "", "GeoTIFF (*.tif)")
        if path: self.output.setText(path if path.lower().endswith(".tif") else path + ".tif")

    def _calculation_finished(self, task, ok):
        if not ok: return
        self.status.setText("Calculation complete. Review the statistics and choose whether to save this run.")
        dialog=_ResultsDialog(self.dock,task,bool(self.db_settings)); dialog.save.clicked.connect(lambda checked=False: self._save_run(task,dialog))
        dialog.exec_()

    def _save_run(self, task, dialog):
        if not self.db_settings:
            QMessageBox.warning(self.dock,"Database","Connect to PostGIS before saving this run."); return
        conn=None
        try:
            ds=gdal.Open(task.output)
            if ds is None: raise RuntimeError("The output raster can no longer be opened.")
            gt=ds.GetGeoTransform(); x0,y0=gt[0],gt[3]
            x1=x0+ds.RasterXSize*gt[1]+ds.RasterYSize*gt[2]; y1=y0+ds.RasterXSize*gt[4]+ds.RasterYSize*gt[5]
            extent="POLYGON((%s %s,%s %s,%s %s,%s %s,%s %s))"%(x0,y0,x1,y0,x1,y1,x0,y1,x0,y0)
            saved={"run_config":task.run_config,"statistics":task.stats}
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("""INSERT INTO spectracalc.processing_runs
              (version_id,parameters,output_path,output_extent,status,username,hostname,plugin_version,qgis_version)
              VALUES (%s,%s::jsonb,%s,ST_GeomFromText(%s),'success',%s,%s,'0.3.0',%s) RETURNING run_id""",
              (task.version_id,json.dumps(saved,allow_nan=False),task.output,extent,getpass.getuser(),socket.gethostname(),Qgis.QGIS_VERSION))
            run_id=cur.fetchone()[0]
            for role,path in task.paths.items():
                source=gdal.Open(path)
                if source is None: raise RuntimeError("Input is no longer available: %s (%s)"%(ROLE_LABELS[role],path))
                gt=source.GetGeoTransform()
                cur.execute("""INSERT INTO spectracalc.processing_inputs(run_id,role,file_path,band_index,crs,pixel_size_x,pixel_size_y)
                  VALUES (%s,%s,%s,%s,%s,%s,%s)""",(run_id,role,path,task.bands[role],source.GetProjection(),abs(gt[1]),abs(gt[5])))
            conn.commit(); conn.close(); self._refresh_history()
            dialog.save.setText("Saved to database"); dialog.save.setEnabled(False)
            self.status.setText("Run %s saved with input paths and statistics."%run_id)
            dialog.accept()
        except Exception as exc:
            try:
                if conn: conn.rollback(); conn.close()
            except Exception: pass
            QMessageBox.critical(self.dock,"Could not save run",str(exc))

    def _select_index(self, row_idx):
        if row_idx < 0 or row_idx >= len(self.indices): return
        row = self.indices[row_idx]
        self._selected_index = row
        try: names=required_names(row[8])
        except FormulaError as exc: self.details.setText("Invalid formula: %s"%exc); return
        required=sorted(names & ROLES); params=row[10] or {}; wavelength_names=sorted(names & set(WAVELENGTHS))
        bands="; ".join("%s: %s"%(role,ROLE_BANDS[role]) for role in required)
        parameter_note="<br>Parameters: %s"%", ".join("%s default %s, range %s–%s"%(n,s.get("default"),s.get("minimum"),s.get("maximum")) for n,s in params.items()) if params else ""
        wavelength_note="<br>Wavelength variables (nm): %s"%", ".join("%s=%s"%(name,WAVELENGTHS[name][1]) for name in wavelength_names) if wavelength_names else ""
        self.details.setText("<b>%s (%s)</b><br>Category: %s<br>Formula: <code>%s</code><br>Required roles and default bands: %s%s%s<br>%s" %
            (row[1], row[2], row[3] or "other", row[8], bands, wavelength_note, parameter_note, row[4] or ""))

    def _new_index(self):
        self._open_index_dialog()

    def _edit_index(self):
        row = getattr(self, "_selected_index", None)
        if not row: QMessageBox.warning(self.dock, "SpectraCalc", "Select an index first."); return
        if not row[5]: QMessageBox.warning(self.dock, "Built-in index", "Built-in indices are protected. Create a custom index instead."); return
        self._open_index_dialog(row)

    def _open_index_dialog(self, row=None, initial=None):
        if not self.db_settings:
            QMessageBox.warning(self.dock, "Database", "Connect to the database first."); return
        values = initial or ({"name":row[1], "abbreviation":row[2], "category":row[3], "description":row[4], "formula":row[8], "citation":row[9], "parameters":json.dumps(row[10] or {})} if row else None)
        dialog = _IndexDialog(self.dock, values)
        if dialog.exec_() != QDialog.Accepted: return
        self._save_index(dialog, row)

    def _save_index(self, dialog, selected=None):
        name, abbr, category, description, citation, formula = (x.text().strip() for x in [dialog.name, dialog.abbreviation, dialog.category, dialog.description, dialog.citation, dialog.formula])
        params=json.loads(dialog.parameters.text() or "{}")
        conn = None
        try:
            if not category: category = "other"
            conn = _db_connect(self.db_settings); cur = conn.cursor()
            if selected:
                cur.execute("SELECT COALESCE(MAX(version),0)+1 FROM spectracalc.index_versions WHERE index_id=%s",(selected[0],)); version=cur.fetchone()[0]
                cur.execute("UPDATE spectracalc.indices SET name=%s,abbreviation=%s,category=%s,description=%s,citation=%s WHERE index_id=%s",(name,abbr,category,description,citation,selected[0]))
                cur.execute("INSERT INTO spectracalc.index_versions(index_id,version,formula) VALUES(%s,%s,%s) RETURNING version_id",(selected[0],version,formula)); version_id=cur.fetchone()[0]
            else:
                cur.execute("INSERT INTO spectracalc.indices(name,abbreviation,category,description,citation,is_custom,owner_name) VALUES(%s,%s,%s,%s,%s,true,%s) RETURNING index_id",(name,abbr,category,description,citation,getpass.getuser()))
                index_id=cur.fetchone()[0]; cur.execute("INSERT INTO spectracalc.index_versions(index_id,version,formula) VALUES(%s,1,%s) RETURNING version_id",(index_id,formula)); version_id=cur.fetchone()[0]
            for key,spec in params.items():
                cur.execute("INSERT INTO spectracalc.index_parameters(version_id,name,default_value,minimum,maximum) VALUES(%s,%s,%s,%s,%s)",(version_id,key,spec["default"],spec.get("minimum"),spec.get("maximum")))
            conn.commit(); conn.close(); self._load_indices(); QMessageBox.information(self.dock,"SpectraCalc","Index saved. Formula versions are retained for prior runs.")
        except Exception as exc:
            try: conn.rollback(); conn.close()
            except Exception: pass
            QMessageBox.critical(self.dock,"Could not save index",str(exc))

    def _delete_index(self):
        row=getattr(self,"_selected_index",None)
        if not self.db_settings or not row: QMessageBox.warning(self.dock,"SpectraCalc","Select a custom index and connect first."); return
        if not row[5]: QMessageBox.warning(self.dock,"Built-in index","Built-in indices are protected. Copy one by creating a new custom index."); return
        answer = QMessageBox.question(self.dock, "Remove custom index",
            "Remove %s (%s) from the active index library? Saved formula versions and run history will be retained." % (row[1], row[2]),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes: return
        conn = None
        try:
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("UPDATE spectracalc.indices SET is_active=false WHERE index_id=%s AND is_custom=true AND is_active=true",(row[0],))
            if cur.rowcount != 1: raise RuntimeError("The custom index was already removed or is not eligible for removal.")
            conn.commit(); conn.close(); conn=None
            self._selected_index = None
            self._load_indices()
            QMessageBox.information(self.dock, "Index removed", "The custom index is no longer in the active library. Its saved formulas and run history remain available.")
        except Exception as exc:
            try:
                if conn: conn.rollback(); conn.close()
            except Exception: pass
            QMessageBox.critical(self.dock,"Could not remove index",str(exc))

    def _import_json(self):
        path,_=QFileDialog.getOpenFileName(self.dock,"Import index JSON","","JSON (*.json)")
        if not path:return
        try:
            with open(path,encoding="utf-8") as source: data=json.load(source)
            self._open_index_dialog(initial=data)
        except Exception as exc: QMessageBox.critical(self.dock,"Import failed",str(exc))

    def _export_json(self):
        row=getattr(self,"_selected_index",None)
        if not row: QMessageBox.warning(self.dock,"SpectraCalc","Select an index first."); return
        path,_=QFileDialog.getSaveFileName(self.dock,"Export index JSON",row[2]+".json","JSON (*.json)")
        if path:
            with open(path,"w",encoding="utf-8") as f: json.dump({"name":row[1],"abbreviation":row[2],"category":row[3],"description":row[4],"formula":row[8],"parameters":row[10] or {}},f,indent=2)

    def _refresh_history(self):
        if not self.db_settings:return
        try:
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("""SELECT r.run_id,COALESCE(i.abbreviation,'?')||' v'||COALESCE(v.version,0),r.status,r.started_at,r.output_path,r.parameters,COALESCE(r.error_message,'')
                FROM spectracalc.processing_runs r LEFT JOIN spectracalc.index_versions v ON r.version_id=v.version_id
                LEFT JOIN spectracalc.indices i ON v.index_id=i.index_id ORDER BY r.started_at DESC LIMIT 500""")
            rows=cur.fetchall(); conn.close(); self.history.setRowCount(len(rows))
            self._history_runs={}
            for ri,row in enumerate(rows):
                run_id,version,status,started,output,parameters,error=row
                if isinstance(parameters,str): parameters=json.loads(parameters or "{}")
                stats=(parameters or {}).get("statistics",{})
                values=[run_id,version,status,started,output,("mean %.5g · %s pixels"%(stats["mean"],stats.get("valid_pixels","?")) if stats.get("mean") is not None else "—"),error]
                for ci,value in enumerate(values):
                    item=QTableWidgetItem(str(value)); self.history.setItem(ri,ci,item)
                self.history.item(ri,0).setData(Qt.UserRole,int(run_id))
                self._history_runs[int(run_id)]={"run_id":run_id,"version":version,"status":status,"started":started,"output":output,"parameters":parameters}
        except Exception as exc: QgsMessageLog.logMessage("History refresh failed: "+str(exc),"SpectraCalc",Qgis.Warning)

    def _open_history_output(self,row,column):
        item=self.history.item(row,4)
        if not item:return
        path=item.text()
        if os.path.isfile(path):
            layer=QgsRasterLayer(path,os.path.basename(path))
            if layer.isValid(): QgsProject.instance().addMapLayer(layer)
            else: QMessageBox.warning(self.dock,"History","Output exists but QGIS cannot open it.")
        else: QMessageBox.information(self.dock,"History","This output path is not available on this computer:\n"+path)

    def _selected_run_ids(self):
        return sorted({int(self.history.item(index.row(),0).data(Qt.UserRole)) for index in self.history.selectionModel().selectedRows() if self.history.item(index.row(),0)})

    def _clear_records(self):
        runs=list(self._history_runs.values())
        if not runs:
            QMessageBox.information(self.dock,"Clear records","There are no saved history records to clear."); return
        chooser=_ClearRunsDialog(self.dock,runs)
        if chooser.exec_()!=QDialog.Accepted:return
        ids=chooser.selected_ids()
        if not ids:
            QMessageBox.information(self.dock,"Clear records","Select one or more records to clear."); return
        answer=QMessageBox.question(self.dock,"Delete saved run records",
            "Permanently delete %s selected run record(s) from the database? Their linked input records will also be deleted."%len(ids),
            QMessageBox.Yes|QMessageBox.No,QMessageBox.No)
        if answer!=QMessageBox.Yes:return
        conn=None
        try:
            conn=_db_connect(self.db_settings); cur=conn.cursor()
            cur.execute("DELETE FROM spectracalc.processing_runs WHERE run_id = ANY(%s)",(ids,))
            deleted=cur.rowcount; conn.commit(); conn.close()
            self._refresh_history()
            QMessageBox.information(self.dock,"History cleared","Deleted %s saved run record(s). Output raster files were left on disk."%deleted)
        except Exception as exc:
            try:
                if conn: conn.rollback(); conn.close()
            except Exception: pass
            QMessageBox.critical(self.dock,"Could not clear history",str(exc))

    def _rerun_selected(self):
        ids=self._selected_run_ids()
        if len(ids)!=1: QMessageBox.information(self.dock,"Re-run","Select exactly one saved run."); return
        run=self._history_runs.get(ids[0]); config=(run or {}).get("parameters",{}).get("run_config")
        if not config:
            QMessageBox.warning(self.dock,"Cannot re-run","This older run has no saved input configuration. New saved runs include it."); return
        conn=_db_connect(self.db_settings); cur=conn.cursor()
        try:
            cur.execute("""SELECT i.index_id,i.name,i.abbreviation,i.category,i.description,i.is_custom,v.version_id,v.version,v.formula,i.citation,COALESCE((SELECT jsonb_object_agg(name,jsonb_build_object('default',default_value,'minimum',minimum,'maximum',maximum)) FROM spectracalc.index_parameters WHERE version_id=v.version_id),'{}'::jsonb)
                FROM spectracalc.index_versions v JOIN spectracalc.indices i ON i.index_id=v.index_id WHERE v.version_id=%s""",(config["version_id"],))
            index_row=cur.fetchone()
            cur.execute("SELECT role,file_path,band_index FROM spectracalc.processing_inputs WHERE run_id=%s",(ids[0],)); paths={role:{"path":path,"band":band} for role,path,band in cur.fetchall()}
        finally: conn.close()
        if not index_row: QMessageBox.warning(self.dock,"Cannot re-run","The saved formula version is no longer available."); return
        index_parameters = index_row[10] or {}
        if isinstance(index_parameters, str): index_parameters = json.loads(index_parameters)
        if index_row[2] == "SAVI" and "L" in required_names(index_row[8]) and "L" not in index_parameters:
            index_parameters = dict(index_parameters, L={"default": 0.5, "minimum": 0.0, "maximum": 1.0})
            index_row = tuple(index_row[:10]) + (index_parameters,)
        self._pending_paths=paths; self._pending_parameters=config.get("parameter_values",{}); self._pending_wavelengths=config.get("wavelength_values",{}); self.output.setText(config.get("output",run["output"]))
        self.index_combo.addItem("%s (%s) — saved version %s"%(index_row[1],index_row[2],index_row[7]),index_row)
        self.index_combo.setCurrentIndex(self.index_combo.count()-1)
        self.status.setText("Saved inputs restored. Check them, then calculate or change any selection and the output name.")
        self.dock.widget().setCurrentIndex(0)

    def _visualize_selected(self):
        runs_available=[run for run in self._history_runs.values() if run["status"]=="success" and run["parameters"].get("run_config")]
        chooser=_RunChoiceDialog(self.dock,runs_available)
        if chooser.exec_()!=QDialog.Accepted: return
        ids=chooser.selected_ids()
        if len(ids)<2: QMessageBox.information(self.dock,"Visualize","Select at least two saved runs to compare."); return
        runs=[self._history_runs[x] for x in ids]
        configs=[run["parameters"].get("run_config",{}) for run in runs]
        index_ids={config.get("index_id") for config in configs}
        versions={config.get("version_id") for config in configs}
        if len(index_ids)!=1 or len(versions)!=1:
            QMessageBox.warning(self.dock,"Incompatible runs","Select runs for the same index and formula version so the histograms are comparable."); return
        try:
            arrays=[]; grids=[]
            for run in runs:
                ds=gdal.Open(run["output"])
                if ds is None: raise RuntimeError("Output is unavailable: "+run["output"])
                band=ds.GetRasterBand(1); array=band.ReadAsArray().astype(np.float64); nd=band.GetNoDataValue()
                valid=array[np.isfinite(array) & ((array!=nd) if nd is not None else True)]
                if not valid.size: raise RuntimeError("A selected output contains no valid pixels.")
                arrays.append(valid); grids.append((ds.RasterXSize,ds.RasterYSize,ds.GetGeoTransform(),ds.GetProjection()))
            if any(grid!=grids[0] for grid in grids[1:]):
                raise RuntimeError("Selected outputs use different grids. Align the inputs and recalculate before comparing histograms.")
            low=min(float(array.min()) for array in arrays); high=max(float(array.max()) for array in arrays)
            if low==high: high=low+1.0
            edges=np.linspace(low,high,65); summary=[]; series=[]
            for run,array in zip(runs,arrays):
                counts,_=np.histogram(array,bins=edges); label="Run %s · %s"%(run["run_id"],run["started"])
                summary.append([label,len(array),"%.6g"%array.min(),"%.6g"%array.max(),"%.6g"%array.mean(),"%.6g"%array.std()])
                series.append((label,None,counts.tolist()))
            name=configs[0].get("abbreviation","Index")
            _ComparisonDialog(self.dock,"Compare %s runs"%name,summary,series,edges).exec_()
        except Exception as exc: QMessageBox.warning(self.dock,"Could not compare runs",str(exc))
