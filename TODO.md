# To-do list

Planned work, in order. Each item is evaluated before anything is built.

## 0. Finish testing and verification

- [x] Record on the Pi with the new 1920×1080 size. Both eyes whole, about 30 fps, no gaps.
- [x] Record for about 90 minutes with the new size (2026-12-22: 1 h 59 min in one file, 30 fps, no
      gaps, both eyes whole). Indoors the CPU passed 70 °C after 35 minutes and stayed above it for
      the last 57. It stayed below 80 °C, where recording stops, but the peak wasn't logged.
- [ ] Heat outside: compare the logged temperatures as summer approaches. The Pi has heatsinks, and
      there are mounts for a small fan. Add it if the CPU gets close to 80 °C.
- [ ] Two PWM fans in the enclosure (GeeekPi/52Pi F-0011, 5 V, three wires), one low blowing in and
      one high blowing out. When they arrive:
      1. Connect the fans and change `config.txt`: see the top of `tools/fan_test.py`. The LED wire
         is already on GPIO21, and the LED works there (2026-12-27).
      2. Run `tools/fan_test.py`. It finds the PWM frequency and the lowest speed that starts them.
      3. Build the control into `thermal_manager.py` with those numbers: from about 50 °C up to full
         speed at 70 °C, and full speed when the recorder starts, stops or can't read the temperature.
      4. Check a recording for fan noise, then compare an endurance test in the enclosure with and
         without the fans.
- [x] Clock fix: restart the Pi with the internet connected and record. When the clock is corrected,
      a new file starts right away and sound and picture match, but about 7 s is still missing
      between the two files (2026-12-22). Only happens when the Pi gets internet after power-up.
- [x] Decide whether those 7 s are worth more work. Decided 2026-12-22: no, leave it as it is.
- [x] Find out why the recorder took 64 s to stop during an update (2026-12-22 00:30:53): most likely
      the LEDs. The updater switched their hardware off when it exited, after the recorder had
      started using it.
- [x] LEDs go off as the last step after stopping with the button (2026-12-22, after a restart).
- [x] LED fix: after an update, stop with the button without restarting first. The red LED goes off
      (2026-12-22).
- [x] Drive labels (2026-12-22): the drives were relabelled instead of changing the Pi's
      `config.json`. `STEREOREC` is the main drive (fastest), `STEREOBAK` the backup.
- [ ] Stitching: make a new calibration from the first new-size recording. Calibrations made
      before the size change stitch new recordings wrongly.
- [x] Stitching: make the script stop when a calibration and a recording have different layouts.
- [x] Check which stretch is right (2026-12-23): 2 times, as in the stitching script, or 2.1125 for
      recordings made after the size change. Measured on balls in game footage. `tools/correct_aspect.py`
      made the picture a third too wide and is corrected.

## 1. Live view over Wi-Fi

See what the camera sees on a phone, next to the field and without internet.

- [x] Build it: the Pi runs its own Wi-Fi network and a small web page, with a new picture about
      every 2 seconds (2026-12-22, tested on the PC only). Setup: "Live view over Wi-Fi" in the README.
- [x] Try it on the Pi: the live view works (2026-12-23).
- [ ] It turns off once nobody has been connected for 10 minutes.
- [ ] Try it with an iPhone and an Android phone.
- [ ] Phones can't reach anything else: `ssh` to 10.5.5.1 from the live view network must fail.
- [ ] Record for 30 minutes with the page open, and 30 without. No gaps, about 30 fps, and compare
      the logged temperatures. The log also shows the slowest picture copy (should be below 33 ms).
- [ ] Range from the camera position to where people stand.
- [ ] Decide after that whether real video is worth it.

Decided 2026-12-22:

- The Wi-Fi comes on at power-up and turns off once no phone has been connected for 10 minutes. It
  stays off until the next restart. Look at this again only if it turns out to be needed.
- Two passwords, one for the Wi-Fi and one for the page. They are kept on the Pi only, because the
  repo is public. Phones on this network can reach the page and nothing else on the Pi.
- Pictures are made only while someone has the page open. The page is a separate, low-priority
  program.
