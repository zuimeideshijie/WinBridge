"""WinBridge main window."""

import os
import threading
from pathlib import Path
from PyQt5.QtCore import Qt, QSize, QTimer, QThread, pyqtSignal
from PyQt5.QtGui import QIcon, QFont, QPixmap
from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QListWidget, QListWidgetItem,
    QStackedWidget, QFrame, QStatusBar, QProgressBar,
    QApplication, QFileDialog, QMessageBox, QMenuBar,
    QAction, QActionGroup, QSizePolicy, QSpacerItem,
    QProgressDialog,
)
from ..core.config import Config
from ..core.bottle import (Bottle, BottleManager, environment_key,
                           environment_label, windows_version_label)
from ..core.wine import Wine
from ..core.download import ComponentManager, COMPONENT_MAP
from ..core.theme import ThemeManager
from ..core.wine_runtimes import WineRuntimeManager
from .bottle_detail import BottleDetailWidget
from .dialogs import (CreateBottleDialog, FirstRunDialog, TaskManagerDialog,
                      WineManagerDialog, WineUpdateDialog)

# Fonts and the .NET runtime cover the text rendering / launcher failures
# that make a fresh bottle look broken, so they are checked on startup.
REQUIRED_COMPONENTS = ("corefonts", "cjkfonts", "allfonts", "dotnet48")


def components_to_ask(bottle, force: bool = False) -> list:
    """Missing required components worth asking about right now.

    Answering the startup prompt records those components on the bottle, so a
    half-finished install no longer drags the dialog back on every start.
    `force` — 「工具 → 检查缺失组件」 — ignores that record.
    """
    declined = set() if force else set(bottle.declined_components)
    return [name for name in REQUIRED_COMPONENTS
            if name not in bottle.installed_components
            and name not in declined]

# Environment → chip role (label text comes from core.bottle)
ENV_CHIP_ROLES = {
    "gaming": "chipGaming",
    "office": "chipOffice",
    "custom": "chipCustom",
}


class BottleListItem(QWidget):
    """A single bottle row in the sidebar."""

    def __init__(self, bottle: Bottle, parent=None):
        super().__init__(parent)
        self.bottle = bottle
        self.setObjectName("bottleItem")
        self.setup_ui()

    def setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(9)

        icon_label = QLabel()
        icon_label.setObjectName("avatar")
        icon_label.setFixedSize(30, 30)
        icon_label.setAlignment(Qt.AlignCenter)
        icon_label.setText(self.bottle.name[0].upper() if self.bottle.name else "?")
        layout.addWidget(icon_label)

        info_layout = QVBoxLayout()
        info_layout.setSpacing(1)

        name_label = QLabel(self.bottle.name)
        name_label.setObjectName("itemName")
        name_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        info_layout.addWidget(name_label)

        details_text = " · ".join([
            self.bottle.arch.replace("win", "Win"),
            windows_version_label(self.bottle.windows_version),
        ])
        detail_label = QLabel(details_text)
        detail_label.setObjectName("itemDetail")
        detail_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        info_layout.addWidget(detail_label)

        layout.addLayout(info_layout, 1)

        env_label = QLabel(environment_label(self.bottle.environment))
        env_label.setObjectName(ENV_CHIP_ROLES.get(environment_key(self.bottle.environment), "chipNeutral"))
        env_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(env_label)


