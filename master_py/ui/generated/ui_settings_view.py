# -*- coding: utf-8 -*-

################################################################################
## Form generated from reading UI file 'settings_view.ui'
##
## Created by: Qt User Interface Compiler version 6.12.1
##
## WARNING! All changes made in this file will be lost when recompiling UI file!
################################################################################

from PySide6.QtCore import (QCoreApplication, QDate, QDateTime, QLocale,
    QMetaObject, QObject, QPoint, QRect,
    QSize, QTime, QUrl, Qt)
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QCursor,
    QFont, QFontDatabase, QGradient, QIcon,
    QImage, QKeySequence, QLinearGradient, QPainter,
    QPalette, QPixmap, QRadialGradient, QTransform)
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSizePolicy, QSpacerItem,
    QSplitter, QVBoxLayout, QWidget)

from qfluentwidgets import (BodyLabel, PrimaryPushButton, StrongBodyLabel)

class Ui_SettingsViewForm(object):
    def setupUi(self, SettingsViewForm):
        if not SettingsViewForm.objectName():
            SettingsViewForm.setObjectName(u"SettingsViewForm")
        SettingsViewForm.resize(1120, 700)
        self.mainLayout = QVBoxLayout(SettingsViewForm)
        self.mainLayout.setSpacing(8)
        self.mainLayout.setObjectName(u"mainLayout")
        self.mainLayout.setContentsMargins(10, 10, 10, 10)
        self.topControlsLayout = QHBoxLayout()
        self.topControlsLayout.setObjectName(u"topControlsLayout")
        self.titleLabel = StrongBodyLabel(SettingsViewForm)
        self.titleLabel.setObjectName(u"titleLabel")

        self.topControlsLayout.addWidget(self.titleLabel)

        self.topSpacer = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.topControlsLayout.addItem(self.topSpacer)

        self.themeBtn = QPushButton(SettingsViewForm)
        self.themeBtn.setObjectName(u"themeBtn")

        self.topControlsLayout.addWidget(self.themeBtn)

        self.backupBtn = PrimaryPushButton(SettingsViewForm)
        self.backupBtn.setObjectName(u"backupBtn")

        self.topControlsLayout.addWidget(self.backupBtn)


        self.mainLayout.addLayout(self.topControlsLayout)

        self.settingsSplitter = QSplitter(SettingsViewForm)
        self.settingsSplitter.setObjectName(u"settingsSplitter")
        self.settingsSplitter.setOrientation(Qt.Horizontal)
        self.leftPane = QWidget(self.settingsSplitter)
        self.leftPane.setObjectName(u"leftPane")
        self.leftLayout = QVBoxLayout(self.leftPane)
        self.leftLayout.setObjectName(u"leftLayout")
        self.leftLayout.setContentsMargins(0, 0, 0, 0)
        self.nodesTitleLabel = StrongBodyLabel(self.leftPane)
        self.nodesTitleLabel.setObjectName(u"nodesTitleLabel")

        self.leftLayout.addWidget(self.nodesTitleLabel)

        self.nodesList = QListWidget(self.leftPane)
        self.nodesList.setObjectName(u"nodesList")

        self.leftLayout.addWidget(self.nodesList)

        self.nodeButtonsLayout = QHBoxLayout()
        self.nodeButtonsLayout.setObjectName(u"nodeButtonsLayout")
        self.addNodeBtn = PrimaryPushButton(self.leftPane)
        self.addNodeBtn.setObjectName(u"addNodeBtn")

        self.nodeButtonsLayout.addWidget(self.addNodeBtn)

        self.deleteNodeBtn = QPushButton(self.leftPane)
        self.deleteNodeBtn.setObjectName(u"deleteNodeBtn")

        self.nodeButtonsLayout.addWidget(self.deleteNodeBtn)


        self.leftLayout.addLayout(self.nodeButtonsLayout)

        self.settingsSplitter.addWidget(self.leftPane)
        self.rightPane = QWidget(self.settingsSplitter)
        self.rightPane.setObjectName(u"rightPane")
        self.rightLayout = QVBoxLayout(self.rightPane)
        self.rightLayout.setObjectName(u"rightLayout")
        self.rightLayout.setContentsMargins(0, 0, 0, 0)
        self.rootActionRow = QHBoxLayout()
        self.rootActionRow.setObjectName(u"rootActionRow")
        self.rootsTitleLabel = StrongBodyLabel(self.rightPane)
        self.rootsTitleLabel.setObjectName(u"rootsTitleLabel")

        self.rootActionRow.addWidget(self.rootsTitleLabel)

        self.rootActionSpacer = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.rootActionRow.addItem(self.rootActionSpacer)

        self.syncRootBtn = QPushButton(self.rightPane)
        self.syncRootBtn.setObjectName(u"syncRootBtn")

        self.rootActionRow.addWidget(self.syncRootBtn)

        self.syncNodeBtn = PrimaryPushButton(self.rightPane)
        self.syncNodeBtn.setObjectName(u"syncNodeBtn")

        self.rootActionRow.addWidget(self.syncNodeBtn)

        self.importSnapBtn = QPushButton(self.rightPane)
        self.importSnapBtn.setObjectName(u"importSnapBtn")

        self.rootActionRow.addWidget(self.importSnapBtn)


        self.rightLayout.addLayout(self.rootActionRow)

        self.rootsList = QListWidget(self.rightPane)
        self.rootsList.setObjectName(u"rootsList")

        self.rightLayout.addWidget(self.rootsList)

        self.rootAddRow = QHBoxLayout()
        self.rootAddRow.setObjectName(u"rootAddRow")
        self.rootPathEdit = QLineEdit(self.rightPane)
        self.rootPathEdit.setObjectName(u"rootPathEdit")

        self.rootAddRow.addWidget(self.rootPathEdit)

        self.browseBtn = QPushButton(self.rightPane)
        self.browseBtn.setObjectName(u"browseBtn")

        self.rootAddRow.addWidget(self.browseBtn)

        self.addRootBtn = QPushButton(self.rightPane)
        self.addRootBtn.setObjectName(u"addRootBtn")

        self.rootAddRow.addWidget(self.addRootBtn)

        self.toggleRootBtn = QPushButton(self.rightPane)
        self.toggleRootBtn.setObjectName(u"toggleRootBtn")

        self.rootAddRow.addWidget(self.toggleRootBtn)

        self.removeRootBtn = QPushButton(self.rightPane)
        self.removeRootBtn.setObjectName(u"removeRootBtn")

        self.rootAddRow.addWidget(self.removeRootBtn)


        self.rightLayout.addLayout(self.rootAddRow)

        self.exclTitleLabel = StrongBodyLabel(self.rightPane)
        self.exclTitleLabel.setObjectName(u"exclTitleLabel")

        self.rightLayout.addWidget(self.exclTitleLabel)

        self.exclRow = QHBoxLayout()
        self.exclRow.setObjectName(u"exclRow")
        self.exclEdit = QLineEdit(self.rightPane)
        self.exclEdit.setObjectName(u"exclEdit")

        self.exclRow.addWidget(self.exclEdit)

        self.saveExclBtn = QPushButton(self.rightPane)
        self.saveExclBtn.setObjectName(u"saveExclBtn")

        self.exclRow.addWidget(self.saveExclBtn)


        self.rightLayout.addLayout(self.exclRow)

        self.settingsSplitter.addWidget(self.rightPane)

        self.mainLayout.addWidget(self.settingsSplitter)

        self.statusLabel = BodyLabel(SettingsViewForm)
        self.statusLabel.setObjectName(u"statusLabel")
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(0)
        sizePolicy.setHeightForWidth(self.statusLabel.sizePolicy().hasHeightForWidth())
        self.statusLabel.setSizePolicy(sizePolicy)

        self.mainLayout.addWidget(self.statusLabel)

        self.mainLayout.setStretch(1, 1)

        self.retranslateUi(SettingsViewForm)

        QMetaObject.connectSlotsByName(SettingsViewForm)
    # setupUi

    def retranslateUi(self, SettingsViewForm):
        SettingsViewForm.setWindowTitle(QCoreApplication.translate("SettingsViewForm", u"Nodes & Settings", None))
        self.titleLabel.setText(QCoreApplication.translate("SettingsViewForm", u"Nodes & Settings", None))
        self.themeBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Toggle Dark / Light", None))
        self.backupBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Backup atlas.db", None))
        self.nodesTitleLabel.setText(QCoreApplication.translate("SettingsViewForm", u"Registered Nodes", None))
        self.addNodeBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Add Node", None))
        self.deleteNodeBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Delete Node", None))
        self.rootsTitleLabel.setText(QCoreApplication.translate("SettingsViewForm", u"Whitelisted Scan Roots", None))
        self.syncRootBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Sync This Root Only", None))
        self.syncNodeBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Sync Entire Node", None))
        self.importSnapBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Import Snapshot (.jsonl.gz)", None))
        self.rootPathEdit.setPlaceholderText(QCoreApplication.translate("SettingsViewForm", u"Folder path, Drive root, /sdcard/Download, or Takeout ZIP fileId", None))
        self.browseBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Browse...", None))
        self.addRootBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Add Root", None))
        self.toggleRootBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Toggle", None))
        self.removeRootBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Remove", None))
        self.exclTitleLabel.setText(QCoreApplication.translate("SettingsViewForm", u"Extra Exclusions (comma-separated extensions)", None))
        self.exclEdit.setPlaceholderText(QCoreApplication.translate("SettingsViewForm", u".tmp, .bak, .log (built-in: .git, node_modules, $RECYCLE.BIN, thumbs.db, .thumbdata*)", None))
        self.saveExclBtn.setText(QCoreApplication.translate("SettingsViewForm", u"Save Exclusions", None))
        self.statusLabel.setText("")
    # retranslateUi

