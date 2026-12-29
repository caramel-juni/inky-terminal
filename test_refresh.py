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
    import socket, threading
    class Listener:
        def __init__(self):
            self.r,self.w=os.pipe()
            self.server,self.client=socket.socketpair(type=socket.SOCK_SEQPACKET)
            os.write(self.w,b'a')
        def fileno(self):
            return self.r
        def accept(self):
            os.read(self.r,1)
            return self.server,None

    frames=[]
    def slow(buffer,*box):
        time.sleep(.15)
        frames.append(box)
    app.epd.display_Partial=slow
    app.input_line=''
    app.cursor=0
    app.timing=True
    listener=Listener()
    def type_keys():
        time.sleep(.1)
        for key in b'abcdefghij':
            listener.client.send(bytes([key]))
            time.sleep(.015)
        time.sleep(.5)
        listener.client.send(b'\x1b[C')
        time.sleep(.25)
        listener.client.send(b'\x0c')
        listener.client.send(b'\x7f')
        time.sleep(.25)
        listener.client.close()
    worker=threading.Thread(target=type_keys)
    worker.start()
    timer=threading.Timer(1.6,lambda:setattr(app,'exit_requested',True))
    timer.start()
    app.run(listener)
    worker.join()
    assert app.input_line=='abcdefghi'
    assert app.previous.tobytes()==app.render_terminal().tobytes()
    assert 2<=len(frames)<=5
    assert all(box == (0,0,800,480) for box in frames)
    print('Burst and final image passed', frames)

    app.cursor=2
    first=app.render_terminal()
    app.cursor=3
    second=app.render_terminal()
    assert service.ImageChops.difference(first,second).getbbox()[1::2]==(455,456)
    app.doc_lines=["a"*150]
    app.doc_col=149
    assert app.render_editor().crop((55,88,790,89)).getextrema()==(0,1)
    print("Cursor checks passed")
