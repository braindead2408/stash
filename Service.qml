import QtQuick
import Quickshell
import Quickshell.Io

Scope {
  id: root

  property string omarchyPath: ""
  property var shell: null
  property var manifest: null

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
  readonly property string desktopDest: Quickshell.env("HOME") + "/.local/share/applications/stash.desktop"
  readonly property string marker: "^X-Stash-Managed=true$"

  function open() {
    Quickshell.execDetached([pluginDir + "/stash", "open"])
  }

  function swipe() {
    Quickshell.execDetached([pluginDir + "/stash", "swipe"])
  }

  IpcHandler {
    target: "stash"
    function open(): void { root.open() }
    function swipe(): void { root.swipe() }
  }

  Process {
    id: daemonProc
    running: false
    stderr: StdioCollector { id: daemonErr; waitForEnd: true }
    onExited: function(code) {
      if (code !== 0) {
        var why = daemonErr.text.trim().split("\n")[0] || "exited " + code
        console.warn("stash daemon: " + why)
      }
    }
  }

  readonly property string installDesktopScript:
      '[ -f "$1" ] || exit 0\n'
    + '[ -L "$2" ] && exit 0\n'
    + 'if [ -e "$2" ] && ! grep -q "$3" "$2"; then exit 0; fi\n'
    + 'mkdir -p "${2%/*}" || exit 1\n'
    + 'tmp=$(mktemp "$2.stash.XXXXXX") || exit 1\n'
    + 'sed -e "s|@EXEC@|$4|g" -e "s|@ICON@|$5|g" "$1" >"$tmp" || { rm -f "$tmp"; exit 1; }\n'
    + 'chmod 644 "$tmp"\n'
    + 'mv -f "$tmp" "$2"\n'

  readonly property string removeDesktopScript:
      '[ -L "$1" ] && exit 0\n'
    + 'grep -q "$2" "$1" 2>/dev/null && rm -f "$1"\n'

  property bool started: false

  onManifestChanged: {
    if (started || !manifest) return
    started = true
    daemonProc.command = [pluginDir + "/stash", "daemon"]
    daemonProc.running = true
    Quickshell.execDetached([
      "sh", "-c", installDesktopScript, "sh",
      pluginDir + "/stash.desktop.in",
      desktopDest,
      marker,
      pluginDir + "/stash",
      pluginDir + "/stash.svg"
    ])
  }

  Component.onDestruction: {
    if (daemonProc.running) {
      daemonProc.running = false
    }
    if (started) {
      Quickshell.execDetached(["sh", "-c", removeDesktopScript, "sh", desktopDest, marker])
    }
  }
}
