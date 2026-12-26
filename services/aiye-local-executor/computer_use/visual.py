"""Client-area imaging and addressed input, only on a CU desktop."""
import base64
import ctypes as ct
import hashlib
import io
import json
import sys
import time
from pathlib import Path

import win32gui as gui
import win32process
import win32service
import win32ui
from PIL import Image, ImageChops


def capture(hwnd):
    _, _, w, h = gui.GetClientRect(hwnd)
    if min(w,h) < 1 or w*h > 16000000:
        raise ValueError("invalid surface size")
    dc = gui.GetDC(hwnd)
    src = win32ui.CreateDCFromHandle(dc)
    mem = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(src,w,h)
    old = mem.SelectObject(bmp)
    try:
        if not ct.windll.user32.PrintWindow(hwnd,mem.GetSafeHdc(),3):
            raise RuntimeError("PrintWindow unavailable")
        img = Image.frombytes("RGB",(w,h),bmp.GetBitmapBits(True),"raw","BGRX")
        return img
    finally:
        mem.SelectObject(old)
        gui.DeleteObject(bmp.GetHandle())
        mem.DeleteDC()
        src.DeleteDC()
        gui.ReleaseDC(hwnd,dc)


def frame(img):
    return hashlib.sha256(str(img.size).encode()+img.tobytes()).hexdigest()


def preview(img):
    copy=img.copy()
    copy.thumbnail((720,480))
    buf=io.BytesIO()
    copy.save(buf,"PNG",optimize=True)
    while buf.tell() >= 48000:
        copy.thumbnail((max(1,copy.width*3//4),max(1,copy.height*3//4)))
        buf=io.BytesIO()
        copy.save(buf,"PNG",optimize=True)
    return dict(size=img.size,preview_size=copy.size,frame=frame(img),
                png=base64.b64encode(buf.getvalue()).decode() if buf.tell()<48000 else None)


def run(q):
    user=ct.windll.user32
    user.GetWindowDpiAwarenessContext.restype=ct.c_void_p
    name=q["session"]
    desk=win32service.OpenDesktop(name,0,False,0x1ff)
    if q["op"]=="visual_windows":
        handles=[]
        callback=ct.WINFUNCTYPE(ct.c_int,ct.c_void_p,ct.c_ssize_t)(lambda h,_: handles.append(h) or 1)
        user.EnumDesktopWindows(ct.c_void_p(int(desk)),callback,0)
        return dict(ok=True, windows=[dict(hwnd=h,title=gui.GetWindowText(h)) for h in handles
                    if gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1]==q["pid"]])
    hwnd=int(q["hwnd"])
    def validate():
        handles=[]
        callback=ct.WINFUNCTYPE(ct.c_int,ct.c_void_p,ct.c_ssize_t)(lambda h,_: handles.append(h) or 1)
        user.EnumDesktopWindows(ct.c_void_p(int(desk)),callback,0)
        if hwnd not in handles or win32process.GetWindowThreadProcessId(hwnd)[1]!=q["pid"]:
            raise ValueError("wrong window or session")
        if not gui.IsWindowVisible(hwnd) or gui.IsIconic(hwnd):
            raise ValueError("window not visible")
    validate()
    context=user.GetWindowDpiAwarenessContext(hwnd)
    if not context or not user.SetThreadDpiAwarenessContext(ct.c_void_p(context)):
        raise RuntimeError("DPI context unavailable")
    img=capture(hwnd)
    if q["op"]=="visual":
        if "crop" in q:
            l,t,r,b=q["crop"]
            if not (0<=l<r<=img.width and 0<=t<b<=img.height):
                raise ValueError("invalid crop")
            return dict(ok=True,**preview(img.crop((l,t,r,b))),full_frame=frame(img))
        return dict(ok=True,**preview(img))
    if q["frame"]!=frame(img):
        return dict(ok=False,error="stale frame")
    x,y=int(q["x"]),int(q["y"])
    if not (0<=x<img.width and 0<=y<img.height):
        raise ValueError("outside client")
    child=hwnd
    point=(x,y)
    for _ in range(15):
        hit=gui.ChildWindowFromPointEx(child,point,7)
        if not hit or hit==child:
            break
        point=gui.ScreenToClient(hit,gui.ClientToScreen(child,point))
        child=hit
    validate()
    if win32process.GetWindowThreadProcessId(child)[1]!=q["pid"] or not gui.IsWindowEnabled(child):
        raise ValueError("wrong control")
    pos=(point[0]&65535)|((point[1]&65535)<<16)
    for msg,flags in ((0x200,0),(0x201,1),(0x202,0)):
        gui.PostMessage(child,msg,flags,pos)
        time.sleep(.04)
    for _ in range(8):
        time.sleep(.12)
        validate()
        after=capture(hwnd)
        if after.size!=img.size or frame(after)!=q["frame"]:
            break
    diff=ImageChops.difference(img,after).getbbox() if img.size==after.size else None
    ok=bool(diff)
    if "expect" in q:
        a,b,r,g,v=q["expect"]
        ok=ok and after.getpixel((a,b))==(r,g,v)
    return dict(ok=ok,attempted=True,target=gui.GetClassName(child),point=point,changed=diff,**preview(after))


if __name__=="__main__":
    try:
        result=run(json.loads(Path(sys.argv[1]).read_text(encoding="utf8")))
    except Exception as exc:
        result=dict(ok=False,error=str(exc)[:180],outcome="unknown")
    Path(sys.argv[2]).write_text(json.dumps(result),encoding="utf8")
