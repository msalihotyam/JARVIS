import QtQuick

// LOCALOFF1: in place of the reader while no service answers; Başlat asks the view to start one.
Item {
    objectName: "serviceOff"

    // MOTIONPAGE1: the text and the button slide in when the screen appears; it leaves at once
    onVisibleChanged: {
        arrive.settle()
        if (visible) arrive.play()
    }
    Arrive { id: arrive; target: content; dy: face.tokens.space_8 }

    Column {
        id: content
        anchors.centerIn: parent
        spacing: face.tokens.space_16

        Text {
            objectName: "serviceOffText"
            anchors.horizontalCenter: parent.horizontalCenter
            text: face.serviceStarting === true ? "Servis başlatılıyor"
                : (face.serviceNote ? face.serviceNote : "Servis kapalı")
            textFormat: Text.PlainText
            color: face.tokens.color_text2
            font.pixelSize: face.tokens.type_small_size
        }

        Rectangle {
            objectName: "serviceStart"
            anchors.horizontalCenter: parent.horizontalCenter
            width: label.implicitWidth + face.tokens.space_16 * 2
            height: label.implicitHeight + face.tokens.space_16
            radius: height / 2
            color: "transparent"
            border.width: 1
            border.color: face.tokens.color_text2
            enabled: face.serviceStarting !== true
            activeFocusOnTab: true
            Accessible.role: Accessible.Button
            Accessible.name: "Başlat"
            Accessible.onPressAction: face.startService()
            Keys.onReturnPressed: face.startService()
            Keys.onSpacePressed: face.startService()

            Text {
                id: label
                anchors.centerIn: parent
                text: "Başlat"
                textFormat: Text.PlainText
                color: face.tokens.color_text2
                font.pixelSize: face.tokens.type_small_size
            }

            MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: face.startService()
            }
        }
    }
}
