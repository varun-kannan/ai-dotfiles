# Device rare cases

### Sleep and doze
- Trigger: the device sleeps, or the OS defers background work (Android Doze and App Standby, iOS background suspension).
- Symptom: timers stop, sync jobs run hours late, open sockets are dead on wake.
- Reproduce: Android: `adb shell dumpsys deviceidle force-idle`; iOS: lock the device with the app in the background for an extended period; desktop: put the machine to sleep mid-sync.
- Expected: work is scheduled through the OS job APIs, resumes on wake, and treats any connection opened before sleep as possibly dead.

### Low battery
- Trigger: low power or battery saver mode.
- Symptom: background refresh and location updates stop or slow; animations and timers run less often.
- Reproduce: turn on Low Power Mode (iOS) or Battery Saver (Android) during a sync.
- Expected: critical work still completes or the user is told it is paused; nothing depends on background refresh running on time.

### Wrong clock
- Trigger: the device clock is minutes or years off, or changes while the app runs.
- Symptom: TLS certificate errors, tokens rejected as expired or not yet valid, records sorted in the wrong order, negative durations.
- Reproduce: set the device clock a day ahead and a year behind; change it while the app is open.
- Expected: server time is the source of truth for expiry and ordering; durations use a monotonic clock; certificate errors caused by the clock say so.

### Storage full
- Trigger: the disk or app storage quota runs out during a write.
- Symptom: a half-written file, a corrupt local database, a crash on start.
- Reproduce: fill the emulator or a small disk image until a few megabytes remain, then save a large record.
- Expected: writes go to a temporary file and are renamed into place; the database reports the error and stays usable; the user is told storage is full.

### App killed and restored
- Trigger: the OS kills the backgrounded process for memory and later restores it.
- Symptom: lost form input, a screen restored without the data it needs, a crash on a missing in-memory object.
- Reproduce: Android: enable "Don't keep activities" in developer options, or `adb shell am kill <package>` while backgrounded; iOS: stop the app from Xcode while it is in the background and relaunch.
- Expected: state needed to restore a screen is saved; in-progress uploads resume or are reported; nothing assumes memory survived.

### OS permission revoked
- Trigger: the user revokes location, camera, notification or storage permission in settings while the app is running or between launches.
- Symptom: crashes on the next use; silent failure; the OS may restart the process.
- Reproduce: grant the permission, use the feature, revoke it in system settings, return to the app.
- Expected: every use checks the current permission, explains what stopped working and offers the settings link.
