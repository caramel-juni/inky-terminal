"""Hardware-free integration check for Linux."""
import os, pty, sys, time, subprocess, tempfile, termios
from pathlib import Path
from types import SimpleNamespace

base = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    lib = root / "e-Paper/RaspberryPi_JetsonNano/python/lib"
    lib.mkdir(parents=True)
    (lib / "waveshare_epd.py").write_text("""
class EPD:
    def getbuffer(self, img):
        assert img.size == (800,480)
        return img
    def init(self): pass
    def display(self, img): print('full')
    def init_part(self): pass
    def display_Partial(self, img, *region):
        x,y,r,b = region
        assert 0 <= x < r <= 800 and 0 <= y < b <= 480 and x%8 == r%8 == 0
        print('partial')
    def sleep(self): print('sleep')
import sys
epd7in5_V2=sys.modules[__name__]
""")
    (root / "evdev.py").write_text("""
class ecodes:
    EV_KEY=1
    KEY={1:'KEY_LEFTSHIFT',2:'KEY_A',3:'KEY_LEFTCTRL'}
def InputDevice(path):
    raise OSError("simulation")
""")
    os.environ.pop("WAVESHARE_PYTHON", None)
    os.environ.update(HOME=tmp, INKY_SOCKET=tmp+"/input.sock", PYTHONPATH=tmp, INKY_FULL_ONLY="0")
    sys.path.insert(0,tmp)
    import inky_terminal_service as service
    app = service.InkyTerminal()
    mods = dict.fromkeys(["shift","ctrl","caps","alt"],False)
    for code,val in [(1,1),(2,1),(1,0),(2,1),(3,1),(3,0),(2,1)]:
        key=app.physical_event_to_bytes(SimpleNamespace(type=1,code=code,value=val),mods)
        if key:
            app.handle_key(key)
    assert app.input_line == "Aaa"
    print("Keyboard mapping passed")
    proc=subprocess.Popen([sys.executable,"-u",base/"inky_terminal_service.py"],
        cwd=tmp,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE)
    try:
        for _ in range(100):
            if (root/"input.sock").exists(): break
            time.sleep(.03)
        assert (root/"input.sock").stat().st_mode & 0o777 == 0o600
        for data in [b"write check.txt\r", "café".encode()+b"\x1b[D!\x18"]:
            master,slave=pty.openpty()
            original=termios.tcgetattr(slave)
            with subprocess.Popen([sys.executable,base/"inky-ssh.py"],stdin=slave,cwd=tmp) as h:
                for _ in range(100):
                    if termios.tcgetattr(slave)!=original: break
                    time.sleep(.01)
                os.write(master,data+b"\x1d")
                assert h.wait(timeout=3)==0
                assert termios.tcgetattr(slave)==original
            os.close(master)
            os.close(slave)
            time.sleep(.6)
            assert proc.poll() is None
        assert (root/"check.txt").read_text()=="caf!é\n"
    finally:
        proc.terminate()
        log=proc.communicate(timeout=4)[0]
        print(log)
    assert proc.returncode==0 and b"partial" in log and b"sleep" in log
    assert not (root/"input.sock").exists()
