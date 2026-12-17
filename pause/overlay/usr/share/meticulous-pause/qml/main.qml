// The pause image's Dial: only the pause screen, turned like the Dial's own canvas to match the panel.
// meticulous-dial.service runs the Dial binary with this directory as --qml-dir (pause/README.md).
import QtQuick
import QtQuick.Window
import Dial.Native

Window {
    width: 480
    height: 480
    visible: true
    color: "black"
    title: "Meticulous Dial"

    Image {
        width: 480
        height: 480
        anchors.centerIn: parent
        rotation: Native.rotation
        source: "file:///usr/share/meticulous-pause/pause-screen.png"
    }
}
