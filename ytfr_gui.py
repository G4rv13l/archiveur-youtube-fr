# -*- coding: utf-8 -*-
"""
Archiveur YouTube FR : interface Fluent (PySide6 + PySide6-Fluent-Widgets).

Le travail long (archivage, aperçu, mises à jour) tourne dans des fils séparés et
remonte à la fenêtre par des signaux Qt : la fenêtre ne se fige jamais.
"""

import datetime
import itertools
import os
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QByteArray, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontDatabase, QIcon, QImage, QKeySequence, QPainter,
                           QPen, QPixmap, QPolygonF, QShortcut)
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QSizePolicy,
                               QSystemTrayIcon, QVBoxLayout, QWidget)
from qfluentwidgets import (BodyLabel, CaptionLabel, ComboBox, ExpandLayout, FluentIcon as FIF,
                            FluentWindow, IconWidget, ImageLabel, IndeterminateProgressBar,
                            IndeterminateProgressRing, InfoBar, InfoBarPosition, LineEdit, MessageBox,
                            NavigationItemPosition, PlainTextEdit, PrimaryPushButton, PrimaryPushSettingCard,
                            ProgressBar, PushButton, PushSettingCard, ScrollArea, SearchLineEdit, SettingCard,
                            SettingCardGroup, SimpleCardWidget, setCustomStyleSheet, CardWidget, StrongBodyLabel, SubtitleLabel,
                            SwitchSettingCard, SystemThemeListener, Theme, TitleLabel, ToolTipFilter,
                            TransparentPushButton, TransparentToolButton, isDarkTheme, setFont, setTheme,
                            setThemeColor, themeColor)

import ytfr_core as core

APP_NAME = core.APP_NAME
ACCENT = "#9C6B30"
PLACEHOLDER = "https://www.youtube.com/watch?v=..."
STEP_NAMES = ["Informations", "Téléchargement", "Audio", "Transcription", "Traduction", "Intégration"]
STEP_RE = re.compile(r"^Étape (\d)/6 · (.*)$", re.S)
PCT_RE = re.compile(r" : (\d+) %$")
THEMES = [("auto", "Comme le système", Theme.AUTO), ("light", "Clair", Theme.LIGHT), ("dark", "Sombre", Theme.DARK)]


# ---------------------------------------------------------------- outils
def open_path(path):
    if path and Path(path).exists():
        os.startfile(str(path))  # Windows


def normalize_url(url):
    url = (url or "").strip()
    return url if re.match(r"https?://", url, re.I) else "https://" + url


def app_icon():
    """Icône dessinée : pas de fichier à distribuer."""
    pm = QPixmap(256, 256)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(ACCENT))
    p.drawRoundedRect(QRectF(8, 8, 240, 240), 56, 56)
    p.setBrush(QColor("white"))
    p.drawPolygon(QPolygonF([QPointF(100, 74), QPointF(100, 182), QPointF(188, 128)]))
    p.end()
    return QIcon(pm)


def ask_yes_no(parent, title, text, yes="Oui", no="Non", default_yes=True):
    box = MessageBox(title, text, parent)
    box.yesButton.setText(yes)
    box.cancelButton.setText(no)
    if not default_yes:
        box.cancelButton.setFocus()
    return bool(box.exec())


class ElidedMixin:
    """Coupe le texte avec « … » quand la place manque, le texte complet en info-bulle."""

    def setFullText(self, text):
        self._full = text or ""
        self.setToolTip(self._full if len(self._full) > 30 else "")
        self._elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def _elide(self):
        full = getattr(self, "_full", "")
        self.setText(self.fontMetrics().elidedText(full, Qt.ElideRight, max(20, self.width())))

    def _setup_elide(self):
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(40)


