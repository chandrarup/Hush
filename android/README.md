# Hush for Android

A thin Android client for Hush Cloud. It signs in with a Hush account, streams
the microphone to `/ws/transcribe` while the button is held, and shows the text
as it arrives. It uses the same sign-in and streaming protocol as the Mac app,
so the cloud service needs no change.

## Build

    export JAVA_HOME=/opt/homebrew/opt/openjdk@21
    ./gradlew testDebugUnitTest assembleDebug

The app file is `app/build/outputs/apk/debug/app-debug.apk`.

## Install

- With a cable: turn on USB debugging on the phone, then
  `~/Library/Android/sdk/platform-tools/adb install -r app/build/outputs/apk/debug/app-debug.apk`
- Without a cable: send the file to the phone, open it, and allow
  "Install unknown apps" for the app you opened it from.

## Use

Open Hush, tap Sign in, sign in with your Hush account and tap the connect
button. Then hold "Hold to talk" and speak. The cloud address can be changed
under Settings.

## Use Hush in other apps

The Hush button keeps your own keyboard. It is an accessibility service that
shows a small round talk button at the right end of the top strip of whatever
keyboard is open: tap it, speak, tap again, and the text goes into the field
you are typing in. It stops by itself after 60 seconds. Drag it to move it.
In Hush tap "Turn on the Hush button", then open "Hush button" in the
Accessibility list and switch it on. If the switch is greyed out (the app was
installed from a file), open Settings › Apps › Hush › ⋮ › Allow restricted
settings and try again.

Hush also installs a keyboard, "Hush voice keyboard", as a second option. Sign
in and allow the microphone in the Hush app first; neither the button nor the
keyboard can ask for them.
