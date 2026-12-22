# -*- coding: utf-8 -*-

################################################################################
## Form generated from reading UI file 'explorer_view.ui'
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
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QPushButton,
    QScrollArea, QSizePolicy, QSpacerItem, QSplitter,
    QTableView, QTreeView, QVBoxLayout, QWidget)

from qfluentwidgets import (BodyLabel, StrongBodyLabel)

class Ui_ExplorerViewForm(object):
    def setupUi(self, ExplorerViewForm):
        if not ExplorerViewForm.objectName():
            ExplorerViewForm.setObjectName(u"ExplorerViewForm")
        ExplorerViewForm.resize(1320, 760)
        self.rootLayout = QVBoxLayout(ExplorerViewForm)
        self.rootLayout.setSpacing(6)
        self.rootLayout.setObjectName(u"rootLayout")
        self.rootLayout.setContentsMargins(8, 8, 8, 8)
        self.topBarLayout = QHBoxLayout()
        self.topBarLayout.setSpacing(6)
        self.topBarLayout.setObjectName(u"topBarLayout")
        self.searchEdit = QLineEdit(ExplorerViewForm)
        self.searchEdit.setObjectName(u"searchEdit")
        self.searchEdit.setMaximumSize(QSize(300, 16777215))

        self.topBarLayout.addWidget(self.searchEdit)

        self.activePillsScroll = QScrollArea(ExplorerViewForm)
        self.activePillsScroll.setObjectName(u"activePillsScroll")
        self.activePillsScroll.setMinimumSize(QSize(60, 30))
        self.activePillsScroll.setMaximumSize(QSize(16777215, 34))
        self.activePillsScroll.setFrameShape(QFrame.NoFrame)
        self.activePillsScroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.activePillsScroll.setWidgetResizable(True)
        self.activePillsHost = QWidget()
        self.activePillsHost.setObjectName(u"activePillsHost")
        self.activePillsLayout = QHBoxLayout(self.activePillsHost)
        self.activePillsLayout.setSpacing(4)
        self.activePillsLayout.setObjectName(u"activePillsLayout")
        self.activePillsLayout.setContentsMargins(2, 2, 2, 2)
        self.activePillsScroll.setWidget(self.activePillsHost)

        self.topBarLayout.addWidget(self.activePillsScroll)

        self.resetAllBtn = QPushButton(ExplorerViewForm)
        self.resetAllBtn.setObjectName(u"resetAllBtn")
        self.resetAllBtn.setMinimumSize(QSize(84, 28))

        self.topBarLayout.addWidget(self.resetAllBtn)

        self.topBarLayout.setStretch(1, 1)

        self.rootLayout.addLayout(self.topBarLayout)

        self.mainSplitter = QSplitter(ExplorerViewForm)
        self.mainSplitter.setObjectName(u"mainSplitter")
        self.mainSplitter.setOrientation(Qt.Horizontal)
        self.treeView = QTreeView(self.mainSplitter)
        self.treeView.setObjectName(u"treeView")
        self.treeView.setMinimumSize(QSize(150, 0))
        self.treeView.setContextMenuPolicy(Qt.CustomContextMenu)
        self.treeView.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.treeView.setUniformRowHeights(True)
        self.mainSplitter.addWidget(self.treeView)
        self.facetScroll = QScrollArea(self.mainSplitter)
        self.facetScroll.setObjectName(u"facetScroll")
        self.facetScroll.setMinimumSize(QSize(195, 0))
        self.facetScroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.facetScroll.setWidgetResizable(True)
        self.facetHost = QWidget()
        self.facetHost.setObjectName(u"facetHost")
        self.facetLayout = QVBoxLayout(self.facetHost)
        self.facetLayout.setSpacing(6)
        self.facetLayout.setObjectName(u"facetLayout")
        self.facetLayout.setContentsMargins(6, 6, 6, 6)
        self.facetTitleLabel = StrongBodyLabel(self.facetHost)
        self.facetTitleLabel.setObjectName(u"facetTitleLabel")

        self.facetLayout.addWidget(self.facetTitleLabel)

        self.facetScroll.setWidget(self.facetHost)
        self.mainSplitter.addWidget(self.facetScroll)
        self.tableView = QTableView(self.mainSplitter)
        self.tableView.setObjectName(u"tableView")
        self.tableView.setMinimumSize(QSize(260, 0))
        self.tableView.setAlternatingRowColors(True)
        self.tableView.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tableView.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableView.setWordWrap(False)
        self.mainSplitter.addWidget(self.tableView)
        self.inspectorScroll = QScrollArea(self.mainSplitter)
        self.inspectorScroll.setObjectName(u"inspectorScroll")
        self.inspectorScroll.setMinimumSize(QSize(240, 0))
        self.inspectorScroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.inspectorScroll.setWidgetResizable(True)
        self.inspectorHost = QWidget()
        self.inspectorHost.setObjectName(u"inspectorHost")
        self.inspectorLayout = QVBoxLayout(self.inspectorHost)
        self.inspectorLayout.setSpacing(8)
        self.inspectorLayout.setObjectName(u"inspectorLayout")
        self.inspectorLayout.setContentsMargins(10, 10, 10, 10)
        self.inspectorTitleLabel = StrongBodyLabel(self.inspectorHost)
        self.inspectorTitleLabel.setObjectName(u"inspectorTitleLabel")

        self.inspectorLayout.addWidget(self.inspectorTitleLabel)

        self.thumbLabel = QLabel(self.inspectorHost)
        self.thumbLabel.setObjectName(u"thumbLabel")
        self.thumbLabel.setMinimumSize(QSize(0, 180))
        self.thumbLabel.setMaximumSize(QSize(16777215, 220))
        self.thumbLabel.setAlignment(Qt.AlignCenter)
        self.thumbLabel.setWordWrap(True)

        self.inspectorLayout.addWidget(self.thumbLabel)

        self.projectBadgeLabel = QLabel(self.inspectorHost)
        self.projectBadgeLabel.setObjectName(u"projectBadgeLabel")
        self.projectBadgeLabel.setVisible(False)
        self.projectBadgeLabel.setWordWrap(True)

        self.inspectorLayout.addWidget(self.projectBadgeLabel)

        self.identityLabel = BodyLabel(self.inspectorHost)
        self.identityLabel.setObjectName(u"identityLabel")
        self.identityLabel.setWordWrap(True)
        self.identityLabel.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.inspectorLayout.addWidget(self.identityLabel)

        self.copyShaBtn = QPushButton(self.inspectorHost)
        self.copyShaBtn.setObjectName(u"copyShaBtn")

        self.inspectorLayout.addWidget(self.copyShaBtn)

        self.copiesTitleLabel = StrongBodyLabel(self.inspectorHost)
        self.copiesTitleLabel.setObjectName(u"copiesTitleLabel")

        self.inspectorLayout.addWidget(self.copiesTitleLabel)

        self.copiesContainer = QWidget(self.inspectorHost)
        self.copiesContainer.setObjectName(u"copiesContainer")
        self.copiesLayout = QVBoxLayout(self.copiesContainer)
        self.copiesLayout.setSpacing(4)
        self.copiesLayout.setObjectName(u"copiesLayout")
        self.copiesLayout.setContentsMargins(0, 0, 0, 0)

        self.inspectorLayout.addWidget(self.copiesContainer)

        self.historyTitleLabel = StrongBodyLabel(self.inspectorHost)
        self.historyTitleLabel.setObjectName(u"historyTitleLabel")

        self.inspectorLayout.addWidget(self.historyTitleLabel)

        self.historyLabel = BodyLabel(self.inspectorHost)
        self.historyLabel.setObjectName(u"historyLabel")
        self.historyLabel.setWordWrap(True)
        self.historyLabel.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.inspectorLayout.addWidget(self.historyLabel)

        self.revealBtn = QPushButton(self.inspectorHost)
        self.revealBtn.setObjectName(u"revealBtn")

        self.inspectorLayout.addWidget(self.revealBtn)

        self.copyPathBtn = QPushButton(self.inspectorHost)
        self.copyPathBtn.setObjectName(u"copyPathBtn")

        self.inspectorLayout.addWidget(self.copyPathBtn)

        self.openDriveBtn = QPushButton(self.inspectorHost)
        self.openDriveBtn.setObjectName(u"openDriveBtn")

        self.inspectorLayout.addWidget(self.openDriveBtn)

        self.searchPhotosBtn = QPushButton(self.inspectorHost)
        self.searchPhotosBtn.setObjectName(u"searchPhotosBtn")

        self.inspectorLayout.addWidget(self.searchPhotosBtn)

        self.exportCsvBtn = QPushButton(self.inspectorHost)
        self.exportCsvBtn.setObjectName(u"exportCsvBtn")

        self.inspectorLayout.addWidget(self.exportCsvBtn)

        self.inspectorSpacer = QSpacerItem(20, 20, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)

        self.inspectorLayout.addItem(self.inspectorSpacer)

        self.inspectorScroll.setWidget(self.inspectorHost)
        self.mainSplitter.addWidget(self.inspectorScroll)

        self.rootLayout.addWidget(self.mainSplitter)

        self.statusLabel = BodyLabel(ExplorerViewForm)
        self.statusLabel.setObjectName(u"statusLabel")
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(0)
        sizePolicy.setHeightForWidth(self.statusLabel.sizePolicy().hasHeightForWidth())
        self.statusLabel.setSizePolicy(sizePolicy)

        self.rootLayout.addWidget(self.statusLabel)

        self.rootLayout.setStretch(1, 1)

        self.retranslateUi(ExplorerViewForm)

        QMetaObject.connectSlotsByName(ExplorerViewForm)
    # setupUi

    def retranslateUi(self, ExplorerViewForm):
        ExplorerViewForm.setWindowTitle(QCoreApplication.translate("ExplorerViewForm", u"Node Explorer", None))
        self.searchEdit.setPlaceholderText(QCoreApplication.translate("ExplorerViewForm", u"Search filename or folder...", None))
        self.resetAllBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Reset All", None))
        self.facetTitleLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"Filters", None))
        self.inspectorTitleLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"Inspector", None))
        self.thumbLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"No preview", None))
        self.identityLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"Select a file to inspect.", None))
        self.copyShaBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Copy SHA-256", None))
        self.copiesTitleLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"All Copies Across Nodes", None))
        self.historyTitleLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"Recent History", None))
        self.historyLabel.setText(QCoreApplication.translate("ExplorerViewForm", u"-", None))
        self.revealBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Reveal in Explorer", None))
        self.copyPathBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Copy Full Path", None))
        self.openDriveBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Open in Drive", None))
        self.searchPhotosBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Search in Google Photos", None))
        self.exportCsvBtn.setText(QCoreApplication.translate("ExplorerViewForm", u"Export Selected CSV", None))
        self.statusLabel.setText("")
    # retranslateUi

