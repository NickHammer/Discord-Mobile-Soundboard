; Discord soundboard hotkeys (AutoHotkey v2)
; Each hotkey asks the bot on the Pi to play a sound. Discord doesn't need focus.
;
; 1. Set PI_URL to your Pi's address (raspberrypi.local works if mDNS resolves
;    on your PC; otherwise use its IP, e.g. http://192.168.1.50:8000).
; 2. Replace the sound names below with names from your server's soundboard
;    (exactly as they appear on the phone page, any capitalization).
; 3. Double-click this file to run it. To start it with Windows, put a shortcut
;    to it in shell:startup.
;
; Modifiers: ^ = Ctrl, ! = Alt, + = Shift, # = Win

#Requires AutoHotkey v2.0
#SingleInstance Force

PI_URL := "http://raspberrypi.local:8000"

^!Numpad1::PlaySound("airhorn")
^!Numpad2::PlaySound("crickets")
^!Numpad3::PlaySound("golf clap")
^!Numpad4::PlaySound("sad horn")
^!Numpad5::PlaySound("ba dum tss")
; ^!Numpad6::PlaySound("your sound here")
; ^!Numpad7::PlaySound("your sound here")
; ^!Numpad8::PlaySound("your sound here")
; ^!Numpad9::PlaySound("your sound here")

^!Numpad0::BotRequest("/api/join")     ; bot follows you into voice again
^!NumpadDot::BotRequest("/api/leave")  ; bot leaves and stops following

PlaySound(name) {
    BotRequest("/api/play", name)
}

BotRequest(path, body := "") {
    global PI_URL
    try {
        req := ComObject("WinHttp.WinHttpRequest.5.1")
        req.SetTimeouts(1000, 1000, 2000, 3000)  ; resolve, connect, send, receive (ms)
        req.Open("POST", PI_URL path, false)
        req.SetRequestHeader("Content-Type", "text/plain; charset=utf-8")
        req.Send(body)
        if (req.Status >= 400)
            ShowError(req.ResponseText)
    } catch as e {
        ShowError("Can't reach the Pi at " PI_URL)
    }
}

ShowError(msg) {
    ; Pull the "error" text out of the JSON reply if there is one
    if RegExMatch(msg, '"error":\s*"((?:[^"\\]|\\.)*)"', &m)
        msg := m[1]
    ToolTip("Soundboard: " msg)
    SetTimer(() => ToolTip(), -2500)
}