- The live view has no heat limit of its own: the recorder's heat protection is enough (2026-12-23).

Background:

- Wi-Fi Direct itself isn't usable from an iPhone's browser. A normal Wi-Fi network made by the Pi
  (a hotspot) works with every phone.
- Recording comes first. The live view must never slow down or stop a recording, so it should be a
  separate program that only gets small pictures from the recorder.
- The network and the page need a password: the videos show children.
- Wi-Fi costs battery and heat (the Pi already reaches 70 °C). The README describes turning it off,
  so it should only be on when wanted.

## 2. App for the live view (only if needed)

- [ ] Decide after item 1. If the web page does the job in a phone's browser, no app is needed.

## 3. Player metrics: distance and top speed

Runs on the PC, on the finished videos from the stitching scripts.

Started 2026-12-22, ahead of the live view. First look at existing games: the camera doesn't move,
many field lines are visible, and players on the far side are still about 50 pixels tall.

- [ ] Distance covered during the game, per player.
- [ ] Top speed, per player.

Steps to evaluate, hardest last:

- Convert picture positions to metres on the field, from the field lines and the field's real size.
- Find all players in every frame.
- Follow each player through the game, including when players cross or leave the picture. Telling
  teammates apart is the main risk. Someone may have to confirm names now and then.
- Smooth the positions before calculating speed, or small errors turn into false top speeds.
- Check the results against a known distance, such as a timed run between two lines.

Start with one short clip and a few players before processing a full game.

## 4. More metrics (after items 1 to 3)

These need the ball and the goals found in the video as well as the players.

- [ ] Goal tracking
- [ ] Areas where shots are taken
- [ ] Success rate of shots from each area
- [ ] Expected goals. Needs the shot data above, and a model that suits the age group and field size.

### Winning and losing the ball

Per area of the field (for example own third, middle and attacking third, each split into left,
center and right), for the team and per player:

- [ ] Areas where we win the ball back
- [ ] Areas where we lose the ball
- [ ] Defensive success: of the opponent's attacks that enter an area, how many we stop there, and
      how many go on to a shot or a goal
- [ ] How long it takes to win the ball back after losing it
- [ ] What follows: shots and goals after winning the ball, and against us after losing it

Steps to evaluate:

- Follow the ball. It is small, fast and often hidden, so this is the main risk.
- Decide who has the ball: the nearest player, for long enough to count as control.
- Follow the other team too. Which team each player is on is enough, names aren't needed.
- Account for the teams changing ends at halftime, so that "own third" is always our side.
- Agree on what counts as winning or losing the ball: tackles, interceptions, loose balls, and balls
  out of play.
- Check the results against a few minutes counted by hand.

## 5. Easier copying of videos to the computer

Get the recordings from the Pi to the PC with as little work as possible. Two hours of video is
about 11 GB.

Wanted (2026-12-23): simple enough for someone who isn't very technical. The network cable is the
preferred way, and pulling a USB drive must stay possible. Today that takes 9 steps through WSL,
because Windows can't read the drives' Linux file system (ext4), and a forgotten step can damage it.

Proposed:

- [ ] Over the cable, with the desktop app (`D:\TestFolder\SoccerVideoApp`, started 2026-12-23). The Pi
      pauses recording and the drives stay in it. Built and tested on the PC only: try it with the Pi.
- [ ] From a pulled drive: the app does the WSL steps itself. It opens the drive read-only, so a
      mistake can't damage it.
- [x] Keep ext4 (2026-12-23). Windows can read exFAT directly, but it was tried and several drives
      got corrupted even in short tests. The recorder's automatic check and repair is for ext4 only.
- [ ] Test both ways with a full game.
- [ ] Delete games from the camera with the app (built 2026-12-23, tested on the PC only). Only after
      asking, and only if the camera finds that the copy on the computer is exactly the same.

Points to settle:

