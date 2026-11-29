"""Friendly names for common apps, Samsung One UI first.

adb can list package names but not the app labels you see on the home screen, so this table
lets "open Messages" or "open camera" work. Each name maps to candidate packages in order of
preference; the first one installed wins. Anything not listed still resolves by package name.
"""

from __future__ import annotations

APP_ALIASES: dict[str, list[str]] = {
    # Samsung One UI
    "phone": ["com.samsung.android.dialer", "com.google.android.dialer"],
    "dialer": ["com.samsung.android.dialer", "com.google.android.dialer"],
    "messages": ["com.samsung.android.messaging", "com.google.android.apps.messaging"],
    "sms": ["com.samsung.android.messaging", "com.google.android.apps.messaging"],
    "contacts": ["com.samsung.android.app.contacts", "com.google.android.contacts"],
    "camera": ["com.sec.android.app.camera", "com.google.android.GoogleCamera"],
    "gallery": ["com.sec.android.gallery3d", "com.google.android.apps.photos"],
    "settings": ["com.android.settings"],
    "calendar": ["com.samsung.android.calendar", "com.google.android.calendar"],
    "clock": ["com.sec.android.app.clockpackage", "com.google.android.deskclock"],
    "alarm": ["com.sec.android.app.clockpackage", "com.google.android.deskclock"],
    "calculator": ["com.sec.android.app.popupcalculator", "com.google.android.calculator"],
    "my files": ["com.sec.android.app.myfiles", "com.google.android.apps.nbu.files"],
    "files": ["com.sec.android.app.myfiles", "com.google.android.apps.nbu.files"],
    "samsung notes": ["com.samsung.android.app.notes"],
    "notes": ["com.samsung.android.app.notes", "com.google.android.keep"],
    "samsung internet": ["com.sec.android.app.sbrowser"],
    "internet": ["com.sec.android.app.sbrowser", "com.android.chrome"],
    "browser": ["com.sec.android.app.sbrowser", "com.android.chrome"],
    "samsung health": ["com.sec.android.app.shealth"],
    "health": ["com.sec.android.app.shealth"],
    "galaxy store": ["com.sec.android.app.samsungapps"],
    "galaxy wearable": ["com.samsung.android.app.watchmanager"],
    "wearable": ["com.samsung.android.app.watchmanager"],
    "reminder": ["com.samsung.android.app.reminder"],
    "reminders": ["com.samsung.android.app.reminder"],
    "voice recorder": ["com.sec.android.app.voicenote"],
    "recorder": ["com.sec.android.app.voicenote"],
    "weather": ["com.sec.android.daemonapp", "com.google.android.apps.weather"],
    "samsung wallet": ["com.samsung.android.spay"],
    "smartthings": ["com.samsung.android.oneconnect"],
    "samsung email": ["com.samsung.android.email.provider"],
    "email": ["com.samsung.android.email.provider", "com.google.android.gm"],
    "samsung music": ["com.sec.android.app.music"],
    "samsung members": ["com.samsung.android.voc"],
    "tips": ["com.samsung.android.app.tips"],
    "gaming hub": ["com.samsung.android.game.gamehome"],
    "smart switch": ["com.sec.android.easyMover"],
    "bixby": ["com.samsung.android.bixby.agent"],
    # Google
    "chrome": ["com.android.chrome"],
    "gmail": ["com.google.android.gm"],
    "maps": ["com.google.android.apps.maps"],
    "google maps": ["com.google.android.apps.maps"],
    "youtube": ["com.google.android.youtube"],
    "youtube music": ["com.google.android.apps.youtube.music"],
    "play store": ["com.android.vending"],
    "google play": ["com.android.vending"],
    "photos": ["com.google.android.apps.photos", "com.sec.android.gallery3d"],
    "google photos": ["com.google.android.apps.photos"],
    "google": ["com.google.android.googlequicksearchbox"],
    "gemini": ["com.google.android.apps.bard"],
    "drive": ["com.google.android.apps.docs"],
    "google drive": ["com.google.android.apps.docs"],
    "keep": ["com.google.android.keep"],
    "google calendar": ["com.google.android.calendar"],
    "google messages": ["com.google.android.apps.messaging"],
    "meet": ["com.google.android.apps.tachyon"],
    "google wallet": ["com.google.android.apps.walletnfcrel"],
    "wallet": ["com.samsung.android.spay", "com.google.android.apps.walletnfcrel"],
    "google home": ["com.google.android.apps.chromecast.app"],
    "translate": ["com.google.android.apps.translate"],
    # Popular third-party apps
    "claude": ["com.anthropic.claude"],
    "whatsapp": ["com.whatsapp"],
    "instagram": ["com.instagram.android"],
    "facebook": ["com.facebook.katana"],
    "messenger": ["com.facebook.orca"],
    "spotify": ["com.spotify.music"],
    "netflix": ["com.netflix.mediaclient"],
    "x": ["com.twitter.android"],
    "twitter": ["com.twitter.android"],
    "tiktok": ["com.zhiliaoapp.musically"],
    "snapchat": ["com.snapchat.android"],
    "telegram": ["org.telegram.messenger"],
    "signal": ["org.thoughtcrime.securesms"],
    "slack": ["com.Slack"],
    "discord": ["com.discord"],
    "uber": ["com.ubercab"],
    "lyft": ["me.lyft.android"],
    "amazon": ["com.amazon.mShop.android.shopping"],
    "reddit": ["com.reddit.frontpage"],
    "linkedin": ["com.linkedin.android"],
    "outlook": ["com.microsoft.office.outlook"],
    "teams": ["com.microsoft.teams"],
    "zoom": ["us.zoom.videomeetings"],
}

_CASING = {
    "whatsapp": "WhatsApp", "youtube": "YouTube", "tiktok": "TikTok", "smartthings": "SmartThings",
    "linkedin": "LinkedIn", "sms": "SMS", "x": "X",
}

_NAMES: dict[str, str] = {}
for _alias, _packages in APP_ALIASES.items():
    # The first alias that lists a package as its preferred choice names it ("chrome", not
    # "internet", for com.android.chrome).
    _NAMES.setdefault(_packages[0], _alias)
for _alias, _packages in APP_ALIASES.items():
    for _package in _packages[1:]:
        _NAMES.setdefault(_package, _alias)


def friendly_name(package: str) -> str:
    name = _NAMES.get(package)
    if not name:
        return package
    return " ".join(_CASING.get(word, word.capitalize()) for word in name.split())
