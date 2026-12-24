"""Freefall Voice for Windows: talk, and it works your mouse and keyboard.

A desktop client around the same brain the macOS app uses. The realtime model
hears the microphone and sees the screen; every action still goes through the
brain's safety gate and comes back here to run.

    engine.py   the session: brain, protocol, stop rules, spending limit
    eyes.py     screen capture and UI Automation
    hands.py    pointer, keyboard, clipboard
    apps.py     open and switch apps by name (Arabic and English)
    ears.py     microphone and speaker
    store.py    settings, and the API key in Windows Credential Manager
    words.py    interface text and spoken yes / no
    ui.py       the floating bar, the settings window, the tray icon
    overlay.py  pointer companion and drawings on the screen
"""
