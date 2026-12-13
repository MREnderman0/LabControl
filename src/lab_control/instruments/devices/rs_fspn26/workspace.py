"""Native FSPN round workflow on the shared phase-noise view."""

from pathlib import Path

from PySide6.QtCore import QTimer
from shiboken6 import isValid

from lab_control.domain.instruments import AcquisitionRequest, DeviceCommand
from lab_control.storage.recording import read_frames
from lab_control.ui.pages.device_control.phase_round import PhaseRoundView

from .settings import LABELS


def load_round(paths):
    frames = (f for path in paths for f in read_frames(Path(path)))
    frame = next(frames, None)
    if frame is None or next(frames, None) is not None:
        raise ValueError("未取得本轮唯一的有效帧")
    folder = Path(paths[0]).parent
    if folder.name == "_raw":
        folder = folder.parent
    if frame["configuration"]["paired_curves"]:
        folder = folder / f"round-{frame['sequence']:04d}"
        if not all((folder / name).is_file() for name in ("phase_noise.csv", "allan_deviation.csv")):
            raise OSError("双曲线 CSV 保存不完整")
    return frame, folder


class FspnPanel(PhaseRoundView):
    def __init__(self, controller, plot, selector):
        super().__init__(plot, LABELS)
        self.ctrl, self.selector = controller, selector
        self.busy = self.repeat = self.stopping = self.collecting = False
        self.generation = self.rounds = 0
        self.snapshot_attempted = False
        self.att_mode.currentIndexChanged.connect(self.update_actions)
        for field in self.fields.values():
            field.textEdited.connect(self.update_actions)
        self.single.clicked.connect(lambda: self.start("single"))
        self.cont.clicked.connect(lambda: self.start("continuous"))
        self.stop.clicked.connect(self.cancel)
        self.preview.clicked.connect(lambda: self.start("display"))
        self.read_button.clicked.connect(self.read_settings)
        self.apply.clicked.connect(self.apply_settings)
        self.open.clicked.connect(self.open_folder)

    def select(self, key):
        if key == self.key:
            return
        self.generation += 1
        self.key = key
        self.repeat = self.busy = self.stopping = False
        self.snapshot_attempted = False
        self.baseline = {}
        self.draw()
        if key:
            self.status.setText("准备就绪")
        self.update_actions()

    def available(self):
        state = self.ctrl.states.get(self.key, {})
        return state.get("connectionState") == "connected" and not any(
            state.get(flag) for flag in ("controlsLocked", "controlPending", "controlGroup")
        )

    def current(self, generation):
        return isValid(self) and generation == self.generation

    def update_actions(self, *_):
        idle = bool(self.key and self.available() and not self.busy)
        for button in (self.single, self.cont, self.preview, self.read_button):
            button.setEnabled(idle)
        mode_changed = self.att_mode.currentIndex() != int(not self.baseline.get("attenuation_auto", True))
        self.apply.setEnabled(
            idle
            and bool(self.baseline)
            and (mode_changed or any(f.isModified() for f in self.fields.values()))
        )
        self.att_mode.setEnabled(idle and self.baseline.get("attenuation_db") is not None)
        self.stop.setEnabled(self.busy and self.collecting and not self.stopping)
        self.open.setEnabled(self.key in self.last)
        for name, field in self.fields.items():
            allowed = self.baseline.get(name) is not None
            if name in {"rbw_percent", "xcorr"}:
                allowed &= self.baseline.get("sweep_mode", "").startswith("NORM")
            if name == "attenuation_db":
                allowed &= self.att_mode.currentIndex() == 1
            field.setEnabled(idle and allowed)
        if self.key:
            self.selector.setEnabled(not self.busy)
        if idle and self.isVisible() and not self.snapshot_attempted:
            self.snapshot_attempted = True
            QTimer.singleShot(0, self, self.read_settings)

    def finish(self, text):
        self.repeat = self.busy = self.collecting = self.stopping = False
        self.status.setText(text)
        self.update_actions()

    def fail(self, exc):
        if getattr(exc, "code", "") == "signal_missing":
            self.set_settings(
                self.baseline | {"carrier_missing": True, "carrier_hz": None, "carrier_dbm": None},
                preserve=True,
            )
        self.finish(str(exc))

    def read_settings(self):
        if self.busy or not self.key or not self.available():
            return
        self.busy = True
        generation = self.generation
        self.update_actions()
        try:
            future = self.ctrl.runtime.sessions.submit(
                self.key, "read_settings", (("phase_noise_settings",), 1)
            )

            def received(rows):
                if not self.current(generation):
                    return
                reading = rows[0]
                if not isinstance(reading.value, dict):
                    raise ValueError(reading.error or "仪器未返回参数")
                self.set_settings(reading.value, preserve=True)
                self.finish("参数已刷新")

            self.ctrl.watch(future, received, lambda e: self.fail(e) if self.current(generation) else None)
        except Exception as exc:
            self.fail(exc)

    def apply_settings(self):
        if self.busy or not self.available():
            return
        try:
            changes = {n: float(f.text()) for n, f in self.fields.items() if f.isEnabled() and f.isModified()}
            changes["attenuation_auto"] = self.att_mode.currentIndex() == 0
            changes = {k: v for k, v in changes.items() if v != self.baseline[k]}
            if not changes:
                self.set_settings(self.baseline)
                self.finish("参数已同步")
                return
            self.busy = True
            self.update_actions()
            generation = self.generation

            def applied(result):
                if not self.current(generation):
                    return
                if result.outcome != "success":
                    self.fail(result.error or "仪器未确认参数")
                    return
                self.set_settings(result.readback)
                self.finish("已应用并读回")

            self.ctrl.apply(
                self.key,
                DeviceCommand("phase_noise_settings", changes),
                applied,
                lambda exc: self.fail(exc) if self.current(generation) else None,
            )
        except Exception as exc:
            self.fail(exc)

    def start(self, mode):
        if self.busy or not self.key or not self.available():
            return
        self.repeat = mode == "continuous"
        self.rounds = 0
        self.stopping = False
        self.busy = self.collecting = True
        self.run_round(mode == "display")

    def run_round(self, display=False):
        key, gen = self.key, self.generation
        self.update_actions()
        try:
            self.ctrl.ensure_applicable(key)
            self.status.setText(
                "正在读取面板结果…" if display else f"第 {self.rounds + 1} 轮 · 等待载波与测量完成"
            )
            request = AcquisitionRequest(
                "phase_noise_display" if display else "phase_noise_round",
                initiate=not display,
                confirmed=not display,
                allow_setup=not display,
            )
            future = self.ctrl.runtime.sessions.start_acquisition(key, request, mode=self.ctrl.mode)

            def captured(paths):
                if not self.current(gen):
                    return
                if not paths:
                    self.finish("已停止" if self.stopping else "本轮未取得曲线")
                    return
                job = self.ctrl.runtime.processing.read_worker.submit(load_round, paths)
                self.ctrl.watch(
                    job,
                    lambda result: self.published(result, gen),
                    lambda exc: self.fail(exc) if self.current(gen) else None,
                )

            self.ctrl.watch(future, captured, lambda exc: self.fail(exc) if self.current(gen) else None)
        except Exception as exc:
            self.fail(exc)

    def published(self, result, generation):
        if not self.current(generation):
            return
        self.last[self.key] = result
        self.rounds += 1
        self.draw(preserve_drafts=True)
        if self.repeat and not self.stopping:
            self.run_round()
        else:
            message = (
                "已保存面板结果"
                if result[0]["configuration"]["origin"] == "display"
                else f"已完成 {self.rounds} 轮"
            )
            self.finish(("已停止 · " if self.stopping else "") + message)

    def cancel(self):
        self.stopping = True
        self.repeat = False
        self.ctrl.runtime.sessions.stop_acquisition(self.key)
        self.status.setText("正在停止，保留已完成轮次")
        self.update_actions()
