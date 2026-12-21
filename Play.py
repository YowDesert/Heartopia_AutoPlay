#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MIDI AutoPlay — 完整版
PySide6 / Qt6

功能：
- 內建鋼琴、豎琴、小提琴及可儲存的自訂樂器（MIDI 0–127）
- MIDI 資料夾掃描
- 多選加入播放清單
- 播放清單拖曳排序
- 右鍵選單：播放 / 加入 / 移除
- 播放 / 停止 / 上一首 / 下一首
- 播放模式：
    1. 播放一次
    2. 循環單曲
    3. 播放清單
    4. 循環播放清單
- 播放速度 50% ~ 200%
- 手動 Transpose
- Auto Transpose
- Velocity Threshold
- 播放前 MIDI 分析
- 進度條 / 時間 / BPM / 音符數 / 音域 / 可映射率
- MIDI 按鍵重疊 ref-count，避免重複音符造成提早放鍵
- 深色 / 淺色主題
- 記住設定、資料夾、視窗大小、播放清單
- 匯入 MIDI（複製到目前資料夾）
- 支援 .mid / .midi

安裝：
    pip install PySide6 mido pynput

執行：
    python Play2.py
"""

import json
import os
import shutil
import sys
import threading
import time
from collections import Counter
from uuid import uuid4
from pathlib import Path
from time import perf_counter

import mido
from pynput.keyboard import Controller, KeyCode

from PySide6.QtCore import Qt, QObject, Signal, Slot, QThread, QSettings, QTimer, QSize
from PySide6.QtGui import QFont, QPalette, QColor, QAction, QPainter, QLinearGradient
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget,
    QVBoxLayout, QHBoxLayout, QGridLayout,
    QGroupBox, QLabel, QLineEdit, QPushButton,
    QFileDialog, QMessageBox, QSplitter,
    QListWidget, QListWidgetItem, QAbstractItemView,
    QCheckBox, QSpinBox, QDoubleSpinBox,
    QPlainTextEdit, QStatusBar,
    QStyle, QSizePolicy, QProgressBar, QComboBox, QMenu,
    QToolButton, QSlider, QFrame, QScrollArea, QDialog
)


# ============================================================
# 你的 MIDI → 鍵盤對照表
# ============================================================
PIANO_TO_KEY = {
    60: 'q', 61: '2', 62: 'w', 63: '3', 64: 'e', 65: 'r',
    66: '5', 67: 't', 68: '6', 69: 'y', 70: '7', 71: 'u', 72: 'i',

    48: 'z', 49: 's', 50: 'x', 51: 'd', 52: 'c', 53: 'v',
    54: 'g', 55: 'b', 56: 'h', 57: 'n', 58: 'j', 59: 'm',

    36: ',', 37: 'l', 38: '.', 39: ';', 40: '/', 41: 'o',
    42: '0', 43: 'p', 44: '-', 45: '[', 46: '=', 47: ']',
}

# 三排 Do 沿用鋼琴的 MIDI 36、48、60，最右側 I 是再高八度的 Do。
HARP_TO_KEY = {
    60: 'q', 62: 'w', 64: 'e', 65: 'r', 67: 't', 69: 'y', 71: 'u', 72: 'i',
    48: 'a', 50: 's', 52: 'd', 53: 'f', 55: 'g', 57: 'h', 59: 'j',
    36: 'z', 38: 'x', 40: 'c', 41: 'v', 43: 'b', 45: 'n', 47: 'm',
}

# 小提琴由左至右、由上至下，中音 Do 至高兩個八度的 Do。
VIOLIN_TO_KEY = {
    48: 'y', 50: 'u', 52: 'i', 53: 'o', 55: 'p',
    57: 'h', 59: 'j', 60: 'k', 62: 'l', 64: ';',
    65: 'n', 67: 'm', 69: ',', 71: '.', 72: '/',
}

INSTRUMENTS = {
    "piano": ("鋼琴", PIANO_TO_KEY),
    "harp": ("豎琴", HARP_TO_KEY),
    "violin": ("小提琴", VIOLIN_TO_KEY),
}
DEFAULT_INSTRUMENT = "piano"
SUPPORTED_EXT = (".mid", ".midi")
CUSTOM_STORE = "custom_instruments_v1"
KEY_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789`-=[]\\;',./ "
PITCHES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
SYLLABLES = ("Do", "", "Re", "", "Mi", "Fa", "", "Sol", "", "La", "", "Si")


def read_custom_instruments(store):
    raw = json.loads(store.value(CUSTOM_STORE, "{}", type=str))
    if not isinstance(raw, dict):
        raise ValueError("樂器清單格式錯誤")
    result = {}
    for ident, item in raw.items():
        if (not ident.startswith("custom_") or not isinstance(item, dict)
                or not isinstance(item.get("name"), str) or not item["name"].strip()
                or not isinstance(item.get("keys"), dict) or not item["keys"]):
            raise ValueError("樂器資料不完整")
        mapping = {}
        for note, key in item["keys"].items():
            if (not note.isdecimal() or not 0 <= int(note) <= 127
                    or not isinstance(key, str) or len(key) != 1 or key not in KEY_CHARS):
                raise ValueError("音符或按鍵無效")
            mapping[int(note)] = key
        result[ident] = (item["name"], mapping)
    return result


# ============================================================
# MIDI 工具
# ============================================================
def is_midi_file(path: str) -> bool:
    return str(path).lower().endswith(SUPPORTED_EXT)


def format_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def keycode_from_char(ch: str) -> KeyCode:
    return KeyCode.from_char(ch)


def build_timed_events(mid: "mido.MidiFile"):
    """
    將 MIDI 合併成單一時間序列。
    每個元素： (絕對秒數, msg)
    支援 set_tempo 動態變化。
    """
    ticks_per_beat = mid.ticks_per_beat
    tempo = 500000  # 120 BPM
    events = []
    abs_sec = 0.0

    merged = mido.merge_tracks(mid.tracks)

    for msg in merged:
        dt_ticks = msg.time
        if dt_ticks:
            abs_sec += mido.tick2second(dt_ticks, ticks_per_beat, tempo)

        events.append((abs_sec, msg))

        if msg.type == "set_tempo":
            tempo = msg.tempo

    return events


def extract_note_on_notes(timed):
    notes = []
    for _, msg in timed:
        if msg.type == "note_on" and int(getattr(msg, "velocity", 0)) > 0:
            notes.append(int(msg.note))
    return notes


def pick_best_transpose(timed, mapping, candidates=None):
    notes = extract_note_on_notes(timed)

    if not notes:
        return 0, 0, 0, 0.0

    total = len(notes)

    # 小提琴與自訂樂器的音域不一定分成三排。同樣可彈時保留原調，
    # 不強迫把旋律往鋼琴的高音區移動。
    if mapping is not PIANO_TO_KEY and mapping is not HARP_TO_KEY:
        if candidates is None:
            candidates = range(-48, 49) if mapping is VIOLIN_TO_KEY else range(-127, 128)
        counts = Counter(notes)
        scores = (
            (sum(count for n, count in counts.items() if n + tr in mapping), -abs(tr), tr)
            for tr in candidates
        )
        hit, _, tr = max(scores, default=(0, 0, 0))
        return tr, hit, total, hit / total

    if candidates is None:
        candidates = range(-48, 49)

    # 用音高分布粗略判斷低音 / 主旋律區
    sorted_notes = sorted(notes)

    melody_threshold = sorted_notes[int(len(sorted_notes) * 0.70)]
    bass_threshold = sorted_notes[int(len(sorted_notes) * 0.30)]

    best_tr = 0
    best_rank = (-1, float("-inf"))
    best_hit = 0

    for tr in candidates:
        score = 0.0
        hit = 0

        for note in notes:
            mapped = note + tr

            playable = mapped in mapping

            if playable:
                hit += 1
                score += 1.0

            # ----------------------------
            # 高音 / 主旋律
            # ----------------------------
            if note >= melody_threshold:

                if not playable:
                    # 主旋律掉出去非常嚴重
                    score -= 10.0

                elif mapped >= 60:
                    # 主旋律留在上方
                    score += 4.0

                elif mapped >= 48:
                    # 還可以接受
                    score += 1.0

                else:
                    # 主旋律掉到低音區
                    score -= 5.0

            # ----------------------------
            # Bass
            # ----------------------------
            elif note <= bass_threshold:

                if playable:
                    if mapped < 60:
                        score += 1.0
                else:
                    # Bass 掉一些可以接受
                    score -= 1.5

        # 相同分數時盡量不要移調太遠
        score -= abs(tr) * 0.02

        # 豎琴沒有半音鍵，先減少漏音，再比較旋律與低音的位置。
        rank = (hit if mapping is HARP_TO_KEY else 0, score)
        if rank > best_rank:
            best_rank = rank
            best_tr = tr
            best_hit = hit

    rate = best_hit / total

    return best_tr, best_hit, total, rate

def midi_bpm(mid: "mido.MidiFile"):
    """
    找第一個有效 tempo。
    沒有則 120 BPM。
    """
    for track in mid.tracks:
        for msg in track:
            if msg.type == "set_tempo":
                try:
                    return 60_000_000 / msg.tempo
                except Exception:
                    pass
    return 120.0


def midi_metadata(path: str, mapping=PIANO_TO_KEY):
    """
    回傳播放前分析資訊。
    """
    mid = mido.MidiFile(path)
    timed = build_timed_events(mid)
    notes = extract_note_on_notes(timed)

    min_note = min(notes) if notes else None
    max_note = max(notes) if notes else None

    playable = sum(n in mapping for n in notes)
    playable_rate = playable / len(notes) if notes else 0.0

    auto_tr, hit, total, hit_rate = pick_best_transpose(timed, mapping)

    return {
        "path": path,
        "name": os.path.basename(path),
        "duration": float(mid.length),
        "tracks": len(mid.tracks),
        "ticks_per_beat": int(mid.ticks_per_beat),
        "bpm": float(midi_bpm(mid)),
        "notes": len(notes),
        "min_note": min_note,
        "max_note": max_note,
        "playable": playable,
        "playable_rate": playable_rate,
        "auto_transpose": auto_tr,
        "auto_hit": hit,
        "auto_total": total,
        "auto_rate": hit_rate,
        "timed": timed,
        "midi": mid,
    }


def unique_dest_path(folder: str, filename: str) -> str:
    base, ext = os.path.splitext(filename)
    dest = os.path.join(folder, filename)

    if not os.path.exists(dest):
        return dest

    i = 1
    while True:
        candidate = os.path.join(folder, f"{base} ({i}){ext}")
        if not os.path.exists(candidate):
            return candidate
        i += 1


# ============================================================
# Worker
# ============================================================
class PlayWorker(QObject):
    log = Signal(str)
    status = Signal(str)
    finished = Signal()

    select_folder_index = Signal(int)
    select_playlist_index = Signal(int)

    song_started = Signal(dict)
    song_progress = Signal(float, float, float)   # progress, elapsed, total
    song_finished = Signal()

    def __init__(
        self,
        *,
        mode: str,
        play_list: list[str],
        start_index: int,
        settings: dict
    ):
        super().__init__()
        self.mode = mode
        self.play_list = list(play_list)
        self.idx = int(start_index)
        self.settings = dict(settings)
        instrument = self.settings.get("instrument", DEFAULT_INSTRUMENT)
        if instrument in INSTRUMENTS:
            _, self.mapping = INSTRUMENTS[instrument]
        else:
            self.mapping = dict(self.settings["custom_mapping"])

        self.stop_event = threading.Event()

        # navigation request: -1 previous, +1 next
        self.nav_lock = threading.Lock()
        self.nav_request = 0

        self.kb = Controller()

        # key -> active MIDI note count
        self.key_refcount: dict[str, int] = {}

    # -------------------------
    # external thread-safe API
    # -------------------------
    def stop(self):
        self.stop_event.set()

    def request_nav(self, delta: int):
        with self.nav_lock:
            self.nav_request = int(delta)

    def _consume_nav_request(self):
        with self.nav_lock:
            value = self.nav_request
            self.nav_request = 0
            return value

    # -------------------------
    # key release
    # -------------------------
    def _release_all(self):
        for key in list(self.key_refcount.keys()):
            try:
                self.kb.release(keycode_from_char(key))
            except Exception:
                pass
        self.key_refcount.clear()

    def _press_key(self, key: str):
        count = self.key_refcount.get(key, 0)
        if count == 0:
            self.kb.press(keycode_from_char(key))
        self.key_refcount[key] = count + 1

    def _release_key(self, key: str):
        count = self.key_refcount.get(key, 0)

        if count <= 1:
            try:
                self.kb.release(keycode_from_char(key))
            finally:
                self.key_refcount.pop(key, None)
        else:
            self.key_refcount[key] = count - 1

    # -------------------------
    # precise wait
    # -------------------------
    def _wait_until(self, target_time, speed: float) -> str:
        """
        回傳：
          "ok"
          "stop"
          "next"
          "prev"
        """
        while True:
            if self.stop_event.is_set():
                return "stop"

            nav = self._consume_nav_request()
            if nav > 0:
                return "next"
            if nav < 0:
                return "prev"

            now = perf_counter()
            wait = target_time - now

            if wait <= 0:
                return "ok"

            # speed 已經在 target_time 形成前處理，因此這裡只精準等待。
            # 長等待使用 sleep，短等待使用更密集輪詢。
            if wait > 0.008:
                time.sleep(min(wait - 0.003, 0.02))
            else:
                time.sleep(min(wait, 0.001))

    # -------------------------
    # play one
    # -------------------------
    def _play_one(self, path: str) -> str:
        """
        回傳：
          "finished"
          "stopped"
          "next"
          "prev"
        """
        try:
            info = midi_metadata(path, self.mapping)
            timed = info["timed"]
        except Exception as e:
            self.log.emit(f"❌ MIDI 讀取失敗：{e}")
            return "finished"

        transpose = int(self.settings["transpose"])
        auto_transpose = bool(self.settings["auto_transpose"])
        velocity_th = int(self.settings["velocity"])
        countdown = float(self.settings["countdown"])
        release_at_end = bool(self.settings["release_all_at_end"])
        speed = float(self.settings["speed"]) / 100.0

        if speed <= 0:
            speed = 1.0

        if auto_transpose:
            transpose = int(info["auto_transpose"])
            playable = info["auto_hit"]
            self.log.emit(
                f"🎯 Auto Transpose：{transpose:+d} "
                f"（{info['auto_hit']}/{info['auto_total']} = "
                f"{info['auto_rate']:.1%}）"
            )
        else:
            playable = sum(
                note + transpose in self.mapping for note in extract_note_on_notes(timed)
            )
            self.log.emit(f"🎚 手動 Transpose：{transpose:+d}")

        self.log.emit(f"✅ 載入：{path}")
        self.log.emit(
            f"   tracks={info['tracks']} | "
            f"BPM={info['bpm']:.1f} | "
            f"notes={info['notes']} | "
            f"length={format_time(info['duration'])}"
        )
        self.log.emit(
            f"   velocity≥{velocity_th} | speed={speed:.2f}x"
        )

        # 倒數
        if countdown > 0:
            self.status.emit(f"倒數 {countdown:.1f}s…")
            end = perf_counter() + countdown

            while True:
                if self.stop_event.is_set():
                    self.log.emit("🛑 已停止（倒數中）")
                    return "stopped"

                nav = self._consume_nav_request()
                if nav > 0:
                    return "next"
                if nav < 0:
                    return "prev"

                remain = end - perf_counter()
                if remain <= 0:
                    break

                self.status.emit(f"倒數 {remain:.1f}s…")
                time.sleep(min(0.05, remain))

        self._release_all()
        self.status.emit("播放中…")

        self.song_started.emit({
            **{k: v for k, v in info.items() if k != "timed" and k != "midi"},
            "playable": playable,
            "playable_rate": playable / info["notes"] if info["notes"] else 0.0,
            "transpose": transpose,
            "speed": speed,
        })

        t0 = perf_counter()

        try:
            for raw_t_sec, msg in timed:
                # speed 倍率：1.0 正常、0.5 半速、2.0 雙速
                target = t0 + (raw_t_sec / speed)

                # 先等到時間點
                result = self._wait_until(target, speed)
                if result != "ok":
                    return "stopped" if result == "stop" else result

                msg_type = msg.type

                if msg_type not in ("note_on", "note_off"):
                    continue

                note = int(msg.note) + transpose
                key = self.mapping.get(note)

                if not key:
                    continue

                velocity = int(getattr(msg, "velocity", 0))

                is_note_on = (
                    msg_type == "note_on" and
                    velocity >= velocity_th and
                    velocity > 0
                )

                is_note_off = (
                    msg_type == "note_off" or
                    (msg_type == "note_on" and velocity == 0)
                )

                if is_note_on:
                    self._press_key(key)

                if is_note_off:
                    self._release_key(key)

                elapsed = max(0.0, perf_counter() - t0)
                total = max(0.001, info["duration"] / speed)
                progress = min(1.0, elapsed / total)

                self.song_progress.emit(
                    progress,
                    elapsed,
                    total
                )

        finally:
            # 換歌 / 停止時一律釋放，避免殘鍵。
            self._release_all()

        self.song_progress.emit(1.0, info["duration"] / speed, info["duration"] / speed)
        self.song_finished.emit()

        return "finished"

    # -------------------------
    # main loop
    # -------------------------
    @Slot()
    def run(self):
        auto_next = bool(self.settings["auto_next"])
        loop_single = bool(self.settings["loop_single"])
        loop_playlist = bool(self.settings["loop_playlist"])

        try:
            while not self.stop_event.is_set():
                if not self.play_list:
                    break

                self.idx = max(0, min(self.idx, len(self.play_list) - 1))
                current = self.play_list[self.idx]

                if self.mode == "playlist":
                    self.select_playlist_index.emit(self.idx)
                elif self.mode == "folder":
                    self.select_folder_index.emit(self.idx)

                self.status.emit("準備播放…")
                result = self._play_one(current)

                if result == "stopped":
                    self.log.emit("🛑 已停止")
                    break

                if result == "next":
                    self.idx += 1
                    if self.idx >= len(self.play_list):
                        if self.mode == "playlist" and loop_playlist:
                            self.idx = 0
                        else:
                            self.idx = len(self.play_list) - 1
                            self.log.emit("🏁 已到最後一首")
                            break
                    continue

                if result == "prev":
                    self.idx -= 1
                    if self.idx < 0:
                        if self.mode == "playlist" and loop_playlist:
                            self.idx = len(self.play_list) - 1
                        else:
                            self.idx = 0
                            self.log.emit("🏁 已到第一首")
                            break
                    continue

                self.log.emit("✅ 此曲播放完畢")
                self.status.emit("就緒")

                # 循環單曲
                if loop_single:
                    continue

                # 自動下一首關閉
                if not auto_next:
                    break

                self.idx += 1

                if self.idx >= len(self.play_list):
                    # 只有播放清單模式套用循環清單
                    if self.mode == "playlist" and loop_playlist:
                        self.log.emit("🔁 播放清單循環：回到第一首")
                        self.idx = 0
                    else:
                        self.log.emit("🏁 已到最後一首，停止。")
                        break

            self.log.emit("✅ 播放流程結束")

        except Exception as e:
            self.log.emit(f"❌ 發生錯誤：{e}")
            try:
                self._release_all()
            except Exception:
                pass

        finally:
            self.status.emit("就緒")
            self.finished.emit()


# ============================================================
# 可同步資料的 Playlist QListWidget
# ============================================================
class PlaylistWidget(QListWidget):
    orderChanged = Signal()

    def dropEvent(self, event):
        super().dropEvent(event)
        self.orderChanged.emit()


# ============================================================
# Main Window
# ============================================================
class MusicMark(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(44, 44)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        grad = QLinearGradient(0, 0, 44, 44)
        grad.setColorAt(0, QColor("#9372FF"))
        grad.setColorAt(1, QColor("#5041C5"))
        p.setBrush(grad)
        p.drawRoundedRect(self.rect(), 13, 13)
        p.setBrush(QColor("#FFFFFF"))
        for i, height in enumerate((10, 22, 30, 16, 8)):
            p.drawRoundedRect(8 + i * 6, (44 - height) // 2, 4, height, 2, 2)
        p.end()


class NoteKey(QLineEdit):
    """只捕捉單一按鍵，不依賴輸入法輸出的文字。"""
    changed = Signal()
    hint = Signal(str)

    def __init__(self, note):
        super().__init__()
        self.note = note
        self.binding = ""
        self.caption = f"{PITCHES[note % 12]}{note // 12 - 1}  ·  MIDI {note}"
        self.setToolTip(self.caption)
        self.setAccessibleName(self.caption)
        self.setObjectName("binding")
        self.setProperty("sharp", "#" in PITCHES[note % 12])
        self.setReadOnly(True)
        self.setContextMenuPolicy(Qt.NoContextMenu)
        self.setAlignment(Qt.AlignCenter)
        self.setFixedHeight(33)
        self.setMinimumWidth(40)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)

    def assign(self, key):
        self.binding = key
        self.setText("空白" if key == " " else key.upper())
        self.setProperty("bound", bool(key))
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.hint.emit(self.caption)

    def keyPressEvent(self, event):
        code = event.key()
        if code in (Qt.Key_Backspace, Qt.Key_Delete):
            key = ""
        elif code in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            delta = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -12, Qt.Key_Down: 12}
            cell = self.window().cells.get(self.note + delta[code])
            if cell:
                cell.setFocus()
            return
        elif code in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            event.ignore()
            return
        elif (32 <= code < 127 and chr(code).lower() in KEY_CHARS
              and not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)):
            key = chr(code).lower()
        else:
            self.hint.emit("請按英數鍵、標點或空白鍵")
            return
        self.assign(key)
        self.hint.emit(self.caption)
        self.changed.emit()


class InstrumentEditor(QDialog):
    def __init__(self, parent, edit_id=None):
        super().__init__(parent)
        if edit_id is not None and edit_id in INSTRUMENTS:
            raise ValueError("內建樂器不可修改")
        self.edit_id = edit_id
        self.instruments = parent.instruments
        self.setObjectName("editor")
        self.setWindowTitle("編輯自訂樂器" if edit_id else "新增自訂樂器")
        screen = parent.screen().availableGeometry()
        self.resize(min(910, screen.width() - 32), min(640, screen.height() - 64))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel(self.windowTitle())
        title.setObjectName("title")
        header.addWidget(title)
        header.addStretch()
        self.count = QLabel()
        self.count.setObjectName("accentText")
        header.addWidget(self.count)
        layout.addLayout(header)

        fields = QHBoxLayout()
        fields.setSpacing(10)
        fields.addWidget(QLabel("樂器名稱"))
        self.name = QLineEdit()
        self.name.setMaxLength(24)
        self.name.setPlaceholderText("例如  木吉他")
        fields.addWidget(self.name, 1)
        fields.addWidget(QLabel("套用鍵位"))
        self.templates = QComboBox()
        self.templates.setMinimumWidth(210)
        self.templates.addItem("空白鍵位", "")
        for ident, (name, keys) in self.instruments.items():
            self.templates.addItem(f"{name}（{len(set(keys.values()))} 鍵）", ident)
        fields.addWidget(self.templates)
        layout.addLayout(fields)
        guide = QLabel("點選音符後按英數鍵、標點或空白鍵。方向鍵可移動，Delete 可清除。未設定的音符會略過。")
        guide.setWordWrap(True)
        guide.setObjectName("muted")
        layout.addWidget(guide)

        panel = QFrame()
        panel.setObjectName("gridPanel")
        grid = QGridLayout(panel)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        corner = QLabel("音域 / MIDI")
        corner.setObjectName("muted")
        grid.addWidget(corner, 0, 0)
        for col, pitch in enumerate(PITCHES):
            heading = QLabel(pitch + "\n" + SYLLABLES[col])
            heading.setObjectName("muted" if "#" in pitch else "pitch")
            heading.setAlignment(Qt.AlignCenter)
            grid.addWidget(heading, 0, col + 1)
            grid.setColumnStretch(col + 1, 1)
        self.cells = {}
        self.focus_note = QLabel()
        self.focus_note.setObjectName("accentText")
        for octave in range(11):
            start = 12 * octave
            label = QLabel(f"<b>C{octave - 1}</b>&nbsp; · &nbsp;{start}–{min(start + 11, 127)}")
            label.setMinimumWidth(104)
            grid.addWidget(label, octave + 1, 0)
            for note in range(start, min(start + 12, 128)):
                cell = NoteKey(note)
                self.cells[note] = cell
                cell.changed.connect(self.update_count)
                cell.hint.connect(self.focus_note.setText)
                grid.addWidget(cell, octave + 1, 1 + note % 12)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)
        layout.addWidget(scroll, 1)

        actions = QHBoxLayout()
        if edit_id:
            delete = QPushButton("刪除樂器")
            delete.setObjectName("danger")
            delete.clicked.connect(self.delete_instrument)
            actions.addWidget(delete)
        actions.addWidget(self.focus_note)
        actions.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        save = QPushButton("儲存並使用")
        save.setObjectName("primary")
        save.clicked.connect(self.save)
        save.setDefault(True)
        actions.addWidget(save)
        layout.addLayout(actions)
        if edit_id:
            self.name.setText(self.instruments[edit_id][0])
            self.templates.setCurrentIndex(self.templates.findData(edit_id))
        self.load_template(self.templates.currentIndex())
        self.templates.activated.connect(self.load_template)
        self.name.setFocus()
        self.name.selectAll()

    def mapping(self):
        return {note: cell.binding for note, cell in self.cells.items() if cell.binding}

    def update_count(self):
        keys = self.mapping()
        self.count.setText(f"已設定 {len(keys)} 個音符　·　{len(set(keys.values()))} 個按鍵")

    def load_template(self, index):
        if hasattr(self, "template_index") and self.mapping() != self.template_keys:
            if QMessageBox.question(self, "套用鍵位", "要用範本取代目前編輯的鍵位嗎？",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                self.templates.setCurrentIndex(self.template_index)
                return
        self.template_index = index
        ident = self.templates.itemData(index)
        self.template_keys = dict(self.instruments[ident][1]) if ident else {}
        for note, cell in self.cells.items():
            cell.assign(self.template_keys.get(note, ""))
        self.update_count()

    def delete_instrument(self):
        if QMessageBox.question(self, "刪除樂器", "確定要刪除這個自訂樂器和所有鍵位嗎？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            if self.parent().store_instrument(self.edit_id, None):
                self.accept()

    def save(self):
        name = self.name.text().strip()
        if not name or any(ident != self.edit_id and name.casefold() == other.casefold()
                           for ident, (other, _) in self.instruments.items()):
            QMessageBox.warning(self, "樂器名稱", "請填寫名稱，並避免與現有樂器重名。")
            self.name.setFocus()
            return
        keys = self.mapping()
        if not keys:
            QMessageBox.warning(self, "尚未設定按鍵", "請至少設定一個音符。")
            return
        duplicates = [key for key, count in Counter(keys.values()).items() if count > 1]
        if duplicates:
            names = "、".join("空白" if k == " " else k.upper() for k in sorted(duplicates))
            if QMessageBox.question(self, "有多個音符共用按鍵",
                                    f"重複使用了 {names}。確定要讓這些音符共用按鍵嗎？",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        ident = self.edit_id or "custom_" + uuid4().hex
        if self.parent().store_instrument(ident, (name, keys)):
            self.accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()

        self.setWindowTitle("MIDI AutoPlay  ·  心動小鎮")
        self.resize(1280, 800)
        self.setMinimumSize(1000, 650)

        self.settings_store = QSettings(
            "AutoPlayQt",
            "MIDI-AutoPlay"
        )

        self.instruments = dict(INSTRUMENTS)
        self.instrument_error = ""
        try:
            self.instruments.update(read_custom_instruments(self.settings_store))
        except (ValueError, TypeError) as exc:
            self.instrument_error = f"讀取自訂樂器時發生錯誤，已保留原始設定。{exc}"

        self.mid_files: list[str] = []
        self.playlist: list[str] = []

        self.worker_thread: QThread | None = None
        self.worker: PlayWorker | None = None

        self.current_info = None
        self.current_playlist_index = -1
        self.is_playing = False

        self._build_ui()
        self._restore_settings()
        if self.instrument_error:
            self._log(self.instrument_error)
        self._connect_signals()

        # 第一次掃描
        QTimer.singleShot(0, self.refresh_midi_list)

    # ========================================================
    # UI
    # ========================================================
    def _build_ui(self):
        dark = self._load_theme_pref()
        self._apply_theme(dark)

        # ----------------------------------------------------
        # Scrollable root
        # ----------------------------------------------------
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setCentralWidget(self.scroll)

        central = QWidget()
        central.setObjectName("mainContent")
        central.setMinimumWidth(940)
        self.scroll.setWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        # ----------------------------------------------------
        # Header
        # ----------------------------------------------------
        header = QHBoxLayout()
        header.setSpacing(8)

        title_box = QVBoxLayout()
        title_box.setSpacing(0)

        title = QLabel("MIDI AutoPlay")
        title.setObjectName("title")
        subtitle = QLabel("心動小鎮   /   自動演奏")
        subtitle.setObjectName("subtitle")

        title_box.addWidget(title)
        title_box.addWidget(subtitle)

        header.addWidget(MusicMark())
        header.addLayout(title_box)
        header.addStretch(1)

        instrument_label = QLabel("樂器")
        self.combo_instrument = QComboBox()
        instrument_label.setBuddy(self.combo_instrument)
        self.combo_instrument.setObjectName("instrument")
        self.combo_instrument.setFixedWidth(190)
        self.btn_new_instrument = QPushButton("＋ 自訂樂器")
        self.btn_new_instrument.setObjectName("secondary")
        self.btn_edit_instrument = QPushButton("編輯鍵位")
        header.addWidget(instrument_label)
        header.addWidget(self.combo_instrument)
        header.addWidget(self.btn_edit_instrument)
        header.addWidget(self.btn_new_instrument)
        header.addSpacing(12)

        self.lbl_state = QLabel("● 就緒")
        self.lbl_state.setObjectName("stateReady")

        self.btn_theme = QToolButton()
        self.btn_theme.setText("淺色" if dark else "深色")
        self.btn_theme.setToolTip("切換深色 / 淺色")
        self.btn_theme.setFixedSize(62, 36)

        header.addWidget(self.lbl_state)
        header.addWidget(self.btn_theme)
        root.addLayout(header)

        # ----------------------------------------------------
        # Folder card
        # ----------------------------------------------------
        self.g_folder = QGroupBox()
        self.g_folder.setMinimumHeight(56)
        self.g_folder.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        folder_layout = QHBoxLayout(self.g_folder)
        folder_layout.setContentsMargins(16, 10, 16, 10)
        folder_layout.setSpacing(8)

        folder_layout.addWidget(QLabel("MIDI 資料夾"))

        self.ed_folder = QLineEdit()
        self.ed_folder.setPlaceholderText("選擇包含 .mid / .midi 的資料夾…")
        self.ed_folder.setMinimumHeight(34)

        self.btn_pick_folder = QPushButton("選擇")
        self.btn_refresh = QPushButton("重新整理")
        self.btn_import = QPushButton("加入 MIDI")

        for button in (self.btn_pick_folder, self.btn_refresh, self.btn_import):
            button.setMinimumHeight(34)

        folder_layout.addWidget(self.ed_folder, 1)
        folder_layout.addWidget(self.btn_pick_folder)
        folder_layout.addWidget(self.btn_refresh)
        folder_layout.addWidget(self.btn_import)
        root.addWidget(self.g_folder)

        # ----------------------------------------------------
        # Folder list + playlist
        # ----------------------------------------------------
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(14)
        splitter.setChildrenCollapsible(False)
        splitter.setMinimumHeight(185)
        splitter.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # Left
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 4, 0)
        left_layout.setSpacing(6)

        left_head = QHBoxLayout()
        library_title = QLabel("曲庫")
        library_title.setObjectName("section")
        left_head.addWidget(library_title)
        self.lbl_folder_count = QLabel("0 首")
        self.lbl_folder_count.setObjectName("muted")
        left_head.addStretch(1)
        left_head.addWidget(self.lbl_folder_count)
        left_layout.addLayout(left_head)

        self.list_folder = QListWidget()
        self.list_folder.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_folder.setAlternatingRowColors(False)
        self.list_folder.setContextMenuPolicy(Qt.CustomContextMenu)
        left_layout.addWidget(self.list_folder, 1)

        left_actions = QHBoxLayout()
        left_actions.setSpacing(6)
        self.btn_add = QPushButton("加入播放清單 →")
        self.btn_add.setObjectName("secondary")
        self.btn_play_selected = QPushButton("播放選取")
        self.btn_select_all = QPushButton("全選")
        left_actions.addWidget(self.btn_add)
        left_actions.addWidget(self.btn_play_selected)
        left_actions.addWidget(self.btn_select_all)
        left_layout.addLayout(left_actions)

        # Right
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(4, 0, 0, 0)
        right_layout.setSpacing(6)

        right_head = QHBoxLayout()
        playlist_title = QLabel("播放清單")
        playlist_title.setObjectName("section")
        right_head.addWidget(playlist_title)
        self.lbl_playlist_count = QLabel("0 首")
        self.lbl_playlist_count.setObjectName("muted")
        right_head.addStretch(1)
        right_head.addWidget(self.lbl_playlist_count)
        right_layout.addLayout(right_head)

        self.list_playlist = PlaylistWidget()
        self.list_playlist.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_playlist.setDragEnabled(True)
        self.list_playlist.setAcceptDrops(True)
        self.list_playlist.setDropIndicatorShown(True)
        self.list_playlist.setDragDropMode(QAbstractItemView.InternalMove)
        self.list_playlist.setDefaultDropAction(Qt.MoveAction)
        self.list_playlist.setContextMenuPolicy(Qt.CustomContextMenu)
        right_layout.addWidget(self.list_playlist, 1)

        playlist_actions = QHBoxLayout()
        playlist_actions.setSpacing(6)
        self.btn_remove = QPushButton("移除")
        self.btn_clear = QPushButton("清空")
        self.btn_move_up = QPushButton("↑")
        self.btn_move_up.setToolTip("上移選取項目")
        self.btn_move_down = QPushButton("↓")
        self.btn_move_down.setToolTip("下移選取項目")
        self.btn_move_up.setFixedWidth(38)
        self.btn_move_down.setFixedWidth(38)

        playlist_actions.addWidget(self.btn_remove)
        playlist_actions.addWidget(self.btn_clear)
        playlist_actions.addStretch(1)
        playlist_actions.addWidget(self.btn_move_up)
        playlist_actions.addWidget(self.btn_move_down)
        right_layout.addLayout(playlist_actions)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([560, 560])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        # ----------------------------------------------------
        # Current song card
        # ----------------------------------------------------
        self.g_now = QGroupBox()
        self.g_now.setMinimumHeight(154)
        self.g_now.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        now = QVBoxLayout(self.g_now)
        now.setContentsMargins(16, 10, 16, 10)
        now.setSpacing(5)

        row_now = QHBoxLayout()
        self.lbl_current_song = QLabel("尚未播放")
        self.lbl_current_song.setObjectName("currentSong")
        self.lbl_current_song.setMinimumHeight(26)
        self.lbl_current_song.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.lbl_current_song.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)

        self.lbl_current_index = QLabel("—")
        self.lbl_current_index.setObjectName("muted")
        row_now.addWidget(self.lbl_current_song, 1)
        row_now.addWidget(self.lbl_current_index)
        now.addLayout(row_now)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        now.addWidget(self.progress)

        row_time = QHBoxLayout()
        self.lbl_elapsed = QLabel("00:00")
        self.lbl_total = QLabel("00:00")
        self.lbl_total.setAlignment(Qt.AlignRight)
        row_time.addWidget(self.lbl_elapsed)
        row_time.addStretch(1)
        row_time.addWidget(self.lbl_total)
        now.addLayout(row_time)

        row_info = QHBoxLayout()
        row_info.setSpacing(6)
        self.lbl_bpm = QLabel("BPM —")
        self.lbl_notes = QLabel("音符 —")
        self.lbl_range = QLabel("音域 —")
        self.lbl_playable = QLabel("可映射 —")
        self.lbl_auto = QLabel("建議移調 —")

        for label in (
            self.lbl_bpm,
            self.lbl_notes,
            self.lbl_range,
            self.lbl_playable,
            self.lbl_auto,
        ):
            label.setObjectName("infoPill")
            label.setMinimumHeight(26)
            label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            row_info.addWidget(label)
        row_info.addStretch(1)
        now.addLayout(row_info)

        control_row = QHBoxLayout()
        control_row.setSpacing(8)
        self.btn_prev = QPushButton("上一首")
        self.btn_play_pause = QPushButton("開始播放")
        self.btn_stop = QPushButton("停止")
        self.btn_next = QPushButton("下一首")

        self.btn_prev.setFixedWidth(112)
        self.btn_play_pause.setMinimumWidth(250)
        self.btn_play_pause.setMaximumWidth(320)
        self.btn_stop.setFixedWidth(110)
        self.btn_next.setFixedWidth(112)

        for button in (self.btn_prev, self.btn_play_pause, self.btn_stop, self.btn_next):
            button.setMinimumHeight(34)

        self.btn_prev.setEnabled(False)
        self.btn_play_pause.setObjectName("primary")
        self.btn_stop.setObjectName("danger")
        self.btn_stop.setEnabled(False)
        self.btn_next.setEnabled(False)

        control_row.addStretch(1)
        control_row.addWidget(self.btn_prev)
        control_row.addWidget(self.btn_play_pause)
        control_row.addWidget(self.btn_stop)
        control_row.addWidget(self.btn_next)
        control_row.addStretch(1)
        now.addLayout(control_row)
        root.addWidget(self.g_now)

        # ----------------------------------------------------
        # Playback settings - two clean rows
        # ----------------------------------------------------
        self.g_settings = QGroupBox()
        self.g_settings.setMinimumHeight(96)
        self.g_settings.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        set_layout = QVBoxLayout(self.g_settings)
        set_layout.setContentsMargins(16, 10, 16, 10)
        set_layout.setSpacing(6)

        settings_top = QHBoxLayout()
        settings_top.setSpacing(8)

        settings_top.addWidget(QLabel("速度"))
        self.slider_speed = QSlider(Qt.Horizontal)
        self.slider_speed.setRange(50, 200)
        self.slider_speed.setValue(100)
        self.slider_speed.setMinimumWidth(160)
        settings_top.addWidget(self.slider_speed, 1)

        self.lbl_speed = QLabel("100%")
        self.lbl_speed.setFixedWidth(48)
        self.lbl_speed.setObjectName("accentText")
        settings_top.addWidget(self.lbl_speed)
        settings_top.addSpacing(8)

        settings_top.addWidget(QLabel("移調"))
        self.sp_transpose = QSpinBox()
        self.sp_transpose.setRange(-127, 127)
        self.sp_transpose.setValue(0)
        self.sp_transpose.setFixedWidth(78)
        settings_top.addWidget(self.sp_transpose)

        settings_top.addWidget(QLabel("最低力度"))
        self.sp_velocity = QSpinBox()
        self.sp_velocity.setRange(0, 127)
        self.sp_velocity.setValue(1)
        self.sp_velocity.setFixedWidth(78)
        settings_top.addWidget(self.sp_velocity)

        settings_top.addWidget(QLabel("倒數"))
        self.sp_countdown = QDoubleSpinBox()
        self.sp_countdown.setRange(0, 30)
        self.sp_countdown.setDecimals(1)
        self.sp_countdown.setSingleStep(0.5)
        self.sp_countdown.setValue(3.0)
        self.sp_countdown.setSuffix(" s")
        self.sp_countdown.setFixedWidth(92)
        settings_top.addWidget(self.sp_countdown)
        set_layout.addLayout(settings_top)

        settings_bottom = QHBoxLayout()
        settings_bottom.setSpacing(18)
        self.chk_auto_tr = QCheckBox("自動移調")
        self.chk_auto_tr.setChecked(True)
        self.chk_release = QCheckBox("結束放鍵")
        self.chk_release.setChecked(True)
        self.chk_auto_next = QCheckBox("自動下一首")
        self.chk_auto_next.setChecked(True)

        settings_bottom.addWidget(self.chk_auto_tr)
        settings_bottom.addWidget(self.chk_release)
        settings_bottom.addWidget(self.chk_auto_next)
        settings_bottom.addStretch(1)
        settings_bottom.addWidget(QLabel("播放模式"))

        self.combo_mode = QComboBox()
        self.combo_mode.addItems([
            "播放一次",
            "循環單曲",
            "播放清單",
            "循環播放清單",
        ])
        self.combo_mode.setFixedWidth(150)
        settings_bottom.addWidget(self.combo_mode)
        set_layout.addLayout(settings_bottom)
        root.addWidget(self.g_settings)

        # ----------------------------------------------------
        # Current MIDI
        # ----------------------------------------------------
        current_file_row = QHBoxLayout()
        current_file_row.setSpacing(8)
        current_file_row.addWidget(QLabel("目前 MIDI"))

        self.ed_midi = QLineEdit()
        self.ed_midi.setPlaceholderText("選擇一個 MIDI…")
        self.ed_midi.setClearButtonEnabled(True)
        self.ed_midi.setMinimumHeight(34)

        self.btn_pick_file = QPushButton("選擇檔案")
        self.btn_pick_file.setMinimumHeight(34)
        current_file_row.addWidget(self.ed_midi, 1)
        current_file_row.addWidget(self.btn_pick_file)
        root.addLayout(current_file_row)

        # ----------------------------------------------------
        # Log
        # ----------------------------------------------------
        log_head = QHBoxLayout()
        log_head.setSpacing(8)
        toggle_log = QPushButton("展開執行紀錄")
        toggle_log.setCheckable(True)
        log_head.addWidget(toggle_log)
        log_head.addStretch(1)
        self.btn_clear_log = QPushButton("清除紀錄")
        self.btn_clear_log.setFixedWidth(90)
        log_head.addWidget(self.btn_clear_log)
        root.addLayout(log_head)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.setMinimumHeight(86)
        self.log.setMaximumHeight(110)
        root.addWidget(self.log)
        self.log.hide()
        self.btn_clear_log.hide()
        toggle_log.toggled.connect(self.log.setVisible)
        toggle_log.toggled.connect(self.btn_clear_log.setVisible)
        toggle_log.toggled.connect(lambda show: toggle_log.setText(
            "收起執行紀錄" if show else "展開執行紀錄"
        ))

        # ----------------------------------------------------
        # Status bar + icons
        # ----------------------------------------------------
        sb = QStatusBar()
        self.setStatusBar(sb)
        sb.showMessage("就緒")

        self._set_std_icon(self.btn_pick_folder, "SP_DialogOpenButton")
        self._set_std_icon(self.btn_refresh, "SP_BrowserReload")
        self._set_std_icon(self.btn_pick_file, "SP_FileDialogContentsView")
        self._set_std_icon(self.btn_play_pause, "SP_MediaPlay")
        self._set_std_icon(self.btn_stop, "SP_MediaStop")
        self._set_std_icon(self.btn_prev, "SP_MediaSeekBackward")
        self._set_std_icon(self.btn_next, "SP_MediaSeekForward")

        self._log(
            "使用方式：\n"
            "1. 選擇與遊戲相同的樂器，再選擇 MIDI 資料夾\n"
            "2. 雙擊 MIDI 可直接播放\n"
            "3. 可多選後加入播放清單\n"
            "4. 播放清單可直接拖曳排序\n"
            "5. 自動移調會在播放前選擇合適的音域\n"
        )

    # ========================================================
    # Signals
    # ========================================================
    def _connect_signals(self):
        self.combo_instrument.currentIndexChanged.connect(self._on_instrument_changed)
        self.btn_new_instrument.clicked.connect(lambda: self._open_editor(False))
        self.btn_edit_instrument.clicked.connect(lambda: self._open_editor(True))
        self.chk_auto_tr.toggled.connect(self.sp_transpose.setDisabled)
        self.sp_transpose.setDisabled(self.chk_auto_tr.isChecked())
        self.btn_pick_folder.clicked.connect(self.pick_folder)
        self.btn_refresh.clicked.connect(self.refresh_midi_list)
        self.btn_import.clicked.connect(self.import_midis)
        self.btn_pick_file.clicked.connect(self.pick_file)

        self.list_folder.itemSelectionChanged.connect(
            self.on_folder_select
        )
        self.list_folder.itemDoubleClicked.connect(
            self.on_folder_double
        )
        self.list_folder.customContextMenuRequested.connect(
            self.folder_context_menu
        )

        self.list_playlist.itemDoubleClicked.connect(
            self.on_playlist_double
        )
        self.list_playlist.customContextMenuRequested.connect(
            self.playlist_context_menu
        )
        self.list_playlist.orderChanged.connect(
            self.sync_playlist_from_ui
        )

        self.btn_add.clicked.connect(
            self.add_selected_to_playlist
        )
        self.btn_remove.clicked.connect(
            self.remove_selected_from_playlist
        )
        self.btn_clear.clicked.connect(
            self.clear_playlist
        )
        self.btn_move_up.clicked.connect(
            lambda: self.move_playlist(-1)
        )
        self.btn_move_down.clicked.connect(
            lambda: self.move_playlist(1)
        )
        self.btn_select_all.clicked.connect(
            self.select_all_folder
        )
        self.btn_play_selected.clicked.connect(
            self.play_selected_folder
        )

        self.btn_play_pause.clicked.connect(self.start_or_restart)
        self.btn_stop.clicked.connect(self.stop)
        self.btn_prev.clicked.connect(
            lambda: self.navigate(-1)
        )
        self.btn_next.clicked.connect(
            lambda: self.navigate(1)
        )

        self.slider_speed.valueChanged.connect(
            self._on_speed_changed
        )

        self.ed_midi.editingFinished.connect(
            self._on_manual_path_changed
        )

        self.btn_clear_log.clicked.connect(self.log.clear)

        self.btn_theme.clicked.connect(
            lambda: self._toggle_dark(
                not self._load_theme_pref()
            )
        )

    # ========================================================
    # Theme
    # ========================================================
    def _theme_qss(self, dark: bool) -> str:
        # 共用同一套排版，切換主題時只換色彩。
        colors = {
            "base": ("#F3F4FA", "#151622"), "surface": ("#FFFFFF", "#202232"),
            "field": ("#FAFAFE", "#191B2A"), "line": ("#DDE0EE", "#36394E"),
            "text": ("#242640", "#F0F0FC"), "sub": ("#606581", "#AFB3CD"),
            "accent": ("#5B46C9", "#B9ABFF"), "soft": ("#EEEBFF", "#39325F"),
            "active": ("#DCD5FF", "#554487"), "hover": ("#F1F0FC", "#2E3146"),
            "muted": ("#858CA5", "#878DA8"), "green": ("#087962", "#69DEBE"),
            "red": ("#B44155", "#FFA2B3"), "rose": ("#FFF0F3", "#442636"),
        }
        css = """
        * { font-size: 13px; color: @text; }
        QMainWindow, QWidget#mainContent, QDialog#editor, QStatusBar { background: @base; }
        QScrollArea { background: @base; border: none; }
        QLabel#title { font-size: 22px; font-weight: 800; }
        QLabel#subtitle, QLabel#muted, QStatusBar { color: @sub; font-size: 12px; }
        QLabel#stateReady { color: @green; font-weight: 700; }
        QLabel#section { font-size: 15px; font-weight: 700; }
        QLabel#currentSong { font-size: 18px; font-weight: 800; }
        QLabel#pitch, QLabel#accentText { color: @accent; font-weight: 700; }
        QLabel#infoPill { background: @hover; color: @sub; border-radius: 6px; padding: 2px 9px; }
        QGroupBox, QFrame#gridPanel {
            background: @surface; border: 1px solid @line; border-radius: 14px;
        }
        QGroupBox::title { subcontrol-origin: margin; left: 15px; color: @sub; font-weight: 700; }
        QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
            background: @field; border: 1px solid @line; border-radius: 7px;
            padding: 5px 8px; min-height: 22px; selection-background-color: #6350C8;
        }
        QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
            border: 1px solid @accent;
        }
        QLineEdit#binding {
            border-radius: 6px; padding: 0; min-height: 0; color: @text;
            font-weight: 700; font-size: 14px; background: @field;
        }
        QLineEdit#binding[sharp="true"] { background: @hover; }
        QLineEdit#binding[bound="true"] { background: @soft; color: @accent; border-color: @active; }
        QLineEdit#binding:hover { border-color: @accent; }
        QLineEdit#binding:focus { color: white; background: #6550D1; border: 2px solid #9181FA; }
        QComboBox#instrument { font-weight: 700; background: @surface; }
        QComboBox QAbstractItemView, QMenu {
            background: @surface; border: 1px solid @line; padding: 5px;
            selection-background-color: @soft; selection-color: @accent;
        }
        QListWidget, QPlainTextEdit {
            background: @surface; border: 1px solid @line; border-radius: 11px;
            padding: 5px; outline: none;
        }
        QListWidget::item { padding: 7px 9px; border-radius: 6px; margin: 1px; }
        QListWidget::item:hover { background: @hover; }
        QListWidget::item:selected { background: @soft; color: @accent; font-weight: 700; }
        QPushButton, QToolButton {
            background: @surface; border: 1px solid @line; border-radius: 8px;
            padding: 5px 12px; min-height: 22px; font-weight: 600;
        }
        QPushButton:hover, QToolButton:hover { background: @hover; border-color: @active; }
        QPushButton:pressed, QToolButton:pressed { background: @active; }
        QPushButton#secondary { background: @soft; color: @accent; border-color: @active; }
        QPushButton#secondary:hover { background: @active; }
        QPushButton#primary {
            background: #624BCE; border-color: #624BCE; color: white; font-weight: 700;
        }
        QPushButton#primary:hover { background: #513ABB; }
        QPushButton#danger { background: @rose; color: @red; border-color: @rose; }
        QPushButton#danger:hover { border-color: @red; }
        QPushButton:disabled, QPushButton#danger:disabled, QPushButton#primary:disabled,
        QPushButton#secondary:disabled, QComboBox:disabled, QSpinBox:disabled {
            color: @muted; background: @field; border-color: @line;
        }
        QProgressBar { background: @line; border: none; border-radius: 3px; }
        QProgressBar::chunk {
            background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #624BCE,stop:1 #A48CFF);
            border-radius: 3px;
        }
        QSlider::groove:horizontal { height: 5px; background: @line; border-radius: 2px; }
        QSlider::sub-page:horizontal { background: #7863E3; border-radius: 2px; }
        QSlider::handle:horizontal { width: 15px; margin: -5px 0; border-radius: 7px; background: #7863E3; }
        QPlainTextEdit { color: @sub; font-family: Consolas, "Microsoft JhengHei UI"; font-size: 12px; }
        QSplitter::handle { background: transparent; }
        QToolTip { background: @surface; border: 1px solid @line; color: @text; padding: 6px; }
        """
        for token, pair in colors.items():
            css = css.replace("@" + token, pair[int(dark)])
        return css

    def _apply_theme(self, dark: bool):
        QApplication.setStyle("Fusion")

        pal = QPalette()

        if dark:
            pal.setColor(QPalette.Window, QColor("#0B1220"))
            pal.setColor(QPalette.WindowText, QColor("#E5E7EB"))
            pal.setColor(QPalette.Base, QColor("#0F172A"))
            pal.setColor(QPalette.AlternateBase, QColor("#111827"))
            pal.setColor(QPalette.Text, QColor("#E5E7EB"))
            pal.setColor(QPalette.Button, QColor("#111827"))
            pal.setColor(QPalette.ButtonText, QColor("#E5E7EB"))
            pal.setColor(QPalette.Highlight, QColor("#3B82F6"))
            pal.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        else:
            pal.setColor(QPalette.Window, QColor("#F5F6F8"))
            pal.setColor(QPalette.WindowText, QColor("#111827"))
            pal.setColor(QPalette.Base, QColor("#FFFFFF"))
            pal.setColor(QPalette.AlternateBase, QColor("#F3F4F6"))
            pal.setColor(QPalette.Text, QColor("#111827"))
            pal.setColor(QPalette.Button, QColor("#FFFFFF"))
            pal.setColor(QPalette.ButtonText, QColor("#111827"))
            pal.setColor(QPalette.Highlight, QColor("#0A84FF"))
            pal.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))

        QApplication.setPalette(pal)
        self.setStyleSheet(self._theme_qss(dark))

    def _toggle_dark(self, checked: bool):
        self._apply_theme(checked)
        self._save_theme_pref(checked)
        self.btn_theme.setText("淺色" if checked else "深色")

    def _load_theme_pref(self):
        return bool(
            self.settings_store.value(
                "dark_mode",
                False,
                type=bool
            )
        )

    def _save_theme_pref(self, value: bool):
        self.settings_store.setValue(
            "dark_mode",
            bool(value)
        )

    # ========================================================
    # Settings persistence
    # ========================================================
    def _default_folder(self):
        try:
            return os.path.dirname(
                os.path.abspath(__file__)
            )
        except Exception:
            return os.getcwd()

    def _restore_settings(self):
        instrument = self.settings_store.value("instrument", DEFAULT_INSTRUMENT, type=str)
        self._populate_instruments(instrument)

        folder = self.settings_store.value(
            "folder",
            self._default_folder(),
            type=str
        )
        self.ed_folder.setText(folder)

        self.sp_transpose.setValue(
            int(self.settings_store.value(
                "transpose", 0, type=int
            ))
        )

        self.sp_velocity.setValue(
            int(self.settings_store.value(
                "velocity", 1, type=int
            ))
        )

        self.sp_countdown.setValue(
            float(self.settings_store.value(
                "countdown", 3.0, type=float
            ))
        )

        self.chk_auto_tr.setChecked(
            bool(self.settings_store.value(
                "auto_transpose", True, type=bool
            ))
        )

        self.chk_release.setChecked(
            bool(self.settings_store.value(
                "release_all_at_end", True, type=bool
            ))
        )

        self.chk_auto_next.setChecked(
            bool(self.settings_store.value(
                "auto_next", True, type=bool
            ))
        )

        speed = int(
            self.settings_store.value(
                "speed", 100, type=int
            )
        )
        self.slider_speed.setValue(
            max(50, min(200, speed))
        )
        self._update_speed_label(speed)

        mode = int(
            self.settings_store.value(
                "play_mode", 0, type=int
            )
        )
        self.combo_mode.setCurrentIndex(
            max(0, min(3, mode))
        )

        # 視窗狀態
        geometry = self.settings_store.value("geometry")
        if geometry:
            try:
                self.restoreGeometry(geometry)
            except Exception:
                pass

        # 上次播放清單
        raw_playlist = self.settings_store.value(
            "playlist_json",
            "",
            type=str
        )
        if raw_playlist:
            try:
                data = json.loads(raw_playlist)
                if isinstance(data, list):
                    self.playlist = [
                        str(p) for p in data
                        if isinstance(p, str) and os.path.isfile(p)
                    ]
            except Exception:
                self.playlist = []

    def _save_settings(self):
        self.settings_store.setValue("instrument", self.combo_instrument.currentData())
        self.settings_store.setValue(
            "folder",
            self.ed_folder.text().strip()
        )
        self.settings_store.setValue(
            "transpose",
            self.sp_transpose.value()
        )
        self.settings_store.setValue(
            "velocity",
            self.sp_velocity.value()
        )
        self.settings_store.setValue(
            "countdown",
            self.sp_countdown.value()
        )
        self.settings_store.setValue(
            "auto_transpose",
            self.chk_auto_tr.isChecked()
        )
        self.settings_store.setValue(
            "release_all_at_end",
            self.chk_release.isChecked()
        )
        self.settings_store.setValue(
            "auto_next",
            self.chk_auto_next.isChecked()
        )
        self.settings_store.setValue(
            "speed",
            self.slider_speed.value()
        )
        self.settings_store.setValue(
            "play_mode",
            self.combo_mode.currentIndex()
        )
        self.settings_store.setValue(
            "playlist_json",
            json.dumps(self.playlist, ensure_ascii=False)
        )
        self.settings_store.setValue(
            "geometry",
            self.saveGeometry()
        )

    # ========================================================
    # Helpers
    # ========================================================
    def _log(self, text: str):
        self.log.appendPlainText(text)

    def _set_std_icon(self, button, name):
        try:
            sp = getattr(QStyle.StandardPixmap, name)
            button.setIcon(self.style().standardIcon(sp))
        except Exception:
            pass

    def _selected_folder_rows(self):
        return sorted({
            self.list_folder.row(item)
            for item in self.list_folder.selectedItems()
        })

    def _selected_playlist_rows(self):
        return sorted({
            self.list_playlist.row(item)
            for item in self.list_playlist.selectedItems()
        })

    def _current_path(self):
        return self.ed_midi.text().strip().strip('"')

    def _update_speed_label(self, value):
        self.lbl_speed.setText(f"{int(value)}%")

    # ========================================================
    # Folder
    # ========================================================
    def pick_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "選擇含 MIDI 的資料夾",
            self.ed_folder.text() or os.getcwd()
        )

        if folder:
            self.ed_folder.setText(folder)
            self.refresh_midi_list()

    def refresh_midi_list(self):
        folder = self.ed_folder.text().strip().strip('"')

        if not folder or not os.path.isdir(folder):
            self.list_folder.clear()
            self.mid_files = []
            self.lbl_folder_count.setText("0 首")
            self._log(f"⚠️ 資料夾不存在：{folder}")
            return

        try:
            names = [
                name for name in os.listdir(folder)
                if is_midi_file(name)
            ]
        except Exception as e:
            self._log(f"❌ 讀取資料夾失敗：{e}")
            return

        names.sort(key=lambda s: s.lower())

        self.mid_files = [
            os.path.join(folder, name)
            for name in names
        ]

        self.list_folder.clear()

        for index, name in enumerate(names):
            item = QListWidgetItem(name)
            item.setToolTip(self.mid_files[index])
            self.list_folder.addItem(item)

        self.lbl_folder_count.setText(f"{len(names)} 首")

        self._log(
            f"📁 已載入：{folder}（{len(names)} 個 MIDI）"
        )

        self.refresh_playlist_ui()

        if self.mid_files and not self._current_path():
            self.set_current_file(self.mid_files[0])

    def on_folder_select(self):
        items = self.list_folder.selectedItems()
        if not items:
            return

        row = self.list_folder.row(items[0])

        if 0 <= row < len(self.mid_files):
            self.set_current_file(self.mid_files[row])

    def on_folder_double(self, _item):
        row = self.list_folder.currentRow()

        if 0 <= row < len(self.mid_files):
            self.set_current_file(self.mid_files[row])
            self.start(mode="folder", start_index=row)

    def select_all_folder(self):
        self.list_folder.selectAll()

    def play_selected_folder(self):
        rows = self._selected_folder_rows()

        if not rows:
            QMessageBox.information(
                self,
                "提示",
                "請先選擇至少一首 MIDI。"
            )
            return

        row = rows[0]
        self.set_current_file(self.mid_files[row])

        self.start(
            mode="folder_selected",
            start_index=0,
            custom_list=[
                self.mid_files[r]
                for r in rows
                if 0 <= r < len(self.mid_files)
            ]
        )

    # ========================================================
    # Import
    # ========================================================
    def import_midis(self):
        folder = self.ed_folder.text().strip().strip('"')

        if not folder or not os.path.isdir(folder):
            QMessageBox.critical(
                self,
                "錯誤",
                f"資料夾不存在：{folder}"
            )
            return

        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "選擇要加入的 MIDI（會複製到目前資料夾）",
            os.getcwd(),
            "MIDI files (*.mid *.midi);;All files (*.*)"
        )

        if not paths:
            return

        ok = 0
        fail = 0

        for src in paths:
            try:
                if not os.path.isfile(src):
                    continue

                if not is_midi_file(src):
                    continue

                dest = unique_dest_path(
                    folder,
                    os.path.basename(src)
                )

                shutil.copy2(src, dest)
                ok += 1

            except Exception as e:
                fail += 1
                self._log(
                    f"❌ 複製失敗：{src}\n   {e}"
                )

        self._log(
            f"⬆️ 已加入 {ok} 個 MIDI"
            + (f"（失敗 {fail}）" if fail else "")
        )

        self.refresh_midi_list()

    # ========================================================
    # File
    # ========================================================
    def pick_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "選擇 MIDI",
            self.ed_folder.text() or os.getcwd(),
            "MIDI files (*.mid *.midi);;All files (*.*)"
        )

        if not path:
            return

        self.set_current_file(path)

        folder = os.path.dirname(path)

        if os.path.isdir(folder):
            self.ed_folder.setText(folder)
            self.refresh_midi_list()

            for i, fp in enumerate(self.mid_files):
                if os.path.abspath(fp) == os.path.abspath(path):
                    self.list_folder.setCurrentRow(i)
                    break

    def set_current_file(self, path: str):
        self.ed_midi.setText(path)
        self.analyze_current()

    def _on_manual_path_changed(self):
        path = self._current_path()

        if path and os.path.isfile(path) and is_midi_file(path):
            self.analyze_current()

    # ========================================================
    # Analysis
    # ========================================================
    def _populate_instruments(self, selected):
        combo = self.combo_instrument
        combo.blockSignals(True)
        try:
            combo.clear()
            for ident, (name, keys) in self.instruments.items():
                combo.addItem(f"{name}（{len(set(keys.values()))} 鍵）", ident)
            combo.setCurrentIndex(max(0, combo.findData(selected)))
        finally:
            combo.blockSignals(False)
        self._refresh_instrument()

    def _refresh_instrument(self):
        ident = self.combo_instrument.currentData()
        name, keys = self.instruments[ident]
        self.btn_edit_instrument.setVisible(ident not in INSTRUMENTS)
        rows = {
            "piano": "內建鋼琴鍵位已鎖定。可在「自訂樂器」中複製後修改。",
            "harp": "高音  Q W E R T Y U I\n中音  A S D F G H J\n低音  Z X C V B N M",
            "violin": "上排  Y U I O P\n中排  H J K L ;\n下排  N M , . /",
        }
        info = rows.get(ident, "按「編輯鍵位」調整此自訂樂器。")
        self.combo_instrument.setToolTip(
            f"{name}  ·  MIDI {min(keys)}–{max(keys)}\n{info}\n請在遊戲中開啟相同樂器，停止播放後即可切換。"
        )

    def _open_editor(self, edit=False):
        if self._is_worker_running():
            return
        if self.instrument_error:
            QMessageBox.warning(self, "自訂樂器讀取失敗", self.instrument_error)
            return
        ident = self.combo_instrument.currentData() if edit else None
        if ident in INSTRUMENTS:
            return
        editor = InstrumentEditor(self, ident)
        editor.exec()
        editor.deleteLater()

    def store_instrument(self, ident, entry):
        if (not ident.startswith("custom_") or self.instrument_error
                or self._is_worker_running()):
            return False
        updated = dict(self.instruments)
        if entry is None:
            updated.pop(ident)
        else:
            updated[ident] = entry
        custom = {
            key: {"name": name, "keys": keys}
            for key, (name, keys) in updated.items() if key not in INSTRUMENTS
        }
        self.settings_store.setValue(CUSTOM_STORE, json.dumps(custom, ensure_ascii=False))
        self.settings_store.sync()
        if self.settings_store.status() != QSettings.NoError:
            QMessageBox.warning(self, "儲存失敗", "無法寫入樂器設定，請確認目前帳號有寫入權限。")
            return False
        self.instruments = updated
        self._populate_instruments(ident if entry else DEFAULT_INSTRUMENT)
        self._on_instrument_changed()
        return True

    def _on_instrument_changed(self):
        self._refresh_instrument()
        self.settings_store.setValue("instrument", self.combo_instrument.currentData())
        self._log(f"樂器：{self.combo_instrument.currentText()}")
        self.analyze_current()

    def analyze_current(self):
        path = self._current_path()

        if not path or not os.path.isfile(path):
            self._clear_current_info()
            return

        try:
            _, mapping = self.instruments[self.combo_instrument.currentData()]
            info = midi_metadata(path, mapping)
        except Exception as e:
            self._clear_current_info()
            self._log(f"❌ MIDI 分析失敗：{e}")
            return

        self.current_info = info

        self.lbl_current_song.setText(info["name"])
        self.lbl_bpm.setText(f"BPM {info['bpm']:.1f}")
        self.lbl_notes.setText(f"音符 {info['notes']}")

        if info["min_note"] is not None:
            self.lbl_range.setText(
                f"音域 {info['min_note']}~{info['max_note']}"
            )
        else:
            self.lbl_range.setText("音域 —")

        self.lbl_playable.setText(
            f"原調可映射 {info['playable']}/{info['notes']} "
            f"({info['playable_rate']:.1%})"
        )

        self.lbl_auto.setText(
            f"建議移調 {info['auto_transpose']:+d} ({info['auto_rate']:.1%})"
        )

        self.lbl_total.setText(
            format_time(info["duration"])
        )

        self._log(
            f"🔎 分析：{info['name']} | "
            f"{format_time(info['duration'])} | "
            f"{info['notes']} notes | "
            f"推薦 Tr={info['auto_transpose']:+d}"
        )

    def _clear_current_info(self):
        self.current_info = None

        self.lbl_bpm.setText("BPM —")
        self.lbl_notes.setText("音符 —")
        self.lbl_range.setText("音域 —")
        self.lbl_playable.setText("可映射 —")
        self.lbl_auto.setText("建議移調 —")
        self.lbl_total.setText("00:00")

    # ========================================================
    # Playlist
    # ========================================================
    def refresh_playlist_ui(self):
        self.list_playlist.blockSignals(True)
        self.list_playlist.clear()

        for i, path in enumerate(self.playlist):
            item = QListWidgetItem(
                f"{i + 1:02d}  {os.path.basename(path)}"
            )
            item.setToolTip(path)
            self.list_playlist.addItem(item)

        self.list_playlist.blockSignals(False)

        self.lbl_playlist_count.setText(
            f"{len(self.playlist)} 首"
        )

        self._save_settings()

    def sync_playlist_from_ui(self):
        """
        QListWidget 拖曳後，重新從 UI 順序建立 self.playlist。
        """
        new_list = []

        for i in range(self.list_playlist.count()):
            item = self.list_playlist.item(i)
            path = item.toolTip()

            if path:
                new_list.append(path)

        self.playlist = new_list
        self.refresh_playlist_ui()

        self._log("↕️ 播放清單順序已更新")

    def add_paths_to_playlist(self, paths):
        added = 0

        for path in paths:
            path = os.path.abspath(path)

            if (
                os.path.isfile(path)
                and is_midi_file(path)
                and path not in self.playlist
            ):
                self.playlist.append(path)
                added += 1

        self.refresh_playlist_ui()
        self._log(f"➕ 已加入 {added} 首")

    def add_selected_to_playlist(self):
        rows = self._selected_folder_rows()

        if not rows:
            QMessageBox.information(
                self,
                "提示",
                "請先在左邊選取一首或多首 MIDI。"
            )
            return

        paths = [
            self.mid_files[r]
            for r in rows
            if 0 <= r < len(self.mid_files)
        ]

        self.add_paths_to_playlist(paths)

    def remove_selected_from_playlist(self):
        rows = self._selected_playlist_rows()

        if not rows:
            return

        for row in reversed(rows):
            if 0 <= row < len(self.playlist):
                self.playlist.pop(row)

        self.refresh_playlist_ui()

    def move_playlist(self, delta: int):
        rows = self._selected_playlist_rows()

        if len(rows) != 1:
            return

        i = rows[0]
        j = i + delta

        if not (0 <= j < len(self.playlist)):
            return

        self.playlist[i], self.playlist[j] = (
            self.playlist[j],
            self.playlist[i],
        )

        self.refresh_playlist_ui()
        self.list_playlist.setCurrentRow(j)

    def clear_playlist(self):
        if not self.playlist:
            return

        reply = QMessageBox.question(
            self,
            "清空播放清單",
            "確定要清空整個播放清單嗎？"
        )

        if reply != QMessageBox.Yes:
            return

        self.playlist.clear()
        self.refresh_playlist_ui()

    def on_playlist_double(self, _item):
        row = self.list_playlist.currentRow()

        if not (0 <= row < len(self.playlist)):
            return

        self.set_current_file(self.playlist[row])
        self.start(
            mode="playlist",
            start_index=row
        )

    # ========================================================
    # Context Menus
    # ========================================================
    def folder_context_menu(self, pos):
        menu = QMenu(self)

        act_play = menu.addAction("▶ 播放選取")
        act_add = menu.addAction("➕ 加入播放清單")
        act_play_add = menu.addAction("▶➕ 加入並播放")
        menu.addSeparator()
        act_select_all = menu.addAction("全選")

        action = menu.exec(
            self.list_folder.mapToGlobal(pos)
        )

        if action == act_play:
            self.play_selected_folder()

        elif action == act_add:
            self.add_selected_to_playlist()

        elif action == act_play_add:
            rows = self._selected_folder_rows()

            if rows:
                paths = [
                    self.mid_files[r]
                    for r in rows
                    if 0 <= r < len(self.mid_files)
                ]
                self.add_paths_to_playlist(paths)

                self.start(
                    mode="playlist",
                    start_index=max(
                        0,
                        len(self.playlist) - len(paths)
                    )
                )

        elif action == act_select_all:
            self.select_all_folder()

    def playlist_context_menu(self, pos):
        menu = QMenu(self)

        act_play = menu.addAction("▶ 從這首開始")
        act_remove = menu.addAction("移除")
        menu.addSeparator()
        act_clear = menu.addAction("清空播放清單")

        action = menu.exec(
            self.list_playlist.mapToGlobal(pos)
        )

        row = self.list_playlist.currentRow()

        if action == act_play:
            if 0 <= row < len(self.playlist):
                self.set_current_file(self.playlist[row])
                self.start(
                    mode="playlist",
                    start_index=row
                )

        elif action == act_remove:
            self.remove_selected_from_playlist()

        elif action == act_clear:
            self.clear_playlist()

    # ========================================================
    # Play settings
    # ========================================================
    def _on_speed_changed(self, value):
        self._update_speed_label(value)
        self._save_settings()

    def _settings_dict(self):
        mode = self.combo_mode.currentIndex()
        instrument = self.combo_instrument.currentData()

        return {
            "instrument": instrument,
            "custom_mapping": {} if instrument in INSTRUMENTS else dict(self.instruments[instrument][1]),
            "transpose": self.sp_transpose.value(),
            "auto_transpose": self.chk_auto_tr.isChecked(),
            "velocity": self.sp_velocity.value(),
            "countdown": self.sp_countdown.value(),
            "release_all_at_end": self.chk_release.isChecked(),
            "auto_next": self.chk_auto_next.isChecked(),

            "speed": self.slider_speed.value(),

            "loop_single": mode == 1,
            "loop_playlist": mode == 3,
        }

    def _mode_name(self):
        return self.combo_mode.currentText()

    # ========================================================
    # Playback
    # ========================================================
    def _is_worker_running(self):
        return (
            self.worker_thread is not None
            and self.worker_thread.isRunning()
        )

    def _resolve_start_target(self):
        """
        優先順序：
        1. 如果播放清單有內容 → playlist
        2. 否則 current path 若在 folder → folder
        3. 否則 single
        """
        path = self._current_path()

        if not path or not os.path.isfile(path):
            return None

        if self.playlist:
            idx = self._playlist_index_for_path(path)
            if idx < 0:
                idx = 0

            return {
                "mode": "playlist",
                "list": list(self.playlist),
                "index": idx
            }

        folder_idx = self._folder_index_for_path(path)

        if folder_idx >= 0:
            return {
                "mode": "folder",
                "list": list(self.mid_files),
                "index": folder_idx
            }

        return {
            "mode": "single",
            "list": [path],
            "index": 0
        }

    def _playlist_index_for_path(self, path):
        path_abs = os.path.abspath(path)

        for i, p in enumerate(self.playlist):
            if os.path.abspath(p) == path_abs:
                return i

        return -1

    def _folder_index_for_path(self, path):
        path_abs = os.path.abspath(path)

        for i, p in enumerate(self.mid_files):
            if os.path.abspath(p) == path_abs:
                return i

        return -1

    def start_or_restart(self):
        if self._is_worker_running():
            return

        self.start()

    def start(
        self,
        mode=None,
        start_index=None,
        custom_list=None
    ):
        if self._is_worker_running():
            QMessageBox.information(
                self,
                "正在播放",
                "目前正在播放中。"
            )
            return

        # 若有自訂模式
        if custom_list is not None:
            if not custom_list:
                return

            play_list = list(custom_list)
            idx = int(start_index or 0)

            if mode == "folder_selected":
                real_mode = "folder"
            else:
                real_mode = mode or "single"

        elif mode is not None:
            if mode == "playlist":
                if not self.playlist:
                    QMessageBox.information(
                        self,
                        "提示",
                        "播放清單目前是空的。"
                    )
                    return

                play_list = list(self.playlist)
                idx = (
                    0
                    if start_index is None
                    else int(start_index)
                )
                real_mode = "playlist"

            elif mode == "folder":
                if not self.mid_files:
                    QMessageBox.information(
                        self,
                        "提示",
                        "目前資料夾沒有 MIDI。"
                    )
                    return

                play_list = list(self.mid_files)
                idx = (
                    0
                    if start_index is None
                    else int(start_index)
                )
                real_mode = "folder"

            else:
                target = self._resolve_start_target()
                if target is None:
                    QMessageBox.critical(
                        self,
                        "錯誤",
                        "請先選擇有效 MIDI。"
                    )
                    return

                play_list = target["list"]
                idx = target["index"]
                real_mode = target["mode"]

        else:
            target = self._resolve_start_target()

            if target is None:
                QMessageBox.critical(
                    self,
                    "錯誤",
                    "請先選擇有效的 MIDI 檔案。"
                )
                return

            play_list = target["list"]
            idx = target["index"]
            real_mode = target["mode"]

        if not play_list:
            return

        idx = max(0, min(idx, len(play_list) - 1))

        self._save_settings()

        self.btn_play_pause.setEnabled(False)
        self.combo_instrument.setEnabled(False)
        self.btn_new_instrument.setEnabled(False)
        self.btn_edit_instrument.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_prev.setEnabled(len(play_list) > 1)
        self.btn_next.setEnabled(len(play_list) > 1)

        self.btn_play_pause.setText("播放中…")
        self.lbl_state.setText("● 播放中")
        self.lbl_state.setObjectName("statePlaying")
        self.lbl_state.setStyleSheet(
            "color:#8C76EF;font-weight:700;"
        )

        self.progress.setValue(0)
        self.lbl_elapsed.setText("00:00")
        self.lbl_current_song.setText(
            os.path.basename(play_list[idx])
        )
        self.lbl_current_index.setText(
            f"{idx + 1:02d} / {len(play_list):02d}"
        )

        self._log(
            f"▶ 開始：{os.path.basename(play_list[idx])} "
            f"| 樂器：{self.combo_instrument.currentText()} "
            f"| 模式：{self._mode_name()}"
        )

        self.worker_thread = QThread()

        self.worker = PlayWorker(
            mode=real_mode,
            play_list=play_list,
            start_index=idx,
            settings=self._settings_dict()
        )

        self.worker.moveToThread(self.worker_thread)

        self.worker_thread.started.connect(
            self.worker.run
        )

        self.worker.finished.connect(
            self.worker_thread.quit
        )
        self.worker.finished.connect(
            self.worker.deleteLater
        )

        self.worker_thread.finished.connect(
            self.worker_thread.deleteLater
        )

        self.worker.log.connect(self._log)
        self.worker.status.connect(
            self.statusBar().showMessage
        )

        self.worker.select_folder_index.connect(
            self._select_folder_row
        )
        self.worker.select_playlist_index.connect(
            self._select_playlist_row
        )

        self.worker.song_started.connect(
            self._on_song_started
        )
        self.worker.song_progress.connect(
            self._on_song_progress
        )
        self.worker.song_finished.connect(
            self._on_song_finished
        )

        self.worker_thread.finished.connect(
            self._on_play_finished
        )

        self.worker_thread.start()

    def stop(self):
        if self.worker:
            self.worker.stop()
            self._log("🛑 收到停止指令…")

    def navigate(self, delta: int):
        if not self.worker:
            # 尚未播放時，先調整 UI 選取
            if self.playlist:
                rows = self._selected_playlist_rows()
                current = rows[0] if rows else 0
                target = current + delta
                if 0 <= target < len(self.playlist):
                    self.list_playlist.setCurrentRow(target)
                    self.set_current_file(
                        self.playlist[target]
                    )
            return

        if not self._is_worker_running():
            return

        if delta > 0:
            self._log("⏭ 切到下一首…")
        else:
            self._log("⏮ 切到上一首…")

        self.worker.request_nav(delta)

    # ========================================================
    # Worker callbacks
    # ========================================================
    @Slot(dict)
    def _on_song_started(self, info):
        self.current_info = info

        name = info["name"]
        self.lbl_current_song.setText(name)

        total = float(info["duration"])
        speed = float(info["speed"])

        effective_total = (
            total / speed
            if speed > 0 else total
        )

        self.lbl_total.setText(
            format_time(effective_total)
        )

        self.lbl_bpm.setText(
            f"BPM {info['bpm']:.1f}"
        )

        self.lbl_notes.setText(
            f"音符 {info['notes']}"
        )

        if info["min_note"] is not None:
            self.lbl_range.setText(
                f"音域 {info['min_note']}~{info['max_note']}"
            )
        else:
            self.lbl_range.setText("音域 —")

        self.lbl_playable.setText(
            f"可映射 {info['playable']}/{info['notes']} "
            f"({info['playable_rate']:.1%})"
        )

        self.lbl_auto.setText(
            f"移調 {info['transpose']:+d}"
        )

        self.progress.setValue(0)

        self._log(
            f"🎵 播放：{name} "
            f"| Tr {info['transpose']:+d}"
        )

    @Slot(float, float, float)
    def _on_song_progress(
        self,
        progress,
        elapsed,
        total_text
    ):
        try:
            total = float(total_text)
        except Exception:
            total = 1.0

        self.progress.setValue(
            max(
                0,
                min(
                    1000,
                    int(progress * 1000)
                )
            )
        )

        self.lbl_elapsed.setText(
            format_time(elapsed)
        )

        self.lbl_total.setText(
            format_time(total)
        )

    @Slot()
    def _on_song_finished(self):
        self.progress.setValue(1000)

    @Slot(int)
    def _select_folder_row(self, idx):
        if 0 <= idx < self.list_folder.count():
            self.list_folder.setCurrentRow(idx)

            if idx < len(self.mid_files):
                self.ed_midi.setText(
                    self.mid_files[idx]
                )

    @Slot(int)
    def _select_playlist_row(self, idx):
        if 0 <= idx < self.list_playlist.count():
            self.list_playlist.setCurrentRow(idx)

            if idx < len(self.playlist):
                self.ed_midi.setText(
                    self.playlist[idx]
                )

            self.lbl_current_index.setText(
                f"{idx + 1:02d} / {len(self.playlist):02d}"
            )

    @Slot()
    def _on_play_finished(self):
        self.is_playing = False

        self.combo_instrument.setEnabled(True)
        self.btn_new_instrument.setEnabled(True)
        self.btn_edit_instrument.setEnabled(True)
        self.btn_play_pause.setEnabled(True)
        self.btn_stop.setEnabled(False)

        has_playlist = len(self.playlist) > 1
        has_folder = len(self.mid_files) > 1

        self.btn_prev.setEnabled(
            has_playlist or has_folder
        )
        self.btn_next.setEnabled(
            has_playlist or has_folder
        )

        self.btn_play_pause.setText("開始播放")

        self.lbl_state.setText("● 就緒")
        self.lbl_state.setStyleSheet(
            "color:#16A34A;font-weight:700;"
        )

        self.statusBar().showMessage("就緒")

        # 不要立刻清掉 worker，讓 QThread finished/刪除流程自然完成。
        # 下一次 start 前，清除舊參考。
        old_thread = self.worker_thread
        self.worker_thread = None
        self.worker = None

        if old_thread:
            old_thread.deleteLater()

    # ========================================================
    # Close
    # ========================================================
    def closeEvent(self, event):
        self._save_settings()

        if self.worker:
            self.worker.stop()

        if self.worker_thread and self.worker_thread.isRunning():
            self.worker_thread.quit()
            self.worker_thread.wait(1000)

        event.accept()


# ============================================================
# Entry
# ============================================================
def main():
    app = QApplication(sys.argv)

    try:
        app.setFont(
            QFont("Microsoft JhengHei UI", 10)
        )
    except Exception:
        pass

    app.setApplicationName("MIDI AutoPlay")
    app.setOrganizationName("AutoPlayQt")

    window = MainWindow()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