class ElidedStrong(ElidedMixin, StrongBodyLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._setup_elide()


class ElidedBody(ElidedMixin, BodyLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._setup_elide()


class ElidedCaption(ElidedMixin, CaptionLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._setup_elide()


def muted(label):
    label.setTextColor(QColor(0, 0, 0, 160), QColor(255, 255, 255, 170))
    return label


# ---------------------------------------------------------------- signaux des fils de travail
class Bridge(QObject):
    log = Signal(str)
    step = Signal(int, str, object)            # n° de tâche, texte, pourcentage global
    ask = Signal(str, object, object)          # question, événement, réponse
    finished = Signal(int, str, object)        # n° de tâche, « done » / « cancelled » / « error », données
    preview = Signal(str, object)              # adresse, dict ou message d'erreur
    gpu = Signal(object)
    updated = Signal(bool)


@dataclass
class Job:
    id: int
    url: str
    title: str
    t0: float = 0.0
    step: int = 0
    pct_mark: tuple = None                     # (étape, instant, pourcentage) pour l'estimation
    cancel_requested: bool = False


def parse_step(text):
    """« Étape 2/6 · Téléchargement : 45 % » -> (2, « Téléchargement », 45, ignorée)."""
    m = STEP_RE.match(text or "")
    if not m:
        return None
    n, detail = int(m.group(1)), m.group(2).strip()
    pct = None
    pm = PCT_RE.search(detail)
    if pm and n in (2, 4, 5):
        pct = int(pm.group(1))
        detail = detail[:pm.start()]
    return n, detail, pct, ("inutile" in detail and n in (4, 5))


# ---------------------------------------------------------------- étapes
class StepIndicator(QWidget):
    """Six étapes reliées : faite, en cours, ignorée, annulée, en échec ou à venir."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.states = ["pending"] * 6
        self.setFixedHeight(58)
        self.setMinimumWidth(360)

    def set_states(self, states):
        self.states = list(states)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        dark = isDarkTheme()
        accent = themeColor()
        fg = QColor(255, 255, 255) if dark else QColor(0, 0, 0)
        faint = QColor(fg)
        faint.setAlpha(70)
        soft = QColor(fg)
        soft.setAlpha(150)
        err = QColor("#FF99A4") if dark else QColor("#C42B1C")
        col_w = self.width() / 6
        r = 11
        cy = 16
        for i in range(5):                     # traits entre les étapes
            x1, x2 = col_w * (i + 0.5) + r + 4, col_w * (i + 1.5) - r - 4
            done = self.states[i] in ("done", "skipped")
            p.setPen(QPen(accent if done else faint, 2))
            p.drawLine(QPointF(x1, cy), QPointF(x2, cy))
        font = QFont(self.font())
        font.setPixelSize(12)
        for i, st in enumerate(self.states):
            cx = col_w * (i + 0.5)
            circle = QRectF(cx - r, cy - r, 2 * r, 2 * r)
            if st in ("done", "active"):
                p.setPen(Qt.NoPen)
                p.setBrush(accent)
            elif st == "error":
                p.setPen(Qt.NoPen)
                p.setBrush(err)
            else:
                p.setPen(QPen(faint if st == "pending" else soft, 1.5,
                              Qt.DashLine if st in ("skipped", "cancelled") else Qt.SolidLine))
                p.setBrush(Qt.NoBrush)
            p.drawEllipse(circle)
            on_fill = QColor(0, 0, 0) if dark else QColor(255, 255, 255)
            glyph = {"done": "✓", "error": "!", "skipped": "–", "cancelled": "×"}.get(st, str(i + 1))
            f = QFont(font)
            f.setBold(st in ("done", "active", "error"))
            p.setFont(f)
            p.setPen(on_fill if st in ("done", "active", "error") else soft)
            p.drawText(circle, Qt.AlignCenter, glyph)
            p.setPen(fg if st == "active" else (err if st == "error" else soft))
            f = QFont(font)
            f.setBold(st == "active")
            p.setFont(f)
            label = STEP_NAMES[i] + (" (inutile)" if st == "skipped" else "")
            p.drawText(QRectF(cx - col_w / 2, cy + r + 6, col_w, 18), Qt.AlignHCenter | Qt.AlignTop,
                       p.fontMetrics().elidedText(label, Qt.ElideRight, int(col_w) - 4))
        p.end()


# ---------------------------------------------------------------- page Archiver
class DropView(QWidget):
    """Accepte un lien glissé depuis le navigateur n'importe où sur la page."""
    dropped = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls() or e.mimeData().hasText():
            e.acceptProposedAction()

    def dropEvent(self, e):
        md = e.mimeData()
        text = md.urls()[0].toString() if md.hasUrls() else md.text()
        text = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
        if text:
            e.acceptProposedAction()
            self.dropped.emit(text)


class QueueRow(QWidget):
    def __init__(self, job, on_remove, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        icon = IconWidget(FIF.VIDEO, self)
        icon.setFixedSize(16, 16)
        text = QVBoxLayout()
        text.setSpacing(0)
        self.title = ElidedBody(self)
        self.title.setFullText(job.title if job.title != job.url else "Recherche du titre…")
        self.url = muted(ElidedCaption(self))
        self.url.setFullText(job.url)
        text.addWidget(self.title)
        text.addWidget(self.url)
        btn = TransparentToolButton(FIF.CLOSE, self)
        btn.setToolTip("Retirer de la file d'attente")
        btn.installEventFilter(ToolTipFilter(btn))
        btn.clicked.connect(lambda: on_remove(job.id))
        lay.addWidget(icon)
        lay.addSpacing(10)
        lay.addLayout(text, 1)
        lay.addWidget(btn)


class HomePage(ScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("archiver")
        self.view = DropView(self)
        lay = QVBoxLayout(self.view)
        lay.setContentsMargins(36, 24, 36, 28)
        lay.setSpacing(0)

        lay.addWidget(TitleLabel("Archiver une vidéo", self.view))
        lay.addSpacing(2)
        lay.addWidget(muted(BodyLabel("Vidéo YouTube archivée en H.264, sous-titres français et anglais intégrés.",
                                      self.view)))
        lay.addSpacing(20)

        # lien
        row = QHBoxLayout()
        row.setSpacing(8)
        self.url_edit = LineEdit(self.view)
        self.url_edit.setPlaceholderText(PLACEHOLDER)
        self.url_edit.setClearButtonEnabled(True)
        self.url_edit.setFixedHeight(44)
        setFont(self.url_edit, 15)
        self.url_edit.setAcceptDrops(False)       # le dépôt remplace le lien au lieu de l'insérer
        self.paste_btn = PushButton(FIF.PASTE, "Coller", self.view)
        self.paste_btn.setFixedHeight(44)
        row.addWidget(self.url_edit, 1)
        row.addWidget(self.paste_btn)
        lay.addLayout(row)
        lay.addSpacing(6)
        self.hint = CaptionLabel(self.view)
        lay.addWidget(self.hint)
        lay.addSpacing(12)

        # aperçu
        self.preview = SimpleCardWidget(self.view)
        pv = QHBoxLayout(self.preview)
        pv.setContentsMargins(12, 12, 16, 12)
        pv.setSpacing(16)
        self.thumb = ImageLabel(self.preview)
        self.thumb.setFixedSize(176, 99)
        self.thumb.setBorderRadius(6, 6, 6, 6)
        pv.addWidget(self.thumb)
        info = QVBoxLayout()
        info.setSpacing(4)
        self.pv_title = SubtitleLabel(self.preview)
        setFont(self.pv_title, 16, QFont.DemiBold)
        self.pv_title.setWordWrap(True)
        self.pv_meta = muted(BodyLabel(self.preview))
        status = QHBoxLayout()
        status.setSpacing(8)
        self.pv_ring = IndeterminateProgressRing(self.preview, start=False)
        self.pv_ring.setFixedSize(16, 16)
        self.pv_ring.setStrokeWidth(2)
        self.pv_status = CaptionLabel(self.preview)
        self.pv_status.setWordWrap(True)
        status.addWidget(self.pv_ring)
        status.addWidget(self.pv_status, 1)
        info.addStretch(1)
        info.addWidget(self.pv_title)
        info.addWidget(self.pv_meta)
        info.addLayout(status)
        info.addStretch(1)
        pv.addLayout(info, 1)
        self.preview.hide()
        lay.addWidget(self.preview)
        self.preview_gap = QWidget(self.view)
        self.preview_gap.setFixedHeight(14)
        self.preview_gap.hide()
        lay.addWidget(self.preview_gap)

        # dossier
        row = QHBoxLayout()
        row.setSpacing(8)
        icon = IconWidget(FIF.FOLDER, self.view)
        icon.setFixedSize(16, 16)
        self.folder_label = ElidedBody(self.view)
        self.folder_btn = PushButton("Modifier…", self.view)
        self.open_root_btn = PushButton("Ouvrir", self.view)
        row.addWidget(icon)
        row.addSpacing(4)
        row.addWidget(self.folder_label, 1)
        row.addWidget(self.folder_btn)
        row.addWidget(self.open_root_btn)
        lay.addLayout(row)
        lay.addSpacing(18)

        # actions
        row = QHBoxLayout()
        row.setSpacing(12)
        self.start_btn = PrimaryPushButton(FIF.DOWNLOAD, "Lancer l'archivage", self.view)
        self.start_btn.setFixedHeight(40)
        self.start_btn.setMinimumWidth(220)
        setFont(self.start_btn, 14, QFont.DemiBold)
        setCustomStyleSheet(   # état désactivé lisible dans les deux thèmes
            self.start_btn,
            "PrimaryPushButton:disabled { color: rgba(0, 0, 0, 0.55); background-color: rgba(0, 0, 0, 0.07);"
            " border: 1px solid rgba(0, 0, 0, 0.10); }",
            "PrimaryPushButton:disabled { color: rgba(255, 255, 255, 0.62); background-color: rgba(255, 255, 255, 0.07);"
            " border: 1px solid rgba(255, 255, 255, 0.08); }")
        self.gpu_badge = TransparentPushButton(FIF.SPEED_MEDIUM, "Détection du matériel…", self.view)
        setFont(self.gpu_badge, 12)
        self.gpu_badge.setToolTip("Réglages de la transcription")
        self.gpu_badge.installEventFilter(ToolTipFilter(self.gpu_badge))
        row.addWidget(self.start_btn)
        row.addWidget(self.gpu_badge)
        row.addStretch(1)
        row.addWidget(muted(CaptionLabel("Entrée pour lancer · Échap pour annuler", self.view)))
        lay.addLayout(row)
        lay.addSpacing(20)

        # avancement
        self.progress = SimpleCardWidget(self.view)
        pg = QVBoxLayout(self.progress)
        pg.setContentsMargins(18, 14, 18, 16)
        pg.setSpacing(10)
        head = QHBoxLayout()
        self.job_title = ElidedStrong(self.progress)
        self.time_label = muted(CaptionLabel(self.progress))
        self.cancel_btn = PushButton(FIF.CLOSE, "Annuler", self.progress)
        head.addWidget(self.job_title, 1)
        head.addWidget(self.time_label)
        head.addSpacing(8)
        head.addWidget(self.cancel_btn)
        pg.addLayout(head)
        self.steps = StepIndicator(self.progress)
        pg.addWidget(self.steps)
        det = QHBoxLayout()
        self.step_detail = ElidedBody(self.progress)
        self.eta_label = muted(CaptionLabel(self.progress))
        det.addWidget(self.step_detail, 1)
        det.addWidget(self.eta_label)
        pg.addLayout(det)
        self.bar = ProgressBar(self.progress)
        self.bar_busy = IndeterminateProgressBar(self.progress, start=False)
        pg.addWidget(self.bar)
        pg.addWidget(self.bar_busy)
        self.bar_busy.hide()
        self.progress.hide()
        lay.addWidget(self.progress)
        self.progress_gap = QWidget(self.view)
        self.progress_gap.setFixedHeight(14)
        self.progress_gap.hide()
        lay.addWidget(self.progress_gap)

        # file d'attente
        self.queue = SimpleCardWidget(self.view)
        qv = QVBoxLayout(self.queue)
        qv.setContentsMargins(18, 12, 12, 10)
        qv.setSpacing(2)
        qh = QHBoxLayout()
        self.queue_title = StrongBodyLabel(self.queue)
        self.queue_note = muted(CaptionLabel(self.queue))
        qh.addWidget(self.queue_title)
        qh.addSpacing(8)
        qh.addWidget(self.queue_note, 1)
        qv.addLayout(qh)
        self.queue_rows = QVBoxLayout()
        self.queue_rows.setSpacing(0)
        qv.addLayout(self.queue_rows)
        self.queue.hide()
        lay.addWidget(self.queue)
        self.queue_gap = QWidget(self.view)
        self.queue_gap.setFixedHeight(14)
        self.queue_gap.hide()
        lay.addWidget(self.queue_gap)

        # journal repliable
        row = QHBoxLayout()
        row.setSpacing(4)
        self.details_btn = TransparentPushButton(FIF.CHEVRON_RIGHT_MED, "Afficher les détails", self.view)
        self.copy_btn = TransparentToolButton(FIF.COPY, self.view)
        self.copy_btn.setToolTip("Copier le journal")
        self.clear_log_btn = TransparentToolButton(FIF.BROOM, self.view)
        self.clear_log_btn.setToolTip("Effacer les détails (journal.txt est conservé)")
        for b in (self.copy_btn, self.clear_log_btn):
            b.installEventFilter(ToolTipFilter(b))
        row.addWidget(self.details_btn)
        row.addStretch(1)
        row.addWidget(self.copy_btn)
        row.addWidget(self.clear_log_btn)
        lay.addLayout(row)
        self.log_box = PlainTextEdit(self.view)
        self.log_box.setReadOnly(True)
        self.log_box.setAcceptDrops(False)
        self.log_box.setMaximumBlockCount(5000)
        self.log_box.setMinimumHeight(220)
        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        mono.setFamilies(["Cascadia Mono", "Consolas", mono.family()])
        mono.setPointSize(9)
        self.log_box.setFont(mono)
        self.log_box.hide()
        lay.addSpacing(4)
        lay.addWidget(self.log_box)
        lay.addStretch(1)

        self.setWidget(self.view)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.enableTransparentBackground()

    def set_details(self, show):
        self.log_box.setVisible(show)
        self.details_btn.setText("Masquer les détails" if show else "Afficher les détails")
        self.details_btn.setIcon(FIF.CHEVRON_DOWN_MED if show else FIF.CHEVRON_RIGHT_MED)
        self.copy_btn.setVisible(show)
        self.clear_log_btn.setVisible(show)
        if show:
            QTimer.singleShot(0, lambda: self.ensureWidgetVisible(self.log_box, 0, 0))


# ---------------------------------------------------------------- page Historique
class HistoryCard(CardWidget):
    def __init__(self, entry, on_remove, parent=None):
        super().__init__(parent)
        self.entry = entry
        video, folder = Path(entry.get("video", "")), Path(entry["folder"])
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 10, 12, 10)
        lay.setSpacing(14)
        icon = IconWidget(FIF.VIDEO, self)
        icon.setFixedSize(22, 22)
        lay.addWidget(icon)
        text = QVBoxLayout()
        text.setSpacing(2)
        title = ElidedStrong(self)
        title.setFullText(entry.get("title") or folder.name)
        meta = muted(ElidedCaption(self))
        try:
            when = datetime.datetime.fromisoformat(entry.get("archived", "")).strftime("archivée le %d/%m/%Y à %H:%M")
        except ValueError:
            when = ""
        parts = [entry.get("channel"), entry.get("duration"), when]
        if not folder.exists():
            parts = ["Dossier introuvable : " + str(folder)]
        meta.setFullText(" · ".join(x for x in parts if x))
        text.addWidget(title)
        text.addWidget(meta)
        lay.addLayout(text, 1)
        self.play_btn = PushButton(FIF.PLAY, "Lire la vidéo", self)
        self.folder_btn = PushButton(FIF.FOLDER, "Ouvrir le dossier", self)
        self.play_btn.setEnabled(video.is_file())
        self.folder_btn.setEnabled(folder.exists())
        self.play_btn.clicked.connect(lambda: open_path(video))
        self.folder_btn.clicked.connect(lambda: open_path(folder))
        rm = TransparentToolButton(FIF.DELETE, self)
        rm.setToolTip("Retirer de l'historique (les fichiers sont conservés)")
        rm.installEventFilter(ToolTipFilter(rm))
        rm.clicked.connect(lambda: on_remove(entry))
        lay.addWidget(self.play_btn)
        lay.addWidget(self.folder_btn)
        lay.addWidget(rm)
        self.clicked.connect(lambda: open_path(video if video.is_file() else folder))


class HistoryPage(ScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("historique")
        self.items = []
        self.view = QWidget(self)
        lay = QVBoxLayout(self.view)
        lay.setContentsMargins(36, 24, 36, 28)
        lay.setSpacing(0)
        head = QHBoxLayout()
        head.addWidget(TitleLabel("Historique", self.view))
        head.addStretch(1)
        self.search = SearchLineEdit(self.view)
        self.search.setPlaceholderText("Rechercher un titre ou une chaîne")
        self.search.setFixedWidth(320)
        head.addWidget(self.search)
        lay.addLayout(head)
        lay.addSpacing(2)
        self.count = muted(BodyLabel(self.view))
        lay.addWidget(self.count)
        lay.addSpacing(16)
        self.list = QVBoxLayout()
        self.list.setSpacing(6)
        lay.addLayout(self.list)
        self.empty = muted(BodyLabel(self.view))
        self.empty.setWordWrap(True)
        lay.addWidget(self.empty)
        lay.addStretch(1)
        self.setWidget(self.view)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.enableTransparentBackground()
        self.search.textChanged.connect(self.refresh)

    def set_items(self, items):
        self.items = items
        self.refresh()

    def remove(self, entry):
        key = os.path.normcase(entry["folder"])
        self.set_items([i for i in self.items if os.path.normcase(i["folder"]) != key])
        core.save_history(self.items)

    def refresh(self, *_):
        while self.list.count():
            w = self.list.takeAt(0).widget()
            if w:
                w.deleteLater()
        q = self.search.text().strip().lower()
        shown = [i for i in self.items
                 if not q or q in (i.get("title", "") + " " + i.get("channel", "")).lower()]
        for entry in shown:
            self.list.addWidget(HistoryCard(entry, self.remove, self.view))
        n = len(self.items)
        self.count.setText("Aucune vidéo archivée" if not n else
                           f"{n} vidéo archivée" if n == 1 else f"{n} vidéos archivées")
        self.empty.setVisible(not shown)
        self.empty.setText("Aucun résultat." if self.items else
                           "Les vidéos archivées apparaîtront ici, avec un accès direct au fichier et au dossier.")


# ---------------------------------------------------------------- page Paramètres
class FrSwitchCard(SwitchSettingCard):
    def setValue(self, isChecked):
        super().setValue(isChecked)
        self.switchButton.setText("Activée" if isChecked else "Désactivée")


class SettingsPage(ScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("parametres")
        self.view = QWidget(self)
        self.layout_ = ExpandLayout(self.view)
        self.title = TitleLabel("Paramètres", self)

        self.g_archive = SettingCardGroup("Archivage", self.view)
        self.folder_card = PushSettingCard("Modifier…", FIF.FOLDER, "Dossier d'archivage", "", self.g_archive)
        self.open_root_btn = PushButton("Ouvrir", self.folder_card)
        self.folder_card.hBoxLayout.insertWidget(self.folder_card.hBoxLayout.count() - 2, self.open_root_btn)
        self.folder_card.hBoxLayout.insertSpacing(self.folder_card.hBoxLayout.count() - 2, 8)
        self.g_archive.addSettingCard(self.folder_card)

        self.g_whisper = SettingCardGroup("Transcription", self.view)
        self.gpu_card = FrSwitchCard(FIF.SPEED_HIGH, "Utiliser la carte graphique",
                                     "Détection de la carte graphique…", parent=self.g_whisper)
        self.gpu_card.setEnabled(False)
        self.g_whisper.addSettingCard(self.gpu_card)

        self.g_look = SettingCardGroup("Apparence", self.view)
        self.theme_card = SettingCard(FIF.BRUSH, "Thème", "Clair, sombre, ou identique à Windows", self.g_look)
        self.theme_box = ComboBox(self.theme_card)
        self.theme_box.addItems([t[1] for t in THEMES])
        self.theme_box.setMinimumWidth(180)
        self.theme_card.hBoxLayout.addWidget(self.theme_box, 0, Qt.AlignRight)
        self.theme_card.hBoxLayout.addSpacing(16)
        self.g_look.addSettingCard(self.theme_card)

        self.g_upd = SettingCardGroup("Mises à jour", self.view)
        self.upd_card = PrimaryPushSettingCard("Rechercher", FIF.UPDATE, "Rechercher les mises à jour",
                                               "", self.g_upd)
        self.auto_upd_card = FrSwitchCard(FIF.SYNC, "Vérifier automatiquement au démarrage",
                                          "Au plus une fois par jour : yt-dlp, Deno et ffmpeg",
                                          parent=self.g_upd)
        self.g_upd.addSettingCard(self.upd_card)
        self.g_upd.addSettingCard(self.auto_upd_card)

        self.g_about = SettingCardGroup("À propos", self.view)
        self.about_card = PushSettingCard("Ouvrir le journal", FIF.INFO, APP_NAME,
                                          f"Version {core.APP_VERSION} · traduction par Claude Code "
                                          f"({core.CLAUDE_MODEL}) · transcription par Whisper", self.g_about)
        self.g_about.addSettingCard(self.about_card)

        self.layout_.setSpacing(22)
        self.layout_.setContentsMargins(36, 10, 36, 8)
        for g in (self.g_archive, self.g_whisper, self.g_look, self.g_upd, self.g_about):
            self.layout_.addWidget(g)

        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportMargins(0, 72, 0, 0)
        self.setWidget(self.view)
        self.setWidgetResizable(True)
        self.enableTransparentBackground()
        self.title.move(36, 24)


# ---------------------------------------------------------------- fenêtre principale
class MainWindow(FluentWindow):
    def __init__(self):
        super().__init__()
        self.cfg = core.load_config()
        self._migrate_config()
        self.bridge = Bridge()
        self.ids = itertools.count(1)
        self.pending = []
        self.current = None
        self.updating = False
        self.closing = False
        self.closed = False
        self.gpu = None
        self.last_result = None
        self.clip_seen = None
        self.previews = {}
        self.fetching = set()
        self.preview_pool = ThreadPoolExecutor(2)
        self.log_file = core.CONFIG_DIR / "journal.txt"

        self.home = HomePage(self)
        self.history = HistoryPage(self)
        self.settings = SettingsPage(self)
        self.addSubInterface(self.home, FIF.DOWNLOAD, "Archiver")
        self.addSubInterface(self.history, FIF.HISTORY, "Historique")
        self.addSubInterface(self.settings, FIF.SETTING, "Paramètres", NavigationItemPosition.BOTTOM)

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        geo = self.cfg.get("geometry")
        if not (geo and self.restoreGeometry(QByteArray.fromBase64(geo.encode()))):
            screen = QApplication.primaryScreen().availableGeometry()
            self.move(screen.center() - self.rect().center())
        self.setFixedSize(1000, 780)

        self.tray = QSystemTrayIcon(app_icon(), self)
        self.tray.setToolTip(APP_NAME)
        self.tray.messageClicked.connect(lambda: self.last_result and open_path(self.last_result["folder"]))
        self.tray.activated.connect(lambda *_: (self.showNormal(), self.activateWindow()))

        self.theme_listener = SystemThemeListener(self)
        self.theme_listener.systemThemeChanged.connect(self._on_system_theme)

        self.elapsed = QTimer(self)
        self.elapsed.setInterval(1000)
        self.elapsed.timeout.connect(self._tick)
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(350)
        self.debounce.timeout.connect(self._fetch_preview)

        self._wire()
        h = self.home
        h.folder_label.setFullText(self.out_dir())
        self.settings.folder_card.setContent(self.out_dir())
        self.settings.theme_box.setCurrentIndex([t[0] for t in THEMES].index(self.cfg["theme"]))
        self.settings.auto_upd_card.setChecked(bool(self.cfg.get("maj_auto", True)))
        self._refresh_updates_card()
        self.history.set_items(core.import_history(self.out_dir()) if not self.cfg.get("history_imported")
                               else core.load_history())
        if not self.cfg.get("history_imported"):
            self.cfg["history_imported"] = True
            core.save_config(self.cfg)
        h.set_details(False)
        self._validate()

    # ---------- configuration
    def _migrate_config(self):
        """Reprend les réglages de la version Tkinter (même fichier config.json)."""
        if self.cfg.get("theme") not in ("auto", "light", "dark"):
            self.cfg["theme"] = {True: "dark", False: "light"}.get(self.cfg.get("dark"), "auto")
        self.cfg.setdefault("output", str(Path.home() / "Videos" / "Archives YouTube"))
        for key in ("last_ytdlp_update", "last_tools_update"):     # mises à jour par pip et winget (v2.0)
            self.cfg.pop(key, None)
        core.save_config(self.cfg)

    def out_dir(self):
        return self.cfg["output"]

    def _wire(self):
        b, h, s = self.bridge, self.home, self.settings
        b.log.connect(self.append)
        b.step.connect(self._on_step)
        b.ask.connect(self._on_ask)
        b.finished.connect(self._on_finished)
        b.preview.connect(self._on_preview)
        b.gpu.connect(self._on_gpu)
        b.updated.connect(self._on_updated)

        h.url_edit.textChanged.connect(self._on_text)
        h.url_edit.returnPressed.connect(self.submit)
        h.paste_btn.clicked.connect(self.paste)
        h.start_btn.clicked.connect(self.submit)
        h.cancel_btn.clicked.connect(self.cancel_current)
        h.folder_btn.clicked.connect(self.browse)
        h.open_root_btn.clicked.connect(self.open_root)
        h.gpu_badge.clicked.connect(lambda: self.switchTo(self.settings))
        h.details_btn.clicked.connect(lambda: h.set_details(not h.log_box.isVisible()))
        h.copy_btn.clicked.connect(self.copy_log)
        h.clear_log_btn.clicked.connect(h.log_box.clear)
        h.view.dropped.connect(self.set_url)

        s.folder_card.clicked.connect(self.browse)
        s.open_root_btn.clicked.connect(self.open_root)
        s.gpu_card.checkedChanged.connect(self._on_gpu_toggled)
        s.theme_box.currentIndexChanged.connect(self._on_theme_chosen)
        s.upd_card.clicked.connect(lambda: self.run_updates(force=True))
        s.auto_upd_card.checkedChanged.connect(self._on_auto_update_toggled)
        s.about_card.clicked.connect(lambda: open_path(self.log_file))

        for key in (Qt.Key_Return, Qt.Key_Enter):
            QShortcut(QKeySequence(key), self, activated=self._on_enter)
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self.cancel_current)
        QApplication.instance().applicationStateChanged.connect(self._on_app_state)

    # ---------- journal
    def append(self, msg):
        self.home.log_box.appendPlainText(msg)
        try:
            core.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
        except Exception:
            pass

    def copy_log(self):
        QApplication.clipboard().setText(self.home.log_box.toPlainText())
        self.info("success", "Journal copié", "", 2000)

    def info(self, kind, title, content="", duration=6000, widgets=()):
        bar = getattr(InfoBar, kind)(title, content, orient=Qt.Vertical if len(content) > 70 else Qt.Horizontal,
                                     isClosable=True, duration=duration, position=InfoBarPosition.BOTTOM_RIGHT,
                                     parent=self)
        bar.setMaximumWidth(self.width() - 32)
        bar.contentLabel.setWordWrap(True)
        for w in widgets:
            bar.addWidget(w)
        return bar

    # ---------- lien et aperçu
    def current_url(self):
        return self.home.url_edit.text().strip()

    def set_url(self, text):
        self.home.url_edit.setText(text.strip())
        self.home.url_edit.setFocus()
        self.activateWindow()

    def paste(self):
        self.set_url(QApplication.clipboard().text())

    def _on_text(self, *_):
        if not self.current_url():
            self.clip_seen = QApplication.clipboard().text().strip()   # pas de reprise du lien effacé
        self._validate()
        self.debounce.start()

    def _validate(self):
        h, url = self.home, self.current_url()
        ok = core.is_youtube_url(url)
        h.url_edit.setError(bool(url) and not ok)
        if not url:
            h.hint.setText("Collez ou glissez le lien d'une vidéo YouTube (Ctrl+V).")
            h.hint.setTextColor(QColor(0, 0, 0, 160), QColor(255, 255, 255, 170))
        elif ok:
            h.hint.setText("✓ Lien YouTube valide.")
            h.hint.setTextColor(QColor("#0F7B0F"), QColor("#6CCB5F"))
        else:
            h.hint.setText("Ce lien ne ressemble pas à une vidéo YouTube.")
            h.hint.setTextColor(QColor("#C42B1C"), QColor("#FF99A4"))
        h.start_btn.setEnabled(ok)
        busy = bool(self.current or self.pending)
        h.start_btn.setText("Ajouter à la file d'attente" if busy else "Lancer l'archivage")
        h.start_btn.setIcon(FIF.ADD if busy else FIF.DOWNLOAD)
        if not ok:
            h.preview.hide()
            h.preview_gap.hide()

    def _fetch_preview(self):
        url = self.current_url()
        if not core.is_youtube_url(url):
            return
        url = normalize_url(url)
        h = self.home
        h.preview.show()
        h.preview_gap.show()
        if url in self.previews:
            return self._show_preview(self.previews[url])
        h.thumb.setImage(QPixmap())
        h.thumb.setFixedSize(176, 99)
        h.pv_title.setText("Recherche de la vidéo…")
        h.pv_meta.setText("")
        h.pv_status.setText("Chargement de l'aperçu")
        h.pv_status.setTextColor(QColor(0, 0, 0, 160), QColor(255, 255, 255, 170))
        h.pv_ring.show()
        h.pv_ring.start()
        if self.updating:                    # yt-dlp peut être en cours de remplacement
            h.pv_status.setText("Aperçu après la vérification des mises à jour")
            return
        self._request_preview(url)

    def _request_preview(self, url):
        if url in self.fetching:
            return
        self.fetching.add(url)

        def job():
            try:
                self.bridge.preview.emit(url, core.fetch_metadata(url))
            except core.PipelineError as e:
                self.bridge.preview.emit(url, str(e))
            except Exception as e:
                self.bridge.preview.emit(url, f"Aperçu indisponible : {e}")
        self.preview_pool.submit(job)

    def _on_preview(self, url, data):
        self.fetching.discard(url)
        if isinstance(data, dict):
            self.previews[url] = data
            named = False
            for job in self.pending + ([self.current] if self.current else []):
                if job.url == url and job.title == url:
                    job.title, named = data["title"], True
                    if job is self.current:
                        self.home.job_title.setFullText(job.title)
            if named:
                self._refresh_queue()
        if core.is_youtube_url(self.current_url()) and normalize_url(self.current_url()) == url:
            self._show_preview(data)

    def _show_preview(self, data):
        h = self.home
        h.pv_ring.stop()
        h.pv_ring.hide()
        if isinstance(data, str):
            first, _, rest = data.partition("\n")
            h.pv_title.setText("Aperçu indisponible")
            h.pv_meta.setText(first)
            h.pv_status.setText("Vous pouvez quand même lancer l'archivage ; le détail figure dans le journal.")
            h.pv_status.setTextColor(QColor(0, 0, 0, 160), QColor(255, 255, 255, 170))
            h.thumb.setImage(QPixmap())
            return
        img = QImage.fromData(data["thumbnail"] or b"")
        h.thumb.setImage(img if not img.isNull() else QPixmap())
        h.thumb.setFixedSize(176, 99)
        h.pv_title.setText(data["title"])
        meta = [data["channel"], "en direct" if data["live"] else core.format_duration(data["duration"])]
        h.pv_meta.setText(" · ".join(x for x in meta if x))
        h.pv_status.setText("")

    def _on_app_state(self, state):
        if state == Qt.ApplicationActive:
            self.autofill()

    def autofill(self):
        """Champ vide et lien YouTube dans le presse-papiers : il est proposé directement."""
        if self.current_url() or self.closing:
            return
        text = QApplication.clipboard().text().strip()
        if not core.is_youtube_url(text):
            return
        taken = {normalize_url(j.url) for j in self.pending + ([self.current] if self.current else [])}
        if text in (self.cfg.get("last_url"), self.clip_seen) or normalize_url(text) in taken:
            return
        self.clip_seen = text
        self.home.url_edit.setText(text)
        self.home.hint.setText("✓ Lien repris automatiquement du presse-papiers.")

    # ---------- dossier
    def browse(self):
        d = QFileDialog.getExistingDirectory(self, "Choisir le dossier d'archivage", self.out_dir())
        if d:
            self.cfg["output"] = str(Path(d))
            core.save_config(self.cfg)
            self.home.folder_label.setFullText(self.out_dir())
            self.settings.folder_card.setContent(self.out_dir())

    def open_root(self):
        p = Path(self.out_dir())
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            return self.info("error", "Dossier d'archivage inaccessible", str(p))
        open_path(p)

    # ---------- file d'attente
    def _on_enter(self):
        if self.stackedWidget.currentWidget() is self.home:
            self.submit()

    def submit(self):
        url = self.current_url()
        if not core.is_youtube_url(url):
            return
        url = normalize_url(url)
        if any(normalize_url(j.url) == url for j in self.pending + ([self.current] if self.current else [])):
            return self.info("warning", "Déjà dans la file d'attente", "Cette vidéo est déjà prévue.", 3000)
        try:
            Path(self.out_dir()).mkdir(parents=True, exist_ok=True)
        except OSError:
            return self.info("error", "Dossier d'archivage inaccessible", self.out_dir())
        meta = self.previews.get(url)
        self.pending.append(Job(next(self.ids), url, meta["title"] if meta else url))
        if not meta and not self.updating:
            self._request_preview(url)        # titre affiché dans la file dès qu'il est connu
        self.cfg["last_url"] = url
        core.save_config(self.cfg)
        self.clip_seen = QApplication.clipboard().text().strip()
        self.home.url_edit.clear()
        self.home.url_edit.setFocus()
        self.start_next()
        self._refresh_queue()

    def remove_pending(self, job_id):
        self.pending = [j for j in self.pending if j.id != job_id]
        self._refresh_queue()

    def _refresh_queue(self):
        h = self.home
        while h.queue_rows.count():
            w = h.queue_rows.takeAt(0).widget()
            if w:
                w.deleteLater()
        for job in self.pending:
            h.queue_rows.addWidget(QueueRow(job, self.remove_pending, h.queue))
        n = len(self.pending)
        h.queue_title.setText(f"File d'attente · {n} vidéo" + ("s" if n > 1 else ""))
        h.queue_note.setText("Démarrage après la vérification des mises à jour." if self.updating and not self.current
                             else "Traitées l'une après l'autre.")
        h.queue.setVisible(bool(n))
        h.queue_gap.setVisible(bool(n))
        self._validate()

    def start_next(self):
        if self.current or self.updating or self.closing or not self.pending:
            return
        job = self.current = self.pending.pop(0)
        job.t0 = time.monotonic()
        use_gpu = bool(self.cfg.get("gpu", True) and self.gpu and self.gpu.get("ok"))
        h = self.home
        h.progress.show()
        h.progress_gap.show()
        h.job_title.setFullText(job.title)
        h.cancel_btn.setEnabled(True)
        h.cancel_btn.setText("Annuler")
        h.cancel_btn.show()
        h.steps.set_states(["pending"] * 6)
        h.eta_label.setText("")
        h.time_label.setText("Temps écoulé : 00:00")
        self._set_bar(None)
        h.bar.setError(False)
        h.step_detail.setFullText("Démarrage…")
        self.settings.upd_card.button.setEnabled(False)
        self.elapsed.start()
        self.append("-" * 60)
        self.append(f"Début : {job.url}")
        threading.Thread(target=self._worker, args=(job, self.out_dir(), use_gpu, self.gpu), daemon=True).start()
        self._refresh_queue()

    def _worker(self, job, out, use_gpu, gpu):
        b = self.bridge

        def ask(question):
            ev, box = threading.Event(), {}
            b.ask.emit(question, ev, box)
            ev.wait()
            return box.get("answer", False)
        try:
            res = core.run_pipeline(job.url, Path(out), use_gpu, b.log.emit,
                                    lambda text, pct=None: b.step.emit(job.id, text, pct), gpu, ask)
            b.finished.emit(job.id, "done", res)
        except core.PipelineCancelled as e:
            b.finished.emit(job.id, "cancelled", str(e))
        except core.PipelineError as e:
            b.finished.emit(job.id, "error", str(e))
        except Exception as e:
            b.log.emit(traceback.format_exc())
            b.finished.emit(job.id, "error", f"Erreur inattendue : {e}")

    def _on_ask(self, question, ev, box):
        box["answer"] = ask_yes_no(self, APP_NAME, question, "Remplacer", "Ne rien faire", default_yes=False)
        ev.set()

    def _set_bar(self, pct):
        h = self.home
        if pct is None:
            h.bar.hide()
            h.bar_busy.show()
            h.bar_busy.start()
        else:
            h.bar_busy.stop()
            h.bar_busy.hide()
            h.bar.show()
            h.bar.setValue(pct)

    def _on_step(self, job_id, text, _global_pct):
        job = self.current
        if not job or job.id != job_id:
            return
        if job.cancel_requested and not core.CANCEL.is_set():
            threading.Thread(target=core.request_cancel, daemon=True).start()   # demande arrivée trop tôt
        if core.CANCEL.is_set():
            return
        parsed = parse_step(text)
        if not parsed:
            return
        n, detail, pct, skipped = parsed
        h = self.home
        states = list(h.steps.states)
        for i in range(n - 1):
            if states[i] in ("pending", "active"):
                states[i] = "done"
        states[n - 1] = "skipped" if skipped else "active"
        h.steps.set_states(states)
        if n == 1 and detail not in ("Lecture des informations de la vidéo", "Recherche de sous-titres existants"):
            job.title = detail
            h.job_title.setFullText(detail)
            detail = "Lecture des informations de la vidéo"
        h.step_detail.setFullText(f"Étape {n}/6 · {detail}" + (f" : {pct} %" if pct is not None else ""))
        self._set_bar(pct)
        self._update_eta(job, n, pct)
        title = f"{pct} % · {STEP_NAMES[n - 1]}" if pct is not None else f"Étape {n}/6"
        self.setWindowTitle(f"{title} · {APP_NAME}")
        self.tray.setToolTip(f"{APP_NAME}\n{job.title}\n{title}")

    def _update_eta(self, job, n, pct):
        """Estimation seulement sur une étape mesurée, après assez de recul."""
        label = self.home.eta_label
        now = time.monotonic()
        if pct is None:
            job.pct_mark = None
            label.setText("")
            return
        if not job.pct_mark or job.pct_mark[0] != n or pct < job.pct_mark[2]:
            job.pct_mark = (n, now, pct)
            label.setText("")
            return
        _, t0, p0 = job.pct_mark
        if pct - p0 < 5 or now - t0 < 8 or pct >= 100:
            return
        left = (now - t0) / (pct - p0) * (100 - pct)
        label.setText("Moins d'une minute pour cette étape" if left < 60 else
                      f"Environ {round(left / 60)} min pour cette étape")

    def _tick(self):
        if self.current:
            secs = int(time.monotonic() - self.current.t0)
            self.home.time_label.setText(f"Temps écoulé : {secs // 60:02d}:{secs % 60:02d}")

    def cancel_current(self):
        job = self.current
        if not job or job.cancel_requested:
            return
        if not ask_yes_no(self, "Annuler l'archivage en cours ?", "Les fichiers incomplets seront supprimés.",
                          "Annuler l'archivage", "Continuer", default_yes=False):
            return
        if self.current is not job:
            return
        job.cancel_requested = True
        self.home.step_detail.setFullText("Annulation en cours…")
        self.home.cancel_btn.setEnabled(False)
        self.home.cancel_btn.setText("Annulation…")
        threading.Thread(target=core.request_cancel, daemon=True).start()

    def _on_finished(self, job_id, kind, data):
        job = self.current
        if not job or job.id != job_id:
            return
        self.current = None
        self.elapsed.stop()
        h = self.home
        secs = int(time.monotonic() - job.t0)
        h.time_label.setText(f"Durée totale : {secs // 60:02d}:{secs % 60:02d}")
        h.cancel_btn.hide()
        h.eta_label.setText("")
        self.setWindowTitle(APP_NAME)
        self.tray.setToolTip(APP_NAME)
        states = list(h.steps.states)
        if kind == "done":
            h.steps.set_states(["skipped" if s == "skipped" else "done" for s in states])
            self._set_bar(100)
            h.step_detail.setFullText("Terminé.")
            self.last_result = data
            entry = core.history_entry(data["folder"], data["video"], data["title"])
            self.history.set_items(core.add_to_history(entry))
            self.notify("Archivage terminé", f"{data['title']}\nCliquez pour ouvrir le dossier.")
            box = MessageBox("Archivage terminé", data["title"], self)
            box.yesButton.setText("Ouvrir le dossier")
            box.cancelButton.setText("Fermer")
            if box.exec():
                open_path(data["folder"])
        else:
            self._set_bar(0)
            h.bar.hide()
            h.bar_busy.stop()
            h.bar_busy.hide()
            if kind == "cancelled" and data == "deja_archivee":
                h.steps.set_states(["done"] + ["pending"] * 5)
                h.step_detail.setFullText("Rien n'a été modifié : la vidéo était déjà archivée.")
                self.info("info", "Rien n'a été modifié", "Cette vidéo était déjà archivée.")
            elif kind == "cancelled":
                h.steps.set_states(["cancelled" if s == "active" else s for s in states])
                h.step_detail.setFullText("Archivage annulé.")
                self.info("warning", "Archivage annulé", "Aucun fichier incomplet n'a été conservé.")
            else:
                h.steps.set_states(["error" if s == "active" else s for s in states])
                h.step_detail.setFullText("Échec.")
                self.append("ÉCHEC : " + data)
                first, _, rest = data.partition("\n")
                self.info("error", "L'archivage a échoué", first[:300] + (("\n" + rest) if rest else ""), -1)
                self.notify("L'archivage a échoué", f"{job.title}\n{first[:120]}", QSystemTrayIcon.Warning)
                h.set_details(True)
        self.settings.upd_card.button.setEnabled(not self.updating)
        if self.closing:
            return self.close_now()
        QApplication.alert(self)
        self.start_next()
        self._refresh_queue()

    def notify(self, title, text, icon=QSystemTrayIcon.Information):
        if QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages():
            self.tray.showMessage(title, text, icon, 10000)

    # ---------- mises à jour et carte graphique
    def run_updates(self, force=False):
        if self.updating or (force and self.current):
            return
        self.updating = True
        self.settings.upd_card.button.setEnabled(False)
        self.settings.upd_card.setContent("Vérification en cours…")
        self._refresh_queue()
        b = self.bridge

        def job():
            try:
                core.run_updates(self.cfg, b.log.emit, force)
            except Exception as e:
                b.log.emit(f"Mise à jour interrompue : {e}")
            try:
                b.gpu.emit(core.probe_gpu(self.cfg, b.log.emit, force))
            except Exception as e:
                b.gpu.emit({"ok": False, "reason": f"détection impossible ({e})"})
            b.updated.emit(force)
        threading.Thread(target=job, daemon=True).start()

    def _on_updated(self, force):
        self.updating = False
        self.settings.upd_card.button.setEnabled(not self.current)
        self._refresh_updates_card()
        if force:
            self.info("success", "Vérification terminée", "Les détails des mises à jour figurent dans le journal.")
        self.start_next()
        self._refresh_queue()
        self.autofill()
        if core.is_youtube_url(self.current_url()):
            self._fetch_preview()            # aperçu mis en attente pendant la vérification
        for job in self.pending:
            if job.title == job.url:
                self._request_preview(job.url)

    def _refresh_updates_card(self):
        last = core.deps.last_check_time()
        when = datetime.datetime.fromtimestamp(last).strftime("le %d/%m/%Y à %H:%M") if last else "jamais"
        v = core.tools_versions()
        self.settings.upd_card.setContent(f"yt-dlp {v['yt-dlp']} · Deno {v['deno']} · ffmpeg {v['ffmpeg']} · "
                                          f"dernière vérification {when}")

    def _on_auto_update_toggled(self, checked):
        self.cfg["maj_auto"] = bool(checked)
        core.save_config(self.cfg)

    def _on_gpu(self, data):
        self.gpu = data
        card = self.settings.gpu_card
        model = core.choose_model(data)[0]
        if data.get("ok"):
            go = round(data.get("vram_mb", 0) / 1024)
            card.setContent(f"{data['name']} · {go} Go de mémoire vidéo · Whisper {model}")
            card.setEnabled(True)
            card.setChecked(bool(self.cfg.get("gpu", True)))
            self.append(f"Carte graphique prête : {data['name']} ({go} Go), modèle {model}.")
        else:
            card.setContent(f"Indisponible ({data.get('reason', '?')}) : le processeur est utilisé, Whisper small.en")
            card.setChecked(False)
            card.setEnabled(False)
            self.append(f"Carte graphique non utilisée : {data.get('reason', '?')}.")
        self._refresh_badge()

    def _on_gpu_toggled(self, checked):
        if self.gpu and self.gpu.get("ok"):
            self.cfg["gpu"] = checked
            core.save_config(self.cfg)
        self._refresh_badge()

    def _refresh_badge(self):
        badge = self.home.gpu_badge
        if self.gpu and self.gpu.get("ok") and self.cfg.get("gpu", True):
            badge.setText(f"Carte graphique · {self.gpu['name']} · Whisper {core.choose_model(self.gpu)[0]}")
            badge.setIcon(FIF.SPEED_HIGH)
        elif self.gpu is not None:
            badge.setText("Processeur · Whisper small.en")
            badge.setIcon(FIF.SPEED_MEDIUM)

    # ---------- thème
    def _on_theme_chosen(self, index):
        self.cfg["theme"] = THEMES[index][0]
        self.cfg.pop("dark", None)
        core.save_config(self.cfg)
        setTheme(THEMES[index][2], lazy=True)

    def _on_system_theme(self):
        if self.cfg.get("theme") == "auto":
            setTheme(Theme.AUTO, lazy=True)

    def _onThemeChangedFinished(self):
        super()._onThemeChangedFinished()
        if self.isMicaEffectEnabled():          # Mica se réapplique mal du premier coup
            QTimer.singleShot(100, lambda: self.windowEffect.setMicaEffect(self.winId(), isDarkTheme()))

    # ---------- démarrage et fermeture
    def start(self):
        self.theme_listener.start()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        missing = core.check_prerequisites()
        if missing:
            msg = "Composants manquants : " + ", ".join(missing)
            self.append(msg)
            self.info("error", "Installation incomplète", msg + ". Relancez installer.bat.", -1)
        else:
            self.append("Tous les composants sont présents.")
        self.run_updates(force=False)     # n'agit que si la dernière vérification est assez ancienne
        self.autofill()

    def closeEvent(self, e):
        if self.closed:
            return super().closeEvent(e)
        e.ignore()
        if self.closing:
            return
        if self.current:
            if not ask_yes_no(self, "Un archivage est en cours",
                              "Il sera interrompu et les fichiers incomplets supprimés. Quitter quand même ?",
                              "Quitter", "Continuer l'archivage", default_yes=False):
                return
            self.closing = True
            self.pending.clear()
            self.home.step_detail.setFullText("Arrêt en cours…")
            self.current.cancel_requested = True
            threading.Thread(target=core.request_cancel, daemon=True).start()
            QTimer.singleShot(15000, self.close_now)      # sécurité si l'arrêt tarde
            return
        if self.pending and not ask_yes_no(self, "Quitter l'Archiveur YouTube FR ?",
                                           f"{len(self.pending)} vidéo(s) en file d'attente ne seront pas archivées.",
                                           "Quitter", "Rester"):
            return
        if not self.pending and not ask_yes_no(self, APP_NAME, "Quitter l'Archiveur YouTube FR ?", "Quitter", "Rester"):
            return
        self.close_now()

    def close_now(self):
        if self.closed:
            return
        self.closed = True
        self.cfg["geometry"] = bytes(self.saveGeometry().toBase64()).decode()
        core.save_config(self.cfg)
        self.theme_listener.terminate()
        self.tray.hide()
        self.preview_pool.shutdown(wait=False, cancel_futures=True)
        self.close()
        QApplication.instance().quit()


def _log_crash(*exc):
    """Sans console (pythonw), une erreur imprévue est consignée dans journal.txt."""
    try:
        core.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(core.CONFIG_DIR / "journal.txt", "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  ERREUR INTERFACE\n"
                    + "".join(traceback.format_exception(*exc)))
    except Exception:
        pass
    sys.__excepthook__(*exc)


def main():
    sys.excepthook = _log_crash
    if os.name == "nt":
        try:                                    # icône propre dans la barre des tâches (sinon celle de Python)
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ArchiveurYouTubeFR")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    cfg = core.load_config()
    theme = {"dark": Theme.DARK, "light": Theme.LIGHT}.get(
        cfg.get("theme") or {True: "dark", False: "light"}.get(cfg.get("dark")), Theme.AUTO)
    setTheme(theme)
    setThemeColor(ACCENT)
    w = MainWindow()
    w.show()
    QTimer.singleShot(0, w.start)
    return app.exec()
