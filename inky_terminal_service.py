#!/usr/bin/python3
"""INKY systemd service. See README.md for installation."""
import socket
import fcntl
from pathlib import Path
import os
import re
import glob
import sys
import time
import shlex
import signal
import select
import subprocess
import textwrap
from collections import deque
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

# evdev reads the keyboard connected directly to the Raspberry Pi.

from evdev import InputDevice, ecodes
SOCKET = Path(os.getenv("INKY_SOCKET", "/run/inky-terminal/input.sock"))
ROOT = Path(os.environ.get("WAVESHARE_PYTHON", "~/e-Paper/RaspberryPi_JetsonNano/python")).expanduser()
sys.path[:0] = [str(ROOT / "lib"), str(ROOT)]
from waveshare_epd import epd7in5_V2

WIDTH, HEIGHT = 800, 480
from concurrent.futures import ThreadPoolExecutor
from PIL import ImageChops
FULL_REFRESH_EVERY = 40       # Full refresh after this many partial updates
FULL_REFRESH_INTERVAL = 900   # Or after 15 minutes, whichever comes first
MAX_HISTORY = 200
MAX_SCROLLBACK = 1200
OUTPUT_LINES = 1000

BLACK = 0
WHITE = 255

def load_font(size, bold=False):
    candidates = []
    if bold:
        candidates += [
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationMono-Bold.ttf",
        ]
    else:
        candidates += [
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationMono-Regular.ttf",
        ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()

FONT = load_font(15)
SMALL = load_font(12)
BOLD = load_font(16, True)
LARGE = load_font(22, True)

def clean_output(s):
    # Remove terminal colour/control sequences and non-printing controls.
    s = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", s)
    s = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", s)
    s = s.replace("\r", "")
    return "".join(ch for ch in s if ch in "\n\t" or ord(ch) >= 32)

def wrap_text(text, width=92):
    result = []
    for raw in text.splitlines() or [""]:
        if not raw:
            result.append("")
        else:
            result.extend(textwrap.wrap(raw, width=width,
                                        replace_whitespace=False,
                                        drop_whitespace=True) or [""])
    return result

def get_stats():
    def read_file(path, default="?"):
        try:
            return open(path).read().strip()
        except Exception:
            return default

    hostname = read_file("/etc/hostname", "inkypi")
    try:
        uptime = float(read_file("/proc/uptime").split()[0])
        up = f"{int(uptime // 86400)}d {int((uptime % 86400) // 3600)}h {int((uptime % 3600) // 60)}m"
    except Exception:
        up = "?"
    try:
        temp = float(read_file("/sys/class/thermal/thermal_zone0/temp")) / 1000
        temp_s = f"{temp:.1f} C"
    except Exception:
        temp_s = "n/a"
    try:
        with open("/proc/meminfo") as f:
            mem = {line.split(":")[0]: int(line.split()[1]) for line in f if ":" in line}
        total = mem["MemTotal"] / 1024
        avail = mem["MemAvailable"] / 1024
        memory = f"{total-avail:.0f} / {total:.0f} MiB"
    except Exception:
        memory = "?"
    try:
        st = os.statvfs("/")
        disk_total = st.f_blocks * st.f_frsize / 1024**3
        disk_free = st.f_bavail * st.f_frsize / 1024**3
        disk = f"{disk_total-disk_free:.1f} / {disk_total:.1f} GiB"
    except Exception:
        disk = "?"
    try:
        ip = subprocess.check_output(
            "hostname -I", shell=True, text=True, stderr=subprocess.DEVNULL,
            timeout=1).strip().split()[0]
    except Exception:
        ip = "offline"
    try:
        ssid = subprocess.check_output(
            ["iwgetid", "-r"], text=True, stderr=subprocess.DEVNULL,
            timeout=1).strip() or "not connected"
    except Exception:
        ssid = "not connected"
    return hostname, up, temp_s, memory, disk, ip, ssid

class InkyTerminal:
    def __init__(self):
        self.epd = epd7in5_V2.EPD()
        self.full_only = (os.getenv("INKY_FULL_ONLY") == "1" or
                          not all(hasattr(self.epd, k) for k in ("init_part", "display_Partial")))
        self.screen = "terminal"
        self.input_line = ""
        self.cursor = 0
        self.history = []
        self.history_index = None
        self.scrollback = deque(maxlen=MAX_SCROLLBACK)
        self.scroll_offset = 0
        self.status = "READY"
        self.previous = None
        self.job = None
        self.redraw = False
        self.timing = os.getenv("INKY_TIMING") == "1"
        self.partial_mode = False
        self.partial_updates = 0
        self.last_full_refresh = 0.0
        self.render_pending = False
        self.running = None
        self.running_command = ""
        self.running_buffer = b""
        self.running_since = 0
        self.exit_requested = False
        self.last_command = ""
        self.cwd = os.getcwd()
        self.doc_path = None
        self.doc_lines = [""]
        self.doc_row = 0
        self.doc_col = 0
        self.doc_scroll = 0
        self.doc_dirty = False
        self.prompt_user = os.environ.get("USER", "juni")
        self.prompt_host = os.uname().nodename
        self.prompt_path = self.cwd
        self.add_line("INKY terminal ready. Type 'help' for built-in commands.")
        self.add_line("F1 terminal | F2 dashboard | F3 clear | PgUp/PgDn scroll")
        self.add_line("")

    def add_line(self, line):
        for item in wrap_text(str(line), 94):
            self.scrollback.append(item)

    def prompt(self):
        home = os.path.expanduser("~")
        path = self.cwd.replace(home, "~", 1) if self.cwd.startswith(home) else self.cwd
        return f"{self.prompt_user}@{self.prompt_host}:{path}$ "

    def execute(self, command):
        command = command.strip()
        if not command:
            return
        if not self.history or self.history[-1] != command:
            self.history.append(command)
            self.history = self.history[-MAX_HISTORY:]
        self.history_index = None
        self.last_command = command
        self.add_line(self.prompt() + command)
        self.input_line = ""
        self.cursor = 0
        self.scroll_offset = 0

        if command in ("exit", "logout", "quit"):
            self.exit_requested = True
            return
        if command == "help":
            self.add_line("Shell commands run through /bin/bash. Built-ins: help, clear, exit, dashboard, terminal, write, open, edit.")
            self.add_line("Writing: write [file] creates/opens a document; open/edit [file] opens an existing document.")
            self.add_line("Editor: Ctrl+S save | Ctrl+X save and close | arrows move | PgUp/PgDn scroll.")
            self.add_line("F1 terminal | F2 dashboard | F3 clear | PgUp/PgDn scroll | Up/Down history")
            return
        if command == "clear":
            self.scrollback.clear()
            return
        if command == "dashboard":
            self.screen = "dashboard"
            return
        if command == "terminal":
            self.screen = "terminal"
            return

        # Built-in text editor: avoids launching a full-screen program without a TTY.
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = []
        if parts and parts[0] in ("write", "new"):
            if len(parts) > 2:
                self.add_line("Usage: write [filename]")
            else:
                self.open_document(parts[1] if len(parts) == 2 else ("draft-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".txt"), create=True)
            return
        if parts and parts[0] in ("open", "edit"):
            if len(parts) != 2:
                self.add_line(f"Usage: {parts[0]} filename")
            else:
                self.open_document(parts[1], create=False)
            return

        # Handle cd in the parent process so the prompt follows directory changes.
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = []
        if parts and parts[0] == "cd" and len(parts) <= 2:
            target = os.path.expandvars(os.path.expanduser(parts[1] if len(parts) == 2 else "~"))
            if not os.path.isabs(target):
                target = os.path.join(self.cwd, target)
            try:
                self.cwd = os.path.abspath(target)
                if not os.path.isdir(self.cwd):
                    raise NotADirectoryError(self.cwd)
                self.add_line(f"[cwd] {self.cwd}")
            except Exception as e:
                self.add_line(f"cd: {e}")
            return

        env = os.environ.copy()
        env["TERM"] = "dumb"
        try:
            self.running = subprocess.Popen(
                command, shell=True, executable="/bin/bash",
                cwd=self.cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, bufsize=0, env=env,
                start_new_session=True
            )
            os.set_blocking(self.running.stdout.fileno(), False)
            self.running_command = command
            self.running_since = time.time()
            self.status = "RUNNING"
        except Exception as e:
            self.add_line(f"launch error: {e}")
            self.running = None

    def open_document(self, filename=None, create=False):
        if filename:
            path = os.path.expandvars(os.path.expanduser(filename))
            if not os.path.isabs(path):
                path = os.path.join(self.cwd, path)
            path = os.path.abspath(path)
        else:
            path = None

        if path and os.path.exists(path) and not create:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
                self.doc_lines = content.splitlines()
                if not self.doc_lines:
                    self.doc_lines = [""]
                self.doc_path = path
                self.doc_dirty = False
            except Exception as e:
                self.add_line(f"Cannot open {path}: {e}")
                self.screen = "terminal"
                return
        elif path and create:
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        self.doc_lines = f.read().splitlines() or [""]
                    self.doc_dirty = False
                except Exception as e:
                    self.add_line(f"Cannot open {path}: {e}")
                    return
            else:
                parent = os.path.dirname(path)
                if not os.path.isdir(parent):
                    self.add_line(f"Directory does not exist: {parent}")
                    return
                self.doc_lines = [""]
                self.doc_dirty = True
            self.doc_path = path
        else:
            self.doc_path = None
            self.doc_lines = [""]
            self.doc_dirty = True

        self.doc_row = 0
        self.doc_col = 0
        self.doc_scroll = 0
        self.screen = "editor"
        self.request_render(force=True)

    def save_document(self):
        if not self.doc_path:
            self.add_line("Document has no filename. Close with Ctrl+X and use: write filename")
            return
        try:
            parent = os.path.dirname(self.doc_path)
            if not os.path.isdir(parent):
                raise FileNotFoundError(parent)
            temp_path = self.doc_path + ".inky-tmp"
            with open(temp_path, "w", encoding="utf-8", newline="") as f:
                f.write("\n".join(self.doc_lines))
                if self.doc_lines:
                    f.write("\n")
            os.replace(temp_path, self.doc_path)
            self.doc_dirty = False
            self.status = "SAVED"
        except Exception as e:
            self.status = "SAVE ERROR"
            self.add_line(f"Save failed: {e}")
        self.request_render(force=True)

    def editor_key(self, data):
        if data in (b"\x13",):  # Ctrl+S
            self.save_document()
            return
        if data in (b"\x18",):  # Ctrl+X
            if self.doc_dirty:
                self.save_document()
                if self.doc_dirty:
                    return
            self.screen = "terminal"
            self.status = "READY"
            self.request_render(force=True)
            return

        if data in (b"\x1b[A",):
            self.doc_row = max(0, self.doc_row - 1)
            self.doc_col = min(self.doc_col, len(self.doc_lines[self.doc_row]))
        elif data in (b"\x1b[B",):
            self.doc_row = min(len(self.doc_lines) - 1, self.doc_row + 1)
            self.doc_col = min(self.doc_col, len(self.doc_lines[self.doc_row]))
        elif data in (b"\x1b[C",):
            if self.doc_col < len(self.doc_lines[self.doc_row]):
                self.doc_col += 1
            elif self.doc_row < len(self.doc_lines) - 1:
                self.doc_row += 1
                self.doc_col = 0
        elif data in (b"\x1b[D",):
            if self.doc_col > 0:
                self.doc_col -= 1
            elif self.doc_row > 0:
                self.doc_row -= 1
                self.doc_col = len(self.doc_lines[self.doc_row])
        elif data in (b"\x1b[H", b"\x1bOH"):
            self.doc_col = 0
        elif data in (b"\x1b[F", b"\x1bOF"):
            self.doc_col = len(self.doc_lines[self.doc_row])
        elif data == b"\x1b[5~":
            self.doc_row = max(0, self.doc_row - 18)
        elif data == b"\x1b[6~":
            self.doc_row = min(len(self.doc_lines) - 1, self.doc_row + 18)
        elif data in (b"\x7f", b"\x08"):
            if self.doc_col:
                line = self.doc_lines[self.doc_row]
                self.doc_lines[self.doc_row] = line[:self.doc_col-1] + line[self.doc_col:]
                self.doc_col -= 1
                self.doc_dirty = True
            elif self.doc_row > 0:
                previous_len = len(self.doc_lines[self.doc_row - 1])
                self.doc_lines[self.doc_row - 1] += self.doc_lines.pop(self.doc_row)
                self.doc_row -= 1
                self.doc_col = previous_len
                self.doc_dirty = True
        elif data in (b"\x1b[3~",):
            line = self.doc_lines[self.doc_row]
            if self.doc_col < len(line):
                self.doc_lines[self.doc_row] = line[:self.doc_col] + line[self.doc_col+1:]
                self.doc_dirty = True
            elif self.doc_row < len(self.doc_lines) - 1:
                self.doc_lines[self.doc_row] += self.doc_lines.pop(self.doc_row + 1)
                self.doc_dirty = True
        elif data in (b"\r", b"\n"):
            line = self.doc_lines[self.doc_row]
            self.doc_lines[self.doc_row] = line[:self.doc_col]
            self.doc_lines.insert(self.doc_row + 1, line[self.doc_col:])
            self.doc_row += 1
            self.doc_col = 0
            self.doc_dirty = True
        elif data == b"\t":
            self.doc_lines[self.doc_row] = (
                self.doc_lines[self.doc_row][:self.doc_col] + "    " +
                self.doc_lines[self.doc_row][self.doc_col:]
            )
            self.doc_col += 4
            self.doc_dirty = True
        elif data and data[0] >= 32:
            try:
                chars = data.decode("utf-8")
            except UnicodeDecodeError:
                return
            line = self.doc_lines[self.doc_row]
            self.doc_lines[self.doc_row] = line[:self.doc_col] + chars + line[self.doc_col:]
            self.doc_col += len(chars)
            self.doc_dirty = True

        # Keep the insertion point visible in the viewport.
        if self.doc_row < self.doc_scroll:
            self.doc_scroll = self.doc_row
        elif self.doc_row >= self.doc_scroll + 19:
            self.doc_scroll = self.doc_row - 18
        self.request_render()

    def render_editor(self):
        img = Image.new("1", (WIDTH, HEIGHT), 1)
        d = ImageDraw.Draw(img)
        name = os.path.basename(self.doc_path) if self.doc_path else "[untitled]"
        dirty = " *" if self.doc_dirty else ""
        self.draw_header(d, "writing // " + name + dirty)
        d.text((12, 42), "CTRL+S SAVE   CTRL+X SAVE & CLOSE   F1 TERMINAL   F2 DASHBOARD",
               font=SMALL, fill=BLACK)
        d.line((10, 61, WIDTH-10, 61), fill=BLACK, width=1)

        visible = 19
        for screen_row in range(visible):
            row = self.doc_scroll + screen_row
            if row >= len(self.doc_lines):
                break
            y = 70 + screen_row * 19
            d.text((12, y), f"{row+1:03d}", font=SMALL, fill=BLACK)
            text = self.doc_lines[row]
            columns = int((WIDTH - 68) / d.textlength("M", font=FONT))
            start = max(0, self.doc_col - columns + 1) if row == self.doc_row else 0
            d.text((55, y), text[start:start+columns], font=FONT, fill=BLACK)
            if row == self.doc_row:
                x = 55 + round(d.textlength(text[start:self.doc_col], font=FONT))
                d.line((x, y+18, x+7, y+18), fill=BLACK)

        d.line((10, 438, WIDTH-10, 438), fill=BLACK, width=1)
        status = f"{'MODIFIED' if self.doc_dirty else 'SAVED'} | line {self.doc_row+1}/{len(self.doc_lines)} | col {self.doc_col+1}"
        d.text((12, 445), status[:100], font=SMALL, fill=BLACK)
        return img

    def poll_process(self):
        if not self.running:
            return
        fd = self.running.stdout.fileno()
        try:
            data = os.read(fd, 8192)
        except BlockingIOError:
            data = None
        except OSError:
            data = b""
        if data:
            self.running_buffer += data
            while b"\n" in self.running_buffer:
                line, self.running_buffer = self.running_buffer.split(b"\n", 1)
                self.add_line(clean_output(line.decode("utf-8", "replace")))
            self.request_render()
        code = self.running.poll()
        if code is not None:
            try:
                rest = os.read(fd, 8192)
            except Exception:
                rest = b""
            if rest:
                self.running_buffer += rest
            if self.running_buffer:
                self.add_line(clean_output(self.running_buffer.decode("utf-8", "replace")))
                self.running_buffer = b""
            self.add_line(f"[exit {code}]")
            self.running = None
            self.status = "READY"
            self.request_render()

    def interrupt(self):
        if self.running:
            try:
                os.killpg(os.getpgid(self.running.pid), signal.SIGINT)
                self.status = "INTERRUPTING"
            except Exception:
                pass
        else:
            self.input_line = ""
            self.cursor = 0
            self.request_render()

    def history_move(self, direction):
        if not self.history:
            return
        if self.history_index is None:
            if direction < 0:
                self.history_index = len(self.history) - 1
        else:
            self.history_index = max(0, min(len(self.history) - 1,
                                            self.history_index + direction))
        if self.history_index is not None:
            self.input_line = self.history[self.history_index]
            self.cursor = len(self.input_line)
            self.request_render()

    def handle_key(self, data):
        if data == b"\x1bOS":
            data = b"\x1b[14~"
        if self.screen == "editor" and data in (b"\x1bOP", b"\x1bOQ", b"\x1b[11~", b"\x1b[12~"):
            if self.doc_dirty:
                self.save_document()
                if self.doc_dirty:
                    return
        # Writing mode has its own editing/navigation keys.
        if self.screen == "editor":
            if data in (b"\x1bOP", b"\x1b[11~"):
                self.screen = "terminal"; self.request_render(force=True); return
            if data in (b"\x1bOQ", b"\x1b[12~"):
                self.screen = "dashboard"; self.request_render(force=True); return
            self.editor_key(data)
            return
        # Function/navigation keys arrive as escape sequences.
        if data in (b"\x1bOP", b"\x1b[11~"):  # F1
            self.screen = "terminal"; self.request_render(); return
        if data in (b"\x1bOQ", b"\x1b[12~"):  # F2
            self.screen = "dashboard"; self.request_render(); return
        if data in (b"\x1bOR", b"\x1b[13~"):  # F3
            self.scrollback.clear(); self.scroll_offset = 0; self.request_render(); return
        if data in (b"\x1b[14~",):  # F4 opens an untitled writing buffer
            draft = "draft-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".txt"; self.open_document(draft, create=True); return
        if data in (b"\x1b[15~",):  # F5
            self.request_render(force=True); return
        if data == b"\x1b[5~":  # PgUp
            self.scroll_offset = min(max(0, len(self.scrollback)-1), self.scroll_offset + 18)
            self.request_render(); return
        if data == b"\x1b[6~":  # PgDn
            self.scroll_offset = max(0, self.scroll_offset - 18)
            self.request_render(); return
        if data in (b"\x1b[A",): self.history_move(-1); return
        if data in (b"\x1b[B",): self.history_move(1); return
        if data in (b"\x1b[C",): self.cursor = min(len(self.input_line), self.cursor+1); self.request_render(); return
        if data in (b"\x1b[D",): self.cursor = max(0, self.cursor-1); self.request_render(); return
        if data == b"\x1b[H" or data == b"\x1bOH": self.cursor = 0; self.request_render(); return
        if data == b"\x1b[F" or data == b"\x1bOF": self.cursor = len(self.input_line); self.request_render(); return

        if data in (b"\x04",):  # Ctrl-D
            if not self.input_line:
                self.exit_requested = True
            return
        if data in (b"\x03",): self.interrupt(); return
        if data in (b"\x0c",):  # Ctrl-L
            self.scrollback.clear(); self.scroll_offset = 0; self.request_render(); return
        if data in (b"\r", b"\n"):
            self.execute(self.input_line)
            self.request_render(force=True)
            return
        if data in (b"\x7f", b"\x08"):
            if self.cursor > 0:
                self.input_line = self.input_line[:self.cursor-1] + self.input_line[self.cursor:]
                self.cursor -= 1
                self.request_render()
            return
        if data == b"\x1b[3~":  # Delete
            if self.cursor < len(self.input_line):
                self.input_line = self.input_line[:self.cursor] + self.input_line[self.cursor+1:]
                self.request_render()
            return
        # Ignore other control characters and decode ordinary UTF-8 input.
        if data and data[0] >= 32:
            try:
                chars = data.decode("utf-8")
            except UnicodeDecodeError:
                return
            self.input_line = self.input_line[:self.cursor] + chars + self.input_line[self.cursor:]
            self.cursor += len(chars)
            self.request_render()


    def physical_event_to_bytes(self, event, modifiers):
        """Translate Linux evdev key-down events into the same bytes as SSH."""
        if event.type != ecodes.EV_KEY:
            return None

        key = ecodes.KEY[event.code] if event.code in ecodes.KEY else ""
        if isinstance(key, list):
            key = key[0]
        if key in ("KEY_LEFTSHIFT", "KEY_RIGHTSHIFT"):
            modifiers["shift"] = event.value != 0
            return None
        if key in ("KEY_LEFTCTRL", "KEY_RIGHTCTRL"):
            modifiers["ctrl"] = event.value != 0
            return None
        if key in ("KEY_LEFTALT", "KEY_RIGHTALT"):
            modifiers["alt"] = event.value != 0
            return None
        if key == "KEY_CAPSLOCK" and event.value == 1:
            modifiers["caps"] = not modifiers["caps"]
            return None
        if event.value not in (1, 2):
            return None

        special = {
            "KEY_ENTER": b"\r", "KEY_KPENTER": b"\r",
            "KEY_BACKSPACE": b"\x7f", "KEY_TAB": b"\t",
            "KEY_ESC": b"\x1b", "KEY_SPACE": b" ",
            "KEY_UP": b"\x1b[A", "KEY_DOWN": b"\x1b[B",
            "KEY_RIGHT": b"\x1b[C", "KEY_LEFT": b"\x1b[D",
            "KEY_HOME": b"\x1b[H", "KEY_END": b"\x1b[F",
            "KEY_PAGEUP": b"\x1b[5~", "KEY_PAGEDOWN": b"\x1b[6~",
            "KEY_DELETE": b"\x1b[3~",
            "KEY_F1": b"\x1bOP", "KEY_F2": b"\x1bOQ",
            "KEY_F3": b"\x1bOR", "KEY_F4": b"\x1b[14~",
            "KEY_F5": b"\x1b[15~",
        }
        if key in special:
            return special[key]

        # Ctrl+A through Ctrl+Z. Keep Ctrl+C/D/L/S/X semantics consistent
        # with the SSH keyboard path.
        if modifiers["ctrl"]:
            if key.startswith("KEY_") and len(key) == 5 and "A" <= key[-1] <= "Z":
                return bytes([ord(key[-1]) - 64])
            if key == "KEY_LEFTBRACE":
                return b"\x1b"
            return None

        letters = {
            "KEY_A":"a","KEY_B":"b","KEY_C":"c","KEY_D":"d","KEY_E":"e",
            "KEY_F":"f","KEY_G":"g","KEY_H":"h","KEY_I":"i","KEY_J":"j",
            "KEY_K":"k","KEY_L":"l","KEY_M":"m","KEY_N":"n","KEY_O":"o",
            "KEY_P":"p","KEY_Q":"q","KEY_R":"r","KEY_S":"s","KEY_T":"t",
            "KEY_U":"u","KEY_V":"v","KEY_W":"w","KEY_X":"x","KEY_Y":"y","KEY_Z":"z",
        }
        digits = {
            "KEY_1":("1","!"), "KEY_2":("2","@"), "KEY_3":("3","#"),
            "KEY_4":("4","$"), "KEY_5":("5","%"), "KEY_6":("6","^"),
            "KEY_7":("7","&"), "KEY_8":("8","*"), "KEY_9":("9","("),
            "KEY_0":("0",")"),
        }
        punctuation = {
            "KEY_MINUS":("-", "_"), "KEY_EQUAL":("=", "+"),
            "KEY_LEFTBRACE":("[", "{"), "KEY_RIGHTBRACE":("]", "}"),
            "KEY_BACKSLASH":("\\", "|"), "KEY_SEMICOLON":(";", ":"),
            "KEY_APOSTROPHE":("'", '"'), "KEY_GRAVE":("`", "~"),
            "KEY_COMMA":(",", "<"), "KEY_DOT":(".", ">"),
            "KEY_SLASH":("/", "?"),
        }

        if key in letters:
            upper = modifiers["shift"] ^ modifiers["caps"]
            char = letters[key].upper() if upper else letters[key]
        elif key in digits:
            char = digits[key][1 if modifiers["shift"] else 0]
        elif key in punctuation:
            char = punctuation[key][1 if modifiers["shift"] else 0]
        elif key == "KEY_KPDOT":
            char = "."
        elif key in ("KEY_KP0","KEY_KP1","KEY_KP2","KEY_KP3","KEY_KP4",
                     "KEY_KP5","KEY_KP6","KEY_KP7","KEY_KP8","KEY_KP9"):
            char = key[-1]
        else:
            return None
        return char.encode("utf-8")

    def request_render(self, force=False):
        self.render_pending = True
        self.redraw |= force

    def draw_header(self, draw, title):
        draw.rectangle((0, 0, WIDTH, 34), fill=BLACK)
        draw.text((12, 7), "INKY // FIELD TERMINAL", font=BOLD, fill=WHITE)
        draw.text((WIDTH-260, 9), title.upper(), font=SMALL, fill=WHITE)
        draw.line((0, 35, WIDTH, 35), fill=BLACK, width=2)

    def render_terminal(self):
        img = Image.new("1", (WIDTH, HEIGHT), 1)
        d = ImageDraw.Draw(img)
        self.draw_header(d, "terminal")
        line_h = 19
        visible = 20
        lines = list(self.scrollback)
        end = max(0, len(lines) - self.scroll_offset)
        start = max(0, end - visible)
        shown = lines[start:end]
        y = 46
        for line in shown:
            d.text((12, y), line[:96], font=FONT, fill=BLACK)
            y += line_h

        # Prompt and editable line, shown even before Enter.
        prompt = self.prompt()
        d.line((10, 430, WIDTH-10, 430), fill=BLACK, width=1)
        d.text((12, 438), prompt[-34:], font=SMALL, fill=BLACK)
        available = max(8, 94 - len(prompt[-34:]))
        display_line = self.input_line
        # Keep the cursor visible if the input exceeds the available width.
        start_cursor = max(0, self.cursor - available + 1)
        visible_input = display_line[start_cursor:start_cursor+available]
        d.text((12 + d.textlength(prompt[-34:], font=SMALL), 438),
               visible_input, font=SMALL, fill=BLACK)
        cursor_x = 12 + d.textlength(prompt[-34:] + visible_input[:max(0, self.cursor-start_cursor)], font=SMALL)
        d.line((round(cursor_x), 455, round(cursor_x)+6, 455), fill=BLACK)
        footer = f"{self.status} | history {len(self.history)} | PgUp/PgDn scroll | F1 terminal F2 dashboard F4 write"
        d.text((12, 462), footer[:110], font=SMALL, fill=BLACK)
        return img

    def render_dashboard(self):
        img = Image.new("1", (WIDTH, HEIGHT), 1)
        d = ImageDraw.Draw(img)
        self.draw_header(d, "system dashboard")
        hostname, up, temp, memory, disk, ip, ssid = get_stats()
        d.text((24, 58), hostname.upper(), font=LARGE, fill=BLACK)
        d.text((24, 94), datetime.now().strftime("%A %d %B %Y   %H:%M:%S"), font=FONT, fill=BLACK)
        d.line((24, 124, WIDTH-24, 124), fill=BLACK, width=1)
        cards = [
            ("UPTIME", up), ("CPU TEMPERATURE", temp),
            ("MEMORY USED", memory), ("ROOT STORAGE USED", disk),
            ("NETWORK ADDRESS", ip), ("WI-FI NETWORK", ssid or "not connected"),
        ]
        positions = [(24, 150), (410, 150), (24, 238), (410, 238), (24, 326), (410, 326)]
        for (label, value), (x, y) in zip(cards, positions):
            d.rectangle((x, y, x+350, y+66), outline=BLACK, width=2)
            d.text((x+12, y+8), label, font=SMALL, fill=BLACK)
            d.text((x+12, y+31), str(value)[:36], font=BOLD, fill=BLACK)
        d.line((24, 414, WIDTH-24, 414), fill=BLACK, width=1)
        d.text((24, 430), "F1 TERMINAL     F2 DASHBOARD     F4 WRITE     F5 REFRESH     CTRL+D EXIT", font=SMALL, fill=BLACK)
        d.text((24, 454), "Battery telemetry: not configured (requires a voltage sensor / ADC).", font=SMALL, fill=BLACK)
        return img

    def render(self, force=False):
        # Never queue stale images. Only the main loop reads mutable UI state.
        if self.job is not None:
            return
        started = time.monotonic()
        if self.screen == "dashboard":
            img = self.render_dashboard()
        elif self.screen == "editor":
            img = self.render_editor()
        else:
            img = self.render_terminal()
        self.render_pending = False
        force |= self.redraw
        self.redraw = False
        box = (0, 0, WIDTH, HEIGHT)
        if self.previous is not None and not force:
            diff = ImageChops.difference(img, self.previous).getbbox()
            if not diff:
                return
        self.job = self.pool.submit(self.transfer, img, box, started)
        self.job.add_done_callback(lambda _: self.notify.send(b"r"))

    def transfer(self, img, box, started):
        now = time.monotonic()
        buffer = self.epd.getbuffer(img.copy())

        try:
            do_full = (
                not self.partial_mode
                or self.partial_updates >= FULL_REFRESH_EVERY
                or (now - self.last_full_refresh) >= FULL_REFRESH_INTERVAL
            )

            if do_full:
                # Establish a clean reference image with the normal waveform.
                if self.epd.init() not in (0, None):
                    raise RuntimeError("Display initialisation failed")
                self.epd.display(buffer)

                # Prepare the controller for fast, non-flashing partial updates.
                result = None if self.full_only else self.epd.init_part()
                if result not in (None, 0):
                    self.full_only = True
                    print("Partial initialisation failed, using full refresh")

                self.partial_mode = not self.full_only
                self.partial_updates = 0
                self.last_full_refresh = time.monotonic()
            else:
                # The Waveshare Python driver's partial routine expects the
                # complete 800x480 framebuffer, even when using a partial window.
                self.epd.display_Partial(buffer, *box)
                self.partial_updates += 1

            if self.timing:
                region = "full" if do_full else f"partial {box}"
                print(f"INKY {region} draw={(now-started)*1000:.1f}ms "
                      f"driver={(time.monotonic()-now)*1000:.1f}ms")
            self.previous = img

        except Exception as e:
            self.partial_mode = False
            if do_full:
                raise
            print(f"Partial refresh failed: {e}. Retrying full display.")
            self.full_only = True
            self.transfer(img, box, started)

    def run(self, listener):
        boards = {}
        peers = set()
        retry = 0
        errors = set()

        def stop(*_):
            self.exit_requested = True

        wake, self.notify = socket.socketpair()
        self.pool = ThreadPoolExecutor(max_workers=1)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            self.render(force=True)
            print("Display starting, listening on", SOCKET)
            while not self.exit_requested:
                if time.monotonic() >= retry:
                    retry = time.monotonic() + 2
                    paths = set(glob.glob("/dev/input/by-id/*-event-kbd"))
                    for path in boards.keys() - paths:
                        boards.pop(path)[0].close()
                    for path in paths - boards.keys():
                        dev = None
                        try:
                            dev = InputDevice(path)
                            dev.grab()  # Keep keystrokes out of the Linux console.
                            boards[path] = (dev, dict.fromkeys(("shift","ctrl","alt","caps"), False))
                            errors.discard(path)
                            print("Keyboard connected", path)
                        except OSError as exc:
                            if dev is not None:
                                dev.close()
                            if path not in errors:
                                print("Keyboard unavailable", path, exc)
                                errors.add(path)
                sources = [wake, listener, *peers, *(d.fd for d, _ in boards.values())]
                ready, _, _ = select.select(sources, [], [], 0.08)
                if wake in ready:
                    wake.recv(1)
                    self.job.result()
                    self.job = None
                if listener in ready:
                    try:
                        peer, _ = listener.accept()
                    except (BlockingIOError, ConnectionAbortedError):
                        pass
                    else:
                        if len(peers) < 8:
                            peers.add(peer)
                        else:
                            peer.close()
                for peer in peers.intersection(ready):
                    try:
                        data = peer.recv(64)
                    except OSError:
                        data = b""
                    if data:
                        self.handle_key(data)
                    else:
                        peers.remove(peer)
                        peer.close()
                for path, (dev, mods) in list(boards.items()):
                    if dev.fd not in ready:
                        continue
                    try:
                        events = list(dev.read())
                    except BlockingIOError:
                        continue
                    except OSError:
                        boards.pop(path)
                        dev.close()
                        print("Keyboard disconnected", path)
                        continue
                    for event in events:
                        key = self.physical_event_to_bytes(event, mods)
                        if key:
                            self.handle_key(key)
                self.poll_process()
                if self.render_pending:
                    self.render()
        finally:
            for peer in peers:
                peer.close()
            for dev, _ in boards.values():
                dev.close()
            if self.running:
                try:
                    os.killpg(self.running.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self.pool.shutdown(wait=True)
            wake.close()
            self.notify.close()
            self.epd.sleep()


if __name__ == "__main__":
    os.umask(0o077)
    with open(str(SOCKET) + ".lock", "a") as lock, socket.socket(
            socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        SOCKET.unlink(missing_ok=True)
        listener.bind(str(SOCKET))
        try:
            SOCKET.chmod(0o600)
            listener.listen(8)
            listener.setblocking(False)
            InkyTerminal().run(listener)
        finally:
            SOCKET.unlink(missing_ok=True)
