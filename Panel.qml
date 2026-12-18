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
    chompAnim.restart()
    if (service && typeof service.open === "function") {
      service.open()
      return
    }
    Quickshell.execDetached([pluginDir + "/stash", "open"])
  }

  function startSwipe() {
    chompAnim.restart()
    if (service && typeof service.swipe === "function") {
      service.swipe()
      return
    }
    Quickshell.execDetached([pluginDir + "/stash", "swipe"])
  }

  implicitWidth: 28
  implicitHeight: 26

  Rectangle {
    id: bg
    anchors.centerIn: parent
    width: 24
    height: 22
    radius: 6
    color: mouseArea.containsMouse ? Qt.rgba(0.55, 0.36, 0.96, 0.24) : "transparent"
    Behavior on color { ColorAnimation { duration: 120 } }

    Image {
      id: iconImg
      anchors.centerIn: parent
      width: 19
      height: 19
      source: Qt.resolvedUrl("stash.svg")
      sourceSize: Qt.size(48, 48)
      smooth: true
      scale: mouseArea.containsMouse ? 1.12 : 1.0
      Behavior on scale { NumberAnimation { duration: 140; easing.type: Easing.OutBack } }

      SequentialAnimation {
        id: chompAnim
        NumberAnimation { target: iconImg; property: "rotation"; to: -14; duration: 75 }
        NumberAnimation { target: iconImg; property: "rotation"; to: 12; duration: 90 }
        NumberAnimation { target: iconImg; property: "rotation"; to: 0; duration: 90; easing.type: Easing.OutBack }
      }
    }
  }

  MouseArea {
    id: mouseArea
    anchors.fill: parent
    hoverEnabled: true
    acceptedButtons: Qt.LeftButton | Qt.RightButton
    cursorShape: Qt.PointingHandCursor
    onClicked: function(mouse) {
      if (mouse.button === Qt.RightButton) root.startSwipe()
      else root.openApp()
    }
  }
}
