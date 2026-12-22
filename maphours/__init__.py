def classFactory(iface):
    from .maphours_plugin import MapHoursPlugin

    return MapHoursPlugin(iface)
