# To-do list

Planned work, in order. Each item is evaluated before anything is built.

## 0. Finish testing and verification

- [x] Record on the Pi with the new 1920×1080 size. Both eyes whole, about 30 fps, no gaps.
- [x] Record for about 90 minutes with the new size (2026-12-22: 1 h 59 min in one file, 30 fps, no
      gaps, both eyes whole). Indoors the CPU passed 70 °C after 35 minutes and stayed above it for
      the last 57. It stayed below 80 °C, where recording stops, but the peak wasn't logged.
- [ ] Heat outside: compare the logged temperatures as summer approaches. The Pi has heatsinks, and
      there are mounts for a small fan. Add it if the CPU gets close to 80 °C.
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
- [ ] Set the drive labels in the Pi's `config.json` (`STEREOBAK` main, `STEREOREC1` backup).
- [ ] Stitching: make a new calibration from the first new-size recording. Calibrations made
      before the size change stitch new recordings wrongly.
- [x] Stitching: make the script stop when a calibration and a recording have different layouts.
- [ ] Check which stretch is right. `tools/correct_aspect.py` makes the picture 2.815 times as wide,
      the stitching script 2 times. Measure something with a known shape.

## 1. Live view over Wi-Fi

See what the camera sees on a phone, next to the field and without internet.

- [ ] Evaluate: the Pi runs its own Wi-Fi network and a small web page, with a new picture about
      every 2 seconds.
- [ ] Decide after that whether real video is worth it.

Points to settle:

- Wi-Fi Direct itself isn't usable from an iPhone's browser. A normal Wi-Fi network made by the Pi
  (a hotspot) works with every phone.
- Recording comes first. The live view must never slow down or stop a recording, so it should be a
  separate program that only gets small pictures from the recorder.
- The network and the page need a password: the videos show children.
- Wi-Fi costs battery and heat (the Pi already reaches 70 °C). The README describes turning it off,
  so it should only be on when wanted.
- Range from the camera position to where people stand.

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
- [ ] Areas where the ball is lost
- [ ] Expected goals. Needs the shot data above, and a model that suits the age group and field size.
