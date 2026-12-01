"""Entry point: tray, config, hotkey thread, overlay and model preloading."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
import time
from pathlib import Path

import numpy as np

from . import __version__, i18n
from .capture import Capture, ScreenGrabber
from .config import Config
from .languages import LANGUAGES
from .platform import MonitorInfo, services

log = logging.getLogger("keept")

IDLE_RELEASE_MS = int(float(os.environ.get("KEEPT_IDLE_RELEASE_S", "600")) * 1000)  # env: tests only


def load_image_bgra(path: str) -> np.ndarray:
    from PySide6.QtGui import QImage

    img = QImage(path).convertToFormat(QImage.Format_RGB32)
    if img.isNull():
        raise FileNotFoundError(path)
    arr = np.frombuffer(img.constBits(), np.uint8, img.sizeInBytes())
    return arr.reshape(img.height(), img.bytesPerLine() // 4, 4)[:, : img.width()].copy()


class KeepTApp:
    def __init__(self, qapp, args: argparse.Namespace):
        from PySide6.QtCore import QTimer

        from .engine import Engine
        from .hotkey import DEFAULT as DEFAULT_HOTKEY
        from .hotkey import Hotkey, HotkeyService
        from .overlay.overlay_window import OverlayWindow
        from .tray import Tray

        self.qapp = qapp
        self.args = args
        self.config = Config.load()
        plat = services()
        self.system_lang = plat.system_language()
        i18n.set_ui_lang(self.system_lang)
        self.installer_languages = apply_installer_languages(self.config, plat.installer_option)
        self.target = self.config.effective_target(self.system_lang)
        self.grabber = ScreenGrabber()
        self.fake_capture = load_image_bgra(args.fake_capture) if args.fake_capture else None

        self.engine = Engine()
        self.engine.preload_status.connect(self._on_preload_status)
        self._OverlayWindow = OverlayWindow
        self.overlays: dict = {}  # QScreen -> OverlayWindow (one per monitor, fixed DPI)
        for screen in qapp.screens():
            self._add_overlay(screen)
        self.overlay = self.overlays[qapp.primaryScreen()]
        qapp.screenAdded.connect(self._add_overlay)
        qapp.screenRemoved.connect(self._remove_overlay)

        from .updates import UpdateChecker

        self.updates = UpdateChecker(self.config, self.config.save)
        self.updates.update_available.connect(self._on_update_available)
        self.hotkey_ok = True
        self._hotkey_previous: str | None = None
        self.tray = Tray(self)

        # Free the models after 10 minutes without using KeepT (one single shot timer, armed
        # only after the overlay closes); the hotkey reloads them in the background.
        self._idle_timer = QTimer()
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(IDLE_RELEASE_MS)
        self._idle_timer.timeout.connect(self._release_if_idle)

        self.hotkeys = HotkeyService(plat.hotkey_backend())
        self.hotkeys.activated.connect(self.trigger)
        self.hotkeys.status.connect(self._on_hotkey_status)
        try:
            hotkey = Hotkey.parse(self.config.hotkey)
        except ValueError:
            hotkey = Hotkey.parse(DEFAULT_HOTKEY)
            self.config.hotkey = str(hotkey)
        self.hotkeys.start(hotkey)

        self._warm_up()
        first_run = not self.config.first_run_done
        if plat.is_packaged():
            # Store build: the StartupTask can also be switched in Settings > Apps > Startup,
            # so mirror its real state on every start. Updates come from the Store.
            self.config.autostart = plat.autostart_enabled()
            self.config.check_updates = False
        if first_run:
            # The installer owns the initial "start with Windows" choice; afterwards the tray
            # toggle does. Here we only mirror the real state.
            self.config.autostart = plat.autostart_enabled()
            choice = plat.installer_option("CheckUpdates")  # set by the installer, if it was used
            if choice is not None:
                self.config.check_updates = bool(choice)
            self.config.first_run_done = True
            self.config.save()
        self.prompt = None
        if not self.config.target_chosen:
            # Ask once which language to translate into; models are downloaded after the answer.
            QTimer.singleShot(600, self._ask_target)
        if self.config.target_chosen:  # on first run, wait for the answer
            # Languages chosen in the installer or the tray are wanted: fetch what is missing
            # (for example when the installer had no internet). Otherwise only load.
            download = bool(self.config.source_langs)
            QTimer.singleShot(1500, lambda: self.engine.preload(self.target, download=download,
                                                                sources=self.likely_sources()))
            QTimer.singleShot(4000, self._cleanup_old_models)
            self._idle_timer.start()
        QTimer.singleShot(2500, self._check_ocr_languages)
        QTimer.singleShot(6000, self.updates.check_if_due)  # at startup, at most once a day
        if args.open:
            QTimer.singleShot(300, self.trigger)

        if self.installer_languages and first_run:
            QTimer.singleShot(1200, lambda: self.tray.notify(
                i18n.tr("tray_ready_title"), i18n.tr("tray_ready_body", hotkey=i18n.hotkey_label(self.config.hotkey))))

    # -- overlays per monitor ----------------------------------------------------------
    def _add_overlay(self, screen) -> None:
        if screen in self.overlays:
            return
        ov = self._OverlayWindow(self.engine, self.target, services().prefers_dark(),
                                 debug_blocks=self.args.debug_blocks or self.config.debug_blocks, screen=screen)
        ov.hint_lang = self.config.last_source_lang
        ov.closed.connect(lambda ov=ov: self._on_overlay_closed(ov))
        ov.ocr_pack_missing.connect(self._on_ocr_pack_missing)
        ov.target_changed.connect(self._on_overlay_target)
        self.overlays[screen] = ov

    def _remove_overlay(self, screen) -> None:
        ov = self.overlays.pop(screen, None)
        if ov is not None:
            ov.close_overlay()
            ov.deleteLater()
            if self.overlay is ov and self.overlays:
                self.overlay = next(iter(self.overlays.values()))

    def _open_overlay(self):
        return next((o for o in self.overlays.values() if o.is_open()), None)

    # -- startup helpers -------------------------------------------------------------
    def _warm_up(self) -> None:
        """Pay one off initialisation costs now instead of on the first hotkey."""
        t0 = time.perf_counter()
        try:
            m = services().monitor_at_cursor()
            self.grabber.grab(MonitorInfo(m.device, m.left, m.top, 8, 8, m.scale))
        except Exception as exc:  # noqa: BLE001
            log.warning("Capture warm up failed: %s", exc)
        self.engine.warm_up(self.config.last_source_lang)
        try:
            for ov in self.overlays.values():
                ov.warm_up()
        except Exception as exc:  # noqa: BLE001
            log.warning("Overlay warm up failed: %s", exc)
        log.info("Warm up done in %.0f ms", (time.perf_counter() - t0) * 1000)

    def _ask_target(self) -> None:
        from .onboarding import LanguagePrompt

        self.prompt = LanguagePrompt(services().prefers_dark(), self.target,
                                     hint=i18n.tr("onboard_hotkey", hotkey=i18n.hotkey_label(self.config.hotkey)))
        self.prompt.chosen.connect(self._on_target_chosen)
        self.prompt.hint_clicked.connect(self.tray.change_hotkey)
        self.prompt.show_at_bottom()

    def _on_target_chosen(self, code: str) -> None:
        self.config.target_chosen = True
        self.config.target_lang = code
        self.config.save()
        self.target = code
        for ov in self.overlays.values():
            ov.target = code
        self.engine.preload(code, download=True, sources=self.likely_sources())
        self.prompt.confirm(i18n.tr("onboard_done", hotkey=i18n.hotkey_label(self.config.hotkey)))
        log.info("First run: target language %s chosen", code)

    def _check_ocr_languages(self) -> None:
        if self.config.ocr_warning_shown:
            return
        try:
            from .ocr import backend

            available = backend().available_languages()
        except Exception as exc:  # noqa: BLE001
            log.error("Cannot query OCR languages: %s", exc)
            available = []
        log.info("OCR languages available: %s", available)
        # Missing packs for single languages are reported when text in them is translated;
        # at startup only warn when Windows cannot read any supported language at all.
        if available:
            return
        tag = LANGUAGES.get(self.system_lang, LANGUAGES["en"]).ocr_tag
        self.tray.notify(i18n.tr("ocr_missing_title"),
                         i18n.tr("ocr_missing_body", langs=i18n.lang_name(self.system_lang), tag=tag), warning=True)
        self.config.ocr_warning_shown = True
        self.config.save()

    def _on_ocr_pack_missing(self, lang: str) -> None:
        if lang in self.config.ocr_warned:
            return
        info = LANGUAGES.get(lang)
        if info is None:
            return
        self.tray.notify(i18n.tr("ocr_missing_title"),
                         i18n.tr("ocr_missing_one", lang=info.native, tag=info.ocr_tag), warning=True)
        self.config.ocr_warned.append(lang)
        self.config.save()
        log.info("Reported missing OCR pack for %s", lang)

    def likely_sources(self) -> list[str]:
        """Languages the user translates from: the ones chosen in the installer or in the tray
        "Languages" window; without a choice, the last one seen, the Windows one and English."""
        chosen = [c for c in self.config.source_langs if c in LANGUAGES and c != self.target]
        if chosen:
            return chosen
        out = []
        for code in (self.config.last_source_lang, self.system_lang, "en"):
            if code in LANGUAGES and code != self.target and code not in out:
                out.append(code)
        return out

    # -- actions ---------------------------------------------------------------------
    def trigger(self, t_hotkey: float | None = None) -> None:
        current = self._open_overlay()
        if current is not None:
            current.close_overlay()
            return
        t0 = t_hotkey or time.perf_counter()
        self._idle_timer.stop()
        # Start reloading released models right away, in parallel with capture and OCR.
        self.engine.reload_models(self.target, self.likely_sources())
        try:
            capture = self._capture()
        except Exception:  # noqa: BLE001
            log.exception("Capture failed")
            self.tray.notify("KeepT", i18n.tr("err_capture"), warning=True)
            return
        log.info("Captured %dx%d in %.0f ms", capture.width, capture.height, (time.perf_counter() - t0) * 1000)
        screen = self._OverlayWindow._screen_for(capture.monitor)
        if screen is not None and screen not in self.overlays:
            self._add_overlay(screen)
        ov = self.overlays.get(screen, self.overlay)
        ov.pill.set_theme(services().prefers_dark())
        ov.target = self.target
        self.overlay = ov
        ov.open(capture, t0)

    def _capture(self) -> Capture:
        if time.perf_counter() - self._OverlayWindow.last_closed < 0.5:
            # An overlay was just closed: let DWM compose a frame without it before capturing.
            services().wait_for_composition()
            services().wait_for_composition()
        if self.fake_capture is not None:
            m = services().monitor_at_cursor()
            h, w = self.fake_capture.shape[:2]
            return Capture(MonitorInfo(m.device, m.left, m.top, w, h, m.scale), self.fake_capture)
        return self.grabber.grab_cursor_monitor()

    def set_target(self, code: str) -> None:
        self.config.target_lang = code
        self.config.save()
        self.target = self.config.effective_target(self.system_lang)
        for ov in self.overlays.values():
            ov.target = self.target
        # Choosing a target downloads (once) the models for the languages the user usually reads.
        self.engine.preload(self.target, download=True, sources=self.likely_sources())

    def _on_overlay_target(self, code: str) -> None:
        self.config.target_lang = code
        self.target = code
        for ov in self.overlays.values():
            ov.target = code
        self.engine.preload(code, download=True, sources=self.likely_sources())
        self.config.save()

    def set_hotkey(self, text: str) -> None:
        from .hotkey import Hotkey

        try:
            hk = Hotkey.parse(text)
        except ValueError:
            return
        old = self.config.hotkey
        if str(hk) == old and self.hotkey_ok:
            return
        # Check first, so a combination owned by another app never leaves KeepT without one.
        if not services().hotkey_available(hk):
            if self.hotkey_ok:
                msg = i18n.tr("hotkey_taken_kept", new=i18n.hotkey_label(str(hk)), old=i18n.hotkey_label(old))
            else:
                msg = i18n.tr("hotkey_busy", hotkey=i18n.hotkey_label(str(hk)))
            self.tray.notify("KeepT", msg, warning=True)
            log.info("Hotkey %s refused: taken by another app", hk)
            return
        self._hotkey_previous = old
        self.config.hotkey = str(hk)
        self.config.hotkey_chosen = True
        self.config.save()
        self.hotkeys.set_hotkey(hk)
        self.tray.update_tooltip()

    def set_autostart(self, enabled: bool) -> None:
        services().set_autostart(enabled)
        # The Store build cannot re-enable a startup task the user turned off in Settings.
        self.config.autostart = services().autostart_enabled() if services().is_packaged() else enabled
        self.config.save()

    def set_languages(self, target: str, sources: list[str]) -> None:
        """Choice from the tray "Languages" window: download what is missing in the background
        (progress in the tray tooltip, a notice when done) and delete models no longer needed."""
        from .translate import setup_plan

        store = self.engine.translator.store
        self.config.source_langs = list(sources)
        self._languages_pending = bool(setup_plan.missing_pairs(store, target, sources))
        for pair in setup_plan.unneeded_installed(store, target, sources):
            self.delete_model(*pair)
        self.set_target(target)  # saves the config and downloads what is missing
        log.info("Languages chosen in the tray: %s -> %s", ",".join(sources), target)

    def delete_model(self, src: str, tgt: str) -> None:
        self.engine.translator.unload(src, tgt)
        self.engine.translator.store.delete(src, tgt)

    def _on_hotkey_status(self, ok: bool, text: str) -> None:
        from .hotkey import Hotkey

        from .hotkey import FALLBACK

        previous, self._hotkey_previous = self._hotkey_previous, None
        if ok:
            self.hotkey_ok = True
            log.info("Shortcut active: %s", text)
        elif not self.config.hotkey_chosen and text != FALLBACK:
            # The default (F1) could not be registered: use Ctrl+Alt+T and say so clearly.
            log.warning("Default shortcut %s unavailable, falling back to %s", text, FALLBACK)
            self.tray.notify("KeepT", i18n.tr("hotkey_fallback", hotkey=i18n.hotkey_label(text),
                                              fallback=i18n.hotkey_label(FALLBACK)), warning=True)
            self.config.hotkey = FALLBACK
            self.config.hotkey_chosen = True  # settled: do not retry F1 (and warn) on every start
            self.config.save()
            self.hotkeys.set_hotkey(Hotkey.parse(FALLBACK))
        elif previous and previous != text:
            # Lost a race with another app between the check and the registration: go back.
            self.tray.notify("KeepT", i18n.tr("hotkey_taken_kept", new=i18n.hotkey_label(text),
                                              old=i18n.hotkey_label(previous)), warning=True)
            self.config.hotkey = previous
            self.config.save()
            self.hotkeys.set_hotkey(Hotkey.parse(previous))
        else:
            self.hotkey_ok = False
            self.tray.notify("KeepT", i18n.tr("hotkey_busy", hotkey=i18n.hotkey_label(text)), warning=True)
        self.tray.update_tooltip()

    def _on_preload_status(self, pair: str, fraction: float) -> None:
        if fraction < 0:
            self.tray.update_tooltip("")
            if getattr(self, "_languages_pending", False):
                self._languages_pending = False
                self.tray.notify(i18n.tr("languages_done_title"), i18n.tr("languages_done_body"))
        else:
            self.tray.update_tooltip(i18n.tr("downloading", pct=int(fraction * 100)))

    def _cleanup_old_models(self) -> None:
        """Remove model folders that are not OPUS-MT models of the catalog (older Argos ones)."""
        import shutil
        import threading

        store = self.engine.translator.store

        def run():
            if not store.root.exists():
                return
            for d in store.root.iterdir():
                if d.is_dir() and not d.name.startswith(".") and "_" in d.name:
                    src, _, tgt = d.name.partition("_")
                    if store.get(src, tgt) is None and store.download_progress(src, tgt) is None:
                        shutil.rmtree(d, ignore_errors=True)
                        log.info("Removed obsolete model folder %s", d.name)

        threading.Thread(target=run, name="keept-cleanup", daemon=True).start()

    def _release_if_idle(self) -> None:
        if self._open_overlay() is None:
            self.engine.release_models()

    def _on_update_available(self, release) -> None:
        self.tray.notify(i18n.tr("update_title"), i18n.tr("update_body", version=release.version),
                         url=release.page_url)

    def set_check_updates(self, enabled: bool) -> None:
        self.config.check_updates = enabled
        self.config.save()
        if enabled:
            self.updates.check_if_due()

    def _on_overlay_closed(self, ov) -> None:
        self._idle_timer.start()
        self.updates.check_if_due()  # long running sessions: still at most once a day
        for other in self.overlays.values():
            other.hint_lang = ov.hint_lang
        if ov.hint_lang != self.config.last_source_lang:
            self.config.last_source_lang = ov.hint_lang
            self.config.save()

    def quit(self) -> None:
        for ov in self.overlays.values():
            ov.close_overlay()
        self.hotkeys.stop()
        self.engine.shutdown()
        self.tray.hide()
        self.qapp.quit()


def selftest(image: str, target: str | None, out: str | None) -> int:
    """Headless check of the whole pipeline (OCR + language detection + translation) on an
    image or, with "screen", on the monitor under the cursor. Used to verify packaged builds."""
    import json

    from PySide6.QtGui import QGuiApplication

    from .ocr import backend
    from .ocr.pipeline import low_confidence, read_screen
    from .translate.translator import Translator

    app = QGuiApplication(sys.argv[:1])  # noqa: F841 - QImage needs it
    report: dict = {"python": sys.version.split()[0], "frozen": bool(getattr(sys, "frozen", False))}
    try:
        t0 = time.perf_counter()
        bgra = ScreenGrabber().grab_cursor_monitor().bgra if image == "screen" else load_image_bgra(image)
        report["ocr_languages"] = backend().available_languages()
        text = read_screen(backend(), bgra, "en")
        report["ocr_ms"] = round((time.perf_counter() - t0) * 1000)
        tgt = target or Config.load().effective_target(services().system_language())
        tr = Translator()
        blocks = [b for b in text.blocks if b.lang != tgt]
        t1 = time.perf_counter()
        for src in sorted({b.lang for b in blocks}):
            tr.prepare(src, tgt)
        report["model_load_ms"] = round((time.perf_counter() - t1) * 1000)
        t2 = time.perf_counter()
        results = []
        from .translate import protect

        names = protect.screen_names(b.text for b in text.blocks)  # as the overlay does
        report["low_confidence_blocks"] = sum(1 for b in blocks if low_confidence(b))
        for b in blocks:
            if low_confidence(b):
                continue
            tb = time.perf_counter()
            out_text = tr.translate([b.text], b.lang, tgt, names=names)[0]
            results.append({"src": b.lang, "text": b.text, "translation": out_text,
                            "ms": round((time.perf_counter() - tb) * 1000)})
        report["translate_ms_total"] = round((time.perf_counter() - t2) * 1000)
        report["target"] = tgt
        report["blocks"] = results
        report["ok"] = bool(results) and all(r["translation"] for r in results)
        tr.unload_all()
        from .ocr import release as release_ocr

        release_ocr()
    except Exception as exc:  # noqa: BLE001
        log.exception("Selftest failed")
        report["ok"] = False
        report["error"] = repr(exc)
    data = json.dumps(report, ensure_ascii=False, indent=1)
    log.info("Selftest report: %s", data)
    if out:
        Path(out).write_text(data, encoding="utf-8")
    return 0 if report.get("ok") else 1


def _single_instance(qapp, on_message) -> bool:
    """Return False if another KeepT is already running (it is asked to open the overlay)."""
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    name = f"KeepT-{getpass.getuser()}"
    sock = QLocalSocket()
    sock.connectToServer(name)
    if sock.waitForConnected(150):
        sock.write(b"open")
        sock.flush()
        sock.waitForBytesWritten(300)
        return False
    QLocalServer.removeServer(name)
    server = QLocalServer(qapp)
    server.listen(name)

    def on_conn():
        conn = server.nextPendingConnection()
        conn.readyRead.connect(lambda: (conn.readAll(), on_message()))

    server.newConnection.connect(on_conn)
    qapp._keept_server = server  # keep alive
    return True


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="KeepT")
    ap.add_argument("--debug", action="store_true", help="verbose logging")
    ap.add_argument("--debug-blocks", action="store_true", help="draw detected OCR blocks")
    ap.add_argument("--fake-capture", metavar="PNG", help="use an image instead of the screen (testing)")
    ap.add_argument("--open", action="store_true", help="open the overlay right after start")
    ap.add_argument("--autostart", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--selftest", metavar="PNG|screen", help="run OCR and translation once and exit")
    ap.add_argument("--target", help="target language for --selftest")
    ap.add_argument("--selftest-out", metavar="JSON", help="write the --selftest report here")
    args, _ = ap.parse_known_args(argv)
    return args


def apply_installer_languages(config, read_option) -> bool:
    """Apply the languages chosen in the installer ("Translate into" and the source languages),
    once per installation: the installer writes a new stamp every time it runs."""
    from .languages import CODES

    stamp = read_option("LanguagesStamp")
    target = read_option("TargetLang")
    if not stamp or str(stamp) == config.installer_stamp or target not in CODES:
        return False
    sources = [c for c in str(read_option("SourceLangs") or "").split(",") if c in CODES]
    config.target_lang = target
    config.target_chosen = True  # no welcome question: the installer already asked
    config.source_langs = sources
    config.installer_stamp = str(stamp)
    config.save()
    log.info("Languages from the installer: %s -> %s", ",".join(sources), target)
    return True


def install_model_cli(zip_path: str, src: str, tgt: str) -> int:
    from .paths import setup_logging
    from .translate.models import ModelError, ModelStore

    setup_logging(False)
    try:
        ModelStore().install_package(Path(zip_path), src, tgt)
    except (ModelError, OSError) as exc:
        log.error("Installer model %s->%s not installed: %s", src, tgt, exc)
        return 1
    log.info("Installer model %s->%s installed", src, tgt)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--version"]:
        if sys.stdout is not None:  # the windowed build may have no console
            print(__version__)
        return 0
    if argv[:1] == ["--convert-model"] and len(argv) >= 3:
        # Child process used to convert a downloaded model (see translate.models.convert_marian).
        from .translate.models import run_converter

        return run_converter(argv[1], argv[2])
    if argv[:1] == ["--install-model"] and len(argv) >= 4:
        # Used by the installer: unpack a model package it downloaded (verified again here).
        return install_model_cli(argv[1], argv[2], argv[3])
    args = parse_args(argv)
    services().init_process()
    from .paths import setup_logging

    log_file = setup_logging(args.debug)
    log.info("KeepT %s starting (Python %s), log at %s", __version__, sys.version.split()[0], log_file)

    if Config.load().low_memory:
        import os

        # Keep MKL but do not pre-pack weights: much less committed memory, ~20 % slower.
        # Must be set before ctranslate2 is first used.
        os.environ["CT2_PACKED_GEMM"] = "0"

    if args.selftest:
        return selftest(args.selftest, args.target, args.selftest_out)

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    qapp = QApplication(sys.argv[:1])
    qapp.setApplicationName("KeepT")
    qapp.setQuitOnLastWindowClosed(False)

    holder: dict[str, KeepTApp] = {}
    if not _single_instance(qapp, lambda: holder["app"].trigger() if "app" in holder else None):
        log.info("KeepT already running, asked it to open the overlay")
        return 0
    from .icon import app_icon

    qapp.setWindowIcon(app_icon())
    holder["app"] = KeepTApp(qapp, args)
    return qapp.exec()


if __name__ == "__main__":
    raise SystemExit(main())