- The Pi started recording at power-up, so also at home. Decided 2026-12-23: on a network (with or
  without internet) it records only when told to by the app, and connecting stops a recording that
  started by itself. Without a network it records by itself. Built, tested on the PC only. Try on the Pi:
  - [x] Cable plugged in, power up: nothing is recorded (2026-12-23).
  - [x] Start and stop from the app (2026-12-23, about 20 seconds in a folder of its own).
  - [x] No cable, power up: it records by itself (2026-12-23, 59 s, 30 fps, complete).
  - [x] The same for longer (2026-12-23: 20 min in one file, 30.0 fps, no gaps, sound to the end).
  - [x] The same with the live view open on a phone: works (2026-12-23, tried in a separate recording).
  - [x] Plug in the cable during that: it stops by itself, and the video is complete (2026-12-23, 32 s).
- After a drive change, one game is split over both drives. The copy should put it back together.
- Check every copy before anything may be deleted from a drive, and never delete without asking.
- The videos show children: a password is needed, and nothing may be reachable from the live view's
  Wi-Fi.
- Later this can be the first step of one script that copies, stitches and calculates the metrics.

## 6. Test recordings straight to the computer

For testing only: the camera sends the video over the network cable while recording, and the desktop
app saves it. Nothing is written to the USB drives, and none has to be plugged in.

- [x] Camera: a command that records and sends the video instead of storing it. If the computer or the
      network disappears, it just stops, and doesn't go on to the drives (decided 2026-12-23).
- [x] App: "Record to this computer...", with a length or until Stop. Saved in a separate "Tests"
      folder, so tests don't mix with games, but can still be stitched.
- [x] Try it on the Pi for 5 minutes (2026-12-23: 5:01, 30.0 fps, no gaps or damage, sound to the end).
- [x] Pull the cable during another (2026-12-23, twice): it stopped, and what arrived is complete. The
      camera needed 67 seconds to stop, now 20.
- [x] Pull the cable once more with that change (2026-12-23: the LED turned green after 23 seconds).

It tests the lenses, picture, sound, frame rate and heat. It doesn't test the USB drives: that still
needs a normal recording. A network hiccup of up to 20 seconds costs nothing: the
camera holds the video that long.

## 7. Tests section in the desktop app

A separate "Tests" tab, to show that the system is robust. Every result is kept, so versions and
enclosures can be compared.

- [x] Check a recording: length, frame rate, gaps, damaged pictures, sound, both lenses.
- [x] Ready for the game?: drives, space, microphone, power, temperature, software, and a short test
      recording of both lenses and the sound. Built 2026-12-23.
- [x] Try "Ready for the game?" on the real camera (2026-12-23: everything fine).
- [x] Field rehearsal: the app says when to unplug the cable, switch on, wait and plug in again, then
      checks the recording that the camera made by itself. Built 2026-12-23.
- [x] Try the field rehearsal with the real camera (2026-12-23: everything fine, 1:32 recorded).
- [x] Endurance test: record for a full game, with graphs of temperature, frame rate and how far the
      drive is behind. Built 2026-12-23.
- [x] Try the endurance test with the real camera for 20 minutes (2026-12-23: 30.0 fps, one file, the
      drive at most 0.2 s behind, CPU at most 70 °C). The copied video is fine too: no gaps or
      damage, sound to the end, both lenses.
- [x] Endurance test for 2 hours in the enclosure, on the power bank (2026-12-27, `20261227_210144`, in a cool
      place): 30.0 fps, never below 29.9, one file, the drive at most 0.2 s behind, voltage fine. The CPU
      levelled off at about 68 °C after an hour, at most 70 °C. No heat worries in these conditions. Summer
      needs more testing: see "Heat outside" in section 0.
- [ ] Copy that recording and run **Check a recording** on it.
- [x] Remove the lens warning from the app's endurance report (2026-12-27). The camera software never reports
      more than 80, and it already read 75 with the lens board at 15 °C, so it can't warn about heat. The
      graph still shows the value.
- [x] Drive test: speed and pauses of both drives, and pull out the main drive to see the backup take
      over. Built 2026-12-23.
- [x] Try the drive test with the real camera (2026-12-23): both drives are fast enough (STEREOREC 5 MB/s,
      STEREOBAK 12, the video needs 1.6), and the camera went on with STEREOBAK about 5 s after the pull.
