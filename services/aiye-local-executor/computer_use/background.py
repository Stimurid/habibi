"""Address a current window with UI Automation's automatic focus disabled."""
import json
import sys
import ctypes
import time
import comtypes.client as com

def act(q):
    u = com.GetModule("UIAutomationCore.dll")
    client = com.CreateObject(u.CUIAutomation8, interface=u.IUIAutomation2)
    client.AutoSetFocus = False
    if client.AutoSetFocus:
        raise RuntimeError("automatic focus still active")
    root = client.ElementFromHandle(q["hwnd"])
    if root.CurrentProcessId != q["pid"]:
        raise RuntimeError("window changed")
    walker = client.ControlViewWalker
    def walk(node, depth=0):
        yield node
        if depth >= 12 or node.CurrentIsPassword:
            return
        child = walker.GetFirstChildElement(node)
        while child:
            yield from walk(child, depth+1)
            child = walker.GetNextSiblingElement(child)
    import itertools
    el = next((x for x in itertools.islice(walk(root),250)
               if ".".join(map(str,x.GetRuntimeId())) == q["key"]), None)
    if not el or el.CurrentProcessId != q["pid"] or el.CurrentIsPassword or not el.CurrentIsEnabled:
        raise RuntimeError("control unavailable")
    def pattern(name):
        return el.GetCurrentPattern(getattr(u,"UIA_"+name+"PatternId")).QueryInterface(
            getattr(u,"IUIAutomation"+name+"Pattern"))
    op, value = q["op"], q.get("value")
    if ctypes.windll.user32.GetForegroundWindow() != q["before"]:
        raise RuntimeError("desktop changed")
    if op == "range":
        p = pattern("RangeValue")
        p.SetValue(float(value))
        check = lambda: p.CurrentValue == float(value)
    elif op == "set" and isinstance(value,str):
        p = pattern("Value")
        if p.CurrentIsReadOnly:
            raise RuntimeError("read only")
        p.SetValue(value)
        check = lambda: p.CurrentValue == value
    elif op == "toggle" and value in ("Off","On"):
        p = pattern("Toggle")
        check = lambda: p.CurrentToggleState == int(value=="On")
        if not check():
            p.Toggle()
    elif op == "scroll" and 0 <= float(value) <= 100:
        p = pattern("Scroll")
        p.SetScrollPercent(-1,float(value))
        check = lambda: abs(p.CurrentVerticalScrollPercent-float(value)) < 1
    elif op == "expand" and value in ("Expanded","Collapsed"):
        p = pattern("ExpandCollapse")
        (p.Expand if value=="Expanded" else p.Collapse)()
        check = lambda: p.CurrentExpandCollapseState == int(value=="Expanded")
    elif op == "invoke" and q.get("expect_id"):
        cond = client.CreatePropertyCondition(u.UIA_AutomationIdPropertyId,q["expect_id"])
        check = lambda: bool(root.FindFirst(u.TreeScope_Descendants,cond))
        if check():
            raise RuntimeError("already present")
        pattern("Invoke").Invoke()
    else:
        raise ValueError("unsupported operation or value")
    for _ in range(10):
        time.sleep(.08)
        if check():
            return dict(ok=True, checked=op, auto_focus=False)
    return dict(ok=False, outcome="unknown")

try:
    print(json.dumps(act(json.load(sys.stdin))))
except Exception as exc:
    print(json.dumps(dict(ok=False,error=type(exc).__name__,reason=str(exc)[:100])))
