def classFactory(iface):
    from .plugin import SpectraCalcPlugin
    return SpectraCalcPlugin(iface)
