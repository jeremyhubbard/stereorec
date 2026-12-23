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
- [x] Drive labels (2026-12-22): the drives were relabelled instead of changing the Pi's
      `config.json`. `STEREOREC` is the main drive (fastest), `STEREOBAK` the backup.
- [ ] Stitching: make a new calibration from the first new-size recording. Calibrations made
      before the size change stitch new recordings wrongly.
- [x] Stitching: make the script stop when a calibration and a recording have different layouts.
- [ ] Check which stretch is right. `tools/correct_aspect.py` makes the picture 2.815 times as wide,
      the stitching script 2 times. Measure something with a known shape.

## 1. Live view over Wi-Fi

See what the camera sees on a phone, next to the field and without internet.

- [x] Build it: the Pi runs its own Wi-Fi network and a small web page, with a new picture about
      every 2 seconds (2026-12-22, tested on the PC only). Setup: "Live view over Wi-Fi" in the README.
- [ ] Try it on the Pi: the network starts, both passwords work, and it turns off after 10 minutes.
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
