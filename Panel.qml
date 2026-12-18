import QtQuick
import Quickshell
import qs.Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "io.github.braindead2408.stash"

  readonly property var service: bar && bar.shell && typeof bar.shell.serviceFor === "function"
    ? bar.shell.serviceFor(moduleName) : null

  function localPath(url) {
    var value = String(url || "")
    if (value.indexOf("file://") === 0) value = value.substring(7)
    try {
      return decodeURIComponent(value)
    } catch (e) {
      return value
    }
  }
  readonly property string pluginDir: localPath(Qt.resolvedUrl(".")).replace(/\/$/, "")

  function openApp() {
    if (service && typeof service.open === "function") {
      service.open()
      return
    }
    Quickshell.execDetached([pluginDir + "/stash", "open"])
  }

  function startSwipe() {
    if (service && typeof service.swipe === "function") {
      service.swipe()
      return
    }
    Quickshell.execDetached([pluginDir + "/stash", "swipe"])
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "\uf187"
    tooltipText: "Stash (Click: Open Vault | Right-click: Swipe Screenshot)"
    onPressed: function(buttonCode) {
      if (buttonCode === Qt.RightButton) root.startSwipe()
      else root.openApp()
    }
  }
}