- [x] Found by that test: a pulled drive that the desktop had mounted didn't work again after plugging it
      back in. Fixed, and tried again the same evening: it works again within seconds.
- [x] Found by that test: the LED stayed plain red on the backup drive, because the camera's own
      `config.json` has a list of colors without one for that. It's now raspberry (purple-red) in that case.
- [x] Pull out the main drive once more (2026-12-23): everything fine. 1:27 on STEREOREC can be played, about
      16 s are missing, and the drive worked again afterwards.
- [ ] LED color on the backup drive: the first raspberry looked magenta, so it now has much less blue. 20
      and 5 (with red at 255) were still magenta, so now 1, the least there is. Look again: is it different enough from both red and purple (the error color)?
- [x] A pulled drive loses the newest video, because the kernel holds up to about 30 s back (2026-12-23: 22 s
      of 44 lost, and in the second test all 42 s). Decided: leave it for now. The app's test now records for
      90 s first, so there's always something on the drive to check.
- [ ] Plugging STEREOREC in makes STEREOBAK disappear for 1 to 2 seconds (each time on 2026-12-23, the voltage
      warning stayed off). Only matters if it happens during a recording on STEREOBAK.
- [x] Found by the drive test (2026-12-23, 23:20): after such a dropout the camera sometimes didn't use the
      drive again until it was replugged. It now recognizes each new connection.
- [x] Found by the same test: "saved" was reported while the end of the video was still being written, so the
      dropout destroyed the file on STEREOBAK. It now waits until the video is really on the drive.
- [x] Run **Pull out a drive...** once more with both fixes (2026-12-23, 23:46): everything fine. About 19 s
      are missing, and STEREOBAK was used again by itself after dropping out.
- [ ] Lens check: a large live picture with the sharpness of each lens, and whether the enclosure is in
      view.
- [ ] Recovery test: crash the recorder on purpose, and check that it restarts and goes on recording.

## 8. Camera settings in the desktop app

- [x] Color picker for the LEDs: a color for every state and error (starting, ready, recording, recording
      on the backup drive, recovering, error, updating, and the two temperature warnings). The LED on the
      camera shows a color as soon as it's picked, because it looks different there than on a screen.
      Warn when two colors are hard to tell apart. Built 2026-12-23: **Camera...**, **More**, **LED colors...**
- [ ] Try the color picker with the real camera, and choose the color for the backup drive with it.
- [ ] Change the other settings in the camera's `config.json` from the app (idea, 2026-12-23). The camera only reads it when the
      recorder starts, so "live" means (the LED colors don't need a restart): check the new values, keep a copy of the old file, save, and restart
      the recorder, which takes a few seconds. Never while recording. Only offer settings that can't
      stop the camera from working, and offer a way back to the old values.

## 9. Make the desktop app simpler to use

Wanted (2026-12-28): simple enough for someone who isn't very technical.

- [ ] Improve the look and layout of the app. Start by listing what's confusing now, and decide on the new
      layout before building it.
- [ ] Combine **Copy selected** and **Delete from the camera...** into one button: copy the games, check the
      copies, then delete them from the camera. It still asks before deleting, and still deletes only what's
      exactly the same on the computer. Decide how to copy without deleting, and how to delete games that
      were copied earlier.
- [ ] Easy calibration. Now you have to select a game, click **New calibration...**, type a name and the second of
      a good moment, and judge the preview. To evaluate: choose the moment by looking at the video, or let
      the app find a good one, and fill in the name by itself.
- [ ] Make a real program (`.exe`) of the app, instead of starting it with `Soccer Video.bat`. To evaluate: what
      goes into it. Stitching and measuring use a separate, large Python environment (PyTorch), and the app also
      needs ffmpeg.
- [ ] Look for other ways to simplify.

Ideas for the last one, not decided:

- Choose the calibration that fits a recording automatically, and say so when a new one is needed.
- One button that copies, stitches and measures, and stops only when it needs an answer (see section 5).
- Always show the next step for the selected game, and hide what can't be used yet.
- Move what's rarely needed out of the way.
- Let someone who has never used the app try it, and note where they get stuck.