class MainWindow(QMainWindow):
    """Main application window."""

    def __init__(self, config: Config = None, theme_manager: ThemeManager = None):
        super().__init__()
        self.config = config or Config()
        self.theme_manager = theme_manager or ThemeManager()
        self.bottle_manager = BottleManager(self.config)
        self.wine = Wine(self.config.wine_path)
        self.component_manager = ComponentManager(self.config)

        self.setWindowTitle("WinBridge")
        self.setMinimumSize(1000, 680)
        self.resize(1200, 780)

        self.setup_ui()
        self.setup_menu()
        self.load_bottles()

        if self.config.is_first_run:
            QTimer.singleShot(500, self.show_first_run)
        else:
            QTimer.singleShot(1000, self.check_components_completeness)

        # Check Wine version after startup
        QTimer.singleShot(2000, self.check_wine_version)

    def setup_ui(self):
        """Setup the main window UI."""
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # === Header ===
        header = QFrame()
        header.setFixedHeight(46)
        header.setObjectName("appHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 0, 12, 0)
        header_layout.setSpacing(10)

        # App icon + title
        title_label = QLabel("WinBridge")
        title_label.setObjectName("appTitle")
        header_layout.addWidget(title_label)

        header_layout.addStretch()

        # Wine version badge
        wine_ver = QLabel(self.wine.version)
        wine_ver.setObjectName("chipNeutral")
        header_layout.addWidget(wine_ver)

        main_layout.addWidget(header)

        # === Content area ===
        content = QWidget()
        content_layout = QHBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        # === Sidebar ===
        sidebar = QFrame()
        sidebar.setFixedWidth(232)
        sidebar.setObjectName("appSidebar")
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)

        # Sidebar header
        sidebar_header = QWidget()
        sidebar_header.setObjectName("sidebarHeader")
        sh_layout = QVBoxLayout(sidebar_header)
        sh_layout.setContentsMargins(14, 12, 14, 10)

        bottles_label = QLabel("我的容器")
        bottles_label.setObjectName("sectionLabel")
        sh_layout.addWidget(bottles_label)

        sidebar_layout.addWidget(sidebar_header)

        # Bottle list
        self.bottle_list = QListWidget()
        self.bottle_list.setObjectName("sidebarList")
        self.bottle_list.setFrameShape(QFrame.NoFrame)
        self.bottle_list.setSpacing(1)
        self.bottle_list.setContentsMargins(6, 6, 6, 6)
        self.bottle_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.bottle_list.itemClicked.connect(self.on_bottle_selected)
        sidebar_layout.addWidget(self.bottle_list, 1)

        # Sidebar bottom buttons
        sidebar_bottom = QWidget()
        sidebar_bottom.setObjectName("sidebarBottom")
        sb_layout = QVBoxLayout(sidebar_bottom)
        sb_layout.setContentsMargins(10, 10, 10, 10)
        sb_layout.setSpacing(6)

        btn_create = QPushButton("新建容器")
        btn_create.setObjectName("btnPrimary")
        btn_create.clicked.connect(self.show_create_dialog)
        sb_layout.addWidget(btn_create)

        btn_import = QPushButton("导入容器")
        btn_import.setObjectName("btnDefault")
        btn_import.clicked.connect(self.import_bottle)
        sb_layout.addWidget(btn_import)

        sidebar_layout.addWidget(sidebar_bottom)

        content_layout.addWidget(sidebar)

        # === Main content area ===
        self.stack = QStackedWidget()

        # Welcome page
        self.welcome_page = self._create_welcome_page()
        self.stack.addWidget(self.welcome_page)

        # Bottle detail page
        self.detail_page = BottleDetailWidget(self.config)
        self.detail_page.bottle_deleted.connect(self.on_bottle_deleted)
        self.detail_page.bottle_updated.connect(self.on_bottle_updated)
        self.stack.addWidget(self.detail_page)

        self.stack.setCurrentWidget(self.welcome_page)
        content_layout.addWidget(self.stack, 1)

        main_layout.addWidget(content, 1)

        # Status bar
        self.status_bar = QStatusBar()
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("progressLabeled")
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setVisible(False)
        self.cancel_base_btn = QPushButton("取消")
        self.cancel_base_btn.setObjectName("btnDefault")
        self.cancel_base_btn.setToolTip("取消正在下载的基础组件")
        self.cancel_base_btn.setVisible(False)
        self.cancel_base_btn.clicked.connect(self.cancel_base_download)
        self.status_bar.addPermanentWidget(self.cancel_base_btn)
        self.status_bar.addPermanentWidget(self.progress_bar)
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪")

    def _create_welcome_page(self) -> QWidget:
        """Create the welcome/landing page."""
        page = QWidget()
        page.setObjectName("welcomePage")
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignCenter)

        # Welcome card
        card = QFrame()
        card.setObjectName("welcomeCard")
        card.setFixedWidth(420)
        card_layout = QVBoxLayout(card)
        card_layout.setAlignment(Qt.AlignCenter)
        card_layout.setSpacing(10)
        card_layout.setContentsMargins(40, 40, 40, 40)

        logo = QPixmap(str(Path(__file__).parent.parent / "resources" / "logo.png"))
        logo = logo.scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        icon = QLabel()
        icon.setPixmap(logo)
        icon.setAlignment(Qt.AlignCenter)
        icon.setFixedSize(64, 64)
        card_layout.addWidget(icon)

        title = QLabel("WinBridge")
        title.setObjectName("pageTitle")
        title.setAlignment(Qt.AlignCenter)
        card_layout.addWidget(title)

        desc = QLabel("Wine 容器管理器\n为 Windows 应用准备独立的运行环境")
        desc.setObjectName("muted")
        desc.setAlignment(Qt.AlignCenter)
        desc.setWordWrap(True)
        card_layout.addWidget(desc)

        card_layout.addSpacing(12)

        btn_new = QPushButton("新建容器")
        btn_new.setObjectName("btnPrimary")
        btn_new.setFixedWidth(160)
        btn_new.clicked.connect(self.show_create_dialog)
        card_layout.addWidget(btn_new, 0, Qt.AlignCenter)

        layout.addWidget(card, 0, Qt.AlignCenter)
        return page

    def setup_menu(self):
        """Setup the menu bar."""
        menubar = self.menuBar()

        # File menu
        file_menu = menubar.addMenu("文件(&F)")
        create_action = QAction("新建容器", self)
        create_action.triggered.connect(self.show_create_dialog)
        file_menu.addAction(create_action)

        import_action = QAction("导入容器", self)
        import_action.triggered.connect(self.import_bottle)
        file_menu.addAction(import_action)

        file_menu.addSeparator()
        download_action = QAction("下载组件文件（不安装）", self)
        download_action.setToolTip("只把组件文件取回本机缓存，不碰任何容器")
        download_action.triggered.connect(self.prefetch_base_files)
        file_menu.addAction(download_action)

        file_menu.addSeparator()
        quit_action = QAction("退出", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        # Tools menu
        tools_menu = menubar.addMenu("工具(&T)")
        taskmgr_action = QAction("任务管理器", self)
        taskmgr_action.triggered.connect(self.open_task_manager)
        tools_menu.addAction(taskmgr_action)

        install_wine_action = QAction("Wine 版本管理…", self)
        install_wine_action.triggered.connect(self.open_wine_manager)
        tools_menu.addAction(install_wine_action)

        tools_menu.addSeparator()
        cfg_action = QAction("Wine 配置 (winecfg)", self)
        cfg_action.triggered.connect(self.open_winecfg)
        tools_menu.addAction(cfg_action)

        reg_action = QAction("注册表编辑器 (regedit)", self)
        reg_action.triggered.connect(self.open_regedit)
        tools_menu.addAction(reg_action)

        tools_menu.addSeparator()
        missing_action = QAction("检查缺失组件", self)
        missing_action.setToolTip(
            "重新询问要安装哪些缺失的组件（即使之前选过不再提示）")
        missing_action.triggered.connect(
            lambda: self.check_components_completeness(force=True))
        tools_menu.addAction(missing_action)

        sandbox_action = QAction("编译沙箱运行时…", self)
        sandbox_action.setToolTip(
            "构建并安装 flatpak 沙箱运行时（需要 flatpak，约 1~3 分钟）")
        sandbox_action.triggered.connect(self.build_sandbox_runtime)
        tools_menu.addAction(sandbox_action)

        tools_menu.addSeparator()
        kill_action = QAction("终止所有 Wine 进程", self)
        kill_action.triggered.connect(self.kill_wine)
        tools_menu.addAction(kill_action)

        # View menu — light / dark / follow system
        view_menu = menubar.addMenu("视图(&V)")
        self.theme_group = QActionGroup(self)
        self.theme_group.setExclusive(True)

        self.theme_actions = {}
        for mode, label in (("system", "跟随系统"), ("light", "明色模式"), ("dark", "暗色模式")):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(self.theme_manager.mode == mode)
            action.triggered.connect(lambda _checked, m=mode: self.switch_theme(m))
            self.theme_group.addAction(action)
            view_menu.addAction(action)
            self.theme_actions[mode] = action

        # Help menu
        help_menu = menubar.addMenu("帮助(&H)")
        about_action = QAction("关于 WinBridge", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def load_bottles(self):
        """Load bottles into the list."""
        self.bottle_list.clear()
        bottles = self.bottle_manager.list_bottles()

        if not bottles:
            self.stack.setCurrentWidget(self.welcome_page)

        for bottle in bottles:
            item = QListWidgetItem()
            widget = BottleListItem(bottle)
            item.setSizeHint(QSize(0, 52))
            item.setData(Qt.UserRole, bottle.name)
            self.bottle_list.addItem(item)
            self.bottle_list.setItemWidget(item, widget)

        # Row widths follow the sidebar; apply once the layout has settled
        QTimer.singleShot(0, self._resize_bottle_rows)

    def _resize_bottle_rows(self):
        """Keep sidebar rows exactly as wide as the list viewport."""
        width = max(self.bottle_list.viewport().width() - 4, 80)
        for i in range(self.bottle_list.count()):
            item = self.bottle_list.item(i)
            if item.sizeHint().width() != width:
                item.setSizeHint(QSize(width, 52))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "bottle_list"):
            self._resize_bottle_rows()

    def on_bottle_selected(self, item):
        """Handle bottle selection from the list."""
        name = item.data(Qt.UserRole)
        bottle = self.bottle_manager.get_bottle(name)
        if bottle:
            self.detail_page.load_bottle(bottle)
            self.stack.setCurrentWidget(self.detail_page)
            self.status_bar.showMessage(f"当前容器: {name}")

    def on_bottle_deleted(self, name: str):
        """Handle bottle deletion."""
        self.load_bottles()
        self.status_bar.showMessage(f"容器 '{name}' 已删除")

    def on_bottle_updated(self, name: str):
        """Handle bottle update."""
        self.load_bottles()
        # Re-select the bottle
        for i in range(self.bottle_list.count()):
            item = self.bottle_list.item(i)
            if item.data(Qt.UserRole) == name:
                self.bottle_list.setCurrentItem(item)
                break

    def show_create_dialog(self):
        """Show the create bottle dialog."""
        dialog = CreateBottleDialog(self.config, self)
        if dialog.exec_():
            name = dialog.bottle_name.text().strip()
            arch = "win64" if dialog.arch_64.isChecked() else "win32"
            env = dialog.environment_combo.currentData() or "custom"
            win_ver = (dialog.windows_version_combo.currentData()
                       or dialog.windows_version_combo.currentText())
            desc = dialog.description.toPlainText().strip()
            wine_path = dialog.get_wine_path()
            sandbox = dialog.get_sandbox()

            preinstall = dialog.get_preinstall() and sandbox == "host"

            # Building a prefix runs wineboot and injects fonts (tens of
            # seconds); doing that on the GUI thread made the whole window
            # freeze with no hint at all. Show a busy dialog and do the work
            # in a worker.
            progress = QProgressDialog(
                "正在创建容器…\n首次创建会初始化 Wine 前缀并注入字体，"
                "通常需要几十秒。", "", 0, 0, self)
            progress.setWindowTitle("创建容器")
            progress.setWindowModality(Qt.WindowModal)
            progress.setCancelButton(None)
            progress.setMinimumWidth(380)
            progress.show()
            self.status_bar.showMessage(f"正在创建容器 '{name}'...")

            class CreateThread(QThread):
                done = pyqtSignal(object, bool, str)

                def __init__(self, manager, kwargs):
                    super().__init__()
                    self.manager = manager
                    self.kwargs = kwargs

                def run(self):
                    try:
                        bottle, from_template = self.manager.create_or_clone(
                            **self.kwargs)
                        error = ""
                    except Exception as exc:  # noqa: BLE001 - shown in a dialog
                        bottle, from_template, error = None, False, str(exc)
                    self.done.emit(bottle, from_template, error)

            def finished(bottle, from_template, error):
                progress.close()
                if bottle is None:
                    if not wine_path or not Path(wine_path).exists():
                        QMessageBox.warning(
                            self, "创建失败",
                            "没有可用的 Wine：系统未安装 Wine，所选路径也不存在。\n"
                            "请先在「工具 → Wine 版本管理」下载一个运行时再创建容器。")
                    elif (self.config.bottles_dir / name).exists():
                        QMessageBox.warning(self, "创建失败",
                                            f"容器 '{name}' 已存在。")
                    else:
                        QMessageBox.warning(
                            self, "创建失败",
                            f"容器 '{name}' 创建失败。\n{error or '详情见终端输出。'}")
                    self.status_bar.showMessage("创建容器失败")
                    return
                # A prefix built by a Wine without its i386 half is born
                # broken: 64-bit programs run, everything 32-bit fails later
                # with c0000135. Say so before spending 15 minutes preinstalling
                # components into it.
                state = bottle.wine.prefix_32bit_state(str(bottle.path))
                if state in ("no_wine32", "broken_prefix"):
                    reason = ("所选 Wine 不带 32 位（i386）组件"
                              if state == "no_wine32"
                              else "这个前缀里的 syswow64 只有几个文件")
                    QMessageBox.warning(
                        self, "32 位支持不完整",
                        f"容器「{bottle.name}」已建好，但{reason}，"
                        "32 位程序和 .NET / VC++ 安装会以 error c0000135 失败。\n\n"
                        "到该容器「组件」页可用「补齐 32 位支持」或"
                        "「修复 32 位半边」一键处理。")
                if preinstall and not from_template:
                    self.start_bottle_prep(bottle)
                elif from_template:
                    self.status_bar.showMessage(
                        f"容器 '{name}' 已由基础模板创建（自带运行库与字体）")
                else:
                    self.status_bar.showMessage(f"容器 '{name}' 创建成功")
                self.load_bottles()
                for i in range(self.bottle_list.count()):
                    item = self.bottle_list.item(i)
                    if item.data(Qt.UserRole) == bottle.name:
                        self.bottle_list.setCurrentItem(item)
                        self.on_bottle_selected(item)
                        break

            self._create_thread = CreateThread(self.bottle_manager, dict(
                name=name, arch=arch, environment=env,
                windows_version=win_ver, description=desc,
                wine_path=wine_path, sandbox=sandbox,
                preinstall=preinstall,
            ))
            self._create_thread.done.connect(finished)
            self._create_thread.start()

    def import_bottle(self):
        """Import an existing Wine prefix."""
        path = QFileDialog.getExistingDirectory(self, "选择 Wine 前缀目录")
        if path:
            path_obj = Path(path)
            if (path_obj / "user.reg").exists():
                name = path_obj.name
                dest = self.config.bottles_dir / name
                if dest.exists():
                    QMessageBox.warning(self, "导入失败", "同名容器已存在。")
                    return
                import shutil
                shutil.copytree(str(path_obj), str(dest))
                bottle = Bottle(str(dest), config=self.config)
                bottle._save_meta()
                self.load_bottles()
                self.status_bar.showMessage(f"容器 '{name}' 导入成功")
            else:
                QMessageBox.warning(self, "导入失败",
                                    "所选目录不是有效的 Wine 前缀。")

    def open_winecfg(self):
        """Open winecfg for the currently selected bottle."""
        current = self.bottle_list.currentItem()
        if current:
            name = current.data(Qt.UserRole)
            bottle = self.bottle_manager.get_bottle(name)
            if bottle:
                # The bottle's own runner, never the global default: a second
                # Wine version on the same prefix starts a second wineserver,
                # and a sandboxed bottle then hangs waiting for it.
                bottle.wine.run(str(bottle.path), "winecfg", wait=False)
                self.status_bar.showMessage(f"已打开 winecfg: {name}")

    def open_regedit(self):
        """Open regedit for the currently selected bottle."""
        current = self.bottle_list.currentItem()
        if current:
            name = current.data(Qt.UserRole)
            bottle = self.bottle_manager.get_bottle(name)
            if bottle:
                bottle.wine.run(str(bottle.path), "regedit", wait=False)
                self.status_bar.showMessage(f"已打开 regedit: {name}")

    def kill_wine(self):
        """Kill all Wine processes."""
        self.wine.kill()
        self.status_bar.showMessage("已终止所有 Wine 进程")

    def open_task_manager(self):
        """Open the Windows-style Task Manager."""
        name = None
        current = self.bottle_list.currentItem()
        if current:
            name = current.data(Qt.UserRole)
        bottle = self.bottle_manager.get_bottle(name) if name else None
        bottle_path = str(bottle.path) if bottle else None
        wine = bottle.wine if bottle else self.wine
        dialog = TaskManagerDialog(wine, bottle_path, self)
        dialog.show()

    def open_wine_manager(self):
        """Manage (install / delete) Wine runtimes from the mirror chain."""
        dialog = WineManagerDialog(self.config, self)
        dialog.exec_()
        if dialog.changed:
            self.detail_page.refresh_wine_versions()
            self.status_bar.showMessage("Wine 运行时列表已更新")

    def show_first_run(self):
        """Show first run dialog."""
        dialog = FirstRunDialog(self.config, self)
        if dialog.exec_():
            self.config.mark_first_run_done()
            if dialog.download_base:
                self.prefetch_base_files()
            if dialog.build_sandbox:
                self.build_sandbox_runtime()

    def check_components_completeness(self, force: bool = False):
        """Prompt only when the current bottle lacks fonts or .NET Framework.

        The old check fired whenever fewer than three components of *any*
        kind were recorded, which both missed real gaps (a bottle with three
        unrelated components) and nagged about bottles that already had the
        important ones.

        Answering the prompt once is final: the components asked about are
        recorded on the bottle, so a half-finished install no longer brings
        the dialog back on every start. 「工具 → 检查缺失组件」 (force=True)
        is the way to ask again on purpose.
        """
        current = self.bottle_list.currentItem()
        name = current.data(Qt.UserRole) if current else ""
        bottle = (self.bottle_manager.get_bottle(name) if name
                  else None)
        if bottle is None:
            bottles = self.bottle_manager.list_bottles()
            bottle = bottles[0] if bottles else None
        if bottle is None:
            return

        needed = components_to_ask(bottle, force)
        if not needed:
            return

        labels = "、".join(COMPONENT_MAP.get(component, {}).get("label",
                                                               component)
                          for component in needed)
        if bottle.sandbox == "flatpak":
            # winetricks/cabextract live on the host; the sandbox runtime has
            # no toolchain and installing here would spawn a second
            # wineserver, so explain instead of starting four failed jobs.
            QMessageBox.information(
                self, "组件检测",
                f"容器「{bottle.name}」缺少：{labels}\n\n"
                "该容器运行在 flatpak 沙箱中，组件需要在容器「运行环境」"
                "切换到「宿主机」后安装，装完可以再切回沙箱。")
            bottle.decline_components(needed)
            return

        reply = QMessageBox.question(
            self, "组件检测",
            f"容器「{bottle.name}」缺少：{labels}\n\n"
            "是否现在安装这些组件？\n"
            "（.NET Framework 4.8 安装时间较长，可稍后继续使用其他功能）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes
        )
        # Asked once, answered once — install or not, do not nag again.
        bottle.decline_components(needed)
        if reply == QMessageBox.Yes:
            self.install_missing_components([(bottle, needed)])

    def install_missing_components(self, missing: list):
        """Install the recommended components for each listed bottle."""
        from PyQt5.QtCore import QThread, pyqtSignal

        tasks = []
        for bottle, names in missing:
            for name in names:
                info = COMPONENT_MAP.get(name)
                if info:
                    tasks.append((bottle, name, info))
        if not tasks:
            return

        class MissingInstallThread(QThread):
            progress = pyqtSignal(int, int)
            status = pyqtSignal(str)
            finished_sig = pyqtSignal(bool, bool)   # ok, cancelled

            def __init__(self, manager, tasks, cancel_event):
                super().__init__()
                self._manager = manager
                self._tasks = tasks
                self._cancel_event = cancel_event
                self._failed = []
                self._cancelled = False

            def run(self):
                total = len(self._tasks)
                for index, (bottle, name, info) in enumerate(self._tasks):
                    if self._cancel_event.is_set():
                        self._cancelled = True
                        break
                    self.progress.emit(int(index * 100 / total), 100)
                    self.status.emit(
                        f"正在为「{bottle.name}」安装 {info['label']}...")

                    def on_progress(value, _total, message=None):
                        self.progress.emit(value, _total)
                        if message:
                            self.status.emit(message)

                    ok, error_log, overrides, files = self._manager.install(
                        name, str(bottle.path), on_progress,
                        cancel_event=self._cancel_event)
                    if ok:
                        bottle.add_component(name)
                        bottle.set_component_record(
                            name, files or [], overrides or {})
                        for dll, mode in (overrides or {}).items():
                            bottle.set_dll_override(dll, mode)
                        self.status.emit(
                            f"「{bottle.name}」的 {info['label']} 安装完成")
                    elif self._cancel_event.is_set():
                        self._cancelled = True
                        break
                    else:
                        self._failed.append(f"{bottle.name}/{name}")
                        self.status.emit(
                            f"{info['label']} 安装失败: "
                            f"{(error_log or '无详细输出')[:120]}")
                if not self._cancelled:
                    self.progress.emit(100, 100)
                self.finished_sig.emit(not self._failed, self._cancelled)

        self._base_cancel_event = threading.Event()
        self._missing_thread = MissingInstallThread(
            self.component_manager, tasks, self._base_cancel_event)
        self._missing_thread.progress.connect(self.progress_bar.setValue)
        self._missing_thread.status.connect(self.status_bar.showMessage)
        self._missing_thread.finished_sig.connect(
            self.on_missing_components_finished)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.cancel_base_btn.setEnabled(True)
        self.cancel_base_btn.setVisible(True)
        self._missing_thread.start()

    def on_missing_components_finished(self, ok: bool, cancelled: bool):
        self.progress_bar.setVisible(False)
        self.cancel_base_btn.setVisible(False)
        self.cancel_base_btn.setEnabled(True)
        if self.detail_page.current_bottle:
            self.detail_page.refresh_components()
        if cancelled:
            self.status_bar.showMessage("已取消组件安装")
        elif ok:
            self.status_bar.showMessage("推荐组件安装完成")
        else:
            self.status_bar.showMessage("部分推荐组件安装失败，可在容器组件页重试")

    def prefetch_base_files(self):
        """Fetch component archives into the local cache — no bottle needed.

        First run used to install these straight into whichever bottle was
        selected: it required a bottle to exist, nagged to pick one, and could
        fill a container the user never chose. Downloading is all first run can
        honestly do on its own; installing stays on the bottle's 组件 page.
        """
        from PyQt5.QtCore import QThread, pyqtSignal

        names = ComponentManager.base_components()
        manager = self.component_manager

        class PrefetchThread(QThread):
            progress = pyqtSignal(int, int)
            status = pyqtSignal(str)
            # [(label, ok, message)]
            finished_sig = pyqtSignal(list)

            def __init__(self, manager, names, cancel_event):
                super().__init__()
                self._manager = manager
                self._names = names
                self._cancel_event = cancel_event

            def run(self):
                results = []
                total = len(self._names)
                for index, name in enumerate(self._names):
                    if self._cancel_event.is_set():
                        break
                    label = COMPONENT_MAP.get(name, {}).get("label", name)

                    def on_progress(value, _total, message=None):
                        self.progress.emit(
                            int((index + (value or 0) / 100) * 100 / total), 100)
                        if message:
                            self.status.emit(f"{label}: {message}")

                    ok, message = self._manager.prefetch(
                        name, on_progress, self._cancel_event)
                    results.append((label, ok, message))
                    if self._cancel_event.is_set():
                        break
                self.progress.emit(100, 100)
                self.finished_sig.emit(results)

        self._base_cancel_event = threading.Event()
        self._prefetch_thread = PrefetchThread(manager, names,
                                               self._base_cancel_event)
        self._prefetch_thread.progress.connect(self.progress_bar.setValue)
        self._prefetch_thread.status.connect(self.status_bar.showMessage)
        self._prefetch_thread.finished_sig.connect(self.on_prefetch_finished)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.cancel_base_btn.setVisible(True)
        self.status_bar.showMessage("正在下载组件文件到本机缓存（不安装）…")
        self._prefetch_thread.start()

    def on_prefetch_finished(self, results: list):
        """Summarise the cache download; failures stay retryable."""
        self.progress_bar.setVisible(False)
        self.cancel_base_btn.setVisible(False)
        self.cancel_base_btn.setEnabled(True)
        if not results:
            self.status_bar.showMessage("已取消下载")
            return
        failed = [(label, message) for label, ok, message in results if not ok]
        deferred = [label for label, ok, message in results
                    if ok and "winetricks" in message]
        ready = len(results) - len(failed) - len(deferred)
        summary = f"组件文件已缓存 {ready} 项"
        if deferred:
            summary += f"，{'、'.join(deferred)} 将在安装时由 winetricks 下载"
        if failed:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("部分组件下载失败")
            box.setText(summary)
            box.setInformativeText("；".join(
                f"{label}: {message[:80]}" for label, message in failed))
            box.setStandardButtons(QMessageBox.Ok)
            box.exec_()
            self.status_bar.showMessage("部分组件文件下载失败，可重试")
        else:
            self.status_bar.showMessage(summary + "，可在容器「组件」页安装", 8000)

    def build_sandbox_runtime(self):
        """Build and install the flatpak sandbox runtime off the GUI thread."""
        from PyQt5.QtCore import QThread, pyqtSignal
        from ..core import sandbox

        if not sandbox.flatpak_installed():
            QMessageBox.warning(
                self, "无法编译沙箱运行时",
                "未安装 flatpak。先装 flatpak（Debian/Ubuntu："
                "sudo apt install flatpak），再执行本操作。")
            return
        reply = QMessageBox.question(
            self, "编译沙箱运行时",
            "这会构建并安装一个很小的 flatpak 应用作为沙箱运行时"
            "（缺 32 位图形扩展时还会顺带装它们），耗时约 1~3 分钟。\n\n"
            "确定现在执行吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return

        class SandboxThread(QThread):
            status = pyqtSignal(str)
            finished_sig = pyqtSignal(bool, str)

            def __init__(self, cancel_event):
                super().__init__()
                self._cancel_event = cancel_event

            def run(self):
                ok, message = sandbox.build_runtime(
                    progress_callback=self.status.emit,
                    cancel_event=self._cancel_event)
                self.finished_sig.emit(ok, message)

        self._base_cancel_event = threading.Event()
        self._sandbox_thread = SandboxThread(self._base_cancel_event)
        self._sandbox_thread.status.connect(self.status_bar.showMessage)
        self._sandbox_thread.finished_sig.connect(
            self.on_sandbox_build_finished)
        # The build reports lines, not percentages: a busy bar is honest.
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(True)
        self.cancel_base_btn.setVisible(True)
        self.status_bar.showMessage("正在编译沙箱运行时…")
        self._sandbox_thread.start()

    def on_sandbox_build_finished(self, ok: bool, message: str):
        """Report the sandbox build and restore the bar's range."""
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        self.cancel_base_btn.setVisible(False)
        self.cancel_base_btn.setEnabled(True)
        if ok:
            QMessageBox.information(
                self, "沙箱运行时已就绪",
                "沙箱运行时已安装。新建容器时选「flatpak 沙箱」即可使用；"
                "宿主图形栈跑不动的老游戏走这条路。")
            self.status_bar.showMessage("沙箱运行时已安装")
        else:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("编译沙箱运行时失败")
            box.setText(message or "构建失败")
            box.exec_()
            self.status_bar.showMessage("沙箱运行时编译失败")

    def start_bottle_prep(self, bottle):
        """Install the default components into a fresh bottle, then template it."""
        class PrepThread(QThread):
            progress = pyqtSignal(int, int)
            status = pyqtSignal(str)
            finished_prep = pyqtSignal(list)

            def __init__(self, manager, bottle, cancel_event):
                super().__init__()
                self.manager = manager
                self.bottle = bottle
                self.cancel_event = cancel_event

            def run(self):
                def on_progress(value, total, message=None):
                    self.progress.emit(value, total)
                    if message:
                        self.status.emit(message)
                failures = self.manager.install_default_components(
                    self.bottle, on_progress, self.cancel_event)
                saved = None
                if not self.cancel_event.is_set():
                    saved = self.manager.save_template(self.bottle)
                self.finished_prep.emit([failures, saved])

        self._prep_cancel_event = threading.Event()
        self._prep_thread = PrepThread(self.bottle_manager, bottle,
                                       self._prep_cancel_event)
        self._prep_thread.progress.connect(self.progress_bar.setValue)
        self._prep_thread.status.connect(self.status_bar.showMessage)
        self._prep_thread.finished_prep.connect(
            lambda result: self.on_bottle_prep_finished(bottle, result))
        self.progress_bar.setVisible(True)
        self.cancel_base_btn.setEnabled(True)
        self.cancel_base_btn.setVisible(True)
        self.status_bar.showMessage(
            "正在为容器预装运行库与字体（首次约 10~20 分钟，之后新建容器直接复制）…")
        self._prep_thread.start()

    def on_bottle_prep_finished(self, bottle, result):
        """Report the pre-install result and refresh the bottle list."""
        failures, template = result if len(result) == 2 else (result, None)
        self.progress_bar.setVisible(False)
        self.cancel_base_btn.setVisible(False)
        self.cancel_base_btn.setEnabled(True)
        self.load_bottles()
        if failures:
            names = "、".join(name for name, _error in failures)
            self.status_bar.showMessage(f"预装未全部成功：{names}")
            QMessageBox.warning(
                self, "预装未完成",
                f"以下组件安装失败：{names}\n"
                "可在容器「组件」页单独重试。")
            return
        message = f"容器 '{bottle.name}' 已预装运行库与字体"
        if template:
            message += "，并已存为基础模板（以后新建容器直接复制）"
        self.status_bar.showMessage(message)

    def cancel_base_download(self):
        """Ask the running bulk job (cache download, install or build) to stop."""
        for attr in ("_base_cancel_event", "_prep_cancel_event"):
            event = getattr(self, attr, None)
            if event and not event.is_set():
                event.set()
        self.cancel_base_btn.setEnabled(False)
        self.status_bar.showMessage("正在取消...")

    def show_about(self):
        """Show about dialog."""
        from PyQt5.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton

        dialog = QDialog(self)
        dialog.setWindowTitle("关于 WinBridge")
        dialog.setFixedWidth(420)

        layout = QVBoxLayout(dialog)
        layout.setSpacing(6)
        layout.setContentsMargins(28, 24, 28, 20)

        logo_pix = QPixmap(str(Path(__file__).parent.parent / "resources" / "logo.png"))
        logo_pix = logo_pix.scaled(48, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        logo_label = QLabel()
        logo_label.setPixmap(logo_pix)
        logo_label.setAlignment(Qt.AlignCenter)
        logo_label.setFixedSize(56, 56)
        layout.addWidget(logo_label, 0, Qt.AlignHCenter)

        title = QLabel("WinBridge")
        title.setObjectName("pageTitle")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        version = QLabel("版本 1.3.10 · Wine 容器管理器")
        version.setObjectName("muted")
        version.setAlignment(Qt.AlignCenter)
        layout.addWidget(version)

        layout.addSpacing(12)

        info = QLabel(
            f"Wine 版本　{self.wine.version}\n"
            f"容器目录　{self.config.bottles_dir}"
        )
        info.setObjectName("regInfo")
        info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(info)

        layout.addSpacing(12)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)

        btn_check = QPushButton("检查 Wine 更新")
        btn_check.setObjectName("btnDefault")
        btn_check.clicked.connect(lambda: (dialog.accept(), self.check_wine_version()))
        btn_layout.addWidget(btn_check)

        btn_manual = QPushButton("用户手册")
        btn_manual.setObjectName("btnDefault")
        btn_manual.clicked.connect(lambda: self._open_user_manual(dialog))
        btn_layout.addWidget(btn_manual)

        btn_layout.addStretch()

        btn_ok = QPushButton("确定")
        btn_ok.setObjectName("btnPrimary")
        btn_ok.setMinimumWidth(80)
        btn_ok.clicked.connect(dialog.accept)
        btn_layout.addWidget(btn_ok)

        layout.addLayout(btn_layout)
        dialog.exec_()

    def _open_user_manual(self, dialog):
        """Open the user manual."""
        import webbrowser
        dialog.accept()
        webbrowser.open("https://gitcode.com/2503_90323139/WinBridge.git")

    def switch_theme(self, mode: str):
        """Switch the application theme."""
        from main import apply_theme
        self.theme_manager.set_mode(mode)
        apply_theme(QApplication.instance(), self.theme_manager)
        action = getattr(self, "theme_actions", {}).get(mode)
        if action:
            action.setChecked(True)
        # Status colours inside tables come from the palette, so refresh them
        self.detail_page.theme = self.theme_manager
        if self.detail_page.current_bottle:
            self.detail_page.refresh_components()
        self.status_bar.showMessage(f"主题：{self.theme_manager.palette['name']}")

    def check_wine_version(self):
        """Check installed Wine runners for newer upstream releases.

        Runs in a background thread: each installed runner needs one GitHub
        API query. Nothing pops up when there is no runner installed or when
        everything is already current.
        """
        running = getattr(self, "_update_check_thread", None)
        if running and running.isRunning():
            return
        self.status_bar.showMessage("正在检查 Wine 运行时更新...")
        manager = WineRuntimeManager(self.config)

        class UpdateCheckThread(QThread):
            finished_sig = pyqtSignal(list)

            def __init__(self, manager):
                super().__init__()
                self._manager = manager

            def run(self):
                try:
                    updates = self._manager.check_updates()
                except Exception:  # noqa: BLE001 - offline must not break startup
                    updates = []
                self.finished_sig.emit(updates)

        self._update_check_thread = UpdateCheckThread(manager)
        self._update_check_thread.finished_sig.connect(
            self._on_wine_updates_checked)
        self._update_check_thread.start()

    def _on_wine_updates_checked(self, updates: list):
        if not updates:
            self.status_bar.showMessage("Wine 运行时已是最新")
            return
        summary = "、".join(
            f"{item['label']} {item['latest_version']}" for item in updates)
        self.status_bar.showMessage(f"Wine 运行时可更新：{summary}")
        dialog = WineUpdateDialog(self.config, updates, self)
        dialog.exec_()
        if dialog.changed:
            # Updating replaces the old runner directory and repoints every
            # bottle that used it, so the sidebar has to be rebuilt too.
            self.load_bottles()
            self.detail_page.refresh_wine_versions()
            self.status_bar.showMessage("Wine 运行时已更新")